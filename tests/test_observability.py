"""Observability: traces of every component, with personal data removed before export (Stage 4)."""
import json
from datetime import date

import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from parkwise import observability as obs
from parkwise.config import Settings
from parkwise.graph.agent import ParkingAgent, chat
from parkwise.graph.approval import ApprovalWorkflow
from parkwise.hitl.messages import AdminDecision
from parkwise.hitl.recorder import McpRecorder
from tests.conftest import MCP_TOKEN
from tests.fakes import ScriptedToolModel


@pytest.fixture
def spans():
    """Tracing on for one test, exported to memory through the real redacting exporter."""
    exporter = InMemorySpanExporter()
    provider = obs.setup_tracing(Settings(_env_file=None), "parkwise-test", exporter=exporter)

    def finished():
        provider.force_flush()
        return exporter.get_finished_spans()

    yield finished
    obs.shutdown_tracing()


def text_of(spans) -> str:
    return json.dumps([dict(s.attributes or {}) for s in spans], ensure_ascii=False, default=str)


def test_tracing_is_off_unless_configured():
    assert obs.setup_tracing(Settings(_env_file=None, observability="off"), "x") is None
    with obs.app_span("chat_turn", "s1") as span:  # a no-op span, nothing breaks
        obs.set_attributes(span, intent="static")


def test_redactor_removes_secrets_people_and_known_values():
    r = obs.Redactor(mask=None)
    state = json.dumps({"user_input": "I am Ali Veli", "booking": {"name": "Ali", "surname": "Veli",
                                                                   "car_plate": "34 KLM 482"},
                        "tool_calls": [{"name": "get_prices"}]})
    out = r.redact_text("input.value", state)
    assert "Ali" not in out and "KLM" not in out and '"get_prices"' in out  # a tool's name is kept
    assert r.redact_text("url.full", "/review?token=abc123&x=1") == "/review?token=<REDACTED>&x=1"
    assert r.redact_text("http.request.header.authorization", "Bearer s3cret") == "<REDACTED>"
    assert r.redact_text("session.id", "Ali Veli") == "Ali Veli"  # ids are not text


def test_known_people_are_removed_from_free_text(spans):
    from opentelemetry.sdk.trace import ReadableSpan

    r = obs.Redactor(mask=None)
    record = ReadableSpan("booking", attributes={"input.value": json.dumps({"name": "Ayşe", "surname": "Demir",
                                                                            "car_plate": "06 AB 1234"})})
    r.learn([record])
    assert r.redact_text("output.value", "Summary: Ayşe Demir, 06 AB 1234") == "Summary: <REDACTED>, <REDACTED>"


def test_chat_turns_are_traced_with_routing_and_without_personal_data(spans, repo, kb, guardrails):
    llm = ScriptedToolModel(script=[[("start_booking", {"kind": "day_pass"})]])
    graph = ParkingAgent(llm=llm, retriever=kb.search, repo=repo, guardrails=guardrails).build()
    for msg in ["Book a day pass for 19 November, call me on +90 532 111 22 33", "Ali Veli", "34 KLM 482"]:
        chat(graph, "trace-1", msg)
    got = spans()
    turns = [s for s in got if s.name == "chat_turn"]
    assert len(turns) == 3 and all(s.attributes["session.id"] == "trace-1" for s in turns)
    assert turns[0].attributes["parkwise.route_source"] == "agent"
    assert turns[0].attributes["parkwise.tools_used"] == "start_booking"
    assert {"router_agent", "tools", "booking", "ScriptedToolModel"} <= {s.name for s in got}
    blob = text_of(got)
    assert "Veli" not in blob and "KLM" not in blob and "532 111" not in blob


def test_the_approval_and_the_mcp_write_are_one_trace(spans, hitl, mcp_server):
    hitl.agent.recorder = McpRecorder(mcp_server.url, MCP_TOKEN)
    wf = ApprovalWorkflow(hitl.agent)
    res = hitl.repo.create_day_pass("Ayşe", "Demir", "34 KLM 482", date(2026, 11, 19))
    ref = wf.start({"kind": "day_pass", "id": res["id"], "reference": f"DP-{res['id']:06d}"}, "chat-9")["reference"]
    wf.decide(AdminDecision(reference=ref, action="approve", decided_by="admin_page"))
    got = spans()
    by_name = {s.name: s for s in got}
    start, decide = by_name["reservation.start"], by_name["reservation.decide"]
    assert start.attributes["session.id"] == decide.attributes["session.id"] == f"reservation:{ref}"
    assert decide.attributes["parkwise.status"] == "approved" and decide.attributes["parkwise.record_status"] == "written"
    mcp = by_name["mcp.record_confirmed_reservation"]
    assert mcp.context.trace_id == decide.context.trace_id  # the MCP server's work joins the approval's trace
    assert "Demir" not in text_of(got) and "KLM" not in text_of(got)
