"""Small helpers shared by the tests."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient

SERVER_DIR = Path(__file__).resolve().parent.parent

SETUP_TOKEN = "setup-code-for-tests"
"""Every test server's SETUP_TOKEN (conftest.make_client); signup() sends it."""


def migrate(database_url: str, revision: str = "head") -> None:
    config = Config(str(SERVER_DIR / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", database_url)
    command.upgrade(config, revision)


def signup(
    client: TestClient,
    email: str = "alex@example.com",
    *,
    ai_yes: bool = True,
    **overrides: str | None,
):
    """A new account. On a server with an AI key it has already said yes to Redlyn's AI, which
    is what almost every AI test is about; ai_yes=False leaves Settings → AI unanswered."""
    body = {
        "email": email,
        "password": "correct horse battery",
        "deviceName": "iPhone",
        "setupToken": SETUP_TOKEN,
    }
    body.update(overrides)
    response = client.post(
        "/api/auth/signup", json={k: v for k, v in body.items() if v is not None}
    )
    if ai_yes and response.status_code == 201:
        say_yes_to_ai(client, response.json()["user"]["id"])
    return response


def say_yes_to_ai(client: TestClient, user_id: str) -> None:
    """The row PUT /api/ai/settings leaves, without the route."""
    state = client.app.state
    provider = state.settings.selected_ai_provider
    if provider is None:
        return
    from redlyn.core.access import CONSENT_VERSION
    from redlyn.models import AiChoice

    with state.sessionmaker() as db:
        db.merge(
            AiChoice(
                user_id=user_id,
                choice="redlyn",
                consented_provider=provider,
                consent_version=CONSENT_VERSION,
            )
        )
        db.commit()


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}
