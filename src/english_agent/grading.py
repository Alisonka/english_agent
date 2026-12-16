"""Grading one translation answer: the model's grade, stored, then shown in place of "⏳ Проверяю…".

`grade_answer` takes only the answer id and reads everything else from the database, so the job
that runs it can run twice without harm: an answer that is no longer pending is left alone.
Whatever goes wrong, the learner hears back: a failed grading marks the answer failed (they can
send it again) and says so. A LangGraph graph:

    grade -> store -> show -> refresh (the learner's profile)
          -> give_up (no grade: release the task and say so)
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, TypedDict

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from anthropic import AsyncAnthropic
from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph
from langgraph.runtime import Runtime
from sqlalchemy.exc import SQLAlchemyError

from english_agent.config import Settings
from english_agent.grader import grade_translation
from english_agent.llm import AnthropicLLM, LLMUnavailable
from english_agent.models.practice import TranslationGrade
from english_agent.models.storage import GradingInput, GradingTask
from english_agent.profile import current_reflection, refresh_profile
from english_agent.reflector import Reflector
from english_agent.storage.repositories import Stores
from english_agent.telegram.render import render_grade
from english_agent.telegram.sender import Sender, TelegramError
from english_agent.tracing import mark_learner

GRADING = "⏳ Проверяю…"
GRADE_FAILED = "Не получилось проверить перевод. Пришли ответ ещё раз чуть позже."
MAX_GRADING_ATTEMPTS = 3
DISPUTE_PREFIX = "dispute:"

Grader = Callable[[GradingInput, str], Awaitable[TranslationGrade]]

log = logging.getLogger(__name__)


def make_grader(settings: Settings, client: AsyncAnthropic | None = None) -> Grader:
    """Grade with GRADER_MODEL at GRADER_EFFORT through the process's Claude client."""
    llm = AnthropicLLM(settings, model=settings.grader_model, effort=settings.grader_effort, client=client)

    async def grade(task: GradingInput, text: str) -> TranslationGrade:
        return await grade_translation(llm, task, text)

    return grade


def dispute_keyboard(answer_id: int) -> InlineKeyboardMarkup:
    button = InlineKeyboardButton(text="Оспорить оценку", callback_data=f"{DISPUTE_PREFIX}{answer_id}")
    return InlineKeyboardMarkup(inline_keyboard=[[button]])


async def refresh_profile_safely(stores: Stores, learner_id: int, reflect: Reflector | None = None) -> None:
    """The profile is derived data: a failure here is logged and never reaches the learner."""
    try:
        await refresh_profile(stores, learner_id, datetime.now(UTC), reflect=reflect)
    except SQLAlchemyError as error:
        log.warning("profile refresh failed for learner %s: %s", learner_id, error)


@dataclass(frozen=True)
class _Grading:
    """What one grading works with: the graph's context."""

    stores: Stores
    sender: Sender
    grade: Grader
    task: GradingTask
    now: datetime
    retry_transient: bool
    refresh: Callable[[int], Awaitable[None]] | None


class _GradingState(TypedDict, total=False):
    result: TranslationGrade
    failure: str  # why there is no grade


async def _grade(state: _GradingState, runtime: Runtime[_Grading]) -> dict[str, Any]:
    """The grader also sees the Reflector's current reading of the learner, for its explanations."""
    grading, answer = runtime.context, runtime.context.task.answer
    latest = await grading.stores.profiles.latest(answer.learner_id)
    reflection = current_reflection(latest.profile if latest is not None else None, grading.now)
    try:
        result = await grading.grade(grading.task.input.model_copy(update={"learner": reflection}), answer.answer_text)
    except LLMUnavailable:
        if grading.retry_transient and answer.grading_attempts < MAX_GRADING_ATTEMPTS:
            raise
        log.exception("grading failed: the model stayed unavailable")
        return {"failure": "the model stayed unavailable"}
    except Exception as error:  # the learner must hear back whatever went wrong
        log.exception("grading failed: %s: %s", type(error).__name__, error)
        return {"failure": f"{type(error).__name__}: {error}"}
    return {"result": result}


async def _store(state: _GradingState, runtime: Runtime[_Grading]) -> dict[str, Any]:
    await runtime.context.stores.practice.finish_translation_answer(runtime.context.task.answer.id, state["result"])
    return {}


async def _show_grade(state: _GradingState, runtime: Runtime[_Grading]) -> dict[str, Any]:
    task = runtime.context.task
    await _show(
        runtime.context.sender,
        task.telegram_chat_id,
        task.answer.progress_message_id,
        render_grade(state["result"]),
        reply_markup=dispute_keyboard(task.answer.id),
    )
    return {}


async def _refresh(state: _GradingState, runtime: Runtime[_Grading]) -> dict[str, Any]:
    grading, learner_id = runtime.context, runtime.context.task.answer.learner_id
    if grading.refresh is None:
        await refresh_profile_safely(grading.stores, learner_id)
        return {}
    try:
        await grading.refresh(learner_id)
    except Exception as error:  # the grade is stored and shown: a lost refresh is made up by the next one
        log.warning("could not queue the profile refresh for learner %s: %s", learner_id, error)
    return {}


async def _give_up(state: _GradingState, runtime: Runtime[_Grading]) -> dict[str, Any]:
    """Release the task, so the learner can answer again, and tell them."""
    grading, task = runtime.context, runtime.context.task
    await grading.stores.practice.fail_translation_answer(task.answer.id, state["failure"])
    await _show(grading.sender, task.telegram_chat_id, task.answer.progress_message_id, GRADE_FAILED)
    return {}


def _after_grade(state: _GradingState) -> Literal["store", "give_up"]:
    return "store" if "result" in state else "give_up"


def _grading_graph() -> CompiledStateGraph[_GradingState, _Grading, _GradingState, _GradingState]:
    graph = StateGraph(_GradingState, context_schema=_Grading)
    graph.add_node("grade", _grade)
    graph.add_node("store", _store)
    graph.add_node("show", _show_grade)
    graph.add_node("refresh", _refresh)
    graph.add_node("give_up", _give_up)
    graph.add_edge(START, "grade")
    graph.add_conditional_edges("grade", _after_grade, ["store", "give_up"])
    graph.add_edge("store", "show")
    graph.add_edge("show", "refresh")
    graph.add_edge("refresh", END)
    graph.add_edge("give_up", END)
    # Not checkpointed: the answer's status in the database already makes a repeated job safe.
    return graph.compile(checkpointer=False, name="grading")


_GRADING = _grading_graph()


async def grade_answer(
    stores: Stores,
    sender: Sender,
    grade: Grader,
    answer_id: int,
    *,
    retry_transient: bool = False,
    refresh: Callable[[int], Awaitable[None]] | None = None,
) -> bool:
    """Grade a pending answer, store the result and show it; False when there was nothing to grade.

    With `retry_transient` (a queued job), a rate-limited or unreachable Claude API leaves the
    answer pending and re-raises, so the job is retried, until MAX_GRADING_ATTEMPTS are used.
    `refresh` hands the profile refresh to the queue, where the Reflector may run; without it the
    profile is only recomputed here.
    """
    now = datetime.now(UTC)
    task = await stores.practice.begin_grading(answer_id, now)
    if task is None:  # graded already (a redelivered job), or failed and waiting for a new answer
        return False
    # Before the graph: its nodes inherit the mark, but one node cannot set it for the next.
    mark_learner(task.answer.learner_id)
    await _GRADING.ainvoke({}, context=_Grading(stores, sender, grade, task, now, retry_transient, refresh))
    return True


async def give_up_grading(stores: Stores, sender: Sender, answer_id: int, reason: str) -> None:
    """Every attempt failed or hung: release the task so the learner can answer again, and tell them."""
    task = await stores.practice.translation_for_grading(answer_id)
    if task is None or task.answer.status != "pending":
        return
    await stores.practice.fail_translation_answer(answer_id, reason)
    await _show(sender, task.telegram_chat_id, task.answer.progress_message_id, GRADE_FAILED)


async def _show(
    sender: Sender, chat_id: str, message_id: int | None, text: str, *, reply_markup: InlineKeyboardMarkup | None = None
) -> None:
    """Replace the progress message (or send a new one); a Telegram failure is only logged: the grade is stored."""
    try:
        if message_id is None:
            await sender.send_text(chat_id, text, reply_markup=reply_markup)
        else:
            await sender.edit_text(chat_id, message_id, text, reply_markup=reply_markup)
    except TelegramError as error:
        log.warning("could not deliver the grade: %s", error)
