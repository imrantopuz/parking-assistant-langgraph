"""Admin agent -> MCP server: record an approved reservation (Stage 3).

The MCP server's tools are loaded as LangChain tools with langchain-mcp-adapters, and the admin agent calls
`record_confirmed_reservation` itself after an approval. The LLM does not choose this call: writing to the
reservations file is a fixed step of the approval, done by code with the reservation's own data.
"""
from __future__ import annotations

import asyncio
import contextvars
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime

from parkwise.config import Settings

log = logging.getLogger(__name__)
for _noisy in ("mcp.client.streamable_http", "httpx"):  # one line per MCP message is too much
    logging.getLogger(_noisy).setLevel(logging.WARNING)
TOOL = "record_confirmed_reservation"


class RecorderError(RuntimeError):
    """The MCP server could not be reached or refused the call; the recording will be retried."""


def entry_for(request: dict) -> dict:
    """The tool arguments for an approval request joined with its reservation (see ApprovalStore.get)."""
    res, kind = request["reservation"], request["kind"]
    if kind == "day_pass":
        start, end = datetime.combine(date.fromisoformat(res["pass_date"]), datetime.min.time()), None
    else:
        start, end = datetime.fromisoformat(res["start_ts"]), datetime.fromisoformat(res["end_ts"])
    return {"reference": request["reference"], "kind": kind, "name": f"{res['name']} {res['surname']}",
            "car_plate": res["car_plate"], "start": start.isoformat(), "end": end.isoformat() if end else None,
            "approved_at": datetime.fromisoformat(request["decided_at"]).isoformat()}


def _parse(result) -> dict:
    """langchain-mcp-adapters returns the tool's JSON as text (or content blocks, depending on the version)."""
    if isinstance(result, tuple):
        result = result[0]
    if isinstance(result, list):
        result = "".join(b.get("text", "") if isinstance(b, dict) else str(getattr(b, "text", b)) for b in result)
    if isinstance(result, dict):
        return result
    try:
        return json.loads(result)
    except (TypeError, json.JSONDecodeError) as exc:
        raise RecorderError(f"unexpected answer from the MCP server: {str(result)[:200]}") from exc


class Recorder:
    def record(self, entry: dict) -> dict:
        raise NotImplementedError


class DisabledRecorder(Recorder):
    """No MCP_URL configured: nothing is recorded (status 'disabled')."""

    def record(self, entry: dict) -> dict:
        return {"status": "disabled"}


class McpRecorder(Recorder):
    def __init__(self, url: str, token: str, timeout_s: float = 10):
        self.url, self._token, self.timeout_s = url, token, timeout_s

    def _client(self):
        from langchain_mcp_adapters.client import MultiServerMCPClient

        return MultiServerMCPClient({"parkwise": {
            "transport": "streamable_http", "url": self.url, "timeout": self.timeout_s,
            "headers": {"Authorization": f"Bearer {self._token}"}}})

    async def _call(self, entry: dict) -> dict:
        tools = {t.name: t for t in await self._client().get_tools()}
        if TOOL not in tools:
            raise RecorderError(f"the MCP server has no tool {TOOL}")
        return _parse(await tools[TOOL].ainvoke(entry))

    def record(self, entry: dict) -> dict:
        try:
            out = _run_sync(lambda: asyncio.wait_for(self._call(entry), timeout=self.timeout_s * 2))
        except RecorderError:
            raise
        except BaseException as exc:  # connection refused, 401, timeout, ExceptionGroup from the MCP client ...
            if isinstance(exc, KeyboardInterrupt | SystemExit):
                raise
            raise RecorderError(_root_cause(exc)) from exc
        if out.get("status") not in ("written", "duplicate"):
            raise RecorderError(f"rejected by the MCP server: {out.get('error', out)}")
        return out


def _run_sync(make_coro):
    """Run a coroutine from synchronous code. Inside a running event loop (an async FastAPI endpoint)
    asyncio.run() is not allowed, so the coroutine then runs in its own loop on a worker thread."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(make_coro())
    ctx = contextvars.copy_context()  # the trace context goes along, so the MCP call stays in the same trace
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(ctx.run, lambda: asyncio.run(make_coro())).result()


def _root_cause(exc: BaseException) -> str:
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    return f"{type(exc).__name__}: {exc}"[:200]


def get_recorder(settings: Settings) -> Recorder:
    if not settings.mcp_url:
        return DisabledRecorder()
    if not settings.mcp_token:
        log.warning("MCP_URL is set but MCP_TOKEN is not: reservations will not be recorded")
        return DisabledRecorder()
    return McpRecorder(settings.mcp_url, settings.mcp_token.get_secret_value(), settings.mcp_timeout_s)
