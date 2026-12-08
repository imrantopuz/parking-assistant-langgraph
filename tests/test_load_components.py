"""Load tests per component, in process (Stage 4): many users at once must neither fail nor mix state.

The same scenarios run against a deployment with scripts/loadtest.py (chat / admin / mcp), which also
measures throughput and latency with the real LLM; see docs/load-testing.md."""
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from parkwise.config import get_settings
from parkwise.graph.agent import thread
from tests.conftest import ROOT
from tests.fakes import RecordingChatModel
from tests.test_loadtest import loadtest

ADMIN = {"X-Admin-Token": "secret"}


@pytest.fixture
def client(db_path, monkeypatch):
    for key, value in {"VECTOR_BACKEND": "memory", "EMBEDDINGS_PROVIDER": "hashing", "DB_PATH": str(db_path),
                       "DOCS_DIR": str(ROOT / "data" / "static"), "CLOCK_OVERRIDE": "2026-11-16T12:00",
                       "ADMIN_TOKEN": "secret", "LLM_PROVIDER": "ollama"}.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    monkeypatch.setattr("parkwise.api.main.get_chat_model", lambda provider, s: RecordingChatModel(reply="OK"))
    from parkwise.api.main import app

    with TestClient(app) as c:
        c.app.state.core.background_delivery = False
        yield c
    get_settings.cache_clear()


def test_chat_dialogue_many_sessions_at_once_keep_their_own_history(client):
    questions = loadtest.QUESTIONS[:5]

    def user(i: int) -> list[int]:
        return [client.post("/chat", json={"session_id": f"load-{i}", "message": q}).status_code for q in questions]

    with ThreadPoolExecutor(max_workers=8) as pool:
        codes = [c for codes in pool.map(user, range(8)) for c in codes]
    assert codes == [200] * 40
    graph = client.app.state.core._history
    for i in range(8):
        humans = [m.content for m in graph.get_state(thread(f"load-{i}")).values["messages"] if m.type == "human"]
        assert humans == questions  # one checkpointer shared by all threads, no session sees another's turns


def test_admin_confirmation_concurrent_double_decisions_apply_exactly_once(client):
    refs = []
    for i, day in enumerate(["2026-11-18", "2026-11-19", "2026-11-20", "2026-11-23", "2026-11-24", "2026-11-25"]):
        for msg in [f"Book a day pass on {day}", "Load Test", f"34 LT {100 + i}"]:
            client.post("/chat", json={"session_id": f"adm-{i}", "message": msg})
        refs.append(client.post("/chat", json={"session_id": f"adm-{i}", "message": "yes"})
                    .json()["booking_created"]["reference"])

    def decide(ref: str) -> int:
        return client.post(f"/admin/approvals/{ref}/decision", headers=ADMIN,
                           json={"action": "refuse", "reason": "load test"}).status_code

    with ThreadPoolExecutor(max_workers=12) as pool:
        codes = list(pool.map(decide, [r for r in refs for _ in range(2)]))
    assert sorted(codes) == [200] * 6 + [409] * 6
    workflow = client.app.state.core.workflow
    assert all(workflow.position(r) == "done" for r in refs)
    notes = [client.get(f"/chat/adm-{i}/notifications").json()["notifications"] for i in range(6)]
    assert all(len(n) == 1 for n in notes)  # each user told exactly once


def test_mcp_recording_under_load_writes_each_reservation_once():
    summary = loadtest.main(["mcp", "--users", "8", "--requests", "40"])
    assert summary["errors"] == 0 and summary["requests"] == 40
    assert summary["written"] == summary["unique_references"] == summary["lines_in_file"] == 30
    assert summary["duplicate"] == 10 and summary["latency_ms"]["p95"] > 0
