"""Load tests per component (Stage 4).

    python scripts/loadtest.py chat  --url http://localhost:8000 --users 4 --requests 40 [--provider gemini]
    python scripts/loadtest.py admin --url http://localhost:8000 --users 4 --requests 12 --admin-token ...
    python scripts/loadtest.py mcp   --users 8 --requests 200            (own MCP server, temporary file)
    python scripts/loadtest.py mcp   --mcp-url http://localhost:8100/mcp --mcp-token ... --i-know-this-writes

chat   chatbot dialogue: concurrent sessions send questions to POST /chat (router agent, tools, RAG, LLM).
admin  administrator confirmation: bookings are created through the chat (setup, not measured), then the
       administrator's decisions are sent concurrently, each one twice at the same moment. Measured: decision
       latency (resume the paused graph, apply, notify) and exactly-once (one 200 and one 409 per request).
       Decisions are refusals by default, so the test writes nothing to the reservations file; --approve
       also exercises the MCP recording and is meant for test deployments only.
mcp    MCP recording: concurrent record_confirmed_reservation calls through the same client the admin agent
       uses, a quarter of them repeats (must come back 'duplicate'). By default against an MCP server started
       here with a temporary reservations file, so the production file never gets test lines.

Every run prints a JSON summary (throughput, latency mean/p50/p95/max, errors) and can save it with --out.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import random
import statistics
import string
import sys
import tempfile
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path

import httpx

QUESTIONS = [
    "What is the height limit on the upper floors?",
    "How much is parking for 2 hours and 10 minutes?",
    "How many free spaces are there right now?",
    "Do I need to book a charger or can I just plug in?",
    "Can I cancel my day pass and get my money back?",
    "Where can I park a camper van or a minibus?",
    "Is a charger free tomorrow from 10:00 to 11:00?",
    "How much does 1 hour of charging cost? I'm not a subscriber.",
]


def pct(values: list[float], p: float) -> float:
    xs = sorted(values)
    k = (len(xs) - 1) * p / 100
    lo, hi = int(k), min(int(k) + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def summarize(component: str, users: int, results: list[dict], wall_s: float, **extra) -> dict:
    lat = [r["ms"] for r in results] or [0.0]
    return {"component": component, "users": users, "requests": len(results),
            "errors": sum(not r["ok"] for r in results),
            "throughput_rps": round(len(results) / wall_s, 3) if wall_s else 0.0,
            "latency_ms": {"mean": round(statistics.mean(lat), 1), "p50": round(pct(lat, 50), 1),
                           "p95": round(pct(lat, 95), 1), "max": round(max(lat), 1)}, **extra}


def random_plate() -> str:
    """A valid Turkish plate: with three letters the number has two or three digits (e.g. 34 ABC 123)."""
    return f"34 {''.join(random.choices(string.ascii_uppercase, k=3))} {random.randint(10, 999)}"


# ------------------------------------------------------------------- chat dialogue
async def chat_worker(client: httpx.AsyncClient, queue: asyncio.Queue, results: list, provider: str | None) -> None:
    session = uuid.uuid4().hex
    while True:
        try:
            q = queue.get_nowait()
        except asyncio.QueueEmpty:
            return
        payload = {"session_id": session, "message": q, **({"provider": provider} if provider else {})}
        t0 = time.perf_counter()
        route = None
        try:
            r = await client.post("/chat", json=payload)
            body = r.json() if r.status_code == 200 else {}
            ok, route = r.status_code == 200 and not body.get("llm_error"), body.get("route_source")
        except httpx.HTTPError:
            ok = False
        results.append({"ok": ok, "ms": (time.perf_counter() - t0) * 1000, "route": route})


async def run_chat(args) -> dict:
    queue: asyncio.Queue = asyncio.Queue()
    for i in range(args.requests):
        queue.put_nowait(QUESTIONS[i % len(QUESTIONS)])
    results: list = []
    t0 = time.perf_counter()
    async with httpx.AsyncClient(base_url=args.url, timeout=600) as client:
        await asyncio.gather(*(chat_worker(client, queue, results, args.provider) for _ in range(args.users)))
    routes: dict[str, int] = {}
    for r in results:
        routes[str(r["route"])] = routes.get(str(r["route"]), 0) + 1
    return summarize("chat", args.users, results, time.perf_counter() - t0, routed_by=routes)


# ------------------------------------------------------------ admin confirmation
def booking_dates(n: int, today: date, per_day: int = 5) -> list[date]:
    """Weekdays from 4 days ahead, at most per_day bookings each (Saturdays are sold out in the demo data)."""
    out, d = [], today + timedelta(days=4)
    while len(out) < n:
        if d.weekday() < 5:
            out += [d] * min(per_day, n - len(out))
        d += timedelta(days=1)
    return out


async def create_booking(client: httpx.AsyncClient, day: date) -> tuple[str | None, str | None]:
    """Book a day pass through the chat. Returns (reference, None) or (None, the chatbot's last answer)."""
    session = f"loadtest-{uuid.uuid4().hex[:12]}"
    body = {}
    for msg in [f"Book a day pass on {day.isoformat()}", "Load Test", random_plate(), "yes"]:
        r = await client.post("/chat", json={"session_id": session, "message": msg})
        body = r.json() if r.status_code == 200 else {"answer": f"HTTP {r.status_code}"}
    ref = (body.get("booking_created") or {}).get("reference")
    return ref, None if ref else body.get("answer")


async def run_admin(args) -> dict:
    headers = {"X-Admin-Token": args.admin_token}
    action = "approve" if args.approve else "refuse"
    decision = {"action": action, "reason": None if args.approve else "load test"}
    async with httpx.AsyncClient(base_url=args.url, timeout=600) as client:
        sem = asyncio.Semaphore(args.users)

        async def setup(day: date) -> tuple[str | None, str | None]:
            async with sem:
                return await create_booking(client, day)

        created = await asyncio.gather(*(setup(d) for d in booking_dates(args.requests, date.today())))
        refs = [ref for ref, _ in created if ref]
        setup_errors = sorted({err for ref, err in created if not ref and err})
        results: list = []

        async def decide(ref: str) -> int:
            async with sem:
                t0 = time.perf_counter()
                try:
                    r = await client.post(f"/admin/approvals/{ref}/decision", json=decision, headers=headers)
                    status = r.status_code
                except httpx.HTTPError:
                    status = 0
                results.append({"ref": ref, "status": status, "ms": (time.perf_counter() - t0) * 1000,
                                "ok": status in (200, 409)})
                return status

        t0 = time.perf_counter()
        await asyncio.gather(*(decide(ref) for ref in refs for _ in range(2)))  # every decision twice at once
        wall = time.perf_counter() - t0
    by_ref: dict[str, list[int]] = {}
    for r in results:
        by_ref.setdefault(r["ref"], []).append(r["status"])
    exactly_once = sum(sorted(s) == [200, 409] for s in by_ref.values())
    return summarize("admin", args.users, results, wall, action=action, bookings_created=len(refs),
                     bookings_failed=args.requests - len(refs), setup_errors=setup_errors,
                     decided_exactly_once=exactly_once)


# ------------------------------------------------------------------ MCP recording
def mcp_entries(n: int, repeat_share: float = 0.25) -> list[dict]:
    """n tool calls; the last repeat_share of them repeat earlier references (must be duplicates)."""
    unique = max(1, round(n * (1 - repeat_share)))
    base = random.randint(100000, 899999)
    entries = [{"reference": f"DP-{base + i:06d}", "kind": "day_pass", "name": "Load Test", "car_plate": random_plate(),
                "start": "2026-12-15T00:00:00", "end": None, "approved_at": "2026-12-07T10:00:00"}
               for i in range(unique)]
    return entries + [dict(entries[i % unique]) for i in range(n - unique)]


def run_mcp(args) -> dict:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from parkwise.hitl.recorder import McpRecorder, RecorderError

    server, ledger = None, None
    if args.mcp_url:
        if not args.i_know_this_writes:
            raise SystemExit("--mcp-url writes test lines to that server's reservations file: "
                             "add --i-know-this-writes (test deployments only)")
        url, token = args.mcp_url, args.mcp_token
    else:
        from parkwise.mcp_server.app import BackgroundServer
        from parkwise.mcp_server.config import McpServerSettings

        token = uuid.uuid4().hex
        ledger = Path(tempfile.mkdtemp()) / "reservations.txt"
        settings = McpServerSettings(_env_file=None, mcp_token=token, mcp_ledger_path=ledger,
                                     mcp_allowed_hosts="127.0.0.1:*,localhost:*", mcp_max_failed_auth=1000)
        server = BackgroundServer(settings).__enter__()
        url = server.url
    recorder = McpRecorder(url, token, timeout_s=30)
    entries = mcp_entries(args.requests)
    results: list = []

    def call(entry: dict) -> None:
        t0 = time.perf_counter()
        try:
            status = recorder.record(entry)["status"]
        except RecorderError as exc:
            status = f"error: {exc}"
        results.append({"status": status, "ms": (time.perf_counter() - t0) * 1000,
                        "ok": status in ("written", "duplicate")})

    t0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=args.users) as pool:
        list(pool.map(call, entries))
    wall = time.perf_counter() - t0
    extra = {"written": sum(r["status"] == "written" for r in results),
             "duplicate": sum(r["status"] == "duplicate" for r in results),
             "unique_references": len({e["reference"] for e in entries})}
    if ledger is not None:
        extra["lines_in_file"] = len(ledger.read_text().splitlines()) - 1  # without the header
        server.__exit__(None, None, None)
    return summarize("mcp", args.users, results, wall, **extra)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("component", nargs="?", choices=["chat", "admin", "mcp"], default="chat")
    parser.add_argument("--url", default="http://localhost:8000")
    parser.add_argument("--users", type=int, default=4)
    parser.add_argument("--requests", type=int, default=40)
    parser.add_argument("--provider", choices=["ollama", "gemini", "openai"], default=None)
    parser.add_argument("--admin-token", default="change-me")
    parser.add_argument("--approve", action="store_true", help="admin: approve (records through MCP) instead of refuse")
    parser.add_argument("--mcp-url", default=None)
    parser.add_argument("--mcp-token", default=None)
    parser.add_argument("--i-know-this-writes", action="store_true")
    parser.add_argument("--out", default=None)
    parser.add_argument("--max-error-rate", type=float, default=None,
                        help="Exit 1 if errors / requests is above this (e.g. 0.1); admin also needs exactly-once")
    return parser.parse_args(argv)


def check(summary: dict, max_error_rate: float | None) -> list[str]:
    """Reasons the run fails its thresholds (empty = passed)."""
    problems = []
    if max_error_rate is not None and summary["requests"]:
        rate = summary["errors"] / summary["requests"]
        if rate > max_error_rate:
            problems.append(f"error rate {rate:.2f} above {max_error_rate}")
    if summary["component"] == "admin" and summary["decided_exactly_once"] != summary["bookings_created"]:
        problems.append(f"only {summary['decided_exactly_once']} of {summary['bookings_created']} requests were "
                        "decided exactly once")
    if summary["component"] == "admin" and max_error_rate is not None and not summary["bookings_created"]:
        problems.append("no booking could be created for the test")
    if summary["component"] == "mcp" and "lines_in_file" in summary and \
            summary["lines_in_file"] != summary["unique_references"]:
        problems.append("the reservations file does not have exactly one line per reservation")
    return problems


def main(argv: list[str] | None = None) -> dict:
    args = parse_args(argv)
    if args.component == "chat":
        summary = asyncio.run(run_chat(args))
    elif args.component == "admin":
        summary = asyncio.run(run_admin(args))
    else:
        summary = run_mcp(args)
    summary["failed_checks"] = check(summary, args.max_error_rate)
    print(json.dumps(summary, indent=2))
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(summary, indent=2))
    if summary["failed_checks"]:
        raise SystemExit(f"{args.component} load test failed: " + "; ".join(summary["failed_checks"]))
    return summary


if __name__ == "__main__":
    main()
