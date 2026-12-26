"""Password hashing (argon2) and opaque bearer tokens (stored only as SHA-256 hashes)."""

from __future__ import annotations

import hashlib
import secrets
from functools import cache

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

_hasher = PasswordHasher()


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except (VerificationError, InvalidHashError):
        return False


def password_needs_rehash(password_hash: str) -> bool:
    return _hasher.check_needs_rehash(password_hash)


def burn_password_check(password: str) -> None:
    """Spend the same time as a real check, so a missing account can't be told apart by timing."""
    verify_password(_dummy_hash(), password)


@cache
def _dummy_hash() -> str:
    return _hasher.hash(secrets.token_urlsafe(16))


# --- Password policy (422 weak_password) ------------------------------------------------------

MIN_PASSWORD_LENGTH = 8
MAX_PASSWORD_LENGTH = 1024

# The handful of passwords that top every breach list and still pass a length check.
_COMMON_PASSWORDS = frozenset(
    {
        "password", "password1", "password12", "password123", "passw0rd", "p@ssw0rd",
        "12345678", "123456789", "1234567890", "0123456789", "87654321", "11223344",
        "qwertyui", "qwertyuiop", "qwerty123", "qwer1234", "1qaz2wsx", "zaq12wsx", "asdfghjk",
        "asdf1234", "abc12345", "abcd1234", "abcdefgh", "iloveyou", "sunshine", "princess",
        "football", "baseball", "superman", "starwars", "whatever", "computer", "trustno1",
        "letmein1", "welcome1", "monkey123", "dragon123", "changeme", "redlyn123", "redlynapp",
    }
)  # fmt: skip


def password_problem(password: str, email: str | None = None) -> str | None:
    """Why a new password is too weak, in words safe to show, or None if it's fine.

    Kept short on purpose (NIST 800-63B): a minimum length, no single repeated character, not
    one of the most common passwords, and not the account's own email. Anything else goes.
    """
    if len(password) < MIN_PASSWORD_LENGTH:
        return f"Use at least {MIN_PASSWORD_LENGTH} characters for your password."
    folded = password.strip().casefold()
    if len(set(folded)) <= 1:
        return "Use more than one kind of character in your password."
    if folded in _COMMON_PASSWORDS:
        return "That password is too common. Choose another."
    if email:
        email = email.strip().casefold()
        if folded in (email, email.partition("@")[0]):
            return "Don't use your email address as your password."
    return None


def new_token() -> str:
    """A random bearer token: 32 bytes of entropy, URL-safe. Only its hash is ever stored."""
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    # Tokens are long and random, so a fast hash is safe here (no need for argon2).
    return hashlib.sha256(token.encode()).hexdigest()
