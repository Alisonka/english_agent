"""The Arbiter: a stronger, independent second opinion on a disputed translation grade.

The learner taps "Оспорить оценку". The Arbiter (ARBITER_MODEL, high effort) grades the answer
again without seeing the first verdict or the Diagnostician's notes; code compares the two. A
sentence the first check corrected and the Arbiter accepts is overturned, and the data is
compensated: the error and the evidence are cancelled, the Elo move is taken back, and the card is
rebuilt as if the rating had not happened. Otherwise the learner gets the Arbiter's fuller
explanation. One dispute per answer; the share of overturned grades measures the grader.

The Arbiter is a stronger opinion, not the ground truth; it never lowers a grade. A LangGraph
graph: rule -> compensate -> reply.
"""

from __future__ import annotations

import html
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, TypedDict

from anthropic import AsyncAnthropic
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.runtime import Runtime

from english_agent.config import Settings
from english_agent.grader import grade_translation
from english_agent.grading import Grader
from english_agent.llm import AnthropicLLM
from english_agent.metrics import ARBITRATIONS
from english_agent.models.practice import TranslationGrade
from english_agent.models.storage import GradingInput, GradingTask
from english_agent.storage import Stores
from english_agent.telegram.sender import Sender, TelegramError
from english_agent.tracing import mark_learner

log = logging.getLogger(__name__)

ArbitrationOutcome = Literal["none", "upheld", "overturned"]


def make_arbiter(settings: Settings, client: AsyncAnthropic | None = None) -> Grader | None:
    """Grade disputes with ARBITER_MODEL; None when the Arbiter is off (empty ARBITER_MODEL)."""
    if not settings.arbiter_model:
        return None
    llm = AnthropicLLM(settings, model=settings.arbiter_model, effort=settings.arbiter_effort, client=client)

    async def grade(task: GradingInput, text: str) -> TranslationGrade:
        return await grade_translation(llm, task, text)

    return grade


def overturned_sentences(first: TranslationGrade, second: TranslationGrade) -> list[int]:
    """Sentences the first check corrected that the Arbiter accepts as they are."""
    accepted = {sentence.n for sentence in second.sentences if sentence.verdict == "correct"}
    return sorted(sentence.n for sentence in first.sentences if sentence.verdict == "fixed" and sentence.n in accepted)


def render_ruling(second: TranslationGrade, overturned: list[int]) -> str:
    if overturned:
        numbers = ", ".join(str(n) for n in overturned)
        return f"✅ Независимая проверка пересмотрела оценку: предложения {numbers} засчитаны как верные."
    lines = ["Независимая проверка согласна с оценкой. Подробнее:"]
    for sentence in sorted(second.sentences, key=lambda item: item.n):
        if sentence.verdict == "fixed":
            lines.append(f"{sentence.n}. {html.escape(sentence.corrected)} — {html.escape(sentence.explanation_ru)}")
    return "\n".join(lines)


@dataclass(frozen=True)
class _Dispute:
    """What one ruling works with: the graph's context."""

    stores: Stores
    sender: Sender
    arbiter: Grader
    task: GradingTask
    first: TranslationGrade  # the disputed grade


class _DisputeState(TypedDict, total=False):
    second: TranslationGrade
    undone: list[int]  # the sentences whose grade was overturned


async def _rule(state: _DisputeState, runtime: Runtime[_Dispute]) -> dict[str, Any]:
    task = runtime.context.task
    independent = task.input.model_copy(update={"learner": None})  # the Arbiter does not see the notes
    return {"second": await runtime.context.arbiter(independent, task.answer.answer_text)}


async def _compensate(state: _DisputeState, runtime: Runtime[_Dispute]) -> dict[str, Any]:
    dispute, second = runtime.context, state["second"]
    overturned = overturned_sentences(dispute.first, second)
    answer_id = dispute.task.answer.id
    return {"undone": await dispute.stores.practice.overturn(answer_id, second, overturned, datetime.now(UTC))}


async def _reply(state: _DisputeState, runtime: Runtime[_Dispute]) -> dict[str, Any]:
    task = runtime.context.task
    try:
        await runtime.context.sender.send_text(task.telegram_chat_id, render_ruling(state["second"], state["undone"]))
    except TelegramError as error:
        log.warning("could not deliver the ruling on answer %s: %s", task.answer.id, error)
    return {}


def _dispute_graph() -> CompiledStateGraph[_DisputeState, _Dispute, _DisputeState, _DisputeState]:
    graph = StateGraph(_DisputeState, context_schema=_Dispute)
    graph.add_node("rule", _rule)
    graph.add_node("compensate", _compensate)
    graph.add_node("reply", _reply)
    graph.add_edge(START, "rule")
    graph.add_edge("rule", "compensate")
    graph.add_edge("compensate", "reply")
    graph.add_edge("reply", END)
    return graph.compile(checkpointer=False, name="dispute")


_DISPUTE = _dispute_graph()


async def arbitrate(stores: Stores, sender: Sender, arbiter: Grader, answer_id: int) -> ArbitrationOutcome:
    """Rule on one disputed answer; "none" when there is nothing to rule on (or it was ruled already)."""
    task = await stores.practice.for_arbitration(answer_id)
    if task is None or task.answer.grade is None:
        return "none"
    mark_learner(task.answer.learner_id)
    final = await _DISPUTE.ainvoke({}, context=_Dispute(stores, sender, arbiter, task, task.answer.grade))
    outcome: ArbitrationOutcome = "overturned" if final["undone"] else "upheld"
    ARBITRATIONS.labels(outcome).inc()
    if final["undone"]:
        log.info("answer %s: the Arbiter overturned sentences %s", answer_id, final["undone"])
    return outcome
