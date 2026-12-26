"""Grants of paid features, and the admin's view of accounts.

A user's access (core/access.py) is the union of their active grants. Grants come from:
- StoreKit: one grant per App Store subscription (its originalTransactionId), kept current by the
  app posting transactions and by Apple's server notifications;
- the admin: "this person gets Cloud and AI", optionally until a date.

How a StoreKit grant follows its subscription:
- a transaction with a later expiry is a newer paid period: it extends the grant (and lifts an
  old refund, since this period was paid for);
- a refund or revocation counts only when it's for the current period (refunding last month
  doesn't take away this month);
- only Apple's REFUND_REVERSED notification lifts a refund on the same transaction, so the app
  can't undo a refund by replaying an older copy of the transaction.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
from datetime import datetime

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..core.db import lock_for_write
from ..core.errors import ApiError
from ..core.timestamps import format_utc, parse_utc, utcnow
from ..models import Device, Entitlement, User
from ..oauth.service import revoke_user_tokens
from .storekit import VerifiedNotification, VerifiedTransaction

log = logging.getLogger("redlyn.entitlements")

STOREKIT = "storekit"
ADMIN = "admin"


def grants_for(db: Session, user: User) -> list[Entitlement]:
    """All of a user's grants, newest first, including expired and revoked ones."""
    stmt = (
        select(Entitlement)
        .where(Entitlement.user_id == user.id)
        .order_by(Entitlement.created_at.desc(), Entitlement.id.desc())
    )
    return list(db.scalars(stmt))


# --- StoreKit ---------------------------------------------------------------------------------


def apply_app_transaction(db: Session, user: User, tx: VerifiedTransaction) -> Entitlement:
    """A transaction the app sent (after a purchase, or on launch). Commits.

    The app sets appAccountToken to the Redlyn user's id at purchase, so a purchase made from
    another account is refused. A token that isn't any account's id (an older build, say) doesn't
    block it; then the first account to send the subscription owns it.
    """
    token = tx.app_account_token
    if token is not None and token != user.id.lower() and db.get(User, token) is not None:
        raise _other_account()
    lock_for_write(db)  # one grant update at a time (a notification may be landing too)
    grant = _storekit_grant(db, tx.original_transaction_id)
    if grant is not None and grant.user_id != user.id:
        raise _other_account()
    if grant is None:
        grant = _new_storekit_grant(db, user.id, tx)
        try:
            db.commit()
        except IntegrityError:  # the same purchase arrived twice at once
            db.rollback()
            grant = _storekit_grant(db, tx.original_transaction_id)
            if grant is None or grant.user_id != user.id:
                raise _other_account() from None
            _merge(grant, tx)
            db.commit()
        return grant
    _merge(grant, tx)
    db.commit()
    return grant


def apply_notification(db: Session, notification: VerifiedNotification) -> Entitlement | None:
    """An App Store Server Notification V2. Commits. Returns the grant it touched, if any."""
    tx = notification.transaction
    if tx is None:
        return None  # TEST, summaries, and types without a transaction
    if not tx.is_cloud:
        return None  # Lifetime: the phone's own StoreKit check is what counts, so nothing to do
    kind = notification.notification_type
    lock_for_write(db)  # one grant update at a time (the app may be sending the same purchase)
    grant = _storekit_grant(db, tx.original_transaction_id)
    if grant is None:
        # Apple can tell us before the app does. The app sets appAccountToken to the Redlyn
        # user's id at purchase, which is how the subscription finds its owner here.
        owner = db.get(User, tx.app_account_token) if tx.app_account_token else None
        if owner is None:
            log.info("App Store %s for an unknown subscription; ignored.", kind)
            return None
        grant = _new_storekit_grant(db, owner.id, tx)
        db.flush()

    now = utcnow()
    if kind in ("REFUND", "REVOKE"):
        if _is_current(grant, tx):
            _revoke(grant, tx, tx.revoked_at or now)
    elif kind == "REFUND_REVERSED":
        if _is_current(grant, tx) or tx.transaction_id == grant.refunded_transaction_id:
            # Apple reversed the refund: the period is paid again.
            grant.revoked_at = None
            grant.refunded_transaction_id = None
            grant.refunded_until = None
            if tx.expires_at is not None and (
                grant.expires_at is None or tx.expires_at > grant.expires_at
            ):
                grant.expires_at = tx.expires_at
    elif kind in ("EXPIRED", "GRACE_PERIOD_EXPIRED"):
        if _is_current(grant, tx):
            grant.expires_at = min(grant.expires_at or now, now)
    else:
        _merge(grant, tx)
        until = notification.grace_period_expires_at
        in_grace = kind == "DID_FAIL_TO_RENEW" and notification.subtype == "GRACE_PERIOD"
        # Apple's billing grace period: keep access while Apple retries the payment.
        if (
            in_grace
            and until is not None
            and grant.revoked_at is None
            and (grant.expires_at is None or until > grant.expires_at)
        ):
            grant.expires_at = until
    grant.updated_at = now
    db.commit()
    return grant


def _storekit_grant(db: Session, original_transaction_id: str) -> Entitlement | None:
    return db.scalar(
        select(Entitlement).where(
            Entitlement.source == STOREKIT,
            Entitlement.original_transaction_id == original_transaction_id,
        )
    )


def _new_storekit_grant(db: Session, user_id: str, tx: VerifiedTransaction) -> Entitlement:
    grant = Entitlement(
        user_id=user_id,
        cloud=True,
        ai=True,  # a Cloud subscription includes AI
        source=STOREKIT,
        product_id=tx.product_id,
        original_transaction_id=tx.original_transaction_id,
        latest_transaction_id=tx.transaction_id,
        environment=tx.environment,
        expires_at=tx.expires_at,
        revoked_at=tx.revoked_at,
    )
    db.add(grant)
    return grant


def _is_current(grant: Entitlement, tx: VerifiedTransaction) -> bool:
    """Is this transaction the grant's current paid period (or newer)?"""
    if tx.transaction_id == grant.latest_transaction_id or grant.expires_at is None:
        return True
    return tx.expires_at is not None and tx.expires_at >= grant.expires_at


def _revoke(grant: Entitlement, tx: VerifiedTransaction, at: datetime) -> None:
    """A refund or revocation: access ends, and the refunded transaction and the end of the
    period it paid for are remembered, so replaying it can't bring access back."""
    grant.revoked_at = at
    grant.latest_transaction_id = tx.transaction_id
    grant.refunded_transaction_id = tx.transaction_id
    ends = [d for d in (tx.expires_at, grant.expires_at) if d is not None]
    grant.refunded_until = max(ends) if ends else None


def _merge(grant: Entitlement, tx: VerifiedTransaction) -> None:
    if tx.revoked_at is not None:
        if _is_current(grant, tx) and grant.revoked_at is None:
            _revoke(grant, tx, tx.revoked_at)
        return
    if tx.transaction_id == grant.refunded_transaction_id:
        # The refunded transaction again (the app replaying its history): nothing changes.
        return
    if grant.refunded_until is not None and (
        tx.expires_at is None or tx.expires_at <= grant.refunded_until
    ):
        # Not a genuinely later paid period than the one refunded.
        return
    newer = tx.expires_at is not None and (
        grant.expires_at is None or tx.expires_at > grant.expires_at
    )
    if newer:
        grant.expires_at = tx.expires_at
        grant.latest_transaction_id = tx.transaction_id
        grant.product_id = tx.product_id
        grant.environment = tx.environment
        grant.revoked_at = None
        grant.refunded_transaction_id = None
        grant.refunded_until = None


def _other_account() -> ApiError:
    return ApiError(409, "conflict", "That purchase belongs to a different Redlyn account.")


# --- Admin grants -----------------------------------------------------------------------------


def admin_grant(
    db: Session,
    admin: User,
    user_id: str,
    *,
    cloud: bool,
    ai: bool,
    expires_at: datetime | None,
    note: str | None,
) -> Entitlement:
    user = db.get(User, user_id)
    if user is None:
        raise ApiError(404, "not_found", "There's no account with that id.")
    if not (cloud or ai):
        raise ApiError(422, "invalid_request", "cloud: Grant at least one of cloud or ai.")
    if expires_at is not None and expires_at <= utcnow():
        raise ApiError(422, "invalid_request", "expiresAt: Must be in the future.")
    grant = Entitlement(
        user_id=user.id,
        cloud=cloud,
        ai=ai,
        source=ADMIN,
        expires_at=expires_at,
        granted_by_user_id=admin.id,
        note=(note or "").strip() or None,
    )
    db.add(grant)
    db.commit()
    return grant


def revoke_grant(db: Session, grant_id: str) -> None:
    grant = db.get(Entitlement, grant_id)
    if grant is None:
        raise ApiError(404, "not_found", "There's no grant with that id.")
    if grant.revoked_at is None:
        grant.revoked_at = utcnow()
    db.commit()


# --- Admin: accounts --------------------------------------------------------------------------


def list_users(
    db: Session, *, limit: int, cursor: str | None
) -> tuple[list[tuple[User, int]], str | None]:
    """Accounts, oldest first, each with its signed-in device count."""
    stmt = select(User)
    if cursor:
        created, user_id = _decode_cursor(cursor)
        stmt = stmt.where(
            or_(User.created_at > created, and_(User.created_at == created, User.id > user_id))
        )
    users = list(db.scalars(stmt.order_by(User.created_at, User.id).limit(limit + 1)))
    has_more = len(users) > limit
    users = users[:limit]
    counts = dict(
        db.execute(
            select(Device.user_id, func.count())
            .where(Device.user_id.in_([u.id for u in users]), Device.revoked_at.is_(None))
            .group_by(Device.user_id)
        ).all()
    )
    next_cursor = _encode_cursor(users[-1]) if has_more and users else None
    return [(u, counts.get(u.id, 0)) for u in users], next_cursor


def device_count(db: Session, user: User) -> int:
    return (
        db.scalar(
            select(func.count())
            .select_from(Device)
            .where(Device.user_id == user.id, Device.revoked_at.is_(None))
        )
        or 0
    )


def update_user(
    db: Session, admin: User, user_id: str, *, disabled: bool | None, is_admin: bool | None
) -> User:
    user = db.get(User, user_id)
    if user is None:
        raise ApiError(404, "not_found", "There's no account with that id.")
    if disabled is None and is_admin is None:
        raise ApiError(422, "invalid_request", "Send disabled, isAdmin or both.")

    active_admin = user.is_admin and user.disabled_at is None
    losing_admin = active_admin and (is_admin is False or disabled is True)
    if losing_admin and _active_admins(db) <= 1:
        raise ApiError(409, "conflict", "That's the last admin. Make someone else an admin first.")
    if disabled is True and user.id == admin.id:
        raise ApiError(409, "conflict", "You can't turn off your own account.")

    now = utcnow()
    if is_admin is not None:
        user.is_admin = is_admin
    if disabled is True and user.disabled_at is None:
        from ..push.tokens import drop_devices

        drop_devices(db, user.id)
        user.disabled_at = now
        # Turning an account off signs it out everywhere: every device and the Claude connector.
        db.execute(
            update(Device)
            .where(Device.user_id == user.id, Device.revoked_at.is_(None))
            .values(revoked_at=now)
        )
        revoke_user_tokens(db, user.id)
        from ..emailer import confirm as email_confirm

        email_confirm.drop_address_set_by(db, user.id)
    elif disabled is False:
        user.disabled_at = None
    db.commit()
    return user


def _active_admins(db: Session) -> int:
    return (
        db.scalar(
            select(func.count())
            .select_from(User)
            .where(User.is_admin.is_(True), User.disabled_at.is_(None))
        )
        or 0
    )


def _encode_cursor(user: User) -> str:
    raw = json.dumps({"c": format_utc(user.created_at), "i": user.id}, separators=(",", ":"))
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[datetime, str]:
    try:
        data = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        return parse_utc(data["c"]), str(data["i"])
    except (ValueError, KeyError, TypeError, binascii.Error, UnicodeDecodeError):
        raise ApiError(400, "bad_request", "That cursor isn't valid.") from None
