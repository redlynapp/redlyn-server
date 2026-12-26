"""AI choice: count the answers, so a key still being checked can't overrule a later one.

- ai_choices.revision: up by one on every answer. Existing rows start at 0.

Adds one column with a default; existing rows are otherwise untouched.

Revision ID: 0019
Revises: 0018
Create Date: 2026-11-01
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0019"
down_revision: str | None = "0018"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("ai_choices", schema=None) as batch_op:
        batch_op.add_column(sa.Column("revision", sa.Integer(), server_default="0", nullable=False))


def downgrade() -> None:
    with op.batch_alter_table("ai_choices", schema=None) as batch_op:
        batch_op.drop_column("revision")
