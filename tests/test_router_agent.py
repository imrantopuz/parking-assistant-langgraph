"""The tool-calling router agent of the conversation graph (Stage 4)."""
import pytest

from parkwise.graph.agent import ParkingAgent, chat
from tests.fakes import ScriptedToolModel


def build(repo, kb, guardrails, script, **kw):
    llm = ScriptedToolModel(script=script, **kw)
    return ParkingAgent(llm=llm, retriever=kb.search, repo=repo, guardrails=guardrails).build(), llm


def test_agent_binds_the_four_tools(repo, kb, guardrails):
    _, llm = build(repo, kb, guardrails, ["x"])
    assert llm.bound_tools == ["search_documents", "get_prices", "check_availability", "start_booking"]


def test_agent_uses_the_price_tool_and_answers_with_the_computed_total(repo, kb, guardrails):
    graph, llm = build(repo, kb, guardrails, [[("get_prices", {})], "Parking for 2 h 10 min costs 12 USD."])
    st = chat(graph, "a1", "How much is parking for 2 hours and 10 minutes?")
    assert st["route_source"] == "agent" and st["intent"] == "dynamic" and st["tools_used"] == ["get_prices"]
    assert "TOTAL = 12 USD" in llm.tool_results() and st["price_check"] == "ok"
    assert list(st["timings"]) == ["input_guard", "router_agent", "tools", "finalize", "output_guard"]


def test_a_wrong_total_from_the_agent_is_replaced_by_the_billing_text(repo, kb, guardrails):
    graph, _ = build(repo, kb, guardrails, [[("get_prices", {})], "That is 99 USD."])
    st = chat(graph, "a2", "How much is parking for 2 hours and 10 minutes?")
    assert st["price_check"] == "corrected" and "12 USD" in st["answer"] and "99" not in st["answer"]


def test_agent_can_combine_tools_in_one_step(repo, kb, guardrails):
    graph, llm = build(repo, kb, guardrails, [[("search_documents", {"query": "charging rules"}),
                                               ("check_availability", {})], "Two chargers are free."])
    st = chat(graph, "a3", "Is a charger free tomorrow from 10:00 to 11:00, and how does charging work?")
    assert st["tools_used"] == ["search_documents", "check_availability"] and st["intent"] == "dynamic"
    assert "Free chargers on" in llm.tool_results() and st["sources"]


def test_search_queries_written_by_the_llm_are_masked_before_retrieval(repo, kb, guardrails):
    queries = []
    llm = ScriptedToolModel(script=[[("search_documents", {"query": "call +90 532 111 22 33"})], "OK."])
    graph = ParkingAgent(llm=llm, retriever=lambda q, k: queries.append(q) or kb.search(q, k), repo=repo,
                         guardrails=guardrails).build()
    chat(graph, "a4", "Where is the car park?")
    assert queries and "532 111" not in queries[0] and "<PHONE_NUMBER>" in queries[0]


def test_start_booking_hands_over_to_the_booking_form_with_the_kind(repo, kb, guardrails):
    graph, llm = build(repo, kb, guardrails, [[("start_booking", {"kind": "charging"})]])
    st = chat(graph, "a5", "I'd like to reserve something for my electric car")
    assert st["intent"] == "booking" and st["booking"]["type"] == "charging"
    assert "first name" in st["answer"] and len(llm.calls) == 1
    st = chat(graph, "a5", "Ali Veli")  # the form continues without the LLM
    assert st["route_source"] == "booking_form" and len(llm.calls) == 1


def test_start_booking_is_ignored_while_a_booking_is_open(repo, kb, guardrails):
    graph, llm = build(repo, kb, guardrails, [[("start_booking", {"kind": "day_pass"})],
                                              [("start_booking", {"kind": "charging"})], "It starts at entry."])
    chat(graph, "a6", "Book a day pass please")
    st = chat(graph, "a6", "When does my 24 hours start?")
    assert st["booking"]["type"] == "day_pass" and "Back to your booking" in st["answer"]
    assert "already in progress" in llm.tool_results()


def test_an_answer_without_any_tool_goes_to_the_rule_router(repo, kb, guardrails):
    graph, _ = build(repo, kb, guardrails, ["Parking is 5 USD."])
    st = chat(graph, "a7", "How much is parking for 5 hours?")
    assert st["route_source"] == "rules" and st["tools_used"] == ["get_prices", "search_documents"]
    assert "18 USD" in st["answer"]  # the wrong ungrounded number never reaches the user


def test_llm_failure_falls_back_to_rules_and_facts(repo, kb, guardrails):
    graph, _ = build(repo, kb, guardrails, [], fail=True)
    st = chat(graph, "a8", "How much is parking for 5 hours?")
    assert st["route_source"] == "rules" and "router agent" in st["llm_error"] and "18 USD" in st["answer"]


@pytest.mark.parametrize("steps", [3])
def test_the_agent_loop_is_bounded(repo, kb, guardrails, steps):
    graph, llm = build(repo, kb, guardrails, [[("search_documents", {"query": "x"})]] * 10)
    st = chat(graph, "a9", "Tell me everything")
    assert st["agent_steps"] == steps and "respond" in st["timings"] and len(llm.calls) == steps + 1
