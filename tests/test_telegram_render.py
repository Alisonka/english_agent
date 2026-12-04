from __future__ import annotations

import re

import pytest

from conftest import lesson_payload
from english_agent.models.lesson import Example, Lesson
from english_agent.models.practice import TranslationGrade
from english_agent.telegram.render import (
    highlight,
    render_grade,
    render_quiz_intro,
    render_quiz_summary,
    split_message,
)

_TAG = re.compile(r"<(/?)(b|i|s|code|a|blockquote)\b[^>]*>")


def assert_balanced_tags(text: str) -> None:
    """Every opening tag is closed in order, and nothing stays open at the end."""
    stack: list[str] = []
    for closing, name in _TAG.findall(text):
        if closing:
            assert stack and stack.pop() == name, f"unbalanced </{name}> in: {text[:80]!r}"
        else:
            stack.append(name)
    assert not stack, f"unclosed tags {stack} in: {text[:80]!r}"


def test_highlight_wraps_every_occurrence_and_merges_overlaps() -> None:
    example = Example(
        en="There is a cat and there is a dog. This is it.",
        ru="Кот и собака.",
        highlights=["There is", "there is a", "is"],
    )
    text = highlight(example)

    # Overlapping spans ("there is a" + "is") collapse into one <b>, never nested tags.
    assert text == "<b>There is</b> a cat and <b>there is a</b> dog. Th<b>is</b> <b>is</b> it."
    assert "<b><b>" not in text
    assert_balanced_tags(text)


def test_highlight_without_match_in_sentence_is_escaped_plain_text() -> None:
    example = Example.model_construct(en="Fish & chips.", ru="Рыба с картошкой.", highlights=["pizza"])
    assert highlight(example) == "Fish &amp; chips."


def test_split_message_keeps_short_text_whole() -> None:
    assert split_message("hello", limit=10) == ["hello"]
    assert split_message("", limit=10) == [""]


def test_split_message_prefers_paragraph_boundaries() -> None:
    text = "para one\n\npara two\n\npara three"
    assert split_message(text, limit=20) == ["para one\n\npara two", "para three"]


def test_split_message_falls_back_to_line_boundaries() -> None:
    text = "line one\nline two\nline three\n\nnext"
    chunks = split_message(text, limit=18)
    # The overlong first paragraph breaks on lines; its tail still packs with the next paragraph.
    assert chunks == ["line one\nline two", "line three\n\nnext"]
    assert all(len(chunk) <= 18 for chunk in chunks)


def test_split_message_hard_cuts_a_single_overlong_line() -> None:
    assert split_message("abcdefghij", limit=4) == ["abcd", "efgh", "ij"]


def test_split_message_rejects_non_positive_limit() -> None:
    with pytest.raises(ValueError):
        split_message("x", limit=0)


def test_split_message_never_exceeds_limit_and_loses_no_text() -> None:
    text = "\n\n".join("\n".join(f"p{p} l{line} " + "x" * (line * 7 % 50) for line in range(6)) for p in range(12))
    for limit in (30, 64, 100, 257, 1000):
        chunks = split_message(text, limit=limit)
        assert all(0 < len(chunk) <= limit for chunk in chunks)
        assert "".join(chunk.replace("\n", "") for chunk in chunks) == text.replace("\n", "")


def test_quiz_summary_lists_only_the_wrong_answers() -> None:
    lesson = Lesson.model_validate(lesson_payload())
    text = render_quiz_summary([(lesson.quiz[0], True), (lesson.quiz[1], False), (lesson.quiz[2], True)])
    assert "Итог: 2/3" in text
    assert lesson.quiz[1].question in text and "There is milk in the fridge." in text
    assert lesson.quiz[0].question not in text


def test_only_a_step_day_promises_the_evening_translation() -> None:
    lesson = Lesson.model_validate(lesson_payload())
    results = [(lesson.quiz[0], True)]
    assert "Вечером будет перевод" in render_quiz_summary(results)
    assert "Вечером будет перевод" not in render_quiz_summary(results, translation_follows=False)


@pytest.mark.parametrize(
    ("count", "noun"),
    [
        (1, "вопрос"),
        (2, "вопроса"),
        (4, "вопроса"),
        (5, "вопросов"),
        (11, "вопросов"),
        (12, "вопросов"),
        (21, "вопрос"),
    ],
)
def test_the_quiz_intro_counts_its_questions_in_russian(count: int, noun: str) -> None:
    assert render_quiz_intro("there is", count).endswith(f"· {count} {noun}")


def test_grade_shows_fixes_and_escapes_learner_text() -> None:
    grade = TranslationGrade.model_validate(
        {
            "sentences": [
                {"n": 1, "learner_text": "a <b> c", "verdict": "correct", "corrected": "a <b> c", "explanation_ru": ""},
                {
                    "n": 2,
                    "learner_text": "There is no children.",
                    "verdict": "fixed",
                    "corrected": "There are no children.",
                    "explanation_ru": "Множественное число.",
                },
                {"n": 3, "learner_text": "", "verdict": "missing", "corrected": "Is there?", "explanation_ru": ""},
            ],
            "focus_ru": "Число после there.",
        }
    )
    text = render_grade(grade)
    assert "Результат: 1/3" in text
    assert "a &lt;b&gt; c" in text
    assert "→ <b>There are no children.</b>" in text
    assert "нет ответа" in text
    assert "Число после there." in text
