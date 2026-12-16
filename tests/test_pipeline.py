from __future__ import annotations

import json
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from datetime import date, datetime, time, timedelta
from typing import Any, cast
from zoneinfo import ZoneInfo

import pytest
from aiogram.methods import SendMessage, SendPoll
from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy.exc import SQLAlchemyError

from conftest import topic_content_payload
from english_agent import feedback, pipeline
from english_agent.config import Settings
from english_agent.content import content_key
from english_agent.day_plan import REVIEW_DAY_DUE, REVIEW_DAY_QUIZ
from english_agent.examiner import continue_exam
from english_agent.jobs.planner import plan_tick
from english_agent.models.content_order import ContentBrief
from english_agent.models.curriculum import load_curriculum
from english_agent.models.lesson import Lesson
from english_agent.models.plan import DayPlan, FallbackBranch, StepChoice
from english_agent.models.run import RunReport
from english_agent.models.storage import ItemDraft, LearnerRecord
from english_agent.models.topic import TopicContent
from english_agent.session_runner import RunThread, TopicSession
from english_agent.srs import GOOD
from english_agent.storage import Stores, open_stores
from english_agent.storage.graphs import GraphStorage
from english_agent.telegram import Sender, make_bot
from fakes import (
    FakeEvidence,
    FakeExams,
    FakeKnowledge,
    FakeLearners,
    FakeLessons,
    fake_contents,
    fake_items,
    fake_practice,
    fake_stores,
)
from telegram_fake import FakeTelegram, blocked_by, fake_sender


def topic_content(topic_id: str = "there_is_are") -> TopicContent:
    return TopicContent.model_validate(topic_content_payload(topic_id))


def make_settings(**overrides: Any) -> Settings:
    return Settings(_env_file=None, **overrides)


@pytest.fixture(autouse=True)
def stores(monkeypatch: pytest.MonkeyPatch) -> Stores:
    """Every `main()` run records into in-memory repositories instead of PostgreSQL."""
    fakes, _, _ = fake_stores()

    @asynccontextmanager
    async def open_fakes(settings: Settings) -> AsyncIterator[Stores]:
        yield fakes

    monkeypatch.setattr(pipeline, "open_stores", open_fakes)
    return fakes


@pytest.fixture
def telegram_settings() -> Settings:
    return make_settings(telegram_bot_token="123:TOKEN", telegram_chat_id="42")


@pytest.fixture
def telegram() -> FakeTelegram:
    return FakeTelegram()


class Sent:
    """The messages sent so far, as {"chat_id", "text"} dicts."""

    def __init__(self, telegram: FakeTelegram) -> None:
        self._telegram = telegram

    def _all(self) -> list[dict[str, Any]]:
        delivered = [m for m in self._telegram.delivered if isinstance(m, SendMessage)]
        return [{"chat_id": str(m.chat_id), "text": m.text} for m in delivered]

    def __len__(self) -> int:
        return len(self._all())

    def __getitem__(self, index: int) -> dict[str, Any]:
        return self._all()[index]

    def __iter__(self) -> Iterator[dict[str, Any]]:
        return iter(self._all())

    def __eq__(self, other: object) -> bool:
        return self._all() == other


@pytest.fixture
def sent(telegram: FakeTelegram) -> Sent:
    return Sent(telegram)


@pytest.fixture
def fake_telegram(monkeypatch: pytest.MonkeyPatch, telegram: FakeTelegram) -> None:
    """Command-line runs send through the fake Bot API."""

    @asynccontextmanager
    async def open_fake(settings: Settings) -> AsyncIterator[Sender]:
        yield fake_sender(telegram)

    monkeypatch.setattr(pipeline, "open_sender", open_fake)


Tick = Callable[..., Awaitable[int]]


@pytest.fixture
def run_tick(telegram: FakeTelegram) -> Tick:
    """One scheduler tick with the fake Bot API: run_tick(stores, now, settings=tick_settings()).

    Every learner the tick finds due gets what their `deliver_lesson` job runs; returns how many
    runs ended without error.
    """

    async def run(stores: Stores, now: datetime, settings: Settings | None = None) -> int:
        runtime = pipeline.Runtime(settings or tick_settings(), stores, fake_sender(telegram))
        done = 0
        for learner_id, day in (await plan_tick(runtime, now)).lessons:
            learner = await stores.learners.get_by_id(learner_id)
            assert learner is not None
            done += await pipeline.run_lesson_for_learner(runtime, learner, day, now=now) == pipeline.OK
        return done

    return run


def session(content: TopicContent | None, error: str = "boom") -> TopicSession:
    """What `run_topic_session` returns: the content, or no content and why."""
    if content is not None:
        return TopicSession(content, RunReport(outcome="ready"))
    return TopicSession(None, RunReport(outcome="failed", error=error))


def returns(value: Any) -> Any:
    """An async stand-in for `run_topic_session` that always returns `value`."""

    async def stub(*args: Any, **kwargs: Any) -> Any:
        return value

    return stub


def echo_topic() -> Any:
    """An async stand-in for `run_topic_session` that writes content for whatever topic it is asked."""

    async def stub(topic: Any, *args: Any, **kwargs: Any) -> TopicSession:
        return session(topic_content(topic.id))

    return stub


def test_a_bot_needs_a_token() -> None:
    with pytest.raises(ValueError, match="TELEGRAM_BOT_TOKEN"):
        make_bot(make_settings())


def test_main_unknown_topic(
    telegram_settings: Settings, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(pipeline, "get_settings", lambda: telegram_settings)
    assert pipeline.main(["--topic", "no_such_topic"]) == 2
    assert "unknown topic" in caplog.text


def test_main_refuses_to_run_unconfigured_before_calling_llm(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(pipeline, "get_settings", make_settings)

    async def must_not_run(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("run_topic_session must not be called")

    monkeypatch.setattr(pipeline, "run_topic_session", must_not_run)
    assert pipeline.main(["--topic", "there_is_are"]) == 2
    assert "--no-send" in caplog.text


def test_main_no_send_prints_the_topic_without_telegram(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fake_telegram: None,
    sent: Sent,
) -> None:
    monkeypatch.setattr(pipeline, "get_settings", make_settings)
    monkeypatch.setattr(pipeline, "run_topic_session", returns(session(topic_content())))

    assert pipeline.main(["--topic", "there_is_are", "--no-send"]) == 0
    assert json.loads(capsys.readouterr().out)["topic_id"] == "there_is_are"
    assert sent == []


def test_main_sends_lesson_and_reports(
    lesson: Lesson,
    telegram_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    fake_telegram: None,
    sent: Sent,
) -> None:
    monkeypatch.setattr(pipeline, "get_settings", lambda: telegram_settings)
    monkeypatch.setattr(pipeline, "run_topic_session", returns(session(topic_content())))

    assert pipeline.main(["--topic", "there_is_are"]) == 0
    assert len(sent) == 1
    assert "there is" in sent[0]["text"]  # the step's title


def test_main_reports_telegram_failure_and_stops_writing_to_a_blocked_chat(
    lesson: Lesson,
    telegram_settings: Settings,
    stores: Stores,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    telegram: FakeTelegram,
    fake_telegram: None,
) -> None:
    telegram.fail = blocked_by("42")
    monkeypatch.setattr(pipeline, "get_settings", lambda: telegram_settings)
    monkeypatch.setattr(pipeline, "run_topic_session", returns(session(topic_content())))

    assert pipeline.main(["--topic", "there_is_are"]) == 1
    assert "bot was blocked" in caplog.text
    learner = cast(FakeLearners, stores.learners).by_chat.get("42")
    assert learner is not None and learner.deactivated_reason == "blocked"


def test_main_no_store_sends_every_step_and_the_cheat_sheet(
    telegram_settings: Settings, monkeypatch: pytest.MonkeyPatch, fake_telegram: None, sent: Sent
) -> None:
    monkeypatch.setattr(pipeline, "get_settings", lambda: telegram_settings)
    content = topic_content()
    monkeypatch.setattr(pipeline, "run_topic_session", returns(session(content)))

    assert pipeline.main(["--topic", "there_is_are", "--no-store"]) == 0
    assert len(sent) >= len(content.steps) + 1
    assert "Шпаргалка" in sent[len(content.steps)]["text"]


def test_main_when_research_finds_nothing(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setattr(pipeline, "get_settings", make_settings)
    monkeypatch.setattr(pipeline, "run_topic_session", returns(session(None, error="нет на сайте")))

    assert pipeline.main(["--topic", "there_is_are", "--no-send"]) == 1
    assert "нет на сайте" in caplog.text


def test_main_tells_the_learner_when_research_finds_nothing(
    telegram_settings: Settings, monkeypatch: pytest.MonkeyPatch, fake_telegram: None, sent: Sent
) -> None:
    monkeypatch.setattr(pipeline, "get_settings", lambda: telegram_settings)
    monkeypatch.setattr(pipeline, "run_topic_session", returns(session(None, error="нет на сайте")))

    assert pipeline.main(["--topic", "there_is_are"]) == 1
    [notice] = sent
    assert "не получился" in notice["text"] and "завтра" in notice["text"]


def test_main_keeps_error_details_out_of_the_chat(
    telegram_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    fake_telegram: None,
    sent: Sent,
) -> None:
    monkeypatch.setattr(pipeline, "get_settings", lambda: telegram_settings)
    monkeypatch.setattr(pipeline, "run_topic_session", returns(session(None, error="RuntimeError: API <down> & out")))

    assert pipeline.main(["--topic", "there_is_are"]) == 1
    assert "RuntimeError: API <down> & out" in caplog.text
    assert "API" not in sent[0]["text"]


def test_main_failure_notice_that_cannot_be_delivered_is_logged(
    telegram_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    telegram: FakeTelegram,
    fake_telegram: None,
) -> None:
    telegram.fail = blocked_by("42")
    monkeypatch.setattr(pipeline, "get_settings", lambda: telegram_settings)
    monkeypatch.setattr(pipeline, "run_topic_session", returns(session(None)))

    assert pipeline.main(["--topic", "there_is_are"]) == 1
    assert "topic there_is_are failed" in caplog.text
    assert "bot was blocked" in caplog.text


# --- topic selection ---------------------------------------------------------

START = date(2026, 11, 1)


@pytest.fixture
def generated(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Stub the generator (previews and the database-backed path alike), collecting the topic ids asked for."""
    topics: list[str] = []

    async def fake_topic(topic: Any, settings: Any, **kwargs: Any) -> TopicSession:
        topics.append(topic.id)
        return session(topic_content(topic.id))

    monkeypatch.setattr(pipeline, "run_topic_session", fake_topic)
    return topics


def test_main_sends_the_learners_next_topic(
    telegram_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    generated: list[str],
    fake_telegram: None,
    sent: Sent,
) -> None:
    monkeypatch.setattr(pipeline, "get_settings", lambda: telegram_settings)
    ordered = load_curriculum().topic_ids()

    assert pipeline.main(["--date", "2026-11-01"]) == 0
    assert pipeline.main(["--date", "2026-11-03"]) == 0  # a day without a lesson in between loses no step
    assert generated == [ordered[0]]  # the topic is written once; its steps are sent across days
    assert len(sent) == 2  # step 1 on the first day, step 2 on the third


def test_main_preview_needs_its_topic_named(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, generated: list[str]
) -> None:
    monkeypatch.setattr(pipeline, "get_settings", make_settings)
    assert pipeline.main(["--no-send"]) == 2  # whose next lesson? That is in the database
    assert "--topic" in caplog.text and generated == []


def test_main_rejects_malformed_date(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pipeline, "get_settings", make_settings)
    with pytest.raises(SystemExit) as info:
        pipeline.main(["--date", "01.11.2026"])
    assert info.value.code == 2


MSK = ZoneInfo("Europe/Moscow")


def msk(hour: int, minute: int = 0, day: date = START) -> datetime:
    return datetime.combine(day, time(hour, minute), tzinfo=MSK)


# --- the lesson tick ------------------------------------------------------------


def tick_settings() -> Settings:
    return make_settings(telegram_bot_token="123:TOKEN")


def started(learners: FakeLearners, chat_id: str = "42", **changes: Any) -> LearnerRecord:
    return learners.started(chat_id, START, **changes)


async def test_tick_sends_and_records_once_per_day(
    run_tick: Tick, lesson: Lesson, generated: list[str], fake_telegram: None, sent: Sent
) -> None:
    stores, learners, lessons = fake_stores()
    learner = started(learners)

    assert await run_tick(stores, msk(9, 0)) == 1
    assert await run_tick(stores, msk(9, 1)) == 0  # e.g. the app restarted after the send

    assert len(generated) == 1
    assert len(sent) == 1
    record = lessons.rows[(learner.id, START)]
    assert (record.status, record.telegram_message_ids) == ("sent", [1])
    item = await fake_items(stores).get_by_key(f"{generated[0]}:singular")  # the first step's item
    assert item is not None and item.source_lesson_id == record.id


async def test_the_morning_commits_a_fallback_plan_and_executes_it(
    run_tick: Tick, generated: list[str], fake_telegram: None, sent: Sent
) -> None:
    stores, learners, _ = fake_stores()
    learner = started(learners)

    await run_tick(stores, msk(9, 0))

    record = await stores.plans.get(learner.id, START)
    assert record is not None and record.state == "fallback" and record.plan is not None
    assert record.plan.step is not None and record.plan.step.topic_id == generated[0]
    assert record.plan.day_type == "new_topic" and len(sent) == 1


async def test_a_committed_plan_is_what_the_morning_sends(
    run_tick: Tick, generated: list[str], fake_telegram: None, sent: Sent
) -> None:
    stores, learners, _ = fake_stores()
    learner = started(learners)
    chosen = StepChoice(topic_id="there_is_are", step_index=1)
    agent_plan = DayPlan(
        learner_id=learner.id, plan_date=START, day_type="new_topic", step=chosen, source="agent", created_at=msk(8)
    )
    await stores.plans.commit(agent_plan, now=msk(8))

    await run_tick(stores, msk(9, 0))

    assert generated == ["there_is_are"] and len(sent) == 1
    record = await stores.plans.get(learner.id, START)
    assert record is not None and record.state == "committed"  # the morning did not replace it


async def test_the_mentors_reason_opens_the_step_and_the_policys_ordinary_day_has_none(
    run_tick: Tick, generated: list[str], fake_telegram: None, sent: Sent
) -> None:
    stores, learners, _ = fake_stores()
    planned, ordinary = started(learners, "42"), started(learners, "43")
    agent_plan = DayPlan(
        learner_id=planned.id,
        plan_date=START,
        day_type="new_topic",
        step=StepChoice(topic_id="there_is_are", step_index=1),
        explanation_ru="Вчера всё получилось, поэтому сегодня новая тема.",
        source="agent",
        created_at=msk(8),
    )
    await stores.plans.commit(agent_plan, now=msk(8))

    await run_tick(stores, msk(9, 0))

    texts = {message["chat_id"]: message["text"] for message in sent}
    assert texts["42"].startswith("🧭 <i>Вчера всё получилось, поэтому сегодня новая тема.</i>\n\n📘")
    assert texts["43"].startswith("📘")  # "the next step of the course" is what the header already says
    assert ordinary.id != planned.id


def test_the_policy_explains_a_reteach_day() -> None:
    again = DayPlan(
        learner_id=1,
        plan_date=START,
        day_type="reteach",
        step=StepChoice(topic_id="there_is_are", step_index=1, variant="alt"),
        explanation_ru="Ещё раз про «there is», другими словами.",
        source="fallback",
        created_at=msk(8),
    )
    assert pipeline._says_why(again)
    assert not pipeline._says_why(again.model_copy(update={"day_type": "continue_topic"}))


async def test_a_plan_without_a_step_sends_no_lesson(
    run_tick: Tick, generated: list[str], fake_telegram: None, sent: Sent
) -> None:
    stores, learners, _ = fake_stores()
    learner = started(learners)
    review = DayPlan(learner_id=learner.id, plan_date=START, day_type="review_day", source="agent", created_at=msk(8))
    await stores.plans.commit(review, now=msk(8))

    await run_tick(stores, msk(9, 0))

    assert generated == [] and sent == []
    state = (await stores.lessons.states([(learner.id, START)]))[(learner.id, START)]
    assert state.status == "skipped"  # the day is closed: the scheduler does not offer it every minute
    assert await stores.lessons.sent_steps(learner.id, "A2") == []  # and it is no part of the course


async def test_tick_serves_every_learner_on_their_own_schedule(
    run_tick: Tick, generated: list[str], fake_telegram: None, sent: Sent
) -> None:
    stores, learners, _ = fake_stores()
    started(learners, "42")
    started(learners, "43", lesson_send_time=time(10, 0))

    await run_tick(stores, msk(9, 0))
    await run_tick(stores, msk(10, 0))
    assert [message["chat_id"] for message in sent] == ["42", "43"]


async def test_tick_item_failure_does_not_fail_a_sent_lesson(
    run_tick: Tick, generated: list[str], fake_telegram: None, caplog: pytest.LogCaptureFixture
) -> None:
    stores, learners, lessons = fake_stores()
    learner = started(learners)
    fake_items(stores).failure = SQLAlchemyError("connection refused")

    await run_tick(stores, msk(9, 0))
    assert lessons.rows[(learner.id, START)].status == "sent"
    assert "could not record the item" in caplog.text


async def test_failed_day_keeps_its_topic_for_the_next_day(
    run_tick: Tick, lesson: Lesson, monkeypatch: pytest.MonkeyPatch, fake_telegram: None, sent: Sent
) -> None:
    stores, learners, lessons = fake_stores()
    learner = started(learners)
    asked: list[str] = []
    outcomes: Iterator[TopicContent | None] = iter([None, topic_content()])

    async def fake_generate(topic: Any, settings: Any, **kwargs: Any) -> TopicSession:
        asked.append(topic.id)
        return session(next(outcomes))

    monkeypatch.setattr(pipeline, "run_topic_session", fake_generate)

    await run_tick(stores, msk(9, 0))
    assert lessons.rows[(learner.id, START)].status == "skipped"  # the topic comes again tomorrow
    assert lessons.rows[(learner.id, START)].error == "boom"
    await run_tick(stores, msk(9, 1))  # not retried every minute

    tomorrow = START + timedelta(days=1)
    await run_tick(stores, msk(9, 0, tomorrow))
    assert lessons.rows[(learner.id, tomorrow)].status == "sent"
    assert asked[0] == asked[1]  # the same topic
    assert len(sent) == 2  # the failure notice, then the lesson


async def _quiz_went_out(stores: Stores, lesson_id: int, question: Any, poll_id: str) -> None:
    """The day's quiz as the practice job leaves it: claimed, one poll, sent."""
    practice = fake_practice(stores)
    quiz = await practice.claim_delivery(lesson_id, "quiz", 1)
    assert quiz is not None
    await practice.add_poll(
        quiz.id, position=0, telegram_poll_id=poll_id, telegram_message_id=1, item_id=None, question=question
    )
    await practice.mark_sent(quiz.id, [1])


async def test_a_learner_who_stopped_answering_is_paused_with_a_way_back(
    run_tick: Tick, lesson: Lesson, generated: list[str], telegram: FakeTelegram, sent: Sent
) -> None:
    stores, learners, lessons = fake_stores()
    learner = started(learners)
    settings = make_settings(telegram_bot_token="123:TOKEN", inactivity_pause_days=2)
    days = [START + timedelta(days=offset) for offset in range(4)]
    for day in days[:2]:  # two days: the step and its quiz go out, nothing comes back
        await run_tick(stores, msk(9, 0, day), settings)
        await _quiz_went_out(stores, lessons.rows[(learner.id, day)].id, lesson.quiz[0], f"p{day.day}")

    await run_tick(stores, msk(9, 0, days[2]), settings)

    paused = await stores.learners.get_by_id(learner.id)
    assert paused is not None and paused.paused_at is not None and not paused.receives_lessons
    assert sent[-1]["text"] == pipeline.INACTIVE_PAUSED and len(sent) == 3  # two steps, then the note
    assert lessons.rows[(learner.id, days[2])].status == "skipped"  # the day is closed, not retried every minute
    missed = [r for r in cast(FakeEvidence, stores.evidence).records if r.kind == "missed_day"]
    assert [r.payload["streak"] for r in missed] == [1, 2]

    # The same morning's job delivered again, its worker having died before the pause was stored:
    # the learner is paused now, and not told twice.
    await stores.learners.set_paused("42", False)
    runtime = pipeline.Runtime(settings, stores, fake_sender(telegram))
    assert await pipeline.run_lesson_for_learner(runtime, learner, days[2], now=msk(9, 1, days[2])) == pipeline.OK
    again = await stores.learners.get_by_id(learner.id)
    assert again is not None and again.paused_at is not None and len(sent) == 3

    await stores.learners.set_paused("42", False)  # /resume
    await run_tick(stores, msk(9, 0, days[3]), settings)
    assert lessons.rows[(learner.id, days[3])].status == "sent"  # the count starts anew: no second pause


async def test_one_answer_keeps_the_lessons_coming(
    run_tick: Tick, lesson: Lesson, generated: list[str], fake_telegram: None, sent: Sent
) -> None:
    stores, learners, lessons = fake_stores()
    learner = started(learners)
    settings = make_settings(telegram_bot_token="123:TOKEN", inactivity_pause_days=2)
    days = [START + timedelta(days=offset) for offset in range(3)]
    for day in days[:2]:
        await run_tick(stores, msk(9, 0, day), settings)
        await _quiz_went_out(stores, lessons.rows[(learner.id, day)].id, lesson.quiz[0], f"p{day.day}")
    await fake_practice(stores).record_poll_answer(f"p{days[1].day}", "42", [0])  # a vote, right or wrong

    await run_tick(stores, msk(9, 0, days[2]), settings)

    assert lessons.rows[(learner.id, days[2])].status == "sent"
    missed = [r for r in cast(FakeEvidence, stores.evidence).records if r.kind == "missed_day"]
    assert [r.payload["day"] for r in missed] == [days[0].isoformat()]  # the first day only: the run was broken


async def test_inactivity_pause_can_be_turned_off(
    run_tick: Tick, lesson: Lesson, generated: list[str], fake_telegram: None, sent: Sent
) -> None:
    stores, learners, lessons = fake_stores()
    learner = started(learners)
    settings = make_settings(telegram_bot_token="123:TOKEN", inactivity_pause_days=0)
    days = [START + timedelta(days=offset) for offset in range(3)]
    for day in days[:2]:
        await run_tick(stores, msk(9, 0, day), settings)
        await _quiz_went_out(stores, lessons.rows[(learner.id, day)].id, lesson.quiz[0], f"p{day.day}")

    await run_tick(stores, msk(9, 0, days[2]), settings)

    assert lessons.rows[(learner.id, days[2])].status == "sent"  # never paused, but the missed days are on record
    assert len([r for r in cast(FakeEvidence, stores.evidence).records if r.kind == "missed_day"]) == 2


async def test_finished_course_is_announced_once(run_tick: Tick, fake_telegram: None, sent: Sent) -> None:
    stores, learners, lessons = fake_stores()
    learner = started(learners)
    await mark_all_sent(lessons, learner, load_curriculum().topic_ids())

    await run_tick(stores, msk(9, 0))
    await run_tick(stores, msk(9, 0, START + timedelta(days=1)))

    assert [message["text"] for message in sent] == [pipeline.COURSE_FINISHED]
    finished = learners.by_chat.get("42")
    assert finished is not None and finished.deactivated_reason == "course_finished"


async def mark_all_sent(lessons: FakeLessons, learner: LearnerRecord, topic_ids: list[str]) -> None:
    for offset, topic_id in enumerate(topic_ids, start=1):
        record = await lessons.record_failed(
            learner.id, START - timedelta(days=offset), topic_id=topic_id, cefr="A2", reason="", curriculum_version=1
        )
        lessons.rows[(learner.id, record.lesson_date)] = record.model_copy(update={"status": "sent"})


async def test_tick_teaches_the_learners_saved_level(
    run_tick: Tick, lesson: Lesson, monkeypatch: pytest.MonkeyPatch, fake_telegram: None
) -> None:
    levels: list[str] = []

    async def fake_generate(topic: Any, settings: Any, *, cefr: str, **kwargs: Any) -> TopicSession:
        levels.append(cefr)
        return session(topic_content(topic.id))

    monkeypatch.setattr(pipeline, "run_topic_session", fake_generate)
    stores, learners, _ = fake_stores()
    started(learners, cefr="B1")

    await run_tick(stores, msk(9, 0))
    assert levels == ["B1"]


def test_main_no_send_does_not_open_the_database(monkeypatch: pytest.MonkeyPatch) -> None:
    def must_not_open(settings: Settings) -> None:
        raise AssertionError("--no-send must not touch the database")

    monkeypatch.setattr(pipeline, "open_stores", must_not_open)
    monkeypatch.setattr(pipeline, "get_settings", make_settings)
    monkeypatch.setattr(pipeline, "run_topic_session", returns(session(topic_content())))
    assert pipeline.main(["--topic", "there_is_are", "--no-send"]) == 0


def test_main_send_requires_database_url(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    settings = make_settings(telegram_bot_token="123:TOKEN", telegram_chat_id="42", database_url="")
    monkeypatch.setattr(pipeline, "open_stores", open_stores)
    monkeypatch.setattr(pipeline, "get_settings", lambda: settings)
    assert pipeline.main(["--topic", "there_is_are"]) == 2
    assert "DATABASE_URL" in caplog.text


# --- shared lesson content -------------------------------------------------------


async def test_learners_on_the_same_topic_share_one_written_lesson(
    run_tick: Tick, generated: list[str], fake_telegram: None, sent: Sent
) -> None:
    stores, learners, lessons = fake_stores()
    first, second = started(learners, "42"), started(learners, "43", lesson_send_time=time(11, 0))

    await run_tick(stores, msk(9, 0))
    await run_tick(stores, msk(11, 0))

    assert len(generated) == 1  # research and writing ran once
    assert [message["chat_id"] for message in sent] == ["42", "43"]
    content_ids = {lessons.rows[(learner.id, START)].content_id for learner in (first, second)}
    assert len(content_ids) == 1 and None not in content_ids


async def test_content_being_written_elsewhere_is_retried_on_the_next_tick(
    run_tick: Tick, lesson: Lesson, generated: list[str], fake_telegram: None, sent: Sent
) -> None:
    stores, learners, lessons = fake_stores()
    learner = started(learners)
    topic = load_curriculum().topic_ids()[0]
    settings = tick_settings()
    version = load_curriculum().version
    outcome, record = await fake_contents(stores).claim(
        topic,
        "A2",
        version,
        content_key(settings),
        owner="other",
        now=msk(8, 59),
        stale_after=timedelta(minutes=20),
        max_attempts=5,
    )
    assert outcome == "claimed"

    assert await run_tick(stores, msk(9, 0), settings) == 0
    released = lessons.rows[(learner.id, START)]
    assert (released.status, released.claimed_at, sent) == ("pending", None, [])  # let go: retried next tick

    await fake_contents(stores).finish(record.id, topic_content(topic))
    assert await run_tick(stores, msk(9, 1), settings) == 1
    assert generated == [] and len(sent) == 1


async def _day_three_without_its_topic(run_tick: Tick, monkeypatch: pytest.MonkeyPatch) -> tuple[Stores, date]:
    """A learner with one finished topic and a card on it, on the morning the next topic fails to write."""
    stores, learners, _ = fake_stores()
    learner = started(learners)
    written: list[str] = []

    async def fake_generate(topic: Any, settings: Any, **kwargs: Any) -> TopicSession:
        written.append(topic.id)
        return session(topic_content(topic.id) if len(written) == 1 else None)  # the second topic fails

    monkeypatch.setattr(pipeline, "run_topic_session", fake_generate)
    await run_tick(stores, msk(9, 0))  # the first topic, step 1
    item = await fake_items(stores).get_by_key(f"{written[0]}:singular")
    assert item is not None
    await stores.cards.review(learner.id, item.id, GOOD, msk(10), source="quiz", source_ref="quiz_answer:1")
    await run_tick(stores, msk(9, 0, START + timedelta(days=1)))  # step 2: the topic is finished
    return stores, START + timedelta(days=2)


async def test_an_unwritten_topic_becomes_a_review_of_what_the_learner_knows(
    run_tick: Tick, monkeypatch: pytest.MonkeyPatch, telegram: FakeTelegram, sent: Sent
) -> None:
    stores, third = await _day_three_without_its_topic(run_tick, monkeypatch)

    await run_tick(stores, msk(9, 0, third))

    [state] = (await stores.lessons.states([(1, third)])).values()
    assert state.status == "skipped"  # the topic comes again tomorrow
    texts = [message["text"] for message in sent]
    assert texts[-2] == pipeline.REVIEW_INSTEAD and "Проверь себя" in texts[-1]  # the reason, then the quiz
    assert not any("не получился" in text for text in texts)
    assert telegram.of(SendPoll)  # questions on the step the learner has a card for


async def test_a_review_cut_short_by_telegram_is_not_followed_by_a_failure_notice(
    run_tick: Tick, monkeypatch: pytest.MonkeyPatch, telegram: FakeTelegram, sent: Sent
) -> None:
    stores, third = await _day_three_without_its_topic(run_tick, monkeypatch)
    telegram.fail = lambda method: (
        (500, {"error_code": 500, "description": "oops"}) if isinstance(method, SendPoll) else None
    )

    await run_tick(stores, msk(9, 0, third))

    texts = [message["text"] for message in sent]
    assert pipeline.REVIEW_INSTEAD in texts  # the review had begun when Telegram failed
    assert not any("не получился" in text for text in texts)  # so "the lesson failed" would only confuse


async def test_a_topic_whose_every_attempt_failed_is_skipped(
    run_tick: Tick, generated: list[str], fake_telegram: None, sent: Sent
) -> None:
    stores, learners, lessons = fake_stores()
    learner = started(learners)
    ordered = load_curriculum().topic_ids()
    settings = make_settings(telegram_bot_token="123:TOKEN", job_max_attempts=1)
    version = load_curriculum().version
    _, record = await fake_contents(stores).claim(
        ordered[0],
        "A2",
        version,
        content_key(settings),
        owner="other",
        now=msk(7),
        stale_after=timedelta(minutes=20),
        max_attempts=1,
    )
    await fake_contents(stores).fail(record.id, "нет на сайте")

    await run_tick(stores, msk(9, 0), settings)
    assert generated == [ordered[1]]
    assert lessons.rows[(learner.id, START)].topic_id == ordered[1]


async def test_a_day_without_the_model_does_not_cost_a_topic_its_attempts(
    run_tick: Tick, monkeypatch: pytest.MonkeyPatch, fake_telegram: None, sent: Sent
) -> None:
    stores, learners, lessons = fake_stores()
    learner = started(learners)
    settings = make_settings(telegram_bot_token="123:TOKEN", job_max_attempts=1)
    first = load_curriculum().topic_ids()[0]
    absent = TopicSession(None, RunReport(outcome="failed", error="LLMBudgetExceeded: $10 spent"), never_started=True)
    monkeypatch.setattr(pipeline, "run_topic_session", returns(absent))

    await run_tick(stores, msk(9, 0), settings)  # the budget is spent: no topic today

    assert lessons.rows[(learner.id, START)].status == "skipped" and "не получился" in sent[-1]["text"]
    [content] = fake_contents(stores).rows.values()
    assert (content.status, content.attempts) == ("failed", 0)

    monkeypatch.setattr(pipeline, "run_topic_session", echo_topic())
    await run_tick(stores, msk(9, 0, START + timedelta(days=1)), settings)  # the model is back

    tomorrow = lessons.rows[(learner.id, START + timedelta(days=1))]
    assert (tomorrow.status, tomorrow.topic_id) == ("sent", first)  # the same topic, not the one after it


async def test_the_next_attempt_gets_the_last_ones_progress_until_the_content_is_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stores, _, _ = fake_stores()
    runtime = pipeline.Runtime(
        tick_settings(), stores, fake_sender(FakeTelegram()), graphs=GraphStorage(InMemorySaver())
    )
    topic = load_curriculum().topics[0]
    outcomes = iter([session(None, error="LLMUnavailable: HTTP 529"), session(topic_content(topic.id))])
    threads: list[RunThread] = []
    forgotten: list[str] = []

    async def fake_generate(topic: Any, settings: Any, *, thread: RunThread, **kwargs: Any) -> TopicSession:
        threads.append(thread)
        return next(outcomes)

    async def forget(self: RunThread) -> None:
        forgotten.append(self.id)

    monkeypatch.setattr(pipeline, "run_topic_session", fake_generate)
    monkeypatch.setattr(RunThread, "forget", forget)

    failed = await pipeline.ensure_content(runtime, topic, "A2", 1, now=msk(9, 0))
    assert failed is not None and failed.status == "failed"
    assert forgotten == []  # kept: the next attempt goes on from it

    ready = await pipeline.ensure_content(runtime, topic, "A2", 1, now=msk(10, 0))
    assert ready is not None and ready.status == "ready"
    first, second = threads
    assert first.id == second.id and first.earlier is None and second.earlier == failed.run
    assert forgotten == [second.id]


# --- interrupted deliveries ----------------------------------------------------------


async def test_a_send_cut_short_by_telegram_is_retried_after_a_backoff_without_repeats(
    monkeypatch: pytest.MonkeyPatch, telegram: FakeTelegram, run_tick: Tick, sent: Sent
) -> None:
    stores, learners, lessons = fake_stores()
    learner = started(learners)
    monkeypatch.setattr(pipeline, "run_topic_session", echo_topic())
    outage = {"calls": 0}

    def first_message_fails(method: Any) -> tuple[int, dict[str, Any]] | None:
        if isinstance(method, SendMessage):
            outage["calls"] += 1
            if outage["calls"] == 1:
                return 502, {"error_code": 502, "description": "Bad Gateway"}
        return None

    telegram.fail = first_message_fails
    await run_tick(stores, msk(9, 0))
    row = lessons.rows[(learner.id, START)]
    assert (row.status, len(row.telegram_message_ids)) == ("failed", 0)  # the step never arrived

    await run_tick(stores, msk(9, 1))  # inside the backoff: nothing happens
    assert lessons.rows[(learner.id, START)].status == "failed"

    await run_tick(stores, msk(9, 10))
    row = lessons.rows[(learner.id, START)]
    assert row.status == "sent"
    assert len(sent) == 1 and len(row.telegram_message_ids) == 1  # the step, exactly once


async def test_a_worker_that_died_mid_send_is_taken_over_and_resumed(
    monkeypatch: pytest.MonkeyPatch, run_tick: Tick, sent: Sent
) -> None:
    stores, learners, lessons = fake_stores()
    learner = started(learners)
    monkeypatch.setattr(pipeline, "run_topic_session", echo_topic())
    content = topic_content()
    version = load_curriculum().version
    _, row = await lessons.claim(
        learner.id,
        START,
        topic_id=content.topic_id,
        cefr="A2",
        curriculum_version=version,
        now=msk(9, 0),
        stale_after=timedelta(minutes=10),
        max_attempts=5,
    )
    await lessons.start_sending(row.id, 1, content.step(1))
    await lessons.add_message_id(row.id, 77)  # the step's message went out, then the worker died

    await run_tick(stores, msk(9, 5))  # the claim is still fresh: nobody takes over
    assert sent == []
    await run_tick(stores, msk(9, 11))
    done = lessons.rows[(learner.id, START)]
    assert done.status == "sent" and done.telegram_message_ids == [77]
    assert sent == []  # the message had already arrived; it is not sent again


# --- ordered content ---------------------------------------------------------------


REMEDIAL = ContentBrief(
    kind="remedial", topic_ids=["there_is_are"], error_type="form", focus_ru="Is или are после there."
)


async def test_ordered_lessons_are_written_once_and_the_morning_sends_them(
    run_tick: Tick, generated: list[str], fake_telegram: None, sent: Sent
) -> None:
    stores, learners, _ = fake_stores()
    learner = started(learners)
    order = await stores.orders.order(REMEDIAL, "A2")
    assert (await stores.orders.order(REMEDIAL, "A2")).id == order.id  # shared: one order per brief
    runtime = pipeline.Runtime(tick_settings(), stores, fake_sender(FakeTelegram()))

    assert await pipeline.write_ordered_content(runtime, msk(3)) == 1
    assert await pipeline.write_ordered_content(runtime, msk(4)) == 0  # nothing left to write
    assert generated == [REMEDIAL.topic_id]
    ready = await stores.orders.by_topic(REMEDIAL.topic_id, "A2")
    assert ready is not None and ready.status == "ready" and ready.content_id is not None

    day = DayPlan(
        learner_id=learner.id,
        plan_date=START,
        day_type="remedial",
        step=StepChoice(topic_id=REMEDIAL.topic_id, step_index=1),
        fallback=FallbackBranch(day_type="review_day"),
        source="agent",
        created_at=msk(8),
    )
    await stores.plans.commit(day, now=msk(8))
    await run_tick(stores, msk(9, 0))
    assert len(sent) == 1 and generated == [REMEDIAL.topic_id]  # sent from the written content


async def test_ordered_content_not_ready_by_morning_runs_the_fallback_branch(
    run_tick: Tick, generated: list[str], fake_telegram: None, sent: Sent
) -> None:
    stores, learners, _ = fake_stores()
    learner = started(learners)
    await stores.orders.order(REMEDIAL, "A2")
    day = DayPlan(
        learner_id=learner.id,
        plan_date=START,
        day_type="remedial",
        step=StepChoice(topic_id=REMEDIAL.topic_id, step_index=1),
        fallback=FallbackBranch(day_type="review_day"),
        source="agent",
        created_at=msk(8),
    )
    await stores.plans.commit(day, now=msk(8))

    await run_tick(stores, msk(9, 0))

    assert generated == [] and sent == []  # a review day: no lesson, no content written in the morning


# --- the rule days: back from a pause, piled-up reviews, the checkpoint exam ----------------


async def _has_a_card(stores: Stores, learner: LearnerRecord, item_key: str, at: datetime) -> None:
    """One right answer on the item: the learner has a card on it, due a day later."""
    item = await fake_items(stores).get_by_key(item_key)
    assert item is not None
    await stores.cards.review(learner.id, item.id, GOOD, at, source="quiz", source_ref=f"quiz_answer:{item_key}")


async def _day_type(stores: Stores, learner: LearnerRecord, day: date) -> str:
    record = await stores.plans.get(learner.id, day)
    assert record is not None and record.plan is not None and record.plan.source == "fallback"
    return record.plan.day_type


async def test_a_learner_back_from_a_pause_warms_up_before_the_course_goes_on(
    run_tick: Tick, generated: list[str], fake_telegram: None, telegram: FakeTelegram, sent: Sent
) -> None:
    stores, learners, lessons = fake_stores()
    learner = started(learners)
    await run_tick(stores, msk(9, 0))  # step 1 of the first topic
    await _has_a_card(stores, learner, f"{generated[0]}:singular", msk(10))
    back = START + timedelta(days=10)

    await run_tick(stores, msk(9, 0, back))

    assert await _day_type(stores, learner, back) == "light_day"
    texts = [message["text"] for message in sent]
    assert texts[-2].startswith("С возвращением") and "Проверь себя" in texts[-1]  # the reason, then the quiz
    assert telegram.of(SendPoll)
    assert lessons.rows[(learner.id, back)].topic_id == "light_day"
    assert len(await stores.lessons.sent_steps(learner.id, "A2")) == 1  # nothing new that day
    # Content is still written ahead for the step that follows the light day.
    runtime = pipeline.Runtime(tick_settings(), stores, fake_sender(telegram))
    ahead = await pipeline.next_course_step(runtime, learner, back, msk(9, 0, back))
    assert ahead is not None and ahead.step is not None and ahead.step.step_index == 2

    await run_tick(stores, msk(9, 0, back + timedelta(days=1)))

    # The light day ended the pause: the course goes on.
    assert await _day_type(stores, learner, back + timedelta(days=1)) == "continue_topic"
    steps = await stores.lessons.sent_steps(learner.id, "A2")
    assert [(step.topic_id, step.step_index) for step in steps] == [(generated[0], 1), (generated[0], 2)]


async def test_piled_up_reviews_take_a_day_and_then_the_course_moves(
    run_tick: Tick, generated: list[str], fake_telegram: None, telegram: FakeTelegram
) -> None:
    stores, learners, _ = fake_stores()
    learner = started(learners)
    await run_tick(stores, msk(9, 0))
    await _has_a_card(stores, learner, f"{generated[0]}:singular", msk(10))
    for number in range(REVIEW_DAY_DUE - 1):  # older items the learner owes a review on
        draft = ItemDraft(
            key=f"old_topic:item{number}",
            topic_id="old_topic",
            cefr="A2",
            form="form",
            function_ru="функция",
            explanation_ru="объяснение",
            sources=[{"title": "Source", "url": "https://englex.ru/old", "accessed_at": "2026-11-01"}],
        )
        item, _ = await stores.items.get_or_create(draft)
        await stores.cards.review(learner.id, item.id, GOOD, msk(10), source="quiz", source_ref=f"old:{number}")
    second, third = START + timedelta(days=1), START + timedelta(days=2)

    await run_tick(stores, msk(12, 0, second))

    record = await stores.plans.get(learner.id, second)
    assert record is not None and record.plan is not None
    assert (record.plan.day_type, record.plan.practice.quiz_size) == ("review_day", REVIEW_DAY_QUIZ)
    assert telegram.of(SendPoll) and len(await stores.lessons.sent_steps(learner.id, "A2")) == 1

    await run_tick(stores, msk(12, 0, third))

    assert await _day_type(stores, learner, third) == "continue_topic"  # the debt is still there: never two in a row
    assert len(await stores.lessons.sent_steps(learner.id, "A2")) == 2


async def test_a_checkpoint_exam_comes_before_a_new_topic_once_a_block_has_settled(
    run_tick: Tick, generated: list[str], fake_telegram: None, telegram: FakeTelegram
) -> None:
    stores, learners, lessons = fake_stores()
    learner = started(learners)
    for offset in range(6):  # three topics of two steps each
        await run_tick(stores, msk(9, 0, START + timedelta(days=offset)))
    first, second, third = generated
    exams = stores.exams
    assert isinstance(exams, FakeExams) and exams.exams == {}  # no block was old enough on the way
    checkpoint = START + timedelta(days=6)

    await run_tick(stores, msk(9, 0, checkpoint))

    assert await _day_type(stores, learner, checkpoint) == "exam"
    [exam] = exams.exams.values()
    assert exam.topic_ids == [first, second]  # the third was finished yesterday: too fresh to examine
    assert lessons.rows[(learner.id, checkpoint)].topic_id == "exam" and len(telegram.of(SendPoll)) == 1
    assert generated == [first, second, third]  # the new topic waits a day

    await run_tick(stores, msk(9, 0, checkpoint + timedelta(days=1)))

    assert await _day_type(stores, learner, checkpoint + timedelta(days=1)) == "new_topic"
    assert len(generated) == 4 and len(exams.exams) == 1  # one exam a week at most


async def test_a_step_asks_whether_it_was_clear_and_an_unclear_one_is_explained_again(
    run_tick: Tick, generated: list[str], fake_telegram: None, telegram: FakeTelegram
) -> None:
    stores, learners, _ = fake_stores()
    learner = started(learners)
    await run_tick(stores, msk(9, 0))
    [step] = telegram.of(SendMessage)
    assert [button.callback_data for button in step.reply_markup.inline_keyboard[0]] == [
        f"fb:step:{START.isoformat()}:clear",
        f"fb:step:{START.isoformat()}:unclear",
    ]
    assert await feedback.take(stores, learner, "step", START, "unclear", msk(10)) is not None
    second, third = START + timedelta(days=1), START + timedelta(days=2)

    await run_tick(stores, msk(9, 0, second))

    assert await _day_type(stores, learner, second) == "reteach"  # no wrong answer was needed
    await run_tick(stores, msk(9, 0, third))
    assert await _day_type(stores, learner, third) == "continue_topic"  # explained again once, then on
    steps = await stores.lessons.sent_steps(learner.id, "A2")
    assert [(sent_step.step_index, sent_step.variant) for sent_step in steps] == [(1, "main"), (1, "alt"), (2, "main")]


# --- exams -------------------------------------------------------------------------


async def test_an_exam_day_runs_adaptively_scores_by_code_and_confirms_mastered_topics(
    run_tick: Tick, generated: list[str], fake_telegram: None, telegram: FakeTelegram
) -> None:
    stores, learners, _ = fake_stores()
    learner = started(learners)
    await run_tick(stores, msk(9, 0))  # the first step of the first topic: its bank is the exam's pool
    topic = generated[0]
    tomorrow = START + timedelta(days=1)
    exam_day = DayPlan(
        learner_id=learner.id,
        plan_date=tomorrow,
        day_type="exam",
        exam_topic_ids=[topic],
        source="agent",
        created_at=msk(8),
    )
    await stores.plans.commit(exam_day, now=msk(8))

    await run_tick(stores, msk(9, 0, tomorrow))

    exams = stores.exams
    assert isinstance(exams, FakeExams)
    [exam] = exams.exams.values()
    sender = fake_sender(telegram)
    for _ in range(10):  # answer every question right until the exam ends
        if exams.exams[exam.id].state == "finished":
            break
        poll_id, (_, key, _) = next((pid, poll) for pid, poll in exams.polls.items() if not poll[2])
        right = next(q.question.correct_option for q in exam.pool if q.question_key == key)
        assert await exams.record_answer(poll_id, "42", [right]) == exam.id
        await continue_exam(stores, sender, exam.id, None)
    finished = exams.exams[exam.id]
    assert finished.state == "finished" and finished.report is not None
    assert [r.verdict for r in finished.report.topics] == ["mastered"]
    assert "Итоги экзамена" in telegram.texts[-1]
    knowledge = stores.knowledge
    assert isinstance(knowledge, FakeKnowledge) and knowledge.marks[learner.id] == {topic: "confirmed"}
    keys = [a.question_key for a in finished.answers]
    assert len(keys) == len(set(keys)) >= 2  # adaptive, never the same question twice


async def _an_exam_planned_for_tomorrow(run_tick: Tick, generated: list[str]) -> tuple[Stores, LearnerRecord, date]:
    """A learner one step into the course whose next day is an exam on that step's topic."""
    stores, learners, _ = fake_stores()
    learner = started(learners)
    await run_tick(stores, msk(9, 0))
    tomorrow = START + timedelta(days=1)
    exam_day = DayPlan(
        learner_id=learner.id,
        plan_date=tomorrow,
        day_type="exam",
        exam_topic_ids=[generated[0]],
        source="agent",
        created_at=msk(8),
    )
    await stores.plans.commit(exam_day, now=msk(8))
    return stores, learner, tomorrow


async def test_an_exam_whose_opening_send_failed_is_opened_again_on_the_next_tick(
    run_tick: Tick, generated: list[str], fake_telegram: None, telegram: FakeTelegram
) -> None:
    stores, learner, tomorrow = await _an_exam_planned_for_tomorrow(run_tick, generated)
    outage = {"left": 1}

    def the_opening_fails_once(method: Any) -> tuple[int, dict[str, Any]] | None:
        if isinstance(method, SendMessage) and "экзамен" in method.text and outage["left"]:
            outage["left"] -= 1
            return 500, {"error_code": 500, "description": "Internal Server Error"}
        return None

    telegram.fail = the_opening_fails_once

    assert await run_tick(stores, msk(9, 0, tomorrow)) == 0  # the day stays open: nothing was closed on a failure
    assert (await stores.lessons.states([(learner.id, tomorrow)])) == {} and telegram.of(SendPoll) == []

    assert await run_tick(stores, msk(9, 1, tomorrow)) == 1

    exams = stores.exams
    assert isinstance(exams, FakeExams) and len(exams.exams) == 1  # the same exam, now with its first question out
    assert len(telegram.of(SendPoll)) == 1 and len(exams.polls) == 1
    [state] = (await stores.lessons.states([(learner.id, tomorrow)])).values()
    assert state.status == "skipped"
    assert await run_tick(stores, msk(9, 2, tomorrow)) == 0  # the day is closed: no second question


async def test_an_exam_day_for_a_chat_that_blocked_the_bot_deactivates_it(
    run_tick: Tick, generated: list[str], fake_telegram: None, telegram: FakeTelegram
) -> None:
    stores, learner, tomorrow = await _an_exam_planned_for_tomorrow(run_tick, generated)
    telegram.fail = blocked_by("42")

    assert await run_tick(stores, msk(9, 0, tomorrow)) == 0

    after = await stores.learners.get_by_id(learner.id)
    assert after is not None and (after.is_active, after.deactivated_reason) == (False, "blocked")
    assert await run_tick(stores, msk(9, 1, tomorrow)) == 0  # and is not tried again every minute
