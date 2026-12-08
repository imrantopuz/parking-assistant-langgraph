"""Observability (Stage 4): OpenTelemetry traces of every component, sent to a self-hosted Arize Phoenix.

    OBSERVABILITY=phoenix  PHOENIX_COLLECTOR_ENDPOINT=http://localhost:6006

What is traced:
- the conversation graph and the reservation workflow node by node, every LLM call (prompt, answer,
  tokens), every tool call and retrieval (OpenInference LangChain instrumentation, which covers LangGraph);
- one root span per chat turn ("chat_turn") and per workflow step ("reservation.start" / ".decide" /
  ".retry_record") with route_source, tools_used, intent, reference, decision and record_status;
- HTTP requests of the API and the MCP server (FastAPI) and the outgoing calls between them (httpx), so
  the MCP server's spans join the approval's trace (W3C trace context).

Traces are grouped as Phoenix sessions: a chat session's turns by its session id, a reservation's whole
life by "reservation:DP-000678".

Privacy: personal data is removed before a span leaves the process. The exporter is wrapped:
1. structured fields are replaced by key: the raw message, tokens, and a person's name / surname / plate;
2. the names and plates found in step 1 are remembered and removed wherever else they appear (summaries,
   e-mail texts), because a small NER model does not recognise every name in free text;
3. every remaining text is masked with the chatbot's own PII detector (Presidio: names, phones, e-mails,
   cards, Turkish plates) and token=/Bearer secrets are cut out of URLs and headers.
Off by default (OBSERVABILITY=off): no provider, no exporter, no cost; the span helpers below are no-ops.
"""
from __future__ import annotations

import json
import logging
import re
import threading
from collections import OrderedDict
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from functools import lru_cache
from typing import Any

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import Event, ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter, SpanExportResult

log = logging.getLogger(__name__)

TRACER_NAME = "parkwise"
REDACTED = "<REDACTED>"

# Keys whose values are always removed, wherever they appear in a traced JSON value.
SECRET_KEYS = {"user_input", "allow_values", "token", "mcp_token", "admin_token", "authorization"}
# In a dict describing a person (it has one of these keys), these values are removed too.
PERSON_MARKERS = {"surname", "car_plate"}
PERSON_KEYS = {"name", "surname", "car_plate"}
# Attributes that never hold free text: not masked (ids, kinds, model names, HTTP method/route ...).
_NO_TEXT = re.compile(r"(^|\.)(id|kind|mime_type|model_name|provider|system|method|route|status_code|scheme|"
                      r"name|version|port|flavor|host)$|session\.id$|\.span\.kind$")
_TOKEN_IN_URL = re.compile(r"(token=)[^&\s\"']+", re.I)
_BEARER = re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]+", re.I)


# ------------------------------------------------------------------------------------------- redaction
class Redactor:
    """Removes personal data from span attributes. `mask` is a text masker (the PII detector's mask)."""

    def __init__(self, mask=None, cache_size: int = 4096, known_size: int = 2000):
        self._mask = mask
        self._cached = lru_cache(maxsize=cache_size)(self._mask_text)
        self._known: OrderedDict[str, None] = OrderedDict()  # recent person values (bounded)
        self._known_size = known_size
        self._known_re: re.Pattern | None = None
        self._lock = threading.Lock()

    def learn(self, spans: Sequence[ReadableSpan]) -> None:
        """Remember the person values (name, surname, plate) in the structured fields of these spans."""
        found: set[str] = set()
        for s in spans:
            for value in (s.attributes or {}).values():
                if isinstance(value, str) and value.lstrip()[:1] in "{[" and ("surname" in value or "car_plate" in value):
                    try:
                        _collect_people(json.loads(value), found)
                    except ValueError:
                        continue
        new = {v for v in found if len(v) >= 2} - set(self._known)
        if not new:
            return
        with self._lock:
            for v in new:
                self._known[v] = None
            while len(self._known) > self._known_size:
                self._known.popitem(last=False)
            ordered = sorted(self._known, key=len, reverse=True)  # "Ali Veli" before "Ali"
            self._known_re = re.compile(r"(?<!\w)(" + "|".join(map(re.escape, ordered)) + r")(?!\w)", re.I)

    def redact_value(self, key: str, value: Any) -> Any:
        if isinstance(value, str):
            return self.redact_text(key, value)
        if isinstance(value, Sequence) and not isinstance(value, bytes):
            return tuple(self.redact_text(key, v) if isinstance(v, str) else v for v in value)
        return value

    def redact_text(self, key: str, text: str) -> str:
        if key.split(".")[-1].lower() in SECRET_KEYS:
            return REDACTED
        if _NO_TEXT.search(key):
            return text
        masked = self._cached(text)
        known = self._known_re
        return known.sub(REDACTED, masked) if known is not None else masked

    def _mask_text(self, text: str) -> str:
        text = _BEARER.sub(r"\1" + REDACTED, _TOKEN_IN_URL.sub(r"\1" + REDACTED, text))
        stripped = text.lstrip()
        if stripped[:1] in "{[":
            try:
                text = json.dumps(_redact_json(json.loads(text)), ensure_ascii=False)
            except ValueError:
                pass
        if self._mask is not None and len(text) > 2:
            text = self._mask(text)[0]
        return text

    def redact_attributes(self, attributes: Mapping[str, Any] | None) -> dict[str, Any]:
        return {k: self.redact_value(k, v) for k, v in (attributes or {}).items()}


def _collect_people(obj: Any, found: set[str]) -> None:
    if isinstance(obj, dict):
        if PERSON_MARKERS & set(obj):
            values = [obj.get(k) for k in ("name", "surname", "car_plate")]
            found.update(v.strip() for v in values if isinstance(v, str) and v.strip())
            if isinstance(obj.get("name"), str) and isinstance(obj.get("surname"), str):
                found.add(f"{obj['name']} {obj['surname']}".strip())
        for v in obj.values():
            _collect_people(v, found)
    elif isinstance(obj, list):
        for v in obj:
            _collect_people(v, found)


def _redact_json(obj: Any) -> Any:
    if isinstance(obj, dict):
        person = bool(PERSON_MARKERS & set(obj))
        out = {}
        for k, v in obj.items():
            if k.lower() in SECRET_KEYS or (person and k in PERSON_KEYS):
                out[k] = REDACTED if v not in (None, "", [], {}) else v
            else:
                out[k] = _redact_json(v)
        return out
    if isinstance(obj, list):
        return [_redact_json(v) for v in obj]
    return obj


class RedactingExporter(SpanExporter):
    """Wraps the real exporter; every span is copied with redacted attributes and events before export."""

    def __init__(self, inner: SpanExporter, redactor: Redactor):
        self.inner, self.redactor = inner, redactor

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        self.redactor.learn(spans)  # first the whole batch: a name may first appear in a later span
        return self.inner.export([self._redact(s) for s in spans])

    def _redact(self, s: ReadableSpan) -> ReadableSpan:
        r = self.redactor
        events = [Event(e.name, r.redact_attributes(e.attributes), e.timestamp) for e in s.events]
        return ReadableSpan(name=s.name, context=s.context, parent=s.parent, resource=s.resource,
                            attributes=r.redact_attributes(s.attributes), events=events, links=s.links,
                            kind=s.kind, status=s.status, start_time=s.start_time, end_time=s.end_time,
                            instrumentation_scope=s.instrumentation_scope)

    def shutdown(self) -> None:
        self.inner.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self.inner.force_flush(timeout_millis)


# ------------------------------------------------------------------------------------------------ setup
_provider: TracerProvider | None = None


def setup_tracing(settings, service_name: str, app=None, exporter: SpanExporter | None = None,
                  mask=None) -> TracerProvider | None:
    """Start tracing for this process if OBSERVABILITY=phoenix (or an exporter is given, in tests).

    Idempotent: the provider and the LangChain/httpx instrumentation are set up once per process; a
    FastAPI app passed in is instrumented whenever tracing is active in the process (one app per call)."""
    global _provider
    if _provider is None and exporter is None and getattr(settings, "observability", "off") != "phoenix":
        return None
    if _provider is None:
        if exporter is None:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

            endpoint = settings.phoenix_collector_endpoint.rstrip("/") + "/v1/traces"
            key = getattr(settings, "phoenix_api_key", "")
            exporter = OTLPSpanExporter(endpoint=endpoint, headers={"authorization": f"Bearer {key}"} if key else None)
            log.info("Tracing to Phoenix at %s (project %s)", endpoint, settings.phoenix_project)
        if mask is None and getattr(settings, "observability_pii_mask", True):
            from parkwise.guardrails.pii import get_pii_detector

            mask = get_pii_detector().mask
        resource = Resource.create({"service.name": service_name,
                                    "openinference.project.name": settings.phoenix_project})
        provider = TracerProvider(resource=resource)
        provider.add_span_processor(BatchSpanProcessor(RedactingExporter(exporter, Redactor(mask))))
        _instrument_libraries(provider)
        _provider = provider
    if app is not None:
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

        FastAPIInstrumentor.instrument_app(app, tracer_provider=_provider, excluded_urls="health,healthz",
                                           exclude_spans=["receive", "send"])
    return _provider


def _instrument_libraries(provider: TracerProvider) -> None:
    from openinference.instrumentation.langchain import LangChainInstrumentor
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor

    LangChainInstrumentor().instrument(tracer_provider=provider)
    HTTPXClientInstrumentor().instrument(tracer_provider=provider)


def shutdown_tracing() -> None:
    """Flush and stop (end of the API's lifespan, end of an evaluation run)."""
    global _provider
    if _provider is not None:
        _provider.shutdown()
        from openinference.instrumentation.langchain import LangChainInstrumentor
        from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor

        LangChainInstrumentor().uninstrument()
        HTTPXClientInstrumentor().uninstrument()
        _provider = None


def _tracer():
    return (_provider or trace.get_tracer_provider()).get_tracer(TRACER_NAME)


# ----------------------------------------------------------------------------------- application spans
@contextmanager
def app_span(name: str, session_id: str, kind: str = "CHAIN", links: Sequence[Any] = (),
             **attributes: Any) -> Iterator[Any]:
    """A root span for one unit of work (a chat turn, a workflow step), grouped under a Phoenix session.

    The LangGraph/LLM spans started inside become its children. Without tracing this is a no-op span."""
    from openinference.instrumentation import using_attributes

    with using_attributes(session_id=session_id), _tracer().start_as_current_span(name, links=links) as span:
        span.set_attribute("openinference.span.kind", kind)
        span.set_attribute("session.id", session_id)
        set_attributes(span, **attributes)
        yield span


@contextmanager
def span(name: str, kind: str = "CHAIN", **attributes: Any) -> Iterator[Any]:
    """A plain child span (e.g. the MCP server's tool execution). No-op without tracing."""
    with _tracer().start_as_current_span(name) as current:
        current.set_attribute("openinference.span.kind", kind)
        set_attributes(current, **attributes)
        yield current


def set_attributes(span, **attributes: Any) -> None:
    """Set parkwise.* attributes (lists become comma-separated strings, None is skipped)."""
    for key, value in attributes.items():
        if value is None:
            continue
        if isinstance(value, list | tuple | set):
            value = ",".join(map(str, value))
        span.set_attribute(f"parkwise.{key}", value)
