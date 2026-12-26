"""The maintenance report PDF for one car (GET /api/cars/{id}/maintenance-report.pdf).

What's in it: the car, the summary (odometer, miles in the period, service and fuel spend, cost
per mile, MPG), registration / insurance / smog dates, upcoming work (reminders and open to-dos),
open recalls, and the service history with costs. The period defaults to all time.

**Cost per mile** here is the running cost: service plus fuel bought in the period, over the miles
driven in it. Miles driven come from the odometer estimate at each end of the period when there
are readings, else from tracked trips. The fuel-only figure (full-tank method) is shown too.

Everything the user typed goes through xml escaping before it reaches reportlab's markup.

It shares the mileage log's PDF kit (reports/pdfkit.py): the brand fonts and colors, the vector
wordmark, and "Page X of Y" footers, so Redlyn's two PDFs look like one family.
"""

from __future__ import annotations

import io
from dataclasses import dataclass
from datetime import date
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.enums import TA_RIGHT
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import inch
from reportlab.pdfgen.canvas import Canvas
from reportlab.platypus import (
    KeepTogether,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..core.timestamps import utcnow
from ..documents.schemas import EXPIRY_KINDS
from ..fuel import stats as fuel_stats
from ..models import Car, Document, FuelFillup, Recall, ServiceRecord, Todo
from ..reports.pdfkit import DIAL, INK, LINE, MUTED, RED, draw_wordmark, fonts, numbered_canvas
from . import odometer, reminders
from .common import day_range, local_today, user_zone
from .manual import describe

PANEL = DIAL
PAGE = letter
MARGIN = 0.7 * inch


@dataclass
class ReportData:
    car: Car
    vehicle: str
    start: date | None
    end: date | None
    today: date
    odometer_now: float | None
    miles: float | None
    services: list[ServiceRecord]
    service_cents: int
    fuel_cents: int
    fuel: fuel_stats.FuelStats
    documents: list[Document]
    upcoming: list[reminders.Due]
    todos: list[Todo]
    recalls: list[Recall]

    @property
    def running_cost_per_mile(self) -> float | None:
        total = self.service_cents + self.fuel_cents
        if not self.miles or self.miles <= 0 or total == 0:
            return None
        return total / 100 / self.miles


def gather(db: Session, car: Car, start: date | None, end: date | None) -> ReportData:
    tz = user_zone(db, car.user_id)
    lo, hi = day_range(start, end, tz)
    facts = reminders.Facts(db, tz)

    services_stmt = select(ServiceRecord).where(
        ServiceRecord.user_id == car.user_id,
        ServiceRecord.car_id == car.id,
        ServiceRecord.deleted_at.is_(None),
    )
    if start is not None:
        services_stmt = services_stmt.where(ServiceRecord.performed_on >= start)
    if end is not None:
        services_stmt = services_stmt.where(ServiceRecord.performed_on <= end)
    services = list(
        db.scalars(services_stmt.order_by(ServiceRecord.performed_on, ServiceRecord.created_at))
    )

    fills_stmt = select(FuelFillup.total_cents).where(
        FuelFillup.user_id == car.user_id,
        FuelFillup.car_id == car.id,
        FuelFillup.deleted_at.is_(None),
    )
    if lo is not None:
        fills_stmt = fills_stmt.where(FuelFillup.filled_at >= lo)
    if hi is not None:
        fills_stmt = fills_stmt.where(FuelFillup.filled_at < hi)
    fuel_cents = sum(c for c in db.scalars(fills_stmt) if c is not None)

    known = odometer.readings(db, car, tz)
    now = utcnow()
    period_end = min(hi, now) if hi is not None else now
    period_start = lo if lo is not None else (known[0].at if known else None)
    miles: float | None = None
    if known and period_start is not None:
        at_start = odometer.estimate(db, car, tz, at=period_start, known=known)
        at_end = odometer.estimate(db, car, tz, at=period_end, known=known)
        if at_start is not None and at_end is not None and at_end > at_start:
            miles = at_end - at_start
    if miles is None:
        tracked = odometer.trip_miles(db, car, lo, period_end)
        miles = tracked or None

    car_facts = facts.for_car(car.id, car.user_id)
    upcoming = [
        item
        for item in reminders.list_due(db, car.user_id, car_id=car.id, facts=facts)
        if item.reminder.enabled and (item.next_due_on or item.next_due_odometer is not None)
    ]
    return ReportData(
        car=car,
        vehicle=describe(car),
        start=start,
        end=end,
        today=local_today(tz),
        odometer_now=car_facts.odometer_now(db, tz) if car_facts else None,
        miles=miles,
        services=services,
        service_cents=sum(s.cost_cents or 0 for s in services),
        fuel_cents=fuel_cents,
        fuel=fuel_stats.stats(db, car, start=lo, end=hi),
        documents=_current_documents(db, car),
        upcoming=upcoming,
        todos=list(
            db.scalars(
                select(Todo)
                .where(
                    Todo.user_id == car.user_id,
                    Todo.car_id == car.id,
                    Todo.deleted_at.is_(None),
                    Todo.done.is_(False),
                )
                .order_by(Todo.position, Todo.created_at)
            )
        ),
        recalls=list(
            db.scalars(
                select(Recall)
                .where(
                    Recall.user_id == car.user_id,
                    Recall.car_id == car.id,
                    Recall.deleted_at.is_(None),
                    Recall.fixed_on.is_(None),
                    Recall.hidden_at.is_(None),
                )
                .order_by(Recall.reported_on.desc(), Recall.campaign_id)
            )
        ),
    )


def _current_documents(db: Session, car: Car) -> list[Document]:
    """The newest registration, insurance and smog document (by expiry, then upload)."""
    rows = db.scalars(
        select(Document).where(
            Document.user_id == car.user_id,
            Document.car_id == car.id,
            Document.deleted_at.is_(None),
            Document.kind.in_(EXPIRY_KINDS),
        )
    )
    best: dict[str, Document] = {}
    for doc in rows:
        current = best.get(doc.kind)
        key = (doc.expires_on or date.min, doc.created_at)
        if current is None or key > (current.expires_on or date.min, current.created_at):
            best[doc.kind] = doc
    return [best[kind] for kind in EXPIRY_KINDS if kind in best]


# --- Rendering -------------------------------------------------------------------------------


def render(data: ReportData) -> bytes:
    styles = _styles()
    buffer = io.BytesIO()
    title = f"Maintenance report: {data.car.name}"
    doc = SimpleDocTemplate(
        buffer,
        pagesize=PAGE,
        leftMargin=MARGIN,
        rightMargin=MARGIN,
        topMargin=0.95 * inch,
        bottomMargin=0.8 * inch,
        title=title,
        author="Redlyn",
        subject=f"Service history and upcoming work for {data.vehicle}",
        creator="Redlyn",
    )
    width = doc.width
    story: list = []

    story.append(Paragraph("MAINTENANCE REPORT", styles["kicker"]))
    story.append(Paragraph(_x(data.car.name), styles["title"]))
    facts = [data.vehicle if data.vehicle != data.car.name else None]
    if data.car.vin:
        facts.append(f"VIN {data.car.vin}")
    if data.car.plate:
        facts.append(f"Plate {data.car.plate} {data.car.plate_state or ''}".strip())
    story.append(Paragraph(_x(" · ".join(f for f in facts if f)) or "&nbsp;", styles["sub"]))
    story.append(
        Paragraph(
            _x(f"{_period(data.start, data.end)} · Generated {_day(data.today)}"), styles["sub"]
        )
    )
    story.append(Spacer(1, 14))

    summary = [
        ("Odometer (estimated)", _miles(data.odometer_now)),
        ("Miles in this period", _miles(data.miles)),
        ("Service spend", _money(data.service_cents)),
        ("Fuel spend", _money(data.fuel_cents)),
        ("Running cost per mile", _rate(data.running_cost_per_mile)),
        ("Fuel cost per mile", _rate(data.fuel.cost_per_mile)),
        ("Average MPG", f"{data.fuel.mpg:.1f}" if data.fuel.mpg is not None else "n/a"),
    ]
    story.append(_summary_table(summary, width, styles))
    story.append(Spacer(1, 16))

    story.extend(_section("Registration, insurance and smog", styles))
    if data.documents:
        rows = [["Kind", "Issued", "Expires", "Status"]]
        for d in data.documents:
            rows.append(
                [
                    d.kind.capitalize(),
                    _day(d.issued_on),
                    _day(d.expires_on),
                    _expiry_status(d.expires_on, data.today),
                ]
            )
        story.append(_table(rows, [0.28, 0.22, 0.22, 0.28], width, styles))
    else:
        story.append(
            Paragraph("No registration, insurance or smog documents yet.", styles["empty"])
        )
    story.append(Spacer(1, 14))

    story.extend(_section("Upcoming work", styles))
    if data.upcoming or data.todos:
        rows = [["What", "Date", "Odometer", "Status"]]
        for item in data.upcoming:
            rows.append(
                [
                    item.reminder.title,
                    _day(item.next_due_on),
                    _miles(item.next_due_odometer, blank="-"),
                    _due_status(item),
                ]
            )
        for todo in data.todos:
            cost = (
                f" (about {_money(todo.cost_estimate_cents)})" if todo.cost_estimate_cents else ""
            )
            label = "Planned" if todo.kind == "other" else todo.kind.capitalize()
            rows.append([f"To-do: {todo.title}{cost}", "-", "-", label])
        story.append(_table(rows, [0.46, 0.16, 0.16, 0.22], width, styles))
    else:
        story.append(Paragraph("Nothing scheduled.", styles["empty"]))
    story.append(Spacer(1, 14))

    story.extend(_section("Open recalls", styles))
    if data.recalls:
        for recall in data.recalls:
            block = [
                Paragraph(
                    _x(f"{recall.campaign_id} · {recall.component or 'Component not listed'}")
                    + (f" · reported {_day(recall.reported_on)}" if recall.reported_on else ""),
                    styles["recall_head"],
                ),
                Paragraph(_x(recall.summary), styles["body"]),
            ]
            if recall.consequence:
                block.append(Paragraph(_label("Risk:") + _x(recall.consequence), styles["body"]))
            if recall.remedy:
                block.append(Paragraph(_label("Remedy:") + _x(recall.remedy), styles["body"]))
            block.append(Spacer(1, 8))
            story.append(KeepTogether(block))
    else:
        story.append(Paragraph("No open recalls on file.", styles["empty"]))
    story.append(Spacer(1, 14))

    story.extend(_section("Service history", styles))
    if data.services:
        rows = [["Date", "Odometer", "Work", "Shop", "Cost"]]
        for s in data.services:
            work = s.title + (f" ({s.category})" if s.category else "")
            rows.append(
                [
                    _day(s.performed_on),
                    _miles(s.odometer, blank="-"),
                    work,
                    s.shop or "-",
                    _money(s.cost_cents) if s.cost_cents is not None else "-",
                ]
            )
        rows.append(["", "", "Total", "", _money(data.service_cents)])
        story.append(_table(rows, [0.14, 0.15, 0.39, 0.18, 0.14], width, styles, total_row=True))
    else:
        story.append(Paragraph("No service records in this period.", styles["empty"]))

    doc.build(story, canvasmaker=numbered_canvas(_page_furniture(data.car.name)))
    return buffer.getvalue()


def _page_furniture(car_name: str):
    """The wordmark at the top of every page, and the footer with "Page X of Y"."""

    def decorate(canvas: Canvas, number: int, count: int) -> None:
        f = fonts()
        canvas.saveState()
        draw_wordmark(canvas, MARGIN, PAGE[1] - 0.4 * inch, 64)
        canvas.setStrokeColor(LINE)
        canvas.setLineWidth(0.6)
        canvas.line(MARGIN, 0.5 * inch, PAGE[0] - MARGIN, 0.5 * inch)
        canvas.setFont(f.text, 7.5)
        canvas.setFillColor(MUTED)
        canvas.drawString(MARGIN, 0.34 * inch, f"Redlyn maintenance report · {car_name}"[:100])
        canvas.drawRightString(PAGE[0] - MARGIN, 0.34 * inch, f"Page {number} of {count}")
        canvas.restoreState()

    return decorate


def _label(text: str) -> str:
    return f'<font name="{fonts().heading}">{_x(text)}</font> '


def _styles() -> dict[str, ParagraphStyle]:
    f = fonts()
    base = ParagraphStyle("base", fontName=f.text, fontSize=9.5, leading=13, textColor=INK)
    return {
        "kicker": ParagraphStyle(
            "kicker",
            parent=base,
            fontName=f.heading,
            fontSize=9,
            textColor=RED,
            spaceAfter=4,
        ),
        "title": ParagraphStyle(
            "title", parent=base, fontName=f.heading, fontSize=24, leading=27, spaceAfter=4
        ),
        "sub": ParagraphStyle("sub", parent=base, textColor=MUTED, fontSize=9.5),
        "h2": ParagraphStyle(
            "h2", parent=base, fontName=f.heading, fontSize=13, leading=16, spaceAfter=6
        ),
        "body": base,
        "cell": ParagraphStyle("cell", parent=base, fontSize=9, leading=12),
        "cell_head": ParagraphStyle(
            "cell_head",
            parent=base,
            fontName=f.numbers,
            fontSize=8,
            leading=11,
            textColor=MUTED,
        ),
        "cell_right": ParagraphStyle(
            "cell_right", parent=base, fontSize=9, leading=12, alignment=TA_RIGHT
        ),
        "empty": ParagraphStyle("empty", parent=base, textColor=MUTED),
        "recall_head": ParagraphStyle("recall_head", parent=base, fontName=f.heading),
        "label": ParagraphStyle("label", parent=base, textColor=MUTED, fontSize=8.5),
        "value": ParagraphStyle("value", parent=base, fontName=f.numbers, fontSize=14, leading=17),
    }


def _section(title: str, styles: dict[str, ParagraphStyle]) -> list:
    return [Paragraph(_x(title), styles["h2"])]


def _summary_table(items: list[tuple[str, str]], width: float, styles) -> Table:
    cells = [
        [Paragraph(_x(label), styles["label"]), Paragraph(_x(value), styles["value"])]
        for label, value in items
    ]
    # Two cards per row.
    rows = []
    for i in range(0, len(cells), 2):
        pair = cells[i : i + 2]
        row = []
        for label, value in pair:
            row.append([label, value])
        while len(row) < 2:
            row.append("")
        rows.append(row)
    table = Table(rows, colWidths=[width / 2, width / 2])
    table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, -1), PANEL),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 10),
                ("TOPPADDING", (0, 0), (-1, -1), 6),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                ("LINEBELOW", (0, 0), (-1, -2), 0.5, colors.white),
            ]
        )
    )
    return table


def _table(
    rows: list[list[str]], fractions: list[float], width: float, styles, *, total_row: bool = False
) -> Table:
    last_col = len(fractions) - 1
    data = []
    for r, row in enumerate(rows):
        cells = []
        for c, value in enumerate(row):
            style = styles["cell_head"] if r == 0 else styles["cell"]
            if r > 0 and c == last_col and total_row:
                style = styles["cell_right"]
            cells.append(Paragraph(_x(str(value)), style))
        data.append(cells)
    table = Table(data, colWidths=[f * width for f in fractions], repeatRows=1)
    commands = [
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LINEBELOW", (0, 0), (-1, 0), 0.8, INK),
        ("LINEBELOW", (0, 1), (-1, -1), 0.4, LINE),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
    ]
    if total_row:
        commands.append(("LINEABOVE", (0, -1), (-1, -1), 0.8, INK))
        commands.append(("FONTNAME", (0, -1), (-1, -1), fonts().heading))
    table.setStyle(TableStyle(commands))
    return table


# --- Formatting ------------------------------------------------------------------------------


def _x(text: str | None) -> str:
    return escape(text or "")


def _day(value: date | None) -> str:
    return f"{value:%b} {value.day}, {value.year}" if value else "-"


def _period(start: date | None, end: date | None) -> str:
    if start is None and end is None:
        return "All time"
    if start is None:
        return f"Through {_day(end)}"
    if end is None:
        return f"Since {_day(start)}"
    return f"{_day(start)} to {_day(end)}"


def _miles(value: float | None, *, blank: str = "n/a") -> str:
    return f"{value:,.0f} mi" if value is not None else blank


def _money(cents: int) -> str:
    return f"${cents / 100:,.2f}"


def _rate(value: float | None) -> str:
    return f"${value:,.3f}/mi" if value is not None else "n/a"


def _expiry_status(expires: date | None, today: date) -> str:
    if expires is None:
        return "No expiry date"
    days = (expires - today).days
    if days < 0:
        return f"Expired {-days} day{'s' if days != -1 else ''} ago"
    if days == 0:
        return "Expires today"
    if days <= 30:
        return f"Expires in {days} day{'s' if days != 1 else ''}"
    return "Current"


def _due_status(item: reminders.Due) -> str:
    if item.overdue:
        parts = []
        if item.days_left is not None and item.days_left < 0:
            parts.append(f"{-item.days_left} days")
        if item.miles_left is not None and item.miles_left < 0:
            parts.append(f"{-item.miles_left:,.0f} mi")
        return "Overdue by " + " / ".join(parts)
    parts = []
    if item.days_left is not None:
        parts.append("today" if item.days_left == 0 else f"in {item.days_left} days")
    if item.miles_left is not None:
        parts.append(f"in {item.miles_left:,.0f} mi")
    return "Due " + " or ".join(parts) if parts else "Scheduled"


def file_name(car: Car, today: date) -> str:
    slug = "".join(ch if ch.isalnum() else "-" for ch in car.name.lower()).strip("-")
    slug = "-".join(part for part in slug.split("-") if part)[:40] or "car"
    return f"redlyn-maintenance-{slug}-{today.isoformat()}.pdf"
