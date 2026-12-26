"""Conservative, local-only matching. Ambiguous names are never guessed.

Duplicates (docs/API.md, Import): an imported row is
- the same drive, and skipped, when it is a row this account imported before (its fingerprint,
  which survives later edits and splits of the trip it made), or when it shares at least half
  of the shorter drive's time with a trip already saved AND the miles are close. Two apps
  measure one drive several percent apart, so "close" is generous;
- a possible duplicate, held for the user to add or skip, when it overlaps a saved trip at all
  but isn't clearly the same drive. A row is never added on top of a drive Redlyn already has,
  and never dropped silently without strong evidence;
- new otherwise.
"""

from __future__ import annotations

import bisect
import hashlib
import json
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Literal

from ..models import Trip

ABBREVIATIONS = {
    "street": "st",
    "road": "rd",
    "avenue": "ave",
    "boulevard": "blvd",
    "drive": "dr",
    "lane": "ln",
    "court": "ct",
    "place": "pl",
    "north": "n",
    "south": "s",
    "east": "e",
    "west": "w",
}


def normalize(value: str | None) -> str:
    words = re.findall(r"\w+", unicodedata.normalize("NFKC", value or "").casefold())
    return " ".join(ABBREVIATIONS.get(word, word) for word in words)


def unique_names(rows, *attributes: str) -> dict[str, str]:
    matches = defaultdict(set)
    for row in rows:
        for attribute in attributes:
            key = normalize(getattr(row, attribute))
            if key:
                matches[key].add(row.id)
    return {key: next(iter(ids)) for key, ids in matches.items() if len(ids) == 1}


MAKE_NICKNAMES = {"chevy": "chevrolet", "vw": "volkswagen"}
"""Short names for a make that can't mean anything else."""

_BRACKETED = re.compile(r"(?P<main>.*?)\s*\((?P<extra>[^()]*)\)\s*")


def vehicle_words(value: str | None) -> tuple[str, ...]:
    return tuple(MAKE_NICKNAMES.get(word, word) for word in normalize(value).split())


class CarNames:
    """Which saved car an export's vehicle label means, or None. Never a guess:

    - a label equal to one car's name (normalized) is that car, as before;
    - otherwise a label like Everlance's "Chevy Malibu (Chevy)" is read as the car whose name or
      model is the label without its year and make ("Malibu"), when the car's year and make agree
      (Chevy = Chevrolet) and the bracketed part is that car's make or name, or repeats the label.
      Anything else in brackets ("(Rental)", "(Ford)") is no match.

    A label that fits more than one car is no match: the car-fixing review assigns it.
    """

    def __init__(self, cars) -> None:
        cars = list(cars)
        self._exact = unique_names(cars, "name")
        self._cars = [
            (
                car.id,
                vehicle_words(car.name),
                vehicle_words(car.make),
                vehicle_words(car.model),
                str(car.year) if car.year else None,
            )
            for car in cars
        ]
        self._seen: dict[str, str | None] = {}

    def get(self, label: str | None) -> str | None:
        key = normalize(label)
        if not key:
            return None
        if key in self._exact:
            return self._exact[key]
        label = (label or "").strip()
        if label not in self._seen:  # one export repeats a handful of labels thousands of times
            found = {car[0] for car in self._cars if _label_fits(label, car)}
            self._seen[label] = found.pop() if len(found) == 1 else None
        return self._seen[label]


def _label_fits(label: str, car: tuple) -> bool:
    _id, name, make, model, year = car
    bracketed = _BRACKETED.fullmatch(label)
    main = vehicle_words(bracketed["main"] if bracketed else label)
    extra = vehicle_words(bracketed["extra"]) if bracketed else ()
    core = main
    if year and core[:1] == (year,):
        core = core[1:]
    if make and core[: len(make)] == make:
        core = core[len(make) :]
    known = {name, model} - {()}
    if not known & {main, core}:
        return False
    return not extra or extra in (make, name) or set(extra) <= set(main)


def route_key(trip: Trip) -> str | None:
    ends = []
    for end in ("start", "end"):
        place = getattr(trip, f"{end}_place_id")
        address = normalize(getattr(trip, f"{end}_address"))
        if not place and not address:
            return None
        ends.append(f"place:{place}" if place else f"address:{address}")
    return hashlib.sha256(json.dumps(ends).encode()).hexdigest()


def is_loop(trip: Trip) -> bool:
    """Starts and ends at the same place or address. A loop can hide a client visit, so an answer
    on one teaches nothing, and an address rule for one that an earlier version made is ignored."""
    if trip.start_place_id or trip.end_place_id:
        return trip.start_place_id == trip.end_place_id
    start = normalize(trip.start_address)
    return bool(start) and start == normalize(trip.end_address)


def source_key(row) -> str:
    """A fixed fingerprint of one CSV row: the same row in a later export has the same key,
    whatever happened to the trip it made (a split, an edit, a delete)."""
    parts = [
        row.started_at.isoformat(),
        row.ended_at.isoformat(),
        f"{row.miles:.2f}",
        normalize(row.start_address),
        normalize(row.end_address),
    ]
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


STRONG_OVERLAP = 0.5
"""Sharing at least this much of the shorter drive's time is the same drive (one driver can't
make two drives at once)."""


def close_miles(a: float, b: float) -> bool:
    """Two apps never measure one drive quite the same, and short drives differ the most."""
    return abs(a - b) <= max(1.0, max(a, b) * 0.25)


def overlap(a, b) -> float | None:
    """The share of the shorter drive's time the two have in common (0 to 1), or None when
    they don't overlap. Touching ends alone (back-to-back drives) aren't overlap; a drive of no
    length (a minute-rounded export) inside or at the edge of the other is."""
    start = max(a.started_at, b.started_at)
    end = min(a.ended_at, b.ended_at)
    shorter = min(a.ended_at - a.started_at, b.ended_at - b.started_at)
    if shorter <= timedelta(0):
        return 1.0 if start <= end else None
    if end <= start:
        return None
    return (end - start) / shorter


@dataclass(frozen=True)
class Interval:
    started_at: datetime
    ended_at: datetime
    miles: float
    trip_id: str | None = None


@dataclass(frozen=True)
class Verdict:
    kind: Literal["new", "duplicate", "possible"]
    matches: tuple[str, ...] = field(default=())


# Intervals are kept sorted by start, in tiers by length, so a lookup only reads the trips that
# start within one tier's longest drive before the row: a day of 20,000 tiny drives doesn't
# make every row compare against every other.
_TIERS: tuple[timedelta | None, ...] = (
    timedelta(minutes=2),
    timedelta(minutes=20),
    timedelta(hours=2),
    timedelta(hours=8),
    None,
)
MAX_EXAMINED = 2_000
"""Past this many candidates for one row (only possible with made-up data), stop looking and
hold the row as a possible duplicate: holding is always safe."""
MAX_MATCHES = 3


class DedupeIndex:
    def __init__(self) -> None:
        self._starts: list[list[datetime]] = [[] for _ in _TIERS]
        self._items: list[list[Interval]] = [[] for _ in _TIERS]
        self._longest = timedelta(0)

    def add(self, trip) -> None:
        if isinstance(trip, Interval):
            entry = trip
        else:
            entry = Interval(trip.started_at, trip.ended_at, trip.miles, getattr(trip, "id", None))
        length = entry.ended_at - entry.started_at
        tier = next(i for i, limit in enumerate(_TIERS) if limit is None or length <= limit)
        if _TIERS[tier] is None:
            self._longest = max(self._longest, length)
        at = bisect.bisect_right(self._starts[tier], entry.started_at)
        self._starts[tier].insert(at, entry.started_at)
        self._items[tier].insert(at, entry)

    def match(self, row) -> Verdict:
        matches: list[str] = []
        overlapped = False
        examined = 0
        for tier, limit in enumerate(_TIERS):
            reach = self._longest if limit is None else limit
            starts, items = self._starts[tier], self._items[tier]
            lo = bisect.bisect_left(starts, row.started_at - reach)
            hi = bisect.bisect_right(starts, row.ended_at)
            for position in range(lo, hi):
                examined += 1
                if examined > MAX_EXAMINED:
                    return Verdict("possible", tuple(matches))
                saved = items[position]
                share = overlap(row, saved)
                if share is None:
                    continue
                if share >= STRONG_OVERLAP and close_miles(row.miles, saved.miles):
                    return Verdict("duplicate", (saved.trip_id,) if saved.trip_id else ())
                overlapped = True
                if saved.trip_id and len(matches) < MAX_MATCHES:
                    matches.append(saved.trip_id)
        return Verdict("possible", tuple(matches)) if overlapped else Verdict("new")

    def contains(self, row) -> bool:
        """Clearly the same drive as one already here."""
        return self.match(row).kind == "duplicate"
