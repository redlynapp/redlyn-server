"""Checking a car for NHTSA recalls and keeping the campaigns as `recall` records.

- The vehicle: with a VIN, its decoded year, make and model (exact, whatever was typed into the
  car); without one, or if vPIC can't decode it, the car's own year, make and model.
- A campaign seen for the first time becomes a recall with `seenAt: null` ("new": the phone
  shows the alert, then pushes seenAt). Campaigns already kept get NHTSA's latest wording
  (a remedy often arrives later). Seen, fixed and hidden fields belong to the user and are
  never reset by a re-check. A recall the user deleted stays deleted.
- check_all() is for the weekly `recall_check` job (jobs package): one user at a time, and one
  car's failure doesn't stop the others. Its `proceed` is asked before every request, before
  each car and between a car's VIN decode and its recall lookup, so the account's off switch
  stops a run that's under way; the check a person starts for one car passes nothing and runs
  through. Check now (`check_car` alone) has no such gate.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..core.errors import ApiError
from ..core.http import Http
from ..core.syncing import touch
from ..models import Car, Recall
from . import nhtsa

log = logging.getLogger("redlyn.recalls")

_FIELDS = ("component", "summary", "consequence", "remedy", "reported_on")

# Asked right before each request to NHTSA; False means make no more.
Proceed = Callable[[], bool]


def _always() -> bool:
    return True


class Stopped(Exception):
    """`proceed` said no between a car's VIN decode and its recall lookup: nothing was saved."""


@dataclass
class CheckResult:
    found: int
    new: int
    recalls: list[Recall]


def vehicle_for(http: Http, car: Car) -> tuple[str, str, int]:
    """The (make, model, year) to ask NHTSA about."""
    has_own = bool(car.year and car.make and car.model)
    if car.vin:
        try:
            decoded = nhtsa.decode_vin(http, car.vin)
        except ApiError as exc:
            if has_own:
                log.info(
                    "Recall check for car %s: VIN decode failed (%s); using its own details",
                    car.id,
                    exc.code,
                )
            elif exc.code == "vin_not_found":
                raise ApiError(
                    409,
                    "conflict",
                    "NHTSA couldn't decode this car's VIN. Add its year, make and model to "
                    "check for recalls.",
                ) from None
            else:
                raise
        else:
            if decoded.make and decoded.model and decoded.year:
                return decoded.make, decoded.model, decoded.year
    if has_own:
        return car.make, car.model, car.year  # type: ignore[return-value]  # checked above
    raise ApiError(
        409, "conflict", "Add the car's VIN, or its year, make and model, to check for recalls."
    )


def check_car(db: Session, http: Http, car: Car, *, proceed: Proceed = _always) -> CheckResult:
    """Look up the car's recalls now and save what's new. The caller commits. Raises `Stopped`
    if `proceed` says no once the VIN is decoded, before the recall lookup."""
    make, model, year = vehicle_for(http, car)
    if not proceed():
        raise Stopped
    campaigns = nhtsa.recalls_for(http, make, model, year)

    kept = {
        row.campaign_id: row
        for row in db.scalars(
            select(Recall).where(Recall.user_id == car.user_id, Recall.car_id == car.id)
        )
    }
    new = 0
    current: list[Recall] = []
    for campaign in campaigns:
        values = {name: getattr(campaign, name) for name in _FIELDS}
        row = kept.get(campaign.campaign_id)
        if row is None:
            row = Recall(
                user_id=car.user_id, car_id=car.id, campaign_id=campaign.campaign_id, **values
            )
            db.add(row)
            touch(db, row, ["car_id", "campaign_id", *_FIELDS])
            new += 1
        elif row.deleted_at is not None:
            continue
        else:
            changed = [name for name, value in values.items() if getattr(row, name) != value]
            for name in changed:
                setattr(row, name, values[name])
            if changed:
                touch(db, row, changed)
        current.append(row)
    db.flush()
    return CheckResult(found=len(campaigns), new=new, recalls=current)


@dataclass
class CheckAllResult:
    checked: int = 0
    new: int = 0
    skipped: int = 0  # no VIN and no year/make/model
    failed: list[str] = field(default_factory=list)  # car ids NHTSA failed for
    stopped: bool = False  # `proceed` said no partway; the cars before it are kept


def check_all(
    db: Session, http: Http, user_id: str, *, proceed: Proceed = _always
) -> CheckAllResult:
    """Every live, unsold car of one user, oldest first. Commits after each car so one failure
    loses nothing. Asks `proceed` before each car and before each car's recall lookup; a no
    ends the run there, with no further request."""
    result = CheckAllResult()
    cars = list(
        db.scalars(
            select(Car)
            .where(Car.user_id == user_id, Car.deleted_at.is_(None), Car.sold_on.is_(None))
            .order_by(Car.created_at, Car.id)
        )
    )
    for car in cars:
        if not proceed():
            result.stopped = True
            break
        try:
            outcome = check_car(db, http, car, proceed=proceed)
        except Stopped:
            db.rollback()
            result.stopped = True
            break
        except ApiError as exc:
            db.rollback()
            if exc.code == "conflict":
                result.skipped += 1
            else:
                result.failed.append(car.id)
            continue
        db.commit()
        result.checked += 1
        result.new += outcome.new
    return result
