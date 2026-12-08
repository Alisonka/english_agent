"""What a learner's word is recorded as, and what code reads back from it."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any

from conftest import topic_content_payload
from english_agent import feedback
from english_agent.models.storage import EvidenceRecord
from english_agent.models.topic import TopicContent
from english_agent.practice_select import TARGET_SUCCESS
from fakes import FakeEvidence, fake_stores

DAY = date(2026, 11, 6)
NOW = datetime(2026, 11, 6, 12, 0, tzinfo=UTC)


def said(about: str, value: str, *, at: datetime = NOW, **changes: Any) -> EvidenceRecord:
    values: dict[str, Any] = {
        "id": 1,
        "learner_id": 1,
        "kind": "feedback",
        "source_ref": f"feedback:{about}:1",
        "topic_id": None,
        "item_id": None,
        "error_id": None,
        "payload": {"about": about, "value": value, "lesson_id": 1, "item_key": "there_is_are:singular"},
        "occurred_at": at,
        "cancelled_at": None,
    }
    return EvidenceRecord(**{**values, **changes})


def test_a_button_names_what_it_is_about_the_day_and_the_word() -> None:
    [row] = feedback.quiz_keyboard(DAY).inline_keyboard
    assert [button.callback_data for button in row] == [
        "fb:quiz:2026-11-06:easy",
        "fb:quiz:2026-11-06:ok",
        "fb:quiz:2026-11-06:hard",
    ]
    [step_row] = feedback.step_keyboard(DAY).inline_keyboard
    assert [feedback.parse(button.callback_data or "") for button in step_row] == [
        ("step", DAY, "clear"),
        ("step", DAY, "unclear"),
    ]


def test_what_is_not_one_of_the_buttons_is_not_parsed() -> None:
    for data in (
        "",
        "level:A2",
        "fb:quiz:2026-11-06",
        "fb:quiz:yesterday:hard",
        "fb:quiz:2026-11-06:unclear",
        "fb:x:1:y",
    ):
        assert feedback.parse(data) is None


def test_the_latest_word_on_a_quiz_moves_what_the_next_ones_aim_at() -> None:
    assert feedback.quiz_aim([]) == TARGET_SUCCESS
    assert feedback.quiz_aim([said("quiz", "ok")]) == TARGET_SUCCESS
    assert feedback.quiz_aim([said("quiz", "hard")]) > TARGET_SUCCESS  # easier questions
    assert feedback.quiz_aim([said("quiz", "easy")]) < TARGET_SUCCESS
    earlier = said("quiz", "hard", at=NOW - timedelta(days=3))
    assert feedback.quiz_aim([said("quiz", "easy"), earlier]) < TARGET_SUCCESS  # the latest word, whatever the order
    assert feedback.quiz_aim([said("step", "unclear")]) == TARGET_SUCCESS  # a word on a step says nothing of quizzes
    assert feedback.quiz_aim([said("quiz", "hard", cancelled_at=NOW)]) == TARGET_SUCCESS


def test_unclear_steps_are_named_by_their_item() -> None:
    rows = [
        said("step", "unclear"),
        said("step", "clear", payload={"about": "step", "value": "clear", "item_key": "a:b"}),
    ]
    assert feedback.unclear_items(rows) == {"there_is_are:singular"}
    assert feedback.unclear_items([said("quiz", "hard")]) == frozenset()


async def test_a_word_is_recorded_once_and_only_on_the_learners_own_day() -> None:
    stores, learners, lessons = fake_stores()
    learner, other = learners.create("42", "A2"), learners.create("43", "A2")
    step = TopicContent.model_validate(topic_content_payload()).step(1, "main")
    record = await lessons.record_sent(learner.id, DAY, step, [1], curriculum_version=1)

    assert await feedback.take(stores, other, "step", DAY, "unclear", NOW) is None  # no such day of theirs
    taken = await feedback.take(stores, learner, "step", DAY, "unclear", NOW)
    assert taken is not None and taken.id == record.id
    assert await feedback.take(stores, learner, "step", DAY, "clear", NOW) is None  # the first word stands

    evidence = stores.evidence
    assert isinstance(evidence, FakeEvidence)
    [row] = evidence.records
    assert (row.kind, row.topic_id, row.source_ref) == ("feedback", "there_is_are", f"feedback:step:{record.id}")
    assert row.payload == {
        "about": "step",
        "value": "unclear",
        "lesson_id": record.id,
        "item_key": "there_is_are:singular",
        "variant": "main",
    }
    assert feedback.unclear_items(await stores.evidence.of_kind(learner.id, "feedback", NOW)) == {
        "there_is_are:singular"
    }


async def test_a_day_without_a_step_takes_a_word_on_its_quiz_only() -> None:
    stores, learners, lessons = fake_stores()
    learner = learners.create("42", "A2")
    await lessons.record_practice_day(learner.id, DAY, day_type="review_day", cefr="A2", curriculum_version=1)

    assert await feedback.take(stores, learner, "step", DAY, "clear", NOW) is None
    assert await feedback.take(stores, learner, "quiz", DAY, "hard", NOW) is not None
    [row] = await stores.evidence.of_kind(learner.id, "feedback", NOW)
    assert row.topic_id is None and row.payload["value"] == "hard"
