"""NHTSA's free APIs: vPIC to decode a VIN, and the recalls API. No keys.

- vPIC: GET https://vpic.nhtsa.dot.gov/api/vehicles/DecodeVinValues/{vin}?format=json returns
  one flat result. It still decodes a VIN whose check digit is wrong (ErrorCode "1"), so "not
  found" means no make or no model year came back, not "any error code".
- Recalls: GET https://api.nhtsa.gov/recalls/recallsByVehicle?make=&model=&modelYear= returns
  {"Count", "Message", "results": [...]}. For a vehicle it doesn't know, it answers **HTTP 400**
  with {"Count": 0, "results": []}: that's "no recalls", not an outage.
- There's no public recall lookup by VIN (NHTSA's site uses a private one), so "by VIN" means
  decoding the VIN for the exact year, make and model first.

Recorded real answers are in tests/fixtures/nhtsa/.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import date
from typing import Any

import httpx2

from ..core.errors import ApiError
from ..core.http import CONNECT_RETRIES, Http, UpstreamFailed

log = logging.getLogger("redlyn.nhtsa")

VPIC_DECODE_URL = "https://vpic.nhtsa.dot.gov/api/vehicles/DecodeVinValues/{vin}"
VPIC_MODELS_URL = (
    "https://vpic.nhtsa.dot.gov/api/vehicles/GetModelsForMakeYear/make/{make}/modelyear/{year}"
)
VPIC_ALL_MODELS_URL = "https://vpic.nhtsa.dot.gov/api/vehicles/GetModelsForMake/{make}"
MODELS_KEPT = 24 * 3600  # seconds a make's model list is reused
RECALLS_URL = "https://api.nhtsa.gov/recalls/recallsByVehicle"
SERVICE = "NHTSA"


@dataclass(frozen=True)
class DecodedVin:
    vin: str
    year: int | None
    make: str | None
    model: str | None
    trim: str | None
    fuel_type: str | None
    body_class: str | None
    engine: str | None = None  # "3.6L V6", from DisplacementL, EngineCylinders, EngineConfiguration


@dataclass(frozen=True)
class Campaign:
    campaign_id: str
    component: str | None
    summary: str
    consequence: str | None
    remedy: str | None
    reported_on: date | None


def budget(seconds: float) -> httpx2.Timeout:
    """A whole call's timeout inside a caller's budget, the connect retries included."""
    return httpx2.Timeout(seconds, connect=max(0.5, min(seconds, 5.0) / (1 + CONNECT_RETRIES)))


def decode_vin(http: Http, vin: str, *, timeout: float | None = None) -> DecodedVin:
    """Decode a (normalized) VIN. 404 vin_not_found if vPIC can't; 502 if vPIC is down.
    `timeout`: seconds, inside a caller's own budget."""
    data = http.get_json(
        VPIC_DECODE_URL.format(vin=vin),
        service=SERVICE,
        params={"format": "json"},
        **({"timeout": budget(timeout)} if timeout else {}),
    )
    results = data.get("Results") if isinstance(data, dict) else None
    if not results or not isinstance(results[0], dict):
        raise UpstreamFailed(SERVICE, "vPIC answered without Results")
    row = results[0]
    make = _text(row.get("Make"))
    year = _int(row.get("ModelYear"))
    if make is None or year is None:
        raise ApiError(
            404, "vin_not_found", "NHTSA couldn't decode that VIN. Check it and try again."
        )
    return DecodedVin(
        vin=vin,
        year=year,
        make=make,
        model=_text(row.get("Model")),
        trim=_text(row.get("Trim")) or _text(row.get("Series")),
        fuel_type=fuel_type(
            _text(row.get("FuelTypePrimary")),
            _text(row.get("FuelTypeSecondary")),
            _text(row.get("ElectrificationLevel")),
        ),
        body_class=_text(row.get("BodyClass")),
        engine=engine(
            _text(row.get("DisplacementL")),
            _text(row.get("EngineCylinders")),
            _text(row.get("EngineConfiguration")),
        ),
    )


def models_for(
    http: Http, make: str, year: int | None, *, timeout: float | None = None
) -> tuple[str, ...]:
    """vPIC's model names for a make (one of Redlyn's maker keys, never typed text) and model
    year: public data, asked with nothing about the person. Kept a day on this Http. Raises
    UpstreamFailed when vPIC is down."""
    import time
    from urllib.parse import quote

    cache: dict[tuple[str, int | None], tuple[float, tuple[str, ...]]] = http.__dict__.setdefault(
        "_vpic_models", {}
    )
    now = time.monotonic()
    kept = cache.get((make, year))
    if kept is not None and now - kept[0] < MODELS_KEPT:
        return kept[1]
    url = (
        VPIC_MODELS_URL.format(make=quote(make), year=year)
        if year
        else VPIC_ALL_MODELS_URL.format(make=quote(make))
    )
    data = http.get_json(
        url,
        service=SERVICE,
        params={"format": "json"},
        **({"timeout": budget(timeout)} if timeout else {}),
    )
    results = data.get("Results") if isinstance(data, dict) else None
    if not isinstance(results, list):
        raise UpstreamFailed(SERVICE, "vPIC answered without Results")
    names = tuple(
        name for row in results if isinstance(row, dict) and (name := _text(row.get("Model_Name")))
    )
    cache[(make, year)] = (now, names)
    return names


_LAYOUT = {"v-shaped": "V", "in-line": "I", "inline": "I", "horizontally opposed": "H", "w": "W"}


def engine(displacement: str | None, cylinders: str | None, layout: str | None) -> str | None:
    """vPIC's engine fields as a parts counter says them: "3.6L V6", "2.5L I4", "2.0L 4-cyl".
    None for an electric car or a VIN vPIC has no engine for."""
    try:
        liters = round(float(displacement), 1) if displacement else None
    except ValueError:
        liters = None
    count = _int(cylinders)
    if liters is None or liters <= 0:
        return None
    size = f"{liters:.1f}L"
    if not count:
        return size
    word = (layout or "").lower().split(" (")[0].strip()
    letter = _LAYOUT.get(word)
    return f"{size} {letter}{count}" if letter else f"{size} {count}-cyl"


def fuel_type(
    primary: str | None, secondary: str | None, electrification: str | None
) -> str | None:
    """vPIC's fuel and electrification fields, as Redlyn's fuelType."""
    level = (electrification or "").upper()
    if level.startswith("BEV"):
        return "electric"
    if level.startswith("PHEV"):
        return "plugin_hybrid"
    if "HEV" in level and not level.startswith("FCEV"):
        return "hybrid"
    kinds = {(primary or "").lower(), (secondary or "").lower()}
    if "electric" in kinds and kinds & {"gasoline", "diesel"}:
        return "hybrid"
    if (primary or "").lower() == "electric":
        return "electric"
    if "diesel" in (primary or "").lower():
        return "diesel"
    if "gasoline" in (primary or "").lower() or "flexible fuel" in (primary or "").lower():
        return "gas"
    return None


def recalls_for(http: Http, make: str, model: str, year: int) -> list[Campaign]:
    """Every recall campaign NHTSA lists for this year, make and model."""
    params = {"make": make, "model": model, "modelYear": str(year)}
    try:
        with http.client() as client:
            response = client.get(RECALLS_URL, params=params)
    except httpx2.TimeoutException as exc:
        raise _failed(f"timed out ({type(exc).__name__})") from exc
    except httpx2.HTTPError as exc:
        raise _failed(f"couldn't connect ({type(exc).__name__})") from exc

    try:
        data = response.json()
    except ValueError:
        data = None
    if response.status_code == 400 and isinstance(data, dict) and data.get("Count") == 0:
        return []  # NHTSA's way of saying it has nothing for this vehicle
    if not response.is_success:
        raise _failed(f"HTTP {response.status_code}", status_code=response.status_code)
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        raise _failed("the reply wasn't the recalls JSON")

    campaigns: dict[str, Campaign] = {}
    for item in data["results"]:
        campaign = parse_campaign(item)
        if campaign is not None and campaign.campaign_id not in campaigns:
            campaigns[campaign.campaign_id] = campaign
    return list(campaigns.values())


def parse_campaign(item: Any) -> Campaign | None:
    if not isinstance(item, dict):
        return None
    campaign_id = _text(item.get("NHTSACampaignNumber"))
    if campaign_id is None:
        return None
    consequence = _text(item.get("Consequence"))
    # NHTSA's "park it" flags are the most urgent thing a recall can say, so lead with them.
    warnings = []
    if item.get("parkIt") is True:
        warnings.append("NHTSA says: don't drive this vehicle until the recall repair is done.")
    if item.get("parkOutSide") is True:
        warnings.append("NHTSA says: park it outside, away from buildings, until it's repaired.")
    if warnings:
        consequence = " ".join([*warnings, consequence or ""]).strip()
    component = _text(item.get("Component"))
    return Campaign(
        campaign_id=campaign_id[:32],
        component=component[:300] if component else None,
        summary=_text(item.get("Summary")) or "NHTSA hasn't published a summary yet.",
        consequence=consequence,
        remedy=_text(item.get("Remedy")),
        reported_on=_nhtsa_date(item.get("ReportReceivedDate")),
    )


def _nhtsa_date(value: Any) -> date | None:
    """ReportReceivedDate is day/month/year ("15/11/2022"); also accept ISO just in case."""
    text = _text(value)
    if text is None:
        return None
    match = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", text)
    try:
        if match:
            day, month, year = (int(g) for g in match.groups())
            return date(year, month, day)
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _int(value: Any) -> int | None:
    text = _text(value)
    if text is None:
        return None
    try:
        return int(text)
    except ValueError:
        return None


def _failed(detail: str, *, status_code: int | None = None) -> UpstreamFailed:
    log.warning("%s recalls failed: %s", SERVICE, detail)
    return UpstreamFailed(SERVICE, detail, status_code=status_code)
