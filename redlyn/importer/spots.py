"""Spots: nearby import endpoints read as one place, for review grouping and place matching.

With real coordinates (the export's map URL, importer.mapurl) a spot is simply a distance: the most
visited points first, anything within GEO_RADIUS_M of one joins it, and a saved place matches by its
circle, as a live drive does.

That geometry is an undocumented property of the export, so a row without it falls back to the
address. Everlance's addresses come from reverse geocoding a GPS fix, so one driveway shows up as
4600, 4604 or 4618 Example St, and an exact-address match finds a fraction of the drives. So without
coordinates, nearness is read from the address itself:

- An endpoint is a house number on a street in an area (the ZIP code, or without one the next
  part of the address), or, with no house number, a name in an area ("Costco Wholesale, ...").
  An address that is only a town ("Springfield, CA, United States, 90000", what Everlance writes
  when it found no street) is no spot: it groups only with the same text and matches a saved
  place only by that exact text.
  Streets and names use the importer's normalization plus a few more street-type abbreviations,
  so "Example Parkway" and "Example Pkwy" are the same street.
- Numbered endpoints on the same street and area within RADIUS house numbers of each other's
  anchor are one spot: either side of the street, and across a hundred-block. The anchors are the
  most visited numbers first, so a spot is centered where the drives really go. Named endpoints
  are one spot per name and area. A different ZIP is a different spot.
- A spot's label is "around 4600 block of Example St" (or the name), never more exact.

Grouping only suggests: nothing is tagged until the user answers. A saved place matches the
endpoints of its own address's spot, and of spots the user attached to it in review.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import uuid
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from functools import lru_cache
from typing import Literal

from ..driving.units import distance_m
from .matching import normalize, unique_names

GEO_RADIUS_M = 150.0
"""Endpoints within this of a spot's center are one spot: the same size as a saved place's default
circle, so a spot is what a place would match. It covers the usual GPS spread at a fixed place."""

NEAR_PLACE_M = 300.0
"""A real endpoint outside a Home or Work circle but within this of it still links to the place,
as a nearby match: a commute through one waits on the review's card instead of being tagged. Much
farther out, another place starts."""

RADIUS = 150
"""House numbers this far from a spot's anchor are the same spot. US numbering usually runs
100 to a block, so this is a block and a half either way: a house and its neighbors, both sides
of the street, a lot with a gate on the next block."""

STREET_WORDS = {
    "parkway": "pkwy",
    "highway": "hwy",
    "circle": "cir",
    "terrace": "ter",
    "trail": "trl",
    "square": "sq",
    "expressway": "expy",
    "freeway": "fwy",
    "plaza": "plz",
    "alley": "aly",
}

_HOUSE = re.compile(r"(\d{1,6})(?:\s*-\s*\d{1,6})?[a-z]?\s+(.+)", re.IGNORECASE)
_UNIT = re.compile(r"\s+(?:#|apt\b|unit\b|ste\b|suite\b)\s*[\w-]+$", re.IGNORECASE)
_ZIP = re.compile(r"\b(\d{5})(?:-\d{4})?\b")
_STATE = re.compile(r"([A-Z]{2})(?:\s+\d{5}(?:-\d{4})?)?")
_ZIP_ONLY = re.compile(r"\d{5}(?:-\d{4})?")
_TRAILING_ZIP = re.compile(r"\s+\d{5}(?:-\d{4})?$")
_STATE_NAMES = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR", "california": "CA",
    "colorado": "CO", "connecticut": "CT", "delaware": "DE", "district of columbia": "DC",
    "florida": "FL", "georgia": "GA", "hawaii": "HI", "idaho": "ID", "illinois": "IL",
    "indiana": "IN", "iowa": "IA", "kansas": "KS", "kentucky": "KY", "louisiana": "LA",
    "maine": "ME", "maryland": "MD", "massachusetts": "MA", "michigan": "MI", "minnesota": "MN",
    "mississippi": "MS", "missouri": "MO", "montana": "MT", "nebraska": "NE", "nevada": "NV",
    "new hampshire": "NH", "new jersey": "NJ", "new mexico": "NM", "new york": "NY",
    "north carolina": "NC", "north dakota": "ND", "ohio": "OH", "oklahoma": "OK", "oregon": "OR",
    "pennsylvania": "PA", "rhode island": "RI", "south carolina": "SC", "south dakota": "SD",
    "tennessee": "TN", "texas": "TX", "utah": "UT", "vermont": "VT", "virginia": "VA",
    "washington": "WA", "west virginia": "WV", "wisconsin": "WI", "wyoming": "WY",
}  # fmt: skip


def _region(part: str) -> str | None:
    """Whether an address part is a ZIP, state or country, and the state's letters if it's one
    ("" for the rest). None for anything else, such as a town."""
    text = part.strip()
    if _ZIP_ONLY.fullmatch(text):
        return ""
    state = _STATE.fullmatch(text)
    if state:
        return state[1]
    words = " ".join(text.casefold().split())
    if words in _STATE_NAMES:
        return _STATE_NAMES[words]
    # "United States", "United States of America", and the territories geocoders write that way.
    return "" if words in ("usa", "us") or words.startswith("united states") else None


@dataclass(frozen=True)
class Town:
    key: str  # the normalized name and state
    name: str  # as written


@lru_cache(maxsize=8192)
def town_of(address: str | None) -> Town | None:
    """The town in an address: the last part before the state, country and ZIP, also when it's
    all the address has ("Springfield, CA, United States, 90000"). None without one."""
    parts = [part.strip() for part in (address or "").split(",") if part.strip()]
    state = ""
    while parts and (region := _region(parts[-1])) is not None:
        state = region or state
        parts.pop()
    if not parts or (len(parts) == 1 and _HOUSE.fullmatch(parts[0])):
        return None
    name = _TRAILING_ZIP.sub("", parts[-1])
    key = normalize(name)
    return Town(f"{key}|{state}", name) if key else None


@dataclass(frozen=True)
class Endpoint:
    # "town": only a town, state and ZIP (Everlance's address when it couldn't find a street).
    # It's no spot: thousands of different places share it.
    kind: Literal["number", "name", "town"]
    words: str  # the street (kind "number") or the name, normalized
    area: str  # the ZIP code, or the normalized part after the street
    number: int | None
    display: str  # the street or name as written

    @property
    def area_key(self) -> str:
        """A hash of the street (or name) and area: what review attachments store, so the
        server keeps no second copy of the address text."""
        return hashlib.sha256(json.dumps([self.kind, self.words, self.area]).encode()).hexdigest()


def street_words(value: str) -> str:
    return " ".join(STREET_WORDS.get(word, word) for word in normalize(value).split())


@lru_cache(maxsize=8192)
def parse(address: str | None) -> Endpoint | None:
    parts = [part.strip() for part in (address or "").split(",") if part.strip()]
    if not parts:
        return None
    area = ""
    for part in reversed(parts[1:]):  # the first part's number can be five digits too
        found = _ZIP.findall(part)
        if found:
            area = found[-1]
            break
    if not area and len(parts) > 1:
        area = normalize(parts[1])
    head = parts[0]
    house = _HOUSE.fullmatch(head)
    if house:
        street = _UNIT.sub("", house[2]).strip()
        words = street_words(street)
        if words and not words.isdigit():
            return Endpoint("number", words, area, int(house[1]), street)
    name = normalize(head)
    if not name:
        return None
    if len(parts) > 1 and _region(parts[1]) is not None:
        return Endpoint("town", name, area, None, head)
    return Endpoint("name", name, area, None, head)


@dataclass(frozen=True)
class Spot:
    key: str  # stable for the same endpoints: what clusters group by
    area_key: str
    anchor: int | None
    label: str  # "around 4600 block of Example St", or the name
    query: str  # the spot's most visited address as written: what the phone geocodes
    lat: float | None = None  # with real coordinates: the center, so nothing is geocoded
    lon: float | None = None
    radius_m: float | None = None

    @property
    def lo(self) -> int | None:
        return None if self.anchor is None else max(0, self.anchor - RADIUS)

    @property
    def hi(self) -> int | None:
        return None if self.anchor is None else self.anchor + RADIUS

    def id(self, batch_id: str) -> str:
        return str(uuid.uuid5(uuid.UUID(batch_id), self.key))


class SpotIndex:
    """The spots of a set of endpoints (one import batch's): each an address, or (address, lat,
    lon). Endpoints with coordinates group by distance, the rest by their address. Deterministic:
    the same endpoints always give the same spots, whatever their order."""

    def __init__(self, endpoints: Iterable) -> None:
        addresses: list[str | None] = []
        located: list[tuple[str | None, float, float]] = []
        for item in endpoints:
            address, lat, lon = item if isinstance(item, tuple) else (item, None, None)
            if lat is not None and lon is not None:
                located.append((address, lat, lon))
            else:
                addresses.append(address)
        self._geo = _GeoSpots(located)
        seen: Counter[str] = Counter(a.strip() for a in addresses if a and a.strip())
        numbers: dict[str, Counter[int]] = defaultdict(Counter)
        texts: dict[tuple[str, int | None], Counter[str]] = defaultdict(Counter)
        displays: dict[tuple[str, int | None], Counter[str]] = defaultdict(Counter)
        self._endpoints: dict[str, Endpoint] = {}
        for text, count in seen.items():
            endpoint = parse(text)
            if endpoint is None or endpoint.kind == "town":
                continue
            area = endpoint.area_key
            self._endpoints[area] = endpoint
            if endpoint.number is not None:
                numbers[area][endpoint.number] += count
            texts[(area, endpoint.number)][text] += count
            displays[(area, endpoint.number)][endpoint.display] += count
        # Anchors: the most visited numbers first; a number within RADIUS of an anchor joins
        # the nearest one (the lower on a tie).
        self._anchors: dict[str, list[int]] = {}
        self._spots: dict[tuple[str, int | None], Spot] = {}
        for area, counts in numbers.items():
            anchors: list[int] = []
            for number, _ in sorted(counts.items(), key=lambda item: (-item[1], item[0])):
                if _nearest(anchors, number) is None:
                    anchors.append(number)
            self._anchors[area] = sorted(anchors)
        spot_texts: dict[tuple[str, int | None], Counter[str]] = defaultdict(Counter)
        spot_displays: dict[tuple[str, int | None], Counter[str]] = defaultdict(Counter)
        for (area, number), counter in texts.items():
            anchor = None if number is None else _nearest(self._anchors[area], number)
            spot_texts[(area, anchor)].update(counter)
            spot_displays[(area, anchor)].update(displays[(area, number)])
        for (area, anchor), counter in spot_texts.items():
            # The phone geocodes the anchor's own address: the most visited one.
            query = _top(texts.get((area, anchor)) or counter)
            display = _top(spot_displays[(area, anchor)])
            self._spots[(area, anchor)] = _make_spot(self._endpoints[area], anchor, query, display)

    def spot(
        self, address: str | None, lat: float | None = None, lon: float | None = None
    ) -> Spot | None:
        """The spot an endpoint belongs to, also for one this index hasn't seen (another batch's
        drive, a trip recorded by the phone): the nearest within the radius."""
        if lat is not None and lon is not None:
            return self._geo.spot(lat, lon)
        endpoint = parse(address)
        if endpoint is None or endpoint.kind == "town":
            return None
        area = endpoint.area_key
        if endpoint.number is None:
            return self._spots.get((area, None))
        anchor = _nearest(self._anchors.get(area, []), endpoint.number)
        return None if anchor is None else self._spots.get((area, anchor))

    def spots(self) -> list[Spot]:
        return [*self._spots.values(), *self._geo.spots()]


class _GeoSpots:
    """Spots by distance: rounded points by how often they're visited, each joining the nearest
    center within GEO_RADIUS_M or starting a new one. A grid keeps the lookup near-constant."""

    def __init__(self, located: list[tuple[str | None, float, float]]) -> None:
        self._radius = GEO_RADIUS_M
        self._cell_lat = self._radius / 110_000
        widest = max((abs(lat) for _a, lat, _l in located), default=0.0)
        self._cell_lon = self._cell_lat / max(math.cos(math.radians(min(widest, 85.0))), 0.05)
        buckets: Counter[tuple[float, float]] = Counter(
            (round(lat, 4), round(lon, 4)) for _a, lat, lon in located
        )
        self._grid: dict[tuple[int, int], list[tuple[float, float]]] = defaultdict(list)
        centers: list[tuple[float, float]] = []
        for point, _count in sorted(buckets.items(), key=lambda item: (-item[1], item[0])):
            if self._nearest(*point) is None:
                centers.append(point)
                self._grid[self._cell(*point)].append(point)
        texts: dict[tuple[float, float], Counter[str]] = defaultdict(Counter)
        for address, lat, lon in located:
            center = self._nearest(lat, lon)
            if center is not None and address and address.strip():
                texts[center][address.strip()] += 1
        self._spots = {
            center: _geo_spot(center, texts.get(center, Counter()), self._radius)
            for center in centers
        }

    def _cell(self, lat: float, lon: float) -> tuple[int, int]:
        return (math.floor(lat / self._cell_lat), math.floor(lon / self._cell_lon))

    def _nearest(self, lat: float, lon: float) -> tuple[float, float] | None:
        row, column = self._cell(lat, lon)
        best, best_distance = None, math.inf
        for r in (row - 1, row, row + 1):
            for c in (column - 1, column, column + 1):
                for center in self._grid.get((r, c), ()):
                    distance = distance_m(lat, lon, *center)
                    if distance <= self._radius and (distance, center) < (
                        best_distance,
                        best or center,
                    ):
                        best, best_distance = center, distance
        return best

    def spot(self, lat: float, lon: float) -> Spot | None:
        center = self._nearest(lat, lon)
        return None if center is None else self._spots.get(center)

    def spots(self) -> list[Spot]:
        return list(self._spots.values())


def _geo_spot(center: tuple[float, float], texts: Counter[str], radius: float) -> Spot:
    """Named as an address spot would be, from what the export calls the place most often."""
    query = _top(texts)
    endpoint = parse(query)
    if endpoint is not None and endpoint.number is not None:
        label = f"around {endpoint.number // 100 * 100} block of {endpoint.display}"
    elif endpoint is not None and endpoint.kind == "town":
        label = f"a spot in {endpoint.display}"
    elif endpoint is not None:
        label = endpoint.display
    else:
        label = "A spot with no address"
    key = f"geo|{center[0]:.4f}|{center[1]:.4f}"
    return Spot(key, "geo", None, label, query, center[0], center[1], radius)


def _nearest(anchors: list[int], number: int) -> int | None:
    best = None
    for anchor in anchors:
        distance = abs(anchor - number)
        if distance <= RADIUS and (best is None or distance < abs(best - number)):
            best = anchor
    return best


def _top(counter: Counter[str]) -> str:
    return min(counter.items(), key=lambda item: (-item[1], item[0]))[0] if counter else ""


def _make_spot(endpoint: Endpoint, anchor: int | None, query: str, display: str) -> Spot:
    area = endpoint.area_key
    if anchor is None:
        return Spot(f"name|{area}", area, None, display or endpoint.display, query)
    block = anchor // 100 * 100
    return Spot(
        f"number|{area}|{anchor}", area, anchor, f"around {block} block of {display}", query
    )


class PlaceMatcher:
    """Which saved place an import endpoint is, or None. With real coordinates, in order:

    1. the place whose circle it's inside, the nearest if several, as a live drive matches;
    2. a spot the user attached to a place in review (POST .../spots/{id}/place);
    3. the place whose name or address is the endpoint's text exactly (normalized);
    4. Home or Work when it's within NEAR_PLACE_M: a nearby match, for the commute card.

    Without coordinates, by its address:

    1. the place whose name or address is the endpoint's text exactly (normalized), as before;
    2. a spot the user attached to a place in review, the nearest spot's place when two overlap;
    3. the place whose own address is the nearest within RADIUS on the same street and area (or
       the same name and area).

    Two places equally near: neither.
    """

    def __init__(self, places, attachments=()) -> None:
        places = list(places)
        live = {p.id for p in places}
        self._places = places
        self._exact = unique_names(places, "address", "name")
        self._own = [
            (p.id, e) for p in places if (e := parse(p.address)) is not None and e.kind != "town"
        ]
        attachments = [a for a in attachments if a.place_id in live]
        self._attached = [
            (a.place_id, a.area_key, a.lo, a.hi)
            for a in attachments
            if getattr(a, "lat", None) is None
        ]
        self._circles = [
            (a.place_id, a.lat, a.lon, a.radius_m)
            for a in attachments
            if getattr(a, "lat", None) is not None
        ]

    def match(
        self, address: str | None, lat: float | None = None, lon: float | None = None
    ) -> str | None:
        if lat is not None and lon is not None:
            return self._match_point(address, lat, lon)
        key = normalize(address)
        if not key:
            return None
        if key in self._exact:
            return self._exact[key]
        return self._match_address(address)

    def _match_point(self, address: str | None, lat: float, lon: float) -> str | None:
        inside: dict[str, float] = {}
        near: dict[str, float] = {}
        for place in self._places:
            place_lat, place_lon = getattr(place, "lat", None), getattr(place, "lon", None)
            if place_lat is None or place_lon is None:
                continue
            distance = distance_m(lat, lon, place_lat, place_lon)
            if distance <= getattr(place, "radius_m", 0.0):
                inside[place.id] = distance
            elif distance <= NEAR_PLACE_M and getattr(place, "kind", None) in ("home", "work"):
                near[place.id] = distance
        if inside:
            return _closest(inside)
        attached: dict[str, float] = {}
        for place_id, circle_lat, circle_lon, radius in self._circles:
            distance = distance_m(lat, lon, circle_lat, circle_lon)
            if distance <= radius:
                attached[place_id] = min(distance, attached.get(place_id, distance))
        if attached:
            return _closest(attached)
        key = normalize(address)
        if key and key in self._exact:
            return self._exact[key]
        return _closest(near) if near else None

    def _match_address(self, address: str | None) -> str | None:
        endpoint = parse(address)
        if endpoint is None or endpoint.kind == "town":
            return None
        attached: dict[str, float] = {}
        for place_id, area, lo, hi in self._attached:
            if area != endpoint.area_key:
                continue
            if lo is None:
                attached[place_id] = 0
            elif endpoint.number is not None and lo <= endpoint.number <= hi:
                distance = abs((lo + hi) / 2 - endpoint.number)
                attached[place_id] = min(distance, attached.get(place_id, distance))
        if attached:
            return _closest(attached)
        nearest: dict[str, float] = {}
        for place_id, own in self._own:
            if own.area_key != endpoint.area_key:
                continue
            if own.number is None or endpoint.number is None:
                if own.number is None and endpoint.number is None:
                    nearest[place_id] = 0
                continue
            distance = abs(own.number - endpoint.number)
            if distance <= RADIUS:
                nearest[place_id] = min(distance, nearest.get(place_id, distance))
        return _closest(nearest) if nearest else None


def _closest(distances: dict[str, float]) -> str | None:
    """The one place nearest by house number; two equally near: neither."""
    best = min(distances.values())
    closest = [place_id for place_id, distance in distances.items() if distance == best]
    return closest[0] if len(closest) == 1 else None
