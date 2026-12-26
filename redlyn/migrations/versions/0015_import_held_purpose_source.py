"""Import: a row held as a possible duplicate keeps its business purpose, where its miles came from
and how many are an estimate, so adding it later gives the same drive as if it had gone straight in.

import_held_rows.purpose, .miles_source, .estimated_miles. Adds three empty columns; existing rows
are untouched.

Revision ID: 0015
Revises: 0014
Create Date: 2026-10-30
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0015"
down_revision: str | None = "0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("import_held_rows", schema=None) as batch_op:
        batch_op.add_column(sa.Column("purpose", sa.String(length=300), nullable=True))
        batch_op.add_column(sa.Column("miles_source", sa.String(length=8), nullable=True))
        batch_op.add_column(sa.Column("estimated_miles", sa.Float(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("import_held_rows", schema=None) as batch_op:
        batch_op.drop_column("estimated_miles")
        batch_op.drop_column("miles_source")
        batch_op.drop_column("purpose")
