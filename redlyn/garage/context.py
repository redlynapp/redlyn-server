"""What the AI may look up about one car while it works: its profile and quick specs, service log,
fuel log, reminders and to-dos, recalls, and its owner's manual by page.

Every lookup reads only this car's rows of this car's owner, and sends no VIN or plate (they
aren't needed to answer). The text is compact JSON, cut short where a log is long. Used by the
car assistant (garage/manual.py), quick specs (garage/specs.py) and nothing else.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from datetime import date
from functools import cached_property
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..core.ai import Tool
from ..core.http import redact
from ..documents.storage import resolve
from ..fuel import stats as fuel_stats
from ..models import Car, Document, Recall, Reminder, ServiceRecord, Todo
from . import manual as manual_pages
from . import reminders as reminder_math
from .common import from_cents, from_mills, local_date, local_today, user_zone

SERVICE_ROWS = 25
FUEL_ROWS = 12
MANUAL_BUDGET = 24_000
"""Characters of manual pages one search_manual call returns."""


def _no_arguments() -> dict[str, Any]:
    return {"type": "object", "properties": {}, "required": [], "additionalProperties": False}


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


# A card or account number typed into a note: 12 to 19 digits, with spaces or dashes between.
_LONG_NUMBER = re.compile(r"(?<!\d)(?:\d[ -]?){11,18}\d(?!\d)")


def _cut(text: str | None, limit: int) -> str | None:
    """Free text from their records, as a tool result shows it: on one line, cut short, with a VIN
    or a card or account number someone pasted into it taken out."""
    if text is None:
        return None
    text = _LONG_NUMBER.sub("<number>", redact(" ".join(text.split())))
    return text if len(text) <= limit else text[: limit - 1] + "…"


class CarContext:
    """One car's records, read on demand for one request."""

    def __init__(self, db: Session, files_dir: Path, car: Car, *, today: date | None = None):
        self.db = db
        self.files_dir = files_dir
        self.car = car
        self.tz = user_zone(db, car.user_id)
        self.today = today or local_today(self.tz)

    @property
    def vehicle(self) -> str:
        return manual_pages.describe(self.car)

    @property
    def engine(self) -> str | None:
        """The engine from the car's quick specs ("3.6L V6"), if they have one."""
        from . import specs as spec_store  # specs imports this module

        return spec_store.resolve(self.car).engine

    # --- The manual ---------------------------------------------------------------------------

    @cached_property
    def manual(self) -> Document | None:
        return manual_pages.current_manual(self.db, self.car)

    @cached_property
    def manual_text(self) -> tuple[str, ...] | None:
        """Each page's text, or None when there's no manual or it has no text layer (scanned)."""
        doc = self.manual
        if doc is None:
            return None
        path = resolve(self.files_dir, doc.file_path)
        pages = manual_pages.read_pages(str(path), doc.sha256) if path.is_file() else ()
        if not pages:
            return None
        if sum(len(p) for p in pages) < manual_pages.MIN_CHARS_PER_PAGE * len(pages):
            return None
        return pages

    def search_manual(self, query: str) -> str:
        pages = self.manual_text
        if not pages:
            return "There's no readable manual for this car."
        indices = manual_pages.pick_pages(pages, query, MANUAL_BUDGET, cover=False)
        if not indices:
            return "Nothing in the manual matched. Try other words (the manual's own terms)."
        title = (self.manual.title if self.manual else None) or "Owner's manual"
        body = "\n".join(f"[Page {i + 1}]\n{pages[i]}" for i in indices if pages[i])
        return f"From {title}, the pages that best match:\n{body}"

    def statement(self, quote: str, page: int) -> str | None:
        """The whole statement on that page the quote comes from (manual.statement)."""
        if self.manual_text is None:
            return None
        return manual_pages.statement(self.manual_text, quote, page)

    def find_quote(self, quote: str, page: int) -> int | None:
        """The page a quote is really on (the one named first), or None if it isn't in the
        manual at all."""
        kept = manual_pages.check_sources(
            [manual_pages.ManualCite(page=page, quote=quote)], self.manual_text, None
        )
        return kept[0]["page"] if kept else None

    def search_manual_tool(self) -> Tool:
        return Tool(
            name="search_manual",
            description=(
                "Search this car's owner's manual. Returns the best-matching pages, each "
                'marked "[Page N]". Use the manual\'s own words (e.g. "engine oil capacity", '
                '"tire pressure"). Call it again with other words if the first try misses.'
            ),
            parameters={
                "type": "object",
                "properties": {"query": {"type": "string", "description": "What to look for."}},
                "required": ["query"],
                "additionalProperties": False,
            },
            run=lambda args: self.search_manual(str(args.get("query", ""))[:300]),
        )

    # --- Records ------------------------------------------------------------------------------

    def profile(self) -> str:
        car = self.car
        facts = reminder_math.Facts(self.db, self.tz).for_car(car.id, car.user_id)
        odometer = facts.odometer_now(self.db, self.tz) if facts is not None else None
        from . import specs as spec_store  # specs imports this module

        resolved = spec_store.resolve(car)
        specs = []
        for item in resolved.items:
            entry: dict[str, Any] = {"key": item.key, "value": item.value}
            if item.detail:
                entry["detail"] = item.detail
            if item.amount is not None:
                entry["amount"] = item.amount
                entry["unit"] = item.unit
            entry["checked"] = spec_store.is_checked(item)
            entry["source"] = item.source
            if item.page:
                entry["manualPage"] = item.page
            specs.append(entry)
        return _dump(
            {
                "name": car.name,
                "year": car.year,
                "make": car.make,
                "model": car.model,
                "trim": car.trim,
                "fuelType": car.fuel_type,
                "engine": resolved.engine,
                "odometerEstimateMiles": round(odometer) if odometer is not None else None,
                "today": self.today.isoformat(),
                "hasManual": self.manual is not None,
                "quickSpecs": specs,
                "notes": _cut(car.notes, 500),
            }
        )

    def service_log(self) -> str:
        rows = self.db.scalars(
            select(ServiceRecord)
            .where(
                ServiceRecord.user_id == self.car.user_id,
                ServiceRecord.car_id == self.car.id,
                ServiceRecord.deleted_at.is_(None),
            )
            .order_by(ServiceRecord.performed_on.desc(), ServiceRecord.created_at.desc())
            .limit(SERVICE_ROWS)
        ).all()
        if not rows:
            return "No service logged for this car yet."
        return _dump(
            [
                {
                    k: v
                    for k, v in {
                        "date": r.performed_on.isoformat(),
                        "what": r.title,
                        "category": r.category,
                        "odometer": r.odometer,
                        "quantity": r.quantity,
                        "unit": r.unit,
                        "product": r.product,
                        "cost": from_cents(r.cost_cents),
                        "shop": r.shop,
                        "notes": _cut(r.notes, 200),
                    }.items()
                    if v is not None
                }
                for r in rows
            ]
        )

    def fuel_log(self) -> str:
        fills = fuel_stats.live_fillups(self.db, self.car)[-FUEL_ROWS:]
        summary = fuel_stats.stats(self.db, self.car)
        if not fills:
            return "No fill-ups logged for this car yet."
        return _dump(
            {
                "averageMpg": summary.mpg,
                "lastMpg": summary.last_mpg,
                "costPerMile": summary.cost_per_mile,
                "fillups": [
                    {
                        k: v
                        for k, v in {
                            "date": local_date(f.filled_at, self.tz).isoformat(),
                            "gallons": f.gallons,
                            "pricePerGallon": from_mills(f.price_per_gallon_mills),
                            "total": from_cents(f.total_cents),
                            "odometer": f.odometer,
                            "fullTank": f.is_full_tank,
                            "grade": f.fuel_grade,
                        }.items()
                        if v is not None
                    }
                    for f in reversed(fills)
                ],
            }
        )

    def reminders_and_todos(self) -> str:
        facts = reminder_math.Facts(self.db, self.tz)
        due = reminder_math.list_due(self.db, self.car.user_id, car_id=self.car.id, facts=facts)
        reminders = [
            {
                k: v
                for k, v in {
                    "title": item.reminder.title,
                    "everyMiles": item.reminder.every_miles,
                    "everyMonths": item.reminder.every_months,
                    "lastDoneOn": item.reminder.last_done_on,
                    "lastDoneOdometer": item.reminder.last_done_odometer,
                    "nextDueOn": item.next_due_on,
                    "nextDueOdometer": item.next_due_odometer,
                    "overdue": item.overdue or None,
                    "on": item.reminder.enabled,
                }.items()
                if v is not None
            }
            for item in due
            if isinstance(item.reminder, Reminder)
        ]
        todos = self.db.scalars(
            select(Todo)
            .where(
                Todo.user_id == self.car.user_id,
                Todo.car_id == self.car.id,
                Todo.deleted_at.is_(None),
                Todo.done.is_(False),
            )
            .order_by(Todo.position, Todo.id)
        ).all()
        return _dump(
            {
                "reminders": reminders,
                "openTodos": [
                    {
                        k: v
                        for k, v in {
                            "title": t.title,
                            "kind": t.kind,
                            "notes": _cut(t.notes, 200),
                        }.items()
                        if v
                    }
                    for t in todos
                ],
            }
        )

    def recalls(self) -> str:
        rows = self.db.scalars(
            select(Recall)
            .where(
                Recall.user_id == self.car.user_id,
                Recall.car_id == self.car.id,
                Recall.deleted_at.is_(None),
                Recall.hidden_at.is_(None),
            )
            .order_by(Recall.reported_on.desc(), Recall.campaign_id)
        ).all()
        if not rows:
            return "No recalls on record for this car (Redlyn checks NHTSA)."
        return _dump(
            [
                {
                    "campaign": r.campaign_id,
                    "component": r.component,
                    "summary": _cut(r.summary, 400),
                    "remedy": _cut(r.remedy, 300),
                    "reportedOn": r.reported_on,
                    "fixedOn": r.fixed_on,
                }
                for r in rows
            ]
        )

    def tools(self) -> list[Tool]:
        """Every lookup about this car, with search_manual only when there's a readable manual."""

        def plain(name: str, description: str, run: Callable[[], str]) -> Tool:
            return Tool(name, description, _no_arguments(), lambda _args: run())

        found = [
            plain(
                "car_profile",
                "The car: year, make, model, trim, fuel, odometer estimate, and its quick specs "
                "(oil, filters, wipers, fluids, tires, battery), each marked checked or not.",
                self.profile,
            ),
            plain(
                "service_log",
                "The car's service log, newest first: date, what was done, odometer, how much "
                "(quantity, unit, product), cost and shop.",
                self.service_log,
            ),
            plain(
                "fuel_log",
                "Recent fill-ups and the car's MPG and cost per mile.",
                self.fuel_log,
            ),
            plain(
                "reminders_and_todos",
                "The car's service reminders (when each is next due) and its open to-dos.",
                self.reminders_and_todos,
            ),
            plain("recalls", "The car's NHTSA recalls, open and fixed.", self.recalls),
        ]
        if self.manual_text is not None:
            found.append(self.search_manual_tool())
        return found
