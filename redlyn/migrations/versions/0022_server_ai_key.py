"""This server's AI key, set from the app by an admin.

- server_ai_key: at most one row. A key an admin saved in Settings → AI, sealed with
  AI_KEY_SECRET, used ahead of the settings file's key; and the newest key check they asked for.

Only adds a table, empty. Until an admin saves a key, the server uses the settings file's key as
before.

Revision ID: 0022
Revises: 0021
Create Date: 2026-11-04
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0022"
down_revision: str | None = "0021"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "server_ai_key",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("provider", sa.String(length=8), nullable=True),
        sa.Column("key_ciphertext", sa.Text(), nullable=True),
        sa.Column("added_at", sa.DateTime(), nullable=True),
        sa.Column("added_by", sa.String(length=36), nullable=True),
        sa.Column("checked_at", sa.DateTime(), nullable=True),
        sa.Column("check_ok", sa.Boolean(), nullable=True),
        sa.ForeignKeyConstraint(
            ["added_by"],
            ["users.id"],
            name=op.f("fk_server_ai_key_added_by_users"),
            ondelete="SET NULL",
            initially="DEFERRED",
            deferrable=True,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_server_ai_key")),
    )


def downgrade() -> None:
    op.drop_table("server_ai_key")
