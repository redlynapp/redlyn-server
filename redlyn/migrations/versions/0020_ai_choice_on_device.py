"""Settings → AI: room for the new choice, Apple Intelligence on the person's iPhone.

- ai_choices.choice: String(8) to String(16), since "on_device" is nine characters. SQLite doesn't
  enforce the length; this keeps the schema true for any database that does.

No row changes. Nobody is moved to the new choice by this upgrade.

Revision ID: 0020
Revises: 0019
Create Date: 2026-11-01
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0020"
down_revision: str | None = "0019"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("ai_choices", schema=None) as batch_op:
        batch_op.alter_column(
            "choice",
            existing_type=sa.String(length=8),
            type_=sa.String(length=16),
            existing_nullable=False,
        )


def downgrade() -> None:
    # The older code has no such choice: those people are back to "hasn't said yes to anything".
    op.execute(
        "UPDATE ai_choices SET choice = 'off', consented_provider = NULL, consent_version = NULL, "
        "consented_at = NULL WHERE choice = 'on_device'"
    )
    with op.batch_alter_table("ai_choices", schema=None) as batch_op:
        batch_op.alter_column(
            "choice",
            existing_type=sa.String(length=16),
            type_=sa.String(length=8),
            existing_nullable=False,
        )
