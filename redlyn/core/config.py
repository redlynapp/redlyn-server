"""Server settings. They come only from environment variables (see server/.env.example)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from cryptography.fernet import Fernet

Mode = Literal["selfhost", "cloud"]
Provider = Literal["claude", "openai"]

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off", ""}


class ConfigError(ValueError):
    """An environment variable has a value the server can't use."""


@dataclass(frozen=True)
class Settings:
    public_url: str
    mode: Mode
    signups_allowed: bool
    data_dir: Path
    anthropic_api_key: str | None = None
    ai_provider: Literal["claude", "openai", "auto"] = "auto"
    openai_api_key: str | None = None
    ai_fast_model: str | None = None
    ai_smart_model: str | None = None
    # Reserved for the per-user ChatGPT plan integration; never enables inference yet.
    chatgpt_plan_enabled: bool = False
    resend_api_key: str | None = None
    email_from: str | None = None
    # A server-wide key for POST /api/ingest/fuel, from before named assistants (Settings →
    # Connections). Retire it once the assistant posting with it has its own key.
    receipt_ingest_key: str | None = None
    # The scheduled jobs (daily email, recall check, reminders, month close, cleanup).
    # Off only for a second copy of the server, and in tests.
    jobs_enabled: bool = True
    # The app's numeric Apple ID from App Store Connect. Needed to verify production App Store
    # purchases and notifications; sandbox (TestFlight) ones work without it.
    apple_app_id: int | None = None
    # The first account (the admin) needs one of these, so a stranger who finds a fresh server
    # can't make it theirs. ADMIN_EMAIL: only that email can make the first account (from the
    # app). SETUP_TOKEN: the first signup must carry it as `setupToken`. Neither set: the
    # server makes a setup code at startup and prints it to its log.
    admin_email: str | None = None
    setup_token: str | None = None
    # Accounts that server-wide key may post receipts into. None: the server's admins only.
    receipt_ingest_accounts: frozenset[str] | None = None
    # A Fernet key that encrypts people's own AI keys at rest (Settings → AI). Without it the
    # "your own key" choice isn't offered on this server.
    ai_key_secret: str | None = None
    # Connector redirect URIs allowed besides Claude's own (and loopback ones for Claude Code).
    oauth_redirect_uris: tuple[str, ...] = ()
    # Accounts whose sandbox (TestFlight, App Review) purchases count on Redlyn Cloud; "*" is
    # everyone (a staging server). Sandbox purchases cost nothing, so by default they don't.
    storekit_sandbox_accounts: frozenset[str] = frozenset()
    # How much one account may upload, in MB. None: no limit (the default when self-hosted).
    user_storage_mb: int | None = None
    # Bulk imports are rules-only until the operator sets a budget and current fast-tier prices.
    import_ai_cost_cap_micros: int = 0
    # All of one account's imports together in a calendar month (UTC). None: the per-import cap.
    import_ai_monthly_cap_micros: int | None = None
    import_ai_input_usd_per_mtok: Decimal = Decimal(0)
    import_ai_output_usd_per_mtok: Decimal = Decimal(0)
    # Scanning a stack of gas receipts (POST /api/fuel/scans): AI reads each photo with the smart
    # tier. Off until the operator sets that model's current prices; then each stack and each
    # account's month are capped (worst case set aside before every read).
    receipt_ai_batch_cap_micros: int = 5_000_000
    receipt_ai_monthly_cap_micros: int = 20_000_000
    receipt_ai_input_usd_per_mtok: Decimal = Decimal(0)
    receipt_ai_output_usd_per_mtok: Decimal = Decimal(0)
    apns_key_p8: str | None = None
    apns_key_id: str | None = None
    apns_team_id: str | None = None

    tesla_client_id: str | None = None
    tesla_client_secret: str | None = None
    tesla_token_key: str | None = None
    # None: PUBLIC_URL + /api/tesla/callback (see tesla_callback_url).
    tesla_redirect_uri: str | None = None
    tesla_daily_call_limit: int = 20
    tesla_daily_budget_cents: int = 5

    def __post_init__(self) -> None:
        if self.ai_key_secret:
            try:
                Fernet(self.ai_key_secret.encode("ascii"))
            except (ValueError, UnicodeError):
                raise ConfigError("AI_KEY_SECRET must be a Fernet key.") from None
        if self.tesla_enabled:
            try:
                Fernet((self.tesla_token_key or "").encode("ascii"))
            except (ValueError, UnicodeError):
                raise ConfigError(
                    "TESLA_TOKEN_KEY must be a Fernet key when Tesla is enabled."
                ) from None
            redirect = urlsplit(self.tesla_callback_url)
            local = redirect.scheme == "http" and redirect.hostname in (
                "localhost",
                "127.0.0.1",
                "::1",
            )
            if (
                not redirect.hostname
                or (redirect.scheme != "https" and not local)
                or redirect.username
                or redirect.password
                or redirect.fragment
                or redirect.query
            ):
                raise ConfigError(
                    "TESLA_REDIRECT_URI must be an HTTPS callback URL (or loopback HTTP)."
                )
        if self.tesla_daily_call_limit < 0 or self.tesla_daily_budget_cents < 0:
            raise ConfigError("Tesla daily limits must be nonnegative whole numbers.")

    @property
    def import_ai_month_cap(self) -> int:
        """One account's AI spend on imports per calendar month, however many files it uploads."""
        if self.import_ai_monthly_cap_micros is None:
            return self.import_ai_cost_cap_micros
        return self.import_ai_monthly_cap_micros

    @property
    def tesla_enabled(self) -> bool:
        return bool(self.tesla_client_id and self.tesla_client_secret)

    @property
    def tesla_callback_url(self) -> str:
        """Where Tesla sends the browser back: TESLA_REDIRECT_URI, else this server's own
        callback. It must match a redirect registered for the Tesla developer app."""
        return self.tesla_redirect_uri or f"{self.public_url}/api/tesla/callback"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if env is None else env
        mode = env.get("REDLYN_MODE", "selfhost").strip().lower()
        if mode not in ("selfhost", "cloud"):
            raise ConfigError(f"REDLYN_MODE must be selfhost or cloud, not {mode!r}.")
        provider = env.get("AI_PROVIDER", "auto").strip().lower()
        if provider not in ("claude", "openai", "auto"):
            raise ConfigError(f"AI_PROVIDER must be claude, openai or auto, not {provider!r}.")
        return cls(
            public_url=env.get("PUBLIC_URL", "http://localhost:8080").strip().rstrip("/"),
            mode=mode,  # type: ignore[arg-type]  # checked above
            signups_allowed=_parse_bool("SIGNUPS_ALLOWED", env.get("SIGNUPS_ALLOWED", "false")),
            data_dir=Path(env.get("DATA_DIR", "/data")),
            anthropic_api_key=_optional(env.get("ANTHROPIC_API_KEY")),
            ai_provider=provider,  # type: ignore[arg-type]  # checked above
            openai_api_key=_optional(env.get("OPENAI_API_KEY")),
            ai_fast_model=_optional(env.get("AI_FAST_MODEL")),
            ai_smart_model=_optional(env.get("AI_SMART_MODEL")),
            chatgpt_plan_enabled=_parse_bool(
                "CHATGPT_PLAN_ENABLED", env.get("CHATGPT_PLAN_ENABLED", "false")
            ),
            resend_api_key=_optional(env.get("RESEND_API_KEY")),
            email_from=_optional(env.get("EMAIL_FROM")),
            receipt_ingest_key=_optional(env.get("RECEIPT_INGEST_KEY")),
            jobs_enabled=_parse_bool("JOBS_ENABLED", env.get("JOBS_ENABLED", "true")),
            apple_app_id=_optional_int("APPLE_APP_ID", env.get("APPLE_APP_ID")),
            admin_email=_optional_email(env.get("ADMIN_EMAIL")),
            setup_token=_optional(env.get("SETUP_TOKEN")),
            receipt_ingest_accounts=_email_set(env.get("RECEIPT_INGEST_ACCOUNTS")),
            ai_key_secret=_optional(env.get("AI_KEY_SECRET")),
            oauth_redirect_uris=tuple(_list(env.get("OAUTH_REDIRECT_URIS"))),
            storekit_sandbox_accounts=_email_set(env.get("STOREKIT_SANDBOX_ACCOUNTS"))
            or frozenset(),
            user_storage_mb=_storage_mb(env.get("USER_STORAGE_MB"), mode),
            import_ai_cost_cap_micros=int(
                _nonnegative_decimal(env, "IMPORT_AI_COST_CAP_USD") * 1_000_000
            ),
            import_ai_monthly_cap_micros=(
                int(_nonnegative_decimal(env, "IMPORT_AI_MONTHLY_CAP_USD") * 1_000_000)
                if _optional(env.get("IMPORT_AI_MONTHLY_CAP_USD"))
                else None
            ),
            import_ai_input_usd_per_mtok=_nonnegative_decimal(env, "IMPORT_AI_INPUT_USD_PER_MTOK"),
            import_ai_output_usd_per_mtok=_nonnegative_decimal(
                env, "IMPORT_AI_OUTPUT_USD_PER_MTOK"
            ),
            receipt_ai_batch_cap_micros=_usd_micros(env, "RECEIPT_AI_BATCH_CAP_USD", "5"),
            receipt_ai_monthly_cap_micros=_usd_micros(env, "RECEIPT_AI_MONTHLY_CAP_USD", "20"),
            receipt_ai_input_usd_per_mtok=_price(env, "RECEIPT_AI_INPUT_USD_PER_MTOK"),
            receipt_ai_output_usd_per_mtok=_price(env, "RECEIPT_AI_OUTPUT_USD_PER_MTOK"),
            apns_key_p8=_optional(env.get("APNS_KEY_P8")),
            apns_key_id=_optional(env.get("APNS_KEY_ID")),
            apns_team_id=_optional(env.get("APNS_TEAM_ID")),
            tesla_client_id=_optional(env.get("TESLA_CLIENT_ID")),
            tesla_client_secret=_optional(env.get("TESLA_CLIENT_SECRET")),
            tesla_token_key=_optional(env.get("TESLA_TOKEN_KEY")),
            tesla_redirect_uri=_optional(env.get("TESLA_REDIRECT_URI")),
            tesla_daily_call_limit=_optional_int(
                "TESLA_DAILY_CALL_LIMIT", env.get("TESLA_DAILY_CALL_LIMIT", "20")
            )
            or 0,
            tesla_daily_budget_cents=_optional_int(
                "TESLA_DAILY_BUDGET_CENTS", env.get("TESLA_DAILY_BUDGET_CENTS", "5")
            )
            or 0,
        )

    @property
    def selected_ai_provider(self) -> Provider | None:
        """An explicit selection requires its own key; auto prefers Claude."""
        if self.ai_provider in ("claude", "auto") and self.anthropic_api_key:
            return "claude"
        if self.ai_provider in ("openai", "auto") and self.openai_api_key:
            return "openai"
        return None

    @property
    def database_path(self) -> Path:
        return self.data_dir / "redlyn.sqlite"

    @property
    def database_url(self) -> str:
        return f"sqlite:///{self.database_path}"

    @property
    def files_dir(self) -> Path:
        """Where uploaded documents (photos, PDFs) are stored."""
        return self.data_dir / "files"


def _parse_bool(name: str, raw: str) -> bool:
    value = raw.strip().lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    raise ConfigError(f"{name} must be true or false, not {raw!r}.")


def _optional_int(name: str, raw: str | None) -> int | None:
    value = _optional(raw)
    if value is None:
        return None
    if not (value.isascii() and value.isdigit()):
        raise ConfigError(f"{name} must be a whole number, not {raw!r}.")
    return int(value)


def _list(raw: str | None) -> list[str]:
    return [item.strip() for item in (raw or "").split(",") if item.strip()]


def _optional_email(raw: str | None) -> str | None:
    value = _optional(raw)
    return value.lower() if value else None


def _email_set(raw: str | None) -> frozenset[str] | None:
    items = _list(raw)
    return frozenset(item.lower() for item in items) if items else None


# Redlyn Cloud's default per-account storage. A self-hosted server has none unless it's set.
CLOUD_STORAGE_MB = 2048


def _storage_mb(raw: str | None, mode: str) -> int | None:
    value = _optional(raw)
    if value is None:
        return CLOUD_STORAGE_MB if mode == "cloud" else None
    if value.lower() in ("0", "none", "unlimited"):
        return None
    return _optional_int("USER_STORAGE_MB", value)


def _optional(raw: str | None) -> str | None:
    value = (raw or "").strip()
    return value or None


def _nonnegative_decimal(env: Mapping[str, str], name: str) -> Decimal:
    try:
        value = Decimal(env.get(name, "0"))
    except InvalidOperation:
        raise ConfigError(f"{name} must be a finite, nonnegative number.") from None
    if not value.is_finite() or value < 0 or value > 1_000_000:
        raise ConfigError(f"{name} must be between 0 and 1000000.")
    return value


def _usd_micros(env: Mapping[str, str], name: str, default: str) -> int:
    """A dollar amount in millionths; blank means the default."""
    text = (env.get(name) or "").strip() or default
    return int(_nonnegative_decimal({name: text}, name) * 1_000_000)


def _price(env: Mapping[str, str], name: str) -> Decimal:
    """A price in USD per million tokens; blank means not set (0)."""
    return _nonnegative_decimal({name: (env.get(name) or "").strip() or "0"}, name)
