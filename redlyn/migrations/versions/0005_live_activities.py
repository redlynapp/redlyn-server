"""Live Activities: device push tokens, activity bindings and durable APNs deliveries.

Revision ID: 0005
Revises: 0004
Create Date: 2026-10-29
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "live_activities",
        sa.Column("device_id", sa.String(length=36), nullable=False),
        sa.Column("trip_id", sa.String(length=36), nullable=False),
        sa.Column("activity_id", sa.String(length=200), nullable=True),
        sa.Column("update_token", sa.String(length=512), nullable=True),
        sa.Column("environment", sa.String(length=16), nullable=False),
        sa.Column("last_timestamp", sa.Integer(), nullable=False),
        sa.Column("last_content_key", sa.String(length=64), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("user_id", sa.String(length=36), nullable=False),
        sa.ForeignKeyConstraint(
            ["device_id"],
            ["devices.id"],
            name=op.f("fk_live_activities_device_id_devices"),
            ondelete="CASCADE",
            initially="DEFERRED",
            deferrable=True,
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_live_activities_user_id_users"),
            ondelete="CASCADE",
            initially="DEFERRED",
            deferrable=True,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_live_activities")),
        sa.UniqueConstraint(
            "user_id",
            "device_id",
            "activity_id",
            name=op.f("uq_live_activities_user_id_device_id_activity_id"),
        ),
        sa.UniqueConstraint(
            "user_id",
            "device_id",
            "trip_id",
            name=op.f("uq_live_activities_user_id_device_id_trip_id"),
        ),
    )
    op.create_table(
        "push_messages",
        sa.Column("activity_id", sa.String(length=36), nullable=False),
        sa.Column("event", sa.String(length=8), nullable=False),
        sa.Column("dedupe_key", sa.String(length=64), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("due_at", sa.DateTime(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("user_id", sa.String(length=36), nullable=False),
        sa.ForeignKeyConstraint(
            ["activity_id"],
            ["live_activities.id"],
            name=op.f("fk_push_messages_activity_id_live_activities"),
            ondelete="CASCADE",
            initially="DEFERRED",
            deferrable=True,
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_push_messages_user_id_users"),
            ondelete="CASCADE",
            initially="DEFERRED",
            deferrable=True,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_push_messages")),
        sa.UniqueConstraint(
            "activity_id",
            "event",
            "dedupe_key",
            name=op.f("uq_push_messages_activity_id_event_dedupe_key"),
        ),
    )
    with op.batch_alter_table("push_messages", schema=None) as batch_op:
        batch_op.create_index(
            "ix_push_messages_user_status_due", ["user_id", "status", "due_at"], unique=False
        )

    with op.batch_alter_table("devices", schema=None) as batch_op:
        batch_op.add_column(sa.Column("push_to_start_token", sa.String(length=512), nullable=True))
        batch_op.add_column(sa.Column("apns_environment", sa.String(length=16), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("push_messages", schema=None) as batch_op:
        batch_op.drop_index("ix_push_messages_user_status_due")

    op.drop_table("push_messages")
    op.drop_table("live_activities")
    with op.batch_alter_table("devices", schema=None) as batch_op:
        batch_op.drop_column("apns_environment")
        batch_op.drop_column("push_to_start_token")
