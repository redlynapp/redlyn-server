"""UTC time helpers.

The API speaks whole-second UTC timestamps like "2026-10-28T21:47:00Z". Swift's default ISO-8601
decoder rejects fractional seconds, so the server never sends them and drops them on the way in.
"""

from __future__ import annotations

from datetime import UTC, datetime


def utcnow() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def to_utc(value: datetime) -> datetime:
    """Normalize an aware datetime to whole-second UTC. Naive datetimes are a bug, so they raise."""
    if value.tzinfo is None:
        raise ValueError("timestamp must include a time zone (use Z for UTC)")
    try:
        return value.astimezone(UTC).replace(microsecond=0)
    except OverflowError:
        # A valid local year can move outside datetime's range when its offset is applied.
        # ValueError is handled by both pydantic and the cursor parsers as invalid input.
        raise ValueError("timestamp is outside the supported UTC range") from None


def format_utc(value: datetime) -> str:
    return to_utc(value).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_utc(text: str) -> datetime:
    return to_utc(datetime.fromisoformat(text.replace("Z", "+00:00")))
