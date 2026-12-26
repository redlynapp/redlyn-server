"""A confirmation link's own address, Claude's kept guess, when a month close was
read, and a refunded subscription period.

- app_settings.daily_email_confirm_for: the address a pending confirmation link was sent to; the
  link confirms only that address, and only while it's still the one set.
- trips.ai_guess: the tag Claude guessed, kept even under the user's "ask below" bar, so changing
  the bar re-judges it without another call.
- month_close_odometers.measured_at: when the reading was taken (a month closed late).
- entitlements.refunded_transaction_id / refunded_until: the refunded transaction and the end of
  the period it paid for, so replaying it can't restore access.

Revision ID: 0003
Revises: 0002
Create Date: 2026-10-29
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("app_settings") as batch:
        batch.add_column(sa.Column("daily_email_confirm_for", sa.String(length=254), nullable=True))
    # A link already out was for the address set now (an address change cleared older ones).
    op.execute(
        "UPDATE app_settings SET daily_email_confirm_for = daily_email_address "
        "WHERE daily_email_confirm_hash IS NOT NULL"
    )
    with op.batch_alter_table("trips") as batch:
        batch.add_column(sa.Column("ai_guess", sa.String(length=16), nullable=True))
    with op.batch_alter_table("month_close_odometers") as batch:
        batch.add_column(sa.Column("measured_at", sa.DateTime(), nullable=True))
    with op.batch_alter_table("entitlements") as batch:
        batch.add_column(sa.Column("refunded_transaction_id", sa.String(length=64), nullable=True))
        batch.add_column(sa.Column("refunded_until", sa.DateTime(), nullable=True))
    # Refunds already recorded: the refunded transaction is the latest one on a revoked grant.
    op.execute(
        "UPDATE entitlements SET refunded_transaction_id = latest_transaction_id, "
        "refunded_until = expires_at WHERE revoked_at IS NOT NULL AND source = 'storekit'"
    )


def downgrade() -> None:
    with op.batch_alter_table("entitlements") as batch:
        batch.drop_column("refunded_until")
        batch.drop_column("refunded_transaction_id")
    with op.batch_alter_table("month_close_odometers") as batch:
        batch.drop_column("measured_at")
    with op.batch_alter_table("trips") as batch:
        batch.drop_column("ai_guess")
    with op.batch_alter_table("app_settings") as batch:
        batch.drop_column("daily_email_confirm_for")
