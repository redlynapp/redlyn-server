"""Read-only queries behind the Claude connector's tools. Every function takes the signed-in
user's id and only ever reads that user's rows; nothing here writes.

The numbers come from the same services the app's REST routes use, so the connector, the app
and the daily email can't disagree:
- trips, the unanswered list: redlyn.trips.queries (and driving.zones for local days);
- totals, deductions, Schedule C, month and year reports, month close, the year-end check:
  redlyn.reports;
- garage status, odometer estimates, MPG, reminders due: redlyn.garage (and redlyn.fuel);
- papers that expire: redlyn.documents (the current card of each kind, like the Cars tab).
This module checks the tool's arguments and turns those answers into the tool's JSON: local
dates and times, names instead of ids, miles rounded for reading.
"""

from __future__ import annotations

import re
from datetime import date
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from ..core.errors import ApiError
from ..core.timestamps import format_utc, utcnow
from ..documents import service as documents
from ..driving import zones
from ..garage import common as garage_common
from ..garage import reminders as garage_reminders
from ..garage import status as garage_status
from ..models import Car, Document, Reminder, Trip, User
from ..reports import month_close
from ..reports import service as reports
from ..reports.periods import MIN_YEAR, Month
from ..trips import queries as trip_queries

SCHEDULE_C_LINE = reports.SCHEDULE_C_LINE
UNKNOWN_CAR = reports.UNKNOWN_CAR_NAME
DEFAULT_LIMIT = 50
MAX_LIMIT = 200
NEXT_REMINDERS = 5
GARAGE_DOCUMENT_DAYS = 60


class QueryError(ValueError):
    """A request the tools can't answer as asked. The message is shown to Claude."""


# --- Time zones and dates ---------------------------------------------------------------------


def user_zone(db: Session, user_id: str) -> ZoneInfo:
    return zones.user_zone(db, user_id)


def today_in(zone: ZoneInfo) -> date:
    return utcnow().astimezone(zone).date()


def parse_day(text: str, name: str) -> date:
    try:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text.strip()):
            raise ValueError
        return date.fromisoformat(text.strip())
    except ValueError:
        raise QueryError(f"{name} must be a date like 2026-10-28.") from None


def check_range(start: date, end: date) -> None:
    if start > end:
        raise QueryError("from_date must be on or before to_date.")


def add_months(day: date, months: int) -> date:
    return garage_common.add_months(day, months)


def _miles(value: float) -> float:
    return round(value, 2)


def _money(cents: int) -> float:
    return round(cents / 100 + 0.0, 2)


# --- Names and the car argument ---------------------------------------------------------------


def car_label(cars: dict[str, Car], car_id: str | None) -> str:
    return reports.car_name(cars, car_id)


def resolve_car_filter(db: Session, user_id: str, car_id: str | None) -> reports.CarFilter:
    """Every car (no argument), drives with no car ("unknown"), or one of this user's cars."""
    if car_id is None or car_id == "":
        return reports.ALL_CARS
    if car_id == "unknown":
        return reports.CarFilter(unknown=True)
    car = garage_common.owned(db, Car, user_id, car_id)
    if car is None:
        raise QueryError(
            f"There's no car with id {car_id}. Call garage_status to see the car ids, "
            'or use "unknown" for drives with no car.'
        )
    return reports.CarFilter(car_id=car.id)


# --- Trips ------------------------------------------------------------------------------------


def trip_out(
    trip: Trip, zone: ZoneInfo, cars: dict[str, Car], places: dict[str, str]
) -> dict[str, Any]:
    start = trip.started_at.astimezone(zone)
    end = trip.ended_at.astimezone(zone)
    return {
        "id": trip.id,
        "date": start.date().isoformat(),
        "startTime": start.strftime("%H:%M"),
        "endTime": end.strftime("%H:%M"),
        "endDate": end.date().isoformat() if end.date() != start.date() else None,
        "from": _where(
            trip.start_place_id, trip.start_address, trip.start_lat, trip.start_lon, places
        ),
        "to": _where(trip.end_place_id, trip.end_address, trip.end_lat, trip.end_lon, places),
        "miles": _miles(trip.miles),
        # The part of `miles` that came from a map route where the GPS was missing, not GPS.
        "estimatedMiles": _miles(sum(gap["routeMiles"] for gap in trip.estimated_gaps))
        if trip.estimated_gaps
        else None,
        "tag": trip.tag,
        "scheduleCLine": SCHEDULE_C_LINE.get(trip.tag or ""),
        "status": "sorted" if trip.tag else "needs_answer",
        "taggedBy": trip.tag_source if trip.tag else None,
        "reason": trip.tag_reason,
        "confidence": trip.confidence,
        "purpose": trip.purpose,
        "notes": trip.notes,
        "car": car_label(cars, trip.car_id),
        "carId": trip.car_id,
        "addedByHand": trip.manual,
        "startedAt": format_utc(trip.started_at),
        "endedAt": format_utc(trip.ended_at),
    }


def _where(
    place_id: str | None,
    address: str | None,
    lat: float | None,
    lon: float | None,
    places: dict[str, str],
) -> str:
    """How a drive's end reads: the saved place (with its address if different), else the
    address, else the coordinates."""
    if place_id and place_id in places:
        name = places[place_id]
        return f"{name} ({address})" if address and address != name else name
    return reports.location_label(None, address, lat, lon) or "Unknown"


def _page(
    db: Session, user_id: str, conditions: list[Any], limit: int, cursor: str | None
) -> tuple[list[Trip], str | None, dict[str, Car], dict[str, str]]:
    try:
        rows, next_cursor = trip_queries.page_newest_first(
            db, conditions, limit=max(1, min(limit, MAX_LIMIT)), cursor=cursor
        )
    except ApiError:
        raise QueryError(
            "That cursor isn't valid. Leave it out to start from the newest."
        ) from None
    cars = reports.cars_by_id(db, user_id, (trip.car_id for trip in rows))
    places = reports.place_names(db, user_id, rows)  # type: ignore[arg-type]  # same fields
    return rows, next_cursor, cars, places


def list_trips(
    db: Session,
    user_id: str,
    *,
    from_date: str,
    to_date: str,
    tag: str | None = None,
    status: str | None = None,
    car_id: str | None = None,
    limit: int = DEFAULT_LIMIT,
    cursor: str | None = None,
) -> dict[str, Any]:
    zone = user_zone(db, user_id)
    start, end = parse_day(from_date, "from_date"), parse_day(to_date, "to_date")
    check_range(start, end)
    car = resolve_car_filter(db, user_id, car_id)
    start_utc, end_utc = zones.day_bounds(start, end, zone)
    conditions = trip_queries.where(
        user_id,
        start=start_utc,
        end=end_utc,
        car_id=car.car_id,
        unknown_car=car.unknown,
        tag=tag,
        status=status,  # type: ignore[arg-type]  # the tool's schema allows only the two values
    )
    rows, next_cursor, cars, places = _page(db, user_id, conditions, limit, cursor)
    return {
        "from": start.isoformat(),
        "to": end.isoformat(),
        "timezone": zone.key,
        "today": today_in(zone).isoformat(),
        "trips": [trip_out(trip, zone, cars, places) for trip in rows],
        "nextCursor": next_cursor,
    }


def unanswered(
    db: Session, user_id: str, *, limit: int = DEFAULT_LIMIT, cursor: str | None = None
) -> dict[str, Any]:
    zone = user_zone(db, user_id)
    conditions = trip_queries.where(user_id, status="needs_answer")
    rows, next_cursor, cars, places = _page(db, user_id, conditions, limit, cursor)
    count, miles = trip_queries.needs_answer(db, user_id)
    return {
        "timezone": zone.key,
        "today": today_in(zone).isoformat(),
        "count": count,
        "miles": _miles(miles),
        "trips": [trip_out(trip, zone, cars, places) for trip in rows],
        "nextCursor": next_cursor,
    }


# --- Totals (reports.service) -----------------------------------------------------------------


def tally_out(tally: reports.Tally) -> dict[str, Any]:
    return {
        "business": _miles(tally.business),
        "commute": _miles(tally.commute),
        "personal": _miles(tally.personal),
        "unanswered": _miles(tally.unanswered),
        "all": _miles(tally.all),
        "trips": tally.trips,
        "unansweredTrips": tally.unanswered_trips,
    }


def schedule_c_out(tally: reports.Tally) -> dict[str, float]:
    return {
        "line44a": _miles(tally.business),
        "line44b": _miles(tally.commute),
        "line44c": _miles(tally.personal),
    }


def deduction_out(deduction: reports.Deduction) -> dict[str, Any]:
    return {
        "amount": _money(deduction.amount_cents),
        "byYear": [
            {
                "taxYear": line.tax_year,
                "businessMiles": _miles(line.business_miles),
                "rate": _rate(line.rate_mills),
                "amount": _money(line.amount_cents),
                "periods": [
                    {
                        "from": period.start.isoformat(),
                        "to": period.end.isoformat(),
                        "businessMiles": _miles(period.business_miles),
                        "rate": _rate(period.rate_mills),
                        "amount": _money(period.amount_cents),
                        "rateSource": period.source,
                    }
                    for period in line.periods
                ],
            }
            for line in deduction.by_year
        ],
        "missingRates": list(deduction.missing_rates),
    }


def _rate(mills: int | None) -> float | None:
    return None if mills is None else reports.rate_dollars(mills)


def _by_car_out(report: reports.TotalsReport) -> list[dict[str, Any]]:
    return [
        {"carId": entry.car_id, "name": entry.name, **tally_out(entry.tally)}
        for entry in report.by_car
    ]


def totals(
    db: Session, user_id: str, *, from_date: str, to_date: str, car_id: str | None = None
) -> dict[str, Any]:
    zone = user_zone(db, user_id)
    start, end = parse_day(from_date, "from_date"), parse_day(to_date, "to_date")
    check_range(start, end)
    car = resolve_car_filter(db, user_id, car_id)
    report = reports.totals_report(db, user_id, start, end, car=car, zone=zone)
    return {
        "from": start.isoformat(),
        "to": end.isoformat(),
        "timezone": zone.key,
        "today": today_in(zone).isoformat(),
        "totals": tally_out(report.totals),
        "scheduleC": schedule_c_out(report.totals),
        "deduction": deduction_out(report.deduction),
        "byCar": _by_car_out(report),
    }


# --- Month and year reports (reports.service, reports.month_close) ----------------------------


def report(db: Session, user_id: str, *, period: str) -> dict[str, Any]:
    period = period.strip()
    zone = user_zone(db, user_id)
    today = today_in(zone)
    if re.fullmatch(r"\d{4}-\d{2}", period):
        year, number = int(period[:4]), int(period[5:])
        if not 1 <= number <= 12:
            raise QueryError("period must be a month like 2026-10 or a year like 2026.")
        month = Month(year, number)
        start, end, kind = month.first, month.last, "month"
    elif re.fullmatch(r"\d{4}", period):
        year = int(period)
        start, end, kind = date(year, 1, 1), date(year, 12, 31), "year"
    else:
        raise QueryError("period must be a month like 2026-10 or a year like 2026.")
    if start > today:
        raise QueryError(f"{period} hasn't started yet (today is {today.isoformat()}).")
    if start.year < MIN_YEAR:
        raise QueryError(f"period must be {MIN_YEAR} or later.")

    bucket = "week" if kind == "month" else "month"
    totals_report = reports.totals_report(db, user_id, start, end, bucket=bucket, zone=zone)
    result: dict[str, Any] = {
        "period": period,
        "kind": kind,
        "from": start.isoformat(),
        "to": end.isoformat(),
        "timezone": zone.key,
        "today": today.isoformat(),
        "inProgress": end >= today,
        "through": min(end, today).isoformat(),
        "totals": tally_out(totals_report.totals),
        "scheduleC": schedule_c_out(totals_report.totals),
        "deduction": deduction_out(totals_report.deduction),
        "byCar": _by_car_out(totals_report),
    }
    spans = [
        {"start": span.start.isoformat(), "end": span.end.isoformat(), **tally_out(tally)}
        for span, tally in totals_report.buckets
    ]
    if kind == "month":
        result["byWeek"] = spans
        result["monthClose"] = _month_close(db, user_id, month)
    else:
        result["byMonth"] = spans
        result["vehicles"] = _vehicles(db, user_id, year, zone)
        result["yearEnd"] = _year_end(db, user_id, year)
    return result


def _month_close(db: Session, user_id: str, month: Month) -> dict[str, Any]:
    view = month_close.find_month_close(db, user_id, month)
    if view is None:
        return {"status": "not_started", "closedAt": None, "odometers": []}
    cars = reports.cars_by_id(db, user_id, (reading.car_id for reading in view.odometers))
    return {
        "status": "closed" if view.row.closed_at else "open",
        "closedAt": format_utc(view.row.closed_at) if view.row.closed_at else None,
        "odometers": [
            {"carId": r.car_id, "car": car_label(cars, r.car_id), "odometer": r.odometer}
            for r in view.odometers
        ],
        "notes": view.row.notes,
    }


def _vehicles(db: Session, user_id: str, year: int, zone: ZoneInfo) -> list[dict[str, Any]]:
    """Schedule C Part IV (or Form 4562 Part V) is per vehicle: one block per car driven."""
    return [
        {
            "carId": vehicle.car_id,
            "name": vehicle.name,
            "placedInServiceOn": (
                vehicle.placed_in_service_on.isoformat() if vehicle.placed_in_service_on else None
            ),
            **schedule_c_out(vehicle.tally),
            "unanswered": _miles(vehicle.tally.unanswered),
        }
        for vehicle in reports.schedule_c(db, user_id, year, zone).vehicles
    ]


def _year_end(db: Session, user_id: str, year: int) -> dict[str, Any]:
    user = db.get(User, user_id)
    assert user is not None  # the connector's token belongs to a live account
    check = reports.year_end(db, user, year, utcnow())
    return {
        "ready": check.ready,
        "unansweredTrips": check.unanswered_trips,
        "monthsNotClosed": check.months_not_closed,
        "missingRate": check.missing_rate,
        "cars": [
            {
                "carId": car.car_id,
                "name": car.name,
                "odometerStart": _round1(car.odometer_start),
                "odometerEnd": _round1(car.odometer_end),
                "trackedMiles": _miles(car.tracked_miles),
                "gapMiles": _round1(car.gap_miles),
            }
            for car in check.cars
        ],
    }


def _round1(value: float | None) -> float | None:
    return None if value is None else round(value, 1)


# --- The garage (garage.status, garage.reminders, documents) ----------------------------------


def _reminder_out(item: garage_reminders.Due, cars: dict[str, Car]) -> dict[str, Any]:
    reminder = item.reminder
    return {
        "type": "reminder",
        "reminderId": reminder.id,
        "kind": reminder.kind,
        "title": reminder.title,
        "carId": reminder.car_id,
        "car": car_label(cars, reminder.car_id) if reminder.car_id else None,
        "dueOn": item.next_due_on.isoformat() if item.next_due_on else None,
        "daysLeft": item.days_left,
        "dueOdometer": item.next_due_odometer,
        "milesLeft": item.miles_left,
        "overdue": item.overdue,
        "repeats": _repeat_text(reminder),
        "lastDoneOn": reminder.last_done_on.isoformat() if reminder.last_done_on else None,
        "snoozedUntil": reminder.snoozed_until.isoformat() if reminder.snoozed_until else None,
        "notes": reminder.notes,
    }


def _repeat_text(reminder: Reminder) -> str | None:
    parts = []
    if reminder.every_miles:
        parts.append(f"every {reminder.every_miles:,.0f} mi")
    if reminder.every_months:
        unit = "month" if reminder.every_months == 1 else "months"
        parts.append(f"every {reminder.every_months} {unit}")
    return " or ".join(parts) or None


def _document_out(document: Document, today: date, cars: dict[str, Car]) -> dict[str, Any]:
    assert document.expires_on is not None
    days_left = (document.expires_on - today).days
    return {
        "type": "expiry",
        "documentId": document.id,
        "kind": document.kind,
        "title": document.title or document.kind.capitalize(),
        "carId": document.car_id,
        "car": car_label(cars, document.car_id) if document.car_id else None,
        "expiresOn": document.expires_on.isoformat(),
        "daysLeft": days_left,
        "expired": days_left < 0,
    }


def _due_sort_key(item: dict[str, Any]) -> tuple[Any, ...]:
    """Overdue and expired first, then by days left; due-by-miles-only ones last."""
    overdue = item.get("overdue") or item.get("expired")
    days = item.get("daysLeft")
    miles = item.get("milesLeft")
    return (not overdue, days is None, days if days is not None else 0, miles or 0)


def _short(text: str | None, limit: int) -> str | None:
    if text is None or len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _has_due(item: garage_reminders.Due) -> bool:
    return item.active and (item.next_due_on is not None or item.next_due_odometer is not None)


def garage(db: Session, user_id: str, *, include_sold: bool = False) -> dict[str, Any]:
    zone = user_zone(db, user_id)
    today = today_in(zone)
    facts = garage_reminders.Facts(db, zone)
    cars = reports.cars_by_id(db, user_id)
    out = []
    for car in garage_status.live_cars(db, user_id, include_sold=include_sold):
        summary = garage_status.car_status(db, car, facts)
        # Soonest due first, in the same order as the Cars tab (garage.reminders.soonest_first).
        due = [
            _reminder_out(item, cars)
            for item in garage_reminders.list_due(db, user_id, car_id=car.id, facts=facts)
            if _has_due(item)
        ]
        papers = documents.current_expiring(
            db, user_id, within_days=GARAGE_DOCUMENT_DAYS, today=today, car_id=car.id
        )
        service = garage_status.last_service(db, car)
        mpg = summary.mpg
        out.append(
            {
                "carId": car.id,
                "name": car.name,
                "year": car.year,
                "make": car.make,
                "model": car.model,
                "trim": car.trim,
                "plate": car.plate,
                "plateState": car.plate_state,
                "vin": car.vin,
                "fuelType": car.fuel_type,
                "isDefault": car.is_default,
                "soldOn": car.sold_on.isoformat() if car.sold_on else None,
                "placedInServiceOn": (
                    car.placed_in_service_on.isoformat() if car.placed_in_service_on else None
                ),
                "odometerEstimate": summary.odometer_estimate,
                "nextReminders": due[:NEXT_REMINDERS],
                "expiringDocuments": [_document_out(d, today, cars) for d in papers],
                "openRecalls": [
                    {
                        "campaignId": r.campaign_id,
                        "component": r.component,
                        "summary": _short(r.summary, 400),
                        "remedy": _short(r.remedy, 300),
                        "reportedOn": r.reported_on.isoformat() if r.reported_on else None,
                        "seen": r.seen_at is not None,
                    }
                    for r in garage_status.open_recalls(db, car)
                ],
                "openTodos": [
                    {"title": t.title, "kind": t.kind, "notes": t.notes}
                    for t in garage_status.open_todos(db, car)
                ],
                "mpg": {
                    "last": mpg.last if mpg else None,
                    "average": mpg.average if mpg else None,
                    "fuelCostPerMile": summary.cost_per_mile if mpg else None,
                },
                "lastService": (
                    {
                        "date": service.performed_on.isoformat(),
                        "title": service.title,
                        "odometer": service.odometer,
                        "shop": service.shop,
                        "cost": garage_common.from_cents(service.cost_cents),
                    }
                    if service
                    else None
                ),
            }
        )
    return {"timezone": zone.key, "today": today.isoformat(), "cars": out}


def upcoming(
    db: Session,
    user_id: str,
    *,
    within_days: int = 60,
    within_miles: float = 500,
    car_id: str | None = None,
) -> dict[str, Any]:
    if within_days < 0 or within_miles < 0:
        raise QueryError("within_days and within_miles can't be negative.")
    zone = user_zone(db, user_id)
    today = today_in(zone)
    car = resolve_car_filter(db, user_id, car_id)
    if car.unknown:
        raise QueryError('Reminders belong to a car; pass a car id, not "unknown".')
    cars = reports.cars_by_id(db, user_id)
    facts = garage_reminders.Facts(db, zone)

    items: list[dict[str, Any]] = []
    for item in garage_reminders.list_due(db, user_id, car_id=car.car_id, facts=facts):
        if not _has_due(item):
            continue
        by_date = item.days_left is not None and item.days_left <= within_days
        by_miles = item.miles_left is not None and item.miles_left <= within_miles
        if by_date or by_miles:
            items.append(_reminder_out(item, cars))
    papers = documents.current_expiring(
        db, user_id, within_days=within_days, today=today, car_id=car.car_id
    )
    items.extend(_document_out(document, today, cars) for document in papers)
    items.sort(key=_due_sort_key)
    return {
        "timezone": zone.key,
        "today": today.isoformat(),
        "withinDays": within_days,
        "withinMiles": within_miles,
        "items": items,
    }
