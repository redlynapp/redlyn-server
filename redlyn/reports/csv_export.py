"""GET /api/reports/trips.csv: one row per trip, oldest first, in the user's local time.

A business drive also gets the IRS rate in force on its local date and its own deduction.

GET /api/reports/trips-spreadsheet.csv (spreadsheet_csv) is the file for moving between apps: the
column names people already know from the big mileage apps, Redlyn's extras at the end, no preamble,
no map links or keys. Redlyn's own importer reads it back to the same drives (importer/parsing.py).
"""

from __future__ import annotations

import csv
import io
import re
from collections.abc import Mapping
from datetime import datetime
from zoneinfo import ZoneInfo

from ..core.timestamps import format_utc
from ..models import Car
from ..settings.rates import RateBook
from .service import SCHEDULE_C_LINE, TripLine, car_name, trip_deduction, trip_from, trip_to

COLUMNS = (
    "date",
    "start_time",
    "end_time",
    "from",
    "to",
    "miles",
    "tag",
    "schedule_c_line",
    "purpose",
    "car",
    "notes",
    "trip_id",
    "irs_rate",
    "deduction",
)

# A cell starting with one of these is a formula to Excel, Numbers and Sheets. Text the user
# typed (or a geocoded address) must never run as one when a preparer opens the file.
_FORMULA_STARTS = ("=", "+", "-", "@", "\t", "\r", "\n")


def safe_text(value: str | None) -> str:
    text = value or ""
    return "'" + text if text.startswith(_FORMULA_STARTS) else text


SPREADSHEET_COLUMNS = (
    "Date",
    "Time Started",
    "Time Ended",
    "Duration (hours)",
    "Time Zone",
    "Miles",
    "From",
    "To",
    "From Full Address",
    "To Full Address",
    "Purpose",
    "Vehicle",
    "Notes",
    "Tags",
    "Value",
    # Redlyn's extras. The exact columns carry what the ones above round off, so nothing is lost
    # on the way back in; an app that doesn't know them ignores them.
    "Start Latitude",
    "Start Longitude",
    "End Latitude",
    "End Longitude",
    "Source",
    "Trip Purpose",
    "Started At (UTC)",
    "Ended At (UTC)",
    "Miles (Exact)",
    # The part of Miles that's a map route standing in for missing GPS; empty for a drive with none.
    "Estimated Miles",
)
SPREADSHEET_PURPOSE = {"business": "Business", "commute": "Commute", "personal": "Personal"}
SPREADSHEET_SOURCE = {"gps": "GPS", "route": "Route", "manual": "Manual"}
_NEEDS_MARK = re.compile(r"'*[=+\-@\t\r\n]")


def spreadsheet_text(value: str | None) -> str:
    """Like safe_text, and reversible: text that already starts with marks gets one more, so the
    importer's taking one off gives back exactly what was there. No NUL: it isn't CSV text."""
    text = (value or "").replace("\x00", "")
    return "'" + text if _NEEDS_MARK.match(text) else text


def _clock(value: datetime) -> str:
    return f"{value.hour % 12 or 12}:{value.minute:02d} {'AM' if value.hour < 12 else 'PM'}"


def _number(value: float | None) -> str:
    return "" if value is None else repr(value)  # the shortest text that reads back the same


def spreadsheet_csv(
    trips: list[TripLine],
    *,
    zone: ZoneInfo,
    places: Mapping[str, str],
    cars: Mapping[str, Car],
    rates: RateBook,
) -> str:
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(SPREADSHEET_COLUMNS)
    for trip in trips:
        started = trip.started_at.astimezone(zone)
        ended = trip.ended_at.astimezone(zone)
        priced = trip_deduction(trip, rates)
        car = cars.get(trip.car_id) if trip.car_id else None
        writer.writerow(
            (
                started.date().isoformat(),
                _clock(started),
                _clock(ended),
                f"{(trip.ended_at - trip.started_at).total_seconds() / 3600:.2f}",
                zone.key,
                f"{trip.miles:.2f}",
                spreadsheet_text(trip_from(trip, places)),
                spreadsheet_text(trip_to(trip, places)),
                spreadsheet_text(trip.start_address),
                spreadsheet_text(trip.end_address),
                SPREADSHEET_PURPOSE.get(trip.tag or "", ""),
                spreadsheet_text(car.name if car is not None else None),
                spreadsheet_text(trip.notes),
                "",  # Redlyn has no tags of its own; other apps expect the column
                f"{priced[1] / 100:.2f}" if priced else "",
                _number(trip.start_lat),
                _number(trip.start_lon),
                _number(trip.end_lat),
                _number(trip.end_lon),
                SPREADSHEET_SOURCE.get(trip.miles_source, ""),
                spreadsheet_text(trip.purpose),
                format_utc(trip.started_at),
                format_utc(trip.ended_at),
                _number(trip.miles),
                _number(trip.estimated_miles),
            )
        )
    return out.getvalue()


def trips_csv(
    trips: list[TripLine],
    *,
    zone: ZoneInfo,
    places: Mapping[str, str],
    cars: Mapping[str, Car],
    rates: RateBook,
) -> str:
    out = io.StringIO()
    writer = csv.writer(out)  # RFC 4180: quotes where needed, CRLF line ends
    writer.writerow(COLUMNS)
    for trip in trips:
        started = trip.started_at.astimezone(zone)
        ended = trip.ended_at.astimezone(zone)
        tag = trip.tag if trip.tag in SCHEDULE_C_LINE else ""
        priced = trip_deduction(trip, rates)
        writer.writerow(
            (
                started.date().isoformat(),
                started.strftime("%H:%M"),
                ended.strftime("%H:%M"),
                safe_text(trip_from(trip, places)),
                safe_text(trip_to(trip, places)),
                f"{trip.miles:.2f}",
                tag,
                SCHEDULE_C_LINE.get(tag, ""),
                safe_text(trip.purpose),
                safe_text(car_name(cars, trip.car_id)),
                safe_text(trip.notes),
                trip.id,
                f"{priced[0] / 1000:.3f}" if priced else "",
                f"{priced[1] / 100:.2f}" if priced else "",
            )
        )
    return out.getvalue()
