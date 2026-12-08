"""Practice after the daily lesson: the quiz an hour later, the translation task in the evening.

The `deliver_practice` job sends one learner the block that is due, on the learner's own
schedule. All state lives in `practice_deliveries`: a block is claimed in the database before it
is sent, so a restart or a job run twice never sends it twice. A block that failed half-way stays
claimed and is not retried (a duplicate quiz is worse than a missing one).

What a block asks besides today's step is the Planner's choice (`planner.py`) from the learner's
own cards: due reviews, weak items, what went wrong in the morning's quiz; questions asked in the
last `ASKED_WINDOW` are avoided while a bank has others, and among the rest a quiz takes the ones
whose difficulty suits this learner's ability (`_chances`) and what they said about their last quiz.
"""

from __future__ import annotations

import html
import logging
import random
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from aiogram.types import ForceReply
from sqlalchemy.exc import SQLAlchemyError

from english_agent.config import Settings
from english_agent.feedback import FRESH, quiz_aim
from english_agent.items import core_item_from_lesson, step_item_from
from english_agent.knowledge import probability, question_key, start_ability, start_difficulty, topic_meta
from english_agent.logs import bind
from english_agent.models.plan import PracticeDirective
from english_agent.models.practice import QuizQuestion
from english_agent.models.schedule import local_now
from english_agent.models.storage import (
    AssembledQuestion,
    LearnerRecord,
    LessonRecord,
    PracticeBlock,
    PracticeDeliveryRecord,
    PracticeKind,
)
from english_agent.planner import Candidate, Pick, plan_quiz, plan_translation
from english_agent.practice_select import (
    TODAY_QUESTIONS,
    Chance,
    StepBank,
    TaggedQuestion,
    assemble_quiz,
    assemble_review_quiz,
    assemble_translation,
    bank_from_lesson,
    bank_from_record,
    bank_from_step,
)
from english_agent.profile import current_reflection
from english_agent.storage.repositories import PracticeStore, Stores
from english_agent.telegram.render import render_quiz_intro, render_translation_task
from english_agent.telegram.sender import Sender, TelegramError, TelegramForbiddenError
from english_agent.tracing import get_tracer
from english_agent.versions import SCHEMA_VERSIONS, build_provenance

TRANSLATION_PLACEHOLDER = "1. … 2. … 3. …"
REVIEW_TITLE = "Повторение"  # the quiz of a day without a step has no step title to carry
ASKED_WINDOW = timedelta(days=60)  # questions asked within this long are kept for later days
_EXTRA_LOOKUPS = 5  # past its slots, how many more planned items to try when one has no bank

log = logging.getLogger(__name__)


def due_practice(
    learner: LearnerRecord,
    settings: Settings,
    record: LessonRecord,
    quiz: PracticeDeliveryRecord | None,
    translation: PracticeDeliveryRecord | None,
    now: datetime,
) -> PracticeKind | None:
    """Which block of today's lesson should be sent at `now`, if any.

    The learner's own time zone, quiz delay and translation time; the cutoff and the gap
    between the quiz and the translation task are the same for everyone.
    """
    if record.status != "sent" or record.sent_at is None or not _has_practice(record):
        return None  # a failed day, or a lesson stored before practice existed
    local_time = local_now(learner.timezone, now).time()
    if local_time >= settings.practice_cutoff_time:
        return None
    if quiz is None:
        return "quiz" if now >= record.sent_at + timedelta(minutes=learner.quiz_delay_minutes) else None
    if translation is None and local_time >= learner.translation_send_time:
        quiz_at = quiz.sent_at or quiz.claimed_at
        if now >= quiz_at + timedelta(minutes=settings.practice_gap_minutes):
            return "translation"
    return None


def _has_practice(record: LessonRecord) -> bool:
    """A step day always has practice (from its bank); a legacy day needs a stored quiz."""
    if record.payload_kind == "step":
        return True
    lesson = record.lesson
    return lesson is not None and bool(lesson.quiz)


def shuffle_options(question: QuizQuestion, rng: random.Random) -> QuizQuestion:
    """The question with its options in random order (the writer tends to put the answer in one place)."""
    order = list(range(len(question.options)))
    rng.shuffle(order)
    return question.model_copy(
        update={
            "options": [question.options[index] for index in order],
            "correct_option": order.index(question.correct_option),
        }
    )


async def _send_quiz(
    sender: Sender,
    practice: PracticeStore,
    delivery_id: int,
    chat_id: str,
    title: str,
    block: PracticeBlock,
    rng: random.Random,
) -> list[int]:
    message_ids = [await sender.send_text(chat_id, render_quiz_intro(title, len(block.questions)))]
    for position, chosen in enumerate(block.questions):
        question = shuffle_options(chosen.question, rng)
        message_id, poll_id = await sender.send_poll(
            chat_id,
            question.question,
            question.options,
            correct_option=question.correct_option,
            explanation=question.explanation_ru,
        )
        # Recorded right away: the learner may answer before the next poll is sent.
        await practice.add_poll(
            delivery_id,
            position=position,
            telegram_poll_id=poll_id,
            telegram_message_id=message_id,
            item_id=chosen.item_id,
            question=question,
        )
        message_ids.append(message_id)
    return message_ids


MAX_PROBES = 2


async def _directive(stores: Stores, learner_id: int, day: date) -> PracticeDirective:
    """What the day's committed plan asks of its practice; the defaults when it has no plan."""
    day_plan = await stores.plans.get(learner_id, day)
    return day_plan.plan.practice if day_plan is not None and day_plan.plan is not None else PracticeDirective()


async def _with_probes(
    stores: Stores, learner: LearnerRecord, directive: PracticeDirective, block: PracticeBlock
) -> PracticeBlock:
    """The day plan's probe questions take the last review slots (today's questions stay).

    With no review slot left they join the quiz, unless that would pass the plan's `quiz_size`.
    """
    keys = directive.probe_question_keys
    found = [e for e in await stores.exercises.get(keys[:MAX_PROBES]) if e.learner_id in (None, learner.id)]
    if not found:
        return block
    probes = [
        AssembledQuestion(question=e.question, item_id=e.item_id, item_key=e.item_key, source="review", reason="probe")
        for e in found
    ]
    questions = list(block.questions)
    for probe in probes:
        replaceable = [n for n, q in enumerate(questions) if q.source != "today" and q.reason != "probe"]
        if replaceable:
            questions[replaceable[-1]] = probe
        elif directive.quiz_size is None or len(questions) < directive.quiz_size:
            questions.append(probe)
    return block.model_copy(update={"questions": questions})


@dataclass(frozen=True)
class _Day:
    """What the Planner works from for one sent day: today's bank and every item it could review."""

    today: StepBank
    earlier: dict[int, StepBank]  # the topic's earlier main steps, by item id
    candidates: list[Candidate]
    focus: frozenset[str]  # item keys of the Reflector's current focus points
    profile_version: int | None  # the profile version the focus comes from


async def _day(stores: Stores, learner: LearnerRecord, record: LessonRecord, now: datetime) -> _Day | None:
    if record.payload_kind == "step":
        content = await stores.contents.get(record.content_id) if record.content_id is not None else None
        topic_content = content.topic if content is not None else None
        if topic_content is None:
            return None
        index = record.step_index
        main = topic_content.step(index, "main")
        today_item, _ = await stores.items.get_or_create(
            step_item_from(main, topic_content.form_for(index)), source_lesson_id=record.id
        )
        ids = await stores.items.ids_for_keys(topic_content.item_keys())
        ids[main.item_key] = today_item.id
        today = bank_from_step(main, ids)
        earlier = {
            ids[step.item_key]: bank_from_step(step, ids)
            for step in (topic_content.step(i, "main") for i in range(1, index))
            if step.item_key in ids
        }
    else:
        lesson = record.lesson
        if lesson is None:
            return None
        today_item, _ = await stores.items.get_or_create(core_item_from_lesson(lesson), source_lesson_id=record.id)
        today, earlier = bank_from_lesson(lesson, record.item_key, today_item.id), {}

    memory = {card.item_id: card for card in await stores.cards.memory(learner.id, now)}
    older = [card for card in memory.values() if card.topic_id != record.topic_id]
    accuracy = await stores.cards.item_accuracy(learner.id, [*earlier, *(card.item_id for card in older)])
    candidates = [
        Candidate(
            item_id=item_id,
            item_key=bank.item_key,
            same_topic=True,
            due_at=memory[item_id].due_at if item_id in memory else None,
            retrievability=memory[item_id].retrievability if item_id in memory else 0.0,
            accuracy=accuracy.get(item_id),
        )
        for item_id, bank in earlier.items()
    ]
    candidates += [
        Candidate(
            item_id=card.item_id,
            item_key=card.item_key,
            same_topic=False,
            due_at=card.due_at,
            retrievability=card.retrievability,
            accuracy=accuracy.get(card.item_id),
        )
        for card in older
    ]
    latest = await stores.profiles.latest(learner.id)
    reflection = current_reflection(latest.profile if latest is not None else None, now)
    return _Day(
        today=today,
        earlier=earlier,
        candidates=candidates,
        focus=reflection.focus_keys if reflection is not None else frozenset(),
        profile_version=latest.version if latest is not None else None,
    )


async def _chances(stores: Stores, learner: LearnerRecord, banks: list[StepBank]) -> Chance:
    """How likely this learner is to answer each question of `banks` right.

    P = logistic(ability + the topic's tag offsets - the question's difficulty): the ability every
    graded answer moves, and the difficulty calibrated on every learner who met the question (the
    Critic's estimate or the topic's level until then). Selection aims it at `TARGET_SUCCESS`.
    """
    ability = await stores.knowledge.ability(learner.id)
    overall = ability.overall if ability is not None else start_ability(learner.cefr)
    offsets = ability.tags if ability is not None else {}
    keys = {question_key(q.item_key, q.question.question) for bank in banks for q in bank.questions}
    stats = await stores.knowledge.questions(sorted(keys))

    def chance(tagged: TaggedQuestion) -> float:
        meta = topic_meta(tagged.item_key.partition(":")[0])
        stat = stats.get(question_key(tagged.item_key, tagged.question.question))
        difficulty = stat.difficulty if stat is not None else start_difficulty(meta, "quiz")
        tags = [offsets[tag] for tag in (meta.tags if meta is not None else ()) if tag in offsets]
        return probability(overall, tags, difficulty)

    return chance


async def _banks_for(
    stores: Stores,
    learner: LearnerRecord,
    day: _Day,
    picks: list[Pick],
    slots: int,
    usable: Callable[[StepBank], bool],
) -> list[tuple[Pick, StepBank]]:
    """The first `slots` picks that have a usable bank (an item taught long ago may have none)."""
    chosen: list[tuple[Pick, StepBank]] = []
    for pick in picks[: slots + _EXTRA_LOOKUPS]:
        if len(chosen) >= slots:
            break
        item_id = pick.candidate.item_id
        if pick.candidate.same_topic:
            bank = day.earlier.get(item_id)
        else:
            taught = await stores.lessons.taught_step(learner.id, pick.candidate.item_key)
            bank = bank_from_record(taught, item_id) if taught is not None else None
        if bank is not None and usable(bank):
            chosen.append((pick, bank))
    return chosen


async def deliver_practice_for(
    sender: Sender,
    settings: Settings,
    stores: Stores,
    learner: LearnerRecord,
    record: LessonRecord,
    now: datetime,
    *,
    rng: random.Random | None = None,
) -> PracticeKind | None:
    """Send the block of the learner's lesson `record` that is due at `now`; its kind, or None."""
    if not _has_practice(record):
        return None
    quiz = await stores.practice.delivery(record.id, "quiz")
    translation = await stores.practice.delivery(record.id, "translation")
    kind = due_practice(learner, settings, record, quiz, translation, now)
    if kind is None:
        return None
    day = await _day(stores, learner, record, now)
    if day is None:
        return None
    today_bank = day.today
    rng = rng or random.Random()
    asked = await stores.practice.asked(learner.id, now - ASKED_WINDOW)
    directive = await _directive(stores, learner.id, record.lesson_date)
    focus = day.focus | frozenset(directive.focus_item_keys)
    if kind == "quiz":
        plan = plan_quiz(day.candidates, now, focus=focus)
        picks = [plan.previous] if plan.previous is not None else []
        slots = plan.review_slots
        if directive.quiz_size is not None:  # the plan's size decides how many reviews fit beside today's
            room = max(0, directive.quiz_size - TODAY_QUESTIONS)
            picks = picks[:room]
            slots = min(len(plan.reviews), room - len(picks))
        chosen = await _banks_for(stores, learner, day, picks, len(picks), lambda bank: bool(bank.own_questions))
        chosen += await _banks_for(stores, learner, day, plan.reviews, slots, lambda bank: bool(bank.own_questions))
        chance = await _chances(stores, learner, [today_bank, *(bank for _, bank in chosen)])
        aim = quiz_aim(await stores.evidence.of_kind(learner.id, "feedback", now - FRESH))
        assembled = assemble_quiz(
            today_bank, chosen, asked=asked, rng=rng, size=directive.quiz_size, chance=chance, aim=aim
        )
        block = await _with_probes(stores, learner, directive, assembled)
        item_count = len(block.questions)
    else:
        wrong = await stores.practice.wrong_quiz_items(record.id)
        ranked = plan_translation(day.candidates, now, wrong_today=wrong, focus=focus)
        other = await _banks_for(stores, learner, day, ranked, 1, lambda bank: bool(bank.sentences))
        block = assemble_translation(today_bank, other[0] if other else None, asked=asked, rng=rng)
        item_count = len(block.sentences)
    provenance = build_provenance(component="planner", schema_version=SCHEMA_VERSIONS["practice_block"])
    block = block.model_copy(update={"provenance": provenance, "profile_version": day.profile_version})
    delivery = await stores.practice.claim_delivery(record.id, kind, item_count, payload=block.model_dump(mode="json"))
    if delivery is None:
        return None
    chat_id = learner.telegram_chat_id
    with get_tracer().start_as_current_span("practice.deliver") as span:
        span.set_attribute("practice.kind", kind)
        span.set_attribute("topic.id", record.topic_id)
        span.set_attribute("item.key", today_bank.item_key)
        span.set_attribute("plan.size", item_count)
        span.set_attribute("plan.due_cards", sum(1 for candidate in day.candidates if candidate.is_due(now)))
        if kind == "quiz":
            message_ids = await _send_quiz(
                sender, stores.practice, delivery.id, chat_id, today_bank.title_en, block, rng
            )
        else:
            reply_markup = ForceReply(force_reply=True, input_field_placeholder=TRANSLATION_PLACEHOLDER)
            text = render_translation_task(today_bank.title_en, [sentence.task for sentence in block.sentences])
            message_ids = [await sender.send_text(chat_id, text, reply_markup=reply_markup)]
    await stores.practice.mark_sent(delivery.id, message_ids)
    return kind


async def deliver_review_day(
    sender: Sender,
    stores: Stores,
    learner: LearnerRecord,
    record: LessonRecord,
    now: datetime,
    *,
    size: int,
    intro: str = "",
    explain_empty: bool = True,
    rng: random.Random | None = None,
) -> int:
    """The quiz of a day without a step, from the learner's own cards; how many questions went out.

    `record` is the day's row (`LessonStore.record_practice_day`, or a step day closed without its
    step): the block is claimed on it, once. `intro` opens the quiz; with nothing to ask it is
    sent alone unless `explain_empty` is off.
    """
    rng = rng or random.Random()
    cards = await stores.cards.memory(learner.id, now)
    accuracy = await stores.cards.item_accuracy(learner.id, [card.item_id for card in cards])
    candidates = [
        Candidate(
            item_id=card.item_id,
            item_key=card.item_key,
            same_topic=False,
            due_at=card.due_at,
            retrievability=card.retrievability,
            accuracy=accuracy.get(card.item_id),
        )
        for card in cards
    ]
    latest = await stores.profiles.latest(learner.id)
    reflection = current_reflection(latest.profile if latest is not None else None, now)
    directive = await _directive(stores, learner.id, record.lesson_date)
    focus = (reflection.focus_keys if reflection is not None else frozenset()) | frozenset(directive.focus_item_keys)
    picks: list[tuple[Pick, StepBank]] = []
    for pick in plan_quiz(candidates, now, focus=focus).reviews[: size + _EXTRA_LOOKUPS]:
        if len(picks) >= size:
            break
        taught = await stores.lessons.taught_step(learner.id, pick.candidate.item_key)
        bank = bank_from_record(taught, pick.candidate.item_id) if taught is not None else None
        if bank is not None and bank.own_questions:
            picks.append((pick, bank))
    asked = await stores.practice.asked(learner.id, now - ASKED_WINDOW)
    chance = await _chances(stores, learner, [bank for _, bank in picks])
    aim = quiz_aim(await stores.evidence.of_kind(learner.id, "feedback", now - FRESH))
    quiz = assemble_review_quiz(picks, size, asked=asked, rng=rng, chance=chance, aim=aim)
    block = await _with_probes(stores, learner, directive, quiz)
    chat_id = learner.telegram_chat_id
    if not block.questions:
        if intro and explain_empty:
            await sender.send_text(chat_id, html.escape(intro, quote=False))
        return 0
    provenance = build_provenance(component="planner", schema_version=SCHEMA_VERSIONS["practice_block"])
    block = block.model_copy(
        update={"provenance": provenance, "profile_version": latest.version if latest is not None else None}
    )
    delivery = await stores.practice.claim_delivery(
        record.id, "quiz", len(block.questions), payload=block.model_dump(mode="json")
    )
    if delivery is None:
        return 0
    message_ids: list[int] = []
    if intro:
        message_ids.append(await sender.send_text(chat_id, html.escape(intro, quote=False)))
    message_ids += await _send_quiz(sender, stores.practice, delivery.id, chat_id, REVIEW_TITLE, block, rng)
    await stores.practice.mark_sent(delivery.id, message_ids)
    return len(block.questions)


async def deliver_practice_to(
    sender: Sender,
    settings: Settings,
    stores: Stores,
    learner: LearnerRecord,
    day: date,
    now: datetime,
    rng: random.Random | None = None,
) -> PracticeKind | None:
    """One learner's due practice block of `day`, every failure handled: a job's whole body."""
    with bind(chat_id=learner.telegram_chat_id):
        try:
            record = await stores.lessons.get(learner.id, day)
            if record is None:
                return None
            kind = await deliver_practice_for(sender, settings, stores, learner, record, now, rng=rng)
        except TelegramForbiddenError as error:
            log.info("chat blocked the bot, deactivating: %s", error)
            await stores.learners.deactivate(learner.telegram_chat_id, "blocked")
            return None
        except (TelegramError, SQLAlchemyError) as error:
            log.warning("practice failed: %s", error)
            return None
        if kind is not None:
            log.info("practice sent: %s", kind)
        return kind
