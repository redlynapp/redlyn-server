"""Running the sorting engine against the database: rules, AI, learning, re-sorting.

Every tag written here is a machine tag (tagSource "rule", "ai" or "default", or a calendar match
the phone pushed being judged again) written through syncing.merge(), so a tag the user set
always survives, whatever happens in between.

A drive's first sort (it's new, or a push changed its places, times or car) is "fresh": spot
history may decide it, and when the user asked not to be asked (settings.askAboutDrives), the
default takes what's still unsure once AI has had its turn (settle_quietly). Sorting recent drives
again never lets either take a drive that's still waiting: the backlog button does that.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..core import syncing
from ..core.access import chose_on_device, route_for
from ..core.ai import AiError, AiFailed, AiProvider, provider_for, record, server_ai
from ..core.timestamps import utcnow
from ..driving.pushing import PushEffects, begin_write
from ..driving.units import distance_m, parse_hhmm
from ..models import AppSettings, Car, ImportTrip, Place, SortingRule, Trip, User, WorkSchedule
from ..places.service import relink_trips
from ..trips.points import trip_points, was_joined
from ..trips.split import split_trip
from . import ai, engine, learning
from .engine import PlaceInfo, PointInfo, RuleBook, RuleInfo, ScheduleInfo, SplitPair

log = logging.getLogger("redlyn.sorting")

RESORT_DAYS = 90
"""How far back trips are re-sorted when places, work hours or rules change."""
AI_PER_BATCH = 50
"""At most this many drives go to AI after one push; the rest wait for the app's /sort."""
HISTORY_DAYS = 180
HISTORY_LIMIT = 60
SORT_ROUTE_TIMEOUT = 10.0
"""POST /api/trips/{id}/sort answers within about 15 s, so AI gets one 10 s try."""
OWN_ANSWERS = ("ai", "calendar")
"""Machine answers a rule only replaces when it's sure, and AI isn't asked over."""


# --- Loading what the rules need --------------------------------------------------------------


def load_book(db: Session, user_id: str, *, spots: bool = True) -> RuleBook:
    """Everything the rules need about one user. spots=False leaves the user's answers out
    (spot history): for learning and AI's bar, which never read them, so a burst of answers
    doesn't reread thousands of drives each time."""
    settings = db.get(AppSettings, user_id)
    places = db.scalars(select(Place).where(Place.user_id == user_id, Place.deleted_at.is_(None)))
    schedules = db.scalars(
        select(WorkSchedule).where(
            WorkSchedule.user_id == user_id, WorkSchedule.deleted_at.is_(None)
        )
    )
    rules = tuple(
        _rule_info(r)
        for r in db.scalars(
            select(SortingRule).where(
                SortingRule.user_id == user_id, SortingRule.deleted_at.is_(None)
            )
        )
    )
    base = RuleBook(
        places={p.id: PlaceInfo(p.id, p.name, p.kind, p.lat, p.lon, p.radius_m) for p in places},
        schedules=tuple(_schedule_info(s) for s in schedules),
        rules=rules,
        timezone=settings.timezone if settings else "UTC",
        ask_below=settings.ask_below_confidence if settings else 0.8,
        ask_mode=(settings.ask_about_drives if settings else None) or "unsure",
    )
    return replace(base, answers=spot_answers(db, user_id, base)) if spots else base


SPOT_ANSWERS_LIMIT = 5000
"""Spot history reads at most this many of the user's newest answers (each spot only its 20)."""


def spot_answers(db: Session, user_id: str, book: RuleBook) -> tuple[engine.SpotAnswer, ...]:
    """The user's own answers, at their drives' spots (engine.spot_answer)."""
    rows = db.execute(
        select(
            Trip.id,
            Trip.started_at,
            Trip.ended_at,
            Trip.start_place_id,
            Trip.end_place_id,
            Trip.start_lat,
            Trip.start_lon,
            Trip.end_lat,
            Trip.end_lon,
            Trip.tag,
        )
        .where(
            Trip.user_id == user_id,
            Trip.deleted_at.is_(None),
            Trip.tag_source == "user",
            Trip.tag.is_not(None),
        )
        .order_by(Trip.started_at.desc())
        .limit(SPOT_ANSWERS_LIMIT)
    )
    found = []
    for row in rows:
        info = engine.TripInfo(
            id=row.id,
            started_at=row.started_at,
            ended_at=row.ended_at,
            start_place_id=row.start_place_id,
            end_place_id=row.end_place_id,
            start_lat=row.start_lat,
            start_lon=row.start_lon,
            end_lat=row.end_lat,
            end_lon=row.end_lon,
        )
        answer = engine.spot_answer(info, row.tag, book)
        if answer is not None:
            found.append(answer)
    return tuple(found)


def _schedule_info(row: WorkSchedule) -> ScheduleInfo:
    return ScheduleInfo(
        id=row.id,
        place_id=row.place_id,
        weekday_mask=row.weekday_mask,
        start_minute=parse_hhmm(row.start_time),
        end_minute=parse_hhmm(row.end_time),
        timezone=row.timezone,
        grace_minutes=row.grace_minutes,
        label=row.label,
    )


def _rule_info(row: SortingRule) -> RuleInfo:
    return RuleInfo(
        id=row.id,
        kind=row.kind,
        tag=row.tag,
        source=row.source,
        start_place_id=row.start_place_id,
        end_place_id=row.end_place_id,
        place_id=row.place_id,
        both_directions=row.both_directions,
        weekday_mask=row.weekday_mask,
        start_minute=row.start_minute,
        end_minute=row.end_minute,
        times_seen=row.times_seen,
        enabled=row.enabled,
        starts_at=row.starts_at,
        ends_at=row.ends_at,
        purpose=row.purpose,
    )


def trip_info(trip: Trip) -> engine.TripInfo:
    return engine.TripInfo(
        id=trip.id,
        started_at=trip.started_at,
        ended_at=trip.ended_at,
        start_place_id=trip.start_place_id,
        end_place_id=trip.end_place_id,
        miles=trip.miles,
        car_id=trip.car_id,
        start_lat=trip.start_lat,
        start_lon=trip.start_lon,
        end_lat=trip.end_lat,
        end_lon=trip.end_lon,
        start_address=trip.start_address,
        end_address=trip.end_address,
    )


_LOOK_UP = object()  # sort_with_rules: find the trip's split pair itself


def split_pairs(db: Session, user_id: str, trips: list[Trip]) -> dict[str, SplitPair | None]:
    """split_pair() for many trips with two queries instead of one or two per trip."""
    ids = [t.id for t in trips]
    by_id = {t.id: t for t in trips}
    first_child: dict[str, Trip] = {}
    for start in range(0, len(ids), 500):
        children = db.scalars(
            select(Trip)
            .where(
                Trip.user_id == user_id,
                Trip.parent_trip_id.in_(ids[start : start + 500]),
                Trip.deleted_at.is_(None),
            )
            .order_by(Trip.started_at, Trip.id)
        )
        for child in children:
            first_child.setdefault(child.parent_trip_id, child)  # type: ignore[arg-type]
    pairs: dict[str, SplitPair | None] = {}
    for trip in trips:
        if trip.parent_trip_id:
            parent = by_id.get(trip.parent_trip_id) or db.get(Trip, trip.parent_trip_id)
            if parent is not None and parent.user_id == user_id and parent.deleted_at is None:
                pairs[trip.id] = SplitPair(trip_info(parent), trip_info(trip))
                continue
        child = first_child.get(trip.id)
        pairs[trip.id] = SplitPair(trip_info(trip), trip_info(child)) if child else None
    return pairs


def split_pair(db: Session, trip: Trip) -> SplitPair | None:
    """The two halves of the split this trip is part of, if any."""
    if trip.parent_trip_id:
        first = db.get(Trip, trip.parent_trip_id)
        if first is not None and first.user_id == trip.user_id and first.deleted_at is None:
            return SplitPair(trip_info(first), trip_info(trip))
    second = db.scalars(
        select(Trip)
        .where(
            Trip.user_id == trip.user_id,
            Trip.parent_trip_id == trip.id,
            Trip.deleted_at.is_(None),
        )
        .order_by(Trip.started_at, Trip.id)
        .limit(1)
    ).first()
    if second is not None:
        return SplitPair(trip_info(trip), trip_info(second))
    return None


# --- Rules ------------------------------------------------------------------------------------


@dataclass
class RuleOutcome:
    needs_ai: bool
    split_into: str | None = None  # a new trip made by splitting at a known stop


HELD_COMMUTE_REASON = (
    "This looks like your commute, ending near a saved place. Confirm it in import review."
)


def _commute_hold(db: Session, trip: Trip, import_row: ImportTrip | None) -> str | None:
    """Whether the commute rule may tag this trip. An imported trip that only counts as Home <->
    Work through a nearby match (a real coordinate near but outside the place's circle, a spot
    named in review, or without coordinates a nearby address) isn't tagged: it waits on the
    review's commute card ("hold"), or stays unanswered if the user unticked it there ("declined").
    Both ends inside the circles, the exact address, and drives the phone recorded are tagged as
    always."""
    row = import_row if import_row is not None else db.get(ImportTrip, trip.id)
    if row is None:
        return None
    if row.commute_declined:
        return "declined"
    # Imported here, at call time, to keep imports one-way (the importer uses this module).
    from ..importer.matching import normalize

    for end in ("start", "end"):
        place = db.get(Place, getattr(trip, f"{end}_place_id"))
        if place is None:
            return "hold"
        lat, lon = getattr(trip, f"{end}_lat"), getattr(trip, f"{end}_lon")
        if (
            lat is not None
            and lon is not None
            and distance_m(lat, lon, place.lat, place.lon) <= place.radius_m
        ):
            continue  # really inside the circle, as a live drive would be
        text = normalize(getattr(trip, f"{end}_address"))
        if not text or text not in (normalize(place.address), normalize(place.name)):
            return "hold"
    return None


def _tagged_by_old_loop_rule(trip: Trip, book: RuleBook) -> bool:
    """A drive a learned loop rule tagged before those stopped counting: past tags stay, whatever
    else matches now, while that rule is still on and in the book. Without one, a loop's rule tag
    is like any other, and goes when its rule does. (`reset` has already cleared the tag if the
    drive changed.)"""
    if trip.tag is None or trip.tag_source != "rule" or trip.start_place_id is None:
        return False
    if trip.start_place_id != trip.end_place_id:
        return False
    return any(
        rule.enabled
        and engine.is_learned_loop(rule)
        and rule.start_place_id == trip.start_place_id
        and rule.tag == trip.tag
        for rule in book.rules
    )


def sort_with_rules(
    db: Session,
    trip: Trip,
    book: RuleBook,
    *,
    reset: bool = False,
    allow_split: bool = True,
    pair: Any = _LOOK_UP,
    import_row: ImportTrip | None = None,
    fresh: bool = False,
) -> RuleOutcome:
    """Tag a trip by the rules, never over a user's tag.

    - reset: the trip's places or times changed, so an old rule or AI tag no longer holds.
    - allow_split: a commute through a known stop may be split there (needs its GPS points).
    - pair: the trip's split pair when the caller already looked it up (split_pairs).
    - fresh: the trip's first sort (new, or its inputs just changed): spot history may take it
      while it's waiting. Sorting again, it only keeps or drops a tag spot history gave.
    Returns whether AI should be asked (nothing confident, and AI hasn't been asked
    since the trip last changed). The default (settle_quietly) is the caller's: after AI.
    """
    if trip.deleted_at is not None or trip.tag_source == "user":
        return RuleOutcome(needs_ai=False)
    now = utcnow()
    if reset and trip.tag_source not in (None, "default"):
        # A default stays through a change of places (a place saved nearby): a sure rule still
        # replaces it below, and nothing else would give it back.
        _write_tag(db, trip, None, None, None, None, now)

    if pair is _LOOK_UP:
        pair = split_pair(db, trip)
    if pair is None and allow_split:
        split = _split_at_known_stop(db, trip, book, now)
        if split is not None:
            return RuleOutcome(needs_ai=False, split_into=split)

    if _tagged_by_old_loop_rule(trip, book):
        return RuleOutcome(needs_ai=False)
    info = trip_info(trip)
    decision = engine.decide(info, book, pair, spots=fresh or _spot_tagged(trip))
    pinned = trip.confidence is not None and trip.confidence >= CALENDAR_PIN_CONFIDENCE
    if trip.tag_source == "calendar" and not engine.calendar_may_tag(info, book, pinned):
        # A place, rule or spot knows better than the calendar (a "Walgreens" event).
        _write_tag(db, trip, None, None, None, None, now)
    if decision is not None and decision.by == "commute":
        hold = _commute_hold(db, trip, import_row)
        if hold == "hold" and trip.tag_source != "ai":
            _write_tag(db, trip, None, "rule", HELD_COMMUTE_REASON, decision.confidence, now)
        if hold == "declined" and trip.tag_source == "rule":
            _write_tag(db, trip, None, None, None, None, now)
        if hold is not None:
            return RuleOutcome(needs_ai=False)
    if decision is not None and decision.tag is None and trip.tag_source in OWN_ANSWERS:
        # A rule that's only guessing doesn't replace what AI or the calendar already said, but
        # that answer is judged again against today's bar.
        _rejudge(db, trip, book, now)
        return RuleOutcome(needs_ai=False)
    if trip.tag_source == "default" and (decision is None or decision.tag is None):
        # A guess doesn't take a default tag back, but a drive that now looks like business
        # (its end corrected to a client, say) goes back to asking, and AI gets its turn.
        # Only when the person changed the drive itself (its first sort after their edit): an
        # answer elsewhere, or a place saved nearby (a relink), never sweeps old defaults.
        guess = engine.best_guess(trip.ai_guess, decision.guess if decision is not None else None)
        if fresh and engine.default_decision(info, replace(book, ask_mode="never"), guess) is None:
            _write_tag(db, trip, None, None, None, None, now)
            return RuleOutcome(needs_ai=True)
        # Its first sort after an edit (the car corrected, a late address): AI gets another
        # look at a drive the phone recorded.
        return RuleOutcome(needs_ai=fresh and not trip.manual)
    if decision is not None and decision.by == "commute_stop" and _sorted_by_old_stop_rule(trip):
        return RuleOutcome(needs_ai=False)
    if decision is not None:
        _write_tag(db, trip, decision.tag, "rule", decision.reason, decision.confidence, now)
        if decision.by == "business_trip" and decision.tag is not None:
            _fill_trip_purpose(db, trip, decision, book, now)
        return RuleOutcome(
            needs_ai=decision.tag is None and decision.by not in ("conflict", "commute_stop")
        )
    if trip.tag_source == "rule":
        # The rule that tagged it no longer applies.
        _write_tag(db, trip, None, None, None, None, now)
    if trip.tag_source in OWN_ANSWERS:
        _rejudge(db, trip, book, now)
    return RuleOutcome(
        needs_ai=trip.tag is None and trip.tag_source not in (*OWN_ANSWERS, "default")
    )


CALENDAR_PIN_CONFIDENCE = 0.9
"""A calendar match sent with at least this confidence was near the event's place, not only at its
time. Only that kind may make Business."""

SPOT_REASON = engine.SPOT_REASON


def _spot_tagged(trip: Trip) -> bool:
    """A tag spot history gave. Sorting again keeps or drops it by spot history; any other tag is
    never replaced by spot history outside a drive's first sort (an AI's Business stays)."""
    return trip.tag_source == "rule" and (trip.tag_reason or "").startswith(SPOT_REASON)


def _fill_trip_purpose(db: Session, trip: Trip, decision: engine.Decision, book: RuleBook, now):
    """A drive a business trip tagged takes the trip's purpose, when it has none of its own."""
    rule = next((r for r in book.rules if r.id == decision.rule_id), None)
    purpose = (rule.purpose or "").strip() if rule else ""
    if purpose and not (trip.purpose or "").strip():
        syncing.merge(db, trip, {"purpose": purpose[:300]}, now)


def settle_quietly(db: Session, trip: Trip, book: RuleBook, *, pair: Any = _LOOK_UP) -> bool:
    """The default (settings.askAboutDrives "business" or "never") for a drive still unsure after
    its first sort and AI: Personal (or the Commute or Personal guess) unless it looks like
    business, which keeps asking. Returns whether it was tagged. Never over any tag, a commute
    held for import review, or answers that disagree, and never a drive added by hand or
    imported (`manual`): only drives the phone recorded; old ones wait for the backlog button."""
    if trip.deleted_at is not None or trip.tag is not None or trip.tag_source == "user":
        return False
    if trip.manual:
        return False
    if chose_on_device(db, trip.user_id):
        # Apple Intelligence on the phone gets the next turn, and its guess never reaches the
        # server, so the drive waits for what the phone sends.
        return False
    if book.ask_mode not in ("business", "never"):
        return False
    if trip.tag_source == "rule" and trip.tag_reason == HELD_COMMUTE_REASON:
        return False
    if pair is _LOOK_UP:
        pair = split_pair(db, trip)
    info = trip_info(trip)
    decision = engine.decide(info, book, pair)
    if decision is not None and decision.by == "conflict":
        return False
    guess = engine.best_guess(trip.ai_guess, decision.guess if decision is not None else None)
    quiet = engine.default_decision(info, book, guess)
    if quiet is None:
        return False
    _write_tag(db, trip, quiet.tag, "default", quiet.reason, None, utcnow())
    return True


def _sorted_by_old_stop_rule(trip: Trip) -> bool:
    """A part the old commute-stop rule made Personal (its extra miles): it keeps its tag and
    miles when recent drives are sorted again. Changing its places or times, or turning the stop
    off, sorts it fresh (docs/API.md, section 6)."""
    return (
        trip.tag == "personal"
        and trip.tag_source == "rule"
        and (trip.tag_reason or "").startswith(_OLD_STOP_PERSONAL_REASON)
    )


_OLD_STOP_PERSONAL_REASON = "Your usual stop at "
"""How the old rule's Personal reason began. Nothing writes this any more."""


def _rejudge(db: Session, trip: Trip, book: RuleBook, now) -> None:
    """An AI or calendar answer against the user's bar as it is now: raising the bar takes away a
    tag it was only 85% sure of; lowering it accepts a guess that was under it. No new call."""
    if trip.tag_source == "calendar":
        if trip.confidence is None:
            return
        accepted = "business" if trip.confidence >= book.ask_below else None
        if trip.tag != accepted:
            _write_tag(db, trip, accepted, "calendar", trip.tag_reason, trip.confidence, now)
        return
    guess = trip.ai_guess or trip.tag
    if guess is None or trip.confidence is None:
        return
    accepted = guess if trip.confidence >= book.ask_below else None
    if trip.ai_guess != guess:
        trip.ai_guess = guess
    if trip.tag != accepted:
        _write_tag(db, trip, accepted, "ai", trip.tag_reason, trip.confidence, now, guess=guess)


def _split_at_known_stop(db: Session, trip: Trip, book: RuleBook, now) -> str | None:
    if not any(r.kind == "commute_stop" and r.enabled for r in book.rules):
        return None
    info = trip_info(trip)
    if engine.outranks_commute(info, book):
        return None  # a business trip or the user's own rule decides the whole drive
    if engine.commute_schedule(info, book) is None:
        return None
    if was_joined(db, trip.user_id, trip):
        return None  # the user joined this drive back into one: it stays one
    points = [PointInfo(p.ts, p.lat, p.lon) for p in trip_points(db, trip.id)]
    plan = engine.plan_commute_stop(info, book, points)
    if plan is None:
        return None
    # The parts keep the whole recorded mileage even with sparse points: wait for the last batch
    # before freezing each part's share. Until then it's one Commute drive, which it is anyway.
    if not points or points[-1].ts < trip.ended_at - timedelta(minutes=2):
        return None
    result = split_trip(
        db,
        trip,
        at=plan.at,
        new_trip_id=str(uuid.uuid4()),
        resume_at=plan.resume_at,
        keep_user_tag=False,
        # The parts share the drive's recorded miles (the legs' lengths only set each share),
        # so an automatic split never changes the drive's total.
        preserve_miles=True,
        # One time for the split and every write after it: the sources and tags below merge at
        # `now`, and a split stamped a second later would make them all lose (Astra, 10-29).
        now=now,
    )
    # The whole route is in (checked above), so the shares are final even when a leg had too few
    # points to measure. Late points mustn't change them.
    for part in (result.first, result.second):
        if part.miles_source != "route":
            syncing.merge(db, part, {"miles_source": "route"}, now)
    # The split names the place nearest its point; the stop is the one the rule is about, even when
    # another saved place's circle overlaps it there.
    if result.first.end_place_id != plan.stop_place_id:
        syncing.merge(db, result.first, {"end_place_id": plan.stop_place_id}, now)
    if result.second.start_place_id != plan.stop_place_id:
        syncing.merge(db, result.second, {"start_place_id": plan.stop_place_id}, now)
    pair = SplitPair(trip_info(result.first), trip_info(result.second))
    for part in (result.first, result.second):
        decision = engine.decide(trip_info(part), book, pair)
        if decision is not None:
            _write_tag(db, part, decision.tag, "rule", decision.reason, decision.confidence, now)
        if decision is not None and decision.by == "business_trip" and decision.tag is not None:
            _fill_trip_purpose(db, part, decision, book, now)
    log.info("Split trip %s at a known commute stop", trip.id)
    return result.second.id


def _write_tag(
    db: Session,
    trip: Trip,
    tag: str | None,
    source: str | None,
    reason: str | None,
    confidence: float | None,
    now,
    guess: str | None = None,
) -> bool:
    # The AI's guess is kept with its answer; anything else replaces it.
    trip.ai_guess = guess if source == "ai" else None
    current = (trip.tag, trip.tag_source, trip.tag_reason, trip.confidence)
    if current == (tag, source, reason, confidence):
        return False
    values = {"tag": tag, "tag_source": source, "tag_reason": reason, "confidence": confidence}
    return bool(syncing.merge(db, trip, values, now))


# --- After a push -----------------------------------------------------------------------------


def after_push(
    db: Session, user: User, effects: PushEffects, new_point_trips: Iterable[str]
) -> list[str]:
    """Everything a push asks for once its changes are in. Returns trip ids for AI."""
    to_sort: dict[str, bool] = dict(effects.trips_to_sort)
    for trip_id in new_point_trips:
        to_sort.setdefault(trip_id, False)

    rules_changed = effects.rules_changed
    if effects.places_changed:
        _drop_rules_for_deleted_places(db, user.id, effects.places_changed)
        # Imported here, at call time, to keep imports one-way (the importer uses this module).
        from ..importer.relink import relink_imported

        for trip_id in relink_trips(db, user.id, effects.places_changed):
            to_sort[trip_id] = True
        for trip_id in relink_imported(db, user.id, effects.places_changed):
            to_sort[trip_id] = True
        rules_changed = True
    elif effects.places_renamed:
        from ..importer.relink import relink_imported

        for trip_id in relink_imported(db, user.id, effects.places_renamed):
            to_sort[trip_id] = True

    book = load_book(db, user.id)
    if effects.user_tagged and learn_from_answers(db, user.id, effects.user_tagged, book):
        rules_changed = True
        book = load_book(db, user.id)

    needs_ai: list[str] = []
    quiet_after: list[str] = []
    for trip_id, reset in to_sort.items():
        trip = db.get(Trip, trip_id)
        if trip is None or trip.user_id != user.id:
            continue
        fresh = trip_id in effects.fresh_trips
        outcome = sort_with_rules(db, trip, book, reset=reset, fresh=fresh)
        if outcome.needs_ai:
            needs_ai.append(trip.id)
        if fresh:
            quiet_after.append(trip.id)
    if rules_changed:
        needs_ai.extend(resort_recent(db, user.id, book, skip=to_sort))
    for_ai = _newest_first(db, _without_imports(db, user.id, needs_ai))[:AI_PER_BATCH]
    # The default waits for AI on the drives AI will look at (run_ai_batch settles them after);
    # the rest of this push's new drives get it now, so the phone sees them sorted.
    waiting = set(for_ai)
    for trip_id in quiet_after:
        if trip_id not in waiting and (trip := db.get(Trip, trip_id)) is not None:
            settle_quietly(db, trip, book)
    effects.quiet_after_ai = [trip_id for trip_id in quiet_after if trip_id in waiting]
    return for_ai


def _without_imports(db: Session, user_id: str, trip_ids: list[str]) -> list[str]:
    """Imported drives only reach AI through the import's own capped pass (importer.ai), never
    because a later push sorted them again."""
    if not trip_ids:
        return trip_ids
    imported = set(
        db.scalars(
            select(ImportTrip.trip_id).where(
                ImportTrip.user_id == user_id, ImportTrip.trip_id.in_(trip_ids)
            )
        )
    )
    return [trip_id for trip_id in trip_ids if trip_id not in imported]


def resort_recent(db: Session, user_id: str, book: RuleBook, skip: Iterable[str] = ()) -> list[str]:
    """Re-run the rules over recent trips without a user tag. Returns trips for AI."""
    skipped = set(skip)
    since = utcnow() - timedelta(days=RESORT_DAYS)
    trips = db.scalars(
        select(Trip).where(
            Trip.user_id == user_id,
            Trip.deleted_at.is_(None),
            Trip.started_at >= since,
            Trip.tag_source.is_distinct_from("user"),
        )
    ).all()
    trips = [t for t in trips if t.id not in skipped]
    pairs = split_pairs(db, user_id, trips)
    needs_ai = []
    for trip in trips:
        outcome = sort_with_rules(db, trip, book, allow_split=False, pair=pairs[trip.id])
        if outcome.needs_ai:
            needs_ai.append(trip.id)
    return needs_ai


def _drop_rules_for_deleted_places(db: Session, user_id: str, place_ids: set[str]) -> None:
    gone = set(
        db.scalars(
            select(Place.id).where(
                Place.user_id == user_id, Place.id.in_(place_ids), Place.deleted_at.is_not(None)
            )
        )
    )
    if not gone:
        return
    rules = db.scalars(
        select(SortingRule).where(SortingRule.user_id == user_id, SortingRule.deleted_at.is_(None))
    )
    now = utcnow()
    for rule in rules:
        if {rule.start_place_id, rule.end_place_id, rule.place_id} & gone:
            rule.deleted_at = now
            syncing.touch(db, rule, ["deleted_at"], now)


def _newest_first(db: Session, trip_ids: list[str]) -> list[str]:
    unique = list(dict.fromkeys(trip_ids))
    if not unique:
        return []
    started = {
        trip_id: started_at
        for trip_id, started_at in db.execute(
            select(Trip.id, Trip.started_at).where(Trip.id.in_(unique))
        )
    }
    return sorted((t for t in unique if t in started), key=started.__getitem__, reverse=True)


# --- Learning ---------------------------------------------------------------------------------


def learn_from_answers(
    db: Session,
    user_id: str,
    answered: dict[str, tuple[str | None, str | None]],
    book: RuleBook,
) -> bool:
    """Teach the rules from trips the user just tagged. Returns whether any rule changed."""
    changed = False
    siblings: set[str] = set()
    for trip_id in answered:
        trip = db.get(Trip, trip_id)
        if trip is None or trip.user_id != user_id or trip.deleted_at is not None:
            continue
        if trip.tag_source != "user":
            continue
        pair = split_pair(db, trip)
        actions = learning.plan_learning(trip_info(trip), trip.tag, book, pair)
        if actions:
            _apply_learning(db, user_id, actions)
            book = load_book(db, user_id, spots=False)
            changed = True
        if pair is not None:
            siblings.add(pair.second.id if pair.first.id == trip.id else pair.first.id)
    # The other half of a split commute may read differently now a stop rule went off.
    if siblings - set(answered):
        book = load_book(db, user_id)
    for sibling_id in siblings - set(answered):
        sibling = db.get(Trip, sibling_id)
        if sibling is not None:
            sort_with_rules(db, sibling, book, allow_split=False)
    return changed


def _apply_learning(db: Session, user_id: str, actions: list[learning.Action]) -> None:
    now = utcnow()
    for action in actions:
        if isinstance(action, learning.NewRule):
            rule = SortingRule(
                id=str(uuid.uuid4()),
                user_id=user_id,
                kind=action.kind,
                start_place_id=action.start_place_id,
                end_place_id=action.end_place_id,
                both_directions=False,
                weekday_mask=action.weekday_mask,
                start_minute=action.start_minute,
                end_minute=action.end_minute,
                tag=action.tag,
                source="learned",
                times_seen=1,
                last_seen_at=now,
                enabled=True,
                field_clock={},
            )
            db.add(rule)
            syncing.touch(db, rule, _RULE_FIELDS, now)
            continue
        rule = db.get(SortingRule, action.rule_id)
        if rule is None or rule.user_id != user_id:
            continue
        if isinstance(action, learning.Strengthen):
            rule.times_seen += 1
            rule.last_seen_at = now
            changed = ["times_seen", "last_seen_at"]
            if action.start_minute is not None and action.start_minute != rule.start_minute:
                rule.start_minute = action.start_minute
                changed.append("start_minute")
            if action.end_minute is not None and action.end_minute != rule.end_minute:
                rule.end_minute = action.end_minute
                changed.append("end_minute")
            syncing.touch(db, rule, changed, now)
        else:
            rule.times_seen = action.times_seen
            changed = ["times_seen"]
            if action.disable:
                rule.enabled = False
                changed.append("enabled")
            syncing.touch(db, rule, changed, now)
    db.flush()


_RULE_FIELDS = (
    "kind",
    "start_place_id",
    "end_place_id",
    "place_id",
    "both_directions",
    "weekday_mask",
    "start_minute",
    "end_minute",
    "tag",
    "source",
    "times_seen",
    "last_seen_at",
    "enabled",
    "notes",
)


# --- AI -----------------------------------------------------------------------------------


def wants_ai(trip: Trip) -> bool:
    """Not tagged by anyone sure, and AI hasn't looked since the trip last changed."""
    return (
        trip.deleted_at is None
        and trip.tag_source != "user"
        and trip.tag is None
        and trip.tag_source not in OWN_ANSWERS
    )


def sort_with_ai(
    db: Session,
    provider: AiProvider,
    user: User,
    trip: Trip,
    *,
    may_send: Callable[[], bool],
    timeout: float | None = None,
    max_retries: int | None = None,
) -> bool:
    """Ask AI about one trip and save the answer. Commits. Returns whether it answered.

    `may_send` reads the person's yes again right before every send, a retry too: AI turned off
    while the trip was being written up, or while a failed try waited, sends nothing more. Nor
    does a trip deleted or changed meanwhile: its answer would be dropped anyway.

    The database isn't held while AI thinks: the trip is read, the transaction ends, and
    after the answer the trip is read again inside a write transaction. If the user tagged it
    or its places or times changed meanwhile, the answer is dropped.
    """
    book = load_book(db, user.id)
    places = list(
        db.scalars(select(Place).where(Place.user_id == user.id, Place.deleted_at.is_(None)))
    )
    cars = {c.id: c for c in db.scalars(select(Car).where(Car.user_id == user.id))}
    history = _history(db, user.id, trip.id)
    prompt = ai.build_prompt(trip, book, places, cars, history)
    inputs = _inputs(trip)
    db.commit()  # don't hold a transaction open while AI thinks

    outcome: Any = None
    retries = provider.max_retries if max_retries is None else max_retries
    for tries_left in range(retries, -1, -1):
        allowed = may_send()
        db.refresh(trip)
        allowed = allowed and _inputs(trip) == inputs
        db.commit()  # those reads opened a transaction again
        if not allowed:
            break
        try:
            outcome = provider.complete_json(
                tier="fast",
                system=ai.SYSTEM_PROMPT,
                content=prompt,
                output=ai.SortAnswer,
                purpose="sort",
                timeout=timeout,
                max_retries=0,  # this loop's job: the SDK's own retries don't ask again
            )
            break
        except AiFailed as failure:
            outcome = failure
            if not tries_left or failure.retry_after is None:
                break
            time.sleep(failure.retry_after)
        except AiError:
            break  # AI is off; nothing was sent
    if outcome is None:
        return False

    begin_write(db, user.id)
    db.refresh(trip)
    record(db, user_id=user.id, purpose="sort", outcome=outcome, subject_id=trip.id)
    answered = False
    open_to_ai = wants_ai(trip) or trip.tag_source == "default"
    if not isinstance(outcome, AiFailed) and open_to_ai and _inputs(trip) == inputs:
        guess = ai.judge(outcome.data, load_book(db, user.id, spots=False).ask_below)
        if trip.tag_source != "default" or guess.tag is not None or guess.guess == "business":
            # Over a default (it came first, AI was slow): a sure answer replaces it, and a
            # Business guess under the bar takes it back so the drive asks. A Personal or
            # Commute guess under the bar leaves the default as it is.
            _write_tag(
                db, trip, guess.tag, "ai", guess.reason, guess.confidence, utcnow(), guess.guess
            )
        answered = True
    db.commit()
    return answered


def run_ai_batch(
    app_state: Any, user_id: str, trip_ids: list[str], quiet_after: Iterable[str] = ()
) -> None:
    """Background: ask AI about trips a push left unsorted (results reach the phone by pull).
    Then the default for `quiet_after` (new drives AI looked at, or couldn't): settle_quietly."""
    with app_state.sessionmaker() as db:
        user = db.get(User, user_id)
        if user is None or user.disabled_at is not None:
            return
        quiet = list(quiet_after)
        before = {
            trip.id: _inputs(trip)
            for trip_id in quiet
            if (trip := db.get(Trip, trip_id)) is not None and trip.user_id == user.id
        }
        try:
            _ask_ai_about(db, app_state, user, trip_ids, set(quiet))
        finally:
            _settle_all(db, user.id, quiet, before)


def _ask_ai_about(
    db: Session,
    app_state: Any,
    user: User,
    trip_ids,
    fresh: set[str] = frozenset(),  # type: ignore[assignment]
) -> None:
    settings, server = server_ai(app_state)
    route = route_for(db, user, settings)
    if not route.active:
        return
    with provider_for(app_state, route, server) as own:

        def allowed() -> AiProvider | None:
            """The provider for the next call, while the person's yes is still the one this began
            with (an answer changed in Settings → AI, or a new provider on the server, ends it)."""
            db.expire_all()
            settings, server = server_ai(app_state)
            if route_for(db, user, settings) != route:
                return None
            return own if route.own_key else server

        for trip_id in trip_ids[:AI_PER_BATCH]:
            if (provider := allowed()) is None:
                return
            try:
                trip = db.get(Trip, trip_id)
                if trip is None or trip.user_id != user.id:
                    continue
                # A new drive /sort gave the default to while AI was slow still gets its look.
                if not (wants_ai(trip) or (trip.id in fresh and trip.tag_source == "default")):
                    continue
                sort_with_ai(db, provider, user, trip, may_send=lambda: allowed() is not None)
            except Exception:
                log.exception("Background sorting failed for trip %s", trip_id)
                db.rollback()


def _settle_all(
    db: Session, user_id: str, trip_ids: list[str], before: dict[str, tuple] | None = None
) -> None:
    if not trip_ids:
        return
    try:
        db.rollback()
        begin_write(db, user_id)
        book = load_book(db, user_id)
        for trip_id in trip_ids:
            trip = db.get(Trip, trip_id)
            if trip is None or trip.user_id != user_id:
                continue
            if before is not None and before.get(trip_id) != _inputs(trip):
                continue  # edited since: that edit's own sort (and AI) decides
            settle_quietly(db, trip, book)
        db.commit()
    except Exception:
        log.exception("Couldn't give the default to drives AI looked at")
        db.rollback()


def waiting_for_ai(db: Session, user_id: str) -> list[str]:
    """Recent drives the rules can't place and no AI has answered, newest first, at most a batch.
    For when AI starts working for someone (a yes, a key that works again): drives that waited
    while it was off or failing get their turn. Imported drives keep to the import's own pass."""
    begin_write(db, user_id)
    needs_ai = resort_recent(db, user_id, load_book(db, user_id))
    db.commit()
    waiting = [i for i in needs_ai if (trip := db.get(Trip, i)) is not None and wants_ai(trip)]
    return _newest_first(db, _without_imports(db, user_id, waiting))[:AI_PER_BATCH]


def catch_up(app_state: Any, user_id: str) -> None:
    """Background: ask AI about the drives waiting_for_ai finds (the phone gets them by pull)."""
    with app_state.sessionmaker() as db:
        user = db.get(User, user_id)
        if user is None or not route_for(db, user, app_state.settings).active:
            return
        try:
            trip_ids = waiting_for_ai(db, user_id)
        except Exception:
            log.exception("Couldn't gather the drives waiting for AI")
            db.rollback()
            return
    if trip_ids:
        run_ai_batch(app_state, user_id, trip_ids)


def sort_now(
    db: Session, provider: AiProvider, may_send: Callable[[], bool], user: User, trip: Trip
) -> Trip:
    """POST /api/trips/{id}/sort: rules, then AI if needed and allowed. Never raises for AI."""
    begin_write(db, user.id)
    db.refresh(trip)
    outcome = sort_with_rules(db, trip, load_book(db, user.id), fresh=True)
    inputs = _inputs(trip)
    db.commit()
    if outcome.needs_ai and wants_ai(trip) and provider.enabled:
        try:
            sort_with_ai(
                db,
                provider,
                user,
                trip,
                may_send=may_send,
                timeout=SORT_ROUTE_TIMEOUT,
                max_retries=0,
            )
        except Exception:
            log.exception("Sorting with AI failed for trip %s", trip.id)
            db.rollback()
    # Whatever AI made of it, or if it didn't answer in time: the default for what's still unsure.
    begin_write(db, user.id)
    db.refresh(trip)
    # Changed meanwhile (its end corrected while AI thought): that edit's own sort decides.
    if _inputs(trip) == inputs and settle_quietly(db, trip, load_book(db, user.id)):
        db.commit()
    else:
        db.rollback()
    db.refresh(trip)
    return trip


def _inputs(trip: Trip) -> tuple:
    """What AI was shown: an answer for anything else is stale (a late address included)."""
    return (
        trip.started_at,
        trip.ended_at,
        trip.start_place_id,
        trip.end_place_id,
        trip.start_address,
        trip.end_address,
        trip.car_id,
        trip.deleted_at,
    )


def _history(db: Session, user_id: str, exclude_id: str) -> list[Trip]:
    since = utcnow() - timedelta(days=HISTORY_DAYS)
    stmt = (
        select(Trip)
        .where(
            Trip.user_id == user_id,
            Trip.deleted_at.is_(None),
            Trip.tag_source == "user",
            Trip.tag.is_not(None),
            Trip.started_at >= since,
            Trip.id != exclude_id,
        )
        .order_by(Trip.started_at.desc())
        .limit(HISTORY_LIMIT)
    )
    return list(db.scalars(stmt))
