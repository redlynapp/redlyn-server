"""Read-only North America Fleet API client, through core.http's fakeable transport."""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlencode

import httpx2
from sqlalchemy.orm import Session

from ..core.config import Settings
from ..core.errors import ApiError
from ..core.http import Http, UpstreamFailed
from ..models import TeslaAccount
from . import budget
from .security import decrypt, encrypt

log = logging.getLogger("redlyn.tesla")

# Authorization, exchange, refresh and browser consent revocation:
# https://developer.tesla.com/docs/fleet-api/authentication/third-party-tokens
AUTHORIZE_URL = "https://auth.tesla.com/oauth2/v3/authorize"
TOKEN_URL = "https://fleet-auth.prd.vn.cloud.tesla.com/oauth2/v3/token"
CONSENT_URL = "https://auth.tesla.com/user/revoke/consent"
# https://developer.tesla.com/docs/fleet-api/endpoints/vehicle-endpoints
FLEET_URL = "https://fleet-api.prd.na.vn.cloud.tesla.com"
SCOPES = "openid offline_access vehicle_device_data"
# The only Fleet paths Redlyn ever requests, all GETs: the vehicle list, one vehicle's summary
# and its vehicle_data. Anything else (wake_up, /command/..., telemetry config) is refused
# before a request is made, so no code path can wake a car or send it a command.
READ_PATHS = re.compile(r"/api/1/vehicles(/[A-HJ-NPR-Z0-9]{17}(/vehicle_data)?)?")


def revocation_url(settings: Settings) -> str | None:
    # Tesla documents browser consent revocation, not an RFC 7009 server endpoint. Never
    # pretend deleting local tokens has revoked Tesla's grant, or send tokens to a guessed URL.
    if not settings.tesla_client_id:
        return None
    return CONSENT_URL + "?" + urlencode({"revoke_client_id": settings.tesla_client_id})


class Tesla:
    """Call only under account_lock. Each request commits its reservation and result."""

    def __init__(
        self, db: Session, http: Http, settings: Settings, account: TeslaAccount, now: datetime
    ) -> None:
        self.db, self.http, self.settings, self.account, self.now = db, http, settings, account, now

    def exchange(self, code: str, verifier: str) -> None:
        # https://developer.tesla.com/docs/fleet-api/authentication/third-party-tokens
        # PKCE S256 is advertised in the metadata linked by authentication/overview:
        # https://fleet-auth.prd.vn.cloud.tesla.com/oauth2/v3/thirdparty/.well-known/openid-configuration
        data = self._request(
            "POST",
            TOKEN_URL,
            "token",
            data={
                "grant_type": "authorization_code",
                "client_id": self.settings.tesla_client_id,
                "client_secret": self.settings.tesla_client_secret,
                "code": code,
                "redirect_uri": self.settings.tesla_callback_url,
                "audience": FLEET_URL,
                "code_verifier": verifier,
            },
        )
        self._save_tokens(data)

    def refresh(self) -> None:
        # Refresh tokens rotate: same endpoint, always save BOTH new tokens before further I/O.
        # https://developer.tesla.com/docs/fleet-api/authentication/third-party-tokens#refresh-tokens
        token = decrypt(self.settings, self.account.user_id, "refresh", self.account.refresh_token)
        try:
            data = self._request(
                "POST",
                TOKEN_URL,
                "token",
                data={
                    "grant_type": "refresh_token",
                    "client_id": self.settings.tesla_client_id,
                    "refresh_token": token,
                },
            )
        except UpstreamFailed as exc:
            if exc.status_code in (400, 401):
                self.account.access_token = self.account.refresh_token = None
                self.account.expires_at = None
                self.account.last_error = "Tesla sign-in expired. Connect again."
                self.db.commit()
                raise ApiError(409, "tesla_reconnect_required", self.account.last_error) from None
            raise
        self._save_tokens(data)

    def _save_tokens(self, data: dict[str, Any]) -> None:
        access, refresh, seconds = (
            data.get("access_token"),
            data.get("refresh_token"),
            data.get("expires_in"),
        )
        if not isinstance(access, str) or not access or not isinstance(refresh, str) or not refresh:
            raise bad_reply()
        if (
            isinstance(seconds, bool)
            or not isinstance(seconds, (int, float))
            or not 0 < seconds <= 86400 * 30
        ):
            raise bad_reply()
        if "scope" in data and (
            not isinstance(data["scope"], str)
            or not set(SCOPES.split()) <= set(data["scope"].split())
        ):
            # Consent can change at Tesla between refreshes. Stop using the old generation
            # instead of repeatedly presenting a refresh token Tesla has already rotated.
            self.account.access_token = self.account.refresh_token = None
            self.account.expires_at = None
            self.account.last_error = "Allow vehicle data and offline access in Tesla."
            self.db.commit()
            raise ApiError(409, "tesla_scopes_required", self.account.last_error)
        self.account.access_token = encrypt(self.settings, self.account.user_id, "access", access)
        self.account.refresh_token = encrypt(
            self.settings, self.account.user_id, "refresh", refresh
        )
        self.account.expires_at = self.now + timedelta(seconds=seconds)
        self.account.connected_at = self.account.connected_at or self.now
        self.account.last_error = None
        self.db.commit()

    def get(self, path: str, endpoint: str, *, params: dict | None = None) -> dict:
        if not self.account.refresh_token:
            raise ApiError(409, "tesla_not_connected", "Connect your Tesla account first.")
        if not self.account.expires_at or self.account.expires_at <= self.now + timedelta(
            minutes=2
        ):
            self.refresh()
        for attempt in range(2):
            token = decrypt(
                self.settings, self.account.user_id, "access", self.account.access_token
            )
            try:
                return self._request(
                    "GET",
                    FLEET_URL + path,
                    endpoint,
                    params=params,
                    headers={"Authorization": f"Bearer {token}"},
                )
            except UpstreamFailed as exc:
                if exc.status_code != 401 or attempt:
                    raise
                self.refresh()
        raise AssertionError("unreachable")

    def vehicles(self, page: int) -> dict:
        # https://developer.tesla.com/docs/fleet-api/endpoints/vehicle-endpoints#list
        return self.get("/api/1/vehicles", "vehicles", params={"page": page, "per_page": 100})

    def vehicle(self, vin: str) -> dict:
        # https://developer.tesla.com/docs/fleet-api/endpoints/vehicle-endpoints#vehicle
        # Tesla answers from its own servers with the car's state (online, asleep, offline);
        # it never wakes the car. Every read checks it first (reads.read_vehicle).
        return self.get(f"/api/1/vehicles/{vin}", "vehicle")

    def reading(self, vin: str) -> dict:
        # https://developer.tesla.com/docs/fleet-api/endpoints/vehicle-endpoints#vehicle-data
        # Odometer lives in vehicle_state. Request only these two blocks; discard everything
        # except odometer, battery level, charging state and the reading's timestamp.
        return self.get(
            f"/api/1/vehicles/{vin}/vehicle_data",
            "vehicle_data",
            params={"endpoints": "vehicle_state;charge_state"},
        )

    def _request(self, method: str, url: str, endpoint: str, **kwargs: Any) -> dict:
        if not read_only(method, url):
            raise ValueError(f"Redlyn only reads from Tesla; refused {method} {endpoint}.")
        call = budget.reserve(self.db, self.settings, self.account, endpoint, self.now)
        try:
            # Use the shared client seam, but don't log upstream bodies (they can echo tokens).
            with self.http.client() as client:
                response = client.request(method, url, **kwargs)
            call.status_code = response.status_code
            if response.status_code == 429:
                self.account.retry_after = budget.retry_at(
                    response.headers.get("Retry-After"), self.now
                )
                raise budget.limited(self.account.retry_after, self.now)
            if response.status_code == 412:
                # https://developer.tesla.com/docs/fleet-api/endpoints/partner-endpoints: each
                # app must register its domain once per region before any call works.
                raise not_registered()
            if response.status_code == 421:
                raise wrong_region()
            if not response.is_success:
                raise UpstreamFailed(
                    "Tesla",
                    f"{endpoint}: HTTP {response.status_code}",
                    status_code=response.status_code,
                )
            try:
                data = response.json()
            except ValueError:
                raise bad_reply() from None
            if not isinstance(data, dict) or data.get("error"):
                raise bad_reply()
            return data
        except httpx2.HTTPError:
            raise UpstreamFailed("Tesla", f"{endpoint}: connection failed") from None
        finally:
            self.db.commit()
            log.info(
                "Tesla call user=%s day=%s endpoint=%s status=%s",
                self.account.user_id,
                self.now.date(),
                endpoint,
                call.status_code,
            )


def read_only(method: str, url: str) -> bool:
    """True only for Redlyn's read-only requests: the OAuth token exchange and refresh, and GETs
    of READ_PATHS. Never a wake-up, a command or any other write to a car."""
    if method == "POST":
        return url == TOKEN_URL
    if method != "GET" or not url.startswith(FLEET_URL):
        return False
    return READ_PATHS.fullmatch(url.removeprefix(FLEET_URL)) is not None


def not_registered() -> ApiError:
    return ApiError(
        503,
        "tesla_not_registered",
        "This server's Tesla app isn't registered with Tesla yet. Whoever runs the server "
        "does the one-time Tesla registration (server README, Optional Tesla link).",
    )


def wrong_region() -> ApiError:
    return ApiError(
        409,
        "tesla_wrong_region",
        "This Tesla account is outside North America. Redlyn reads North American Teslas only.",
    )


def bad_reply() -> UpstreamFailed:
    return UpstreamFailed("Tesla", "Unusable Tesla response")
