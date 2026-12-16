"""The Examiner: an exam on a block of studied topics, run by code and reported by a model.

Preparation: the pool holds the topics' bank questions the learner has never answered, so the exam
tests the construction, not the memory of a question. The exam itself is code: one quiz poll at a
time, the next chosen adaptively from the running ability estimate (`english_agent.adaptive`), until
every topic is settled or the limit is reached. Scoring is code too: a verdict per topic from its
answers. The model (EXAMINER_MODEL) only writes the short summary and one recommendation per topic.
Mastered topics are marked "confirmed"; when the whole level is known, the learner is offered the
next level and confirms it with a button. Every answer is evidence and moves the ability.

An exam (and the placement test, which shares the loop) is a LangGraph graph that stops after each
question and goes on, in another job, once the answer is there:

    ask -> wait (interrupt) -> ask -> ... -> finish

The `exams` row stays the truth about what was asked and answered; the graph's saved state only says
where the exam stands. An exam whose thread is lost is picked up from the row.
"""

from __future__ import annotations

import html
import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal, TypedDict

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from langgraph.types import Command, interrupt

from english_agent.adaptive import AdaptiveTest, Candidate
from english_agent.knowledge import question_key, start_ability, start_difficulty, topic_meta
from english_agent.llm import ChatLLM, LLMError, LLMWriteError, submit_model, tool_schema
from english_agent.models.cefr import CEFR_LEVELS
from english_agent.models.curriculum import all_topics, load_curriculum
from english_agent.models.exam import ExamRecord, ExamReport, ExamReportDraft, PoolQuestion, TopicResult, verdict_for
from english_agent.models.practice import QuizQuestion
from english_agent.models.storage import LearnerRecord
from english_agent.placement import finish_placement, placement_test
from english_agent.storage import Stores
from english_agent.storage.graphs import GraphStorage, learner_thread
from english_agent.telegram.sender import Sender, TelegramError
from english_agent.versions import SCHEMA_VERSIONS, build_provenance

log = logging.getLogger(__name__)

_PROMPT = (Path(__file__).resolve().parent / "prompts" / "exam_report_system.md").read_text(encoding="utf-8")
QUESTIONS_PER_TOPIC = 4
MIN_UNSEEN = 2  # unseen bank questions a topic needs before an exam can give it a verdict
MAX_QUESTIONS = 25
LEVEL_PREFIX = "level:"  # the bot's level button (bot.handlers.LEVEL_PREFIX): the learner confirms the move
VERDICT_RU = {"mastered": "освоено", "shaky": "шатко", "not_mastered": "не освоено"}


async def exam_pool(stores: Stores, learner: LearnerRecord, topic_ids: list[str]) -> list[PoolQuestion]:
    """The topics' bank questions the learner never answered, with their current difficulty."""
    sent = await stores.lessons.sent_steps(learner.id, learner.cefr)
    seen = await stores.evidence.question_keys(learner.id)
    found: dict[str, PoolQuestion] = {}
    for topic_id in topic_ids:
        content_ids = {step.content_id for step in sent if step.topic_id == topic_id and step.content_id is not None}
        for content_id in content_ids:
            content = await stores.contents.get(content_id)
            if content is None or content.topic is None:
                continue
            for step in content.topic.steps:
                for question in step.practice.quiz if step.practice is not None else []:
                    item_key = f"{topic_id}:{question.item_slug}"
                    key = question_key(item_key, question.question)
                    if key in seen or key in found:
                        continue
                    found[key] = PoolQuestion(
                        question_key=key,
                        topic_id=topic_id,
                        item_id=None,
                        item_key=item_key,
                        difficulty=start_difficulty(topic_meta(topic_id), "quiz"),
                        question=QuizQuestion(**question.model_dump(exclude={"item_slug"})),
                    )
    stats = await stores.knowledge.questions(list(found))
    ids = await stores.items.ids_for_keys(sorted({q.item_key for q in found.values()}))
    return [
        q.model_copy(
            update={
                "difficulty": stats[q.question_key].difficulty if q.question_key in stats else q.difficulty,
                "item_id": ids.get(q.item_key),
            }
        )
        for q in found.values()
    ]


async def unseen_counts(stores: Stores, learner: LearnerRecord, topic_ids: list[str]) -> dict[str, int]:
    """How many bank questions of each topic the learner has never answered: what an exam could ask."""
    pool = await exam_pool(stores, learner, topic_ids)
    return {topic: sum(1 for question in pool if question.topic_id == topic) for topic in topic_ids}


async def start_exam(
    stores: Stores,
    sender: Sender,
    learner: LearnerRecord,
    topic_ids: list[str],
    day: date,
    *,
    graphs: GraphStorage | None = None,
) -> ExamRecord | None:
    """Prepare and open the day's exam with its first question; None when it was started already.

    Started already and still without a question in the chat (the send that opened it failed):
    the question goes out now, so a retried day never leaves an exam nobody can answer.
    """
    started = await stores.exams.of_day(learner.id, day)
    if started is not None:
        if started.state == "running":
            await continue_exam(stores, sender, started.id, None, graphs=graphs)
        return None
    pool = await exam_pool(stores, learner, topic_ids)
    if not pool:
        log.warning("exam for learner %s: no unseen questions on %s", learner.id, topic_ids)
        return None
    ability = await stores.knowledge.ability(learner.id)
    exam = await stores.exams.create(
        learner.id, day, topic_ids, ability.overall if ability is not None else start_ability(learner.cefr), pool
    )
    if exam is None:  # another worker started it between the two reads
        return None
    titles = all_topics()
    names = ", ".join(titles[t].title_ru for t in topic_ids if t in titles)
    await sender.send_text(learner.telegram_chat_id, f"Сегодня экзамен по темам: {html.escape(names)}. Поехали!")
    await continue_exam(stores, sender, exam.id, None, graphs=graphs)
    return exam


def _test(exam: ExamRecord) -> tuple[AdaptiveTest, list[Candidate]]:
    pool = [Candidate(q.question_key, q.topic_id, q.difficulty) for q in exam.pool]
    by_key = {c.question_key: c for c in pool}
    if exam.kind == "placement":
        test = placement_test(exam)
    else:
        test = AdaptiveTest(
            ability=exam.ability_start,
            topics=exam.topic_ids,
            max_per_topic=QUESTIONS_PER_TOPIC,
            max_total=min(MAX_QUESTIONS, QUESTIONS_PER_TOPIC * len(exam.topic_ids)),
        )
    for answer in exam.answers:
        test.record(by_key[answer.question_key], answer.correct)
    return test, pool


@dataclass(frozen=True)
class _Sitting:
    """What the exam's next moves work with: the graph's context."""

    stores: Stores
    sender: Sender
    learner: LearnerRecord
    writer: ChatLLM | None


class _ExamState(TypedDict, total=False):
    exam_id: int
    happened: str  # the latest move: "asked", "over" (nothing left to ask) or "finished"


async def _record(state: _ExamState, runtime: Runtime[_Sitting]) -> ExamRecord:
    exam = await runtime.context.stores.exams.get(state["exam_id"])
    assert exam is not None  # `continue_exam` has read it
    return exam


async def _ask(state: _ExamState, runtime: Runtime[_Sitting]) -> dict[str, Any]:
    """Send the next question, chosen from the answers so far."""
    sitting, exam = runtime.context, await _record(state, runtime)
    test, pool = _test(exam)
    nxt = test.next(pool)
    if nxt is None:
        return {"happened": "over"}
    question = next(q for q in exam.pool if q.question_key == nxt.question_key).question
    _, poll_id = await sitting.sender.send_poll(
        sitting.learner.telegram_chat_id,
        question.question,
        question.options,
        correct_option=question.correct_option,
        explanation=question.explanation_ru,
    )
    await sitting.stores.exams.add_poll(exam.id, poll_id, nxt.question_key)
    return {"happened": "asked"}


async def _wait(state: _ExamState) -> dict[str, Any]:
    """The exam stops here; it goes on when the bot has stored the answer and queued `continue_exam`."""
    interrupt({"exam_id": state["exam_id"]})
    return {}


async def _finish(state: _ExamState, runtime: Runtime[_Sitting]) -> dict[str, Any]:
    sitting, exam = runtime.context, await _record(state, runtime)
    if exam.kind == "placement":
        await finish_placement(sitting.stores, sitting.sender, exam, sitting.learner)
    else:
        await finish_exam(sitting.stores, sitting.sender, exam, sitting.learner, sitting.writer)
    return {"happened": "finished"}


def _after_ask(state: _ExamState) -> Literal["wait", "finish"]:
    return "wait" if state["happened"] == "asked" else "finish"


def _exam_graph() -> StateGraph[_ExamState, _Sitting, _ExamState, _ExamState]:
    graph = StateGraph(_ExamState, context_schema=_Sitting)
    graph.add_node("ask", _ask)
    graph.add_node("wait", _wait)
    graph.add_node("finish", _finish)
    graph.add_edge(START, "ask")
    graph.add_conditional_edges("ask", _after_ask, ["wait", "finish"])
    graph.add_edge("wait", "ask")
    graph.add_edge("finish", END)
    return graph


_EXAM = _exam_graph()  # compiled per move: the checkpointer belongs to the process


async def continue_exam(
    stores: Stores,
    sender: Sender,
    exam_id: int,
    writer: ChatLLM | None,
    *,
    graphs: GraphStorage | None = None,  # None: every move starts from the exam's row
) -> str:
    """After an answer: send the next question, or score and report the exam. Returns what happened."""
    exam = await stores.exams.get(exam_id)
    if exam is None or exam.state != "running":
        return "none"
    learner = await stores.learners.get_by_id(exam.learner_id)
    if learner is None:
        return "none"
    if await stores.exams.has_open_poll(exam.id):
        return "waiting"  # one question at a time: the last one is not answered yet
    saver = graphs.saver if graphs is not None else InMemorySaver()
    graph = _EXAM.compile(checkpointer=saver, name="exam")
    thread = learner_thread(f"exam:{exam.id}", learner.id)
    saved = await graph.aget_state(thread)
    step: Any = {"exam_id": exam.id}
    if saved.interrupts:
        step = Command(resume=True)  # the answer itself is in the row
    elif saved.next:
        step = None  # the last move failed (Telegram was down): make it again
    final = await graph.ainvoke(step, thread, context=_Sitting(stores, sender, learner, writer))
    if final["happened"] == "finished":
        await saver.adelete_thread(f"exam:{exam.id}")
    return str(final["happened"])


def score(exam: ExamRecord) -> list[TopicResult]:
    results = []
    for topic_id in exam.topic_ids:
        marks = [a.correct for a in exam.answers if a.topic_id == topic_id]
        results.append(
            TopicResult(
                topic_id=topic_id, answers=len(marks), correct=sum(marks), verdict=verdict_for(sum(marks), len(marks))
            )
        )
    return results


async def finish_exam(
    stores: Stores, sender: Sender, exam: ExamRecord, learner: LearnerRecord, writer: ChatLLM | None
) -> ExamReport:
    now = datetime.now(UTC)
    results = score(exam)
    draft = await _draft(writer, exam, results)
    report = ExamReport(
        summary_ru=draft.summary_ru,
        topics=[
            r.model_copy(update={"recommendation_ru": draft.recommendations.get(r.topic_id, "")[:200]}) for r in results
        ],
        provenance=build_provenance(
            component="examiner", schema_version=SCHEMA_VERSIONS["exam_report"], model=getattr(writer, "model", None)
        ),
    )
    await stores.exams.finish(exam.id, report, now)
    mastered = [r.topic_id for r in results if r.verdict == "mastered"]
    await stores.knowledge.mark_topics(learner.id, mastered, "confirmed", source_ref=f"exam:{exam.id}", at=now)
    try:
        await sender.send_text(
            learner.telegram_chat_id, render_report(report), reply_markup=await _next_level(stores, learner, now)
        )
    except TelegramError as error:
        log.warning("could not deliver the exam report %s: %s", exam.id, error)
    return report


async def _draft(writer: ChatLLM | None, exam: ExamRecord, results: list[TopicResult]) -> ExamReportDraft:
    plain = ExamReportDraft(
        summary_ru=f"Экзамен окончен: освоено тем — {sum(r.verdict == 'mastered' for r in results)} из {len(results)}."
    )
    if writer is None:
        return plain
    titles = all_topics()
    lines = [
        f"- {r.topic_id} ({titles[r.topic_id].title_ru if r.topic_id in titles else r.topic_id}): "
        f"{r.correct}/{r.answers}, verdict {r.verdict}"
        for r in results
    ]
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": _PROMPT},
        {"role": "user", "content": "Results (verdicts are computed by code):\n" + "\n".join(lines)},
    ]
    try:
        return await submit_model(
            writer,
            ExamReportDraft,
            tool=tool_schema(
                ExamReportDraft, name="submit_report", description="Submit the summary and recommendations."
            ),
            messages=messages,
            build=lambda arguments: arguments,
            span_name="examiner.report",
            span_attrs={"exam.id": exam.id},
        )
    except (LLMError, LLMWriteError) as error:
        log.warning("exam report %s written by template: %s", exam.id, error)
        return plain


def render_report(report: ExamReport) -> str:
    titles = all_topics()
    lines = [f"<b>Итоги экзамена</b>\n{html.escape(report.summary_ru)}"]
    for r in report.topics:
        name = titles[r.topic_id].title_ru if r.topic_id in titles else r.topic_id
        tip = f" — {html.escape(r.recommendation_ru)}" if r.recommendation_ru else ""
        lines.append(f"• {html.escape(name)}: {VERDICT_RU[r.verdict]} ({r.correct}/{r.answers}){tip}")
    return "\n".join(lines)


async def _next_level(stores: Stores, learner: LearnerRecord, now: datetime) -> InlineKeyboardMarkup | None:
    """The next level's button when the whole level is known: moving up is the learner's choice."""
    index = CEFR_LEVELS.index(learner.cefr)
    if index + 1 >= len(CEFR_LEVELS):
        return None
    known = await stores.knowledge.known_topics(learner.id, now)
    if not {topic.id for topic in load_curriculum(learner.cefr).topics} <= known:
        return None
    level = CEFR_LEVELS[index + 1]
    button = InlineKeyboardButton(text=f"Перейти на {level}", callback_data=f"{LEVEL_PREFIX}{level}")
    return InlineKeyboardMarkup(inline_keyboard=[[button]])
