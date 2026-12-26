"""Import review: "This is Home" on a spot of nearby addresses.

- import_place_spots: a spot the user attached to one of their places in import review, kept as
  a hash of the street (or name) and area plus a house-number range, so imported trips there
  link to the place.
- import_tag_actions.kind and .place: Undo covers that action as well as cluster tags.

Adds a table and two columns; existing rows are untouched (their kind is "tag").

Revision ID: 0012
Revises: 0011
Create Date: 2026-10-29
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "import_place_spots",
        sa.Column("place_id", sa.String(length=36), nullable=False),
        sa.Column("area_key", sa.String(length=64), nullable=False),
        sa.Column("lo", sa.Integer(), nullable=True),
        sa.Column("hi", sa.Integer(), nullable=True),
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("user_id", sa.String(length=36), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["place_id"],
            ["places.id"],
            name=op.f("fk_import_place_spots_place_id_places"),
            ondelete="CASCADE",
            initially="DEFERRED",
            deferrable=True,
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_import_place_spots_user_id_users"),
            ondelete="CASCADE",
            initially="DEFERRED",
            deferrable=True,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_import_place_spots")),
    )
    with op.batch_alter_table("import_place_spots", schema=None) as batch_op:
        batch_op.create_index(
            "ix_import_place_spots_user_area", ["user_id", "area_key"], unique=False
        )

    with op.batch_alter_table("import_tag_actions", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("kind", sa.String(length=8), server_default="tag", nullable=False)
        )
        batch_op.add_column(sa.Column("place", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("import_tag_actions", schema=None) as batch_op:
        batch_op.drop_column("place")
        batch_op.drop_column("kind")

    with op.batch_alter_table("import_place_spots", schema=None) as batch_op:
        batch_op.drop_index("ix_import_place_spots_user_area")

    op.drop_table("import_place_spots")
