"""The `document` sync type: edited and deleted by push, created only by upload."""

from __future__ import annotations

from typing import Any

from ..garage.common import check_ref
from ..garage.pushing import PushContext, PushSpec, blank_to_none, sync_type
from ..garage.reminders import follow_document
from ..models import Car, Document
from . import service
from .schemas import DocumentFields, to_json


def _convert(ctx: PushContext) -> dict[str, Any]:
    values: dict[str, Any] = {}
    if ctx.has("car_id"):
        check_ref(ctx.db, Car, ctx.user.id, ctx.get("car_id"), "carId")
        values["car_id"] = ctx.get("car_id")
    if ctx.has("kind"):
        values["kind"] = ctx.get("kind") or ctx.row.kind  # null keeps the kind
    if ctx.has("title"):
        values["title"] = blank_to_none(ctx.get("title"))
    for name in ("issued_on", "expires_on", "notes"):
        if ctx.has(name):
            values[name] = ctx.get(name)
    return values


def _after_write(ctx: PushContext, row: Document, applied: set[str], created: bool) -> None:
    if "expires_on" in applied:
        follow_document(ctx.db, row)


SPEC = PushSpec(
    name="document",
    model=Document,
    fields=DocumentFields,
    to_json=to_json,
    convert=_convert,
    allow_create=False,
    create_hint="Upload the file first (POST /api/documents), then edit its details.",
    after_write=_after_write,
    on_delete=service.on_delete,
)

SYNC_TYPES = [sync_type(SPEC)]
