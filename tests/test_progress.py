"""Where a learner stands: the counting, the message, and the digest that is sent once."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from aiogram.methods import SendMessage

from conftest import topic_content_payload
from english_agent.models.progress import Progress, WeekAnswers
from english_agent.models.storage import DayAnswers, ItemDraft, LearnerRecord
from english_agent.models.topic import TopicContent
from english_agent.progress import learner_progress, send_digest, streak, week_ending
from english_agent.srs import GOOD
from english_agent.storage import Stores
from english_agent.telegram.render import NO_PROGRESS_YET, render_progress
from fakes import FakeEvidence, FakeKnowledge, FakeLearners, fake_items, fake_stores
from telegram_fake import FakeTelegram, blocked_by, fake_sender

SUNDAY = date(2026, 11, 8)
NOW = datetime(2026, 11, 8, 17, 0, tzinfo=UTC)  # 20:00 in Moscow


def ago(days: int) -> date:
    return SUNDAY - timedelta(days=days)


def test_a_streak_is_the_run_of_days_with_an_answer_up_to_today() -> None:
    assert streak(set(), SUNDAY) == 0
    assert streak({SUNDAY, ago(1), ago(2), ago(4)}, SUNDAY) == 3
    assert streak({ago(1), ago(2)}, SUNDAY) == 2  # today is still open: yesterday's run stands
    assert streak({ago(2), ago(3)}, SUNDAY) == 0  # a day was missed


def test_a_week_is_the_seven_days_up_to_its_last() -> None:
    days = {day: DayAnswers(day=day, answers=4, correct=3) for day in (SUNDAY, ago(6), ago(7), ago(13), ago(14))}
    assert week_ending(days, SUNDAY) == WeekAnswers(answers=8, correct=6, days=2)
    assert week_ending(days, ago(7)) == WeekAnswers(answers=8, correct=6, days=2)
    assert week_ending({}, SUNDAY).accuracy is None


def test_the_message_says_only_what_there_is_to_say() -> None:
    assert render_progress(Progress(cefr="A2", topics_total=58, topics_done=0, topics_known=0)) == NO_PROGRESS_YET
    full = Progress(
        cefr="A2",
        topics_total=58,
        topics_done=29,
        topics_known=21,
        current="Артикли <a/an> (шаг 2 из 3)",
        streak=5,
        week=WeekAnswers(answers=31, correct=26, days=6),
        week_before=WeekAnswers(answers=25, correct=19, days=5),
        cards=12,
        due=3,
        focus=["Пропускаешь -s: He go"],
    )
    text = render_progress(full)
    assert text.startswith("📊 <b>Твой прогресс</b> · уровень A2")
    assert "Курс: ▰▰▰▰▰▱▱▱▱▱ 29 из 58 тем" in text
    assert "Сейчас: Артикли &lt;a/an&gt; (шаг 2 из 3)" in text  # what the course wrote is escaped
    assert "Уверенно знаешь: 21 тему" in text and "🔥 Серия: 5 дней подряд" in text
    assert "За 7 дней: 31 ответ, верных 84% (неделей раньше — 76%)" in text
    assert "На повторении: 12 элементов, из них пора повторить: 3" in text
    assert text.endswith("Над чем работаем:\n• Пропускаешь -s: He go")
    weekly = render_progress(full, weekly=True)
    assert weekly.startswith("📅 <b>Итоги недели</b>") and weekly.endswith("/progress")
    quiet = render_progress(Progress(cefr="B1", topics_total=61, topics_done=1, topics_known=0, cards=1))
    assert "1 из 61 темы" in quiet and "За 7 дней ответов не было." in quiet and "Серия" not in quiet
    assert "На повторении: 1 элемент" in quiet and "Над чем работаем" not in quiet


async def a_week_of_study() -> tuple[Stores, LearnerRecord]:
    """A learner two steps into the course, with a card and answers on three of the last eight days."""
    stores, learners, lessons = fake_stores()
    learner = learners.started("42", ago(8))
    content = TopicContent.model_validate(topic_content_payload("be_present"))
    for number, day in enumerate((ago(8), ago(1)), start=1):
        await lessons.record_sent(learner.id, day, content.step(number, "main"), [number], curriculum_version=1)
    next_topic = TopicContent.model_validate(topic_content_payload("have_got"))
    first = await lessons.record_sent(learner.id, SUNDAY, next_topic.step(1, "main"), [3], curriculum_version=1)
    item, _ = await fake_items(stores).get_or_create(_draft("be_present:singular"), source_lesson_id=first.id)
    await stores.cards.review(learner.id, item.id, GOOD, NOW - timedelta(days=3), source="quiz", source_ref="q:1")
    evidence = stores.evidence
    assert isinstance(evidence, FakeEvidence)

    async def answered(day: date, *marks: bool) -> None:
        at = datetime(day.year, day.month, day.day, 12, 0, tzinfo=UTC)
        for number, mark in enumerate(marks):
            ref = f"quiz_answer:{day.isoformat()}:{number}"
            await evidence.record(
                learner.id, "quiz_answer", source_ref=ref, topic_id=None, payload={"is_correct": mark}, at=at
            )

    await answered(ago(8), True, False)  # the week before
    await answered(ago(1), True, True, False)
    await answered(SUNDAY, True)
    knowledge = stores.knowledge
    assert isinstance(knowledge, FakeKnowledge)
    knowledge.known[learner.id] = {"be_present", "some_b1_topic"}
    return stores, learner


def _draft(key: str) -> ItemDraft:
    return ItemDraft(
        key=key,
        topic_id=key.partition(":")[0],
        cefr="A2",
        form="form",
        function_ru="функция",
        explanation_ru="объяснение",
        sources=[{"title": "Source", "url": "https://englex.ru/x", "accessed_at": "2026-11-01"}],
    )


async def test_progress_is_counted_from_what_the_learner_was_sent_and_answered() -> None:
    stores, learner = await a_week_of_study()

    progress = await learner_progress(stores, learner, NOW)

    assert (progress.topics_done, progress.topics_known) == (1, 1)  # a known topic of another level is not counted
    assert progress.current is not None and progress.current.endswith("(шаг 1 из 2)")
    assert progress.streak == 2
    assert progress.week == WeekAnswers(answers=4, correct=3, days=2)
    assert progress.week_before == WeekAnswers(answers=2, correct=1, days=1)
    assert (progress.cards, progress.due) == (1, 1)


async def test_the_digest_goes_out_once_a_week_and_only_to_a_learner_who_answered() -> None:
    stores, learner = await a_week_of_study()
    telegram = FakeTelegram()
    sender = fake_sender(telegram)

    assert await send_digest(stores, sender, learner, SUNDAY, NOW) is True
    assert await send_digest(stores, sender, learner, SUNDAY, NOW) is False  # a job delivered twice

    [message] = telegram.of(SendMessage)
    assert message.text.startswith("📅 <b>Итоги недели</b>")
    learners = stores.learners
    assert isinstance(learners, FakeLearners)
    silent = learners.started("43", ago(8))
    assert await send_digest(stores, sender, silent, SUNDAY, NOW) is False  # nothing answered: nothing to sum up
    assert len(telegram.of(SendMessage)) == 1
    assert (await learners.get_by_id(silent.id)).digest_sent_on == SUNDAY  # claimed all the same: no retry every minute

    next_sunday = SUNDAY + timedelta(days=7)
    assert await send_digest(stores, sender, learner, next_sunday, NOW + timedelta(days=7)) is False  # a silent week
    assert await stores.learners.claim_digest(learner.id, next_sunday) is False


async def test_a_digest_to_a_chat_that_blocked_the_bot_deactivates_it() -> None:
    stores, learner = await a_week_of_study()

    assert await send_digest(stores, fake_sender(FakeTelegram(fail=blocked_by("42"))), learner, SUNDAY, NOW) is False

    after = await stores.learners.get_by_id(learner.id)
    assert after is not None and (after.is_active, after.deactivated_reason) == (False, "blocked")
