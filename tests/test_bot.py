"""The bot's handlers, fed real `Update`s through the dispatcher, answering through a fake Bot API."""

from __future__ import annotations

from datetime import UTC, date, datetime, time
from typing import Any

import pytest
from aiogram.methods import AnswerCallbackQuery, EditMessageReplyMarkup, EditMessageText, SendMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.store.memory import InMemoryStore

from conftest import lesson_payload
from english_agent.bot import handlers
from english_agent.bot.app import build_dispatcher
from english_agent.bot.deps import BotDeps
from english_agent.bot.handlers import (
    DISPUTED,
    FEEDBACK_THANKS,
    FORGET_CANCELLED,
    FORGET_PROMPT,
    FORGOTTEN,
    NEXT_LESSON_SOON,
    NEXT_LESSON_TODAY,
    NEXT_LESSON_TOMORROW,
    NO_PLAN_YET,
    NOTHING_TO_FORGET,
    RESUMED,
    UNCLEAR_AGAIN,
    UNCLEAR_ASK,
    parse_interests,
)
from english_agent.config import Settings
from english_agent.grading import Grader, grade_answer, refresh_profile_safely
from english_agent.models.curriculum import load_curriculum
from english_agent.models.exam import PoolQuestion
from english_agent.models.lesson import Lesson
from english_agent.models.plan import DayPlan
from english_agent.models.practice import QuizQuestion, TranslationGrade
from english_agent.models.schedule import local_today
from english_agent.models.storage import LearnerRecord
from english_agent.paths import available_cefr_levels
from english_agent.pipeline import resolve_cefr
from english_agent.storage import Stores
from english_agent.storage.graphs import GraphStorage
from english_agent.telegram.sender import Sender
from fakes import FakeEvidence, FakeLearners, FakePractice, FakeProfiles, fake_practice, fake_profiles, fake_stores
from samples import QUIZ
from telegram_fake import FakeTelegram, fake_bot, update

GRADE: dict[str, Any] = {
    "sentences": [
        {
            "n": 1,
            "learner_text": "There is a window in my room.",
            "verdict": "correct",
            "corrected": "There is a window in my room.",
            "explanation_ru": "",
        },
        {
            "n": 2,
            "learner_text": "There is no children in the park.",
            "verdict": "fixed",
            "corrected": "There are no children in the park.",
            "explanation_ru": "Children — множественное число, поэтому there are.",
            "error_type": "target_form",
        },
        {"n": 3, "learner_text": "", "verdict": "missing", "corrected": "Is there a cafe here?", "explanation_ru": ""},
    ],
    "focus_ru": "Смотри на число существительного после there.",
}


async def good_grade(lesson: Lesson, text: str) -> TranslationGrade:
    return TranslationGrade.model_validate(GRADE)


class InlineJobs:
    """Runs the handed-off work right away, so a test sees its effect when the update is handled."""

    def __init__(self, stores: Stores, sender: Sender, grade: Grader) -> None:
        self.stores, self.sender, self.grade = stores, sender, grade
        self.graded: list[int] = []
        self.arbitrated: list[int] = []
        self.asked: list[tuple[int, str]] = []
        self.exams: list[int] = []

    async def grade_translation(self, answer_id: int) -> None:
        self.graded.append(answer_id)
        await grade_answer(self.stores, self.sender, self.grade, answer_id)

    async def refresh_profile(self, learner_id: int) -> None:
        await refresh_profile_safely(self.stores, learner_id)

    async def arbitrate(self, answer_id: int) -> None:
        self.arbitrated.append(answer_id)

    async def answer_question(self, learner_id: int, text: str) -> None:
        self.asked.append((learner_id, text))

    async def continue_exam(self, exam_id: int) -> None:
        self.exams.append(exam_id)


class Harness:
    def __init__(
        self,
        stores: Stores | None = None,
        *,
        available: list[str] | None = None,
        grade: Grader = good_grade,
        graphs: GraphStorage | None = None,
    ) -> None:
        self.stores = stores or fake_stores()[0]
        self.telegram = FakeTelegram()
        self.bot = fake_bot(self.telegram)
        sender = Sender(self.bot)
        self.jobs = InlineJobs(self.stores, sender, grade)
        settings = Settings(_env_file=None, telegram_bot_token="123:TOKEN", timezone="Europe/Moscow")
        deps = BotDeps(settings, self.stores, sender, self.jobs, available or ["A2", "B1"], graphs)
        self.dispatcher = build_dispatcher(deps)
        self._update_id = 0

    @property
    def learners(self) -> FakeLearners:
        assert isinstance(self.stores.learners, FakeLearners)
        return self.stores.learners

    async def feed(self, **content: Any) -> None:
        self._update_id += 1
        await self.dispatcher.feed_update(self.bot, update(self.bot, self._update_id, **content))

    async def text(self, text: str, chat_id: int = 42) -> None:
        await self.feed(message=message(text, chat_id))

    async def tap(self, data: str, *, message_id: int | None = 7) -> None:
        callback: dict[str, Any] = {"id": "cq", "from": user(), "chat_instance": "ci", "data": data}
        if message_id is not None:
            # A non-zero date: aiogram treats date == 0 as an InaccessibleMessage, which handlers skip.
            callback["message"] = {"message_id": message_id, "date": 1700000000, "chat": {"id": 42, "type": "private"}}
        await self.feed(callback_query=callback)

    async def vote(self, poll_id: str, *options: int) -> None:
        answer = {"poll_id": poll_id, "user": user(), "option_ids": list(options), "option_persistent_ids": []}
        await self.feed(poll_answer=answer)


def user() -> dict[str, Any]:
    return {"id": 42, "is_bot": False, "first_name": "Alisa"}


def message(text: str, chat_id: int = 42) -> dict[str, Any]:
    return {"message_id": 1, "date": 0, "chat": {"id": chat_id, "type": "private"}, "from": user(), "text": text}


# --- level resolution -------------------------------------------------------


def learner(cefr: str) -> LearnerRecord:
    at = "2026-11-01T00:00:00Z"
    return LearnerRecord.model_validate(
        {"id": 1, "telegram_chat_id": "42", "cefr": cefr, "created_at": at, "updated_at": at}
    )


def test_resolve_cefr_prefers_explicit_then_saved_then_default() -> None:
    assert resolve_cefr("B2", learner("B1"), "A2") == "B2"
    assert resolve_cefr(None, learner("B1"), "A2") == "B1"
    assert resolve_cefr(None, None, "A2") == "A2"


def test_available_levels_match_curriculum_files() -> None:
    assert available_cefr_levels() == ["A2", "B1", "B2", "C1"]
    for level in ("A2", "B1", "B2", "C1"):
        assert load_curriculum(level).cefr == level


# --- commands and the level keyboard --------------------------------------------


async def test_level_command_offers_available_levels() -> None:
    bot = Harness()
    await bot.text("/level")
    [sent] = bot.telegram.of(SendMessage)
    assert [button.callback_data for button in sent.reply_markup.inline_keyboard[0]] == ["level:A2", "level:B1"]


async def test_start_creates_and_starts_the_learner_with_the_defaults() -> None:
    bot = Harness()
    await bot.text("/start")
    created = bot.learners.by_chat["42"]
    assert (created.cefr, created.timezone, created.curriculum_started_on is not None) == ("A2", "Europe/Moscow", True)
    assert bot.telegram.of(SendMessage)[0].reply_markup is not None


async def test_mylevel_reports_saved_level() -> None:
    bot = Harness()
    await bot.learners.set_cefr("42", "B1")
    await bot.text("/mylevel")
    assert "<b>B1</b>" in bot.telegram.texts[0]


async def test_tapping_a_level_saves_it_and_confirms() -> None:
    bot = Harness()
    await bot.tap("level:B1")
    assert bot.learners.by_chat["42"].cefr == "B1"
    assert [type(call) for call in bot.telegram.calls] == [AnswerCallbackQuery, EditMessageText]


async def test_a_level_without_a_curriculum_is_refused() -> None:
    bot = Harness()
    await bot.tap("level:A1")
    assert "42" not in bot.learners.by_chat
    [answer] = bot.telegram.calls
    assert isinstance(answer, AnswerCallbackQuery) and answer.text == "Этот уровень пока недоступен."


async def test_picking_a_level_restarts_a_finished_course() -> None:
    bot = Harness()
    bot.learners.started("42", date(2026, 11, 1))
    await bot.learners.deactivate("42", "course_finished")
    await bot.tap("level:B1", message_id=None)
    saved = bot.learners.by_chat["42"]
    assert (saved.cefr, saved.is_active) == ("B1", True)


async def test_unknown_text_and_commands_get_the_help() -> None:
    bot = Harness()
    await bot.text("hello")
    await bot.text("/unknown")
    assert all("/level" in text for text in bot.telegram.texts) and len(bot.telegram.texts) == 2


async def test_one_failing_update_does_not_stop_the_bot(caplog: pytest.LogCaptureFixture) -> None:
    bot = Harness()

    async def broken(chat_id: str) -> None:
        raise KeyError("unexpected shape")

    bot.learners.get = broken  # type: ignore[assignment,method-assign]
    await bot.text("/mylevel")  # raises inside the handler: logged and swallowed
    await bot.text("/level")
    assert "unexpected shape" in caplog.text
    assert len(bot.telegram.of(SendMessage)) == 1


# --- the learner's schedule ---------------------------------------------------------


async def test_time_sets_when_the_lesson_comes() -> None:
    bot = Harness()
    await bot.text("/time 8:30")
    assert bot.learners.by_chat["42"].lesson_send_time == time(8, 30)
    assert "Урок: 08:30" in bot.telegram.texts[0]


async def test_translation_sets_when_the_task_comes() -> None:
    bot = Harness()
    await bot.text("/translation 20.15")
    assert bot.learners.by_chat["42"].translation_send_time == time(20, 15)


async def test_time_rejects_a_bad_value_and_changes_nothing() -> None:
    bot = Harness()
    bot.learners.create("42", "A2")
    await bot.text("/time 25:00")
    assert "ЧЧ:ММ" in bot.telegram.texts[0]
    assert bot.learners.by_chat["42"].lesson_send_time == time(9, 0)


async def test_timezone_is_validated_and_saved() -> None:
    bot = Harness()
    await bot.text("/timezone Mars/Olympus")
    assert "часовой пояс" in bot.telegram.texts[0]
    await bot.text("/timezone Asia/Vladivostok")
    assert bot.learners.by_chat["42"].timezone == "Asia/Vladivostok"


async def test_pause_and_resume() -> None:
    bot = Harness()
    bot.learners.started("42", date(2026, 11, 1))
    await bot.text("/pause")
    assert not bot.learners.by_chat["42"].receives_lessons
    await bot.text("/resume")
    assert bot.learners.by_chat["42"].receives_lessons


async def test_resume_says_when_the_next_lesson_comes(monkeypatch: pytest.MonkeyPatch) -> None:
    class Clock(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return datetime(2026, 11, 6, 6, 30, tzinfo=UTC)  # 09:30 in Moscow

    monkeypatch.setattr(handlers, "datetime", Clock)
    bot = Harness()
    student = bot.learners.started("42", date(2026, 11, 1))  # lessons at 09:00: the send window is open

    await bot.text("/resume")
    assert bot.telegram.texts[-1] == RESUMED + NEXT_LESSON_SOON

    await bot.text("/time 12:00")
    await bot.text("/resume")
    assert bot.telegram.texts[-1] == RESUMED + NEXT_LESSON_TODAY.format(at=time(12, 0))

    # The morning the course paused a silent learner closed the day: resuming brings tomorrow's lesson.
    await bot.stores.lessons.record_practice_day(
        student.id, date(2026, 11, 6), day_type="paused", cefr="A2", curriculum_version=1
    )
    await bot.text("/resume")
    assert bot.telegram.texts[-1] == RESUMED + NEXT_LESSON_TOMORROW.format(at=time(12, 0))


async def test_forget_asks_first_and_deletes_only_on_yes() -> None:
    bot = Harness()
    await bot.text("/forget")
    assert bot.telegram.texts == [NOTHING_TO_FORGET]  # the command itself creates nobody
    await bot.text("/start")

    await bot.text("/forget")
    question = bot.telegram.of(SendMessage)[-1]
    assert question.text == FORGET_PROMPT
    assert [row[0].callback_data for row in question.reply_markup.inline_keyboard] == ["forget:yes", "forget:no"]

    await bot.tap("forget:no")
    assert bot.telegram.texts[-1] == FORGET_CANCELLED and "42" in bot.learners.by_chat

    await bot.tap("forget:yes")
    answer = bot.telegram.calls[-1]
    assert isinstance(answer, EditMessageText) and answer.text == FORGOTTEN and answer.reply_markup is None
    assert bot.learners.by_chat == {}

    await bot.tap("forget:yes")  # the button of an old copy of the question
    assert bot.telegram.texts[-1] == NOTHING_TO_FORGET


async def test_forget_erases_what_the_graphs_saved_before_the_learner() -> None:
    erased: list[tuple[int, bool]] = []

    class Graphs(GraphStorage):
        async def erase_learner(self, learner_id: int) -> None:
            erased.append((learner_id, "42" in bot.learners.by_chat))

    bot = Harness(graphs=Graphs(InMemorySaver(), InMemoryStore()))
    await bot.text("/start")
    learner = bot.learners.by_chat["42"]

    await bot.tap("forget:no")
    assert erased == []
    await bot.tap("forget:yes")
    assert erased == [(learner.id, True)]  # while the row still says whose threads they are
    assert bot.learners.by_chat == {}


async def test_status_shows_the_settings() -> None:
    bot = Harness()
    await bot.learners.set_cefr("42", "B1")
    await bot.text("/status")
    status = bot.telegram.texts[0]
    assert "<b>B1</b>" in status and "Europe/Moscow" in status and "18:00" in status


async def test_goal_button_saves_the_goal_and_status_shows_it() -> None:
    bot = Harness()
    await bot.text("/goal")
    [sent] = bot.telegram.of(SendMessage)
    assert [row[0].callback_data for row in sent.reply_markup.inline_keyboard] == [
        "goal:work",
        "goal:travel",
        "goal:exam",
        "goal:general",
    ]

    await bot.tap("goal:travel")
    await bot.tap("goal:nonsense")  # an unknown button changes nothing
    assert bot.learners.by_chat["42"].goal == "travel"
    assert any(isinstance(call, EditMessageText) and "Для путешествий" in call.text for call in bot.telegram.calls)

    await bot.text("/status")
    assert "Цель: Для путешествий" in bot.telegram.texts[-1]


async def test_interests_are_parsed_saved_and_cleared() -> None:
    bot = Harness()
    await bot.text("/interests футбол,  IT , футбол")
    assert bot.learners.by_chat["42"].interests == ["футбол", "IT"]
    assert "Интересы: футбол, IT" in bot.telegram.texts[-1]

    await bot.text("/interests")
    assert "через запятую" in bot.telegram.texts[-1]
    assert bot.learners.by_chat["42"].interests == ["футбол", "IT"]  # a bad command keeps them

    await bot.text("/interests -")
    assert bot.learners.by_chat["42"].interests == []


def test_parse_interests_enforces_the_limits() -> None:
    assert parse_interests("a, b") == ["a", "b"]
    assert parse_interests(" - ") == []
    assert parse_interests(", ,") is None
    assert parse_interests(",".join(f"t{n}" for n in range(6))) is None  # more than five
    assert parse_interests("x" * 31) is None


# --- practice: quiz answers and the translation task ------------------------------


async def practice_stores() -> tuple[Stores, FakePractice]:
    """A learner whose lesson has a sent quiz (polls p0..p2) and a sent translation task."""
    stores, learners, lessons = fake_stores()
    student = learners.create("42", "A2")
    lesson = Lesson.model_validate(lesson_payload())
    record = await lessons.record_sent(student.id, date(2026, 11, 6), lesson, [1], curriculum_version=1)
    practice = fake_practice(stores)
    quiz = await practice.claim_delivery(record.id, "quiz", 3)
    assert quiz is not None
    for position, item in enumerate(QUIZ):
        await practice.add_poll(
            quiz.id,
            position=position,
            telegram_poll_id=f"p{position}",
            telegram_message_id=10 + position,
            item_id=1,
            question=QuizQuestion.model_validate(item),
        )
    await practice.mark_sent(quiz.id, [10, 11, 12])
    task = await practice.claim_delivery(record.id, "translation", 3)
    assert task is not None
    await practice.mark_sent(task.id, [20])
    return stores, practice


async def test_quiz_summary_comes_after_the_last_answer_and_refreshes_the_profile() -> None:
    stores, practice = await practice_stores()
    bot = Harness(stores)

    await bot.vote("p0", 1)
    await bot.vote("p1", 0)
    assert bot.telegram.calls == []  # no message until every poll is answered
    assert fake_profiles(stores).versions == {}

    await bot.vote("p2", 1)
    await bot.vote("p2", 0)  # a repeat is ignored
    [summary] = bot.telegram.texts
    assert "Итог: 2/3" in summary
    assert ("quiz", "It is milk in the fridge.", "There is milk in the fridge.") in practice.errors
    [record] = fake_profiles(stores).versions[1]
    assert record.profile.cefr == "A2"


def words(stores: Stores) -> list[tuple[str, str]]:
    """What the learner said with the feedback buttons, as (about, word)."""
    evidence = stores.evidence
    assert isinstance(evidence, FakeEvidence)
    return [
        (str(row.payload["about"]), str(row.payload["value"])) for row in evidence.records if row.kind == "feedback"
    ]


async def test_the_quiz_result_asks_how_hard_it_was_and_takes_the_first_word() -> None:
    stores, _ = await practice_stores()
    bot = Harness(stores)
    for poll, option in (("p0", 1), ("p1", 0), ("p2", 1)):
        await bot.vote(poll, option)
    [summary] = bot.telegram.of(SendMessage)
    assert [button.callback_data for button in summary.reply_markup.inline_keyboard[0]] == [
        "fb:quiz:2026-11-06:easy",
        "fb:quiz:2026-11-06:ok",
        "fb:quiz:2026-11-06:hard",
    ]

    await bot.tap("fb:quiz:2026-11-06:hard")

    assert words(stores) == [("quiz", "hard")]
    assert bot.telegram.of(AnswerCallbackQuery)[-1].text == FEEDBACK_THANKS["quiz", "hard"]
    [cleared] = bot.telegram.of(EditMessageReplyMarkup)  # the buttons go away with the first press
    assert (cleared.message_id, cleared.reply_markup) == (7, None)

    await bot.tap("fb:quiz:2026-11-06:easy")  # a second press, from a copy of the buttons still on a screen

    assert words(stores) == [("quiz", "hard")] and bot.telegram.of(AnswerCallbackQuery)[-1].text is None


async def test_an_unclear_step_is_answered_with_what_happens_next() -> None:
    stores, _ = await practice_stores()
    bot = Harness(stores)

    await bot.tap("fb:step:2026-11-06:unclear")

    assert words(stores) == [("step", "unclear")]
    assert bot.telegram.texts == [f"{UNCLEAR_AGAIN} {UNCLEAR_ASK}"]

    await bot.tap("fb:step:2026-11-06:unclear")
    await bot.tap("fb:step:2026-11-07:unclear")  # a day the learner has no lesson on
    await bot.tap("fb:step:2026-11-06:hard")  # not a word on a step

    assert words(stores) == [("step", "unclear")] and len(bot.telegram.texts) == 1


async def test_retracted_vote_is_ignored() -> None:
    stores, practice = await practice_stores()
    await Harness(stores).vote("p0")
    assert practice.poll_answers == {}


async def test_text_answers_the_open_translation_task() -> None:
    stores, practice = await practice_stores()
    bot = Harness(stores)

    await bot.text("There is a window in my room.")

    progress, result = bot.telegram.calls
    assert isinstance(progress, SendMessage) and progress.text == "⏳ Проверяю…"
    assert isinstance(result, EditMessageText) and "Результат: 1/3" in result.text
    assert result.reply_markup is not None and result.reply_markup.inline_keyboard[0][0].callback_data == "dispute:1"
    [answer] = practice.translation_answers.values()
    assert answer.status == "graded"
    assert ("text", "There is no children in the park.", "There are no children in the park.") in practice.errors
    assert isinstance(stores.profiles, FakeProfiles) and [r.version for r in stores.profiles.versions[1]] == [1]

    await bot.text("ещё ответ")
    assert "/level" in bot.telegram.texts[-1]  # task closed: back to the help text


async def test_failed_grading_lets_the_learner_retry() -> None:
    async def broken(lesson: Lesson, text: str) -> TranslationGrade:
        raise RuntimeError("model is down")

    stores, practice = await practice_stores()
    await Harness(stores, grade=broken).text("There is a window.")
    [answer] = practice.translation_answers.values()
    assert answer.status == "failed"

    retry = Harness(stores)
    await retry.text("There is a window in my room.")
    [answer] = practice.translation_answers.values()
    assert answer.status == "graded"


async def test_grading_a_graded_answer_again_changes_nothing() -> None:
    stores, practice = await practice_stores()
    bot = Harness(stores)
    await bot.text("There is a window in my room.")
    calls = len(bot.telegram.calls)

    assert await grade_answer(stores, Sender(bot.bot), good_grade, 1) is False  # e.g. a redelivered job
    assert len(bot.telegram.calls) == calls


async def test_dispute_flags_the_grade() -> None:
    stores, practice = await practice_stores()
    bot = Harness(stores)
    await bot.text("There is a window in my room.")

    await bot.tap("dispute:1", message_id=None)

    assert practice.translation_answers[1].disputed is True
    assert bot.jobs.arbitrated == [1]  # the Arbiter is asked to rule
    answer = bot.telegram.calls[-1]
    assert isinstance(answer, AnswerCallbackQuery) and answer.text == DISPUTED


# --- background jobs of the bot process -------------------------------------------


async def test_why_answers_with_the_reason_of_todays_plan() -> None:
    bot = Harness()
    await bot.text("/why")
    assert bot.telegram.texts[-1] == NO_PLAN_YET

    learner = bot.learners.by_chat["42"]
    today = local_today(learner.timezone, datetime.now(UTC))
    plan = DayPlan(
        learner_id=learner.id,
        plan_date=today,
        day_type="review_day",
        explanation_ru="Накопились повторения: сегодня без новой темы <совсем>.",
        source="agent",
        created_at=datetime.now(UTC),
    )
    await bot.stores.plans.commit(plan, now=datetime.now(UTC))
    await bot.text("/why")
    assert bot.telegram.texts[-1] == "Накопились повторения: сегодня без новой темы &lt;совсем&gt;."


async def test_progress_answers_from_the_tables_and_a_new_learner_hears_there_is_none_yet() -> None:
    bot = Harness()
    await bot.text("/progress")
    assert bot.telegram.texts == ["Пока нечего показать: прогресс появится после первого урока и квиза."]

    stores, _ = await practice_stores()
    studied = Harness(stores)
    await studied.vote("p0", 1)
    await studied.text("/progress")
    assert studied.telegram.texts[-1].startswith("📊 <b>Твой прогресс</b> · уровень A2")


async def test_ask_needs_a_question_and_hands_it_to_the_interlocutor() -> None:
    bot = Harness()
    await bot.text("/ask")
    assert "Напиши вопрос" in bot.telegram.texts[-1] and bot.jobs.asked == []
    await bot.text("/ask почему there are?")
    assert bot.jobs.asked == [(bot.learners.by_chat["42"].id, "почему there are?")]


async def test_an_exam_poll_answer_moves_the_exam_on() -> None:
    bot = Harness()
    learner = await bot.learners.get_or_create("42", "A2")
    question = QuizQuestion.model_validate(QUIZ[0])
    pool = [
        PoolQuestion(
            question_key="k",
            topic_id="there_is_are",
            item_id=None,
            item_key="there_is_are:core",
            difficulty=0.0,
            question=question,
        )
    ]
    exam = await bot.stores.exams.create(learner.id, date(2026, 11, 6), ["there_is_are"], 0.0, pool)
    assert exam is not None
    await bot.stores.exams.add_poll(exam.id, "exam-1", "k")

    await bot.vote("exam-1", question.correct_option)

    assert bot.jobs.exams == [exam.id]
