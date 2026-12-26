"""Keep hidden recalls across devices without deleting their history.

recalls.hidden_at: when the owner hid a recall from the car's list. The row (and its seen and
fixed dates) stays, so a hidden recall can be shown again and isn't re-announced as new.

Adds one nullable column; existing rows are untouched (hidden_at is NULL for all of them).

Revision ID: 0009
Revises: 0008
Create Date: 2026-10-29
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("recalls") as batch:
        batch.add_column(sa.Column("hidden_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("recalls") as batch:
        batch.drop_column("hidden_at")
