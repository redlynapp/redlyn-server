"""Small conversions shared by places, work schedules and sorting rules.

- Weekdays travel as lowercase three-letter strings ("mon"...) and are stored as a bit mask
  (bit 0 = Monday ... bit 6 = Sunday), the same bits Python's date.weekday() numbers.
- Local clock times travel as "HH:MM" and sorting rules store them as minutes after midnight.
- Distances: haversine on a sphere, plenty for "is this point inside a 150 m place".
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..core import ids

WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
WORK_WEEK_MASK = 0b0011111  # Mon-Fri
WEEKEND_MASK = 0b1100000  # Sat, Sun
ALL_DAYS_MASK = 0b1111111

_HHMM = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")

EARTH_RADIUS_M = 6_371_008.8
METERS_PER_MILE = 1609.344


def weekdays_to_mask(days: Iterable[str]) -> int:
    mask = 0
    for day in days:
        mask |= 1 << WEEKDAYS.index(day)
    return mask


def mask_to_weekdays(mask: int) -> list[str]:
    return [day for index, day in enumerate(WEEKDAYS) if mask & (1 << index)]


def weekday_bit(weekday: int) -> int:
    """The mask bit for a date.weekday() number (0 = Monday)."""
    return 1 << weekday


def parse_hhmm(text: str) -> int:
    """'08:30' -> 510 minutes after midnight. Raises ValueError for anything else."""
    match = _HHMM.match(text)
    if match is None:
        raise ValueError("use 24-hour HH:MM, e.g. 08:00")
    return int(match.group(1)) * 60 + int(match.group(2))


def format_hhmm(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def check_hhmm(text: str) -> str:
    parse_hhmm(text)
    return text


def check_timezone(name: str) -> str:
    """An IANA zone name the server knows ("America/Los_Angeles"). Raises ValueError otherwise."""
    if not name or len(name) > 64 or name.startswith(("/", ".")) or ".." in name:
        raise ValueError("use an IANA time zone, e.g. America/Los_Angeles")
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        raise ValueError("use an IANA time zone, e.g. America/Los_Angeles") from None
    return name


def zone(name: str | None) -> ZoneInfo:
    """The zone for a stored name, falling back to UTC for anything unusable."""
    try:
        return ZoneInfo(name or "UTC")
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return ZoneInfo("UTC")


def canonical_uuid(value: str) -> str:
    """Lowercase, hyphenated form. Swift sends uppercase; the server keeps one spelling."""
    return ids.canonical_uuid(value)


def distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in meters (haversine)."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = p2 - p1
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(a)))


def distance_miles(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    return distance_m(lat1, lon1, lat2, lon2) / METERS_PER_MILE
