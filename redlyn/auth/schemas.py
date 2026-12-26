"""Request and response bodies for /api/auth, /api/me and /api/devices."""

from __future__ import annotations

from typing import Annotated, Self

from pydantic import AfterValidator, Field, model_validator
from pydantic_core import PydanticCustomError

from ..core.schema import ApiModel, UtcTimestamp
from ..core.security import MAX_PASSWORD_LENGTH, password_problem


def normalize_email(value: str) -> str:
    """Trimmed and lowercased. 422 invalid_email if it can't be an address."""
    email = value.strip().lower()
    local, at, domain = email.partition("@")
    looks_right = (
        local
        and at
        and "." in domain.strip(".")
        and "@" not in domain
        and not any(ch.isspace() for ch in email)
        and len(email) <= 254
    )
    if not looks_right:
        raise PydanticCustomError("invalid_email", "Enter a valid email address.")
    return email


def check_new_password(value: str) -> str:
    """422 weak_password for a password too weak to set (core/security.password_problem)."""
    problem = password_problem(value)
    if problem:
        raise PydanticCustomError("weak_password", problem)
    return value


Email = Annotated[str, Field(max_length=320), AfterValidator(normalize_email)]
NewPassword = Annotated[
    str, Field(max_length=MAX_PASSWORD_LENGTH), AfterValidator(check_new_password)
]


class Credentials(ApiModel):
    email: Email
    password: str = Field(min_length=1, max_length=MAX_PASSWORD_LENGTH)
    device_name: str = Field(min_length=1, max_length=100)


class SignupRequest(Credentials):
    password: NewPassword
    # Only for the server's first account: the setup code (SETUP_TOKEN, or the one in the log).
    setup_token: str | None = Field(None, max_length=200)

    @model_validator(mode="after")
    def _not_the_email(self) -> Self:
        problem = password_problem(self.password, self.email)
        if problem:
            raise PydanticCustomError("weak_password", problem)
        return self


class LoginRequest(Credentials):
    pass


class UserOut(ApiModel):
    id: str
    email: str
    is_admin: bool


class SessionOut(ApiModel):
    user: UserOut
    token: str


class EntitlementsOut(ApiModel):
    cloud: bool
    ai: bool


class MeOut(ApiModel):
    user: UserOut
    entitlements: EntitlementsOut


class DeviceOut(ApiModel):
    id: str
    name: str
    created_at: UtcTimestamp
    last_seen_at: UtcTimestamp | None
    current: bool
