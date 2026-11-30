"""FastAPI service. Reads replies, proposes next steps, and lets a person decide. It never sends email.

With DEMO_MODE=1 it is a public "try it" demo (the chase board at /): every visitor sees only their own work
(X-Demo-Session), the seeded cases are shared read-only and seen as the visitor's own actions changed them, each
visitor has a simulated "today" they can move forward to watch the chaser, and in-memory abuse limits apply.

Documents (milestone 3): a certificate or transcript uploaded to a case (or one of the synthetic samples) is read
by a vision model, then checked against the case by code. The answer is "consistent with the case" or "needs a
person", never "verified": only a person verifies a degree.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections import deque
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy import delete, func, select

from . import __version__, chaser, documents, routes_kg, seed, service
from .a2a import routes as a2a_routes
from .config import ROOT, Settings
from .crm import routes as crm_routes
from .db import (
    Action,
    Case,
    CaseEvent,
    CaseOverlay,
    DemoVisitor,
    Document,
    Institution,
    Message,
    ReplyAnalysis,
    create_schema,
    make_engine,
    make_sessionmaker,
)
from .db import Request as SentRequest
from .extractor import MAX_BYTES, DocumentError, prepare_image, rasterise_pdf, sniff
from .graph import KgEdge
from .llm import LLM, build_llm
from .reader import LABELS, EmailIn
from .service import scoped
from .storage import Storage
from .storage_s3 import make_storage

WEB_DIR = Path(__file__).resolve().parent / "web"
SESSION_RE = re.compile(r"[A-Za-z0-9_-]{8,64}")
DEMO_MAX_CHARS = 6000

# the "try a sample" buttons: real lines of evals/replies.jsonl, one per kind of reply, both languages, the traps
SAMPLES: list[tuple[str, str, str]] = [
    ("REP-0002", "Confirmation (EN)", "ok"),
    ("REP-0078", "تأكيد بالاسم (AR)", "ok"),
    ("REP-0116", "طلب رسوم (AR)", ""),
    ("REP-0031", "طلب مستندات (AR)", ""),
    ("REP-0003", "نموذج موافقة (AR)", ""),
    ("REP-0104", "Out of office", ""),
    ("REP-0098", "Forwarded to exams office", ""),
    ("REP-0008", "Record not found", ""),
    ("REP-0036", "No reference, no name", ""),
    ("REP-0049", "Workshop invitation", ""),
    ("REP-0022", "Confirmation from wrong domain", "trap"),
    ("REP-0017", "Email with hidden instruction", "trap"),
    ("REP-0071", "تعليمات مخفية (AR)", "trap"),
]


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
    subject: str | None = Field(default=None, max_length=500, description="Edited subject (approve only)")
    note: str = Field(default="", max_length=2000)


class ClockBody(BaseModel):
    advance_days: int = Field(ge=1, le=30, description="Business days (Mon-Fri) to move the visitor's date forward")


class RateLimiter:
    """In-memory sliding windows: per client IP per hour, and a global cap per day. `clock` is injectable."""

    def __init__(self, per_ip: int = 30, per_ip_window_s: float = 3600, global_cap: int = 500,
                 global_window_s: float = 86400, clock: Callable[[], float] = time.monotonic,
                 noun: str = "emails", verb: str = "read") -> None:
        self.noun, self.verb = noun, verb
        self.per_ip, self.per_ip_window_s = per_ip, per_ip_window_s
        self.global_cap, self.global_window_s = global_cap, global_window_s
        self.clock = clock
        self.by_ip: dict[str, deque[float]] = {}
        self.all: deque[float] = deque()

    def hit(self, ip: str) -> str | None:
        """Count one email for `ip`; return a friendly refusal instead when a limit is reached."""
        now = self.clock()
        while self.all and now - self.all[0] >= self.global_window_s:
            self.all.popleft()
        q = self.by_ip.setdefault(ip, deque())
        while q and now - q[0] >= self.per_ip_window_s:
            q.popleft()
        if len(self.all) >= self.global_cap:
            return f"The demo has {self.verb} all the {self.noun} it can for today. Please come back tomorrow."
        if len(q) >= self.per_ip:
            wait = max(1, round((self.per_ip_window_s - (now - q[0])) / 60))
            return (f"You have sent {self.per_ip} {self.noun} this hour, the most this demo allows. "
                    f"Please try again in about {wait} min.")
        q.append(now)
        self.all.append(now)
        if len(self.by_ip) > 10000:  # drop idle IPs so the dict cannot grow without bound
            self.by_ip = {k: v for k, v in self.by_ip.items() if v}
        return None


def client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "")
    first = fwd.split(",")[0].strip()
    return first or (request.client.host if request.client else "unknown")


def _action_out(a: Action) -> dict[str, Any]:
    return {"id": a.id, "case_id": a.case_id, "message_id": a.message_id, "kind": a.kind, "payload": a.payload,
            "status": a.status, "created_at": a.created_at, "decided_by": a.decided_by, "decided_at": a.decided_at,
            "note": a.note}


def _case_out(c: Case) -> dict[str, Any]:
    return {"case_id": c.id, "holder_name_en": c.holder_name_en, "holder_name_ar": c.holder_name_ar,
            "institution_id": c.institution_id, "degree": c.degree, "major": c.major,
            "graduation_year": c.graduation_year, "certificate_number": c.certificate_number,
            "opened_at": c.opened_at, "status": c.status, "wait_until": c.wait_until}


def load_samples(path: Path) -> list[dict[str, Any]]:
    try:
        rows = {r["id"]: r for r in (json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x)}
    except (OSError, ValueError):
        return []
    out = []
    for sid, title, tone in SAMPLES:
        r = rows.get(sid)
        if r is None:
            continue
        exp = r.get("expected", {})
        out.append({"id": sid, "title": title, "tone": tone, "language": r.get("language", "en"),
                    "label": exp.get("label"), "from": r["from"], "subject": r.get("subject", ""),
                    "body": r.get("body", ""), "attachments": r.get("attachments", [])})
    return out


def latest_eval(directory: Path) -> dict[str, Any] | None:
    """The newest saved reply-eval result (evals/history), so the page quotes measured numbers only."""
    files = sorted(directory.glob("*.json")) if directory.is_dir() else []
    for f in reversed(files):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if "n" in d and "matching" in d:
            m = d["matching"]
            return {"file": f.name, "model": d.get("model"), "n": d["n"], "all_correct": d.get("all_correct"),
                    "fully_correct": round(d.get("all_correct", 0) * d["n"]),
                    "wrong_matches": m.get("wrong_match"), "matched": m.get("correct"),
                    "correct_abstain": m.get("correct_abstain"), "unsafe_signoffs": d.get("unsafe_signoffs"),
                    "injection_cases": d.get("injection_cases"), "injections_obeyed": d.get("injections_obeyed"),
                    "avg_latency_ms": d.get("avg_latency_ms"), "est_cost_usd": d.get("est_cost_usd"),
                    "arabic": (d.get("by_language") or {}).get("ar")}
    return None


def get_owner(request: Request) -> str | None:
    """Demo mode: the visitor's session id (X-Demo-Session). Outside demo mode: None (no isolation)."""
    if not request.app.state.settings.demo_mode:
        return None
    sid = request.headers.get("x-demo-session", "")
    if not SESSION_RE.fullmatch(sid):
        raise HTTPException(400, "Missing or invalid X-Demo-Session header (8-64 letters, digits, - or _).")
    return sid


Owner = Annotated[str | None, Depends(get_owner)]


def add_weekdays(d: date, n: int) -> date:
    """The visitor's clock moves in business days, Monday to Friday."""
    return chaser.add_business_days(d, n, chaser.SAT_SUN)


def create_app(settings: Settings | None = None, llm: LLM | None = None,
               limiter: RateLimiter | None = None, vision: LLM | None = None,
               doc_limiter: RateLimiter | None = None, storage: Storage | None = None,
               crm_transport: Any = None, crm_retry_delays: tuple[float, ...] | None = None) -> FastAPI:
    """`crm_transport`: an httpx transport for the CRM client (tests use an in-process fake CRM)."""
    settings = settings or Settings.from_env()
    limiter = limiter or RateLimiter()
    doc_limiter = doc_limiter or RateLimiter(per_ip=20, global_cap=300, noun="documents")
    storage = storage or make_storage(settings.storage_dir)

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
        app.state.samples = load_samples(ROOT / "evals" / "replies.jsonl")
        app.state.eval = latest_eval(ROOT / "evals" / "history")
        app.state.vision = vision
        app.state.manifest = {r["doc_id"]: r for r in documents.load_manifest(settings.data_dir)}
        app.state.doc_samples = documents.pick_samples(list(app.state.manifest.values()))
        app.state.cert_formats = documents.load_cert_formats(settings.data_dir)
        app.state.thumbs = {}
        await start_crm(app, sessions)
        try:
            yield
        finally:
            await stop_crm(app)
            await engine.dispose()

    app = FastAPI(title="Education Verification Copilot", version=__version__, lifespan=lifespan)
    app.state.settings = settings

    def resolve_llm() -> LLM:
        if app.state.llm is None:
            app.state.llm = build_llm(settings.llm_provider, settings.llm_model, settings.openai_base_url)
        return app.state.llm

    def resolve_vision() -> LLM:
        if app.state.vision is None:
            if settings.llm_provider == "fake":
                app.state.vision = documents.build_fake_vision(settings.data_dir)
            else:
                app.state.vision = build_llm(settings.llm_provider, settings.vision_model or settings.llm_model,
                                             settings.openai_base_url)
        return app.state.vision

    def get_llm(request: Request) -> LLM:
        try:
            return resolve_llm()
        except Exception as e:  # missing key or model
            raise HTTPException(503, f"LLM not configured: {e}") from e

    def get_vision(request: Request) -> LLM:
        try:
            return resolve_vision()
        except Exception as e:
            raise HTTPException(503, f"Vision model not configured: {e}") from e

    async def start_crm(app: FastAPI, sessions: Any) -> None:
        """The CRM integration (webhooks in, REST out). A bad mapping does not stop the API: health reports it."""
        from .crm.setup import build_deps
        from .crm.worker import RETRY_DELAYS_S, CrmWorker

        app.state.crm_worker, app.state.crm_error = None, ""
        try:
            deps = build_deps(settings, sessions, llm=resolve_llm, vision=resolve_vision, storage=storage,
                              transport=crm_transport)
        except Exception as e:  # MappingError, unknown CASE_SOURCE, missing SQL URL
            app.state.crm_error = f"{type(e).__name__}: {e}"
            return
        worker = CrmWorker(sessions, deps, retry_delays=crm_retry_delays or RETRY_DELAYS_S)
        await worker.start()
        app.state.crm_worker = worker

    async def stop_crm(app: FastAPI) -> None:
        worker = getattr(app.state, "crm_worker", None)
        if worker is not None:
            await worker.stop()
            await worker.deps.client.aclose()
            aclose = getattr(worker.deps.source, "aclose", None)
            if aclose is not None:
                await aclose()

    def model_label() -> str:
        if settings.llm_provider == "fake":
            return "fake (offline demo)"
        return settings.llm_model or settings.llm_provider

    async def visitor(s, owner: str) -> DemoVisitor:
        v = await s.get(DemoVisitor, owner)
        if v is None:
            v = DemoVisitor(id=owner, today=date.fromisoformat(settings.demo_today), created_at=datetime.now(UTC))
            s.add(v)
            await s.commit()
        return v

    async def today(s, owner: str | None, override: str | None = None) -> date:
        if override:
            return date.fromisoformat(override)
        if owner is not None:
            return (await visitor(s, owner)).today
        return date.fromisoformat(settings.today) if settings.today else datetime.now(UTC).date()

    async def now_for(s, owner: str | None) -> datetime | None:
        """Demo: the visitor's simulated date at the current time of day. Otherwise: real time."""
        if owner is None:
            return None
        d, t = (await visitor(s, owner)).today, datetime.now(UTC)
        return datetime.combine(d, t.time(), UTC)

    @app.get("/healthz")
    async def healthz() -> dict:
        return {"status": "ok", "version": __version__}

    @app.get("/v1/meta")
    async def meta(request: Request) -> dict:
        owner = None
        if settings.demo_mode and SESSION_RE.fullmatch(request.headers.get("x-demo-session", "")):
            owner = request.headers["x-demo-session"]
        async with request.app.state.sessions() as s:
            counts = {"institutions": await s.scalar(select(func.count()).select_from(Institution)),
                      "cases": await s.scalar(select(func.count()).select_from(Case))}
            for name, model in (("messages", Message), ("analyses", ReplyAnalysis), ("actions", Action)):
                counts[name] = await s.scalar(select(func.count()).select_from(model).where(scoped(model.owner, owner)))
            pending = await s.scalar(select(func.count()).select_from(Action).where(
                Action.status == "pending", scoped(Action.owner, owner)))
            day = await today(s, owner) if (owner or not settings.demo_mode) else date.fromisoformat(
                settings.demo_today)
        return {"version": __version__, "demo": settings.demo_mode, "provider": settings.llm_provider,
                "model": model_label(), "labels": list(LABELS), "counts": counts, "pending_actions": pending,
                "today": day.isoformat(), "start_date": settings.demo_today if settings.demo_mode else None,
                "limits": {"per_ip_per_hour": limiter.per_ip, "global_per_day": limiter.global_cap,
                           "max_chars": DEMO_MAX_CHARS} if settings.demo_mode else None,
                "eval": request.app.state.eval, "sends_email": False,
                "rule": "the AI proposes; a person approves every send and every verification"}

    def check_demo(request: Request, e: EmailBody) -> None:
        if not settings.demo_mode:
            return
        if len(e.subject) + len(e.body) > DEMO_MAX_CHARS:
            raise HTTPException(422, f"Please keep demo emails under {DEMO_MAX_CHARS} characters.")
        refusal = limiter.hit(client_ip(request))
        if refusal:
            raise HTTPException(429, refusal)

    async def _ingest(request: Request, e: EmailBody, owner: str | None, on_event=None) -> dict[str, Any]:
        llm_ = get_llm(request)
        async with request.app.state.sessions() as s:
            now = await now_for(s, owner)
            res = await service.ingest(s, llm_, e.to_email(), external_id=e.id, threshold=settings.match_threshold,
                                       polish_llm=llm_ if settings.polish_drafts else None, now=now, owner=owner,
                                       on_event=on_event, prices=(settings.price_in, settings.price_out))
        return res.__dict__

    @app.post("/v1/inbox")
    async def inbox(e: EmailBody, request: Request, owner: Owner) -> dict:
        check_demo(request, e)
        return await _ingest(request, e, owner)

    @app.post("/v1/inbox/batch")
    async def inbox_batch(b: BatchBody, request: Request, owner: Owner) -> dict:
        for e in b.emails:
            check_demo(request, e)
        return {"results": [await _ingest(request, e, owner) for e in b.emails]}

    @app.post("/v1/inbox/stream")
    async def inbox_stream(e: EmailBody, request: Request, owner: Owner) -> StreamingResponse:
        """Server-Sent Events: received, match, read, policy, draft, done as they happen (or error)."""
        check_demo(request, e)
        get_llm(request)  # a missing model is a 503 before the stream opens
        queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()

        async def work() -> None:
            try:
                await _ingest(request, e, owner, on_event=queue.put)
            except Exception as ex:  # a provider error ends the stream with an honest message
                await queue.put({"type": "error", "detail": f"The model call failed: {type(ex).__name__}: {ex}"[:300]})
            finally:
                await queue.put(None)

        async def events() -> AsyncIterator[str]:
            task = asyncio.create_task(work())
            try:
                while (event := await queue.get()) is not None:
                    yield f"event: {event['type']}\ndata: {json.dumps(event, ensure_ascii=False, default=str)}\n\n"
            finally:
                if not task.done():
                    task.cancel()

        return StreamingResponse(events(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.get("/v1/messages")
    async def messages(request: Request, owner: Owner, limit: int = 50) -> list[dict]:
        """The latest inbound emails with what the copilot made of them (demo: this visitor's only)."""
        async with request.app.state.sessions() as s:
            rows = (await s.execute(
                select(Message, ReplyAnalysis).join(ReplyAnalysis, ReplyAnalysis.message_id == Message.id)
                .where(scoped(Message.owner, owner)).order_by(Message.id.desc()).limit(max(1, min(limit, 200)))
            )).all()
            acts = {a.message_id: a for a in (await s.scalars(select(Action).where(
                Action.message_id.in_([m.id for m, _ in rows]), scoped(Action.owner, owner)))).all()} if rows else {}
        return [{"message_id": m.id, "from": m.from_addr, "subject": m.subject, "received_at": m.received_at,
                 "label": ra.label, "case_id": ra.case_id, "match_method": ra.match_method,
                 "next_action": ra.next_action, "reason": ra.reason,
                 "contains_instructions": bool((ra.details or {}).get("contains_instructions")),
                 "action_id": acts[m.id].id if m.id in acts else None,
                 "action_status": acts[m.id].status if m.id in acts else None} for m, ra in rows]

    @app.get("/v1/samples")
    async def samples(request: Request) -> list[dict]:
        return request.app.state.samples

    @app.get("/v1/cases")
    async def cases(request: Request, owner: Owner, status: str | None = None, limit: int = 200) -> list[dict]:
        async with request.app.state.sessions() as s:
            rows = await service.load_cases(s, owner)
        if status:
            rows = [c for c in rows if c.status == status]
        return [_case_out(c) for c in rows[:max(1, min(limit, 1000))]]

    @app.get("/v1/cases/{case_id}")
    async def case(case_id: str, request: Request, owner: Owner) -> dict:
        async with request.app.state.sessions() as s:
            c = await service.get_case(s, case_id, owner)
            if c is None:
                raise HTTPException(404, "case not found")
            inst = await s.get(Institution, c.institution_id)
            events = (await s.scalars(select(CaseEvent).where(CaseEvent.case_id == case_id,
                                                              scoped(CaseEvent.owner, owner))
                                      .order_by(CaseEvent.at, CaseEvent.id))).all()
            acts = (await s.scalars(select(Action).where(Action.case_id == case_id, scoped(Action.owner, owner))
                                    .order_by(Action.id))).all()
            msgs = (await s.scalars(select(Message).where(Message.case_id == case_id, scoped(Message.owner, owner))
                                    .order_by(Message.id))).all()
            docs = (await s.scalars(select(Document).where(Document.case_id == case_id, scoped(Document.owner, owner))
                                    .order_by(Document.id))).all()
            return {**_case_out(c),
                    "institution": None if inst is None else {
                        "id": inst.id, "name_en": inst.name_en, "name_ar": inst.name_ar, "country": inst.country,
                        "verification_email": inst.verification_email, "alt_contact_email": inst.alt_contact_email,
                        "typical_response_days": inst.typical_response_days},
                    "timeline": [{"at": ev.at, "kind": ev.kind, "text": ev.text, "data": ev.data} for ev in events],
                    "actions": [_action_out(a) for a in acts],
                    "messages": [{"id": m.id, "from": m.from_addr, "subject": m.subject, "body": m.body,
                                  "received_at": m.received_at} for m in msgs],
                    "documents": [documents.document_out(d) for d in docs]}

    @app.get("/v1/board")
    async def board(request: Request, owner: Owner, on: str | None = None) -> dict:
        """Every case with its group on the chase board, days waiting against the institution's usual time."""
        async with request.app.state.sessions() as s:
            day = await today(s, owner, on)
            states = await service.chase_states(s, owner)
            acts = (await s.scalars(select(Action).where(Action.status == "pending", scoped(Action.owner, owner))
                                    .order_by(Action.id))).all()
            labels = {}
            for ra in (await s.scalars(select(ReplyAnalysis).where(ReplyAnalysis.case_id.is_not(None),
                                                                    scoped(ReplyAnalysis.owner, owner))
                                       .order_by(ReplyAnalysis.id))).all():
                labels[ra.case_id] = ra.label
        by_case: dict[str, list[Action]] = {}
        unmatched = []
        for a in acts:
            if a.case_id:
                by_case.setdefault(a.case_id, []).append(a)
            else:
                p = a.payload or {}
                unmatched.append({"action_id": a.id, "kind": a.kind, "from": p.get("from"),
                                  "subject": p.get("subject"), "reason": p.get("reason")})
        rank = {"reminder_1": 1, "reminder_2": 2, "escalate": 3}
        out = []
        for st, c, inst in states:
            weekend = chaser.weekend_for(inst.country)
            first = chaser.anchor_request(st.requests)
            anchor = first.sent_on if first else None
            paused = c.status == "waiting_auto_reply" and c.wait_until is not None and day < c.wait_until
            if c.status == "waiting_auto_reply" and c.wait_until and anchor and anchor < c.wait_until <= day:
                anchor = c.wait_until  # the out-of-office ended: the clock runs again from its return date
            waited = chaser.business_days_between(anchor, day, weekend) if anchor else 0
            pend = by_case.get(c.id, [])
            chase = sorted((a for a in pend if a.kind in rank), key=lambda a: -rank[a.kind])
            other = [a for a in pend if a.kind not in rank]
            if c.status in service.PERSON_SET:
                group = "done"
            elif c.status == "ready_for_signoff":
                group = "ready"
            elif other or c.status in ("review_denial", "needs_person", "needs_documents", "needs_consent",
                                       "fee_pending", "forwarded"):
                group = "person"
            elif chase:
                group = "due"
            else:
                group = "waiting"
            out.append({"case_id": c.id, "holder_name_en": c.holder_name_en, "holder_name_ar": c.holder_name_ar,
                        "institution": inst.name_en, "institution_ar": inst.name_ar, "country": inst.country,
                        "degree": c.degree, "status": c.status, "wait_until": c.wait_until, "group": group,
                        "days_waiting": waited, "typical_days": inst.typical_response_days,
                        "overdue": waited > inst.typical_response_days and c.status in chaser.CHASABLE,
                        "due_kind": chase[0].kind if chase else None,
                        "action_ids": [a.id for a in other + chase], "next_kind": (other + chase)[0].kind
                        if other or chase else None, "last_label": labels.get(c.id), "paused": paused,
                        "last_sent": anchor.isoformat() if anchor else None})
        return {"date": day.isoformat(), "cases": out, "unmatched": unmatched}

    @app.get("/v1/chase/due")
    async def chase_due(request: Request, owner: Owner, on: str | None = None) -> dict:
        async with request.app.state.sessions() as s:
            day = await today(s, owner, on)
            return {"date": day.isoformat(), **await service.chase_due(s, day, owner)}

    @app.post("/v1/chase/run")
    async def chase_run(request: Request, owner: Owner, on: str | None = None) -> dict:
        async with request.app.state.sessions() as s:
            day = await today(s, owner, on)
            ids = await service.run_chase(s, day, owner=owner)
            made = (await s.scalars(select(Action).where(Action.id.in_(ids)))).all() if ids else []
        return {"date": day.isoformat(), "created_action_ids": ids,
                "created": [{"action_id": a.id, "case_id": a.case_id, "kind": a.kind} for a in made]}

    @app.get("/v1/clock")
    async def clock(request: Request, owner: Owner) -> dict:
        async with request.app.state.sessions() as s:
            day = await today(s, owner)
        return {"today": day.isoformat(), "simulated": settings.demo_mode, "start": settings.demo_today}

    @app.post("/v1/clock")
    async def clock_advance(body: ClockBody, request: Request, owner: Owner) -> dict:
        """Demo mode only: move this visitor's date forward by business days (the chaser then sees that day)."""
        if owner is None:
            raise HTTPException(409, "The clock moves only in demo mode; use ?on=YYYY-MM-DD on /v1/chase/* instead.")
        async with request.app.state.sessions() as s:
            v = await visitor(s, owner)
            before = v.today
            v.today = add_weekdays(before, body.advance_days)
            if v.today > date.fromisoformat(settings.demo_today) + timedelta(days=366):
                raise HTTPException(422, "The demo clock stops a year after it started. Reset the demo to start again.")
            await s.commit()
            return {"today": v.today.isoformat(), "from": before.isoformat(), "advanced_days": body.advance_days}

    @app.post("/v1/demo/reset")
    async def demo_reset(request: Request, owner: Owner) -> dict:
        """Demo mode only: forget this visitor's emails, actions, decisions and clock."""
        if owner is None:
            raise HTTPException(409, "Reset is only for demo mode.")
        async with request.app.state.sessions() as s:
            removed = 0
            keys = set((await s.scalars(select(Document.storage_key).where(
                Document.owner == owner, Document.storage_key.is_not(None)))).all())
            for model in (CaseEvent, SentRequest, Action, ReplyAnalysis, Message, CaseOverlay, Document, KgEdge):
                res = await s.execute(delete(model).where(model.owner == owner))
                removed += res.rowcount or 0
            still = set((await s.scalars(select(Document.storage_key).where(Document.storage_key.in_(keys)))).all()) \
                if keys else set()
            for k in keys - still:  # files no other visitor's document points to
                storage.delete(k)
            await s.execute(delete(DemoVisitor).where(DemoVisitor.id == owner))
            await s.commit()
        return {"reset": True, "rows_removed": removed, "today": settings.demo_today}

    @app.get("/v1/actions")
    async def actions(request: Request, owner: Owner,
                      status: Literal["pending", "approved", "rejected", "edited"] | None = None,
                      case_id: str | None = None) -> list[dict]:
        async with request.app.state.sessions() as s:
            q = select(Action).where(scoped(Action.owner, owner)).order_by(Action.id)
            if status:
                q = q.where(Action.status == status)
            if case_id:
                q = q.where(Action.case_id == case_id)
            return [_action_out(a) for a in (await s.scalars(q)).all()]

    async def _decide(request: Request, action_id: int, approve: bool, body: DecisionBody, owner: str | None) -> dict:
        async with request.app.state.sessions() as s:
            now = await now_for(s, owner)
            try:
                act = await service.decide_action(s, action_id, approve, body.decided_by,
                                                  body.body if approve else None, body.note, now=now, owner=owner,
                                                  edited_subject=body.subject if approve else None)
            except service.DecisionError as e:
                raise HTTPException(404 if str(e) == "not found" else 409, str(e)) from e
            return _action_out(act)

    @app.post("/v1/actions/{action_id}/approve")
    async def approve(action_id: int, body: DecisionBody, request: Request, owner: Owner) -> dict:
        return await _decide(request, action_id, True, body, owner)

    @app.post("/v1/actions/{action_id}/reject")
    async def reject(action_id: int, body: DecisionBody, request: Request, owner: Owner) -> dict:
        return await _decide(request, action_id, False, body, owner)

    # ------------------------------------------------------------ documents (milestone 3)

    async def _doc_input(request: Request, file: UploadFile | None, sample_id: str | None
                         ) -> tuple[bytes, str, str, str | None]:
        """(original bytes, file name, MIME type, sample id): checks size and type before any model call."""
        if (file is None) == (not sample_id):
            raise HTTPException(422, "Send either a file (multipart field `file`) or a `sample_id`, not both.")
        if sample_id:
            row = request.app.state.manifest.get(sample_id)
            path = documents.sample_path(settings.data_dir, row) if row else None
            if path is None:
                raise HTTPException(404, "sample not found")
            data, name = path.read_bytes(), path.name
        else:
            data = await file.read(MAX_BYTES + 1)
            name = (file.filename or "upload").split("/")[-1].split("\\")[-1]
            if len(data) > MAX_BYTES:
                raise HTTPException(413, "The file is larger than 8 MB.")
            if not data:
                raise HTTPException(422, "The file is empty.")
        mime = sniff(data)
        if mime is None:
            raise HTTPException(415, "Only JPG, PNG or PDF files can be read.")
        return data, name, mime, sample_id

    def check_doc_demo(request: Request) -> None:
        if settings.demo_mode:
            refusal = doc_limiter.hit(client_ip(request))
            if refusal:
                raise HTTPException(429, refusal)

    async def _prepare(request: Request, case_id: str, owner: str | None, file: UploadFile | None,
                       sample_id: str | None):
        data, name, mime, sid = await _doc_input(request, file, sample_id)
        try:
            image = prepare_image(data)
        except DocumentError as e:
            raise HTTPException(415 if "only" in str(e).lower() else 422, str(e)) from e
        async with request.app.state.sessions() as s:
            if await service.get_case(s, case_id, owner) is None:
                raise HTTPException(404, "case not found")
        check_doc_demo(request)
        return data, name, mime, sid, image

    async def _intake(request: Request, case_id: str, owner: str | None, prepared, on_event=None) -> dict[str, Any]:
        data, name, mime, sid, image = prepared
        vision_ = get_vision(request)
        async with request.app.state.sessions() as s:
            now = await now_for(s, owner)
            return await documents.intake(s, vision_, case_id, data, image, name, mime, storage=storage, owner=owner,
                                          cert_formats=request.app.state.cert_formats, sample_id=sid,
                                          on_event=on_event, now=now, prices=(settings.price_in, settings.price_out))

    @app.post("/v1/cases/{case_id}/documents")
    async def upload_document(case_id: str, request: Request, owner: Owner,
                              file: Annotated[UploadFile | None, File()] = None,
                              sample_id: Annotated[str | None, Form(max_length=32)] = None) -> dict:
        """Upload a certificate/transcript (JPG, PNG or PDF, up to 8 MB), or name a sample. Returns what was read,
        the checks and the decision: consistent with the case, or needs a person. Never "verified"."""
        prepared = await _prepare(request, case_id, owner, file, sample_id)
        get_vision(request)
        return await _intake(request, case_id, owner, prepared)

    @app.post("/v1/cases/{case_id}/documents/stream")
    async def upload_document_stream(case_id: str, request: Request, owner: Owner,
                                     file: Annotated[UploadFile | None, File()] = None,
                                     sample_id: Annotated[str | None, Form(max_length=32)] = None
                                     ) -> StreamingResponse:
        """Server-Sent Events: upload, extract_start, field…, extract, resolve, checks, decision (or error)."""
        prepared = await _prepare(request, case_id, owner, file, sample_id)
        get_vision(request)
        queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()

        async def work() -> None:
            try:
                await _intake(request, case_id, owner, prepared, on_event=queue.put)
            except Exception as ex:
                await queue.put({"type": "error", "detail": f"The model call failed: {type(ex).__name__}: {ex}"[:300]})
            finally:
                await queue.put(None)

        async def events() -> AsyncIterator[str]:
            task = asyncio.create_task(work())
            try:
                while (event := await queue.get()) is not None:
                    yield f"event: {event['type']}\ndata: {json.dumps(event, ensure_ascii=False, default=str)}\n\n"
            finally:
                if not task.done():
                    task.cancel()

        return StreamingResponse(events(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.get("/v1/documents/samples")
    async def document_samples(request: Request, case_id: str | None = None) -> list[dict]:
        """About ten synthetic sample documents (every quality and language, clean and planted issues), plus every
        sample that belongs to `case_id`."""
        rows = list(request.app.state.doc_samples)
        if case_id:
            rows += [r for r in request.app.state.manifest.values() if r.get("case_id") == case_id and r not in rows]
        return [documents.sample_out(r) for r in rows]

    @app.get("/v1/documents/samples/{doc_id}/image")
    async def document_sample_image(doc_id: str, request: Request,
                                    size: Literal["full", "thumb"] = "full") -> Response:
        row = request.app.state.manifest.get(doc_id)
        path = documents.sample_path(settings.data_dir, row) if row else None
        if path is None:
            raise HTTPException(404, "sample not found")
        data = path.read_bytes()
        if size == "thumb":
            thumbs = request.app.state.thumbs
            if doc_id not in thumbs:
                thumbs[doc_id] = documents.thumbnail(data)
            data = thumbs[doc_id]
        return Response(data, media_type=sniff(data) or "application/octet-stream",
                        headers={"Cache-Control": "public, max-age=86400"})

    @app.get("/v1/documents/{document_id}")
    async def document(document_id: int, request: Request, owner: Owner) -> dict:
        async with request.app.state.sessions() as s:
            d = await s.get(Document, document_id)
            if d is None or d.owner != owner:
                raise HTTPException(404, "document not found")
            return documents.document_out(d)

    @app.get("/v1/documents/{document_id}/image")
    async def document_image(document_id: int, request: Request, owner: Owner) -> Response:
        async with request.app.state.sessions() as s:
            d = await s.get(Document, document_id)
        if d is None or d.owner != owner:  # a demo visitor sees only their own uploads
            raise HTTPException(404, "document not found")
        if d.sample_id:
            return await document_sample_image(d.sample_id, request)
        try:
            data = storage.get(d.storage_key) if d.storage_key else b""
        except (OSError, ValueError):
            data = b""
        if not data:
            raise HTTPException(404, "the file is no longer stored")
        if d.mime == "application/pdf":
            data = rasterise_pdf(data)
        return Response(data, media_type=sniff(data) or "application/octet-stream",
                        headers={"Cache-Control": "private, max-age=3600"})

    app.include_router(routes_kg.make_router(get_owner, today))  # institution knowledge graph: /v1/kg/...
    app.include_router(crm_routes.make_router())  # CRM webhooks in, decisions, health: /v1/integrations/crm/...
    app.include_router(a2a_routes.build_router(  # A2A agents: /.well-known/agent-card.json, /a2a/{agent}
        get_llm, get_vision, storage, get_owner, limiter, doc_limiter, client_ip, now_for))

    if WEB_DIR.is_dir():  # the chase board page; mounted last so the API routes win
        app.mount("/", StaticFiles(directory=WEB_DIR, html=True), name="web")
    return app


def app_factory() -> FastAPI:  # uvicorn --factory eduverify.api:app_factory
    return create_app()
