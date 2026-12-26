"""Asking AI about drives the rules can't place (docs/API.md, section 6).

The provider's fast tier (core/ai.py) gets the drive, the user's saved places,
work hours and how they tagged their recent drives, and answers with a tag, a confidence and a
one-line reason the user sees on the ask card. The prompt holds place names and addresses, so it
is never logged.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from ..driving.units import format_hhmm, mask_to_weekdays, zone
from ..models import Car, Place, Trip
from .engine import RuleBook

HISTORY_EXAMPLES = 30
HISTORY_ROUTES = 15
MAX_REASON = 300

SYSTEM_PROMPT = """\
You sort car drives for a US mileage log. Every drive gets exactly one tag:

- business: driving for the person's own business (self-employed, Schedule C): to clients and \
job sites, to suppliers and stores for business supplies, and other business errands.
- commute: driving between home and the regular workplace of an employer (a W-2 job).
- personal: everything else. That includes household errands and shopping, family, fun, and \
driving done for an employer other than the commute itself.

You get one drive, the person's saved places (each with a kind: home, work, client, store, \
other), their work hours, and how they tagged their own recent drives. Their past answers for \
the same places and times are the strongest evidence; a client place usually means business. \
The car matters too: a car that usually carries personal drives, perhaps because someone else in \
the household drives it, points to personal.

Answer with:
- tag: business, commute or personal;
- confidence: from 0 to 1, how likely your tag is right. Use 0.9 or more only when the evidence \
clearly points one way. When it's thin or mixed, say so with a low number: the person will be \
asked, which is better than a wrong guess;
- reason: one short sentence for the person, in plain words (under 20 words), e.g. "You tagged \
your last 3 drives to this place as Business.\""""


class SortAnswer(BaseModel):
    tag: Literal["business", "commute", "personal"] = Field(
        description="The drive's tag: business, commute or personal."
    )
    confidence: float = Field(
        ge=0, le=1, description="How likely the tag is right, from 0 (a guess) to 1 (certain)."
    )
    reason: str = Field(description="One short plain-English sentence the person will see.")


@dataclass(frozen=True)
class AiGuess:
    tag: str | None  # None when below the user's bar
    guess: str
    confidence: float
    reason: str


def judge(answer: SortAnswer, ask_below: float) -> AiGuess:
    reason = " ".join(answer.reason.split())[:MAX_REASON] or "AI's best guess."
    confident = answer.confidence >= ask_below
    return AiGuess(
        tag=answer.tag if confident else None,
        guess=answer.tag,
        confidence=round(answer.confidence, 4),
        reason=reason,
    )


def build_prompt(
    trip: Trip,
    book: RuleBook,
    places: Sequence[Place],
    cars: dict[str, Car],
    history: Sequence[Trip],
) -> str:
    """The user turn: the drive, the places, the hours and the history, as plain text."""
    by_id = {p.id: p for p in places}
    tz = book.timezone
    lines = ["The drive to sort:"]
    lines.append(f"- {_when(trip.started_at, tz)} to {_clock(trip.ended_at, tz)} ({tz})")
    lines.append(f"- from: {_end(trip, 'start', by_id)}")
    lines.append(f"- to: {_end(trip, 'end', by_id)}")
    lines.append(f"- distance: {trip.miles:.1f} miles")
    lines.append(f"- car: {_car(trip.car_id, cars)}")

    lines.append("")
    lines.append("Saved places:")
    if places:
        for place in sorted(places, key=lambda p: (p.kind, p.name)):
            lines.append(f"- {place.name} ({place.kind})")
    else:
        lines.append("- none yet")

    lines.append("")
    lines.append("Work hours:")
    if book.schedules:
        for schedule in book.schedules:
            where = by_id[schedule.place_id].name if schedule.place_id in by_id else "work places"
            days = ", ".join(mask_to_weekdays(schedule.weekday_mask))
            lines.append(
                f"- {schedule.label or where}: {days} "
                f"{format_hhmm(schedule.start_minute)}-{format_hhmm(schedule.end_minute)} "
                f"({schedule.timezone}), at {where}"
            )
    else:
        lines.append("- none set")

    lines.append("")
    lines.append("How they tagged their recent drives:")
    if history:
        routes = Counter((_end(t, "start", by_id), _end(t, "end", by_id), t.tag) for t in history)
        lines.append("By route (from -> to: tag x times):")
        for (start, end, tag), count in routes.most_common(HISTORY_ROUTES):
            lines.append(f"- {start} -> {end}: {tag} x{count}")
        lines.append("Most recent first:")
        for past in history[:HISTORY_EXAMPLES]:
            lines.append(
                f"- {_when(past.started_at, tz)}, {_end(past, 'start', by_id)} -> "
                f"{_end(past, 'end', by_id)}, {past.miles:.1f} mi, "
                f"{_car(past.car_id, cars)}: {past.tag}"
            )
    else:
        lines.append("- no answers yet")
    return "\n".join(lines)


def _when(moment: datetime, tz: str) -> str:
    local = moment.astimezone(zone(tz))
    return local.strftime("%a %Y-%m-%d %H:%M")


def _clock(moment: datetime, tz: str) -> str:
    return moment.astimezone(zone(tz)).strftime("%H:%M")


def _end(trip: Trip, end: str, places: dict[str, Place]) -> str:
    place = places.get(getattr(trip, f"{end}_place_id") or "")
    if place is not None:
        return f"{place.name} ({place.kind})"
    address = getattr(trip, f"{end}_address")
    if address:
        return f"{address[:120]} (not a saved place)"
    return "an unsaved spot"


def _car(car_id: str | None, cars: dict[str, Car]) -> str:
    car = cars.get(car_id or "")
    if car is None:
        return "unknown car"
    details = " ".join(str(part) for part in (car.year, car.make, car.model) if part)
    return f"{car.name} ({details})" if details and details != car.name else car.name
