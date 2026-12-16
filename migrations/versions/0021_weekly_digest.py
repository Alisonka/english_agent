"""weekly digest: learners.digest_sent_on (the Sunday whose digest was claimed)

Revision ID: 0021
Revises: 0020
Create Date: 2026-12-08
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0021"
down_revision: str | None = "0020"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("learners", sa.Column("digest_sent_on", sa.Date(), nullable=True))


def downgrade() -> None:
    op.drop_column("learners", "digest_sent_on")
