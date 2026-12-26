"""Owner-scoped reads for imports and their live trips."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..driving.pushing import not_found
from ..models import ImportBatch, ImportTrip, Place, Trip
from ..trips import queries


def get_batch(db: Session, user_id: str, batch_id: str) -> ImportBatch:
    batch = db.scalar(
        select(ImportBatch).where(ImportBatch.user_id == user_id, ImportBatch.id == batch_id)
    )
    if batch is None:
        raise not_found("That import doesn't exist.")
    return batch


def batch_trips(db: Session, user_id: str, batch_id: str) -> list[Trip]:
    members = select(ImportTrip.trip_id).where(
        ImportTrip.user_id == user_id, ImportTrip.batch_id == batch_id
    )
    return queries.trips(db, [*queries.where(user_id), Trip.id.in_(members)])


def places(db: Session, user_id: str) -> dict[str, Place]:
    return {
        p.id: p
        for p in db.scalars(
            select(Place).where(Place.user_id == user_id, Place.deleted_at.is_(None))
        )
    }
