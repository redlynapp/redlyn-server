"""Trips: the stretches with no GPS that a map route fills in. Stacks: the month their AI money
counts in.

- trips.estimated_gaps: JSON, null for a drive with none.
- fuel_scan_batches.ai_read_at: when a read last set money aside. Opening a stack restarts its 30
  days through updated_at, and mustn't move its money to this month. A stack with money on it
  starts from its updated_at, which is what counted until now.

Adds two nullable columns; existing rows are otherwise untouched.

Revision ID: 0018
Revises: 0017
Create Date: 2026-10-30
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0018"
down_revision: str | None = "0017"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("trips", schema=None) as batch_op:
        batch_op.add_column(sa.Column("estimated_gaps", sa.JSON(none_as_null=True), nullable=True))
    with op.batch_alter_table("fuel_scan_batches", schema=None) as batch_op:
        batch_op.add_column(sa.Column("ai_read_at", sa.DateTime(), nullable=True))
    op.execute("UPDATE fuel_scan_batches SET ai_read_at = updated_at WHERE ai_reserved_micros > 0")


def downgrade() -> None:
    with op.batch_alter_table("fuel_scan_batches", schema=None) as batch_op:
        batch_op.drop_column("ai_read_at")
    with op.batch_alter_table("trips", schema=None) as batch_op:
        batch_op.drop_column("estimated_gaps")
