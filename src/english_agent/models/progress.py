"""Where a learner stands (`english_agent.progress`): counted from the tables on request, never stored."""

from __future__ import annotations

from pydantic import BaseModel, Field

from english_agent.models.cefr import Cefr


class WeekAnswers(BaseModel):
    """Seven days of graded answers."""

    answers: int = 0
    correct: int = 0
    days: int = 0  # days with at least one answer

    @property
    def accuracy(self) -> float | None:
        return self.correct / self.answers if self.answers else None


class Progress(BaseModel):
    cefr: Cefr
    topics_total: int  # topics of the level's course
    topics_done: int  # of them, every step sent
    topics_known: int  # of them, known by the learner model (credited, mastered, confirmed)
    current: str | None = None  # the topic in progress and how far it went
    streak: int = 0  # days in a row with an answer, up to today
    week: WeekAnswers = Field(default_factory=WeekAnswers)
    week_before: WeekAnswers = Field(default_factory=WeekAnswers)
    cards: int = 0  # items in spaced repetition
    due: int = 0  # of them, due for a review now
    focus: list[str] = Field(default_factory=list)  # what keeps going wrong, from the current diagnosis

    @property
    def empty(self) -> bool:
        """Nothing to show yet: no step went out and nothing was answered."""
        return not (self.topics_done or self.current or self.cards or self.week.answers or self.week_before.answers)
