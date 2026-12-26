"""GET /api/health: the app calls this to check a server address before signing in."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter

from . import __version__
from .auth.service import setup_required, signups_open
from .core.deps import ConfigDep, DbSession
from .core.schema import ApiModel

router = APIRouter(tags=["health"])

# `auto_recall_checks`: the settings field behind the weekly recall check's off switch. A server
# without it checks every account weekly and ignores the field, so the app shows no switch.
# `car_specs`: cars keep `specs`/`specsFilled` and service records `quantity`/`unit`/`product`
# A server without it drops those fields, so the app doesn't offer them there.
FEATURES = [
    "calendar_tags",
    "on_device_ai",
    "move_in",
    "auto_recall_checks",
    "quiet_sorting",
    "car_specs",
]


class HealthOut(ApiModel):
    name: Literal["redlyn"] = "redlyn"
    version: str
    mode: Literal["selfhost", "cloud"]
    signups_allowed: bool
    # A fresh server whose first account needs the setup code (the app then shows its field).
    setup_required: bool
    # What this server takes that older ones reject, so a newer app can check before sending it.
    features: list[str]


@router.get("/api/health", response_model=HealthOut)
def health(db: DbSession, settings: ConfigDep) -> HealthOut:
    return HealthOut(
        version=__version__,
        mode=settings.mode,
        signups_allowed=signups_open(db, settings),
        setup_required=setup_required(db, settings),
        features=FEATURES,
    )
