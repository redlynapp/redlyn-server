"""The daily summary email: yesterday's drives, what still needs an answer, the running month
and year totals, and anything coming due.

The jobs package sends it at each user's dailyEmailHour (default 7:00) in their time zone;
POST /api/settings/daily-email/test sends one now. The numbers come from the reports service,
so the email always agrees with the app.
"""

from __future__ import annotations

import html
import math
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from ..documents import service as documents_service
from ..models import MonthClose, Recall, Reminder, User
from ..reports import odometer
from ..reports.periods import Month, local_date, user_zone
from ..reports.service import (
    TAG_LABELS,
    UNANSWERED_LABEL,
    TotalsReport,
    TripLine,
    car_name,
    cars_by_id,
    load_trips,
    place_names,
    rate_dollars,
    totals_report,
    trip_from,
    trip_to,
    unanswered_count,
)
from .resend import Email

MAX_DRIVES = 50
MAX_DUE = 12
REMINDER_DAYS = 14
REMINDER_MILES = 300.0
DOCUMENT_DAYS = 30
PLACE_WIDTH = 34

INK = "#121418"
MUTED = "#5C636B"
LINE = "#D5D9DC"
DIAL = "#EFF1F2"
RED = "#C41E16"
LOGO_RED = "#E5281E"
BLUE = "#2E6BD6"
TAG_COLORS = {"business": RED, "commute": MUTED, "personal": BLUE}


@dataclass(frozen=True)
class Drive:
    started: datetime  # local
    start: str
    end: str
    miles: float
    tag: str | None
    purpose: str | None
    car: str

    @property
    def label(self) -> str:
        return TAG_LABELS.get(self.tag or "", UNANSWERED_LABEL)


@dataclass
class Summary:
    day: date  # yesterday, the day the drives are from
    zone: ZoneInfo
    drive_count: int  # every drive yesterday
    drive_miles: float
    drives: list[Drive]  # the first MAX_DRIVES of them, oldest first
    unanswered: int  # every drive still waiting for an answer, any day
    unanswered_miles: float
    month: TotalsReport  # month to date, through yesterday
    year: TotalsReport  # year to date, through yesterday
    due: list[str] = field(default_factory=list)

    @property
    def more_drives(self) -> int:
        return self.drive_count - len(self.drives)


def build_summary(db: Session, user: User, now: datetime) -> Summary:
    """The summary for the user's local "yesterday", as of `now`."""
    zone = user_zone(db, user.id)
    today = local_date(now, zone)
    day = today - timedelta(days=1)
    trips = load_trips(db, user.id, day, day, zone)
    places = place_names(db, user.id, trips)
    cars = cars_by_id(db, user.id)
    drives = [_drive(trip, zone, places, cars) for trip in trips]
    count, miles = unanswered_count(db, user.id)
    month = totals_report(db, user.id, Month.of(day).first, day, zone=zone)
    year = totals_report(db, user.id, date(day.year, 1, 1), day, zone=zone)
    return Summary(
        day=day,
        zone=zone,
        drive_count=len(drives),
        drive_miles=math.fsum(trip.miles for trip in trips),
        drives=drives[:MAX_DRIVES],
        unanswered=count,
        unanswered_miles=miles,
        month=month,
        year=year,
        due=coming_up(db, user, today, zone),
    )


def _drive(trip: TripLine, zone: ZoneInfo, places, cars) -> Drive:
    return Drive(
        started=trip.started_at.astimezone(zone),
        start=trip_from(trip, places) or "Unknown place",
        end=trip_to(trip, places) or "Unknown place",
        miles=trip.miles,
        tag=trip.tag if trip.tag in TAG_LABELS else None,
        purpose=trip.purpose,
        car=car_name(cars, trip.car_id),
    )


def coming_up(db: Session, user: User, today: date, zone: ZoneInfo) -> list[str]:
    """Reminders due within two weeks (or 300 miles), papers expiring within 30 days, new
    recalls, and months waiting to be closed. Oldest and most urgent first."""
    cars = cars_by_id(db, user.id)
    items: list[tuple[date, str]] = []

    reminders = list(
        db.scalars(
            select(Reminder).where(
                Reminder.user_id == user.id,
                Reminder.deleted_at.is_(None),
                Reminder.enabled.is_(True),
                or_(Reminder.snoozed_until.is_(None), Reminder.snoozed_until <= today),
                or_(Reminder.next_due_on.is_not(None), Reminder.next_due_odometer.is_not(None)),
            )
        )
    )
    car_ids = {r.car_id for r in reminders if r.car_id and r.next_due_odometer is not None}
    readings = odometer.readings_for_cars(db, user.id, car_ids, zone)
    lines = odometer.mileage_lines(db, user.id, car_ids, zone)
    for reminder in reminders:
        name = _with_car(reminder.title, cars, reminder.car_id)
        if reminder.next_due_on is not None and reminder.next_due_on <= today + timedelta(
            days=REMINDER_DAYS
        ):
            when = reminder.next_due_on
            if when < today:
                items.append((when, f"{name}: overdue since {_short(when)}"))
            else:
                items.append((when, f"{name}: due {_relative(when, today)}"))
            continue
        if reminder.next_due_odometer is not None and reminder.car_id in car_ids:
            estimate = odometer.estimate_at_end_of(
                today,
                readings.get(reminder.car_id, []),
                lines.get(reminder.car_id, odometer.MileageLine([])),
            )
            if estimate is None:
                continue
            left = reminder.next_due_odometer - estimate
            if left <= REMINDER_MILES:
                target = f"{reminder.next_due_odometer:,.0f} mi"
                text = (
                    f"{name}: overdue, was due at {target}"
                    if left < 0
                    else f"{name}: due at {target}, about {left:,.0f} mi to go"
                )
                items.append((today, text))

    # The documents package decides which papers are current: once the new registration is
    # uploaded, last year's stops showing as expired (the same list the Cars tab shows).
    documents = [
        document
        for document in documents_service.current_expiring(
            db, user.id, within_days=DOCUMENT_DAYS, today=today
        )
        if document.expires_on >= today - timedelta(days=DOCUMENT_DAYS)
    ]
    for document in documents:
        title = document.title or document.kind.replace("_", " ").capitalize()
        name = _with_car(title, cars, document.car_id)
        when = document.expires_on
        verb = "expired" if when < today else "expires"
        items.append((when, f"{name}: {verb} {_relative(when, today)}"))

    recalls = db.scalars(
        select(Recall).where(
            Recall.user_id == user.id,
            Recall.deleted_at.is_(None),
            Recall.seen_at.is_(None),
            Recall.fixed_on.is_(None),
            Recall.hidden_at.is_(None),
        )
    )
    for recall in recalls:
        what = recall.component or "Safety recall"
        items.append(
            (
                today - timedelta(days=1),
                f"New recall for {car_name(cars, recall.car_id)}: "
                f"{_title_case(what)} ({recall.campaign_id})",
            )
        )

    open_months = db.scalars(
        select(MonthClose.month).where(
            MonthClose.user_id == user.id,
            MonthClose.deleted_at.is_(None),
            MonthClose.closed_at.is_(None),
        )
    )
    for key in open_months:
        try:
            month = Month.parse(key)
        except Exception:  # only the server writes months; skip anything odd
            continue
        if month.next().first <= today:
            items.append(
                (month.last, f"{month.label} is ready to close: add odometer photos in Redlyn")
            )

    items.sort(key=lambda item: item[0])
    return [text for _, text in items[:MAX_DUE]]


def _with_car(title: str, cars, car_id: str | None) -> str:
    return f"{title} ({car_name(cars, car_id)})" if car_id else title


def _title_case(text: str) -> str:
    return text.capitalize() if text.isupper() else text


def _short(day: date) -> str:
    return f"{day:%b} {day.day}"


def _relative(day: date, today: date) -> str:
    if day == today:
        return "today"
    if day == today + timedelta(days=1):
        return "tomorrow"
    if day.year != today.year:
        return f"{_short(day)}, {day.year}"
    return _short(day)


# Rendering


def _miles(miles: float) -> str:
    return f"{miles:,.1f} mi"


def _count(n: int, one: str, many: str) -> str:
    return f"{n:,} {one if n == 1 else many}"


def _clip(text: str, width: int = PLACE_WIDTH) -> str:
    return text if len(text) <= width else text[: width - 1].rstrip() + "…"


def _time(moment: datetime) -> str:
    return moment.strftime("%I:%M %p").lstrip("0")


def subject_for(summary: Summary, *, test: bool = False) -> str:
    prefix = "Redlyn (test)" if test else "Redlyn"
    day = f"{summary.day:%a} {summary.day:%b} {summary.day.day}"
    count = summary.drive_count
    if count:
        line = f"{day}: {_count(count, 'drive', 'drives')}, {_miles(summary.drive_miles)}"
    else:
        line = f"no drives on {day}"
    if summary.unanswered:
        line += f", {summary.unanswered:,} to answer"
    return f"{prefix}: {line}"


def render(summary: Summary, *, to: str, test: bool = False) -> Email:
    return Email(
        to=to,
        subject=subject_for(summary, test=test),
        text=_text(summary),
        html=_html(summary, test=test),
    )


def daily_email(db: Session, user: User, now: datetime, *, to: str, test: bool = False) -> Email:
    return render(build_summary(db, user, now), to=to, test=test)


def _totals_rows(summary: Summary) -> list[tuple[str, str, str]]:
    month, year = summary.month.totals, summary.year.totals
    rows = [
        ("Business (44a)", _miles(month.business), _miles(year.business)),
        ("Commute (44b)", _miles(month.commute), _miles(year.commute)),
        ("Personal (44c)", _miles(month.personal), _miles(year.personal)),
    ]
    if month.unanswered or year.unanswered:
        rows.append(("Needs an answer", _miles(month.unanswered), _miles(year.unanswered)))
    rows.append(("All drives", _miles(month.all), _miles(year.all)))
    deduction_month = summary.month.deduction
    deduction_year = summary.year.deduction
    if any(line.rates for line in deduction_year.by_year):
        rows.append(
            (
                "Deduction",
                f"${deduction_month.amount_cents / 100:,.2f}",
                f"${deduction_year.amount_cents / 100:,.2f}",
            )
        )
    return rows


def _rate_note(summary: Summary) -> str | None:
    """Which rate the year's deduction used: "Deduction at the 2026 IRS rates: $0.725/mi to
    Jun 30, $0.760/mi from Jul 1." Each drive uses the rate on its date; "your" when the user
    set the year's rates themselves."""
    lines = summary.year.deduction.by_year
    if not lines:
        return None
    line = lines[-1]
    priced = [period for period in line.periods if period.rate_mills is not None]
    if not priced:
        if line.business_miles > 0:
            return (
                f"No {line.tax_year} IRS mileage rate is set yet, so there's no deduction figure. "
                "Add it in Redlyn: Settings, Tax."
            )
        return None
    # A year's rates are all the user's own or all Redlyn's built-in IRS ones.
    whose = "your" if priced[0].source == "user" else "the"
    kind = "" if priced[0].source == "user" else " IRS"
    if len(priced) == 1:
        rate = rate_dollars(priced[0].rate_mills or 0)
        return f"Deduction at {whose} {line.tax_year}{kind} rate of ${rate:.3f}/mi."
    parts = []
    for index, period in enumerate(priced):
        rate = f"${rate_dollars(period.rate_mills or 0):.3f}/mi"
        if index == 0:
            parts.append(f"{rate} to {period.end:%b} {period.end.day}")
        elif index == len(priced) - 1:
            parts.append(f"{rate} from {period.start:%b} {period.start.day}")
        else:
            parts.append(
                f"{rate} {period.start:%b} {period.start.day} to {period.end:%b} {period.end.day}"
            )
    return f"Deduction at {whose} {line.tax_year}{kind} rates: {', '.join(parts)}."


def _month_heading(summary: Summary) -> tuple[str, str]:
    return f"{summary.day:%B} so far", f"{summary.day.year} so far"


def _text(summary: Summary) -> str:
    out: list[str] = []
    day = f"{summary.day:%A}, {summary.day:%B} {summary.day.day}, {summary.day.year}"
    out.append(f"Redlyn daily summary for {day}")
    out.append("")
    count = summary.drive_count
    if count:
        out.append(f"YESTERDAY: {_count(count, 'drive', 'drives')}, {_miles(summary.drive_miles)}")
        for drive in summary.drives:
            what = drive.label
            if drive.tag == "business" and drive.purpose:
                what += f": {drive.purpose}"
            route = f"{_clip(drive.start)} to {_clip(drive.end)}"
            out.append(
                f"  {_time(drive.started):>8}  {route}, {_miles(drive.miles)}, {drive.car}. {what}"
            )
        if summary.more_drives:
            out.append(f"  and {_count(summary.more_drives, 'more drive', 'more drives')}")
    else:
        out.append("YESTERDAY: no drives.")
    out.append("")
    if summary.unanswered:
        out.append(
            f"NEEDS AN ANSWER: {_count(summary.unanswered, 'drive', 'drives')}, "
            f"{_miles(summary.unanswered_miles)}. Open Redlyn to sort them."
        )
    else:
        out.append("NEEDS AN ANSWER: nothing. Every drive is sorted.")
    out.append("")
    month_head, year_head = _month_heading(summary)
    out.append(f"{'TOTALS':<18}{month_head:>16}{year_head:>16}")
    for label, month, year in _totals_rows(summary):
        out.append(f"{label:<18}{month:>16}{year:>16}")
    note = _rate_note(summary)
    if note:
        out.append(note)
    if summary.due:
        out.append("")
        out.append("COMING UP")
        out.extend(f"- {item}" for item in summary.due)
    out.append("")
    out.append(f"Times are {summary.zone.key}. Turn this email off in Redlyn: Settings, Reports.")
    return "\n".join(out) + "\n"


def _html(summary: Summary, *, test: bool) -> str:
    e = html.escape
    day = f"{summary.day:%A}, {summary.day:%B} {summary.day.day}, {summary.day.year}"
    font = "-apple-system, 'Segoe UI', Helvetica, Arial, sans-serif"
    cell = f"padding:6px 8px;border-bottom:1px solid {LINE};vertical-align:top;"
    nowrap = "white-space:nowrap;"
    muted = f"color:{MUTED};"
    parts: list[str] = [
        f'<div style="font-family:{font};color:{INK};background:{DIAL};padding:16px;">',
        '<div style="max-width:640px;margin:0 auto;background:#ffffff;padding:20px;'
        'border-radius:8px;">',
        f'<div style="font-size:22px;font-weight:700;letter-spacing:-0.5px;">redlyn'
        f'<span style="color:{LOGO_RED};">.</span></div>',
        f'<div style="color:{MUTED};font-size:13px;margin-bottom:16px;">'
        f"Daily summary for {e(day)}{' (test)' if test else ''}</div>",
    ]
    count = summary.drive_count
    heading = (
        f"Yesterday: {_count(count, 'drive', 'drives')}, {_miles(summary.drive_miles)}"
        if count
        else "Yesterday: no drives"
    )
    parts.append(f'<h2 style="font-size:16px;margin:16px 0 8px;">{e(heading)}</h2>')
    if summary.drives:
        parts.append('<table style="border-collapse:collapse;width:100%;font-size:13px;">')
        for drive in summary.drives:
            color = TAG_COLORS.get(drive.tag or "", RED)
            what = e(drive.label)
            if drive.tag == "business" and drive.purpose:
                what += f'<br><span style="color:{MUTED};">{e(drive.purpose)}</span>'
            parts.append(
                "<tr>"
                f'<td style="{cell}{nowrap}color:{MUTED};">{e(_time(drive.started))}</td>'
                f'<td style="{cell}">{e(drive.start)} to {e(drive.end)}'
                f'<br><span style="color:{MUTED};">{e(drive.car)}</span></td>'
                f'<td style="{cell}{nowrap}text-align:right;">{e(_miles(drive.miles))}</td>'
                f'<td style="{cell}color:{color};">{what}</td>'
                "</tr>"
            )
        parts.append("</table>")
        if summary.more_drives:
            more = _count(summary.more_drives, "more drive", "more drives")
            parts.append(f'<p style="color:{MUTED};font-size:13px;">and {e(more)}</p>')

    if summary.unanswered:
        text = (
            f"{_count(summary.unanswered, 'drive needs', 'drives need')} an answer "
            f"({_miles(summary.unanswered_miles)}). Open Redlyn to sort them."
        )
        parts.append(
            f'<p style="border:1px dashed {RED};color:{RED};padding:10px;border-radius:6px;'
            f'font-size:14px;">{e(text)}</p>'
        )
    else:
        parts.append(
            f'<p style="{muted}font-size:14px;">Every drive is sorted. Nothing to answer.</p>'
        )

    month_head, year_head = _month_heading(summary)
    parts.append(
        '<table style="border-collapse:collapse;width:100%;font-size:13px;margin-top:8px;">'
    )
    parts.append(
        f'<tr><th style="{cell}text-align:left;color:{MUTED};">Totals</th>'
        f'<th style="{cell}text-align:right;color:{MUTED};">{e(month_head)}</th>'
        f'<th style="{cell}text-align:right;color:{MUTED};">{e(year_head)}</th></tr>'
    )
    for label, month, year in _totals_rows(summary):
        parts.append(
            f'<tr><td style="{cell}">{e(label)}</td>'
            f'<td style="{cell}text-align:right;">{e(month)}</td>'
            f'<td style="{cell}text-align:right;">{e(year)}</td></tr>'
        )
    parts.append("</table>")
    note = _rate_note(summary)
    if note:
        parts.append(f'<p style="color:{MUTED};font-size:12px;">{e(note)}</p>')

    if summary.due:
        parts.append('<h2 style="font-size:16px;margin:16px 0 8px;">Coming up</h2><ul>')
        parts.extend(
            f'<li style="font-size:13px;margin:4px 0;">{e(item)}</li>' for item in summary.due
        )
        parts.append("</ul>")

    parts.append(
        f'<p style="{muted}font-size:12px;margin-top:20px;">Times are {e(summary.zone.key)}. '
        "Turn this email off in Redlyn: Settings, Reports.</p>"
    )
    parts.append("</div></div>")
    return "".join(parts)
