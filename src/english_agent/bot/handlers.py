"""Update handlers: commands, the level keyboard, the learner's schedule, quiz answers, translations.

Ported from the hand-written polling loop; the texts and buttons are unchanged (`level:<CEFR>`
and `dispute:<answer id>` callback data keep working for messages sent before the move).
Every handler finishes with a few short database transactions and Telegram calls; grading is
handed to `BotDeps.jobs`.
"""

from __future__ import annotations

import html
import logging
from datetime import UTC, datetime
from typing import cast

from aiogram import F, Router
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    CallbackQuery,
    ErrorEvent,
    InaccessibleMessage,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    PollAnswer,
)

from english_agent import feedback
from english_agent.bot.deps import BotDeps
from english_agent.content import content_key
from english_agent.grading import DISPUTE_PREFIX, GRADING
from english_agent.metrics import LEARNERS_ERASED
from english_agent.models.cefr import Cefr
from english_agent.models.schedule import LearnerSchedule, local_now, local_today, parse_clock, valid_timezone
from english_agent.models.storage import MAX_INTEREST_LENGTH, MAX_INTERESTS, LearnerGoal, LearnerRecord
from english_agent.placement import start_placement
from english_agent.planning import lesson_still_comes_today
from english_agent.progress import learner_progress
from english_agent.telegram.render import render_progress, render_quiz_summary
from english_agent.telegram.sender import TelegramError

log = logging.getLogger(__name__)

PROMPT = (
    "Выбери свой уровень английского или пройди короткий тест: /placement. "
    "Поменять уровень можно в любой момент командой /level."
)
HELP = (
    "Я присылаю ежедневные уроки по твоему уровню.\n"
    "• /level — выбрать или сменить уровень\n"
    "• /placement — тест, чтобы определить уровень\n"
    "• /mylevel — какой уровень сейчас стоит\n"
    "• /time 09:00 — во сколько присылать урок\n"
    "• /translation 18:00 — во сколько присылать задание на перевод\n"
    "• /timezone Europe/Moscow — твой часовой пояс\n"
    "• /ask вопрос — спросить про пройденное\n"
    "• /why — почему сегодня именно это\n"
    "• /progress — твой прогресс\n"
    "• /goal — зачем ты учишь английский\n"
    "• /interests футбол, IT — темы для упражнений\n"
    "• /pause и /resume — приостановить и продолжить уроки\n"
    "• /status — текущие настройки\n"
    "• /forget — удалить все свои данные"
)
BAD_TIME = "Напиши время в формате ЧЧ:ММ, например: /{command} 09:30"
BAD_TIMEZONE = "Не знаю такой часовой пояс. Пример: /timezone Europe/Moscow или /timezone Asia/Vladivostok"
PAUSED = "Уроки на паузе. Продолжить — /resume."
RESUMED = "Уроки продолжаются с той темы, на которой остановились."
NEXT_LESSON_TODAY = " Следующий урок придёт сегодня в {at:%H:%M}."
NEXT_LESSON_SOON = " Следующий урок придёт в ближайшие минуты."
NEXT_LESSON_TOMORROW = " Следующий урок придёт завтра в {at:%H:%M}."
DISPUTED = "Спасибо! Оценку проверят ещё раз, независимо, и пришлют ответ."
UNAVAILABLE_LEVEL = "Этот уровень пока недоступен."
LEVEL_PREFIX = "level:"
ASK_USAGE = "Напиши вопрос после команды, например: /ask почему здесь has, а не have?"
NO_PLAN_YET = "На сегодня плана ещё нет: он появится вместе с уроком."
FORGET_PREFIX = "forget:"
FORGET_PROMPT = "Удалить все твои данные: прогресс, ответы, ошибки и настройки? Вернуть их будет нельзя."
FORGOTTEN = "Готово: твои данные удалены. Захочешь начать заново — /start."
FORGET_CANCELLED = "Хорошо, ничего не удаляю."
NOTHING_TO_FORGET = "Удалять нечего: твоих данных у меня нет."
GOAL_PREFIX = "goal:"
GOAL_PROMPT = "Зачем ты учишь английский? От этого зависит, какие темы пойдут первыми."
GOALS: dict[LearnerGoal, str] = {
    "work": "Для работы",
    "travel": "Для путешествий",
    "exam": "Подготовка к экзамену",
    "general": "Для себя",
}
# What the bot answers to a word of feedback: a toast, so the chat stays clean.
FEEDBACK_THANKS = {
    ("quiz", "easy"): "Учту: дальше вопросы будут посложнее.",
    ("quiz", "ok"): "Отлично, так и продолжим.",
    ("quiz", "hard"): "Учту: дальше вопросы будут попроще.",
    ("step", "clear"): "Отлично!",
    ("step", "unclear"): "Принято.",
}
UNCLEAR_AGAIN = "Объясню это ещё раз, другими словами и на других примерах, в одном из ближайших уроков."
UNCLEAR_ASK = "Если вопрос конкретный, спроси сейчас: /ask и сам вопрос."
BAD_INTERESTS = (
    "Напиши через запятую, о чём тебе интересно, например: /interests футбол, IT, кино\n"
    f"До {MAX_INTERESTS} тем, каждая короче {MAX_INTEREST_LENGTH} символов. Очистить — /interests -"
)

# Shown in Telegram's `/` command menu (registered with setMyCommands on startup).
COMMANDS: list[tuple[str, str]] = [
    ("level", "Выбрать или сменить уровень"),
    ("mylevel", "Показать текущий уровень"),
    ("placement", "Тест на уровень"),
    ("time", "Во сколько присылать урок"),
    ("translation", "Во сколько присылать задание на перевод"),
    ("timezone", "Часовой пояс"),
    ("ask", "Задать вопрос по материалу"),
    ("why", "Почему сегодня именно это"),
    ("progress", "Мой прогресс"),
    ("goal", "Зачем учишь английский"),
    ("interests", "Темы для упражнений"),
    ("pause", "Приостановить уроки"),
    ("resume", "Продолжить уроки"),
    ("status", "Текущие настройки"),
    ("forget", "Удалить все мои данные"),
]


def level_keyboard(available: list[str]) -> InlineKeyboardMarkup:
    buttons = [InlineKeyboardButton(text=level, callback_data=f"{LEVEL_PREFIX}{level}") for level in available]
    return InlineKeyboardMarkup(inline_keyboard=[buttons])


def goal_keyboard() -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton(text=label, callback_data=f"{GOAL_PREFIX}{goal}")] for goal, label in GOALS.items()]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def forget_keyboard() -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text="Да, удалить всё", callback_data=f"{FORGET_PREFIX}yes")],
        [InlineKeyboardButton(text="Отмена", callback_data=f"{FORGET_PREFIX}no")],
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def parse_interests(text: str) -> list[str] | None:
    """`/interests` arguments as a list ("-" clears it); None when they break the limits."""
    if text.strip() == "-":
        return []
    interests = list(dict.fromkeys(part.strip() for part in text.split(",") if part.strip()))
    if not interests or len(interests) > MAX_INTERESTS or any(len(item) > MAX_INTEREST_LENGTH for item in interests):
        return None
    return interests


def render_status(learner: LearnerRecord) -> str:
    state = "на паузе" if learner.paused_at is not None else "идут" if learner.is_active else "остановлены (/start)"
    return (
        f"Уровень: <b>{learner.cefr}</b>\n"
        f"Часовой пояс: {learner.timezone}\n"
        f"Урок: {learner.lesson_send_time:%H:%M}, перевод: {learner.translation_send_time:%H:%M}\n"
        f"Уроки: {state}\n"
        f"Цель: {GOALS[learner.goal] if learner.goal else 'не выбрана (/goal)'}\n"
        f"Интересы: {', '.join(learner.interests) if learner.interests else 'не заданы (/interests)'}"
    )


async def _learner(deps: BotDeps, chat_id: str) -> LearnerRecord:
    return await deps.stores.learners.get_or_create(
        chat_id, deps.settings.learner_cefr, deps.settings.default_schedule()
    )


# -- commands ------------------------------------------------------------------------


async def start(message: Message, deps: BotDeps) -> None:
    chat_id = str(message.chat.id)
    learner = await _learner(deps, chat_id)
    await deps.stores.learners.start_course(chat_id, local_today(learner.timezone, datetime.now(UTC)))
    await deps.sender.send_text(chat_id, PROMPT, reply_markup=level_keyboard(deps.available_levels))


async def level(message: Message, deps: BotDeps) -> None:
    await deps.sender.send_text(str(message.chat.id), PROMPT, reply_markup=level_keyboard(deps.available_levels))


async def my_level(message: Message, deps: BotDeps) -> None:
    chat_id = str(message.chat.id)
    learner = await deps.stores.learners.get(chat_id)
    current = learner.cefr if learner is not None else deps.settings.learner_cefr
    await deps.sender.send_text(chat_id, f"Текущий уровень: <b>{current}</b>. Сменить — /level.")


async def placement(message: Message, deps: BotDeps) -> None:
    chat_id = str(message.chat.id)
    learner = await _learner(deps, chat_id)
    today = local_today(learner.timezone, datetime.now(UTC))
    exam = await start_placement(deps.stores, deps.sender, learner, today, content_key(deps.settings))
    if exam is not None:
        await deps.jobs.continue_exam(exam.id)


async def ask(message: Message, command: CommandObject, deps: BotDeps) -> None:
    chat_id = str(message.chat.id)
    text = (command.args or "").strip()
    if not text:
        await deps.sender.send_text(chat_id, ASK_USAGE)
        return
    learner = await _learner(deps, chat_id)
    await deps.jobs.answer_question(learner.id, text)


async def why(message: Message, deps: BotDeps) -> None:
    """What the learner does today and why: the reason recorded with the day's plan."""
    chat_id = str(message.chat.id)
    learner = await _learner(deps, chat_id)
    record = await deps.stores.plans.get(learner.id, local_today(learner.timezone, datetime.now(UTC)))
    reason = record.plan.explanation_ru if record is not None and record.plan is not None else ""
    await deps.sender.send_text(chat_id, html.escape(reason, quote=False) if reason else NO_PLAN_YET)


async def progress(message: Message, deps: BotDeps) -> None:
    """Where the learner stands: the course, the week, the review queue. Counted, no model call."""
    chat_id = str(message.chat.id)
    learner = await _learner(deps, chat_id)
    report = await learner_progress(deps.stores, learner, datetime.now(UTC))
    await deps.sender.send_text(chat_id, render_progress(report))


async def goal(message: Message, deps: BotDeps) -> None:
    await _learner(deps, str(message.chat.id))
    await deps.sender.send_text(str(message.chat.id), GOAL_PROMPT, reply_markup=goal_keyboard())


async def set_interests(message: Message, command: CommandObject, deps: BotDeps) -> None:
    chat_id = str(message.chat.id)
    interests = parse_interests(command.args or "")
    if interests is None:
        await deps.sender.send_text(chat_id, BAD_INTERESTS)
        return
    await _learner(deps, chat_id)
    learner = await deps.stores.learners.set_interests(chat_id, interests)
    assert learner is not None
    await deps.sender.send_text(chat_id, render_status(learner))


async def _change_schedule(deps: BotDeps, chat_id: str, **changes: object) -> LearnerRecord:
    learner = await _learner(deps, chat_id)
    schedule = LearnerSchedule.model_validate({**learner.schedule.model_dump(), **changes})
    updated = await deps.stores.learners.set_schedule(chat_id, schedule)
    assert updated is not None
    return updated


async def set_time(message: Message, command: CommandObject, deps: BotDeps) -> None:
    chat_id = str(message.chat.id)
    clock = parse_clock(command.args or "")
    if clock is None:
        await deps.sender.send_text(chat_id, BAD_TIME.format(command=command.command))
        return
    field = "lesson_send_time" if command.command == "time" else "translation_send_time"
    learner = await _change_schedule(deps, chat_id, **{field: clock})
    await deps.sender.send_text(chat_id, render_status(learner))


async def set_timezone(message: Message, command: CommandObject, deps: BotDeps) -> None:
    chat_id = str(message.chat.id)
    try:
        zone = valid_timezone((command.args or "").strip())
    except ValueError:
        await deps.sender.send_text(chat_id, BAD_TIMEZONE)
        return
    learner = await _change_schedule(deps, chat_id, timezone=zone)
    await deps.sender.send_text(chat_id, render_status(learner))


async def pause(message: Message, command: CommandObject, deps: BotDeps) -> None:
    chat_id = str(message.chat.id)
    await _learner(deps, chat_id)
    paused = command.command == "pause"
    learner = await deps.stores.learners.set_paused(chat_id, paused)
    assert learner is not None
    await deps.sender.send_text(chat_id, PAUSED if paused else RESUMED + await _next_lesson(deps, learner))


async def _next_lesson(deps: BotDeps, learner: LearnerRecord) -> str:
    """When the next lesson comes, for a learner who resumed: today's may be gone (sent, or the day closed)."""
    if not learner.receives_lessons:
        return ""  # not started or deactivated: /start, not the clock, brings the lessons back
    now = datetime.now(UTC)
    local = local_now(learner.timezone, now)
    key = (learner.id, local.date())
    state = (await deps.stores.lessons.states([key])).get(key)
    if not lesson_still_comes_today(learner, state, now, deps.settings):
        return NEXT_LESSON_TOMORROW.format(at=learner.lesson_send_time)
    if local.time() < learner.lesson_send_time:
        return NEXT_LESSON_TODAY.format(at=learner.lesson_send_time)
    return NEXT_LESSON_SOON


async def forget(message: Message, deps: BotDeps) -> None:
    """/forget asks first: deleting is the one thing here that cannot be taken back."""
    chat_id = str(message.chat.id)
    if await deps.stores.learners.get(chat_id) is None:
        await deps.sender.send_text(chat_id, NOTHING_TO_FORGET)
        return
    await deps.sender.send_text(chat_id, FORGET_PROMPT, reply_markup=forget_keyboard())


async def status(message: Message, deps: BotDeps) -> None:
    chat_id = str(message.chat.id)
    await deps.sender.send_text(chat_id, render_status(await _learner(deps, chat_id)))


# -- the translation answer and everything else ------------------------------------------------


async def text(message: Message, deps: BotDeps) -> None:
    chat_id = str(message.chat.id)
    if not await _take_translation_answer(deps, chat_id, (message.text or "").strip()):
        await deps.sender.send_text(chat_id, HELP)


async def anything_else(message: Message, deps: BotDeps) -> None:
    await deps.sender.send_text(str(message.chat.id), HELP)


async def _take_translation_answer(deps: BotDeps, chat_id: str, answer_text: str) -> bool:
    """Treat the text as the answer to the open translation task; False when there is none."""
    practice = deps.stores.practice
    task = await practice.open_translation(chat_id)
    if task is None:
        return False
    answer = await practice.start_translation_answer(task.delivery.id, task.learner_id, answer_text)
    if answer is None:
        return False
    try:
        message_id = await deps.sender.send_text(chat_id, GRADING)
    except TelegramError:
        # Without this the answer would stay pending and the learner could never send it again.
        await practice.fail_translation_answer(answer.id, "could not send the progress message")
        raise
    await practice.set_progress_message(answer.id, message_id)
    await deps.jobs.grade_translation(answer.id)
    return True


# -- buttons and polls --------------------------------------------------------------------


async def pick_level(callback: CallbackQuery, deps: BotDeps) -> None:
    chosen = (callback.data or "").removeprefix(LEVEL_PREFIX)
    if chosen not in deps.available_levels:
        await callback.answer(UNAVAILABLE_LEVEL)
        return
    # In a private chat the chat id equals the user id, so `from` covers a callback without a message.
    message = callback.message
    chat_id = str(message.chat.id if message is not None else callback.from_user.id)
    learner = await deps.stores.learners.set_cefr(chat_id, cast(Cefr, chosen))
    # Picking a level also starts the course, or restarts it after the previous level was finished.
    await deps.stores.learners.start_course(chat_id, local_today(learner.timezone, datetime.now(UTC)))
    await callback.answer(f"Уровень обновлён: {chosen}")
    if message is not None and not isinstance(message, InaccessibleMessage):
        await deps.sender.edit_text(
            chat_id, message.message_id, f"✅ Твой уровень: <b>{chosen}</b>.\nПоменять в любой момент — /level."
        )


async def pick_goal(callback: CallbackQuery, deps: BotDeps) -> None:
    chosen = (callback.data or "").removeprefix(GOAL_PREFIX)
    if chosen not in GOALS:
        await callback.answer()
        return
    message = callback.message
    chat_id = str(message.chat.id if message is not None else callback.from_user.id)
    await _learner(deps, chat_id)
    await deps.stores.learners.set_goal(chat_id, chosen)
    label = GOALS[chosen]
    await callback.answer(f"Цель: {label}")
    if message is not None and not isinstance(message, InaccessibleMessage):
        await deps.sender.edit_text(chat_id, message.message_id, f"✅ Цель: <b>{label}</b>. Поменять — /goal.")


async def confirm_forget(callback: CallbackQuery, deps: BotDeps) -> None:
    """The answer to /forget's question: delete the learner with everything recorded about them, or nothing."""
    message = callback.message
    chat_id = str(message.chat.id if message is not None else callback.from_user.id)
    confirmed = (callback.data or "").removeprefix(FORGET_PREFIX) == "yes"
    if confirmed and deps.graphs is not None and (learner := await deps.stores.learners.get(chat_id)) is not None:
        await deps.graphs.erase_learner(learner.id)  # first: once the row is gone, nothing names these threads
    if not confirmed:
        outcome = FORGET_CANCELLED
    elif await deps.stores.learners.erase(chat_id):
        LEARNERS_ERASED.inc()
        log.info("a learner's data was deleted on their request")
        outcome = FORGOTTEN
    else:
        outcome = NOTHING_TO_FORGET
    await callback.answer()
    if message is not None and not isinstance(message, InaccessibleMessage):
        await deps.sender.edit_text(chat_id, message.message_id, outcome)  # the question and its buttons go
    else:
        await deps.sender.send_text(chat_id, outcome)


async def dispute(callback: CallbackQuery, deps: BotDeps) -> None:
    answer_id = (callback.data or "").removeprefix(DISPUTE_PREFIX)
    disputed = answer_id.isdigit() and await deps.stores.practice.dispute(int(answer_id))
    await callback.answer(DISPUTED if disputed else None)
    if disputed:
        await deps.jobs.arbitrate(int(answer_id))


async def feedback_button(callback: CallbackQuery, deps: BotDeps) -> None:
    """A word on a quiz or a step: recorded once, answered with a toast, and its buttons go away."""
    message = callback.message
    chat_id = str(message.chat.id if message is not None else callback.from_user.id)
    parsed = feedback.parse(callback.data or "")
    learner = await deps.stores.learners.get(chat_id)
    record = None
    if parsed is not None and learner is not None:
        record = await feedback.take(deps.stores, learner, *parsed, datetime.now(UTC))
    await callback.answer(FEEDBACK_THANKS[parsed[0], parsed[2]] if parsed is not None and record is not None else None)
    if message is not None and not isinstance(message, InaccessibleMessage):
        await deps.sender.clear_markup(chat_id, message.message_id)
    if parsed is None or record is None or (parsed[0], parsed[2]) != ("step", "unclear"):
        return
    # The step's other variant comes once; after it, the tutor is who can still help.
    lines = [UNCLEAR_AGAIN] if record.variant == "main" else []
    if deps.settings.tutor_model and deps.settings.tutor_daily_limit:
        lines.append(UNCLEAR_ASK)
    if lines:
        await deps.sender.send_text(chat_id, " ".join(lines))


async def other_button(callback: CallbackQuery) -> None:
    await callback.answer()


async def poll_answer(answer: PollAnswer, deps: BotDeps) -> None:
    if not answer.option_ids or answer.user is None:
        return  # a retracted vote, or an answer on behalf of a chat
    chat_id = str(answer.user.id)  # in a private chat the chat id equals the user id
    result = await deps.stores.practice.record_poll_answer(answer.poll_id, chat_id, list(answer.option_ids))
    if result is not None and result.completed:
        summary = render_quiz_summary(result.results, translation_follows=result.translation_follows)
        keyboard = feedback.quiz_keyboard(result.day) if result.day is not None else None
        await deps.sender.send_text(chat_id, summary, reply_markup=keyboard)
        await deps.jobs.refresh_profile(result.learner_id)
    if result is None:  # not a quiz poll: maybe an exam question
        exam_id = await deps.stores.exams.record_answer(answer.poll_id, chat_id, list(answer.option_ids))
        if exam_id is not None:
            await deps.jobs.continue_exam(exam_id)


async def on_error(event: ErrorEvent) -> bool:
    """Log and swallow: one bad update must never stop the bot (the old loop crashed on unexpected shapes)."""
    log.error("update %s failed: %r", event.update.update_id, event.exception, exc_info=event.exception)
    return True


def build_router() -> Router:
    """A new router with every handler (a router can belong to one dispatcher only)."""
    router = Router(name="english_agent")
    router.message.register(start, CommandStart())
    router.message.register(level, Command("level"))
    router.message.register(my_level, Command("mylevel"))
    router.message.register(set_time, Command("time", "translation"))
    router.message.register(set_timezone, Command("timezone"))
    router.message.register(placement, Command("placement"))
    router.message.register(ask, Command("ask"))
    router.message.register(why, Command("why"))
    router.message.register(progress, Command("progress"))
    router.message.register(goal, Command("goal"))
    router.message.register(set_interests, Command("interests"))
    router.message.register(pause, Command("pause", "resume"))
    router.message.register(status, Command("status"))
    router.message.register(forget, Command("forget"))
    router.message.register(text, F.text & ~F.text.startswith("/"))
    router.message.register(anything_else)
    router.callback_query.register(pick_level, F.data.startswith(LEVEL_PREFIX))
    router.callback_query.register(pick_goal, F.data.startswith(GOAL_PREFIX))
    router.callback_query.register(dispute, F.data.startswith(DISPUTE_PREFIX))
    router.callback_query.register(confirm_forget, F.data.startswith(FORGET_PREFIX))
    router.callback_query.register(feedback_button, F.data.startswith(feedback.PREFIX))
    router.callback_query.register(other_button)
    router.poll_answer.register(poll_answer)
    router.errors.register(on_error)
    return router
