"""The operator's views: the same facts the tables hold, in the shape a question needs."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from mcp import Client
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from english_agent import ops_mcp
from english_agent.config import Settings
from english_agent.items import core_item_from_lesson
from english_agent.models.lesson import Lesson
from english_agent.models.ops import DayView, FeedbackView, Overview, ProductView
from english_agent.models.plan import DayPlan
from english_agent.models.run import RunReport
from english_agent.models.schedule import local_today
from english_agent.ops import NotFound, Ops
from english_agent.srs import GOOD, ReviewScheduler
from english_agent.storage import (
    CardRepo,
    EvidenceRepo,
    ItemRepo,
    KnowledgeRepo,
    LearnerRepo,
    LessonContentRepo,
    LessonRepo,
    PlanRepo,
    PracticeRepo,
    SessionFactory,
    make_engine,
    sql_stores,
)
from english_agent.storage.ops import OpsRepo

SCHEDULER = ReviewScheduler(enable_fuzzing=False)


def make_ops(sessions: SessionFactory) -> Ops:
    return Ops(
        stores=sql_stores(sessions, SCHEDULER),
        views=OpsRepo(sessions),
        knowledge=KnowledgeRepo(sessions, SCHEDULER),
        evidence=EvidenceRepo(sessions),
    )


async def a_day(sessions: SessionFactory, lesson: Lesson) -> tuple[int, date, datetime]:
    """A learner whose day went out: a step, a two-question quiz answered once right and once wrong, a plan."""
    now = datetime.now(UTC)
    learners = LearnerRepo(sessions)
    learner = await learners.get_or_create("42", "A2")
    today = local_today(learner.timezone, now)
    await learners.start_course("42", today)
    record = await LessonRepo(sessions).record_sent(learner.id, today, lesson, [1], curriculum_version=1)
    item_id = (await ItemRepo(sessions).get_or_create(core_item_from_lesson(lesson), source_lesson_id=record.id))[0].id
    practice = PracticeRepo(sessions, SCHEDULER)
    quiz = await practice.claim_delivery(record.id, "quiz", 2)
    assert quiz is not None
    for position in range(2):
        await practice.add_poll(
            quiz.id,
            position=position,
            telegram_poll_id=f"p{position}",
            telegram_message_id=10 + position,
            item_id=item_id,
            question=lesson.quiz[position],
        )
    await practice.mark_sent(quiz.id, [10, 11])
    await practice.record_poll_answer("p0", "42", [lesson.quiz[0].correct_option])
    wrong = (lesson.quiz[1].correct_option + 1) % len(lesson.quiz[1].options)
    await practice.record_poll_answer("p1", "42", [wrong])
    plan = DayPlan(
        learner_id=learner.id,
        plan_date=today,
        day_type="review_day",
        explanation_ru="Сегодня повторяем: вчера было много ошибок.",
        source="agent",
        created_at=now,
    )
    trajectory = [{"step": 1, "tool": "learner_snapshot", "arguments": {}, "ok": True, "result": "{}"}]
    await PlanRepo(sessions).commit(plan, trajectory=trajectory, now=now)
    return learner.id, today, now


async def test_the_overview_counts_learners_days_and_plans(sessions: SessionFactory, lesson: Lesson) -> None:
    _, today, now = await a_day(sessions, lesson)
    idle = await LearnerRepo(sessions).get_or_create("43", "B1")
    await LearnerRepo(sessions).start_course("43", today)
    await LearnerRepo(sessions).set_paused("43", True)
    assert idle.id

    view = await make_ops(sessions).overview(now)

    assert view.learners == {"receiving": 1, "paused": 1} and view.receiving_by_level == {"A2": 1}
    assert view.lessons[today.isoformat()] == {"sent": 1} and view.plans[today.isoformat()] == {"agent": 1}
    assert (view.content, view.orders, view.gradings_pending) == ({}, {}, 0)


async def test_a_learner_is_found_by_id_or_chat_and_shown_with_their_latest_days(
    sessions: SessionFactory, lesson: Lesson
) -> None:
    learner_id, today, now = await a_day(sessions, lesson)
    ops = make_ops(sessions)

    view = await ops.learner(now, chat_id="42")

    assert view == await ops.learner(now, learner_id=learner_id)
    assert "chat_id" not in view.model_dump()  # the chat id finds the learner and stays in the database
    assert (view.state, view.cefr, view.answers) == ("receiving", "A2", 2)
    assert view.current == f"{lesson.topic_id} step 1/1" and view.ability is not None
    [line] = view.days
    assert (line.day, line.what, line.status) == (today, f"{lesson.topic_id} step 1/1", "sent")
    assert line.quiz == "1 right of 2, 2 answered" and line.translation is None
    with pytest.raises(NotFound):
        await ops.learner(now, chat_id="nobody")
    with pytest.raises(NotFound):
        await ops.learner(now)


async def test_a_day_shows_its_plan_the_mentors_trajectory_and_what_the_learner_did(
    sessions: SessionFactory, lesson: Lesson
) -> None:
    learner_id, today, _ = await a_day(sessions, lesson)
    ops = make_ops(sessions)

    view = await ops.learner_day(learner_id, today)

    assert view.plan_state == "committed" and view.plan is not None
    assert (view.plan["day_type"], view.plan["source"]) == ("review_day", "agent") and "provenance" not in view.plan
    assert view.trajectory is not None and view.trajectory[0]["tool"] == "learner_snapshot"
    assert view.line is not None and view.line.status == "sent"
    assert [(row["kind"], row["outcome"]) for row in view.evidence] == [("quiz_answer", True), ("quiz_answer", False)]

    empty = await ops.learner_day(learner_id, today - timedelta(days=30))
    assert (empty.line, empty.plan_state, empty.plan, empty.evidence) == (None, None, None, [])


async def test_content_runs_come_with_their_report(sessions: SessionFactory) -> None:
    contents = LessonContentRepo(sessions)
    now = datetime.now(UTC)
    _, record = await contents.claim(
        "there_is_are", "A2", 1, "recipe", owner="w", now=now, stale_after=timedelta(minutes=20), max_attempts=5
    )
    await contents.fail(record.id, "step 2 still has blocking issues", run=RunReport(outcome="failed", calls=7))

    [run] = await make_ops(sessions).content_runs("failed", 10)

    assert (run.topic_id, run.cefr, run.attempts, run.error) == ("there_is_are", "A2", 1, record.error or run.error)
    assert run.run is not None and run.run.startswith("failed: 7 calls")
    assert await make_ops(sessions).content_runs("ready", 10) == []


async def test_feedback_is_counted_by_word_by_step_and_by_topic_asked_about(sessions: SessionFactory) -> None:
    learners, evidence = LearnerRepo(sessions), EvidenceRepo(sessions)
    now = datetime.now(UTC)
    ids = [(await learners.get_or_create(chat, "A2")).id for chat in ("41", "42", "43")]

    async def said(learner_id: int, about: str, value: str, lesson_id: int, item_key: str | None = None) -> None:
        payload = {"about": about, "value": value, "lesson_id": lesson_id, "item_key": item_key}
        ref = f"feedback:{about}:{lesson_id}"
        await evidence.record(learner_id, "feedback", source_ref=ref, topic_id=None, payload=payload, at=now)

    async def asked(learner_id: int, topic: str | None, number: int) -> None:
        ref = f"tutor:{learner_id}:{number}"
        await evidence.record(learner_id, "tutor_question", source_ref=ref, topic_id=topic, payload={}, at=now)

    await said(ids[0], "quiz", "hard", 1)
    await said(ids[1], "quiz", "hard", 2)
    await said(ids[2], "quiz", "ok", 3)
    await said(ids[0], "step", "unclear", 1, "there_is_are:plural")
    await said(ids[1], "step", "unclear", 2, "there_is_are:plural")
    await said(ids[2], "step", "clear", 3, "there_is_are:plural")
    await said(ids[2], "step", "clear", 4, "there_is_are:singular")
    for number in range(2):  # one learner asking twice is one learner
        await asked(ids[0], "articles_a_an", number)
    await asked(ids[1], "articles_a_an", 0)
    await asked(ids[1], "be_present", 1)
    await asked(ids[2], None, 0)  # a question about no topic

    view = await make_ops(sessions).feedback(now + timedelta(minutes=1), days=1)

    assert view.quizzes == {"hard": 2, "ok": 1}
    assert [(step.item_key, step.clear, step.unclear) for step in view.steps] == [
        ("there_is_are:plural", 1, 2),
        ("there_is_are:singular", 1, 0),
    ]
    assert view.asked_about == {"articles_a_an": 2, "be_present": 1}
    assert (await make_ops(sessions).feedback(now + timedelta(days=2), days=1)).quizzes == {}  # a later window


async def test_the_product_view_counts_what_learners_did_with_what_they_were_sent(
    sessions: SessionFactory, lesson: Lesson
) -> None:
    learner_id, today, now = await a_day(sessions, lesson)
    ops = make_ops(sessions)

    view = await ops.product(now + timedelta(minutes=1), days=7)

    assert view.steps_sent == 1
    assert view.quizzes == {"sent": 1, "answered": 1, "finished": 1}
    assert view.translations == {"sent": 0, "answered": 0, "graded": 0}
    assert view.day_types == {"review_day": 1}
    assert view.due_reviews == {"answered": 0, "right": 0}  # two first meetings with the item: no review was due
    assert view.grading == {"sentences": 0, "disputes": 0, "overturned": 0}
    assert view.retention == {"D7": {"started": 0, "stayed": 0}, "D30": {"started": 0, "stayed": 0}}

    # Eight days on: the card came due and was answered right, and the learner is past their first week.
    item = await ItemRepo(sessions).get_by_key("there_is_are:core")
    assert item is not None
    later = now + timedelta(days=8)
    await CardRepo(sessions, SCHEDULER).review(learner_id, item.id, GOOD, later, source="quiz", source_ref="quiz:later")
    await EvidenceRepo(sessions).record(
        learner_id, "quiz_answer", source_ref="quiz_answer:later", topic_id=None, payload={"is_correct": True}, at=later
    )
    await LearnerRepo(sessions).get_or_create("43", "A2")
    await LearnerRepo(sessions).start_course("43", today + timedelta(days=8))

    week_later = await ops.product(later + timedelta(minutes=1), days=7)

    assert week_later.due_reviews == {"answered": 1, "right": 1}
    assert week_later.retention["D7"] == {"started": 1, "stayed": 1}  # the newcomer is not a week in yet
    assert week_later.retention["D30"] == {"started": 0, "stayed": 0}
    assert (week_later.steps_sent, week_later.quizzes["sent"]) == (0, 0)  # the first day is outside the window


async def test_the_views_connection_cannot_write(database_url: str) -> None:
    engine = make_engine(Settings(_env_file=None, database_url=database_url), read_only=True)
    try:
        async with engine.connect() as connection:
            with pytest.raises(DBAPIError, match="read-only"):
                await connection.execute(text("CREATE TABLE must_not_exist (id int)"))
    finally:
        await engine.dispose()


# --- the MCP server ----------------------------------------------------------------


class StubOps:
    """The views behind the server, canned: the test is about the tools, their arguments and their answers."""

    def __init__(self) -> None:
        self.asked: list[Any] = []

    async def overview(self, now: datetime) -> Overview:
        return Overview(
            learners={"receiving": 2},
            receiving_by_level={"A2": 2},
            lessons={},
            plans={},
            content={},
            orders={},
            gradings_pending=0,
        )

    async def learner_day(self, learner_id: int, day: date) -> DayView:
        self.asked.append((learner_id, day))
        return DayView(line=None, plan_state="fallback", plan={"day_type": "new_topic"}, trajectory=None)

    async def content_runs(self, status: str, limit: int) -> list[Any]:
        self.asked.append((status, limit))
        return []

    async def learner(self, now: datetime, *, learner_id: int | None = None, chat_id: str | None = None) -> Any:
        raise NotFound(f"no learner with learner_id={learner_id} chat_id={chat_id}")

    async def feedback(self, now: datetime, days: int) -> FeedbackView:
        self.asked.append(("feedback", days))
        return FeedbackView(since=date(2026, 11, 1), quizzes={"hard": 1}, steps=[], asked_about={})

    async def product(self, now: datetime, days: int) -> ProductView:
        self.asked.append(("product", days))
        return ProductView(
            since=date(2026, 11, 1),
            steps_sent=3,
            quizzes={},
            translations={},
            day_types={},
            due_reviews={},
            grading={},
            retention={},
        )


async def test_the_mcp_server_serves_the_views_as_read_only_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    stub = StubOps()

    @asynccontextmanager
    async def open_stub(settings: Any) -> AsyncIterator[StubOps]:
        yield stub

    monkeypatch.setattr(ops_mcp, "open_ops", open_stub)
    monkeypatch.setattr(ops_mcp, "get_settings", lambda: Settings(_env_file=None, database_url="postgresql://x/y"))
    async with Client(ops_mcp.mcp, raise_exceptions=True) as client:
        tools = {tool.name: tool for tool in (await client.list_tools()).tools}
        assert set(tools) == {"overview", "learner", "learner_day", "content_runs", "feedback", "product"}
        assert "ctx" not in tools["learner_day"].input_schema["properties"]  # the model names a learner and a day

        seen = await client.call_tool("overview", {})
        assert seen.structured_content is not None and seen.structured_content["learners"] == {"receiving": 2}

        day = await client.call_tool("learner_day", {"learner_id": 7, "day": "2026-11-03"})
        assert day.structured_content is not None and day.structured_content["plan"] == {"day_type": "new_topic"}
        await client.call_tool("content_runs", {"limit": 1000})
        said = await client.call_tool("feedback", {"days": 1000})
        assert said.structured_content is not None and said.structured_content["quizzes"] == {"hard": 1}
        doing = await client.call_tool("product", {})
        assert doing.structured_content is not None and doing.structured_content["steps_sent"] == 3

    # The day is parsed, the limits are capped.
    assert stub.asked == [(7, date(2026, 11, 3)), ("failed", 100), ("feedback", 365), ("product", 30)]

    async with Client(ops_mcp.mcp) as client:  # what the assistant is told when it asks for what is not there
        missing = await client.call_tool("learner", {"learner_id": 999})
        assert missing.is_error and "no learner with learner_id=999" in missing.content[0].text
        bad_day = await client.call_tool("learner_day", {"learner_id": 7, "day": "вчера"})
        assert bad_day.is_error and "Invalid isoformat" in bad_day.content[0].text


async def test_the_server_starts_without_a_database_and_says_what_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ops_mcp, "get_settings", lambda: Settings(_env_file=None, database_url=""))

    async with Client(ops_mcp.mcp) as client:  # it used to die here, before it could say anything
        assert {tool.name for tool in (await client.list_tools()).tools} >= {"overview", "learner"}
        answer = await client.call_tool("overview", {})

    assert answer.is_error and "DATABASE_URL is not set" in answer.content[0].text
    assert "ssh -N -L 5432:localhost:5432 vpn" in answer.content[0].text


async def test_a_closed_tunnel_is_named_without_the_password(monkeypatch: pytest.MonkeyPatch) -> None:
    nowhere = "postgresql+psycopg://english_agent:s3cret@127.0.0.1:1/english_agent"  # nothing listens on port 1
    monkeypatch.setattr(ops_mcp, "get_settings", lambda: Settings(_env_file=None, database_url=nowhere))

    async with Client(ops_mcp.mcp) as client:
        answer = await client.call_tool("content_runs", {})

    text_ = answer.content[0].text
    assert answer.is_error and "The database does not answer" in text_ and "Is the tunnel open?" in text_
    assert "s3cret" not in text_
