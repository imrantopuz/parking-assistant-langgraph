import pytest

from parkwise.config import Settings
from parkwise.hitl.recorder import DisabledRecorder, McpRecorder, RecorderError, _parse, entry_for, get_recorder
from tests.conftest import MCP_TOKEN

DAY_REQ = {"reference": "DP-000123", "kind": "day_pass", "decided_at": "2026-12-07 11:42:05",
           "reservation": {"name": "Ayşe", "surname": "Demir", "car_plate": "34 KLM 482", "pass_date": "2026-11-19"}}
CH_REQ = {"reference": "CH-000045", "kind": "charging", "decided_at": "2026-12-07 11:42:05",
          "reservation": {"name": "Ali", "surname": "Veli", "car_plate": "06 AB 1234",
                          "start_ts": "2026-11-17 14:00:00", "end_ts": "2026-11-17 14:30:00"}}


def test_entry_is_built_from_the_approved_request():
    assert entry_for(DAY_REQ) == {"reference": "DP-000123", "kind": "day_pass", "name": "Ayşe Demir",
                                  "car_plate": "34 KLM 482", "start": "2026-11-19T00:00:00", "end": None,
                                  "approved_at": "2026-12-07T11:42:05"}
    ch = entry_for(CH_REQ)
    assert ch["start"] == "2026-11-17T14:00:00" and ch["end"] == "2026-11-17T14:30:00"


def test_tool_answers_are_parsed_in_every_shape():
    assert _parse('{"status": "written"}') == {"status": "written"}
    assert _parse(([{"type": "text", "text": '{"status": "duplicate"}'}], None)) == {"status": "duplicate"}
    with pytest.raises(RecorderError):
        _parse("not json")


def test_recorder_choice_follows_settings():
    assert isinstance(get_recorder(Settings(_env_file=None)), DisabledRecorder)
    assert isinstance(get_recorder(Settings(_env_file=None, mcp_url="http://mcp:8100/mcp")), DisabledRecorder)
    rec = get_recorder(Settings(_env_file=None, mcp_url="http://mcp:8100/mcp", mcp_token=MCP_TOKEN))
    assert isinstance(rec, McpRecorder) and rec.url == "http://mcp:8100/mcp"
    assert DisabledRecorder().record({}) == {"status": "disabled"}


def test_records_through_a_real_mcp_server_once(mcp_server):
    rec = McpRecorder(mcp_server.url, MCP_TOKEN)
    first = rec.record(entry_for(DAY_REQ))
    assert first["status"] == "written" and first["line"].startswith("Ayşe Demir | 34 KLM 482 | 2026-11-19")
    assert rec.record(entry_for(DAY_REQ))["status"] == "duplicate"
    assert rec.record(entry_for(CH_REQ))["status"] == "written"


def test_wrong_token_unreachable_server_and_bad_data_raise(mcp_server):
    with pytest.raises(RecorderError, match="401"):
        McpRecorder(mcp_server.url, "wrong-token-0123456789").record(entry_for(DAY_REQ))
    with pytest.raises(RecorderError):
        McpRecorder("http://127.0.0.1:9/mcp", MCP_TOKEN, timeout_s=2).record(entry_for(DAY_REQ))
    bad = {**DAY_REQ, "reservation": {**DAY_REQ["reservation"], "car_plate": "NOT A PLATE"}}
    with pytest.raises(RecorderError, match="rejected"):
        McpRecorder(mcp_server.url, MCP_TOKEN).record(entry_for(bad))


def test_recording_works_from_inside_a_running_event_loop(mcp_server):
    """The e-mail link endpoint is async: asyncio.run() alone would fail there (found by the Stage 4 tests)."""
    import asyncio

    async def inside_a_loop():
        return McpRecorder(mcp_server.url, MCP_TOKEN).record(entry_for(DAY_REQ))

    assert asyncio.run(inside_a_loop())["status"] in ("written", "duplicate")
