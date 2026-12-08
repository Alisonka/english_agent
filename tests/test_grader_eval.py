"""The grader's labelled set and how a run of it is counted."""

from __future__ import annotations

from typing import Any

import pytest

from english_agent.grader_eval import GradingCase, Tally, evaluate, load_cases
from english_agent.llm import LLMUnavailable, LLMWriteError
from english_agent.llm.agent_loop import BudgetExceeded
from english_agent.models.curriculum import all_topics
from english_agent.models.practice import TranslationGrade
from english_agent.models.storage import GradingInput


def test_the_set_is_about_the_course_and_covers_both_failures() -> None:
    cases = load_cases().cases
    assert len({case.id for case in cases}) == len(cases) >= 14
    assert {case.topic_id for case in cases} <= set(all_topics())
    labels = [allowed for case in cases for allowed in case.allowed]
    assert sum(allowed == {"correct"} for allowed in labels) >= 15  # right answers a grader may wrongly reject
    assert sum("correct" not in allowed for allowed in labels) >= 15  # wrong ones it may wrongly accept
    # A right answer that is not the reference is the case the set exists for.
    different = [
        (sentence.reference_en, line)
        for case in cases
        if case.expected == ["correct"] * 3
        for sentence, line in zip(case.sentences, case.answer.splitlines(), strict=True)
        if sentence.reference_en not in line
    ]
    assert len(different) >= 6


def test_a_case_names_three_sentences_and_known_verdicts() -> None:
    case = load_cases().cases[0]
    task = case.task()
    assert [sentence.n for sentence in task.sentences] == [1, 2, 3] and task.topic_id == case.topic_id
    with pytest.raises(ValueError, match="unknown verdicts"):
        GradingCase.model_validate(case.model_dump() | {"expected": ["correct", "wrong", "missing"]})


def grade_of(*verdicts: str) -> TranslationGrade:
    sentences: list[dict[str, Any]] = [
        {
            "n": number,
            "learner_text": "x",
            "verdict": verdict,
            "corrected": "x",
            "explanation_ru": "потому что так" if verdict == "fixed" else "",
        }
        for number, verdict in enumerate(verdicts, start=1)
    ]
    return TranslationGrade.model_validate({"sentences": sentences, "focus_ru": "Смотри на форму глагола."})


def case(case_id: str, *expected: str) -> GradingCase:
    template = load_cases().cases[0]
    return template.model_copy(update={"id": case_id, "expected": list(expected)})


async def test_a_run_counts_right_answers_rejected_and_wrong_ones_accepted() -> None:
    cases = [
        case("a", "correct", "correct", "fixed"),
        case("b", "fixed", "fixed|missing", "missing"),
        case("c", "correct", "correct", "correct"),
    ]
    graded = iter(
        [
            grade_of("correct", "fixed", "correct"),  # a: one right answer rejected, one wrong one accepted
            grade_of("fixed", "missing", "missing"),  # b: either verdict of an open label agrees
        ]
    )

    async def grade(task: GradingInput, answer: str) -> TranslationGrade:
        result = next(graded, None)
        if result is None:  # c: the grader gave up on the case
            raise LLMWriteError("submit_grade: rejected twice")
        return result

    tally = await evaluate(grade, cases)

    assert (tally.sentences, tally.agreed) == (9, 4)
    assert (tally.right, tally.false_rejections) == (5, 4)  # the case that could not be graded counts against it
    assert (tally.wrong, tally.false_acceptances) == (4, 1)
    report = tally.render().splitlines()
    assert report[0] == "NO  a #2: graded fixed, expected correct"
    assert "NO  c #1: graded error, expected correct" in report
    assert report[-1] == "agreement 4/9 (44%); false rejections 4/5 (80%); false acceptances 1/4 (25%)"


async def test_a_spent_budget_stops_the_run_and_an_absent_model_is_a_miss() -> None:
    async def over_budget(task: GradingInput, answer: str) -> TranslationGrade:
        raise BudgetExceeded("the eval spent its $1.00")

    with pytest.raises(BudgetExceeded):
        await evaluate(over_budget, load_cases().cases[:1])

    async def absent(task: GradingInput, answer: str) -> TranslationGrade:
        raise LLMUnavailable("HTTP 529")

    tally = await evaluate(absent, load_cases().cases[:1])
    assert (tally.agreed, len(tally.misses)) == (0, 3)


def test_an_empty_tally_renders_without_dividing_by_zero() -> None:
    assert Tally().render() == "agreement 0/0; false rejections 0/0; false acceptances 0/0"
