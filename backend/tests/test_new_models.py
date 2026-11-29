"""Current Claude models must be selectable, routable, and priced correctly."""

import json

import httpx
import pytest
import respx

from app import config, pricing
from app.model_catalog import DEFAULT_MODEL_IDS

NEW_MODELS = ("claude-fable-5-2", "claude-mythos-5-2", "claude-mythos-5-1", "claude-mythos-5", "claude-sonnet-5-5", "claude-haiku-5-5")


@pytest.mark.parametrize("model", NEW_MODELS)
@respx.mock
def test_new_models_route_and_respect_user_policy(client, admin_headers, seed_account, model):
    seed_account("new-model")
    created = client.post("/api/v1/users", headers=admin_headers, json={"name": "new-model", "allowed_models": [model]})
    assert created.status_code == 201, created.text
    user_id = created.json()["user"]["id"]
    key = client.post(f"/api/v1/users/{user_id}/keys", headers=admin_headers, json={"label": "test"}).json()["secret"]
    headers = {"Authorization": f"Bearer {key}"}
    assert model in client.get("/api/v1/users/model-options", headers=admin_headers).json()["models"]
    respx.route(host="testserver").pass_through()
    route = respx.post(f"{config.UPSTREAM_BASE_URL}/v1/messages").mock(
        return_value=httpx.Response(200, json={"model": model, "usage": {"input_tokens": 1, "output_tokens": 1}})
    )
    body = {
        "model": model,
        "messages": [{"role": "user", "content": "OK"}],
        "max_tokens": 128,
        "thinking": {"type": "adaptive"},
        "output_config": {"effort": "high"},
    }
    response = client.post("/api/v1/messages", headers=headers, json=body)
    assert response.status_code == 200, response.text
    sent = json.loads(route.calls[0].request.content)
    assert sent["model"] == model
    assert sent["thinking"] == {"type": "adaptive"}
    assert sent["output_config"] == {"effort": "high"}
    assert client.post("/api/v1/messages", headers=headers, json={**body, "model": "claude-sonnet-5"}).status_code == 403
    assert route.call_count == 1


@pytest.mark.parametrize(
    ("model", "rates"),
    [
        ("claude-fable-5-2", (8.0, 40.0, 10.0, 16.0, 0.2)),
        ("claude-mythos-5-2", (8.0, 40.0, 10.0, 16.0, 0.2)),
        ("claude-mythos-5-1", (10.0, 50.0, 12.5, 20.0, 0.25)),
        ("claude-mythos-5", (10.0, 50.0, 12.5, 20.0, 1.0)),
        ("claude-sonnet-5-5", (2.0, 10.0, 2.5, 4.0, 0.1)),
        ("claude-haiku-5-5", (0.1, 0.5, 0.125, 0.2, 0.01)),
    ],
)
def test_new_model_prices_include_cache(model, rates):
    assert model in DEFAULT_MODEL_IDS
    expected = sum(tokens * rate for tokens, rate in zip((10, 20, 30, 40, 50), rates, strict=True)) / 1_000_000
    assert pricing.cost_usd(
        model, input_tokens=10, output_tokens=20, cache_creation_5m_input_tokens=30, cache_creation_1h_input_tokens=40, cache_read_input_tokens=50
    ) == pytest.approx(expected)


@pytest.mark.parametrize(("input_tokens", "cache_tokens", "multiplier"), [(100_000, 0, 1), (100_001, 0, 5), (1, 100_000, 5)])
def test_haiku_tier_uses_entire_prompt(input_tokens, cache_tokens, multiplier):
    assert pricing.cost_usd("claude-haiku-5-5", input_tokens=input_tokens, cache_read_input_tokens=cache_tokens, output_tokens=10) == pytest.approx(
        (input_tokens * 0.1 + cache_tokens * 0.01 + 10 * 0.5) * multiplier / 1_000_000
    )


@pytest.mark.parametrize("legacy_total", [0, 100_000])
def test_haiku_tier_counts_cache_writes_once(legacy_total):
    assert pricing.cost_usd(
        "claude-haiku-5-5",
        input_tokens=1,
        output_tokens=10,
        cache_creation_5m_input_tokens=100_000,
        cache_creation_input_tokens=legacy_total,
    ) == pytest.approx((0.5 + 10 * 2.5 + 100_000 * 0.625) / 1_000_000)
