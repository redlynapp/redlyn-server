"""Sort the old ones: the drives still waiting for an answer, sorted in
one go only when the person taps it, with one Undo for the whole batch.

Each waiting drive goes through the whole ladder (no AI call: it's a tap, not a bill), then the
default for the rest (engine.backlog_verdict). Anything that looks like business, or that the
person's answers disagree on, keeps asking. So does a commute held for import review, and a drive
still being imported.
"""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from ..core import syncing
from ..core.timestamps import format_utc, utcnow
from ..driving.scrub import unchanged_since
from ..models import ImportBatch, ImportTrip, SortingBatch, Trip
from . import engine
from .engine import RuleBook
from .service import (
    HELD_COMMUTE_REASON,
    _fill_trip_purpose,
    _write_tag,
    load_book,
    split_pairs,
    trip_info,
)

QUIET_FOR = timedelta(hours=1)
"""A drive that ended this recently may still be getting its own sort (AI, the default)."""
UNDO_DAYS = 7
"""How long the last batch can be undone from the app."""
TAG_FIELDS = ("tag", "tag_source", "tag_reason", "confidence")
WIRE = {
    "tag": "tag",
    "tag_source": "tagSource",
    "tag_reason": "tagReason",
    "confidence": "confidence",
}


@dataclass
class Group:
    drives: int = 0
    miles: float = 0.0

    def add(self, trip: Trip) -> None:
        self.drives += 1
        self.miles += trip.miles or 0.0

    def to_json(self) -> dict[str, Any]:
        return {"drives": self.drives, "miles": round(self.miles, 1)}


@dataclass
class Plan:
    """What a tap would do: counts, and the tag each drive would get."""

    total: Group = field(default_factory=Group)
    matched: Group = field(default_factory=Group)
    personal: Group = field(default_factory=Group)
    commute: Group = field(default_factory=Group)
    asking: Group = field(default_factory=Group)
    writes: list[tuple[Trip, engine.Decision, str]] = field(default_factory=list)
    # Which drives were looked at: apply only does what the preview showed.
    token: str = ""

    def to_json(self) -> dict[str, Any]:
        return {
            "token": self.token,
            "total": self.total.to_json(),
            "matched": self.matched.to_json(),
            "personal": self.personal.to_json(),
            "commute": self.commute.to_json(),
            "asking": self.asking.to_json(),
        }


def waiting(db: Session, user_id: str) -> list[Trip]:
    """Drives waiting for an answer that the button may sort: not the person's own "ask me later",
    not just ended, not part of an import still running."""
    importing = (
        select(ImportTrip.trip_id)
        .join(ImportBatch, ImportBatch.id == ImportTrip.batch_id)
        .where(ImportTrip.user_id == user_id, ImportBatch.status.in_(("importing", "sorting")))
    )
    return list(
        db.scalars(
            select(Trip)
            .where(
                Trip.user_id == user_id,
                Trip.deleted_at.is_(None),
                Trip.tag.is_(None),
                Trip.tag_source.is_distinct_from("user"),
                Trip.ended_at <= utcnow() - QUIET_FOR,
                Trip.id.not_in(importing),
            )
            .order_by(Trip.started_at, Trip.id)
        )
    )


def _held_for_review(db: Session, user_id: str) -> set[str]:
    """Imported drives waiting on import review's cards (a commute through a nearby address,
    the legs of a commute with a stop), and ones the person unticked on a commute card."""
    # Imported here, at call time, to keep imports one-way (the importer uses sorting).
    from ..importer import held

    declined = set(
        db.scalars(
            select(ImportTrip.trip_id).where(
                ImportTrip.user_id == user_id, ImportTrip.commute_declined.is_(True)
            )
        )
    )
    return held.compute(db, user_id).ids | declined


def plan(db: Session, user_id: str, book: RuleBook | None = None) -> Plan:
    book = book or load_book(db, user_id)
    trips = waiting(db, user_id)
    pairs = split_pairs(db, user_id, trips)
    on_cards = _held_for_review(db, user_id)
    result = Plan()
    for trip in trips:
        result.total.add(trip)
        held = trip.tag_source == "rule" and trip.tag_reason == HELD_COMMUTE_REASON
        if held or trip.id in on_cards:
            result.asking.add(trip)  # waits on import review's cards
            continue
        unknown_guess = (
            trip.tag_source == "ai" and trip.ai_guess is None and trip.confidence is not None
        )
        verdict, decision = engine.backlog_verdict(
            trip_info(trip), book, pairs.get(trip.id), trip.ai_guess
        )
        if verdict == "asking" or decision is None or decision.tag is None:
            result.asking.add(trip)
            continue
        if verdict == "default" and unknown_guess:
            # A guess under the bar whose tag the server never saw (Apple Intelligence keeps it
            # on the phone): it may be Business, so no default, whatever the AI setting now. A
            # sure place, rule or spot still sorts it.
            result.asking.add(trip)
            continue
        if verdict == "matched":
            result.matched.add(trip)
            result.writes.append((trip, decision, "rule"))
        else:
            (result.commute if decision.tag == "commute" else result.personal).add(trip)
            result.writes.append((trip, decision, "default"))
    # What a tap would write, exactly: apply refuses anything else (an answer deleted on the
    # other phone, an import that finished, a drive answered since).
    digest = hashlib.sha256()
    for trip, decision, source in result.writes:
        digest.update(
            f"{trip.id}|{trip.miles!r}|{decision.tag}|{source}|{decision.reason};".encode()
        )
    result.token = digest.hexdigest()[:32]
    return result


def _fields(trip: Trip) -> dict[str, Any]:
    return {WIRE[name]: getattr(trip, name) for name in TAG_FIELDS}


def _before(trip: Trip) -> dict[str, Any]:
    return {**_fields(trip), "aiGuess": trip.ai_guess}


class Changed(Exception):
    """The waiting drives aren't the ones the preview showed."""


def apply(db: Session, user_id: str, token: str) -> dict[str, Any]:
    """Sort them. The caller holds the write transaction and commits. Nothing is written unless
    it's exactly what the preview with this token would write: look again first."""
    result = plan(db, user_id)
    if token != result.token:
        raise Changed
    forget_old(db, user_id)
    now = utcnow()
    entries = []
    for trip, decision, source in result.writes:
        before = {**_before(trip), "purpose": trip.purpose}
        confidence = None if source == "default" else decision.confidence
        _write_tag(db, trip, decision.tag, source, decision.reason, confidence, now)
        if decision.by == "business_trip":
            _fill_trip_purpose(db, trip, decision, load_book(db, user_id, spots=False), now)
        db.flush()
        entries.append(
            {
                "id": trip.id,
                "before": before,
                "after": _fields(trip),
                "tagClock": (trip.field_clock or {}).get("tag"),
                "purposeAfter": trip.purpose,
            }
        )
    batch = SortingBatch(
        id=str(uuid.uuid4()),
        user_id=user_id,
        created_at=now,
        entries=entries,
        counts=result.to_json(),
    )
    db.add(batch)
    db.flush()
    return batch_json(batch)


def undo(db: Session, user_id: str, batch_id: str) -> dict[str, Any] | None:
    """Put every drive the batch sorted back as it was, unless something changed it since (the
    person answered it, a rule re-sorted it). None if there's no such batch."""
    batch = db.get(SortingBatch, batch_id)
    if batch is None or batch.user_id != user_id:
        return None
    if batch.undone_at is not None:
        return {**batch_json(batch), "undone": 0}
    if batch.created_at < utcnow() - timedelta(days=UNDO_DAYS):
        return {**batch_json(batch), "undone": 0, "expired": True}
    now = utcnow()
    undone = 0
    for entry in batch.entries:
        trip = db.get(Trip, entry["id"])
        if trip is None or trip.user_id != user_id or trip.deleted_at is not None:
            continue
        if not unchanged_since(entry["after"], _fields(trip)):
            continue
        if (trip.field_clock or {}).get("tag") != entry.get("tagClock"):
            continue  # its tag was written again since (even the same tag, by a later sort)
        before = entry["before"]
        _write_tag(
            db,
            trip,
            before["tag"],
            before["tagSource"],
            before.get("tagReason"),
            before["confidence"],
            now,
            guess=before.get("aiGuess") if before["tagSource"] == "ai" else None,
        )
        filled = entry.get("purposeAfter")
        if filled != before.get("purpose") and trip.purpose == filled:
            # The business trip's purpose Apply filled in goes back out with its tag.
            syncing.merge(db, trip, {"purpose": before.get("purpose")}, now)
        undone += 1
    batch.undone_at = now
    db.flush()
    return {**batch_json(batch), "undone": undone}


def forget_old(db: Session, user_id: str | None = None) -> None:
    """Batches past their Undo window go: they hold drives' reasons and purposes. One person's
    before a new batch; everyone's (no `user_id`) in the daily cleanup."""
    old = delete(SortingBatch).where(SortingBatch.created_at < utcnow() - timedelta(days=UNDO_DAYS))
    db.execute(old if user_id is None else old.where(SortingBatch.user_id == user_id))


def last(db: Session, user_id: str) -> SortingBatch | None:
    """The newest batch that can still be undone."""
    return db.scalars(
        select(SortingBatch)
        .where(
            SortingBatch.user_id == user_id,
            SortingBatch.undone_at.is_(None),
            SortingBatch.created_at >= utcnow() - timedelta(days=UNDO_DAYS),
        )
        .order_by(SortingBatch.created_at.desc())
        .limit(1)
    ).first()


def batch_json(batch: SortingBatch) -> dict[str, Any]:
    return {
        "id": batch.id,
        "createdAt": format_utc(batch.created_at),
        "undoneAt": format_utc(batch.undone_at) if batch.undone_at else None,
        "counts": batch.counts,
        "sorted": len(batch.entries),
    }
