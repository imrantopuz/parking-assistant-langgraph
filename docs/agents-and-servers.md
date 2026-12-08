# Agent and server logic

Three agents and one server work together. The two LangGraph graphs that connect them are described in
[architecture.md](architecture.md).

| Component | Type | Uses an LLM for | Never lets the LLM |
|---|---|---|---|
| Router agent (agent 1, conversation graph) | LangGraph node, tool-calling | choosing tools, phrasing the answer | compute a price, see booking data, answer without a tool |
| Booking form (conversation graph) | code | nothing | — |
| Admin agent (agent 2) | LangChain LCEL chains | a short note for the administrator, reading free-text replies | decide alone (an LLM reading needs the administrator's "yes") |
| Reservation workflow | LangGraph graph | nothing | — |
| MCP server | FastAPI + FastMCP | nothing | — |

## 1. Router agent (`graph/agent.py`, `graph/tools.py`)

The LLM gets the conversation (last 3 turns), the masked user message and four tools:

| Tool | Arguments (from the LLM) | Returns | Computed from |
|---|---|---|---|
| `search_documents` | `query` (masked again before the search) | document chunks + core rules from SQL | Weaviate hybrid search |
| `get_prices` | — | exact QUOTE (total and items), tariffs, limits, opening hours | `facts.build_facts()` on the **user's message** |
| `check_availability` | — | free spaces / chargers / day passes for the time asked | `facts.availability_facts(force=True)` on the user's message |
| `start_booking` | `kind`: `day_pass` / `charging` / `unknown` | hands over to the booking form | — |

The price and availability tools take no arguments on purpose: dates, durations and the vehicle are parsed by
code from what the user wrote, so a paraphrase by the LLM cannot change a number.

**Loop.** `router_agent` → `tools` → `router_agent` … at most **3 tool rounds** (`max_agent_steps`), then
`respond` answers from what was collected. `start_booking` ends the loop and opens the form with the kind already
filled in. While a booking is open, a question ending in "?" goes to the agent (answered, with a reminder of the
open form) and `start_booking` is refused with a tool message.

**Safety net** (`rule_router`, the Stage 1 rules: 100% on the 51 routing questions, ~0 ms):

| Situation | What happens |
|---|---|
| The model cannot call tools (`bind_tools` not implemented) or `ROUTER_MODE=rules` | rules route every turn |
| The LLM call fails (down, quota, timeout) | rules route this turn; `llm_error` reports it |
| The agent answers without calling a tool | the answer is dropped (ungrounded); rules route this turn |

**After the answer** (`finalize`): if `get_prices` produced a quote, the reply must contain its total, otherwise
the billing system's own text replaces it (`price_check = corrected`). The API returns `route_source`
(`agent` / `rules` / `booking_form` / `guard`) and `tools_used` for every turn; the evaluation reports the agent's
routing accuracy and how often the safety net routed.

## 2. Booking form (`graph/booking.py`)

Deterministic slot filling: name, surname, Turkish plate, date (and for charging: start time, 30/60 minutes,
after-charge action). Each value is parsed and validated in code (`extract.py`): dates in the past or beyond the
horizon, sold-out days, busy chargers and invalid plates are rejected with a reason. "yes" creates the reservation
as `pending_approval` — it holds its place — and calls `escalate`, which starts the reservation workflow.

## 3. Admin agent (`hitl/admin_agent.py`)

| Chain / method | Steps |
|---|---|
| `escalation` (LCEL) | `collect_checks` (SQL: passes left, free chargers, plate history, subscriber) → `assess` (LLM note, rule fallback, sees no names or plates) → `render_email` (text + HTML, signed link) → `send_email` (SMTP) |
| `apply_decision` | validates the reference, masks other people's data in the reason, one transaction while pending, writes the user's text (approved + payment link / refused + reason / expired) |
| `record` | MCP call through `McpRecorder`; `pending` on connection errors, `failed` after 20 attempts |
| `chat` / `interpret` | rules first (`approve DP-…`, `refuse … because …`, `list`, `show`); free text → LLM returns JSON naming a pending request → "Shall I do it? (yes / no)" |
| `decision_handler` | set by the workflow to `ApprovalWorkflow.decide`, so the assistant and the timeout resume the graph |

## 4. Reservation workflow (`graph/approval.py`)

| Method | Called by | Does |
|---|---|---|
| `start(created, session)` | booking node | runs the new thread until `await_decision` (in an empty context, so it is not a subgraph of the chat) |
| `decide(decision)` | all four decision paths + timeout | resumes with `Command(resume=decision)`; if the thread is past the approval node it changes nothing and reports the current status; without a thread (pre-Stage 4) it uses `AdminAgent.decide` |
| `retry_records()` | background sweep (every 60 s) | resumes threads waiting at `await_retry` |
| `snapshot(ref)` | `GET /admin/approvals/{ref}/workflow` | node it waits at, interrupt payload, saved state, checkpoint id |

Idempotency: a second decision on the same request returns *already approved* (HTTP 409); two decisions at the same
moment are serialised by a per-reference lock and the store's `BEGIN IMMEDIATE` transaction (load-tested: exactly
one 200 and one 409 per request).

## 5. MCP server (`mcp_server/`)

FastMCP (official MCP Python SDK) over **Streamable HTTP**, mounted in FastAPI, own container.

| Tool | Annotations | Behaviour |
|---|---|---|
| `record_confirmed_reservation(reference, kind, name, car_plate, start, end?, approved_at)` | `idempotentHint` | validates every field, file lock, append, flush + fsync; a known reference returns `duplicate` |
| `get_recorded_reservation(reference)` | `readOnlyHint` | the recorded line, or `found: false` |

Security: bearer token (constant-time compare), 429 after 10 wrong tokens per address and minute, Host header
allow-list (DNS rebinding), 64 KB body limit, port bound to 127.0.0.1, non-root read-only container. The admin
agent is its only client (`hitl/recorder.py`, `langchain-mcp-adapters`).

## Communication between components

| From → to | Message | Transport |
|---|---|---|
| UI → API | `ChatRequest` / admin calls | HTTP (FastAPI) |
| Conversation graph → reservation workflow | `start(created, session_id)` | in-process call, new thread in the checkpointer |
| Workflow → admin agent | `ApprovalRequest`, `AdminDecision` (pydantic) | in-process |
| Administrator → workflow | `AdminDecision` → `Command(resume=…)` | e-mail link / admin page / assistant / REST |
| Workflow → user | `UserNotification` text | `notifications` table → `/chat` and polling; added to the chat thread's history |
| Workflow → MCP server | `tools/call record_confirmed_reservation` | MCP Streamable HTTP + bearer token |
