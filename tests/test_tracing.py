"""Tracing is wired correctly: real spans in the right tree, no-op when disabled.

The provider is global and can be set only once per process, so a session-scoped
fixture installs an in-memory exporter and every test reads/clears it.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date

import pytest
from opentelemetry import trace
from opentelemetry.instrumentation.aiohttp_client import AioHttpClientInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.instrumentation.redis import RedisInstrumentor
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from english_agent.config import Settings
from english_agent.tracing import (
    _aiohttp_request_hook,
    _redact,
    configure_tracing,
    get_tracer,
    instrument_engine,
    mark_learner,
    record_model_output,
)
from test_research_agent import (
    ENGLEX_URL,
    GOOD_NOTES,
    TOPIC,
    all_sites_tools,
    fetch,
    finish,
    make_agent,
    search,
)


@pytest.fixture(scope="session", autouse=True)
def span_exporter() -> InMemorySpanExporter:
    # The global provider can be set only once per process, so claim it here (autouse,
    # session scope) before configure_tracing in any test can win the single slot.
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    trace.set_tracer_provider(provider)
    return exporter


@pytest.fixture
def spans(span_exporter: InMemorySpanExporter) -> Iterator[InMemorySpanExporter]:
    span_exporter.clear()
    yield span_exporter
    span_exporter.clear()


def _by_name(exporter: InMemorySpanExporter) -> dict[str, ReadableSpan]:
    return {span.name: span for span in exporter.get_finished_spans()}


# -- disabled by default -------------------------------------------------------------


def test_configure_tracing_disabled_without_endpoint() -> None:
    assert configure_tracing(Settings(otel_exporter_otlp_endpoint="")) is None


def test_configure_tracing_enabled_with_endpoint() -> None:
    provider = configure_tracing(Settings(otel_exporter_otlp_endpoint="http://localhost:4318"))
    try:
        assert provider is not None
    finally:
        # Undo the global side effects: flush/stop the exporter thread and remove the
        # httpx patch so it cannot leak into other tests (the global tracer provider
        # is already owned by the session fixture, so set_tracer_provider here was a
        # no-op and the in-memory exporter stays in charge).
        if provider is not None:
            provider.shutdown()
        HTTPXClientInstrumentor().uninstrument()
        AioHttpClientInstrumentor().uninstrument()
        RedisInstrumentor().uninstrument()


# -- spans from the research loop ----------------------------------------------------


async def test_research_run_produces_nested_spans(spans: InMemorySpanExporter) -> None:
    tools = all_sites_tools()
    agent, _ = make_agent(
        [
            search("englex", "present", "perfect"),
            fetch(ENGLEX_URL),
            finish(True, GOOD_NOTES),
        ],
        tools,
    )
    await agent.run(TOPIC)

    finished = _by_name(spans)
    assert "research.run" in finished
    assert "tool.search_site" in finished
    assert "tool.fetch_page" in finished
    assert "tool.finish" in finished

    root = finished["research.run"]
    assert root.attributes is not None
    assert root.attributes["research.status"] == "found"
    assert root.attributes["topic.id"] == TOPIC.id

    # The tool spans are children of research.run.
    assert root.context is not None
    for name in ("tool.search_site", "tool.fetch_page", "tool.finish"):
        child = finished[name]
        assert child.parent is not None
        assert child.parent.span_id == root.context.span_id

    search_span = finished["tool.search_site"]
    assert search_span.attributes is not None
    assert search_span.attributes["search.site"] == "englex"
    assert search_span.attributes["search.hits"] == 1


async def test_tool_error_is_recorded_on_span(spans: InMemorySpanExporter) -> None:
    tools = all_sites_tools()
    # Searching skysmart first violates site order -> ToolError on tool.search_site.
    agent, _ = make_agent(
        [
            search("skysmart", "present"),
            search("englex", "present", "perfect"),
            fetch(ENGLEX_URL),
            finish(True, GOOD_NOTES),
        ],
        tools,
    )
    await agent.run(TOPIC)

    search_spans = [s for s in spans.get_finished_spans() if s.name == "tool.search_site"]
    errored = [s for s in search_spans if s.status.status_code is StatusCode.ERROR]
    assert errored, "the out-of-order search should have produced an ERROR span"
    assert any(event.name == "exception" for event in errored[0].events)


# -- model output capture ------------------------------------------------------------


def test_record_model_output_adds_completion_event(spans: InMemorySpanExporter) -> None:
    with get_tracer().start_as_current_span("llm.chat") as span:
        record_model_output(
            span,
            "thinking out loud",
            [{"name": "finish", "arguments": {"found": True, "notes": {"summary_ru": "правило"}}}],
        )

    (finished,) = spans.get_finished_spans()
    (event,) = finished.events
    assert event.name == "gen_ai.content.completion"
    assert event.attributes is not None
    assert event.attributes["gen_ai.completion.text"] == "thinking out loud"
    assert "правило" in event.attributes["gen_ai.completion.tool_calls"]


# -- token redaction -----------------------------------------------------------------


def test_redact_strips_telegram_token() -> None:
    url = "https://api.telegram.org/bot8426858305:AAEfn5aq/sendMessage"
    assert _redact(url) == "https://api.telegram.org/bot<redacted>/sendMessage"
    assert "8426858305" not in _redact(url)


def test_redact_leaves_other_urls_untouched() -> None:
    url = "https://englex.ru/present-perfect/"
    assert _redact(url) == url


def test_the_bot_token_never_lands_on_an_aiohttp_span(spans: InMemorySpanExporter) -> None:
    from types import SimpleNamespace

    with get_tracer().start_as_current_span("POST") as span:
        params = SimpleNamespace(url="https://api.telegram.org/bot123:SECRET/sendMessage")
        _aiohttp_request_hook(span, params)  # type: ignore[arg-type]
    [finished] = spans.get_finished_spans()
    assert finished.attributes is not None
    assert finished.attributes["url.full"] == "https://api.telegram.org/bot<redacted>/sendMessage"


async def test_database_queries_are_traced_on_the_installed_sqlalchemy(
    database_url: str, spans: InMemorySpanExporter
) -> None:
    # The instrumentation declares an older SQLAlchemy than the lock file installs: this is the check
    # that its hooks still work, which `instrument_engine` relies on.
    engine = create_async_engine(database_url)
    try:
        instrument_engine(engine)
        async with engine.connect() as connection:
            await connection.execute(text("SELECT 1"))
    finally:
        SQLAlchemyInstrumentor().uninstrument()
        await engine.dispose()
    assert "SELECT" in {span.name for span in spans.get_finished_spans()}


def test_a_learners_trace_names_them_by_row_id_and_study_day(spans: InMemorySpanExporter) -> None:
    with get_tracer().start_as_current_span("job.deliver_lesson"):
        mark_learner(7, date(2026, 11, 6))
    with get_tracer().start_as_current_span("job.refresh_profile"):
        mark_learner(7)

    by_name = _by_name(spans)
    assert dict(by_name["job.deliver_lesson"].attributes or {}) == {"user.id": "7", "session.id": "7:2026-11-06"}
    assert dict(by_name["job.refresh_profile"].attributes or {}) == {"user.id": "7"}
