from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from fakes import FakeApns, FakeClaude, FakeHttp, FakeOpenAI
from fastapi.testclient import TestClient
from helpers import SETUP_TOKEN, migrate
from sqlalchemy.orm import Session

from redlyn.core.ai import AiProvider
from redlyn.core.config import Settings
from redlyn.core.db import make_engine, make_sessionmaker
from redlyn.main import create_app


@pytest.fixture(autouse=True)
def _no_real_ai(monkeypatch: pytest.MonkeyPatch) -> None:
    """Dummy SDK credentials and blocked real transports. Apps always get the fakes below."""
    for name in ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-not-a-real-key")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("OPENAI_API_KEY", "not-a-real-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:9")

    # Fail closed even if a provider is accidentally built without a fake transport.
    import httpx2

    def no_network(self, request):
        raise AssertionError("Tests must use a fake transport for outbound requests.")

    monkeypatch.setattr(httpx2.HTTPTransport, "handle_request", no_network)


@pytest.fixture
def fake_claude() -> Iterator[FakeClaude]:
    """What Claude answers in this test. Queue replies with .reply(...); see tests/fakes.py.

    Every app make_client builds uses it. To turn AI on for a user, build the server with a key:
    make_client(ANTHROPIC_API_KEY="test-key") (the key only flips the AI switch; nothing is sent).
    """
    fake = FakeClaude()
    yield fake
    fake.close()
    assert not fake.unexpected, (
        f"Claude was called {len(fake.unexpected)} time(s) with no reply queued "
        f"(models: {[call.model for call in fake.unexpected]})"
    )


@pytest.fixture
def fake_openai() -> Iterator[FakeOpenAI]:
    fake = FakeOpenAI()
    yield fake
    fake.close()
    assert not fake.unexpected, "OpenAI was called without a reply queued."


@pytest.fixture
def fake_http() -> Iterator[FakeHttp]:
    """Outbound HTTP (NHTSA, Resend) for this test. Register replies with .add(...)."""
    fake = FakeHttp()
    yield fake
    assert not fake.unexpected, "Unexpected outbound requests: " + ", ".join(
        f"{request.method} {request.url}" for request in fake.unexpected
    )


@pytest.fixture
def fake_apns(fake_http: FakeHttp) -> FakeApns:
    return FakeApns(fake_http)


@pytest.fixture
def fake_for_key(
    fake_claude: FakeClaude, fake_openai: FakeOpenAI
) -> Callable[[str, str], AiProvider]:
    """What the server builds on someone's own key: the real client code on the same fake
    transport as the fakes above, carrying that person's key, so tests can see who was billed."""

    def build(provider: str, key: str) -> AiProvider:
        fake = fake_openai if provider == "openai" else fake_claude
        fake.keys_built.append(key)
        return fake.with_key(key)

    return build


@pytest.fixture
def make_client(
    tmp_path: Path,
    fake_claude: FakeClaude,
    fake_openai: FakeOpenAI,
    fake_http: FakeHttp,
    fake_for_key: Callable[[str, str], AiProvider],
) -> Iterator[Callable[..., TestClient]]:
    """Build a server on a fresh, migrated database. Pass env vars as keyword arguments."""
    clients: list[TestClient] = []

    def _make(**env: str) -> TestClient:
        # The job scheduler stays off unless a test turns it on (JOBS_ENABLED="true"): a
        # background tick mid-test would be a flaky test.
        # The first account needs the setup code (helpers.signup sends it); a test about the
        # first account can pass SETUP_TOKEN="" or its own ADMIN_EMAIL.
        settings = Settings.from_env(
            {
                "DATA_DIR": str(tmp_path / "data"),
                "JOBS_ENABLED": "false",
                "SETUP_TOKEN": SETUP_TOKEN,
                **env,
            }
        )
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        migrate(settings.database_url)
        ai = fake_openai if settings.selected_ai_provider == "openai" else fake_claude
        client = TestClient(create_app(settings, ai=ai, http=fake_http, ai_for_key=fake_for_key))
        client.__enter__()  # runs the app's lifespan
        clients.append(client)
        return client

    yield _make
    for client in clients:
        client.__exit__(None, None, None)


@pytest.fixture
def client(make_client: Callable[..., TestClient]) -> TestClient:
    return make_client()


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Session]:
    """A session on a fresh, migrated database, for testing helpers without HTTP."""
    url = f"sqlite:///{tmp_path / 'unit.sqlite'}"
    migrate(url)
    engine = make_engine(url)
    with make_sessionmaker(engine)() as session:
        yield session
    engine.dispose()


@pytest.fixture
def fake_tesla(fake_http):
    from fakes import FakeTesla

    return FakeTesla(fake_http)
