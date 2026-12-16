"""When is what due: pure decisions over learners and the light state of their day.

The scheduler calls these every minute for every active learner and enqueues a job for each
"yes"; the job itself re-checks under a database claim, so a stale or duplicate "yes" costs a
no-op, never a second message. Everything here is a function of its arguments, so the rules
are tested across time zones and failure states without a database.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

from english_agent.config import Settings
from english_agent.models.schedule import in_daily_window, local_now
from english_agent.models.storage import LearnerRecord, LessonState, PracticeKind

MAX_RETRY_BACKOFF_MINUTES = 60
SUNDAY = 6
DIGEST_TIME = time(20, 0)  # the weekly digest goes out on Sunday evening, the learner's own time
DIGEST_HOURS = 2  # and is not sent later than this: a restart inside the window still sends it


def retry_backoff(attempts: int) -> timedelta:
    """Wait after a failed delivery attempt: 2, 4, 8 ... minutes, at most an hour."""
    return timedelta(minutes=min(2 ** max(attempts, 1), MAX_RETRY_BACKOFF_MINUTES))


def lesson_due(learner: LearnerRecord, state: LessonState | None, now: datetime, settings: Settings) -> bool:
    """Whether to (re)start the delivery of the learner's lesson for their local today.

    Inside [send time, send time + LESSON_CATCH_UP_HOURS) of the learner's local day, once the
    course has started, while the learner is active and not paused, and then:

    - no row yet: due;
    - sent or skipped: never again that day;
    - failed: after a backoff, while attempts are left (a Telegram outage, a crashed send);
    - pending or sending: when the claim was released or its worker looks dead.
    """
    if not learner.receives_lessons or learner.curriculum_started_on is None:
        return False
    local = local_now(learner.timezone, now)
    if local.date() < learner.curriculum_started_on:
        return False
    if not in_daily_window(local, learner.lesson_send_time, settings.lesson_catch_up_hours):
        return False
    if state is None:
        return True
    if state.status in ("sent", "skipped"):
        return False
    if state.claimed_at is None:
        return True
    if state.status == "failed":
        return state.attempts < settings.job_max_attempts and now >= state.claimed_at + retry_backoff(state.attempts)
    return now >= state.claimed_at + timedelta(minutes=settings.lesson_claim_stale_minutes)


def lesson_still_comes_today(
    learner: LearnerRecord, state: LessonState | None, now: datetime, settings: Settings
) -> bool:
    """Whether a learner who receives lessons (again) still gets one today: what /resume tells them.

    Not when the day's row is closed (the lesson went out, or the day was skipped), nor once the
    send window of `lesson_due` has passed.
    """
    if state is not None and state.status in ("sent", "skipped"):
        return False
    local = local_now(learner.timezone, now)
    start = learner.lesson_send_time.hour * 60 + learner.lesson_send_time.minute
    return local.hour * 60 + local.minute < min(start + settings.lesson_catch_up_hours * 60, 24 * 60)


def digest_due(learner: LearnerRecord, now: datetime) -> date | None:
    """The Sunday whose weekly digest is due for the learner at `now`, or None.

    Once a week: `digest_sent_on` is the claim the job takes before it sends.
    """
    if not learner.receives_lessons:
        return None
    local = local_now(learner.timezone, now)
    if local.weekday() != SUNDAY or not in_daily_window(local, DIGEST_TIME, DIGEST_HOURS):
        return None
    if learner.digest_sent_on is not None and learner.digest_sent_on >= local.date():
        return None
    return local.date()


def practice_due(
    learner: LearnerRecord,
    state: LessonState | None,
    claimed: set[PracticeKind],
    now: datetime,
    settings: Settings,
) -> bool:
    """Whether a practice block of today's lesson may be due: a cheap filter before the exact check.

    The job runs `practice.due_practice` on the full lesson (the gap after the quiz, whether the
    lesson has practice at all); this only spares a job for learners with nothing left to send.
    """
    if not learner.receives_lessons or state is None or state.status != "sent" or state.sent_at is None:
        return False
    local = local_now(learner.timezone, now)
    if local.time() >= settings.practice_cutoff_time:
        return False
    if "quiz" not in claimed:
        return now >= state.sent_at + timedelta(minutes=learner.quiz_delay_minutes)
    if "translation" not in claimed:
        return local.time() >= learner.translation_send_time
    return False
