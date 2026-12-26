"""Tesla link: encrypted OAuth credentials, vehicles, readings and call reservations.

Revision ID: 0006
Revises: 0005
Create Date: 2026-10-29
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "tesla_accounts",
        sa.Column("user_id", sa.String(length=36), nullable=False),
        sa.Column("access_token", sa.Text(), nullable=True),
        sa.Column("refresh_token", sa.Text(), nullable=True),
        sa.Column("expires_at", sa.DateTime(), nullable=True),
        sa.Column("connected_at", sa.DateTime(), nullable=True),
        sa.Column("state_hash", sa.String(length=64), nullable=True),
        sa.Column("verifier", sa.Text(), nullable=True),
        sa.Column("state_expires_at", sa.DateTime(), nullable=True),
        sa.Column("device_id", sa.String(length=36), nullable=True),
        sa.Column("retry_after", sa.DateTime(), nullable=True),
        sa.Column("last_error", sa.String(length=300), nullable=True),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_tesla_accounts_user_id_users"),
            ondelete="CASCADE",
            initially="DEFERRED",
            deferrable=True,
        ),
        sa.PrimaryKeyConstraint("user_id", name=op.f("pk_tesla_accounts")),
    )
    op.create_table(
        "tesla_calls",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("endpoint", sa.String(length=32), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("status_code", sa.Integer(), nullable=True),
        sa.Column("cost_microusd", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.String(length=36), nullable=False),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_tesla_calls_user_id_users"),
            ondelete="CASCADE",
            initially="DEFERRED",
            deferrable=True,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_tesla_calls")),
    )
    with op.batch_alter_table("tesla_calls", schema=None) as batch_op:
        batch_op.create_index(
            "ix_tesla_calls_user_created", ["user_id", "created_at"], unique=False
        )

    op.create_table(
        "tesla_readings",
        sa.Column("car_id", sa.String(length=36), nullable=False),
        sa.Column("read_on", sa.Date(), nullable=False),
        sa.Column("read_at", sa.DateTime(), nullable=False),
        sa.Column("odometer", sa.Float(), nullable=False),
        sa.Column("battery_level", sa.Integer(), nullable=True),
        sa.Column("charging_state", sa.String(length=32), nullable=True),
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("user_id", sa.String(length=36), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("sync_seq", sa.Integer(), nullable=False),
        sa.Column("field_clock", sa.JSON(), nullable=False),
        sa.Column("deleted_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(
            ["car_id"],
            ["cars.id"],
            name=op.f("fk_tesla_readings_car_id_cars"),
            ondelete="CASCADE",
            initially="DEFERRED",
            deferrable=True,
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_tesla_readings_user_id_users"),
            ondelete="CASCADE",
            initially="DEFERRED",
            deferrable=True,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_tesla_readings")),
        sa.UniqueConstraint(
            "user_id", "car_id", "read_on", name=op.f("uq_tesla_readings_user_id_car_id_read_on")
        ),
    )
    with op.batch_alter_table("tesla_readings", schema=None) as batch_op:
        batch_op.create_index("ix_tesla_readings_user_seq", ["user_id", "sync_seq"], unique=False)

    op.create_table(
        "tesla_vehicles",
        sa.Column("vin", sa.String(length=17), nullable=False),
        sa.Column("name", sa.String(length=80), nullable=False),
        sa.Column("car_id", sa.String(length=36), nullable=True),
        sa.Column("state", sa.String(length=32), nullable=False),
        sa.Column("checked_at", sa.DateTime(), nullable=True),
        sa.Column("attempted_on", sa.Date(), nullable=True),
        sa.Column("last_error", sa.String(length=300), nullable=True),
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("user_id", sa.String(length=36), nullable=False),
        sa.ForeignKeyConstraint(
            ["car_id"],
            ["cars.id"],
            name=op.f("fk_tesla_vehicles_car_id_cars"),
            ondelete="SET NULL",
            initially="DEFERRED",
            deferrable=True,
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_tesla_vehicles_user_id_users"),
            ondelete="CASCADE",
            initially="DEFERRED",
            deferrable=True,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_tesla_vehicles")),
        sa.UniqueConstraint("user_id", "vin", name=op.f("uq_tesla_vehicles_user_id_vin")),
    )


def downgrade() -> None:
    op.drop_table("tesla_vehicles")
    with op.batch_alter_table("tesla_readings", schema=None) as batch_op:
        batch_op.drop_index("ix_tesla_readings_user_seq")

    op.drop_table("tesla_readings")
    with op.batch_alter_table("tesla_calls", schema=None) as batch_op:
        batch_op.drop_index("ix_tesla_calls_user_created")

    op.drop_table("tesla_calls")
    op.drop_table("tesla_accounts")
