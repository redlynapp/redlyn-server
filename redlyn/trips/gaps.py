"""Stretches of a drive with no GPS, filled in with a map route (docs/API.md, trip, estimatedGaps).

The phone finds the hole between two fixes and asks Apple Maps for the road between them. `miles`
counts the route instead of the straight line, and the record says which part is an estimate. The
route's line is not GPS points: it has no times, it isn't in /points and nothing measures it. When
the server measures a drive again from its points (a split), the points only know the straight
line, so each gap's difference is added back.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import datetime
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel

from ..core.schema import UtcTimestamp
from ..core.timestamps import format_utc, parse_utc

MAX_GAPS = 20
MAX_LINE_POINTS = 1_000
MAX_GAP_MILES = 10_000.0

Latitude = Annotated[float, Field(ge=-90, le=90)]
Longitude = Annotated[float, Field(ge=-180, le=180)]


class GapIn(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, extra="ignore", allow_inf_nan=False)

    started_at: UtcTimestamp
    ended_at: UtcTimestamp
    straight_miles: float = Field(ge=0, le=MAX_GAP_MILES)
    route_miles: float = Field(ge=0, le=MAX_GAP_MILES)
    line: list[tuple[Latitude, Longitude]] = Field(default_factory=list, max_length=MAX_LINE_POINTS)


def stored_gaps(gaps: Sequence[GapIn] | None) -> list[dict[str, Any]] | None:
    """What the trip row keeps, the same shape the record sends. No gaps is null."""
    if not gaps:
        return None
    return [
        {
            "startedAt": format_utc(gap.started_at),
            "endedAt": format_utc(gap.ended_at),
            "straightMiles": gap.straight_miles,
            "routeMiles": gap.route_miles,
            "line": [list(point) for point in gap.line],
        }
        for gap in sorted(gaps, key=lambda g: g.started_at)
    ]


def whole_drive_estimate(
    started_at: datetime, ended_at: datetime, miles: float | None
) -> list[dict[str, Any]] | None:
    """The mark for a drive read back from a spreadsheet: which stretch was missing and the road's
    line aren't in the file, only how many miles are an estimate. It adds nothing to the drive's
    miles (route and straight line are the same), and an empty line draws nothing."""
    if not miles:
        return None
    return [
        {
            "startedAt": format_utc(started_at),
            "endedAt": format_utc(ended_at),
            "straightMiles": miles,
            "routeMiles": miles,
            "line": [],
        }
    ]


def is_whole_drive_mark(gaps: Sequence[dict[str, Any]] | None) -> bool:
    """A mark from a spreadsheet (whole_drive_estimate): no stretch and no road, only miles."""
    return bool(gaps) and all(not gap["line"] for gap in gaps)


def split_whole_drive_mark(
    gaps: Sequence[dict[str, Any]],
    first: tuple[datetime, datetime, float],
    second: tuple[datetime, datetime, float],
) -> tuple[list[dict[str, Any]] | None, list[dict[str, Any]] | None]:
    """The mark for each part of a split, shared out by the parts' miles: which stretch was the
    estimate isn't known, and without it a part would read as all GPS."""
    estimated = sum(gap["routeMiles"] for gap in gaps)
    both = first[2] + second[2]
    share = first[2] / both if both > 0 else 0.5
    return (
        whole_drive_estimate(first[0], first[1], estimated * share),
        whole_drive_estimate(second[0], second[1], estimated * (1 - share)),
    )


def added_miles(gaps: Iterable[dict[str, Any]] | None) -> float:
    """What the routes add to a drive measured from its points."""
    return sum(max(0.0, gap["routeMiles"] - gap["straightMiles"]) for gap in gaps or ())


def gaps_before(gaps: Iterable[dict[str, Any]] | None, at: datetime) -> list[dict[str, Any]]:
    return [gap for gap in gaps or () if parse_utc(gap["endedAt"]) <= at]


def gaps_after(gaps: Iterable[dict[str, Any]] | None, at: datetime) -> list[dict[str, Any]]:
    return [gap for gap in gaps or () if parse_utc(gap["startedAt"]) >= at]
