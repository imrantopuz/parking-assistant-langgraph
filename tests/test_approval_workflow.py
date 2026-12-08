"""The reservation workflow graph: interrupt() at the approval node, resumed by the administrator's decision."""
import sqlite3
from datetime import timedelta

import pytest
from langgraph.checkpoint.sqlite import SqliteSaver

from parkwise.graph.approval import ApprovalWorkflow
from parkwise.hitl.messages import AdminDecision
from parkwise.hitl.recorder import McpRecorder
from tests.conftest import MCP_TOKEN


def created(repo, plate="34 KLM 482", day="2026-11-19"):
    from datetime import date

    res = repo.create_day_pass("Ayşe", "Demir", plate, date.fromisoformat(day))
    return {"kind": "day_pass", "id": res["id"], "reference": f"DP-{res['id']:06d}"}


@pytest.fixture
def wf(hitl):
    return ApprovalWorkflow(hitl.agent)


def test_a_new_reservation_pauses_at_the_approval_node(wf, hitl):
    out = wf.start(created(hitl.repo), "chat-1")
    assert out["status"] == "pending" and wf.position(out["reference"]) == "await_decision"
    snap = wf.snapshot(out["reference"])
    assert snap["interrupt"]["waiting_for"] == "administrator" and hitl.mailer.sent  # e-mail went out


def test_approval_resumes_the_thread_notifies_and_ends(wf, hitl):
    ref = wf.start(created(hitl.repo), "chat-1")["reference"]
    result = wf.decide(AdminDecision(reference=ref, action="approve", decided_by="admin_page"))
    assert result.ok and "approved" in result.message and wf.position(ref) == "done"
    note = hitl.store.pop_notifications("chat-1")[0]["message"]
    assert "Good news" in note and "/pay/day_pass/" in note
    assert hitl.store.get(ref)["reservation"]["status"] == "awaiting_payment"


def test_refusal_skips_the_recording_node(wf, hitl):
    ref = wf.start(created(hitl.repo), "chat-1")["reference"]
    wf.decide(AdminDecision(reference=ref, action="refuse", reason="event in the car park"))
    snap = wf.snapshot(ref)
    assert snap["state"]["status"] == "refused" and snap["state"].get("record_status") is None
    assert "event in the car park" in hitl.store.pop_notifications("chat-1")[0]["message"]


def test_a_second_decision_changes_nothing(wf, hitl):
    ref = wf.start(created(hitl.repo), "chat-1")["reference"]
    wf.decide(AdminDecision(reference=ref, action="approve"))
    again = wf.decide(AdminDecision(reference=ref, action="refuse", reason="x"))
    assert not again.ok and "already approved" in again.message
    assert hitl.store.get(ref)["status"] == "approved" and len(hitl.store.pop_notifications("chat-1")) == 1


def test_the_admin_assistant_and_the_timeout_go_through_the_graph(wf, hitl):
    ref = wf.start(created(hitl.repo), "chat-1")["reference"]
    assert "approved" in hitl.agent.chat("admin", f"approve {ref}") and wf.position(ref) == "done"
    late = wf.start(created(hitl.repo, plate="06 AB 1234", day="2026-11-18"), "chat-2")["reference"]
    real_now = hitl.store.now
    hitl.store.now = lambda: real_now() + timedelta(hours=5)
    wf.sweep()
    assert wf.snapshot(late)["state"]["status"] == "expired" and wf.position(late) == "done"


def test_requests_without_a_thread_use_the_stage3_path(wf, hitl):
    from tests.conftest import book_day_pass

    _, req = book_day_pass(hitl.repo, plate="35 XY 777", day="2026-11-18")
    hitl.agent.escalate(req)  # registered before Stage 4: no workflow thread
    assert wf.position(req.reference) is None
    assert wf.decide(AdminDecision(reference=req.reference, action="approve")).ok


def test_recording_through_a_real_mcp_server(hitl, mcp_server, mcp_settings):
    hitl.agent.recorder = McpRecorder(mcp_server.url, MCP_TOKEN)
    wf = ApprovalWorkflow(hitl.agent)
    ref = wf.start(created(hitl.repo), "chat-1")["reference"]
    result = wf.decide(AdminDecision(reference=ref, action="approve"))
    assert "Recorded in the reservations file" in result.message
    assert wf.snapshot(ref)["state"]["record_status"] == "written"
    assert "Ayşe Demir | 34 KLM 482" in mcp_settings.mcp_ledger_path.read_text()


def test_mcp_down_pauses_at_await_retry_and_the_sweep_finishes_it(hitl, mcp_server):
    hitl.agent.recorder = McpRecorder("http://127.0.0.1:9/mcp", MCP_TOKEN, timeout_s=2)
    wf = ApprovalWorkflow(hitl.agent)
    ref = wf.start(created(hitl.repo), "chat-1")["reference"]
    result = wf.decide(AdminDecision(reference=ref, action="approve"))
    assert "retried automatically" in result.message and wf.position(ref) == "await_retry"
    assert hitl.store.pop_notifications("chat-1")  # the user is not kept waiting for the MCP server
    hitl.agent.recorder = McpRecorder(mcp_server.url, MCP_TOKEN)  # the server is back
    assert wf.retry_records() == {ref: "written"} and wf.position(ref) == "done"


def test_a_paused_thread_survives_a_restart_with_the_sqlite_checkpointer(hitl, tmp_path):
    path = tmp_path / "checkpoints.sqlite"
    first = ApprovalWorkflow(hitl.agent, SqliteSaver(sqlite3.connect(path, check_same_thread=False)))
    ref = first.start(created(hitl.repo), "chat-1")["reference"]
    # a new process: new workflow object, new connection, same file
    second = ApprovalWorkflow(hitl.agent, SqliteSaver(sqlite3.connect(path, check_same_thread=False)))
    assert second.position(ref) == "await_decision"
    assert second.decide(AdminDecision(reference=ref, action="approve")).ok and second.position(ref) == "done"
