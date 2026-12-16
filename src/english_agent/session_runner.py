"""run_topic_session: a curriculum topic in, the checked TopicContent and a report of the run out.

The one place that orchestrates content generation, and owns the rules that do not depend on a
model: the order of the stages, what the Critic may send back, how much a run may spend. The run is
a LangGraph graph:

    research -> plan_steps -> write_step (one main step at a time)
             -> write_alt x N (the re-teach steps) and write_summary (the cheat sheet), in parallel

and every step and the cheat sheet go through a small graph of their own:

    write -> review (the Critic) -> END, or write again with its issues (one rewrite)

Every model call of the run goes through one meter, so `CONTENT_RUN_MAX_CALLS` and
`CONTENT_RUN_MAX_COST_USD` bound the whole run, research included. The run is fail-closed: a step
the Critic still rejects after the allowed rewrites, a spent budget or any error fails the whole
run (no partial content), and the caller records a failed content row that is retried later.
With `CRITIC_MODEL` empty the Critic is off and the steps are used as written.

With a `RunThread` the graph's state is saved after every node, and the next attempt goes on from
the node that failed: what is researched, written and checked is not paid for twice. The limits
above hold per attempt. Progress is dropped (`TopicSession.start_over`) when it is the likely cause:
a resumed run the writer or the Critic fails again, or parts that do not fit together.

The report (`RunReport`) is returned for ready and failed runs alike and stored with the content.
"""

from __future__ import annotations

import operator
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import AsyncExitStack, contextmanager
from dataclasses import dataclass
from typing import Annotated, Any, TypedDict

import httpx
from anthropic import AsyncAnthropic
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.runtime import Runtime
from langgraph.types import Send
from pydantic import ValidationError

from english_agent.config import Settings
from english_agent.critic import STEP_FIELDS, SUMMARY_FIELDS, review_step, review_summary, revision_feedback
from english_agent.llm import (
    AnthropicLLM,
    AssistantTurn,
    ChatLLM,
    LLMStopped,
    LLMUnavailable,
    LLMWriteError,
    make_client,
)
from english_agent.llm.agent_loop import Budget
from english_agent.metrics import CONTENT_RUNS, REVIEW_ISSUES, REVIEWS
from english_agent.models.cefr import Cefr
from english_agent.models.curriculum import CurriculumTopic
from english_agent.models.review import StepReview, SummaryReview
from english_agent.models.run import RunOutcome, RunReport, StageReport
from english_agent.models.topic import LessonStep, StepVariant, TopicContent, TopicPlan, TopicSummary
from english_agent.research.agent import ResearchAgent
from english_agent.research.models import TopicNotes
from english_agent.research.sitemaps import FileSitemapCache, SitemapCache, SitemapIndex
from english_agent.research.tools import LiveResearchTools
from english_agent.step_writer import write_step
from english_agent.summary_writer import write_summary
from english_agent.topic_planner import plan_topic
from english_agent.tracing import get_tracer, own_trace_when_unsampled
from english_agent.versions import SCHEMA_VERSIONS


class ReviewRejected(LLMWriteError):
    """The Critic still found blocking issues after the allowed rewrites."""


@dataclass(frozen=True)
class TopicSession:
    """What a content run produced: the content (None when the run failed) and its report."""

    content: TopicContent | None
    report: RunReport
    # The model was not there (an outage, the day's budget) before a single call was made: the run
    # says nothing about the topic and is not one of its attempts.
    never_started: bool = False
    start_over: bool = False  # the saved progress is of no use to the next attempt


@dataclass(frozen=True)
class RunThread:
    """Where a content run saves its progress, so that the next attempt goes on from it.

    One thread per `lesson_contents` row. A changed prompt or model makes another row, so what one
    recipe wrote is never continued by another.
    """

    saver: BaseCheckpointSaver[Any]
    content_id: int
    earlier: RunReport | None = None  # the report of the attempt before

    @property
    def id(self) -> str:
        return f"content:{self.content_id}:v{SCHEMA_VERSIONS['content_run_state']}"

    @property
    def config(self) -> RunnableConfig:
        return {"configurable": {"thread_id": self.id}}

    async def forget(self) -> None:
        await self.saver.adelete_thread(self.id)


class _Meter(Budget):
    """The run's call and cost budget, shared by every stage (and the parallel ones), with a per-stage tally."""

    def record(self, stage: StageReport, turn: AssistantTurn) -> None:
        cost = self.charge(turn)
        stage.calls += 1
        stage.cost_usd += cost


class _MeteredLLM:
    """A `ChatLLM` that charges every call to the run's meter and to one stage."""

    def __init__(self, inner: ChatLLM, meter: _Meter, stage: StageReport) -> None:
        self._inner, self._meter, self._stage = inner, meter, stage

    @property
    def model(self) -> str | None:
        return getattr(self._inner, "model", None)

    async def chat(
        self, messages: list[dict[str, Any]], tools: list[dict[str, Any]], tool_choice: Any = "auto"
    ) -> AssistantTurn:
        self._meter.check()
        try:
            turn = await self._inner.chat(messages, tools, tool_choice=tool_choice)
        except LLMStopped as stopped:  # billed, though unusable
            self._meter.record(self._stage, stopped.turn)
            raise
        self._meter.record(self._stage, turn)
        return turn


@contextmanager
def _timed(stage: StageReport) -> Iterator[None]:
    started = time.monotonic()
    try:
        yield
    finally:
        stage.seconds += time.monotonic() - started


def _research_http(settings: Settings) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=settings.http_timeout_seconds,
        headers={"User-Agent": settings.http_user_agent},
        follow_redirects=True,
    )


def _note_review(stage: StageReport, artifact: str, review: StepReview | SummaryReview) -> None:
    stage.verdict = review.verdict
    stage.blocking = [f"{issue.kind} @ {issue.where}" for issue in review.blocking]
    REVIEWS.labels(artifact, review.verdict).inc()
    for issue in review.issues:
        REVIEW_ISSUES.labels(issue.kind).inc()


# --- writing and checking one step or cheat sheet --------------------------------------


@dataclass(frozen=True)
class _Check:
    """How one step or cheat sheet is written and reviewed: the graph's context."""

    stage: StageReport
    artifact: str  # "step" or "summary", for the metrics
    fields: set[str]  # what a rewrite is shown of its previous attempt
    max_revisions: int
    write: Callable[[str | None], Awaitable[Any]]  # the Critic's feedback in, a LessonStep or TopicSummary out
    review: Callable[[Any], Awaitable[StepReview | SummaryReview]] | None  # None: the Critic is off


class _CheckState(TypedDict):
    feedback: str | None
    written: Any
    accepted: bool


async def _write(state: _CheckState, runtime: Runtime[_Check]) -> dict[str, Any]:
    return {"written": await runtime.context.write(state["feedback"])}


async def _review(state: _CheckState, runtime: Runtime[_Check]) -> dict[str, Any]:
    check, stage, written = runtime.context, runtime.context.stage, state["written"]
    assert check.review is not None
    review = await check.review(written)
    _note_review(stage, check.artifact, review)
    if review.verdict == "accept":
        return {"written": written.model_copy(update={"review": review}), "accepted": True}
    if stage.revisions >= check.max_revisions:
        raise ReviewRejected(f"{stage.name} still has blocking issues: {', '.join(stage.blocking)}")
    stage.revisions += 1
    return {"feedback": revision_feedback(written, review.issues, include=check.fields)}


def _after_write(state: _CheckState, runtime: Runtime[_Check]) -> str:
    return "review" if runtime.context.review is not None else END


def _after_review(state: _CheckState) -> str:
    return END if state["accepted"] else "write"


def _check_graph() -> CompiledStateGraph[_CheckState, _Check, _CheckState, _CheckState]:
    graph = StateGraph(_CheckState, context_schema=_Check)
    graph.add_node("write", _write)
    graph.add_node("review", _review)
    graph.add_edge(START, "write")
    graph.add_conditional_edges("write", _after_write, ["review", END])
    graph.add_conditional_edges("review", _after_review, ["write", END])
    return graph.compile(checkpointer=False, name="write_and_check")  # a step is saved once it is accepted


_WRITE_AND_CHECK = _check_graph()


async def _checked(check: _Check) -> Any:
    """Write it and have the Critic check it, rewriting up to `CRITIC_MAX_REVISIONS` times."""
    with _timed(check.stage):
        final = await _WRITE_AND_CHECK.ainvoke({"feedback": None, "written": None, "accepted": False}, context=check)
    return final["written"]


# --- the run --------------------------------------------------------------------------


@dataclass(frozen=True)
class _Run:
    """What one attempt works with: the graph's context. What it has written is the graph's state."""

    settings: Settings
    client: AsyncAnthropic
    meter: _Meter
    reports: list[StageReport]  # this attempt's stages, in the order they started
    topic: CurriculumTopic
    tools: LiveResearchTools
    cefr: Cefr
    curriculum_version: int | None
    step_count: int | None  # None: the planner decides

    def stage(self, name: str) -> StageReport:
        report = StageReport(name=name)
        self.reports.append(report)
        return report

    def llm(self, model: str, stage: StageReport, *, effort: str | None = None) -> ChatLLM:
        return _MeteredLLM(
            AnthropicLLM(self.settings, model=model, effort=effort, client=self.client), self.meter, stage
        )

    def writer(self, stage: StageReport) -> ChatLLM:
        return self.llm(self.settings.writer_model, stage)

    def critic(self, stage: StageReport) -> ChatLLM | None:
        model = self.settings.critic_model
        return self.llm(model, stage, effort=self.settings.critic_effort) if model else None


class _RunState(TypedDict, total=False):
    """What is written and checked so far. It is saved, so it is JSON (versions.py, `content_run_state`)."""

    notes: dict[str, Any] | None  # TopicNotes; None: research found nothing
    missing: str  # then, why
    plan: dict[str, Any]  # TopicPlan
    steps: Annotated[list[dict[str, Any]], operator.add]  # the main LessonSteps, in order
    alternatives: Annotated[list[dict[str, Any]], operator.add]  # their re-teach variants
    summary: dict[str, Any]  # TopicSummary
    stages: Annotated[list[dict[str, Any]], operator.add]  # the StageReport of every finished stage


class _AltState(_RunState):
    index: int  # the main step it re-teaches, from 1


async def _research(state: _RunState, runtime: Runtime[_Run]) -> dict[str, Any]:
    run, settings = runtime.context, runtime.context.settings
    stage = run.stage("research")
    with _timed(stage):
        researcher = ResearchAgent(
            run.llm(settings.research_model, stage),
            run.tools,
            max_steps=settings.research_max_steps,
            max_fetches_per_site=settings.research_max_fetches_per_site,
            curriculum_version=run.curriculum_version,
            cefr=run.cefr,
        )
        research = await researcher.run(run.topic)
    found = research.notes is not None
    return {
        "notes": research.notes.model_dump(mode="json") if research.notes is not None else None,
        "missing": "" if found else research.message,
        "stages": [stage.model_dump(mode="json")],
    }


async def _plan_steps(state: _RunState, runtime: Runtime[_Run]) -> dict[str, Any]:
    run = runtime.context
    stage = run.stage("plan")
    with _timed(stage):
        plan = await plan_topic(
            run.writer(stage),
            run.topic,
            TopicNotes.model_validate(state["notes"]),
            cefr=run.cefr,
            curriculum_version=run.curriculum_version,
            steps=run.step_count,
        )
    return {"plan": plan.model_dump(mode="json"), "stages": [stage.model_dump(mode="json")]}


def _main_steps(state: _RunState) -> list[LessonStep]:
    return [LessonStep.model_validate(step) for step in state.get("steps", [])]


async def _checked_step(run: _Run, state: _RunState, index: int, variant: StepVariant) -> dict[str, Any]:
    """One accepted step as the state keeps it, and its stage: {"step": ..., "stage": ...}."""
    plan, notes = TopicPlan.model_validate(state["plan"]), TopicNotes.model_validate(state["notes"])
    steps = _main_steps(state)
    main = steps[index - 1] if variant == "alt" else None
    stage = run.stage(f"step {index} alt" if variant == "alt" else f"step {index}")
    writer, critic = run.writer(stage), run.critic(stage)

    async def write(feedback: str | None) -> LessonStep:
        return await write_step(
            writer,
            plan,
            index,
            notes,
            variant=variant,
            main=main,
            content_so_far=steps[: index - 1],
            cefr=run.cefr,
            curriculum_version=run.curriculum_version,
            feedback=feedback,
        )

    async def review(step: LessonStep) -> StepReview:
        assert critic is not None
        return await review_step(critic, step, plan, notes, main=main, cefr=run.cefr)

    step = await _checked(
        _Check(
            stage,
            "step",
            STEP_FIELDS,
            run.settings.critic_max_revisions,
            write,
            review if critic is not None else None,
        )
    )
    return {"step": step.model_dump(mode="json"), "stage": stage.model_dump(mode="json")}


async def _write_step(state: _RunState, runtime: Runtime[_Run]) -> dict[str, Any]:
    """The next main step: each one's brief recaps the steps before it, so they are written in order."""
    done = await _checked_step(runtime.context, state, len(state.get("steps", [])) + 1, "main")
    return {"steps": [done["step"]], "stages": [done["stage"]]}


async def _write_alt(state: _AltState, runtime: Runtime[_Run]) -> dict[str, Any]:
    done = await _checked_step(runtime.context, state, state["index"], "alt")
    return {"alternatives": [done["step"]], "stages": [done["stage"]]}


async def _write_summary(state: _RunState, runtime: Runtime[_Run]) -> dict[str, Any]:
    run, steps = runtime.context, _main_steps(state)
    plan, notes = TopicPlan.model_validate(state["plan"]), TopicNotes.model_validate(state["notes"])
    stage = run.stage("summary")
    writer, critic = run.writer(stage), run.critic(stage)

    async def write(feedback: str | None) -> TopicSummary:
        return await write_summary(
            writer, plan, steps, notes, cefr=run.cefr, curriculum_version=run.curriculum_version, feedback=feedback
        )

    async def review(summary: TopicSummary) -> SummaryReview:
        assert critic is not None
        return await review_summary(critic, summary, steps, cefr=run.cefr)

    summary = await _checked(
        _Check(
            stage,
            "summary",
            SUMMARY_FIELDS,
            run.settings.critic_max_revisions,
            write,
            review if critic is not None else None,
        )
    )
    return {"summary": summary.model_dump(mode="json"), "stages": [stage.model_dump(mode="json")]}


def _after_research(state: _RunState) -> str:
    return "plan_steps" if state["notes"] is not None else END


def _after_step(state: _RunState) -> str | list[Send]:
    written = len(state["steps"])
    if written < len(state["plan"]["steps"]):
        return "write_step"
    # The re-teach steps and the cheat sheet depend only on the main steps: write them at once.
    given = {"plan": state["plan"], "notes": state["notes"], "steps": state["steps"]}
    alts = [Send("write_alt", {**given, "index": index}) for index in range(1, written + 1)]
    return [*alts, Send("write_summary", given)]


def _content_graph() -> StateGraph[_RunState, _Run, _RunState, _RunState]:
    graph = StateGraph(_RunState, context_schema=_Run)
    graph.add_node("research", _research)
    graph.add_node("plan_steps", _plan_steps)
    graph.add_node("write_step", _write_step)
    graph.add_node("write_alt", _write_alt)
    graph.add_node("write_summary", _write_summary)
    graph.add_edge(START, "research")
    graph.add_conditional_edges("research", _after_research, ["plan_steps", END])
    graph.add_edge("plan_steps", "write_step")
    graph.add_conditional_edges("write_step", _after_step, ["write_step", "write_alt", "write_summary"])
    graph.add_edge("write_alt", END)
    graph.add_edge("write_summary", END)
    return graph


_CONTENT = _content_graph()  # compiled per run: the checkpointer belongs to the process


def _assemble(run: _Run, state: _RunState) -> TopicContent:
    return TopicContent(
        topic_id=run.topic.id,
        cefr=run.cefr,
        plan=TopicPlan.model_validate(state["plan"]),
        steps=_main_steps(state),
        alternatives=[LessonStep.model_validate(step) for step in state["alternatives"]],
        summary=TopicSummary.model_validate(state["summary"]),
        sources=[TopicNotes.model_validate(state["notes"]).source],
    )


async def run_topic_session(
    topic: CurriculumTopic,
    settings: Settings,
    *,
    cefr: Cefr = "A2",
    curriculum_version: int | None = None,
    client: AsyncAnthropic | None = None,
    sitemaps: SitemapCache | None = None,
    steps: int | None = None,
    thread: RunThread | None = None,
) -> TopicSession:
    """Write the topic's content. Never raises an `Exception`: a failed run is a session without content.

    `client` and `sitemaps` are the process's shared Claude client and sitemap cache; without them a
    client is opened (and closed) for this run and sitemaps are cached on disk. With a `thread` the
    run goes on from what an earlier attempt saved there, and saves its own progress.
    """
    started = time.monotonic()
    meter = _Meter(settings.content_run_max_calls, settings.content_run_max_cost_usd)
    reports: list[StageReport] = []
    finished_before: list[StageReport] = []  # the stages an earlier attempt finished
    content: TopicContent | None = None
    outcome: RunOutcome
    error: str | None
    never_started = start_over = False
    with get_tracer().start_as_current_span("topic.run", **own_trace_when_unsampled()) as span:
        span.set_attribute("topic.id", topic.id)
        span.set_attribute("topic.cefr", cefr)
        try:
            async with AsyncExitStack() as stack:
                http = await stack.enter_async_context(_research_http(settings))
                if client is None:
                    client = await stack.enter_async_context(make_client(settings))
                cache = sitemaps or FileSitemapCache(settings.cache_dir, ttl_days=settings.sitemap_ttl_days)
                tools = LiveResearchTools(
                    http, SitemapIndex(http, cache), page_char_limit=settings.research_page_char_limit
                )
                run = _Run(settings, client, meter, reports, topic, tools, cefr, curriculum_version, steps)
                final: Any  # a `_RunState`: LangGraph hands states back as plain dicts
                if thread is None:
                    final = await _CONTENT.compile(name="content_run").ainvoke({}, context=run)
                else:
                    graph = _CONTENT.compile(checkpointer=thread.saver, name="content_run")
                    saved = await graph.aget_state(thread.config)
                    finished_before = [StageReport.model_validate(stage) for stage in saved.values.get("stages", [])]
                    if saved.values and not saved.next:  # all written, but the attempt died before it was stored
                        final = saved.values
                    else:
                        final = await graph.ainvoke(None if saved.next else {}, thread.config, context=run)
                content = _assemble(run, final) if final["notes"] is not None else None
            outcome, error = ("ready", None) if content is not None else ("not_found", final["missing"])
            start_over = content is None
        except Exception as raised:  # unattended run: every failure becomes a report, not a crash
            outcome, error = "failed", f"{type(raised).__name__}: {raised}"
            never_started = isinstance(raised, LLMUnavailable) and meter.calls == 0
            # Not an outage but the same progress failing again: the notes or the plan may be at fault.
            start_over = isinstance(raised, ValidationError) or (
                bool(finished_before) and isinstance(raised, LLMWriteError)
            )
            span.record_exception(raised)
        resumed = bool(finished_before)
        earlier = thread.earlier if thread is not None and resumed else None
        report = RunReport(
            outcome=outcome,
            error=error,
            calls=meter.calls + (earlier.calls if earlier is not None else 0),
            cost_usd=round(meter.cost_usd + (earlier.cost_usd if earlier is not None else 0.0), 6),
            seconds=round(time.monotonic() - started + (earlier.seconds if earlier is not None else 0.0), 1),
            critic_model=settings.critic_model or None,
            resumed=resumed,
            stages=[
                stage.model_copy(update={"seconds": round(stage.seconds, 1)}) for stage in [*finished_before, *reports]
            ],
        )
        span.set_attribute("run.outcome", outcome)
        span.set_attribute("run.resumed", resumed)
        span.set_attribute("run.calls", report.calls)
        span.set_attribute("run.cost_usd", report.cost_usd)
        span.set_attribute("run.revisions", report.revisions)
        CONTENT_RUNS.labels(outcome).inc()
        return TopicSession(content, report, never_started, start_over)
