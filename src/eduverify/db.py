"""Async SQLAlchemy 2 models. Postgres in production, SQLite in tests.

Institution  a university or school board we ask to verify a degree (synthetic in this repo)
Case         one verification: a holder, a degree, an institution, a status set by code
Request      an outbound email to the institution (the first request, reminders, follow-ups a person approved)
Message      an inbound email, stored as received (untrusted)
ReplyAnalysis what the reader made of a message: label, matched case, how it was matched, the next action
Action       a proposed next step (usually a drafted email). Only a person moves it out of `pending`.
CaseEvent    the case timeline
CaseOverlay  demo mode: one visitor's view of a shared case (status set by their own actions)
DemoVisitor  demo mode: a visitor's simulated "today"
Document     an uploaded certificate/transcript: where the file is, what the model read, what the checks found
CrmEvent     a CRM webhook (by its event_id, so a duplicate is a no-op) and how its processing went
CrmSuggestion a suggestion the Copilot posted to the CRM, so a staff decision there finds its Action

Demo isolation: rows a visitor creates carry `owner` (their X-Demo-Session). The seeded cases, institutions and
first requests have owner NULL and are shared read-only; each visitor sees them as changed by their own actions.
Outside demo mode `owner` is always NULL and nothing changes.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

from sqlalchemy import JSON, Boolean, Date, DateTime, Float, ForeignKey, Integer, String, Text, inspect, text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column
from sqlalchemy.types import TypeDecorator


def utcnow() -> datetime:
    return datetime.now(UTC)


class UTCDateTime(TypeDecorator):
    """Timezone-aware datetimes on every backend (SQLite drops the zone; we put UTC back on read)."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is not None and value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value

    def process_result_value(self, value, dialect):
        if value is not None and value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value


class Base(DeclarativeBase):
    pass


class Institution(Base):
    __tablename__ = "institutions"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name_en: Mapped[str] = mapped_column(String(300))
    name_ar: Mapped[str] = mapped_column(String(300), default="")
    aliases: Mapped[list] = mapped_column(JSON, default=list)
    country: Mapped[str] = mapped_column(String(80), default="")
    accredited: Mapped[bool] = mapped_column(Boolean, default=True)
    verification_email: Mapped[str] = mapped_column(String(200))
    alt_contact_email: Mapped[str | None] = mapped_column(String(200), nullable=True)
    typical_response_days: Mapped[int] = mapped_column(Integer, default=5)
    requires_consent_form: Mapped[bool] = mapped_column(Boolean, default=False)
    fee_aed: Mapped[float | None] = mapped_column(Float, nullable=True)


class Case(Base):
    __tablename__ = "cases"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)  # "EV-2026-0001"
    holder_name_en: Mapped[str] = mapped_column(String(200))
    holder_name_ar: Mapped[str] = mapped_column(String(200), default="")
    institution_id: Mapped[str] = mapped_column(ForeignKey("institutions.id"), index=True)
    degree: Mapped[str] = mapped_column(String(200), default="")
    major: Mapped[str] = mapped_column(String(200), default="")
    graduation_year: Mapped[int | None] = mapped_column(Integer, nullable=True)
    certificate_number: Mapped[str] = mapped_column(String(80), default="")
    opened_at: Mapped[date] = mapped_column(Date)
    # awaiting_reply | waiting_auto_reply | needs_documents | needs_consent | fee_pending | forwarded |
    # ready_for_signoff | review_denial | needs_person | verified | not_verified   (the last two: set by a person)
    status: Mapped[str] = mapped_column(String(32), default="awaiting_reply", index=True)
    wait_until: Mapped[date | None] = mapped_column(Date, nullable=True)


class Request(Base):
    __tablename__ = "requests"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    case_id: Mapped[str] = mapped_column(ForeignKey("cases.id"), index=True)
    kind: Mapped[str] = mapped_column(String(40), default="initial")  # initial | reminder_1 | reminder_2 | followup
    sent_at: Mapped[datetime] = mapped_column(UTCDateTime())
    to: Mapped[str] = mapped_column(String(200))
    subject: Mapped[str] = mapped_column(String(400))
    reference: Mapped[str] = mapped_column(String(64), default="")
    body: Mapped[str] = mapped_column(Text, default="")
    action_id: Mapped[int | None] = mapped_column(Integer, nullable=True)  # the approved Action it came from
    owner: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)  # demo visitor, else NULL


class Message(Base):
    __tablename__ = "messages"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    external_id: Mapped[str | None] = mapped_column(String(120), nullable=True, index=True)
    from_addr: Mapped[str] = mapped_column(String(200))
    to_addr: Mapped[str] = mapped_column(String(200), default="")
    subject: Mapped[str] = mapped_column(String(500), default="")
    body: Mapped[str] = mapped_column(Text, default="")
    received_at: Mapped[datetime] = mapped_column(UTCDateTime())
    attachments: Mapped[list] = mapped_column(JSON, default=list)
    case_id: Mapped[str | None] = mapped_column(ForeignKey("cases.id"), nullable=True, index=True)
    owner: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)  # demo visitor, else NULL


class ReplyAnalysis(Base):
    __tablename__ = "reply_analyses"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    message_id: Mapped[int] = mapped_column(ForeignKey("messages.id"), index=True)
    label: Mapped[str | None] = mapped_column(String(32), nullable=True)  # None = the reader failed
    case_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    match_method: Mapped[str] = mapped_column(String(32))
    confidence: Mapped[float] = mapped_column(Float, default=0.0)
    details: Mapped[dict] = mapped_column(JSON, default=dict)
    next_action: Mapped[str] = mapped_column(String(40))
    reason: Mapped[str] = mapped_column(Text, default="")
    model: Mapped[str] = mapped_column(String(120), default="")
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    latency_ms: Mapped[float] = mapped_column(Float, default=0.0)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    owner: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)  # demo visitor, else NULL


class Action(Base):
    """A proposed next step. Nothing in this codebase sends email: approving means a person takes it from here."""

    __tablename__ = "actions"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    case_id: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    message_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    kind: Mapped[str] = mapped_column(String(40))
    payload: Mapped[dict] = mapped_column(JSON, default=dict)  # reason, facts, and usually {"draft": {...}}
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)  # pending|approved|rejected|edited
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    decided_by: Mapped[str | None] = mapped_column(String(120), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    note: Mapped[str] = mapped_column(Text, default="")
    owner: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)  # demo visitor, else NULL


class CaseEvent(Base):
    __tablename__ = "case_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    case_id: Mapped[str] = mapped_column(String(32), index=True)
    at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    kind: Mapped[str] = mapped_column(String(40))  # opened | request_sent | reply | action_proposed | decision | ...
    text: Mapped[str] = mapped_column(Text, default="")
    data: Mapped[dict] = mapped_column(JSON, default=dict)
    owner: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)  # demo visitor, else NULL


class CaseOverlay(Base):
    """Demo mode: a visitor's own status for a shared, seeded case."""

    __tablename__ = "case_overlays"
    owner: Mapped[str] = mapped_column(String(64), primary_key=True)
    case_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    status: Mapped[str] = mapped_column(String(32))
    wait_until: Mapped[date | None] = mapped_column(Date, nullable=True)


class DemoVisitor(Base):
    """Demo mode: one visitor (X-Demo-Session) and their simulated date."""

    __tablename__ = "demo_visitors"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    today: Mapped[date] = mapped_column(Date)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)


class Document(Base):
    """A certificate or transcript filed on a case. `decision` is never "verified": only a person verifies."""

    __tablename__ = "documents"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    case_id: Mapped[str] = mapped_column(String(32), index=True)
    owner: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)  # demo visitor, else NULL
    filename: Mapped[str] = mapped_column(String(255), default="")
    mime: Mapped[str] = mapped_column(String(64), default="")
    size: Mapped[int] = mapped_column(Integer, default=0)
    storage_key: Mapped[str | None] = mapped_column(String(200), nullable=True)  # None: a sample (served from data/)
    sample_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    sha256: Mapped[str] = mapped_column(String(64), index=True)
    doc_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    extraction: Mapped[dict] = mapped_column(JSON, default=dict)
    checks: Mapped[dict] = mapped_column(JSON, default=dict)
    decision: Mapped[str] = mapped_column(String(32), default="needs_a_person")  # consistent_with_case|needs_a_person
    model: Mapped[str] = mapped_column(String(120), default="")
    input_tokens: Mapped[int] = mapped_column(Integer, default=0)
    output_tokens: Mapped[int] = mapped_column(Integer, default=0)
    latency_ms: Mapped[float] = mapped_column(Float, default=0.0)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)


class CrmEvent(Base):
    """One CRM webhook. status: queued | processing | done | failed (retried) | dead (gave up, see `error`)."""

    __tablename__ = "crm_events"
    event_id: Mapped[str] = mapped_column(String(120), primary_key=True)
    job_id: Mapped[str] = mapped_column(String(64))
    type: Mapped[str] = mapped_column(String(40))
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(16), default="queued", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str] = mapped_column(Text, default="")
    progress: Mapped[dict] = mapped_column(JSON, default=dict)  # steps already done (note posted, ...) for retries
    received_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)
    processed_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    latency_ms: Mapped[float] = mapped_column(Float, default=0.0)


class CrmSuggestion(Base):
    """A suggestion posted to the CRM. The decision comes back from a person in the CRM; nothing is sent here."""

    __tablename__ = "crm_suggestions"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # the suggestion_id the CRM knows
    event_id: Mapped[str] = mapped_column(String(120), index=True)
    crm_case_id: Mapped[str] = mapped_column(String(120))
    case_id: Mapped[str | None] = mapped_column(String(32), nullable=True)  # the Copilot's case (the reference)
    action_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    kind: Mapped[str] = mapped_column(String(40))
    status: Mapped[str] = mapped_column(String(16), default="pending")  # pending | approved | rejected | edited
    decided_by: Mapped[str | None] = mapped_column(String(120), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)


OWNED_TABLES = ("messages", "reply_analyses", "actions", "case_events", "requests")


def make_engine(url: str) -> AsyncEngine:
    return create_async_engine(url)


async def create_schema(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_add_owner_columns)


def _add_owner_columns(conn) -> None:
    """A database made by v0.1 lacks the `owner` column: add it (nullable, so old rows stay shared)."""
    insp = inspect(conn)
    for table in OWNED_TABLES:
        if "owner" not in {c["name"] for c in insp.get_columns(table)}:
            conn.execute(text(f"ALTER TABLE {table} ADD COLUMN owner VARCHAR(64)"))


def make_sessionmaker(engine: AsyncEngine) -> async_sessionmaker:
    return async_sessionmaker(engine, expire_on_commit=False)
