"""Bookkeeping for scheduled jobs and AI calls."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from ..core.timestamps import utcnow
from .base import Base, UtcDateTime, enum_str, fk


class JobRun(Base):
    """One run of a scheduled job. The unique key stops a restart from sending an email twice.

    run_key names the period, e.g. "2026-10-28" for the daily email or "2026-10" for month close,
    or what a booked run is for (the trip id of the drive a Tesla read follows).
    user_id is null for jobs that cover everyone at once.
    """

    __tablename__ = "job_runs"
    __table_args__ = (
        UniqueConstraint("job", "run_key", "user_id"),
        Index("ix_job_runs_user_id", "user_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job: Mapped[str] = mapped_column(String(64), nullable=False)
    run_key: Mapped[str] = mapped_column(String(64), nullable=False)
    user_id: Mapped[str | None] = mapped_column(String(36), fk("users.id", ondelete="CASCADE"))
    # scheduled (a booked run; started_at is when it's due) | running | ok | retry | failed
    status: Mapped[str] = mapped_column(enum_str(), default="running", nullable=False)
    started_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow, nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    detail: Mapped[str | None] = mapped_column(Text)


class AiRequest(Base):
    """One AI call, for spend tracking and debugging. Never stores the prompt itself."""

    __tablename__ = "ai_requests"
    __table_args__ = (Index("ix_ai_requests_user_created", "user_id", "created_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(
        String(36), fk("users.id", ondelete="CASCADE"), nullable=False
    )
    purpose: Mapped[str] = mapped_column(enum_str(), nullable=False)  # sort|manual|receipt
    provider: Mapped[str] = mapped_column(
        enum_str(), default="claude", server_default="claude", nullable=False
    )
    request_id: Mapped[str | None] = mapped_column(String(255))
    model: Mapped[str] = mapped_column(String(64), nullable=False)
    input_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    ok: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    error: Mapped[str | None] = mapped_column(Text)
    # the trip, car or fill-up it was for
    subject_id: Mapped[str | None] = mapped_column(String(36))
    created_at: Mapped[datetime] = mapped_column(UtcDateTime, default=utcnow, nullable=False)


class ServerAiKey(Base):
    """This server's own AI key, when an admin set it from the app (ai_settings/server_key.py).

    One row at most (id 1). With a key here, the server uses it ahead of the settings file's
    ANTHROPIC_API_KEY / OPENAI_API_KEY. The key is sealed with AI_KEY_SECRET and never comes back
    out. checked_at / check_ok: the newest check the admin asked for, of whichever key is in use
    then (the row can hold a check and no key, when the key is the settings file's).
    """

    __tablename__ = "server_ai_key"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    provider: Mapped[str | None] = mapped_column(enum_str(8))  # claude|openai
    key_ciphertext: Mapped[str | None] = mapped_column(Text)
    added_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    added_by: Mapped[str | None] = mapped_column(String(36), fk("users.id", ondelete="SET NULL"))
    checked_at: Mapped[datetime | None] = mapped_column(UtcDateTime)
    check_ok: Mapped[bool | None] = mapped_column(Boolean)
