"""Read-only queries for the operator's views (`english_agent.ops`): counts and day summaries.

Nothing a job needs lives here, and nothing here writes.
"""

from __future__ import annotations

from collections import Counter
from datetime import date, datetime, timedelta

from sqlalchemy import DateTime, cast, func, select

from english_agent.models.ops import ContentRun, DayLine, FeedbackView, Overview, ProductView, StepFeedback
from english_agent.models.practice import TranslationGrade
from english_agent.models.run import RunReport
from english_agent.srs import GOOD
from english_agent.storage.db import SessionFactory, session_scope
from english_agent.storage.orm import (
    ContentOrderRow,
    DayPlanRow,
    EvidenceRow,
    LearnerRow,
    LessonContentRow,
    LessonRow,
    PracticeDeliveryRow,
    QuizAnswerRow,
    QuizPollRow,
    ReviewLogRow,
    TranslationAnswerRow,
)
from english_agent.storage.repositories import GRADED_KINDS

RETENTION_DAYS = (7, 30)


def learner_state(*, active: bool, paused: bool, started: bool, reason: str | None) -> str:
    if not active:
        return f"deactivated: {reason or 'unknown'}"
    if paused:
        return "paused"
    return "receiving" if started else "not started"


def _what(row: LessonRow) -> str:
    if row.status == "sent":
        again = " (re-teach)" if row.variant == "alt" else ""
        return f"{row.topic_id} step {row.step_index}/{row.step_count}{again}"
    return row.topic_id  # a day without a step keeps its day type here; an unsent step day its topic


def _translation(answer: TranslationAnswerRow | None) -> str:
    if answer is None:
        return "sent, no answer"
    if answer.status != "graded" or answer.grade is None:
        return {"pending": "answered, waits for its grade", "failed": "answered, grading failed"}[answer.status]
    verdicts = Counter(sentence.verdict for sentence in TranslationGrade.model_validate(answer.grade).sentences)
    line = ", ".join(f"{count} {verdict}" for verdict, count in sorted(verdicts.items()))
    if answer.disputed:
        line += ", disputed" + (" (the Arbiter ruled)" if answer.arbiter is not None else "")
    return line


class OpsRepo:
    def __init__(self, sessions: SessionFactory) -> None:
        self._sessions = sessions

    async def overview(self, today: date) -> Overview:
        since = today - timedelta(days=2)
        paused, started = LearnerRow.paused_at.is_not(None), LearnerRow.curriculum_started_on.is_not(None)
        by_state = (LearnerRow.cefr, LearnerRow.is_active, paused, started, LearnerRow.deactivated_reason)
        source = DayPlanRow.plan["source"].astext
        learners: Counter[str] = Counter()
        levels: Counter[str] = Counter()
        lessons: dict[str, dict[str, int]] = {}
        plans: dict[str, dict[str, int]] = {}
        async with session_scope(self._sessions) as session:
            for cefr, active, is_paused, is_started, reason, count in await session.execute(
                select(*by_state, func.count()).group_by(*by_state)
            ):
                state = learner_state(active=active, paused=is_paused, started=is_started, reason=reason)
                learners[state] += count
                if state == "receiving":
                    levels[cefr] += count
            for day, status, count in await session.execute(
                select(LessonRow.lesson_date, LessonRow.status, func.count())
                .where(LessonRow.lesson_date >= since)
                .group_by(LessonRow.lesson_date, LessonRow.status)
            ):
                lessons.setdefault(day.isoformat(), {})[status] = count
            for day, who, count in await session.execute(
                select(DayPlanRow.plan_date, source, func.count())
                .where(DayPlanRow.plan_date >= since)
                .group_by(DayPlanRow.plan_date, source)
            ):
                plans.setdefault(day.isoformat(), {})[who or "open"] = count
            content = await session.execute(
                select(LessonContentRow.status, func.count()).group_by(LessonContentRow.status)
            )
            orders = await session.execute(
                select(ContentOrderRow.status, func.count()).group_by(ContentOrderRow.status)
            )
            pending = await session.scalar(
                select(func.count()).select_from(TranslationAnswerRow).where(TranslationAnswerRow.status == "pending")
            )
            return Overview(
                learners=dict(learners),
                receiving_by_level=dict(levels),
                lessons=lessons,
                plans=plans,
                content={row[0]: row[1] for row in content},
                orders={row[0]: row[1] for row in orders},
                gradings_pending=int(pending or 0),
            )

    async def day_lines(self, learner_id: int, *, on: date | None = None, limit: int = 7) -> list[DayLine]:
        """The learner's latest days (or the one day `on`), newest first."""
        days = select(LessonRow).where(LessonRow.learner_id == learner_id)
        if on is not None:
            days = days.where(LessonRow.lesson_date == on)
        async with session_scope(self._sessions) as session:
            rows = (await session.scalars(days.order_by(LessonRow.lesson_date.desc()).limit(limit))).all()
            sent = (
                await session.scalars(
                    select(PracticeDeliveryRow).where(
                        PracticeDeliveryRow.lesson_id.in_([row.id for row in rows]),
                        PracticeDeliveryRow.kind.in_(("quiz", "translation")),
                        PracticeDeliveryRow.sent_at.is_not(None),
                    )
                )
            ).all()
            delivery_ids = [delivery.id for delivery in sent]
            votes = {
                delivery_id: (answered, right)
                for delivery_id, answered, right in await session.execute(
                    select(
                        QuizPollRow.delivery_id,
                        func.count(QuizAnswerRow.id),
                        func.count(QuizAnswerRow.id).filter(QuizAnswerRow.is_correct),
                    )
                    .join(QuizAnswerRow, QuizAnswerRow.poll_id == QuizPollRow.id)
                    .where(QuizPollRow.delivery_id.in_(delivery_ids))
                    .group_by(QuizPollRow.delivery_id)
                )
            }
            answers = {
                answer.delivery_id: answer
                for answer in await session.scalars(
                    select(TranslationAnswerRow).where(TranslationAnswerRow.delivery_id.in_(delivery_ids))
                )
            }
            lines = []
            for row in rows:
                line = DayLine(day=row.lesson_date, what=_what(row), status=row.status, error=row.error)
                for delivery in (d for d in sent if d.lesson_id == row.id):
                    if delivery.kind == "quiz":
                        answered, right = votes.get(delivery.id, (0, 0))
                        line.quiz = f"{right} right of {delivery.item_count}, {answered} answered"
                    else:
                        line.translation = _translation(answers.get(delivery.id))
                lines.append(line)
            return lines

    async def feedback(self, since: datetime, *, limit: int = 20) -> FeedbackView:
        """What learners said since `since`: quiz difficulty, the steps called unclear, the topics asked about."""
        about, value = EvidenceRow.payload["about"].astext, EvidenceRow.payload["value"].astext
        item_key = EvidenceRow.payload["item_key"].astext
        said = (EvidenceRow.kind == "feedback", EvidenceRow.occurred_at >= since, EvidenceRow.cancelled_at.is_(None))
        unclear = func.count().filter(value == "unclear")
        learners = func.count(func.distinct(EvidenceRow.learner_id))
        async with session_scope(self._sessions) as session:
            quizzes = await session.execute(select(value, func.count()).where(*said, about == "quiz").group_by(value))
            steps = await session.execute(
                select(item_key, func.count().filter(value == "clear"), unclear)
                .where(*said, about == "step", item_key.is_not(None))
                .group_by(item_key)
                .order_by(unclear.desc(), item_key)
                .limit(limit)
            )
            asked = await session.execute(
                select(EvidenceRow.topic_id, learners)
                .where(
                    EvidenceRow.kind == "tutor_question",
                    EvidenceRow.occurred_at >= since,
                    EvidenceRow.topic_id.is_not(None),
                )
                .group_by(EvidenceRow.topic_id)
                .order_by(learners.desc(), EvidenceRow.topic_id)
                .limit(limit)
            )
            return FeedbackView(
                since=since.date(),
                quizzes={word: count for word, count in quizzes if word is not None},
                steps=[StepFeedback(item_key=key, clear=clear, unclear=bad) for key, clear, bad in steps],
                asked_about={topic: count for topic, count in asked if topic is not None},
            )

    async def product(self, since: datetime, today: date) -> ProductView:
        """What learners did with what they were sent since `since`, and how many of them stay."""
        sent = (PracticeDeliveryRow.sent_at.is_not(None), PracticeDeliveryRow.sent_at >= since)
        voted = (
            select(QuizAnswerRow.id)
            .join(QuizPollRow, QuizPollRow.id == QuizAnswerRow.poll_id)
            .where(QuizPollRow.delivery_id == PracticeDeliveryRow.id)
            .exists()
        )
        before = ReviewLogRow.payload["before"]
        was_due = cast(before["due_at"].astext, DateTime(timezone=True)) <= ReviewLogRow.reviewed_at
        async with session_scope(self._sessions) as session:
            steps = await session.scalar(
                select(func.count())
                .select_from(LessonRow)
                .where(LessonRow.status == "sent", LessonRow.sent_at >= since)
            )
            quizzes = (
                await session.execute(
                    select(
                        func.count(),
                        func.count().filter(voted),
                        func.count().filter(PracticeDeliveryRow.completed_at.is_not(None)),
                    ).where(PracticeDeliveryRow.kind == "quiz", *sent)
                )
            ).one()
            translations = (
                await session.execute(
                    select(
                        func.count(),
                        func.count(TranslationAnswerRow.id),
                        func.count().filter(TranslationAnswerRow.status == "graded"),
                    )
                    .select_from(PracticeDeliveryRow)
                    .outerjoin(TranslationAnswerRow, TranslationAnswerRow.delivery_id == PracticeDeliveryRow.id)
                    .where(PracticeDeliveryRow.kind == "translation", *sent)
                )
            ).one()
            day_type = DayPlanRow.plan["day_type"].astext
            day_types = await session.execute(
                select(day_type, func.count())
                .where(DayPlanRow.plan_date >= since.date(), day_type.is_not(None))
                .group_by(day_type)
            )
            reviews = (
                await session.execute(
                    select(func.count(), func.count().filter(ReviewLogRow.rating >= GOOD)).where(
                        ReviewLogRow.reviewed_at >= since, before["reviews"].as_integer() > 0, was_due
                    )
                )
            ).one()
            sentences = (
                await session.execute(
                    select(func.count(), func.count().filter(EvidenceRow.cancelled_at.is_not(None))).where(
                        EvidenceRow.kind == "translation_sentence", EvidenceRow.occurred_at >= since
                    )
                )
            ).one()
            disputes = await session.scalar(
                select(func.count())
                .select_from(EvidenceRow)
                .where(EvidenceRow.kind == "dispute", EvidenceRow.occurred_at >= since)
            )
            retention: dict[str, dict[str, int]] = {}
            for days in RETENTION_DAYS:
                stayed = (
                    select(EvidenceRow.id)
                    .where(
                        EvidenceRow.learner_id == LearnerRow.id,
                        EvidenceRow.kind.in_(GRADED_KINDS),
                        func.date(EvidenceRow.occurred_at) >= LearnerRow.curriculum_started_on + days,
                    )
                    .exists()
                )
                started, kept = (
                    await session.execute(
                        select(func.count(), func.count().filter(stayed)).where(
                            LearnerRow.curriculum_started_on <= today - timedelta(days=days)
                        )
                    )
                ).one()
                retention[f"D{days}"] = {"started": started, "stayed": kept}
            return ProductView(
                since=since.date(),
                steps_sent=int(steps or 0),
                quizzes=dict(zip(("sent", "answered", "finished"), quizzes, strict=True)),
                translations=dict(zip(("sent", "answered", "graded"), translations, strict=True)),
                day_types={kind: count for kind, count in day_types if kind is not None},
                due_reviews=dict(zip(("answered", "right"), reviews, strict=True)),
                grading={"sentences": sentences[0], "disputes": int(disputes or 0), "overturned": sentences[1]},
                retention=retention,
            )

    async def content_runs(self, status: str, limit: int) -> list[ContentRun]:
        """The latest shared content rows in `status`, with each one's run report in a line."""
        async with session_scope(self._sessions) as session:
            rows = await session.scalars(
                select(LessonContentRow)
                .where(LessonContentRow.status == status)
                .order_by(LessonContentRow.id.desc())
                .limit(limit)
            )
            return [
                ContentRun(
                    content_id=row.id,
                    topic_id=row.topic_id,
                    cefr=row.cefr,
                    status=row.status,
                    attempts=row.attempts,
                    error=row.error,
                    run=RunReport.model_validate(row.run).summary() if row.run else None,
                )
                for row in rows
            ]
