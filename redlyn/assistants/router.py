"""Routes: the phone's /api/assistants, /api/status/driving, /api/status/paused and
/api/status/location, and the assistant's /api/assistant/status (docs/API.md, "Assistants")."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Request, Response
from pydantic import AfterValidator, BeforeValidator, Field, StringConstraints

from ..core.deps import ConfigDep, CurrentUser, DbSession, LimiterDep, client_ip
from ..core.errors import ApiError
from ..core.ratelimit import Limit
from ..core.schema import ApiModel, UtcTimestamp
from . import service, status

# Declare full paths on each route (e.g. "/api/...") so docs/API.md reads the same as the code.
router = APIRouter(tags=["assistants"])

STATUS_READS = Limit("assistant_status", max_hits=60, window_seconds=60)
BAD_KEYS_PER_IP = Limit("assistant_key_fail_ip", max_hits=60, window_seconds=60)


def _one_line(value: str) -> str:
    return " ".join(value.split())


def _optional_one_line(value: str) -> str | None:
    cleaned = " ".join(value.split())
    return cleaned or None


def _no_bool(value: Any) -> Any:
    if isinstance(value, bool):
        raise ValueError("must be a number")
    return value


Name = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=60),
    AfterValidator(_one_line),
]

LocationLabel = Annotated[
    str,
    StringConstraints(strip_whitespace=True, max_length=120),
    AfterValidator(_optional_one_line),
]


class AssistantIn(ApiModel):
    name: Name


class StatusIn(ApiModel):
    sharing: bool | None = None
    paused: bool | None = None
    days: int | None = None
    precise_location: bool | None = None


class DrivingIn(ApiModel):
    driving: bool


class DrivingOut(ApiModel):
    wanted: bool


class PausedIn(ApiModel):
    paused_at: UtcTimestamp


NonNegativeFloat = Annotated[float, BeforeValidator(_no_bool), Field(ge=0, allow_inf_nan=False)]


class LocationIn(ApiModel):
    lat: Annotated[float, BeforeValidator(_no_bool), Field(ge=-90, le=90, allow_inf_nan=False)]
    lng: Annotated[float, BeforeValidator(_no_bool), Field(ge=-180, le=180, allow_inf_nan=False)]
    accuracy_m: NonNegativeFloat | None = None
    place_name: LocationLabel | None = None
    area: LocationLabel | None = None
    captured_at: UtcTimestamp | None = None


class LocationOut(ApiModel):
    wanted: bool


@router.get("/api/assistants")
def list_assistants(user: CurrentUser, db: DbSession) -> dict[str, Any]:
    return {
        "items": [service.to_json(row) for row in service.listing(db, user.id)],
        "shareDays": list(service.SHARE_DAYS),
    }


@router.post("/api/assistants", status_code=201)
def add_assistant(
    body: AssistantIn, user: CurrentUser, db: DbSession, settings: ConfigDep
) -> dict[str, Any]:
    row, key = service.create(db, user, body.name)
    return service.added_json(settings, row, key)


@router.delete("/api/assistants/{assistant_id}", status_code=204)
def revoke_assistant(assistant_id: str, user: CurrentUser, db: DbSession) -> Response:
    service.revoke(db, user.id, assistant_id)
    return Response(status_code=204)


@router.patch("/api/assistants/{assistant_id}/status")
def patch_status(
    assistant_id: str, body: StatusIn, user: CurrentUser, db: DbSession
) -> dict[str, Any]:
    row = service.update_status(
        db,
        user.id,
        assistant_id,
        sharing=body.sharing,
        paused=body.paused,
        days=body.days,
        precise_location=body.precise_location,
    )
    return service.to_json(row)


@router.put("/api/status/driving", response_model=DrivingOut)
def put_driving(body: DrivingIn, user: CurrentUser, db: DbSession) -> DrivingOut:
    return DrivingOut(wanted=status.set_driving(db, user.id, body.driving))


@router.put("/api/status/paused", status_code=204)
def put_paused(body: PausedIn, user: CurrentUser, db: DbSession) -> None:
    status.set_paused(db, user.id, body.paused_at)


@router.put("/api/status/location", response_model=LocationOut)
def put_location(body: LocationIn, user: CurrentUser, db: DbSession) -> LocationOut:
    wanted = status.set_location(
        db,
        user.id,
        lat=body.lat,
        lng=body.lng,
        accuracy_m=body.accuracy_m,
        place_name=body.place_name,
        area=body.area,
        captured_at=body.captured_at,
    )
    return LocationOut(wanted=wanted)


@router.get("/api/assistant/status")
def assistant_status(request: Request, db: DbSession, limiter: LimiterDep) -> dict[str, Any]:
    """For the assistant, with its own key (never a person's sign-in)."""
    sent = sent_key(request)
    found = service.verify(db, sent) if service.is_assistant_key(sent) else None
    if found is None:
        limiter.hit(BAD_KEYS_PER_IP, client_ip(request))
        raise bad_key()
    assistant, _ = found
    limiter.hit(STATUS_READS, assistant.id)
    return status.read(db, assistant)


def sent_key(request: Request) -> str:
    """The key from `X-Redlyn-Ingest-Key`, or `Authorization: Bearer ...`."""
    header = request.headers.get("x-redlyn-ingest-key", "")
    if header:
        return header.strip()
    scheme, _, value = request.headers.get("authorization", "").partition(" ")
    return value.strip() if scheme.lower() == "bearer" else ""


def bad_key() -> ApiError:
    return ApiError(401, "bad_assistant_key", "That assistant key isn't right.")
