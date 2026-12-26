"""Helpers for the garage, documents and fuel tests.

push() goes through the real POST /api/sync/push, so these tests exercise the same push engine
(trips/sync.py) and handler contract (core/syncing.py) the phone does.
"""

from __future__ import annotations

import io
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi.testclient import TestClient
from helpers import bearer, signup
from PIL import Image
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

from redlyn.core.timestamps import format_utc, utcnow
from redlyn.models import AppSettings, Trip


def uid() -> str:
    return str(uuid.uuid4())


def account(client: TestClient, email: str = "alex@example.com") -> tuple[str, str]:
    """Sign up; returns (token, user id)."""
    body = signup(client, email=email).json()
    return body["token"], body["user"]["id"]


def change(
    type_: str,
    id_: str | None = None,
    *,
    at: datetime | None = None,
    deleted: bool = False,
    **fields: Any,
) -> dict[str, Any]:
    return {
        "type": type_,
        "id": id_ or uid(),
        "updatedAt": format_utc(at or utcnow()),
        "deleted": deleted,
        "fields": fields,
    }


def push(client: TestClient, token: str, *changes: dict[str, Any]) -> list[dict[str, Any]]:
    """POST /api/sync/push with these changes. Returns the results, in order."""
    response = client.post("/api/sync/push", json={"changes": list(changes)}, headers=bearer(token))
    assert response.status_code == 200, response.text
    return response.json()["results"]


def push_one(client: TestClient, token: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
    (result,) = push(client, token, change(*args, **kwargs))
    return result


def created(client: TestClient, token: str, type_: str, **fields: Any) -> dict[str, Any]:
    """Create one record and return it; fails the test if the push didn't create it."""
    result = push_one(client, token, type_, **fields)
    assert result["status"] == "created", result
    return result["record"]


def set_timezone(client: TestClient, user_id: str, zone: str) -> None:
    with client.app.state.sessionmaker() as db:
        db.get(AppSettings, user_id).timezone = zone
        db.commit()


def jpeg_bytes(size: tuple[int, int] = (64, 48), color: str = "white") -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, "JPEG")
    return out.getvalue()


def png_bytes(size: tuple[int, int] = (32, 32)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, "red").save(out, "PNG")
    return out.getvalue()


def pdf_bytes(pages: list[str] | None = None) -> bytes:
    """A real PDF with a text layer, one string per page."""
    out = io.BytesIO()
    pdf = canvas.Canvas(out, pagesize=letter)
    for text in pages or ["Hello from a test PDF."]:
        y = 720
        for line in text.split("\n"):
            pdf.drawString(72, y, line)
            y -= 14
        pdf.showPage()
    pdf.save()
    return out.getvalue()


def blank_pdf(pages: int = 2) -> bytes:
    """A PDF with no text at all, like a scanned manual."""
    out = io.BytesIO()
    pdf = canvas.Canvas(out, pagesize=letter)
    for _ in range(pages):
        pdf.rect(72, 72, 100, 100)
        pdf.showPage()
    pdf.save()
    return out.getvalue()


HEIC_HEAD = (
    b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00mif1heic" + b"\x00" * 64
)  # an ISO-BMFF ftyp box with the heic brand


def upload(
    client: TestClient,
    token: str | None,
    data: bytes,
    *,
    kind: str = "photo",
    filename: str = "file.bin",
    content_type: str = "application/octet-stream",
    **fields: str,
):
    form = {"kind": kind, **fields} if kind is not None else dict(fields)
    headers = bearer(token) if token else {}
    return client.post(
        "/api/documents",
        files={"file": (filename, data, content_type)},
        data=form,
        headers=headers,
    )


def days_ago(days: float) -> datetime:
    return (datetime.now(UTC) - timedelta(days=days)).replace(microsecond=0)


def iso(moment: datetime) -> str:
    return format_utc(moment)


def add_trip(
    client: TestClient, user_id: str, car_id: str | None, started_at: datetime, miles: float
) -> str:
    """Trips belong to the trips package; tests write the row directly."""
    trip_id = uid()
    with client.app.state.sessionmaker() as db:
        db.add(
            Trip(
                id=trip_id,
                user_id=user_id,
                car_id=car_id,
                started_at=started_at,
                ended_at=started_at + timedelta(minutes=30),
                miles=miles,
            )
        )
        db.commit()
    return trip_id


def row(client: TestClient, model: type, record_id: str) -> Any:
    with client.app.state.sessionmaker() as db:
        return db.get(model, record_id)
