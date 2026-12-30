"""Request modes (standard / fast): permission, recording, pricing and cloud fallbacks."""

import json

import httpx
import respx

from app.utils.postgres import UsageRecordDb
from app.utils.postgres.base import SessionFactory

UPSTREAM = "https://api.anthropic.com/v1/messages"
MODEL = "claude-opus-5-5"
TOKENS = {"input_tokens": 1_000_000, "output_tokens": 1_000_000}


def _user(client, admin_headers, **fields):
    user = client.post("/api/v1/users", headers=admin_headers, json={"name": fields.pop("name", "u"), "preset_id": None, **fields}).json()["user"]
    key = client.post(f"/api/v1/users/{user['id']}/keys", headers=admin_headers, json={"label": "k"}).json()["secret"]
    return user, {"Authorization": f"Bearer {key}"}


def _upstream(**usage):
    respx.route(host="testserver").pass_through()
    return respx.post(UPSTREAM).mock(return_value=httpx.Response(200, json={"model": MODEL, "usage": {**TOKENS, **usage}}))


def _send(client, auth, **extra):
    return client.post("/api/v1/messages", headers=auth, json={"model": MODEL, "max_tokens": 8, "messages": [], **extra})


def _records():
    with SessionFactory() as db:
        return [(row.request_mode, row.billed_cost_usd) for row in db.query(UsageRecordDb).order_by(UsageRecordDb.created_at)]


@respx.mock
def test_fast_is_rejected_before_upstream_when_not_allowed(client, admin_headers, seed_account):
    seed_account("a1")
    user, auth = _user(client, admin_headers, allowed_request_modes=["standard"])
    upstream = _upstream()

    blocked = _send(client, auth, speed="fast")

    assert user["allowed_request_modes"] == ["standard"]
    assert blocked.status_code == 403
    assert "Fast request mode is not allowed" in blocked.json()["detail"]
    assert upstream.call_count == 0
    assert _send(client, auth).status_code == 200


@respx.mock
def test_per_model_modes_narrow_the_user_modes(client, admin_headers, seed_account):
    seed_account("a1")
    _, auth = _user(client, admin_headers, model_request_modes={MODEL: ["standard"]})
    upstream = _upstream()

    assert _send(client, auth, speed="fast").status_code == 403
    assert upstream.call_count == 0


@respx.mock
def test_fast_is_recorded_and_priced_at_twice_standard(client, admin_headers, seed_account):
    seed_account("a1")
    _, auth = _user(client, admin_headers)
    _upstream()
    assert _send(client, auth).status_code == 200
    assert _send(client, auth, speed="fast").status_code == 200

    (standard_mode, standard_cost), (fast_mode, fast_cost) = _records()

    assert (standard_mode, fast_mode) == ("standard", "fast")
    assert fast_cost == 2 * standard_cost


@respx.mock
def test_speed_reported_by_upstream_wins(client, admin_headers, seed_account):
    seed_account("a1")
    _, auth = _user(client, admin_headers)
    _upstream(speed="standard")

    assert _send(client, auth, speed="fast").status_code == 200
    assert [mode for mode, _ in _records()] == ["standard"]


@respx.mock
def test_cloud_fallback_that_drops_speed_counts_as_standard(client, admin_headers):
    body = {"label": "b", "provider_type": "bedrock", "region": "us-east-1", "api_key": "secret-key-value", "model_map": {MODEL: f"global.{MODEL}"}}
    assert client.post("/api/v1/fallbacks", headers=admin_headers, json=body).status_code == 201
    _, auth = _user(client, admin_headers, fallback_enabled=True)
    respx.route(host="testserver").pass_through()
    route = respx.post("https://bedrock-runtime.us-east-1.amazonaws.com/anthropic/v1/messages").mock(
        return_value=httpx.Response(200, json={"model": MODEL, "usage": TOKENS})
    )

    assert _send(client, auth, speed="fast").status_code == 200

    assert "speed" not in json.loads(route.calls[0].request.content)
    assert [mode for mode, _ in _records()] == ["standard"]


def test_preset_modes_reach_users_and_overrides_survive(client, admin_headers):
    preset = client.post("/api/v1/presets", headers=admin_headers, json={"name": "Std", "allowed_request_modes": ["standard"]}).json()
    user = client.post("/api/v1/users", headers=admin_headers, json={"name": "p", "preset_id": preset["id"]}).json()["user"]
    assert user["allowed_request_modes"] == ["standard"]

    path = f"/api/v1/users/{user['id']}"
    changed = client.put(path, headers=admin_headers, json={"allowed_request_modes": ["standard", "fast"]}).json()["user"]
    assert changed["preset_overrides"] == ["allowed_request_modes"]
    client.put(f"/api/v1/presets/{preset['id']}", headers=admin_headers, json={"name": "Std", "allowed_request_modes": ["standard"]})
    kept = client.get("/api/v1/users", headers=admin_headers).json()["users"][0]
    assert kept["allowed_request_modes"] == ["standard", "fast"]


def test_unknown_mode_is_rejected(client, admin_headers):
    response = client.post("/api/v1/users", headers=admin_headers, json={"name": "x", "allowed_request_modes": ["ultrafast"]})
    assert response.status_code == 422
