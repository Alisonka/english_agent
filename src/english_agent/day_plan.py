"""The deterministic day plan: the course logic from before the Mentor, now its fallback.

Next topic from the frontier, a re-teach when a step's accuracy is below the threshold, the topic
in progress otherwise. A learner placed at a level knows the levels below it, and a topic whose
steps were all sent counts as known, so the frontier never holds back a learner the old order
would have moved on.

Three kinds of day take counting, not judgement, so the rules plan them too (`rule_day`): a light
day for a learner back from a pause, a day of reviews when they have piled up, and a checkpoint
exam on finished topics before a new one starts. The days that need a reason why (a remedial, a
contrast) stay the Mentor's.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from english_agent.models.cefr import CEFR_LEVELS, Cefr
from english_agent.models.curriculum import Curriculum
from english_agent.models.plan import DayPlan, DayType, FallbackBranch, PracticeDirective, StepChoice
from english_agent.models.storage import ItemAccuracy
from english_agent.policies import MAX_EXPLANATION, PAUSE_GAP
from english_agent.progression import NextStep, TopicProgress, is_done, next_step
from english_agent.topic_graph import TopicGraph
from english_agent.versions import SCHEMA_VERSIONS, build_provenance

EXPLANATIONS: dict[DayType, str] = {
    "new_topic": "Сегодня новая тема: {title}.",
    "continue_topic": "Продолжаем тему «{title}».",
    "reteach": "Ещё раз про «{title}», другими словами и на других примерах.",
    "light_day": "С возвращением! Сегодня только короткое повторение, чтобы всё вспомнить. Новый материал — завтра.",
    "review_day": "Накопилось много повторений, поэтому сегодня без нового материала: закрепляем пройденное.",
    "exam": "Перед новой темой проверяем, что закрепилось из пройденного: {title}.",
}

# The daily quiz reviews at most three older items, so this many due is more than three days of them.
REVIEW_DAY_DUE = 10
REVIEW_DAY_QUIZ = 8  # questions of a day that is reviews alone
EXAM_BLOCK = 2  # topics per checkpoint exam: what the day's load allows (`policies.MAX_DAY_MESSAGES`)
# A topic is examined once its last step is this old: the exam asks what stayed, not what was read yesterday.
EXAM_MIN_AGE = timedelta(days=3)


@dataclass(frozen=True)
class DaySignals:
    """What the rule days are decided on besides the course position; gathered by code."""

    last_day: date | None = None  # the latest earlier day something went out (a step, reviews, an exam)
    last_day_type: str | None = None  # "step", or that day's type
    due_reviews: int = 0  # the learner's cards due now (counting may stop at REVIEW_DAY_DUE)
    exam_topic_ids: tuple[str, ...] = ()  # the block a checkpoint exam may cover today; empty: no exam


def frontier_known(graph: TopicGraph, cefr: Cefr, progress: dict[str, TopicProgress], known: Iterable[str]) -> set[str]:
    """What counts as known for the frontier: statuses, finished topics, and every lower level."""
    below = set(CEFR_LEVELS[: CEFR_LEVELS.index(cefr)])
    lower = {node.id for node in graph.nodes.values() if node.cefr in below}
    done = {topic for topic, here in progress.items() if is_done(here)}
    return set(known) | done | lower


def plan_from_step(learner_id: int, day: date, nxt: NextStep, now: datetime) -> DayPlan:
    day_type: DayType = "reteach" if nxt.variant == "alt" else "continue_topic" if nxt.content_id else "new_topic"
    return DayPlan(
        learner_id=learner_id,
        plan_date=day,
        day_type=day_type,
        step=StepChoice(
            topic_id=nxt.topic.id,
            step_index=nxt.index,
            variant=nxt.variant,
            content_id=nxt.content_id,
            leaving_topic_id=nxt.leaving,
        ),
        explanation_ru=EXPLANATIONS[day_type].format(title=nxt.topic.title_ru),
        # A new topic may not be written by the morning: then the day is reviews only.
        fallback=FallbackBranch(day_type="review_day") if day_type == "new_topic" else None,
        source="fallback",
        created_at=now,
        provenance=build_provenance(component="fallback_policy", schema_version=SCHEMA_VERSIONS["day_plan"]),
    )


def fallback_plan(
    *,
    learner_id: int,
    day: date,
    cefr: Cefr,
    curriculum: Curriculum,
    graph: TopicGraph,
    progress: dict[str, TopicProgress],
    skipped: set[str],
    accuracy: dict[str, ItemAccuracy],
    known: Iterable[str],
    now: datetime,
    signals: DaySignals | None = None,
    unclear: Collection[str] = (),
) -> DayPlan | None:
    """The deterministic plan for `day`, or None once the level's course is finished.

    Without `signals` it is the course's next step alone (what content to write ahead, what a
    re-teach owes); with them a rule day may come first. `unclear`: the item keys of steps the
    learner said were not clear, each owed a re-teach.
    """
    frontier = set(graph.frontier(frontier_known(graph, cefr, progress, known), cefr=cefr))
    nxt = next_step(curriculum, progress, skipped, accuracy, frontier=frontier, unclear=unclear)
    if nxt is None:
        return None
    course = plan_from_step(learner_id, day, nxt, now)
    return course if signals is None else rule_day(course, signals, curriculum) or course


def rule_day(course: DayPlan, signals: DaySignals, curriculum: Curriculum) -> DayPlan | None:
    """The day the rules put before the course's next step (`course`); None when the step goes out.

    - Back after a pause (`PAUSE_GAP` with nothing sent) with reviews due: a light day, a short
      quiz that brings the material back before anything new is added to it.
    - `REVIEW_DAY_DUE` reviews due: a day of reviews alone. Never two in a row, so the course
      still moves, at half speed, while the debt is paid.
    - A new topic about to start and a block to examine: the checkpoint exam comes first.
    """
    returning = signals.last_day is not None and course.plan_date - signals.last_day >= PAUSE_GAP
    if returning and signals.due_reviews > 0:
        return _practice_plan(course, "light_day")
    if signals.due_reviews >= REVIEW_DAY_DUE and signals.last_day_type != "review_day":
        return _practice_plan(course, "review_day", quiz_size=REVIEW_DAY_QUIZ)
    if course.day_type == "new_topic" and signals.exam_topic_ids:
        titles = {topic.id: topic.title_ru for topic in curriculum.topics}
        names = ", ".join(f"«{titles.get(topic, topic)}»" for topic in signals.exam_topic_ids)
        return _practice_plan(course, "exam", title=names, exam_topic_ids=signals.exam_topic_ids)
    return None


def _practice_plan(
    course: DayPlan,
    day_type: DayType,
    *,
    title: str = "",
    quiz_size: int | None = None,
    exam_topic_ids: tuple[str, ...] = (),
) -> DayPlan:
    return DayPlan(
        learner_id=course.learner_id,
        plan_date=course.plan_date,
        day_type=day_type,
        exam_topic_ids=list(exam_topic_ids),
        practice=PracticeDirective(quiz_size=quiz_size),
        explanation_ru=EXPLANATIONS[day_type].format(title=title)[:MAX_EXPLANATION],
        source="fallback",
        created_at=course.created_at,
        provenance=course.provenance,
    )


def exam_candidates(
    curriculum: Curriculum, progress: dict[str, TopicProgress], *, examined: Collection[str], day: date
) -> list[str]:
    """The finished topics of the course a checkpoint exam could cover on `day`, the longest finished first.

    The rules examine a topic once, whatever the verdict: a second look at it is a judgement, and
    the Mentor's to make.
    """
    order = {topic.id: topic.order for topic in curriculum.topics}
    finished = [
        (max(row.lesson_date for row in here.sent), order[topic_id], topic_id)
        for topic_id, here in progress.items()
        if topic_id in order and topic_id not in examined and is_done(here)
    ]
    return [topic_id for last_step, _, topic_id in sorted(finished) if day - last_step >= EXAM_MIN_AGE]
