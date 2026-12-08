from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from english_agent.day_plan import (
    EXAM_MIN_AGE,
    REVIEW_DAY_DUE,
    REVIEW_DAY_QUIZ,
    DaySignals,
    exam_candidates,
    fallback_plan,
    frontier_known,
)
from english_agent.models.cefr import Cefr
from english_agent.models.curriculum import load_curriculum
from english_agent.models.plan import DayPlan
from english_agent.models.storage import SentStep
from english_agent.policies import PAUSE_GAP
from english_agent.progression import next_step, topic_progress
from english_agent.topic_graph import default_graph

DAY = date(2026, 11, 20)
NOW = datetime(2026, 11, 19, 20, 0, tzinfo=UTC)


def plan(cefr: Cefr, known: set[str]) -> tuple[str, str]:
    made = fallback_plan(
        learner_id=1,
        day=DAY,
        cefr=cefr,
        curriculum=load_curriculum(cefr),
        graph=default_graph(),
        progress={},
        skipped=set(),
        accuracy={},
        known=known,
        now=NOW,
    )
    assert made is not None and made.step is not None and made.source == "fallback"
    return made.day_type, made.step.topic_id


def test_a_new_learner_starts_at_the_first_topic() -> None:
    assert plan("A2", set()) == ("new_topic", "be_present")


def test_known_topics_are_skipped_and_a_topic_waits_for_its_prerequisites() -> None:
    a2 = sorted(load_curriculum("A2").topics, key=lambda topic: topic.order)
    assert plan("A2", {"be_present"}) == ("new_topic", "have_got")
    # Topic 10 needs "questions with do/does/did" (topic 39): with 1-9 known, topic 11 comes first.
    first_nine = {topic.id for topic in a2[:9]}
    assert a2[9].id == "past_simple_questions_negatives"
    assert plan("A2", first_nine) == ("new_topic", a2[10].id)
    assert plan("A2", first_nine | {"question_forms_do_support"}) == ("new_topic", a2[9].id)


def test_a_learner_placed_at_a_level_knows_the_levels_below() -> None:
    graph = default_graph()
    known = frontier_known(graph, "B1", {}, set())
    assert "be_present" in known and "present_tenses_review" not in known
    assert plan("B1", set()) == ("new_topic", "present_tenses_review")


def test_with_nothing_on_the_frontier_the_order_decides() -> None:
    curriculum = load_curriculum("A2")
    found = next_step(curriculum, {}, set(), {}, frontier=set())
    assert found is not None and found.topic.id == "be_present"
    done = {topic.id for topic in curriculum.topics}
    assert next_step(curriculum, {}, done, {}, frontier=set()) is None  # every topic skipped: nothing left


def test_a_topic_in_progress_is_finished_before_an_earlier_untouched_one() -> None:
    curriculum = load_curriculum("A2")
    later = SentStep(
        lesson_id=1,
        topic_id="past_continuous",
        lesson_date=DAY,
        step_index=1,
        step_count=2,
        step_slug="s1",
        variant="main",
        content_id=5,
    )
    found = next_step(curriculum, topic_progress([later]), set(), {}, frontier={"be_present"})
    assert found is not None and (found.topic.id, found.index) == ("past_continuous", 2)


# --- the rule days --------------------------------------------------------------------------

YESTERDAY = DAY - timedelta(days=1)


def sent_step(topic: str, index: int, count: int, on: date, lesson_id: int) -> SentStep:
    return SentStep(
        lesson_id=lesson_id,
        topic_id=topic,
        lesson_date=on,
        step_index=index,
        step_count=count,
        step_slug=f"s{index}",
        variant="main",
        content_id=1,
    )


def finished(*topics: str, on: date = YESTERDAY) -> list[SentStep]:
    """Each topic as one finished step, all sent on the same day."""
    return [sent_step(topic, 1, 1, on, number) for number, topic in enumerate(topics, start=1)]


def decide(rows: list[SentStep], signals: DaySignals | None) -> DayPlan:
    made = fallback_plan(
        learner_id=1,
        day=DAY,
        cefr="A2",
        curriculum=load_curriculum("A2"),
        graph=default_graph(),
        progress=topic_progress(rows),
        skipped=set(),
        accuracy={},
        known=set(),
        now=NOW,
        signals=signals,
    )
    assert made is not None and made.source == "fallback"
    return made


MID_TOPIC = [sent_step("be_present", 1, 3, YESTERDAY, 1)]


def test_without_signals_the_plan_is_the_course_step() -> None:
    assert decide(MID_TOPIC, None).day_type == "continue_topic"
    assert decide(MID_TOPIC, DaySignals(last_day=YESTERDAY, last_day_type="step")).day_type == "continue_topic"


def test_back_from_a_pause_with_reviews_due_is_a_light_day() -> None:
    away = DaySignals(last_day=DAY - PAUSE_GAP, last_day_type="step", due_reviews=2)
    plan = decide(MID_TOPIC, away)
    assert (plan.day_type, plan.step, plan.practice.quiz_size) == ("light_day", None, None)
    assert plan.explanation_ru.startswith("С возвращением")
    # One day short of a pause, or nothing to review: the course goes on.
    short = DaySignals(last_day=DAY - PAUSE_GAP + timedelta(days=1), last_day_type="step", due_reviews=2)
    assert decide(MID_TOPIC, short).day_type == "continue_topic"
    assert decide(MID_TOPIC, DaySignals(last_day=DAY - PAUSE_GAP, due_reviews=0)).day_type == "continue_topic"
    # The return wins over the debt: the first day back is the short one.
    deep = DaySignals(last_day=DAY - PAUSE_GAP, last_day_type="step", due_reviews=REVIEW_DAY_DUE)
    assert decide(MID_TOPIC, deep).day_type == "light_day"


def test_piled_up_reviews_take_the_day_but_never_two_in_a_row() -> None:
    debt = DaySignals(last_day=YESTERDAY, last_day_type="step", due_reviews=REVIEW_DAY_DUE)
    plan = decide(MID_TOPIC, debt)
    assert (plan.day_type, plan.step, plan.practice.quiz_size) == ("review_day", None, REVIEW_DAY_QUIZ)
    below = DaySignals(last_day=YESTERDAY, last_day_type="step", due_reviews=REVIEW_DAY_DUE - 1)
    assert decide(MID_TOPIC, below).day_type == "continue_topic"
    again = DaySignals(last_day=YESTERDAY, last_day_type="review_day", due_reviews=REVIEW_DAY_DUE)
    assert decide(MID_TOPIC, again).day_type == "continue_topic"


def test_a_checkpoint_exam_comes_only_where_a_new_topic_would_start() -> None:
    block = DaySignals(last_day=YESTERDAY, last_day_type="step", exam_topic_ids=("be_present", "have_got"))
    plan = decide(finished("be_present", "have_got"), block)
    assert (plan.day_type, plan.exam_topic_ids, plan.step) == ("exam", ["be_present", "have_got"], None)
    assert "«" in plan.explanation_ru and len(plan.explanation_ru) <= 300
    in_progress = [*finished("be_present", "have_got"), sent_step("present_simple_habits", 1, 3, YESTERDAY, 9)]
    assert decide(in_progress, block).day_type == "continue_topic"


def test_a_finished_course_stays_finished_whatever_the_signals() -> None:
    curriculum = load_curriculum("A2")
    made = fallback_plan(
        learner_id=1,
        day=DAY,
        cefr="A2",
        curriculum=curriculum,
        graph=default_graph(),
        progress={},
        skipped={topic.id for topic in curriculum.topics},
        accuracy={},
        known=set(),
        now=NOW,
        signals=DaySignals(last_day=DAY - PAUSE_GAP, due_reviews=REVIEW_DAY_DUE),
    )
    assert made is None


def test_exam_candidates_are_finished_settled_and_never_examined() -> None:
    curriculum = load_curriculum("A2")
    old, settled, fresh = DAY - timedelta(days=9), DAY - EXAM_MIN_AGE, DAY - EXAM_MIN_AGE + timedelta(days=1)
    rows = [
        sent_step("have_got", 1, 1, settled, 1),
        sent_step("be_present", 1, 1, old, 2),
        sent_step("present_simple_habits", 1, 1, fresh, 3),  # finished too recently
        sent_step("present_continuous_now", 1, 2, old, 4),  # not finished
        sent_step("remedial_be_present_form", 1, 1, old, 5),  # an ordered lesson is no part of the course
    ]
    progress = topic_progress(rows)
    assert exam_candidates(curriculum, progress, examined=(), day=DAY) == ["be_present", "have_got"]
    assert exam_candidates(curriculum, progress, examined={"be_present"}, day=DAY) == ["have_got"]
