from parkwise.evaluation import mcp_eval


def test_mcp_scenarios_all_pass_against_a_real_server(repo, guardrails, tmp_path):
    m = mcp_eval.eval_mcp(repo, guardrails, tmp_path, latency_n=3)
    assert m["n"] == 6 and m["pass_rate"] == 1.0, [r for r in m["rows"] if not r["ok"]]
    assert m["latency_ms"]["n"] == 3 and m["entries"] == 6  # M01, M02, M06 + 3 timed approvals


def test_report_section_keeps_the_markdown_table_intact():
    m = {"pass_rate": 1.0, "n": 1, "latency_ms": {"p50": 70.0, "p95": 90.0, "n": 20},
         "rows": [{"id": "M01", "scenario": "Name | Car Number", "checks": {"a": True}, "ok": True}]}
    text = "\n".join(mcp_eval.render(m))
    assert "## MCP server (Stage 3)" in text and "Name &#124; Car Number" in text and "70 / 90 ms" in text
    assert mcp_eval.render({}) == []
