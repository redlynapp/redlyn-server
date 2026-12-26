"""Suggestions for reviewing a scanned stack: date windows, duplicates and mismatch flags.

Pure functions over plain values, so the rules are easy to test. A client may
run the same rules while the person edits, so a change here is a change to the API (docs/API.md,
"Scanning a stack of receipts").

**Date windows (process of elimination).** A photo whose date couldn't be read gets a window
from what's around it:
1. by odometer: it falls after the newest dated reading with a lower odometer and before the
   oldest dated reading with a higher one (scanned photos and saved fill-ups of the car both
   count);
2. otherwise by the order it was scanned, when the stack's dated photos run in date order (up or
   down): between the nearest dated photos scanned before and after it.
Trip miles alone can't place a fill-up (they restart every tank), so they don't make a window.

**Duplicates.** Two photos of the same fill-up (a receipt and a pump photo) are on the same day
with the same total (to the cent) or the same gallons (to 0.005). A dash photo with no amounts
on the same day as exactly one receipt or pump photo goes with it. A photo that matches a saved
fill-up of the car (or one without a car) the same way is already in Redlyn.

**Mismatches.** The owner's numbers against Redlyn's: an odometer lower than an earlier reading
(or higher than a later one), and a dash MPG more than 15% (and 2 mpg) from what the miles and
gallons work out to: the trip miles over the gallons, or the odometer since the reading just
below it (the previous fill-up, dated or not) over the gallons.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta

TOTAL_MATCH = 0.01
GALLONS_MATCH = 0.005
ODOMETER_SLACK = 1.0
MPG_SHARE = 0.15
MPG_FLOOR = 2.0


@dataclass(frozen=True)
class Entry:
    """One scanned photo, as reviewed so far."""

    id: str
    position: int  # scan order
    day: date | None  # its local date, when known
    kind: str = "receipt"  # receipt | pump_display | dash_display | other
    odometer: float | None = None
    trip_miles: float | None = None
    dash_mpg: float | None = None
    gallons: float | None = None
    total: float | None = None
    is_full_tank: bool = True


@dataclass(frozen=True)
class Known:
    """A fill-up already saved for the car."""

    id: str
    day: date
    odometer: float | None = None
    gallons: float | None = None
    total: float | None = None
    is_full_tank: bool = True


@dataclass(frozen=True)
class Window:
    start: date | None  # None: open on that side
    end: date | None
    basis: str  # odometer | scan_order

    @property
    def middle(self) -> date | None:
        if self.start is None or self.end is None:
            return None
        return self.start + timedelta(days=(self.end - self.start).days // 2)


@dataclass(frozen=True)
class Duplicate:
    item_ids: tuple[str, ...]
    fillup_id: str | None  # a saved fill-up they match
    reason: str  # same_fill | dash_same_day | already_saved


@dataclass(frozen=True)
class Mismatch:
    item_id: str
    kind: str  # odometer_backwards | dash_mpg_far
    message: str
    other_id: str | None = None


@dataclass
class Review:
    order: list[str]
    windows: dict[str, Window] = field(default_factory=dict)
    duplicates: list[Duplicate] = field(default_factory=list)
    mismatches: list[Mismatch] = field(default_factory=list)


def review(entries: Sequence[Entry], known: Sequence[Known] = ()) -> Review:
    windows = date_windows(entries, known)
    return Review(
        order=order(entries, windows),
        windows=windows,
        duplicates=duplicates(entries, known),
        mismatches=mismatches(entries, known),
    )


# --- Order -----------------------------------------------------------------------------------


def order(entries: Sequence[Entry], windows: dict[str, Window] | None = None) -> list[str]:
    """Oldest to newest: dated photos by day (then odometer, then scan order); undated ones at
    the middle of their window ("after Mar 18" just after that day's photos, "before Apr 2"
    just before), or after everything when nothing places them."""
    windows = windows if windows is not None else date_windows(entries)

    def key(entry: Entry) -> tuple:
        day, side = entry.day, 0
        if day is None and entry.id in windows:
            window = windows[entry.id]
            if window.middle is not None:
                day = window.middle
            elif window.start is not None:
                day, side = window.start, 1
            else:
                day, side = window.end, -1
        return (
            day is None,
            day or date.max,
            side,
            entry.odometer if entry.odometer is not None else float("inf"),
            entry.position,
        )

    return [e.id for e in sorted(entries, key=key)]


# --- Date windows ----------------------------------------------------------------------------


def date_windows(entries: Sequence[Entry], known: Sequence[Known] = ()) -> dict[str, Window]:
    out: dict[str, Window] = {}
    anchors = [(e.day, e.odometer) for e in entries if e.day and e.odometer is not None]
    anchors += [(k.day, k.odometer) for k in known if k.odometer is not None]
    direction = _scan_direction(entries)
    for entry in entries:
        if entry.day is not None:
            continue
        window = None
        if entry.odometer is not None:
            window = _by_odometer(entry.odometer, anchors)
        if window is None and direction is not None:
            window = _by_scan_order(entry, entries, direction)
        if window is not None:
            out[entry.id] = window
    return out


def _by_odometer(odometer: float, anchors: list[tuple[date, float]]) -> Window | None:
    lower = [(odo, day) for day, odo in anchors if odo < odometer]
    upper = [(odo, day) for day, odo in anchors if odo > odometer]
    start = max(lower)[1] if lower else None  # the reading just below
    end = min(upper)[1] if upper else None  # the reading just above
    if start is None and end is None:
        return None
    if start is not None and end is not None and start > end:
        return None  # the readings around it disagree with their dates
    return Window(start, end, "odometer")


def _scan_direction(entries: Sequence[Entry]) -> int | None:
    """+1 when the dated photos were scanned oldest first, -1 newest first, None otherwise. A
    stack mostly in order counts (a receipt or two out of place happens)."""
    days = [e.day for e in sorted(entries, key=lambda e: e.position) if e.day is not None]
    steps = [(b - a).days for a, b in zip(days, days[1:], strict=False) if a != b]
    if len(steps) < 1:
        return None
    up = sum(1 for s in steps if s > 0)
    down = len(steps) - up
    if up >= 0.8 * len(steps):
        return 1
    if down >= 0.8 * len(steps):
        return -1
    return None


def _by_scan_order(entry: Entry, entries: Sequence[Entry], direction: int) -> Window | None:
    ordered = sorted(entries, key=lambda e: e.position)
    index = next(i for i, e in enumerate(ordered) if e.id == entry.id)
    before = next((e.day for e in reversed(ordered[:index]) if e.day is not None), None)
    after = next((e.day for e in ordered[index + 1 :] if e.day is not None), None)
    if direction < 0:
        before, after = after, before
    if before is None and after is None:
        return None
    if before is not None and after is not None and before > after:
        return None
    return Window(before, after, "scan_order")


# --- Duplicates ------------------------------------------------------------------------------


def same_fill(a_total, a_gallons, b_total, b_gallons) -> bool:
    if a_total is not None and b_total is not None and abs(a_total - b_total) <= TOTAL_MATCH:
        return True
    return (
        a_gallons is not None
        and b_gallons is not None
        and abs(a_gallons - b_gallons) <= GALLONS_MATCH
    )


def duplicates(entries: Sequence[Entry], known: Sequence[Known] = ()) -> list[Duplicate]:
    parent = {e.id: e.id for e in entries}
    reasons: dict[str, str] = {}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def join(a: str, b: str, reason: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra
            reasons[ra] = reasons.get(ra) or reasons.get(rb) or reason

    dated = [e for e in entries if e.day is not None]
    for i, a in enumerate(dated):
        for b in dated[i + 1 :]:
            if a.day == b.day and same_fill(a.total, a.gallons, b.total, b.gallons):
                join(a.id, b.id, "same_fill")
    # A dash photo (no amounts) goes with the one fill of that day.
    for dash in dated:
        if dash.kind != "dash_display" or dash.total is not None or dash.gallons is not None:
            continue
        fills = [
            e
            for e in dated
            if e.id != dash.id
            and e.day == dash.day
            and (e.total is not None or e.gallons is not None)
        ]
        if len({find(e.id) for e in fills}) == 1:
            join(fills[0].id, dash.id, "dash_same_day")

    groups: dict[str, list[str]] = {}
    for entry in entries:
        groups.setdefault(find(entry.id), []).append(entry.id)

    out: list[Duplicate] = []
    for root, ids in groups.items():
        members = [e for e in entries if e.id in ids]
        match = _saved_match(members, known)
        if len(ids) > 1:
            reason = reasons.get(root, "same_fill")
            out.append(Duplicate(tuple(ids), match, reason))
        elif match is not None:
            out.append(Duplicate(tuple(ids), match, "already_saved"))
    return out


def _saved_match(members: Iterable[Entry], known: Sequence[Known]) -> str | None:
    for entry in members:
        if entry.day is None:
            continue
        for fill in known:
            if fill.day == entry.day and same_fill(
                entry.total, entry.gallons, fill.total, fill.gallons
            ):
                return fill.id
    return None


# --- Mismatches ------------------------------------------------------------------------------


def mismatches(entries: Sequence[Entry], known: Sequence[Known] = ()) -> list[Mismatch]:
    out: list[Mismatch] = []
    readings = [
        (e.day, e.odometer, e.id, e.is_full_tank) for e in entries if e.odometer is not None
    ]
    readings += [(k.day, k.odometer, k.id, k.is_full_tank) for k in known if k.odometer is not None]
    for entry in entries:
        if entry.day is not None and entry.odometer is not None:
            flag = _backwards(entry, readings)
            if flag is not None:
                out.append(flag)
        flag = _dash_mpg(entry, readings)
        if flag is not None:
            out.append(flag)
    return out


def _backwards(entry: Entry, readings) -> Mismatch | None:
    assert entry.day is not None and entry.odometer is not None
    worst = None
    for day, odometer, other_id, _ in readings:
        if other_id == entry.id or day is None or day == entry.day:
            continue
        if (day < entry.day and odometer > entry.odometer + ODOMETER_SLACK) or (
            day > entry.day and odometer < entry.odometer - ODOMETER_SLACK
        ):
            gap = abs((day - entry.day).days)
            if worst is None or gap < worst[0]:
                worst = (gap, day, odometer, other_id)
    if worst is None:
        return None
    _, day, odometer, other_id = worst
    message = (
        f"The odometer goes backwards: {entry.odometer:,.0f} here, "
        f"{odometer:,.0f} on {_short(day)}. Check the date or the odometer."
    )
    return Mismatch(entry.id, "odometer_backwards", message, other_id)


def computed_mpg(entry: Entry, readings) -> tuple[float, float] | None:
    """(miles, mpg) the photo's own numbers work out to, or None."""
    if entry.gallons is None or entry.gallons <= 0:
        return None
    if entry.trip_miles is not None:
        miles = entry.trip_miles
    elif entry.odometer is not None:
        # The previous fill-up is the reading just below this one (an undated photo counts).
        earlier = [r for r in readings if r[2] != entry.id and r[1] < entry.odometer]
        if not earlier:
            return None
        previous = max(earlier, key=lambda r: r[1])
        if not previous[3] or not entry.is_full_tank:
            return None
        miles = entry.odometer - previous[1]
    else:
        return None
    if miles <= 0:
        return None
    return miles, miles / entry.gallons


def _dash_mpg(entry: Entry, readings) -> Mismatch | None:
    if entry.dash_mpg is None:
        return None
    worked = computed_mpg(entry, readings)
    if worked is None:
        return None
    miles, mpg = worked
    if abs(entry.dash_mpg - mpg) <= max(MPG_FLOOR, MPG_SHARE * mpg):
        return None
    message = (
        f"The dash said {entry.dash_mpg:.1f} mpg, but {miles:,.1f} mi on {entry.gallons:.3f} gal "
        f"works out to {mpg:.1f}."
    )
    return Mismatch(entry.id, "dash_mpg_far", message)


def _short(day: date) -> str:
    return f"{day:%b} {day.day}, {day.year}"
