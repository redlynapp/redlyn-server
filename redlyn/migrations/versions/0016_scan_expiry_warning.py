"""Scanned stacks: when the warning that a stack is about to be thrown away went out.

fuel_scan_batches.warned_at. Adds one empty column; existing rows are untouched.

Revision ID: 0016
Revises: 0015
Create Date: 2026-10-30
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0016"
down_revision: str | None = "0015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("fuel_scan_batches", schema=None) as batch_op:
        batch_op.add_column(sa.Column("warned_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("fuel_scan_batches", schema=None) as batch_op:
        batch_op.drop_column("warned_at")
