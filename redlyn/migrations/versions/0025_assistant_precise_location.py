"""Opt-in per-assistant precise live location.

- assistants.precise_location: off by default (server default 0), so existing assistants keep
  coarse-only status sharing unless separately opted in.
- live_locations: strictly one row per user (PK user_id), overwritten in place and deleted
  immediately when tracking pauses or no assistant with active sharing opts in. Zero history.

Revision ID: 0025
Revises: 0024
Create Date: 2026-12-14
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0025"
down_revision: str | None = "0024"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("assistants", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("precise_location", sa.Boolean(), server_default="0", nullable=False)
        )
    op.create_table(
        "live_locations",
        sa.Column("user_id", sa.String(length=36), nullable=False),
        sa.Column("lat", sa.Float(), nullable=False),
        sa.Column("lng", sa.Float(), nullable=False),
        sa.Column("accuracy_m", sa.Float(), nullable=True),
        sa.Column("place_name", sa.String(length=120), nullable=True),
        sa.Column("area", sa.String(length=120), nullable=True),
        sa.Column("captured_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_live_locations_user_id_users"),
            ondelete="CASCADE",
            initially="DEFERRED",
            deferrable=True,
        ),
        sa.PrimaryKeyConstraint("user_id", name=op.f("pk_live_locations")),
    )


def downgrade() -> None:
    op.drop_table("live_locations")
    with op.batch_alter_table("assistants", schema=None) as batch_op:
        batch_op.drop_column("precise_location")
