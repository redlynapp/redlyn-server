"""Know my car: quick specs on each car, and how much went in on a service.

- cars.specs: what the person typed, checked or took out of the car's quick specs (oil grade and
  capacity, filters, wiper lengths, fluids, tires, battery, plugs, fuel), as one JSON object
  (garage/specs.py). Synced both ways. Null until they touch one.
- cars.specs_filled: what their AI filled in, for the car as it was then. Only the server writes
  it, so a fill never overwrites an edit, even one made offline.
- service_records.quantity, unit, product: "6 qt of 5W-30". All optional.
- documents.car_model: for a manual, the year, make and model of the car it was saved for
  ("2014|chevrolet|malibu"), so a manual stops vouching for specs once the car is corrected to
  another year or model. Server-only (not synced); null for every document before this.
- manual_questions.car_identity: the car an answer was for (year, make, model, trim, VIN, fuel),
  so a retry or a phone never takes it as the answer for the car after a correction. Null for
  questions asked before this (shown as they were).

Seven ADD COLUMNs, all nullable with no default: no table rebuild, no row changes,
and nothing for phones to pull again (a missing field reads as empty).

Revision ID: 0024
Revises: 0023
Create Date: 2026-11-18
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0024"
down_revision: str | None = "0023"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("cars", schema=None) as batch_op:
        batch_op.add_column(sa.Column("specs", sa.JSON(), nullable=True))
        batch_op.add_column(sa.Column("specs_filled", sa.JSON(), nullable=True))
    with op.batch_alter_table("service_records", schema=None) as batch_op:
        batch_op.add_column(sa.Column("quantity", sa.Float(), nullable=True))
        batch_op.add_column(sa.Column("unit", sa.String(length=16), nullable=True))
        batch_op.add_column(sa.Column("product", sa.String(length=120), nullable=True))
    with op.batch_alter_table("documents", schema=None) as batch_op:
        batch_op.add_column(sa.Column("car_model", sa.String(length=200), nullable=True))
    with op.batch_alter_table("manual_questions", schema=None) as batch_op:
        batch_op.add_column(sa.Column("car_identity", sa.String(length=400), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("manual_questions", schema=None) as batch_op:
        batch_op.drop_column("car_identity")
    with op.batch_alter_table("documents", schema=None) as batch_op:
        batch_op.drop_column("car_model")
    with op.batch_alter_table("service_records", schema=None) as batch_op:
        batch_op.drop_column("product")
        batch_op.drop_column("unit")
        batch_op.drop_column("quantity")
    with op.batch_alter_table("cars", schema=None) as batch_op:
        batch_op.drop_column("specs_filled")
        batch_op.drop_column("specs")
