"""CRUD, secret handling, spend caps, and routing tests for Anthropic-compatible fallbacks."""

import asyncio
import json
from threading import Timer

import httpx
import pytest
import respx

from app.routes import proxy
from app.utils import account_limiter, anthropic_fallbacks, crypto
from app.utils.postgres import AnthropicFallbackDb, UsageRecordDb
from app.utils.postgres.base import SessionFactory


def _create(client, admin_headers, **overrides):
    payload = {
        "label": "Reserve",
        "base_url": "https://fallback.example/",
        "api_key": "sk-ant-test-secret-value",
        "monthly_spend_limit_usd": 10.0,
        "priority": 2,
        **overrides,
    }
    response = client.post("/api/v1/fallbacks", headers=admin_headers, json=payload)
    assert response.status_code == 201, response.text
    return response.json()["fallback"]


def _message(model="claude-haiku-4-5", input_tokens=10, output_tokens=5):
    return {
        "id": "msg_fallback",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens},
    }


def test_fallback_secret_is_write_only_and_lifecycle_is_managed(client, admin_headers):
    created = _create(client, admin_headers)
    rendered = json.dumps(created)
    assert "sk-ant-test-secret-value" not in rendered
    assert created["key_hint"] == "••••alue"
    assert created["base_url"] == "https://fallback.example"
    assert created["status"] == "ACTIVE"

    with SessionFactory() as db:
        stored = db.get(AnthropicFallbackDb, created["id"])
        assert stored.api_key_enc != "sk-ant-test-secret-value"
        assert crypto.decrypt(stored.api_key_enc) == "sk-ant-test-secret-value"

    disabled = client.post(f"/api/v1/fallbacks/{created['id']}/disable", headers=admin_headers)
    assert disabled.status_code == 200
    assert disabled.json()["fallback"]["status"] == "DISABLED"

    enabled = client.post(f"/api/v1/fallbacks/{created['id']}/enable", headers=admin_headers)
    assert enabled.status_code == 200
    assert enabled.json()["fallback"]["status"] == "ACTIVE"

    updated = client.put(
        f"/api/v1/fallbacks/{created['id']}",
        headers=admin_headers,
        json={"label": "Renamed", "clear_monthly_spend_limit": True, "priority": 1},
    )
    assert updated.status_code == 200
    assert updated.json()["fallback"]["monthly_spend_limit_usd"] is None
    with SessionFactory() as db:
        stored = db.get(AnthropicFallbackDb, created["id"])
        assert anthropic_fallbacks.api_key(stored) == "sk-ant-test-secret-value"


def test_duplicate_fallback_credential_and_base_url_is_rejected(client, admin_headers):
    _create(client, admin_headers)
    response = client.post(
        "/api/v1/fallbacks",
        headers=admin_headers,
        json={
            "label": "Duplicate",
            "base_url": "https://fallback.example",
            "api_key": "sk-ant-test-secret-value",
            "priority": 1,
        },
    )
    assert response.status_code == 409


def test_fallback_endpoint_accepts_origin_or_v1_root():
    class Provider:
        pass

    origin = Provider()
    origin.base_url = "https://api.example"
    v1_root = Provider()
    v1_root.base_url = "https://api.example/v1"
    assert anthropic_fallbacks.endpoint(origin, "/v1/messages") == "https://api.example/v1/messages"
    assert anthropic_fallbacks.endpoint(v1_root, "/v1/messages") == "https://api.example/v1/messages"


@respx.mock
def test_proxy_uses_fallback_only_when_subscription_pool_cannot_serve(client, admin_headers, make_user):
    fallback = _create(client, admin_headers, monthly_spend_limit_usd=1.0)
    route = respx.post("https://fallback.example/v1/messages").mock(
        return_value=httpx.Response(
            200,
            json=_message(),
            headers={"content-type": "application/json", "request-id": "fallback-request"},
        )
    )
    key = make_user("fallback-user", fallback_enabled=True)

    response = client.post(
        "/api/v1/messages",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": "claude-haiku-4-5", "max_tokens": 8, "messages": []},
    )

    assert response.status_code == 200, response.text
    assert route.calls[0].request.headers["x-api-key"] == "sk-ant-test-secret-value"
    assert "authorization" not in route.calls[0].request.headers
    assert "oauth-2025-04-20" not in route.calls[0].request.headers.get("anthropic-beta", "")
    with SessionFactory() as db:
        record = db.query(UsageRecordDb).one()
        assert str(record.fallback_provider_id) == fallback["id"]
        assert record.account_id is None
        assert record.billed_cost_usd > 0


@pytest.mark.respx(assert_all_called=False)
def test_pool_wait_starts_after_delayed_pre_output_error(client, admin_headers, make_user, seed_account, monkeypatch, respx_mock):
    _create(client, admin_headers)
    seed_account("stream-error")
    waiting_account = seed_account("busy-account")
    key = make_user("pool-wait-user", fallback_enabled=True)
    monkeypatch.setattr(proxy.settings, "POOL_WAIT_TIMEOUT_SECONDS", 0.5)
    monkeypatch.setattr(proxy.settings, "POOL_WAIT_POLL_INTERVAL_SECONDS", 0.04)
    monkeypatch.setattr(proxy.settings, "MAX_CONCURRENT_REQUESTS_PER_ACCOUNT", 1)
    monkeypatch.setattr(proxy.settings, "TRANSIENT_UPSTREAM_COOLDOWN_SECONDS", 5)
    lease = account_limiter.try_acquire(waiting_account, 1)
    release_slot = Timer(0.15, lease.release)

    class ErrorStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            await asyncio.sleep(0.6)
            release_slot.start()
            yield b'event: error\ndata: {"type":"error","error":{"type":"api_error","message":"Try again"}}\n\n'

    pool = respx_mock.post("https://api.anthropic.com/v1/messages").mock(
        side_effect=[
            httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=ErrorStream()),
            httpx.Response(200, json=_message()),
        ],
    )
    fallback = respx_mock.post("https://fallback.example/v1/messages").mock(return_value=httpx.Response(200, json=_message()))
    try:
        response = client.post(
            "/api/v1/messages",
            headers={"Authorization": f"Bearer {key}"},
            json={"model": "claude-haiku-4-5", "messages": [{"role": "user", "content": "Reply OK"}], "max_tokens": 8, "stream": True},
        )
    finally:
        if release_slot.ident is not None:
            release_slot.join()
        lease.release()

    assert response.status_code == 200, response.text
    assert pool.call_count == 2
    assert fallback.call_count == 0
    with SessionFactory() as db:
        assert db.query(UsageRecordDb).one().account_id == waiting_account


@pytest.mark.respx(assert_all_called=False)
def test_disconnected_client_does_not_start_fallback(client, admin_headers, make_user, monkeypatch, respx_mock):
    _create(client, admin_headers)
    key = make_user("disconnected-user", fallback_enabled=True)

    async def disconnected(_request):
        return True

    monkeypatch.setattr(proxy.Request, "is_disconnected", disconnected)
    fallback = respx_mock.post("https://fallback.example/v1/messages").mock(return_value=httpx.Response(200, json=_message()))
    response = client.post(
        "/api/v1/messages",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": "claude-haiku-4-5", "messages": [{"role": "user", "content": "Reply OK"}], "max_tokens": 8},
    )

    assert response.status_code == 499
    assert fallback.call_count == 0


@respx.mock
def test_user_model_override_is_applied_before_api_fallback(client, admin_headers):
    _create(client, admin_headers, monthly_spend_limit_usd=1.0)
    created = client.post(
        "/api/v1/users",
        headers=admin_headers,
        json={
            "name": "fallback-model-override-user",
            "fallback_enabled": True,
            "model_overrides": {"claude-opus-5-5": "claude-sonnet-5-5"},
        },
    )
    assert created.status_code == 201, created.text
    user_id = created.json()["user"]["id"]
    key_response = client.post(f"/api/v1/users/{user_id}/keys", headers=admin_headers, json={"label": "override-key"})
    assert key_response.status_code == 201, key_response.text

    route = respx.post("https://fallback.example/v1/messages").mock(
        return_value=httpx.Response(
            200,
            json=_message(model="claude-sonnet-5-5"),
            headers={"content-type": "application/json", "request-id": "fallback-override-request"},
        )
    )

    response = client.post(
        "/api/v1/messages",
        headers={"Authorization": f"Bearer {key_response.json()['secret']}"},
        json={"model": "claude-opus-5-5", "max_tokens": 8, "messages": []},
    )

    assert response.status_code == 200, response.text
    assert json.loads(route.calls[0].request.content)["model"] == "claude-sonnet-5-5"


@respx.mock
def test_exhausted_fallback_spend_cap_prevents_more_requests(client, admin_headers, make_user):
    fallback = _create(client, admin_headers, monthly_spend_limit_usd=0.00001)
    route = respx.post("https://fallback.example/v1/messages").mock(
        return_value=httpx.Response(200, json=_message(), headers={"content-type": "application/json"})
    )
    key = make_user("capped-user", fallback_enabled=True)
    headers = {"Authorization": f"Bearer {key}"}
    payload = {"model": "claude-haiku-4-5", "max_tokens": 8, "messages": []}

    first = client.post("/api/v1/messages", headers=headers, json=payload)
    second = client.post("/api/v1/messages", headers=headers, json=payload)

    assert first.status_code == 200
    assert second.status_code == 503
    assert route.call_count == 1
    item = next(value for value in client.get("/api/v1/fallbacks", headers=admin_headers).json()["fallbacks"] if value["id"] == fallback["id"])
    assert item["monthly_spend_usd"] > item["monthly_spend_limit_usd"]
    assert item["monthly_spend_remaining_usd"] == 0


@respx.mock
def test_fallback_supports_count_tokens_without_billing_it(client, admin_headers, make_user):
    _create(client, admin_headers)
    route = respx.post("https://fallback.example/v1/messages/count_tokens").mock(
        return_value=httpx.Response(200, json={"input_tokens": 7}, headers={"content-type": "application/json"})
    )
    key = make_user("token-counter", fallback_enabled=True)
    response = client.post(
        "/api/v1/messages/count_tokens",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": "claude-haiku-4-5", "messages": []},
    )
    assert response.status_code == 200
    assert response.json() == {"input_tokens": 7}
    assert route.calls[0].request.headers["x-api-key"] == "sk-ant-test-secret-value"
    with SessionFactory() as db:
        assert db.query(UsageRecordDb).count() == 0


@respx.mock
def test_fallback_health_check_refreshes_models_without_exposing_key(client, admin_headers):
    fallback = _create(client, admin_headers)
    route = respx.get("https://fallback.example/v1/models").mock(
        return_value=httpx.Response(200, json={"data": [{"id": "claude-test", "type": "model"}]})
    )

    response = client.post(f"/api/v1/fallbacks/{fallback['id']}/test", headers=admin_headers)

    assert response.status_code == 200
    result = response.json()["fallback"]
    assert result["provider_health"] == "HEALTHY"
    assert result["model_count"] == 1
    assert "sk-ant-test-secret-value" not in response.text
    assert route.calls[0].request.headers["x-api-key"] == "sk-ant-test-secret-value"


@pytest.mark.parametrize("block", ["neither", "provider", "user", "empty"])
@pytest.mark.respx(assert_all_called=False)
def test_fallback_model_policy_uses_effective_model(client, admin_headers, respx_mock, block):
    effective, requested = "claude-haiku-4-5", "claude-sonnet-4-6"
    provider_policy = (
        {"allowed_models": None, "denied_models": [effective]}
        if block == "provider"
        else {
            "allowed_models": [effective],
            "denied_models": [],
        }
    )
    provider = _create(client, admin_headers, fallback_model_policy={"allowed_models": []})
    updated = client.put(f"/api/v1/fallbacks/{provider['id']}", headers=admin_headers, json={"fallback_model_policy": provider_policy})
    assert updated.status_code == 200, updated.text
    assert updated.json()["fallback"]["fallback_model_policy"] == provider_policy
    user_policy = {
        "allowed_models": None if block == "user" else ([] if block == "empty" else [effective.upper(), effective]),
        "denied_models": [effective] if block == "user" else [],
    }
    created = client.post(
        "/api/v1/users",
        headers=admin_headers,
        json={
            "name": "restricted-fallback",
            "fallback_enabled": True,
            "fallback_model_policy": user_policy,
            "model_overrides": {requested: effective},
        },
    )
    assert created.status_code == 201, created.text
    user = created.json()["user"]
    assert user["fallback_model_policy"]["allowed_models"] == (None if block == "user" else ([] if block == "empty" else [effective]))
    issued = client.post(f"/api/v1/users/{user['id']}/keys", headers=admin_headers, json={"label": "routing"})
    headers = {"Authorization": "Bearer " + issued.json()["secret"]}
    route = respx_mock.post("https://fallback.example/v1/messages").mock(return_value=httpx.Response(200, json=_message()))
    response = client.post("/api/v1/messages", headers=headers, json={"model": requested, "messages": [], "max_tokens": 8})
    if block == "neither":
        assert response.status_code == 200, response.text
        assert json.loads(route.calls[0].request.content)["model"] == effective
    else:
        assert response.status_code == 503, response.text
        assert route.call_count == 0


@pytest.mark.parametrize(
    "policy",
    [
        {"allowed_models": ["invented-model"]},
        {"denied_models": ["invented-model"]},
        {"allowed_models": ["claude-haiku-4-5"], "denied_models": ["claude-sonnet-4-6"]},
    ],
)
def test_policy_changes_reject_unknown_models_or_mixed_modes(client, admin_headers, policy):
    provider = _create(client, admin_headers)
    user = client.post("/api/v1/users", headers=admin_headers, json={"name": "policy-user"}).json()["user"]
    for path in (f"/api/v1/fallbacks/{provider['id']}", f"/api/v1/users/{user['id']}"):
        response = client.put(path, headers=admin_headers, json={"fallback_model_policy": policy})
        assert response.status_code == 422, response.text
    for path, body in (
        ("/api/v1/fallbacks", {"label": "API", "base_url": "https://other.example", "api_key": "test-api-secret"}),
        ("/api/v1/users", {"name": "another"}),
        ("/api/v1/presets", {"name": "Policy preset"}),
    ):
        response = client.post(path, headers=admin_headers, json={**body, "fallback_model_policy": policy})
        assert response.status_code == 422, response.text


def test_provider_model_options_cover_configured_and_discovered_models(client, admin_headers):
    provider = _create(client, admin_headers)
    provider_id = provider["id"]
    with SessionFactory.begin() as db:
        db.get(AnthropicFallbackDb, provider_id).model_catalog_json = '[{"id":"discovered-model"}]'
    response = client.get("/api/v1/fallbacks", headers=admin_headers).json()
    assert "claude-haiku-4-5" in response["configured_models"]
    assert response["fallbacks"][0]["discovered_models"] == ["discovered-model"]
    path = f"/api/v1/fallbacks/{provider_id}"
    saved = client.put(
        path,
        headers=admin_headers,
        json={
            "base_url": provider["base_url"],
            "fallback_model_policy": {"allowed_models": ["discovered-model"]},
        },
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["fallback"]["discovered_models"] == ["discovered-model"]
    assert saved.json()["fallback"]["fallback_model_policy"]["allowed_models"] == ["discovered-model"]


def test_legacy_combined_rules_keep_effective_allowlist(client, admin_headers):
    provider = _create(client, admin_headers)
    with SessionFactory.begin() as db:
        db.get(AnthropicFallbackDb, provider["id"]).fallback_model_policy_json = json.dumps(
            {
                "allowed_models": ["legacy-model", "claude-haiku-4-5"],
                "denied_models": ["claude-haiku-4-5"],
            }
        )
    item = client.get("/api/v1/fallbacks", headers=admin_headers).json()["fallbacks"][0]
    assert item["fallback_model_policy"] == {"allowed_models": ["legacy-model"], "denied_models": []}
    response = client.put(
        f"/api/v1/fallbacks/{provider['id']}",
        headers=admin_headers,
        json={
            "fallback_model_policy": item["fallback_model_policy"],
        },
    )
    assert response.status_code == 200, response.text
