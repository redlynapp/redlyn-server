"""Import review: a trip the user unticked on a commute card stays off the cards.

import_trips.commute_declined. Adds one column; existing rows are untouched (false).

Revision ID: 0013
Revises: 0012
Create Date: 2026-10-30
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("import_trips", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("commute_declined", sa.Boolean(), server_default="0", nullable=False)
        )


def downgrade() -> None:
    with op.batch_alter_table("import_trips", schema=None) as batch_op:
        batch_op.drop_column("commute_declined")
