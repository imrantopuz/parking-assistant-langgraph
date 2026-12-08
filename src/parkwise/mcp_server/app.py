"""ParkWise reservations MCP server (Python, FastAPI + the official MCP SDK, Streamable HTTP transport).

    POST /mcp     MCP endpoint (JSON-RPC). Needs "Authorization: Bearer <MCP_TOKEN>"
    GET  /health  liveness for Docker and the smoke test (no data, no token)

Tools:
    record_confirmed_reservation  append "Name | Car Number | Reservation Period | Approval Time" (idempotent)
    get_recorded_reservation      read back the line of one reference

Security: shared-secret bearer token checked in constant time on every MCP request, a lockout after repeated
failed tokens per client address, Host-header checks against DNS rebinding, a request size limit, strict
input validation, no personal data in the logs. The container runs as a non-root user on a read-only file
system, reachable only from the Docker network and 127.0.0.1.

Run: uvicorn parkwise.mcp_server.app:app --port 8100
"""
from __future__ import annotations

import logging
import secrets
import threading
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from datetime import datetime

from fastapi import FastAPI
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import BaseModel, ValidationError
from starlette.responses import JSONResponse

from parkwise.mcp_server.config import McpServerSettings, get_server_settings
from parkwise.mcp_server.ledger import Ledger, ReservationEntry
from parkwise.observability import set_attributes, setup_tracing, span

log = logging.getLogger("parkwise.mcp")


class RecordResult(BaseModel):
    status: str  # written / duplicate / rejected
    reference: str | None = None
    line: str | None = None
    error: str | None = None


class LookupResult(BaseModel):
    found: bool
    reference: str
    line: str | None = None


class BearerAuth:
    """ASGI middleware: every path except the open ones needs the bearer token."""

    def __init__(self, app, token: str, open_paths: frozenset[str] = frozenset({"/health"}), max_failed: int = 10,
                 window_s: float = 60.0):
        self.app, self.token, self.open_paths = app, token, open_paths
        self.max_failed, self.window_s = max_failed, window_s
        self._failed: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def _blocked(self, client: str, now: float) -> bool:
        with self._lock:
            q = self._failed[client]
            while q and now - q[0] > self.window_s:
                q.popleft()
            return len(q) >= self.max_failed

    def _fail(self, client: str, now: float) -> None:
        with self._lock:
            self._failed[client].append(now)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] in self.open_paths:
            return await self.app(scope, receive, send)
        client = (scope.get("client") or ("?", 0))[0]
        now = time.monotonic()
        if self._blocked(client, now):
            log.warning("MCP request refused: too many failed tokens from %s", client)
            return await JSONResponse({"error": "too many failed attempts"}, status_code=429,
                                      headers={"Retry-After": str(int(self.window_s))})(scope, receive, send)
        auth = dict(scope.get("headers") or []).get(b"authorization", b"").decode("latin-1")
        given = auth[7:] if auth.lower().startswith("bearer ") else ""
        if not secrets.compare_digest(given.encode(), self.token.encode()):
            self._fail(client, now)
            log.warning("MCP request refused: missing or wrong token from %s", client)
            return await JSONResponse({"error": "unauthorized"}, status_code=401,
                                      headers={"WWW-Authenticate": "Bearer"})(scope, receive, send)
        return await self.app(scope, receive, send)


def build_mcp(ledger: Ledger, settings: McpServerSettings) -> FastMCP:
    mcp = FastMCP(
        "parkwise-reservations",
        instructions="Records reservations of ParkWise Central after the administrator approved them.",
        stateless_http=True, json_response=True, max_request_body_size=settings.mcp_max_request_bytes,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=True,
                                                     allowed_hosts=settings.allowed_hosts, allowed_origins=[]),
    )

    @mcp.tool(annotations=ToolAnnotations(title="Record a confirmed reservation", readOnlyHint=False,
                                          destructiveHint=False, idempotentHint=True, openWorldHint=False))
    def record_confirmed_reservation(reference: str, kind: str, name: str, car_plate: str, start: datetime,
                                     approved_at: datetime, end: datetime | None = None) -> RecordResult:
        """Append one approved reservation to the reservations file as
        'Name | Car Number | Reservation Period | Approval Time'. Calling it again with the same reference
        writes nothing and returns status 'duplicate'."""
        with span("mcp.record_confirmed_reservation", kind="TOOL", reference=reference[:20]) as current:
            try:
                entry = ReservationEntry(reference=reference, kind=kind, name=name, car_plate=car_plate, start=start,
                                         end=end, approved_at=approved_at)
            except ValidationError as exc:
                problems = "; ".join(f"{'.'.join(map(str, e['loc'])) or 'entry'}: {e['msg']}" for e in exc.errors())
                log.warning("Rejected reservation %s: %s", reference[:20], problems)
                set_attributes(current, status="rejected")
                return RecordResult(status="rejected", error=problems)
            status, line = ledger.record(entry)
            set_attributes(current, status=status)  # no line: it holds the name and the plate
            log.info("Reservation %s %s", entry.reference, status)  # the reference only: no personal data in logs
            return RecordResult(status=status, reference=entry.reference, line=line)

    @mcp.tool(annotations=ToolAnnotations(title="Read a recorded reservation", readOnlyHint=True,
                                          openWorldHint=False))
    def get_recorded_reservation(reference: str) -> LookupResult:
        """Return the line recorded for a reservation reference, if any."""
        with span("mcp.get_recorded_reservation", kind="TOOL", reference=reference[:20]) as current:
            line = ledger.lookup(reference)
            set_attributes(current, found=line is not None)
            return LookupResult(found=line is not None, reference=reference.strip().upper()[:20], line=line)

    return mcp


def create_app(settings: McpServerSettings | None = None) -> FastAPI:
    settings = settings or get_server_settings()
    token = settings.require_token()
    logging.basicConfig(level=settings.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    for noisy in ("mcp.server.streamable_http", "mcp.server.lowlevel.server", "mcp.server.streamable_http_manager"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    ledger = Ledger(settings.mcp_ledger_path)
    mcp = build_mcp(ledger, settings)
    mcp_app = mcp.streamable_http_app()  # serves /mcp

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        async with mcp.session_manager.run():
            log.info("MCP server ready; ledger at %s (%d entries)", ledger.path, ledger.count())
            yield

    app = FastAPI(title="ParkWise reservations MCP server", lifespan=lifespan, docs_url=None, redoc_url=None,
                  openapi_url=None)

    @app.get("/health")
    def health() -> dict:
        return {"status": "ok", "ledger_writable": _writable(ledger)}

    app.mount("/", mcp_app)
    app.add_middleware(BearerAuth, token=token, max_failed=settings.mcp_max_failed_auth)
    setup_tracing(settings, "parkwise-mcp", app=app)  # added last = outermost: rejected requests are traced too
    app.state.ledger, app.state.mcp = ledger, mcp
    return app


def _writable(ledger: Ledger) -> bool:
    try:
        ledger.path.parent.mkdir(parents=True, exist_ok=True)
        with open(ledger.lock_path, "a"):
            return True
    except OSError:
        return False


def __getattr__(name: str):
    # `uvicorn parkwise.mcp_server.app:app` builds the app on first access, so importing this module (tests,
    # tooling) does not require MCP_TOKEN.
    if name == "app":
        globals()["app"] = create_app()
        return globals()["app"]
    raise AttributeError(name)


class BackgroundServer:
    """Run the MCP server in a thread on a free local port (tests, evaluation, local demos)."""

    def __init__(self, settings: McpServerSettings):
        import socket

        import uvicorn

        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.app = create_app(settings)
        self.url = f"http://127.0.0.1:{self.port}/mcp"
        self._server = uvicorn.Server(uvicorn.Config(self.app, host="127.0.0.1", port=self.port, log_level="warning",
                                                     lifespan="on"))
        self._thread = threading.Thread(target=self._server.run, daemon=True)

    def __enter__(self) -> BackgroundServer:
        self._thread.start()
        deadline = time.monotonic() + 15
        while not self._server.started:
            if time.monotonic() > deadline or not self._thread.is_alive():
                raise RuntimeError("MCP server did not start")
            time.sleep(0.05)
        return self

    def __exit__(self, *exc) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=10)
