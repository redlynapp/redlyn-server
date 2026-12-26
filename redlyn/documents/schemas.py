"""JSON shapes for documents (docs/API.md, "document" and "Documents")."""

from __future__ import annotations

import uuid
from datetime import date
from typing import Annotated, Literal

from pydantic import StringConstraints, field_validator, model_validator

from ..core.ids import IdRef
from ..core.schema import ApiModel, UtcTimestamp
from ..models import Document

DocumentKind = Literal[
    "registration", "insurance", "smog", "receipt", "manual", "photo", "odometer", "other"
]
EXPIRY_KINDS = ("registration", "insurance", "smog")

Title = Annotated[str, StringConstraints(strip_whitespace=True, max_length=200)]
NoteText = Annotated[str, StringConstraints(max_length=10_000)]


class DocumentFields(ApiModel):
    """What the phone may push: details only. The file itself never changes."""

    car_id: IdRef | None = None
    kind: DocumentKind | None = None
    title: Title | None = None
    issued_on: date | None = None
    expires_on: date | None = None
    notes: NoteText | None = None


class UploadFields(ApiModel):
    """The plain fields of POST /api/documents (multipart). Empty strings mean "not set"."""

    kind: DocumentKind
    id: str | None = None
    car_id: IdRef | None = None
    title: Title | None = None
    issued_on: date | None = None
    expires_on: date | None = None
    notes: NoteText | None = None
    # The car as the phone saw it when a manual's upload began (garage.specs.identity). Not kept:
    # the upload is refused if the car changed meanwhile. Older phones don't send it.
    car_identity: Annotated[str, StringConstraints(max_length=400)] | None = None

    @model_validator(mode="before")
    @classmethod
    def _blank_is_unset(cls, data: object) -> object:
        if isinstance(data, dict):
            return {k: v for k, v in data.items() if not (isinstance(v, str) and not v.strip())}
        return data

    @field_validator("id")
    @classmethod
    def _uuid(cls, value: str | None) -> str | None:
        if value is None:
            return None
        try:
            return str(uuid.UUID(value))
        except ValueError:
            raise ValueError("must be a UUID") from None


class DocumentOut(ApiModel):
    id: str
    car_id: str | None
    kind: str
    title: str | None
    issued_on: date | None
    expires_on: date | None
    notes: str | None
    mime: str
    size_bytes: int
    sha256: str
    file_url: str
    created_at: UtcTimestamp
    updated_at: UtcTimestamp

    @classmethod
    def of(cls, row: Document) -> DocumentOut:
        return cls(
            id=row.id,
            car_id=row.car_id,
            kind=row.kind,
            title=row.title,
            issued_on=row.issued_on,
            expires_on=row.expires_on,
            notes=row.notes,
            mime=row.mime,
            size_bytes=row.size_bytes,
            sha256=row.sha256,
            file_url=f"/api/documents/{row.id}/file",
            created_at=row.created_at,
            updated_at=row.updated_at,
        )


def to_json(row: Document) -> dict:
    return DocumentOut.of(row).model_dump(mode="json")
