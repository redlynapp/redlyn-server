"""Routes: /api/ai/settings, /api/ai/key and /api/ai/server-key (docs/API.md, "AI choice")."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastapi import APIRouter, BackgroundTasks, Request, Response
from pydantic import SecretStr, StringConstraints
from sqlalchemy import select

from ..core.config import Provider
from ..core.deps import AdminUser, ConfigDep, CurrentUser, DbSession, LimiterDep
from ..core.schema import ApiModel
from ..models import AiChoice
from ..sorting import service as sorting
from . import server_key, service

# Declare full paths on each route (e.g. "/api/...") so docs/API.md reads the same as the code.
router = APIRouter(tags=["ai"])


# `consentVersion`: the version of the line the person read (GET's `consentVersion`). A newer
# app sends it, so a yes to a line that has changed since is turned down; an older one doesn't.
ConsentVersion = Annotated[str, StringConstraints(max_length=32)] | None


class ChoiceIn(ApiModel):
    choice: Literal["off", "redlyn", "own_key", "on_device"]
    consent: bool = False
    provider: Annotated[str, StringConstraints(max_length=16)] | None = None
    consent_version: ConsentVersion = None


class KeyIn(ApiModel):
    provider: Provider
    api_key: SecretStr  # never echoed back, in a validation error or anywhere else
    consent: bool = False
    consent_version: ConsentVersion = None


class ServerKeyIn(ApiModel):
    provider: Provider
    api_key: SecretStr  # never echoed back, in a validation error or anywhere else
    # Also turn Redlyn's AI on for the admin, on the line for this provider they just read.
    consent: bool = False
    consent_version: ConsentVersion = None


@router.get("/api/ai/settings")
def get_settings(request: Request, user: CurrentUser, db: DbSession) -> dict[str, Any]:
    return service.describe(request.app.state, db, user)


@router.put("/api/ai/settings")
def put_settings(
    body: ChoiceIn,
    request: Request,
    background: BackgroundTasks,
    user: CurrentUser,
    db: DbSession,
    settings: ConfigDep,
) -> dict[str, Any]:
    service.choose(
        db, user, settings, body.choice, body.consent, body.provider, body.consent_version
    )
    if body.choice in ("redlyn", "own_key"):
        # Drives that waited while AI was off get their turn now.
        background.add_task(sorting.catch_up, request.app.state, user.id)
    return service.describe(request.app.state, db, user)


@router.put("/api/ai/key")
def put_key(
    body: KeyIn,
    request: Request,
    background: BackgroundTasks,
    user: CurrentUser,
    db: DbSession,
    settings: ConfigDep,
    limiter: LimiterDep,
) -> dict[str, Any]:
    limiter.hit(service.KEY_SAVES, user.id)
    accepted = service.save_key(
        request.app.state,
        db,
        user,
        body.provider,
        body.api_key.get_secret_value(),
        body.consent,
        body.consent_version,
    )
    background.add_task(sorting.catch_up, request.app.state, user.id)
    return {**service.describe(request.app.state, db, user), "keyChecked": accepted is True}


@router.delete("/api/ai/key", status_code=204)
def delete_key(user: CurrentUser, db: DbSession) -> Response:
    service.remove_key(db, user)
    return Response(status_code=204)


# --- This server's key (admins, self-hosted) ----------------------------------------------------


@router.put("/api/ai/server-key")
def put_server_key(
    body: ServerKeyIn,
    request: Request,
    background: BackgroundTasks,
    admin: AdminUser,
    db: DbSession,
    limiter: LimiterDep,
) -> dict[str, Any]:
    limiter.hit(service.KEY_SAVES, admin.id)
    state = request.app.state
    if body.consent:
        service.check_version(body.consent_version)  # before the key is replaced
    accepted = server_key.replace_key(
        state, db, admin, body.provider, body.api_key.get_secret_value()
    )
    if body.consent:
        service.choose(
            db, admin, state.settings, "redlyn", True, body.provider, body.consent_version
        )
    _catch_up_everyone_on_redlyn(state, db, background)
    return {**service.describe(state, db, admin), "keyChecked": accepted is True}


@router.delete("/api/ai/server-key", status_code=204)
def delete_server_key(request: Request, admin: AdminUser, db: DbSession) -> Response:
    server_key.remove_key(request.app.state, db)
    return Response(status_code=204)


@router.post("/api/ai/server-key/check")
def check_server_key(
    request: Request,
    background: BackgroundTasks,
    admin: AdminUser,
    db: DbSession,
    limiter: LimiterDep,
) -> dict[str, Any]:
    limiter.hit(service.KEY_SAVES, admin.id)
    state = request.app.state
    accepted = server_key.check_key(state, db)
    if accepted:
        _catch_up_everyone_on_redlyn(state, db, background)
    return {**service.describe(state, db, admin), "keyChecked": accepted is True}


def _catch_up_everyone_on_redlyn(state: Any, db: Any, background: BackgroundTasks) -> None:
    """A working key again: drives that waited for Redlyn's AI get their turn, everyone's."""
    for user_id in db.scalars(select(AiChoice.user_id).where(AiChoice.choice == "redlyn")):
        background.add_task(sorting.catch_up, state, user_id)
