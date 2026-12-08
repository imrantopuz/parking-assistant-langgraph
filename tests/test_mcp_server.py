import pytest
from fastapi.testclient import TestClient

from parkwise.mcp_server.app import create_app
from parkwise.mcp_server.config import McpServerSettings
from tests.conftest import MCP_TOKEN

HEADERS = {"Authorization": f"Bearer {MCP_TOKEN}", "Accept": "application/json, text/event-stream"}
RECORD = {"reference": "DP-000123", "kind": "day_pass", "name": "Ayşe Demir", "car_plate": "34 KLM 482",
          "start": "2026-11-19T00:00:00", "approved_at": "2026-12-07T11:42:05"}


def rpc(method, params=None, rid=1):
    return {"jsonrpc": "2.0", "id": rid, "method": method, **({"params": params} if params else {})}


def call(client, name, args, headers=HEADERS):
    r = client.post("/mcp", json=rpc("tools/call", {"name": name, "arguments": args}), headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["result"]["structuredContent"]


@pytest.fixture
def client(mcp_settings):
    with TestClient(create_app(mcp_settings)) as c:
        yield c


def test_health_is_open_but_carries_no_data(client):
    assert client.get("/health").json() == {"status": "ok", "ledger_writable": True}


def test_mcp_calls_need_the_token(client):
    body = rpc("tools/list")
    assert client.post("/mcp", json=body).status_code == 401
    assert client.post("/mcp", json=body, headers={**HEADERS, "Authorization": "Bearer wrong"}).status_code == 401
    assert client.post("/mcp", json=body, headers={**HEADERS, "Authorization": MCP_TOKEN}).status_code == 401
    tools = client.post("/mcp", json=body, headers=HEADERS).json()["result"]["tools"]
    assert {t["name"] for t in tools} == {"record_confirmed_reservation", "get_recorded_reservation"}
    record = next(t for t in tools if t["name"] == "record_confirmed_reservation")
    assert record["annotations"]["idempotentHint"] is True and record["annotations"]["destructiveHint"] is False


def test_repeated_wrong_tokens_lock_the_client_out(client):
    for _ in range(5):
        assert client.post("/mcp", json=rpc("tools/list"), headers={"Authorization": "Bearer x"}).status_code == 401
    assert client.post("/mcp", json=rpc("tools/list"), headers=HEADERS).status_code == 429  # even with the token


def test_record_and_read_back_through_mcp(client, mcp_settings):
    assert call(client, "record_confirmed_reservation", RECORD)["status"] == "written"
    assert call(client, "record_confirmed_reservation", RECORD)["status"] == "duplicate"
    got = call(client, "get_recorded_reservation", {"reference": "DP-000123"})
    assert got["found"] and got["line"].startswith("Ayşe Demir | 34 KLM 482 | 2026-11-19")
    bad = call(client, "record_confirmed_reservation", {**RECORD, "reference": "DP-000124", "name": "A | B"})
    assert bad["status"] == "rejected" and "name" in bad["error"]
    assert len(mcp_settings.mcp_ledger_path.read_text(encoding="utf-8").splitlines()) == 2  # header + 1


def test_unknown_host_headers_are_refused(client):
    r = client.post("/mcp", json=rpc("tools/list"), headers={**HEADERS, "Host": "evil.example"})
    assert r.status_code in (403, 421)


def test_server_refuses_to_start_without_a_strong_token(tmp_path):
    with pytest.raises(RuntimeError, match="MCP_TOKEN"):
        create_app(McpServerSettings(_env_file=None, mcp_token="short", mcp_ledger_path=tmp_path / "r.txt"))

def test_allowed_hosts_come_from_a_comma_separated_environment_variable(monkeypatch):
    monkeypatch.setenv("MCP_ALLOWED_HOSTS", "mcp:8100, localhost:8100,127.0.0.1:8100")
    assert McpServerSettings(_env_file=None).allowed_hosts == ["mcp:8100", "localhost:8100", "127.0.0.1:8100"]
    monkeypatch.delenv("MCP_ALLOWED_HOSTS")
    assert McpServerSettings(_env_file=None).allowed_hosts == ["localhost:*", "127.0.0.1:*", "mcp:*"]
