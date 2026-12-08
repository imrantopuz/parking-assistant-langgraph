import argparse
import asyncio
import importlib.util

import httpx

from tests.conftest import ROOT

_spec = importlib.util.spec_from_file_location("loadtest", ROOT / "scripts" / "loadtest.py")
loadtest = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(loadtest)


def test_percentile_interpolates():
    assert loadtest.pct([10, 20, 30, 40], 50) == 25
    assert loadtest.pct([7], 95) == 7


def test_load_run_counts_requests_and_errors(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        body = request.read().decode()
        if "camper" in body:
            return httpx.Response(200, json={"answer": "x", "llm_error": "LLM down"})
        return httpx.Response(200, json={"answer": "ok", "llm_error": None})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(loadtest.httpx, "AsyncClient",
                        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))
    args = argparse.Namespace(url="http://api", users=3, requests=8, provider=None)
    summary = asyncio.run(loadtest.run_chat(args))
    assert summary["requests"] == 8 and summary["users"] == 3
    assert summary["errors"] == 1  # QUESTIONS[5] mentions a camper van
    assert summary["latency_ms"]["p95"] >= summary["latency_ms"]["p50"] > 0


def test_booking_dates_skip_weekends_and_spread_the_load():
    from datetime import date

    days = loadtest.booking_dates(12, date(2026, 12, 7), per_day=5)  # Monday
    assert len(days) == 12 and all(d.weekday() < 5 for d in days)
    assert days[0] == date(2026, 12, 11) and max(days.count(d) for d in set(days)) == 5


def test_mcp_entries_repeat_a_quarter_of_the_references():
    entries = loadtest.mcp_entries(40)
    assert len(entries) == 40 and len({e["reference"] for e in entries}) == 30
    assert all(e["reference"].startswith("DP-") and len(e["reference"]) == 9 for e in entries)


def test_mcp_load_refuses_a_real_server_without_explicit_consent():
    import pytest

    with pytest.raises(SystemExit, match="i-know-this-writes"):
        loadtest.main(["mcp", "--mcp-url", "http://mcp:8100/mcp", "--mcp-token", "x"])


def test_thresholds_fail_a_bad_run():
    ok = {"component": "admin", "requests": 8, "errors": 0, "bookings_created": 4, "decided_exactly_once": 4}
    assert loadtest.check(ok, 0.1) == []
    assert "exactly once" in loadtest.check({**ok, "decided_exactly_once": 3}, None)[0]
    assert "error rate" in loadtest.check({**ok, "component": "chat", "errors": 2}, 0.1)[0]


def test_random_plates_are_valid_turkish_plates():
    from parkwise.extract import parse_plate

    assert all(parse_plate(loadtest.random_plate()) for _ in range(200))
