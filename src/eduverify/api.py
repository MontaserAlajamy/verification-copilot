"""FastAPI service. Reads replies, proposes next steps, and lets a person decide. It never sends email."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from . import __version__, seed, service
from .config import Settings
from .db import (
    Action,
    Case,
    CaseEvent,
    Institution,
    Message,
    ReplyAnalysis,
    create_schema,
    make_engine,
    make_sessionmaker,
)
from .llm import LLM, build_llm
from .reader import LABELS, EmailIn


class EmailBody(BaseModel):
    id: str | None = Field(default=None, max_length=120, description="Your id for this email (optional)")
    from_: str = Field(alias="from", min_length=3, max_length=200)
    to: str = Field(default="", max_length=200)
    subject: str = Field(default="", max_length=500)
    body: str = Field(default="", max_length=20000)
    received_at: str = Field(default="", max_length=40)
    attachments: list[str] = Field(default_factory=list, max_length=20)

    model_config = {"populate_by_name": True}

    def to_email(self) -> EmailIn:
        return EmailIn(self.from_, self.subject, self.body, self.received_at, self.to, list(self.attachments))


class BatchBody(BaseModel):
    emails: list[EmailBody] = Field(min_length=1, max_length=100)


class DecisionBody(BaseModel):
    decided_by: str = Field(min_length=1, max_length=120, description="The person deciding")
    body: str | None = Field(default=None, max_length=20000, description="Edited email body (approve only)")
    note: str = Field(default="", max_length=2000)


def _action_out(a: Action) -> dict[str, Any]:
    return {"id": a.id, "case_id": a.case_id, "message_id": a.message_id, "kind": a.kind, "payload": a.payload,
            "status": a.status, "created_at": a.created_at, "decided_by": a.decided_by, "decided_at": a.decided_at,
            "note": a.note}


def _case_out(c: Case) -> dict[str, Any]:
    return {"case_id": c.id, "holder_name_en": c.holder_name_en, "holder_name_ar": c.holder_name_ar,
            "institution_id": c.institution_id, "degree": c.degree, "major": c.major,
            "graduation_year": c.graduation_year, "certificate_number": c.certificate_number,
            "opened_at": c.opened_at, "status": c.status, "wait_until": c.wait_until}


def create_app(settings: Settings | None = None, llm: LLM | None = None) -> FastAPI:
    settings = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = make_engine(settings.database_url)
        await create_schema(engine)
        sessions = make_sessionmaker(engine)
        if settings.seed_on_start:
            async with sessions() as s:
                app.state.seeded = await seed.seed(s, settings.data_dir)
        app.state.sessions = sessions
        app.state.llm = llm
        try:
            yield
        finally:
            await engine.dispose()

    app = FastAPI(title="Education Verification Copilot", version=__version__, lifespan=lifespan)

    def get_llm(request: Request) -> LLM:
        if request.app.state.llm is None:
            try:
                request.app.state.llm = build_llm(settings.llm_provider, settings.llm_model, settings.openai_base_url)
            except Exception as e:  # missing key or model
                raise HTTPException(503, f"LLM not configured: {e}") from e
        return request.app.state.llm

    def today(override: str | None = None) -> date:
        raw = override or settings.today
        return date.fromisoformat(raw) if raw else datetime.now(UTC).date()

    @app.get("/healthz")
    async def healthz() -> dict:
        return {"status": "ok", "version": __version__}

    @app.get("/v1/meta")
    async def meta(request: Request) -> dict:
        async with request.app.state.sessions() as s:
            counts = {name: await s.scalar(select(func.count()).select_from(model)) for name, model in
                      (("institutions", Institution), ("cases", Case), ("messages", Message),
                       ("analyses", ReplyAnalysis), ("actions", Action))}
            pending = await s.scalar(select(func.count()).select_from(Action).where(Action.status == "pending"))
        return {"version": __version__, "provider": settings.llm_provider, "model": settings.llm_model,
                "labels": list(LABELS), "counts": counts, "pending_actions": pending,
                "sends_email": False, "rule": "the AI proposes; a person approves every send and every verification"}

    async def _ingest(request: Request, e: EmailBody) -> dict[str, Any]:
        llm_ = get_llm(request)
        async with request.app.state.sessions() as s:
            res = await service.ingest(s, llm_, e.to_email(), external_id=e.id, threshold=settings.match_threshold,
                                       polish_llm=llm_ if settings.polish_drafts else None)
        return res.__dict__

    @app.post("/v1/inbox")
    async def inbox(e: EmailBody, request: Request) -> dict:
        return await _ingest(request, e)

    @app.post("/v1/inbox/batch")
    async def inbox_batch(b: BatchBody, request: Request) -> dict:
        return {"results": [await _ingest(request, e) for e in b.emails]}

    @app.get("/v1/cases")
    async def cases(request: Request, status: str | None = None, limit: int = 200) -> list[dict]:
        async with request.app.state.sessions() as s:
            q = select(Case).order_by(Case.id).limit(max(1, min(limit, 1000)))
            if status:
                q = q.where(Case.status == status)
            return [_case_out(c) for c in (await s.scalars(q)).all()]

    @app.get("/v1/cases/{case_id}")
    async def case(case_id: str, request: Request) -> dict:
        async with request.app.state.sessions() as s:
            c = await s.get(Case, case_id)
            if c is None:
                raise HTTPException(404, "case not found")
            events = (await s.scalars(select(CaseEvent).where(CaseEvent.case_id == case_id)
                                      .order_by(CaseEvent.at, CaseEvent.id))).all()
            acts = (await s.scalars(select(Action).where(Action.case_id == case_id).order_by(Action.id))).all()
            return {**_case_out(c),
                    "timeline": [{"at": ev.at, "kind": ev.kind, "text": ev.text, "data": ev.data} for ev in events],
                    "actions": [_action_out(a) for a in acts]}

    @app.get("/v1/chase/due")
    async def chase_due(request: Request, on: str | None = None) -> dict:
        async with request.app.state.sessions() as s:
            return {"date": today(on).isoformat(), **await service.chase_due(s, today(on))}

    @app.post("/v1/chase/run")
    async def chase_run(request: Request, on: str | None = None) -> dict:
        async with request.app.state.sessions() as s:
            ids = await service.run_chase(s, today(on))
        return {"date": today(on).isoformat(), "created_action_ids": ids}

    @app.get("/v1/actions")
    async def actions(request: Request, status: Literal["pending", "approved", "rejected", "edited"] | None = None,
                      case_id: str | None = None) -> list[dict]:
        async with request.app.state.sessions() as s:
            q = select(Action).order_by(Action.id)
            if status:
                q = q.where(Action.status == status)
            if case_id:
                q = q.where(Action.case_id == case_id)
            return [_action_out(a) for a in (await s.scalars(q)).all()]

    async def _decide(request: Request, action_id: int, approve: bool, body: DecisionBody) -> dict:
        async with request.app.state.sessions() as s:
            try:
                act = await service.decide_action(s, action_id, approve, body.decided_by,
                                                  body.body if approve else None, body.note)
            except service.DecisionError as e:
                raise HTTPException(404 if str(e) == "not found" else 409, str(e)) from e
            return _action_out(act)

    @app.post("/v1/actions/{action_id}/approve")
    async def approve(action_id: int, body: DecisionBody, request: Request) -> dict:
        return await _decide(request, action_id, True, body)

    @app.post("/v1/actions/{action_id}/reject")
    async def reject(action_id: int, body: DecisionBody, request: Request) -> dict:
        return await _decide(request, action_id, False, body)

    return app


def app_factory() -> FastAPI:
    return create_app()
