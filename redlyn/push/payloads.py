"""The ActivityKit wire contract. Content dates are Unix seconds, represented as Swift Double."""

import json
from typing import Any, Literal

from ..models import Trip

Event = Literal["start", "update", "end"]
DRIVING_STALE_SECONDS = 90
ANSWER_STALE_SECONDS = 600
SORTED_SECONDS = 5
"""A drive that ends sorted shows its tag this long in the island before the activity ends."""
ANSWER_SECONDS = 600
"""A drive that's asked about keeps its buttons this long; then the activity ends (the lock-screen
ask stays). The island never sits waiting for an answer."""
DISMISS_SECONDS = 120
"""An ended activity stays on the Lock Screen this long, showing how the drive was sorted."""


def content(trip: Trip, *, quiet: bool = False) -> dict[str, Any]:
    """The activity's state for a finished drive. quiet: the person asked not to be asked
    (settings.askAboutDrives "never"), so a drive still waiting shows "In Trips" and ends."""
    waiting = "ended" if quiet else "needs_answer"
    status = "sorted" if trip.tag else waiting
    return {
        "status": status,
        "miles": trip.miles,
        "startedAt": int(trip.started_at.timestamp()),
        "endedAt": int(trip.ended_at.timestamp()),
        "tag": trip.tag,
        # The AI's guess when it was under the user's bar (trips.ai_guess). A rule's guess is
        # only in tagReason's prose, so a drive the rules couldn't place sends null.
        "tagGuess": trip.ai_guess if trip.tag is None else None,
        "tripId": trip.id,
    }


def payload(
    event: Event, state: dict[str, Any], timestamp: int, *, car_name: str | None = None
) -> dict[str, Any]:
    aps: dict[str, Any] = {
        "timestamp": timestamp,
        "event": event,
        "content-state": state,
        "stale-date": timestamp
        + (ANSWER_STALE_SECONDS if state["status"] == "needs_answer" else DRIVING_STALE_SECONDS),
    }
    if event == "start":
        aps.update(
            {
                "attributes-type": "RedlynDriveAttributes",
                "attributes": {"carName": car_name or "Unknown car"},
                "alert": {"title": "Drive started", "body": "Redlyn is tracking your miles."},
            }
        )
    elif event == "end":
        aps["dismissal-date"] = timestamp + DISMISS_SECONDS
    return {"aps": aps}


def encode(value: dict[str, Any]) -> bytes:
    """Stable bytes for retries, signatures of content, and contract tests."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
