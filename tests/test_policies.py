from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from english_agent.day_plan import EXAM_BLOCK, REVIEW_DAY_DUE, DaySignals, fallback_plan
from english_agent.models.curriculum import load_curriculum
from english_agent.models.plan import DayPlan, FallbackBranch, PracticeDirective, StepChoice
from english_agent.policies import (
    EXAM_AFTER_RETURN,
    EXAM_GAP,
    MAX_DAY_MINUTES,
    PAUSE_GAP,
    PolicyContext,
    TaughtTopic,
    check_plan,
    dry_run,
    exam_date_violations,
    return_day,
)
from english_agent.topic_graph import default_graph

TODAY = date(2026, 11, 20)
YESTERDAY = TODAY - timedelta(days=1)
NOW = datetime(2026, 11, 19, 20, 0, tzinfo=UTC)


def context(**changes: Any) -> PolicyContext:
    values: dict[str, Any] = {
        "today": TODAY,
        "graph": default_graph(),
        "known_topics": frozenset({"be_present"}),
        "studied_topics": frozenset({"be_present", "there_is_are"}),
        "due_reviews": 0,
        "ready_topics": frozenset({"be_present", "there_is_are", "have_got"}),
    }
    return PolicyContext(**{**values, **changes})


def plan(day_type: str = "new_topic", topic: str | None = "have_got", **changes: Any) -> DayPlan:
    values: dict[str, Any] = {
        "learner_id": 1,
        "plan_date": TODAY,
        "day_type": day_type,
        "step": StepChoice(topic_id=topic, step_index=1) if topic else None,
        "source": "agent",
        "evidence_ids": [1],
        "explanation_ru": "Сегодня новая тема, потому что прошлая освоена.",
        "created_at": NOW,
    }
    return DayPlan.model_validate({**values, **changes})


def rules(found: list[Any]) -> list[str]:
    return [violation.rule for violation in found]


def test_a_sound_plan_passes() -> None:
    assert check_plan(plan(), context()) == []


def test_a_new_topic_needs_its_prerequisites() -> None:
    found = check_plan(plan(topic="present_simple_third_person"), context())
    [violation] = [v for v in found if v.rule == "prerequisites"]
    assert "present_simple_habits" in violation.message


def test_due_reviews_cannot_be_cut_and_the_load_has_a_ceiling() -> None:
    small = plan(practice=PracticeDirective(quiz_size=1))
    assert rules(check_plan(small, context(due_reviews=4))) == ["reviews_cut"]
    big = plan(
        practice=PracticeDirective(quiz_size=12),
        step=StepChoice(topic_id="have_got", step_index=1, leaving_topic_id="be_present"),
    )
    assert "load" in rules(check_plan(big, context()))
    assert dry_run(big, context()).minutes > dry_run(plan(), context()).minutes
    assert dry_run(plan(), context()).minutes <= MAX_DAY_MINUTES


def test_exam_rules() -> None:
    exam = plan("exam", None, exam_topic_ids=["be_present", "there_is_are"])
    assert check_plan(exam, context()) == []
    assert rules(check_plan(exam, context(last_exam_on=TODAY - timedelta(days=3)))) == ["exam_gap"]
    assert rules(check_plan(exam, context(returned_on=TODAY - timedelta(days=1)))) == ["exam_after_pause"]
    unstudied = plan("exam", None, exam_topic_ids=["have_got"])
    assert rules(check_plan(unstudied, context())) == ["exam_topics"]


def test_an_agent_plan_cites_real_evidence_and_explains_itself() -> None:
    assert rules(check_plan(plan(evidence_ids=[]), context())) == ["evidence"]
    assert rules(check_plan(plan(), context(invalid_evidence=(7,)))) == ["evidence"]
    assert rules(check_plan(plan(explanation_ru=" "), context())) == ["explanation"]


def test_content_that_is_not_ready_needs_a_fallback_that_needs_none() -> None:
    unwritten = context(ready_topics=frozenset({"be_present"}))
    assert rules(check_plan(plan(), unwritten)) == ["fallback"]
    assert check_plan(plan(fallback=FallbackBranch(day_type="review_day")), unwritten) == []
    branch = FallbackBranch(day_type="continue_topic", step=StepChoice(topic_id="have_got", step_index=1))
    assert rules(check_plan(plan(fallback=branch), unwritten)) == ["fallback"]  # the branch needs content too


def test_revisiting_a_topic_needs_it_studied() -> None:
    assert rules(check_plan(plan("reteach", "have_got"), context())) == ["not_studied"]
    assert check_plan(plan("reteach", "there_is_are"), context()) == []


def test_a_step_must_exist_and_fit_the_day_type() -> None:
    taught = {"there_is_are": TaughtTopic(step_count=3, main_steps=frozenset({1}))}
    known = context(taught=taught, known_topics=frozenset({"be_present", "there_is_are"}))

    def step(day_type: str, index: int) -> DayPlan:
        return plan(day_type, "there_is_are", step=StepChoice(topic_id="there_is_are", step_index=index))

    assert check_plan(step("continue_topic", 2), known) == []
    assert check_plan(step("reteach", 1), known) == []
    assert rules(check_plan(step("continue_topic", 1), known)) == ["step"]  # already sent
    assert rules(check_plan(step("continue_topic", 4), known)) == ["step"]  # no such step
    assert rules(check_plan(step("reteach", 2), known)) == ["step"]  # not taught yet
    assert rules(check_plan(step("new_topic", 1), known)) == ["step"]  # already started


def test_the_return_day_is_the_latest_lesson_after_a_pause() -> None:
    assert return_day([]) is None
    assert return_day([TODAY - timedelta(days=2), TODAY - timedelta(days=1), TODAY]) is None
    assert return_day([TODAY - timedelta(days=9), TODAY - timedelta(days=1), TODAY]) == TODAY - timedelta(days=1)


@pytest.mark.parametrize("known_count", [0, 1, 9, 30])
def test_the_fallback_policys_plans_pass_every_rule(known_count: int) -> None:
    topics = sorted(load_curriculum("A2").topics, key=lambda topic: topic.order)
    known = {topic.id for topic in topics[:known_count]}
    made = fallback_plan(
        learner_id=1,
        day=TODAY,
        cefr="A2",
        curriculum=load_curriculum("A2"),
        graph=default_graph(),
        progress={},
        skipped=set(),
        accuracy={},
        known=known,
        now=NOW,
    )
    assert made is not None
    ctx = context(
        known_topics=frozenset(known), studied_topics=frozenset(known), ready_topics=frozenset(), due_reviews=6
    )
    assert check_plan(made, ctx) == []


@pytest.mark.parametrize(
    ("signals", "day_type"),
    [
        (DaySignals(last_day=TODAY - PAUSE_GAP, last_day_type="step", due_reviews=7), "light_day"),
        (DaySignals(last_day=YESTERDAY, last_day_type="step", due_reviews=REVIEW_DAY_DUE), "review_day"),
        (DaySignals(last_day=YESTERDAY, exam_topic_ids=("be_present", "have_got")), "exam"),
    ],
)
def test_the_rule_days_pass_every_rule(signals: DaySignals, day_type: str) -> None:
    assert len(signals.exam_topic_ids) in (0, EXAM_BLOCK)
    made = fallback_plan(
        learner_id=1,
        day=TODAY,
        cefr="A2",
        curriculum=load_curriculum("A2"),
        graph=default_graph(),
        progress={},
        skipped={"be_present", "have_got"},  # a new topic is next
        accuracy={},
        known={"be_present", "have_got"},
        now=NOW,
        signals=signals,
    )
    assert made is not None and made.day_type == day_type
    ctx = context(
        known_topics=frozenset({"be_present", "have_got"}),
        studied_topics=frozenset({"be_present", "have_got"}),
        due_reviews=signals.due_reviews,
        last_exam_on=TODAY - EXAM_GAP,
        returned_on=TODAY - EXAM_AFTER_RETURN,
    )
    assert check_plan(made, ctx) == []


def test_an_exam_waits_a_week_after_the_last_one_and_three_days_after_a_return() -> None:
    assert exam_date_violations(TODAY, None, None) == []
    assert exam_date_violations(TODAY, TODAY - EXAM_GAP, TODAY - EXAM_AFTER_RETURN) == []
    assert rules(exam_date_violations(TODAY, TODAY - EXAM_GAP + timedelta(days=1), None)) == ["exam_gap"]
    assert rules(exam_date_violations(TODAY, None, TODAY - timedelta(days=1))) == ["exam_after_pause"]
