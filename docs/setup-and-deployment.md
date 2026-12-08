# Setup and deployment

Target machine: MacBook (Apple Silicon, 16 GB), Rancher Desktop for containers, Ollama native, Jenkins native.
The README has the full first-time setup; this page is the short operational guide for Stage 4.

## 1. Local development (no Terraform)

```bash
make setup
cp .env.example .env
make weaviate
make mailpit
make mcp
make seed
make ingest
make api
make ui
```

Set in `.env`: `MCP_TOKEN` (at least 16 characters, e.g. `openssl rand -hex 24`), `MCP_URL=http://localhost:8100/mcp`,
`SMTP_HOST=localhost`, `ADMIN_TOKEN`, and an API key if you use Gemini or OpenAI.

| What | Where |
|---|---|
| Chat UI | http://localhost:8501 |
| Administrator page | http://localhost:8501/Administrator |
| Administrator's mailbox | http://localhost:8025 |
| API docs | http://localhost:8000/docs |
| Both LangGraph graphs (live diagram) | http://localhost:8000/graphs |
| Traces (Phoenix) | http://localhost:6006 (`make phoenix` locally, `OBSERVABILITY=phoenix`) |
| A reservation's workflow thread | `curl -H "X-Admin-Token: $ADMIN_TOKEN" localhost:8000/admin/approvals/DP-000678/workflow` |

## 2. Docker + Terraform

```bash
make deploy TAG=dev
make smoke
```

Containers: Weaviate, Mailpit, MCP server, API, UI on the `parkwise` network; ports bound to 127.0.0.1.

| Volume | Holds |
|---|---|
| `parkwise-app-state` (`/app/state` in the API) | `parking.db` and, new in Stage 4, `checkpoints.sqlite` (chat sessions, paused approvals) |
| `parkwise-mcp-data` (`/app/state` in the MCP server) | `reservations.txt` and its `.refs` side file |
| `parkwise-weaviate-data` | the vector index |
| `parkwise-phoenix-data` | Phoenix traces (Stage 4 observability) |

Because the checkpoints are on a volume, a redeploy (new image) keeps every chat history and every reservation
waiting for the administrator; the decision resumes the thread in the new container.

Terraform variables new in Stage 4: `router_mode` (`agent` default, or `rules`), `observability` (`phoenix`
default, or `off`), `phoenix_image`, `phoenix_port`. See [observability.md](observability.md).

## 3. Jenkins pipeline

| Stage | Branches | What |
|---|---|---|
| Setup, Lint | all | venv, `ruff check src tests ui scripts` |
| Unit tests | all | `pytest` without the integration files → `reports/junit-unit.xml` |
| **Integration tests** | all | `tests/test_integration.py` + `tests/test_load_components.py` → `reports/junit-integration.xml` |
| Build images, Container check | all | images tagged with the commit; new API image + throwaway Weaviate + MCP server, booking approved and found in the file |
| Deploy (Terraform) | main | `terraform apply -var router_mode=$ROUTER_MODE …` |
| Smoke test | main | health, Phoenix received traces, `/graphs`, booking, guardrail, RAG, approval flow incl. the workflow thread at `await_decision`, MCP checks |
| **Load tests** | main | `loadtest.py chat` / `admin` / `mcp` with thresholds → `reports/load/*.json` |
| Evaluation | main | offline metrics |
| End-to-end evaluation | main, `RUN_E2E_EVAL` | answers, judge, **router agent accuracy**; fails if every provider was skipped |

Build parameters: `LLM_PROVIDER`, **`ROUTER_MODE`**, **`OBSERVABILITY`**, `RUN_E2E_EVAL`, `E2E_PROVIDERS`, `OPENAI_MODEL`, `E2E_JUDGE`.
Credentials (unchanged from Stage 3): `github-token`, `gemini-api-key`, `openai-api-key`, `parkwise-admin-token`,
`parkwise-mcp-token`.

## 4. Operations

| Task | How |
|---|---|
| Debug one answer or one reservation | Phoenix → session = chat session id or `reservation:DP-…` ([observability.md](observability.md)) |
| See where a reservation is | `GET /admin/approvals/{ref}/workflow` (`waiting_at`: `await_decision`, `await_retry` or `null` when done) |
| Requests waiting for the administrator | Administrator page, `GET /admin/approvals?status=pending`, or `list` in the admin assistant |
| MCP server was down | Nothing to do: threads wait at `await_retry`, the sweep resumes them every 60 s (`RECORD_RETRY_S`) |
| Switch the router off (e.g. a model that calls tools badly) | `ROUTER_MODE=rules` (Jenkins parameter / Terraform variable / `.env`) |
| Reset all chat sessions | stop the API, delete `checkpoints.sqlite` (paused approvals then fall back to the Stage 3 decision path) |
| Back up | copy `parking.db`, `checkpoints.sqlite` and `reservations.txt` (+ `.refs`) while the containers are stopped |

## 5. Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `route_source` is always `rules` | the model cannot call tools, the LLM is unreachable (`llm_error`), or `ROUTER_MODE=rules` |
| Approved, but "could not be updated yet" | MCP server down or wrong `MCP_TOKEN`; the thread waits at `await_retry` and finishes when it is back |
| `409` on a decision | already decided (by another path, or the timeout) |
| E2E stage fails "every provider was skipped" | no LLM reachable or invalid API keys; see `reports/eval-e2e/results.json` |
| Inspector 401 / 429 | add `Authorization: Bearer <MCP_TOKEN>` under Custom Headers; wait a minute after 10 wrong tokens |
