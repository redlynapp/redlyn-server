"""A trip's real geometry, read out of an export's static-map URL, without ever calling it.

A "Map Image URL" column is a static-map request whose query carries the drive:
`path=weight:8|color:#...|enc:<Google encoded polyline, precision 5>` and two
`markers=...|lat,lon` (start, end). This is an undocumented property of the export and may change,
so anything unexpected just means no geometry for that row, never a row error.

The URL belongs to the app that made the export. So it's never called, stored, logged or
returned: only numbers come out of here, and the line is encoded again from those numbers, so no
text of the URL can pass through.

Not urllib's URL parser: a color's "#" would read as a fragment, and "|" is a valid polyline
character, so the line is everything from the first "enc:" up to "&" (which no polyline contains).
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from urllib.parse import unquote

Point = tuple[float, float]

MAX_URL_CHARS = 200_000
MAX_ROUTE_POINTS = 2_000
"""More than this is simplified to it. A drive's map never needs more, and it bounds a bad file."""

_ENC = re.compile(r"enc(?::|%3A)", re.IGNORECASE)
_MARKER = re.compile(r"[?&]markers=([^&]*)")


@dataclass(frozen=True)
class Geometry:
    start: Point | None
    end: Point | None
    polyline: str | None  # re-encoded from the decoded numbers; never the URL's text
    points: int


def parse_map_url(value: str | None) -> Geometry | None:
    """The geometry in a map URL, or None. Never raises on bad input."""
    if not value or len(value) > MAX_URL_CHARS:
        return None
    text = value.strip()
    route = _route(text)
    markers = _markers(text)
    if route:
        start, end = route[0], route[-1]
    elif markers:
        start, end = markers[0], markers[-1] if len(markers) > 1 else None
    else:
        return None
    if route and len(route) > MAX_ROUTE_POINTS:
        route = simplify(route, MAX_ROUTE_POINTS)
    keep = route if route and len(route) >= 2 else None
    return Geometry(start, end, encode_polyline(keep) if keep else None, len(keep) if keep else 0)


def _route(text: str) -> list[Point] | None:
    match = _ENC.search(text)
    if match is None:
        return None
    # Cut first, then unescape: "&" ends it in the URL as written, and an escaped "|" or "`" inside
    # the line is common ("%" itself is never a polyline character).
    return decode_polyline(unquote(text[match.end() :].split("&", 1)[0]))


def _markers(text: str) -> list[Point]:
    found = []
    for match in _MARKER.finditer(text):
        pair = unquote(match[1]).rsplit("|", 1)[-1].split(",")
        if len(pair) != 2:
            continue
        try:
            point = (float(pair[0]), float(pair[1]))
        except ValueError:
            continue
        if _valid(*point):
            found.append(point)
    return found


def _valid(lat: float, lon: float) -> bool:
    return (
        math.isfinite(lat)
        and math.isfinite(lon)
        and -90 <= lat <= 90
        and -180 <= lon <= 180
        and not (lat == 0 and lon == 0)
    )


def decode_polyline(text: str) -> list[Point] | None:
    """Precision 5. None when any part of it isn't a polyline: truncated, an illegal character, or
    a point off the globe."""
    points: list[Point] = []
    lat = lon = 0
    index, length = 0, len(text)
    while index < length:
        for axis in (0, 1):
            shift = result = 0
            while True:
                if index >= length:
                    return None
                code = ord(text[index]) - 63
                index += 1
                if code < 0 or code > 63:
                    return None
                result |= (code & 0x1F) << shift
                shift += 5
                if code < 0x20:
                    break
                if shift > 35:
                    return None
            delta = ~(result >> 1) if result & 1 else result >> 1
            if axis == 0:
                lat += delta
            else:
                lon += delta
        point = (lat / 1e5, lon / 1e5)
        if not _valid(*point):
            return None
        points.append(point)
    return points or None


def encode_polyline(points: list[Point]) -> str:
    out: list[str] = []
    last_lat = last_lon = 0
    for lat, lon in points:
        ilat, ilon = round(lat * 1e5), round(lon * 1e5)
        for delta in (ilat - last_lat, ilon - last_lon):
            value = ~(delta << 1) if delta < 0 else delta << 1
            while value >= 0x20:
                out.append(chr((0x20 | (value & 0x1F)) + 63))
                value >>= 5
            out.append(chr(value + 63))
        last_lat, last_lon = ilat, ilon
    return "".join(out)


def simplify(points: list[Point], limit: int) -> list[Point]:
    """At most `limit` points, keeping the ends and the sharpest bends (Douglas-Peucker, widening
    the tolerance until it fits). Deterministic."""
    if len(points) <= limit:
        return points
    tolerance = 1e-5
    kept = points
    while len(kept) > limit:
        kept = _douglas_peucker(points, tolerance)
        tolerance *= 2
    return kept


def _douglas_peucker(points: list[Point], tolerance: float) -> list[Point]:
    keep = {0, len(points) - 1}
    stack = [(0, len(points) - 1)]
    while stack:
        first, last = stack.pop()
        if last <= first + 1:
            continue
        ax, ay = points[first]
        bx, by = points[last]
        dx, dy = bx - ax, by - ay
        norm = dx * dx + dy * dy
        worst, worst_at = -1.0, -1
        for i in range(first + 1, last):
            px, py = points[i]
            if norm == 0:
                dist = (px - ax) ** 2 + (py - ay) ** 2
            else:
                t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / norm))
                dist = (px - ax - t * dx) ** 2 + (py - ay - t * dy) ** 2
            if dist > worst:
                worst, worst_at = dist, i
        if worst > tolerance * tolerance:
            keep.add(worst_at)
            stack.append((first, worst_at))
            stack.append((worst_at, last))
    return [points[i] for i in sorted(keep)]
