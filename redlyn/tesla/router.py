"""Tesla authorization, cached status, vehicle discovery/mapping, and disconnect."""

from typing import Annotated

from fastapi import APIRouter, Query, Response
from fastapi.responses import PlainTextResponse, RedirectResponse
from pydantic import Field, model_validator
from sqlalchemy import select

from ..core.deps import AuthDep, ConfigDep, CurrentUser, DbSession, LimiterDep
from ..core.errors import ApiError
from ..core.http import HttpDep
from ..core.ids import IdRef
from ..core.ratelimit import Limit
from ..core.schema import ApiModel
from ..core.timestamps import utcnow
from ..driving.zones import user_zone
from ..models import TeslaVehicle
from . import budget, oauth, reads, records, registration, vehicles
from .client import Tesla, revocation_url
from .security import account_lock, require_enabled

router = APIRouter(tags=["Tesla"])
api = APIRouter(prefix="/api/tesla")
CONNECT_LIMIT = Limit("tesla_connect", 10, 3600)
READ_LIMIT = Limit("tesla_read", 1, 60)

ASLEEP = "Your Tesla is asleep. Redlyn doesn't wake your car; it'll read it next time it's awake."
FELL_ASLEEP = (
    "Your Tesla went to sleep before Redlyn could read it. Redlyn doesn't wake your car; "
    "it'll read it next time it's awake."
)
OFFLINE = (
    "Your Tesla is offline (it has no connection). Redlyn will read it next time it's awake "
    "and online."
)
UNKNOWN = "Tesla didn't say whether your car is awake, so Redlyn left it alone. Try again later."


class LinkBody(ApiModel):
    car_id: IdRef | None = None
    create_car: bool = False
    name: str | None = Field(default=None, min_length=1, max_length=80)

    @model_validator(mode="after")
    def choose_one(self):
        if self.car_id and self.create_car:
            raise ValueError("Choose carId or createCar, not both.")
        if self.name is not None and not self.name.strip():
            raise ValueError("name: can't be empty.")
        return self


def no_cache(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"


@api.get("/connect")
def connect(
    db: DbSession, auth: AuthDep, settings: ConfigDep, limiter: LimiterDep, response: Response
):
    require_enabled(settings)
    limiter.hit(CONNECT_LIMIT, auth.user.id)
    no_cache(response)
    return {"authorizeUrl": oauth.begin(db, auth, settings)}


@api.get("/callback", response_class=RedirectResponse)
def callback(
    db: DbSession,
    settings: ConfigDep,
    state: Annotated[str, Query(max_length=1024)] = "",
    code: Annotated[str | None, Query(max_length=4096)] = None,
    error: Annotated[str | None, Query(max_length=200)] = None,
):
    """Always a redirect to the app's scheme, never a page: the sign-in sheet closes on it.
    No token, code or state goes into it."""
    try:
        require_enabled(settings)
        if not state:
            raise oauth.invalid_state()
        handoff = oauth.receive(db, settings, state, code, error)
        target = oauth.app_return(handoff=handoff)
    except ApiError as exc:
        target = oauth.app_return(error=exc.code)
    response = RedirectResponse(target, status_code=302)
    no_cache(response)
    return response


class FinishBody(ApiModel):
    handoff: str = Field(min_length=1, max_length=200)


@api.post("/finish")
def finish(
    body: FinishBody,
    db: DbSession,
    auth: AuthDep,
    http: HttpDep,
    settings: ConfigDep,
    response: Response,
):
    require_enabled(settings)
    no_cache(response)
    oauth.finish(db, http, settings, auth, body.handoff)
    with account_lock(auth.user.id):
        return vehicles.status(db, auth.user.id, settings)


@api.get("/status")
def status(db: DbSession, user: CurrentUser, settings: ConfigDep, response: Response):
    no_cache(response)
    with account_lock(user.id):
        return vehicles.status(db, user.id, settings)


@api.get("/vehicles")
def list_vehicles(
    db: DbSession, user: CurrentUser, settings: ConfigDep, http: HttpDep, response: Response
):
    require_enabled(settings)
    no_cache(response)
    with account_lock(user.id):
        account = vehicles.account_for(db, user.id)
        if not account or not account.refresh_token:
            raise ApiError(409, "tesla_not_connected", "Connect your Tesla account first.")
        try:
            vehicles.discover(Tesla(db, http, settings, account, utcnow()))
        except ApiError as exc:
            account.last_error = exc.message
            db.commit()
            raise
        return {"items": vehicles.status(db, user.id, settings)["vehicles"], "nextCursor": None}


@api.post("/vehicles/{vehicle_id}/link")
def link(vehicle_id: str, body: LinkBody, db: DbSession, user: CurrentUser, settings: ConfigDep):
    require_enabled(settings)
    with account_lock(user.id):
        account = vehicles.account_for(db, user.id)
        if not account or not account.refresh_token:
            raise ApiError(409, "tesla_not_connected", "Connect your Tesla account first.")
        row = vehicles.attach(db, user, vehicle_id, body.car_id, body.create_car, body.name)
        return vehicles.vehicle_json(row)


@api.post("/vehicles/{vehicle_id}/read")
def read_now(
    vehicle_id: str,
    db: DbSession,
    user: CurrentUser,
    settings: ConfigDep,
    http: HttpDep,
    limiter: LimiterDep,
    response: Response,
):
    """Read this car's odometer now, if it's awake. Never wakes it: the vehicle summary first,
    vehicle_data only when the summary says online (reads.read_vehicle)."""
    require_enabled(settings)
    no_cache(response)
    with account_lock(user.id):
        account = vehicles.account_for(db, user.id)
        if not account or not account.refresh_token:
            raise ApiError(409, "tesla_not_connected", "Connect your Tesla account first.")
        vehicle = db.scalar(
            select(TeslaVehicle).where(
                TeslaVehicle.user_id == user.id, TeslaVehicle.id == vehicle_id
            )
        )
        if vehicle is None:
            raise ApiError(404, "not_found", "That Tesla vehicle wasn't found.")
        vehicles.match(db, vehicle)
        db.commit()
        if vehicle.car_id is None:
            raise ApiError(
                409, "tesla_car_missing", "Link this Tesla to a car in your garage first."
            )
        try:
            limiter.hit(READ_LIMIT, user.id)
        except ApiError as exc:
            raise ApiError(
                429,
                "rate_limited",
                "Redlyn just asked your Tesla. Try again in a minute.",
                headers=exc.headers,
            ) from None
        now = utcnow()
        if account.retry_after and now < account.retry_after:
            raise budget.limited(account.retry_after, now)
        if budget.room(db, settings, user.id, now) < 2:
            raise budget.exceeded()
        try:
            read = reads.read_vehicle(
                db, Tesla(db, http, settings, account, now), vehicle, user_zone(db, user.id)
            )
        except ApiError as exc:
            vehicle.last_error = exc.message
            account.last_error = exc.message
            db.commit()
            raise
        if read.unlinked:
            raise ApiError(
                409, "tesla_car_missing", "Link this Tesla to a car in your garage first."
            )
        reading = records.reading_json(read.reading) if read.reading else None
        latest = reading or _latest(db, user.id, vehicle.car_id)
        if read.reading is not None:
            result, message = "read", f"Read {read.reading.odometer:,.1f} miles."
        elif read.fell_asleep:
            result, message = "asleep", FELL_ASLEEP
        elif read.state == "asleep":
            result, message = "asleep", ASLEEP
        elif read.state == "offline":
            result, message = "offline", OFFLINE
        else:
            result, message = "unknown", UNKNOWN
        return {
            "result": result,
            "message": message,
            "reading": reading,
            "vehicle": vehicles.vehicle_json(vehicle, latest),
        }


def _latest(db, user_id: str, car_id: str | None) -> dict | None:
    rows = records.readings(db, user_id, [car_id]) if car_id else []
    return records.reading_json(rows[-1]) if rows else None


@api.post("/disconnect")
def disconnect(db: DbSession, user: CurrentUser, settings: ConfigDep, response: Response):
    # Still works if the admin disabled the integration or lost its encryption key.
    no_cache(response)
    with account_lock(user.id):
        vehicles.forget(db, user.id)
    return {
        "connected": False,
        "revocationRequired": True,
        "revokeUrl": revocation_url(settings),
        "message": "Redlyn deleted its Tesla credentials. Revoke access on Tesla to finish.",
    }


@router.get(registration.WELL_KNOWN, include_in_schema=False)
def public_key(settings: ConfigDep):
    """The public key Tesla checks when the domain is registered (tesla/registration.py). Public
    by design; 404 until `python -m redlyn.tesla.registration keygen` has made it."""
    pem = registration.public_key_pem(settings)
    if pem is None:
        raise ApiError(404, "not_found", "No Tesla key on this server.")
    return PlainTextResponse(pem.decode("ascii"), media_type="application/x-pem-file")


router.include_router(api)
