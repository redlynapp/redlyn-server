"""Bounded CSV parsing, header detection and strict local wall-clock conversion.

The columns it understands are listed in docs/API.md, Import.
No input text is logged, evaluated, geocoded or used as a path.

Redlyn's own spreadsheet export (reports/csv_export.py) comes back through here: a file with the
exact-time column is one of ours, and reads back to the same drives (see _exact_times).
"""

from __future__ import annotations

import csv
import io
import logging
import math
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from ..driving.pushing import invalid
from ..driving.units import check_timezone
from ..trips.records import EARLIEST_TRIP, LATEST_TRIP, MAX_TRIP_LENGTH, MAX_TRIP_MILES
from .mapurl import parse_map_url
from .zones import row_zone

log = logging.getLogger("redlyn.importer")

MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_ROWS = 50_000
HEADER_SCAN = 200
"""Records read looking for the header row. Everlance puts 30 records before it (a banner, ads,
tips, the account, the date range and a summary table with a row per purpose), so a longer
summary pushes it further down. Only a row with miles and both ends' times is a header."""
# Alias priority matters: full addresses win over Everlance's short From/To labels.
ALIASES = {
    "startedAt": ("startedat", "startdate", "startdatetime"),
    "endedAt": ("endedat", "enddate", "enddatetime"),
    "date": ("date", "tripdate", "drivedate"),
    "startTime": ("timestarted", "starttime"),
    "endTime": ("timeended", "endtime"),
    "startAddress": (
        "fromfulladdress",
        "startaddress",
        "fromaddress",
        "startlocation",
        "from",
        "start",
    ),
    "endAddress": (
        "tofulladdress",
        "endaddress",
        "toaddress",
        "endlocation",
        "stoplocation",
        "to",
        "stop",
        "destination",
    ),
    "miles": ("miles", "distance", "distancemiles", "mileage", "totalmiles"),
    "vehicle": ("vehicle", "car", "carname"),
    "classification": (
        "classification",
        "category",
        "drivecategory",
        "drivetype",
        "tag",
        "purpose",
    ),
    # A business purpose in words. "Purpose" is this only when another column is the category:
    # in Everlance's export it is the category, in MileIQ's it's the words (detect_header).
    "purposeText": ("trippurpose", "businesspurpose", "purpose"),
    "notes": ("notes", "note"),
    "parking": ("parking",),
    "tolls": ("tolls",),
    "startLat": ("startlatitude", "startlat"),
    "startLon": ("startlongitude", "startlon", "startlng"),
    "endLat": ("endlatitude", "endlat"),
    "endLon": ("endlongitude", "endlon", "endlng"),
    "timeZone": ("timezone",),
    # Read for its geometry and thrown away: the URL itself is never kept or called (mapurl.py).
    "mapImage": ("mapimageurl",),
    # Only Redlyn's own spreadsheet has these. They carry what its friendlier columns round off.
    "exactStart": ("startedatutc",),
    "exactEnd": ("endedatutc",),
    "exactMiles": ("milesexact",),
    "estimatedMiles": ("estimatedmiles",),
    "source": ("source",),
}
OWN_FILE_FIELDS = ("exactEnd", "exactMiles", "estimatedMiles", "source")
"""Read only in a file with the exact start time: "Source" means nothing in anyone else's."""
RAW_TEXT_FIELDS = ("startAddress", "endAddress", "vehicle", "notes", "purposeText")
MILES_SOURCES = {"gps": "gps", "route": "route", "manual": "manual"}
EXCEL_STARTS = (b"PK\x03\x04", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1")
"""An .xlsx (a zip) and an old .xls. MileIQ's "CSV" download can be an Excel file."""
_ESCAPED_TEXT = re.compile(r"^'(?='*[=+\-@\t\r\n])")
TOTALS = ("total", "totals")


def header_key(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.casefold())


@dataclass(frozen=True)
class ParsedTrip:
    row_number: int
    started_at: datetime
    ended_at: datetime
    miles: float
    start_address: str | None
    end_address: str | None
    vehicle: str
    classification: str
    notes: str | None
    start_lat: float | None = None
    start_lon: float | None = None
    end_lat: float | None = None
    end_lon: float | None = None
    route: str | None = None
    route_points: int | None = None
    purpose: str | None = None
    miles_source: str | None = None  # from Redlyn's own spreadsheet; anything else is typed-in
    estimated_miles: float | None = None  # also only from Redlyn's own spreadsheet


@dataclass
class ParsedFile:
    trips: list[ParsedTrip]
    errors: list[dict]
    total_rows: int
    column_map: dict[str, str]


def parse_csv(data: bytes, tz: ZoneInfo, column_map: dict[str, str]) -> ParsedFile:
    if data.startswith(EXCEL_STARTS):
        raise invalid("file: That's an Excel file. Save it as CSV (UTF-8), then import that.")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise invalid("file: Save the CSV as UTF-8 and try again.") from None
    if "\x00" in text:
        raise invalid("file: This isn't a text CSV.")
    if set(column_map) - ALIASES.keys():
        raise invalid("columnMap: One of the destination fields isn't supported.")
    # Detect comma, tab or semicolon even when a report preamble comes before the header.
    for delimiter in (",", ";", "\t"):
        reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True)
        found_header = False
        try:
            for _ in range(HEADER_SCAN):
                header = next(reader, None)
                if header is None:
                    break
                mapping = detect_header(header, column_map)
                if mapping is not None:
                    found_header = True
                    return _read_rows(reader, header, mapping, tz, delimiter)
        except csv.Error:
            if found_header:
                raise invalid("file: The CSV has broken quoting or an oversized field.") from None
            # A quoted semicolon/tab header is invalid under the comma dialect. Try the next.
            continue
    raise invalid("file: Couldn't find the trip headers. Supply columnMap for this CSV.")


def detect_header(header: list[str], overrides: dict[str, str]) -> dict[str, int] | None:
    keys = [header_key(cell) for cell in header]
    mapping = {}
    duplicated = False
    for field, aliases in ALIASES.items():
        options = (header_key(overrides[field]),) if field in overrides else aliases
        for alias in options:
            if alias in keys:
                duplicated = duplicated or keys.count(alias) > 1
                mapping[field] = keys.index(alias)
                break
    times = {"startedAt", "endedAt"} <= mapping.keys() or {
        "date",
        "startTime",
        "endTime",
    } <= mapping.keys()
    if "miles" not in mapping or not times:
        return None  # a title, an ad or a summary table ("", "Miles", "Value") before the header
    if "exactStart" not in mapping:
        for field in OWN_FILE_FIELDS:
            mapping.pop(field, None)
    if "purposeText" in mapping and mapping["purposeText"] in (
        index for field, index in mapping.items() if field != "purposeText"
    ):
        del mapping["purposeText"]  # that column already means something else
    if duplicated:
        raise invalid("file: The CSV has duplicate column names.")
    if not overrides.keys() <= mapping.keys():
        raise invalid("columnMap: A mapped column isn't in the CSV header.")
    # The map link carries the export's own API key: it's read for its line and never kept as text.
    for field, index in mapping.items():
        if field != "mapImage" and keys[index] in ALIASES["mapImage"]:
            raise invalid("columnMap: The map link column can't be imported as text.")
    return mapping


def _read_rows(reader, header, mapping, tz, delimiter) -> ParsedFile:
    result = ParsedFile([], [], 0, {key: header[index] for key, index in mapping.items()})
    keys = [header_key(cell) for cell in header]
    own_file = "exactStart" in mapping
    read = 0
    for row in reader:
        if not row or not any(cell.strip() for cell in row):
            continue
        if _is_totals(row, mapping):
            continue
        result.total_rows += 1
        if result.total_rows > MAX_ROWS:
            raise invalid(f"file: Import at most {MAX_ROWS:,} rows at a time.")
        number = reader.line_num
        try:
            if len(row) != len(header):
                raise ValueError("The number of cells doesn't match the header.")
            values = {key: _cell(row[index], key, own_file) for key, index in mapping.items()}
            # Full-address columns can be blank while the short labels are populated.
            for field, fallback, lat in (
                ("startAddress", "from", "startLat"),
                ("endAddress", "to", "endLat"),
            ):
                if own_file and values.get(lat):
                    continue  # our label for that end is only its coordinates or place name
                if not values.get(field) and fallback in keys:
                    values[field] = _cell(row[keys.index(fallback)], field, own_file)
            trip = _trip(values, number, tz, delimiter)
            result.trips.append(trip)
            read += trip.start_lat is not None or trip.route is not None
        except (ValueError, OverflowError) as error:
            # Specific validation messages never echo potentially private cell contents.
            result.errors.append({"row": number, "message": str(error)})
    if "mapImage" in mapping and result.trips and not read:
        # The column is undocumented and may change (mapurl.py). The drives are fine without it:
        # addresses, no line. This is how anyone would notice. Counts only, never a cell.
        log.warning("Import: none of %d rows had a map line we could read.", len(result.trips))
    return result


def _cell(value: str, field: str, own_file: bool) -> str:
    """A cell's text. Our own file is exact: its text keeps its spaces, and loses the mark that
    stopped a spreadsheet running it as a formula (csv_export.spreadsheet_text)."""
    if own_file and field in RAW_TEXT_FIELDS:
        return _ESCAPED_TEXT.sub("", value)
    return value.strip()


def _is_totals(row: list[str], mapping: dict[str, int]) -> bool:
    """A closing "Totals" line: its first filled cell says so and it has no date of its own."""
    first = next(cell.strip().casefold() for cell in row if cell.strip())
    if first not in TOTALS:
        return False
    index = mapping.get("startedAt", mapping.get("date", 0))
    return index >= len(row) or not re.search(r"\d", row[index])


def _trip(values: dict[str, str], number: int, tz: ZoneInfo, delimiter: str = ",") -> ParsedTrip:
    separate_date = not ("startedAt" in values and "endedAt" in values)
    if not separate_date:
        start = parse_datetime(values["startedAt"])
        end = parse_datetime(values["endedAt"])
    else:
        start = parse_datetime(f"{values['date']} {values['startTime']}")
        end = parse_datetime(f"{values['date']} {values['endTime']}")
    # Everlance gives each row its own zone: a drive while travelling keeps that place's clock.
    tz = _zone(values, tz)
    exact = _exact_times(values, start, end, tz)
    if exact is not None:
        start, end = exact
        if end < start or end - start > MAX_TRIP_LENGTH:
            raise ValueError("The trip end must be after its start and within seven days.")
    else:
        local_end = end
        start, end = in_zone(start, tz), in_zone(end, tz)
        if separate_date and end < start:  # split exports have no separate end date
            end = in_zone(local_end + timedelta(days=1), tz)
        if end < start or end - start > timedelta(days=2):
            raise ValueError("The trip end must be after its start and within two days.")
    # The same bounds as a trip from the phone, so an imported trip can be edited later.
    if not (start >= EARLIEST_TRIP and end <= LATEST_TRIP):
        raise ValueError("The trip must be between 2000 and 2100.")
    miles = _exact_miles(values, parse_miles(values["miles"], delimiter))
    if not math.isfinite(miles) or miles < 0 or miles > MAX_TRIP_MILES:
        raise ValueError(f"Miles must be finite and between 0 and {MAX_TRIP_MILES:,.0f}.")
    for field in ("startAddress", "endAddress", "vehicle", "classification", "purposeText"):
        if len(values.get(field, "")) > 300:
            raise ValueError(f"{field}: Use at most 300 characters.")
    if len(values.get("notes", "")) > 10_000:
        raise ValueError("notes: Use at most 10,000 characters.")
    geometry = parse_map_url(values.get("mapImage"))
    start_point = geometry.start if geometry and geometry.start else (None, None)
    end_point = geometry.end if geometry and geometry.end else (None, None)
    # Coordinates in columns of their own beat the map link's.
    start_point = _point(values, "startLat", "startLon") or start_point
    end_point = _point(values, "endLat", "endLon") or end_point
    notes = "\n".join(filter(None, [values.get("notes"), *_money_notes(values)]))
    return ParsedTrip(
        number,
        start,
        end,
        miles,
        values.get("startAddress") or None,
        values.get("endAddress") or None,
        values.get("vehicle", ""),
        values.get("classification", ""),
        notes or None,
        start_point[0],
        start_point[1],
        end_point[0],
        end_point[1],
        geometry.polyline if geometry else None,
        geometry.points if geometry and geometry.polyline else None,
        values.get("purposeText") or None,
        MILES_SOURCES.get(values.get("source", "").casefold()),
        _estimated_miles(values, miles),
    )


def _zone(values: dict[str, str], default: ZoneInfo) -> ZoneInfo:
    """The row's zone. Our own file writes the account's zone by its tz database name, whatever
    that is, so it's taken at its word ("GMT" is no guess there)."""
    text = values.get("timeZone")
    if text and "exactStart" in values:
        try:
            return ZoneInfo(check_timezone(text))
        except ValueError:
            pass
    return row_zone(text, default)


def _exact_times(
    values: dict[str, str], shown_start: datetime, shown_end: datetime, tz: ZoneInfo
) -> tuple[datetime, datetime] | None:
    """The instants in our own file's UTC columns, or None to use the clock columns. Those can't
    say which 1:30 AM on the night the clocks go back, or a drive of more than a day, and they
    show no seconds. If someone edited the clock columns in a spreadsheet they no longer agree
    with the UTC ones, and what the person can see wins."""
    raw_start, raw_end = values.get("exactStart"), values.get("exactEnd")
    if not raw_start or not raw_end:
        return None
    try:
        start, end = parse_datetime(raw_start), parse_datetime(raw_end)
    except ValueError:
        return None
    if start.tzinfo is None or end.tzinfo is None:
        return None
    local_start, local_end = start.astimezone(tz), end.astimezone(tz)
    if (local_start.date(), local_start.hour, local_start.minute) != (
        shown_start.date(),
        shown_start.hour,
        shown_start.minute,
    ) or (local_end.hour, local_end.minute) != (shown_end.hour, shown_end.minute):
        return None
    return start.astimezone(UTC).replace(microsecond=0), end.astimezone(UTC).replace(microsecond=0)


def _exact_miles(values: dict[str, str], shown: float) -> float:
    """Our own file's full-precision miles, unless the Miles column was edited since."""
    try:
        exact = float(values.get("exactMiles") or "")
    except ValueError:
        return shown
    return exact if f"{exact:.2f}" == f"{shown:.2f}" else shown


def _estimated_miles(values: dict[str, str], miles: float) -> float | None:
    """The part of a drive our own file marks as an estimate. Once the Miles column was edited the
    drive's miles are what someone typed, and the mark no longer describes them."""
    try:
        estimated = float(values.get("estimatedMiles") or "")
        exact = float(values.get("exactMiles") or "")
    except ValueError:
        return None
    if exact != miles or not math.isfinite(estimated) or not 0 < estimated <= miles:
        return None
    if values.get("source", "").casefold() == "manual":
        return None  # typed miles have no estimated part
    return estimated


def _point(values: dict[str, str], lat_field: str, lon_field: str) -> tuple[float, float] | None:
    lat, lon = values.get(lat_field), values.get(lon_field)
    if not lat and not lon:
        return None
    try:
        point = float(lat or ""), float(lon or "")
    except ValueError:
        raise ValueError("Latitude and longitude must be numbers, and both there.") from None
    if not (math.isfinite(point[0]) and math.isfinite(point[1])) or (
        abs(point[0]) > 90 or abs(point[1]) > 180
    ):
        raise ValueError("Latitude must be within 90 degrees and longitude within 180.")
    return point


def _money_notes(values: dict[str, str]) -> list[str]:
    """Parking and tolls have no home on a drive yet, so they stay readable in its notes."""
    lines = []
    for field, label in (("parking", "parking"), ("tolls", "tolls")):
        text = values.get(field, "").replace("$", "").replace(",", "")
        try:
            amount = float(text)
        except ValueError:
            continue
        if math.isfinite(amount) and amount > 0:
            lines.append(f"Imported {label}: ${amount:.2f}")
    return lines


_US_GROUPED = re.compile(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?")
_DECIMAL_COMMA = re.compile(r"\d+,\d+")


def parse_miles(value: str, delimiter: str) -> float:
    """Miles as written in the export. A comma is read only when its meaning is certain.

    - "1,234.5" (US thousands): 1234.5, in any file.
    - "1,234" in a comma-separated file (where it must have been quoted, US style): 1234.
      In a semicolon or tab file it could just as well be 1.234 (a decimal comma), so the row
      is refused rather than guessed: 1,000 times too many miles would go to the tax totals.
    - "12,3" or "12,35" (can't be thousands grouping): a decimal comma, 12.3 or 12.35.
    """
    text = value.strip()
    if "," not in text:
        try:
            return float(text)
        except ValueError:
            raise ValueError("Miles must be a finite, nonnegative number.") from None
    if _US_GROUPED.fullmatch(text):
        if "." in text or delimiter == ",":
            return float(text.replace(",", ""))
        raise ValueError(
            "Miles such as 1,000 could mean one thousand or one. Save the CSV with a decimal "
            "point and no thousands separator, then import it again."
        )
    if _DECIMAL_COMMA.fullmatch(text):
        return float(text.replace(",", "."))
    raise ValueError("Miles must be a finite, nonnegative number.")


def parse_datetime(value: str) -> datetime:
    if not re.search(r"\d:\d", value):
        raise ValueError("A date and time are required for both ends of the trip.")
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        pass
    compact = re.sub(r"\s+(AM|PM)$", r"\1", value, flags=re.IGNORECASE)
    for day_format in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%b %d, %Y", "%B %d, %Y"):
        for time_format in ("%H:%M:%S", "%H:%M", "%I:%M%p", "%I:%M:%S%p"):
            try:
                return datetime.strptime(compact, f"{day_format} {time_format}")
            except ValueError:
                continue
    raise ValueError("Use an ISO timestamp or a US date with a 24-hour or AM/PM time.")


def in_zone(value: datetime, tz: ZoneInfo) -> datetime:
    if value.tzinfo is not None:
        return value.astimezone(UTC).replace(microsecond=0)
    candidates = {
        aware.astimezone(UTC)
        for fold in (0, 1)
        if (aware := value.replace(tzinfo=tz, fold=fold))
        .astimezone(UTC)
        .astimezone(tz)
        .replace(tzinfo=None)
        == value
    }
    if len(candidates) != 1:
        raise ValueError("This local time is ambiguous or missing at DST. Supply a UTC offset.")
    return candidates.pop().replace(microsecond=0)
