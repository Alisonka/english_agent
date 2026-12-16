"""What the bot's handlers depend on, and where they hand off slow work.

Handlers must answer within milliseconds: grading a translation takes a model call, so a
handler only stores the answer and calls `JobDispatcher.grade_translation(answer_id)`. The
bot's dispatcher puts the work on the job queue (`jobs.dispatch.TaskiqJobs`); tests pass their own.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from english_agent.config import Settings
from english_agent.storage.graphs import GraphStorage
from english_agent.storage.repositories import Stores
from english_agent.telegram.sender import Sender


class JobDispatcher(Protocol):
    async def grade_translation(self, answer_id: int) -> None: ...

    async def refresh_profile(self, learner_id: int) -> None: ...

    async def arbitrate(self, answer_id: int) -> None: ...

    async def answer_question(self, learner_id: int, text: str) -> None: ...

    async def continue_exam(self, exam_id: int) -> None: ...


@dataclass(frozen=True)
class BotDeps:
    settings: Settings
    stores: Stores
    sender: Sender
    jobs: JobDispatcher
    available_levels: list[str]
    graphs: GraphStorage | None = None  # what /forget erases beside the tables
