"""Imported trips waiting on a review card instead of being tagged by themselves.

- The commute card: a trip the work-hours rule would call a commute, but only through a nearby
  address (a spot), not the saved place's exact address. sorting.service won't tag those.
- The commute-stop card: two imported trips in a row, Home -> stop -> Work or Work -> stop -> Home,
  where the stop is a place with a commute_stop rule and the whole journey touches the work window
  (with grace). Any number of stops work, whenever they occur. The legs are separately measured
  trips, so they keep their own recorded miles; this is not how a live drive splits at a stop.

Nothing is stored: a trip is on a card while it's unanswered, not unticked and still fits. So a
trip answered on the phone, or a place renamed, moves it off by itself. The ordinary route review
leaves these out; a trip unticked on a card (ImportTrip.commute_declined) goes back to it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import ImportTrip, Trip
from ..sorting import engine
from ..sorting.service import load_book, trip_info

CHAIN_GAP = timedelta(minutes=60)
"""The longest stay at a stop that still chains two legs into one journey."""


@dataclass
class Held:
    commute: list[Trip] = field(default_factory=list)
    stops: list[Trip] = field(default_factory=list)
    # trip id -> the stop's place id, for the card's lines
    stop_of: dict[str, str] = field(default_factory=dict)

    @property
    def ids(self) -> set[str]:
        return {t.id for t in self.commute} | {t.id for t in self.stops}


def compute(db: Session, user_id: str, batch_id: str | None = None) -> Held:
    """One batch's cards, or with no batch, every batch's (chains never cross batches)."""
    query = (
        select(Trip, ImportTrip)
        .join(ImportTrip, ImportTrip.trip_id == Trip.id)
        .where(Trip.user_id == user_id, Trip.deleted_at.is_(None))
    )
    if batch_id is not None:
        query = query.where(ImportTrip.batch_id == batch_id)
    rows = db.execute(query).all()
    book = load_book(db, user_id, spots=False)
    result = Held()
    open_ids = {t.id for t, m in rows if t.tag is None and not m.commute_declined}
    for trip, _member in rows:
        if trip.id in open_ids and engine.commute_schedule(trip_info(trip), book) is not None:
            result.commute.append(trip)
    stops = {
        r.place_id for r in book.rules if r.enabled and r.kind == "commute_stop" and r.place_id
    } & book.places.keys()
    if stops:
        batches: dict[str, list[Trip]] = {}
        for trip, member in rows:
            batches.setdefault(member.batch_id, []).append(trip)
        chained: dict[str, Trip] = {}
        for trips in batches.values():
            trips.sort(key=lambda t: (t.started_at, t.ended_at, t.id))
            for first, second in zip(trips, trips[1:], strict=False):
                if not (first.id in open_ids and second.id in open_ids):
                    continue
                stop = first.end_place_id
                if stop not in stops or second.start_place_id != stop:
                    continue
                if not timedelta(0) <= second.started_at - first.ended_at <= CHAIN_GAP:
                    continue
                pair = engine.SplitPair(trip_info(first), trip_info(second))
                if engine.commute_schedule(pair.journey, book) is None:
                    continue
                for leg in (first, second):
                    chained[leg.id] = leg
                    result.stop_of[leg.id] = stop
        result.stops = list(chained.values())
    for group in (result.commute, result.stops):
        group.sort(key=lambda t: (t.started_at, t.id))
    return result
