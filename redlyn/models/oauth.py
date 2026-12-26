"""OAuth 2.1 for the Claude connector at /mcp (dynamic client registration, PKCE, refresh tokens).

Codes and tokens are stored only as SHA-256 hashes, like device tokens.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from ..core.timestamps import utcnow
from .base import Base, IdMixin, UtcDateTime, enum_str, fk


class OAuthClient(Base):
    """A client registered through dynamic client registration (RFC 7591), e.g. Claude."""

    __tablename__ = "oauth_clients"

    client_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    client_secret_hash: Mapped[str | None] = mapped_column(String(64))  # null for public clients
    client_name: Mapped[str | None] = mapped_column(String(200))
    redirect_uris: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    grant_types: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    token_endpoint_auth_method: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow, nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(UtcDateTime)


class OAuthCode(Base):
    __tablename__ = "oauth_codes"
    __table_args__ = (Index("ix_oauth_codes_user_id", "user_id"),)

    code_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    client_id: Mapped[str] = mapped_column(
        String(64), fk("oauth_clients.client_id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[str] = mapped_column(
        String(36), fk("users.id", ondelete="CASCADE"), nullable=False
    )
    redirect_uri: Mapped[str] = mapped_column(String(2000), nullable=False)
    code_challenge: Mapped[str] = mapped_column(String(128), nullable=False)
    code_challenge_method: Mapped[str] = mapped_column(String(8), nullable=False)  # S256
    scope: Mapped[str | None] = mapped_column(String(500))
    resource: Mapped[str | None] = mapped_column(String(500))  # RFC 8707 audience, e.g. .../mcp
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(UtcDateTime)


class OAuthToken(IdMixin, Base):
    __tablename__ = "oauth_tokens"
    __table_args__ = (
        Index("ix_oauth_tokens_user_id", "user_id"),
        Index("ix_oauth_tokens_client_id", "client_id"),
        Index("ix_oauth_tokens_family_id", "family_id"),
    )

    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    kind: Mapped[str] = mapped_column(enum_str(8), nullable=False)  # access|refresh
    client_id: Mapped[str] = mapped_column(
        String(64), fk("oauth_clients.client_id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[str] = mapped_column(
        String(36), fk("users.id", ondelete="CASCADE"), nullable=False
    )
    scope: Mapped[str | None] = mapped_column(String(500))
    resource: Mapped[str | None] = mapped_column(String(500))
    # Every token from one authorization shares a family; reusing a spent refresh token
    # revokes the whole family (refresh token rotation, OAuth 2.1).
    family_id: Mapped[str] = mapped_column(String(36), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(UtcDateTime, nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    revoked_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
