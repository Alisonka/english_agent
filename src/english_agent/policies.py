"""The policy layer: rules every day plan must pass before it is committed, and the plan dry-run.

A violation is not a crash: it goes back to the Mentor as a tool result naming the rule and what is
wrong, so it can fix the plan and commit again. The fallback policy's plans pass every rule by
construction (tested). The dry-run shows a draft's consequences before it is committed: how many
questions, and the day's load in minutes and messages.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, timedelta
from itertools import pairwise

from english_agent.models.plan import STEP_DAYS, DayPlan, StepChoice
from english_agent.topic_graph import TopicGraph

DEFAULT_QUIZ_SIZE = 5
LIGHT_DAY_QUIZ = 3
MIN_QUIZ_WITH_DUE = 3  # due reviews may not be cut below this many questions
MAX_DAY_MINUTES = 25
MAX_DAY_MESSAGES = 10  # a full day: 5 polls, the summary, the step, a cheat sheet, the translation task
EXAM_GAP = timedelta(days=7)
EXAM_AFTER_RETURN = timedelta(days=3)
PAUSE_GAP = timedelta(days=3)  # this long between two lessons counts as a pause
MAX_EXPLANATION = 300
# Load model for the dry-run: minutes per part of the day.
STEP_MINUTES = 5.0
QUESTION_MINUTES = 0.5
TRANSLATION_MINUTES = 6.0
EXAM_QUESTION_MINUTES = 1.0


@dataclass(frozen=True)
class Violation:
    rule: str
    message: str

    def as_tool_result(self) -> dict[str, str]:
        return {"rule": self.rule, "problem": self.message}


@dataclass(frozen=True)
class TaughtTopic:
    """What the learner was sent of a topic: its step count and the main steps already taught."""

    step_count: int
    main_steps: frozenset[int]


def return_day(lesson_dates: Iterable[date]) -> date | None:
    """The day of the latest lesson that came after a pause; None when there was no pause."""
    gaps = list(pairwise(sorted(set(lesson_dates))))
    return next((later for earlier, later in reversed(gaps) if later - earlier >= PAUSE_GAP), None)


@dataclass(frozen=True)
class PolicyContext:
    """What the rules need to know about the learner and the content, gathered by code."""

    today: date
    graph: TopicGraph
    known_topics: frozenset[str]
    studied_topics: frozenset[str]  # topics with at least one sent step
    due_reviews: int
    ready_topics: frozenset[str]  # topics whose content is written and checked
    invalid_evidence: tuple[int, ...] = ()  # cited ids that do not back a decision (from EvidenceRepo)
    last_exam_on: date | None = None
    returned_on: date | None = None  # the day the learner came back from a pause of 3+ days
    taught: Mapping[str, TaughtTopic] = field(default_factory=dict)  # topics in the learner's history


def check_plan(plan: DayPlan, context: PolicyContext) -> list[Violation]:
    """Every rule the plan breaks; empty when it may be committed."""
    found: list[Violation] = []
    step = plan.step

    if plan.day_type == "new_topic" and step is not None:
        missing = [p for p in context.graph.prerequisites(step.topic_id) if p not in context.known_topics]
        if missing:
            found.append(
                Violation(
                    "prerequisites",
                    f"topic {step.topic_id} requires {', '.join(missing)}, not known yet; "
                    "plan a remedial on it or choose a frontier topic",
                )
            )
    revisits = plan.day_type in ("reteach", "continue_topic")  # remedial and contrast topics are ordered ones
    if revisits and step is not None and step.topic_id not in context.studied_topics:
        found.append(Violation("not_studied", f"{plan.day_type} needs a topic already studied; {step.topic_id} is not"))

    if step is not None:
        found += _step_violations(plan.day_type, step, context)
    if plan.fallback is not None and plan.fallback.step is not None:
        found += _step_violations(plan.fallback.day_type, plan.fallback.step, context)

    quiz_size = plan.practice.quiz_size or DEFAULT_QUIZ_SIZE
    if context.due_reviews > 0 and quiz_size < min(MIN_QUIZ_WITH_DUE, context.due_reviews):
        found.append(
            Violation(
                "reviews_cut", f"{context.due_reviews} reviews are due: the quiz needs at least {MIN_QUIZ_WITH_DUE}"
            )
        )
    run = dry_run(plan, context)
    if run.minutes > MAX_DAY_MINUTES:
        found.append(Violation("load", f"the day takes about {run.minutes:.0f} min, more than {MAX_DAY_MINUTES}"))
    if run.messages > MAX_DAY_MESSAGES:
        found.append(Violation("load", f"the day sends {run.messages} messages, more than {MAX_DAY_MESSAGES}"))

    if plan.day_type == "exam":
        found += exam_date_violations(context.today, context.last_exam_on, context.returned_on)
        unstudied = [topic for topic in plan.exam_topic_ids if topic not in context.studied_topics]
        if unstudied:
            found.append(
                Violation("exam_topics", f"an exam only covers studied topics; not studied: {', '.join(unstudied)}")
            )

    if plan.source == "agent":
        if not plan.evidence_ids:
            found.append(Violation("evidence", "a decision must cite the evidence it is based on"))
        elif context.invalid_evidence:
            ids = ", ".join(str(i) for i in context.invalid_evidence)
            found.append(Violation("evidence", f"cited evidence does not exist or is not this learner's: {ids}"))
        if not plan.explanation_ru.strip():
            found.append(Violation("explanation", "say in one or two sentences what today is and why"))

    needs_content = step is not None and step.content_id is None and step.topic_id not in context.ready_topics
    if step is not None and plan.day_type in STEP_DAYS and needs_content and plan.fallback is None:
        found.append(
            Violation(
                "fallback",
                f"the content of {step.topic_id} is not ready: add a fallback branch that needs no new content",
            )
        )
    branch = plan.fallback.step if plan.fallback is not None else None
    if branch is not None and branch.content_id is None and branch.topic_id not in context.ready_topics:
        found.append(Violation("fallback", "the fallback branch itself needs content that is not ready"))
    if len(plan.explanation_ru) > MAX_EXPLANATION:
        found.append(Violation("explanation", f"the explanation is longer than {MAX_EXPLANATION} characters"))
    return found


def exam_date_violations(today: date, last_exam_on: date | None, returned_on: date | None) -> list[Violation]:
    """Why `today` is no day for an exam: one a week at most, none right after a pause."""
    found: list[Violation] = []
    if last_exam_on is not None and today - last_exam_on < EXAM_GAP:
        found.append(Violation("exam_gap", f"the last exam was on {last_exam_on}; one a week at most"))
    if returned_on is not None and today - returned_on < EXAM_AFTER_RETURN:
        found.append(Violation("exam_after_pause", "no exam in the first days after coming back from a pause"))
    return found


def _step_violations(day_type: str, step: StepChoice, context: PolicyContext) -> list[Violation]:
    """Whether the step exists for this learner and fits the day type."""
    here = context.taught.get(step.topic_id)
    if day_type == "new_topic":
        if step.step_index != 1:
            return [Violation("step", f"a new topic starts at step 1, not {step.step_index}")]
        if here is not None:
            return [Violation("step", f"{step.topic_id} is already started: plan continue_topic")]
        return []
    if here is None or day_type not in ("continue_topic", "reteach"):
        return []
    if step.step_index > here.step_count:
        return [Violation("step", f"{step.topic_id} has {here.step_count} steps, not {step.step_index}")]
    if day_type == "continue_topic" and step.step_index in here.main_steps:
        return [Violation("step", f"step {step.step_index} of {step.topic_id} was already sent")]
    if day_type == "reteach" and step.step_index not in here.main_steps:
        return [Violation("step", f"step {step.step_index} of {step.topic_id} was not taught yet")]
    return []


@dataclass(frozen=True)
class DryRun:
    questions: int
    minutes: float
    messages: int

    def as_tool_result(self, violations: list[Violation]) -> dict[str, object]:
        return {
            "questions": self.questions,
            "minutes": round(self.minutes, 1),
            "messages": self.messages,
            "violations": [violation.as_tool_result() for violation in violations],
        }


def quiz_size_for(asked: int | None, *, light: bool) -> int:
    """How many questions a day's quiz has: the plan's size or the default, capped on a light day."""
    size = asked or DEFAULT_QUIZ_SIZE
    return min(size, LIGHT_DAY_QUIZ) if light else size


def dry_run(plan: DayPlan, context: PolicyContext) -> DryRun:
    """What the draft would make of the day: questions, predicted success, load."""
    if plan.day_type == "exam":
        questions = 4 * len(plan.exam_topic_ids)
        return DryRun(questions, questions * EXAM_QUESTION_MINUTES, questions + 1)
    questions = quiz_size_for(plan.practice.quiz_size, light=plan.day_type == "light_day")
    minutes = questions * QUESTION_MINUTES
    messages = questions + 1  # the quiz polls and the summary
    if plan.step is not None:
        minutes += STEP_MINUTES
        messages += 1 + (1 if plan.step.leaving_topic_id else 0)
    if plan.step is not None:  # the translation task belongs to a day with a step
        minutes += TRANSLATION_MINUTES
        messages += 1
    return DryRun(questions, minutes, messages)
