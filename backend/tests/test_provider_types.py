# Path: tests/test_provider_types.py
# Description: Provider types: addresses, model mapping, request repair, health checks, billing, failover and relay grants.

import ipaddress
import json

import httpx
import pytest
import respx
from sqlalchemy import text

from app.routes import fallbacks
from app.scripts import egress_relay, migrate
from app.utils import egress, provider_types
from app.utils.postgres import AnthropicFallbackDb, UsageRecordDb
from app.utils.postgres.base import SessionFactory, engine
from tests.test_fallbacks import _message

BEDROCK = "https://bedrock-runtime.us-east-1.amazonaws.com/anthropic"
AZURE = "https://acme.services.ai.azure.com/anthropic"
SONNET = "claude-sonnet-5-6"
OPUS_MAP = {"claude-opus-5-6": "global.anthropic.claude-opus-5-6"}
SONNET_ONLY = {"allowed_models": [SONNET]}


def _reply(model=SONNET):
    return httpx.Response(200, json=_message(model), headers={"content-type": "application/json"})


def _post(client, admin_headers, **payload):
    body = {"label": payload.get("provider_type", "p"), "api_key": "secret-key-value", **payload}
    return client.post("/api/v1/fallbacks", headers=admin_headers, json=body)


def _create(client, admin_headers, **payload):
    response = _post(client, admin_headers, **payload)
    assert response.status_code == 201, response.text
    return response.json()["fallback"]


def _bedrock(client, admin_headers, **extra):
    payload = {"provider_type": "bedrock", "region": "us-east-1", "model_map": {SONNET: "global.anthropic.claude-sonnet-5-6"}, **extra}
    return _create(client, admin_headers, **payload)


def _ask(client, key, path="/api/v1/messages", headers=None, **extra):
    payload = {"model": SONNET, "max_tokens": 8, "messages": [{"role": "user", "content": "hi"}], **extra}
    return client.post(path, headers={"Authorization": f"Bearer {key}", **(headers or {})}, json=payload)


@pytest.mark.parametrize(
    ("payload", "base_url"),
    [
        ({"provider_type": "anthropic"}, "https://api.anthropic.com"),
        ({"provider_type": "anthropic", "base_url": "https://evil.example"}, "https://api.anthropic.com"),
        ({"provider_type": "anthropic_compatible", "base_url": "https://x.example/"}, "https://x.example"),
        ({"provider_type": "azure", "base_url": "acme", "model_map": {SONNET: ""}}, AZURE),
        ({"provider_type": "azure", "base_url": "https://acme.services.ai.azure.com/anthropic/v1/messages", "model_map": {SONNET: "d"}}, AZURE),
        ({"provider_type": "bedrock", "region": "us-east-1", "model_map": OPUS_MAP}, BEDROCK),
    ],
)
def test_each_type_derives_its_own_address(client, admin_headers, payload, base_url):
    assert _create(client, admin_headers, **payload)["base_url"] == base_url


@pytest.mark.parametrize(
    "payload",
    [
        {"provider_type": "anthropic_compatible"},
        {"provider_type": "azure", "base_url": "https://evil.example", "model_map": {SONNET: "d"}},
        {"provider_type": "azure", "base_url": "acme"},
        {"provider_type": "bedrock", "region": "us-east-1.evil.example/", "model_map": {SONNET: "m"}},
        {"provider_type": "bedrock", "region": "us-east-1"},
        {"provider_type": "bedrock", "region": "us-east-1", "model_map": {"not-a-model": "m"}},
        {"provider_type": "bedrock", "region": "us-east-1", "model_map": {SONNET: "has space"}},
    ],
)
def test_incomplete_or_unsafe_provider_settings_are_rejected(client, admin_headers, payload):
    assert _post(client, admin_headers, **payload).status_code == 422


@respx.mock
def test_bedrock_request_is_translated_and_billed_under_client_model(client, admin_headers, make_user):
    created = _bedrock(client, admin_headers, monthly_spend_limit_usd=5)
    assert created["region"] == "us-east-1" and created["discovered_models"] == [SONNET]
    route = respx.post(f"{BEDROCK}/v1/messages").mock(return_value=_reply("global.anthropic.claude-sonnet-5-6"))
    key = make_user("bedrock-user", fallback_enabled=True)
    betas = "claude-code-20250219,oauth-2025-04-20,prompt-caching-scope-2026-01-05"
    system = [{"type": "text", "text": "s", "cache_control": {"type": "ephemeral", "scope": "global"}}]

    extra = {"system": system, "speed": "fast", "service_tier": "auto", "metadata": {"user_id": "{}"}}

    response = _ask(client, key, headers={"anthropic-beta": betas, "x-app": "cli"}, **extra)

    assert response.status_code == 200, response.text
    assert response.json()["model"] == SONNET
    request = route.calls[0].request
    assert request.headers["anthropic-beta"] == "claude-code-20250219"
    assert request.headers["x-api-key"] == "secret-key-value"
    assert "x-app" not in request.headers and "authorization" not in request.headers
    sent = json.loads(request.content)
    assert sent["model"] == "global.anthropic.claude-sonnet-5-6"
    assert "speed" not in sent and "service_tier" not in sent and "metadata" not in sent
    assert sent["system"][0]["cache_control"] == {"type": "ephemeral"}
    with SessionFactory() as db:
        record = db.query(UsageRecordDb).one()
        assert record.model == SONNET
        assert record.billed_cost_usd > 0


@respx.mock
def test_azure_deployment_name_is_billed_under_client_model(client, admin_headers, make_user):
    _create(client, admin_headers, provider_type="azure", base_url="acme", model_map={SONNET: "my-deployment"})
    route = respx.post(f"{AZURE}/v1/messages").mock(return_value=_reply("my-deployment"))
    key = make_user("azure-user", fallback_enabled=True)

    assert _ask(client, key).json()["model"] == SONNET
    assert json.loads(route.calls[0].request.content)["model"] == "my-deployment"
    with SessionFactory() as db:
        assert db.query(UsageRecordDb).one().model == SONNET


@respx.mock
def test_rejected_beta_flag_and_foreign_thinking_are_repaired(client, admin_headers, make_user):
    _bedrock(client, admin_headers)
    bad_beta = {"message": "Unexpected value(s) `new-thing-2027` for the `anthropic-beta` header."}
    bad_signature = {"message": "messages.1.content.0: Invalid `signature` in `thinking` block"}
    route = respx.post(f"{BEDROCK}/v1/messages").mock(
        side_effect=[httpx.Response(400, json=bad_beta), httpx.Response(400, json=bad_signature), _reply()]
    )
    key = make_user("repair", fallback_enabled=True)
    history = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": [{"type": "thinking", "thinking": "x", "signature": "s"}, {"type": "text", "text": "y"}]},
        {"role": "user", "content": "again"},
    ]

    response = _ask(client, key, headers={"anthropic-beta": "new-thing-2027,claude-code-20250219"}, messages=history)

    assert response.status_code == 200, response.text
    assert route.calls[2].request.headers["anthropic-beta"] == "claude-code-20250219"
    assert [block["type"] for block in json.loads(route.calls[2].request.content)["messages"][1]["content"]] == ["text"]


def test_metadata_is_dropped_only_after_a_gateway_names_it():
    body = json.dumps({"model": SONNET, "metadata": {"user_id": "{}"}}).encode()
    error = "Request metadata contains a value that violates the regular expression."

    assert provider_types.adapt_body("anthropic_compatible", body, {})[0] == body
    assert json.loads(provider_types.repair({}, body, error)[1]) == {"model": SONNET}
    assert provider_types.repair({}, b"{}", error) is None


@respx.mock
def test_bedrock_is_never_asked_to_count_tokens(client, admin_headers, make_user):
    _bedrock(client, admin_headers)
    key = make_user("counter", fallback_enabled=True)

    assert _ask(client, key, path="/api/v1/messages/count_tokens").status_code == 503
    assert not respx.calls


@respx.mock
def test_mapped_provider_is_skipped_for_models_it_does_not_list(client, admin_headers, make_user):
    _bedrock(client, admin_headers)
    key = make_user("unlisted", fallback_enabled=True)

    assert _ask(client, key, model="claude-haiku-5-5").status_code == 503
    assert not respx.calls


@respx.mock
@pytest.mark.parametrize(
    ("status", "body"),
    [
        (403, {"message": "User x is not authorized to perform: bedrock:InvokeModel with an explicit deny"}),
        (400, {"message": "The provided model identifier is invalid."}),
    ],
)
def test_denied_or_unknown_model_moves_on_without_condemning_the_key(client, admin_headers, make_user, status, body):
    first = _bedrock(client, admin_headers, priority=1)
    _create(client, admin_headers, provider_type="anthropic_compatible", base_url="https://next.example", priority=2)
    respx.post(f"{BEDROCK}/v1/messages").mock(return_value=httpx.Response(status, json=body))
    respx.post("https://next.example/v1/messages").mock(return_value=_reply())
    key = make_user("denied", fallback_enabled=True)

    assert _ask(client, key).status_code == 200
    with SessionFactory() as db:
        stored = db.get(AnthropicFallbackDb, first["id"])
        assert stored.provider_health.value != "REAUTH_REQUIRED"
        assert stored.status.value == "ACTIVE"


@respx.mock
def test_mapped_health_check_generates_on_each_model_without_listing(client, admin_headers, monkeypatch):
    monkeypatch.setattr(fallbacks.settings, "FALLBACK_GENERATION_CANARY_ENABLED", True)
    provider = _bedrock(client, admin_headers, model_map={SONNET: "global.anthropic.claude-sonnet-5-6", "claude-opus-5-6": "wrong"})
    route = respx.post(f"{BEDROCK}/v1/messages").mock(side_effect=[httpx.Response(200, json={}), httpx.Response(400, text="invalid model")])

    tested = client.post(f"/api/v1/fallbacks/{provider['id']}/test", headers=admin_headers).json()["fallback"]

    assert [json.loads(call.request.content)["model"] for call in route.calls] == ["wrong", "global.anthropic.claude-sonnet-5-6"]
    assert tested["status"] == "ACTIVE"
    assert tested["provider_health"] == "DEGRADED"
    assert "claude-sonnet-5-6" in tested["provider_health_message"]


def test_changing_the_model_list_keeps_the_stored_key(client, admin_headers):
    provider = _bedrock(client, admin_headers)

    response = client.put(
        f"/api/v1/fallbacks/{provider['id']}", headers=admin_headers, json={"model_map": {"claude-opus-5-6": "global.anthropic.claude-opus-5-6"}}
    )

    assert response.status_code == 200, response.text
    assert response.json()["fallback"]["model_map"] == OPUS_MAP
    assert response.json()["fallback"]["base_url"] == BEDROCK
    assert response.json()["fallback"]["key_hint"] == provider["key_hint"]


def test_existing_providers_are_typed_by_host(client, admin_headers):
    azure = _create(
        client, admin_headers, provider_type="anthropic_compatible", base_url=AZURE, fallback_model_policy={"allowed_models": ["claude-sonnet-5-6"]}
    )
    first_party = _create(client, admin_headers, provider_type="anthropic_compatible", base_url="https://api.anthropic.com")
    other = _create(client, admin_headers, provider_type="anthropic_compatible", base_url="https://other.example")
    with engine.begin() as connection:
        connection.execute(text("ALTER TABLE anthropic_fallbacks DROP COLUMN provider_type, DROP COLUMN model_map_json"))

    migrate._sync_fallback_provider_types()
    migrate._sync_fallback_provider_types()

    rows = {row["id"]: row for row in client.get("/api/v1/fallbacks", headers=admin_headers).json()["fallbacks"]}
    assert rows[azure["id"]]["provider_type"] == "azure"
    assert rows[azure["id"]]["model_map"] == {SONNET: SONNET}
    assert rows[first_party["id"]]["provider_type"] == "anthropic"
    assert rows[other["id"]]["provider_type"] == "anthropic_compatible"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("host", "grant", "resolved", "allowed"),
    [
        ("api.listed.example", "", "8.8.8.8", True),
        ("bedrock.example", "good", "8.8.8.8", True),
        ("bedrock.example", "bad", "8.8.8.8", False),
        ("bedrock.example", "", "8.8.8.8", False),
        ("internal.example", "good", "169.254.169.254", False),
        ("internal.example", "good", "10.0.0.5", False),
    ],
)
async def test_relay_accepts_granted_hosts_only_on_public_addresses(monkeypatch, host, grant, resolved, allowed):
    token = "t" * 32
    dialled = []

    class Writer:
        data = b""

        def get_extra_info(self, _name):
            return None

        def write(self, chunk):
            self.data += chunk

        async def drain(self):
            return None

        def close(self):
            return None

        async def wait_closed(self):
            return None

    async def public_lookup(_name):
        return resolved if ipaddress.ip_address(resolved).is_global else None

    async def open_connection(address, port, **_kwargs):
        dialled.append(address)
        raise OSError("stop here")

    monkeypatch.setattr(egress_relay, "_public_address", public_lookup)
    monkeypatch.setattr(egress_relay.asyncio, "open_connection", open_connection)
    value = egress.host_grant(token, host) if grant == "good" else grant
    header = f"X-Egress-Grant: {value}\r\n" if value else ""

    class Reader:
        async def readuntil(self, _separator):
            return f"CONNECT {host}:443 HTTP/1.1\r\nProxy-Authorization: ok\r\n{header}\r\n".encode()

    writer = Writer()
    await egress_relay._handle_proxy(egress_relay.RelayTarget("a", 1, "127.0.0.1"), "ok", ("api.listed.example",), Reader(), writer, token)

    assert bool(dialled) is allowed
    assert (b"403" in writer.data) is not allowed


@pytest.mark.anyio
@pytest.mark.parametrize(("address", "public"), [("8.8.8.8", True), ("127.0.0.1", False), ("10.1.2.3", False), ("169.254.169.254", False)])
async def test_relay_resolves_only_public_addresses(address, public):
    assert (await egress_relay._public_address(address) == address) is public


def test_classify_and_region():
    assert provider_types.classify(BEDROCK) == "bedrock"
    assert provider_types.region_of(BEDROCK) == "us-east-1"
