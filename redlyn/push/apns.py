"""HTTP/2 APNs sender, sharing the server's HTTP transport and its network-free test seam."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import Literal

import httpx2
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from ..core.config import ConfigError, Settings
from ..core.http import Http

HOSTS = {
    "sandbox": "https://api.sandbox.push.apple.com",
    "production": "https://api.push.apple.com",
}
TOPIC = "app.redlyn.push-type.liveactivity"
JWT_SECONDS = 50 * 60
Result = Literal["sent", "invalid_token", "failed", "unknown", "unavailable"]
log = logging.getLogger("redlyn.push")


class _HideToken(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        # httpx logs the full request URL at INFO; APNs puts the secret token in that URL.
        if isinstance(record.args, tuple):
            record.args = tuple(
                "https://apns/3/device/[redacted]"
                if isinstance(arg, (str, httpx2.URL))
                and any(str(arg).startswith(host + "/3/device/") for host in HOSTS.values())
                else arg
                for arg in record.args
            )
        return True


logging.getLogger("httpx2").addFilter(_HideToken())


class Apns:
    def __init__(
        self,
        settings: Settings,
        http: Http,
        *,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.enabled = all((settings.apns_key_p8, settings.apns_key_id, settings.apns_team_id))
        self._clock, self._sleep = clock, sleep
        self._key_id, self._team_id = settings.apns_key_id, settings.apns_team_id
        self._jwt_lock = threading.Lock()
        self._token: str | None = None
        self._issued_at = 0
        self._clients: dict[str, httpx2.Client] = {}
        if not self.enabled:
            return
        try:
            key = serialization.load_pem_private_key(settings.apns_key_p8.encode(), password=None)
            if not isinstance(key, ec.EllipticCurvePrivateKey) or not isinstance(
                key.curve, ec.SECP256R1
            ):
                raise ValueError("not a P-256 private key")
        except (ValueError, TypeError):
            raise ConfigError("APNS_KEY_P8 must be an unencrypted ES256 PEM private key.") from None
        self._key = key
        self._clients = {
            env: http.client(base_url=host, http2=True, timeout=httpx2.Timeout(5, connect=3))
            for env, host in HOSTS.items()
        }

    def close(self) -> None:
        for client in self._clients.values():
            client.close()

    def provider_token(self) -> str:
        with self._jwt_lock:
            now = int(self._clock())
            if self._token is None or not 0 <= now - self._issued_at < JWT_SECONDS:
                self._token = jwt.encode(
                    {"iss": self._team_id, "iat": now},
                    self._key,
                    algorithm="ES256",
                    headers={"kid": self._key_id},
                )
                self._issued_at = now
            return self._token

    def send(
        self,
        token: str,
        environment: str,
        body: bytes,
        *,
        message_id: str,
        expires: int,
        topic: str = TOPIC,
        push_type: str = "liveactivity",
        collapse_id: str | None = None,
    ) -> Result:
        if not self.enabled:
            return "unavailable"
        if len(body) > 4096:
            return "failed"
        headers = {
            "authorization": f"bearer {self.provider_token()}",
            "apns-topic": topic,
            "apns-push-type": push_type,
            "apns-priority": "10",
            "apns-id": message_id,
            "apns-expiration": str(expires),
            "content-type": "application/json",
        }
        if collapse_id:
            headers["apns-collapse-id"] = collapse_id
        for attempt in range(3):
            try:
                response = self._clients[environment].post(
                    f"/3/device/{token}", content=body, headers=headers
                )
            except httpx2.HTTPError:
                # The request may already have reached APNs. Never blindly replay a start.
                log.warning("APNs delivery outcome is unknown (transport failure).")
                return "unknown"
            if response.status_code == 200:
                return "sent"
            try:
                reason = response.json().get("reason")
            except (ValueError, AttributeError):
                reason = None
            if response.status_code == 410 or (
                response.status_code == 400 and reason == "BadDeviceToken"
            ):
                return "invalid_token"
            if response.status_code < 500 or attempt == 2:
                log.warning("APNs refused a delivery (HTTP %s).", response.status_code)
                return "failed"
            self._sleep(2**attempt)
        return "failed"
