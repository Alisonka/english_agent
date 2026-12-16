"""Jobs without a broker: the tick's plan, de-duplication, and each job body over in-memory stores."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from conftest import lesson_payload
from english_agent.config import Settings
from english_agent.jobs import tasks
from english_agent.jobs.broker import BATCH_QUEUE, DELIVERY_QUEUE, INTERACTIVE_QUEUE, broker
from english_agent.jobs.dedup import LocalDeduper, enqueue, lesson_key
from english_agent.jobs.deps import WorkerDeps
from english_agent.jobs.planner import plan_tick
from english_agent.llm import LLMUnavailable
from english_agent.models.lesson import Lesson
from english_agent.models.practice import TranslationGrade
from english_agent.pipeline import Runtime
from english_agent.storage import Stores
from english_agent.storage.graphs import GraphStorage, mentor_namespace
from fakes import FakeLearners, FakeLessons, fake_graphs, fake_practice, fake_stores
from telegram_fake import FakeTelegram, fake_sender

DAY = date(2026, 11, 6)
MSK = ZoneInfo("Europe/Moscow")


def at(hour: int, minute: int = 0) -> datetime:
    return datetime.combine(DAY, time(hour, minute), tzinfo=MSK)


def runtime(stores: Stores, telegram: FakeTelegram | None = None) -> Runtime:
    settings = Settings(_env_file=None, telegram_bot_token="123:TOKEN")
    return Runtime(settings, stores, fake_sender(telegram or FakeTelegram()))


async def never_grade(lesson: Lesson, text: str) -> TranslationGrade:
    raise AssertionError("not expected to grade")


def deps(stores: Stores, telegram: FakeTelegram | None = None, grade: Any = never_grade) -> WorkerDeps:
    return WorkerDeps(runtime(stores, telegram), LocalDeduper(), grade)


# --- the streams -------------------------------------------------------------------------------


def test_every_job_is_on_the_stream_of_its_kind_of_waiting() -> None:
    streams = {name: task.labels.get("queue_name") for name, task in broker.get_all_tasks().items()}

    def on(stream: str) -> set[str]:
        return {name for name, queue in streams.items() if queue == stream}

    # A learner or the clock is waiting: seconds matter, so nothing bulky shares this stream.
    assert on(INTERACTIVE_QUEUE) == {
        "schedule_tick",
        "grade_translation",
        "arbitrate_dispute",
        "answer_tutor_question",
        "continue_exam",
    }
    # Thousands of sends share a minute: they must not delay the above, nor wait for a content run.
    assert on(DELIVERY_QUEUE) == {"deliver_lesson", "deliver_practice", "weekly_digest"}
    assert on(BATCH_QUEUE) == set(streams) - on(INTERACTIVE_QUEUE) - on(DELIVERY_QUEUE)  # none without a stream


# --- the tick's plan ---------------------------------------------------------------------------


async def sent_lesson(learners: FakeLearners, lessons: FakeLessons, chat_id: str, sent_at: datetime) -> int:
    student = learners.started(chat_id, DAY)
    record = await lessons.record_sent(
        student.id, DAY, Lesson.model_validate(lesson_payload()), [1], curriculum_version=1
    )
    lessons.rows[(student.id, DAY)] = record.model_copy(update={"sent_at": sent_at})
    return student.id


async def test_the_plan_has_due_lessons_and_practice_and_stale_gradings() -> None:
    stores, learners, lessons = fake_stores()
    waiting = learners.started("1", DAY).id  # 09:00 lesson, nothing sent yet
    learners.started("2", DAY, lesson_send_time=time(11, 0))  # not yet
    quiz_due = await sent_lesson(learners, lessons, "3", at(8, 0))  # sent an hour ago: the quiz is due
    practice = fake_practice(stores)
    task = await practice.claim_delivery(1, "translation", 3)
    assert task is not None
    stale = await practice.start_translation_answer(task.id, quiz_due, "answer")
    assert stale is not None
    practice.translation_answers[stale.id] = stale.model_copy(update={"created_at": at(8, 0)})

    plan = await plan_tick(runtime(stores), at(9, 30))

    assert plan.lessons == [(waiting, DAY)]
    assert plan.practice == [(quiz_due, DAY)]
    assert (plan.gradings, plan.abandoned_gradings) == ([stale.id], [])


async def test_a_grading_out_of_attempts_is_abandoned_not_retried() -> None:
    stores, learners, lessons = fake_stores()
    student = await sent_lesson(learners, lessons, "3", at(8, 0))
    practice = fake_practice(stores)
    task = await practice.claim_delivery(1, "translation", 3)
    assert task is not None
    answer = await practice.start_translation_answer(task.id, student, "answer")
    assert answer is not None
    practice.translation_answers[answer.id] = answer.model_copy(
        update={"grading_attempts": 3, "grading_started_at": at(8, 0)}
    )

    plan = await plan_tick(runtime(stores), at(9, 30))
    assert (plan.gradings, plan.abandoned_gradings) == ([], [answer.id])


# --- de-duplication -----------------------------------------------------------------------


class RecordingTask:
    def __init__(self, fail: bool = False) -> None:
        self.sent: list[tuple[Any, ...]] = []
        self.fail = fail

    async def kiq(self, *args: Any) -> None:
        if self.fail:
            raise ConnectionError("redis is down")
        self.sent.append(args)


async def test_the_same_work_is_enqueued_once_until_its_job_lets_go() -> None:
    dedup, task = LocalDeduper(), RecordingTask()
    assert await enqueue(dedup, "lesson:1", 60, task, 1)  # type: ignore[arg-type]
    assert not await enqueue(dedup, "lesson:1", 60, task, 1)  # type: ignore[arg-type]
    await dedup.release("lesson:1")
    assert await enqueue(dedup, "lesson:1", 60, task, 1)  # type: ignore[arg-type]
    assert task.sent == [(1,), (1,)]


async def test_a_failed_send_frees_the_key_for_the_next_tick() -> None:
    dedup = LocalDeduper()
    with pytest.raises(ConnectionError):
        await enqueue(dedup, "lesson:1", 60, RecordingTask(fail=True), 1)  # type: ignore[arg-type]
    assert await dedup.claim("lesson:1", 60)


# --- job bodies ---------------------------------------------------------------------------


async def test_deliver_lesson_sends_and_clears_its_key(monkeypatch: pytest.MonkeyPatch, lesson: Lesson) -> None:
    from conftest import topic_content_payload
    from english_agent import pipeline
    from english_agent.models.run import RunReport
    from english_agent.models.topic import TopicContent
    from english_agent.session_runner import TopicSession

    async def generate(topic: Any, *args: Any, **kwargs: Any) -> TopicSession:
        content = TopicContent.model_validate(topic_content_payload(topic.id))
        return TopicSession(content, RunReport(outcome="ready"))

    monkeypatch.setattr(pipeline, "run_topic_session", generate)
    stores, learners, lessons = fake_stores()
    student = learners.started("42", date(2026, 11, 1))
    telegram = FakeTelegram()
    worker = deps(stores, telegram)
    today = datetime.now(UTC).astimezone(MSK).date()
    await worker.dedup.claim(lesson_key(student.id, today), 60)  # what the tick did

    await tasks.deliver_lesson.original_func(student.id, today.isoformat(), deps=worker)

    assert lessons.rows[(student.id, today)].status == "sent"
    assert telegram.delivered
    assert await worker.dedup.claim(lesson_key(student.id, today), 60)  # released


async def test_deliver_lesson_skips_a_learner_who_paused_meanwhile() -> None:
    stores, learners, lessons = fake_stores()
    student = learners.started("42", date(2026, 11, 1), paused_at=datetime(2026, 11, 2, tzinfo=UTC))
    await tasks.deliver_lesson.original_func(student.id, DAY.isoformat(), deps=deps(stores))
    assert lessons.rows == {}


async def grading_setup() -> tuple[Stores, int]:
    stores, learners, lessons = fake_stores()
    student = await sent_lesson(learners, lessons, "42", at(8, 0))
    practice = fake_practice(stores)
    task = await practice.claim_delivery(1, "translation", 3)
    assert task is not None
    await practice.mark_sent(task.id, [5])
    answer = await practice.start_translation_answer(task.id, student, "There is a window in my room.")
    assert answer is not None
    return stores, answer.id


async def test_a_grading_job_keeps_the_answer_pending_while_the_model_is_down() -> None:
    async def down(lesson: Lesson, text: str) -> TranslationGrade:
        raise LLMUnavailable("HTTP 529 OverloadedError")

    stores, answer_id = await grading_setup()
    worker = deps(stores, grade=down)
    for _ in range(2):
        with pytest.raises(LLMUnavailable):  # the job is retried
            await tasks.grade_translation.original_func(answer_id, deps=worker)
    answer = fake_practice(stores).translation_answers[answer_id]
    assert (answer.status, answer.grading_attempts) == ("pending", 2)

    await tasks.grade_translation.original_func(answer_id, deps=worker)  # the last attempt gives up
    assert fake_practice(stores).translation_answers[answer_id].status == "failed"


async def test_the_tick_gives_up_abandoned_gradings_and_closes_past_days(monkeypatch: pytest.MonkeyPatch) -> None:
    stores, answer_id = await grading_setup()
    practice = fake_practice(stores)
    practice.translation_answers[answer_id] = practice.translation_answers[answer_id].model_copy(
        update={"grading_attempts": 3, "created_at": at(0, 0)}
    )
    enqueued: list[tuple[Any, ...]] = []

    async def record(dedup: Any, key: str, ttl: int, task: Any, *args: Any) -> bool:
        enqueued.append((task.task_name, *args))
        return True

    monkeypatch.setattr(tasks, "enqueue", record)
    telegram = FakeTelegram()
    await tasks.schedule_tick.original_func(deps=deps(stores, telegram))

    assert practice.translation_answers[answer_id].status == "failed"
    assert any("Не получилось проверить" in text for text in telegram.texts)
    assert all(name != "grade_translation" for name, *_ in enqueued)


async def test_the_plan_has_the_digest_of_a_sunday_evening() -> None:
    stores, learners, _ = fake_stores()
    learner = learners.started("42", DAY)
    sunday = DAY + timedelta(days=2)
    evening = datetime.combine(sunday, time(20, 5), tzinfo=MSK)

    assert sunday.weekday() == 6 and (await plan_tick(runtime(stores), at(20, 5))).digests == []  # a Friday
    assert (await plan_tick(runtime(stores), evening)).digests == [(learner.id, sunday)]
    assert await stores.learners.claim_digest(learner.id, sunday)
    assert (await plan_tick(runtime(stores), evening)).digests == []  # claimed: the tick does not offer it again


async def test_plan_enqueues_the_mentor_in_the_evening_window_when_it_is_on() -> None:
    stores, learners, _ = fake_stores()
    learner = learners.started("42", DAY)
    settings = Settings(_env_file=None, telegram_bot_token="123:TOKEN", mentor_mode="shadow")
    mentor = Runtime(settings, stores, fake_sender(FakeTelegram()))

    assert (await plan_tick(mentor, at(21, 5))).mentor == [(learner.id, DAY + timedelta(days=1))]
    assert (await plan_tick(mentor, at(21, 15))).mentor == []  # the window is over: the morning's fallback plans
    assert (await plan_tick(runtime(stores), at(21, 5))).mentor == []  # MENTOR_MODE=off


@pytest.mark.parametrize("forgotten", [True, False])
async def test_what_a_job_saves_after_its_learner_used_forget_is_erased(
    monkeypatch: pytest.MonkeyPatch, forgotten: bool
) -> None:
    stores, learners, _ = fake_stores()
    learner = learners.started("42", DAY)
    worker = deps(stores)
    graphs = fake_graphs()
    worker.runtime = replace(worker.runtime, graphs=graphs)

    def slow_tutor(settings: Any, stores: Any, sender: Any, client: Any, graphs: GraphStorage) -> Any:
        async def tutor(learner_id: int, text: str) -> None:
            if forgotten:
                await learners.erase("42")  # confirmed while the model was still writing
            await graphs.store.aput(mentor_namespace(learner_id, "journal"), "0000000001", {"words": text})

        return tutor

    monkeypatch.setattr(tasks, "make_tutor", slow_tutor)
    await tasks.answer_tutor_question.original_func(learner.id, "Почему there are?", deps=worker)

    assert len(await graphs.store.asearch(mentor_namespace(learner.id))) == (0 if forgotten else 1)
