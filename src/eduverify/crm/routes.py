"""HTTP endpoints of the CRM integration (CONTRACT.md sections 1 and 3).

POST /v1/integrations/crm/events                          signed webhook -> 202, processed by the worker
POST /v1/integrations/crm/suggestions/{id}/decision       signed staff decision -> recorded; nothing is sent
GET  /v1/integrations/crm/health                          CRM reachability, queue depth, last event, failures
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import uuid
from datetime import datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError

from .. import service
from ..db import Action, CaseEvent, CrmEvent, CrmSuggestion, utcnow
from .mapping import Mapping

PREFIX = "/v1/integrations/crm"
DECISIONS = {"approved", "rejected", "edited"}


def _ts(raw: str) -> float | None:
    raw = raw.strip()
    try:
        v = float(raw)
        return v / 1000 if v > 1e12 else v  # milliseconds too
    except ValueError:
        pass
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def verify(m: Mapping, raw: bytes, headers: Any, now: float | None = None) -> None:
    """X-Signature: sha256=<hex HMAC-SHA256(secret, raw body)>, compared in constant time; and, when the CRM sends
    a timestamp header, it must be inside the replay window."""
    secret = m.webhook_secret()
    if not secret:
        raise HTTPException(503, f"the webhook secret is not configured ({m.webhook.secret_env})")
    sig = (headers.get(m.webhook.signature_header) or "").strip()
    if not sig:
        raise HTTPException(401, f"missing {m.webhook.signature_header}")
    provided = sig.split("=", 1)[1] if sig.lower().startswith("sha256=") else sig
    expected = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected.encode(), provided.strip().lower().encode()):
        raise HTTPException(401, "bad signature")
    ts_raw = headers.get(m.webhook.timestamp_header)
    if ts_raw is not None and m.webhook.replay_window_s:
        ts = _ts(ts_raw)
        now = time.time() if now is None else now
        if ts is None or abs(now - ts) > m.webhook.replay_window_s:
            raise HTTPException(401, "timestamp outside the replay window")


def make_router() -> APIRouter:
    router = APIRouter(prefix=PREFIX, tags=["crm integration"])

    def crm(request: Request) -> Any:
        st = request.app.state
        if getattr(st, "crm_worker", None) is None:
            raise HTTPException(503, f"CRM integration is not configured: {getattr(st, 'crm_error', 'not started')}")
        return st.crm_worker

    @router.post("/events", status_code=202)
    async def events(request: Request) -> Any:
        worker = crm(request)
        m: Mapping = worker.deps.mapping
        raw = await request.body()
        verify(m, raw, request.headers)
        try:
            body = json.loads(raw)
        except ValueError as e:
            raise HTTPException(400, "the body is not JSON") from e
        if not isinstance(body, dict):
            raise HTTPException(400, "the body must be a JSON object")
        event_id = str(body.get("event_id") or "").strip()
        header_id = (request.headers.get(m.webhook.event_id_header) or "").strip()
        if not event_id or len(event_id) > 120:
            raise HTTPException(422, "event_id is required (at most 120 characters)")
        if header_id and header_id != event_id:
            raise HTTPException(400, f"{m.webhook.event_id_header} does not match the body's event_id")
        etype = str(body.get("type") or "")
        if etype not in m.webhook.event_types.values():
            raise HTTPException(422, f"unknown event type {etype!r}")
        async with request.app.state.sessions() as s:
            old = await s.get(CrmEvent, event_id)
            if old is not None:
                return JSONResponse({"accepted": True, "duplicate": True, "job_id": old.job_id, "status": old.status},
                                    status_code=200)
            job_id = uuid.uuid4().hex
            s.add(CrmEvent(event_id=event_id, job_id=job_id, type=etype, payload=body, status="queued",
                           received_at=utcnow()))
            try:
                await s.commit()
            except IntegrityError:  # the same event twice at once: the other request stored it
                await s.rollback()
                old = await s.get(CrmEvent, event_id)
                return JSONResponse({"accepted": True, "duplicate": True, "job_id": old.job_id if old else None},
                                    status_code=200)
        worker.enqueue(event_id)
        return {"accepted": True, "job_id": job_id}

    @router.post("/suggestions/{suggestion_id}/decision")
    async def decision(suggestion_id: str, request: Request) -> dict:
        worker = crm(request)
        m: Mapping = worker.deps.mapping
        raw = await request.body()
        verify(m, raw, request.headers)
        try:
            body = json.loads(raw)
        except ValueError as e:
            raise HTTPException(400, "the body is not JSON") from e
        d = m.read("decision", body if isinstance(body, dict) else {})
        verdict, by = str(d.get("decision") or "").lower(), str(d.get("decided_by") or "").strip()[:120]
        if verdict not in DECISIONS:
            raise HTTPException(422, f"decision must be one of {sorted(DECISIONS)}")
        if not by:
            raise HTTPException(422, "decided_by is required: a person decides")
        edited = d.get("draft") if isinstance(d.get("draft"), dict) else None
        edited = m.read("draft", edited) if edited else None
        async with request.app.state.sessions() as s:
            sg = await s.get(CrmSuggestion, suggestion_id)
            if sg is None:
                raise HTTPException(404, "suggestion not found")
            if sg.status != "pending":
                raise HTTPException(409, f"suggestion is already {sg.status}")
            action_status = None
            if sg.action_id is not None:
                act = await s.get(Action, sg.action_id)
                new_to = str((edited or {}).get("to") or "").strip()[:200]
                if verdict == "edited" and act is not None and new_to and (act.payload or {}).get("draft"):
                    payload = dict(act.payload)  # staff changed the recipient in the CRM: record the real one
                    payload["draft"] = {**payload["draft"], "to": new_to}
                    act.payload = payload
                try:
                    act = await service.decide_action(
                        s, sg.action_id, approve=verdict != "rejected", by=f"{by} (CRM)",
                        edited_body=(edited or {}).get("body") if verdict == "edited" else None,
                        edited_subject=(edited or {}).get("subject") if verdict == "edited" else None,
                        note=f"decided in the CRM on suggestion {suggestion_id}")
                    action_status = act.status
                except service.DecisionError as e:
                    raise HTTPException(409, str(e)) from e
            sg.status, sg.decided_by, sg.decided_at = verdict, by, utcnow()
            if sg.case_id:
                s.add(CaseEvent(case_id=sg.case_id, at=sg.decided_at, kind="crm_decision",
                                text=f"{by} {verdict} the suggestion {sg.kind} in the CRM (the Copilot sent nothing)",
                                data={"suggestion_id": suggestion_id, "decision": verdict, "action_id": sg.action_id,
                                      "edited": bool(edited)}))
            await s.commit()
        return {"recorded": True, "suggestion_id": suggestion_id, "decision": verdict, "action_status": action_status,
                "sent": False, "rule": "the Copilot records the decision; the person sends from the CRM"}

    @router.get("/health")
    async def health(request: Request) -> dict:
        st = request.app.state
        worker = getattr(st, "crm_worker", None)
        if worker is None:
            return {"configured": False, "error": getattr(st, "crm_error", "not started"), "sends_email": False}
        m: Mapping = worker.deps.mapping
        return {"configured": True, "case_source": worker.deps.source.kind, "crm": await worker.deps.client.health(),
                "webhook_secret_configured": bool(m.webhook_secret()), "auth": m.auth.type, **await worker.stats(),
                "sends_email": False}

    return router
