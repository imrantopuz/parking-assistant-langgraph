"""The router agent's tools: plain code over the vector store and SQL."""
from parkwise.graph.tools import TOOL_NAMES, ToolBox


def test_search_returns_chunks_and_core_rules(repo, kb):
    out = ToolBox(kb.search, repo).search_documents("height limit upper floors")
    assert "floors_layout#height_limits" in [c["chunk_id"] for c in out.context]
    assert "DOCUMENTS:" in out.content and any("billed as a full hour" in f for f in out.facts)


def test_search_failure_still_returns_core_rules(repo):
    def broken(query, k):
        raise ConnectionError("down")

    out = ToolBox(broken, repo).search_documents("anything")
    assert out.error.startswith("retrieval") and out.facts and out.context == []


def test_prices_are_computed_from_the_users_message(repo, kb):
    out = ToolBox(kb.search, repo).run("get_prices", {}, "How much is parking for 2 hours and 10 minutes?")
    assert out.values["quote_total"] == 12 and "TOTAL = 12 USD" in out.content


def test_availability_is_live_even_without_a_keyword(repo, kb):
    out = ToolBox(kb.search, repo).run("check_availability", {}, "spaces now")
    assert "free_total" in out.values and "Live availability" in out.content


def test_start_booking_and_unknown_tools(repo, kb):
    box = ToolBox(kb.search, repo)
    assert box.run("start_booking", {"kind": "day_pass"}, "x").booking_kind == "day_pass"
    assert box.run("start_booking", {"kind": "boat"}, "x").booking_kind is None
    assert box.run("drop_table", {}, "x").error and "drop_table" not in TOOL_NAMES
