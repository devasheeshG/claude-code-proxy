"""A request whose billed input is over the user's limit is failed after the provider answers."""

import json

import httpx
import pytest
import respx

from tests.test_fallbacks import _create, _message


def _sse(cache_read: int) -> bytes:
    usage = {"input_tokens": 600, "cache_creation_input_tokens": 100, "cache_read_input_tokens": cache_read, "output_tokens": 1}
    events = [
        {"type": "message_start", "message": {**_message(), "usage": usage}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "secret answer"}},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 3}},
        {"type": "message_stop"},
    ]
    return "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events).encode()


@pytest.fixture
def ask(client, admin_headers):
    _create(client, admin_headers)
    user = client.post("/api/v1/users", headers=admin_headers, json={"name": "limited", "max_input_tokens": 1000, "fallback_enabled": True})
    user_id = user.json()["user"]["id"]
    secret = client.post(f"/api/v1/users/{user_id}/keys", headers=admin_headers, json={"label": "k"}).json()["secret"]

    def _ask(path="/messages"):
        body = {"model": "claude-haiku-4-5", "max_tokens": 8, "messages": []}
        return client.post(f"/api/v1{path}", headers={"Authorization": f"Bearer {secret}"}, json=body)

    return _ask


def _upstream(response: httpx.Response):
    return respx.post("https://fallback.example/v1/messages").mock(return_value=response)


def _stream(cache_read: int) -> httpx.Response:
    return httpx.Response(200, content=_sse(cache_read), headers={"content-type": "text/event-stream"})


@respx.mock
def test_cached_input_counts_and_no_output_reaches_the_user(ask, client, admin_headers):
    _upstream(_stream(301))
    response = ask()
    assert response.status_code == 400, response.text
    assert response.json()["error"]["message"] == "prompt is too long: 1001 tokens > 1000 maximum"
    assert "secret answer" not in response.text
    events = client.get("/api/v1/events", headers=admin_headers, params={"event_type": "request.rejected"}).json()["events"]
    assert events[0]["metadata"]["request_outcome"] == "failed"


@respx.mock
def test_a_stream_within_the_limit_is_relayed_whole(ask):
    _upstream(_stream(300))
    response = ask()
    assert response.status_code == 200
    assert response.text.count("message_start") >= 1
    assert "secret answer" in response.text
    assert "message_stop" in response.text


@respx.mock
def test_a_non_streaming_reply_over_the_limit_gets_a_400(ask):
    _upstream(httpx.Response(200, json=_message(input_tokens=1001), headers={"content-type": "application/json"}))
    assert ask().status_code == 400
