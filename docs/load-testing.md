# Load testing per component

`scripts/loadtest.py` has one scenario per component. Each run prints a JSON summary (throughput, latency mean / p50
/ p95 / max, errors) and fails (exit 1) when a threshold is missed.

| Component | Command | Measures | Pass criteria |
|---|---|---|---|
| Chatbot dialogue | `loadtest.py chat --users 4 --requests 40 [--provider openai]` | `POST /chat` with 8 kinds of questions from concurrent sessions: router agent, tools, retrieval, LLM, guards; `routed_by` counts agent vs rule safety net | error rate (HTTP error or `llm_error`) ≤ `--max-error-rate` |
| Administrator confirmation | `loadtest.py admin --users 4 --requests 12 --admin-token …` | bookings are created through the chat (setup, not timed); then **each decision is sent twice at the same moment**. Timed: resume of the paused graph, transaction, notification | every request decided **exactly once** (one 200 + one 409); no other errors |
| MCP recording | `loadtest.py mcp --users 8 --requests 200` | concurrent `record_confirmed_reservation` calls through the admin agent's own client; 25% repeat a reference | no errors; one line per unique reference; repeats return `duplicate` |

Safety: the admin scenario **refuses** its test bookings by default (places released, nothing written to the
reservations file; `--approve` only on test deployments). The MCP scenario starts its own MCP server with a
temporary file; pointing it at a real server needs `--mcp-url … --i-know-this-writes`.

The same three scenarios also run in process as tests (`tests/test_load_components.py`, part of the Jenkins
*Integration tests* stage): 8 sessions × 5 turns at once must keep separate histories in the shared SQLite
checkpointer, 6 requests × 2 simultaneous decisions must give exactly 6 × 200 and 6 × 409 and one notification per
user, and 40 MCP calls must leave exactly 30 lines.

## Results

MCP recording, measured in the development container (8 users, 200 calls, own server, 7 Dec 2026):

| Metric | Value |
|---|---|
| Throughput | 23.4 calls/s |
| Latency p50 / p95 / max | 336 / 426 / 575 ms |
| Errors | 0 |
| Written / duplicate / lines in file | 150 / 50 / 150 |

Each call opens a new MCP session (initialize, list tools, call), as the admin agent does; that handshake is most of
the latency. Writes themselves are serialised by the file lock and take a few milliseconds.

Chat and administrator confirmation depend on the LLM and the machine; the Jenkins *Load tests* stage stores them
as `reports/load/chat.json` and `reports/load/admin.json` for every main build. Expected shape on the Mac with
qwen2.5:3b on CPU: the chat is LLM-bound (several seconds per turn, the router agent adds one LLM call per tool
round), the administrator decision is fast because it calls no LLM (graph resume + SQLite + MCP call).
