"""A stand-in for Apple's signing: a test root CA, an intermediate and a leaf carrying Apple's
App Store OIDs, so the real app-store-server-library verification runs end to end in tests."""

from __future__ import annotations

import base64
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from redlyn.entitlements.storekit import StoreKit

APP_APPLE_ID = 6_700_000_000
_LEAF_OID = x509.ObjectIdentifier("1.2.840.113635.100.6.11.1")
_INTERMEDIATE_OID = x509.ObjectIdentifier("1.2.840.113635.100.6.2.1")
_ASN1_NULL = b"\x05\x00"


def _name(common_name: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


def _cert(
    subject: str,
    key: ec.EllipticCurvePrivateKey,
    issuer: str,
    issuer_key: ec.EllipticCurvePrivateKey,
    *,
    ca: bool,
    apple_oid: x509.ObjectIdentifier | None,
    path_length: int | None = None,
) -> x509.Certificate:
    now = datetime.now(UTC)
    builder = (
        x509.CertificateBuilder()
        .subject_name(_name(subject))
        .issuer_name(_name(issuer))
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=365))
        .add_extension(x509.BasicConstraints(ca=ca, path_length=path_length), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=not ca,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=ca,
                crl_sign=ca,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(issuer_key.public_key()),
            critical=False,
        )
    )
    if apple_oid is not None:
        builder = builder.add_extension(
            x509.UnrecognizedExtension(apple_oid, _ASN1_NULL), critical=False
        ).add_extension(
            # Where an online check would ask; tests make that call fail before it leaves.
            x509.AuthorityInformationAccess(
                [
                    x509.AccessDescription(
                        x509.oid.AuthorityInformationAccessOID.OCSP,
                        x509.UniformResourceIdentifier("http://ocsp.redlyn.invalid/"),
                    )
                ]
            ),
            critical=False,
        )
    return builder.sign(issuer_key, hashes.SHA256())


def _der(cert: x509.Certificate) -> bytes:
    return cert.public_bytes(serialization.Encoding.DER)


class FakeApple:
    """Signs App Store data the way Apple does, with its own (test) root."""

    def __init__(self) -> None:
        root_key = ec.generate_private_key(ec.SECP256R1())
        intermediate_key = ec.generate_private_key(ec.SECP256R1())
        self._leaf_key = ec.generate_private_key(ec.SECP256R1())
        root = _cert("Test Root", root_key, "Test Root", root_key, ca=True, apple_oid=None)
        intermediate = _cert(
            "Test WWDR",
            intermediate_key,
            "Test Root",
            root_key,
            ca=True,
            apple_oid=_INTERMEDIATE_OID,
            path_length=0,
        )
        leaf = _cert(
            "Test Signing",
            self._leaf_key,
            "Test WWDR",
            intermediate_key,
            ca=False,
            apple_oid=_LEAF_OID,
        )
        self.root_der = _der(root)
        self._x5c = [base64.b64encode(_der(c)).decode() for c in (leaf, intermediate, root)]

    def storekit(self, *, app_apple_id: int | None = APP_APPLE_ID) -> StoreKit:
        return StoreKit(
            root_certificates=[self.root_der], app_apple_id=app_apple_id, online_checks=False
        )

    def sign(self, payload: dict[str, Any]) -> str:
        key = self._leaf_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        return jwt.encode(payload, key, algorithm="ES256", headers={"x5c": self._x5c})

    def transaction(
        self,
        *,
        original: str = "2000000000",
        transaction: str | None = None,
        product: str = "app.redlyn.cloud.monthly",
        expires: datetime | None = None,
        revoked: datetime | None = None,
        account: str | None = None,
        environment: str = "Sandbox",
        bundle: str = "app.redlyn",
    ) -> str:
        now_ms = int(time.time() * 1000)
        payload: dict[str, Any] = {
            "transactionId": transaction or str(uuid.uuid4().int)[:16],
            "originalTransactionId": original,
            "bundleId": bundle,
            "productId": product,
            "purchaseDate": now_ms,
            "originalPurchaseDate": now_ms,
            "type": "Auto-Renewable Subscription",
            "inAppOwnershipType": "PURCHASED",
            "signedDate": now_ms,
            "environment": environment,
            "transactionReason": "PURCHASE",
        }
        if expires is not None:
            payload["expiresDate"] = int(expires.timestamp() * 1000)
        if revoked is not None:
            payload["revocationDate"] = int(revoked.timestamp() * 1000)
            payload["revocationReason"] = 0
        if account is not None:
            payload["appAccountToken"] = account
        return self.sign(payload)

    def renewal_info(
        self,
        *,
        original: str = "2000000000",
        grace_until: datetime | None = None,
        environment: str = "Sandbox",
    ) -> str:
        payload: dict[str, Any] = {
            "originalTransactionId": original,
            "productId": "app.redlyn.cloud.monthly",
            "autoRenewProductId": "app.redlyn.cloud.monthly",
            "autoRenewStatus": 1,
            "signedDate": int(time.time() * 1000),
            "environment": environment,
        }
        if grace_until is not None:
            payload["gracePeriodExpiresDate"] = int(grace_until.timestamp() * 1000)
            payload["isInBillingRetryPeriod"] = True
        return self.sign(payload)

    def notification(
        self,
        kind: str,
        *,
        subtype: str | None = None,
        transaction: str | None = None,
        renewal: str | None = None,
        environment: str = "Sandbox",
        bundle: str = "app.redlyn",
        app_apple_id: int = APP_APPLE_ID,
    ) -> str:
        data: dict[str, Any] = {
            "appAppleId": app_apple_id,
            "bundleId": bundle,
            "bundleVersion": "1",
            "environment": environment,
            "status": 1,
        }
        if transaction is not None:
            data["signedTransactionInfo"] = transaction
        if renewal is not None:
            data["signedRenewalInfo"] = renewal
        payload: dict[str, Any] = {
            "notificationType": kind,
            "notificationUUID": str(uuid.uuid4()),
            "version": "2.0",
            "signedDate": int(time.time() * 1000),
            "data": data,
        }
        if subtype is not None:
            payload["subtype"] = subtype
        return self.sign(payload)
