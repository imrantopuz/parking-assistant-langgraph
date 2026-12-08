# Architecture (Stage 4)

ParkWise Central is orchestrated by **two LangGraph graphs** that share one **SQLite checkpointer**:

| Graph | Thread | Lives for | Pauses |
|---|---|---|---|
| **Conversation graph** (`graph/agent.py`) | one per chat session (`thread_id = session id`) | one turn per invocation; history and an unfinished booking are kept between turns | never |
| **Reservation workflow** (`graph/approval.py`) | one per reservation (`thread_id = reservation:DP-000123`) | from the booking confirmation until the reservation is recorded, refused or expired | at `await_decision` (administrator) and `await_retry` (MCP server down) |

They are separate threads on purpose: a paused approval must not pause the user's chat. The user keeps asking
questions while the administrator decides, and a decision days later still finds the reservation's thread.

## System overview

```mermaid
flowchart LR
    U[User] --> UI[Streamlit UI :8501]
    H[Administrator] --> UI2[Administrator page]
    H --> MP[Mailpit :8025<br/>e-mail with signed link]
    UI --> API[FastAPI :8000]
    UI2 --> API
    MP --> API
    subgraph API_box [API process]
      API --> CG[Conversation graph<br/>LangGraph]
      CG -->|booking confirmed| WF[Reservation workflow<br/>LangGraph]
      API -->|decision: Command resume| WF
      WF --> AA[Admin agent<br/>LangChain LCEL]
      CG --- CP[(SQLite checkpointer<br/>checkpoints.sqlite)]
      WF --- CP
    end
    CG --> W[(Weaviate<br/>72 chunks)]
    CG --> DB[(SQLite<br/>prices, rules, live occupancy,<br/>reservations, approvals)]
    CG --> LLM{LLM: Ollama qwen2.5:3b<br/>/ Gemini / OpenAI}
    AA --> DB
    AA --> MP
    WF -->|MCP tools/call, bearer token| MCP[MCP server :8100<br/>FastAPI + FastMCP]
    MCP --> F[(reservations.txt)]
```

## Conversation graph

Drawn by LangGraph from the compiled graph (`GET /graphs` shows the same picture live):

```mermaid
graph TD;
	__start__([start]):::first
	__start__ --> input_guard;
	input_guard -.->|blocked| output_guard;
	input_guard -.->|booking in progress| booking;
	input_guard -.-> router_agent;
	router_agent -.->|tool calls| tools;
	router_agent -.->|final answer| finalize;
	router_agent -.->|no tool LLM, LLM error, no tool used| rule_router;
	tools -.-> router_agent;
	tools -.->|start_booking| booking;
	tools -.->|step budget used| respond;
	rule_router -.-> respond;
	rule_router -.-> booking;
	respond --> finalize;
	finalize --> output_guard;
	booking --> output_guard;
	output_guard --> __end__([end]):::last;
	classDef first fill-opacity:0
	classDef last fill:#bfb6fc
```

| Node | Kind | What it does |
|---|---|---|
| `input_guard` | code (Presidio + rules) | Masks PII, blocks card numbers / IBANs / injection, resets per-turn fields |
| `router_agent` | **LLM, tool calling** | Chooses tools (`search_documents`, `get_prices`, `check_availability`, `start_booking`), then answers from their results. At most 3 tool rounds |
| `tools` | code | Runs the chosen tools: Weaviate search and SQL facts for the **user's own message**; collects context, facts and sources |
| `rule_router` | code (Stage 1 rules) | Safety net: routes and picks the tools when the LLM cannot call tools, fails, or answers without any tool |
| `respond` | LLM, plain call | Answers from CONTEXT + FACTS (rule path, or the agent ran out of steps) |
| `booking` | code | Slot-filling form; no booking data is sent to an LLM. On "yes" it creates the reservation (`pending_approval`) and starts the reservation workflow |
| `finalize` | code | Fallback answer, **price check** (a reply without the computed total is replaced), reminder of an open booking, intent from the tools used |
| `output_guard` | code | Masks PII in the answer, appends the turn to the history |

**State** (`ChatState`): `messages` (history, `add_messages` reducer) and `booking` persist between turns; the rest
is reset by `input_guard`. `scratch` holds the agent's tool calls and results for the current turn only, so the
history the LLM sees stays short.

## Reservation workflow

```mermaid
graph TD;
	__start__([start]):::first
	__start__ --> escalate;
	escalate --> await_decision;
	await_decision -->|"interrupt() ... Command(resume=decision)"| apply_decision;
	apply_decision -.->|conflict| __end__([end]):::last;
	apply_decision -.-> notify_user;
	notify_user -.->|refused / expired| __end__;
	notify_user -.->|approved| record;
	record -.->|written / duplicate / failed| __end__;
	record -.->|MCP down| await_retry;
	await_retry -->|"interrupt() ... sweep resumes"| record;
	classDef first fill-opacity:0
	classDef last fill:#bfb6fc
```

| Node | What it does |
|---|---|
| `escalate` | The admin agent registers the request (signed token, only its hash stored) and e-mails the administrator with SQL checks and an LLM note |
| `await_decision` | `interrupt()`: the thread stops; its state is in the checkpointer. Resumed with `Command(resume=AdminDecision)` |
| `apply_decision` | Request + reservation updated in **one transaction, only while pending**; the user's text is written by code |
| `notify_user` | Stores the notification for the chat session (delivered by polling and with the next answer, added to the history) |
| `record` | Calls the MCP tool `record_confirmed_reservation` through `langchain-mcp-adapters` |
| `await_retry` | `interrupt()` while the MCP server is unreachable; the background sweep resumes it every minute (up to 20 attempts) |

**Who resumes the thread** — every path ends in `ApprovalWorkflow.decide()`:

| Path | Entry point |
|---|---|
| E-mail link | `POST /admin/approvals/{ref}/review` (token from the e-mail) |
| Administrator page / REST API | `POST /admin/approvals/{ref}/decision` (admin token) |
| Admin assistant chat | `AdminAgent.chat()` → `decision_handler` = `ApprovalWorkflow.decide` |
| Timeout (240 min) | background sweep → `AdminAgent.expire_stale()` → `decision_handler` |

A per-reference lock serialises resumes in the process; the store's transaction is the guard across processes.
Requests created before Stage 4 have no thread; `decide()` then uses the Stage 3 path (`AdminAgent.decide`).

## End-to-end sequence

```mermaid
sequenceDiagram
    actor U as User
    participant C as Conversation graph
    participant W as Reservation workflow
    participant A as Admin agent
    actor H as Administrator
    participant M as MCP server
    U->>C: "Book a day pass for Friday"
    C->>C: router_agent → start_booking → booking form
    U->>C: name, plate, "yes"
    C->>W: start(reservation, session)
    W->>A: escalate (e-mail with signed link)
    W-->>W: await_decision ⏸ (checkpoint saved)
    C-->>U: "Sent for approval, reference DP-000678"
    U->>C: "Where do I enter?" (chat continues)
    H->>W: approve (link / page / assistant / API) = Command(resume)
    W->>A: apply_decision (transaction)
    W->>C: notify_user (payment link)
    W->>M: record_confirmed_reservation
    M-->>W: written
    C-->>U: 🔔 approved + payment link
```

## Data stores

| Store | Content |
|---|---|
| Weaviate | 13 policy documents, 72 chunks, hybrid search (vector + BM25), PII masked before embedding |
| SQLite `parking.db` | Tariffs, rules, spaces, live occupancy, subscribers, reservations, approval requests, notifications |
| SQLite `checkpoints.sqlite` | LangGraph checkpoints: chat histories and unfinished bookings, paused reservation workflows |
| Phoenix (`parkwise-phoenix-data`) | OpenTelemetry traces of every component, personal data removed ([observability.md](observability.md)) |
| `reservations.txt` (MCP volume) | `Name \| Car Number \| Reservation Period \| Approval Time`, one line per approved reservation |

## Design decisions

- **Tool-calling router agent with a rule safety net.** The LLM decides which sources it needs and can combine
  them (documents + live availability). Code keeps everything that must be exact: tools compute numbers from SQL
  for the user's own message (not from the LLM's paraphrase), the price check overrides a wrong total, and an answer
  that used no tool is never sent: the rules route that turn instead. `ROUTER_MODE=rules` switches the agent off.
- **interrupt() + checkpointer for the human in the loop.** The approval is a real node of the graph; waiting
  costs nothing (no thread, no process), survives restarts and can be inspected (`GET /admin/approvals/{ref}/workflow`).
- **Two graphs instead of one.** A subgraph interrupt would pause its parent; the reservation runs in its own
  thread (started in an empty context, so LangGraph does not attach it to the conversation run).
- **Recording is a node, not an LLM decision.** Whether and what to write is fixed by code; the MCP server validates
  again and writes each reference once.
