"""Scanning a stack of gas receipts.

- fuel_fillups.dash_mpg and trip_miles: the car's own numbers for the tank that ran out at the
  fill-up (written on the receipt or read off a dash photo).
- fuel_fillups.document_ids: every photo kept for a fill-up (receipt scans, pump and dash
  photos); existing rows get an empty list.
- fuel_fillups.date_window_from / date_window_to: the days a fill-up falls between when its date
  couldn't be read and the user kept "around ...".
- fuel_fillups.mpg_confirmed: the user says a tank's MPG is right, however far above the car's
  usual (it then counts in the average); existing rows are false.
- fuel_scan_batches and fuel_scan_items: one stack being scanned and its photos, with the
  stack's AI budget, until the user saves it.

Every change adds a table or a nullable (or defaulted) column; existing rows are untouched.
It only touches fuel_fillups and its own two tables.

Revision ID: 0011
Revises: 0010
Create Date: 2026-10-29
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _fk(columns: list[str], target: str, name: str, ondelete: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        columns,
        [target],
        name=op.f(name),
        ondelete=ondelete,
        initially="DEFERRED",
        deferrable=True,
    )


def upgrade() -> None:
    op.create_table(
        "fuel_scan_batches",
        sa.Column("car_id", sa.String(length=36), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("item_count", sa.Integer(), nullable=False),
        sa.Column("ai_cap_micros", sa.Integer(), nullable=False),
        sa.Column("ai_reserved_micros", sa.Integer(), nullable=False),
        sa.Column("ai_spent_micros", sa.Integer(), nullable=False),
        sa.Column("ai_reads", sa.Integer(), nullable=False),
        sa.Column("ai_stop_reason", sa.String(length=32), nullable=True),
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("user_id", sa.String(length=36), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        _fk(["car_id"], "cars.id", "fk_fuel_scan_batches_car_id_cars", "SET NULL"),
        _fk(["user_id"], "users.id", "fk_fuel_scan_batches_user_id_users", "CASCADE"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_fuel_scan_batches")),
    )
    with op.batch_alter_table("fuel_scan_batches", schema=None) as batch_op:
        batch_op.create_index(
            "ix_fuel_scan_batches_user_created", ["user_id", "created_at"], unique=False
        )

    op.create_table(
        "fuel_scan_items",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("batch_id", sa.String(length=36), nullable=False),
        sa.Column("document_id", sa.String(length=36), nullable=True),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("source", sa.String(length=16), nullable=False),
        sa.Column("taken_at", sa.DateTime(), nullable=True),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("reason", sa.String(length=32), nullable=True),
        sa.Column("reading", sa.JSON(), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("read_started_at", sa.DateTime(), nullable=True),
        sa.Column("reserved_micros", sa.Integer(), nullable=False),
        sa.Column("spent_micros", sa.Integer(), nullable=False),
        sa.Column("fillup_id", sa.String(length=36), nullable=True),
        sa.Column("user_id", sa.String(length=36), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        _fk(
            ["batch_id"],
            "fuel_scan_batches.id",
            "fk_fuel_scan_items_batch_id_fuel_scan_batches",
            "CASCADE",
        ),
        _fk(
            ["document_id"],
            "documents.id",
            "fk_fuel_scan_items_document_id_documents",
            "SET NULL",
        ),
        _fk(
            ["fillup_id"],
            "fuel_fillups.id",
            "fk_fuel_scan_items_fillup_id_fuel_fillups",
            "SET NULL",
        ),
        _fk(["user_id"], "users.id", "fk_fuel_scan_items_user_id_users", "CASCADE"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_fuel_scan_items")),
    )
    with op.batch_alter_table("fuel_scan_items", schema=None) as batch_op:
        batch_op.create_index(
            "ix_fuel_scan_items_user_batch", ["user_id", "batch_id", "position"], unique=False
        )

    with op.batch_alter_table("fuel_fillups", schema=None) as batch_op:
        batch_op.add_column(sa.Column("dash_mpg", sa.Float(), nullable=True))
        batch_op.add_column(sa.Column("trip_miles", sa.Float(), nullable=True))
        batch_op.add_column(
            sa.Column("document_ids", sa.JSON(), server_default="[]", nullable=False)
        )
        batch_op.add_column(sa.Column("date_window_from", sa.Date(), nullable=True))
        batch_op.add_column(sa.Column("date_window_to", sa.Date(), nullable=True))
        batch_op.add_column(
            sa.Column("mpg_confirmed", sa.Boolean(), server_default="0", nullable=False)
        )


def downgrade() -> None:
    # The scan tables go first: they point at fuel_fillups, whose columns are dropped after.
    with op.batch_alter_table("fuel_scan_items", schema=None) as batch_op:
        batch_op.drop_index("ix_fuel_scan_items_user_batch")
    op.drop_table("fuel_scan_items")
    with op.batch_alter_table("fuel_scan_batches", schema=None) as batch_op:
        batch_op.drop_index("ix_fuel_scan_batches_user_created")
    op.drop_table("fuel_scan_batches")

    with op.batch_alter_table("fuel_fillups", schema=None) as batch_op:
        batch_op.drop_column("mpg_confirmed")
        batch_op.drop_column("date_window_to")
        batch_op.drop_column("date_window_from")
        batch_op.drop_column("document_ids")
        batch_op.drop_column("trip_miles")
        batch_op.drop_column("dash_mpg")
