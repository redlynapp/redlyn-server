"""Declarative base, column types and the mixins every table is built from."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import JSON, DateTime, ForeignKey, Integer, MetaData, String, TypeDecorator
from sqlalchemy.orm import DeclarativeBase, Mapped, declared_attr, mapped_column

from ..core.timestamps import to_utc, utcnow

# Stable constraint names, so Alembic's SQLite batch mode can find and rebuild them later.
NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


def new_id() -> str:
    return str(uuid.uuid4())


class UtcDateTime(TypeDecorator[datetime]):
    """Stores naive UTC (SQLite has no zones) and hands back aware UTC datetimes."""

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect: Any) -> datetime | None:
        if value is None:
            return None
        return to_utc(value).replace(tzinfo=None)

    def process_result_value(self, value: datetime | None, dialect: Any) -> datetime | None:
        if value is None:
            return None
        return value.replace(tzinfo=UTC)


# Enum-like columns (kind, tag, status, source...) are plain strings checked by the API layer,
# not CHECK constraints: adding a value later must not need a table rebuild.
def enum_str(length: int = 16) -> String:
    return String(length)


def fk(target: str, *, ondelete: str) -> ForeignKey:
    """A foreign key checked at commit, not per statement.

    The models have no relationship()s to order inserts, and a sync push may reference a row
    that comes later in the same batch, so rows in one transaction may be added in any order.
    """
    return ForeignKey(target, ondelete=ondelete, deferrable=True, initially="DEFERRED")


class IdMixin:
    """UUID primary key. Phones make the ids for what they create, so a retried write is safe."""

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)


class OwnedMixin:
    """Every user-owned row says whose it is. Deleting a user deletes all of their rows."""

    @declared_attr
    def user_id(cls) -> Mapped[str]:
        return mapped_column(String(36), fk("users.id", ondelete="CASCADE"), nullable=False)


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        UtcDateTime, default=utcnow, onupdate=utcnow, nullable=False
    )


class SyncMixin:
    """Columns the sync protocol needs (see docs/API.md, Sync, and core/syncing.py).

    - sync_seq: the user's change number when this row last changed; pull returns rows above
      the phone's cursor.
    - field_clock: {"field_name": "2026-10-28T21:47:00Z"} for last-writer-wins per field.
    """

    sync_seq: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    field_clock: Mapped[dict[str, str]] = mapped_column(JSON, default=dict, nullable=False)


class SoftDeleteMixin:
    """Deleted rows stay as tombstones so the delete can sync to the phone."""

    deleted_at: Mapped[datetime | None] = mapped_column(UtcDateTime)


class SyncedRecord(IdMixin, OwnedMixin, TimestampMixin, SyncMixin, SoftDeleteMixin):
    """The usual shape of a user's record: id, owner, timestamps, sync columns, tombstone."""
