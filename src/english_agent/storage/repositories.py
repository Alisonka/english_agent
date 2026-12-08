"""Repositories: the only code that touches ORM rows. They take and return pydantic records.

Every method is a coroutine that runs in its own short transaction (see `session_scope`), so
one set of repositories serves every concurrent handler and job of the process. Rows are
loaded completely inside the transaction (no lazy loading), which async SQLAlchemy requires.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, Protocol
from typing import cast as narrow

from sqlalchemy import CursorResult, cast, delete, func, or_, select, tuple_, update
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.ext.asyncio import AsyncSession

from english_agent.config import Settings
from english_agent.knowledge import (
    KNOWN,
    ElementStatus,
    EloDelta,
    TopicMark,
    critic_difficulty,
    element_status,
    elo_step,
    probability,
    question_key,
    start_ability,
    start_difficulty,
    topic_meta,
    topic_status,
)
from english_agent.mentor_memory import STALE_AFTER, Observation, can_move, evaluate_expectation
from english_agent.models.cefr import Cefr
from english_agent.models.content_order import ContentBrief, ContentOrder, OrderStatus
from english_agent.models.exam import ExamKind, ExamRecord, ExamReport, PoolQuestion
from english_agent.models.exercise import BankExercise
from english_agent.models.knowledge import LearnerAbility, QuestionStat
from english_agent.models.lesson import Lesson
from english_agent.models.mentor import (
    CLOSED_HYPOTHESES,
    Dossier,
    Expectation,
    Hypothesis,
    HypothesisStatus,
    JournalEntry,
)
from english_agent.models.plan import PRACTICE_DAYS, DayPlan, DayPlanRecord
from english_agent.models.practice import QuizQuestion, TranslationGrade
from english_agent.models.profile import LearnerProfile
from english_agent.models.run import RunReport
from english_agent.models.schedule import LearnerSchedule, local_today
from english_agent.models.storage import (
    CORE_SLUG,
    AskedHistory,
    CardMemory,
    CardRecord,
    ClaimOutcome,
    DayAnswers,
    DeliveredDay,
    ErrorRecord,
    EvidenceKind,
    EvidenceRecord,
    GradingInput,
    GradingSentence,
    GradingTask,
    ItemAccuracy,
    ItemDraft,
    ItemRecord,
    LearnerGoal,
    LearnerProfileRecord,
    LearnerRecord,
    LessonClaim,
    LessonContentRecord,
    LessonRecord,
    LessonState,
    LessonStatus,
    OpenTranslationTask,
    PracticeBlock,
    PracticeDeliveryRecord,
    PracticeKind,
    ProfileInputs,
    QuizPollRecord,
    QuizResult,
    SentStep,
    SilentDay,
    TranslationAnswerRecord,
    core_item_key,
)
from english_agent.models.topic import LessonStep, TopicContent
from english_agent.srs import GOOD, ReviewScheduler, due_at, make_scheduler, quiz_rating, translation_rating
from english_agent.storage.db import SessionFactory, make_engine, make_session_factory, session_scope
from english_agent.storage.orm import (
    CardRow,
    ContentOrderRow,
    DayPlanRow,
    DossierRow,
    ErrorRow,
    EvidenceRow,
    ExamPollRow,
    ExamRow,
    ExerciseRow,
    HypothesisRow,
    ItemRow,
    JournalEntryRow,
    LearnerAbilityRow,
    LearnerProfileRow,
    LearnerRow,
    LessonContentRow,
    LessonRow,
    PracticeDeliveryRow,
    QuestionStatRow,
    QuizAnswerRow,
    QuizPollRow,
    ReviewLogRow,
    TopicMarkRow,
    TranslationAnswerRow,
)
from english_agent.versions import SCHEMA_VERSIONS

log = logging.getLogger(__name__)


class LessonAlreadySentError(Exception):
    """A lesson for this learner and day is already recorded as sent."""


class LearnerStore(Protocol):
    async def get(self, telegram_chat_id: str) -> LearnerRecord | None: ...

    async def get_by_id(self, learner_id: int) -> LearnerRecord | None: ...

    async def get_or_create(
        self, telegram_chat_id: str, default_cefr: Cefr, schedule: LearnerSchedule | None = None
    ) -> LearnerRecord: ...

    async def set_cefr(self, telegram_chat_id: str, cefr: Cefr) -> LearnerRecord: ...

    async def list_active(self) -> list[LearnerRecord]: ...

    async def set_schedule(self, telegram_chat_id: str, schedule: LearnerSchedule) -> LearnerRecord | None: ...

    async def start_course(self, telegram_chat_id: str, on: date) -> LearnerRecord | None: ...

    async def set_paused(self, telegram_chat_id: str, paused: bool) -> LearnerRecord | None: ...

    async def deactivate(self, telegram_chat_id: str, reason: str) -> None: ...

    async def set_goal(self, telegram_chat_id: str, goal: LearnerGoal) -> LearnerRecord | None: ...

    async def set_interests(self, telegram_chat_id: str, interests: list[str]) -> LearnerRecord | None: ...

    async def claim_digest(self, learner_id: int, sunday: date) -> bool: ...

    async def erase(self, telegram_chat_id: str) -> bool: ...


class LessonStore(Protocol):
    async def get(self, learner_id: int, day: date) -> LessonRecord | None: ...

    async def record_sent(
        self,
        learner_id: int,
        day: date,
        taught: Lesson | LessonStep,
        message_ids: list[int],
        *,
        curriculum_version: int | None,
        content_id: int | None = None,
    ) -> LessonRecord: ...

    async def record_failed(
        self, learner_id: int, day: date, *, topic_id: str, cefr: Cefr, reason: str, curriculum_version: int | None
    ) -> LessonRecord: ...

    async def record_practice_day(
        self, learner_id: int, day: date, *, day_type: str, cefr: Cefr, curriculum_version: int | None
    ) -> LessonRecord: ...

    async def sent_steps(self, learner_id: int, cefr: Cefr) -> list[SentStep]: ...

    async def delivered_days(self, learner_id: int, before: date, *, limit: int = 14) -> list[DeliveredDay]: ...

    async def taught_step(self, learner_id: int, item_key: str) -> LessonRecord | None: ...

    async def states(self, keys: list[tuple[int, date]]) -> dict[tuple[int, date], LessonState]: ...

    async def claim(
        self,
        learner_id: int,
        day: date,
        *,
        topic_id: str,
        cefr: Cefr,
        curriculum_version: int,
        now: datetime,
        stale_after: timedelta,
        max_attempts: int,
    ) -> tuple[LessonClaim, LessonRecord]: ...

    async def release(self, lesson_id: int) -> None: ...

    async def start_sending(self, lesson_id: int, content_id: int, taught: Lesson | LessonStep) -> LessonRecord: ...

    async def add_message_id(self, lesson_id: int, message_id: int) -> None: ...

    async def finish_sending(self, lesson_id: int) -> LessonRecord: ...

    async def fail(self, lesson_id: int, reason: str, *, final: bool) -> LessonRecord: ...

    async def close_past(self, before: date) -> int: ...


class LessonContentStore(Protocol):
    async def claim(
        self,
        topic_id: str,
        cefr: Cefr,
        curriculum_version: int,
        content_key: str,
        *,
        owner: str,
        now: datetime,
        stale_after: timedelta,
        max_attempts: int,
    ) -> tuple[ClaimOutcome, LessonContentRecord]: ...

    async def finish(
        self, content_id: int, content: Lesson | TopicContent, *, run: RunReport | None = None
    ) -> LessonContentRecord: ...

    async def fail(
        self, content_id: int, reason: str, *, run: RunReport | None = None, attempted: bool = True
    ) -> LessonContentRecord: ...

    async def get(self, content_id: int) -> LessonContentRecord | None: ...

    async def unavailable_topics(
        self, cefr: Cefr, curriculum_version: int, content_key: str, *, max_attempts: int
    ) -> set[str]: ...

    async def ready_topics(self, cefr: Cefr, curriculum_version: int, content_key: str) -> set[str]: ...

    async def ready_contents(self, content_key: str) -> list[LessonContentRecord]: ...


class ItemStore(Protocol):
    async def get_by_key(self, key: str) -> ItemRecord | None: ...

    async def get_or_create(
        self, draft: ItemDraft, *, source_lesson_id: int | None = None
    ) -> tuple[ItemRecord, bool]: ...

    async def ids_for_keys(self, keys: list[str]) -> dict[str, int]: ...


class PracticeStore(Protocol):
    async def delivery(self, lesson_id: int, kind: PracticeKind) -> PracticeDeliveryRecord | None: ...

    async def claim_delivery(
        self, lesson_id: int, kind: PracticeKind, item_count: int, *, payload: dict[str, Any] | None = None
    ) -> PracticeDeliveryRecord | None: ...

    async def mark_sent(self, delivery_id: int, message_ids: list[int]) -> PracticeDeliveryRecord: ...

    async def add_poll(
        self,
        delivery_id: int,
        *,
        position: int,
        telegram_poll_id: str,
        telegram_message_id: int,
        item_id: int | None,
        question: QuizQuestion,
    ) -> QuizPollRecord: ...

    async def record_poll_answer(
        self, telegram_poll_id: str, telegram_chat_id: str, option_ids: list[int]
    ) -> QuizResult | None: ...

    async def open_translation(self, telegram_chat_id: str) -> OpenTranslationTask | None: ...

    async def start_translation_answer(
        self, delivery_id: int, learner_id: int, answer_text: str
    ) -> TranslationAnswerRecord | None: ...

    async def set_progress_message(self, answer_id: int, message_id: int) -> None: ...

    async def translation_for_grading(self, answer_id: int) -> GradingTask | None: ...

    async def begin_grading(self, answer_id: int, now: datetime) -> GradingTask | None: ...

    async def stale_gradings(self, started_before: datetime, *, limit: int = 200) -> list[tuple[int, int]]: ...

    async def delivered_kinds(self, lesson_ids: list[int]) -> dict[int, set[PracticeKind]]: ...

    async def asked(self, learner_id: int, since: datetime) -> AskedHistory: ...

    async def wrong_quiz_items(self, lesson_id: int) -> set[int]: ...

    async def silent_days(self, learner_id: int, before: date, *, limit: int) -> list[SilentDay]: ...

    async def errors_for_items(self, learner_id: int, item_ids: list[int]) -> list[ErrorRecord]: ...

    async def finish_translation_answer(self, answer_id: int, grade: TranslationGrade) -> TranslationAnswerRecord: ...

    async def fail_translation_answer(self, answer_id: int, reason: str) -> None: ...

    async def dispute(self, answer_id: int) -> bool: ...

    async def for_arbitration(self, answer_id: int) -> GradingTask | None: ...

    async def overturn(
        self, answer_id: int, arbiter: TranslationGrade, sentences: list[int], now: datetime
    ) -> list[int]: ...


class CardStore(Protocol):
    async def get(self, learner_id: int, item_id: int) -> CardRecord | None: ...

    async def for_items(self, learner_id: int, item_ids: list[int]) -> list[CardRecord]: ...

    async def memory(self, learner_id: int, now: datetime) -> list[CardMemory]: ...

    async def item_accuracy(self, learner_id: int, item_ids: list[int]) -> dict[int, ItemAccuracy]: ...

    async def due(self, learner_id: int, now: datetime, *, limit: int = 20) -> list[CardRecord]: ...

    async def review(
        self,
        learner_id: int,
        item_id: int,
        rating: int,
        at: datetime,
        *,
        source: str,
        source_ref: str,
        payload: dict[str, Any] | None = None,
    ) -> CardRecord: ...


class ProfileStore(Protocol):
    async def latest(self, learner_id: int) -> LearnerProfileRecord | None: ...

    async def append(self, learner_id: int, profile: LearnerProfile) -> LearnerProfileRecord: ...

    async def inputs(self, learner_id: int, now: datetime, *, window_days: int) -> ProfileInputs: ...


class PlanStore(Protocol):
    async def get(self, learner_id: int, day: date) -> DayPlanRecord | None: ...

    async def start(self, learner_id: int, day: date) -> bool: ...

    async def record_trajectory(self, learner_id: int, day: date, trajectory: list[dict[str, Any]]) -> None: ...

    async def commit(
        self, plan: DayPlan, *, trajectory: list[dict[str, Any]] | None = None, now: datetime
    ) -> DayPlanRecord: ...


class EvidenceStore(Protocol):
    async def for_items(self, learner_id: int, item_ids: list[int], *, limit: int) -> list[EvidenceRecord]: ...

    async def topic_answers(self, learner_id: int, topic_ids: list[str]) -> dict[str, tuple[int, int]]: ...

    async def count_since(self, learner_id: int, kind: EvidenceKind, since: datetime) -> int: ...

    async def of_kind(self, learner_id: int, kind: EvidenceKind, since: datetime) -> list[EvidenceRecord]: ...

    async def daily_answers(self, learner_id: int, timezone: str, since: datetime) -> list[DayAnswers]: ...

    async def question_keys(self, learner_id: int) -> set[str]: ...

    async def record(
        self,
        learner_id: int,
        kind: EvidenceKind,
        *,
        source_ref: str,
        topic_id: str | None,
        payload: dict[str, Any],
        at: datetime,
    ) -> bool: ...


class OrderStore(Protocol):
    async def order(self, brief: ContentBrief, cefr: Cefr) -> ContentOrder: ...

    async def by_topic(self, topic_id: str, cefr: Cefr) -> ContentOrder | None: ...

    async def open_orders(self, limit: int) -> list[ContentOrder]: ...

    async def finish(self, order_id: int, status: OrderStatus, content_id: int | None, now: datetime) -> None: ...


class ExerciseStore(Protocol):
    async def save(self, exercises: list[BankExercise], priors: dict[str, float]) -> None: ...

    async def get(self, keys: list[str]) -> list[BankExercise]: ...


class KnowledgeStore(Protocol):
    async def known_topics(self, learner_id: int, now: datetime) -> set[str]: ...

    async def questions(self, keys: list[str]) -> dict[str, QuestionStat]: ...

    async def ability(self, learner_id: int) -> LearnerAbility | None: ...

    async def mark_topics(
        self, learner_id: int, topic_ids: list[str], mark: TopicMark, *, source_ref: str, at: datetime
    ) -> None: ...


class ExamStore(Protocol):
    async def create(
        self,
        learner_id: int,
        day: date,
        topic_ids: list[str],
        ability: float,
        pool: list[PoolQuestion],
        kind: ExamKind = "exam",
    ) -> ExamRecord | None: ...

    async def get(self, exam_id: int) -> ExamRecord | None: ...

    async def add_poll(self, exam_id: int, telegram_poll_id: str, question_key: str) -> None: ...

    async def has_open_poll(self, exam_id: int) -> bool: ...

    async def record_answer(
        self, telegram_poll_id: str, telegram_chat_id: str, option_ids: list[int]
    ) -> int | None: ...

    async def finish(self, exam_id: int, report: ExamReport, now: datetime) -> None: ...

    async def last_exam_on(self, learner_id: int) -> date | None: ...

    async def of_day(self, learner_id: int, day: date) -> ExamRecord | None: ...

    async def examined_topics(self, learner_id: int) -> set[str]: ...


@dataclass(frozen=True)
class Stores:
    learners: LearnerStore
    lessons: LessonStore
    practice: PracticeStore
    items: ItemStore
    cards: CardStore
    profiles: ProfileStore
    contents: LessonContentStore
    plans: PlanStore
    knowledge: KnowledgeStore
    evidence: EvidenceStore
    orders: OrderStore
    exercises: ExerciseStore
    exams: ExamStore


def sql_stores(sessions: SessionFactory, scheduler: ReviewScheduler | None = None) -> Stores:
    scheduler = scheduler or ReviewScheduler()
    return Stores(
        learners=LearnerRepo(sessions),
        lessons=LessonRepo(sessions),
        practice=PracticeRepo(sessions, scheduler),
        items=ItemRepo(sessions),
        cards=CardRepo(sessions, scheduler),
        profiles=ProfileRepo(sessions),
        contents=LessonContentRepo(sessions),
        plans=PlanRepo(sessions),
        knowledge=KnowledgeRepo(sessions, scheduler),
        evidence=EvidenceRepo(sessions),
        orders=ContentOrderRepo(sessions),
        exercises=ExerciseRepo(sessions),
        exams=ExamRepo(sessions),
    )


@asynccontextmanager
async def open_stores(settings: Settings) -> AsyncIterator[Stores | None]:
    """SQL-backed stores for DATABASE_URL (None when it is not set); the engine is disposed on exit."""
    if not settings.database_url.get_secret_value():
        yield None
        return
    engine = make_engine(settings)
    try:
        yield sql_stores(make_session_factory(engine), make_scheduler(settings))
    finally:
        await engine.dispose()


async def _review_card(
    session: AsyncSession,
    scheduler: ReviewScheduler,
    *,
    learner_id: int,
    item_id: int,
    rating: int,
    at: datetime,
    source: str,
    source_ref: str,
    payload: dict[str, Any] | None = None,
) -> tuple[CardRow, bool]:
    """Rate one item once, inside the caller's transaction.

    Creates the card on first contact, applies FSRS and writes the review log. The flag is False
    when `source_ref` was rated before: the card is then returned unchanged (safe replays).
    """
    locked = select(CardRow).where(CardRow.learner_id == learner_id, CardRow.item_id == item_id).with_for_update()
    card = await session.scalar(locked)
    if card is None:
        # ON CONFLICT: the polling and the grading thread may rate the same new item at once.
        await session.execute(
            insert(CardRow)
            .values(learner_id=learner_id, item_id=item_id, fsrs_state=scheduler.new_card(at), due_at=at)
            .on_conflict_do_nothing(index_elements=["learner_id", "item_id"])
        )
        card = await session.scalar(locked)
        assert card is not None
    # Checked under the card lock, so two threads with the same event cannot both apply it.
    if await session.scalar(select(ReviewLogRow.id).where(ReviewLogRow.source_ref == source_ref)) is not None:
        return card, False
    # The card as it was before this rating: a later rollback (the Arbiter) restores it from here.
    before = {
        "fsrs_state": card.fsrs_state,
        "due_at": card.due_at.isoformat(),
        "last_reviewed_at": card.last_reviewed_at.isoformat() if card.last_reviewed_at else None,
        "reviews": card.reviews,
    }
    state, log = scheduler.review(card.fsrs_state, rating, at)
    card.fsrs_state, card.due_at = state, due_at(state)
    card.last_reviewed_at, card.reviews = at, card.reviews + 1
    session.add(
        ReviewLogRow(
            card_id=card.id,
            rating=rating,
            reviewed_at=at,
            source=source,
            source_ref=source_ref,
            payload={"fsrs": log, **(payload or {}), "before": before},
        )
    )
    await session.flush()
    return card, True


async def _delivery_topic(session: AsyncSession, delivery_id: int) -> str | None:
    """The topic of the lesson a practice block was sent for."""
    return await session.scalar(
        select(LessonRow.topic_id)
        .join(PracticeDeliveryRow, PracticeDeliveryRow.lesson_id == LessonRow.id)
        .where(PracticeDeliveryRow.id == delivery_id)
    )


async def _asked_as_probe(session: AsyncSession, poll: QuizPollRow) -> bool:
    """Whether the poll asked one of the day plan's probe questions (its reason is kept in the delivery's block)."""
    block = await session.scalar(select(PracticeDeliveryRow.payload).where(PracticeDeliveryRow.id == poll.delivery_id))
    questions = (block or {}).get("questions") or []
    return poll.position < len(questions) and questions[poll.position].get("reason") == "probe"


async def _add_evidence(
    session: AsyncSession,
    *,
    learner_id: int,
    kind: EvidenceKind,
    source_ref: str,
    occurred_at: datetime,
    lesson_topic_id: str | None,
    item_id: int | None = None,
    error_id: int | None = None,
    payload: dict[str, Any] | None = None,
    question_text: str | None = None,
    question_kind: str | None = None,
    correct: bool | None = None,
) -> bool:
    """Record one event inside the caller's transaction; False for a replayed `source_ref`, a no-op.

    The topic is the item's own (practice is cumulative: a sentence may come from an earlier topic),
    else the lesson's. A graded answer to a bank question (`question_text`, `correct`) also moves the
    learner's ability and the question's difficulty; the move is kept in the payload as `elo`.
    """
    item = await session.get(ItemRow, item_id) if item_id else None
    topic_id = (item.topic_id if item is not None else None) or lesson_topic_id
    values = dict(payload or {})
    key = question_key(item.key, question_text) if item is not None and question_text else None
    if key is not None:
        values["question_key"] = key
    evidence_id = await session.scalar(
        insert(EvidenceRow)
        .values(
            learner_id=learner_id,
            kind=kind,
            source_ref=source_ref,
            topic_id=topic_id,
            item_id=item_id,
            error_id=error_id,
            payload=values,
            occurred_at=occurred_at,
        )
        .on_conflict_do_nothing(index_elements=["source_ref"])
        .returning(EvidenceRow.id)
    )
    if evidence_id is None or key is None or correct is None:
        return evidence_id is not None
    delta = await _apply_elo(session, learner_id, key, item_id, topic_id, question_kind or "quiz", correct)
    await session.execute(
        update(EvidenceRow).where(EvidenceRow.id == evidence_id).values(payload={**values, "elo": delta.model_dump()})
    )
    return True


async def _seed_critic_priors(session: AsyncSession, content: TopicContent) -> None:
    """Start every quiz question of a new topic at the Critic's estimate; calibrated questions are kept."""
    rows: list[dict[str, Any]] = []
    for step in [*content.steps, *content.alternatives]:
        review = step.review
        if step.practice is None or review is None or len(review.quiz_difficulty) != len(step.practice.quiz):
            continue
        for question, rating in zip(step.practice.quiz, review.quiz_difficulty, strict=True):
            prior = critic_difficulty(content.cefr, rating)
            rows.append(
                {
                    "question_key": question_key(f"{step.topic_id}:{question.item_slug}", question.question),
                    "topic_id": step.topic_id,
                    "kind": "quiz",
                    "difficulty": prior,
                    "prior": prior,
                    "prior_source": "critic",
                    "updated_at": func.now(),
                }
            )
    if rows:
        statement = insert(QuestionStatRow).values(rows).on_conflict_do_nothing(index_elements=["question_key"])
        await session.execute(statement)


async def _revert_elo(session: AsyncSession, learner_id: int, payload: dict[str, Any]) -> None:
    """Take one answer's Elo move back from the learner's ratings and the question's difficulty."""
    delta = EloDelta.model_validate(payload["elo"])
    moves = {"overall": delta.learner, **delta.tags}
    for row in await session.scalars(
        select(LearnerAbilityRow)
        .where(LearnerAbilityRow.learner_id == learner_id, LearnerAbilityRow.scope.in_(list(moves)))
        .with_for_update()
    ):
        row.rating -= moves[row.scope]
        row.answers = max(0, row.answers - 1)
    key = payload.get("question_key")
    question = await session.get(QuestionStatRow, key, with_for_update=True) if key else None
    if question is not None:
        question.difficulty -= delta.question
        question.answers = max(0, question.answers - 1)


async def _rebuild_card(session: AsyncSession, scheduler: ReviewScheduler, source_ref: str, now: datetime) -> None:
    """Rebuild a card as if the rating `source_ref` had not happened (the log stays, marked overturned)."""
    log_row = await session.scalar(select(ReviewLogRow).where(ReviewLogRow.source_ref == source_ref))
    if log_row is None:
        return
    before = (log_row.payload or {}).get("before")
    log_row.payload = {**(log_row.payload or {}), "overturned_at": now.isoformat()}
    if before is None:
        log.warning("card %s rated before pre-rating states were logged: not rebuilt", log_row.card_id)
        return
    card = await session.get_one(CardRow, log_row.card_id, with_for_update=True)
    state = before["fsrs_state"]
    last = datetime.fromisoformat(before["last_reviewed_at"]) if before["last_reviewed_at"] else None
    reviews, due = before["reviews"], datetime.fromisoformat(before["due_at"])
    later = await session.scalars(
        select(ReviewLogRow)
        .where(
            ReviewLogRow.card_id == card.id,
            # Strictly after it: ratings of one answer share a time, and `before` already holds the earlier ones.
            tuple_(ReviewLogRow.reviewed_at, ReviewLogRow.id) > tuple_(log_row.reviewed_at, log_row.id),
        )
        .order_by(ReviewLogRow.reviewed_at, ReviewLogRow.id)
    )
    for later_log in later:
        if (later_log.payload or {}).get("overturned_at"):
            continue
        state, _ = scheduler.review(state, later_log.rating, later_log.reviewed_at)
        last, reviews, due = later_log.reviewed_at, reviews + 1, due_at(state)
    card.fsrs_state, card.due_at, card.last_reviewed_at, card.reviews = state, due, last, reviews


async def _apply_elo(
    session: AsyncSession,
    learner_id: int,
    key: str,
    item_id: int | None,
    topic_id: str | None,
    kind: str,
    correct: bool,
) -> EloDelta:
    """Move the learner's ability (overall and per tag) and the question's difficulty for one answer."""
    meta = topic_meta(topic_id)
    cefr = narrow(Cefr, await session.scalar(select(LearnerRow.cefr).where(LearnerRow.id == learner_id)))
    scopes = ["overall", *(meta.tags if meta is not None else ())]
    starts = [{"learner_id": learner_id, "scope": scope, "rating": 0.0} for scope in scopes]
    starts[0]["rating"] = start_ability(cefr)
    await session.execute(
        insert(LearnerAbilityRow)
        .values([{**start, "updated_at": func.now()} for start in starts])
        .on_conflict_do_nothing(index_elements=["learner_id", "scope"])
    )
    prior = start_difficulty(meta, kind)
    await session.execute(
        insert(QuestionStatRow)
        .values(
            question_key=key,
            item_id=item_id,
            topic_id=topic_id,
            kind=kind,
            difficulty=prior,
            prior=prior,
            prior_source="level",
            updated_at=func.now(),
        )
        .on_conflict_do_nothing(index_elements=["question_key"])
    )
    abilities = {
        row.scope: row
        for row in await session.scalars(
            select(LearnerAbilityRow)
            .where(LearnerAbilityRow.learner_id == learner_id, LearnerAbilityRow.scope.in_(scopes))
            .with_for_update()
        )
    }
    question = await session.get_one(QuestionStatRow, key, with_for_update=True)
    overall = abilities["overall"]
    tags = {scope: abilities[scope].rating for scope in scopes[1:]}
    delta = elo_step(overall.rating, tags, question.difficulty, question.answers, correct)
    overall.rating += delta.learner
    for scope, move in delta.tags.items():
        abilities[scope].rating += move
    for row in abilities.values():
        row.answers += 1
    question.difficulty += delta.question
    question.answers += 1
    return delta


async def _core_item(session: AsyncSession, topic_id: str) -> ItemRow | None:
    return await session.scalar(select(ItemRow).where(ItemRow.key == core_item_key(topic_id)))


def _taught_columns(taught: Lesson | LessonStep) -> dict[str, Any]:
    """The `lessons` columns for a day that taught a whole legacy `Lesson` or one `LessonStep`."""
    payload = taught.model_dump(mode="json")
    if isinstance(taught, LessonStep):
        return {
            "topic_id": taught.topic_id,
            "cefr": taught.cefr,
            "payload": payload,
            "payload_kind": "step",
            "step_index": taught.index,
            "step_count": taught.total,
            "step_slug": taught.slug,
            "variant": taught.variant,
            "schema_version": SCHEMA_VERSIONS["lesson_step"],
        }
    return {
        "topic_id": taught.topic_id,
        "cefr": taught.cefr,
        "payload": payload,
        "payload_kind": "lesson",
        "step_index": 1,
        "step_count": 1,
        "step_slug": CORE_SLUG,
        "variant": "main",
        "schema_version": SCHEMA_VERSIONS["lesson"],
    }


def _grading_input(lesson_row: LessonRow, delivery_row: PracticeDeliveryRow) -> GradingInput | None:
    """What the grader sees for a day's translation: step-based from the delivery, else the legacy lesson."""
    record = LessonRecord.model_validate(lesson_row)
    block = PracticeBlock.model_validate(delivery_row.payload) if delivery_row.payload else None
    if block is not None and block.sentences:
        step = record.step
        return GradingInput(
            title_en=step.title_en if step is not None else record.topic_id,
            title_ru=step.title_ru if step is not None else record.topic_id,
            cefr=record.cefr,
            topic_id=record.topic_id,
            sentences=[
                GradingSentence(
                    n=index,
                    ru=chosen.task.ru,
                    reference_en=chosen.task.reference_en,
                    focus_ru=chosen.task.focus_ru,
                    key_idea_ru=chosen.key_idea_ru,
                    form=chosen.form,
                )
                for index, chosen in enumerate(block.sentences, start=1)
            ],
        )
    lesson = record.lesson
    if lesson is None or not lesson.translation:
        return None
    return GradingInput(
        title_en=lesson.title_en,
        title_ru=lesson.title_ru,
        cefr=lesson.cefr,
        topic_id=lesson.topic_id,
        sentences=[
            GradingSentence(
                n=index,
                ru=task.ru,
                reference_en=task.reference_en,
                focus_ru=task.focus_ru,
                key_idea_ru=lesson.key_idea_ru,
                form=lesson.form,
            )
            for index, task in enumerate(lesson.translation, start=1)
        ],
    )


class LearnerRepo:
    def __init__(self, sessions: SessionFactory) -> None:
        self._sessions = sessions

    @staticmethod
    async def _find(session: AsyncSession, telegram_chat_id: str) -> LearnerRow | None:
        return await session.scalar(select(LearnerRow).where(LearnerRow.telegram_chat_id == telegram_chat_id))

    async def get(self, telegram_chat_id: str) -> LearnerRecord | None:
        async with session_scope(self._sessions) as session:
            row = await self._find(session, telegram_chat_id)
            return None if row is None else LearnerRecord.model_validate(row)

    async def get_by_id(self, learner_id: int) -> LearnerRecord | None:
        async with session_scope(self._sessions) as session:
            row = await session.get(LearnerRow, learner_id)
            return None if row is None else LearnerRecord.model_validate(row)

    async def get_or_create(
        self, telegram_chat_id: str, default_cefr: Cefr, schedule: LearnerSchedule | None = None
    ) -> LearnerRecord:
        """The learner, created with `default_cefr` and `schedule` (else the column defaults) if new."""
        values: dict[str, Any] = {"telegram_chat_id": telegram_chat_id, "cefr": default_cefr}
        if schedule is not None:
            values.update(schedule.model_dump())
        # ON CONFLICT: the polling and scheduler threads may both create the same learner.
        statement = (
            insert(LearnerRow).values(**values).on_conflict_do_nothing(index_elements=[LearnerRow.telegram_chat_id])
        )
        async with session_scope(self._sessions) as session:
            await session.execute(statement)
            row = await self._find(session, telegram_chat_id)
            assert row is not None
            return LearnerRecord.model_validate(row)

    async def set_cefr(self, telegram_chat_id: str, cefr: Cefr) -> LearnerRecord:
        """Set the learner's level, creating the learner if needed."""
        statement = insert(LearnerRow).values(telegram_chat_id=telegram_chat_id, cefr=cefr)
        statement = statement.on_conflict_do_update(
            index_elements=[LearnerRow.telegram_chat_id],
            set_={"cefr": statement.excluded.cefr, "updated_at": func.now()},
        )
        async with session_scope(self._sessions) as session:
            await session.execute(statement)
            row = await self._find(session, telegram_chat_id)
            assert row is not None
            return LearnerRecord.model_validate(row)

    async def list_active(self) -> list[LearnerRecord]:
        """Learners who may get lessons: started, not paused, not deactivated. Oldest first."""
        async with session_scope(self._sessions) as session:
            rows = await session.scalars(
                select(LearnerRow)
                .where(
                    LearnerRow.is_active.is_(True),
                    LearnerRow.paused_at.is_(None),
                    LearnerRow.curriculum_started_on.is_not(None),
                )
                .order_by(LearnerRow.id)
            )
            return [LearnerRecord.model_validate(row) for row in rows]

    async def _change(self, telegram_chat_id: str, **values: Any) -> LearnerRecord | None:
        statement = (
            update(LearnerRow)
            .where(LearnerRow.telegram_chat_id == telegram_chat_id)
            .values(**values, updated_at=func.now())
            .returning(LearnerRow)
        )
        async with session_scope(self._sessions) as session:
            row = await session.scalar(statement)
            return None if row is None else LearnerRecord.model_validate(row)

    async def set_schedule(self, telegram_chat_id: str, schedule: LearnerSchedule) -> LearnerRecord | None:
        """Replace the learner's schedule; None for an unknown chat."""
        return await self._change(telegram_chat_id, **schedule.model_dump())

    async def start_course(self, telegram_chat_id: str, on: date) -> LearnerRecord | None:
        """/start: (re)activate the learner; the course start is set once and then kept."""
        return await self._change(
            telegram_chat_id,
            curriculum_started_on=func.coalesce(LearnerRow.curriculum_started_on, on),
            is_active=True,
            deactivated_reason=None,
        )

    async def set_paused(self, telegram_chat_id: str, paused: bool) -> LearnerRecord | None:
        # COALESCE: pausing twice keeps the original pause time.
        paused_at = func.coalesce(LearnerRow.paused_at, func.now()) if paused else None
        return await self._change(telegram_chat_id, paused_at=paused_at)

    async def deactivate(self, telegram_chat_id: str, reason: str) -> None:
        """Stop all sending to the chat (the bot was blocked, the course is over) until /start."""
        await self._change(telegram_chat_id, is_active=False, deactivated_reason=reason)

    async def set_goal(self, telegram_chat_id: str, goal: LearnerGoal) -> LearnerRecord | None:
        return await self._change(telegram_chat_id, goal=goal)

    async def set_interests(self, telegram_chat_id: str, interests: list[str]) -> LearnerRecord | None:
        """Replace the learner's interests (already parsed: see `bot.handlers.parse_interests`)."""
        return await self._change(telegram_chat_id, interests=interests)

    async def erase(self, telegram_chat_id: str) -> bool:
        """Delete the learner and, by the tables' cascades, everything recorded about them.

        Lessons sent, answers, grades, errors, cards, evidence, plans, profiles, the Mentor's memory,
        exams and personal exercises go with the row. What stays is shared and names nobody: the
        topics' content, the items, the difficulty of bank questions. False for an unknown chat.
        """
        statement = delete(LearnerRow).where(LearnerRow.telegram_chat_id == telegram_chat_id).returning(LearnerRow.id)
        async with session_scope(self._sessions) as session:
            return await session.scalar(statement) is not None

    async def claim_digest(self, learner_id: int, sunday: date) -> bool:
        """Take the week's digest for sending; False when it was claimed already (a job delivered twice)."""
        statement = (
            update(LearnerRow)
            .where(
                LearnerRow.id == learner_id,
                or_(LearnerRow.digest_sent_on.is_(None), LearnerRow.digest_sent_on < sunday),
            )
            .values(digest_sent_on=sunday)
            .returning(LearnerRow.id)
        )
        async with session_scope(self._sessions) as session:
            return await session.scalar(statement) is not None


class LessonRepo:
    def __init__(self, sessions: SessionFactory) -> None:
        self._sessions = sessions

    @staticmethod
    async def _find(session: AsyncSession, learner_id: int, day: date) -> LessonRow | None:
        return await session.scalar(
            select(LessonRow).where(LessonRow.learner_id == learner_id, LessonRow.lesson_date == day)
        )

    async def get(self, learner_id: int, day: date) -> LessonRecord | None:
        async with session_scope(self._sessions) as session:
            row = await self._find(session, learner_id, day)
            return None if row is None else LessonRecord.model_validate(row)

    async def record_sent(
        self,
        learner_id: int,
        day: date,
        taught: Lesson | LessonStep,
        message_ids: list[int],
        *,
        curriculum_version: int | None,
        content_id: int | None = None,
    ) -> LessonRecord:
        return await self._save(
            learner_id,
            day,
            curriculum_version=curriculum_version,
            status="sent",
            error=None,
            telegram_message_ids=message_ids,
            sent_at=datetime.now(UTC),
            content_id=content_id,
            **_taught_columns(taught),
        )

    async def record_failed(
        self, learner_id: int, day: date, *, topic_id: str, cefr: Cefr, reason: str, curriculum_version: int | None
    ) -> LessonRecord:
        return await self._save(
            learner_id,
            day,
            topic_id=topic_id,
            cefr=cefr,
            curriculum_version=curriculum_version,
            status="failed",
            payload=None,
            payload_kind="lesson",
            schema_version=SCHEMA_VERSIONS["lesson"],
            error=reason,
            telegram_message_ids=[],
            sent_at=None,
        )

    async def sent_steps(self, learner_id: int, cefr: Cefr) -> list[SentStep]:
        """Every step the learner has been sent at this level, oldest first (no payloads)."""
        async with session_scope(self._sessions) as session:
            rows = await session.execute(
                select(
                    LessonRow.id,
                    LessonRow.topic_id,
                    LessonRow.lesson_date,
                    LessonRow.step_index,
                    LessonRow.step_count,
                    LessonRow.step_slug,
                    LessonRow.variant,
                    LessonRow.content_id,
                )
                .where(LessonRow.learner_id == learner_id, LessonRow.cefr == cefr, LessonRow.status == "sent")
                .order_by(LessonRow.lesson_date, LessonRow.id)
            )
            return [
                SentStep(
                    lesson_id=row.id,
                    topic_id=row.topic_id,
                    lesson_date=row.lesson_date,
                    step_index=row.step_index,
                    step_count=row.step_count,
                    step_slug=row.step_slug,
                    variant=row.variant,
                    content_id=row.content_id,
                )
                for row in rows
            ]

    async def delivered_days(self, learner_id: int, before: date, *, limit: int = 14) -> list[DeliveredDay]:
        """The latest `limit` days before `before` on which something went out, oldest first.

        A sent step, or a day without one (reviews, an exam, a light day). A day that failed, was
        closed unsent or only marks a pause is not one: a gap between two of these days is a pause.
        """
        practice_day = (LessonRow.status == "skipped") & LessonRow.topic_id.in_(sorted(PRACTICE_DAYS))
        async with session_scope(self._sessions) as session:
            rows = await session.execute(
                select(LessonRow.lesson_date, LessonRow.status, LessonRow.topic_id)
                .where(
                    LessonRow.learner_id == learner_id,
                    LessonRow.lesson_date < before,
                    or_(LessonRow.status == "sent", practice_day),
                )
                .order_by(LessonRow.lesson_date.desc())
                .limit(limit)
            )
            days = [
                DeliveredDay(day=day, kind="step" if status == "sent" else topic_id) for day, status, topic_id in rows
            ]
        return days[::-1]

    async def taught_step(self, learner_id: int, item_key: str) -> LessonRecord | None:
        """The learner's own main-variant row that taught `item_key` (`<topic>:<slug>`); the review bank source."""
        topic_id, _, slug = item_key.partition(":")
        async with session_scope(self._sessions) as session:
            row = await session.scalar(
                select(LessonRow)
                .where(
                    LessonRow.learner_id == learner_id,
                    LessonRow.topic_id == topic_id,
                    LessonRow.step_slug == slug,
                    LessonRow.variant == "main",
                    LessonRow.status == "sent",
                )
                .order_by(LessonRow.lesson_date.desc(), LessonRow.id.desc())
                .limit(1)
            )
            return None if row is None else LessonRecord.model_validate(row)

    async def states(self, keys: list[tuple[int, date]]) -> dict[tuple[int, date], LessonState]:
        """The rows of these (learner id, day) keys without their payload, one query."""
        if not keys:
            return {}
        async with session_scope(self._sessions) as session:
            rows = await session.execute(
                select(
                    LessonRow.learner_id,
                    LessonRow.lesson_date,
                    LessonRow.id,
                    LessonRow.status,
                    LessonRow.attempts,
                    LessonRow.claimed_at,
                    LessonRow.sent_at,
                ).where(tuple_(LessonRow.learner_id, LessonRow.lesson_date).in_(keys))
            )
            return {
                (learner_id, day): LessonState(
                    lesson_id=lesson_id,
                    status=narrow(LessonStatus, status),
                    attempts=attempts,
                    claimed_at=claimed_at,
                    sent_at=sent_at,
                )
                for learner_id, day, lesson_id, status, attempts, claimed_at, sent_at in rows
            }

    async def claim(
        self,
        learner_id: int,
        day: date,
        *,
        topic_id: str,
        cefr: Cefr,
        curriculum_version: int,
        now: datetime,
        stale_after: timedelta,
        max_attempts: int,
    ) -> tuple[LessonClaim, LessonRecord]:
        """Take the day's delivery, in one transaction.

        - "claimed": the caller delivers it now (a new day, a released one, a stale "pending", or a
          "failed" one with attempts left);
        - "resume": a worker died while sending: the caller sends the rest (the ids of the messages
          already sent are in `telegram_message_ids`) and keeps the row's topic;
        - "busy": another worker holds it right now;
        - "done": sent, skipped, or out of attempts.
        """
        new = (
            insert(LessonRow)
            .values(
                learner_id=learner_id,
                lesson_date=day,
                topic_id=topic_id,
                cefr=cefr,
                curriculum_version=curriculum_version,
                schema_version=SCHEMA_VERSIONS["lesson"],
                status="pending",
                attempts=1,
                claimed_at=now,
            )
            .on_conflict_do_nothing(index_elements=["learner_id", "lesson_date"])
            .returning(LessonRow.id)
        )
        async with session_scope(self._sessions) as session:
            created_id = (await session.execute(new)).scalar_one_or_none()
            row = await session.scalar(
                select(LessonRow)
                .where(LessonRow.learner_id == learner_id, LessonRow.lesson_date == day)
                .with_for_update()
            )
            assert row is not None
            if created_id is not None:
                return "claimed", LessonRecord.model_validate(row)
            fresh = row.claimed_at is not None and row.claimed_at > now - stale_after
            outcome: LessonClaim
            if row.status in ("sent", "skipped"):
                outcome = "done"
            elif row.status in ("pending", "sending") and fresh:
                outcome = "busy"
            elif row.attempts >= max_attempts:
                row.status, row.error = "skipped", row.error or f"gave up after {row.attempts} attempts"
                outcome = "done"
            else:
                # Every claim counts as an attempt; `release` takes it back when nothing was tried.
                outcome = "resume" if row.status == "sending" else "claimed"
                if outcome == "claimed":
                    row.topic_id, row.cefr, row.curriculum_version = topic_id, cefr, curriculum_version
                    row.status = "pending"
                row.attempts, row.claimed_at = row.attempts + 1, now
            await session.flush()
            return outcome, LessonRecord.model_validate(row)

    async def release(self, lesson_id: int) -> None:
        """Give the day back without counting an attempt (the content is still being written elsewhere)."""
        async with session_scope(self._sessions) as session:
            await session.execute(
                update(LessonRow)
                .where(LessonRow.id == lesson_id, LessonRow.status == "pending")
                .values(claimed_at=None, attempts=func.greatest(LessonRow.attempts - 1, 0))
            )

    async def start_sending(self, lesson_id: int, content_id: int, taught: Lesson | LessonStep) -> LessonRecord:
        async with session_scope(self._sessions) as session:
            row = await session.get_one(LessonRow, lesson_id, with_for_update=True)
            row.status, row.content_id, row.error = "sending", content_id, None
            # The payload is copied onto the day's row: practice and grading read it from here.
            for name, value in _taught_columns(taught).items():
                setattr(row, name, value)
            await session.flush()
            return LessonRecord.model_validate(row)

    async def add_message_id(self, lesson_id: int, message_id: int) -> None:
        """Record one sent chunk right away, so a crash mid-lesson resumes after it instead of repeating it."""
        appended = LessonRow.telegram_message_ids.op("||")(cast([message_id], JSONB))
        async with session_scope(self._sessions) as session:
            await session.execute(
                update(LessonRow).where(LessonRow.id == lesson_id).values(telegram_message_ids=appended)
            )

    async def finish_sending(self, lesson_id: int) -> LessonRecord:
        async with session_scope(self._sessions) as session:
            row = await session.get_one(LessonRow, lesson_id, with_for_update=True)
            row.status, row.sent_at, row.claimed_at = "sent", datetime.now(UTC), None
            await session.flush()
            return LessonRecord.model_validate(row)

    async def fail(self, lesson_id: int, reason: str, *, final: bool) -> LessonRecord:
        """A failed attempt: "failed" is retried later by the planner, a final one is "skipped" for the day."""
        async with session_scope(self._sessions) as session:
            row = await session.get_one(LessonRow, lesson_id, with_for_update=True)
            if row.status != "sent":
                # claimed_at stays: the planner waits a backoff after the last attempt before the next one.
                row.status, row.error = ("skipped" if final else "failed"), reason
            await session.flush()
            return LessonRecord.model_validate(row)

    async def close_past(self, before: date) -> int:
        """Mark unfinished rows of days before `before` as skipped; returns how many."""
        async with session_scope(self._sessions) as session:
            result = await session.execute(
                update(LessonRow)
                .where(LessonRow.lesson_date < before, LessonRow.status.in_(("pending", "sending", "failed")))
                .values(status="skipped", claimed_at=None, error=func.coalesce(LessonRow.error, "not sent that day"))
            )
            return int(narrow(CursorResult[Any], result).rowcount or 0)

    async def record_practice_day(
        self, learner_id: int, day: date, *, day_type: str, cefr: Cefr, curriculum_version: int | None
    ) -> LessonRecord:
        """The row of a day without a step (reviews, an exam): closed for delivery, and no part of the course.

        It is "skipped", so the scheduler stops offering the day and progression does not count it; its
        `topic_id` holds the day type. A row already there is returned as it is.
        """
        statement = (
            insert(LessonRow)
            .values(
                learner_id=learner_id,
                lesson_date=day,
                topic_id=day_type,
                cefr=cefr,
                curriculum_version=curriculum_version,
                schema_version=SCHEMA_VERSIONS["lesson"],
                status="skipped",
            )
            .on_conflict_do_nothing(index_elements=["learner_id", "lesson_date"])
        )
        async with session_scope(self._sessions) as session:
            await session.execute(statement)
            row = await self._find(session, learner_id, day)
            assert row is not None
            return LessonRecord.model_validate(row)

    async def _save(self, learner_id: int, day: date, **values: Any) -> LessonRecord:
        """Insert the day's row, or overwrite an earlier failed attempt; a sent lesson is final."""
        async with session_scope(self._sessions) as session:
            row = await self._find(session, learner_id, day)
            if row is None:
                row = LessonRow(learner_id=learner_id, lesson_date=day, **values)
                session.add(row)
            elif row.status == "sent":
                raise LessonAlreadySentError(f"lesson for learner {learner_id} on {day.isoformat()} is already sent")
            else:
                for name, value in values.items():
                    setattr(row, name, value)
            await session.flush()
            return LessonRecord.model_validate(row)


class LessonContentRepo:
    """Shared lesson content and the claim that makes sure one worker at a time writes it."""

    def __init__(self, sessions: SessionFactory) -> None:
        self._sessions = sessions

    async def claim(
        self,
        topic_id: str,
        cefr: Cefr,
        curriculum_version: int,
        content_key: str,
        *,
        owner: str,
        now: datetime,
        stale_after: timedelta,
        max_attempts: int,
    ) -> tuple[ClaimOutcome, LessonContentRecord]:
        """Get the content, or the right to write it, in one transaction.

        - "ready": written already, send it;
        - "claimed": the caller writes it now and then calls `finish` or `fail`;
        - "busy": someone else is writing it, or its last attempt failed less than `stale_after`
          ago (a cool-down, so an outage does not burn every attempt in a minute): try later;
        - "exhausted": `max_attempts` attempts failed; the topic is skipped.

        A "generating" claim older than `stale_after` belongs to a dead worker and is taken over.
        """
        new = (
            insert(LessonContentRow)
            .values(
                topic_id=topic_id,
                cefr=cefr,
                curriculum_version=curriculum_version,
                content_key=content_key,
                status="generating",
                schema_version=SCHEMA_VERSIONS["lesson"],
                attempts=1,
                claimed_at=now,
                claimed_by=owner,
            )
            .on_conflict_do_nothing(index_elements=["topic_id", "cefr", "curriculum_version", "content_key"])
            .returning(LessonContentRow.id)
        )
        async with session_scope(self._sessions) as session:
            created_id = (await session.execute(new)).scalar_one_or_none()
            row = await session.scalar(
                select(LessonContentRow)
                .where(
                    LessonContentRow.topic_id == topic_id,
                    LessonContentRow.cefr == cefr,
                    LessonContentRow.curriculum_version == curriculum_version,
                    LessonContentRow.content_key == content_key,
                )
                .with_for_update()
            )
            assert row is not None
            outcome = self._decide(row, created=created_id is not None, now=now, stale_after=stale_after)
            if outcome == "claimed" and created_id is None:
                if row.attempts >= max_attempts:
                    row.status, row.error = "failed", row.error or "abandoned on its last attempt"
                    outcome = "exhausted"
                else:
                    row.status, row.error = "generating", None
                    row.attempts, row.claimed_at, row.claimed_by = row.attempts + 1, now, owner
            elif outcome == "busy" and row.status == "failed" and row.attempts >= max_attempts:
                outcome = "exhausted"
            await session.flush()
            return outcome, LessonContentRecord.model_validate(row)

    @staticmethod
    def _decide(row: LessonContentRow, *, created: bool, now: datetime, stale_after: timedelta) -> ClaimOutcome:
        if created:
            return "claimed"
        if row.status == "ready":
            return "ready"
        if row.claimed_at is not None and row.claimed_at > now - stale_after:
            return "busy"
        return "claimed"

    async def finish(
        self, content_id: int, content: Lesson | TopicContent, *, run: RunReport | None = None
    ) -> LessonContentRecord:
        is_topic = isinstance(content, TopicContent)
        async with session_scope(self._sessions) as session:
            row = await session.get_one(LessonContentRow, content_id, with_for_update=True)
            row.status, row.payload, row.error = "ready", content.model_dump(mode="json"), None
            if isinstance(content, TopicContent):
                await _seed_critic_priors(session, content)
            row.run = run.model_dump(mode="json") if run is not None else None
            row.payload_kind = "topic" if is_topic else "lesson"
            row.schema_version = SCHEMA_VERSIONS["topic_content" if is_topic else "lesson"]
            row.generated_at = datetime.now(UTC)
            await session.flush()
            return LessonContentRecord.model_validate(row)

    async def fail(
        self, content_id: int, reason: str, *, run: RunReport | None = None, attempted: bool = True
    ) -> LessonContentRecord:
        """Record a failed run. `attempted=False`: the run never reached the model (an outage, the
        day's budget), so it is not one of the topic's attempts; the cool-down before the next still holds."""
        async with session_scope(self._sessions) as session:
            row = await session.get_one(LessonContentRow, content_id, with_for_update=True)
            if row.status != "ready":  # a late failure never overwrites content another worker finished
                row.status, row.error = "failed", reason
                row.run = run.model_dump(mode="json") if run is not None else None
                if not attempted:
                    row.attempts = max(row.attempts - 1, 0)
            await session.flush()
            return LessonContentRecord.model_validate(row)

    async def get(self, content_id: int) -> LessonContentRecord | None:
        """A content row by id; used to reuse the topic a learner is already partway through."""
        async with session_scope(self._sessions) as session:
            row = await session.get(LessonContentRow, content_id)
            return None if row is None else LessonContentRecord.model_validate(row)

    async def unavailable_topics(
        self, cefr: Cefr, curriculum_version: int, content_key: str, *, max_attempts: int
    ) -> set[str]:
        """Topics of this level and recipe whose every attempt failed: skipped by `next_topic`."""
        async with session_scope(self._sessions) as session:
            rows = await session.scalars(
                select(LessonContentRow.topic_id).where(
                    LessonContentRow.cefr == cefr,
                    LessonContentRow.curriculum_version == curriculum_version,
                    LessonContentRow.content_key == content_key,
                    LessonContentRow.status == "failed",
                    LessonContentRow.attempts >= max_attempts,
                )
            )
            return set(rows)

    async def ready_contents(self, content_key: str) -> list[LessonContentRecord]:
        """Every written and checked topic of this recipe, all levels (the placement test's bank)."""
        async with session_scope(self._sessions) as session:
            rows = await session.scalars(
                select(LessonContentRow)
                .where(LessonContentRow.content_key == content_key, LessonContentRow.status == "ready")
                .order_by(LessonContentRow.id)
            )
            return [LessonContentRecord.model_validate(row) for row in rows]

    async def ready_topics(self, cefr: Cefr, curriculum_version: int, content_key: str) -> set[str]:
        """Topics of this level and recipe whose content is written and checked."""
        async with session_scope(self._sessions) as session:
            rows = await session.scalars(
                select(LessonContentRow.topic_id).where(
                    LessonContentRow.cefr == cefr,
                    LessonContentRow.curriculum_version == curriculum_version,
                    LessonContentRow.content_key == content_key,
                    LessonContentRow.status == "ready",
                )
            )
            return set(rows)


class ItemRepo:
    """Learnable items: the core item of every taught topic (see `english_agent.items`)."""

    def __init__(self, sessions: SessionFactory) -> None:
        self._sessions = sessions

    @staticmethod
    async def _find(session: AsyncSession, key: str) -> ItemRow | None:
        return await session.scalar(select(ItemRow).where(ItemRow.key == key))

    async def get_by_key(self, key: str) -> ItemRecord | None:
        async with session_scope(self._sessions) as session:
            row = await self._find(session, key)
            return None if row is None else ItemRecord.model_validate(row)

    async def get_or_create(self, draft: ItemDraft, *, source_lesson_id: int | None = None) -> tuple[ItemRecord, bool]:
        """The item with `draft.key`, created from the draft if missing; the flag says whether it was created.

        An existing item is returned unchanged, so the lesson that first taught a topic stays its
        source. ON CONFLICT: the same item may be created from two threads or runs at once.
        """
        statement = (
            insert(ItemRow)
            .values(**draft.model_dump(mode="json"), source_lesson_id=source_lesson_id)
            .on_conflict_do_nothing(index_elements=[ItemRow.key])
            .returning(ItemRow.id)
        )
        async with session_scope(self._sessions) as session:
            created_id = (await session.execute(statement)).scalar_one_or_none()
            row = await self._find(session, draft.key)
            assert row is not None
            return ItemRecord.model_validate(row), created_id is not None

    async def ids_for_keys(self, keys: list[str]) -> dict[str, int]:
        """Map each existing item key to its id, in one query (for resolving per-step accuracy)."""
        if not keys:
            return {}
        async with session_scope(self._sessions) as session:
            rows = await session.execute(select(ItemRow.key, ItemRow.id).where(ItemRow.key.in_(keys)))
            return dict(rows.all())


class CardRepo:
    """FSRS cards, one per learner and item. Practice rates them itself; this is for readers and replays."""

    def __init__(self, sessions: SessionFactory, scheduler: ReviewScheduler) -> None:
        self._sessions = sessions
        self._scheduler = scheduler

    async def get(self, learner_id: int, item_id: int) -> CardRecord | None:
        async with session_scope(self._sessions) as session:
            row = await session.scalar(
                select(CardRow).where(CardRow.learner_id == learner_id, CardRow.item_id == item_id)
            )
            return None if row is None else CardRecord.model_validate(row)

    async def review(
        self,
        learner_id: int,
        item_id: int,
        rating: int,
        at: datetime,
        *,
        source: str,
        source_ref: str,
        payload: dict[str, Any] | None = None,
    ) -> CardRecord:
        async with session_scope(self._sessions) as session:
            row, _ = await _review_card(
                session,
                self._scheduler,
                learner_id=learner_id,
                item_id=item_id,
                rating=rating,
                at=at,
                source=source,
                source_ref=source_ref,
                payload=payload,
            )
            return CardRecord.model_validate(row)

    async def due(self, learner_id: int, now: datetime, *, limit: int = 20) -> list[CardRecord]:
        """The learner's cards due at `now`, most overdue first."""
        async with session_scope(self._sessions) as session:
            rows = await session.scalars(
                select(CardRow)
                .where(CardRow.learner_id == learner_id, CardRow.due_at <= now)
                .order_by(CardRow.due_at)
                .limit(limit)
            )
            return [CardRecord.model_validate(row) for row in rows]

    async def for_items(self, learner_id: int, item_ids: list[int]) -> list[CardRecord]:
        """The learner's cards for `item_ids` (those that exist), any order."""
        if not item_ids:
            return []
        async with session_scope(self._sessions) as session:
            rows = await session.scalars(
                select(CardRow).where(CardRow.learner_id == learner_id, CardRow.item_id.in_(item_ids))
            )
            return [CardRecord.model_validate(row) for row in rows]

    async def memory(self, learner_id: int, now: datetime) -> list[CardMemory]:
        """Every card of the learner with its item: when it is due and how likely it is recalled at `now`."""
        async with session_scope(self._sessions) as session:
            rows = (
                await session.execute(
                    select(CardRow, ItemRow)
                    .join(ItemRow, CardRow.item_id == ItemRow.id)
                    .where(CardRow.learner_id == learner_id)
                )
            ).all()
            return [
                CardMemory(
                    item_id=item.id,
                    item_key=item.key,
                    topic_id=item.topic_id,
                    due_at=card.due_at,
                    retrievability=self._scheduler.retrievability(card.fsrs_state, now),
                )
                for card, item in rows
            ]

    async def item_accuracy(self, learner_id: int, item_ids: list[int]) -> dict[int, ItemAccuracy]:
        """Per item: how many reviews, how many were correct (rating >= Good), on how many UTC days."""
        if not item_ids:
            return {}
        day = func.date(func.timezone("UTC", ReviewLogRow.reviewed_at))
        async with session_scope(self._sessions) as session:
            rows = await session.execute(
                select(
                    CardRow.item_id,
                    func.count(ReviewLogRow.id).label("checks"),
                    func.count(ReviewLogRow.id).filter(ReviewLogRow.rating >= GOOD).label("correct"),
                    func.count(func.distinct(day)).label("days"),
                )
                .join(ReviewLogRow, ReviewLogRow.card_id == CardRow.id)
                .where(CardRow.learner_id == learner_id, CardRow.item_id.in_(item_ids))
                .group_by(CardRow.item_id)
            )
            return {
                row.item_id: ItemAccuracy(item_id=row.item_id, checks=row.checks, correct=row.correct, days=row.days)
                for row in rows
            }


class ProfileRepo:
    """Versions of the learner profile, and the raw numbers a new version is computed from."""

    def __init__(self, sessions: SessionFactory) -> None:
        self._sessions = sessions

    async def latest(self, learner_id: int) -> LearnerProfileRecord | None:
        async with session_scope(self._sessions) as session:
            row = await session.scalar(
                select(LearnerProfileRow)
                .where(LearnerProfileRow.learner_id == learner_id)
                .order_by(LearnerProfileRow.version.desc())
                .limit(1)
            )
            return None if row is None else LearnerProfileRecord.model_validate(row)

    async def append(self, learner_id: int, profile: LearnerProfile) -> LearnerProfileRecord:
        async with session_scope(self._sessions) as session:
            # The learner row lock serialises appends from the polling and the grading thread.
            await session.get_one(LearnerRow, learner_id, with_for_update=True)
            current = await session.scalar(
                select(func.max(LearnerProfileRow.version)).where(LearnerProfileRow.learner_id == learner_id)
            )
            row = LearnerProfileRow(
                learner_id=learner_id,
                version=(current or 0) + 1,
                schema_version=SCHEMA_VERSIONS["learner_profile"],
                profile=profile.model_dump(mode="json"),
            )
            session.add(row)
            await session.flush()
            return LearnerProfileRecord.model_validate(row)

    async def inputs(self, learner_id: int, now: datetime, *, window_days: int) -> ProfileInputs:
        since = now - timedelta(days=window_days)
        async with session_scope(self._sessions) as session:
            learner = await session.get_one(LearnerRow, learner_id)
            lessons_sent = await session.scalar(
                select(func.count())
                .select_from(LessonRow)
                .where(LessonRow.learner_id == learner_id, LessonRow.status == "sent")
            )
            errors = (
                await session.scalars(
                    select(ErrorRow).where(
                        ErrorRow.learner_id == learner_id, ErrorRow.created_at >= since, ErrorRow.cancelled_at.is_(None)
                    )
                )
            ).all()
            item_ids = {error.item_id for error in errors if error.item_id is not None}
            items = (await session.scalars(select(ItemRow).where(ItemRow.id.in_(item_ids)))).all() if item_ids else []
            quiz_answers, quiz_correct = (
                await session.execute(
                    select(func.count(), func.count().filter(QuizAnswerRow.is_correct.is_(True)))
                    .select_from(QuizAnswerRow)
                    .where(QuizAnswerRow.learner_id == learner_id, QuizAnswerRow.answered_at >= since)
                )
            ).one()
            grades = (
                await session.scalars(
                    select(TranslationAnswerRow.grade).where(
                        TranslationAnswerRow.learner_id == learner_id,
                        TranslationAnswerRow.status == "graded",
                        TranslationAnswerRow.graded_at >= since,
                    )
                )
            ).all()
            cards, due_cards = (
                await session.execute(
                    select(func.count(), func.count().filter(CardRow.due_at <= now))
                    .select_from(CardRow)
                    .where(CardRow.learner_id == learner_id)
                )
            ).one()
            return ProfileInputs(
                cefr=narrow(Cefr, learner.cefr),
                window_days=window_days,
                lessons_sent=lessons_sent or 0,
                errors=[ErrorRecord.model_validate(error) for error in errors],
                items={item.id: ItemRecord.model_validate(item) for item in items},
                quiz_answers=quiz_answers,
                quiz_correct=quiz_correct,
                translation_grades=[TranslationGrade.model_validate(grade) for grade in grades if grade is not None],
                cards=cards,
                due_cards=due_cards,
            )


GRADED_KINDS = ("quiz_answer", "translation_sentence", "exam_answer", "probe")


class EvidenceRepo:
    """The learner's events, and the check that an agent's citations point at real ones."""

    def __init__(self, sessions: SessionFactory) -> None:
        self._sessions = sessions

    async def since(self, learner_id: int, after: datetime, *, topic_id: str | None = None) -> list[EvidenceRecord]:
        """The learner's evidence after `after` (cancelled included, flagged), oldest first; optionally one topic."""
        statement = select(EvidenceRow).where(EvidenceRow.learner_id == learner_id, EvidenceRow.occurred_at > after)
        if topic_id is not None:
            statement = statement.where(EvidenceRow.topic_id == topic_id)
        async with session_scope(self._sessions) as session:
            rows = await session.scalars(statement.order_by(EvidenceRow.occurred_at, EvidenceRow.id))
            return [EvidenceRecord.model_validate(row) for row in rows]

    async def for_items(self, learner_id: int, item_ids: list[int], *, limit: int) -> list[EvidenceRecord]:
        """The learner's latest graded answers on these items (not cancelled), oldest first."""
        if not item_ids:
            return []
        async with session_scope(self._sessions) as session:
            rows = await session.scalars(
                select(EvidenceRow)
                .where(
                    EvidenceRow.learner_id == learner_id,
                    EvidenceRow.item_id.in_(item_ids),
                    EvidenceRow.kind.in_(GRADED_KINDS),
                    EvidenceRow.cancelled_at.is_(None),
                )
                .order_by(EvidenceRow.occurred_at.desc(), EvidenceRow.id.desc())
                .limit(limit)
            )
            return sorted((EvidenceRecord.model_validate(row) for row in rows), key=lambda e: (e.occurred_at, e.id))

    async def topic_answers(self, learner_id: int, topic_ids: list[str]) -> dict[str, tuple[int, int]]:
        """Per topic: (graded answers, right ones), a left-out translation sentence not counted."""
        if not topic_ids:
            return {}
        right = or_(
            EvidenceRow.payload["is_correct"].as_boolean().is_(True),
            EvidenceRow.payload["verdict"].as_string() == "correct",
        )
        statement = (
            select(EvidenceRow.topic_id, func.count(), func.count().filter(right))
            .where(
                EvidenceRow.learner_id == learner_id,
                EvidenceRow.topic_id.in_(topic_ids),
                EvidenceRow.kind.in_(GRADED_KINDS),
                EvidenceRow.cancelled_at.is_(None),
                func.coalesce(EvidenceRow.payload["verdict"].as_string(), "") != "missing",
            )
            .group_by(EvidenceRow.topic_id)
        )
        async with session_scope(self._sessions) as session:
            return {topic: (total, correct) for topic, total, correct in await session.execute(statement) if topic}

    async def question_keys(self, learner_id: int) -> set[str]:
        """Every bank question the learner has answered (an exam asks only unseen ones)."""
        key = EvidenceRow.payload["question_key"].as_string()
        async with session_scope(self._sessions) as session:
            rows = await session.scalars(select(key).where(EvidenceRow.learner_id == learner_id, key.is_not(None)))
            return {row for row in rows if row}

    async def of_kind(self, learner_id: int, kind: EvidenceKind, since: datetime) -> list[EvidenceRecord]:
        """The learner's evidence of one kind from `since` on (not cancelled), oldest first."""
        async with session_scope(self._sessions) as session:
            rows = await session.scalars(
                select(EvidenceRow)
                .where(
                    EvidenceRow.learner_id == learner_id,
                    EvidenceRow.kind == kind,
                    EvidenceRow.occurred_at >= since,
                    EvidenceRow.cancelled_at.is_(None),
                )
                .order_by(EvidenceRow.occurred_at, EvidenceRow.id)
            )
            return [EvidenceRecord.model_validate(row) for row in rows]

    async def daily_answers(self, learner_id: int, timezone: str, since: datetime) -> list[DayAnswers]:
        """Per day of the learner's own calendar from `since` on: graded answers and the right ones.

        Overturned answers and left-out translation sentences are not counted; days without an
        answer are not listed.
        """
        day = func.date(func.timezone(timezone, EvidenceRow.occurred_at))
        right = or_(
            EvidenceRow.payload["is_correct"].as_boolean().is_(True),
            EvidenceRow.payload["verdict"].as_string() == "correct",
        )
        statement = (
            select(day, func.count(), func.count().filter(right))
            .where(
                EvidenceRow.learner_id == learner_id,
                EvidenceRow.kind.in_(GRADED_KINDS),
                EvidenceRow.cancelled_at.is_(None),
                EvidenceRow.occurred_at >= since,
                func.coalesce(EvidenceRow.payload["verdict"].as_string(), "") != "missing",
            )
            .group_by(day)
            .order_by(day)
        )
        async with session_scope(self._sessions) as session:
            return [
                DayAnswers(day=on, answers=answers, correct=correct)
                for on, answers, correct in await session.execute(statement)
            ]

    async def count_since(self, learner_id: int, kind: EvidenceKind, since: datetime) -> int:
        async with session_scope(self._sessions) as session:
            count = await session.scalar(
                select(func.count())
                .select_from(EvidenceRow)
                .where(EvidenceRow.learner_id == learner_id, EvidenceRow.kind == kind, EvidenceRow.occurred_at >= since)
            )
            return int(count or 0)

    async def record(
        self,
        learner_id: int,
        kind: EvidenceKind,
        *,
        source_ref: str,
        topic_id: str | None,
        payload: dict[str, Any],
        at: datetime,
    ) -> bool:
        """An event that is not an answer (a tutor question, a missed day, a word of feedback).

        False when its `source_ref` is already recorded: the replay changes nothing.
        """
        async with session_scope(self._sessions) as session:
            return await _add_evidence(
                session,
                learner_id=learner_id,
                kind=kind,
                source_ref=source_ref,
                occurred_at=at,
                lesson_topic_id=topic_id,
                payload=payload,
            )

    async def invalid_citations(
        self, learner_id: int, evidence_ids: list[int], *, topic_id: str | None = None
    ) -> list[int]:
        """The cited ids that cannot back a decision, in citation order; empty when all of them can.

        An id is invalid when no such row exists, it is another learner's, it was cancelled, or
        (with `topic_id`) it is about another topic.
        """
        async with session_scope(self._sessions) as session:
            return await _invalid_citations(session, learner_id, evidence_ids, topic_id=topic_id)


class InvalidCitationsError(ValueError):
    """A write cited evidence that cannot back it; `ids` are the offending ones."""

    def __init__(self, ids: list[int]) -> None:
        super().__init__(f"evidence ids that do not exist, are another learner's or were cancelled: {ids}")
        self.ids = ids


async def _invalid_citations(
    session: AsyncSession, learner_id: int, evidence_ids: list[int], *, topic_id: str | None = None
) -> list[int]:
    if not evidence_ids:
        return []
    statement = select(EvidenceRow.id).where(
        EvidenceRow.id.in_(evidence_ids),
        EvidenceRow.learner_id == learner_id,
        EvidenceRow.cancelled_at.is_(None),
    )
    if topic_id is not None:
        statement = statement.where(EvidenceRow.topic_id == topic_id)
    valid = set(await session.scalars(statement))
    return [evidence_id for evidence_id in evidence_ids if evidence_id not in valid]


async def _require_citations(session: AsyncSession, learner_id: int, evidence_ids: list[int]) -> None:
    if not evidence_ids:
        raise InvalidCitationsError([])
    if invalid := await _invalid_citations(session, learner_id, evidence_ids):
        raise InvalidCitationsError(invalid)


class ContentOrderRepo:
    """Remedial and contrast lessons on order: one per brief and level, whoever ordered it first."""

    def __init__(self, sessions: SessionFactory) -> None:
        self._sessions = sessions

    async def order(self, brief: ContentBrief, cefr: Cefr) -> ContentOrder:
        """Order the brief's lesson; an order already there (any status) is returned as it is."""
        statement = (
            insert(ContentOrderRow)
            .values(topic_id=brief.topic_id, cefr=cefr, brief=brief.model_dump(mode="json"), status="ordered")
            .on_conflict_do_nothing(index_elements=["topic_id", "cefr"])
        )
        async with session_scope(self._sessions) as session:
            await session.execute(statement)
            row = await session.scalar(
                select(ContentOrderRow).where(ContentOrderRow.topic_id == brief.topic_id, ContentOrderRow.cefr == cefr)
            )
            assert row is not None
            return ContentOrder.model_validate(row)

    async def by_topic(self, topic_id: str, cefr: Cefr) -> ContentOrder | None:
        async with session_scope(self._sessions) as session:
            row = await session.scalar(
                select(ContentOrderRow).where(ContentOrderRow.topic_id == topic_id, ContentOrderRow.cefr == cefr)
            )
            return None if row is None else ContentOrder.model_validate(row)

    async def open_orders(self, limit: int) -> list[ContentOrder]:
        async with session_scope(self._sessions) as session:
            rows = await session.scalars(
                select(ContentOrderRow)
                .where(ContentOrderRow.status == "ordered")
                .order_by(ContentOrderRow.created_at)
                .limit(limit)
            )
            return [ContentOrder.model_validate(row) for row in rows]

    async def finish(self, order_id: int, status: OrderStatus, content_id: int | None, now: datetime) -> None:
        async with session_scope(self._sessions) as session:
            row = await session.get_one(ContentOrderRow, order_id)
            row.status, row.content_id, row.finished_at = status, content_id, now


class ExerciseRepo:
    """Composed exercises; each starts at the Critic's difficulty estimate in `question_stats`."""

    def __init__(self, sessions: SessionFactory) -> None:
        self._sessions = sessions

    async def save(self, exercises: list[BankExercise], priors: dict[str, float]) -> None:
        if not exercises:
            return
        rows = [{**e.model_dump(mode="json", exclude={"created_at"}), "created_at": e.created_at} for e in exercises]
        stats = [
            {
                "question_key": e.question_key,
                "item_id": e.item_id,
                "topic_id": e.topic_id,
                "kind": "quiz",
                "difficulty": priors[e.question_key],
                "prior": priors[e.question_key],
                "prior_source": "critic",
                "updated_at": func.now(),
            }
            for e in exercises
            if e.question_key in priors
        ]
        async with session_scope(self._sessions) as session:
            await session.execute(
                insert(ExerciseRow).values(rows).on_conflict_do_nothing(index_elements=["question_key"])
            )
            if stats:
                await session.execute(
                    insert(QuestionStatRow).values(stats).on_conflict_do_nothing(index_elements=["question_key"])
                )

    async def get(self, keys: list[str]) -> list[BankExercise]:
        """The exercises with these keys, in the order asked (unknown keys are left out)."""
        if not keys:
            return []
        async with session_scope(self._sessions) as session:
            rows = {
                row.question_key: row
                for row in await session.scalars(select(ExerciseRow).where(ExerciseRow.question_key.in_(keys)))
            }
            return [BankExercise.model_validate(rows[key]) for key in keys if key in rows]


class ExamRepo:
    """Exams as they run: one per learner and day; each answer is evidence and moves the ability."""

    def __init__(self, sessions: SessionFactory) -> None:
        self._sessions = sessions

    async def create(
        self,
        learner_id: int,
        day: date,
        topic_ids: list[str],
        ability: float,
        pool: list[PoolQuestion],
        kind: ExamKind = "exam",
    ) -> ExamRecord | None:
        """Start the day's exam (or placement test); None when it was started already."""
        statement = (
            insert(ExamRow)
            .values(
                learner_id=learner_id,
                plan_date=day,
                kind=kind,
                state="running",
                topic_ids=topic_ids,
                ability_start=ability,
                ability=ability,
                pool=[question.model_dump(mode="json") for question in pool],
            )
            .on_conflict_do_nothing(index_elements=["learner_id", "plan_date", "kind"])
            .returning(ExamRow.id)
        )
        async with session_scope(self._sessions) as session:
            exam_id = await session.scalar(statement)
        return None if exam_id is None else await self.get(exam_id)

    async def get(self, exam_id: int) -> ExamRecord | None:
        async with session_scope(self._sessions) as session:
            row = await session.get(ExamRow, exam_id)
            return None if row is None else ExamRecord.model_validate(row)

    async def add_poll(self, exam_id: int, telegram_poll_id: str, question_key: str) -> None:
        async with session_scope(self._sessions) as session:
            session.add(ExamPollRow(telegram_poll_id=telegram_poll_id, exam_id=exam_id, question_key=question_key))

    async def has_open_poll(self, exam_id: int) -> bool:
        async with session_scope(self._sessions) as session:
            open_poll = await session.scalar(
                select(ExamPollRow.telegram_poll_id).where(
                    ExamPollRow.exam_id == exam_id, ExamPollRow.answered.is_(False)
                )
            )
            return open_poll is not None

    async def record_answer(self, telegram_poll_id: str, telegram_chat_id: str, option_ids: list[int]) -> int | None:
        """Store one exam answer (evidence, Elo, the exam's estimate); the exam id, or None if not an open exam poll."""
        now = datetime.now(UTC)
        async with session_scope(self._sessions) as session:
            poll = await session.get(ExamPollRow, telegram_poll_id, with_for_update=True)
            if poll is None or poll.answered:
                return None
            exam = await session.get_one(ExamRow, poll.exam_id, with_for_update=True)
            learner = await session.get(LearnerRow, exam.learner_id)
            if exam.state != "running" or learner is None or learner.telegram_chat_id != telegram_chat_id:
                return None
            asked = next(PoolQuestion.model_validate(q) for q in exam.pool if q["question_key"] == poll.question_key)
            correct = option_ids == [asked.question.correct_option]
            poll.answered = True
            exam.answers = [
                *exam.answers,
                {"question_key": asked.question_key, "topic_id": asked.topic_id, "correct": correct},
            ]
            await _add_evidence(
                session,
                learner_id=exam.learner_id,
                kind="exam_answer",
                source_ref=f"exam:{exam.id}:{asked.question_key}"[:64],
                occurred_at=now,
                lesson_topic_id=asked.topic_id,
                item_id=asked.item_id,
                payload={"exam_id": exam.id, "is_correct": correct},
                question_text=asked.question.question,
                question_kind="quiz",
                correct=correct,
            )
            return exam.id

    async def finish(self, exam_id: int, report: ExamReport, now: datetime) -> None:
        async with session_scope(self._sessions) as session:
            row = await session.get_one(ExamRow, exam_id, with_for_update=True)
            row.state, row.report, row.finished_at = "finished", report.model_dump(mode="json"), now

    async def last_exam_on(self, learner_id: int) -> date | None:
        async with session_scope(self._sessions) as session:
            return await session.scalar(
                select(func.max(ExamRow.plan_date)).where(ExamRow.learner_id == learner_id, ExamRow.kind == "exam")
            )

    async def of_day(self, learner_id: int, day: date) -> ExamRecord | None:
        """The learner's exam of `day` (not a placement test), if one was started."""
        async with session_scope(self._sessions) as session:
            row = await session.scalar(
                select(ExamRow).where(
                    ExamRow.learner_id == learner_id, ExamRow.plan_date == day, ExamRow.kind == "exam"
                )
            )
            return None if row is None else ExamRecord.model_validate(row)

    async def examined_topics(self, learner_id: int) -> set[str]:
        """Every topic an exam of the learner covered, whatever its verdict."""
        async with session_scope(self._sessions) as session:
            blocks = await session.scalars(
                select(ExamRow.topic_ids).where(ExamRow.learner_id == learner_id, ExamRow.kind == "exam")
            )
            return {topic for block in blocks for topic in block}


class PlanRepo:
    """Day plans: committed once per learner and day; committing again returns the plan already there."""

    def __init__(self, sessions: SessionFactory) -> None:
        self._sessions = sessions

    async def get(self, learner_id: int, day: date) -> DayPlanRecord | None:
        async with session_scope(self._sessions) as session:
            row = await session.scalar(
                select(DayPlanRow).where(DayPlanRow.learner_id == learner_id, DayPlanRow.plan_date == day)
            )
            return None if row is None else DayPlanRecord.model_validate(row)

    async def start(self, learner_id: int, day: date) -> bool:
        """Claim the day for a Mentor session: False when a session ran or a plan exists already."""
        statement = (
            insert(DayPlanRow)
            .values(learner_id=learner_id, plan_date=day, state="running")
            .on_conflict_do_nothing(index_elements=["learner_id", "plan_date"])
            .returning(DayPlanRow.id)
        )
        async with session_scope(self._sessions) as session:
            return await session.scalar(statement) is not None

    async def record_trajectory(self, learner_id: int, day: date, trajectory: list[dict[str, Any]]) -> None:
        """Keep the trace of a session that ended without a plan; the day stays open for the morning."""
        async with session_scope(self._sessions) as session:
            await session.execute(
                update(DayPlanRow)
                .where(
                    DayPlanRow.learner_id == learner_id,
                    DayPlanRow.plan_date == day,
                    DayPlanRow.state.in_(("pending", "running")),
                )
                .values(trajectory=trajectory)
            )

    async def commit(
        self, plan: DayPlan, *, trajectory: list[dict[str, Any]] | None = None, now: datetime
    ) -> DayPlanRecord:
        """Fix the plan for its day; a day already committed keeps its plan (a replayed commit is a no-op).

        Without a `trajectory`, the trace of an earlier session for the day stays.
        """
        state = "committed" if plan.source == "agent" else "fallback"
        values = {"state": state, "plan": plan.model_dump(mode="json"), "trajectory": trajectory, "committed_at": now}
        statement = insert(DayPlanRow).values(learner_id=plan.learner_id, plan_date=plan.plan_date, **values)
        statement = statement.on_conflict_do_update(
            index_elements=["learner_id", "plan_date"],
            set_={key: value for key, value in values.items() if key != "trajectory" or trajectory is not None},
            where=DayPlanRow.state.in_(("pending", "running")),
        )
        async with session_scope(self._sessions) as session:
            await session.execute(statement)
            row = await session.scalar(
                select(DayPlanRow).where(
                    DayPlanRow.learner_id == plan.learner_id, DayPlanRow.plan_date == plan.plan_date
                )
            )
            assert row is not None
            return DayPlanRecord.model_validate(row)


class KnowledgeRepo:
    """Mastery estimates (written with each graded answer, `_add_evidence`), topic marks and statuses."""

    def __init__(self, sessions: SessionFactory, scheduler: ReviewScheduler | None = None) -> None:
        self._sessions = sessions
        self._scheduler = scheduler or ReviewScheduler()

    async def mark_topics(
        self, learner_id: int, topic_ids: list[str], mark: TopicMark, *, source_ref: str, at: datetime
    ) -> None:
        """Credit topics (placement test) or confirm them (exam); marking again keeps the first time."""
        if not topic_ids:
            return
        async with session_scope(self._sessions) as session:
            await session.execute(
                insert(TopicMarkRow)
                .values(
                    [
                        {
                            "learner_id": learner_id,
                            "topic_id": topic,
                            "mark": mark,
                            "source_ref": source_ref,
                            "marked_at": at,
                        }
                        for topic in topic_ids
                    ]
                )
                .on_conflict_do_nothing(index_elements=["learner_id", "topic_id", "mark"])
            )

    async def topic_statuses(self, learner_id: int, now: datetime) -> dict[str, ElementStatus]:
        """Every topic the learner has a signal on (a sent step, a card, a mark); the rest are not open.

        An item's status comes from its card's recall, its mastery (mean P over its calibrated
        questions) and the topic's marks; a topic is as known as its weakest item and, until all
        its steps were sent, at most "learning".
        """
        async with session_scope(self._sessions) as session:
            marks: dict[str, set[str]] = {}
            for topic, mark in await session.execute(
                select(TopicMarkRow.topic_id, TopicMarkRow.mark).where(TopicMarkRow.learner_id == learner_id)
            ):
                marks.setdefault(topic, set()).add(mark)
            taught = {
                topic: (sent, total)
                for topic, sent, total in await session.execute(
                    select(
                        LessonRow.topic_id,
                        func.count(func.distinct(LessonRow.step_index)),
                        func.max(LessonRow.step_count),
                    )
                    .where(LessonRow.learner_id == learner_id, LessonRow.status == "sent", LessonRow.variant == "main")
                    .group_by(LessonRow.topic_id)
                )
            }
            cards = (
                await session.execute(
                    select(CardRow.item_id, ItemRow.topic_id, CardRow.fsrs_state, CardRow.reviews)
                    .join(ItemRow, ItemRow.id == CardRow.item_id)
                    .where(CardRow.learner_id == learner_id)
                )
            ).all()
            item_ids = [item_id for item_id, *_ in cards]
            difficulties: dict[int, list[float]] = {}
            if item_ids:
                for question_item, difficulty in await session.execute(
                    select(QuestionStatRow.item_id, QuestionStatRow.difficulty).where(
                        QuestionStatRow.item_id.in_(item_ids)
                    )
                ):
                    if question_item is not None:
                        difficulties.setdefault(question_item, []).append(difficulty)
            abilities = {
                row.scope: row.rating
                for row in await session.scalars(
                    select(LearnerAbilityRow).where(LearnerAbilityRow.learner_id == learner_id)
                )
            }

        items: dict[str, list[ElementStatus]] = {}
        for item_id, topic, state, reviews in cards:
            mastery = None
            if "overall" in abilities and difficulties.get(item_id):
                meta = topic_meta(topic)
                offsets = [abilities[tag] for tag in (meta.tags if meta is not None else ()) if tag in abilities]
                chances = [probability(abilities["overall"], offsets, d) for d in difficulties[item_id]]
                mastery = sum(chances) / len(chances)
            items.setdefault(topic, []).append(
                element_status(
                    reviews=reviews,
                    recall=self._scheduler.retrievability(state, now) if reviews else None,
                    mastery=mastery,
                    credited="credited" in marks.get(topic, set()),
                    confirmed="confirmed" in marks.get(topic, set()),
                )
            )

        statuses: dict[str, ElementStatus] = {}
        for topic in set(marks) | set(taught) | set(items):
            topic_marks = marks.get(topic, set())
            if topic in items:
                status = topic_status(items[topic])
            elif topic_marks:
                status = "confirmed" if "confirmed" in topic_marks else "credited"
            else:
                status = "learning"  # sent, not answered yet
            sent, total = taught.get(topic, (0, 0))
            if topic in taught and sent < total and not topic_marks and status in KNOWN:
                status = "learning"
            statuses[topic] = status
        return statuses

    async def known_topics(self, learner_id: int, now: datetime) -> set[str]:
        """Topics that open what depends on them (credited, mastered, confirmed): the frontier's input."""
        return {topic for topic, status in (await self.topic_statuses(learner_id, now)).items() if status in KNOWN}

    async def ability(self, learner_id: int) -> LearnerAbility | None:
        """None until the learner's first graded answer."""
        async with session_scope(self._sessions) as session:
            rows = (
                await session.scalars(select(LearnerAbilityRow).where(LearnerAbilityRow.learner_id == learner_id))
            ).all()
        overall = next((row for row in rows if row.scope == "overall"), None)
        if overall is None:
            return None
        tags = {row.scope: row.rating for row in rows if row.scope != "overall"}
        return LearnerAbility(overall=overall.rating, tags=tags, answers=overall.answers)

    async def questions(self, keys: list[str]) -> dict[str, QuestionStat]:
        if not keys:
            return {}
        async with session_scope(self._sessions) as session:
            rows = await session.scalars(select(QuestionStatRow).where(QuestionStatRow.question_key.in_(keys)))
            return {row.question_key: QuestionStat.model_validate(row) for row in rows}


class MentorMemoryRepo:
    """The Mentor's journal, hypotheses and dossier; outcomes and statuses are written by code only."""

    def __init__(self, sessions: SessionFactory) -> None:
        self._sessions = sessions

    # -- journal -------------------------------------------------------------------

    async def add_entry(
        self,
        learner_id: int,
        *,
        decision: str,
        reason: str,
        evidence_ids: list[int],
        expectation: Expectation | None = None,
    ) -> JournalEntry:
        """Append a decision; raises `InvalidCitationsError` unless every cited id can back it."""
        async with session_scope(self._sessions) as session:
            await _require_citations(session, learner_id, evidence_ids)
            row = JournalEntryRow(
                learner_id=learner_id,
                decision=decision,
                reason=reason,
                evidence_ids=evidence_ids,
                expectation=expectation.model_dump(mode="json") if expectation is not None else None,
                due_on=expectation.due_on if expectation is not None else None,
            )
            session.add(row)
            await session.flush()
            return JournalEntry.model_validate(row)

    async def entries(self, learner_id: int, *, after_id: int = 0, limit: int = 100) -> list[JournalEntry]:
        """The learner's entries newer than `after_id`, oldest first (at most `limit`, the newest ones)."""
        async with session_scope(self._sessions) as session:
            rows = await session.scalars(
                select(JournalEntryRow)
                .where(JournalEntryRow.learner_id == learner_id, JournalEntryRow.id > after_id)
                .order_by(JournalEntryRow.id.desc())
                .limit(limit)
            )
            return sorted((JournalEntry.model_validate(row) for row in rows), key=lambda entry: entry.id)

    async def check_due_expectations(self, today: date, now: datetime) -> int:
        """Compute the outcome of every expectation due by `today` that has none yet; returns how many.

        The window is from the entry to the end of `due_on` (UTC). A translation sentence the learner
        left out is not an answer and does not count.
        """
        checked = 0
        async with session_scope(self._sessions) as session:
            due = await session.scalars(
                select(JournalEntryRow)
                .where(JournalEntryRow.outcome.is_(None), JournalEntryRow.due_on <= today)
                .with_for_update(skip_locked=True)
            )
            for row in due:
                assert row.expectation is not None
                expectation = Expectation.model_validate(row.expectation)
                until = datetime.combine(expectation.due_on + timedelta(days=1), datetime.min.time(), UTC)
                observations = await _observations(session, row.learner_id, expectation, row.created_at, until)
                row.outcome, row.checked_at = evaluate_expectation(expectation, observations), now
                checked += 1
        return checked

    # -- hypotheses ------------------------------------------------------------------

    async def open_hypothesis(
        self,
        learner_id: int,
        *,
        statement_ru: str,
        evidence_ids: list[int],
        topic_id: str | None = None,
        item_ids: list[int] | None = None,
        now: datetime,
    ) -> Hypothesis:
        async with session_scope(self._sessions) as session:
            await _require_citations(session, learner_id, evidence_ids)
            row = HypothesisRow(
                learner_id=learner_id,
                statement_ru=statement_ru,
                topic_id=topic_id,
                item_ids=item_ids or [],
                evidence_ids=evidence_ids,
                status="open",
                opened_at=now,
                last_evidence_at=now,
            )
            session.add(row)
            await session.flush()
            return Hypothesis.model_validate(row)

    async def move_hypothesis(
        self, learner_id: int, hypothesis_id: int, status: HypothesisStatus, *, evidence_ids: list[int], now: datetime
    ) -> Hypothesis:
        """Move a hypothesis on the evidence that moved it; raises `ValueError` for a move the rules forbid."""
        async with session_scope(self._sessions) as session:
            row = await session.get(HypothesisRow, hypothesis_id, with_for_update=True)
            if row is None or row.learner_id != learner_id:
                raise ValueError(f"no hypothesis {hypothesis_id} for this learner")
            current = narrow(HypothesisStatus, row.status)
            if not can_move(current, status):
                raise ValueError(f"a hypothesis cannot move from {current} to {status}")
            await _require_citations(session, learner_id, evidence_ids)
            row.status = status
            row.evidence_ids = list(dict.fromkeys([*row.evidence_ids, *evidence_ids]))
            row.last_evidence_at = now
            if status in CLOSED_HYPOTHESES:
                row.closed_at = now
            await session.flush()
            return Hypothesis.model_validate(row)

    async def open_hypotheses(self, learner_id: int) -> list[Hypothesis]:
        async with session_scope(self._sessions) as session:
            rows = await session.scalars(
                select(HypothesisRow)
                .where(HypothesisRow.learner_id == learner_id, HypothesisRow.status.in_(("open", "probing")))
                .order_by(HypothesisRow.id)
            )
            return [Hypothesis.model_validate(row) for row in rows]

    async def close_stale(self, now: datetime) -> int:
        """Mark every hypothesis without new evidence for two weeks as stale; returns how many."""
        async with session_scope(self._sessions) as session:
            result = await session.execute(
                update(HypothesisRow)
                .where(
                    HypothesisRow.status.in_(("open", "probing")),
                    HypothesisRow.last_evidence_at <= now - STALE_AFTER,
                )
                .values(status="stale", closed_at=now)
            )
            return int(narrow(CursorResult[Any], result).rowcount or 0)

    # -- dossier -------------------------------------------------------------------

    async def latest_dossier(self, learner_id: int) -> Dossier | None:
        async with session_scope(self._sessions) as session:
            payload = await session.scalar(
                select(DossierRow.payload)
                .where(DossierRow.learner_id == learner_id)
                .order_by(DossierRow.id.desc())
                .limit(1)
            )
            return None if payload is None else Dossier.model_validate(payload)

    async def save_dossier(self, dossier: Dossier) -> None:
        async with session_scope(self._sessions) as session:
            session.add(
                DossierRow(
                    learner_id=dossier.learner_id,
                    until_entry_id=dossier.until_entry_id,
                    payload=dossier.model_dump(mode="json"),
                )
            )


async def _observations(
    session: AsyncSession, learner_id: int, expectation: Expectation, since: datetime, until: datetime
) -> list[Observation]:
    """The learner's graded answers on the expectation's topic or item in [since, until)."""
    statement = (
        select(EvidenceRow.kind, EvidenceRow.payload, ErrorRow.error_type)
        .outerjoin(ErrorRow, ErrorRow.id == EvidenceRow.error_id)
        .where(
            EvidenceRow.learner_id == learner_id,
            EvidenceRow.kind.in_(("quiz_answer", "translation_sentence", "exam_answer", "probe")),
            EvidenceRow.cancelled_at.is_(None),
            EvidenceRow.occurred_at >= since,
            EvidenceRow.occurred_at < until,
        )
    )
    if expectation.item_id is not None:
        statement = statement.where(EvidenceRow.item_id == expectation.item_id)
    else:
        statement = statement.where(EvidenceRow.topic_id == expectation.topic_id)
    observations: list[Observation] = []
    for kind, payload, error_type in await session.execute(statement):
        if kind == "translation_sentence":
            if payload.get("verdict") == "missing":
                continue
            correct = payload.get("verdict") == "correct"
        else:
            correct = bool(payload.get("is_correct"))
        observations.append(Observation(correct=correct, error_type=error_type or payload.get("error_type")))
    return observations


class PracticeRepo:
    """The quiz and the translation task sent after each lesson, and the learner's answers to them."""

    def __init__(self, sessions: SessionFactory, scheduler: ReviewScheduler) -> None:
        self._sessions = sessions
        self._scheduler = scheduler

    async def delivery(self, lesson_id: int, kind: PracticeKind) -> PracticeDeliveryRecord | None:
        async with session_scope(self._sessions) as session:
            row = await session.scalar(
                select(PracticeDeliveryRow).where(
                    PracticeDeliveryRow.lesson_id == lesson_id, PracticeDeliveryRow.kind == kind
                )
            )
            return None if row is None else PracticeDeliveryRecord.model_validate(row)

    async def claim_delivery(
        self, lesson_id: int, kind: PracticeKind, item_count: int, *, payload: dict[str, Any] | None = None
    ) -> PracticeDeliveryRecord | None:
        """Reserve the block before sending it; None when it is already claimed (never send twice)."""
        statement = (
            insert(PracticeDeliveryRow)
            .values(lesson_id=lesson_id, kind=kind, item_count=item_count, payload=payload)
            .on_conflict_do_nothing(index_elements=["lesson_id", "kind"])
            .returning(PracticeDeliveryRow.id)
        )
        async with session_scope(self._sessions) as session:
            delivery_id = (await session.execute(statement)).scalar_one_or_none()
            if delivery_id is None:
                return None
            row = await session.get(PracticeDeliveryRow, delivery_id)
            return PracticeDeliveryRecord.model_validate(row)

    async def mark_sent(self, delivery_id: int, message_ids: list[int]) -> PracticeDeliveryRecord:
        async with session_scope(self._sessions) as session:
            row = await session.get_one(PracticeDeliveryRow, delivery_id)
            row.sent_at = datetime.now(UTC)
            row.telegram_message_ids = message_ids
            await session.flush()
            return PracticeDeliveryRecord.model_validate(row)

    async def add_poll(
        self,
        delivery_id: int,
        *,
        position: int,
        telegram_poll_id: str,
        telegram_message_id: int,
        item_id: int | None,
        question: QuizQuestion,
    ) -> QuizPollRecord:
        row = QuizPollRow(
            delivery_id=delivery_id,
            position=position,
            telegram_poll_id=telegram_poll_id,
            telegram_message_id=telegram_message_id,
            item_id=item_id,
            question=question.model_dump(mode="json"),
        )
        async with session_scope(self._sessions) as session:
            session.add(row)
            await session.flush()
            return QuizPollRecord.model_validate(row)

    async def record_poll_answer(
        self, telegram_poll_id: str, telegram_chat_id: str, option_ids: list[int]
    ) -> QuizResult | None:
        """Store one answer; a wrong one also goes to `errors`, and the poll's item is rated for FSRS.

        None for an unknown poll or a repeated answer. One transaction: the answer, the error,
        the card and the review log are all there or none of them is.
        """
        now = datetime.now(UTC)
        async with session_scope(self._sessions) as session:
            poll = await session.scalar(select(QuizPollRow).where(QuizPollRow.telegram_poll_id == telegram_poll_id))
            learner = await session.scalar(select(LearnerRow).where(LearnerRow.telegram_chat_id == telegram_chat_id))
            if poll is None or learner is None:
                return None
            question = QuizQuestion.model_validate(poll.question)
            is_correct = option_ids == [question.correct_option]
            answer = {"poll_id": poll.id, "learner_id": learner.id, "option_ids": option_ids, "is_correct": is_correct}
            answer_id = (
                await session.execute(
                    insert(QuizAnswerRow)
                    .values(**answer, answered_at=now)
                    .on_conflict_do_nothing(index_elements=["poll_id", "learner_id"])
                    .returning(QuizAnswerRow.id)
                )
            ).scalar_one_or_none()
            if answer_id is None:
                return None
            error = None
            if not is_correct:
                error = ErrorRow(
                    learner_id=learner.id,
                    item_id=poll.item_id,
                    kind="quiz",
                    original=", ".join(question.options[i] for i in option_ids if 0 <= i < len(question.options)),
                    corrected=question.options[question.correct_option],
                    error_type=question.kind,
                    explanation_ru=question.explanation_ru,
                )
                session.add(error)
                await session.flush()
            await _add_evidence(
                session,
                learner_id=learner.id,
                # A probe's answer is evidence of its own kind: it is what moves a hypothesis.
                kind="probe" if await _asked_as_probe(session, poll) else "quiz_answer",
                source_ref=f"quiz_answer:{answer_id}",
                occurred_at=now,
                lesson_topic_id=await _delivery_topic(session, poll.delivery_id),
                item_id=poll.item_id,
                error_id=error.id if error is not None else None,
                payload={"poll_id": poll.id, "is_correct": is_correct},
                question_text=question.question,
                question_kind="quiz",
                correct=is_correct,
            )
            if poll.item_id is not None:
                await _review_card(
                    session,
                    self._scheduler,
                    learner_id=learner.id,
                    item_id=poll.item_id,
                    rating=quiz_rating(is_correct),
                    at=now,
                    source="quiz",
                    source_ref=f"quiz_answer:{answer_id}",
                    payload={"poll_id": poll.id},
                )

            delivery = await session.get_one(PracticeDeliveryRow, poll.delivery_id, with_for_update=True)
            answered = (
                await session.execute(
                    select(QuizPollRow.question, QuizAnswerRow.is_correct)
                    .join(QuizAnswerRow, QuizAnswerRow.poll_id == QuizPollRow.id)
                    .where(QuizPollRow.delivery_id == delivery.id, QuizAnswerRow.learner_id == learner.id)
                    .order_by(QuizPollRow.position)
                )
            ).all()
            if delivery.completed_at is not None or len(answered) < delivery.item_count:
                return QuizResult(learner_id=learner.id, is_correct=is_correct, completed=False)
            delivery.completed_at = now
            # The evening translation is promised only while it can still come: the day sent a step (a
            # day of reviews or an exam is a "skipped" row), it is still that day for the learner, and
            # the task has not gone out already (a quiz finished late).
            day = (
                await session.execute(
                    select(LessonRow.status, LessonRow.lesson_date).where(LessonRow.id == delivery.lesson_id)
                )
            ).one()
            translation = await session.scalar(
                select(PracticeDeliveryRow.id).where(
                    PracticeDeliveryRow.lesson_id == delivery.lesson_id, PracticeDeliveryRow.kind == "translation"
                )
            )
            still_today = day.lesson_date == local_today(learner.timezone, now)
            return QuizResult(
                learner_id=learner.id,
                is_correct=is_correct,
                completed=True,
                results=[(QuizQuestion.model_validate(payload), correct) for payload, correct in answered],
                translation_follows=day.status == "sent" and translation is None and still_today,
                day=day.lesson_date,
            )

    async def open_translation(self, telegram_chat_id: str) -> OpenTranslationTask | None:
        """The learner's latest sent translation task if it still waits for an answer (none yet, or grading failed)."""
        async with session_scope(self._sessions) as session:
            found = (
                await session.execute(
                    select(PracticeDeliveryRow, LessonRow)
                    .join(LessonRow, LessonRow.id == PracticeDeliveryRow.lesson_id)
                    .join(LearnerRow, LearnerRow.id == LessonRow.learner_id)
                    .where(
                        LearnerRow.telegram_chat_id == telegram_chat_id,
                        PracticeDeliveryRow.kind == "translation",
                        PracticeDeliveryRow.sent_at.is_not(None),
                    )
                    .order_by(PracticeDeliveryRow.sent_at.desc())
                    .limit(1)
                )
            ).first()
            if found is None:
                return None
            delivery, lesson = found
            answer = await session.scalar(
                select(TranslationAnswerRow).where(TranslationAnswerRow.delivery_id == delivery.id)
            )
            if (answer is not None and answer.status != "failed") or lesson.payload is None:
                return None
            return OpenTranslationTask(
                learner_id=lesson.learner_id,
                delivery=PracticeDeliveryRecord.model_validate(delivery),
            )

    async def start_translation_answer(
        self, delivery_id: int, learner_id: int, answer_text: str
    ) -> TranslationAnswerRecord | None:
        """Take the answer for grading; a failed earlier attempt is replaced. None if one is pending or graded."""
        async with session_scope(self._sessions) as session:
            row = await session.scalar(
                select(TranslationAnswerRow).where(TranslationAnswerRow.delivery_id == delivery_id).with_for_update()
            )
            if row is None:
                row = TranslationAnswerRow(
                    delivery_id=delivery_id, learner_id=learner_id, answer_text=answer_text, status="pending"
                )
                session.add(row)
            elif row.status == "failed":
                row.answer_text, row.status, row.error, row.progress_message_id = answer_text, "pending", None, None
            else:
                return None
            await session.flush()
            return TranslationAnswerRecord.model_validate(row)

    async def set_progress_message(self, answer_id: int, message_id: int) -> None:
        async with session_scope(self._sessions) as session:
            (await session.get_one(TranslationAnswerRow, answer_id)).progress_message_id = message_id

    async def translation_for_grading(self, answer_id: int) -> GradingTask | None:
        """The answer, the day's sentences with their context, and the chat; None if nothing to grade."""
        async with session_scope(self._sessions) as session:
            found = (
                await session.execute(
                    select(TranslationAnswerRow, PracticeDeliveryRow, LessonRow, LearnerRow.telegram_chat_id)
                    .join(PracticeDeliveryRow, PracticeDeliveryRow.id == TranslationAnswerRow.delivery_id)
                    .join(LessonRow, LessonRow.id == PracticeDeliveryRow.lesson_id)
                    .join(LearnerRow, LearnerRow.id == TranslationAnswerRow.learner_id)
                    .where(TranslationAnswerRow.id == answer_id)
                )
            ).first()
            if found is None:
                return None
            answer, delivery, lesson, chat_id = found
            grading_input = _grading_input(lesson, delivery)
            if grading_input is None:
                return None
            return GradingTask(
                answer=TranslationAnswerRecord.model_validate(answer),
                input=grading_input,
                telegram_chat_id=chat_id,
            )

    async def begin_grading(self, answer_id: int, now: datetime) -> GradingTask | None:
        """Start one grading attempt of a pending answer (counted); None if it is not pending any more."""
        async with session_scope(self._sessions) as session:
            row = await session.get(TranslationAnswerRow, answer_id, with_for_update=True)
            if row is None or row.status != "pending":
                return None
            row.grading_attempts, row.grading_started_at = row.grading_attempts + 1, now
            await session.flush()
        return await self.translation_for_grading(answer_id)

    async def stale_gradings(self, started_before: datetime, *, limit: int = 200) -> list[tuple[int, int]]:
        """(answer id, attempts) of pending answers whose last grading attempt (or arrival) is older than that."""
        started = func.coalesce(TranslationAnswerRow.grading_started_at, TranslationAnswerRow.created_at)
        async with session_scope(self._sessions) as session:
            rows = await session.execute(
                select(TranslationAnswerRow.id, TranslationAnswerRow.grading_attempts)
                .where(TranslationAnswerRow.status == "pending", started < started_before)
                .order_by(TranslationAnswerRow.created_at)
                .limit(limit)
            )
            return [(answer_id, attempts) for answer_id, attempts in rows]

    async def delivered_kinds(self, lesson_ids: list[int]) -> dict[int, set[PracticeKind]]:
        """Which practice blocks each lesson has claimed already (sent or being sent)."""
        if not lesson_ids:
            return {}
        async with session_scope(self._sessions) as session:
            rows = await session.execute(
                select(PracticeDeliveryRow.lesson_id, PracticeDeliveryRow.kind).where(
                    PracticeDeliveryRow.lesson_id.in_(lesson_ids)
                )
            )
            kinds: dict[int, set[PracticeKind]] = {}
            for lesson_id, kind in rows:
                kinds.setdefault(lesson_id, set()).add(narrow(PracticeKind, kind))
            return kinds

    async def asked(self, learner_id: int, since: datetime) -> AskedHistory:
        """The questions and sentences the learner was sent since `since`, per item key (from block payloads)."""
        history = AskedHistory()
        async with session_scope(self._sessions) as session:
            payloads = await session.scalars(
                select(PracticeDeliveryRow.payload)
                .join(LessonRow, PracticeDeliveryRow.lesson_id == LessonRow.id)
                .where(
                    LessonRow.learner_id == learner_id,
                    PracticeDeliveryRow.claimed_at >= since,
                    PracticeDeliveryRow.payload.is_not(None),
                )
            )
            for payload in payloads:
                block = PracticeBlock.model_validate(payload)
                for question in block.questions:
                    history.questions.setdefault(question.item_key, set()).add(question.question.question)
                for sentence in block.sentences:
                    history.sentences.setdefault(sentence.item_key, set()).add(sentence.task.ru)
        return history

    async def silent_days(self, learner_id: int, before: date, *, limit: int) -> list[SilentDay]:
        """The run of calendar days right before `before` whose practice got no answer, newest first.

        The run ends at the first day that asked nothing (no lesson, a pause, an exam) or that the
        learner answered at all: one quiz vote or a translation, right or wrong. At most `limit` days.
        """
        asked = (
            select(PracticeDeliveryRow.id)
            .where(
                PracticeDeliveryRow.lesson_id == LessonRow.id,
                PracticeDeliveryRow.kind.in_(("quiz", "translation")),
                PracticeDeliveryRow.sent_at.is_not(None),
            )
            .exists()
        )
        voted = (
            select(QuizAnswerRow.id)
            .join(QuizPollRow, QuizPollRow.id == QuizAnswerRow.poll_id)
            .join(PracticeDeliveryRow, PracticeDeliveryRow.id == QuizPollRow.delivery_id)
            .where(PracticeDeliveryRow.lesson_id == LessonRow.id)
            .exists()
        )
        translated = (
            select(TranslationAnswerRow.id)
            .join(PracticeDeliveryRow, PracticeDeliveryRow.id == TranslationAnswerRow.delivery_id)
            .where(PracticeDeliveryRow.lesson_id == LessonRow.id)
            .exists()
        )
        async with session_scope(self._sessions) as session:
            rows = await session.execute(
                select(
                    LessonRow.lesson_date,
                    LessonRow.id,
                    LessonRow.topic_id,
                    LessonRow.status,
                    asked.label("asked"),
                    or_(voted, translated).label("answered"),
                ).where(
                    LessonRow.learner_id == learner_id,
                    LessonRow.lesson_date < before,
                    LessonRow.lesson_date >= before - timedelta(days=limit),
                )
            )
            days = {row.lesson_date: row for row in rows}
        silent: list[SilentDay] = []
        day = before - timedelta(days=1)
        while len(silent) < limit and day in days and days[day].asked and not days[day].answered:
            row = days[day]
            silent.append(SilentDay(lesson_id=row.id, day=day, topic_id=row.topic_id if row.status == "sent" else None))
            day -= timedelta(days=1)
        return silent

    async def wrong_quiz_items(self, lesson_id: int) -> set[int]:
        """The items the learner answered wrong in this lesson's quiz."""
        async with session_scope(self._sessions) as session:
            rows = await session.scalars(
                select(QuizPollRow.item_id)
                .join(PracticeDeliveryRow, QuizPollRow.delivery_id == PracticeDeliveryRow.id)
                .join(QuizAnswerRow, QuizAnswerRow.poll_id == QuizPollRow.id)
                .where(
                    PracticeDeliveryRow.lesson_id == lesson_id,
                    PracticeDeliveryRow.kind == "quiz",
                    QuizAnswerRow.is_correct.is_(False),
                    QuizPollRow.item_id.is_not(None),
                )
            )
            return {item_id for item_id in rows if item_id is not None}

    async def errors_for_items(self, learner_id: int, item_ids: list[int]) -> list[ErrorRecord]:
        """The learner's errors on these items, oldest first."""
        if not item_ids:
            return []
        async with session_scope(self._sessions) as session:
            rows = await session.scalars(
                select(ErrorRow)
                .where(
                    ErrorRow.learner_id == learner_id, ErrorRow.item_id.in_(item_ids), ErrorRow.cancelled_at.is_(None)
                )
                .order_by(ErrorRow.created_at)
            )
            return [ErrorRecord.model_validate(row) for row in rows]

    async def finish_translation_answer(self, answer_id: int, grade: TranslationGrade) -> TranslationAnswerRecord:
        """Save the grade, close the task, log every corrected sentence in `errors` and rate the lesson's item.

        Each sentence is one FSRS rating (correct -> good, fixed -> again, missing -> none).
        """
        now = datetime.now(UTC)
        async with session_scope(self._sessions) as session:
            row = await session.get_one(TranslationAnswerRow, answer_id)
            row.status, row.grade, row.error, row.graded_at = "graded", grade.model_dump(mode="json"), None, now
            delivery = await session.get_one(PracticeDeliveryRow, row.delivery_id)
            delivery.completed_at = now
            lesson_row = await session.get_one(LessonRow, delivery.lesson_id)
            block = PracticeBlock.model_validate(delivery.payload) if delivery.payload else None
            # Step days rate each sentence's own item; legacy days rate the topic's core item.
            core = None if block is not None else await _core_item(session, lesson_row.topic_id)

            def item_for(n: int) -> int | None:
                if block is not None:
                    return block.sentences[n - 1].item_id if 1 <= n <= len(block.sentences) else None
                return core.id if core is not None else None

            def task_text(n: int) -> str | None:
                """The sentence the learner translated (step days only: legacy blocks kept no tasks)."""
                if block is not None and 1 <= n <= len(block.sentences):
                    return block.sentences[n - 1].task.ru
                return None

            for sentence in grade.sentences:
                error = None
                if sentence.verdict == "fixed":
                    error = ErrorRow(
                        learner_id=row.learner_id,
                        item_id=item_for(sentence.n),
                        kind="text",
                        original=sentence.learner_text,
                        corrected=sentence.corrected,
                        error_type=sentence.error_type,
                        explanation_ru=sentence.explanation_ru,
                    )
                    session.add(error)
                    await session.flush()
                await _add_evidence(
                    session,
                    learner_id=row.learner_id,
                    kind="translation_sentence",
                    source_ref=f"translation_answer:{row.id}:{sentence.n}",
                    occurred_at=now,
                    lesson_topic_id=lesson_row.topic_id,
                    item_id=item_for(sentence.n),
                    error_id=error.id if error is not None else None,
                    payload={"verdict": sentence.verdict, "error_type": sentence.error_type},
                    question_text=task_text(sentence.n),
                    question_kind="translation",
                    correct=None if sentence.verdict == "missing" else sentence.verdict == "correct",
                )
            for sentence in grade.sentences:
                rating = translation_rating(sentence.verdict)
                item_id = item_for(sentence.n)
                if item_id is None or rating is None:
                    continue
                await _review_card(
                    session,
                    self._scheduler,
                    learner_id=row.learner_id,
                    item_id=item_id,
                    rating=rating,
                    at=now,
                    source="translation",
                    source_ref=f"translation_answer:{row.id}:{sentence.n}",
                    payload={"verdict": sentence.verdict},
                )
            await session.flush()
            return TranslationAnswerRecord.model_validate(row)

    async def fail_translation_answer(self, answer_id: int, reason: str) -> None:
        async with session_scope(self._sessions) as session:
            row = await session.get_one(TranslationAnswerRow, answer_id)
            row.status, row.error = "failed", reason

    async def dispute(self, answer_id: int) -> bool:
        """Flag a grade the learner disagrees with; False for an unknown or ungraded answer."""
        async with session_scope(self._sessions) as session:
            row = await session.get(TranslationAnswerRow, answer_id)
            if row is None or row.status != "graded":
                return False
            row.disputed = True
            await _add_evidence(
                session,
                learner_id=row.learner_id,
                kind="dispute",
                source_ref=f"dispute:translation_answer:{row.id}",
                occurred_at=datetime.now(UTC),
                lesson_topic_id=await _delivery_topic(session, row.delivery_id),
                payload={"translation_answer_id": row.id},
            )
            return True

    async def for_arbitration(self, answer_id: int) -> GradingTask | None:
        """The disputed answer's grading input, once: None if it is not disputed or the Arbiter has ruled."""
        async with session_scope(self._sessions) as session:
            row = await session.get(TranslationAnswerRow, answer_id)
            if row is None or row.status != "graded" or not row.disputed or row.arbiter is not None:
                return None
        return await self.translation_for_grading(answer_id)

    async def overturn(
        self, answer_id: int, arbiter: TranslationGrade, sentences: list[int], now: datetime
    ) -> list[int]:
        """Record the Arbiter's grade and undo the overturned sentences; returns the ones undone.

        In one transaction, per sentence: the error and the evidence are cancelled, the ability and the
        question's difficulty lose that answer's Elo move, and the card is rebuilt from its state before
        the rating with every later rating applied again. A card rated before the pre-rating state was
        logged is left as it is (logged).
        """
        undone: list[int] = []
        async with session_scope(self._sessions) as session:
            row = await session.get_one(TranslationAnswerRow, answer_id, with_for_update=True)
            if row.arbiter is not None:
                return []  # one dispute per answer
            row.arbiter = arbiter.model_dump(mode="json")
            for n in sentences:
                ref = f"translation_answer:{answer_id}:{n}"
                evidence = await session.scalar(select(EvidenceRow).where(EvidenceRow.source_ref == ref))
                if evidence is not None and evidence.cancelled_at is None:
                    evidence.cancelled_at = now
                    if evidence.error_id is not None:
                        error = await session.get(ErrorRow, evidence.error_id)
                        if error is not None:
                            error.cancelled_at = now
                    if "elo" in evidence.payload:
                        await _revert_elo(session, evidence.learner_id, evidence.payload)
                await _rebuild_card(session, self._scheduler, ref, now)
                undone.append(n)
        return undone
