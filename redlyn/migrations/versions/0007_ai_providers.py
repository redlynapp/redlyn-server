"""Provider and upstream request id for AI accounting.

Revision ID: 0007
Revises: 0006
Create Date: 2026-10-29
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("ai_requests") as batch:
        # Every existing call used Claude; keep that attribution after an upgrade.
        batch.add_column(
            sa.Column("provider", sa.String(16), server_default="claude", nullable=False)
        )
        batch.add_column(sa.Column("request_id", sa.String(255), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("ai_requests") as batch:
        batch.drop_column("request_id")
        batch.drop_column("provider")
