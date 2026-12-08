import pytest

from parkwise.graph.agent import ParkingAgent, add_assistant_message, chat, thread
from tests.fakes import RecordingChatModel


@pytest.fixture
def graph_and_llm(repo, kb, guardrails, fake_llm):
    agent = ParkingAgent(llm=fake_llm, retriever=kb.search, repo=repo, guardrails=guardrails)
    return agent.build(), fake_llm


def test_static_question_uses_retrieval_and_llm(graph_and_llm):
    graph, llm = graph_and_llm
    st = chat(graph, "s1", "What is the height limit on the upper floors?")
    assert st["intent"] == "static" and st["answer"] == "Here is the answer."
    assert "floors_layout#height_limits" in st["sources"]
    assert "CONTEXT:" in llm.last_prompt and "2.1 metres" in llm.last_prompt
    assert set(st["timings"]) >= {"input_guard", "router_agent", "rule_router", "respond", "output_guard"}


def test_dynamic_question_sends_exact_quote_to_llm(graph_and_llm):
    graph, llm = graph_and_llm
    st = chat(graph, "s2", "How much is parking for 2 hours and 10 minutes?")
    assert st["intent"] == "dynamic" and st["fact_values"]["quote_total"] == 12
    assert "TOTAL = 12 USD" in llm.last_prompt


def test_card_number_is_blocked_before_any_llm_call(graph_and_llm):
    graph, llm = graph_and_llm
    st = chat(graph, "s3", "Here is my card: 4111 1111 1111 1111")
    assert st["blocked"] and st["block_reason"] == "payment_card"
    assert llm.calls == []
    assert "4111" not in str(graph.get_state({"configurable": {"thread_id": "s3"}}).values["messages"])


def test_pii_is_masked_before_reaching_llm(graph_and_llm):
    graph, llm = graph_and_llm
    chat(graph, "s4", "My phone is +90 532 111 22 33, where is the car park?")
    assert "532 111" not in llm.last_prompt and "<PHONE_NUMBER>" in llm.last_prompt


def test_booking_over_several_turns_keeps_state_per_session(graph_and_llm):
    graph, llm = graph_and_llm
    for msg in ["Book a day pass in 3 days", "Ali Veli", "34 KLM 482"]:
        st = chat(graph, "s5", msg)
    assert st["intent"] == "booking" and "Ali Veli" in st["answer"] and "34 KLM 482" in st["answer"]
    other = chat(graph, "s6", "yes")  # another session has no booking to confirm
    assert other["intent"] != "booking" or other.get("booking_created") is None
    st = chat(graph, "s5", "yes")
    assert st["booking_created"]["status"] == "pending_approval"
    assert llm.calls == [] or all("Ali" not in str(c) for c in llm.calls)  # booking data never sent to the LLM


def test_question_during_booking_is_answered_with_reminder(graph_and_llm):
    graph, _ = graph_and_llm
    chat(graph, "s7", "Book a day pass in 3 days")
    st = chat(graph, "s7", "When does my 24 hours start?")
    assert st["intent"] == "static" and "Back to your booking" in st["answer"]


def test_llm_failure_falls_back_to_computed_facts(repo, kb, guardrails):
    graph = ParkingAgent(llm=RecordingChatModel(fail=True), retriever=kb.search, repo=repo,
                         guardrails=guardrails).build()
    st = chat(graph, "s8", "How much is parking for 5 hours?")
    assert st["llm_error"] and "18 USD" in st["answer"]


def test_retrieval_failure_still_answers_from_sql(repo, guardrails):
    def broken_retriever(query, k):
        raise ConnectionError("Failed to connect to Ollama")

    graph = ParkingAgent(llm=RecordingChatModel(fail=True), retriever=broken_retriever, repo=repo,
                         guardrails=guardrails).build()
    st = chat(graph, "s9", "How much is parking for 2 hours and 10 minutes?")
    assert "12 USD" in st["answer"] and "retrieval" in st["llm_error"]
    st = chat(graph, "s10", "Where can I park a camper van?")
    assert st["answer"] and st["sources"] == []


def test_price_check_replaces_a_wrong_llm_total(repo, kb, guardrails):
    graph = ParkingAgent(llm=RecordingChatModel(reply="You would pay 57 USD in total."), retriever=kb.search,
                         repo=repo, guardrails=guardrails).build()
    st = chat(graph, "p1", "I have a day pass and stay 26 hours. What do I pay in total?")
    assert st["price_check"] == "corrected"
    assert "54 USD" in st["answer"] and "57" not in st["answer"]


def test_price_check_keeps_a_correct_llm_answer_and_static_gets_core_rules(repo, kb, guardrails):
    llm = RecordingChatModel(reply="That costs 12 USD.")
    graph = ParkingAgent(llm=llm, retriever=kb.search, repo=repo, guardrails=guardrails).build()
    st = chat(graph, "p2", "How much is parking for 2 hours and 10 minutes?")
    assert st["price_check"] == "ok" and st["answer"] == "That costs 12 USD."
    st = chat(graph, "p3", "How is my parking time rounded?")
    assert st["intent"] == "static" and st["price_check"] is None
    assert "every started hour billed as a full hour" in llm.last_prompt


def test_rule_paths_run_the_expected_nodes_in_order(graph_and_llm):
    """A model without tool calling: the rule router (safety net) routes every turn."""
    graph, _ = graph_and_llm
    static = chat(graph, "o1", "What is the height limit on the upper floors?")
    assert list(static["timings"]) == ["input_guard", "router_agent", "rule_router", "respond", "finalize",
                                       "output_guard"]
    assert static["route_source"] == "rules" and static["tools_used"] == ["search_documents"]
    dynamic = chat(graph, "o2", "How much is parking for 5 hours?")
    assert dynamic["tools_used"] == ["get_prices", "search_documents"] and dynamic["intent"] == "dynamic"
    booking = chat(graph, "o3", "Book a day pass in 3 days")["timings"]
    assert list(booking) == ["input_guard", "router_agent", "rule_router", "booking", "output_guard"]
    blocked = chat(graph, "o4", "card 4111 1111 1111 1111")["timings"]
    assert list(blocked) == ["input_guard", "output_guard"]


def test_checkpointer_keeps_history_per_session(graph_and_llm):
    graph, _ = graph_and_llm
    chat(graph, "h1", "What is the height limit on the upper floors?")
    chat(graph, "h1", "And for vans?")
    history = graph.get_state(thread("h1")).values["messages"]
    assert [m.type for m in history] == ["human", "ai", "human", "ai"]
    assert graph.get_state(thread("h2")).values == {}


def test_the_graph_is_a_langgraph_state_graph(graph_and_llm):
    graph, _ = graph_and_llm
    nodes = set(graph.get_graph().nodes)
    assert {"input_guard", "router_agent", "tools", "rule_router", "booking", "finalize", "output_guard"} <= nodes
    assert "router_agent" in graph.get_graph().draw_mermaid()


def test_confirmed_booking_is_escalated_to_the_admin_agent_with_the_session(repo, guardrails, kb, fake_llm):
    sent = []
    agent = ParkingAgent(llm=fake_llm, retriever=kb.search, repo=repo, guardrails=guardrails,
                         escalate=lambda created, sid: sent.append((created["reference"], sid)) or {"reference": "x"})
    graph = agent.build()
    for msg in ["Book a day pass in 3 days", "Ali Veli", "34 KLM 482", "yes"]:
        st = chat(graph, "user-42", msg)
    assert sent == [(st["booking_created"]["reference"], "user-42")] and st["approval"] == {"reference": "x"}
    assert "to the administrator for approval" in st["answer"]


def test_escalation_failure_keeps_the_booking_and_says_so(repo, guardrails, kb, fake_llm):
    def broken(created, sid):
        raise RuntimeError("admin agent down")

    graph = ParkingAgent(llm=fake_llm, retriever=kb.search, repo=repo, guardrails=guardrails, escalate=broken).build()
    for msg in ["Book a day pass in 3 days", "Ali Veli", "34 KLM 482", "yes"]:
        st = chat(graph, "user-43", msg)
    assert st["booking_created"]["status"] == "pending_approval" and "staff will review it" in st["answer"]


def test_administrator_messages_are_added_to_existing_sessions_only(graph_and_llm):
    graph, _ = graph_and_llm
    chat(graph, "known", "Where is the car park?")
    assert add_assistant_message(graph, "known", "Good news: approved")
    assert graph.get_state(thread("known")).values["messages"][-1].content == "Good news: approved"
    assert not add_assistant_message(graph, "unknown", "approved")
