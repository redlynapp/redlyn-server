"""Import review and the Tesla handoff.

- import_trips.source_key: each imported row's fingerprint, so a later export's copy of a row
  is a duplicate even after its trip was split or edited.
- import_held_rows and import_batches.held: rows that overlap a saved drive without clearly
  being the same one, held for the user to add or skip instead of being added or dropped.
- import_tag_actions: what a cluster tag changed (answers and learned sorting rules), for Undo.
- tesla_accounts.handoff_hash / auth_code: Tesla's sign-in code waits for the device that
  started the link to confirm, instead of linking whoever's Tesla signs in.

Every change adds a table, a column or an index; existing rows are untouched.

Revision ID: 0008
Revises: 0007
Create Date: 2026-10-29
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "import_held_rows",
        sa.Column("batch_id", sa.String(length=36), nullable=False),
        sa.Column("row_number", sa.Integer(), nullable=False),
        sa.Column("source_key", sa.String(length=64), nullable=False),
        sa.Column("started_at", sa.DateTime(), nullable=False),
        sa.Column("ended_at", sa.DateTime(), nullable=False),
        sa.Column("miles", sa.Float(), nullable=False),
        sa.Column("start_address", sa.String(length=300), nullable=True),
        sa.Column("end_address", sa.String(length=300), nullable=True),
        sa.Column("vehicle", sa.String(length=300), nullable=False),
        sa.Column("classification", sa.String(length=300), nullable=False),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("matches", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(length=8), nullable=False),
        sa.Column("trip_id", sa.String(length=36), nullable=True),
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("user_id", sa.String(length=36), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["batch_id"],
            ["import_batches.id"],
            name=op.f("fk_import_held_rows_batch_id_import_batches"),
            ondelete="CASCADE",
            initially="DEFERRED",
            deferrable=True,
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_import_held_rows_user_id_users"),
            ondelete="CASCADE",
            initially="DEFERRED",
            deferrable=True,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_import_held_rows")),
    )
    with op.batch_alter_table("import_held_rows", schema=None) as batch_op:
        batch_op.create_index(
            "ix_import_held_rows_user_batch", ["user_id", "batch_id"], unique=False
        )
        batch_op.create_index(
            "ix_import_held_rows_user_source", ["user_id", "source_key"], unique=False
        )

    op.create_table(
        "import_tag_actions",
        sa.Column("batch_id", sa.String(length=36), nullable=False),
        sa.Column("cluster_id", sa.String(length=36), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("tag", sa.String(length=16), nullable=False),
        sa.Column("trips", sa.JSON(), nullable=False),
        sa.Column("rules", sa.JSON(), nullable=False),
        sa.Column("route_rule_id", sa.String(length=36), nullable=True),
        sa.Column("undone_at", sa.DateTime(), nullable=True),
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("user_id", sa.String(length=36), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["batch_id"],
            ["import_batches.id"],
            name=op.f("fk_import_tag_actions_batch_id_import_batches"),
            ondelete="CASCADE",
            initially="DEFERRED",
            deferrable=True,
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_import_tag_actions_user_id_users"),
            ondelete="CASCADE",
            initially="DEFERRED",
            deferrable=True,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_import_tag_actions")),
    )
    with op.batch_alter_table("import_tag_actions", schema=None) as batch_op:
        batch_op.create_index(
            "ix_import_tag_actions_user_batch", ["user_id", "batch_id"], unique=False
        )

    with op.batch_alter_table("import_batches", schema=None) as batch_op:
        batch_op.add_column(sa.Column("held", sa.Integer(), server_default="0", nullable=False))

    with op.batch_alter_table("import_trips", schema=None) as batch_op:
        batch_op.add_column(sa.Column("source_key", sa.String(length=64), nullable=True))
        batch_op.create_index(
            "ix_import_trips_user_source", ["user_id", "source_key"], unique=False
        )

    with op.batch_alter_table("tesla_accounts", schema=None) as batch_op:
        batch_op.add_column(sa.Column("handoff_hash", sa.String(length=64), nullable=True))
        batch_op.add_column(sa.Column("auth_code", sa.Text(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("tesla_accounts", schema=None) as batch_op:
        batch_op.drop_column("auth_code")
        batch_op.drop_column("handoff_hash")

    with op.batch_alter_table("import_trips", schema=None) as batch_op:
        batch_op.drop_index("ix_import_trips_user_source")
        batch_op.drop_column("source_key")

    with op.batch_alter_table("import_batches", schema=None) as batch_op:
        batch_op.drop_column("held")

    with op.batch_alter_table("import_tag_actions", schema=None) as batch_op:
        batch_op.drop_index("ix_import_tag_actions_user_batch")

    op.drop_table("import_tag_actions")
    with op.batch_alter_table("import_held_rows", schema=None) as batch_op:
        batch_op.drop_index("ix_import_held_rows_user_source")
        batch_op.drop_index("ix_import_held_rows_user_batch")

    op.drop_table("import_held_rows")
