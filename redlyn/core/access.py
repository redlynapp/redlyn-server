"""What a user may use right now: Redlyn Cloud hosting and the AI features.

AI runs only on the person's own yes (Settings → AI, App Review guideline 5.1.2(i)):
- Redlyn's AI: they said yes to the provider this server uses now, and the server can serve them.
  Self-hosted: the selected provider has a key. Cloud: also an active grant (a Cloud subscription
  includes AI).
- Their own key: they saved one and said yes to its provider.
- Either way, the yes must be to the current consent line (CONSENT_VERSION).
- Apple Intelligence on their iPhone: the phone does the work, so the server makes no AI call for
  them (route_for says off) and takes the tags and readings the phone sends (chose_on_device). The
  same rule: a yes to an older line doesn't count until they answer again.
- Anything else, including no answer yet: no AI at all. Rules and the after-drive ask do the work.
A grant is active when it isn't revoked and hasn't expired. On Cloud, a grant from a sandbox
purchase (TestFlight, App Review: they cost nothing) only counts for the accounts listed in
STOREKIT_SANDBOX_ACCOUNTS, so a tester can't get Cloud and AI on Redlyn's key for free.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from ..models import AiChoice, Entitlement, User
from .config import Provider, Settings
from .timestamps import utcnow

log = logging.getLogger("redlyn.access")

CONSENT_VERSION = "2026-11-18"
"""Which consent line a yes was given to (ai_settings/service.py writes the line). Bump it when the
line changes: a yes to an older line stops counting, and the person is asked again. 2026-11-18:
the car assistant, quick specs and "say it to log it" read the car's records too."""

EARLIER_CONSENT_VERSION = "2026-11-01"
"""The line before that one. A yes to it still covers what it named (sorting, receipts, manual
answers from the manual and general knowledge), so AI keeps working for someone who hasn't seen
the new line yet; the newer features (`AiRoute.full`) need a yes to CONSENT_VERSION."""


@dataclass(frozen=True)
class Access:
    cloud: bool
    ai: bool  # AI may run for this person right now


@dataclass(frozen=True)
class AiRoute:
    """Where this person's AI calls go, if anywhere. `api_key` is only set for their own key.
    `full`: their yes is to the current line, so the newer features (the car assistant's
    lookups, quick specs, say-it, manual search) may run; a yes to EARLIER_CONSENT_VERSION
    covers only what that line named."""

    kind: str  # off|redlyn|own_key
    provider: Provider | None = None
    api_key: str | None = field(default=None, repr=False)
    full: bool = True

    @property
    def active(self) -> bool:
        return self.kind != "off"

    @property
    def own_key(self) -> bool:
        return self.kind == "own_key"


AI_OFF = AiRoute("off")


def active_grants(db: Session, user: User, now: datetime | None = None) -> list[Entitlement]:
    now = now or utcnow()
    stmt = select(Entitlement).where(
        Entitlement.user_id == user.id,
        Entitlement.revoked_at.is_(None),
        or_(Entitlement.expires_at.is_(None), Entitlement.expires_at > now),
    )
    return list(db.scalars(stmt))


def grant_counts(grant: Entitlement, user: User, settings: Settings) -> bool:
    """Whether an active grant gives anything: a sandbox purchase on Cloud only for the
    accounts allowed to test with one."""
    if settings.mode != "cloud" or grant.environment != "sandbox":
        return True
    allowed = settings.storekit_sandbox_accounts
    return "*" in allowed or user.email in allowed


def _counting_grants(db: Session, user: User, settings: Settings) -> list[Entitlement]:
    return [g for g in active_grants(db, user) if grant_counts(g, user, settings)]


def redlyn_ai_offered(db: Session, user: User, settings: Settings) -> bool:
    """Whether the server's own key can serve this person, if they say yes."""
    if settings.selected_ai_provider is None:
        return False
    if settings.mode == "selfhost":
        return True
    return any(g.ai or g.cloud for g in _counting_grants(db, user, settings))


def route_for(db: Session, user: User, settings: Settings) -> AiRoute:
    """The person's answer in Settings → AI, checked against what's true now: a yes holds only for
    the provider it named and the consent line they read."""
    choice = db.get(AiChoice, user.id)
    if choice is None or choice.consent_version not in (CONSENT_VERSION, EARLIER_CONSENT_VERSION):
        return AI_OFF
    full = choice.consent_version == CONSENT_VERSION
    if choice.choice == "redlyn":
        current = settings.selected_ai_provider
        if (
            current is not None
            and choice.consented_provider == current
            and redlyn_ai_offered(db, user, settings)
        ):
            return AiRoute("redlyn", current, full=full)
        return AI_OFF
    if choice.choice == "own_key" and choice.consented_provider == choice.key_provider:
        key = own_key(settings, choice)
        if key is not None:
            return AiRoute("own_key", choice.key_provider, key, full=full)  # type: ignore[arg-type]
    return AI_OFF


def still_routed(db: Session, user: User, settings: Settings, route: AiRoute) -> bool:
    """Whether the person's answer in Settings → AI, read again now, is still the one a long
    request began with: the same provider, the same key, the same consent line. Checked before
    a long answer sends more of their records, so a change on another phone meanwhile (another
    provider, AI off, a withdrawn yes) stops it."""
    choice = db.get(AiChoice, user.id)
    if choice is not None:
        db.refresh(choice)
    now = route_for(db, user, settings)
    return (now.kind, now.provider, now.api_key, now.full) == (
        route.kind,
        route.provider,
        route.api_key,
        route.full,
    )


def chose_on_device(db: Session, user_id: str) -> bool:
    """They said yes to Apple Intelligence on their iPhone. Only then does a phone's `ai` tag or
    receipt reading count: no other account's phone has a model it's allowed to speak for."""
    choice = db.get(AiChoice, user_id)
    # The on-device line didn't change then: a yes to either version holds.
    return (
        choice is not None
        and choice.choice == "on_device"
        and choice.consent_version in (CONSENT_VERSION, EARLIER_CONSENT_VERSION)
    )


def seal_key(settings: Settings, user_id: str, key: str) -> str:
    """Encrypted for this account only: a row copied to another account can't be used there."""
    assert settings.ai_key_secret is not None
    return (
        Fernet(settings.ai_key_secret.encode())
        .encrypt(json.dumps([user_id, key]).encode())
        .decode()
    )


def own_key(settings: Settings, choice: AiChoice) -> str | None:
    """The person's key in the clear, for calling their provider; None when it can't be read
    (no secret on this server, or the secret changed)."""
    if not choice.key_ciphertext or not settings.ai_key_secret:
        return None
    try:
        sealed = Fernet(settings.ai_key_secret.encode()).decrypt(choice.key_ciphertext.encode())
        owner, key = json.loads(sealed)
    except (InvalidToken, ValueError, TypeError):
        log.warning("An account's own AI key can't be read with this server's AI_KEY_SECRET.")
        return None
    return key if owner == choice.user_id and isinstance(key, str) else None


def effective_access(db: Session, user: User, settings: Settings) -> Access:
    grants = _counting_grants(db, user, settings)
    return Access(cloud=any(g.cloud for g in grants), ai=route_for(db, user, settings).active)
