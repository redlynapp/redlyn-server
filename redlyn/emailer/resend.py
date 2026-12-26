"""Sending email through Resend (https://resend.com/docs/api-reference/emails/send-email).

- Email is on when the server has RESEND_API_KEY. Without it, `send` raises EmailUnavailable
  (503 email_unavailable) and the daily-email job skips quietly.
- The sender is EMAIL_FROM (a verified domain in Resend). Without it Redlyn uses Resend's test
  sender, which only delivers to the Resend account's own address.
- Every message is plain text plus simple HTML, and its subject always says "Redlyn".
- A job passes an idempotency key, so a retry after a timeout can't send the same email twice
  (Resend remembers keys for 24 hours).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from ..core.config import Settings
from ..core.errors import ApiError
from ..core.http import Http, UpstreamFailed

log = logging.getLogger("redlyn.emailer")

RESEND_URL = "https://api.resend.com/emails"
TEST_SENDER = "Redlyn <onboarding@resend.dev>"
BRAND = "Redlyn"


class EmailUnavailable(ApiError):
    def __init__(self) -> None:
        super().__init__(
            503,
            "email_unavailable",
            "Email isn't set up on this server. The admin needs to add a RESEND_API_KEY.",
        )


@dataclass(frozen=True)
class Email:
    to: str
    subject: str
    text: str
    html: str


@dataclass(frozen=True)
class Sent:
    id: str | None
    duplicate: bool = False  # Resend had already accepted this idempotency key


def email_available(settings: Settings) -> bool:
    return settings.resend_api_key is not None


def sender(settings: Settings) -> str:
    return settings.email_from or TEST_SENDER


def send(
    http: Http, settings: Settings, email: Email, *, idempotency_key: str | None = None
) -> Sent:
    """Send one email. Raises EmailUnavailable without a key, UpstreamFailed (502) if Resend
    fails; its status_code says whether Resend answered (4xx: the request is wrong, don't
    retry; 5xx or none: try again later)."""
    if settings.resend_api_key is None:
        raise EmailUnavailable()
    subject = email.subject if BRAND in email.subject else f"{BRAND}: {email.subject}"
    headers = {"Authorization": f"Bearer {settings.resend_api_key}"}
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key[:256]
    body = {
        "from": sender(settings),
        "to": [email.to],
        "subject": subject,
        "text": email.text,
        "html": email.html,
    }
    try:
        reply = http.post_json(RESEND_URL, service="Resend", json=body, headers=headers)
    except UpstreamFailed as failure:
        # 409 with a key: Resend already took this email (a retry after a timeout, or the
        # first try still in flight). Either way it's sent; don't send it again.
        if idempotency_key and failure.status_code == 409:
            log.info("Resend already had email %s; not sending it again.", idempotency_key)
            return Sent(id=None, duplicate=True)
        raise
    email_id = reply.get("id") if isinstance(reply, dict) else None
    return Sent(id=email_id if isinstance(email_id, str) else None)
