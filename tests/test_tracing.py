"""Tracing is wired correctly: real spans in the right tree, no-op when disabled.

The provider is global and can be set only once per process, so a session-scoped
fixture installs an in-memory exporter and every test reads/clears it.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import date
from types import SimpleNamespace
from typing import Any, cast

import pytest
from aiogram.types import Update
from anthropic import AsyncAnthropic
from opentelemetry import trace
from opentelemetry.instrumentation.aiohttp_client import AioHttpClientInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.instrumentation.redis import RedisInstrumentor
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.sdk.trace.sampling import Decision
from opentelemetry.trace import NonRecordingSpan, SpanContext, StatusCode, TraceFlags
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from taskiq import TaskiqMessage, TaskiqResult

from english_agent.bot.app import TraceUpdates
from english_agent.config import Settings
from english_agent.jobs.middleware import JobMiddleware
from english_agent.llm import AnthropicLLM
from english_agent.tracing import (
    LearnerAttributes,
    RoutineSampler,
    _aiohttp_request_hook,
    _redact,
    configure_tracing,
    forget_learner,
    get_tracer,
    instrument_engine,
    mark_learner,
    own_trace_when_unsampled,
    record_model_input,
    record_model_output,
)
from english_agent.versions import fingerprint_text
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
    provider.add_span_processor(LearnerAttributes())
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    trace.set_tracer_provider(provider)
    _EXPORTER.append(exporter)
    return exporter


@pytest.fixture
def spans(span_exporter: InMemorySpanExporter) -> Iterator[InMemorySpanExporter]:
    span_exporter.clear()
    yield span_exporter
    span_exporter.clear()


def _by_name(exporter: InMemorySpanExporter) -> dict[str, ReadableSpan]:
    return {span.name: span for span in exporter.get_finished_spans()}


_EXPORTER: list[InMemorySpanExporter] = []


def get_exporter() -> InMemorySpanExporter:
    return _EXPORTER[0]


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


def test_the_models_answer_is_the_spans_completion(spans: InMemorySpanExporter) -> None:
    with get_tracer().start_as_current_span("llm.chat") as span:
        record_model_output(
            span,
            "thinking out loud",
            [{"name": "finish", "arguments": {"found": True, "notes": {"summary_ru": "правило"}}}],
        )

    (finished,) = spans.get_finished_spans()
    completion = json.loads(str((finished.attributes or {})["gen_ai.completion"]))
    assert completion["text"] == "thinking out loud"
    assert completion["tool_calls"][0]["arguments"]["notes"]["summary_ru"] == "правило"  # not escaped: readable


def test_the_prompt_is_recorded_without_the_system_prompt_and_capped(spans: InMemorySpanExporter) -> None:
    with get_tracer().start_as_current_span("llm.chat") as span:
        record_model_input(span, [{"role": "user", "content": "Переведи: " + "я " * 5000}])

    (finished,) = spans.get_finished_spans()
    prompt = str((finished.attributes or {})["gen_ai.prompt"])
    assert prompt.startswith('[{"role": "user", "content": "Переведи: я я') and len(prompt) < 2200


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
    forget_learner()  # what the job middleware does when the next job starts
    with get_tracer().start_as_current_span("job.refresh_profile"):
        mark_learner(7)
    forget_learner()

    by_name = _by_name(spans)
    assert dict(by_name["job.deliver_lesson"].attributes or {}) == {"user.id": "7", "session.id": "7:2026-11-06"}
    assert dict(by_name["job.refresh_profile"].attributes or {}) == {"user.id": "7"}


def test_every_span_of_a_learners_job_names_the_learner(spans: InMemorySpanExporter) -> None:
    """Cost and latency per learner are read off the model-call spans, not off the job's root."""
    with get_tracer().start_as_current_span("job.grade_translation"):
        mark_learner(7, date(2026, 11, 6))
        with get_tracer().start_as_current_span("llm.chat"):
            pass
    forget_learner()
    with get_tracer().start_as_current_span("job.schedule_tick"):
        pass

    by_name = _by_name(spans)
    assert dict(by_name["llm.chat"].attributes or {}) == {"user.id": "7", "session.id": "7:2026-11-06"}
    assert dict(by_name["job.schedule_tick"].attributes or {}) == {}


async def _traced_call(**settings: Any) -> dict[str, Any]:
    """The attributes of one `llm.chat` span, the Claude API answered by a stub."""

    class Messages:
        async def create(self, **kwargs: Any) -> SimpleNamespace:
            usage = SimpleNamespace(
                input_tokens=1000, output_tokens=500, cache_creation_input_tokens=0, cache_read_input_tokens=0
            )
            return SimpleNamespace(usage=usage, stop_reason="end_turn", content=[])

    client = cast(AsyncAnthropic, SimpleNamespace(messages=Messages()))
    llm = AnthropicLLM(Settings(_env_file=None, anthropic_api_key="k", **settings), "claude-haiku-5-5", client=client)
    await llm.chat([{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}], [])
    return dict(_by_name(get_exporter()).pop("llm.chat").attributes or {})


async def test_a_model_call_span_carries_what_trace_backends_read(spans: InMemorySpanExporter) -> None:
    attributes = await _traced_call()

    assert attributes["gen_ai.operation.name"] == "chat" and attributes["gen_ai.request.model"] == "claude-haiku-5-5"
    assert (attributes["gen_ai.usage.input_tokens"], attributes["gen_ai.usage.output_tokens"]) == (1000, 500)
    assert attributes["gen_ai.usage.cost"] == pytest.approx(0.00035)  # USD, from the price table
    assert attributes["english_agent.prompt_fingerprint"] == fingerprint_text("sys")  # as in stored provenance
    assert "gen_ai.prompt" not in attributes  # what was sent stays off the span unless asked for


async def test_the_prompt_is_on_the_span_only_when_asked_for(spans: InMemorySpanExporter) -> None:
    attributes = await _traced_call(trace_llm_input=True)
    assert json.loads(str(attributes["gen_ai.prompt"])) == [{"role": "user", "content": "hi"}]


async def test_an_update_is_one_trace_with_its_work_inside(spans: InMemorySpanExporter) -> None:
    async def handler(event: Any, data: dict[str, Any]) -> str:
        with get_tracer().start_as_current_span("SELECT"):
            return "handled"

    message = {"message_id": 1, "date": 0, "chat": {"id": 42, "type": "private"}, "text": "/start"}
    update = Update.model_validate({"update_id": 1, "message": message})

    assert await TraceUpdates()(handler, update, {}) == "handled"

    by_name = _by_name(spans)
    root, query = by_name["bot.update"], by_name["SELECT"]
    assert root.parent is None and dict(root.attributes or {}) == {"update.type": "message"}
    assert query.parent is not None and query.parent.span_id == root.context.span_id


# -- one trace per job, sampled by what it is ----------------------------------------


def test_a_job_is_the_root_of_its_own_trace_linked_to_its_enqueuer(spans: InMemorySpanExporter) -> None:
    """One tick enqueues every learner's send: as children they would all share the tick's trace."""
    job = JobMiddleware(())
    with get_tracer().start_as_current_span("job.schedule_tick") as tick:
        queued = job.pre_send(TaskiqMessage(task_id="t1", task_name="deliver_lesson", labels={}, args=[], kwargs={}))
    job.post_execute(job.pre_execute(queued), TaskiqResult(is_err=False, return_value=None, execution_time=0.1))

    delivered = _by_name(spans)["job.deliver_lesson"]
    assert delivered.parent is None
    assert delivered.context.trace_id != tick.get_span_context().trace_id
    assert [link.context.span_id for link in delivered.links] == [tick.get_span_context().span_id]


def test_a_content_run_inside_a_sampled_out_send_starts_a_trace_of_its_own(spans: InMemorySpanExporter) -> None:
    """Nine in ten sends are not traced; the run that had to write a topic there must be."""
    dropped = SpanContext(trace_id=0xABC, span_id=0xDEF, is_remote=False, trace_flags=TraceFlags(TraceFlags.DEFAULT))
    with trace.use_span(NonRecordingSpan(dropped)):
        arguments = own_trace_when_unsampled()
        with get_tracer().start_as_current_span("topic.run", **arguments):
            pass

    run = _by_name(spans)["topic.run"]
    assert run.parent is None and run.context.trace_id != dropped.trace_id
    assert [link.context.span_id for link in run.links] == [dropped.span_id]
    assert RoutineSampler(0.0).should_sample(None, 1, "topic.run").decision is Decision.RECORD_AND_SAMPLE


def test_a_content_run_in_a_kept_trace_or_in_none_stays_where_it_is(spans: InMemorySpanExporter) -> None:
    assert own_trace_when_unsampled() == {}  # no trace around it: a command-line run
    with get_tracer().start_as_current_span("job.generate_content"):
        assert own_trace_when_unsampled() == {}  # its own job is always traced: the run is its child


def test_what_follows_a_job_does_not_name_its_learner(spans: InMemorySpanExporter) -> None:
    job = JobMiddleware(())
    running = job.pre_execute(TaskiqMessage(task_id="t9", task_name="deliver_lesson", labels={}, args=[], kwargs={}))
    mark_learner(7, date(2026, 11, 6))
    job.post_execute(running, TaskiqResult(is_err=False, return_value=None, execution_time=0.1))
    with get_tracer().start_as_current_span("XACK"):  # the stream's acknowledgement, in the same task
        pass

    assert dict(_by_name(spans)["XACK"].attributes or {}) == {}


@pytest.mark.parametrize(
    ("root", "kept"),
    [
        ("job.schedule_tick", False),
        ("job.deliver_lesson", False),
        ("bot.update", False),
        ("XREADGROUP", False),  # a worker polling Redis outside any job
        ("job.grade_translation", True),
        ("job.plan_day", True),
        ("job.generate_content", True),
        ("pipeline.run", True),
    ],
)
def test_model_work_is_always_traced_and_routine_roots_are_sampled(root: str, kept: bool) -> None:
    decision = RoutineSampler(0.0).should_sample(None, 1, root).decision
    assert (decision is Decision.RECORD_AND_SAMPLE) is kept
    assert RoutineSampler(1.0).should_sample(None, 1, root).decision is Decision.RECORD_AND_SAMPLE
