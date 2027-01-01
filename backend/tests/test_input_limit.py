"""Per-user input-token limits are enforced before anything is sent upstream."""

import base64
import struct

from app.utils import input_limit


def _png(width: int, height: int) -> str:
    raw = b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + struct.pack(">II", width, height) + b"\x00" * 20_000
    return "data:image/png;base64," + base64.b64encode(raw).decode()


def test_inline_images_count_by_size_not_by_encoded_length():
    body = {"messages": [{"role": "user", "content": [{"type": "image", "source": {"type": "base64", "data": _png(640, 320).split(",")[1]}}]}]}
    assert 310 <= input_limit.estimate_tokens(body) < 380


def test_text_that_looks_like_an_image_is_still_counted_as_text():
    body = {"system": "data:image/png;base64," + "hello world " * 5_000}
    assert input_limit.estimate_tokens(body) > 9_000


def test_thinking_signatures_are_not_counted():
    body = {"messages": [{"role": "assistant", "content": [{"type": "thinking", "thinking": "", "signature": "A" * 200_000}]}]}
    assert input_limit.estimate_tokens(body) < 20


def _user_key(client, admin_headers, limit):
    user = client.post("/api/v1/users", headers=admin_headers, json={"name": "limited", "max_input_tokens": limit}).json()["user"]
    assert user["max_input_tokens"] == limit
    secret = client.post(f"/api/v1/users/{user['id']}/keys", headers=admin_headers, json={"label": "k"}).json()["secret"]
    return user, {"Authorization": f"Bearer {secret}"}


def _payload(words: int) -> dict:
    return {"model": "claude-opus-5-6", "max_tokens": 16, "messages": [{"role": "user", "content": "word " * words}]}


def test_oversized_requests_are_rejected_with_the_message_claude_code_compacts_on(client, admin_headers):
    _, headers = _user_key(client, admin_headers, 500)
    response = client.post("/api/v1/messages", headers=headers, json=_payload(2_000))
    assert response.status_code == 400, response.text
    assert response.json()["error"]["type"] == "invalid_request_error"
    assert response.json()["error"]["message"].startswith("prompt is too long:")
    unreadable = client.post("/api/v1/messages", headers=headers, content=b"\x1f\x8bnot json")
    assert unreadable.status_code == 400


def test_token_counting_stays_available_and_zero_clears_the_limit(client, admin_headers):
    user, headers = _user_key(client, admin_headers, 500)
    assert client.post("/api/v1/messages/count_tokens", headers=headers, json=_payload(2_000)).status_code != 400
    cleared = client.put(f"/api/v1/users/{user['id']}", headers=admin_headers, json={"max_input_tokens": 0})
    assert cleared.json()["user"]["max_input_tokens"] is None
    # No account is connected, so an admitted request ends in the pool's error, not a 400.
    assert client.post("/api/v1/messages", headers=headers, json=_payload(2_000)).status_code != 400
