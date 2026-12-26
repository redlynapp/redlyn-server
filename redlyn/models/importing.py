"""Server-only catch-up bookkeeping. Imported drives themselves are normal synced trips."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, Boolean, Float, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, IdMixin, OwnedMixin, TimestampMixin, UtcDateTime, fk


class ImportBatch(IdMixin, OwnedMixin, TimestampMixin, Base):
    __tablename__ = "import_batches"
    __table_args__ = (
        UniqueConstraint("user_id", "sha256"),
        Index("ix_import_batches_user_created", "user_id", "created_at"),
    )

    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    timezone: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    total_rows: Mapped[int] = mapped_column(Integer, nullable=False)
    processed_rows: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    imported: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    duplicates: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # Rows held back as possible duplicates (ImportHeldRow), for the user to add or skip.
    held: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    errors: Mapped[list[dict]] = mapped_column(JSON, default=list, nullable=False)
    column_map: Mapped[dict] = mapped_column(JSON, nullable=False)
    ai_cap_micros: Mapped[int] = mapped_column(Integer, nullable=False)
    ai_reserved_micros: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    ai_spent_micros: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    ai_processed: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    ai_calls: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    ai_stop_reason: Mapped[str | None] = mapped_column(String(32))


class ImportTrip(OwnedMixin, Base):
    __tablename__ = "import_trips"
    __table_args__ = (
        Index("ix_import_trips_user_batch", "user_id", "batch_id"),
        Index("ix_import_trips_user_source", "user_id", "source_key"),
    )

    trip_id: Mapped[str] = mapped_column(
        String(36), fk("trips.id", ondelete="CASCADE"), primary_key=True
    )
    batch_id: Mapped[str] = mapped_column(
        String(36), fk("import_batches.id", ondelete="CASCADE"), nullable=False
    )
    row_number: Mapped[int] = mapped_column(Integer, nullable=False)
    # Imported car labels are hints, never evidence for car suggestions until confirmed.
    car_confirmed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    ai_pending: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # The user said this isn't a commute (unticked on a review card): it goes back to the routes
    # and isn't offered on a card again. Undo clears it.
    commute_declined: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )
    # The CSV row's fingerprint (importer.matching.source_key): the same row in a later export
    # is a duplicate even after this trip was split or edited. None for imports before 0008.
    source_key: Mapped[str | None] = mapped_column(String(64))


class ImportRoute(OwnedMixin, Base):
    """An imported drive's line for the map, from the export's geometry: where it went, with no
    times, so it isn't timed GPS points and never counts as a measured or IRS record. An encoded
    polyline (about 3.4 bytes a point) that stays on the server: the phone fetches it when it
    shows a drive (GET /api/trips/{id}/route). It's gone when its trip is deleted."""

    __tablename__ = "import_routes"
    __table_args__ = (Index("ix_import_routes_user", "user_id"),)

    trip_id: Mapped[str] = mapped_column(
        String(36), fk("trips.id", ondelete="CASCADE"), primary_key=True
    )
    polyline: Mapped[str] = mapped_column(Text, nullable=False)
    points: Mapped[int] = mapped_column(Integer, nullable=False)


class ImportHeldRow(IdMixin, OwnedMixin, TimestampMixin, Base):
    """A CSV row that overlaps a drive Redlyn already has but isn't clearly the same drive.

    It isn't a trip (so it's in no total) until the user chooses Add; Skip keeps it out for
    good, including from later exports (the fingerprint).
    """

    __tablename__ = "import_held_rows"
    __table_args__ = (
        Index("ix_import_held_rows_user_batch", "user_id", "batch_id"),
        Index("ix_import_held_rows_user_source", "user_id", "source_key"),
    )

    batch_id: Mapped[str] = mapped_column(
        String(36), fk("import_batches.id", ondelete="CASCADE"), nullable=False
    )
    row_number: Mapped[int] = mapped_column(Integer, nullable=False)
    source_key: Mapped[str] = mapped_column(String(64), nullable=False)
    started_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False)
    ended_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False)
    miles: Mapped[float] = mapped_column(Float, nullable=False)
    start_address: Mapped[str | None] = mapped_column(String(300))
    end_address: Mapped[str | None] = mapped_column(String(300))
    start_lat: Mapped[float | None] = mapped_column(Float)
    start_lon: Mapped[float | None] = mapped_column(Float)
    end_lat: Mapped[float | None] = mapped_column(Float)
    end_lon: Mapped[float | None] = mapped_column(Float)
    route: Mapped[str | None] = mapped_column(Text)  # the row's line, if it's added as a trip
    route_points: Mapped[int | None] = mapped_column(Integer)
    vehicle: Mapped[str] = mapped_column(String(300), nullable=False)
    classification: Mapped[str] = mapped_column(String(300), nullable=False)
    notes: Mapped[str | None] = mapped_column(Text)
    purpose: Mapped[str | None] = mapped_column(String(300))
    # gps|route|manual, from Redlyn's own spreadsheet; null for anyone else's file
    miles_source: Mapped[str | None] = mapped_column(String(8))
    # The part of its miles the file marks as an estimate, from Redlyn's own spreadsheet
    estimated_miles: Mapped[float | None] = mapped_column(Float)
    # Ids of the saved trips it overlaps (at most three), for the review screen.
    matches: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    status: Mapped[str] = mapped_column(String(8), nullable=False)  # held|added|skipped
    trip_id: Mapped[str | None] = mapped_column(String(36))  # the trip Add made


class ImportTagAction(IdMixin, OwnedMixin, TimestampMixin, Base):
    """What one review action changed, so Undo can put all of it back (POST .../undo):

    - kind "tag": a cluster tag. The trips' answers and the sorting rules the answer taught.
    - kind "place": "This is Home" on a spot. The spot attached to the place, the trips it
      linked and re-sorted, and the place itself when it was made for this.
    """

    __tablename__ = "import_tag_actions"
    __table_args__ = (Index("ix_import_tag_actions_user_batch", "user_id", "batch_id"),)

    batch_id: Mapped[str] = mapped_column(
        String(36), fk("import_batches.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(
        String(8), default="tag", server_default="tag", nullable=False
    )
    # The cluster tagged, or the spot attached (kind "place").
    cluster_id: Mapped[str] = mapped_column(String(36), nullable=False)
    # 1, 2, 3... per batch: which action is newest (several can land in the same second).
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    tag: Mapped[str] = mapped_column(String(16), nullable=False)  # "" for kind "place"
    # {trip id: {"before": {field: value}, "after": {...}, "stamp": the field clock time}}
    trips: Mapped[dict] = mapped_column(JSON, nullable=False)
    # {"created": [rule ids], "changed": {rule id: {"before": {...}, "after": {...}}},
    #  "routeRules": [import route rule ids]}
    rules: Mapped[dict] = mapped_column(JSON, nullable=False)
    route_rule_id: Mapped[str | None] = mapped_column(String(36))
    # kind "place": {"placeId", "spotId" (the ImportPlaceSpot row), "placeIsNew", "placeAfter"}
    place: Mapped[dict | None] = mapped_column(JSON)
    undone_at: Mapped[datetime | None] = mapped_column(UtcDateTime)


class ImportPlaceSpot(IdMixin, OwnedMixin, TimestampMixin, Base):
    """A spot of import endpoints the user said is one of their places ("This is Home"), so
    imported trips there link to it (importer.spots.PlaceMatcher). Like the route rules it keeps
    a hash of the street (or name) and area, and a house-number range, not the address; or, when
    the export had coordinates, a center and a radius."""

    __tablename__ = "import_place_spots"
    __table_args__ = (Index("ix_import_place_spots_user_area", "user_id", "area_key"),)

    place_id: Mapped[str] = mapped_column(
        String(36), fk("places.id", ondelete="CASCADE"), nullable=False
    )
    area_key: Mapped[str] = mapped_column(String(64), nullable=False)
    lo: Mapped[int | None] = mapped_column(Integer)  # None for a named or a coordinates spot
    hi: Mapped[int | None] = mapped_column(Integer)
    # A spot from real coordinates: its center and radius. area_key is then "geo".
    lat: Mapped[float | None] = mapped_column(Float)
    lon: Mapped[float | None] = mapped_column(Float)
    radius_m: Mapped[float | None] = mapped_column(Float)


class ImportRouteRule(IdMixin, OwnedMixin, TimestampMixin, Base):
    """Address-only routes learned by cluster review; saved-place routes use SortingRule.

    Hashes avoid retaining a second copy of trip addresses after a trip is deleted.
    These rules apply to future imports. No invented coordinates or automatic places.
    """

    __tablename__ = "import_route_rules"
    __table_args__ = (Index("ix_import_route_rules_user_route", "user_id", "route_key"),)

    route_key: Mapped[str] = mapped_column(String(64), nullable=False)
    timezone: Mapped[str] = mapped_column(String(64), nullable=False)
    day_kind: Mapped[str] = mapped_column(String(8), nullable=False)
    start_minute: Mapped[int] = mapped_column(Integer, nullable=False)
    end_minute: Mapped[int] = mapped_column(Integer, nullable=False)
    min_miles: Mapped[float] = mapped_column(Float, nullable=False)
    max_miles: Mapped[float] = mapped_column(Float, nullable=False)
    tag: Mapped[str] = mapped_column(String(16), nullable=False)
