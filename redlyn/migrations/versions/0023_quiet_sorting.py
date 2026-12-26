"""Quiet sorting: which drives are asked about, business trips, and the backlog's Undo.

- app_settings.ask_about_drives: "unsure" (every drive Redlyn isn't sure of, what it always did),
  "business" (only ones that look like business; the rest are Personal by default) or "never".
  It arrives with a server default of "unsure", so every account keeps asking as before until the
  person picks otherwise. Nothing else moves: no row changes its sync position, since every
  phone already reads a missing field as "unsure".
- sorting_rules.starts_at, ends_at and purpose: for the new rule kind "business_trip" (every
  drive from starts_at until ends_at is Business). Null on every existing rule.
- sorting_batches: one row per tap of "Sort the old ones", so one Undo can put those drives
  back. Server-only, never synced. Starts empty.

Three ADD COLUMNs (no table rebuild, so no row or foreign key is touched) and one new table.
Nothing is re-sorted by the upgrade: old drives change only when the person taps the button.

Revision ID: 0023
Revises: 0022
Create Date: 2026-11-18
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0023"
down_revision: str | None = "0022"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("app_settings", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "ask_about_drives",
                sa.String(length=16),
                server_default="unsure",
                nullable=False,
            )
        )
    with op.batch_alter_table("sorting_rules", schema=None) as batch_op:
        batch_op.add_column(sa.Column("starts_at", sa.DateTime(), nullable=True))
        batch_op.add_column(sa.Column("ends_at", sa.DateTime(), nullable=True))
        batch_op.add_column(sa.Column("purpose", sa.String(length=300), nullable=True))
    op.create_table(
        "sorting_batches",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("user_id", sa.String(length=36), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("undone_at", sa.DateTime(), nullable=True),
        sa.Column("entries", sa.JSON(), nullable=False),
        sa.Column("counts", sa.JSON(), nullable=False),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_sorting_batches_user_id_users"),
            ondelete="CASCADE",
            initially="DEFERRED",
            deferrable=True,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_sorting_batches")),
    )
    with op.batch_alter_table("sorting_batches", schema=None) as batch_op:
        batch_op.create_index(
            "ix_sorting_batches_user_created", ["user_id", "created_at"], unique=False
        )


def downgrade() -> None:
    # Nothing is deleted: the older code matches only route and place rules, so a business trip's
    # row (without its times) matches nothing, and default tags read as machine tags it didn't make.
    with op.batch_alter_table("sorting_batches", schema=None) as batch_op:
        batch_op.drop_index("ix_sorting_batches_user_created")
    op.drop_table("sorting_batches")
    with op.batch_alter_table("sorting_rules", schema=None) as batch_op:
        batch_op.drop_column("purpose")
        batch_op.drop_column("ends_at")
        batch_op.drop_column("starts_at")
    with op.batch_alter_table("app_settings", schema=None) as batch_op:
        batch_op.drop_column("ask_about_drives")
