"""Where a learner stands: what `/progress` shows and the Sunday digest sums up.

Everything is counted from the tables and no model is called: the course position, the topics
the learner model counts as known, the days in a row with an answer, this week's accuracy beside
the week before, the review queue, and what the current diagnosis says keeps going wrong.
"""

from __future__ import annotations

import logging
from collections.abc import Collection
from datetime import date, datetime, timedelta

from english_agent.metrics import DIGESTS
from english_agent.models.curriculum import load_curriculum
from english_agent.models.progress import Progress, WeekAnswers
from english_agent.models.schedule import local_today
from english_agent.models.storage import DayAnswers, LearnerRecord
from english_agent.profile import current_reflection
from english_agent.progression import is_done, topic_progress
from english_agent.storage.repositories import Stores
from english_agent.telegram.render import render_progress
from english_agent.telegram.sender import Sender, TelegramError, TelegramForbiddenError

log = logging.getLogger(__name__)

STREAK_WINDOW = timedelta(days=366)  # how far back the days with an answer are read
WEEK = 7
MAX_FOCUS = 3


def streak(answered: Collection[date], today: date) -> int:
    """Days in a row with an answer, ending today, or yesterday while today is still open."""
    day = today if today in answered else today - timedelta(days=1)
    count = 0
    while day in answered:
        count += 1
        day -= timedelta(days=1)
    return count


def week_ending(days: dict[date, DayAnswers], end: date) -> WeekAnswers:
    """The seven days up to and including `end`."""
    rows = [days[day] for day in (end - timedelta(days=back) for back in range(WEEK)) if day in days]
    return WeekAnswers(
        answers=sum(row.answers for row in rows), correct=sum(row.correct for row in rows), days=len(rows)
    )


async def learner_progress(stores: Stores, learner: LearnerRecord, now: datetime) -> Progress:
    today = local_today(learner.timezone, now)
    days = {
        row.day: row for row in await stores.evidence.daily_answers(learner.id, learner.timezone, now - STREAK_WINDOW)
    }
    course = {topic.id: topic for topic in load_curriculum(learner.cefr).topics}
    progress = topic_progress(await stores.lessons.sent_steps(learner.id, learner.cefr))
    started = [here for topic_id, here in progress.items() if topic_id in course]
    unfinished = [here for here in started if not is_done(here)]
    current = None
    if unfinished:
        here = max(unfinished, key=lambda topic: max(row.lesson_date for row in topic.sent))
        taught = len({row.step_index for row in here.sent if row.variant == "main"})
        current = f"{course[here.topic_id].title_ru} (шаг {taught} из {here.step_count})"
    memory = await stores.cards.memory(learner.id, now)
    latest = await stores.profiles.latest(learner.id)
    reflection = current_reflection(latest.profile if latest is not None else None, now)
    return Progress(
        cefr=learner.cefr,
        topics_total=len(course),
        topics_done=len(started) - len(unfinished),
        topics_known=len(await stores.knowledge.known_topics(learner.id, now) & set(course)),
        current=current,
        streak=streak(days.keys(), today),
        week=week_ending(days, today),
        week_before=week_ending(days, today - timedelta(days=WEEK)),
        cards=len(memory),
        due=sum(1 for card in memory if card.due_at <= now),
        focus=[point.pattern_ru for point in reflection.focus_points[:MAX_FOCUS]] if reflection is not None else [],
    )


async def send_digest(stores: Stores, sender: Sender, learner: LearnerRecord, sunday: date, now: datetime) -> bool:
    """The week's digest for one learner, once: claimed before it is sent. True when it went out.

    A learner who answered nothing that week gets none: a summary of nothing is one more message
    to ignore, and the inactivity pause is what speaks to them.
    """
    if not await stores.learners.claim_digest(learner.id, sunday):
        return False
    progress = await learner_progress(stores, learner, now)
    if not progress.week.answers:
        return False
    try:
        await sender.send_text(learner.telegram_chat_id, render_progress(progress, weekly=True))
    except TelegramForbiddenError as error:
        log.info("chat blocked the bot, deactivating: %s", error)
        await stores.learners.deactivate(learner.telegram_chat_id, "blocked")
        return False
    except TelegramError as error:
        log.warning("could not send the weekly digest: %s", error)
        return False
    DIGESTS.inc()
    return True
