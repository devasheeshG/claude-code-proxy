# Model catalog

This note documents the model catalog behavior in the Claude Code Proxy. It is intentionally small so operators and contributors can find one decision without searching the entire README.

## Operational contract

- Keep the behavior observable in structured logs and the dashboard when it affects a live request.
- Preserve UTC storage, explicit error codes, and the existing authentication and redaction rules.
- Prefer the shared implementation and serializer so the overview, events, and API views cannot drift.

## Verification

Run the focused backend test for this area, then the full Claude Code backend suite and frontend checks before deployment. During a rollout, verify both the health endpoint and the promoted slot.

See the corresponding source module, tests, and deployment guide in this repository for the current implementation details.

## November 21, 2026 model update

The default catalog adds `claude-fable-5-2`, `claude-sonnet-5-5`, `claude-haiku-5-5`, and `claude-mythos-5-2`. Opus 5.5 was already supported. Dashboard selectors and user model policies consume the shared catalog. Explicit `ALLOWED_MODELS` settings and existing user restrictions remain authoritative.

Mythos 5.2 requires Anthropic verification/access. Listing it does not grant that access. Requests retain the exact model and adaptive-thinking parameters. There are currently no authenticated Claude accounts in the production pool, so routing is verified using mocked upstream responses, not live Claude inference.

API-equivalent pricing includes the new cache rates and Haiku 5.5's higher rates when the entire prompt (including cache hits and writes) exceeds 100,000 tokens.

Sources: [Claude models](https://platform.claude.com/docs/en/models/overview), [Mythos access](https://platform.claude.com/docs/en/models/mythos-5-2/overview), [pricing](https://platform.claude.com/docs/en/about-claude/pricing).
