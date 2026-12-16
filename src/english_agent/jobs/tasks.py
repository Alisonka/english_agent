"""The jobs. Each one is thin: it binds log fields, calls a service, and clears its de-duplication key.

Every job is safe to run twice: lessons and content are claimed in PostgreSQL, practice blocks
are claimed per lesson and kind, a translation is graded only while pending, profiles are
append-only with a change check.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta

from taskiq import TaskiqDepends

from english_agent.arbiter import arbitrate
from english_agent.examiner import continue_exam
from english_agent.grading import give_up_grading, grade_answer, refresh_profile_safely
from english_agent.interlocutor import make_tutor
from english_agent.jobs.broker import BATCH_QUEUE, DELIVERY_QUEUE, INTERACTIVE_QUEUE, broker
from english_agent.jobs.dedup import (
    arbiter_key,
    content_key_for,
    digest_key,
    enqueue,
    exam_key,
    grading_key,
    lesson_key,
    mentor_key,
    practice_key,
    profile_key,
)
from english_agent.jobs.deps import WorkerDeps, worker_deps
from english_agent.jobs.planner import plan_tick
from english_agent.llm import AnthropicLLM
from english_agent.logs import bind
from english_agent.mentor import run_mentor_session
from english_agent.models.cefr import Cefr
from english_agent.models.curriculum import load_curriculum
from english_agent.pipeline import ensure_content, next_course_step, run_lesson_for_learner, write_ordered_content
from english_agent.practice import deliver_practice_to
from english_agent.progress import send_digest
from english_agent.tracing import mark_learner

log = logging.getLogger(__name__)

# How long a de-duplication key outlives a worker that died holding it.
LESSON_KEY_TTL = 30 * 60
MENTOR_KEY_TTL = 15 * 60  # one session; its window is 10 minutes
PRACTICE_KEY_TTL = 10 * 60
GRADING_KEY_TTL = 10 * 60
PROFILE_KEY_TTL = 5 * 60  # a refresh may include a Reflector call
CONTENT_KEY_TTL = 40 * 60
LESSON_TIMEOUT_SECONDS = 25 * 60  # research + writing + sending; past this the claim is taken over


@asynccontextmanager
async def _job(
    deps: WorkerDeps, key: str, *, learner_id: int | None = None, day: date | None = None, **fields: object
) -> AsyncIterator[None]:
    """Log fields for the job's lines and the learner on its trace; the key is cleared whatever
    happens, so the next tick may retry."""
    try:
        if learner_id is not None:
            mark_learner(learner_id, day)
            fields["learner_id"] = learner_id
        with bind(job_key=key, **fields):
            yield
    finally:
        await deps.dedup.release(key)


@asynccontextmanager
async def _erased_if_forgotten(deps: WorkerDeps, learner_id: int) -> AsyncIterator[None]:
    """For a job that saves a learner's words in LangGraph's tables, where no foreign key refuses a learner who
    is gone: when they confirmed /forget while it ran, what it saved after that is erased as it ends."""
    try:
        yield
    finally:
        graphs = deps.runtime.graphs
        if graphs is not None and await deps.runtime.stores.learners.get_by_id(learner_id) is None:
            await graphs.erase_learner(learner_id)


@broker.task(task_name="schedule_tick", queue_name=INTERACTIVE_QUEUE, schedule=[{"cron": "* * * * *"}])
async def schedule_tick(deps: WorkerDeps = TaskiqDepends(worker_deps)) -> None:
    """Every minute: enqueue what is due. Enqueueing is de-duplicated, so overlapping ticks are harmless."""
    now = datetime.now(UTC)
    runtime = deps.runtime
    plan = await plan_tick(runtime, now)
    sent = 0
    for learner_id, day in plan.lessons:
        sent += await enqueue(
            deps.dedup, lesson_key(learner_id, day), LESSON_KEY_TTL, deliver_lesson, learner_id, day.isoformat()
        )
    for learner_id, day in plan.practice:
        sent += await enqueue(
            deps.dedup, practice_key(learner_id, day), PRACTICE_KEY_TTL, deliver_practice, learner_id, day.isoformat()
        )
    for learner_id, day in plan.mentor:
        sent += await enqueue(
            deps.dedup, mentor_key(learner_id, day), MENTOR_KEY_TTL, plan_day, learner_id, day.isoformat()
        )
    for learner_id, day in plan.digests:
        sent += await enqueue(
            deps.dedup, digest_key(learner_id, day), PRACTICE_KEY_TTL, weekly_digest, learner_id, day.isoformat()
        )
    for answer_id in plan.gradings:
        sent += await enqueue(deps.dedup, grading_key(answer_id), GRADING_KEY_TTL, grade_translation, answer_id)
    for answer_id in plan.abandoned_gradings:
        log.warning("grading of answer %s gave up after its attempts", answer_id)
        await give_up_grading(runtime.stores, runtime.sender, answer_id, "grading did not finish")
    closed = await runtime.stores.lessons.close_past((now - timedelta(days=2)).date())
    if sent or closed or plan.abandoned_gradings:
        log.info("tick: %d job(s) enqueued, %d past day(s) closed", sent, closed)
    if deps.ticks is not None:
        await deps.ticks.mark(now.timestamp())


@broker.task(task_name="deliver_lesson", queue_name=DELIVERY_QUEUE)
async def deliver_lesson(learner_id: int, day: str, deps: WorkerDeps = TaskiqDepends(worker_deps)) -> int:
    lesson_day = date.fromisoformat(day)
    async with _job(deps, lesson_key(learner_id, lesson_day), learner_id=learner_id, day=lesson_day):
        learner = await deps.runtime.stores.learners.get_by_id(learner_id)
        if learner is None or not learner.receives_lessons:
            return 0
        with bind(chat_id=learner.telegram_chat_id):
            async with asyncio.timeout(LESSON_TIMEOUT_SECONDS):
                return await run_lesson_for_learner(deps.runtime, learner, lesson_day)


@broker.task(task_name="plan_day", queue_name=BATCH_QUEUE)
async def plan_day(learner_id: int, day: str, deps: WorkerDeps = TaskiqDepends(worker_deps)) -> str:
    """The Mentor's session for one learner's `day` (or the fallback plan when it cannot plan)."""
    plan_for = date.fromisoformat(day)
    async with (
        _job(deps, mentor_key(learner_id, plan_for), learner_id=learner_id, day=plan_for),
        _erased_if_forgotten(deps, learner_id),
    ):
        runtime = deps.runtime
        learner = await runtime.stores.learners.get_by_id(learner_id)
        if learner is None or not learner.receives_lessons or deps.mentor is None:
            return "skipped"
        settings = runtime.settings
        llm = AnthropicLLM(settings, model=settings.mentor_model, effort=settings.mentor_effort, client=runtime.client)
        diagnostician = (
            AnthropicLLM(
                settings, model=settings.reflector_model, effort=settings.reflector_effort, client=runtime.client
            )
            if settings.reflector_model
            else None
        )
        composer = None
        if settings.writer_model and settings.critic_model:
            composer = (
                AnthropicLLM(settings, model=settings.writer_model, client=runtime.client),
                AnthropicLLM(
                    settings, model=settings.critic_model, effort=settings.critic_effort, client=runtime.client
                ),
            )
        with bind(chat_id=learner.telegram_chat_id):
            return await run_mentor_session(
                runtime,
                deps.mentor,
                learner,
                plan_for,
                datetime.now(UTC),
                llm=llm,
                diagnostician_llm=diagnostician,
                composer_llms=composer,
            )


@broker.task(task_name="deliver_practice", queue_name=DELIVERY_QUEUE)
async def deliver_practice(learner_id: int, day: str, deps: WorkerDeps = TaskiqDepends(worker_deps)) -> str | None:
    lesson_day = date.fromisoformat(day)
    async with _job(deps, practice_key(learner_id, lesson_day), learner_id=learner_id, day=lesson_day):
        runtime = deps.runtime
        learner = await runtime.stores.learners.get_by_id(learner_id)
        if learner is None or not learner.receives_lessons:
            return None
        return await deliver_practice_to(
            runtime.sender, runtime.settings, runtime.stores, learner, lesson_day, datetime.now(UTC)
        )


@broker.task(task_name="weekly_digest", queue_name=DELIVERY_QUEUE)
async def weekly_digest(learner_id: int, day: str, deps: WorkerDeps = TaskiqDepends(worker_deps)) -> bool:
    """One learner's Sunday digest: where they stand and how the week went. Sent once, counted by code."""
    sunday = date.fromisoformat(day)
    async with _job(deps, digest_key(learner_id, sunday), learner_id=learner_id, day=sunday):
        runtime = deps.runtime
        learner = await runtime.stores.learners.get_by_id(learner_id)
        if learner is None or not learner.receives_lessons:
            return False
        with bind(chat_id=learner.telegram_chat_id):
            return await send_digest(runtime.stores, runtime.sender, learner, sunday, datetime.now(UTC))


@broker.task(task_name="grade_translation", queue_name=INTERACTIVE_QUEUE, retry_on_error=True)
async def grade_translation(answer_id: int, deps: WorkerDeps = TaskiqDepends(worker_deps)) -> bool:
    async with _job(deps, grading_key(answer_id), answer_id=answer_id):
        # The profile refresh may call the Reflector: it runs on the batch queue, not in this learner-facing job.
        async def refresh_later(learner_id: int) -> None:
            await enqueue(deps.dedup, profile_key(learner_id), PROFILE_KEY_TTL, refresh_profile, learner_id)

        return await grade_answer(
            deps.runtime.stores, deps.runtime.sender, deps.grade, answer_id, retry_transient=True, refresh=refresh_later
        )


@broker.task(task_name="arbitrate_dispute", queue_name=INTERACTIVE_QUEUE, retry_on_error=True)
async def arbitrate_dispute(answer_id: int, deps: WorkerDeps = TaskiqDepends(worker_deps)) -> str:
    async with _job(deps, arbiter_key(answer_id), answer_id=answer_id):
        if deps.arbiter is None:
            return "off"
        return await arbitrate(deps.runtime.stores, deps.runtime.sender, deps.arbiter, answer_id)


@broker.task(task_name="answer_tutor_question", queue_name=INTERACTIVE_QUEUE)
async def answer_tutor_question(learner_id: int, text: str, deps: WorkerDeps = TaskiqDepends(worker_deps)) -> None:
    runtime = deps.runtime
    tutor = make_tutor(runtime.settings, runtime.stores, runtime.sender, runtime.client, runtime.graphs)
    if tutor is not None:
        mark_learner(learner_id)
        with bind(learner_id=learner_id):
            async with _erased_if_forgotten(deps, learner_id):
                await tutor(learner_id, text)


@broker.task(task_name="continue_exam", queue_name=INTERACTIVE_QUEUE)
async def continue_exam_job(exam_id: int, deps: WorkerDeps = TaskiqDepends(worker_deps)) -> str:
    async with _job(deps, exam_key(exam_id), exam_id=exam_id):
        runtime = deps.runtime
        settings = runtime.settings
        writer = (
            AnthropicLLM(settings, model=settings.examiner_model, client=runtime.client)
            if settings.examiner_model
            else None
        )
        return await continue_exam(runtime.stores, runtime.sender, exam_id, writer, graphs=runtime.graphs)


@broker.task(task_name="refresh_profile", queue_name=BATCH_QUEUE, retry_on_error=True)
async def refresh_profile(learner_id: int, deps: WorkerDeps = TaskiqDepends(worker_deps)) -> None:
    async with _job(deps, profile_key(learner_id), learner_id=learner_id):
        await refresh_profile_safely(deps.runtime.stores, learner_id, deps.reflect)


@broker.task(task_name="prewarm_content", queue_name=BATCH_QUEUE, schedule=[{"cron": "17 */6 * * *"}])
async def prewarm_content(deps: WorkerDeps = TaskiqDepends(worker_deps)) -> int:
    """Write ahead the next lesson of every active learner, so their send time never waits for the model."""
    runtime = deps.runtime
    now = datetime.now(UTC)
    wanted: set[tuple[str, Cefr]] = set()
    for learner in await runtime.stores.learners.list_active():
        # The step the course sends next, whatever day comes before it; a topic in progress has its content.
        plan = await next_course_step(runtime, learner, now.date(), now)
        step = plan.step if plan is not None else None
        if step is not None and step.content_id is None:
            wanted.add((step.topic_id, learner.cefr))
    queued = 0
    for topic_id, cefr in sorted(wanted):
        queued += await enqueue(
            deps.dedup, content_key_for(topic_id, cefr), CONTENT_KEY_TTL, generate_content, topic_id, cefr
        )
    log.info("prewarm: %d topic(s) wanted, %d job(s) enqueued", len(wanted), queued)
    return queued


@broker.task(task_name="write_ordered_content", queue_name=BATCH_QUEUE, schedule=[{"cron": "*/20 * * * *"}])
async def write_ordered_content_job(deps: WorkerDeps = TaskiqDepends(worker_deps)) -> int:
    """The remedial and contrast lessons the Mentor ordered: written in the background, ready by morning."""
    if not await deps.dedup.claim("orders", CONTENT_KEY_TTL):
        return 0
    async with _job(deps, "orders"):
        return await write_ordered_content(deps.runtime, datetime.now(UTC))


@broker.task(task_name="generate_content", queue_name=BATCH_QUEUE, retry_on_error=True)
async def generate_content(topic_id: str, cefr: Cefr, deps: WorkerDeps = TaskiqDepends(worker_deps)) -> str | None:
    async with _job(deps, content_key_for(topic_id, cefr), topic_id=topic_id, cefr=cefr):
        curriculum = load_curriculum(cefr)
        topic = next((item for item in curriculum.topics if item.id == topic_id), None)
        if topic is None:
            return None
        # Past the claim's stale time another worker may take the topic over: stop writing by then.
        async with asyncio.timeout(deps.runtime.settings.content_generation_stale_minutes * 60):
            record = await ensure_content(deps.runtime, topic, cefr, curriculum.version)
        return None if record is None else record.status


@broker.task(task_name="mentor_maintenance", queue_name=BATCH_QUEUE, schedule=[{"cron": "41 * * * *"}])
async def mentor_maintenance(deps: WorkerDeps = TaskiqDepends(worker_deps)) -> int:
    """Across all learners: score the expectations that came due and close stale hypotheses."""
    if deps.mentor is None or deps.runtime.settings.mentor_mode == "off":
        return 0
    now = datetime.now(UTC)
    checked = await deps.mentor.memory.check_due_expectations(now.date(), now)
    closed = await deps.mentor.memory.close_stale(now)
    if checked or closed:
        log.info("mentor memory: %d expectation(s) scored, %d hypothesis(es) closed", checked, closed)
    return checked + closed
