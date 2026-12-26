"""The sorting rules, as pure functions over plain data (no database, no clock, no AI).

Given a drive, the user's places, work hours, sorting rules and past answers, decide its tag or
say it can't. Order, highest first (docs/API.md section 6):

1. **A business trip** (rule kind "business_trip") covering the drive's start: Business.
2. **The user's own rules**, route and place, ranked as below. A user place rule on Home or Work
   waits until after the commute, or one "Home = Personal" rule would swallow every commute.
3. **Commute.** Home <-> work on a work day, overlapping the work window widened by graceMinutes
   on both sides (work hours 08:00-15:00 with 45 minutes of grace = 07:15-15:45). A known stop on
   a commute (rule kind "commute_stop", set up by the user, or learned by an older build) doesn't
   change that: the drive is split at the stop and both parts are Commute, however far off the way
   the stop is. Then the user's place rules on Home or Work.
4. **Spot history.** The user's own answers at the drive's spot (its end, or its start when it
   ends at Home or Work), saved or not: sure at 3 or more answers, 90% on one side of the asking
   line (Business or not), the newest on that side too.
5. **Learned rules.** A route rule before a place rule; a rule with day or time limits before one
   without; then the more confident; then by id. Learned rules grow more confident each time the
   user gives the same answer (learned_confidence). If the best learned rules disagree, the drive
   is asked about. A spot verdict that isn't Business gives way to a sure learned Business rule.
6. Nothing sure: the phone's calendar match (calendar_may_tag), then AI if it is on, then the
   default when the user asked not to be asked (default_decision), then the user.

A decision below the user's confidence bar (settings.askBelowConfidence) keeps `tag` None and
carries the guess, so the ask card can still say what Redlyn thinks.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal

from ..driving.units import (
    WEEKDAYS,
    WEEKEND_MASK,
    WORK_WEEK_MASK,
    distance_m,
    format_hhmm,
    weekday_bit,
    zone,
)

Tag = Literal["business", "commute", "personal"]

COMMUTE_CONFIDENCE = 0.99
USER_RULE_CONFIDENCE = 0.99
COMMUTE_STOP_CONFIDENCE = 0.95
CONFLICT_CONFIDENCE = 0.5
LEARNED_CAP = 0.98

SPOT_RADIUS_M = 150.0
"""Two drives end at the same unsaved spot when their points are this close (a place's own circle
is what counts when both are linked to saved places)."""
HUB_NEAR_M = 400.0
"""Spot history never calls an unsaved spot this close to Home or a place they work (parking down
the street) Personal or Commute: every errand's drive back would teach it that. Business answers
there still count (a client a block from work)."""
SPOT_MIN_ANSWERS = 3
SPOT_WINDOW = 20
"""Spot history reads the newest this many answers at a spot, so it follows what they do now."""
BUSINESS_TRIP_CONFIDENCE = 1.0
SPOT_REASON = "You've called drives here "
"""How spot history's tagReason begins (spot_verdict)."""

BUSINESS_WORDS = (
    "home depot",
    "lowe's",
    "lowe\u2019s",
    "lowes",
    "harbor freight",
    "ace hardware",
    "menards",
)
"""Stores whose drives look like business (a trade's supply runs): the default never takes them."""

ASK_MODES = ("unsure", "business", "never")
"""settings.askAboutDrives: ask about every unsure drive (as before), only ones that look like
business, or none. With either of the last two, an unsure drive is tagged by default."""

STOP_MIN_SECONDS = 120
"""A visit to a known stop counts when the car is inside it this long (a drive-by doesn't)."""

TAG_WORDS = {"business": "Business", "commute": "Commute", "personal": "Personal"}


# --- Inputs -------------------------------------------------------------------------------------


@dataclass(frozen=True)
class PlaceInfo:
    id: str
    name: str
    kind: str  # home|work|client|store|other
    lat: float
    lon: float
    radius_m: float


@dataclass(frozen=True)
class ScheduleInfo:
    id: str
    place_id: str | None  # None = any place of kind "work"
    weekday_mask: int
    start_minute: int
    end_minute: int  # at or before start_minute = the shift ends the next day
    timezone: str
    grace_minutes: int
    label: str | None = None


@dataclass(frozen=True)
class RuleInfo:
    id: str
    kind: str  # route|place|commute_stop|business_trip
    tag: str
    source: str  # learned|user
    start_place_id: str | None = None
    end_place_id: str | None = None
    place_id: str | None = None
    both_directions: bool = False
    weekday_mask: int | None = None
    start_minute: int | None = None
    end_minute: int | None = None
    times_seen: int = 0
    enabled: bool = True
    # business_trip: from starts_at until ends_at (None = until it's turned off), aware UTC.
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    purpose: str | None = None


@dataclass(frozen=True)
class TripInfo:
    id: str
    started_at: datetime  # aware UTC
    ended_at: datetime
    start_place_id: str | None
    end_place_id: str | None
    miles: float = 0.0
    car_id: str | None = None
    start_lat: float | None = None
    start_lon: float | None = None
    end_lat: float | None = None
    end_lon: float | None = None
    start_address: str | None = None
    end_address: str | None = None


@dataclass(frozen=True)
class Spot:
    """Where a drive went: a saved place, or a point (or both, a point inside a place)."""

    place_id: str | None
    lat: float | None
    lon: float | None


@dataclass(frozen=True)
class SpotAnswer:
    """One of the user's own answers, at the spot of the drive it was given for."""

    trip_id: str
    started_at: datetime
    tag: str
    spot: Spot


@dataclass(frozen=True)
class PointInfo:
    ts: datetime
    lat: float
    lon: float


@dataclass(frozen=True)
class RuleBook:
    """Everything the rules need about one user."""

    places: dict[str, PlaceInfo]
    schedules: tuple[ScheduleInfo, ...]
    rules: tuple[RuleInfo, ...]
    timezone: str = "UTC"  # the user's zone, for rule time windows and day names
    ask_below: float = 0.8
    # The user's own answers at their drives' spots (spot_answer), for spot history.
    answers: tuple[SpotAnswer, ...] = ()
    ask_mode: str = "unsure"  # settings.askAboutDrives


@dataclass(frozen=True)
class SplitPair:
    """A trip that was split at a stop: the part before and the part after."""

    first: TripInfo
    second: TripInfo

    @property
    def stop_place_id(self) -> str | None:
        if self.first.end_place_id and self.first.end_place_id == self.second.start_place_id:
            return self.first.end_place_id
        return self.first.end_place_id or self.second.start_place_id

    @property
    def journey(self) -> TripInfo:
        """The whole drive, as if it hadn't been split."""
        return TripInfo(
            id=self.first.id,
            started_at=self.first.started_at,
            ended_at=self.second.ended_at,
            start_place_id=self.first.start_place_id,
            end_place_id=self.second.end_place_id,
            miles=self.first.miles + self.second.miles,
            car_id=self.first.car_id,
            start_lat=self.first.start_lat,
            start_lon=self.first.start_lon,
            end_lat=self.second.end_lat,
            end_lon=self.second.end_lon,
            start_address=self.first.start_address,
            end_address=self.second.end_address,
        )


# --- Output -------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Decision:
    guess: str  # the tag the rules point to
    confidence: float
    reason: str
    by: Literal["business_trip", "commute", "commute_stop", "rule", "conflict", "spot", "default"]
    rule_id: str | None = None  # the sortingRule used, if any
    tag: str | None = None  # = guess when confident enough, else None (ask the user)

    def against(self, ask_below: float) -> Decision:
        confident = self.by == "default" or (self.by != "conflict" and self.confidence >= ask_below)
        return Decision(
            guess=self.guess,
            confidence=self.confidence,
            reason=self.reason,
            by=self.by,
            rule_id=self.rule_id,
            tag=self.guess if confident else None,
        )


@dataclass(frozen=True)
class StopPlan:
    """Split a commute at a known stop: cut at `at`, carry on from `resume_at`."""

    rule_id: str
    stop_place_id: str
    at: datetime
    resume_at: datetime


# --- Confidence ---------------------------------------------------------------------------------


def learned_confidence(times_seen: int) -> float:
    """How sure a learned rule is after the user gave the same answer `times_seen` times.

    1 -> 0.70 (still asks at the default bar of 0.8), 2 -> 0.82, 3 -> 0.89, 5 -> 0.96, max 0.98.
    """
    if times_seen <= 0:
        return 0.0
    return round(min(LEARNED_CAP, 1 - 0.5 * 0.6**times_seen), 4)


def rule_confidence(rule: RuleInfo) -> float:
    if rule.source == "user":
        return USER_RULE_CONFIDENCE
    if rule.kind == "commute_stop":
        return COMMUTE_STOP_CONFIDENCE
    return learned_confidence(rule.times_seen)


# --- The decision -------------------------------------------------------------------------------


def decide(
    trip: TripInfo, book: RuleBook, pair: SplitPair | None = None, *, spots: bool = True
) -> Decision | None:
    """The rules' answer for a trip, judged against the user's bar; None if no rule applies.

    spots=False leaves spot history out: when recent drives are sorted again, a drive still
    waiting for an answer isn't taken by it (only its first sort or the backlog button can)."""
    decision = _decide(trip, book, pair, spots)
    return decision.against(book.ask_below) if decision else None


def _decide(
    trip: TripInfo, book: RuleBook, pair: SplitPair | None, spots: bool = True
) -> Decision | None:
    business_trip = business_trip_for(trip, book)
    if business_trip is not None:
        return Decision(
            guess="business",
            confidence=BUSINESS_TRIP_CONFIDENCE,
            reason=business_trip_reason(business_trip),
            by="business_trip",
            rule_id=business_trip.id,
        )
    own = _match_rules(trip, book, lambda r: r.source == "user" and not _on_home_or_work(r, book))
    if own is not None:
        return own
    if pair is not None:
        leg = _commute_stop_leg(pair, book)
        if leg is not None:
            return leg
    schedule = commute_schedule(trip, book)
    if schedule is not None:
        start, end = book.places[trip.start_place_id], book.places[trip.end_place_id]  # type: ignore[index]
        return Decision(
            guess="commute",
            confidence=COMMUTE_CONFIDENCE,
            reason=f"{start.name} → {end.name} on a work day inside your work hours.",
            by="commute",
        )
    own_hub = _match_rules(trip, book, lambda r: r.source == "user")
    if own_hub is not None:
        return own_hub
    learned = _match_rules(trip, book, lambda r: r.source != "user")
    spot = spot_verdict(trip, book) if spots else None
    if spot is None:
        return learned
    if (
        spot.guess != "business"
        and learned is not None
        and learned.by == "rule"
        and learned.guess == "business"
        and learned.confidence >= book.ask_below
    ):
        return learned  # a narrower, sure Business answer: never lose business miles to a spot
    return spot


def commute_schedule(trip: TripInfo, book: RuleBook) -> ScheduleInfo | None:
    """The work schedule that makes this trip a commute, if any."""
    start = book.places.get(trip.start_place_id or "")
    end = book.places.get(trip.end_place_id or "")
    if start is None or end is None:
        return None
    for schedule in sorted(book.schedules, key=lambda s: s.id):
        home_to_work = start.kind == "home" and _is_work(end, schedule)
        work_to_home = _is_work(start, schedule) and end.kind == "home"
        if (home_to_work or work_to_home) and in_work_window(trip, schedule):
            return schedule
    return None


def in_work_window(trip: TripInfo, schedule: ScheduleInfo) -> bool:
    """Whether the drive overlaps a work window (plus grace on both sides) on a work day."""
    return any(
        trip.started_at <= window_end and trip.ended_at >= window_start
        for window_start, window_end in work_windows(schedule, trip.started_at, trip.ended_at)
    )


MAX_WINDOW_DAYS = 10
"""Work windows are looked at for at most this many days (a trip is at most seven), so a broken
span can't make sorting walk years of days."""


def work_windows(
    schedule: ScheduleInfo, start: datetime, end: datetime
) -> Iterator[tuple[datetime, datetime]]:
    """The schedule's windows (UTC, grace included) on the local days around start..end, made
    one at a time and for no more than MAX_WINDOW_DAYS days."""
    tz = zone(schedule.timezone)
    grace = timedelta(minutes=schedule.grace_minutes)
    # A window can end two local days after it opens: an overnight shift closes the next day,
    # and up to 6 hours of grace can carry that past midnight again. So look back two days.
    first_day = start.astimezone(tz).date() - timedelta(days=2)
    last_day = min(
        end.astimezone(tz).date() + timedelta(days=1), first_day + timedelta(days=MAX_WINDOW_DAYS)
    )
    day = first_day
    while day <= last_day:
        if schedule.weekday_mask & weekday_bit(day.weekday()):
            opens = _local(day, schedule.start_minute, tz)
            closes_day = day if schedule.end_minute > schedule.start_minute else day + _ONE_DAY
            closes = _local(closes_day, schedule.end_minute, tz)
            yield (opens - grace, closes + grace)
        day += _ONE_DAY


_ONE_DAY = timedelta(days=1)


def _local(day: date, minute: int, tz) -> datetime:
    """A local wall-clock time as an aware UTC datetime (DST handled by the zone)."""
    return datetime.combine(day, time(minute // 60, minute % 60), tzinfo=tz).astimezone(UTC)


def _is_work(place: PlaceInfo, schedule: ScheduleInfo) -> bool:
    if schedule.place_id is not None:
        return place.id == schedule.place_id
    return place.kind == "work"


def _match_rules(trip: TripInfo, book: RuleBook, which=lambda rule: True) -> Decision | None:
    matches = [r for r in book.rules if which(r) and rule_matches(r, trip, book)]
    if not matches:
        return None
    matches.sort(key=_precedence)
    best = matches[0]
    # A rule only outranks a disagreeing one by being the user's, a route, or more specific.
    # Rules equal on all three that disagree are conflicting answers: ask.
    disagreeing = [
        r for r in matches[1:] if _precedence(r)[:3] == _precedence(best)[:3] and r.tag != best.tag
    ]
    if disagreeing:
        return Decision(
            guess=best.tag,
            confidence=min(rule_confidence(best), CONFLICT_CONFIDENCE),
            reason=f"Your answers for {_route_words(best, book)} don't agree yet, so Redlyn asks.",
            by="conflict",
            rule_id=best.id,
        )
    return Decision(
        guess=best.tag,
        confidence=rule_confidence(best),
        reason=rule_reason(best, book),
        by="rule",
        rule_id=best.id,
    )


def _precedence(rule: RuleInfo) -> tuple:
    specific = (rule.weekday_mask is not None) + (rule.start_minute is not None)
    return (
        0 if rule.source == "user" else 1,
        0 if rule.kind == "route" else 1,
        -specific,
        -rule_confidence(rule),
        -rule.times_seen,
        rule.id,
    )


def is_learned_loop(rule: RuleInfo) -> bool:
    """A learned route that starts and ends at the same place. A loop can hide a client visit, so
    an answer on one teaches nothing, and one an earlier version learned no longer counts. A rule
    the user made for a loop is theirs, and still does."""
    return (
        rule.kind == "route"
        and rule.source == "learned"
        and rule.start_place_id is not None
        and rule.start_place_id == rule.end_place_id
    )


def rule_matches(rule: RuleInfo, trip: TripInfo, book: RuleBook) -> bool:
    """Whether a route or place rule covers this trip (commute_stop rules work differently)."""
    if not rule.enabled or rule.kind not in ("route", "place") or is_learned_loop(rule):
        return False
    if not _in_days_and_hours(rule, trip.started_at, book.timezone):
        return False
    start, end = trip.start_place_id, trip.end_place_id
    if rule.kind == "route":
        if rule.start_place_id not in book.places or rule.end_place_id not in book.places:
            return False
        forward = (start, end) == (rule.start_place_id, rule.end_place_id)
        backward = rule.both_directions and (end, start) == (rule.start_place_id, rule.end_place_id)
        return forward or backward
    return rule.place_id in book.places and rule.place_id in (start, end)


def _in_days_and_hours(rule: RuleInfo, started_at: datetime, timezone: str) -> bool:
    local = started_at.astimezone(zone(timezone))
    if rule.weekday_mask is not None and not rule.weekday_mask & weekday_bit(local.weekday()):
        return False
    if rule.start_minute is None or rule.end_minute is None:
        return True
    return in_minute_window(local.hour * 60 + local.minute, rule.start_minute, rule.end_minute)


def in_minute_window(minute: int, start: int, end: int) -> bool:
    """Inclusive; a window whose end is before its start runs past midnight."""
    if start <= end:
        return start <= minute <= end
    return minute >= start or minute <= end


# --- Known stops on a commute -------------------------------------------------------------------


def _commute_stop_leg(pair: SplitPair, book: RuleBook) -> Decision | None:
    """Tag one part of a commute that was split at a known stop: Commute, like the other part.

    The whole drive counts, however far off the way the stop is. The rule's own tag isn't read:
    older rules still carry "personal" from when the extra miles were split off.
    """
    rule = commute_stop_rule_for(pair, book)
    if rule is None:
        return None
    journey = pair.journey
    origin = book.places[journey.start_place_id]  # type: ignore[index]
    destination = book.places[journey.end_place_id]  # type: ignore[index]
    stop = book.places[rule.place_id]  # type: ignore[index]
    return Decision(
        guess="commute",
        confidence=1.0 if rule.source == "user" else COMMUTE_STOP_CONFIDENCE,
        reason=f"{origin.name} → {destination.name} commute with your stop at {stop.name}.",
        by="commute_stop",
        rule_id=rule.id,
    )


def commute_stop_rule_for(pair: SplitPair, book: RuleBook) -> RuleInfo | None:
    """The commute_stop rule that covers a split commute, if any: the user's own first."""
    stop_id = pair.stop_place_id
    if stop_id is None or stop_id not in book.places:
        return None
    if commute_schedule(pair.journey, book) is None:
        return None
    found = [
        r
        for r in book.rules
        if r.enabled
        and r.kind == "commute_stop"
        and r.place_id == stop_id
        and _in_days_and_hours(r, pair.first.started_at, book.timezone)
    ]
    return min(found, key=_stop_rule_order, default=None)


def _stop_rule_order(rule: RuleInfo) -> tuple[bool, str]:
    return (rule.source != "user", rule.id)


def plan_commute_stop(
    trip: TripInfo, book: RuleBook, points: Sequence[PointInfo]
) -> StopPlan | None:
    """For a whole commute that passed through a known stop, where to split it."""
    if commute_schedule(trip, book) is None:
        return None
    candidates = [
        rule
        for rule in book.rules
        if rule.enabled
        and rule.kind == "commute_stop"
        and rule.place_id in book.places
        and rule.place_id not in (trip.start_place_id, trip.end_place_id)
        and _in_days_and_hours(rule, trip.started_at, book.timezone)
    ]
    ordered = sorted(points, key=lambda p: p.ts)
    for rule in sorted(candidates, key=_stop_rule_order):
        stop = book.places[rule.place_id]  # type: ignore[index]
        visit = longest_visit(ordered, stop)
        if visit is None:
            continue
        arrived, left = visit
        if not (trip.started_at < arrived < left < trip.ended_at):
            continue
        if (left - arrived).total_seconds() < STOP_MIN_SECONDS:
            continue
        return StopPlan(rule_id=rule.id, stop_place_id=stop.id, at=arrived, resume_at=left)
    return None


def longest_visit(
    points: Sequence[PointInfo], place: PlaceInfo
) -> tuple[datetime, datetime] | None:
    """The longest run of consecutive points inside a place: (first time in, last time in)."""
    best: tuple[datetime, datetime] | None = None
    run_start: datetime | None = None
    run_end: datetime | None = None
    for point in points:
        if distance_m(point.lat, point.lon, place.lat, place.lon) <= place.radius_m:
            run_start = run_start or point.ts
            run_end = point.ts
            continue
        best = _longer(best, run_start, run_end)
        run_start = run_end = None
    return _longer(best, run_start, run_end)


def _longer(best, start, end):
    if start is None or end is None:
        return best
    if best is None or (end - start) > (best[1] - best[0]):
        return (start, end)
    return best


def _days_ok(rule: RuleInfo, started_at: datetime, timezone: str) -> bool:
    if rule.weekday_mask is None:
        return True
    local = started_at.astimezone(zone(timezone))
    return bool(rule.weekday_mask & weekday_bit(local.weekday()))


# --- Business trips -----------------------------------------------------------------------------


def business_trip_for(trip: TripInfo, book: RuleBook) -> RuleInfo | None:
    """The business trip covering this drive's start, if any: the newest one when several do."""
    found = [
        rule
        for rule in book.rules
        if rule.enabled
        and rule.kind == "business_trip"
        and rule.starts_at is not None
        and rule.starts_at <= trip.started_at
        and (rule.ends_at is None or trip.started_at < rule.ends_at)
    ]
    return max(found, key=lambda rule: (rule.starts_at, rule.id), default=None)


def business_trip_reason(rule: RuleInfo) -> str:
    purpose = (rule.purpose or "").strip()
    return f"On your business trip: {purpose}." if purpose else "On your business trip."


# --- Home and Work ------------------------------------------------------------------------------


def is_hub(place_id: str | None, book: RuleBook) -> bool:
    """Home, or a place the user works at: where most drives start or end, so it says nothing
    about what a drive was for."""
    place = book.places.get(place_id or "")
    if place is None:
        return False
    if place.kind in ("home", "work"):
        return True
    return any(schedule.place_id == place.id for schedule in book.schedules)


def _on_home_or_work(rule: RuleInfo, book: RuleBook) -> bool:
    return rule.kind == "place" and is_hub(rule.place_id, book)


def touches_client(trip: TripInfo, book: RuleBook) -> bool:
    return any(
        (place := book.places.get(place_id or "")) is not None and place.kind == "client"
        for place_id in (trip.start_place_id, trip.end_place_id)
    )


# --- Spot history -------------------------------------------------------------------------------


def _end_spot(trip: TripInfo, which: str, book: RuleBook) -> Spot | None:
    place_id = getattr(trip, f"{which}_place_id")
    place = book.places.get(place_id or "")
    lat, lon = getattr(trip, f"{which}_lat"), getattr(trip, f"{which}_lon")
    if lat is None or lon is None:
        lat, lon = (place.lat, place.lon) if place is not None else (None, None)
    if place is None and lat is None:
        return None
    return Spot(place.id if place is not None else None, lat, lon)


def same_spot(a: Spot, b: Spot) -> bool:
    """Both linked to one saved place, or (when either isn't linked) within SPOT_RADIUS_M."""
    if a.place_id is not None and b.place_id is not None:
        return a.place_id == b.place_id
    if a.lat is None or a.lon is None or b.lat is None or b.lon is None:
        return False
    return distance_m(a.lat, a.lon, b.lat, b.lon) <= SPOT_RADIUS_M


def _within_radius(a: Spot, b: Spot) -> bool:
    if a.lat is None or a.lon is None or b.lat is None or b.lon is None:
        return False
    return distance_m(a.lat, a.lon, b.lat, b.lon) <= SPOT_RADIUS_M


def _near_hub(spot: Spot, book: RuleBook) -> bool:
    """An unsaved point within HUB_NEAR_M of Home or a place they work."""
    if spot.place_id is not None or spot.lat is None or spot.lon is None:
        return False
    return any(
        is_hub(place.id, book)
        and distance_m(spot.lat, spot.lon, place.lat, place.lon) <= HUB_NEAR_M
        for place in book.places.values()
    )


def spot_of(trip: TripInfo, book: RuleBook) -> Spot | None:
    """Where this drive went: its end, or its start when it ends at Home or Work. A loop (both ends
    at one spot), a Home <-> Work drive, or a drive with no known end has no spot."""
    start, end = _end_spot(trip, "start", book), _end_spot(trip, "end", book)
    if end is None:
        return None
    if start is not None and (same_spot(start, end) or _within_radius(start, end)):
        # A loop (both ends at one place, or within SPOT_RADIUS_M of each other even when two
        # saved places are linked) can hide a client visit: it never teaches, and isn't sorted
        # by spot history.
        return None
    if not is_hub(end.place_id, book):
        return end
    if start is not None and not is_hub(start.place_id, book):
        return start
    return None


def spot_answer(trip: TripInfo, tag: str | None, book: RuleBook) -> SpotAnswer | None:
    """The user's answer for one drive, as spot history counts it (None: it doesn't count)."""
    if tag not in TAG_WORDS:
        return None
    spot = spot_of(trip, book)
    if spot is None:
        return None
    return SpotAnswer(trip.id, trip.started_at, tag, spot)


def answers_at(trip: TripInfo, book: RuleBook, limit: int | None = SPOT_WINDOW) -> list[SpotAnswer]:
    """The user's newest answers (`limit` at most; None: all) at this drive's spot, newest
    first."""
    spot = spot_of(trip, book)
    if spot is None:
        return []
    found = [
        a for a in _nearby_answers(book, spot) if a.trip_id != trip.id and same_spot(a.spot, spot)
    ]
    found.sort(key=lambda a: (a.started_at, a.trip_id), reverse=True)
    return found if limit is None else found[:limit]


_CELL = 100  # grid cells of 0.01 degree: wider than SPOT_RADIUS_M away from the poles


def _cell(lat: float, lon: float) -> tuple[int, int]:
    return math.floor(lat * _CELL), math.floor(lon * _CELL)


def _nearby_answers(book: RuleBook, spot: Spot) -> Iterable[SpotAnswer]:
    """A superset of the answers same_spot can match, from a grid built once per book (the
    result is the same as reading every answer; it's only faster for the backlog's thousands)."""
    if len(book.answers) < 200:
        return book.answers
    index = book.__dict__.get("_spot_index")
    if index is None:
        by_place: dict[str, list[SpotAnswer]] = {}
        by_cell: dict[tuple[int, int], list[SpotAnswer]] = {}
        for answer in book.answers:
            if answer.spot.place_id is not None:
                by_place.setdefault(answer.spot.place_id, []).append(answer)
            if answer.spot.lat is not None and answer.spot.lon is not None:
                by_cell.setdefault(_cell(answer.spot.lat, answer.spot.lon), []).append(answer)
        index = (by_place, by_cell)
        object.__setattr__(book, "_spot_index", index)
    by_place, by_cell = index
    if spot.lat is not None and abs(spot.lat) > 75:
        return book.answers  # cells get too narrow near the poles
    if spot.lon is not None and abs(spot.lon) > 179:
        return book.answers  # the grid doesn't wrap at 180 degrees
    found: dict[str, SpotAnswer] = {}
    if spot.place_id is not None:
        found.update((a.trip_id, a) for a in by_place.get(spot.place_id, ()))
    if spot.lat is not None and spot.lon is not None:
        row, column = _cell(spot.lat, spot.lon)
        for d_row in (-1, 0, 1):
            for d_column in (-1, 0, 1):
                found.update(
                    (a.trip_id, a) for a in by_cell.get((row + d_row, column + d_column), ())
                )
    return found.values()


def spot_verdict(trip: TripInfo, book: RuleBook) -> Decision | None:
    """What the user's answers at this drive's spot say, when they say it clearly enough. Not
    until Home is saved: an unsaved home is just a spot, and every errand's drive back to it
    would teach it Personal, so a drive home from a client would be buried too."""
    if not any(place.kind == "home" for place in book.places.values()):
        return None
    found = answers_at(trip, book)
    if len(found) < SPOT_MIN_ANSWERS:
        return None
    business = [a for a in found if a.tag == "business"]
    other = [a for a in found if a.tag != "business"]
    total = len(found)
    if 10 * len(business) >= 9 * total:
        side = business
    elif 10 * len(other) >= 9 * total:
        side = other
    else:
        return None
    newest = found[0]
    if (newest.tag == "business") != (side is business):
        return None
    if side is business:
        tag = "business"
    else:
        commute = sum(1 for a in other if a.tag == "commute")
        personal = len(other) - commute
        tag = (
            newest.tag if commute == personal else ("commute" if commute > personal else "personal")
        )
        if touches_client(trip, book) or is_supply_run(trip, book):
            return None  # client places and supply runs stay Business
        spot = spot_of(trip, book)
        if spot is not None and _near_hub(spot, book):
            return None  # parking down the street from Home or Work isn't an errand
    tags = {a.tag for a in side}
    words = TAG_WORDS[tag] if len(tags) == 1 else "Personal or Commute"
    return Decision(
        guess=tag,
        confidence=round(min(LEARNED_CAP, len(side) / total), 4),
        reason=f"{SPOT_REASON}{words} {len(side)} of {total} times.",
        by="spot",
    )


# --- The default ------------------------------------------------------------------------------


def looks_like_business(trip: TripInfo, book: RuleBook, guess: str | None) -> bool:
    """Whether an unsure drive leans Business: the rules' or AI's guess says so, it starts or ends
    at a client, the user has called a drive at its spot Business, or it's a supply run
    (BUSINESS_WORDS in an address or place name)."""
    if guess == "business" or touches_client(trip, book):
        return True
    if any(answer.tag == "business" for answer in answers_at(trip, book, limit=None)):
        return True  # every answer there, not only the newest 20
    return is_supply_run(trip, book)


def is_supply_run(trip: TripInfo, book: RuleBook) -> bool:
    """A store in BUSINESS_WORDS at either end, by its address or saved place's name. At Home or
    Work only the address counts, and only when it isn't the place's own name (the phone writes
    that when it has no street): a Work place named "The Home Depot" is where they work, while a
    store next door that got linked to Work still says so in its address. Spot history never
    calls a supply run Personal or Commute either: a Starbucks next door shouldn't bury it."""
    texts: list[str] = []
    for place_id, address in (
        (trip.start_place_id, trip.start_address),
        (trip.end_place_id, trip.end_address),
    ):
        lower = (address or "").lower()
        name = _name(place_id, book).lower()
        if not is_hub(place_id, book):
            texts += [lower, name]
        elif lower.strip() != name.strip():
            texts.append(lower)
    return any(word in text for text in texts for word in BUSINESS_WORDS)


def _users_own_rule(decision: Decision, book: RuleBook) -> bool:
    return decision.by == "rule" and any(
        rule.id == decision.rule_id and rule.source == "user" for rule in book.rules
    )


def is_home_work(trip: TripInfo, book: RuleBook) -> bool:
    """Home at one end and a place the user works at the other: commuting, whatever the hour."""
    ends = (trip.start_place_id, trip.end_place_id)
    homes = [
        (place := book.places.get(place_id or "")) is not None and place.kind == "home"
        for place_id in ends
    ]
    works = [
        not home and is_hub(place_id, book) for home, place_id in zip(homes, ends, strict=True)
    ]
    return (homes[0] and works[1]) or (works[0] and homes[1])


def best_guess(ai_guess: str | None, rule_guess: str | None) -> str | None:
    """The guess the default goes by: Business if either the AI or the rules lean Business (an
    unsure Personal from one never hides an unsure Business from the other), else the AI's, else
    the rules'."""
    if "business" in (ai_guess, rule_guess):
        return "business"
    return ai_guess or rule_guess


def default_decision(trip: TripInfo, book: RuleBook, guess: str | None = None) -> Decision | None:
    """What an unsure drive becomes when the user asked not to be asked (settings.askAboutDrives
    "business" or "never"): its guess when that's Commute or Personal. None when
    the user wants to be asked, or the drive looks like business. Never teaches (only the user's
    answers do). With no guess, a Home <-> Work drive is Commute (line 44b), anything else
    Personal (44c)."""
    if book.ask_mode not in ("business", "never"):
        return None
    if looks_like_business(trip, book, guess):
        return None
    if guess in ("commute", "personal"):
        tag = guess
    else:
        tag = "commute" if is_home_work(trip, book) else "personal"
    return Decision(
        guess=tag, confidence=0.0, reason=f"{TAG_WORDS[tag]} by default.", by="default", tag=tag
    )


# --- The calendar -------------------------------------------------------------------------------


def outranks_commute(trip: TripInfo, book: RuleBook) -> bool:
    """A business trip or one of the user's own rules (not a place rule on Home or Work) decides
    this drive before the commute does: a commute through a known stop isn't split then."""
    if business_trip_for(trip, book) is not None:
        return True
    return any(
        rule.source == "user"
        and not _on_home_or_work(rule, book)
        and rule_matches(rule, trip, book)
        for rule in book.rules
    )


def calendar_may_tag(trip: TripInfo, book: RuleBook, pinned: bool = True) -> bool:
    """Whether a sure Work-calendar match may make this drive Business. Never over a business
    trip, the user's rules, the commute, a rule conflict or spot history; never at a spot whose
    newest answer isn't Business (one Personal at Walgreens is enough); never without a map pin.
    Only nothing at all, or a learned rule under the bar, lets it."""
    if not pinned:
        return False
    decision = decide(trip, book)
    if decision is not None and not (decision.by == "rule" and decision.tag is None):
        return False
    found = answers_at(trip, book)
    return not found or found[0].tag == "business"


# --- The old ones -------------------------------------------------------------------------------


def backlog_verdict(
    trip: TripInfo, book: RuleBook, pair: SplitPair | None = None, ai_guess: str | None = None
) -> tuple[Literal["matched", "default", "asking"], Decision | None]:
    """What "Sort the old ones" does with one waiting drive: the whole ladder (no AI call), then
    the default for the rest; anything that looks like business, or that the user's answers
    disagree on, keeps asking."""
    decision = decide(trip, book, pair)
    if decision is not None and decision.tag is not None:
        if decision.tag == "business" or _users_own_rule(decision, book):
            return "matched", decision  # their own rule wins over an old AI hunch
        if ai_guess == "business":
            return "asking", decision  # AI leaned Business: it waits for the person
        if decision.by == "rule" and (is_supply_run(trip, book) or touches_client(trip, book)):
            return "asking", decision  # a learned routine doesn't bury a supply run or client (A7)
        return "matched", decision
    if decision is not None and decision.by == "conflict":
        return "asking", decision
    guess = best_guess(ai_guess, decision.guess if decision is not None else None)
    never = replace(book, ask_mode="never")
    if "_spot_index" in book.__dict__:
        object.__setattr__(never, "_spot_index", book.__dict__["_spot_index"])
    quiet = default_decision(trip, never, guess)
    if quiet is None:
        return "asking", decision
    return "default", quiet


# --- Words --------------------------------------------------------------------------------------


def rule_reason(rule: RuleInfo, book: RuleBook) -> str:
    tag = TAG_WORDS.get(rule.tag, rule.tag)
    if rule.source == "user":
        if rule.kind == "place":
            return f"Your rule: drives to or from {_name(rule.place_id, book)} are {tag}."
        return f"Your rule: {_route_words(rule, book)} is {tag}."
    seen = f"seen {rule.times_seen} time{'s' if rule.times_seen != 1 else ''}"
    days = day_words(rule.weekday_mask)
    if rule.kind == "place":
        return f"Matches your {days}drives to or from {_name(rule.place_id, book)}, {seen}."
    return f"Matches your {days}{_route_words(rule, book)} drive, {seen}."


def day_words(mask: int | None) -> str:
    """'weekday ', 'weekend ', '' (every day), or 'Mon/Wed '."""
    if mask is None or mask == 0b1111111:
        return ""
    if mask == WORK_WEEK_MASK:
        return "weekday "
    if mask == WEEKEND_MASK:
        return "weekend "
    names = [day.title() for index, day in enumerate(WEEKDAYS) if mask & (1 << index)]
    return "/".join(names) + " "


def _route_words(rule: RuleInfo, book: RuleBook) -> str:
    if rule.kind == "place":
        return f"drives to or from {_name(rule.place_id, book)}"
    arrow = "↔" if rule.both_directions else "→"
    return f"{_name(rule.start_place_id, book)} {arrow} {_name(rule.end_place_id, book)}"


def _name(place_id: str | None, book: RuleBook) -> str:
    place = book.places.get(place_id or "")
    return place.name if place else "a deleted place"


def window_words(rule: RuleInfo) -> str:
    if rule.start_minute is None or rule.end_minute is None:
        return "any time"
    return f"{format_hhmm(rule.start_minute)}-{format_hhmm(rule.end_minute)}"


def places_of(infos: Iterable[PlaceInfo]) -> dict[str, PlaceInfo]:
    return {p.id: p for p in infos}
