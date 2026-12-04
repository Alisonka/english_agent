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
from datetime import date
from typing import TYPE_CHECKING, Any

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.aiohttp_client import AioHttpClientInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.instrumentation.redis import RedisInstrumentor
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
from opentelemetry.sdk.resources import SERVICE_NAME, SERVICE_VERSION, Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

from english_agent import __version__

if TYPE_CHECKING:
    import aiohttp
    from opentelemetry.instrumentation.httpx import RequestInfo
    from opentelemetry.trace import Span
    from sqlalchemy.ext.asyncio import AsyncEngine

    from english_agent.config import Settings

TRACER_NAME = "english_agent"

# Cap captured content so one span event cannot balloon the trace.
_MAX_CONTENT_CHARS = 8000

# The Telegram Bot API embeds the bot token in the URL path (/bot<token>/method).
# That must never reach a span attribute, so we scrub it from any captured URL.
_TELEGRAM_TOKEN = re.compile(r"/bot[^/]+/")


def get_tracer() -> trace.Tracer:
    """The project tracer. No-op until `configure_tracing` installs a provider."""
    return trace.get_tracer(TRACER_NAME)


def mark_learner(learner_id: int, day: date | None = None) -> None:
    """Name the learner, and their study day, on the current trace.

    `user.id` and `session.id` are the attributes trace backends group by (Langfuse shows them as
    the user and the session). The id is the learner's row id: a pseudonym, never the chat or a name.
    """
    span = trace.get_current_span()
    span.set_attribute("user.id", str(learner_id))
    if day is not None:
        span.set_attribute("session.id", f"{learner_id}:{day.isoformat()}")


def record_model_output(span: Span, content: str | None, tool_calls: list[dict[str, Any]]) -> None:
    """Attach what the model generated to the current `llm.chat` span.

    Records only the model's own output - its text and tool-call arguments (which is
    where the research notes and the finished lesson live) - never the prompt or the
    fetched page text. A no-op when the span is not recording (i.e. tracing is off),
    so it costs nothing unless an OTLP endpoint is configured.
    """
    if not span.is_recording():
        return
    span.add_event(
        "gen_ai.content.completion",
        {
            "gen_ai.completion.text": (content or "")[:_MAX_CONTENT_CHARS],
            "gen_ai.completion.tool_calls": json.dumps(tool_calls, ensure_ascii=False)[:_MAX_CONTENT_CHARS],
        },
    )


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
    provider = TracerProvider(resource=resource)
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=f"{endpoint.rstrip('/')}/v1/traces")))
    trace.set_tracer_provider(provider)

    HTTPXClientInstrumentor().instrument(request_hook=_httpx_request_hook)
    AioHttpClientInstrumentor().instrument(request_hook=_aiohttp_request_hook)
    RedisInstrumentor().instrument()
    return provider
