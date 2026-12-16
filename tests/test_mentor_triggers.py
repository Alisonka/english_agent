from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any

from english_agent.mentor_triggers import evidence_outcome, is_correct, session_reasons
from english_agent.models.storage import EvidenceRecord
from english_agent.topic_graph import default_graph

DAY = date(2026, 11, 20)
AT = datetime(2026, 11, 19, 12, 0, tzinfo=UTC)


def answer(topic: str, correct: bool, **changes: Any) -> EvidenceRecord:
    values: dict[str, Any] = {
        "id": 1,
        "learner_id": 1,
        "kind": "quiz_answer",
        "source_ref": "quiz_answer:1",
        "topic_id": topic,
        "item_id": 1,
        "error_id": None,
        "payload": {"is_correct": correct},
        "occurred_at": AT,
        "cancelled_at": None,
    }
    return EvidenceRecord(**{**values, **changes})


def reasons(rows: list[EvidenceRecord], known: set[str], **changes: Any) -> list[str]:
    values: dict[str, Any] = {"graph": default_graph(), "lesson_dates": [], "open_hypotheses": 0, "day": DAY}
    return session_reasons(rows, known=known, **{**values, **changes})


def test_an_ordinary_day_needs_no_session() -> None:
    rows = [answer("be_present", True), answer("be_present", True), answer("be_present", False)]
    assert reasons(rows, {"be_present"}) == []


def test_repeated_failure() -> None:
    rows = [answer("be_present", False), answer("be_present", False), answer("be_present", True)]
    assert reasons(rows, {"be_present"}) == ["repeated_failure"]


def test_a_quiz_the_learner_called_too_hard_is_worth_a_session() -> None:
    def word(about: str, value: str, **changes: Any) -> EvidenceRecord:
        return answer("be_present", True, kind="feedback", payload={"about": about, "value": value}, **changes)

    assert reasons([word("quiz", "hard")], {"be_present"}) == ["found_it_hard"]
    assert reasons([word("quiz", "easy"), word("quiz", "ok"), word("step", "unclear")], {"be_present"}) == []
    assert reasons([word("quiz", "hard", cancelled_at=AT)], {"be_present"}) == []
    assert evidence_outcome(word("quiz", "hard")) == "quiz: hard"
    assert evidence_outcome(answer("be_present", False)) is False


def test_a_suspected_gap_is_a_struggle_with_an_unknown_prerequisite() -> None:
    topic = "present_simple_third_person"
    prerequisites = set(default_graph().prerequisites(topic))
    rows = [answer(topic, False), answer(topic, False), *[answer(topic, True) for _ in range(4)]]
    assert reasons(rows, set()) == ["suspected_gap"]
    assert reasons(rows, prerequisites) == []


def test_a_return_and_an_open_hypothesis_call_a_session() -> None:
    back = [DAY - timedelta(days=9), DAY - timedelta(days=1)]
    assert reasons([], set(), lesson_dates=back) == ["returned"]
    assert reasons([], set(), open_hypotheses=1) == ["open_hypothesis"]


def test_answering_again_after_days_of_silence_is_a_return() -> None:
    def missed(streak: int) -> EvidenceRecord:
        return answer("be_present", True, kind="missed_day", payload={"day": "2026-11-18", "streak": streak})

    assert reasons([missed(3), answer("be_present", True)], {"be_present"}) == ["returned"]
    assert reasons([missed(3)], {"be_present"}) == []  # still silent: there is no day to plan around
    assert reasons([missed(1), answer("be_present", True)], {"be_present"}) == []  # one missed day is no pause


def test_a_cancelled_answer_does_not_count() -> None:
    assert is_correct(answer("be_present", False, cancelled_at=AT)) is None
    translated = answer("be_present", False, kind="translation_sentence", payload={"verdict": "fixed"})
    assert is_correct(translated) is False
