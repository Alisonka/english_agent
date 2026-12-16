"""The operator's read-only views of the running system: what `english_agent.ops_mcp` answers with.

"Why did this learner get that today?", "what is stuck?", "which topics would not write?" are
answered from PostgreSQL, where every fact is: the day's plan with the Mentor's trajectory, the
day's row, what went out and what came back. Nothing here writes, no view takes SQL, and
`open_ops` connects read-only, so the database refuses a write even if a view tried one.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from english_agent.config import Settings
from english_agent.mentor_triggers import evidence_outcome
from english_agent.models.ops import ContentRun, DayView, FeedbackView, LearnerView, Overview, ProductView
from english_agent.models.storage import LearnerRecord
from english_agent.profile import current_reflection
from english_agent.srs import make_scheduler
from english_agent.storage import EvidenceRepo, KnowledgeRepo, Stores, make_engine, make_session_factory, sql_stores
from english_agent.storage.ops import OpsRepo, learner_state

MAX_RESULT_CHARS = 600  # per tool result of a stored trajectory (the Mentor stores them cut the same way)


class NotFound(LookupError):
    """The operator asked about a learner that does not exist."""


@dataclass(frozen=True)
class Ops:
    stores: Stores
    views: OpsRepo
    knowledge: KnowledgeRepo
    evidence: EvidenceRepo

    async def overview(self, now: datetime) -> Overview:
        return await self.views.overview(now.date())

    async def content_runs(self, status: str, limit: int) -> list[ContentRun]:
        return await self.views.content_runs(status, limit)

    async def feedback(self, now: datetime, days: int) -> FeedbackView:
        return await self.views.feedback(now - timedelta(days=days))

    async def product(self, now: datetime, days: int) -> ProductView:
        return await self.views.product(now - timedelta(days=days), now.date())

    async def _learner(self, learner_id: int | None, chat_id: str | None) -> LearnerRecord:
        if learner_id is not None:
            record = await self.stores.learners.get_by_id(learner_id)
        elif chat_id:
            record = await self.stores.learners.get(chat_id)
        else:
            raise NotFound("name the learner: learner_id or chat_id")
        if record is None:
            raise NotFound(f"no learner with learner_id={learner_id} chat_id={chat_id}")
        return record

    async def learner(self, now: datetime, *, learner_id: int | None = None, chat_id: str | None = None) -> LearnerView:
        record = await self._learner(learner_id, chat_id)
        ability = await self.knowledge.ability(record.id)
        statuses = await self.knowledge.topic_statuses(record.id, now)
        sent = await self.stores.lessons.sent_steps(record.id, record.cefr)
        latest = await self.stores.profiles.latest(record.id)
        reflection = current_reflection(latest.profile if latest is not None else None, now)
        last = sent[-1] if sent else None
        return LearnerView(
            learner_id=record.id,
            cefr=record.cefr,
            state=learner_state(
                active=record.is_active,
                paused=record.paused_at is not None,
                started=record.curriculum_started_on is not None,
                reason=record.deactivated_reason,
            ),
            schedule=(
                f"lesson {record.lesson_send_time:%H:%M}, quiz +{record.quiz_delay_minutes} min, "
                f"translation {record.translation_send_time:%H:%M}, {record.timezone}"
            ),
            goal=record.goal,
            interests=record.interests,
            ability=round(ability.overall, 2) if ability is not None else None,
            answers=ability.answers if ability is not None else 0,
            current=f"{last.topic_id} step {last.step_index}/{last.step_count}" if last is not None else None,
            topics=dict(Counter(statuses.values())),
            shaky=sorted(topic for topic, status in statuses.items() if status == "shaky"),
            due_reviews=len(await self.stores.cards.due(record.id, now, limit=200)),
            focus=[point.pattern_ru for point in reflection.focus_points] if reflection is not None else [],
            days=await self.views.day_lines(record.id),
        )

    async def learner_day(self, learner_id: int, day: date) -> DayView:
        record = await self._learner(learner_id, None)
        lines = await self.views.day_lines(record.id, on=day)
        planned = await self.stores.plans.get(record.id, day)
        start = datetime.combine(day, time.min, ZoneInfo(record.timezone))  # the learner's own day
        return DayView(
            line=lines[0] if lines else None,
            plan_state=planned.state if planned is not None else None,
            plan=planned.plan.model_dump(mode="json", exclude={"provenance"})
            if planned is not None and planned.plan is not None
            else None,
            trajectory=planned.trajectory if planned is not None else None,
            evidence=[
                {
                    "id": row.id,
                    "kind": row.kind,
                    "topic": row.topic_id,
                    "at": f"{row.occurred_at.astimezone(start.tzinfo):%H:%M}",
                    "outcome": evidence_outcome(row),
                    "cancelled": row.cancelled_at is not None,
                }
                for row in await self.evidence.since(record.id, start)
                if row.occurred_at < start + timedelta(days=1)
            ],
        )


@asynccontextmanager
async def open_ops(settings: Settings) -> AsyncIterator[Ops]:
    """The views over DATABASE_URL (the server's database through an SSH tunnel, usually), read-only."""
    engine = make_engine(settings, read_only=True)
    try:
        sessions = make_session_factory(engine)
        scheduler = make_scheduler(settings)
        yield Ops(
            stores=sql_stores(sessions, scheduler),
            views=OpsRepo(sessions),
            knowledge=KnowledgeRepo(sessions, scheduler),
            evidence=EvidenceRepo(sessions),
        )
    finally:
        await engine.dispose()
