"""The one-time Tesla registration for this server. Run by whoever runs the server, after the
Tesla developer app exists and TESLA_CLIENT_ID / TESLA_CLIENT_SECRET / TESLA_TOKEN_KEY are set.

    python -m redlyn.tesla.registration keygen     # once: the key pair in DATA_DIR/tesla
    python -m redlyn.tesla.registration register   # once (per region): tell Tesla this domain
    python -m redlyn.tesla.registration check      # what Tesla has on file for this domain

In Docker: `docker compose exec redlyn python -m redlyn.tesla.registration keygen`, and so on.

Tesla's Fleet API answers every vehicle call with 412 until the app's domain is registered
(https://developer.tesla.com/docs/fleet-api/endpoints/partner-endpoints). Registering needs a
partner token (client credentials, never a person's sign-in) and an EC P-256 public key at
https://<domain>/.well-known/appspecific/com.tesla.3p.public-key.pem, which this server serves
from DATA_DIR/tesla/public-key.pem (tesla/router.py). Redlyn only reads; the private key signs
nothing today. It stays in DATA_DIR (owner-only) so the registration survives a rebuild: back it
up with the rest of /data and never put it anywhere else.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

import httpx2
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

from ..core.config import Settings
from ..core.http import Http, UpstreamFailed
from .client import FLEET_URL, TOKEN_URL

WELL_KNOWN = "/.well-known/appspecific/com.tesla.3p.public-key.pem"


class RegistrationError(Exception):
    """A plain-words reason the step couldn't be done."""


def key_dir(settings: Settings) -> Path:
    return settings.data_dir / "tesla"


def public_key_path(settings: Settings) -> Path:
    return key_dir(settings) / "public-key.pem"


def public_key_pem(settings: Settings) -> bytes | None:
    path = public_key_path(settings)
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def domain(settings: Settings) -> str:
    host = urlsplit(settings.public_url).hostname
    if not host:
        raise RegistrationError("Set PUBLIC_URL to this server's https address first.")
    return host


def keygen(settings: Settings) -> str:
    """Make the key pair once. Never replaces an existing pair (Tesla has the old one)."""
    folder = key_dir(settings)
    private = folder / "private-key.pem"
    public = public_key_path(settings)
    if private.exists() or public.exists():
        return f"Keys already exist in {folder}; nothing changed."
    folder.mkdir(parents=True, exist_ok=True)
    os.chmod(folder, 0o700)
    key = ec.generate_private_key(ec.SECP256R1())
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    fd = os.open(private, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(pem)
    public.write_bytes(
        key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )
    return (
        f"Made the key pair in {folder}. This server now serves the public key at "
        f"https://{domain(settings)}{WELL_KNOWN}. Back up the folder with the rest of the data."
    )


def _partner_token(settings: Settings, http: Http) -> str:
    # https://developer.tesla.com/docs/fleet-api/authentication/partner-tokens
    if not settings.tesla_enabled:
        raise RegistrationError("Set TESLA_CLIENT_ID and TESLA_CLIENT_SECRET first.")
    status = None
    try:
        with http.client() as client:
            response = client.post(
                TOKEN_URL,
                data={
                    "grant_type": "client_credentials",
                    "client_id": settings.tesla_client_id,
                    "client_secret": settings.tesla_client_secret,
                    "scope": "openid vehicle_device_data",
                    "audience": FLEET_URL,
                },
            )
        status = response.status_code
        token = response.json().get("access_token") if response.is_success else None
    except (httpx2.HTTPError, ValueError, AttributeError):
        token = None
    if not isinstance(token, str) or not token:
        raise RegistrationError(
            f"Tesla didn't give a partner token (HTTP {status or 'no answer'}). Check the "
            "client id and secret."
        )
    return token


def _uncompressed_hex(pem: bytes) -> str:
    key = serialization.load_pem_public_key(pem)
    return key.public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
    ).hex()


def register(settings: Settings, http: Http) -> str:
    pem = public_key_pem(settings)
    if pem is None:
        raise RegistrationError(
            "Make the key pair first: python -m redlyn.tesla.registration keygen"
        )
    host = domain(settings)
    # Tesla fetches the key from the domain; check it's there first, so a proxy that doesn't
    # pass /.well-known through fails here in plain words, not at Tesla.
    try:
        with http.client() as client:
            served = client.get(f"https://{host}{WELL_KNOWN}")
    except httpx2.HTTPError as exc:
        raise RegistrationError(
            f"Couldn't fetch https://{host}{WELL_KNOWN} ({type(exc).__name__}). Make sure the "
            "proxy passes /.well-known/ through to this server."
        ) from None
    if not served.is_success or _clean(served.content) != _clean(pem):
        raise RegistrationError(
            f"https://{host}{WELL_KNOWN} doesn't serve this server's public key (HTTP "
            f"{served.status_code}). Make sure the proxy passes /.well-known/ through."
        )
    token = _partner_token(settings, http)
    with http.client() as client:
        response = client.post(
            FLEET_URL + "/api/1/partner_accounts",
            json={"domain": host},
            headers={"Authorization": f"Bearer {token}"},
        )
    if not response.is_success:
        raise RegistrationError(
            f"Tesla refused the registration (HTTP {response.status_code}). The domain must "
            f"match an allowed origin of the app on developer.tesla.com (https://{host})."
        )
    return f"Registered {host} with Tesla (North America). Vehicle reads can start now."


def check(settings: Settings, http: Http) -> str:
    host = domain(settings)
    token = _partner_token(settings, http)
    with http.client() as client:
        response = client.get(
            FLEET_URL + "/api/1/partner_accounts/public_key",
            params={"domain": host},
            headers={"Authorization": f"Bearer {token}"},
        )
    if response.status_code == 404 or (response.is_success and not _tesla_key(response)):
        return f"Tesla has no key on file for {host}: run register."
    if not response.is_success:
        raise UpstreamFailed("Tesla", f"public_key: HTTP {response.status_code}")
    pem = public_key_pem(settings)
    if pem is not None and _tesla_key(response) == _uncompressed_hex(pem):
        return f"{host} is registered with Tesla, with this server's public key."
    return f"{host} is registered with Tesla, but with a different key than this server's."


def _tesla_key(response) -> str | None:
    try:
        key = response.json().get("response", {}).get("public_key")
    except (ValueError, AttributeError):
        return None
    return key.lower() if isinstance(key, str) and key else None


def _clean(pem: bytes) -> bytes:
    return b"".join(pem.split())


def main(
    argv: list[str] | None = None,
    *,
    settings: Settings | None = None,
    http: Http | None = None,
    out: Callable[[str], object] = print,
) -> int:
    parser = argparse.ArgumentParser(prog="python -m redlyn.tesla.registration")
    parser.add_argument("step", choices=["keygen", "register", "check"])
    step = parser.parse_args(argv).step
    settings = settings or Settings.from_env()
    http = http or Http()
    try:
        if step == "keygen":
            out(keygen(settings))
        elif step == "register":
            out(register(settings, http))
        else:
            out(check(settings, http))
    except (RegistrationError, UpstreamFailed) as exc:
        out(str(exc) if isinstance(exc, RegistrationError) else exc.message)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
