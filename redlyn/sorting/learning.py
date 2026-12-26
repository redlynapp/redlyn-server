"""Learning from the user's answers, as pure functions: what to do to the rules, not doing it.

When the user tags a drive between two saved places (docs/API.md, section 6, "Learning"):

- The same answer near a time the user already answered for that route, on the same kind of day
  (weekday or weekend), strengthens that learned rule: timesSeen goes up and its time window
  widens to take in this drive. Otherwise a new learned rule is made for the route, for that kind
  of day, from an hour before to an hour after the drive's start.
- A different answer inside an existing learned rule's window weakens it: timesSeen is halved,
  and a rule that falls below one is turned off. (The new answer is learned too, so the next such
  drive is asked about until the answers settle.)
- Home <-> work drives the commute rule already sorts aren't learned as routes.
- A drive that starts and ends at the same place teaches nothing: a loop can hide a client visit.
- An answer on a split commute's stop leg never teaches a stop: Personal there means Personal, and
  a stop rule would file the next such drive as Commute, the opposite of the answer. Stops are made
  by the user ("A stop on my commute"). Personal or Business turns off a learned stop older builds
  made at that place; Commute agrees with it and changes nothing.

Rules the user made (source "user") and rules the user turned off are never touched.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from ..driving.units import WEEKEND_MASK, WORK_WEEK_MASK, zone
from .engine import RuleBook, RuleInfo, SplitPair, TripInfo, commute_schedule

LEARN_PAD_MINUTES = 60
"""A new learned rule covers this long before and after the drive's start."""
NEAR_MINUTES = 60
"""The same answer this close to a rule's window widens that rule instead of making another."""
LAST_MINUTE = 24 * 60 - 1


@dataclass(frozen=True)
class NewRule:
    kind: Literal["route"]
    tag: str
    start_place_id: str
    end_place_id: str
    weekday_mask: int | None = None
    start_minute: int | None = None
    end_minute: int | None = None


@dataclass(frozen=True)
class Strengthen:
    rule_id: str
    start_minute: int | None = None
    end_minute: int | None = None


@dataclass(frozen=True)
class Weaken:
    rule_id: str
    times_seen: int  # the new count
    disable: bool


Action = NewRule | Strengthen | Weaken


def day_class(started_at: datetime, timezone: str) -> int:
    """Weekday drives teach weekday rules; weekend drives teach weekend rules."""
    weekday = started_at.astimezone(zone(timezone)).weekday()
    return WORK_WEEK_MASK if weekday < 5 else WEEKEND_MASK


def local_minute(started_at: datetime, timezone: str) -> int:
    local = started_at.astimezone(zone(timezone))
    return local.hour * 60 + local.minute


def plan_learning(
    trip: TripInfo, tag: str | None, book: RuleBook, pair: SplitPair | None = None
) -> list[Action]:
    """What the user's answer `tag` for `trip` should change in the rules."""
    if tag is None:
        return []
    actions: list[Action] = []
    if pair is not None:
        actions.extend(_learn_stop(trip, tag, book, pair))
    actions.extend(_learn_route(trip, tag, book))
    return actions


def _learn_route(trip: TripInfo, tag: str, book: RuleBook) -> list[Action]:
    start, end = trip.start_place_id, trip.end_place_id
    if start not in book.places or end not in book.places:
        return []
    if start == end:
        return []  # a loop can hide a client visit
    if tag == "commute" and commute_schedule(trip, book) is not None:
        return []  # the commute rule already says so

    mask = day_class(trip.started_at, book.timezone)
    minute = local_minute(trip.started_at, book.timezone)
    learned = [
        r
        for r in book.rules
        if r.source == "learned"
        and r.enabled
        and r.kind == "route"
        and (r.start_place_id, r.end_place_id) == (start, end)
        and r.weekday_mask == mask
    ]
    actions: list[Action] = []
    strengthened = False
    for rule in sorted(learned, key=lambda r: r.id):
        if rule.tag == tag:
            if not strengthened and _near(rule, minute):
                lo, hi = _widen(rule, minute)
                actions.append(Strengthen(rule.id, lo, hi))
                strengthened = True
        elif _covers(rule, minute):
            times = rule.times_seen // 2
            actions.append(Weaken(rule.id, times_seen=times, disable=times < 1))
    if not strengthened:
        lo, hi = _pad(minute)
        actions.append(
            NewRule(
                kind="route",
                tag=tag,
                start_place_id=start,
                end_place_id=end,
                weekday_mask=mask,
                start_minute=lo,
                end_minute=hi,
            )
        )
    return actions


def _learn_stop(trip: TripInfo, tag: str, book: RuleBook, pair: SplitPair) -> list[Action]:
    """What an answer on a stop's leg does to learned stops: it only ever turns them off."""
    stop_id = pair.stop_place_id
    if tag == "commute" or stop_id is None or stop_id not in book.places:
        return []
    journey = pair.journey
    if commute_schedule(journey, book) is None:
        return []
    if stop_id in (journey.start_place_id, journey.end_place_id):
        return []
    if None in (trip.start_place_id, trip.end_place_id):
        return []
    # A stop rule covers its place in both directions, whichever leg it was learned from.
    return [
        Weaken(r.id, times_seen=0, disable=True)
        for r in book.rules
        if r.source == "learned"
        and r.enabled
        and r.kind == "commute_stop"
        and r.place_id == stop_id
    ]


def _covers(rule: RuleInfo, minute: int) -> bool:
    if rule.start_minute is None or rule.end_minute is None:
        return True
    return rule.start_minute <= minute <= rule.end_minute


def _near(rule: RuleInfo, minute: int) -> bool:
    if rule.start_minute is None or rule.end_minute is None:
        return True
    return rule.start_minute - NEAR_MINUTES <= minute <= rule.end_minute + NEAR_MINUTES


def _pad(minute: int) -> tuple[int, int]:
    return max(0, minute - LEARN_PAD_MINUTES), min(LAST_MINUTE, minute + LEARN_PAD_MINUTES)


def _widen(rule: RuleInfo, minute: int) -> tuple[int | None, int | None]:
    if rule.start_minute is None or rule.end_minute is None:
        return rule.start_minute, rule.end_minute
    lo, hi = _pad(minute)
    return min(rule.start_minute, lo), max(rule.end_minute, hi)
