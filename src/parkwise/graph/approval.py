"""The reservation workflow (Stage 4): one LangGraph thread per reservation, paused while the administrator
decides.

    START ─► escalate ─► await_decision ⏸ ─► apply_decision ─┬─ conflict ─────────────────────────► END
                          (interrupt)                         └─► notify_user ─┬─ refused / expired ─► END
                                                                               └─ approved ─► record ─┬─ done ─► END
                                                                                                      └─ MCP down ─► await_retry ⏸ ─► record

- escalate: the admin agent registers the request and e-mails the administrator (Stage 2).
- await_decision: interrupt(). The thread's state is saved by the checkpointer (SQLite in the API), so the
  request survives restarts and can wait hours. Any of the four decision paths (e-mail link, admin page,
  admin assistant, REST API) and the timeout resume it with Command(resume=AdminDecision).
- apply_decision: one transaction, only while pending (a second click cannot decide twice).
- notify_user: the decision goes to the user's chat.
- record: the approved reservation is written through the MCP server (Stage 3). If the server is down the
  thread pauses again at await_retry, and the background sweep resumes it until it succeeds or gives up.

The workflow runs in its own thread id ("reservation:<reference>"), not inside the conversation's thread,
so the user can keep chatting while the request waits.
"""
from __future__ import annotations

import contextvars
import logging
import threading
from typing import TypedDict

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Command, interrupt
from opentelemetry import trace

from parkwise.hitl.admin_agent import AdminAgent, DecisionResult
from parkwise.hitl.messages import AdminDecision, ApprovalRequest
from parkwise.observability import app_span, set_attributes

log = logging.getLogger(__name__)


class ApprovalState(TypedDict, total=False):
    reference: str
    kind: str
    reservation_id: int
    session_id: str
    email_status: str
    decision: dict | None        # the AdminDecision the thread was resumed with
    status: str                  # pending / approved / refused / expired / conflict
    outcome: str                 # what the administrator is told
    notification: str | None     # what the user is told
    record_status: str | None    # written / duplicate / disabled / pending / failed
    record_attempts: int


def thread(reference: str) -> dict:
    return {"configurable": {"thread_id": f"reservation:{reference.upper()}"}}


class ApprovalWorkflow:
    def __init__(self, admin: AdminAgent, checkpointer: BaseCheckpointSaver | None = None,
                 background_delivery: bool = False):
        self.admin, self.store = admin, admin.store
        self.background_delivery = background_delivery
        self.graph = self._build(checkpointer or InMemorySaver())
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        # The admin assistant and the timeout now decide by resuming the paused graph.
        admin.decision_handler = self.decide

    # ------------------------------------------------------------------ nodes
    def escalate(self, s: ApprovalState) -> dict:
        req = ApprovalRequest(kind=s["kind"], reservation_id=s["reservation_id"], reference=s["reference"],
                              session_id=s["session_id"])
        out = self.admin.escalate(req, background=self.background_delivery)
        return {"status": "pending", "email_status": out["email_status"], "record_attempts": 0}

    def await_decision(self, s: ApprovalState) -> dict:
        decision = interrupt({"reference": s["reference"], "waiting_for": "administrator",
                              "actions": ["approve", "refuse"]})
        return {"decision": AdminDecision.model_validate(decision).model_dump()}

    def apply_decision(self, s: ApprovalState) -> dict:
        result = self.admin.apply_decision(AdminDecision.model_validate(s["decision"]))
        if not result.ok or result.request is None:
            return {"status": "conflict", "outcome": result.message}
        return {"status": result.request["status"], "notification": result.notification, "outcome": result.message}

    def notify_user(self, s: ApprovalState) -> dict:
        self.store.notify(s["session_id"], s["reference"], s["notification"])
        return {}

    def record(self, s: ApprovalState) -> dict:
        status = self.admin.record(s["reference"])
        req = self.store.get(s["reference"]) or {}
        return {"record_status": status, "record_attempts": req.get("record_attempts", 0)}

    def await_retry(self, s: ApprovalState) -> dict:
        interrupt({"reference": s["reference"], "waiting_for": "mcp_server", "attempts": s.get("record_attempts", 0)})
        return {}

    # ----------------------------------------------------------------- routes
    @staticmethod
    def after_apply(s: ApprovalState) -> str:
        return END if s["status"] == "conflict" else "notify_user"

    @staticmethod
    def after_notify(s: ApprovalState) -> str:
        return "record" if s["status"] == "approved" else END

    @staticmethod
    def after_record(s: ApprovalState) -> str:
        return "await_retry" if s.get("record_status") == "pending" else END

    def _build(self, checkpointer: BaseCheckpointSaver) -> CompiledStateGraph:
        g = StateGraph(ApprovalState)
        for name, fn in [("escalate", self.escalate), ("await_decision", self.await_decision),
                         ("apply_decision", self.apply_decision), ("notify_user", self.notify_user),
                         ("record", self.record), ("await_retry", self.await_retry)]:
            g.add_node(name, fn)
        g.add_edge(START, "escalate")
        g.add_edge("escalate", "await_decision")
        g.add_edge("await_decision", "apply_decision")
        g.add_conditional_edges("apply_decision", self.after_apply, ["notify_user", END])
        g.add_conditional_edges("notify_user", self.after_notify, ["record", END])
        g.add_conditional_edges("record", self.after_record, ["await_retry", END])
        g.add_edge("await_retry", "record")
        return g.compile(checkpointer=checkpointer, name="parkwise_reservation")

    # ------------------------------------------------------------- public API
    def start(self, created: dict, session_id: str) -> dict:
        """Chatbot → workflow: run the new reservation's thread until it pauses for the administrator.

        Called from the conversation graph's booking node. It runs in an empty context so LangGraph does not
        treat it as a subgraph of the conversation (its interrupt would otherwise pause the user's chat)."""
        ref = created["reference"]
        chat_turn = trace.get_current_span().get_span_context()  # linked, not parent: its own trace
        state = contextvars.Context().run(self._start, ref, created, session_id, chat_turn)
        return {"reference": ref, "status": state.get("status", "pending"), "email_status": state.get("email_status")}

    def _start(self, ref: str, created: dict, session_id: str, chat_turn) -> ApprovalState:
        links = [trace.Link(chat_turn)] if chat_turn.is_valid else []
        with app_span("reservation.start", f"reservation:{ref}", links=links, reference=ref,
                      kind=created["kind"], chat_session=session_id) as span:
            state = self.graph.invoke({"reference": ref, "kind": created["kind"], "reservation_id": created["id"],
                                       "session_id": session_id}, thread(ref))
            set_attributes(span, waiting_at=self.position(ref), email_status=state.get("email_status"))
            return state

    def position(self, reference: str) -> str | None:
        """Where the reservation's thread is: the node it waits at, 'done', or None if it has no thread."""
        snap = self.graph.get_state(thread(reference))
        if not snap.values:
            return None
        return snap.next[0] if snap.next else "done"

    def snapshot(self, reference: str) -> dict | None:
        """The thread's saved state and the interrupt it waits on (for the admin API and debugging)."""
        snap = self.graph.get_state(thread(reference))
        if not snap.values:
            return None
        return {"reference": reference.upper(), "waiting_at": snap.next[0] if snap.next else None,
                "interrupt": snap.interrupts[0].value if snap.interrupts else None,
                "state": {k: v for k, v in snap.values.items() if k != "notification"},
                "checkpoint_id": snap.config["configurable"].get("checkpoint_id")}

    def decide(self, decision: AdminDecision) -> DecisionResult:
        """Administrator (or timeout) → workflow: resume the paused thread with the decision."""
        ref = decision.reference.upper()
        with app_span("reservation.decide", f"reservation:{ref}", reference=ref, action=decision.action,
                      decided_by=decision.decided_by) as span:
            result = self._decide(ref, decision)
            set_attributes(span, ok=result.ok, status=(result.request or {}).get("status"),
                           record_status=(result.request or {}).get("record_status"), waiting_at=self.position(ref))
            return result

    def _decide(self, ref: str, decision: AdminDecision) -> DecisionResult:
        with self._lock(ref):
            where = self.position(ref)
            if where is None:  # requested before Stage 4: no workflow thread, the admin agent decides directly
                return self.admin.decide(decision)
            if where != "await_decision":  # already decided: report it, change nothing
                return self.admin.apply_decision(decision)
            state = self.graph.invoke(Command(resume=decision.model_dump()), thread(ref))
        if state["status"] == "conflict":
            return DecisionResult(False, state["outcome"], self.store.get(ref))
        return DecisionResult(True, self.admin.outcome_text(ref, state["status"], state.get("record_status")),
                              self.store.get(ref), state.get("notification"))

    def retry_records(self) -> dict[str, str]:
        """Resume threads paused at await_retry (the MCP server was down)."""
        out = {}
        for ref in self.store.records_to_retry(self.admin.record_max_attempts):
            with app_span("reservation.retry_record", f"reservation:{ref}", reference=ref) as span, self._lock(ref):
                if self.position(ref) == "await_retry":
                    out[ref] = self.graph.invoke(Command(resume="retry"), thread(ref)).get("record_status")
                else:
                    out[ref] = self.admin.record(ref)
                set_attributes(span, record_status=out[ref])
        return out

    def sweep(self) -> None:
        """Periodic housekeeping: expire unanswered requests (through decide), retry recordings."""
        self.admin.expire_stale()
        self.retry_records()

    def _lock(self, reference: str) -> threading.Lock:
        with self._locks_guard:
            return self._locks.setdefault(reference, threading.Lock())
