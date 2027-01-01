# Per-request input limit

Each preset and user policy has `max_input_tokens` (**Max input tokens per request** in the dashboard). Empty or `0` means no limit. It follows preset inheritance like other policy fields, and the user card shows a badge only when a user overrides it.

## Enforcement

The proxy does not count tokens itself. It forwards the request unchanged and reads the input tokens the provider reports, cached tokens included. If that number is over the limit, the request is failed. The provider has already run it, so it is still recorded as usage, and the Events page shows `request.rejected`.

Claude reports input tokens in the first event of a response, so an over-long request is answered with HTTP 400 `prompt is too long: N tokens > LIMIT maximum` before any output reaches the user. Claude Code compacts when it sees this. `/v1/messages/count_tokens` is not limited.
