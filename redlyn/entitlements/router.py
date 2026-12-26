"""Paid features: what you have, StoreKit purchases, Apple's notifications, and admin tools
(docs/API.md, "Entitlements")."""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Response
from pydantic import Field

from ..core.access import effective_access
from ..core.config import Settings
from ..core.deps import AdminUser, ConfigDep, CurrentUser, DbSession
from ..core.schema import ApiModel, Page, UtcTimestamp
from ..models import Entitlement, User
from . import service
from .storekit import StoreKit, get_storekit

router = APIRouter(tags=["entitlements"])

StoreKitDep = Annotated[StoreKit, Depends(get_storekit)]


class GrantOut(ApiModel):
    id: str
    cloud: bool
    ai: bool
    source: Literal["storekit", "admin"]
    product_id: str | None
    environment: Literal["sandbox", "production"] | None
    expires_at: UtcTimestamp | None
    revoked_at: UtcTimestamp | None
    note: str | None
    created_at: UtcTimestamp


class EntitlementsOut(ApiModel):
    cloud: bool
    ai: bool
    grants: list[GrantOut]


class StoreKitIn(ApiModel):
    signed_transaction: str = Field(min_length=1, max_length=100_000)


class NotificationIn(ApiModel):
    signed_payload: str = Field(min_length=1, max_length=200_000)


class AccessOut(ApiModel):
    cloud: bool
    ai: bool


class AdminUserOut(ApiModel):
    id: str
    email: str
    is_admin: bool
    disabled: bool
    created_at: UtcTimestamp
    devices: int
    entitlements: AccessOut


class AdminUserPatch(ApiModel):
    disabled: bool | None = None
    is_admin: bool | None = None


class GrantIn(ApiModel):
    cloud: bool = False
    ai: bool = False
    expires_at: UtcTimestamp | None = None
    note: str | None = Field(default=None, max_length=500)


# --- Everyone ---------------------------------------------------------------------------------


@router.get("/api/entitlements", response_model=EntitlementsOut)
def my_entitlements(user: CurrentUser, db: DbSession, settings: ConfigDep) -> EntitlementsOut:
    return _entitlements(db, user, settings)


@router.post("/api/entitlements/storekit", response_model=EntitlementsOut)
def verify_storekit(
    body: StoreKitIn,
    user: CurrentUser,
    db: DbSession,
    settings: ConfigDep,
    storekit: StoreKitDep,
) -> EntitlementsOut:
    transaction = storekit.verify_transaction(body.signed_transaction)
    # A genuine purchase of something else of Redlyn's (Lifetime) changes nothing here.
    if transaction.is_cloud:
        service.apply_app_transaction(db, user, transaction)
    return _entitlements(db, user, settings)


@router.post("/api/entitlements/app-store-notifications")
def app_store_notification(body: NotificationIn, db: DbSession, storekit: StoreKitDep) -> Response:
    """No bearer token: Apple calls this, and the signed payload is the proof. Once verified it
    always answers 200, so Apple stops retrying even when the subscription isn't one we know."""
    notification = storekit.verify_notification(body.signed_payload)
    service.apply_notification(db, notification)
    return Response(status_code=200)


def _entitlements(db: DbSession, user: User, settings: Settings) -> EntitlementsOut:
    access = effective_access(db, user, settings)
    return EntitlementsOut(
        cloud=access.cloud,
        ai=access.ai,
        grants=[_grant_out(grant) for grant in service.grants_for(db, user)],
    )


def _grant_out(grant: Entitlement) -> GrantOut:
    return GrantOut(
        id=grant.id,
        cloud=grant.cloud,
        ai=grant.ai,
        source=grant.source,  # type: ignore[arg-type]
        product_id=grant.product_id,
        environment=grant.environment,  # type: ignore[arg-type]
        expires_at=grant.expires_at,
        revoked_at=grant.revoked_at,
        note=grant.note,
        created_at=grant.created_at,
    )


# --- Admin ------------------------------------------------------------------------------------


@router.get("/api/admin/users", response_model=Page[AdminUserOut])
def list_users(
    _admin: AdminUser,
    db: DbSession,
    settings: ConfigDep,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    cursor: Annotated[str | None, Query(max_length=500)] = None,
) -> Page[AdminUserOut]:
    rows, next_cursor = service.list_users(db, limit=limit, cursor=cursor)
    return Page[AdminUserOut](
        items=[_user_out(db, settings, user, devices) for user, devices in rows],
        next_cursor=next_cursor,
    )


@router.patch("/api/admin/users/{user_id}", response_model=AdminUserOut)
def update_user(
    user_id: str, body: AdminUserPatch, admin: AdminUser, db: DbSession, settings: ConfigDep
) -> AdminUserOut:
    user = service.update_user(db, admin, user_id, disabled=body.disabled, is_admin=body.is_admin)
    return _user_out(db, settings, user, service.device_count(db, user))


@router.post("/api/admin/users/{user_id}/grants", status_code=201, response_model=GrantOut)
def grant(user_id: str, body: GrantIn, admin: AdminUser, db: DbSession) -> GrantOut:
    return _grant_out(
        service.admin_grant(
            db,
            admin,
            user_id,
            cloud=body.cloud,
            ai=body.ai,
            expires_at=body.expires_at,
            note=body.note,
        )
    )


@router.delete("/api/admin/grants/{grant_id}", status_code=204)
def revoke_grant(grant_id: str, _admin: AdminUser, db: DbSession) -> Response:
    service.revoke_grant(db, grant_id)
    return Response(status_code=204)


def _user_out(db: DbSession, settings: Settings, user: User, devices: int) -> AdminUserOut:
    access = effective_access(db, user, settings)
    return AdminUserOut(
        id=user.id,
        email=user.email,
        is_admin=user.is_admin,
        disabled=user.disabled_at is not None,
        created_at=user.created_at,
        devices=devices,
        entitlements=AccessOut(cloud=access.cloud, ai=access.ai),
    )
