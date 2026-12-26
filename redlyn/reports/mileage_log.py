"""GET /api/reports/mileage-log.pdf: the mileage log a tax preparer expects.

IRS Publication 463 asks for each business drive's date, destination, business purpose and
miles, and the vehicle's total miles for the year. So the log has:
- a title block: whose log, the dates, which car(s) and drives, the time zone used;
- Schedule C Part IV per vehicle: line 43 (placed in service), 44a business, 44b commuting,
  44c other, plus odometer readings at the start and end of the period when Redlyn has them;
- the standard mileage rate and the deduction for each rate period (the rate on each drive's
  date) and tax year;
- every drive, by month with month subtotals: date, time, from, to, business purpose,
  category, vehicle and miles.

The summary always covers every drive in the period for the chosen car(s); ?tag= narrows only
the drive list (tag=business is the business-only log preparers usually want).
"""

from __future__ import annotations

import io
import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from itertools import groupby
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

from reportlab.lib.colors import white
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import landscape, letter
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import inch
from reportlab.pdfgen.canvas import Canvas
from reportlab.platypus import (
    BaseDocTemplate,
    CondPageBreak,
    Flowable,
    Frame,
    KeepTogether,
    LongTable,
    PageTemplate,
    Paragraph,
    Spacer,
    Table,
    TableStyle,
)
from sqlalchemy.orm import Session

from ..models import Car, User
from . import odometer
from .pdfkit import BLUE, DIAL, INK, LINE, MUTED, RED, draw_wordmark, fonts, numbered_canvas
from .periods import Month, local_date, user_zone
from .service import (
    CATEGORIES,
    TAG_LABELS,
    UNANSWERED_LABEL,
    UNKNOWN_CAR_NAME,
    CarFilter,
    Deduction,
    TotalsReport,
    TripLine,
    car_name,
    cars_by_id,
    load_trips,
    place_names,
    totals_report,
    trip_from,
    trip_to,
)

SUMMARY_TITLE = "Vehicle miles for Schedule C, Part IV (Form 4562, Part V)"
PAGE = landscape(letter)
MARGIN = 0.5 * inch
TOP = 0.75 * inch
BOTTOM = 0.6 * inch
WIDTH = PAGE[0] - 2 * MARGIN

LOG_COLUMNS = (
    ("Date", 62),
    ("Time", 62),
    ("From", 134),
    ("To", 134),
    ("Business purpose", 140),
    ("Category", 72),
    ("Vehicle", 66),
    ("Miles", 50),
)
VEHICLE_COLUMNS = (
    ("Vehicle", 152),
    ("Placed in service (line 43)", 88),
    ("Business (44a)", 68),
    ("Commuting (44b)", 68),
    ("Other (44c)", 68),
    ("Needs an answer", 68),
    ("Total", 68),
    ("Odometer start", 70),
    ("Odometer end", 70),
)


@dataclass
class LogData:
    email: str
    first: date
    last: date
    zone: ZoneInfo
    generated_on: date
    car_label: str
    tag: str | None
    trips: list[TripLine]
    places: Mapping[str, str]
    cars: Mapping[str, Car]
    summary: TotalsReport
    odometers: Mapping[str, tuple[float | None, float | None]]


def build_mileage_log(
    db: Session,
    user: User,
    first: date,
    last: date,
    *,
    car: CarFilter,
    tag: str | None,
    now: datetime,
) -> bytes:
    zone = user_zone(db, user.id)
    summary = totals_report(db, user.id, first, last, car=car, zone=zone)
    trips = load_trips(db, user.id, first, last, zone, car=car, tag=tag)
    cars = cars_by_id(db, user.id)
    today = local_date(now, zone)
    if car.unknown:
        car_label = UNKNOWN_CAR_NAME
    elif car.car_id:
        car_label = car_name(cars, car.car_id)
    else:
        car_label = "All cars"

    car_ids = [entry.car_id for entry in summary.by_car if entry.car_id]
    readings = odometer.readings_for_cars(db, user.id, car_ids, zone)
    lines = odometer.mileage_lines(db, user.id, car_ids, zone)
    odometers = {}
    for car_id in car_ids:
        car_readings = readings.get(car_id, [])
        line = lines.get(car_id, odometer.MileageLine([]))
        odometers[car_id] = (
            odometer.estimate_at_end_of(first - timedelta(days=1), car_readings, line),
            odometer.estimate_at_end_of(min(last, today), car_readings, line),
        )

    return render(
        LogData(
            email=user.email,
            first=first,
            last=last,
            zone=zone,
            generated_on=today,
            car_label=car_label,
            tag=tag,
            trips=trips,
            places=place_names(db, user.id, trips),
            cars=cars,
            summary=summary,
            odometers=odometers,
        )
    )


# Formatting


def period_label(first: date, last: date) -> str:
    """ "October 1 – October 31, 2026"."""
    if first == last:
        return _long_date(first)
    if first.year == last.year:
        return f"{first:%B} {first.day} – {last:%B} {last.day}, {last.year}"
    return f"{_long_date(first)} – {_long_date(last)}"


def _long_date(day: date) -> str:
    return f"{day:%B} {day.day}, {day.year}"


def miles_text(miles: float | None) -> str:
    return "" if miles is None else f"{miles:,.1f}"


def money_text(cents: int) -> str:
    return f"${cents / 100:,.2f}"


def rate_text(mills: int) -> str:
    return f"${mills / 1000:.3f}"


RATE_SOURCE = {"irs": "IRS rate", "user": "rate set in Redlyn"}


def deduction_notes(deduction: Deduction) -> list[str]:
    """The deduction, one line per rate period with business miles: the IRS can change the rate
    mid-year (2026: 72.5 cents to June 30, 76 cents from July 1), and each drive uses the rate
    on its date."""
    notes = []
    for line in deduction.by_year:
        for period in line.periods:
            span = _span(period.start, period.end, line.tax_year)
            miles = miles_text(period.business_miles)
            if period.rate_mills is None:
                notes.append(
                    f"{line.tax_year}{span}: no IRS standard mileage rate is set in Redlyn "
                    f"(Settings, Tax), so there's no deduction figure for {miles} business miles."
                )
                continue
            source = RATE_SOURCE.get(period.source, "rate")
            notes.append(
                f"{line.tax_year}{span} standard mileage rate ({source}): "
                f"{rate_text(period.rate_mills)} per mile × {miles} business miles = "
                f"{money_text(period.amount_cents)}"
            )
        if len(line.periods) > 1 and line.amount_cents:
            notes.append(f"{line.tax_year} deduction: {money_text(line.amount_cents)}")
    if len(deduction.by_year) > 1 and deduction.amount_cents:
        notes.append(f"Deduction for the period: {money_text(deduction.amount_cents)}")
    return notes


def _span(start: date, end: date, year: int) -> str:
    """ ", Jan 1 – Jun 30" for part of a year; nothing for all of it."""
    if start == date(year, 1, 1) and end == date(year, 12, 31):
        return ""
    if start == end:
        return f", {start:%b} {start.day}"
    return f", {start:%b} {start.day} – {end:%b} {end.day}"


def _p(text: str, style: ParagraphStyle) -> Paragraph:
    return Paragraph(escape(text), style)


# Layout


@dataclass(frozen=True)
class _Styles:
    title: ParagraphStyle
    subtitle: ParagraphStyle
    section: ParagraphStyle
    text: ParagraphStyle
    small: ParagraphStyle
    muted: ParagraphStyle
    cell: ParagraphStyle
    header_cell: ParagraphStyle
    header_number: ParagraphStyle
    missing: ParagraphStyle
    tags: dict[str, ParagraphStyle]


def _styles() -> _Styles:
    f = fonts()
    text = ParagraphStyle("text", fontName=f.text, fontSize=9, leading=12, textColor=INK)
    cell = ParagraphStyle("cell", parent=text, fontSize=8, leading=10)
    header_cell = ParagraphStyle(
        "header", parent=cell, fontName=f.numbers, fontSize=8, leading=9.5, textColor=MUTED
    )
    tag_colors = {"business": RED, "commute": MUTED, "personal": BLUE, "unanswered": RED}
    return _Styles(
        title=ParagraphStyle(
            "title", fontName=f.heading, fontSize=24, leading=26, textColor=INK, alignment=TA_RIGHT
        ),
        subtitle=ParagraphStyle(
            "subtitle",
            fontName=f.numbers,
            fontSize=13,
            leading=16,
            textColor=INK,
            alignment=TA_RIGHT,
        ),
        section=ParagraphStyle(
            "section", fontName=f.heading, fontSize=13, leading=16, textColor=INK, spaceBefore=4
        ),
        text=text,
        small=ParagraphStyle("small", parent=text, fontSize=8.5, leading=11),
        muted=ParagraphStyle("muted", parent=text, fontSize=8.5, leading=11, textColor=MUTED),
        cell=cell,
        header_cell=header_cell,
        header_number=ParagraphStyle("header_number", parent=header_cell, alignment=TA_RIGHT),
        missing=ParagraphStyle("missing", parent=cell, textColor=RED),
        tags={
            name: ParagraphStyle(f"tag_{name}", parent=cell, textColor=color)
            for name, color in tag_colors.items()
        },
    )


class _Wordmark(Flowable):
    def __init__(self, width: float) -> None:
        super().__init__()
        self.width = width
        self.height = width * 211 / 658

    def draw(self) -> None:
        draw_wordmark(self.canv, 0, self.height, self.width)


def render(data: LogData) -> bytes:
    styles = _styles()
    period = period_label(data.first, data.last)
    buffer = io.BytesIO()
    doc = BaseDocTemplate(
        buffer,
        pagesize=PAGE,
        leftMargin=MARGIN,
        rightMargin=MARGIN,
        topMargin=TOP,
        bottomMargin=BOTTOM,
        title=f"Mileage log, {period}",
        author="Redlyn",
        subject=f"Mileage log for {data.email}, {period}",
        creator="Redlyn",
    )
    frame = Frame(MARGIN, BOTTOM, WIDTH, PAGE[1] - TOP - BOTTOM, id="body", showBoundary=0)
    doc.addPageTemplates([PageTemplate(id="page", frames=[frame])])

    story: list[Flowable] = []
    story += _title_block(data, period, styles)
    story += _summary(data, styles)
    story += _drive_log(data, styles)
    doc.build(story, canvasmaker=numbered_canvas(_page_furniture(data.email, period)))
    return buffer.getvalue()


def _page_furniture(email: str, period: str):
    def decorate(canvas: Canvas, number: int, count: int) -> None:
        f = fonts()
        canvas.saveState()
        if number > 1:
            draw_wordmark(canvas, MARGIN, PAGE[1] - 0.32 * inch, 54)
            canvas.setFont(f.numbers, 9)
            canvas.setFillColor(MUTED)
            right = PAGE[0] - MARGIN
            canvas.drawRightString(right, PAGE[1] - 0.42 * inch, f"Mileage log, {period}")
        canvas.setStrokeColor(LINE)
        canvas.setLineWidth(0.6)
        canvas.line(MARGIN, 0.42 * inch, PAGE[0] - MARGIN, 0.42 * inch)
        canvas.setFont(f.text, 7.5)
        canvas.setFillColor(MUTED)
        canvas.drawString(MARGIN, 0.28 * inch, f"Redlyn mileage log for {email}, {period}")
        canvas.drawRightString(PAGE[0] - MARGIN, 0.28 * inch, f"Page {number} of {count}")
        canvas.restoreState()

    return decorate


def _title_block(data: LogData, period: str, s: _Styles) -> list[Flowable]:
    heading = Table(
        [[_Wordmark(118), [Paragraph("Mileage log", s.title), _p(period, s.subtitle)]]],
        colWidths=[WIDTH * 0.4, WIDTH * 0.6],
        style=TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "BOTTOM"),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
            ]
        ),
    )
    if data.tag:
        drives = f"{TAG_LABELS[data.tag]} drives only"
    else:
        drives = "All drives (business, commute, personal)"
    facts = [
        ("Taxpayer", data.email),
        ("Vehicles", data.car_label),
        ("Drives listed", drives),
        ("Times", f"Local time, {data.zone.key}"),
        ("Generated", f"{data.generated_on:%b} {data.generated_on.day}, {data.generated_on.year}"),
    ]
    widths = [WIDTH * share for share in (0.24, 0.14, 0.26, 0.22, 0.14)]
    meta = Table(
        [
            [_p(label.upper(), s.header_cell) for label, _ in facts],
            [_p(value, s.small) for _, value in facts],
        ],
        colWidths=widths,
        style=TableStyle(
            [
                ("LINEABOVE", (0, 0), (-1, 0), 1.2, INK),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, 0), 6),
                ("BOTTOMPADDING", (0, -1), (-1, -1), 0),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ]
        ),
    )
    return [heading, Spacer(1, 10), meta, Spacer(1, 16)]


def _summary(data: LogData, s: _Styles) -> list[Flowable]:
    f = fonts()
    summary = data.summary
    header = [
        _p(label, s.header_cell if index < 2 else s.header_number)
        for index, (label, _) in enumerate(VEHICLE_COLUMNS)
    ]
    rows: list[list[object]] = [header]
    for entry in summary.by_car:
        car = data.cars.get(entry.car_id or "")
        placed = car.placed_in_service_on if car is not None else None
        start, end = data.odometers.get(entry.car_id or "", (None, None))
        rows.append(
            [
                _p(entry.name, s.cell),
                f"{placed:%m/%d/%Y}" if placed else ("" if car is None else "Not set"),
                miles_text(entry.tally.business),
                miles_text(entry.tally.commute),
                miles_text(entry.tally.personal),
                miles_text(entry.tally.unanswered),
                miles_text(entry.tally.all),
                miles_text(start),
                miles_text(end),
            ]
        )
    totals = summary.totals
    if len(summary.by_car) != 1:
        rows.append(
            [
                _p("All vehicles", s.cell),
                "",
                miles_text(totals.business),
                miles_text(totals.commute),
                miles_text(totals.personal),
                miles_text(totals.unanswered),
                miles_text(totals.all),
                "",
                "",
            ]
        )
    table = Table(
        rows,
        colWidths=[width for _, width in VEHICLE_COLUMNS],
        repeatRows=1,
        style=TableStyle(
            [
                *_grid_style(),
                ("FONT", (1, 1), (-1, -1), f.numbers, 9),
                ("ALIGN", (2, 1), (-1, -1), "RIGHT"),
                *(_total_row_style(f.heading) if len(summary.by_car) != 1 else []),
            ]
        ),
    )

    notes: list[Flowable] = [_p(text, s.small) for text in deduction_notes(summary.deduction)]
    if totals.unanswered_trips:
        one = totals.unanswered_trips == 1
        drives, need, they = ("drive", "needs", "It's") if one else ("drives", "need", "They're")
        notes.append(
            _p(
                f"{totals.unanswered_trips:,} {drives} ({miles_text(totals.unanswered)} mi) still "
                f"{need} an answer in Redlyn. {they} on no line until sorted.",
                s.small,
            )
        )
    if not summary.by_car:
        notes.append(_p("No drives in this period.", s.muted))
    notes.append(
        _p(
            "Odometer readings come from month-close photos, service records, fill-ups and each "
            "car's starting reading; between readings Redlyn adds the miles it tracked.",
            s.muted,
        )
    )
    return [
        KeepTogether([_p(SUMMARY_TITLE, s.section), Spacer(1, 4), table]),
        Spacer(1, 8),
        *[item for note in notes for item in (note, Spacer(1, 2))],
        Spacer(1, 14),
    ]


def _drive_log(data: LogData, s: _Styles) -> list[Flowable]:
    f = fonts()
    title = "Drive log" if data.tag is None else f"Drive log: {TAG_LABELS[data.tag].lower()} drives"
    story: list[Flowable] = [CondPageBreak(1.5 * inch), _p(title, s.section), Spacer(1, 4)]
    if not data.trips:
        story.append(_p("No drives match.", s.muted))
        return story

    header = [
        _p(label, s.header_number if label == "Miles" else s.header_cell)
        for label, _ in LOG_COLUMNS
    ]
    widths = [width for _, width in LOG_COLUMNS]
    for month, month_trips in groupby(data.trips, key=lambda trip: Month.of(trip.day)):
        trips = list(month_trips)
        miles = math.fsum(trip.miles for trip in trips)
        rows: list[list[object]] = [header]
        for trip in trips:
            rows.append(_log_row(trip, data, s))
        count = "1 drive" if len(trips) == 1 else f"{len(trips):,} drives"
        subtotal = _p(f"{month.label}: {count}", s.cell)
        rows.append([subtotal, "", "", "", "", "", "", miles_text(miles)])
        table = LongTable(
            rows,
            colWidths=widths,
            repeatRows=1,
            style=TableStyle(
                [
                    *_grid_style(),
                    ("FONT", (0, 1), (1, -1), f.numbers, 8.5),
                    ("FONT", (-1, 1), (-1, -1), f.numbers, 8.5),
                    ("ALIGN", (-1, 0), (-1, -1), "RIGHT"),
                    ("ROWBACKGROUNDS", (0, 1), (-1, -2), [white, DIAL]),
                    ("LINEABOVE", (0, -1), (-1, -1), 0.8, INK),
                    ("FONT", (-1, -1), (-1, -1), f.heading, 9),
                    ("SPAN", (0, -1), (6, -1)),
                ]
            ),
        )
        story += [
            CondPageBreak(1.2 * inch),
            _p(f"{month.label}", s.text),
            Spacer(1, 3),
            table,
            Spacer(1, 12),
        ]
    total = math.fsum(trip.miles for trip in data.trips)
    count = "1 drive" if len(data.trips) == 1 else f"{len(data.trips):,} drives"
    story.append(_p(f"Total in this log: {count}, {miles_text(total)} mi", s.section))
    return story


def _log_row(trip: TripLine, data: LogData, s: _Styles) -> list[object]:
    started = trip.started_at.astimezone(data.zone)
    ended = trip.ended_at.astimezone(data.zone)
    category = trip.category
    label = TAG_LABELS[category] if category in CATEGORIES else UNANSWERED_LABEL
    if trip.purpose:
        purpose = _p(trip.purpose, s.cell)
    elif category == "business":
        purpose = _p("No purpose entered", s.missing)
    else:
        purpose = ""
    return [
        f"{started:%m/%d/%Y}",
        f"{started:%H:%M}–{ended:%H:%M}",
        _p(trip_from(trip, data.places), s.cell),
        _p(trip_to(trip, data.places), s.cell),
        purpose,
        _p(label, s.tags[category]),
        _p(car_name(data.cars, trip.car_id), s.cell),
        miles_text(trip.miles),
    ]


def _total_row_style(font: str) -> list[tuple]:
    return [("LINEABOVE", (0, -1), (-1, -1), 0.8, INK), ("FONT", (0, -1), (-1, -1), font, 9)]


def _grid_style() -> list[tuple]:
    return [
        ("BACKGROUND", (0, 0), (-1, 0), DIAL),
        ("LINEBELOW", (0, 0), (-1, 0), 0.8, INK),
        ("LINEBELOW", (0, 1), (-1, -1), 0.25, LINE),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("TEXTCOLOR", (0, 1), (-1, -1), INK),
    ]
