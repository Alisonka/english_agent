"""OpenTelemetry tracing setup. One place that knows how spans leave the process.

Tracing is *opt-in*: it is wired up only when an OTLP endpoint is configured
(`OTEL_EXPORTER_OTLP_ENDPOINT`). When it is not - in CI, in tests, or in any
normal run without a backend - `configure_tracing` is a no-op and
`trace.get_tracer(...)` returns OpenTelemetry's built-in no-op tracer, so every
`with tracer.start_as_current_span(...)` in the codebase costs nothing and goes
nowhere. The instrumentation code elsewhere never has to check a flag.

Run a local backend with `docker compose up -d` (Jaeger) and point the endpoint
at `http://localhost:4318`; see the README's "Tracing" section.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from contextvars import ContextVar
from datetime import date
from typing import TYPE_CHECKING, Any

from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.aiohttp_client import AioHttpClientInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.instrumentation.redis import RedisInstrumentor
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
from opentelemetry.sdk.resources import SERVICE_NAME, SERVICE_VERSION, Resource
from opentelemetry.sdk.trace import Span as SdkSpan
from opentelemetry.sdk.trace import SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.trace.sampling import ALWAYS_ON, ParentBased, Sampler, SamplingResult, TraceIdRatioBased
from opentelemetry.trace import Link, SpanKind
from opentelemetry.trace.span import TraceState
from opentelemetry.util.types import Attributes

from english_agent import __version__

if TYPE_CHECKING:
    import aiohttp
    from opentelemetry.instrumentation.httpx import RequestInfo
    from opentelemetry.trace import Span
    from sqlalchemy.ext.asyncio import AsyncEngine

    from english_agent.config import Settings

TRACER_NAME = "english_agent"

# Cap captured content so one span cannot balloon the trace.
_MAX_CONTENT_CHARS = 8000
_MAX_MESSAGE_CHARS = 2000  # per message of a captured prompt

# Roots that call no model and come by the thousand: the minute tick, the day's sends, the content
# look-ahead, the Mentor's bookkeeping, every Telegram update. They are sampled; model work is kept.
ROUTINE_ROOTS = frozenset(
    {
        "job.schedule_tick",
        "job.deliver_lesson",
        "job.deliver_practice",
        "job.prewarm_content",
        "job.mentor_maintenance",
        "bot.update",
    }
)
_OWN_ROOTS = ("job.", "bot.", "pipeline.", "topic.", "research.", "mentor.")

# The learner (and study day) the current job works for: copied onto every span the job starts.
_LEARNER: ContextVar[dict[str, str] | None] = ContextVar("trace_learner", default=None)

# The Telegram Bot API embeds the bot token in the URL path (/bot<token>/method).
# That must never reach a span attribute, so we scrub it from any captured URL.
_TELEGRAM_TOKEN = re.compile(r"/bot[^/]+/")


def get_tracer() -> trace.Tracer:
    """The project tracer. No-op until `configure_tracing` installs a provider."""
    return trace.get_tracer(TRACER_NAME)


def mark_learner(learner_id: int, day: date | None = None) -> None:
    """Name the learner, and their study day, on the current span and on every span started after it.

    `user.id` and `session.id` are the attributes trace backends group by (Langfuse shows them as
    the user and the session): on each `llm.chat` span they give cost and latency per learner and
    per study day. The id is the learner's row id: a pseudonym, never the chat or a name.
    """
    attributes = {"user.id": str(learner_id)}
    if day is not None:
        attributes["session.id"] = f"{learner_id}:{day.isoformat()}"
    _LEARNER.set(attributes)
    trace.get_current_span().set_attributes(attributes)


def forget_learner() -> None:
    """A new job starts: no learner is named until it names its own."""
    _LEARNER.set(None)


class LearnerAttributes(SpanProcessor):
    """Copies the learner named by `mark_learner` onto each span that starts in the same job."""

    def on_start(self, span: SdkSpan, parent_context: Context | None = None) -> None:
        attributes = _LEARNER.get()
        if attributes:
            span.set_attributes(attributes)


class RoutineSampler(Sampler):
    """Which traces are kept, decided at the root: every one of model work, a share of the routine ones.

    Routine is `ROUTINE_ROOTS` and whatever starts outside a job or an update (a worker polling
    Redis, the bot polling Telegram). At 2000 learners those are tens of thousands of traces a day
    that say the same thing; unsampled, they push the traces worth reading out of the backend.
    """

    def __init__(self, ratio: float) -> None:
        self._routine = TraceIdRatioBased(ratio)

    def should_sample(
        self,
        parent_context: Context | None,
        trace_id: int,
        name: str,
        kind: SpanKind | None = None,
        attributes: Attributes = None,
        links: Sequence[Link] | None = None,
        trace_state: TraceState | None = None,
    ) -> SamplingResult:
        routine = name in ROUTINE_ROOTS or not name.startswith(_OWN_ROOTS)
        sampler: Sampler = self._routine if routine else ALWAYS_ON
        return sampler.should_sample(parent_context, trace_id, name, kind, attributes, links, trace_state)

    def get_description(self) -> str:
        return f"RoutineSampler({self._routine.rate})"


def own_trace_when_unsampled() -> dict[str, Any]:
    """Span arguments for model work that is traced even when the trace around it was sampled out.

    A topic is normally written by its own job, whose trace is always kept. When a lesson's send
    has to write it, the send's trace is a routine one and most are dropped: the content run then
    starts a trace of its own, linked to the send, and the sampler keeps it by its name.
    """
    current = trace.get_current_span().get_span_context()
    if not current.is_valid or current.trace_flags.sampled:
        return {}
    return {"context": Context(), "links": [Link(current)]}


def _capped(value: Any) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    return text[:_MAX_CONTENT_CHARS]


def record_model_input(span: Span, messages: list[dict[str, Any]]) -> None:
    """Attach what was sent to the model (the transcript without the system prompt) as `gen_ai.prompt`.

    Opt-in (TRACE_LLM_INPUT): a prompt carries the learner's own sentences and whole fetched pages.
    The system prompt is not repeated: its fingerprint is on the span.
    """
    if not span.is_recording():
        return
    sent = [
        {"role": message["role"], "content": _capped(message["content"])[:_MAX_MESSAGE_CHARS]} for message in messages
    ]
    span.set_attribute("gen_ai.prompt", _capped(sent))


def record_model_output(span: Span, content: str | None, tool_calls: list[dict[str, Any]]) -> None:
    """Attach what the model generated to the current `llm.chat` span as `gen_ai.completion`.

    Its text and tool-call arguments (which is where the research notes and the finished lesson
    live), in the attribute GenAI trace backends read as the call's output. A no-op when the span
    is not recording (i.e. tracing is off), so it costs nothing unless an OTLP endpoint is configured.
    """
    if not span.is_recording():
        return
    span.set_attribute("gen_ai.completion", _capped({"text": content or "", "tool_calls": tool_calls}))


def _redact(url: str) -> str:
    return _TELEGRAM_TOKEN.sub("/bot<redacted>/", url)


def _httpx_request_hook(span: Span, request: RequestInfo) -> None:
    """Overwrite the auto-captured URL so a Telegram bot token never lands on a span."""
    if not span.is_recording():
        return
    url = str(request.url)
    if "/bot" not in url:
        return
    safe = _redact(url)
    # Set both spellings: which one the instrumentation used depends on the
    # HTTP semantic-convention opt-in, and setting an unused one is harmless.
    span.set_attribute("url.full", safe)
    span.set_attribute("http.url", safe)


def _aiohttp_request_hook(span: Span, params: aiohttp.TraceRequestStartParams) -> None:
    """aiogram talks to Telegram over aiohttp: the same token scrubbing as for httpx."""
    if not span.is_recording():
        return
    url = str(params.url)
    if "/bot" in url:
        safe = _redact(url)
        span.set_attribute("url.full", safe)
        span.set_attribute("http.url", safe)


def instrument_engine(engine: AsyncEngine) -> None:
    """Spans for the queries of this engine; a no-op while tracing is off (the no-op tracer)."""
    if isinstance(trace.get_tracer_provider(), TracerProvider):
        # The instrumentation declares SQLAlchemy < 2.1 and, on a newer one, logs an error and does
        # nothing. Its engine event hooks work on 2.1 (tests/test_tracing.py runs a query through them),
        # so the declared range is not checked; drop the flag once the package declares 2.1.
        SQLAlchemyInstrumentor().instrument(engine=engine.sync_engine, enable_commenter=False, skip_dep_check=True)


def configure_tracing(settings: Settings) -> TracerProvider | None:
    """Install a tracer provider that exports over OTLP, if an endpoint is set.

    Returns the provider (so the caller can `shutdown()` it to flush on exit) or
    `None` when tracing is disabled. Safe to call once per process.
    """
    endpoint = settings.otel_exporter_otlp_endpoint.strip()
    if not endpoint:
        return None

    resource = Resource.create({SERVICE_NAME: "english-agent", SERVICE_VERSION: __version__})
    provider = TracerProvider(resource=resource, sampler=ParentBased(RoutineSampler(settings.traces_sample_ratio)))
    provider.add_span_processor(LearnerAttributes())
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=f"{endpoint.rstrip('/')}/v1/traces")))
    trace.set_tracer_provider(provider)

    HTTPXClientInstrumentor().instrument(request_hook=_httpx_request_hook)
    AioHttpClientInstrumentor().instrument(request_hook=_aiohttp_request_hook)
    RedisInstrumentor().instrument()
    return provider
