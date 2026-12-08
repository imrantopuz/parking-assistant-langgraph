# Observability with Arize Phoenix

Every component sends OpenTelemetry traces to a **self-hosted Arize Phoenix** (one container, UI and collector on
http://localhost:6006). Nothing leaves the Mac, and personal data is removed before a span leaves the process.

## Why Phoenix

| | Phoenix (chosen) | LangSmith |
|---|---|---|
| Runs | one container on the Mac, traces on a Docker volume | LangChain's cloud (self-hosting needs an Enterprise license) |
| Cost / limit | free, no trace limit | free tier: 5,000 traces a month, then paid |
| Coverage | OpenTelemetry: LangGraph, LLMs, tools, FastAPI, httpx, the MCP server | LangChain/LangGraph first |
| Fits Terraform + Jenkins | yes: a container and a volume like Mailpit | no (cloud service) |

## What you see

| Phoenix session | Root spans | Children |
|---|---|---|
| a chat session id (e.g. `3f2a…`) | `chat_turn` per user message | `parkwise_turn` (LangGraph) → `input_guard`, `router_agent`, the LLM call (prompt, tool calls, tokens), `tools`, `booking`, `finalize`, `output_guard` |
| `reservation:DP-000678` | `reservation.start`, `reservation.decide`, `reservation.retry_record` | `parkwise_reservation` → `escalate` → admin escalation chain (`collect_checks`, `assess` LLM note, `render_email`, `send_email`), `await_decision`, `apply_decision`, `notify_user`, `record` → MCP tool call → **the MCP server's own spans** (`mcp.record_confirmed_reservation`) in the same trace |
| `admin:<session>` | `admin_assistant` | rule parsing, the LLM reading of free-text replies |

HTTP spans of the API (`POST /chat`, decision endpoints) and of the MCP server are included; `/health` is not.

**Attributes for filtering** (Phoenix filter bar, e.g. `attributes["parkwise.route_source"] == "rules"`):

| Span | Attributes |
|---|---|
| `chat_turn` | `parkwise.intent`, `parkwise.route_source` (agent / rules / booking_form / guard), `parkwise.tools_used`, `parkwise.price_check`, `parkwise.llm_error`, `parkwise.blocked`, `parkwise.booking_created`, `parkwise.total_ms` |
| `reservation.*` | `parkwise.reference`, `parkwise.action`, `parkwise.decided_by`, `parkwise.status`, `parkwise.record_status`, `parkwise.waiting_at`, `parkwise.chat_session` |
| `mcp.*` | `parkwise.reference`, `parkwise.status` / `parkwise.found` |

`reservation.start` carries an OpenTelemetry **link** to the chat turn that confirmed the booking, so you can jump
from the reservation back to the conversation.

Useful questions Phoenix answers now:
- Which turns did the rule safety net route, and what did the agent do there? → filter `route_source == "rules"`, open the LLM span.
- Why was a price replaced? → `price_check == "corrected"`, compare the LLM output with the `get_prices` tool result.
- Where does a slow answer spend its time? → the span waterfall of one `chat_turn` (LLM vs retrieval vs SQL).
- What happened to DP-000678? → session `reservation:DP-000678`: e-mail, decision (who, when), MCP write.

Evaluation runs (`make eval-e2e` with `OBSERVABILITY=phoenix`) go to a separate project, `parkwise-eval`.

## Privacy: what is removed before export

`RedactingExporter` wraps the OTLP exporter (`src/parkwise/observability.py`):

1. **By key** in every JSON value: `user_input` (the raw message), tokens, `allow_values`, and in a person record
   (`surname` / `car_plate` present) the name, surname and plate → `<REDACTED>`.
2. **Known values**: the names and plates found in step 1 are remembered (bounded, in memory) and removed wherever
   else they appear: booking summaries, the administrator's e-mail text.
3. **PII detector**: every other text goes through the chatbot's own Presidio masker (names, phones, e-mails,
   cards, IBANs, Turkish plates); `token=` in URLs and `Bearer` values are cut.

LLM spans contain only what the LLM saw, which is already masked. Verified against Phoenix 22.2 with a full booking
and approval: no name, plate, phone number, MCP token or review token in any of the 91 spans
(`tests/test_observability.py` checks the same in CI). The MCP server's spans hold only the reference and the
status, so its container runs with `OBSERVABILITY_PII_MASK=false` (no Presidio model loaded there).

## Setup

| Where | How |
|---|---|
| Local | `make phoenix`, then in `.env`: `OBSERVABILITY=phoenix`, `PHOENIX_COLLECTOR_ENDPOINT=http://localhost:6006`; restart `make api` (and `make mcp`) |
| Terraform | container `parkwise-phoenix` (image `arizephoenix/phoenix:version-22.2`), volume `parkwise-phoenix-data`, port 127.0.0.1:6006; the API and MCP server get `OBSERVABILITY=${var.observability}` (default `phoenix`) |
| Jenkins | parameter `OBSERVABILITY` (phoenix / off); the smoke test checks `/healthz` and that the `parkwise` project received traces |
| Tests / CI unit stage | tracing off; `tests/test_observability.py` uses an in-memory exporter behind the real redacting exporter |

Settings: `OBSERVABILITY` (off / phoenix), `PHOENIX_COLLECTOR_ENDPOINT`, `PHOENIX_PROJECT` (default `parkwise`),
`OBSERVABILITY_PII_MASK` (default true). With `OBSERVABILITY=off` there is no provider and no exporter; the span
helpers are no-ops.

Authentication: since Phoenix 21 the Docker image turns authentication on by default, so the container is started
with `PHOENIX_ENABLE_AUTH=false` (Terraform variable `phoenix_enable_auth`). It stays local because the port is
published on 127.0.0.1 only. For a shared machine set `phoenix_enable_auth=true`, create a system API key in the
Phoenix UI and give it to the API and MCP server as `PHOENIX_API_KEY` (sent as `Authorization: Bearer`); the smoke
test uses the same variable.
