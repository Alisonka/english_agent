"""the Mentor's memory moves to LangGraph's store (storage/memory.py)

The rows of journal_entries, hypotheses and dossiers become documents of the `store` table, which
LangGraph creates itself: `python -m english_agent.storage setup-graphs` runs before this migration.

Revision ID: 0022
Revises: 0021
Create Date: 2026-12-16
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "0022"
down_revision: str | None = "0021"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

MOVED = ("journal_entries", "hypotheses", "dossiers")

JOURNAL = """
INSERT INTO store (prefix, key, value, created_at, updated_at)
SELECT 'mentor.' || learner_id || '.journal', lpad(CAST(id AS text), 10, '0'),
       jsonb_build_object(
           'kind', 'journal_entry',
           'awaiting_outcome', expectation IS NOT NULL AND outcome IS NULL,
           'id', id, 'learner_id', learner_id, 'decision', decision, 'reason', reason,
           'evidence_ids', evidence_ids, 'expectation', expectation, 'outcome', outcome,
           'checked_at', checked_at, 'created_at', created_at
       ),
       created_at, coalesce(checked_at, created_at)
FROM journal_entries
"""

HYPOTHESES = """
INSERT INTO store (prefix, key, value, created_at, updated_at)
SELECT 'mentor.' || learner_id || '.hypotheses', lpad(CAST(id AS text), 10, '0'),
       jsonb_build_object(
           'kind', 'hypothesis',
           'id', id, 'learner_id', learner_id, 'statement_ru', statement_ru, 'topic_id', topic_id,
           'item_ids', item_ids, 'evidence_ids', evidence_ids, 'status', status,
           'opened_at', opened_at, 'last_evidence_at', last_evidence_at, 'closed_at', closed_at
       ),
       opened_at, coalesce(closed_at, last_evidence_at)
FROM hypotheses
"""

DOSSIERS = """
INSERT INTO store (prefix, key, value, created_at, updated_at)
SELECT 'mentor.' || learner_id || '.dossiers', lpad(CAST(until_entry_id AS text), 10, '0'),
       payload || jsonb_build_object('kind', 'dossier'),
       created_at, created_at
FROM dossiers
"""


def upgrade() -> None:
    connection = op.get_bind()
    rows = sum(connection.scalar(sa.text(f"SELECT count(*) FROM {table}")) or 0 for table in MOVED)
    if rows:
        if connection.scalar(sa.text("SELECT to_regclass('store')")) is None:
            raise RuntimeError(
                "LangGraph's tables are missing, and the Mentor's memory moves there: "
                "run `python -m english_agent.storage setup-graphs` first"
            )
        for statement in (JOURNAL, HYPOTHESES, DOSSIERS):
            op.execute(statement)
    op.drop_table("dossiers")
    op.drop_table("hypotheses")
    op.drop_table("journal_entries")


def _learner(table: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        ["learner_id"], ["learners.id"], name=f"fk_{table}_learner_id_learners", ondelete="CASCADE"
    )


def downgrade() -> None:
    """The tables come back empty; the documents stay in the store, where upgrading again finds them."""
    op.create_table(
        "journal_entries",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("learner_id", sa.Integer(), nullable=False),
        sa.Column("decision", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("evidence_ids", JSONB(), nullable=False),
        sa.Column("expectation", JSONB(), nullable=True),
        sa.Column("due_on", sa.Date(), nullable=True),
        sa.Column("outcome", sa.String(length=16), nullable=True),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("outcome IN ('met', 'not_met', 'insufficient')", name="ck_journal_entries_outcome"),
        _learner("journal_entries"),
        sa.PrimaryKeyConstraint("id", name="pk_journal_entries"),
    )
    op.create_index("ix_journal_entries_learner_id_created_at", "journal_entries", ["learner_id", "created_at"])
    op.create_index(
        "ix_journal_entries_unchecked",
        "journal_entries",
        ["due_on"],
        postgresql_where=sa.text("outcome IS NULL AND due_on IS NOT NULL"),
    )
    op.create_table(
        "hypotheses",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("learner_id", sa.Integer(), nullable=False),
        sa.Column("statement_ru", sa.Text(), nullable=False),
        sa.Column("topic_id", sa.String(length=100), nullable=True),
        sa.Column("item_ids", JSONB(), server_default=sa.text("'[]'::jsonb"), nullable=False),
        sa.Column("evidence_ids", JSONB(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("opened_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_evidence_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('open', 'probing', 'confirmed', 'refuted', 'stale')", name="ck_hypotheses_status"
        ),
        _learner("hypotheses"),
        sa.PrimaryKeyConstraint("id", name="pk_hypotheses"),
    )
    op.create_index("ix_hypotheses_learner_id_status", "hypotheses", ["learner_id", "status"])
    op.create_table(
        "dossiers",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("learner_id", sa.Integer(), nullable=False),
        sa.Column("until_entry_id", sa.Integer(), nullable=False),
        sa.Column("payload", JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        _learner("dossiers"),
        sa.PrimaryKeyConstraint("id", name="pk_dossiers"),
    )
    op.create_index("ix_dossiers_learner_id_created_at", "dossiers", ["learner_id", "created_at"])
