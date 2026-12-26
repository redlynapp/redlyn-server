"""IRS rates in periods within a tax year (the IRS raised the 2026 rate on July 1).

irs_rates.periods: the record's rates as [{"from": "2026-01-01", "to": "2026-06-30",
"mills": 725}, ...], covering the tax year with no gaps. Every existing row (one rate for its
year) becomes one whole-year period at its business_rate_mills, so nothing a user saved changes:
a year with the user's own rate keeps using it until they pick "Use IRS rates" in the app.

Self-contained: the column is added nullable, filled from each row's own year and rate, then
made NOT NULL. Rows aren't given a new sync number; apps read a record without `periods` as one
rate for the whole year.

Revision ID: 0010
Revises: 0009
Create Date: 2026-10-29
"""

import json
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("irs_rates") as batch:
        batch.add_column(sa.Column("periods", sa.JSON(), nullable=True))

    conn = op.get_bind()
    rows = conn.execute(
        sa.text("SELECT id, tax_year, business_rate_mills, field_clock FROM irs_rates")
    )
    for row_id, year, mills, raw_clock in rows.fetchall():
        periods = [{"from": f"{year:04d}-01-01", "to": f"{year:04d}-12-31", "mills": mills}]
        clock = _clock(raw_clock)
        # The periods were last changed when the rate was: an older edit still loses to them.
        if "business_rate_mills" in clock:
            clock["periods"] = clock["business_rate_mills"]
        conn.execute(
            sa.text("UPDATE irs_rates SET periods = :periods, field_clock = :clock WHERE id = :id"),
            {"periods": json.dumps(periods), "clock": json.dumps(clock), "id": row_id},
        )

    with op.batch_alter_table("irs_rates") as batch:
        batch.alter_column("periods", existing_type=sa.JSON(), nullable=False)


def _clock(raw: object) -> dict:
    if isinstance(raw, dict):
        return dict(raw)
    try:
        loaded = json.loads(raw) if isinstance(raw, str | bytes) else None
    except ValueError:
        loaded = None
    return loaded if isinstance(loaded, dict) else {}


def downgrade() -> None:
    # business_rate_mills already holds each record's first period: the one-rate apps' value.
    with op.batch_alter_table("irs_rates") as batch:
        batch.drop_column("periods")
