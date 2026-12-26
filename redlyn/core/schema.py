"""Base pieces for request and response bodies, so every package speaks the same JSON.

- Field names are snake_case in Python and camelCase on the wire.
- Timestamps go out as whole-second UTC ("2026-10-28T21:47:00Z") and must carry a zone coming in.
"""

from __future__ import annotations

from typing import Annotated

from pydantic import AwareDatetime, BaseModel, ConfigDict, PlainSerializer
from pydantic.alias_generators import to_camel
from pydantic.functional_validators import AfterValidator

from .timestamps import format_utc, to_utc


class ApiModel(BaseModel):
    model_config = ConfigDict(
        alias_generator=to_camel,
        validate_by_name=True,
        validate_by_alias=True,
        serialize_by_alias=True,
    )


UtcTimestamp = Annotated[
    AwareDatetime,
    AfterValidator(to_utc),
    PlainSerializer(format_utc, return_type=str, when_used="json"),
]
"""Use for every timestamp field. Accepts any zone, drops fractional seconds, sends UTC "Z"."""


class Page[T](ApiModel):
    """Every list response: {"items": [...], "nextCursor": "..." | null}. Pass nextCursor back
    as ?cursor= for the next page; null means this is the last page."""

    items: list[T]
    next_cursor: str | None = None
