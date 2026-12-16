from __future__ import annotations

from typing import Any

import pytest

from english_agent.llm import AssistantTurn, ToolCall, Usage
from english_agent.llm.agent_loop import Budget, BudgetExceeded
from english_agent.mentor_eval import LearnerView, decide_plan, needs_session, scenario_decider
from english_agent.models.storage import ItemAccuracy
from english_agent.scenarios import DAY, load_scenarios, sent_steps
from english_agent.simulator import SimState
from fakes import ScriptedLLM


def turn(name: str, args: dict[str, Any], cost: float = 0.01) -> AssistantTurn:
    return AssistantTurn(
        content=None, tool_calls=[ToolCall(id="c", name=name, arguments=args)], usage=Usage(cost_usd=cost)
    )


def commit(day_type: str, index: int) -> dict[str, Any]:
    return {
        "plan": {
            "day_type": day_type,
            "step": {"topic_id": "comparatives", "step_index": index},
            "evidence_ids": [1],
            "explanation_ru": "Продолжаем тему.",
        }
    }


def steady() -> Any:
    return next(s for s in load_scenarios().scenarios if s.id == "s10_steady_progress")


async def test_a_scenario_is_decided_through_the_real_policy() -> None:
    llm = ScriptedLLM(
        [turn("commit_plan", commit("continue_topic", 1)), turn("commit_plan", commit("continue_topic", 2))]
    )

    decided = await scenario_decider(llm, Budget(10, 1.0))(steady())

    assert decided == "continue_topic"
    refusal = [m for m in llm.transcripts[1] if m["role"] == "tool"][-1]["content"]
    assert "already sent" in refusal


async def test_the_eval_stops_at_its_cost_cap() -> None:
    rows, accuracy = sent_steps(steady())
    view = LearnerView("A2", DAY, rows, accuracy, set())
    llm = ScriptedLLM([turn("learner_snapshot", {}, cost=0.6)] * 3)

    with pytest.raises(BudgetExceeded):
        await decide_plan(llm, view, Budget(10, 1.0))


def test_the_simulator_calls_the_model_only_on_a_failing_step() -> None:
    rows, _ = sent_steps(steady())
    last = rows[-1]
    key = f"{last.topic_id}:s{last.step_index}"
    assert not needs_session(SimState(day=1))
    assert not needs_session(
        SimState(day=1, sent=rows, accuracy={key: ItemAccuracy(item_id=1, checks=5, correct=4, days=1)})
    )
    assert needs_session(
        SimState(day=1, sent=rows, accuracy={key: ItemAccuracy(item_id=1, checks=5, correct=1, days=1)})
    )
