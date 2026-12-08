"""Test doubles: a chat model that records the prompts it receives."""
from __future__ import annotations

from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult


class RecordingChatModel(BaseChatModel):
    reply: str = "OK"
    fail: bool = False
    calls: list[list[BaseMessage]] = []

    def __init__(self, **kwargs: Any):
        super().__init__(**kwargs)
        self.calls = []

    @property
    def _llm_type(self) -> str:
        return "recording-fake"

    def _generate(self, messages: list[BaseMessage], stop=None, run_manager=None, **kwargs: Any) -> ChatResult:
        self.calls.append(list(messages))
        if self.fail:
            raise ConnectionError("LLM is down")
        return ChatResult(generations=[ChatGeneration(message=AIMessage(self.reply))])

    @property
    def last_prompt(self) -> str:
        return "\n".join(str(m.content) for m in self.calls[-1]) if self.calls else ""


class RecordingMailer:
    """Collects e-mails instead of sending them."""

    def __init__(self, status: str = "sent"):
        self.sent, self.status = [], status

    def send(self, email) -> str:
        self.sent.append(email)
        return self.status


class ScriptedToolModel(BaseChatModel):
    """A tool-calling chat model that plays a script: each call returns the next AIMessage.

    A script item is either text (a final answer) or a list of (tool name, args) pairs (tool calls).
    bind_tools returns the model itself, so the graph's router agent can use it."""
    script: list = []
    fail: bool = False
    calls: list[list[BaseMessage]] = []
    bound_tools: list[str] = []

    def __init__(self, **kwargs: Any):
        super().__init__(**kwargs)
        self.calls, self.bound_tools = [], []

    @property
    def _llm_type(self) -> str:
        return "scripted-tool-fake"

    def bind_tools(self, tools, **kwargs: Any):
        self.bound_tools = [getattr(t, "__name__", getattr(t, "name", str(t))) for t in tools]
        return self

    def _generate(self, messages: list[BaseMessage], stop=None, run_manager=None, **kwargs: Any) -> ChatResult:
        self.calls.append(list(messages))
        if self.fail:
            raise ConnectionError("LLM is down")
        step = self.script[min(len(self.calls), len(self.script)) - 1] if self.script else "OK"
        if isinstance(step, str):
            msg = AIMessage(step)
        else:
            msg = AIMessage("", tool_calls=[{"name": n, "args": a, "id": f"call_{len(self.calls)}_{i}", "type": "tool_call"}
                                            for i, (n, a) in enumerate(step)])
        return ChatResult(generations=[ChatGeneration(message=msg)])

    def tool_results(self) -> str:
        """Text of every tool result the model has seen."""
        return "\n".join(str(m.content) for call in self.calls for m in call if m.type == "tool")
