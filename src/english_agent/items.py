"""Taught days as learnable items: the unit that reviews, cards and errors attach to.

A step yields the item `<topic_id>:<slug>`: the form in force at that step and its key idea, with
the step's sources. A day stored in the old single-lesson format has one *core item*,
`<topic_id>:core`. An item is created once: teaching it again keeps the original, so cards and
errors never lose their anchor.
"""

from __future__ import annotations

from english_agent.models.lesson import Lesson
from english_agent.models.storage import ItemDraft, core_item_key
from english_agent.models.topic import LessonStep

__all__ = ["core_item_from_lesson", "core_item_key", "step_item_from"]


def core_item_from_lesson(lesson: Lesson) -> ItemDraft:
    return ItemDraft(
        key=core_item_key(lesson.topic_id),
        topic_id=lesson.topic_id,
        cefr=lesson.cefr,
        form=lesson.form,
        function_ru=lesson.key_idea_ru,
        explanation_ru=lesson.rule_ru,
        sources=lesson.sources,
    )


def step_item_from(step: LessonStep, form: str | None) -> ItemDraft:
    """The learnable item for a step: keyed `<topic>:<slug>`, with the form in force at this step."""
    return ItemDraft(
        key=step.item_key,
        topic_id=step.topic_id,
        cefr=step.cefr,
        form=form or step.message.form or "—",
        function_ru=step.message.key_idea_ru,
        explanation_ru=step.message.key_idea_ru,
        sources=step.sources,
    )
