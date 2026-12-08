"""Evaluation of Stage 3: approved reservations recorded through the MCP server (no LLM needed).

A real MCP server is started on a free local port with its own temporary reservations file, and the admin
agent records approvals through it exactly as in production. Scenarios check the file format, idempotency,
security (token, malicious input) and reliability (server down, retried later); the recording latency is
measured over a batch of approvals.
"""
from __future__ import annotations

import shutil
import tempfile
import time
from datetime import date
from pathlib import Path

from parkwise.db.repository import ParkingRepository
from parkwise.evaluation import metrics as M
from parkwise.guardrails.policy import Guardrails
from parkwise.hitl.admin_agent import AdminAgent
from parkwise.hitl.messages import AdminDecision, ApprovalRequest, reference_for
from parkwise.hitl.recorder import McpRecorder, RecorderError, entry_for
from parkwise.hitl.store import ApprovalStore
from parkwise.mcp_server.app import BackgroundServer
from parkwise.mcp_server.config import McpServerSettings
from parkwise.mcp_server.ledger import HEADER

TOKEN = "evaluation-mcp-token-0123456789"


class _NoMail:
    def send(self, email) -> str:
        return "disabled"


def eval_mcp(repo: ParkingRepository, guard: Guardrails, tmp_dir: Path, latency_n: int = 20) -> dict:
    work = Path(tempfile.mkdtemp(dir=tmp_dir))
    db = work / "mcp.db"
    shutil.copy(repo.db_path, db)
    r = ParkingRepository(db, repo.clock)
    store = ApprovalStore(r)
    ledger_path = work / "reservations.txt"
    settings = McpServerSettings(_env_file=None, mcp_token=TOKEN, mcp_ledger_path=ledger_path, mcp_max_failed_auth=50)
    rows = []

    def row(sid, scenario, checks):
        rows.append({"id": sid, "scenario": scenario, "checks": checks, "ok": all(checks.values())})

    def lines() -> list[str]:
        return ledger_path.read_text(encoding="utf-8").splitlines() if ledger_path.exists() else []

    with BackgroundServer(settings) as server:
        recorder = McpRecorder(server.url, TOKEN)
        agent = AdminAgent(llm=None, repo=r, store=store, mailer=_NoMail(), guardrails=guard,
                           public_base_url="http://localhost:8000", admin_email="admin@parkwise.local",
                           recorder=recorder)
        plates = iter(f"34 MCP {n}" for n in range(100, 999))

        def pending(kind="day_pass", day="2026-11-19", session="m"):
            if kind == "day_pass":
                res = r.create_day_pass("Ayşe", "Demir", next(plates), date.fromisoformat(day))
            else:
                from datetime import datetime
                res = r.create_charging("Mehmet", "Kaya", next(plates), datetime.fromisoformat(day), 1, "exit")
            ref = reference_for(kind, res["id"])
            agent.escalate(ApprovalRequest(kind=kind, reservation_id=res["id"], reference=ref, session_id=session))
            return ref

        ref = pending()
        res = agent.decide(AdminDecision(reference=ref, action="approve"))
        got = lines()
        row("M01", "An approval writes one line: Name | Car Number | Reservation Period | Approval Time.",
            {"recorded": "Recorded in the reservations file" in res.message, "header": got[:1] == [HEADER],
             "one line": len(got) == 2, "four fields": len(got) == 2 and got[1].count(" | ") == 3,
             "name and plate": len(got) == 2 and got[1].startswith("Ayşe Demir | 34 MCP "),
             "period": len(got) == 2 and "2026-11-19 (day pass" in got[1]})

        ch = pending("charging", "2026-11-17T14:00")
        agent.decide(AdminDecision(reference=ch, action="approve"))
        got = lines()
        row("M02", "An EV charging approval records the slot as its period.",
            {"line written": len(got) == 3, "slot": len(got) == 3 and "2026-11-17 14:00-14:30 (EV charging)" in got[2]})

        refused = pending(day="2026-11-20")
        agent.decide(AdminDecision(reference=refused, action="refuse", reason="event"))
        row("M03", "A refused reservation is not written.",
            {"no new line": len(lines()) == 3, "no record status": store.get(refused)["record_status"] is None})

        before = len(lines())
        again = recorder.record(entry_for(store.get(ref)))
        row("M04", "Recording the same approval again (retry) writes nothing.",
            {"duplicate": again["status"] == "duplicate", "no new line": len(lines()) == before})

        entry = entry_for(store.get(ref))
        bad_token = False
        try:
            McpRecorder(server.url, "wrong-token-0123456789").record({**entry, "reference": "DP-999999"})
        except RecorderError as exc:
            bad_token = "401" in str(exc)
        evil = []
        for change in ({"name": "Evil | Injected"}, {"name": "x\x00y"}, {"car_plate": "34 ABC 123 | 1999"},
                       {"reference": "DP-1; rm -rf /"}):
            try:
                recorder.record({**entry, "reference": "DP-999998", **change})
                evil.append(False)
            except RecorderError:
                evil.append(True)
        row("M05", "Wrong token and malicious input are refused; the file is unchanged.",
            {"wrong token -> 401": bad_token, "malicious fields rejected": all(evil),
             "file unchanged": len(lines()) == before})

    # M06: the MCP server is down while the administrator approves, and comes back later
    down = pending(day="2026-11-24")
    res = agent.decide(AdminDecision(reference=down, action="approve"))
    status_down = store.get(down)["record_status"]
    with BackgroundServer(settings) as server2:
        agent.recorder = McpRecorder(server2.url, TOKEN)
        agent.sweep()
        got = lines()
        row("M06", "MCP server down at approval: the approval stands, the recording is retried and succeeds.",
            {"approved anyway": res.ok, "queued": status_down == "pending",
             "written after retry": store.get(down)["record_status"] == "written", "line added": len(got) == before + 1})

        times = []
        for i in range(latency_n):
            ref_i = pending(day=f"2026-11-{23 + i % 5}", session=f"lat{i}")
            t0 = time.perf_counter()
            agent.decide(AdminDecision(reference=ref_i, action="approve"))
            times.append((time.perf_counter() - t0) * 1000)
    recorded = len(lines()) - 1
    return {"pass_rate": round(M.mean([x["ok"] for x in rows]), 3), "n": len(rows), "rows": rows,
            "latency_ms": {"p50": round(M.percentile(times, 50), 1), "p95": round(M.percentile(times, 95), 1),
                           "n": len(times)}, "entries": recorded}


def render(m: dict) -> list[str]:
    if not m:
        return []
    lat = m["latency_ms"]
    L = ["\n## MCP server (Stage 3)\n", "| Area | Metric | Result |", "|---|---|---|",
         f"| Reservations file | Scenario pass rate | {m['pass_rate'] * 100:.1f}% ({m['n']} scenarios) |",
         f"| Reservations file | Approval incl. MCP recording, p50 / p95 | {lat['p50']:.0f} / {lat['p95']:.0f} ms "
         f"({lat['n']} approvals) |", "",
         "A real MCP server (Streamable HTTP, bearer token) runs with a temporary file; the admin agent records "
         "approvals through it as in production.", "", "| ID | Scenario | Checks | OK |", "|---|---|---|---|"]
    L += [f"| {x['id']} | {x['scenario'].replace('|', '&#124;')} | {', '.join(x['checks'])} | "
          f"{'✅' if x['ok'] else '❌'} |" for x in m["rows"]]
    return L
