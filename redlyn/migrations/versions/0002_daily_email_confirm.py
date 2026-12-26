"""Daily email: confirmed address, its pending confirmation link, and who set the address.

Revision ID: 0002
Revises: 0001
Create Date: 2026-10-28
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("app_settings") as batch:
        batch.add_column(sa.Column("daily_email_confirmed", sa.String(length=254), nullable=True))
        batch.add_column(sa.Column("daily_email_confirm_hash", sa.String(length=64), nullable=True))
        batch.add_column(sa.Column("daily_email_confirm_sent_at", sa.DateTime(), nullable=True))
        batch.add_column(sa.Column("daily_email_set_by", sa.String(length=36), nullable=True))
        batch.create_index(
            batch.f("ix_app_settings_daily_email_confirm_hash"), ["daily_email_confirm_hash"]
        )
    # An address already in use keeps working: it was chosen before confirmation existed.
    op.execute(
        "UPDATE app_settings SET daily_email_confirmed = daily_email_address "
        "WHERE daily_email_address IS NOT NULL"
    )


def downgrade() -> None:
    with op.batch_alter_table("app_settings") as batch:
        batch.drop_index(batch.f("ix_app_settings_daily_email_confirm_hash"))
        batch.drop_column("daily_email_set_by")
        batch.drop_column("daily_email_confirm_sent_at")
        batch.drop_column("daily_email_confirm_hash")
        batch.drop_column("daily_email_confirmed")
