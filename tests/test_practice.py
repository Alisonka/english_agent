from __future__ import annotations

import random
from datetime import date, datetime, time
from typing import Any, cast
from zoneinfo import ZoneInfo

import pytest
from aiogram.methods import SendMessage, SendPoll

from english_agent.config import Settings
from english_agent.jobs.planner import plan_tick
from english_agent.knowledge import question_key
from english_agent.models.exercise import BankExercise
from english_agent.models.knowledge import LearnerAbility, QuestionStat
from english_agent.models.lesson import Lesson
from english_agent.models.plan import DayPlan, PracticeDirective
from english_agent.models.practice import QuizQuestion
from english_agent.models.storage import (
    LearnerRecord,
    LessonRecord,
    PracticeBlock,
    PracticeDeliveryRecord,
    PracticeKind,
)
from english_agent.pipeline import Runtime
from english_agent.practice import _chances, deliver_practice_to, due_practice, shuffle_options
from english_agent.practice_select import bank_from_lesson
from english_agent.storage import Stores
from english_agent.telegram.sender import Sender
from fakes import FakeKnowledge, fake_items, fake_practice, fake_stores
from telegram_fake import FakeTelegram, blocked_by, fake_sender

MOSCOW = ZoneInfo("Europe/Moscow")
DAY = date(2026, 11, 6)
LESSON_AT = datetime(2026, 11, 6, 9, 0, tzinfo=MOSCOW)


def settings() -> Settings:
    return Settings(_env_file=None, telegram_chat_id="42", timezone="Europe/Moscow")


def learner(**changes: Any) -> LearnerRecord:
    """A Moscow learner on the default schedule: quiz an hour after the lesson, translation at 18:00."""
    return LearnerRecord.model_validate(
        {
            "id": 1,
            "telegram_chat_id": "42",
            "cefr": "A2",
            "created_at": LESSON_AT,
            "updated_at": LESSON_AT,
            "curriculum_started_on": DAY,
            **changes,
        }
    )


def at(hour: int, minute: int = 0) -> datetime:
    return datetime.combine(DAY, time(hour, minute), tzinfo=MOSCOW)


def sent_lesson(lesson: Lesson, sent_at: datetime = LESSON_AT) -> LessonRecord:
    return LessonRecord(
        id=1,
        learner_id=1,
        lesson_date=DAY,
        topic_id=lesson.topic_id,
        cefr=lesson.cefr,
        curriculum_version=1,
        schema_version=3,
        status="sent",
        payload=lesson.model_dump(mode="json"),
        payload_kind="lesson",
        error=None,
        telegram_message_ids=[1],
        created_at=sent_at,
        sent_at=sent_at,
    )


def delivery(kind: str, sent_at: datetime) -> PracticeDeliveryRecord:
    return PracticeDeliveryRecord.model_validate(
        {
            "id": 1,
            "lesson_id": 1,
            "kind": kind,
            "item_count": 3,
            "claimed_at": sent_at,
            "sent_at": sent_at,
            "telegram_message_ids": [],
            "completed_at": None,
        }
    )


# --- when is what due ---------------------------------------------------------


def test_quiz_is_due_an_hour_after_the_lesson(lesson: Lesson) -> None:
    record = sent_lesson(lesson)
    assert due_practice(learner(), settings(), record, None, None, at(9, 59)) is None
    assert due_practice(learner(), settings(), record, None, None, at(10, 0)) == "quiz"


def test_translation_waits_for_evening_and_for_the_quiz(lesson: Lesson) -> None:
    record = sent_lesson(lesson)
    quiz = delivery("quiz", at(10))
    assert due_practice(learner(), settings(), record, quiz, None, at(17, 55)) is None
    assert due_practice(learner(), settings(), record, quiz, None, at(18, 0)) == "translation"
    assert due_practice(learner(), settings(), record, quiz, delivery("translation", at(18)), at(18, 5)) is None


def test_late_lesson_shifts_the_whole_chain(lesson: Lesson) -> None:
    record = sent_lesson(lesson, sent_at=at(17, 30))
    assert due_practice(learner(), settings(), record, None, None, at(18, 0)) is None
    assert due_practice(learner(), settings(), record, None, None, at(18, 30)) == "quiz"
    quiz = delivery("quiz", at(18, 30))
    assert due_practice(learner(), settings(), record, quiz, None, at(19, 0)) is None
    assert due_practice(learner(), settings(), record, quiz, None, at(19, 30)) == "translation"


def test_nothing_is_sent_after_the_cutoff(lesson: Lesson) -> None:
    record = sent_lesson(lesson, sent_at=at(21, 0))
    assert due_practice(learner(), settings(), record, None, None, at(22, 0)) is None


def test_learners_own_schedule_decides(lesson: Lesson) -> None:
    record = sent_lesson(lesson)
    vladivostok = learner(timezone="Asia/Vladivostok", quiz_delay_minutes=30, translation_send_time=time(20, 0))
    # 09:30 Moscow is 16:30 in Vladivostok: the quiz is due after 30 minutes, the translation at 20:00 there.
    assert due_practice(vladivostok, settings(), record, None, None, at(9, 30)) == "quiz"
    quiz = delivery("quiz", at(9, 30))
    assert due_practice(vladivostok, settings(), record, quiz, None, at(12, 30)) is None  # 19:30 there
    assert due_practice(vladivostok, settings(), record, quiz, None, at(13, 0)) == "translation"


def test_lesson_without_practice_gets_none(lesson: Lesson) -> None:
    record = sent_lesson(lesson.model_copy(update={"quiz": [], "translation": []}))
    assert due_practice(learner(), settings(), record, None, None, at(12)) is None


def test_shuffle_keeps_the_correct_answer(lesson: Lesson) -> None:
    original = lesson.quiz[0]
    for seed in range(20):
        shuffled = shuffle_options(original, random.Random(seed))
        assert sorted(shuffled.options) == sorted(original.options)
        assert shuffled.options[shuffled.correct_option] == original.options[original.correct_option]


# --- sending --------------------------------------------------------------------


async def deliver_due_practice(
    sender: Sender, settings: Settings, stores: Stores, now: datetime, *, rng: random.Random | None = None
) -> list[tuple[str, PracticeKind]]:
    """One scheduler tick: every learner it finds due gets what their `deliver_practice` job runs."""
    sent: list[tuple[str, PracticeKind]] = []
    for learner_id, day in (await plan_tick(Runtime(settings, stores, sender), now)).practice:
        learner = await stores.learners.get_by_id(learner_id)
        assert learner is not None
        kind = await deliver_practice_to(sender, settings, stores, learner, day, now, rng)
        if kind is not None:
            sent.append((learner.telegram_chat_id, kind))
    return sent


@pytest.fixture
async def stores(lesson: Lesson) -> Stores:
    stores, learners, lessons = fake_stores()
    student = learners.started("42", DAY)
    record = await lessons.record_sent(student.id, DAY, lesson, [1], curriculum_version=1)
    lessons.rows[(student.id, DAY)] = record.model_copy(update={"sent_at": LESSON_AT})
    return stores


async def test_quiz_is_sent_once_and_recorded(stores: Stores, lesson: Lesson) -> None:
    telegram = FakeTelegram()
    sender = fake_sender(telegram)
    now = at(11)

    assert await deliver_due_practice(sender, settings(), stores, now, rng=random.Random(1)) == [("42", "quiz")]
    assert await deliver_due_practice(sender, settings(), stores, now) == []  # already claimed

    assert [type(call) for call in telegram.calls] == [SendMessage, SendPoll, SendPoll, SendPoll]
    poll = telegram.of(SendPoll)[0]
    assert poll.type == "quiz" and poll.is_anonymous is False and poll.explanation_parse_mode is None
    practice = fake_practice(stores)
    assert len(practice.polls) == 3
    stored = practice.polls["poll-2"].question
    assert [option.text for option in poll.options] == stored.options
    assert poll.correct_option_ids == [stored.correct_option]
    [sent] = practice.deliveries.values()
    assert sent.sent_at is not None and sent.telegram_message_ids == [1, 2, 3, 4]
    # Every poll rates the lesson's core item, created on the spot if the lesson predates items.
    item = fake_items(stores).by_key.get(f"{lesson.topic_id}:core")
    assert item is not None and item.source_lesson_id == 1
    assert {p.item_id for p in practice.polls.values()} == {item.id}


async def test_translation_is_sent_with_force_reply(stores: Stores, lesson: Lesson) -> None:
    practice = fake_practice(stores)
    quiz = await practice.claim_delivery(1, "quiz", 3)
    assert quiz is not None
    await practice.mark_sent(quiz.id, [2])
    practice.deliveries[quiz.id] = practice.deliveries[quiz.id].model_copy(update={"sent_at": at(10)})
    telegram = FakeTelegram()

    assert await deliver_due_practice(fake_sender(telegram), settings(), stores, at(18, 0)) == [("42", "translation")]

    [message] = telegram.of(SendMessage)
    assert lesson.translation[0].ru in message.text
    assert message.reply_markup.force_reply is True


async def test_paused_learner_gets_no_practice(stores: Stores) -> None:
    await stores.learners.set_paused("42", True)
    telegram = FakeTelegram()
    assert await deliver_due_practice(fake_sender(telegram), settings(), stores, at(11)) == []
    assert telegram.calls == []


async def test_blocked_chat_is_deactivated_and_others_still_get_their_quiz(lesson: Lesson) -> None:
    stores, learners, lessons = fake_stores()
    for chat_id in ("42", "43"):
        student = learners.started(chat_id, DAY)
        record = await lessons.record_sent(student.id, DAY, lesson, [1], curriculum_version=1)
        lessons.rows[(student.id, DAY)] = record.model_copy(update={"sent_at": LESSON_AT})

    sender = fake_sender(FakeTelegram(fail=blocked_by("42")))
    assert await deliver_due_practice(sender, settings(), stores, at(11)) == [("43", "quiz")]
    blocked = learners.by_chat["42"]
    assert (blocked.is_active, blocked.deactivated_reason) == (False, "blocked")


def rated(item_key: str, text: str, difficulty: float) -> QuestionStat:
    """A bank question calibrated at `difficulty`."""
    return QuestionStat(
        question_key=question_key(item_key, text),
        item_id=1,
        topic_id="there_is_are",
        kind="quiz",
        difficulty=difficulty,
        prior=difficulty,
        prior_source="critic",
        answers=9,
    )


async def test_a_questions_chance_comes_from_the_learners_ability_and_its_difficulty(
    stores: Stores, lesson: Lesson
) -> None:
    knowledge = cast(FakeKnowledge, stores.knowledge)
    bank = bank_from_lesson(lesson, "there_is_are:core", 1)
    easy, unrated, hard = bank.questions[:3]
    for tagged, difficulty in ((easy, -2.0), (hard, 1.0)):
        stat = rated(tagged.item_key, tagged.question.question, difficulty)
        knowledge.stats[stat.question_key] = stat

    chance = await _chances(stores, learner(), [bank])
    assert chance(easy) > chance(unrated) > chance(hard)  # an unrated question starts at its topic's level
    assert chance(easy) == pytest.approx(0.82, abs=0.01)  # a new A2 learner on an easy A2 question

    knowledge.abilities[1] = LearnerAbility(overall=2.0, answers=30)
    abler = await _chances(stores, learner(), [bank])
    assert abler(hard) > chance(hard) and abler(hard) == pytest.approx(0.73, abs=0.01)


@pytest.mark.parametrize(("ability", "first_two"), [(None, {-3.0, -0.5}), (3.5, {-0.5, 2.0})])
async def test_the_quiz_asks_what_suits_the_learner(
    stores: Stores, lesson: Lesson, ability: float | None, first_two: set[float]
) -> None:
    """Of today's bank a new learner first gets the two easiest questions, a strong one the two hardest."""
    knowledge = cast(FakeKnowledge, stores.knowledge)
    difficulty = dict(zip((q.question for q in lesson.quiz), (-3.0, -0.5, 2.0), strict=True))
    for text, level in difficulty.items():
        stat = rated("there_is_are:core", text, level)
        knowledge.stats[stat.question_key] = stat
    if ability is not None:
        knowledge.abilities[1] = LearnerAbility(overall=ability, answers=40)

    for seed in range(4):  # the choice does not hang on the shuffle
        fake_practice(stores).deliveries.clear()
        await deliver_due_practice(fake_sender(FakeTelegram()), settings(), stores, at(10, 5), rng=random.Random(seed))
        [quiz] = fake_practice(stores).deliveries.values()
        block = PracticeBlock.model_validate(quiz.payload)
        assert {difficulty[q.question.question] for q in block.questions[:2]} == first_two


async def test_the_plans_probe_questions_join_the_quiz(stores: Stores, lesson: Lesson) -> None:
    student = await stores.learners.get("42")
    assert student is not None
    learner_id = student.id
    probe = QuizQuestion(
        kind="gap_fill",
        question="There ___ two cats in the garden.",
        options=["is", "are", "be"],
        correct_option=1,
        explanation_ru="Два кота: множественное число, are.",
    )
    exercise = BankExercise(
        question_key="there_is_are:core:abc",
        item_id=None,
        item_key="there_is_are:core",
        topic_id="there_is_are",
        kind="probe",
        question=probe,
        learner_id=None,
        created_at=LESSON_AT,
    )
    await stores.exercises.save([exercise], {})
    plan = DayPlan(
        learner_id=learner_id,
        plan_date=DAY,
        day_type="review_day",
        practice=PracticeDirective(probe_question_keys=["there_is_are:core:abc", "unknown:key"]),
        source="agent",
        created_at=LESSON_AT,
    )
    await stores.plans.commit(plan, now=LESSON_AT)
    telegram = FakeTelegram()

    await deliver_due_practice(fake_sender(telegram), settings(), stores, at(11), rng=random.Random(1))

    polls = telegram.of(SendPoll)
    assert len(polls) == 4 and polls[-1].question == probe.question  # today's three stay, the probe joins
    [block] = [PracticeBlock.model_validate(d.payload) for d in fake_practice(stores).deliveries.values()]
    assert block.questions[-1].reason == "probe"
