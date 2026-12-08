"""What learners say about what they get, and where each word leads.

Two questions are asked with buttons: under a finished quiz, how hard it was; under a step,
whether it was clear. A press is one `feedback` evidence row (the first press on a message
counts, then its buttons go away), so the Mentor reads it with everything else, and code acts
on it without a model:

- the quizzes aim easier questions at a learner who said "hard" and harder ones after "easy"
  (`quiz_aim`), while that word is fresh;
- a step that was not clear is explained again, in other words, on the next step day
  (`unclear_items` feeds the progression's re-teach);
- "hard" is also a reason for a Mentor session (`mentor_triggers`).
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date, datetime, timedelta

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from english_agent.metrics import FEEDBACK
from english_agent.models.storage import EvidenceRecord, LearnerRecord, LessonRecord
from english_agent.practice_select import TARGET_SUCCESS
from english_agent.storage.repositories import Stores

PREFIX = "fb:"
FRESH = timedelta(days=14)  # how long a learner's word is acted on
# The chance of a right answer the next quizzes aim at after the learner's word on the last one.
AIM = {"easy": TARGET_SUCCESS - 0.1, "hard": TARGET_SUCCESS + 0.1}
QUIZ_WORDS = {"easy": "😌 Легко", "ok": "👌 В самый раз", "hard": "🥵 Сложно"}
STEP_WORDS = {"clear": "👍 Понятно", "unclear": "🤔 Непонятно"}
WORDS = {"quiz": QUIZ_WORDS, "step": STEP_WORDS}


def _keyboard(about: str, day: date) -> InlineKeyboardMarkup:
    buttons = [
        InlineKeyboardButton(text=label, callback_data=f"{PREFIX}{about}:{day.isoformat()}:{value}")
        for value, label in WORDS[about].items()
    ]
    return InlineKeyboardMarkup(inline_keyboard=[buttons])


def quiz_keyboard(day: date) -> InlineKeyboardMarkup:
    """Under the result of the quiz of `day`: was it easy, about right or hard."""
    return _keyboard("quiz", day)


def step_keyboard(day: date) -> InlineKeyboardMarkup:
    """Under the step of `day`: was it clear."""
    return _keyboard("step", day)


def parse(data: str) -> tuple[str, date, str] | None:
    """A button's callback data as (about, the lesson's day, the word); None when it is not one of ours."""
    parts = data.removeprefix(PREFIX).split(":")
    if not data.startswith(PREFIX) or len(parts) != 3 or parts[2] not in WORDS.get(parts[0], {}):
        return None
    try:
        return parts[0], date.fromisoformat(parts[1]), parts[2]
    except ValueError:
        return None


async def take(
    stores: Stores, learner: LearnerRecord, about: str, day: date, value: str, now: datetime
) -> LessonRecord | None:
    """Record the press as evidence and return the day's row; None when the learner has no such
    day or has said their word on it already."""
    record = await stores.lessons.get(learner.id, day)
    if record is None or (about == "step" and record.status != "sent"):
        return None
    step_day = record.status == "sent"  # a day without a step keeps its day type where the topic would be
    payload: dict[str, object] = {"about": about, "value": value, "lesson_id": record.id}
    if about == "step":
        payload |= {"item_key": record.item_key, "variant": record.variant}
    said = await stores.evidence.record(
        learner.id,
        "feedback",
        source_ref=f"feedback:{about}:{record.id}",
        topic_id=record.topic_id if step_day else None,
        payload=payload,
        at=now,
    )
    if not said:
        return None
    FEEDBACK.labels(about, value).inc()
    return record


def _said(rows: Iterable[EvidenceRecord], about: str) -> list[EvidenceRecord]:
    mine = [row for row in rows if row.kind == "feedback" and row.cancelled_at is None]
    return sorted((row for row in mine if row.payload.get("about") == about), key=lambda row: row.occurred_at)


def quiz_aim(rows: Iterable[EvidenceRecord]) -> float:
    """The chance of a right answer the learner's quizzes aim at, from their latest word on a quiz."""
    said = _said(rows, "quiz")
    return AIM.get(str(said[-1].payload.get("value")), TARGET_SUCCESS) if said else TARGET_SUCCESS


def unclear_items(rows: Iterable[EvidenceRecord]) -> frozenset[str]:
    """Item keys of the steps the learner said were not clear."""
    return frozenset(
        str(row.payload["item_key"])
        for row in _said(rows, "step")
        if row.payload.get("value") == "unclear" and row.payload.get("item_key")
    )
