"""The Mentor: an orchestrator agent that decides what one learner does tomorrow, and why.

A session runs in the evening when the learner's new evidence calls for judgement (`mentor_triggers`);
on an ordinary day code plans it and no model is called. The loop is reason -> tool -> result: the model starts from a
short brief and fetches everything else through tools (independent reads run in parallel). It may
delegate to the Diagnostician, write its journal and hypotheses, try a draft plan against the policy
layer (`dry_run_plan`) and finally `commit_plan`. A plan the policy layer refuses comes back as a tool
result naming the broken rule, and the Mentor fixes it.

Limits: `mentor_max_steps` orchestrator steps, `mentor_max_subagents` subagent calls, one budget of
model calls, cost and time shared with the subagents. Running out, a failed API, or no committed
plan leaves the day open: the morning's deterministic policy plans it from the state it finds then,
so the learner always gets a lesson and evening answers count. The share of such days is a health
metric. In shadow mode the Mentor's plan is kept in the session trace and the morning's policy runs;
its write tools validate their input and answer `simulated`, so a shadow session changes nothing else.
A session starts only after the learner's lesson of the day before `day` went out, since a plan
made earlier would be built on a course position that is about to change.

The evening is a LangGraph graph; `plan_day` is the agent, itself the shared tool-loop graph, and
its subagents are graphs its tools run:

    read_evidence -> find_reasons -> fold_dossier -> plan_day -> commit
         (any of them may end the evening without a plan)     -> close
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.runtime import Runtime as GraphRuntime
from opentelemetry.trace import Span
from pydantic import ValidationError

from english_agent.composer import compose_exercises
from english_agent.content import content_key
from english_agent.day_plan import frontier_known
from english_agent.diagnostician import diagnose, readable_errors
from english_agent.examiner import MIN_UNSEEN, unseen_counts
from english_agent.llm import ChatLLM, LLMError, LLMWriteError, ToolCall, tool_schema
from english_agent.llm.agent_loop import Budget, Finish, MeteredLLM, ToolError, run_subagent, run_tool_loop
from english_agent.mentor_memory import write_dossier
from english_agent.mentor_triggers import evidence_outcome, session_reasons
from english_agent.metrics import MENTOR_COST, MENTOR_SESSIONS, MENTOR_STEPS, POLICY_REFUSALS
from english_agent.models.content_order import ContentBrief
from english_agent.models.curriculum import all_topics, load_curriculum
from english_agent.models.exercise import ExerciseOrder
from english_agent.models.mentor import Expectation, HypothesisStatus
from english_agent.models.plan import DayPlan, StepChoice
from english_agent.models.storage import EvidenceRecord, LearnerRecord
from english_agent.pipeline import Runtime
from english_agent.policies import PolicyContext, TaughtTopic, check_plan, dry_run, return_day
from english_agent.profile import current_reflection, save_reflection
from english_agent.progression import TopicProgress, is_done, topic_progress
from english_agent.storage import (
    EvidenceRepo,
    InvalidCitationsError,
    KnowledgeRepo,
    MentorMemoryRepo,
    PlanRepo,
)
from english_agent.topic_graph import default_graph
from english_agent.tracing import get_tracer
from english_agent.versions import SCHEMA_VERSIONS, build_provenance

log = logging.getLogger(__name__)

_PROMPT = (Path(__file__).resolve().parent / "prompts" / "mentor_system.md").read_text(encoding="utf-8")
_OWNED_BY_CODE = ("learner_id", "plan_date", "source", "created_at", "evidence_until_id", "provenance")
QUIET_SINCE = timedelta(days=2)  # with no plan yesterday, evidence this recent counts as new
DOSSIER_EVERY = timedelta(days=7)
DOSSIER_MIN_ENTRIES = 5
MAX_FRESH = 40  # evidence rows per fresh_evidence call
MAX_RESULT_CHARS = 600  # per tool result in the stored trajectory

MentorOutcome = Literal[
    "off", "today_not_sent", "already_planned", "no_new_evidence", "no_trigger", "committed", "shadow", "fallback"
]


@dataclass(frozen=True)
class MentorRepos:
    """The repositories a session reads and writes beyond the runtime's stores."""

    memory: MentorMemoryRepo
    knowledge: KnowledgeRepo
    evidence: EvidenceRepo
    plans: PlanRepo


async def run_mentor_session(
    runtime: Runtime,
    repos: MentorRepos,
    learner: LearnerRecord,
    day: date,
    now: datetime,
    *,
    llm: ChatLLM,
    diagnostician_llm: ChatLLM | None = None,
    composer_llms: tuple[ChatLLM, ChatLLM] | None = None,  # (writer, Critic) for order_exercises
    trigger: str = "evening",
) -> MentorOutcome:
    """Plan `day` for the learner; any outcome but "committed" leaves the day to the morning's policy."""
    settings = runtime.settings
    if settings.mentor_mode == "off":
        return "off"
    before = day - timedelta(days=1)
    state = (await runtime.stores.lessons.states([(learner.id, before)])).get((learner.id, before))
    if state is None or state.status not in ("sent", "skipped"):  # "skipped": the day is over, with or without a step
        MENTOR_SESSIONS.labels("today_not_sent").inc()
        return "today_not_sent"
    if not await repos.plans.start(learner.id, day):
        return "already_planned"
    with get_tracer().start_as_current_span("mentor.session") as span:
        span.set_attribute("mentor.trigger", trigger)
        budget = Budget(
            settings.mentor_max_calls,
            settings.mentor_max_cost_usd,
            max_subagent_calls=settings.mentor_max_subagents,
            timeout_s=settings.mentor_timeout_seconds,
            subject="the session",
        )
        evening = _Evening(
            runtime,
            repos,
            learner,
            day,
            now,
            trigger,
            budget,
            deadline=asyncio.get_running_loop().time() + settings.mentor_timeout_seconds,
            llm=MeteredLLM(llm, budget),
            diagnostician=MeteredLLM(diagnostician_llm or llm, budget),
            composer=None
            if composer_llms is None
            else (MeteredLLM(composer_llms[0], budget), MeteredLLM(composer_llms[1], budget)),
        )
        final = await _EVENING.ainvoke({}, context=evening)
        if final.get("reasons"):
            span.set_attribute("mentor.reasons", final["reasons"])
        session: _Session | None = final.get("session")
        if session is not None:
            MENTOR_STEPS.observe(session.steps)
            MENTOR_COST.observe(budget.cost_usd)
            span.set_attribute("mentor.steps", session.steps)
            span.set_attribute("mentor.cost_usd", budget.cost_usd)
        outcome: MentorOutcome = final["outcome"]
        return outcome


async def _reasons(
    runtime: Runtime,
    repos: MentorRepos,
    learner: LearnerRecord,
    fresh: list[EvidenceRecord],
    day: date,
    now: datetime,
) -> list[str]:
    """Why this day needs a session; empty when it is an ordinary day for the rules."""
    graph = default_graph()
    sent = await runtime.stores.lessons.sent_steps(learner.id, learner.cefr)
    known = frontier_known(
        graph, learner.cefr, topic_progress(sent), await repos.knowledge.known_topics(learner.id, now)
    )
    delivered = await runtime.stores.lessons.delivered_days(learner.id, day)
    return session_reasons(
        fresh,
        known=known,
        graph=graph,
        lesson_dates=[sent_day.day for sent_day in delivered],
        open_hypotheses=len(await repos.memory.open_hypotheses(learner.id)),
        day=day,
    )


# -- the evening as a graph ----------------------------------------------------------


@dataclass(frozen=True)
class _Evening:
    """What one session works with: the graph's context."""

    runtime: Runtime
    repos: MentorRepos
    learner: LearnerRecord
    day: date
    now: datetime
    trigger: str
    budget: Budget
    deadline: float  # event loop time: a model call still running then is cut off
    llm: ChatLLM
    diagnostician: ChatLLM
    composer: tuple[ChatLLM, ChatLLM] | None


class _EveningState(TypedDict, total=False):
    fresh: list[EvidenceRecord]  # what the learner did since yesterday's plan
    reasons: list[str]  # why the day needs judgement
    session: _Session  # only once a model is worth calling
    plan: DayPlan
    outcome: MentorOutcome  # set by the node that decides how the evening ends


async def _read_evidence(state: _EveningState, runtime: GraphRuntime[_Evening]) -> dict[str, Any]:
    evening, learner_id = runtime.context, runtime.context.learner.id
    yesterday = await evening.runtime.stores.plans.get(learner_id, evening.day - timedelta(days=1))
    since = yesterday.committed_at if yesterday is not None and yesterday.committed_at else evening.now - QUIET_SINCE
    fresh = await evening.repos.evidence.since(learner_id, since)
    if all(row.kind == "missed_day" for row in fresh):  # nothing the learner did: no day to plan around
        return {"outcome": "no_new_evidence"}
    return {"fresh": fresh}


async def _find_reasons(state: _EveningState, runtime: GraphRuntime[_Evening]) -> dict[str, Any]:
    evening, fresh, trigger = runtime.context, state["fresh"], runtime.context.trigger
    reasons: list[str] = []
    if evening.runtime.settings.mentor_triggers == "events":
        reasons = await _reasons(evening.runtime, evening.repos, evening.learner, fresh, evening.day, evening.now)
        if not reasons:
            return {"outcome": "no_trigger"}
        trigger = f"{trigger} ({', '.join(reasons)})"
    session = _Session(
        evening.runtime,
        evening.repos,
        evening.learner,
        evening.day,
        evening.now,
        evening.budget,
        max(row.id for row in fresh),
        trigger,
    )
    session.composer = evening.composer
    return {"reasons": reasons, "session": session}


async def _fold_dossier(state: _EveningState, runtime: GraphRuntime[_Evening]) -> dict[str, Any]:
    try:
        async with asyncio.timeout_at(runtime.context.deadline):
            await state["session"].maybe_fold_dossier(runtime.context.llm)
    except TimeoutError as error:
        state["session"].record_failure(error)
        return {"outcome": "fallback"}
    return {}


async def _plan_day(state: _EveningState, runtime: GraphRuntime[_Evening]) -> dict[str, Any]:
    """The agent: the tool loop with the Mentor's tools, until it commits a plan the policy layer accepts."""
    evening, session = runtime.context, state["session"]
    plan: DayPlan | None = None
    try:
        async with asyncio.timeout_at(evening.deadline):
            plan = await session.run(evening.llm, evening.diagnostician)
    except (LLMError, LLMWriteError, TimeoutError) as error:
        session.record_failure(error)
    if plan is None:
        return {"outcome": "fallback"}
    if session.shadow:
        session.trajectory.append({"shadow_plan": plan.model_dump(mode="json")})
        return {"outcome": "shadow"}
    return {"plan": plan, "outcome": "committed"}


async def _commit(state: _EveningState, runtime: GraphRuntime[_Evening]) -> dict[str, Any]:
    evening = runtime.context
    await evening.runtime.stores.plans.commit(state["plan"], trajectory=state["session"].trajectory, now=evening.now)
    MENTOR_SESSIONS.labels("committed").inc()
    return {}


async def _close(state: _EveningState, runtime: GraphRuntime[_Evening]) -> dict[str, Any]:
    """End without a plan: a session's trace is kept, and the morning's policy plans the day."""
    evening, session = runtime.context, state.get("session")
    if session is not None:
        await evening.repos.plans.record_trajectory(evening.learner.id, evening.day, session.trajectory)
    MENTOR_SESSIONS.labels(state["outcome"]).inc()
    return {}


def _unless_over(node: str) -> Callable[[_EveningState], str]:
    """On to `node`, or to the end when the outcome is known already."""
    return lambda state: "close" if "outcome" in state else node


def _after_plan(state: _EveningState) -> Literal["commit", "close"]:
    return "commit" if state["outcome"] == "committed" else "close"


def _evening_graph() -> CompiledStateGraph[_EveningState, _Evening, _EveningState, _EveningState]:
    graph = StateGraph(_EveningState, context_schema=_Evening)
    graph.add_node("read_evidence", _read_evidence)
    graph.add_node("find_reasons", _find_reasons)
    graph.add_node("fold_dossier", _fold_dossier)
    graph.add_node("plan_day", _plan_day)
    graph.add_node("commit", _commit)
    graph.add_node("close", _close)
    graph.add_edge(START, "read_evidence")
    graph.add_conditional_edges("read_evidence", _unless_over("find_reasons"), ["find_reasons", "close"])
    graph.add_conditional_edges("find_reasons", _unless_over("fold_dossier"), ["fold_dossier", "close"])
    graph.add_conditional_edges("fold_dossier", _unless_over("plan_day"), ["plan_day", "close"])
    graph.add_conditional_edges("plan_day", _after_plan, ["commit", "close"])
    graph.add_edge("commit", END)
    graph.add_edge("close", END)
    # Not checkpointed: a session lasts minutes, and one that dies leaves the day to the morning's policy.
    return graph.compile(checkpointer=False, name="mentor_session")


class _Session:
    """One session's state: the learner, the budget, the trace, and the tools."""

    def __init__(
        self,
        runtime: Runtime,
        repos: MentorRepos,
        learner: LearnerRecord,
        day: date,
        now: datetime,
        budget: Budget,
        evidence_until_id: int,
        trigger: str,
    ) -> None:
        self.runtime, self.repos, self.learner, self.day, self.now = runtime, repos, learner, day, now
        self.budget, self.evidence_until_id, self.trigger = budget, evidence_until_id, trigger
        self.trajectory: list[dict[str, Any]] = []
        self.steps = 0
        self._diagnostician: ChatLLM | None = None
        self.composer: tuple[ChatLLM, ChatLLM] | None = None

    @property
    def shadow(self) -> bool:
        return self.runtime.settings.mentor_mode == "shadow"

    def record_failure(self, error: Exception) -> None:
        """A failure that ends the session goes into its trace: the fallback plans the day."""
        log.warning("mentor session for learner %s failed: %s: %s", self.learner.id, type(error).__name__, error)
        self.trajectory.append({"error": f"{type(error).__name__}: {error}"[:MAX_RESULT_CHARS]})

    async def _require_evidence(self, evidence_ids: list[int]) -> None:
        """The citation check of the memory writes, for a shadow session that does not write."""
        invalid = await self.repos.evidence.invalid_citations(self.learner.id, evidence_ids)
        if invalid:
            raise ToolError(f"cited evidence does not exist or is not this learner's: {invalid}")

    # -- the loop --------------------------------------------------------------------

    async def run(self, llm: ChatLLM, diagnostician: ChatLLM) -> DayPlan | None:
        self._diagnostician = diagnostician
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": _PROMPT},
            {"role": "user", "content": self._brief()},
        ]
        plan: DayPlan | None
        plan, self.steps = await run_tool_loop(
            llm,
            messages,
            _tools(),
            self._traced,
            max_steps=self.runtime.settings.mentor_max_steps,
            nudge="Use the tools; finish with commit_plan.",
            step_attribute="mentor.step",
            parallel=True,
        )
        return plan

    def _brief(self) -> str:
        learner = self.learner
        return (
            f"Learner {learner.id}, level {learner.cefr}, goal {learner.goal or 'not set'}, "
            f"interests {', '.join(learner.interests) or 'not set'}. Plan the day {self.day.isoformat()} "
            f"(today is {self.now.date().isoformat()}). Session started by: {self.trigger}."
        )

    async def _traced(self, call: ToolCall, step: int, span: Span) -> Any:
        entry: dict[str, Any] = {"step": step, "tool": call.name, "arguments": call.arguments}
        try:
            try:
                result = await self._handle(call)
            except (ValueError, TypeError, KeyError) as error:  # malformed arguments: the model can fix them
                raise ToolError(f"bad arguments for {call.name}: {error}") from error
        except ToolError as error:
            entry.update(ok=False, result=str(error)[:MAX_RESULT_CHARS])
            self.trajectory.append(entry)
            raise
        shown = result.value.model_dump(mode="json") if isinstance(result, Finish) else result
        entry.update(ok=True, result=json.dumps(shown, ensure_ascii=False, default=str)[:MAX_RESULT_CHARS])
        self.trajectory.append(entry)
        return result

    async def _handle(self, call: ToolCall) -> Any:
        arguments = call.arguments
        match call.name:
            case "learner_snapshot":
                return await self._snapshot()
            case "skill_map":
                return await self._skill_map([str(topic) for topic in arguments.get("topic_ids") or []])
            case "fresh_evidence":
                return await self._fresh(arguments.get("topic_id"))
            case "content_status":
                return await self._content_status(str(arguments.get("topic_id", "")))
            case "dry_run_plan":
                plan = await self._plan_from(arguments.get("plan"))
                context = await self._policy_context(plan)
                return dry_run(plan, context).as_tool_result(check_plan(plan, context))
            case "diagnose":
                return await self._diagnose(str(arguments.get("question") or ""))
            case "order_content":
                return await self._order_content(arguments)
            case "order_exercises":
                return await self._order_exercises(arguments)
            case "prepare_exam":
                return await self._prepare_exam([str(topic) for topic in arguments.get("topic_ids") or []])
            case "journal_note":
                return await self._journal(arguments)
            case "hypothesis":
                return await self._hypothesis(arguments)
            case "commit_plan":
                plan = await self._plan_from(arguments.get("plan"))
                violations = check_plan(plan, await self._policy_context(plan))
                if violations:
                    for violation in violations:
                        POLICY_REFUSALS.labels(violation.rule).inc()
                    refused = json.dumps([v.as_tool_result() for v in violations], ensure_ascii=False)
                    raise ToolError(f"the plan breaks these rules, fix it and commit again: {refused}")
                return Finish(plan)
        raise ToolError(f"unknown tool {call.name!r}")

    # -- reads -----------------------------------------------------------------------

    async def _snapshot(self) -> dict[str, Any]:
        learner, repos, stores = self.learner, self.repos, self.runtime.stores
        ability = await repos.knowledge.ability(learner.id)
        statuses = await repos.knowledge.topic_statuses(learner.id, self.now)
        frontier = await self._frontier()
        entries = await repos.memory.entries(learner.id, limit=8)
        dossier = await repos.memory.latest_dossier(learner.id)
        hypotheses = await repos.memory.open_hypotheses(learner.id)
        due = await stores.cards.due(learner.id, self.now)
        sent = await stores.lessons.sent_steps(learner.id, learner.cefr)
        current = sent[-1] if sent else None
        return {
            "level": learner.cefr,
            "ability": None if ability is None else {"overall": round(ability.overall, 2), "answers": ability.answers},
            "current_step": None
            if current is None
            else {"topic": current.topic_id, "step": current.step_index, "variant": current.variant},
            "topics_in_progress": {t: s for t, s in statuses.items() if s in ("learning", "shaky")},
            "frontier": frontier[:8],
            "due_reviews": len(due),
            "open_hypotheses": [
                {"id": h.id, "statement": h.statement_ru, "status": h.status, "evidence": h.evidence_ids}
                for h in hypotheses
            ],
            "journal": [
                {"decision": e.decision, "outcome": e.outcome, "at": f"{e.created_at:%Y-%m-%d}"} for e in entries
            ],
            "dossier": None if dossier is None else dossier.summary_ru,
        }

    async def _frontier(self) -> list[str]:
        learner = self.learner
        sent = await self.runtime.stores.lessons.sent_steps(learner.id, learner.cefr)
        known = await self.repos.knowledge.known_topics(learner.id, self.now)
        graph = default_graph()
        return graph.frontier(frontier_known(graph, learner.cefr, topic_progress(sent), known), cefr=learner.cefr)

    async def _skill_map(self, topic_ids: list[str]) -> dict[str, Any]:
        graph = default_graph()
        unknown = [topic for topic in topic_ids if topic not in graph.nodes]
        if unknown or not topic_ids:
            raise ToolError(f"give known topic_ids; unknown: {unknown}")
        statuses = await self.repos.knowledge.topic_statuses(self.learner.id, self.now)
        return {
            topic: {
                "status": statuses.get(topic, "not_open"),
                "prerequisites": {p: statuses.get(p, "not_open") for p in graph.prerequisites(topic)},
            }
            for topic in topic_ids[:10]
        }

    async def _fresh(self, topic_id: object) -> list[dict[str, Any]]:
        since = self.now - QUIET_SINCE
        rows = await self.repos.evidence.since(self.learner.id, since, topic_id=str(topic_id) if topic_id else None)
        return [
            {
                "id": row.id,
                "kind": row.kind,
                "topic": row.topic_id,
                "at": f"{row.occurred_at:%Y-%m-%d %H:%M}",
                "outcome": evidence_outcome(row),
                "cancelled": row.cancelled_at is not None,
            }
            for row in rows[-MAX_FRESH:]
        ]

    async def _content_status(self, topic_id: str) -> dict[str, str]:
        settings, level = self.runtime.settings, self.learner.cefr
        curriculum = load_curriculum(level)
        ready = await self.runtime.stores.contents.ready_topics(level, curriculum.version, content_key(settings))
        failed = await self.runtime.stores.contents.unavailable_topics(
            level, curriculum.version, content_key(settings), max_attempts=settings.job_max_attempts
        )
        status = "ready" if topic_id in ready else "failed" if topic_id in failed else "missing"
        return {"topic": topic_id, "status": status}

    async def _policy_context(self, plan: DayPlan) -> PolicyContext:
        learner, stores, settings = self.learner, self.runtime.stores, self.runtime.settings
        sent = await stores.lessons.sent_steps(learner.id, learner.cefr)
        graph = default_graph()
        known = await self.repos.knowledge.known_topics(learner.id, self.now)
        curriculum = load_curriculum(learner.cefr)
        ready = await stores.contents.ready_topics(learner.cefr, curriculum.version, content_key(settings))
        invalid = await self.repos.evidence.invalid_citations(learner.id, plan.evidence_ids)
        delivered = await stores.lessons.delivered_days(learner.id, self.day)
        return PolicyContext(
            today=self.day,
            graph=graph,
            known_topics=frozenset(frontier_known(graph, learner.cefr, topic_progress(sent), known)),
            studied_topics=frozenset(step.topic_id for step in sent),
            due_reviews=len(await stores.cards.due(learner.id, self.now)),
            ready_topics=frozenset(ready),
            invalid_evidence=tuple(invalid),
            last_exam_on=await stores.exams.last_exam_on(learner.id),
            returned_on=return_day(sent_day.day for sent_day in delivered),
            taught={
                topic: TaughtTopic(
                    here.step_count, frozenset(row.step_index for row in here.sent if row.variant == "main")
                )
                for topic, here in topic_progress(sent).items()
            },
        )

    # -- delegation and writes -------------------------------------------------------------

    async def _diagnose(self, question: str) -> dict[str, Any]:
        llm = self._diagnostician
        assert llm is not None
        learner, now = self.learner, self.now
        inputs = await self.runtime.stores.profiles.inputs(learner.id, now, window_days=14)
        latest = await self.runtime.stores.profiles.latest(learner.id)
        known = current_reflection(latest.profile if latest is not None else None, now)
        errors = readable_errors(inputs)
        if known is not None and errors and known.until_error_id >= max(error.id for error in errors):
            # Nothing new since the last diagnosis: no subagent call, no second bill for the same answer.
            return {"reused": True, **known.model_dump(mode="json", include={"focus_points", "notes_ru"})}
        accuracy = await self.runtime.stores.cards.item_accuracy(learner.id, list(inputs.items))

        async def run() -> dict[str, Any]:
            found = await diagnose(
                llm,
                learner_id=learner.id,
                inputs=inputs,
                accuracy=accuracy,
                previous=inputs.reflection,
                now=now,
                reader=self.repos.evidence,
                graph=default_graph(),
                question=question or None,
            )
            if not self.shadow:
                await save_reflection(self.runtime.stores, learner.id, found, now)
            return found.model_dump(mode="json", include={"focus_points", "notes_ru"})

        return await run_subagent(self.budget, "diagnostician", run)

    async def _order_content(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """Order a remedial or contrast lesson; returns a receipt (it is written in the background)."""
        try:
            brief = ContentBrief.model_validate(arguments)
        except ValidationError as error:
            raise ToolError(f"the brief is not valid: {error.errors(include_url=False)[:3]}") from error
        unknown = [topic for topic in brief.topic_ids if topic not in all_topics()]
        if unknown:
            raise ToolError(f"unknown topics: {unknown}")
        if self.shadow:
            return {"simulated": True, "topic_id": brief.topic_id, "status": "ordered", "steps": brief.steps}
        order = await self.runtime.stores.orders.order(brief, self.learner.cefr)
        return {"order_id": order.id, "topic_id": order.topic_id, "status": order.status, "steps": brief.steps}

    async def _order_exercises(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """Compose probes, contrast pairs or drills now (a subagent call); returns their question keys."""
        if self.composer is None:
            raise ToolError("order_exercises is not available in this run")
        try:
            order = ExerciseOrder.model_validate(arguments)
        except ValidationError as error:
            raise ToolError(f"the order is not valid: {error.errors(include_url=False)[:3]}") from error
        if order.theme is not None and order.theme not in self.learner.interests:
            raise ToolError(f"theme must be one of the learner's interests: {self.learner.interests}")
        item = await self.runtime.stores.items.get_by_key(order.item_key)
        if item is None:
            raise ToolError(f"unknown item_key {order.item_key!r}")
        if self.shadow:
            return {"simulated": True, "question_keys": [], "kept": 0, "asked": order.count}
        writer, critic = self.composer

        async def run() -> dict[str, Any]:
            exercises, priors = await compose_exercises(
                writer, critic, order, item, cefr=self.learner.cefr, learner_id=self.learner.id, now=self.now
            )
            await self.runtime.stores.exercises.save(exercises, priors)
            return {"question_keys": [e.question_key for e in exercises], "kept": len(exercises), "asked": order.count}

        return await run_subagent(self.budget, "exercise_composer", run)

    async def _prepare_exam(self, topic_ids: list[str]) -> dict[str, Any]:
        """How many unseen questions each topic has for an exam (code runs and scores the exam itself)."""
        if not topic_ids:
            raise ToolError("give the topic_ids of the block")
        counts = await unseen_counts(self.runtime.stores, self.learner, topic_ids)
        return {"unseen_questions": counts, "ready": all(count >= MIN_UNSEEN for count in counts.values())}

    async def _journal(self, arguments: dict[str, Any]) -> dict[str, Any]:
        try:
            expectation = Expectation.model_validate(arguments["expectation"]) if arguments.get("expectation") else None
            if self.shadow:
                await self._require_evidence([int(i) for i in arguments.get("evidence_ids") or []])
                return {"simulated": True, "entry_id": 0}
            entry = await self.repos.memory.add_entry(
                self.learner.id,
                decision=str(arguments.get("decision", ""))[:300],
                reason=str(arguments.get("reason", ""))[:500],
                evidence_ids=[int(i) for i in arguments.get("evidence_ids") or []],
                expectation=expectation,
                now=self.now,
            )
        except (ValidationError, InvalidCitationsError, ValueError) as error:
            raise ToolError(f"journal entry refused: {error}") from error
        return {"entry_id": entry.id}

    async def _hypothesis(self, arguments: dict[str, Any]) -> dict[str, Any]:
        evidence = [int(i) for i in arguments.get("evidence_ids") or []]
        if self.shadow:
            await self._require_evidence(evidence)
            return {"simulated": True, "hypothesis_id": arguments.get("hypothesis_id", 0)}
        try:
            if arguments.get("action") == "open":
                opened = await self.repos.memory.open_hypothesis(
                    self.learner.id,
                    statement_ru=str(arguments.get("statement_ru", ""))[:300],
                    evidence_ids=evidence,
                    topic_id=arguments.get("topic_id"),
                    now=self.now,
                )
                return {"hypothesis_id": opened.id, "status": opened.status}
            status: HypothesisStatus = arguments.get("status", "")
            moved = await self.repos.memory.move_hypothesis(
                self.learner.id, int(arguments.get("hypothesis_id", 0)), status, evidence_ids=evidence, now=self.now
            )
            return {"hypothesis_id": moved.id, "status": moved.status}
        except (InvalidCitationsError, ValueError) as error:
            raise ToolError(f"hypothesis refused: {error}") from error

    async def _plan_from(self, arguments: object) -> DayPlan:
        if not isinstance(arguments, dict):
            raise ToolError("pass the plan as an object")
        try:
            plan = DayPlan.model_validate(
                {
                    **arguments,
                    "learner_id": self.learner.id,
                    "plan_date": self.day,
                    "source": "agent",
                    "created_at": self.now,
                    "evidence_until_id": self.evidence_until_id,
                    "provenance": build_provenance(component="mentor", schema_version=SCHEMA_VERSIONS["day_plan"]),
                }
            )
        except ValidationError as error:
            problems = json.dumps(error.errors(include_url=False)[:5], ensure_ascii=False, default=str)
            raise ToolError(f"the plan is not valid: {problems}") from error
        sent = await self.runtime.stores.lessons.sent_steps(self.learner.id, self.learner.cefr)
        return _with_owned_steps(plan, topic_progress(sent))

    async def maybe_fold_dossier(self, llm: ChatLLM) -> None:
        """Once a week, fold the journal into the dossier (one model call, on the session's budget)."""
        if self.shadow:
            return
        memory, learner = self.repos.memory, self.learner
        previous = await memory.latest_dossier(learner.id)
        if previous is not None and self.now - previous.created_at < DOSSIER_EVERY:
            return
        entries = await memory.entries(learner.id, after_id=previous.until_entry_id if previous else 0)
        if len(entries) < DOSSIER_MIN_ENTRIES:
            return
        try:
            await memory.save_dossier(await write_dossier(llm, learner.id, entries, previous, self.now))
        except (LLMError, LLMWriteError) as error:
            log.warning("dossier for learner %s not written: %s", learner.id, error)


_EVENING = _evening_graph()


def _with_owned_steps(plan: DayPlan, progress: dict[str, TopicProgress]) -> DayPlan:
    """Code decides what a step's variant, pinned content and finished topic are; the model only names the step."""

    def owned(choice: StepChoice, day_type: str) -> StepChoice:
        here = progress.get(choice.topic_id)
        leaving = progress.get(choice.leaving_topic_id) if choice.leaving_topic_id else None
        return choice.model_copy(
            update={
                "variant": "alt" if day_type == "reteach" else "main",
                "content_id": here.content_id if here is not None else None,
                "leaving_topic_id": choice.leaving_topic_id if leaving is not None and is_done(leaving) else None,
            }
        )

    changes: dict[str, Any] = {}
    if plan.step is not None:
        changes["step"] = owned(plan.step, plan.day_type)
    if plan.fallback is not None and plan.fallback.step is not None:
        branch = owned(plan.fallback.step, plan.fallback.day_type)
        changes["fallback"] = plan.fallback.model_copy(update={"step": branch})
    return plan.model_copy(update=changes)


def _tools() -> list[dict[str, Any]]:
    def tool(name: str, description: str, properties: dict[str, Any], required: list[str]) -> dict[str, Any]:
        parameters = {"type": "object", "properties": properties, "required": required}
        return {"type": "function", "function": {"name": name, "description": description, "parameters": parameters}}

    plan = tool_schema(DayPlan, name="plan", description="", owned=_OWNED_BY_CODE)["function"]["parameters"]
    evidence = {"type": "array", "items": {"type": "integer"}, "description": "ids from fresh_evidence"}
    expectation = Expectation.model_json_schema()
    topic = {"type": "string"}
    return [
        tool("learner_snapshot", "Level, ability, current step, frontier, due reviews, hypotheses, journal.", {}, []),
        tool(
            "skill_map",
            "Status of topics and of their prerequisites.",
            {"topic_ids": {"type": "array", "items": topic}},
            ["topic_ids"],
        ),
        tool(
            "fresh_evidence",
            "The learner's latest answers and events, optionally for one topic.",
            {"topic_id": topic},
            [],
        ),
        tool(
            "content_status",
            "Whether a topic's content is ready, failed or missing.",
            {"topic_id": topic},
            ["topic_id"],
        ),
        tool(
            "dry_run_plan",
            "What a draft plan would make of the day, and which rules it breaks.",
            {"plan": plan},
            ["plan"],
        ),
        tool(
            "diagnose",
            "Ask the Diagnostician why the learner errs (a subagent call).",
            {"question": {"type": "string"}},
            ["question"],
        ),
        tool(
            "order_content",
            "Order a remedial (one topic and the error type) or a contrast (two topics) lesson. Returns a receipt "
            "with the topic_id to plan; it is written in the background, so give the plan a fallback branch.",
            ContentBrief.model_json_schema()["properties"],
            ["kind", "topic_ids", "focus_ru"],
        ),
        tool(
            "order_exercises",
            "Compose probes (tell a hypothesis apart), contrast pairs or drills for one item; returns question keys "
            "to put in the plan's practice.probe_question_keys. Counts as a subagent call.",
            ExerciseOrder.model_json_schema()["properties"],
            ["kind", "item_key"],
        ),
        tool(
            "prepare_exam",
            "Prepare an exam on a block of topics.",
            {"topic_ids": {"type": "array", "items": topic}},
            ["topic_ids"],
        ),
        tool(
            "journal_note",
            "Record a decision, its reason, its evidence and a checkable expectation.",
            {
                "decision": {"type": "string"},
                "reason": {"type": "string"},
                "evidence_ids": evidence,
                "expectation": expectation,
            },
            ["decision", "reason", "evidence_ids"],
        ),
        tool(
            "hypothesis",
            "Open a hypothesis, or move one to probing, confirmed or refuted.",
            {
                "action": {"type": "string", "enum": ["open", "move"]},
                "statement_ru": {"type": "string"},
                "topic_id": topic,
                "hypothesis_id": {"type": "integer"},
                "status": {"type": "string", "enum": ["probing", "confirmed", "refuted"]},
                "evidence_ids": evidence,
            },
            ["action", "evidence_ids"],
        ),
        tool(
            "commit_plan",
            "Commit the day plan. Ends the session once the policy layer accepts it.",
            {"plan": plan},
            ["plan"],
        ),
    ]
