"""The day's plan -> the topic's content -> Telegram. The one place that wires the steps together.

On the server the `deliver_lesson` job calls `run_lesson_for_learner` for every learner whose
local send time has come: the day's plan is executed (the Mentor's, else the deterministic
policy's), and a step's topic is written once per topic and level (see `ensure_content`) and
shared by everyone who reaches it. From the command line:

uv run python -m english_agent.pipeline                                 # TELEGRAM_CHAT_ID's next lesson, send
uv run python -m english_agent.pipeline --topic there_is_are            # a specific topic, send
uv run python -m english_agent.pipeline --topic there_is_are --no-send  # write the topic and print it only

A sent lesson is recorded in the `lessons` table (one per learner per day); a run for a
day that already has a sent lesson does nothing. `--no-send` never touches the database.
"""

from __future__ import annotations

import argparse
import asyncio
import html
import logging
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import cast

from anthropic import AsyncAnthropic
from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode
from sqlalchemy.exc import SQLAlchemyError

from english_agent.alerts import Alerter
from english_agent.config import Settings, get_settings
from english_agent.content import content_key, worker_id
from english_agent.day_plan import EXAM_BLOCK, REVIEW_DAY_DUE, DaySignals, exam_candidates, fallback_plan, rule_day
from english_agent.examiner import MIN_UNSEEN, start_exam, unseen_counts
from english_agent.feedback import FRESH, step_keyboard, unclear_items
from english_agent.items import step_item_from
from english_agent.logs import bind, configure_logging
from english_agent.metrics import LEARNERS_PAUSED, LESSONS_FAILED, LESSONS_SENT
from english_agent.models.cefr import CEFR_LEVELS, Cefr
from english_agent.models.content_order import ContentBrief, brief_topic
from english_agent.models.curriculum import Curriculum, CurriculumTopic, all_topics, load_curriculum
from english_agent.models.plan import DayPlan, StepChoice
from english_agent.models.schedule import local_now
from english_agent.models.storage import ErrorRecord, ItemAccuracy, LearnerRecord, LessonContentRecord, LessonRecord
from english_agent.policies import DEFAULT_QUIZ_SIZE, PAUSE_GAP, exam_date_violations, quiz_size_for, return_day
from english_agent.practice import deliver_review_day
from english_agent.profile import current_reflection, weak_points_for_topic
from english_agent.progression import NextStep, TopicProgress, is_done, reteach_candidate, topic_progress
from english_agent.research.sitemaps import SitemapCache
from english_agent.session_runner import RunThread, run_topic_session
from english_agent.storage.graphs import GraphStorage
from english_agent.storage.repositories import Stores, open_stores
from english_agent.telegram.render import render_cheat_sheet, render_step
from english_agent.telegram.sender import Sender, TelegramError, TelegramForbiddenError, make_bot
from english_agent.topic_graph import default_graph
from english_agent.tracing import configure_tracing, get_tracer

COURSE_FINISHED = "Курс завершён: все темы пройдены."
LESSON_FAILED = "Урок «{title}» сегодня не получился. Пришлю его завтра."
REVIEW_INSTEAD = "Новая тема ещё готовится, поэтому сегодня повторяем пройденное. Тема придёт завтра."
PAUSED_DAY = "paused"  # the day's row of the morning the course paused itself: it closes the day
INACTIVE_PAUSED = (
    "От тебя давно нет ответов на задания, поэтому я ставлю уроки на паузу, чтобы не засыпать тебя "
    "сообщениями. Захочешь продолжить с того же места — напиши /resume."
)

# Exit codes of one lesson run.
OK, FAILED, USAGE, RETRY_LATER = 0, 1, 2, 75  # 75: EX_TEMPFAIL, the content is being written elsewhere

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Runtime:
    """What a lesson run needs: the process's stores, bot, Claude client and sitemap cache."""

    settings: Settings
    stores: Stores
    sender: Sender
    client: AsyncAnthropic | None = None  # None: each generation opens its own
    sitemaps: SitemapCache | None = None  # None: sitemaps cached on disk
    alerts: Alerter | None = None  # None: problems are only logged
    graphs: GraphStorage | None = None  # None: a content run that fails keeps no progress


def resolve_cefr(explicit: str | None, learner: LearnerRecord | None, default: Cefr) -> Cefr:
    """The level to teach: an explicit --level, else the learner's saved choice, else the default."""
    if explicit is not None:
        return cast(Cefr, explicit)
    return learner.cefr if learner is not None else default


async def notify(sender: Sender, chat_id: str, text: str) -> None:
    """Send a short plain-text notice to the chat; a delivery failure is only logged."""
    try:
        await sender.send_text(chat_id, html.escape(text, quote=False))
    except TelegramError as error:
        log.warning("telegram error: %s", error)


async def ensure_content(
    runtime: Runtime,
    topic: CurriculumTopic,
    cefr: Cefr,
    curriculum_version: int,
    *,
    now: datetime | None = None,
    steps: int | None = None,
) -> LessonContentRecord | None:
    """The shared lesson for the topic and level: reused if written, else written now by this caller.

    Returns a "ready" record, a "failed" one (this attempt failed, or every attempt did), or None
    when another worker is writing it or the last attempt failed only moments ago: try again later.
    """
    settings, stores = runtime.settings, runtime.stores
    outcome, record = await stores.contents.claim(
        topic.id,
        cefr,
        curriculum_version,
        content_key(settings),
        owner=worker_id(),
        now=now or datetime.now(UTC),
        stale_after=timedelta(minutes=settings.content_generation_stale_minutes),
        max_attempts=settings.job_max_attempts,
    )
    span = trace.get_current_span()
    span.set_attribute("content.id", record.id)
    span.set_attribute("content.outcome", outcome)
    if outcome in ("ready", "exhausted"):
        return record
    if outcome == "busy":
        return None
    log.info("writing the topic %s (%s), attempt %d", topic.id, cefr, record.attempts)
    thread = RunThread(runtime.graphs.saver, record.id, earlier=record.run) if runtime.graphs is not None else None
    session = await run_topic_session(
        topic,
        settings,
        cefr=cefr,
        curriculum_version=curriculum_version,
        client=runtime.client,
        sitemaps=runtime.sitemaps,
        steps=steps,
        thread=thread,
    )
    log.info("topic %s (%s) run: %s", topic.id, cefr, session.report.summary())
    if session.content is None:
        reason = session.report.error or "the topic could not be written"
        # A run the model's absence ended before its first call is no attempt at the topic: an outage
        # or a spent budget must not use up the attempts after which a topic is skipped for good.
        stored = await stores.contents.fail(record.id, reason, run=session.report, attempted=not session.never_started)
    else:
        stored = await stores.contents.finish(record.id, session.content, run=session.report)
    if thread is not None and (session.content is not None or session.start_over):
        await thread.forget()  # only once the content is stored: a worker that dies before that loses nothing
    return stored


ORDERS_PER_RUN = 3  # ordered lessons written per run of the job (each one is a full content run)


async def write_ordered_content(runtime: Runtime, now: datetime) -> int:
    """Write the oldest ordered remedial and contrast lessons; returns how many became ready.

    Shared like any topic: the content goes to `lesson_contents` under the brief's topic id. An order
    fails only when every attempt failed; one being written elsewhere waits for the next run.
    """
    stores, settings = runtime.stores, runtime.settings
    ready = 0
    for order in await stores.orders.open_orders(ORDERS_PER_RUN):
        topic = brief_topic(order.brief, all_topics())
        version = load_curriculum(order.cefr).version
        content = await ensure_content(runtime, topic, order.cefr, version, now=now, steps=order.brief.steps)
        if content is None:
            continue
        if content.status == "ready":
            await stores.orders.finish(order.id, "ready", content.id, now)
            ready += 1
        elif content.attempts >= settings.job_max_attempts:
            await stores.orders.finish(order.id, "failed", content.id, now)
    return ready


async def run_lesson_for_learner(
    runtime: Runtime,
    learner: LearnerRecord,
    today: date,
    *,
    topic_id: str | None = None,
    cefr: Cefr | None = None,
    send: bool = True,
    now: datetime | None = None,
) -> int:
    """Send the learner's next lesson (or `topic_id`) and record it; returns an exit code.

    The lesson itself is shared content (see `ensure_content`): written by the first learner's run
    to reach the topic at this level, reused by everyone after.
    """
    settings, stores, sender = runtime.settings, runtime.stores, runtime.sender
    chat_id = learner.telegram_chat_id
    with get_tracer().start_as_current_span("pipeline.run") as span:
        span.set_attribute("pipeline.send", send)
        level = cefr or learner.cefr
        span.set_attribute("lesson.cefr", level)
        curriculum = load_curriculum(level)
        now = now or datetime.now(UTC)
        if topic_id is None and send and await _went_silent(runtime, learner, level, curriculum.version, today, now):
            span.set_attribute("lesson.paused", "inactive")
            return OK

        sent = await stores.lessons.sent_steps(learner.id, level)
        progress = topic_progress(sent)
        accuracy = await _step_accuracy(stores, learner.id, [step.item_key for step in sent])
        brief: ContentBrief | None = None  # set when the day's step is an ordered remedial or contrast
        reason = ""  # the plan's "what today and why", shown above the step
        if topic_id:
            topic = next((item for item in curriculum.topics if item.id == topic_id), None)
            if topic is None:
                log.error("unknown topic %r", topic_id)
                return USAGE
            nxt = _next_in_topic(topic, progress.get(topic.id), accuracy)
        else:
            plan = await _day_plan(runtime, learner, level, curriculum, progress, accuracy, today, now)
            if plan is None:
                log.info("course finished at level %s", level)
                if send:
                    await _finish_course(runtime, learner, level, progress)
                    await stores.learners.deactivate(chat_id, "course_finished")
                    await notify(sender, chat_id, COURSE_FINISHED)
                return OK
            span.set_attribute("plan.source", plan.source)
            span.set_attribute("plan.day_type", plan.day_type)
            if plan.day_type == "exam":
                return await _exam_day(runtime, learner, level, curriculum, plan, today, now) if send else OK
            choice, brief = await _executable_step(runtime, level, curriculum, plan)
            if choice is None:
                log.info("the plan for %s sends no step (%s)", today.isoformat(), plan.day_type)
                if send:
                    await _practice_day(runtime, learner, level, curriculum, plan, today, now)
                return OK
            found = _step_of(curriculum, choice, brief)
            if found is None:
                log.error("the plan names unknown topic %r", choice.topic_id)
                return FAILED
            nxt, topic = found, found.topic
            if choice is plan.step and _says_why(plan):
                reason = plan.explanation_ru
        span.set_attribute("topic.id", topic.id)
        span.set_attribute("step.index", nxt.index)
        span.set_attribute("step.variant", nxt.variant)

        claim, row = await stores.lessons.claim(
            learner.id,
            today,
            topic_id=topic.id,
            cefr=level,
            curriculum_version=curriculum.version,
            now=now,
            stale_after=timedelta(minutes=settings.lesson_claim_stale_minutes),
            max_attempts=settings.job_max_attempts,
        )
        span.set_attribute("lesson.claim", claim)
        if claim == "done":
            log.info("lesson for %s is already done (%s)", today.isoformat(), row.status)
            return OK
        if claim == "busy":
            return RETRY_LATER

        if nxt.content_id is not None:
            content = await stores.contents.get(nxt.content_id)
        else:
            steps = brief.steps if brief is not None else None
            content = await ensure_content(runtime, topic, level, curriculum.version, now=now, steps=steps)
        if content is None:
            log.info("the topic %s is being written elsewhere; next tick", topic.id)
            await stores.lessons.release(row.id)
            return RETRY_LATER
        if content.status != "ready" or content.topic is None:
            reason = content.error or "the topic could not be written"
            log.error("topic %s failed: %s", topic.id, reason)
            span.set_status(Status(StatusCode.ERROR, reason))
            closed = await stores.lessons.fail(row.id, reason, final=True)  # the topic comes again tomorrow
            LESSONS_FAILED.labels("true").inc()
            if runtime.alerts is not None:
                run = f"\n{content.run.summary()}" if content.run is not None else ""
                await runtime.alerts.alert("topic not written", f"{topic.id} ({level}): {reason}{run}")
            # The learner's day is not lost with the topic: a planned day falls back to reviews.
            if send and not (topic_id is None and await _review_instead(runtime, learner, closed, now)):
                await notify(sender, chat_id, LESSON_FAILED.format(title=topic.title_ru))
            return FAILED

        topic_content = content.topic
        step = topic_content.step(nxt.index, nxt.variant)
        if not send:
            print(step.model_dump_json(indent=2, ensure_ascii=False))
            await stores.lessons.release(row.id)
            return OK

        # A step is one message, so a cut-short send just leaves the row without a message id.
        already_sent = bool(row.telegram_message_ids)
        if nxt.leaving is not None and not already_sent:
            await _send_cheat_sheet(runtime, learner, level, nxt.leaving)
        await stores.lessons.start_sending(row.id, content.id, step)
        try:
            if not already_sent:
                message_id = await sender.send_text(
                    chat_id, render_step(step, reason), reply_markup=step_keyboard(today)
                )
                await stores.lessons.add_message_id(row.id, message_id)
        except TelegramForbiddenError as error:
            log.info("chat blocked the bot, deactivating: %s", error)
            await stores.lessons.fail(row.id, f"telegram: {error}", final=True)
            await stores.learners.deactivate(chat_id, "blocked")
            return FAILED
        except TelegramError as error:
            log.error("telegram error: %s", error)
            span.set_status(Status(StatusCode.ERROR, str(error)))
            await stores.lessons.fail(row.id, f"telegram: {error}", final=False)  # retried after a backoff
            LESSONS_FAILED.labels("false").inc()
            return FAILED
        record = await stores.lessons.finish_sending(row.id)
        LESSONS_SENT.labels(level).inc()
        # The learner already has the step, so a failure recording its item is logged, never raised.
        try:
            await stores.items.get_or_create(
                step_item_from(step, topic_content.form_for(nxt.index)), source_lesson_id=record.id
            )
        except SQLAlchemyError as error:
            log.warning("could not record the item for %s: %s", step.item_key, error)
        return OK


async def _went_silent(
    runtime: Runtime, learner: LearnerRecord, level: Cefr, curriculum_version: int, today: date, now: datetime
) -> bool:
    """Record the days the learner left unanswered; True when the silence is long enough to pause the lessons.

    Each unanswered day is `missed_day` evidence carrying the length of the run it ends. After
    INACTIVITY_PAUSE_DAYS such days in a row the course pauses itself and says how to come back, so
    nobody is sent a step, a quiz and a task a day for weeks, and no topic is taught to someone who
    is not there. Today's row is closed: the scheduler stops offering the day, and the count starts
    anew after /resume.
    """
    stores, pause_after = runtime.stores, runtime.settings.inactivity_pause_days
    silent = await stores.practice.silent_days(learner.id, today, limit=max(pause_after, PAUSE_GAP.days))
    for position, missed in enumerate(silent):
        await stores.evidence.record(
            learner.id,
            "missed_day",
            source_ref=f"missed_day:{missed.lesson_id}",
            topic_id=missed.topic_id,
            payload={"day": missed.day.isoformat(), "streak": len(silent) - position},
            at=now,
        )
    if not pause_after or len(silent) < pause_after:
        return False
    closed = await stores.lessons.get(learner.id, today)
    if closed is None or closed.topic_id != PAUSED_DAY:
        # Told first, then paused: a worker that dies in between repeats the note, it never loses it.
        await notify(runtime.sender, learner.telegram_chat_id, INACTIVE_PAUSED)
        await stores.lessons.record_practice_day(
            learner.id, today, day_type=PAUSED_DAY, cefr=level, curriculum_version=curriculum_version
        )
        LEARNERS_PAUSED.labels("inactive").inc()
        log.info("no answer for %d days: the lessons are paused", len(silent))
    await stores.learners.set_paused(learner.telegram_chat_id, True)
    return True


async def _review_instead(runtime: Runtime, learner: LearnerRecord, record: LessonRecord, now: datetime) -> bool:
    """A review quiz from the learner's own cards on a day whose topic could not be written.

    False when nothing went out (a first day has nothing to review, or Telegram refused it): the
    caller then tells the learner the lesson failed.
    """
    try:
        asked = await deliver_review_day(
            runtime.sender,
            runtime.stores,
            learner,
            record,
            now,
            size=DEFAULT_QUIZ_SIZE,
            intro=REVIEW_INSTEAD,
            explain_empty=False,
        )
    except TelegramForbiddenError as error:
        log.info("chat blocked the bot, deactivating: %s", error)
        await runtime.stores.learners.deactivate(learner.telegram_chat_id, "blocked")
        return True  # nobody to tell
    except TelegramError as error:
        log.error("telegram error on the review instead of the lesson: %s", error)
        # Cut short after its quiz was claimed, part of it may be in the chat: no "lesson failed" on top.
        return await runtime.stores.practice.delivery(record.id, "quiz") is not None
    return asked > 0


async def _exam_day(
    runtime: Runtime,
    learner: LearnerRecord,
    level: Cefr,
    curriculum: Curriculum,
    plan: DayPlan,
    today: date,
    now: datetime,
) -> int:
    """Open the day's exam and close the day; with nothing unseen to ask, the day is a review quiz.

    The day's row is written only once the exam's first question is out: a send that failed leaves
    the day open, and the next tick opens the exam again (`start_exam` picks up where it stopped).
    """
    stores = runtime.stores
    try:
        exam = await start_exam(stores, runtime.sender, learner, plan.exam_topic_ids, today, graphs=runtime.graphs)
    except TelegramForbiddenError as error:
        log.info("chat blocked the bot, deactivating: %s", error)
        await stores.learners.deactivate(learner.telegram_chat_id, "blocked")
        return FAILED
    except TelegramError as error:
        log.error("telegram error at the start of the exam: %s", error)
        return FAILED
    started = exam is not None or await stores.exams.last_exam_on(learner.id) == today
    await _practice_day(runtime, learner, level, curriculum, plan, today, now, quiz=not started)
    return OK


def _says_why(plan: DayPlan) -> bool:
    """Whether the step opens with the plan's reason: the Mentor's always does, the policy's only on a
    re-teach. Its ordinary days ("the next step of the course") would repeat the step's own header."""
    return plan.source == "agent" or plan.day_type == "reteach"


async def _practice_day(
    runtime: Runtime,
    learner: LearnerRecord,
    level: Cefr,
    curriculum: Curriculum,
    plan: DayPlan,
    today: date,
    now: datetime,
    *,
    quiz: bool = True,
) -> None:
    """Close a day without a step and, unless `quiz` is off, send its review quiz; a send failure is logged."""
    stores = runtime.stores
    day_type = plan.fallback.day_type if plan.step is not None and plan.fallback is not None else plan.day_type
    record = await stores.lessons.record_practice_day(
        learner.id, today, day_type=day_type, cefr=level, curriculum_version=curriculum.version
    )
    if not quiz or record.topic_id != day_type:  # an earlier row of the day is left alone
        return
    try:
        await deliver_review_day(
            runtime.sender,
            stores,
            learner,
            record,
            now,
            size=quiz_size_for(plan.practice.quiz_size, light=day_type == "light_day"),
            intro=plan.explanation_ru if plan.step is None else "",  # a fallback branch is not what it explains
        )
    except TelegramForbiddenError as error:
        log.info("chat blocked the bot, deactivating: %s", error)
        await stores.learners.deactivate(learner.telegram_chat_id, "blocked")
    except TelegramError as error:
        log.error("telegram error on the review day: %s", error)


async def _day_plan(
    runtime: Runtime,
    learner: LearnerRecord,
    level: Cefr,
    curriculum: Curriculum,
    progress: dict[str, TopicProgress],
    accuracy: dict[str, ItemAccuracy],
    today: date,
    now: datetime,
) -> DayPlan | None:
    """The committed plan for the day; when there is none, the fallback policy's, committed now.

    None means the level's course is finished. The morning never calls a model: a plan the Mentor
    did not make is made by code. A plan that moves on yields to a re-teach owed by answers given
    after it was made.
    """
    record = await runtime.stores.plans.get(learner.id, today)
    if record is not None and record.plan is not None:
        if record.plan.source != "agent":
            return record.plan
        if record.plan.step is not None and not await _sendable(runtime.stores, record.plan.step, progress):
            log.warning("the plan for %s names a step that cannot be sent: the policy plans it", today.isoformat())
            return await build_fallback_plan(runtime, learner, level, curriculum, progress, accuracy, today, now)
        if record.plan.day_type not in ("new_topic", "continue_topic"):
            return record.plan
        fresh = await build_fallback_plan(
            runtime, learner, level, curriculum, progress, accuracy, today, now, rule_days=False
        )
        return fresh if fresh is not None and fresh.day_type == "reteach" else record.plan
    plan = await build_fallback_plan(runtime, learner, level, curriculum, progress, accuracy, today, now)
    if plan is None:
        return None
    return (await runtime.stores.plans.commit(plan, now=now)).plan


async def _sendable(stores: Stores, choice: StepChoice, progress: dict[str, TopicProgress]) -> bool:
    """Whether a planned step still exists and was not sent since the plan was made."""
    here = progress.get(choice.topic_id)
    taught = {row.step_index for row in here.sent if row.variant == "main"} if here is not None else set()
    if choice.variant == "main" and choice.step_index in taught:
        return False
    if choice.content_id is None:
        return True
    content = await stores.contents.get(choice.content_id)
    if content is None or content.status != "ready" or content.topic is None:
        return False
    return content.topic.steps[0].topic_id == choice.topic_id and choice.step_index <= len(content.topic.steps)


async def next_course_step(runtime: Runtime, learner: LearnerRecord, day: date, now: datetime) -> DayPlan | None:
    """The course's next step from the learner's current progress (not committed): what to write ahead.

    A rule day may come before it, but the step is the content the learner needs next either way.
    """
    level = learner.cefr
    curriculum = load_curriculum(level)
    sent = await runtime.stores.lessons.sent_steps(learner.id, level)
    progress = topic_progress(sent)
    accuracy = await _step_accuracy(runtime.stores, learner.id, [step.item_key for step in sent])
    return await build_fallback_plan(runtime, learner, level, curriculum, progress, accuracy, day, now, rule_days=False)


async def build_fallback_plan(
    runtime: Runtime,
    learner: LearnerRecord,
    level: Cefr,
    curriculum: Curriculum,
    progress: dict[str, TopicProgress],
    accuracy: dict[str, ItemAccuracy],
    today: date,
    now: datetime,
    *,
    rule_days: bool = True,
) -> DayPlan | None:
    """The deterministic policy's plan for `today`; with `rule_days` off, the course's next step alone."""
    stores, settings = runtime.stores, runtime.settings
    skipped = await stores.contents.unavailable_topics(
        level, curriculum.version, content_key(settings), max_attempts=settings.job_max_attempts
    )
    course = fallback_plan(
        learner_id=learner.id,
        day=today,
        cefr=level,
        curriculum=curriculum,
        graph=default_graph(),
        progress=progress,
        skipped=skipped,
        accuracy=accuracy,
        known=await stores.knowledge.known_topics(learner.id, now),
        now=now,
        unclear=unclear_items(await stores.evidence.of_kind(learner.id, "feedback", now - FRESH)),
    )
    if course is None or not rule_days:
        return course
    signals = await _day_signals(
        stores, learner, curriculum, progress, today, now, boundary=course.day_type == "new_topic"
    )
    return rule_day(course, signals, curriculum) or course


EXAM_SCAN = 2 * EXAM_BLOCK  # finished topics checked for unseen questions when looking for a block


async def _day_signals(
    stores: Stores,
    learner: LearnerRecord,
    curriculum: Curriculum,
    progress: dict[str, TopicProgress],
    today: date,
    now: datetime,
    *,
    boundary: bool,
) -> DaySignals:
    """What the rule days are decided on: the latest days, the review debt and, where a new topic
    would start (`boundary`), the block a checkpoint exam could cover."""
    earlier = await stores.lessons.delivered_days(learner.id, today)
    last = earlier[-1] if earlier else None
    due = await stores.cards.due(learner.id, now, limit=REVIEW_DAY_DUE)
    block: tuple[str, ...] = ()
    # What costs nothing first (are there topics to examine at all), then the exam's date rules, and
    # only for a day that passes both the topics an exam already covered and what is left to ask.
    if boundary and len(exam_candidates(curriculum, progress, examined=(), day=today)) >= EXAM_BLOCK:
        returned_on = return_day(sent_day.day for sent_day in earlier)
        if not exam_date_violations(today, await stores.exams.last_exam_on(learner.id), returned_on):
            examined = await stores.exams.examined_topics(learner.id)
            candidates = exam_candidates(curriculum, progress, examined=examined, day=today)[:EXAM_SCAN]
            unseen = await unseen_counts(stores, learner, candidates) if len(candidates) >= EXAM_BLOCK else {}
            ready = [topic for topic in candidates if unseen.get(topic, 0) >= MIN_UNSEEN][:EXAM_BLOCK]
            block = tuple(ready) if len(ready) == EXAM_BLOCK else ()
    return DaySignals(
        last_day=last.day if last is not None else None,
        last_day_type=last.kind if last is not None else None,
        due_reviews=len(due),
        exam_topic_ids=block,
    )


async def _executable_step(
    runtime: Runtime, level: Cefr, curriculum: Curriculum, plan: DayPlan
) -> tuple[StepChoice | None, ContentBrief | None]:
    """The step the morning sends: the plan's, or its fallback branch's when ordered content is not ready."""
    choice = plan.step
    if choice is None or any(topic.id == choice.topic_id for topic in curriculum.topics):
        return choice, None
    order = await runtime.stores.orders.by_topic(choice.topic_id, level)
    if order is not None and order.status == "ready" and choice.step_index <= order.brief.steps:
        return choice, order.brief
    log.info("ordered content %s is not ready: the plan's fallback branch runs", choice.topic_id)
    return (plan.fallback.step if plan.fallback is not None else None), None


def _step_of(curriculum: Curriculum, choice: StepChoice, brief: ContentBrief | None = None) -> NextStep | None:
    topic = next((item for item in curriculum.topics if item.id == choice.topic_id), None)
    if topic is None and brief is not None:
        topic = brief_topic(brief, all_topics())
    if topic is None:
        return None
    return NextStep(topic, choice.step_index, choice.variant, choice.content_id, choice.leaving_topic_id)


async def _step_accuracy(stores: Stores, learner_id: int, item_keys: list[str]) -> dict[str, ItemAccuracy]:
    """Per-item accuracy keyed by item key, for the progression's re-teach decision."""
    id_by_key = await stores.items.ids_for_keys(item_keys)
    by_id = await stores.cards.item_accuracy(learner_id, list(id_by_key.values()))
    return {key: by_id[item_id] for key, item_id in id_by_key.items() if item_id in by_id}


def _next_in_topic(
    topic: CurriculumTopic, progress: TopicProgress | None, accuracy: dict[str, ItemAccuracy]
) -> NextStep:
    """The next step within one explicitly chosen topic (the --topic command-line override)."""
    if progress is None:
        return NextStep(topic, 1, "main", None, None)
    slug = reteach_candidate(progress, accuracy)
    if slug is not None:
        index = next(step.step_index for step in progress.sent if step.variant == "main" and step.step_slug == slug)
        return NextStep(topic, index, "alt", progress.content_id, None)
    sent_main = {step.step_index for step in progress.sent if step.variant == "main"}
    index = next((i for i in range(1, progress.step_count + 1) if i not in sent_main), 1)
    return NextStep(topic, index, "main", progress.content_id, None)


async def _send_cheat_sheet(runtime: Runtime, learner: LearnerRecord, level: Cefr, topic_id: str) -> None:
    """Send the finished topic's cheat sheet once, with the learner's weak points; failures are logged."""
    stores = runtime.stores
    try:
        rows = [step for step in await stores.lessons.sent_steps(learner.id, level) if step.topic_id == topic_id]
        if not rows or rows[0].content_id is None:
            return
        last = max(rows, key=lambda step: (step.lesson_date, step.lesson_id))
        delivery = await stores.practice.claim_delivery(last.lesson_id, "summary", 0)
        if delivery is None:  # already sent
            return
        content = await stores.contents.get(rows[0].content_id)
        if content is None or content.topic is None:
            return
        topic_content = content.topic
        keys = topic_content.item_keys()
        accuracy = await _step_accuracy(stores, learner.id, keys)
        key_by_id = {item_id: key for key, item_id in (await stores.items.ids_for_keys(keys)).items()}
        errors: dict[str, list[ErrorRecord]] = {}
        for error in await stores.practice.errors_for_items(learner.id, list(key_by_id)):
            if error.item_id is not None and error.item_id in key_by_id:
                errors.setdefault(key_by_id[error.item_id], []).append(error)
        latest = await stores.profiles.latest(learner.id)
        reflection = current_reflection(latest.profile if latest is not None else None, datetime.now(UTC))
        focus = reflection.focus_points if reflection is not None else []
        weak = weak_points_for_topic(topic_content.steps, accuracy, errors, focus)
        message_ids = [
            await runtime.sender.send_text(learner.telegram_chat_id, message)
            for message in render_cheat_sheet(topic_content.summary, weak)
        ]
        await stores.practice.mark_sent(delivery.id, message_ids)
    except (TelegramError, SQLAlchemyError) as error:
        log.warning("could not send the cheat sheet for %s: %s", topic_id, error)


async def _finish_course(
    runtime: Runtime, learner: LearnerRecord, level: Cefr, progress: dict[str, TopicProgress]
) -> None:
    """At the end of the course, send the last finished topic's cheat sheet before deactivating."""
    done = [topic_id for topic_id, prog in progress.items() if is_done(prog)]
    if done:
        last = max(done, key=lambda topic_id: max(step.lesson_date for step in progress[topic_id].sent))
        await _send_cheat_sheet(runtime, learner, level, last)


async def preview_topic(
    settings: Settings,
    *,
    topic_id: str,
    level: Cefr,
    sender: Sender | None = None,
    chat_id: str | None = None,
) -> int:
    """Write (and print) the topic `topic_id` without the database.

    With a `sender` (a send run with `--no-store`) every step and the cheat sheet go to the chat at
    once, which shows the whole topic as a learner would get it over several days.
    """
    curriculum = load_curriculum(level)
    topic = next((item for item in curriculum.topics if item.id == topic_id), None)
    if topic is None:
        log.error("unknown topic %r", topic_id)
        return USAGE
    session = await run_topic_session(topic, settings, cefr=level, curriculum_version=curriculum.version)
    log.info("topic %s run: %s", topic.id, session.report.summary())
    content = session.content
    if content is None:
        log.error("topic %s failed: %s", topic.id, session.report.error)
        return FAILED
    print(content.model_dump_json(indent=2, ensure_ascii=False))
    if sender is None or chat_id is None:
        return OK
    messages = [render_step(step) for step in content.steps] + render_cheat_sheet(content.summary, [])
    try:
        for message in messages:
            await sender.send_text(chat_id, message)
    except TelegramError as error:
        log.error("telegram error: %s", error)
        return FAILED
    log.info("sent %d message(s) to Telegram chat %s", len(messages), chat_id)
    return OK


@asynccontextmanager
async def open_sender(settings: Settings) -> AsyncIterator[Sender]:
    """A bot for one command-line run, closed afterwards."""
    bot = make_bot(settings)
    try:
        yield Sender(bot)
    finally:
        await bot.session.close()


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Research a topic, write the lesson and send it to Telegram.")
    parser.add_argument("--topic", help="topic id from the level's curriculum file (default: the learner's next one)")
    parser.add_argument("--date", type=date.fromisoformat, help="the lesson's day, YYYY-MM-DD (default: today)")
    parser.add_argument("--no-send", action="store_true", help="write --topic and print it; nothing is sent or stored")
    parser.add_argument(
        "--no-store", action="store_true", help="do not read or record lessons in the database (implied by --no-send)"
    )
    parser.add_argument(
        "--level",
        choices=list(CEFR_LEVELS),
        help="CEFR level to teach (default: the learner's saved choice, else LEARNER_CEFR)",
    )
    parser.add_argument("--chat", help="the learner's chat id (default: TELEGRAM_CHAT_ID)")
    return parser


async def _run(settings: Settings, args: argparse.Namespace) -> int:
    send = not args.no_send
    chat_id = args.chat or settings.telegram_chat_id
    # Fail before spending LLM calls on a lesson we could not deliver.
    if send and not (settings.telegram_bot_token.get_secret_value() and chat_id):
        log.error("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID (or --chat) must be set (or pass --no-send)")
        return USAGE
    async with AsyncExitStack() as stack:
        stores: Stores | None = None
        if send and not args.no_store:
            stores = await stack.enter_async_context(open_stores(settings))
            if stores is None:
                log.error("DATABASE_URL must be set (or pass --no-store)")
                return USAGE
        sender = await stack.enter_async_context(open_sender(settings)) if send else None
        if stores is None:
            if not args.topic:  # a learner's next lesson is in the database: a preview needs its topic named
                log.error("pass --topic: without the database there is no learner whose next lesson to pick")
                return USAGE
            level = cast(Cefr, args.level or settings.learner_cefr)
            return await preview_topic(settings, topic_id=args.topic, level=level, sender=sender, chat_id=chat_id)
        assert sender is not None
        learner = await stores.learners.get_or_create(chat_id, settings.learner_cefr, settings.default_schedule())
        today = args.date or local_now(learner.timezone, datetime.now(UTC)).date()
        cefr = resolve_cefr(args.level, learner, settings.learner_cefr)
        with bind(chat_id=chat_id):
            return await run_lesson_for_learner(
                Runtime(settings, stores, sender), learner, today, topic_id=args.topic, cefr=cefr
            )
    return OK  # unreachable; keeps mypy's return analysis simple


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    settings = get_settings()
    configure_logging(settings)
    # Tracing is a no-op unless OTEL_EXPORTER_OTLP_ENDPOINT is set; shutdown() flushes
    # the batched spans, which matters because this process exits right after main().
    provider = configure_tracing(settings)
    try:
        return asyncio.run(_run(settings, args))
    finally:
        if provider is not None:
            provider.shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
