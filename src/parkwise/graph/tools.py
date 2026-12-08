"""The router agent's tools (Stage 4).

The LLM chooses which tools to call; the tools themselves are plain code. Prices, counts and availability are
computed from SQL for the user's own message (the same code as before), so a tool never depends on how the
LLM rephrased the question, and no number in a tool result comes from the LLM.

    search_documents(query)   RAG: policy chunks from the vector store, plus core rules from SQL
    get_prices()              exact quote for the stay in the user's message, tariffs, limits, opening hours
    check_availability()      live free spaces / chargers / day passes for the time in the user's message
    start_booking(kind)       hand the conversation to the booking form (no LLM sees booking data)
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

from langchain_core.documents import Document
from pydantic import BaseModel, Field

from parkwise.db.repository import ParkingRepository
from parkwise.graph.facts import availability_facts, build_facts, core_facts

log = logging.getLogger(__name__)

Retriever = Callable[[str, int], list[Document]]


class search_documents(BaseModel):  # noqa: N801 - the class name is the tool name the LLM sees
    """Search the car park's documents (rules, policies, floors, payment, cancellation, EV charging, contact).
    Use it for every question about how something works or is allowed."""
    query: str = Field(description="What to look for, in a few words")


class get_prices(BaseModel):  # noqa: N801
    """Exact prices from the billing system: a computed quote for the stay the user describes, hourly tariffs,
    day pass and charging prices, fees, limits, capacity and opening hours. Use it for any question about cost."""


class check_availability(BaseModel):  # noqa: N801
    """Live availability from the database: free parking spaces now, free chargers or day passes for the date
    and time the user mentions."""


class start_booking(BaseModel):  # noqa: N801
    """Start the booking form. Only when the user asks to book or reserve a day pass or an EV charging slot
    now; never for questions about booking."""
    kind: Literal["day_pass", "charging", "unknown"] = Field(default="unknown",
                                                             description="What the user wants to book")


TOOL_SCHEMAS = [search_documents, get_prices, check_availability, start_booking]
TOOL_NAMES = {t.__name__ for t in TOOL_SCHEMAS}
LIVE_DATA_TOOLS = {"get_prices", "check_availability"}


@dataclass
class ToolOutput:
    """The text the LLM reads, plus what the graph keeps in its state."""
    content: str
    context: list[dict] = field(default_factory=list)
    facts: list[str] = field(default_factory=list)
    values: dict = field(default_factory=dict)
    booking_kind: str | None = None
    error: str | None = None


class ToolBox:
    def __init__(self, retriever: Retriever, repo: ParkingRepository, k: int = 4):
        self.retriever, self.repo, self.k = retriever, repo, k

    def run(self, name: str, args: dict, user_input: str) -> ToolOutput:
        if name == "search_documents":
            return self.search_documents(str(args.get("query") or user_input))
        if name == "get_prices":
            return self.get_prices(user_input)
        if name == "check_availability":
            return self.check_availability(user_input)
        if name == "start_booking":
            kind = args.get("kind")
            return ToolOutput("The booking form takes over now.",
                              booking_kind=kind if kind in ("day_pass", "charging") else None)
        return ToolOutput(f"Unknown tool {name}.", error=f"unknown tool {name}")

    def search_documents(self, query: str, k: int | None = None) -> ToolOutput:
        try:
            docs = self.retriever(query, k or self.k)
        except Exception as exc:  # vector store or embedding model down: the core rules from SQL still answer
            log.error("Retrieval failed: %s: %s", type(exc).__name__, exc)
            facts = core_facts(self.repo)[0]
            return ToolOutput("Document search is unavailable. FACTS:\n" + _lines(facts), facts=facts,
                              error=f"retrieval: {type(exc).__name__}: {exc}")
        ctx = [{"chunk_id": d.metadata.get("chunk_id"), "score": d.metadata.get("score"), "text": d.page_content}
               for d in docs]
        # Core rules from SQL (billing, booking duty, opening hours ...) always come with the documents, so a
        # missed retrieval cannot lead to an invented rule.
        facts = core_facts(self.repo)[0]
        chunks = "\n\n".join(f"[{c['chunk_id']}]\n{c['text']}" for c in ctx) or "(no matching documents)"
        return ToolOutput(f"DOCUMENTS:\n{chunks}\n\nFACTS (always correct):\n{_lines(facts)}", context=ctx, facts=facts)

    def get_prices(self, user_input: str) -> ToolOutput:
        r = build_facts(user_input, self.repo)
        return ToolOutput("FACTS (computed by the billing system; give a QUOTE's TOTAL exactly):\n" + _lines(r.facts),
                          facts=r.facts, values=r.values)

    def check_availability(self, user_input: str) -> ToolOutput:
        facts, values = availability_facts(user_input, self.repo, force=True)
        return ToolOutput("FACTS (live from the database):\n" + _lines(facts), facts=facts, values=values)


def _lines(facts: list[str]) -> str:
    return "\n".join(f"- {f}" for f in facts) or "(none)"
