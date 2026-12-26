"""Reports, exports and month close (docs/API.md, sections 11 and 12)."""

from __future__ import annotations

from datetime import date
from typing import Annotated, Any

from fastapi import APIRouter, Query, Response

from ..core.deps import CurrentUser, DbSession
from ..core.schema import Page
from . import month_close, move_in
from .clock import Now
from .csv_export import spreadsheet_csv, trips_csv
from .mileage_log import build_mileage_log
from .periods import MAX_YEAR, MIN_YEAR, Bucket, Month, check_range, invalid, user_zone
from .schemas import CloseMonthIn, ScheduleCOut, TotalsReportOut, YearEndOut
from .service import (
    car_filter,
    cars_by_id,
    load_trips,
    parse_tag,
    place_names,
    rate_book,
    schedule_c,
    totals_report,
    year_end,
)

# Declare full paths on each route (e.g. "/api/...") so docs/API.md reads the same as the code.
router = APIRouter(tags=["reports"])

FromDate = Annotated[date, Query(alias="from", description="First local date, YYYY-MM-DD.")]
ToDate = Annotated[date, Query(description="Last local date, inclusive.")]
CarParam = Annotated[
    str | None, Query(alias="carId", description="A car id, or unknown for Unknown car.")
]
TagParam = Annotated[str | None, Query(description="business, commute or personal.")]
YearParam = Annotated[int, Query(ge=MIN_YEAR, le=MAX_YEAR)]

_BUCKETS = ("day", "week", "month", "none")
# A trip can only be from 2000 to 2100 (trips/records.py).
EVERY_TRIP_FROM = date(1999, 12, 31)
EVERY_TRIP_TO = date(2100, 1, 1)


@router.get("/api/reports/totals", response_model=TotalsReportOut)
def totals(
    db: DbSession,
    user: CurrentUser,
    from_: FromDate,
    to: ToDate,
    bucket: str | None = None,
    car_id: CarParam = None,
) -> TotalsReportOut:
    if bucket and bucket not in _BUCKETS:
        raise invalid("bucket: Use day, week, month or none.")
    kind: Bucket = bucket or "none"  # type: ignore[assignment]  # checked above
    check_range(from_, to)
    car = car_filter(db, user.id, car_id)
    return TotalsReportOut.of(totals_report(db, user.id, from_, to, bucket=kind, car=car))


@router.get("/api/reports/schedule-c", response_model=ScheduleCOut)
def schedule_c_report(db: DbSession, user: CurrentUser, year: YearParam) -> ScheduleCOut:
    return ScheduleCOut.of(schedule_c(db, user.id, year))


@router.get("/api/reports/year-end", response_model=YearEndOut)
def year_end_check(db: DbSession, user: CurrentUser, now: Now, year: YearParam) -> YearEndOut:
    return YearEndOut.of(year_end(db, user, year, now))


@router.get("/api/reports/trips.csv", response_class=Response)
def trips_csv_export(
    db: DbSession,
    user: CurrentUser,
    from_: FromDate,
    to: ToDate,
    car_id: CarParam = None,
    tag: TagParam = None,
) -> Response:
    check_range(from_, to)
    car = car_filter(db, user.id, car_id)
    zone = user_zone(db, user.id)
    trips = load_trips(db, user.id, from_, to, zone, car=car, tag=parse_tag(tag))
    body = trips_csv(
        trips,
        zone=zone,
        places=place_names(db, user.id, trips),
        cars=cars_by_id(db, user.id),
        rates=rate_book(db, user.id, {trip.day.year for trip in trips}),
    )
    return Response(
        content=body.encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers=_download(f"redlyn-trips-{from_.isoformat()}-{to.isoformat()}.csv", "attachment"),
    )


@router.get("/api/reports/trips-spreadsheet.csv", response_class=Response)
def trips_spreadsheet_export(
    db: DbSession,
    user: CurrentUser,
    from_: Annotated[date | None, Query(alias="from")] = None,
    to: date | None = None,
    car_id: CarParam = None,
    tag: TagParam = None,
) -> Response:
    """The file for moving between apps. No dates means every trip."""
    if (from_ is None) != (to is None):
        raise invalid("from: Send both from and to, or neither for every trip.")
    first, last = (from_, to) if from_ and to else (EVERY_TRIP_FROM, EVERY_TRIP_TO)
    check_range(first, last)
    car = car_filter(db, user.id, car_id)
    zone = user_zone(db, user.id)
    trips = load_trips(db, user.id, first, last, zone, car=car, tag=parse_tag(tag))
    body = spreadsheet_csv(
        trips,
        zone=zone,
        places=place_names(db, user.id, trips),
        cars=cars_by_id(db, user.id),
        rates=rate_book(db, user.id, {trip.day.year for trip in trips}),
    )
    name = f"redlyn-spreadsheet-{from_}-{to}.csv" if from_ else "redlyn-spreadsheet.csv"
    return Response(
        content=body.encode("utf-8"),
        media_type="text/csv; charset=utf-8",
        headers=_download(name, "attachment"),
    )


@router.get("/api/reports/mileage-log.pdf", response_class=Response)
def mileage_log_export(
    db: DbSession,
    user: CurrentUser,
    now: Now,
    from_: FromDate,
    to: ToDate,
    car_id: CarParam = None,
    tag: TagParam = None,
) -> Response:
    check_range(from_, to)
    car = car_filter(db, user.id, car_id)
    pdf = build_mileage_log(db, user, from_, to, car=car, tag=parse_tag(tag), now=now)
    return Response(
        content=pdf,
        media_type="application/pdf",
        headers=_download(
            f"redlyn-mileage-log-{from_.isoformat()}-{to.isoformat()}.pdf", "attachment"
        ),
    )


def _download(filename: str, disposition: str) -> dict[str, str]:
    # The name is built from validated dates only, so it needs no escaping.
    return {
        "Content-Disposition": f'{disposition}; filename="{filename}"',
        "Cache-Control": "no-store",
    }


# Month close


@router.get("/api/month-closes", response_model=Page[dict[str, Any]])
def list_month_closes(
    db: DbSession,
    user: CurrentUser,
    year: Annotated[int | None, Query(ge=MIN_YEAR, le=MAX_YEAR)] = None,
) -> dict[str, Any]:
    views = month_close.list_month_closes(db, user.id, year)
    return {"items": [view.json() for view in views], "nextCursor": None}


@router.post("/api/month-closes/{month}/close")
def close(
    month: str, body: CloseMonthIn, db: DbSession, user: CurrentUser, now: Now
) -> dict[str, Any]:
    readings = [
        month_close.ReadingIn(
            car_id=reading.car_id,
            odometer=reading.odometer,
            photo_document_id=reading.photo_document_id,
            measured_at=reading.measured_at,
        )
        for reading in body.odometers
    ]
    extra = {"notes": body.notes} if "notes" in body.model_fields_set else {}
    view = month_close.close_month(db, user, Month.parse(month), readings, now=now, **extra)
    return view.json()


@router.post("/api/month-closes/{month}/reopen")
def reopen(month: str, db: DbSession, user: CurrentUser, now: Now) -> dict[str, Any]:
    return month_close.reopen_month(db, user, Month.parse(month), now=now).json()


# Moving an account here from a phone


@router.post("/api/move-in")
def take_move_in(
    body: move_in.MoveInBody, db: DbSession, user: CurrentUser, now: Now
) -> dict[str, Any]:
    return move_in.move_in(db, user, body, now=now)
