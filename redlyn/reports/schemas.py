"""Request and response bodies for /api/reports and /api/month-closes (docs/API.md, 11 and 12)."""

from __future__ import annotations

import math
from datetime import date
from typing import Annotated

from pydantic import Field, field_validator

from ..core.ids import IdRef
from ..core.schema import ApiModel, UtcTimestamp
from .service import (
    CarTally,
    Deduction,
    ScheduleC,
    Tally,
    TotalsReport,
    YearEnd,
    dollars,
    rate_dollars,
)

# Totals


class TotalsOut(ApiModel):
    business: float
    commute: float
    personal: float
    unanswered: float
    all: float
    trips: int
    unanswered_trips: int

    @classmethod
    def of(cls, tally: Tally) -> TotalsOut:
        return cls(
            business=tally.business,
            commute=tally.commute,
            personal=tally.personal,
            unanswered=tally.unanswered,
            all=tally.all,
            trips=tally.trips,
            unanswered_trips=tally.unanswered_trips,
        )


# Explicit aliases: the camelCase generator would turn line44a into "line44A".
Line44a = Annotated[float, Field(alias="line44a")]
Line44b = Annotated[float, Field(alias="line44b")]
Line44c = Annotated[float, Field(alias="line44c")]


class ScheduleCLinesOut(ApiModel):
    line44a: Line44a
    line44b: Line44b
    line44c: Line44c


class RatePeriodDeductionOut(ApiModel):
    from_: date = Field(alias="from")
    to: date
    business_miles: float
    rate: float | None  # dollars per mile; null when there's no rate for these days
    amount: float
    source: str  # "user" (their own rate), "irs" (Redlyn's built-in IRS rate) or "none"


class YearDeductionOut(ApiModel):
    tax_year: int
    business_miles: float
    # Dollars per mile when one rate covers all of the year's business miles in the range; null
    # when the rate changed in the range (2026) or there's none (see missingRates).
    rate: float | None
    amount: float
    periods: list[RatePeriodDeductionOut]


class DeductionOut(ApiModel):
    amount: float
    by_year: list[YearDeductionOut]
    missing_rates: list[int]

    @classmethod
    def of(cls, deduction: Deduction) -> DeductionOut:
        return cls(
            amount=dollars(deduction.amount_cents),
            by_year=[
                YearDeductionOut(
                    tax_year=line.tax_year,
                    business_miles=line.business_miles,
                    rate=_rate(line.rate_mills),
                    amount=dollars(line.amount_cents),
                    periods=[
                        RatePeriodDeductionOut(
                            from_=period.start,
                            to=period.end,
                            business_miles=period.business_miles,
                            rate=_rate(period.rate_mills),
                            amount=dollars(period.amount_cents),
                            source=period.source,
                        )
                        for period in line.periods
                    ],
                )
                for line in deduction.by_year
            ],
            missing_rates=deduction.missing_rates,
        )


def _rate(mills: int | None) -> float | None:
    return rate_dollars(mills) if mills is not None else None


class CarTotalsOut(ApiModel):
    car_id: str | None
    name: str
    business: float
    commute: float
    personal: float
    unanswered: float
    all: float
    trips: int

    @classmethod
    def of(cls, entry: CarTally) -> CarTotalsOut:
        tally = entry.tally
        return cls(
            car_id=entry.car_id,
            name=entry.name,
            business=tally.business,
            commute=tally.commute,
            personal=tally.personal,
            unanswered=tally.unanswered,
            all=tally.all,
            trips=tally.trips,
        )


class BucketOut(ApiModel):
    start: date
    end: date
    business: float
    commute: float
    personal: float
    unanswered: float


class TotalsReportOut(ApiModel):
    from_: date = Field(alias="from")
    to: date
    timezone: str
    totals: TotalsOut
    schedule_c: ScheduleCLinesOut
    deduction: DeductionOut
    by_car: list[CarTotalsOut]
    buckets: list[BucketOut]

    @classmethod
    def of(cls, report: TotalsReport) -> TotalsReportOut:
        totals = report.totals
        return cls(
            from_=report.first,
            to=report.last,
            timezone=report.zone.key,
            totals=TotalsOut.of(totals),
            schedule_c=ScheduleCLinesOut(
                line44a=totals.business, line44b=totals.commute, line44c=totals.personal
            ),
            deduction=DeductionOut.of(report.deduction),
            by_car=[CarTotalsOut.of(entry) for entry in report.by_car],
            buckets=[
                BucketOut(
                    start=period.start,
                    end=period.end,
                    business=tally.business,
                    commute=tally.commute,
                    personal=tally.personal,
                    unanswered=tally.unanswered,
                )
                for period, tally in report.buckets
            ],
        )


# Schedule C


class VehicleOut(ApiModel):
    car_id: str | None
    name: str
    placed_in_service_on: date | None
    line44a: Line44a
    line44b: Line44b
    line44c: Line44c
    unanswered: float


class ScheduleCOut(ApiModel):
    year: int
    vehicles: list[VehicleOut]
    unanswered_trips: int
    missing_rate: bool

    @classmethod
    def of(cls, report: ScheduleC) -> ScheduleCOut:
        return cls(
            year=report.year,
            vehicles=[
                VehicleOut(
                    car_id=vehicle.car_id,
                    name=vehicle.name,
                    placed_in_service_on=vehicle.placed_in_service_on,
                    line44a=vehicle.tally.business,
                    line44b=vehicle.tally.commute,
                    line44c=vehicle.tally.personal,
                    unanswered=vehicle.tally.unanswered,
                )
                for vehicle in report.vehicles
            ],
            unanswered_trips=report.unanswered_trips,
            missing_rate=report.missing_rate,
        )


# Year-end check


class CarYearOut(ApiModel):
    car_id: str
    name: str
    odometer_start: float | None
    odometer_end: float | None
    odometer_miles: float | None
    tracked_miles: float
    gap_miles: float | None


class YearEndOut(ApiModel):
    year: int
    ready: bool
    unanswered_trips: int
    months_not_closed: list[str]
    missing_rate: bool
    cars: list[CarYearOut]

    @classmethod
    def of(cls, report: YearEnd) -> YearEndOut:
        return cls(
            year=report.year,
            ready=report.ready,
            unanswered_trips=report.unanswered_trips,
            months_not_closed=report.months_not_closed,
            missing_rate=report.missing_rate,
            cars=[
                CarYearOut(
                    car_id=car.car_id,
                    name=car.name,
                    odometer_start=car.odometer_start,
                    odometer_end=car.odometer_end,
                    odometer_miles=car.odometer_miles,
                    tracked_miles=car.tracked_miles,
                    gap_miles=car.gap_miles,
                )
                for car in report.cars
            ],
        )


# Month close


class OdometerReadingIn(ApiModel):
    car_id: Annotated[IdRef, Field(min_length=1, max_length=36)]
    odometer: float = Field(ge=0, le=9_999_999)
    photo_document_id: Annotated[IdRef, Field(min_length=1, max_length=36)] | None = None
    # When the reading was taken (a month closed late). Null: the start of the 1st.
    measured_at: UtcTimestamp | None = None

    @field_validator("odometer")
    @classmethod
    def _finite(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("Enter the odometer in miles.")
        return value


class CloseMonthIn(ApiModel):
    odometers: list[OdometerReadingIn] = Field(default_factory=list)
    notes: str | None = Field(default=None, max_length=5000)
