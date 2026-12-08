from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from english_agent.items import core_item_from_lesson
from english_agent.knowledge import question_key
from english_agent.models.exam import PoolQuestion
from english_agent.models.lesson import Lesson
from english_agent.models.plan import DayPlan, StepChoice
from english_agent.models.practice import TranslationGrade
from english_agent.models.run import RunReport, StageReport
from english_agent.models.schedule import LearnerSchedule, local_today
from english_agent.models.storage import (
    AskedHistory,
    AssembledQuestion,
    AssembledSentence,
    ItemDraft,
    LessonRecord,
    PracticeBlock,
    QuizResult,
)
from english_agent.profile import build_profile
from english_agent.srs import AGAIN, GOOD, ReviewScheduler
from english_agent.storage import (
    CardRepo,
    EvidenceRepo,
    ExamRepo,
    ItemRepo,
    LearnerRepo,
    LessonAlreadySentError,
    LessonContentRepo,
    LessonRepo,
    PlanRepo,
    PracticeRepo,
    ProfileRepo,
    SessionFactory,
    session_scope,
)
from english_agent.storage.orm import Base, ErrorRow, EvidenceRow, ItemRow, LessonRow, QuestionStatRow, ReviewLogRow
from english_agent.versions import SCHEMA_VERSIONS

DAY = date(2026, 11, 3)
SCHEDULER = ReviewScheduler(enable_fuzzing=False)


def wrong_option(lesson: Lesson, position: int) -> list[int]:
    question = lesson.quiz[position]
    return [(question.correct_option + 1) % len(question.options)]


async def test_learner_get_or_create_is_idempotent(sessions: SessionFactory) -> None:
    learners = LearnerRepo(sessions)
    assert await learners.get("42") is None

    created = await learners.get_or_create("42", "A2")
    again = await learners.get_or_create("42", "B1")  # the default only applies to a new learner

    assert again.id == created.id
    assert again.cefr == "A2"
    assert await learners.get("42") == created


async def test_learner_set_cefr_updates_or_creates(sessions: SessionFactory) -> None:
    learners = LearnerRepo(sessions)
    created = await learners.set_cefr("42", "B1")
    assert created.cefr == "B1"

    updated = await learners.set_cefr("42", "C1")
    assert (updated.id, updated.cefr) == (created.id, "C1")
    assert await learners.get("42") == updated


async def test_lesson_round_trips_through_jsonb(sessions: SessionFactory, lesson: Lesson) -> None:
    learner = await LearnerRepo(sessions).get_or_create("42", "A2")
    lessons = LessonRepo(sessions)

    saved = await lessons.record_sent(learner.id, DAY, lesson, [10, 11], curriculum_version=3)
    loaded = await lessons.get(learner.id, DAY)

    assert isinstance(loaded, LessonRecord)
    assert loaded == saved
    assert loaded.lesson == lesson
    assert loaded.status == "sent"
    assert loaded.telegram_message_ids == [10, 11]
    assert loaded.schema_version == SCHEMA_VERSIONS["lesson"]
    assert loaded.curriculum_version == 3
    assert loaded.sent_at is not None


async def test_failed_lesson_can_be_retried_but_a_sent_one_is_final(sessions: SessionFactory, lesson: Lesson) -> None:
    learner = await LearnerRepo(sessions).get_or_create("42", "A2")
    lessons = LessonRepo(sessions)

    failed = await lessons.record_failed(
        learner.id, DAY, topic_id=lesson.topic_id, cefr="A2", reason="boom", curriculum_version=3
    )
    assert (failed.status, failed.lesson, failed.error) == ("failed", None, "boom")

    sent = await lessons.record_sent(learner.id, DAY, lesson, [1], curriculum_version=3)
    assert sent.id == failed.id
    assert sent.error is None and sent.status == "sent"

    with pytest.raises(LessonAlreadySentError):
        await lessons.record_sent(learner.id, DAY, lesson, [2], curriculum_version=3)


async def test_one_lesson_per_learner_and_day(sessions: SessionFactory) -> None:
    learner = await LearnerRepo(sessions).get_or_create("42", "A2")

    def row() -> LessonRow:
        return LessonRow(
            learner_id=learner.id, lesson_date=DAY, topic_id="t", cefr="A2", schema_version=1, status="failed"
        )

    with pytest.raises(IntegrityError):
        async with session_scope(sessions) as session:
            session.add_all([row(), row()])
            await session.flush()


def _draft(lesson: Lesson, slug: str = "core") -> ItemDraft:
    return ItemDraft(
        key=f"there_is_are:{slug}",
        topic_id="there_is_are",
        cefr="A2",
        form="There is + noun",
        function_ru="сказать, что что-то где-то есть",
        explanation_ru="...",
        sources=lesson.sources,
    )


async def test_item_get_or_create_keeps_the_first_version(sessions: SessionFactory, lesson: Lesson) -> None:
    items = ItemRepo(sessions)
    assert await items.get_by_key("there_is_are:core") is None
    learner = await LearnerRepo(sessions).get_or_create("42", "A2")
    lessons = LessonRepo(sessions)
    first = await lessons.record_sent(learner.id, DAY, lesson, [1], curriculum_version=1)
    second = await lessons.record_sent(learner.id, DAY + timedelta(days=1), lesson, [2], curriculum_version=1)

    created, was_created = await items.get_or_create(_draft(lesson), source_lesson_id=first.id)
    again, was_created_again = await items.get_or_create(
        _draft(lesson).model_copy(update={"form": "changed"}), source_lesson_id=second.id
    )

    assert (was_created, was_created_again) == (True, False)
    assert again == created
    assert (created.source_lesson_id, created.form, created.version) == (first.id, "There is + noun", 1)
    assert created.sources == lesson.sources
    assert await items.get_by_key("there_is_are:core") == created


async def test_card_repo_due_returns_due_cards_oldest_first(sessions: SessionFactory, lesson: Lesson) -> None:
    learner = await LearnerRepo(sessions).get_or_create("42", "A2")
    other = await LearnerRepo(sessions).get_or_create("43", "A2")
    items = ItemRepo(sessions)
    cards = CardRepo(sessions, SCHEDULER)
    now = datetime(2026, 11, 3, 9, 0, tzinfo=UTC)

    async def item(slug: str) -> int:
        return (await items.get_or_create(_draft(lesson, slug)))[0].id

    # "Again" puts the next review one day after the rating, so the rating time sets how overdue a card is.
    late = await cards.review(
        learner.id, await item("late"), AGAIN, now - timedelta(days=5), source="quiz", source_ref="r1"
    )
    soon = await cards.review(
        learner.id, await item("soon"), AGAIN, now - timedelta(days=2), source="quiz", source_ref="r2"
    )
    await cards.review(learner.id, await item("future"), GOOD, now, source="quiz", source_ref="r3")
    await cards.review(other.id, await item("other"), AGAIN, now - timedelta(days=9), source="quiz", source_ref="r4")

    assert [card.id for card in await cards.due(learner.id, now)] == [late.id, soon.id]
    assert late.due_at == now - timedelta(days=4)
    assert (late.reviews, late.last_reviewed_at) == (1, now - timedelta(days=5))
    assert await cards.get(learner.id, late.item_id) == late


async def test_review_is_applied_once_per_source_ref(sessions: SessionFactory, lesson: Lesson) -> None:
    learner = await LearnerRepo(sessions).get_or_create("42", "A2")
    item_id = (await ItemRepo(sessions).get_or_create(_draft(lesson)))[0].id
    cards = CardRepo(sessions, SCHEDULER)
    now = datetime(2026, 11, 3, 9, 0, tzinfo=UTC)

    first = await cards.review(learner.id, item_id, GOOD, now, source="quiz", source_ref="quiz_answer:1")
    later = now + timedelta(hours=1)
    replay = await cards.review(learner.id, item_id, AGAIN, later, source="quiz", source_ref="quiz_answer:1")

    assert replay == first  # the same event again changes nothing
    assert first.due_at > now and first.reviews == 1
    async with session_scope(sessions) as session:
        logs = (await session.scalars(select(ReviewLogRow))).all()
        assert [(log.rating, log.source, log.source_ref) for log in logs] == [(GOOD, "quiz", "quiz_answer:1")]
        assert logs[0].payload is not None and logs[0].payload["fsrs"]["rating"] == GOOD


async def test_review_log_keeps_the_card_before_the_rating(sessions: SessionFactory, lesson: Lesson) -> None:
    learner = await LearnerRepo(sessions).get_or_create("42", "A2")
    item_id = (await ItemRepo(sessions).get_or_create(_draft(lesson)))[0].id
    cards = CardRepo(sessions, SCHEDULER)
    now = datetime(2026, 11, 3, 9, 0, tzinfo=UTC)

    first = await cards.review(learner.id, item_id, GOOD, now, source="quiz", source_ref="quiz_answer:1")
    await cards.review(learner.id, item_id, AGAIN, now + timedelta(days=2), source="quiz", source_ref="quiz_answer:2")

    async with session_scope(sessions) as session:
        logs = (await session.scalars(select(ReviewLogRow).order_by(ReviewLogRow.id))).all()
    befores = [log.payload["before"] for log in logs if log.payload is not None]
    # A new card: the fresh FSRS state (its card_id is random), due at the first rating, never reviewed.
    fresh = SCHEDULER.new_card(now)
    fresh["card_id"] = befores[0]["fsrs_state"]["card_id"]
    assert befores[0] == {
        "fsrs_state": fresh,
        "due_at": now.isoformat(),
        "last_reviewed_at": None,
        "reviews": 0,
    }
    # The second rating saw the card exactly as the first one left it.
    assert befores[1] == {
        "fsrs_state": first.fsrs_state,
        "due_at": first.due_at.isoformat(),
        "last_reviewed_at": now.isoformat(),
        "reviews": 1,
    }


# --- practice -------------------------------------------------------------------


async def _quiz_setup(
    sessions: SessionFactory, lesson: Lesson, *, with_item: bool = True
) -> tuple[PracticeRepo, int, int]:
    """A sent quiz; returns the practice repo, the lesson id and the core item id (0 when `with_item` is off)."""
    learner = await LearnerRepo(sessions).get_or_create("42", "A2")
    record = await LessonRepo(sessions).record_sent(learner.id, DAY, lesson, [1], curriculum_version=1)
    item_id = (await ItemRepo(sessions).get_or_create(core_item_from_lesson(lesson), source_lesson_id=record.id))[0].id
    practice = PracticeRepo(sessions, SCHEDULER)
    delivery = await practice.claim_delivery(record.id, "quiz", len(lesson.quiz))
    assert delivery is not None
    for position, question in enumerate(lesson.quiz):
        await practice.add_poll(
            delivery.id,
            position=position,
            telegram_poll_id=f"p{position}",
            telegram_message_id=10 + position,
            item_id=item_id if with_item else None,
            question=question,
        )
    await practice.mark_sent(delivery.id, [10, 11, 12])
    return practice, record.id, item_id


async def test_delivery_is_claimed_once(sessions: SessionFactory, lesson: Lesson) -> None:
    practice, lesson_id, _ = await _quiz_setup(sessions, lesson)
    assert await practice.claim_delivery(lesson_id, "quiz", 3) is None
    delivery = await practice.delivery(lesson_id, "quiz")
    assert delivery is not None and delivery.sent_at is not None
    assert delivery.telegram_message_ids == [10, 11, 12]


async def test_poll_answers_complete_the_quiz_and_rate_the_item(sessions: SessionFactory, lesson: Lesson) -> None:
    practice, lesson_id, item_id = await _quiz_setup(sessions, lesson)
    learner = await LearnerRepo(sessions).get_or_create("42", "A2")

    first = await practice.record_poll_answer("p0", "42", [lesson.quiz[0].correct_option])
    assert first is not None and first.is_correct and not first.completed and first.learner_id == learner.id
    assert await practice.record_poll_answer("p0", "42", wrong_option(lesson, 0)) is None  # repeated answer
    assert await practice.record_poll_answer("unknown", "42", [0]) is None
    await practice.record_poll_answer("p1", "42", wrong_option(lesson, 1))
    last = await practice.record_poll_answer("p2", "42", [lesson.quiz[2].correct_option])

    assert last is not None and last.completed
    assert [correct for _, correct in last.results] == [True, False, True]
    wrong = lesson.quiz[1]
    async with session_scope(sessions) as session:
        errors = (await session.scalars(select(ErrorRow))).all()
        assert [(e.kind, e.item_id, e.original, e.corrected) for e in errors] == [
            ("quiz", item_id, wrong.options[wrong_option(lesson, 1)[0]], wrong.options[wrong.correct_option])
        ]
        logs = (await session.scalars(select(ReviewLogRow).order_by(ReviewLogRow.id))).all()
        assert [log.rating for log in logs] == [GOOD, AGAIN, GOOD]
        assert all(log.source == "quiz" and log.source_ref.startswith("quiz_answer:") for log in logs)
    card = await CardRepo(sessions, SCHEDULER).get(learner.id, item_id)
    assert card is not None and card.reviews == 3 and card.due_at > datetime.now(UTC)
    delivery = await practice.delivery(lesson_id, "quiz")
    assert delivery is not None and delivery.completed_at is not None


async def test_poll_without_an_item_is_recorded_but_not_rated(sessions: SessionFactory, lesson: Lesson) -> None:
    practice, _, item_id = await _quiz_setup(sessions, lesson, with_item=False)
    learner = await LearnerRepo(sessions).get_or_create("42", "A2")

    result = await practice.record_poll_answer("p0", "42", wrong_option(lesson, 0))

    assert result is not None
    assert await CardRepo(sessions, SCHEDULER).get(learner.id, item_id) is None
    async with session_scope(sessions) as session:
        assert (await session.scalar(select(ErrorRow))).item_id is None


async def test_silent_days_are_the_unanswered_run_before_today(sessions: SessionFactory, lesson: Lesson) -> None:
    learner = await LearnerRepo(sessions).get_or_create("42", "A2")
    lessons, practice = LessonRepo(sessions), PracticeRepo(sessions, SCHEDULER)
    days = [DAY + timedelta(days=offset) for offset in range(4)]
    today = days[-1] + timedelta(days=1)
    lesson_ids = []
    for position, day in enumerate(days):
        record = await lessons.record_sent(learner.id, day, lesson, [position], curriculum_version=1)
        quiz = await practice.claim_delivery(record.id, "quiz", 1)
        assert quiz is not None
        await practice.add_poll(
            quiz.id,
            position=0,
            telegram_poll_id=f"p{position}",
            telegram_message_id=position,
            item_id=None,
            question=lesson.quiz[0],
        )
        await practice.mark_sent(quiz.id, [position])
        lesson_ids.append(record.id)

    silent = await practice.silent_days(learner.id, today, limit=7)
    assert [(day.lesson_id, day.day, day.topic_id) for day in silent] == [
        (lesson_ids[index], days[index], lesson.topic_id) for index in (3, 2, 1, 0)
    ]
    assert len(await practice.silent_days(learner.id, today, limit=2)) == 2  # never more than asked for

    await practice.record_poll_answer("p1", "42", wrong_option(lesson, 0))  # a wrong vote is still an answer
    assert [day.day for day in await practice.silent_days(learner.id, today, limit=7)] == [days[3], days[2]]
    assert await practice.silent_days(learner.id, today + timedelta(days=1), limit=7) == []  # yesterday asked nothing


async def test_the_quiz_of_a_day_without_a_step_promises_no_translation(
    sessions: SessionFactory, lesson: Lesson
) -> None:
    learner = await LearnerRepo(sessions).get_or_create("42", "A2")
    review = await LessonRepo(sessions).record_practice_day(
        learner.id, DAY, day_type="review_day", cefr="A2", curriculum_version=1
    )
    practice = PracticeRepo(sessions, SCHEDULER)
    delivery = await practice.claim_delivery(review.id, "quiz", 1)
    assert delivery is not None
    await practice.add_poll(
        delivery.id, position=0, telegram_poll_id="p0", telegram_message_id=10, item_id=None, question=lesson.quiz[0]
    )

    result = await practice.record_poll_answer("p0", "42", [lesson.quiz[0].correct_option])

    assert result is not None and result.completed and not result.translation_follows


async def _finished_quiz(
    sessions: SessionFactory, lesson: Lesson, day: date, *, translated: bool = False
) -> QuizResult:
    """The result of the last answer to a one-question quiz of a step day `day`."""
    learner = await LearnerRepo(sessions).get_or_create("42", "A2")
    record = await LessonRepo(sessions).record_sent(learner.id, day, lesson, [1], curriculum_version=1)
    practice = PracticeRepo(sessions, SCHEDULER)
    quiz = await practice.claim_delivery(record.id, "quiz", 1)
    assert quiz is not None
    await practice.add_poll(
        quiz.id, position=0, telegram_poll_id="p0", telegram_message_id=10, item_id=None, question=lesson.quiz[0]
    )
    if translated:
        await practice.claim_delivery(record.id, "translation", 3)
    result = await practice.record_poll_answer("p0", "42", [lesson.quiz[0].correct_option])
    assert result is not None and result.completed
    return result


async def test_a_step_days_finished_quiz_promises_the_translation(sessions: SessionFactory, lesson: Lesson) -> None:
    today = local_today("Europe/Moscow", datetime.now(UTC))  # the learner's own day
    assert (await _finished_quiz(sessions, lesson, today)).translation_follows


async def test_a_quiz_finished_after_its_translation_went_out_promises_nothing(
    sessions: SessionFactory, lesson: Lesson
) -> None:
    today = local_today("Europe/Moscow", datetime.now(UTC))
    assert not (await _finished_quiz(sessions, lesson, today, translated=True)).translation_follows


async def test_an_old_days_quiz_finished_today_promises_nothing(sessions: SessionFactory, lesson: Lesson) -> None:
    assert not (await _finished_quiz(sessions, lesson, DAY)).translation_follows  # that day's evening is long past


async def test_a_probe_answer_is_evidence_of_its_own_kind(sessions: SessionFactory, lesson: Lesson) -> None:
    learner = await LearnerRepo(sessions).get_or_create("42", "A2")
    record = await LessonRepo(sessions).record_sent(learner.id, DAY, lesson, [1], curriculum_version=1)
    item_id = (await ItemRepo(sessions).get_or_create(core_item_from_lesson(lesson), source_lesson_id=record.id))[0].id
    practice = PracticeRepo(sessions, SCHEDULER)
    asked = [(lesson.quiz[0], "today"), (lesson.quiz[1], "probe")]
    block = PracticeBlock(
        kind="quiz",
        questions=[
            AssembledQuestion(question=question, item_id=item_id, item_key="k", source="today", reason=reason)
            for question, reason in asked
        ],
    )
    delivery = await practice.claim_delivery(record.id, "quiz", 2, payload=block.model_dump(mode="json"))
    assert delivery is not None
    for position, (question, _) in enumerate(asked):
        await practice.add_poll(
            delivery.id,
            position=position,
            telegram_poll_id=f"p{position}",
            telegram_message_id=10 + position,
            item_id=item_id,
            question=question,
        )

    await practice.record_poll_answer("p0", "42", [lesson.quiz[0].correct_option])
    await practice.record_poll_answer("p1", "42", wrong_option(lesson, 1))

    async with session_scope(sessions) as session:
        kinds = (await session.scalars(select(EvidenceRow.kind).order_by(EvidenceRow.id))).all()
    assert kinds == ["quiz_answer", "probe"]


async def test_profile_inputs_and_versions(sessions: SessionFactory, lesson: Lesson) -> None:
    practice, _, item_id = await _quiz_setup(sessions, lesson)
    await practice.record_poll_answer("p0", "42", [lesson.quiz[0].correct_option])
    await practice.record_poll_answer("p1", "42", wrong_option(lesson, 1))
    learner = await LearnerRepo(sessions).get_or_create("42", "A2")
    profiles = ProfileRepo(sessions)
    now = datetime.now(UTC)

    inputs = await profiles.inputs(learner.id, now, window_days=7)
    assert (inputs.cefr, inputs.lessons_sent, inputs.quiz_answers, inputs.quiz_correct) == ("A2", 1, 2, 1)
    assert (inputs.cards, inputs.due_cards, inputs.translation_grades) == (1, 0, [])
    assert [error.item_id for error in inputs.errors] == [item_id] and item_id in inputs.items
    assert (
        await profiles.inputs(learner.id, now + timedelta(days=8), window_days=7)
    ).quiz_answers == 0  # window honoured

    assert await profiles.latest(learner.id) is None
    first = await profiles.append(learner.id, build_profile(inputs))
    second = await profiles.append(learner.id, build_profile(inputs))
    assert (first.version, second.version) == (1, 2)
    assert await profiles.latest(learner.id) == second
    assert second.schema_version == SCHEMA_VERSIONS["learner_profile"]
    assert second.profile.weak_points[0].item_id == item_id and second.profile.stats.quiz_accuracy == 0.5


async def test_translation_answer_lifecycle(sessions: SessionFactory, lesson: Lesson) -> None:
    practice, lesson_id, item_id = await _quiz_setup(sessions, lesson)
    learner = await LearnerRepo(sessions).get_or_create("42", "A2")
    assert await practice.open_translation("42") is None  # not sent yet
    task = await practice.claim_delivery(lesson_id, "translation", 3)
    assert task is not None
    await practice.mark_sent(task.id, [20])

    open_task = await practice.open_translation("42")
    assert open_task is not None and open_task.delivery.id == task.id and open_task.learner_id == learner.id
    answer = await practice.start_translation_answer(task.id, open_task.learner_id, "first try")
    assert answer is not None
    assert await practice.start_translation_answer(task.id, open_task.learner_id, "again") is None  # pending
    await practice.fail_translation_answer(answer.id, "model is down")
    retry = await practice.start_translation_answer(task.id, open_task.learner_id, "second try")
    assert retry is not None and retry.id == answer.id and retry.answer_text == "second try"

    grade = TranslationGrade.model_validate(
        {
            "sentences": [
                {"n": 1, "learner_text": "ok", "verdict": "correct", "corrected": "ok", "explanation_ru": ""},
                {"n": 2, "learner_text": "bad", "verdict": "fixed", "corrected": "good", "explanation_ru": "Так надо."},
                {"n": 3, "learner_text": "", "verdict": "missing", "corrected": "ref", "explanation_ru": ""},
            ],
            "focus_ru": "Следи за формой.",
        }
    )
    graded = await practice.finish_translation_answer(answer.id, grade)
    assert graded.status == "graded" and graded.grade == grade
    assert await practice.open_translation("42") is None
    assert await practice.dispute(answer.id) is True
    assert await practice.dispute(999) is False

    # The corrected sentence is an error on the lesson's item; correct and fixed sentences are rated, missing is not.
    async with session_scope(sessions) as session:
        [error] = (await session.scalars(select(ErrorRow))).all()
        assert (error.kind, error.item_id, error.original, error.corrected) == ("text", item_id, "bad", "good")
        logs = (await session.scalars(select(ReviewLogRow).order_by(ReviewLogRow.id))).all()
        assert [(log.rating, log.source_ref) for log in logs] == [
            (GOOD, f"translation_answer:{answer.id}:1"),
            (AGAIN, f"translation_answer:{answer.id}:2"),
        ]
    card = await CardRepo(sessions, SCHEDULER).get(learner.id, item_id)
    assert card is not None and card.reviews == 2

    # Every sentence is evidence (missing ones too); the fixed one points at its error. The dispute is one more.
    evidence = await EvidenceRepo(sessions).since(learner.id, datetime.min.replace(tzinfo=UTC))
    assert [(e.kind, e.source_ref, e.topic_id, e.item_id, e.error_id, e.payload.get("verdict")) for e in evidence] == [
        ("translation_sentence", f"translation_answer:{answer.id}:1", "there_is_are", item_id, None, "correct"),
        ("translation_sentence", f"translation_answer:{answer.id}:2", "there_is_are", item_id, error.id, "fixed"),
        ("translation_sentence", f"translation_answer:{answer.id}:3", "there_is_are", item_id, None, "missing"),
        ("dispute", f"dispute:translation_answer:{answer.id}", "there_is_are", None, None, None),
    ]
    assert await practice.dispute(answer.id) is True  # a second press records nothing new
    assert len(await EvidenceRepo(sessions).since(learner.id, datetime.min.replace(tzinfo=UTC))) == 4


async def test_quiz_answers_are_evidence_once(sessions: SessionFactory, lesson: Lesson) -> None:
    practice, _, item_id = await _quiz_setup(sessions, lesson)
    learner = await LearnerRepo(sessions).get_or_create("42", "A2")
    await practice.record_poll_answer("p0", "42", [lesson.quiz[0].correct_option])
    await practice.record_poll_answer("p1", "42", wrong_option(lesson, 1))
    await practice.record_poll_answer("p1", "42", [lesson.quiz[1].correct_option])  # repeated: ignored

    evidence = await EvidenceRepo(sessions).since(learner.id, datetime.min.replace(tzinfo=UTC))
    async with session_scope(sessions) as session:
        [error] = (await session.scalars(select(ErrorRow))).all()
    assert [(e.kind, e.topic_id, e.item_id, e.error_id, e.payload["is_correct"]) for e in evidence] == [
        ("quiz_answer", "there_is_are", item_id, None, True),
        ("quiz_answer", "there_is_are", item_id, error.id, False),
    ]
    assert all(e.source_ref.startswith("quiz_answer:") for e in evidence)


async def test_a_word_of_feedback_is_evidence_recorded_once(sessions: SessionFactory) -> None:
    learner = await LearnerRepo(sessions).get_or_create("42", "A2")
    evidence = EvidenceRepo(sessions)
    at = datetime(2026, 11, 3, 12, 0, tzinfo=UTC)
    word: dict[str, Any] = {"topic_id": None, "payload": {"about": "quiz", "value": "hard"}, "at": at}

    assert await evidence.record(learner.id, "feedback", source_ref="feedback:quiz:1", **word) is True
    assert await evidence.record(learner.id, "feedback", source_ref="feedback:quiz:1", **word) is False
    await evidence.record(learner.id, "tutor_question", source_ref="tutor:1", topic_id=None, payload={}, at=at)

    [row] = await evidence.of_kind(learner.id, "feedback", at)
    assert (row.kind, row.payload["value"]) == ("feedback", "hard")
    assert await evidence.of_kind(learner.id, "feedback", at + timedelta(seconds=1)) == []
    assert await evidence.of_kind(learner.id + 1, "feedback", at) == []


async def test_daily_answers_are_counted_on_the_learners_own_calendar(sessions: SessionFactory) -> None:
    learner = await LearnerRepo(sessions).get_or_create("42", "A2")
    evidence = EvidenceRepo(sessions)
    late = datetime(2026, 11, 3, 22, 30, tzinfo=UTC)  # already the 4th in Moscow, still the 3rd in UTC

    async def answered(number: int, payload: dict[str, Any], at: datetime, kind: Any = "quiz_answer") -> None:
        await evidence.record(learner.id, kind, source_ref=f"a:{number}", topic_id=None, payload=payload, at=at)

    await answered(1, {"is_correct": True}, late)
    await answered(2, {"is_correct": False}, late)
    await answered(3, {"verdict": "correct"}, late + timedelta(hours=12), "translation_sentence")
    await answered(4, {"verdict": "missing"}, late, "translation_sentence")  # left out: not an answer
    await answered(5, {"question": "?"}, late, "tutor_question")  # not graded
    await answered(6, {"is_correct": True}, late - timedelta(days=30))  # before the window

    moscow = await evidence.daily_answers(learner.id, "Europe/Moscow", late - timedelta(days=1))
    utc = await evidence.daily_answers(learner.id, "UTC", late - timedelta(days=1))

    assert [(day.day, day.answers, day.correct) for day in moscow] == [(date(2026, 11, 4), 3, 2)]
    assert [(day.day, day.answers, day.correct) for day in utc] == [
        (date(2026, 11, 3), 2, 1),
        (date(2026, 11, 4), 1, 1),
    ]


async def test_erasing_a_learner_takes_everything_recorded_about_them(sessions: SessionFactory, lesson: Lesson) -> None:
    practice, _, _ = await _quiz_setup(sessions, lesson)
    # A wrong answer leaves a trace in most tables: the answer, an error, evidence, a card, its log, the ability.
    assert await practice.record_poll_answer("p0", "42", wrong_option(lesson, 0)) is not None
    learners = LearnerRepo(sessions)
    learner, other = await learners.get("42"), await learners.get_or_create("43", "A2")
    assert learner is not None
    at = datetime(2026, 11, 3, 6, 0, tzinfo=UTC)
    for owner in (learner, other):
        plan = DayPlan(learner_id=owner.id, plan_date=DAY, day_type="review_day", source="fallback", created_at=at)
        await PlanRepo(sessions).commit(plan, now=at)

    assert await learners.erase("42") is True
    assert await learners.erase("42") is False  # nobody left to erase

    async def rows(table: Any, *where: Any) -> int:
        async with session_scope(sessions) as session:
            return int(await session.scalar(select(func.count()).select_from(table).where(*where)) or 0)

    for table in Base.metadata.sorted_tables:
        if "learner_id" in table.c:
            assert await rows(table, table.c.learner_id == learner.id) == 0, table.name
    for name in ("lessons", "practice_deliveries", "quiz_polls", "review_logs"):  # what hung on their rows
        assert await rows(Base.metadata.tables[name]) == 0, name
    # What is shared names nobody and stays; another learner is untouched.
    assert await rows(ItemRow) == 1 and await rows(QuestionStatRow) == 1
    assert await rows(Base.metadata.tables["day_plans"]) == 1 and await learners.get("43") is not None


async def test_the_weekly_digest_is_claimed_once_per_sunday(sessions: SessionFactory) -> None:
    learners = LearnerRepo(sessions)
    learner = await learners.get_or_create("42", "A2")
    sunday = date(2026, 11, 8)

    assert await learners.claim_digest(learner.id, sunday) is True
    assert await learners.claim_digest(learner.id, sunday) is False
    assert await learners.claim_digest(learner.id, sunday - timedelta(days=7)) is False  # an older week, late
    assert await learners.claim_digest(learner.id, sunday + timedelta(days=7)) is True
    assert await learners.claim_digest(learner.id + 1, sunday) is False  # no such learner
    stored = await learners.get_by_id(learner.id)
    assert stored is not None and stored.digest_sent_on == sunday + timedelta(days=7)


async def test_invalid_citations_name_every_id_that_cannot_back_a_decision(sessions: SessionFactory) -> None:
    learner = await LearnerRepo(sessions).get_or_create("42", "A2")
    other = await LearnerRepo(sessions).get_or_create("43", "A2")
    at = datetime(2026, 11, 3, 9, 0, tzinfo=UTC)
    async with session_scope(sessions) as session:
        rows = [
            EvidenceRow(learner_id=learner.id, kind="probe", source_ref="r:ok", topic_id="articles", occurred_at=at),
            EvidenceRow(learner_id=learner.id, kind="probe", source_ref="r:t", topic_id="tenses", occurred_at=at),
            EvidenceRow(learner_id=other.id, kind="probe", source_ref="r:other", topic_id="articles", occurred_at=at),
            EvidenceRow(
                learner_id=learner.id,
                kind="probe",
                source_ref="r:gone",
                topic_id="articles",
                occurred_at=at,
                cancelled_at=at,
            ),
        ]
        session.add_all(rows)
        await session.flush()
        ok, other_topic, foreign, cancelled = (row.id for row in rows)
    repo = EvidenceRepo(sessions)

    assert await repo.invalid_citations(learner.id, []) == []
    assert await repo.invalid_citations(learner.id, [ok, other_topic]) == []
    assert await repo.invalid_citations(learner.id, [foreign, ok, cancelled, 99999]) == [foreign, cancelled, 99999]
    assert await repo.invalid_citations(learner.id, [ok, other_topic], topic_id="articles") == [other_topic]
    assert [e.id for e in await repo.since(learner.id, at - timedelta(seconds=1), topic_id="tenses")] == [other_topic]


async def test_learner_goal_and_interests_are_saved(sessions: SessionFactory) -> None:
    learners = LearnerRepo(sessions)
    created = await learners.get_or_create("42", "A2")
    assert (created.goal, created.interests) == (None, [])

    await learners.set_goal("42", "exam")
    updated = await learners.set_interests("42", ["футбол", "IT"])

    assert updated is not None and (updated.goal, updated.interests) == ("exam", ["футбол", "IT"])
    assert await learners.get("42") == updated
    assert await learners.set_goal("missing", "work") is None


async def test_a_day_plan_is_committed_once(sessions: SessionFactory) -> None:
    learner = await LearnerRepo(sessions).get_or_create("42", "A2")
    plans = PlanRepo(sessions)
    at = datetime(2026, 11, 2, 20, 0, tzinfo=UTC)
    first = DayPlan(
        learner_id=learner.id,
        plan_date=DAY,
        day_type="new_topic",
        step=StepChoice(topic_id="there_is_are", step_index=1),
        source="agent",
        created_at=at,
    )
    again = first.model_copy(update={"day_type": "review_day", "step": None, "source": "fallback"})

    committed = await plans.commit(first, trajectory=[{"tool": "snapshot"}], now=at)
    replayed = await plans.commit(again, now=at)

    assert committed.state == "committed" and committed.plan == first and committed.trajectory == [{"tool": "snapshot"}]
    assert replayed == committed and await plans.get(learner.id, DAY) == committed
    assert await plans.get(learner.id, DAY + timedelta(days=1)) is None


async def test_new_learner_gets_the_given_schedule(sessions: SessionFactory) -> None:
    learners = LearnerRepo(sessions)
    schedule = LearnerSchedule(timezone="Asia/Vladivostok", lesson_send_time=time(7, 30), quiz_delay_minutes=30)

    created = await learners.get_or_create("42", "A2", schedule)
    assert created.schedule == schedule
    assert (created.is_active, created.paused_at, created.curriculum_started_on) == (True, None, None)
    assert await learners.get_by_id(created.id) == created


async def test_only_started_unpaused_active_learners_are_listed(sessions: SessionFactory) -> None:
    learners = LearnerRepo(sessions)
    for chat_id in ("1", "2", "3", "4"):
        await learners.get_or_create(chat_id, "A2")
    for chat_id in ("2", "3", "4"):
        await learners.start_course(chat_id, DAY)
    await learners.set_paused("3", True)
    await learners.deactivate("4", "blocked")

    assert [learner.telegram_chat_id for learner in await learners.list_active()] == ["2"]

    await learners.set_paused("3", False)
    restarted = await learners.start_course("4", DAY + timedelta(days=5))
    assert restarted is not None and restarted.curriculum_started_on == DAY  # the first start is kept
    assert restarted.deactivated_reason is None
    assert [learner.telegram_chat_id for learner in await learners.list_active()] == ["2", "3", "4"]


async def test_set_schedule_and_pause_of_an_unknown_chat_return_none(sessions: SessionFactory) -> None:
    learners = LearnerRepo(sessions)
    assert await learners.set_schedule("404", LearnerSchedule()) is None
    assert await learners.set_paused("404", True) is None


async def test_lesson_states_come_without_payloads_in_one_query(sessions: SessionFactory, lesson: Lesson) -> None:
    learner = await LearnerRepo(sessions).get_or_create("42", "A2")
    lessons = LessonRepo(sessions)
    await lessons.record_sent(learner.id, DAY, lesson, [1], curriculum_version=1)
    await lessons.record_failed(
        learner.id, DAY + timedelta(days=1), topic_id="articles", cefr="A2", reason="x", curriculum_version=1
    )

    keys = [(learner.id, DAY), (learner.id, DAY + timedelta(days=1)), (learner.id, DAY + timedelta(days=2))]
    states = await lessons.states(keys)
    assert {key: state.status for key, state in states.items()} == {keys[0]: "sent", keys[1]: "failed"}
    assert states[keys[0]].sent_at is not None and await lessons.states([]) == {}


# --- shared lesson content -----------------------------------------------------------

STALE = timedelta(minutes=20)
AT = datetime(2026, 11, 3, 9, 0, tzinfo=UTC)


async def claim(contents: LessonContentRepo, owner: str, now: datetime, max_attempts: int = 3) -> tuple[str, int, int]:
    outcome, record = await contents.claim(
        "there_is_are", "A2", 1, "key", owner=owner, now=now, stale_after=STALE, max_attempts=max_attempts
    )
    return outcome, record.id, record.attempts


async def test_content_is_written_by_one_claimant_and_then_reused(sessions: SessionFactory, lesson: Lesson) -> None:
    contents = LessonContentRepo(sessions)
    outcome, content_id, attempts = await claim(contents, "a", AT)
    assert (outcome, attempts) == ("claimed", 1)
    assert (await claim(contents, "b", AT + timedelta(minutes=1)))[0] == "busy"

    ready = await contents.finish(content_id, lesson)
    assert (ready.status, ready.lesson, ready.generated_at is not None) == ("ready", lesson, True)
    assert (await claim(contents, "b", AT + timedelta(minutes=2)))[:2] == ("ready", content_id)


async def test_a_dead_claimants_content_is_taken_over(sessions: SessionFactory) -> None:
    contents = LessonContentRepo(sessions)
    await claim(contents, "dead", AT)
    outcome, _, attempts = await claim(contents, "alive", AT + STALE + timedelta(seconds=1))
    assert (outcome, attempts) == ("claimed", 2)


async def test_failed_content_cools_down_then_retries_until_exhausted(sessions: SessionFactory) -> None:
    contents = LessonContentRepo(sessions)
    _, content_id, _ = await claim(contents, "a", AT, max_attempts=2)
    failed = await contents.fail(content_id, "API down")
    assert (failed.status, failed.error) == ("failed", "API down")

    assert (await claim(contents, "b", AT + timedelta(minutes=5), max_attempts=2))[0] == "busy"  # cool-down
    assert (await claim(contents, "b", AT + STALE + timedelta(minutes=1), max_attempts=2))[0] == "claimed"
    await contents.fail(content_id, "API down again")
    assert (await claim(contents, "c", AT + 3 * STALE, max_attempts=2))[0] == "exhausted"
    assert await contents.unavailable_topics("A2", 1, "key", max_attempts=2) == {"there_is_are"}
    assert await contents.unavailable_topics("A2", 1, "other-key", max_attempts=2) == set()


async def test_a_run_that_never_reached_the_model_is_not_one_of_the_topics_attempts(sessions: SessionFactory) -> None:
    contents = LessonContentRepo(sessions)
    _, content_id, _ = await claim(contents, "a", AT, max_attempts=1)
    for round_ in range(1, 4):  # a day without the model: as many tries as it takes, none of them counted
        waited = await contents.fail(content_id, "LLMBudgetExceeded", attempted=False)
        assert (waited.status, waited.attempts) == ("failed", 0)
        assert (await claim(contents, "b", AT + round_ * STALE - timedelta(minutes=1), max_attempts=1))[0] == "busy"
        outcome, _, attempts = await claim(contents, "b", AT + round_ * STALE + timedelta(minutes=1), max_attempts=1)
        assert (outcome, attempts) == ("claimed", 1)
    assert await contents.unavailable_topics("A2", 1, "key", max_attempts=1) == set()

    await contents.fail(content_id, "the Critic rejected step 2")  # a real attempt, and the last one
    assert (await claim(contents, "c", AT + 9 * STALE, max_attempts=1))[0] == "exhausted"


async def test_a_late_failure_does_not_undo_finished_content(sessions: SessionFactory, lesson: Lesson) -> None:
    contents = LessonContentRepo(sessions)
    _, content_id, _ = await claim(contents, "a", AT)
    await contents.finish(content_id, lesson)
    assert (await contents.fail(content_id, "timeout")).status == "ready"


async def test_the_run_report_is_stored_with_failed_and_ready_content(sessions: SessionFactory, lesson: Lesson) -> None:
    contents = LessonContentRepo(sessions)
    _, content_id, _ = await claim(contents, "a", AT)
    failed_run = RunReport(
        outcome="failed", error="ReviewRejected: step 1", calls=9, stages=[StageReport(name="step 1")]
    )
    failed = await contents.fail(content_id, "ReviewRejected: step 1", run=failed_run)
    assert failed.run == failed_run

    await claim(contents, "b", AT + STALE + timedelta(minutes=1))
    ready_run = RunReport(outcome="ready", calls=20, cost_usd=0.31)
    ready = await contents.finish(content_id, lesson, run=ready_run)
    assert ready.run == ready_run
    assert (await contents.get(content_id)) == ready


async def test_sent_lesson_points_at_its_content(sessions: SessionFactory, lesson: Lesson) -> None:
    learner = await LearnerRepo(sessions).get_or_create("42", "A2")
    _, content_id, _ = await claim(LessonContentRepo(sessions), "a", AT)
    record = await LessonRepo(sessions).record_sent(
        learner.id, DAY, lesson, [1], curriculum_version=1, content_id=content_id
    )
    assert (record.content_id, record.lesson) == (content_id, lesson)


# --- delivering a day's lesson ---------------------------------------------------------------

NOW = datetime(2026, 11, 3, 9, 0, tzinfo=UTC)


async def claim_day(lessons: LessonRepo, learner_id: int, now: datetime, max_attempts: int = 3) -> tuple[str, Any]:
    return await lessons.claim(
        learner_id,
        DAY,
        topic_id="there_is_are",
        cefr="A2",
        curriculum_version=1,
        now=now,
        stale_after=timedelta(minutes=10),
        max_attempts=max_attempts,
    )


async def test_a_day_is_claimed_once_sent_in_chunks_and_then_done(sessions: SessionFactory, lesson: Lesson) -> None:
    learner = await LearnerRepo(sessions).get_or_create("42", "A2")
    lessons = LessonRepo(sessions)
    outcome, row = await claim_day(lessons, learner.id, NOW)
    assert (outcome, row.status, row.attempts) == ("claimed", "pending", 1)
    assert (await claim_day(lessons, learner.id, NOW + timedelta(minutes=1)))[0] == "busy"

    _, content_id, _ = await claim(LessonContentRepo(sessions), "a", AT)
    await lessons.start_sending(row.id, content_id, lesson)
    await lessons.add_message_id(row.id, 10)
    await lessons.add_message_id(row.id, 11)
    sent = await lessons.finish_sending(row.id)
    assert (sent.status, sent.telegram_message_ids, sent.content_id, sent.lesson) == (
        "sent",
        [10, 11],
        content_id,
        lesson,
    )
    assert (await claim_day(lessons, learner.id, NOW + timedelta(hours=1)))[0] == "done"


async def test_a_dead_senders_day_is_resumed_and_a_failed_one_retried_until_out_of_attempts(
    sessions: SessionFactory, lesson: Lesson
) -> None:
    learner = await LearnerRepo(sessions).get_or_create("42", "A2")
    lessons = LessonRepo(sessions)
    _, row = await claim_day(lessons, learner.id, NOW)
    _, content_id, _ = await claim(LessonContentRepo(sessions), "a", AT)
    await lessons.start_sending(row.id, content_id, lesson)
    await lessons.add_message_id(row.id, 10)

    outcome, resumed = await claim_day(lessons, learner.id, NOW + timedelta(minutes=11))
    assert (outcome, resumed.telegram_message_ids, resumed.attempts) == ("resume", [10], 2)

    failed = await lessons.fail(row.id, "telegram: Bad Gateway", final=False)
    assert (failed.status, failed.claimed_at) == ("failed", resumed.claimed_at)  # the backoff counts from here
    assert (await claim_day(lessons, learner.id, NOW + timedelta(minutes=20)))[0] == "claimed"
    assert (await claim_day(lessons, learner.id, NOW + timedelta(minutes=40)))[0] == "done"  # 3 attempts used
    [state] = (await lessons.states([(learner.id, DAY)])).values()
    assert state.status == "skipped"


async def test_a_released_day_does_not_count_an_attempt(sessions: SessionFactory) -> None:
    learner = await LearnerRepo(sessions).get_or_create("42", "A2")
    lessons = LessonRepo(sessions)
    _, row = await claim_day(lessons, learner.id, NOW)
    await lessons.release(row.id)
    [state] = (await lessons.states([(learner.id, DAY)])).values()
    assert (state.status, state.claimed_at, state.attempts) == ("pending", None, 0)
    outcome, again = await claim_day(lessons, learner.id, NOW + timedelta(minutes=1))
    assert (outcome, again.attempts) == ("claimed", 1)


async def test_unfinished_past_days_are_closed(sessions: SessionFactory) -> None:
    learner = await LearnerRepo(sessions).get_or_create("42", "A2")
    lessons = LessonRepo(sessions)
    await claim_day(lessons, learner.id, NOW)
    assert await lessons.close_past(DAY) == 0
    assert await lessons.close_past(DAY + timedelta(days=1)) == 1
    [state] = (await lessons.states([(learner.id, DAY)])).values()
    assert state.status == "skipped"


async def test_delivered_days_are_the_days_something_went_out(sessions: SessionFactory, lesson: Lesson) -> None:
    learner = await LearnerRepo(sessions).get_or_create("42", "A2")
    lessons = LessonRepo(sessions)

    def ago(days: int) -> date:
        return DAY - timedelta(days=days)

    async def practice_day(day: date, day_type: str) -> None:
        await lessons.record_practice_day(learner.id, day, day_type=day_type, cefr="A2", curriculum_version=1)

    await lessons.record_sent(learner.id, ago(9), lesson, [1], curriculum_version=1)
    await practice_day(ago(8), "review_day")
    await practice_day(ago(3), "paused")  # the marker of a pause is no delivery
    await lessons.record_failed(
        learner.id, ago(2), topic_id="there_is_are", cefr="A2", reason="boom", curriculum_version=1
    )
    await practice_day(ago(1), "light_day")
    await lessons.record_sent(learner.id, DAY, lesson, [2], curriculum_version=1)  # not before DAY

    days = await lessons.delivered_days(learner.id, DAY)

    assert [(day.day, day.kind) for day in days] == [(ago(9), "step"), (ago(8), "review_day"), (ago(1), "light_day")]
    assert [day.day for day in await lessons.delivered_days(learner.id, DAY, limit=2)] == [ago(8), ago(1)]
    assert await lessons.delivered_days(learner.id + 1, DAY) == []


async def test_grading_attempts_are_counted_and_stale_ones_found(sessions: SessionFactory, lesson: Lesson) -> None:
    practice, lesson_id, _ = await _quiz_setup(sessions, lesson)
    delivery = await practice.claim_delivery(lesson_id, "translation", 3)
    assert delivery is not None
    await practice.mark_sent(delivery.id, [20])
    learner = await LearnerRepo(sessions).get("42")
    assert learner is not None
    answer = await practice.start_translation_answer(delivery.id, learner.id, "my answer")
    assert answer is not None
    assert await practice.delivered_kinds([lesson_id]) == {lesson_id: {"quiz", "translation"}}

    task = await practice.begin_grading(answer.id, NOW)
    assert task is not None and task.answer.grading_attempts == 1 and task.telegram_chat_id == "42"
    assert await practice.stale_gradings(NOW) == []
    assert await practice.stale_gradings(NOW + timedelta(minutes=1)) == [(answer.id, 1)]
    assert await practice.delivered_kinds([1_000_000]) == {}

    await practice.fail_translation_answer(answer.id, "x")
    assert await practice.begin_grading(answer.id, NOW) is None  # not pending any more


# --- topic steps (0007) -------------------------------------------------------------


def _topic_draft(topic_id: str, slug: str, sources: Any) -> ItemDraft:
    return ItemDraft(
        key=f"{topic_id}:{slug}",
        topic_id=topic_id,
        cefr="A2",
        form="x",
        function_ru="x",
        explanation_ru="x",
        sources=sources,
    )


async def test_sent_steps_and_taught_step_on_legacy_rows(sessions: SessionFactory, lesson: Lesson) -> None:
    learner = await LearnerRepo(sessions).get_or_create("42", "A2")
    lessons = LessonRepo(sessions)
    await lessons.record_sent(learner.id, DAY, lesson, [1], curriculum_version=1)
    await lessons.record_sent(learner.id, DAY + timedelta(days=1), lesson, [2], curriculum_version=1)

    steps = await lessons.sent_steps(learner.id, "A2")
    assert [(s.step_index, s.step_count, s.step_slug, s.variant) for s in steps] == [
        (1, 1, "core", "main"),
        (1, 1, "core", "main"),
    ]
    assert steps[0].item_key == "there_is_are:core"

    taught = await lessons.taught_step(learner.id, "there_is_are:core")
    assert taught is not None and taught.lesson_date == DAY + timedelta(days=1)  # latest main row
    assert await lessons.taught_step(learner.id, "there_is_are:missing") is None


async def test_memory_lists_every_card_with_its_item_due_date_and_recall(
    sessions: SessionFactory, lesson: Lesson
) -> None:
    learner = await LearnerRepo(sessions).get_or_create("42", "A2")
    other = await LearnerRepo(sessions).get_or_create("43", "A2")
    items, cards = ItemRepo(sessions), CardRepo(sessions, SCHEDULER)
    now = datetime(2026, 11, 3, 9, 0, tzinfo=UTC)
    overdue = (await items.get_or_create(_topic_draft("there_is_are", "core", lesson.sources)))[0]
    fresh = (await items.get_or_create(_topic_draft("present_simple", "s1", lesson.sources)))[0]
    await cards.review(learner.id, overdue.id, AGAIN, now - timedelta(days=9), source="quiz", source_ref="a")
    await cards.review(learner.id, fresh.id, GOOD, now, source="quiz", source_ref="b")
    await cards.review(other.id, fresh.id, GOOD, now, source="quiz", source_ref="c")

    memory = {card.item_key: card for card in await cards.memory(learner.id, now)}

    assert set(memory) == {"there_is_are:core", "present_simple:s1"}
    assert memory["there_is_are:core"].topic_id == "there_is_are"
    assert memory["there_is_are:core"].due_at < now <= memory["present_simple:s1"].due_at
    assert memory["there_is_are:core"].retrievability < memory["present_simple:s1"].retrievability


async def test_wrong_quiz_items_and_their_errors(sessions: SessionFactory, lesson: Lesson) -> None:
    practice, lesson_id, item_id = await _quiz_setup(sessions, lesson)
    learner = await LearnerRepo(sessions).get_or_create("42", "A2")
    assert await practice.wrong_quiz_items(lesson_id) == set()

    await practice.record_poll_answer("p0", "42", [lesson.quiz[0].correct_option])
    await practice.record_poll_answer("p1", "42", wrong_option(lesson, 1))

    assert await practice.wrong_quiz_items(lesson_id) == {item_id}
    [error] = await practice.errors_for_items(learner.id, [item_id])
    assert error.item_id == item_id and error.kind == "quiz"
    assert await practice.errors_for_items(learner.id, []) == []


async def test_asked_collects_the_questions_and_sentences_of_recent_blocks(
    sessions: SessionFactory, lesson: Lesson
) -> None:
    learner = await LearnerRepo(sessions).get_or_create("42", "A2")
    record = await LessonRepo(sessions).record_sent(learner.id, DAY, lesson, [1], curriculum_version=1)
    practice = PracticeRepo(sessions, SCHEDULER)
    quiz = PracticeBlock(
        kind="quiz",
        questions=[AssembledQuestion(question=lesson.quiz[0], item_id=None, item_key="t:a", source="today")],
    )
    translation = PracticeBlock(
        kind="translation",
        sentences=[
            AssembledSentence(task=lesson.translation[0], item_id=None, item_key="t:b", title_en="t", source="review")
        ],
    )
    await practice.claim_delivery(record.id, "quiz", 1, payload=quiz.model_dump(mode="json"))
    await practice.claim_delivery(record.id, "translation", 1, payload=translation.model_dump(mode="json"))

    asked = await practice.asked(learner.id, datetime.now(UTC) - timedelta(days=1))
    assert asked.questions == {"t:a": {lesson.quiz[0].question}}
    assert asked.sentences == {"t:b": {lesson.translation[0].ru}}
    assert await practice.asked(learner.id, datetime.now(UTC) + timedelta(minutes=1)) == AskedHistory()


async def test_item_accuracy_counts_checks_correct_and_days(sessions: SessionFactory, lesson: Lesson) -> None:
    learner = await LearnerRepo(sessions).get_or_create("42", "A2")
    items, cards = ItemRepo(sessions), CardRepo(sessions, SCHEDULER)
    item_id = (await items.get_or_create(_topic_draft("there_is_are", "core", lesson.sources)))[0].id
    day1 = datetime(2026, 11, 1, 9, 0, tzinfo=UTC)
    await cards.review(learner.id, item_id, GOOD, day1, source="quiz", source_ref="q1")
    await cards.review(learner.id, item_id, AGAIN, day1 + timedelta(days=2), source="quiz", source_ref="q2")

    accuracy = await cards.item_accuracy(learner.id, [item_id])
    assert item_id in accuracy
    assert (accuracy[item_id].checks, accuracy[item_id].correct, accuracy[item_id].days) == (2, 1, 2)
    assert await cards.item_accuracy(learner.id, []) == {}


async def test_cards_for_items_returns_only_requested(sessions: SessionFactory, lesson: Lesson) -> None:
    learner = await LearnerRepo(sessions).get_or_create("42", "A2")
    items, cards = ItemRepo(sessions), CardRepo(sessions, SCHEDULER)
    now = datetime(2026, 11, 3, 9, 0, tzinfo=UTC)
    wanted = (await items.get_or_create(_topic_draft("there_is_are", "core", lesson.sources)))[0].id
    other = (await items.get_or_create(_topic_draft("present_simple", "s1", lesson.sources)))[0].id
    await cards.review(learner.id, wanted, GOOD, now, source="quiz", source_ref="w")
    await cards.review(learner.id, other, GOOD, now, source="quiz", source_ref="o")

    assert [card.item_id for card in await cards.for_items(learner.id, [wanted])] == [wanted]
    assert await cards.for_items(learner.id, []) == []


async def test_content_get_and_claim_delivery_payload(sessions: SessionFactory, lesson: Lesson) -> None:
    learner = await LearnerRepo(sessions).get_or_create("42", "A2")
    contents = LessonContentRepo(sessions)
    now = datetime(2026, 11, 3, 9, 0, tzinfo=UTC)
    _, record = await contents.claim(
        "there_is_are", "A2", 1, "k", owner="w", now=now, stale_after=timedelta(minutes=10), max_attempts=5
    )
    finished = await contents.finish(record.id, lesson)
    assert await contents.get(finished.id) == finished
    assert await contents.get(10_000) is None

    lesson_row = await LessonRepo(sessions).record_sent(learner.id, DAY, lesson, [1], curriculum_version=1)
    practice = PracticeRepo(sessions, SCHEDULER)
    delivery = await practice.claim_delivery(lesson_row.id, "quiz", 4, payload={"source": "test"})
    assert delivery is not None and delivery.payload == {"source": "test"}


async def test_an_exam_answer_is_evidence_and_moves_the_ability(sessions: SessionFactory, lesson: Lesson) -> None:
    _, _, item_id = await _quiz_setup(sessions, lesson)
    learner = await LearnerRepo(sessions).get_or_create("42", "A2")
    question = lesson.quiz[0]
    key = question_key("there_is_are:core", question.question)
    pool = [
        PoolQuestion(
            question_key=key,
            topic_id="there_is_are",
            item_id=item_id,
            item_key="there_is_are:core",
            difficulty=-1.0,
            question=question,
        )
    ]
    exams = ExamRepo(sessions)
    exam = await exams.create(learner.id, DAY, ["there_is_are"], 0.0, pool)
    assert exam is not None and await exams.create(learner.id, DAY, ["there_is_are"], 0.0, pool) is None
    await exams.add_poll(exam.id, "exam-poll-1", key)
    assert await exams.has_open_poll(exam.id)

    assert await exams.record_answer("exam-poll-1", "43", [question.correct_option]) is None  # another chat
    assert await exams.record_answer("exam-poll-1", "42", [question.correct_option]) == exam.id
    assert await exams.record_answer("exam-poll-1", "42", [question.correct_option]) is None  # answered once

    stored = await exams.get(exam.id)
    assert stored is not None and [(a.question_key, a.correct) for a in stored.answers] == [(key, True)]
    assert not await exams.has_open_poll(exam.id)
    [evidence] = await EvidenceRepo(sessions).since(learner.id, datetime.min.replace(tzinfo=UTC))
    assert evidence.kind == "exam_answer" and evidence.payload["question_key"] == key and "elo" in evidence.payload
    assert await EvidenceRepo(sessions).question_keys(learner.id) == {key}
    assert await exams.last_exam_on(learner.id) == DAY
    # A placement test examines nothing: its topics stay open to a checkpoint exam.
    await exams.create(learner.id, DAY, ["have_got"], 0.0, pool, kind="placement")
    assert await exams.examined_topics(learner.id) == {"there_is_are"}
    of_day = await exams.of_day(learner.id, DAY)
    assert of_day is not None and (of_day.id, of_day.kind) == (exam.id, "exam")
    assert await exams.of_day(learner.id, DAY + timedelta(days=1)) is None
    assert await exams.examined_topics(learner.id + 1) == set()
