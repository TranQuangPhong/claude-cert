# D3 Telemetry: verified notes

Checked 2026-12-18 against the official docs (links at the end). Lines marked **[run]** were also checked on
2026-12-19 with anthropic 2.20.0 and a mock API, offline.
The exam guide names no attributes: learn the ideas and recognise the main names.

## Who makes which span
| Span | Who | Notes |
|---|---|---|
| `anthropic.messages.create` (CLIENT) | the SDK (since 1.14.0) | only if the app registers a `TracerProvider` |
| `invoke_agent {agent}` (INTERNAL) | your code, or the SDK's tool runner | wraps the whole loop; parent of the rest |
| `execute_tool {tool}` (INTERNAL) | your code, or the tool runner (`anthropic.custom_tool_use {tool}`) | `gen_ai.tool.call.id`; on failure `error.type` + status ERROR |

- `start_as_current_span` makes SDK spans nest under yours. `beta...with_raw_response.create` is traced too **[run]**.
- SDK retries stay in one span (`http.request.resend_count`). Your own retries (`RateLimits`) give one span each **[run]**.
- **A refusal is HTTP 200 and span status OK [run].** Error-rate alerts miss it: alert on
  `anthropic.message.stop_reason`. 2.20.0 does not record the refusal category (2.21.0 does), so set it yourself.
- Don't also install `opentelemetry-instrumentation-genai-anthropic`: you get duplicate spans.
- Agent SDK: emits nothing itself. It runs the Claude Code CLI, which exports (`CLAUDE_CODE_ENABLE_TELEMETRY=1`;
  traces are beta and need `CLAUDE_CODE_ENHANCED_TELEMETRY_BETA=1`). Never use the console exporter there: stdout is
  the SDK's message channel.

## Tokens and cost
- Raw `usage.input_tokens` = only the uncached part. Total input = it + `cache_read_input_tokens` +
  `cache_creation_input_tokens`.
- Span `gen_ai.usage.input_tokens` already includes cache reads and writes. Don't add them again **[run: 50 + 1000 + 200 = 1250]**.
- Don't sum tokens over all spans: agent and model spans can report the same tokens. Filter by operation.
- Traces explain one request. Metrics (counters) give totals that trace sampling doesn't distort. The Usage and Cost
  API (Admin key) gives the billed amounts. Costs from `lab0.cost()`, Claude Code and `total_cost_usd` are estimates.

## Cache: read the signal, then name the cause
| Signal | Meaning |
|---|---|
| `cache_read_input_tokens` > 0 | hit |
| `cache_creation_input_tokens` > 0 | write; normal on the first call and for the new part of a growing conversation |
| writes on every call, reads near 0 | you pay to write and never reuse: the prefix changes, or the entry expires between calls |
| both 0 | not cached, and no error: e.g. under the minimum length (512 tokens on Opus 5.5) |

- `diagnostics: {previous_message_id: ...}` on the request -> `diagnostics.cache_miss_reason` names the first change:
  `model_changed`, `system_changed`, `tools_changed`, `messages_changed`.
- `diagnostics` null + low read = same prefix, so the entry expired or is under the minimum.
- Only on the Claude API and on Google Cloud (Anthropic managed).

## Structured logs
- One JSON event per step: `ticket_id`, `model`, `stop_reason`, `request_id` (`_request_id` in the SDK), token counts.
- OTel log records carry `trace_id` / `span_id`, so a log line leads to its trace.

## Content capture, ZDR, PII
- Off by default everywhere. Opt in with `ANTHROPIC_OPEN_TELEMETRY_TRACES_CONTENT_MODE=content` (SDK, default
  `metadata_only`) or `OTEL_LOG_USER_PROMPTS` / `OTEL_LOG_TOOL_DETAILS` (Claude Code).
- Content mode records a document block only as `{"type": "anthropic_document"}`, without its text **[run 2026-12-20]**.
  So put a version of the documents on the span and keep the text elsewhere.
- **ZDR covers only what Anthropic keeps.** It allows content export. The exported copy follows your backend's
  retention and access rules, and your own privacy duties.
- Not ZDR eligible: Batch API, Files API, code execution, the Console. HIPAA organizations export metadata only.
- If production needs content: store it outside the trace and record a reference (the OTel recommendation).
- Redact in the Collector: `redaction` (allowlist), `attributes` (delete/hash), `filter`, `transform`. A hash of a small
  set of values (like booking numbers) can be reversed.
- **A crash leaks by default [run 2026-12-20].** `start_as_current_span` writes the exception's message and stack trace
  to the span, also in `metadata_only`. Pass `record_exception=False, set_status_on_exception=False` and set only
  `error.type` (see `span()` in labs/lab1_trace.py).
- `user.id` must be opaque. `conversation_id` is exported in both modes: no personal data in it.

## Sampling (for the next items)
- Head: decided at the start, cheap, can't promise to keep the error traces. Tail: decided in the Collector after the
  trace ends, can keep errors and slow traces, but is stateful and harder to run.

## Sources
- Anthropic OTel: https://platform.claude.com/docs/en/manage-claude/opentelemetry (+ `/sdk`, `/api`),
  spans: https://platform.claude.com/docs/en/api/opentelemetry/spans,
  cookbook: https://platform.claude.com/cookbook/observability-opentelemetry-tracing
- Cache: https://platform.claude.com/docs/en/build-with-claude/prompt-caching and `/cache-diagnostics`
- ZDR: https://platform.claude.com/docs/en/manage-claude/api-and-data-retention
- Cost: https://platform.claude.com/docs/en/manage-claude/usage-cost-api
- Claude Code: https://code.claude.com/docs/en/monitoring-usage, Agent SDK: https://code.claude.com/docs/en/agent-sdk/observability
- OTel: https://github.com/open-telemetry/semantic-conventions-genai (status: Development),
  https://opentelemetry.io/docs/concepts/sampling/, https://opentelemetry.io/docs/security/handling-sensitive-data/
