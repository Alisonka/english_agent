"""What the operator's tools answer with (`english_agent.ops`): compact views, not table rows.

Nothing here is stored: each view is assembled from the tables on request.
"""

from __future__ import annotations

from datetime import date
from typing import Any

from pydantic import BaseModel, Field


class Overview(BaseModel):
    """The system at a glance: who is studying, what went out, what is stuck."""

    learners: dict[str, int]  # "receiving", "paused", "not started", "deactivated: <reason>" -> learners
    receiving_by_level: dict[str, int]
    lessons: dict[str, dict[str, int]]  # day -> lesson row status -> rows, the last three days
    plans: dict[str, dict[str, int]]  # day -> who planned it ("agent", "fallback", "open") -> rows
    content: dict[str, int]  # shared content by status
    orders: dict[str, int]  # ordered remedial and contrast lessons by status
    gradings_pending: int


class DayLine(BaseModel):
    """One day of one learner in one line each: what was sent and what came back."""

    day: date
    what: str  # "<topic> step 2/3", "<topic> step 1/3 (re-teach)", or the day type of a day without a step
    status: str  # the day's row: pending, sending, sent, failed, skipped
    error: str | None = None
    quiz: str | None = None  # None: no quiz went out
    translation: str | None = None  # None: no translation task went out


class LearnerView(BaseModel):
    """One learner under their row id; the Telegram chat id finds a learner but is never sent back."""

    learner_id: int
    cefr: str
    state: str  # "receiving", "paused", "not started", "deactivated: <reason>"
    schedule: str
    goal: str | None
    interests: list[str]
    ability: float | None  # None until the first graded answer
    answers: int
    current: str | None  # the step sent last
    topics: dict[str, int]  # element status -> topics
    shaky: list[str]
    due_reviews: int
    focus: list[str]  # what keeps going wrong, from the current diagnosis
    days: list[DayLine]  # the latest days, newest first


class DayView(BaseModel):
    """Why one learner got what they got on one day, and what they did with it."""

    line: DayLine | None  # None: nothing was sent or closed that day
    plan_state: str | None  # None: the day has no plan row
    plan: dict[str, Any] | None  # the committed day plan: type, step, reason, cited evidence
    trajectory: list[dict[str, Any]] | None  # a Mentor session's tool calls, results and refusals
    evidence: list[dict[str, Any]] = Field(default_factory=list)  # what the learner did that day


class StepFeedback(BaseModel):
    item_key: str  # <topic>:<step slug>
    clear: int
    unclear: int


class FeedbackView(BaseModel):
    """What learners said with the feedback buttons since a day, and where their questions gather."""

    since: date
    quizzes: dict[str, int]  # "easy", "ok", "hard" -> quizzes called that
    steps: list[StepFeedback]  # the steps most often called unclear first
    asked_about: dict[str, int]  # topic -> learners who asked the tutor about it, the most asked first


class ProductView(BaseModel):
    """How the course is doing since a day: do learners answer, stay, remember, and accept their grades."""

    since: date
    steps_sent: int
    quizzes: dict[str, int]  # "sent", "answered" (at least one vote), "finished" (every question)
    translations: dict[str, int]  # "sent", "answered", "graded"
    day_types: dict[str, int]  # the days planned since then, by day type
    # Reviews of a card that was due, answered right: what the schedule aims at FSRS_DESIRED_RETENTION.
    due_reviews: dict[str, int]  # "answered", "right"
    grading: dict[str, int]  # "sentences" graded, "disputes", sentences "overturned" by the Arbiter
    # Of every learner who started at least N days ago, those who answered on day N or later (all time).
    retention: dict[str, dict[str, int]]  # "D7" | "D30" -> {"started", "stayed"}


class ContentRun(BaseModel):
    content_id: int
    topic_id: str
    cefr: str
    status: str
    attempts: int
    error: str | None
    run: str | None  # the content run's one-line report: calls, cost, time, rewrites, blocking issues
