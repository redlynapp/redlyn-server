"""Checking App Store signed data: StoreKit 2 transactions and Server Notifications V2.

Verification is app-store-server-library's SignedDataVerifier: the JWS signature, the x5c chain
up to Apple Root CA - G3 (with Apple's OIDs on the leaf and intermediate), the bundle id and the
environment. Production also checks the certificates' OCSP status online, which is the library's
own HTTPS call to Apple (it doesn't go through core/http.py).

Sandbox (TestFlight and App Store sandbox accounts) and Production are both accepted, each with
its own verifier. Xcode and local StoreKit test files aren't signed by Apple and are refused.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from appstoreserverlibrary.models.Environment import Environment
from appstoreserverlibrary.signed_data_verifier import (
    SignedDataVerifier,
    VerificationException,
    VerificationStatus,
)
from fastapi import Request

from ..core.config import Settings
from ..core.errors import ApiError
from .apple_roots import apple_root_certificates

log = logging.getLogger("redlyn.entitlements")

BUNDLE_ID = "app.redlyn"
# Reserved ids (docs/API.md, Entitlements). Redlyn Cloud isn't on sale.
CLOUD_PRODUCTS = frozenset({"app.redlyn.cloud.monthly", "app.redlyn.cloud.yearly"})
# Everything Redlyn sells has this prefix. Only Cloud products grant anything here: Lifetime is the
# phone's own business, and the app doesn't send it, but Apple's notifications about it still come.
REDLYN_PRODUCT_PREFIX = "app.redlyn."

EnvironmentName = Literal["sandbox", "production"]
_ENVIRONMENTS: dict[str, tuple[Environment, EnvironmentName]] = {
    "Sandbox": (Environment.SANDBOX, "sandbox"),
    "Production": (Environment.PRODUCTION, "production"),
}


class InvalidTransaction(ApiError):
    def __init__(self, message: str = "That purchase couldn't be verified with Apple.") -> None:
        super().__init__(422, "invalid_transaction", message)


@dataclass(frozen=True)
class VerifiedTransaction:
    original_transaction_id: str
    transaction_id: str
    product_id: str
    environment: EnvironmentName
    expires_at: datetime | None
    revoked_at: datetime | None
    app_account_token: str | None

    @property
    def is_cloud(self) -> bool:
        return self.product_id in CLOUD_PRODUCTS


@dataclass(frozen=True)
class VerifiedNotification:
    notification_type: str
    subtype: str | None
    environment: EnvironmentName
    transaction: VerifiedTransaction | None
    grace_period_expires_at: datetime | None


class StoreKit:
    """Verifies Apple-signed data. One per app (app.state.storekit), built on first use."""

    def __init__(
        self,
        *,
        root_certificates: list[bytes],
        app_apple_id: int | None,
        online_checks: bool = True,
    ) -> None:
        self._verifiers: dict[EnvironmentName, SignedDataVerifier] = {
            "sandbox": SignedDataVerifier(
                root_certificates, online_checks, Environment.SANDBOX, BUNDLE_ID, app_apple_id
            )
        }
        if app_apple_id is not None:
            self._verifiers["production"] = SignedDataVerifier(
                root_certificates, online_checks, Environment.PRODUCTION, BUNDLE_ID, app_apple_id
            )

    @classmethod
    def from_settings(cls, settings: Settings) -> StoreKit:
        return cls(root_certificates=apple_root_certificates(), app_apple_id=settings.apple_app_id)

    def verify_transaction(self, signed_transaction: str) -> VerifiedTransaction:
        payload = _peek(signed_transaction)
        environment = self._environment(payload.get("environment"))
        verifier = self._verifier(environment)
        try:
            decoded = verifier.verify_and_decode_signed_transaction(signed_transaction)
        except VerificationException as error:
            raise _verification_failed(error) from None
        return _transaction(decoded, environment)

    def verify_notification(self, signed_payload: str) -> VerifiedNotification:
        payload = _peek(signed_payload)
        section = payload.get("data") or payload.get("summary") or {}
        if not isinstance(section, dict):
            raise InvalidTransaction("That notification can't be read.")
        environment = self._environment(section.get("environment"))
        verifier = self._verifier(environment)
        try:
            decoded = verifier.verify_and_decode_notification(signed_payload)
            transaction = None
            grace_until = None
            data = decoded.data
            if data is not None and data.signedTransactionInfo:
                transaction = _transaction(
                    verifier.verify_and_decode_signed_transaction(data.signedTransactionInfo),
                    environment,
                )
            if data is not None and data.signedRenewalInfo:
                renewal = verifier.verify_and_decode_renewal_info(data.signedRenewalInfo)
                grace_until = _from_ms(renewal.gracePeriodExpiresDate)
        except VerificationException as error:
            raise _verification_failed(error) from None
        return VerifiedNotification(
            notification_type=decoded.rawNotificationType or "",
            subtype=decoded.rawSubtype,
            environment=environment,
            transaction=transaction,
            grace_period_expires_at=grace_until,
        )

    def _environment(self, raw: object) -> EnvironmentName:
        if not isinstance(raw, str) or raw not in _ENVIRONMENTS:
            raise InvalidTransaction(
                "Only App Store and TestFlight purchases count (not Xcode test purchases)."
            )
        return _ENVIRONMENTS[raw][1]

    def _verifier(self, environment: EnvironmentName) -> SignedDataVerifier:
        verifier = self._verifiers.get(environment)
        if verifier is None:
            raise ApiError(
                503,
                "unavailable",
                "This server isn't set up for App Store purchases yet (APPLE_APP_ID is missing).",
            )
        return verifier


def get_storekit(request: Request) -> StoreKit:
    """FastAPI dependency. Tests put their own StoreKit (with a test root) on app.state first."""
    state = request.app.state
    storekit = getattr(state, "storekit", None)
    if storekit is None:
        storekit = StoreKit.from_settings(state.settings)
        state.storekit = storekit
    return storekit


def _peek(jws: object) -> dict[str, Any]:
    """The JWS payload before verification, only to pick which verifier checks it."""
    if not isinstance(jws, str) or jws.count(".") != 2 or len(jws) > 100_000:
        raise InvalidTransaction("That isn't a signed App Store transaction.")
    body = jws.split(".")[1]
    try:
        payload = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    except (ValueError, binascii.Error, UnicodeDecodeError):
        raise InvalidTransaction("That isn't a signed App Store transaction.") from None
    if not isinstance(payload, dict):
        raise InvalidTransaction("That isn't a signed App Store transaction.")
    return payload


def _transaction(decoded: Any, environment: EnvironmentName) -> VerifiedTransaction:
    if not decoded.originalTransactionId or not decoded.transactionId:
        raise InvalidTransaction("That transaction has no transaction id.")
    if not (decoded.productId or "").startswith(REDLYN_PRODUCT_PREFIX):
        raise InvalidTransaction("That purchase isn't a Redlyn product.")
    return VerifiedTransaction(
        original_transaction_id=str(decoded.originalTransactionId),
        transaction_id=str(decoded.transactionId),
        product_id=decoded.productId,
        environment=environment,
        expires_at=_from_ms(decoded.expiresDate),
        revoked_at=_from_ms(decoded.revocationDate),
        app_account_token=(decoded.appAccountToken or "").lower() or None,
    )


def _from_ms(value: int | None) -> datetime | None:
    if value is None:
        return None
    return datetime.fromtimestamp(value / 1000, tz=UTC).replace(microsecond=0)


def _verification_failed(error: VerificationException) -> ApiError:
    if error.status == VerificationStatus.RETRYABLE_VERIFICATION_FAILURE:
        return ApiError(
            502, "upstream_failed", "Apple couldn't be reached to check that purchase. Try again."
        )
    log.info("App Store verification failed: %s", error.status.name)
    if error.status == VerificationStatus.INVALID_APP_IDENTIFIER:
        return InvalidTransaction("That purchase is for a different app.")
    if error.status == VerificationStatus.INVALID_ENVIRONMENT:
        return InvalidTransaction("That purchase is from a different App Store environment.")
    return InvalidTransaction()
