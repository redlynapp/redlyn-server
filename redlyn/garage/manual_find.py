"""Finding a car's owner's manual on its maker's own site.

- **Official sites only.** MAKER_DOMAINS maps each make to the maker's own domains. A link counts
  only if it's https, on one of that make's domains (the host or a subdomain of it), and a PDF.
  Third-party manual sites never count. A client that lists its own links uses the same makers.
- **Known links**, with no AI: GM brands' owner-center path for model years 2008-2014 (checked
  by hand on 2026-11-18: 2011 and 2014 answer, 2016 and 2019 are 404), and Tesla's Model Y
  manuals (2020-2024 and 2025+).
- **A search**, when the person's AI is on: their provider's web search, limited to that make's
  domains. Only links the search really returned are kept, and they come first: they're real
  pages, where a known link is the maker's pattern.
- **The server never downloads a manual.** Maker sites turn away clients that aren't browsers
  (GM and Tesla answer 403 to Redlyn's User-Agent), and Redlyn doesn't pretend to be one. The
  phone shows the PDF in a web view, the person says "Is this your manual?", and the download
  happens there.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import urlsplit

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from ..core.ai import AiFailed, AiProvider, Deadline, WebSearch, record
from ..core.http import Http
from ..models import Car, User
from .vehicle import public_vehicle

MAKER_DOMAINS: dict[str, tuple[str, ...]] = {
    "acura": ("acura.com", "honda.com"),
    "audi": ("audiusa.com", "audi.com"),
    "bmw": ("bmwusa.com", "bmw.com"),
    "buick": ("buick.com", "gm.com"),
    "cadillac": ("cadillac.com", "gm.com"),
    "chevrolet": ("chevrolet.com", "gm.com"),
    "chrysler": ("chrysler.com", "mopar.com"),
    "dodge": ("dodge.com", "mopar.com"),
    "ford": ("ford.com", "fordservicecontent.com"),
    "genesis": ("genesis.com",),
    "gmc": ("gmc.com", "gm.com"),
    "honda": ("honda.com",),
    "hyundai": ("hyundaiusa.com",),
    "infiniti": ("infinitiusa.com",),
    "jeep": ("jeep.com", "mopar.com"),
    "kia": ("kia.com",),
    "lexus": ("lexus.com", "toyota.com"),
    "lincoln": ("lincoln.com", "ford.com", "fordservicecontent.com"),
    "lucid": ("lucidmotors.com",),
    "mazda": ("mazdausa.com",),
    "mercedes-benz": ("mbusa.com", "mercedes-benz.com"),
    "mitsubishi": ("mitsubishicars.com",),
    "nissan": ("nissanusa.com",),
    "polestar": ("polestar.com",),
    "porsche": ("porsche.com",),
    "ram": ("ramtrucks.com", "mopar.com"),
    "rivian": ("rivian.com",),
    "subaru": ("subaru.com",),
    "tesla": ("tesla.com",),
    "toyota": ("toyota.com",),
    "volkswagen": ("vw.com",),
    "volvo": ("volvocars.com",),
}
"""Each make's own domains. Add a maker only with a domain it really owns."""

MAKE_ALIASES: dict[str, str] = {
    "chevy": "chevrolet",
    "mercedes": "mercedes-benz",
    "benz": "mercedes-benz",
    "vw": "volkswagen",
    "lucid motors": "lucid",
}

GM_BRANDS = frozenset({"chevrolet", "gmc", "buick", "cadillac"})
GM_PATTERN_YEARS = range(2008, 2015)
# GM's models of those years, as its owner-center paths spell them. A known link is made only for
# one of these, so nothing typed beside the model (a VIN, a phone number) goes into a URL to GM.
GM_MODELS: dict[str, frozenset[str]] = {
    "chevrolet": frozenset(
        {
            "avalanche",
            "aveo",
            "camaro",
            "caprice",
            "captiva_sport",
            "cobalt",
            "colorado",
            "corvette",
            "cruze",
            "equinox",
            "express",
            "hhr",
            "impala",
            "impala_limited",
            "malibu",
            "malibu_limited",
            "silverado",
            "silverado_1500",
            "silverado_2500hd",
            "silverado_3500hd",
            "sonic",
            "spark",
            "ss",
            "suburban",
            "tahoe",
            "trailblazer",
            "traverse",
            "uplander",
            "volt",
        }
    ),
    "buick": frozenset(
        {
            "allure",
            "enclave",
            "encore",
            "lacrosse",
            "lucerne",
            "rainier",
            "regal",
            "rendezvous",
            "terraza",
            "verano",
        }
    ),
    "cadillac": frozenset(
        {
            "ats",
            "cts",
            "dts",
            "elr",
            "escalade",
            "escalade_esv",
            "escalade_ext",
            "srx",
            "sts",
            "xlr",
            "xts",
        }
    ),
    "gmc": frozenset(
        {
            "acadia",
            "canyon",
            "envoy",
            "savana",
            "sierra",
            "sierra_1500",
            "sierra_2500hd",
            "sierra_3500hd",
            "terrain",
            "yukon",
            "yukon_denali",
            "yukon_xl",
        }
    ),
}
"""The model years GM's owner-center path holds for (2011 and 2014 checked; 2016 and 2019 aren't
there). GM's owner center starts at 2008."""
MAX_LINKS = 3


@dataclass(frozen=True)
class ManualLink:
    url: str
    title: str
    host: str
    source: str  # known|search


def maker(make: str | None) -> str | None:
    """The make as MAKER_DOMAINS spells it ("CHEVROLET" and "Chevy" are "chevrolet")."""
    if not make:
        return None
    word = " ".join(make.lower().replace("_", " ").split())
    word = MAKE_ALIASES.get(word, word)
    return word if word in MAKER_DOMAINS else None


def is_official(url: str, make: str | None) -> bool:
    """https, on one of this make's own domains, and a PDF."""
    key = maker(make)
    if key is None:
        return False
    try:
        parts = urlsplit(url.strip())
        port = parts.port  # raises on a port that isn't a number
    except ValueError:
        return False
    if parts.scheme != "https" or parts.username or parts.password:
        return False
    if port not in (None, 443):
        return False
    host = (parts.hostname or "").lower().rstrip(".")
    if not any(host == d or host.endswith("." + d) for d in MAKER_DOMAINS[key]):
        return False
    return parts.path.lower().endswith(".pdf")


def host_of(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    return host.removeprefix("www.")


def _slug(model: str) -> str:
    return re.sub(r"[^a-z0-9_]", "", "_".join(model.lower().split()))


def known_links(car: Car) -> list[ManualLink]:
    """Links that follow a maker's own published pattern. No AI and no request."""
    key = maker(car.make)
    if key is None or not car.year or not car.model:
        return []
    title = f"{car.year} {car.make.title() if car.make else ''} {car.model} Owner's Manual"
    title = " ".join(title.split())
    found: list[str] = []
    if key in GM_BRANDS and car.year in GM_PATTERN_YEARS:
        slug = _slug(car.model)
        if slug in GM_MODELS.get(key, ()):
            found.append(
                f"https://www.{key}.com/ownercenter/content/dam/gmownercenter/gmna/dynamic/"
                f"manuals/{car.year}/{key}/{slug}/{car.year}_{key}_{slug}_owners.pdf"
            )
    if key == "tesla" and _slug(car.model) in ("model_y", "modely"):
        folder = "2020_2024_modely" if car.year <= 2024 else "modely"
        found.append(f"https://www.tesla.com/ownersmanual/{folder}/en_us/Owners_Manual.pdf")
    return [
        ManualLink(url=u, title=title, host=host_of(u), source="known")
        for u in found
        if is_official(u, car.make)
    ]


FIND_INSTRUCTIONS = """You find the official owner's manual PDF for one car, on its maker's own \
website. Search only the maker's sites you're allowed. Return links to PDFs of the owner's \
manual (not a quick reference guide, a brochure or another model's manual) for exactly this \
model year and model. Give the page title as the search showed it. Return no links at all if you \
don't find one: never make up an address."""


FIND_DEADLINE = 80.0
"""Seconds a search may take in all. A client should wait longer than this."""
FIND_TIMEOUT = 40.0


class FoundLink(BaseModel):
    url: str = Field(description="The PDF's address, exactly as the search returned it.")
    title: str = Field(description="Its title as the search showed it.")


class FoundLinks(BaseModel):
    links: list[FoundLink] = Field(description="Owner's manual PDFs, best match first.")


def search(
    db: Session,
    provider: AiProvider,
    http: Http,
    user: User,
    car: Car,
    *,
    clock: Deadline | None = None,
    may_send: Callable[[], bool] | None = None,
) -> list[ManualLink] | None:
    """The person's AI searches the maker's domains. Recorded in ai_requests. Raises AiFailed,
    or StopTools when `may_send` says no before a request. None when no search could run (a make
    off the list, a model NHTSA doesn't list, NHTSA down): then it isn't a search that found
    nothing. `clock`: the request's own budget, from its start; NHTSA's lookup is inside it."""
    clock = clock or Deadline(FIND_DEADLINE)
    key = maker(car.make)
    # Only the car's public name goes into a search, never its nickname or a VIN in a field.
    vehicle = public_vehicle(http, car, timeout=clock.http_timeout()) if key else None
    if key is None or vehicle is None:
        return None
    try:
        run = provider.run_tools(
            tier="smart",
            system=FIND_INSTRUCTIONS,
            content=f"The car: {vehicle}. Find its owner's manual PDF.",
            tools=[],
            output=FoundLinks,
            purpose="manual_find",
            web_search=WebSearch(max_uses=3, allowed_domains=MAKER_DOMAINS[key]),
            max_rounds=3,
            timeout=FIND_TIMEOUT,
            deadline=clock.remaining(),
            # A client waits a little longer than FIND_DEADLINE: no SDK retry runs past it.
            max_retries=0,
            may_send=may_send,
        )
    except AiFailed as failure:
        record(db, user_id=user.id, purpose="manual_find", outcome=failure, subject_id=car.id)
        db.commit()
        raise
    record(db, user_id=user.id, purpose="manual_find", outcome=run, subject_id=car.id)
    db.commit()
    if not run.searched:
        return None  # it answered without searching: not a search that found nothing
    links: list[ManualLink] = []
    for link in run.data.links:
        url = link.url.strip()
        if not is_official(url, car.make) or run.found_url(url) is None:
            continue
        if any(existing.url == url for existing in links):
            continue
        title = " ".join(link.title.split())[:200] or f"{vehicle} Owner's Manual"
        links.append(ManualLink(url=url[:500], title=title, host=host_of(url), source="search"))
        if len(links) >= MAX_LINKS:
            break
    return links
