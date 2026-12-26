"""Catch-up import: imported CSV batches, which trips came from which batch, and the route
rules learned in import review.

Revision ID: 0004
Revises: 0003
Create Date: 2026-10-29
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "import_batches",
        sa.Column("sha256", sa.String(length=64), nullable=False),
        sa.Column("source", sa.String(length=16), nullable=False),
        sa.Column("timezone", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("total_rows", sa.Integer(), nullable=False),
        sa.Column("processed_rows", sa.Integer(), nullable=False),
        sa.Column("imported", sa.Integer(), nullable=False),
        sa.Column("duplicates", sa.Integer(), nullable=False),
        sa.Column("errors", sa.JSON(), nullable=False),
        sa.Column("column_map", sa.JSON(), nullable=False),
        sa.Column("ai_cap_micros", sa.Integer(), nullable=False),
        sa.Column("ai_reserved_micros", sa.Integer(), nullable=False),
        sa.Column("ai_spent_micros", sa.Integer(), nullable=False),
        sa.Column("ai_processed", sa.Integer(), nullable=False),
        sa.Column("ai_calls", sa.Integer(), nullable=False),
        sa.Column("ai_stop_reason", sa.String(length=32), nullable=True),
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("user_id", sa.String(length=36), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_import_batches_user_id_users"),
            ondelete="CASCADE",
            initially="DEFERRED",
            deferrable=True,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_import_batches")),
        sa.UniqueConstraint("user_id", "sha256", name=op.f("uq_import_batches_user_id_sha256")),
    )
    with op.batch_alter_table("import_batches", schema=None) as batch_op:
        batch_op.create_index(
            "ix_import_batches_user_created", ["user_id", "created_at"], unique=False
        )

    op.create_table(
        "import_route_rules",
        sa.Column("route_key", sa.String(length=64), nullable=False),
        sa.Column("timezone", sa.String(length=64), nullable=False),
        sa.Column("day_kind", sa.String(length=8), nullable=False),
        sa.Column("start_minute", sa.Integer(), nullable=False),
        sa.Column("end_minute", sa.Integer(), nullable=False),
        sa.Column("min_miles", sa.Float(), nullable=False),
        sa.Column("max_miles", sa.Float(), nullable=False),
        sa.Column("tag", sa.String(length=16), nullable=False),
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("user_id", sa.String(length=36), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_import_route_rules_user_id_users"),
            ondelete="CASCADE",
            initially="DEFERRED",
            deferrable=True,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_import_route_rules")),
    )
    with op.batch_alter_table("import_route_rules", schema=None) as batch_op:
        batch_op.create_index(
            "ix_import_route_rules_user_route", ["user_id", "route_key"], unique=False
        )

    op.create_table(
        "import_trips",
        sa.Column("trip_id", sa.String(length=36), nullable=False),
        sa.Column("batch_id", sa.String(length=36), nullable=False),
        sa.Column("row_number", sa.Integer(), nullable=False),
        sa.Column("car_confirmed", sa.Boolean(), nullable=False),
        sa.Column("ai_pending", sa.Boolean(), nullable=False),
        sa.Column("user_id", sa.String(length=36), nullable=False),
        sa.ForeignKeyConstraint(
            ["batch_id"],
            ["import_batches.id"],
            name=op.f("fk_import_trips_batch_id_import_batches"),
            ondelete="CASCADE",
            initially="DEFERRED",
            deferrable=True,
        ),
        sa.ForeignKeyConstraint(
            ["trip_id"],
            ["trips.id"],
            name=op.f("fk_import_trips_trip_id_trips"),
            ondelete="CASCADE",
            initially="DEFERRED",
            deferrable=True,
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_import_trips_user_id_users"),
            ondelete="CASCADE",
            initially="DEFERRED",
            deferrable=True,
        ),
        sa.PrimaryKeyConstraint("trip_id", name=op.f("pk_import_trips")),
    )
    with op.batch_alter_table("import_trips", schema=None) as batch_op:
        batch_op.create_index("ix_import_trips_user_batch", ["user_id", "batch_id"], unique=False)


def downgrade() -> None:
    with op.batch_alter_table("import_trips", schema=None) as batch_op:
        batch_op.drop_index("ix_import_trips_user_batch")

    op.drop_table("import_trips")
    with op.batch_alter_table("import_route_rules", schema=None) as batch_op:
        batch_op.drop_index("ix_import_route_rules_user_route")

    op.drop_table("import_route_rules")
    with op.batch_alter_table("import_batches", schema=None) as batch_op:
        batch_op.drop_index("ix_import_batches_user_created")

    op.drop_table("import_batches")
