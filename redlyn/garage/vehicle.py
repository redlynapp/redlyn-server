"""The vehicle as a web search may see it: NHTSA's public names for its make and model, never
what was typed into the car's fields. A search provider never sees the car's nickname, notes,
plate, VIN, trim or anything else a person wrote."""

from __future__ import annotations

import re

from ..core.errors import ApiError
from ..core.http import Http, UpstreamFailed
from ..models.garage import Car
from . import nhtsa

# An engine as vPIC or a parts counter says it: "3.6L V6", "2.0L I4", "1.5L 3-cyl",
# "5.7L V8 hybrid". Nothing else can ride along in that form.
_ENGINE = re.compile(
    r"\d{1,2}\.\dL(?: (?:[VIHW]\d{1,2}|\d{1,2}-cyl))?(?: (?:turbo|hybrid|diesel))?"
)
_SHOUTED = {"bmw": "BMW", "gmc": "GMC", "mini": "MINI"}


def public_engine(engine: str | None) -> str | None:
    """An engine only in a parts counter's form."""
    if not engine:
        return None
    clean = " ".join(engine.split())
    return clean if _ENGINE.fullmatch(clean) else None


def _squash(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def canonical_model(typed: str | None, models: tuple[str, ...]) -> str | None:
    """vPIC's own name for the typed model: the same letters and digits ("f150" is "F-150"), or
    the longest vPIC model the typed one starts with, word for word ("Silverado 1500 LT" is
    "Silverado 1500"). None when vPIC doesn't list it for that make."""
    if not typed:
        return None
    squashed = _squash(typed)
    for name in models:
        if _squash(name) == squashed:
            return name
    words = typed.lower().split()
    best: str | None = None
    for name in models:
        theirs = name.lower().split()
        if theirs and words[: len(theirs)] == theirs and (best is None or len(name) > len(best)):
            best = name
    return best


def public_vehicle(
    http: Http, car: Car, engine: str | None = None, *, timeout: float | None = None
) -> str | None:
    """ "2014 Chevrolet Malibu 3.6L V6": the year as a number, the make from Redlyn's list of
    makers, the model only as vPIC names it for that make and year, and the engine in a parts
    counter's form. None when the make isn't on the list, vPIC doesn't know the model, or vPIC
    can't be reached: then nothing is searched, and the car's own words are never used instead.
    Asking vPIC sends only the make and year."""
    from .manual_find import maker  # manual_find searches with this module

    key = maker(car.make)
    if key is None:
        return None
    year = car.year if car.year and 1900 <= car.year <= 2100 else None
    try:
        models = nhtsa.models_for(http, key, year, timeout=timeout)
    except (UpstreamFailed, ApiError):
        return None
    model = canonical_model(car.model, models)
    if model is None:
        return None
    make = _SHOUTED.get(key, key.title())
    parts = [str(year) if year else None, make, model, public_engine(engine)]
    return " ".join(p for p in parts if p)
