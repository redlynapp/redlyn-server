"""GET /api/garage/status: one live summary per car, for the Cars tab and the Claude connector.

Computed on each call (it isn't a synced record). The Claude connector's garage tools build on
car_status(), open_recalls(), open_todos() and last_service(); everything here only ever reads
the given user's rows.
"""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..documents import service as documents
from ..fuel import stats as fuel_stats
from ..models import Car, Recall, ServiceRecord, Todo
from . import reminders
from .common import local_today, user_zone
from .schemas import CarStatus, ExpiringDocument, GarageStatus, MpgOut, ReminderDue

NEXT_REMINDERS = 5
EXPIRING_WITHIN_DAYS = 30


def live_cars(db: Session, user_id: str, *, include_sold: bool = False) -> list[Car]:
    """The user's cars: the default one first, then by name; sold ones last."""
    stmt = select(Car).where(Car.user_id == user_id, Car.deleted_at.is_(None))
    if not include_sold:
        stmt = stmt.where(Car.sold_on.is_(None))
    stmt = stmt.order_by(
        Car.is_default.desc(),
        Car.sold_on.is_not(None),
        func.lower(Car.name),
        Car.created_at,
        Car.id,
    )
    return list(db.scalars(stmt))


def reminder_due(item: reminders.Due) -> ReminderDue:
    return ReminderDue(
        reminder_id=item.reminder.id,
        title=item.reminder.title,
        next_due_on=item.next_due_on,
        next_due_odometer=item.next_due_odometer,
        days_left=item.days_left,
        miles_left=item.miles_left,
        overdue=item.overdue,
    )


def car_status(db: Session, car: Car, facts: reminders.Facts) -> CarStatus:
    today = local_today(facts.tz)
    upcoming = [
        item
        for item in reminders.list_due(db, car.user_id, car_id=car.id, facts=facts)
        if item.active and (item.next_due_on is not None or item.next_due_odometer is not None)
    ][:NEXT_REMINDERS]
    expiring = documents.current_expiring(
        db, car.user_id, within_days=EXPIRING_WITHIN_DAYS, today=today, car_id=car.id
    )
    unseen = db.scalar(
        select(func.count())
        .select_from(Recall)
        .where(
            Recall.user_id == car.user_id,
            Recall.car_id == car.id,
            Recall.deleted_at.is_(None),
            Recall.seen_at.is_(None),
            Recall.fixed_on.is_(None),
            Recall.hidden_at.is_(None),
        )
    )
    open_todos = db.scalar(
        select(func.count())
        .select_from(Todo)
        .where(
            Todo.user_id == car.user_id,
            Todo.car_id == car.id,
            Todo.deleted_at.is_(None),
            Todo.done.is_(False),
        )
    )
    fuel = fuel_stats.stats(db, car)
    car_facts = facts.for_car(car.id, car.user_id)
    odometer_now = car_facts.odometer_now(db, facts.tz) if car_facts is not None else None
    return CarStatus(
        car_id=car.id,
        name=car.name,
        odometer_estimate=round(odometer_now, 1) if odometer_now is not None else None,
        next_reminders=[reminder_due(item) for item in upcoming],
        expiring_documents=[
            ExpiringDocument(
                document_id=doc.id,
                kind=doc.kind,
                expires_on=doc.expires_on,
                days_left=(doc.expires_on - today).days,
            )
            for doc in expiring
        ],
        unseen_recalls=unseen or 0,
        open_todos=open_todos or 0,
        mpg=MpgOut(last=fuel.last_mpg, average=fuel.mpg) if fuel.mpg is not None else None,
        cost_per_mile=fuel.cost_per_mile,
    )


def open_recalls(db: Session, car: Car) -> list[Recall]:
    """Unhidden, unfixed recalls, newest first (the Claude connector lists them)."""
    stmt = select(Recall).where(
        Recall.user_id == car.user_id,
        Recall.car_id == car.id,
        Recall.deleted_at.is_(None),
        Recall.fixed_on.is_(None),
        Recall.hidden_at.is_(None),
    )
    return list(db.scalars(stmt.order_by(Recall.reported_on.desc(), Recall.campaign_id)))


def open_todos(db: Session, car: Car) -> list[Todo]:
    """To-dos not ticked off, in the user's list order."""
    stmt = select(Todo).where(
        Todo.user_id == car.user_id,
        Todo.car_id == car.id,
        Todo.deleted_at.is_(None),
        Todo.done.is_(False),
    )
    return list(db.scalars(stmt.order_by(Todo.position, Todo.id)))


def last_service(db: Session, car: Car) -> ServiceRecord | None:
    stmt = select(ServiceRecord).where(
        ServiceRecord.user_id == car.user_id,
        ServiceRecord.car_id == car.id,
        ServiceRecord.deleted_at.is_(None),
    )
    return db.scalar(
        stmt.order_by(ServiceRecord.performed_on.desc(), ServiceRecord.id.desc()).limit(1)
    )


def garage_status(db: Session, user_id: str) -> GarageStatus:
    facts = reminders.Facts(db, user_zone(db, user_id))
    return GarageStatus(cars=[car_status(db, car, facts) for car in live_cars(db, user_id)])
