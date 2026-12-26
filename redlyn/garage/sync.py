"""The garage's sync types: car, serviceRecord, reminder, todo, recall, manualQuestion.

Each one is a PushSpec (see pushing.py) plus the server-side follow-ups the contract asks for:
- a car set as default clears the others; a deleted car takes its service records, reminders,
  to-dos, recalls and answers with it and leaves its documents carless, while its trips and
  fill-ups keep it: its miles still report under it (Schedule C is per vehicle);
- a service record that names a reminder moves that reminder's "last done";
- reminders keep their next due date and odometer worked out;
- a to-do ticked without a time gets the time of the tick.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..core.errors import ApiError
from ..core.syncing import touch
from ..core.timestamps import to_utc, utcnow
from ..models import (
    Car,
    Document,
    ManualQuestion,
    Recall,
    Reminder,
    ServiceRecord,
    Todo,
)
from . import reminders, specs
from .common import check_ref, detach, owned, to_cents, tombstone
from .pushing import PushContext, PushSpec, blank_to_none, sync_type
from .schemas import (
    CarFields,
    CarOut,
    ManualQuestionFields,
    ManualQuestionOut,
    RecallFields,
    RecallOut,
    ReminderFields,
    ReminderOut,
    ServiceRecordFields,
    ServiceRecordOut,
    TodoFields,
    TodoOut,
)


def car_json(row: Car) -> dict[str, Any]:
    return CarOut.of(row).model_dump(mode="json")


def service_record_json(row: ServiceRecord) -> dict[str, Any]:
    return ServiceRecordOut.of(row).model_dump(mode="json")


def reminder_json(row: Reminder) -> dict[str, Any]:
    return ReminderOut.of(row).model_dump(mode="json")


def todo_json(row: Todo) -> dict[str, Any]:
    return TodoOut.of(row).model_dump(mode="json")


def recall_json(row: Recall) -> dict[str, Any]:
    return RecallOut.of(row).model_dump(mode="json")


def manual_question_json(row: ManualQuestion) -> dict[str, Any]:
    return ManualQuestionOut.of(row).model_dump(mode="json")


def _copy(ctx: PushContext, values: dict[str, Any], *names: str) -> None:
    for name in names:
        if ctx.has(name):
            values[name] = ctx.get(name)


def _text(ctx: PushContext, values: dict[str, Any], *names: str, upper: bool = False) -> None:
    for name in names:
        if ctx.has(name):
            text = blank_to_none(ctx.get(name))
            values[name] = text.upper() if (text and upper) else text


# --- car -------------------------------------------------------------------------------------


def _car_convert(ctx: PushContext) -> dict[str, Any]:
    values: dict[str, Any] = {}
    _copy(
        ctx,
        values,
        "name",
        "year",
        "vin",
        "fuel_type",
        "odometer_baseline",
        "odometer_baseline_on",
        "placed_in_service_on",
        "sold_on",
        "notes",
    )
    _text(ctx, values, "make", "model", "trim")
    _text(ctx, values, "plate", "plate_state", upper=True)
    if ctx.has("photo_document_id"):
        doc_id = ctx.get("photo_document_id")
        if doc_id is not None:
            doc = owned(ctx.db, Document, ctx.user.id, doc_id)
            if doc is None:
                raise ApiError(422, "invalid_request", "photoDocumentId: There's no such document.")
            if not doc.mime.startswith("image/"):
                raise ApiError(422, "invalid_request", "photoDocumentId: must be a photo.")
        values["photo_document_id"] = doc_id
    if ctx.has("detection_names"):
        seen: set[tuple[str, str, str | None]] = set()
        names: list[dict[str, Any]] = []
        for item in ctx.get("detection_names") or []:
            key = (item.port_type, item.port_name, item.port_uid)
            if key not in seen:
                seen.add(key)
                names.append(item.model_dump(mode="json"))
        values["detection_names"] = names
    if ctx.has("is_default"):
        values["is_default"] = bool(ctx.get("is_default"))
    if ctx.has("specs"):
        values["specs"] = specs.stored(ctx.get("specs"))
    return values


def _car_after_write(ctx: PushContext, car: Car, applied: set[str], created: bool) -> None:
    if "is_default" in applied and car.is_default:
        others = ctx.db.scalars(
            select(Car).where(
                Car.user_id == car.user_id,
                Car.id != car.id,
                Car.is_default.is_(True),
                Car.deleted_at.is_(None),
            )
        )
        for other in others:
            other.is_default = False
            touch(ctx.db, other, ["is_default"])
    if not created and applied & {"odometer_baseline", "odometer_baseline_on"}:
        reminders.recompute_for_car(ctx.db, car.user_id, car.id)


def _car_on_delete(db: Session, car: Car) -> None:
    for model in (ServiceRecord, Reminder, Todo, Recall, ManualQuestion):
        tombstone(db, car.user_id, model, model.car_id, car.id)
    # Documents outlive the car, unattached. Trips and fill-ups keep it: a deleted car's history
    # still reports (docs/API.md, Reports), Schedule C lists miles per vehicle, and a trip
    # pushed later in the deleted car keeps it too (driving.pushing.require_owned).
    detach(db, car.user_id, car.id, [Document.car_id])


CAR = PushSpec(
    name="car",
    model=Car,
    fields=CarFields,
    to_json=car_json,
    convert=_car_convert,
    required=("name",),
    defaults=lambda: {"detection_names": [], "is_default": False},
    after_write=_car_after_write,
    on_delete=_car_on_delete,
)


# --- serviceRecord ---------------------------------------------------------------------------


def _service_convert(ctx: PushContext) -> dict[str, Any]:
    values: dict[str, Any] = {}
    db, user_id = ctx.db, ctx.user.id
    _copy(ctx, values, "performed_on", "odometer", "title", "notes", "quantity")
    _text(ctx, values, "category", "shop", "unit", "product")
    # How much and in what are one value ("7 qt"): they're written together, so they share a
    # clock and win or lose together, never 7 from one phone and gal from another. A new record
    # with one gets the other as null; a change to one alone is refused (the app sends both).
    if ("quantity" in values) != ("unit" in values):
        if ctx.row is not None:
            raise ApiError(422, "invalid_request", "quantity: Send quantity and unit together.")
        values.setdefault("quantity", None)
        values.setdefault("unit", None)
    if ctx.has("car_id"):
        check_ref(db, Car, user_id, ctx.get("car_id"), "carId")
        values["car_id"] = ctx.get("car_id")
    if ctx.has("cost"):
        values["cost_cents"] = to_cents(ctx.get("cost"))
    if ctx.has("receipt_document_id"):
        check_ref(db, Document, user_id, ctx.get("receipt_document_id"), "receiptDocumentId")
        values["receipt_document_id"] = ctx.get("receipt_document_id")
    if ctx.has("reminder_id"):
        reminder_id = ctx.get("reminder_id")
        check_ref(db, Reminder, user_id, reminder_id, "reminderId")
        if reminder_id is not None:
            reminder = db.get(Reminder, reminder_id)
            car_id = values.get("car_id", ctx.row.car_id if ctx.row is not None else None)
            if reminder.car_id is not None and reminder.car_id != car_id:
                raise ApiError(
                    422, "invalid_request", "reminderId: That reminder is for a different car."
                )
        values["reminder_id"] = reminder_id
    return values


def _service_after_write(
    ctx: PushContext, row: ServiceRecord, applied: set[str], created: bool
) -> None:
    db = ctx.db
    if row.reminder_id and (created or applied & {"reminder_id", "performed_on", "odometer"}):
        reminder = db.get(Reminder, row.reminder_id)
        if reminder is not None and (
            reminder.last_done_on is None or row.performed_on >= reminder.last_done_on
        ):
            _set_last_done(db, reminder, row.performed_on, row.odometer)
    if created or applied & {"odometer", "performed_on", "car_id"}:
        reminders.recompute_for_car(db, row.user_id, row.car_id)


def _set_last_done(db: Session, reminder: Reminder, on: Any, odo: float | None) -> None:
    if (reminder.last_done_on, reminder.last_done_odometer) != (on, odo):
        reminder.last_done_on = on
        reminder.last_done_odometer = odo
        touch(db, reminder, ["last_done_on", "last_done_odometer"])
    reminders.recompute(db, reminder)


def _service_on_delete(db: Session, row: ServiceRecord) -> None:
    """A service logged by mistake shouldn't keep its reminder "done": fall back to the latest
    other service that names the reminder, or to not done."""
    if row.reminder_id is None:
        return
    reminder = db.get(Reminder, row.reminder_id)
    if reminder is None or reminder.deleted_at is not None:
        return
    if (reminder.last_done_on, reminder.last_done_odometer) != (row.performed_on, row.odometer):
        return  # it was moved by something else since
    latest = db.scalars(
        select(ServiceRecord)
        .where(
            ServiceRecord.user_id == row.user_id,
            ServiceRecord.reminder_id == reminder.id,
            ServiceRecord.id != row.id,
            ServiceRecord.deleted_at.is_(None),
        )
        .order_by(ServiceRecord.performed_on.desc(), ServiceRecord.created_at.desc())
        .limit(1)
    ).first()
    if latest is not None:
        _set_last_done(db, reminder, latest.performed_on, latest.odometer)
    else:
        _set_last_done(db, reminder, None, None)
    reminders.recompute_for_car(db, row.user_id, row.car_id)


SERVICE_RECORD = PushSpec(
    name="serviceRecord",
    model=ServiceRecord,
    fields=ServiceRecordFields,
    to_json=service_record_json,
    convert=_service_convert,
    required=("car_id", "performed_on", "title"),
    after_write=_service_after_write,
    on_delete=_service_on_delete,
    wire_names={"cost_cents": "cost"},
)


# --- reminder --------------------------------------------------------------------------------

_DUE_FIELDS = ("every_miles", "every_months", "due_on", "due_odometer")


def _reminder_convert(ctx: PushContext) -> dict[str, Any]:
    values: dict[str, Any] = {}
    db, user_id = ctx.db, ctx.user.id
    _copy(
        ctx,
        values,
        "title",
        *_DUE_FIELDS,
        "last_done_on",
        "last_done_odometer",
        "snoozed_until",
        "notes",
    )
    if ctx.has("car_id"):
        check_ref(db, Car, user_id, ctx.get("car_id"), "carId")
        values["car_id"] = ctx.get("car_id")
    if ctx.has("document_id"):
        check_ref(db, Document, user_id, ctx.get("document_id"), "documentId")
        values["document_id"] = ctx.get("document_id")
    if ctx.has("kind"):
        values["kind"] = ctx.get("kind") or "service"
    if ctx.has("lead_days"):
        lead = ctx.get("lead_days")
        values["lead_days"] = [30, 7] if lead is None else sorted(set(lead), reverse=True)
    if ctx.has("enabled"):
        values["enabled"] = ctx.get("enabled") is not False
    # An expiry reminder made without a date takes its document's expiry date.
    if (
        ctx.row is None
        and values.get("kind") == "document"
        and not ctx.has("due_on")
        and values.get("document_id")
    ):
        doc = db.get(Document, values["document_id"])
        if doc.expires_on is not None:
            values["due_on"] = doc.expires_on
    return values


def _reminder_check(db: Session, row: Reminder) -> None:
    if all(getattr(row, name) is None for name in _DUE_FIELDS):
        raise ApiError(
            422,
            "invalid_request",
            "everyMiles: Set at least one of everyMiles, everyMonths, dueOn or dueOdometer.",
        )


def _reminder_after_write(
    ctx: PushContext, row: Reminder, applied: set[str], created: bool
) -> None:
    if created or applied:
        reminders.recompute(ctx.db, row)


def _reminder_on_delete(db: Session, row: Reminder) -> None:
    detach(db, row.user_id, row.id, [ServiceRecord.reminder_id])


REMINDER = PushSpec(
    name="reminder",
    model=Reminder,
    fields=ReminderFields,
    to_json=reminder_json,
    convert=_reminder_convert,
    required=("title",),
    defaults=lambda: {"kind": "service", "lead_days": [30, 7], "enabled": True},
    check=_reminder_check,
    after_write=_reminder_after_write,
    on_delete=_reminder_on_delete,
)


# --- todo ------------------------------------------------------------------------------------


def _todo_convert(ctx: PushContext) -> dict[str, Any]:
    values: dict[str, Any] = {}
    db, user_id = ctx.db, ctx.user.id
    _copy(ctx, values, "title", "notes", "link", "done_at")
    if ctx.has("car_id"):
        check_ref(db, Car, user_id, ctx.get("car_id"), "carId")
        values["car_id"] = ctx.get("car_id")
    if ctx.has("kind"):
        values["kind"] = ctx.get("kind") or "other"
    if ctx.has("cost_estimate"):
        values["cost_estimate_cents"] = to_cents(ctx.get("cost_estimate"))
    if ctx.has("position"):
        values["position"] = ctx.get("position") or 0
    elif ctx.row is None:
        values["position"] = _next_position(db, user_id, values.get("car_id"))
    if ctx.has("done"):
        done = bool(ctx.get("done"))
        values["done"] = done
        if not ctx.has("done_at"):
            if done and (ctx.row is None or ctx.row.done_at is None):
                values["done_at"] = min(to_utc(ctx.change.updated_at), utcnow())
            elif not done:
                values["done_at"] = None
    return values


def _next_position(db: Session, user_id: str, car_id: str | None) -> int:
    stmt = select(func.max(Todo.position)).where(Todo.user_id == user_id, Todo.deleted_at.is_(None))
    stmt = stmt.where(Todo.car_id.is_(None) if car_id is None else Todo.car_id == car_id)
    highest = db.scalar(stmt)
    return 0 if highest is None else highest + 1


TODO = PushSpec(
    name="todo",
    model=Todo,
    fields=TodoFields,
    to_json=todo_json,
    convert=_todo_convert,
    required=("title",),
    defaults=lambda: {"kind": "other", "done": False, "position": 0},
    wire_names={"cost_estimate_cents": "costEstimate"},
)


# --- recall and manualQuestion ---------------------------------------------------------------


def _recall_convert(ctx: PushContext) -> dict[str, Any]:
    values: dict[str, Any] = {}
    _copy(ctx, values, "seen_at", "fixed_on", "hidden_at")
    return values


RECALL = PushSpec(
    name="recall",
    model=Recall,
    fields=RecallFields,
    to_json=recall_json,
    convert=_recall_convert,
    allow_create=False,
    create_hint="Recalls come from the recall check (POST /api/cars/{id}/recalls/check).",
)

MANUAL_QUESTION = PushSpec(
    name="manualQuestion",
    model=ManualQuestion,
    fields=ManualQuestionFields,
    to_json=manual_question_json,
    convert=lambda ctx: {},
    allow_create=False,
    create_hint="Ask questions with POST /api/cars/{id}/manual/questions.",
)


SPECS = [CAR, SERVICE_RECORD, REMINDER, TODO, RECALL, MANUAL_QUESTION]
SYNC_TYPES = [sync_type(spec) for spec in SPECS]
