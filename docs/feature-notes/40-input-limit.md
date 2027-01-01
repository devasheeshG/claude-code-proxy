# Per-request input limit

Each preset and user policy has `max_input_tokens` (**Max input tokens per request** in the dashboard). Empty or `0` means no limit. It follows preset inheritance like other policy fields.

## Enforcement

The proxy estimates the input tokens of every `/v1/messages` request before choosing an account or API fallback, and refuses larger ones with HTTP 400:

`prompt is too long: N tokens > LIMIT maximum`, which Claude Code answers by compacting. `/v1/messages/count_tokens` is not limited.

The estimate is a local `o200k_base` tokenizer count multiplied by 1.55 to match Claude's tokenizer plus an allowance for images and PDFs. Replayed reasoning blobs are left out. Measured against billed usage it is usually within 7%, so leave that much headroom when a limit matters.

Existing users and presets start without a limit.

A rejected request appears on the Events page as `request.rejected` with the estimate and the limit.
