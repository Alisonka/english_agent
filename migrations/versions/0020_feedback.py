"""learner feedback: evidence of kind "feedback" (a quiz was easy or hard, a step was not clear)

Revision ID: 0020
Revises: 0019
Create Date: 2026-12-08
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0020"
down_revision: str | None = "0019"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

BEFORE = ("quiz_answer", "translation_sentence", "exam_answer", "probe", "tutor_question", "missed_day", "dispute")


def _kinds(kinds: tuple[str, ...]) -> str:
    return f"kind IN ({', '.join(repr(kind) for kind in kinds)})"


def upgrade() -> None:
    op.drop_constraint("ck_evidence_kind", "evidence", type_="check")
    op.create_check_constraint("ck_evidence_kind", "evidence", _kinds((*BEFORE, "feedback")))
    op.create_index("ix_evidence_feedback", "evidence", ["occurred_at"], postgresql_where=sa.text("kind = 'feedback'"))


def downgrade() -> None:
    op.drop_index("ix_evidence_feedback", table_name="evidence")
    op.execute("DELETE FROM evidence WHERE kind = 'feedback'")
    op.drop_constraint("ck_evidence_kind", "evidence", type_="check")
    op.create_check_constraint("ck_evidence_kind", "evidence", _kinds(BEFORE))
