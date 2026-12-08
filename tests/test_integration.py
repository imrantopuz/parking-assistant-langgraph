"""Integration tests of the whole system (Stage 4): chat → conversation graph → reservation workflow paused at
the approval node → administrator decision → MCP server writes the reservations file → the user is told.

Everything is real except the LLM and the SMTP server: FastAPI app, both LangGraph graphs with the SQLite
checkpointer, the admin agent, and the MCP server on a local port."""
import pytest
from fastapi.testclient import TestClient

from parkwise.config import get_settings
from parkwise.graph.agent import thread
from tests.conftest import MCP_TOKEN, ROOT
from tests.fakes import RecordingChatModel, RecordingMailer, ScriptedToolModel

ADMIN = {"X-Admin-Token": "secret"}
BOOKING = ["Book a day pass in 3 days", "Ali Veli", "34 KLM 482", "yes"]


@pytest.fixture
def system(db_path, monkeypatch, mcp_server, mcp_settings):
    """Returns a function that starts the app (again) with the same database, checkpoints and MCP server."""
    env = {"VECTOR_BACKEND": "memory", "EMBEDDINGS_PROVIDER": "hashing", "DB_PATH": str(db_path),
           "DOCS_DIR": str(ROOT / "data" / "static"), "CLOCK_OVERRIDE": "2026-11-16T12:00", "ADMIN_TOKEN": "secret",
           "LLM_PROVIDER": "ollama", "MCP_URL": mcp_server.url, "MCP_TOKEN": MCP_TOKEN}
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    mailer, llm = RecordingMailer(), {"model": RecordingChatModel(reply="Fake answer")}
    monkeypatch.setattr("parkwise.api.main.get_mailer", lambda s: mailer)
    monkeypatch.setattr("parkwise.api.main.get_chat_model", lambda provider, s: llm["model"])

    def start():
        get_settings.cache_clear()
        from parkwise.api.main import app

        client = TestClient(app)
        client.__enter__()
        client.app.state.core.background_delivery = False
        client.mailer, client.llm, client.ledger = mailer, llm, mcp_settings.mcp_ledger_path
        return client

    clients = []
    yield lambda: clients.append(start()) or clients[-1]
    for c in clients:
        c.__exit__(None, None, None)
    get_settings.cache_clear()


def say(client, session, *messages):
    for m in messages:
        body = client.post("/chat", json={"session_id": session, "message": m}).json()
    return body


def test_email_link_approval_runs_the_whole_pipeline(system):
    app = system()
    created = say(app, "u1", *BOOKING)["booking_created"]
    ref = created["reference"]
    assert app.get(f"/admin/approvals/{ref}/workflow", headers=ADMIN).json()["waiting_at"] == "await_decision"
    token = app.mailer.sent[-1].text.split("token=")[1].split()[0]
    page = app.post(f"/admin/approvals/{ref}/review", data={"token": token, "action": "approve"}).text
    assert "Recorded in the reservations file" in page
    assert "Ali Veli | 34 KLM 482 |" in app.ledger.read_text()
    body = say(app, "u1", "What happens now?")
    assert "Good news" in body["notifications"][0]
    assert "Good news" in app.llm["model"].last_prompt  # the decision is part of the conversation's history


def test_admin_assistant_refusal_skips_the_mcp_server(system):
    app = system()
    ref = say(app, "u2", *BOOKING)["booking_created"]["reference"]
    answer = app.post("/admin/agent", headers=ADMIN, json={"session_id": "adm",
                                                            "message": f"refuse {ref} because of a private event"})
    assert "refused" in answer.json()["answer"]
    assert ref not in app.ledger.read_text() if app.ledger.exists() else True
    assert "private event" in app.get("/chat/u2/notifications").json()["notifications"][0]
    snap = app.get(f"/admin/approvals/{ref}/workflow", headers=ADMIN).json()
    assert snap["state"]["status"] == "refused" and snap["state"]["decision"]["decided_by"] == "admin_agent"


def test_paused_workflows_and_chat_history_survive_a_restart(system):
    first = system()
    ref = say(first, "u3", *BOOKING)["booking_created"]["reference"]
    first.__exit__(None, None, None)
    second = system()  # new process state, same SQLite files
    core = second.app.state.core
    assert core.workflow.position(ref) == "await_decision"
    assert len(core._history.get_state(thread("u3")).values["messages"]) == 8
    r = second.post(f"/admin/approvals/{ref}/decision", headers=ADMIN, json={"action": "approve"})
    assert r.status_code == 200 and "Ali Veli" in second.ledger.read_text()


def test_mcp_outage_is_retried_by_the_sweep(system, mcp_settings):
    from parkwise.hitl.recorder import McpRecorder

    app = system()
    core = app.app.state.core
    working = core.admin_agent.recorder
    core.admin_agent.recorder = McpRecorder("http://127.0.0.1:9/mcp", MCP_TOKEN, timeout_s=2)
    ref = say(app, "u4", *BOOKING)["booking_created"]["reference"]
    r = app.post(f"/admin/approvals/{ref}/decision", headers=ADMIN, json={"action": "approve"}).json()
    assert "retried automatically" in r["message"] and core.workflow.position(ref) == "await_retry"
    core.admin_agent.recorder = working
    core.workflow.sweep()
    assert core.workflow.position(ref) == "done" and "Ali Veli" in app.ledger.read_text()


def test_tool_calling_agent_starts_a_booking_that_does_not_pause_the_chat(system):
    app = system()
    app.llm["model"] = ScriptedToolModel(script=[[("start_booking", {"kind": "day_pass"})],
                                                 [("search_documents", {"query": "camper van"})],
                                                 "You can keep chatting."])
    body = say(app, "u5", "I want to reserve a pass for the day after tomorrow")
    assert body["route_source"] == "agent" and body["tools_used"] == ["start_booking"]
    body = say(app, "u5", "Ali Veli", "34 KLM 482", "yes")
    ref = body["booking_created"]["reference"]
    core = app.app.state.core
    # the workflow thread waits for the administrator; the chat thread is not paused by that interrupt
    assert core.workflow.position(ref) == "await_decision"
    assert core._history.get_state(thread("u5")).next == ()
    assert say(app, "u5", "Where can I park a camper van?")["answer"] == "You can keep chatting."
