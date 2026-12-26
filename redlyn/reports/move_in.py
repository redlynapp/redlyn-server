"""POST /api/move-in: what a phone hands over when an account moves here from iCloud.

Phone-kept records a server normally makes for itself, and so refuses by push: a month closed on
the phone (its frozen totals and odometer readings, with the photos linked) and the recalls with
what the person did about them (seen, fixed, hidden). It's for that one moment, it's safe to
repeat, and nothing else uses it: a phone that never moved never calls it, and sync is unchanged.

- A month the server has closed at the same moment or later keeps the server's copy.
- A recall the server already has, by car and campaign, takes only the person's fields, by
  last-writer-wins and only where the phone has a value, so a move can't un-see anything. NHTSA's
  wording stays the server's. A recall the person deleted here stays deleted.
- Records get the server's own ids: phone ids are made from the month or campaign, and aren't
  unique across accounts. The answer says which id each sent record became, for the phone to swap.
- A reading or recall for a car this account doesn't have is skipped and counted, never an error,
  because the rest must not be lost to it. A photo that isn't here leaves the reading without it.
  Each month's answer names the cars whose readings were skipped for that reason
  (`skippedCarIds`), and only those: the phone keeps exactly those readings on its own. A
  reading the server's own newer copy of the month left out isn't named, since it was left out
  on purpose, and nor is a second reading for one car.
"""

from __future__ import annotations

import math
from datetime import date, datetime
from typing import Annotated, Any

from pydantic import Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..core import syncing
from ..core.ids import IdRef
from ..core.schema import ApiModel, UtcTimestamp
from ..garage.sync import recall_json
from ..models import Car, Document, Recall, User
from . import month_close
from .periods import Month

MAX_MONTHS = 600
MAX_RECALLS = 2_000
MAX_BODY_BYTES = 4 * 1024 * 1024

_Id = Annotated[IdRef, Field(min_length=1, max_length=36)]
_Miles = Annotated[float, Field(ge=0, le=100_000_000)]


class MovedReading(ApiModel):
    car_id: _Id
    odometer: float = Field(ge=0, le=9_999_999)
    photo_document_id: _Id | None = None
    measured_at: UtcTimestamp | None = None

    @field_validator("odometer")
    @classmethod
    def _finite(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("Enter the odometer in miles.")
        return value


class MovedTotals(ApiModel):
    business: _Miles
    commute: _Miles
    personal: _Miles
    unanswered: _Miles
    all: _Miles
    trips: int = Field(ge=0, le=10_000_000)


class MovedMonth(ApiModel):
    id: _Id
    month: str = Field(min_length=7, max_length=7)
    closed_at: UtcTimestamp
    totals: MovedTotals
    notes: str | None = Field(default=None, max_length=month_close.NOTES_MAX_LENGTH)
    odometers: list[MovedReading] = Field(default_factory=list, max_length=month_close.MAX_READINGS)


class MovedRecall(ApiModel):
    id: _Id
    car_id: _Id
    campaign_id: str = Field(min_length=1, max_length=32)
    component: str | None = Field(default=None, max_length=300)
    summary: str = Field(max_length=20_000)
    consequence: str | None = Field(default=None, max_length=20_000)
    remedy: str | None = Field(default=None, max_length=20_000)
    reported_on: date | None = None
    seen_at: UtcTimestamp | None = None
    fixed_on: date | None = None
    hidden_at: UtcTimestamp | None = None
    updated_at: UtcTimestamp


class MoveInBody(ApiModel):
    month_closes: list[MovedMonth] = Field(default_factory=list, max_length=MAX_MONTHS)
    recalls: list[MovedRecall] = Field(default_factory=list, max_length=MAX_RECALLS)


def move_in(db: Session, user: User, body: MoveInBody, *, now: datetime) -> dict[str, Any]:
    """Saves as it goes, a month at a time: opening a month can roll back if the 1st's job opens
    it at that same moment, and repeating the whole call is safe. The answer has each record as
    the server now has it."""
    skipped = {"readings": 0, "recalls": 0}
    cars = _own_cars(db, user.id)
    photos = _own_photos(db, user.id)
    months = []
    for moved in body.month_closes:
        months.append(_take_month(db, user, moved, cars, photos, skipped, now))
        db.commit()
    recalls = []
    for moved in body.recalls:
        row = _take_recall(db, user, moved, cars, now)
        if row is None:
            skipped["recalls"] += 1
        else:
            recalls.append({"sentId": moved.id, "record": recall_json(row)})
    db.commit()
    for answer, moved in zip(months, body.month_closes, strict=True):
        answer["record"] = month_close.view_of(db, answer.pop("row")).json()
        answer["sentId"] = moved.id
    return {"monthCloses": months, "recalls": recalls, "skipped": skipped}


def _own_cars(db: Session, user_id: str) -> dict[str, bool]:
    """Every car of this account, id -> still in the garage. A deleted car keeps its history."""
    rows = db.execute(select(Car.id, Car.deleted_at).where(Car.user_id == user_id))
    return {car_id: deleted_at is None for car_id, deleted_at in rows}


def _own_photos(db: Session, user_id: str) -> set[str]:
    return set(
        db.scalars(
            select(Document.id).where(Document.user_id == user_id, Document.deleted_at.is_(None))
        )
    )


def _take_month(
    db: Session,
    user: User,
    moved: MovedMonth,
    cars: dict[str, bool],
    photos: set[str],
    skipped: dict[str, int],
    now: datetime,
) -> dict[str, Any]:
    closed_at = min(moved.closed_at, now)
    # Named whichever way the month goes: a repeated call finds it closed, and the phone keeps
    # a reading only if its car is named here.
    unknown_cars: list[str] = []
    for reading in moved.odometers:
        if reading.car_id not in cars:
            skipped["readings"] += 1
            if reading.car_id not in unknown_cars:
                unknown_cars.append(reading.car_id)

    row, _ = month_close.ensure_month_close(db, user.id, Month.parse(moved.month), now)
    if row.closed_at is not None and row.closed_at >= closed_at:
        # Closed here at least as recently: the server's copy stands.
        return {"row": row, "skippedCarIds": unknown_cars}

    readings = []
    seen: set[str] = set()
    for reading in moved.odometers:
        if reading.car_id not in cars:
            continue
        if reading.car_id in seen:
            skipped["readings"] += 1
            continue
        seen.add(reading.car_id)
        photo = reading.photo_document_id if reading.photo_document_id in photos else None
        readings.append(
            month_close.ReadingIn(
                car_id=reading.car_id,
                odometer=reading.odometer,
                photo_document_id=photo,
                measured_at=reading.measured_at,
            )
        )
    month_close.replace_readings(db, row, readings, now)
    row.totals = moved.totals.model_dump()
    row.closed_at = closed_at
    row.notes = moved.notes
    row.updated_at = now
    syncing.touch(db, row, ["closed_at", "totals", "notes"], now)
    return {"row": row, "skippedCarIds": unknown_cars}


def _take_recall(
    db: Session, user: User, moved: MovedRecall, cars: dict[str, bool], now: datetime
) -> Recall | None:
    if not cars.get(moved.car_id, False):
        return None
    row = db.scalar(
        select(Recall).where(
            Recall.user_id == user.id,
            Recall.car_id == moved.car_id,
            Recall.campaign_id == moved.campaign_id,
        )
    )
    if row is not None and row.deleted_at is not None:
        return None
    if row is None:
        row = Recall(
            user_id=user.id,
            car_id=moved.car_id,
            campaign_id=moved.campaign_id,
            component=moved.component,
            summary=moved.summary,
            consequence=moved.consequence,
            remedy=moved.remedy,
            reported_on=moved.reported_on,
        )
        db.add(row)
        db.flush()
        syncing.touch(
            db,
            row,
            [
                "car_id",
                "campaign_id",
                "component",
                "summary",
                "consequence",
                "remedy",
                "reported_on",
            ],
            now,
        )
    marks = {
        name: getattr(moved, name)
        for name in ("seen_at", "fixed_on", "hidden_at")
        if getattr(moved, name) is not None
    }
    if marks and syncing.merge(db, row, marks, moved.updated_at):
        row.updated_at = now
    return row
