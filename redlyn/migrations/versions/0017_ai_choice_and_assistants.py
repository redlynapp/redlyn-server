"""Settings → AI and named assistants.

- ai_choices: one row per person who has answered Settings → AI, with the consent in force and
  their own AI key, encrypted.
- assistants: a named assistant's key (hash only), last used, and its status sharing.
- drive_presence: "a drive is going right now", at most one row a person, no history.
- tracking_pauses: when this person last paused tracking, one row a person, so status doesn't name
  a place the paused phone can't vouch for.

Only adds tables. Nobody has a row in ai_choices yet, so nothing goes to an AI after this upgrade
until the person says yes (App Review guideline 5.1.2(i)).

Revision ID: 0017
Revises: 0016
Create Date: 2026-10-30
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0017"
down_revision: str | None = "0016"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _user_fk_named(table: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        ["user_id"],
        ["users.id"],
        name=op.f(f"fk_{table}_user_id_users"),
        ondelete="CASCADE",
        initially="DEFERRED",
        deferrable=True,
    )


def upgrade() -> None:
    op.create_table(
        "ai_choices",
        sa.Column("user_id", sa.String(length=36), nullable=False),
        sa.Column("choice", sa.String(length=8), nullable=False),
        sa.Column("consented_provider", sa.String(length=8), nullable=True),
        sa.Column("consent_version", sa.String(length=16), nullable=True),
        sa.Column("consented_at", sa.DateTime(), nullable=True),
        sa.Column("key_provider", sa.String(length=8), nullable=True),
        sa.Column("key_ciphertext", sa.Text(), nullable=True),
        sa.Column("key_added_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        _user_fk_named("ai_choices"),
        sa.PrimaryKeyConstraint("user_id", name=op.f("pk_ai_choices")),
    )
    op.create_table(
        "assistants",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("user_id", sa.String(length=36), nullable=False),
        sa.Column("name", sa.String(length=60), nullable=False),
        sa.Column("key_hash", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("last_used_at", sa.DateTime(), nullable=True),
        sa.Column("last_receipt_at", sa.DateTime(), nullable=True),
        sa.Column("status_sharing", sa.Boolean(), nullable=False),
        sa.Column("status_paused", sa.Boolean(), nullable=False),
        sa.Column("status_expires_at", sa.DateTime(), nullable=True),
        _user_fk_named("assistants"),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_assistants")),
        sa.UniqueConstraint("key_hash", name=op.f("uq_assistants_key_hash")),
    )
    op.create_index("ix_assistants_user_id", "assistants", ["user_id"])
    op.create_table(
        "drive_presence",
        sa.Column("user_id", sa.String(length=36), nullable=False),
        sa.Column("seen_at", sa.DateTime(), nullable=False),
        _user_fk_named("drive_presence"),
        sa.PrimaryKeyConstraint("user_id", name=op.f("pk_drive_presence")),
    )
    op.create_table(
        "tracking_pauses",
        sa.Column("user_id", sa.String(length=36), nullable=False),
        sa.Column("paused_at", sa.DateTime(), nullable=False),
        _user_fk_named("tracking_pauses"),
        sa.PrimaryKeyConstraint("user_id", name=op.f("pk_tracking_pauses")),
    )


def downgrade() -> None:
    op.drop_table("tracking_pauses")
    op.drop_table("drive_presence")
    op.drop_index("ix_assistants_user_id", table_name="assistants")
    op.drop_table("assistants")
    op.drop_table("ai_choices")
