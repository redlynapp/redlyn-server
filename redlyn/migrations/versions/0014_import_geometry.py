"""Import geometry: real coordinates and the drive's line, from the export's map URL.

- import_routes: an imported drive's line for the map, an encoded polyline with no times.
- import_held_rows.start_lat, start_lon, end_lat, end_lon, route, route_points: a row held as a
  possible duplicate keeps its geometry for when it's added.
- import_place_spots.lat, lon, radius_m: a spot named in review, from coordinates.

Adds a table and nullable columns; existing rows are untouched.

Revision ID: 0014
Revises: 0013
Create Date: 2026-10-30
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "import_routes",
        sa.Column("trip_id", sa.String(length=36), nullable=False),
        sa.Column("polyline", sa.Text(), nullable=False),
        sa.Column("points", sa.Integer(), nullable=False),
        sa.Column("user_id", sa.String(length=36), nullable=False),
        sa.ForeignKeyConstraint(
            ["trip_id"],
            ["trips.id"],
            name=op.f("fk_import_routes_trip_id_trips"),
            ondelete="CASCADE",
            initially="DEFERRED",
            deferrable=True,
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_import_routes_user_id_users"),
            ondelete="CASCADE",
            initially="DEFERRED",
            deferrable=True,
        ),
        sa.PrimaryKeyConstraint("trip_id", name=op.f("pk_import_routes")),
    )
    with op.batch_alter_table("import_routes", schema=None) as batch_op:
        batch_op.create_index("ix_import_routes_user", ["user_id"], unique=False)

    with op.batch_alter_table("import_held_rows", schema=None) as batch_op:
        batch_op.add_column(sa.Column("start_lat", sa.Float(), nullable=True))
        batch_op.add_column(sa.Column("start_lon", sa.Float(), nullable=True))
        batch_op.add_column(sa.Column("end_lat", sa.Float(), nullable=True))
        batch_op.add_column(sa.Column("end_lon", sa.Float(), nullable=True))
        batch_op.add_column(sa.Column("route", sa.Text(), nullable=True))
        batch_op.add_column(sa.Column("route_points", sa.Integer(), nullable=True))

    with op.batch_alter_table("import_place_spots", schema=None) as batch_op:
        batch_op.add_column(sa.Column("lat", sa.Float(), nullable=True))
        batch_op.add_column(sa.Column("lon", sa.Float(), nullable=True))
        batch_op.add_column(sa.Column("radius_m", sa.Float(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("import_place_spots", schema=None) as batch_op:
        batch_op.drop_column("radius_m")
        batch_op.drop_column("lon")
        batch_op.drop_column("lat")

    with op.batch_alter_table("import_held_rows", schema=None) as batch_op:
        batch_op.drop_column("route_points")
        batch_op.drop_column("route")
        batch_op.drop_column("end_lon")
        batch_op.drop_column("end_lat")
        batch_op.drop_column("start_lon")
        batch_op.drop_column("start_lat")

    with op.batch_alter_table("import_routes", schema=None) as batch_op:
        batch_op.drop_index("ix_import_routes_user")

    op.drop_table("import_routes")
