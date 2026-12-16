"""The Mentor against the rules, offline: the real prompt, tools' schemas, model and policy layer.

A learner's state comes from a decision scenario or a synthetic learner instead of the database.
Read tools answer from that state, write tools answer `simulated`, and `commit_plan` goes through
the same policy checks as in production. Every run spends real money, under one `--max-cost` cap:

    uv run python -m english_agent.mentor_eval scenarios --max-cost 3
    uv run python -m english_agent.mentor_eval simulate --learners 5 --days 14 --seed 1 --max-cost 10

As in production, a simulated day calls the model only when it needs judgement; other days go to
the rules. The simulator's numbers compare versions, they promise nothing about real learners.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from opentelemetry.trace import Span
from pydantic import ValidationError

from english_agent.config import get_settings
from english_agent.day_plan import frontier_known
from english_agent.llm import AnthropicLLM, ChatLLM, LLMError, ToolCall, make_client
from english_agent.llm.agent_loop import Budget, BudgetExceeded, Finish, MeteredLLM, ToolError, run_tool_loop
from english_agent.mentor import _PROMPT, _tools, _with_owned_steps
from english_agent.mentor_triggers import FAILING_BELOW
from english_agent.models.cefr import Cefr
from english_agent.models.content_order import ContentBrief
from english_agent.models.curriculum import all_topics
from english_agent.models.plan import DayPlan, DayType
from english_agent.models.storage import ItemAccuracy, SentStep
from english_agent.policies import PAUSE_GAP, PolicyContext, TaughtTopic, check_plan, dry_run
from english_agent.progression import topic_progress
from english_agent.scenarios import DAY, Scenario, load_scenarios, report, run_scenarios, sent_steps
from english_agent.scenarios import fallback_decider as scenario_rules
from english_agent.simulator import START, DayChoice, SimState, fallback_decider, run
from english_agent.topic_graph import default_graph

log = logging.getLogger(__name__)

MAX_STEPS = 12


@dataclass
class LearnerView:
    """What one offline decision knows about the learner."""

    cefr: Cefr
    day: date
    sent: list[SentStep]
    accuracy: dict[str, ItemAccuracy]
    known: set[str]
    days_away: int = 0
    due_reviews: int = 0
    orders: dict[str, str] = field(default_factory=dict)  # an ordered lesson's topic id -> the topic it repairs

    def evidence(self) -> list[dict[str, Any]]:
        rows = [
            {"id": number, "item": key, "checks": a.checks, "correct": a.correct, "days": a.days}
            for number, (key, a) in enumerate(sorted(self.accuracy.items()), start=1)
        ]
        return rows or [{"id": 1, "kind": "lesson_sent", "note": "no graded answers yet"}]


class _OfflineSession:
    def __init__(self, view: LearnerView) -> None:
        self.view = view
        self.graph = default_graph()
        self.progress = topic_progress(view.sent)

    def _known(self) -> set[str]:
        return frontier_known(self.graph, self.view.cefr, self.progress, self.view.known)

    def _plan(self, arguments: object) -> DayPlan:
        if not isinstance(arguments, dict):
            raise ToolError("pass the plan as an object")
        at = datetime.combine(self.view.day, datetime.min.time(), UTC)
        try:
            plan = DayPlan.model_validate(
                {**arguments, "learner_id": 1, "plan_date": self.view.day, "source": "agent", "created_at": at}
            )
        except ValidationError as error:
            raise ToolError(f"the plan is not valid: {error.errors(include_url=False)[:5]}") from error
        return _with_owned_steps(plan, self.progress)

    def _context(self, plan: DayPlan) -> PolicyContext:
        view = self.view
        valid = {row["id"] for row in view.evidence()}
        return PolicyContext(
            today=view.day,
            graph=self.graph,
            known_topics=frozenset(self._known()),
            studied_topics=frozenset(self.progress),
            due_reviews=view.due_reviews,
            ready_topics=frozenset({*all_topics(), *view.orders}),
            invalid_evidence=tuple(i for i in plan.evidence_ids if i not in valid),
            returned_on=view.day if timedelta(days=view.days_away) >= PAUSE_GAP else None,
            taught={
                topic: TaughtTopic(
                    here.step_count, frozenset(row.step_index for row in here.sent if row.variant == "main")
                )
                for topic, here in self.progress.items()
            },
        )

    def _snapshot(self) -> dict[str, Any]:
        view = self.view
        current = view.sent[-1] if view.sent else None
        return {
            "level": view.cefr,
            "current_step": None
            if current is None
            else {"topic": current.topic_id, "step": current.step_index, "variant": current.variant},
            "topics_in_progress": {
                topic: {
                    "steps_sent": len({r.step_index for r in here.sent if r.variant == "main"}),
                    "step_count": here.step_count,
                }
                for topic, here in self.progress.items()
            },
            "frontier": self.graph.frontier(self._known(), cefr=view.cefr)[:8],
            "days_since_last_lesson": view.days_away,
            "due_reviews": view.due_reviews,
            "open_hypotheses": [],
            "journal": [],
            "dossier": None,
        }

    async def handle(self, call: ToolCall, step: int, span: Span) -> Any:
        arguments = call.arguments
        match call.name:
            case "learner_snapshot":
                return self._snapshot()
            case "fresh_evidence":
                return self.view.evidence()
            case "skill_map":
                known = self._known()
                topics = [str(topic) for topic in arguments.get("topic_ids") or []][:10]
                unknown = [topic for topic in topics if topic not in self.graph.nodes]
                if unknown or not topics:
                    raise ToolError(f"give known topic_ids; unknown: {unknown}")
                return {
                    topic: {
                        "status": "known" if topic in known else "learning" if topic in self.progress else "not_open",
                        "prerequisites": {p: p in known for p in self.graph.prerequisites(topic)},
                    }
                    for topic in topics
                }
            case "content_status":
                return {"topic": str(arguments.get("topic_id", "")), "status": "ready"}
            case "dry_run_plan":
                plan = self._plan(arguments.get("plan"))
                context = self._context(plan)
                return dry_run(plan, context).as_tool_result(check_plan(plan, context))
            case "order_content":
                try:
                    brief = ContentBrief.model_validate(arguments)
                except ValidationError as error:
                    raise ToolError(f"the brief is not valid: {error.errors(include_url=False)[:3]}") from error
                self.view.orders[brief.topic_id] = brief.topic_ids[0]
                return {"simulated": True, "topic_id": brief.topic_id, "status": "ready", "steps": brief.steps}
            case "order_exercises":
                return {"simulated": True, "question_keys": [], "kept": 0}
            case "prepare_exam":
                return {"simulated": True, "ready": True}
            case "journal_note":
                return {"simulated": True, "entry_id": 0}
            case "hypothesis":
                return {"simulated": True, "hypothesis_id": 0}
            case "diagnose":
                raise ToolError("the Diagnostician is not available offline: decide from the evidence")
            case "commit_plan":
                plan = self._plan(arguments.get("plan"))
                violations = check_plan(plan, self._context(plan))
                if violations:
                    refused = json.dumps([v.as_tool_result() for v in violations], ensure_ascii=False)
                    raise ToolError(f"the plan breaks these rules, fix it and commit again: {refused}")
                return Finish(plan)
        raise ToolError(f"unknown tool {call.name!r}")


async def decide_plan(llm: ChatLLM, view: LearnerView, budget: Budget) -> DayPlan | None:
    """The Mentor's plan for this state; None when it committed none. A spent `budget` is raised."""
    session = _OfflineSession(view)
    brief = f"Learner 1, level {view.cefr}. Plan the day {view.day.isoformat()}. Session started by: eval."
    messages: list[dict[str, Any]] = [{"role": "system", "content": _PROMPT}, {"role": "user", "content": brief}]
    try:
        plan: DayPlan | None
        plan, _ = await run_tool_loop(
            MeteredLLM(llm, budget),
            messages,
            _tools(),
            session.handle,
            max_steps=MAX_STEPS,
            nudge="Use the tools; finish with commit_plan.",
            parallel=True,
        )
    except BudgetExceeded:
        raise
    except LLMError as error:
        log.warning("offline session failed: %s", error)
        return None
    return plan


def scenario_decider(llm: ChatLLM, budget: Budget) -> Callable[[Scenario], Awaitable[DayType | None]]:
    async def decide(scenario: Scenario) -> DayType | None:
        rows, accuracy = sent_steps(scenario)
        known = {*scenario.known_topics}
        view = LearnerView(scenario.cefr, DAY, rows, accuracy, known, scenario.days_away, scenario.due_reviews)
        plan = await decide_plan(llm, view, budget)
        return plan.day_type if plan is not None else None

    return decide


def needs_session(state: SimState) -> bool:
    """The simulator's stand-in for the event triggers: the latest step is going badly."""
    if not state.sent:
        return False
    last = state.sent[-1]
    accuracy = state.accuracy.get(f"{last.topic_id}:s{last.step_index}")
    return accuracy is not None and accuracy.ratio is not None and accuracy.ratio < FAILING_BELOW


def simulator_decider(
    llm: ChatLLM, budget: Budget, loop: asyncio.AbstractEventLoop
) -> Callable[[SimState], DayChoice | None]:
    """A synchronous decider for the simulator's thread: the model on hard days, the rules on the others."""

    def decide(state: SimState) -> DayChoice | None:
        if not needs_session(state):
            return fallback_decider(state)
        view = LearnerView(
            "A2", START + timedelta(days=state.day), list(state.sent), dict(state.accuracy), set(state.known_topics)
        )
        plan = asyncio.run_coroutine_threadsafe(decide_plan(llm, view, budget), loop).result()
        if plan is None or plan.step is None:
            return fallback_decider(state) if plan is None else None
        topic = view.orders.get(plan.step.topic_id, plan.step.topic_id)
        return DayChoice(plan.day_type, topic, plan.step.step_index, plan.step.variant)

    return decide


async def _run(args: argparse.Namespace) -> int:
    settings = get_settings()
    budget = Budget(max_calls=args.max_calls, max_cost_usd=args.max_cost, subject="the eval")
    async with make_client(settings) as client:
        llm = AnthropicLLM(settings, model=settings.mentor_model, effort=settings.mentor_effort, client=client)
        try:
            if args.command == "scenarios":
                scenarios = load_scenarios().scenarios
                print("rules:\n" + report(await run_scenarios(scenario_rules, scenarios)))
                print("mentor:\n" + report(await run_scenarios(scenario_decider(llm, budget), scenarios)))
            else:
                loop = asyncio.get_running_loop()
                print(run(fallback_decider, learners=args.learners, days=args.days, seed=args.seed).render("rules"))
                decide = simulator_decider(llm, budget, loop)
                mentor = await asyncio.to_thread(run, decide, learners=args.learners, days=args.days, seed=args.seed)
                print(mentor.render("mentor"))
        except BudgetExceeded as error:
            print(f"stopped: {error} (calls {budget.calls}, ${budget.cost_usd:.2f})")
            return 2
    print(f"model calls {budget.calls}, cost ${budget.cost_usd:.2f}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compare the Mentor with the rules, offline (spends real money).")
    parser.add_argument("command", choices=["scenarios", "simulate"])
    parser.add_argument("--max-cost", type=float, required=True, help="stop the whole eval past this many USD")
    parser.add_argument("--max-calls", type=int, default=1000)
    parser.add_argument("--learners", type=int, default=5)
    parser.add_argument("--days", type=int, default=14)
    parser.add_argument("--seed", type=int, default=1)
    return asyncio.run(_run(parser.parse_args(argv)))


if __name__ == "__main__":
    raise SystemExit(main())
