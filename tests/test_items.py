from __future__ import annotations

from datetime import date

from english_agent.items import core_item_from_lesson, core_item_key
from english_agent.models.lesson import Lesson

DAY = date(2026, 11, 3)


def test_core_item_is_the_lessons_form_function_and_rule(lesson: Lesson) -> None:
    draft = core_item_from_lesson(lesson)

    assert draft.key == core_item_key(lesson.topic_id) == "there_is_are:core"
    assert (draft.topic_id, draft.cefr, draft.form) == (lesson.topic_id, lesson.cefr, lesson.form)
    assert draft.function_ru == lesson.key_idea_ru
    assert draft.explanation_ru == lesson.rule_ru
    assert draft.sources == lesson.sources
