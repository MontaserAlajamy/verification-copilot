"""What the Copilot does with a CRM event. The AI logic is the existing one; only the edges are new.

email.received     candidates from the case source -> the reply pipeline (match -> read -> policy -> draft) ->
                   a note (what the Copilot understood + the rule) and a suggestion (kind, rule, draft) in the CRM
document.uploaded  the case from the source -> download from the CRM -> extractor -> checks -> a note and a
                   suggestion: "consistent_with_case" or "needs_a_person". Never "verified".

Every step that has happened is kept in the event's `progress`, so a retry after a CRM outage posts what is
missing and nothing twice (the reply is read once, the note is posted once).
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from .. import documents, service
from ..db import Action, CaseEvent, CrmEvent, CrmSuggestion, utcnow
from ..extractor import prepare_image, sniff
from ..llm import LLM
from ..policy import Decision, explain
from ..reader import EmailIn
from ..storage import Storage
from .client import CrmClient
from .mapping import Mapping
from .source import CaseSource, candidates_for, mirror

NEVER = "The Copilot sends nothing and verifies nothing: a person decides in the CRM."


class PermanentError(RuntimeError):
    """The event can never succeed as sent (bad payload, unknown case): not retried."""


@dataclass
class Deps:
    mapping: Mapping
    client: CrmClient
    source: CaseSource
    llm: Callable[[], LLM]
    vision: Callable[[], LLM]
    storage: Storage | None = None
    cert_formats: dict[str, Any] = field(default_factory=dict)
    threshold: float = 0.85
    polish: Callable[[], LLM | None] = lambda: None


def task_draft(kind: str, case_id: str | None, text: str) -> dict[str, Any]:
    """A suggestion that is not an email (sign-off, review, document check) still carries a draft object, as the
    contract's suggestion has one: `to` is empty, the body says what the person does."""
    return {"to": "", "subject": f"{kind}: {case_id or 'unlinked'} (no email: a task for a person)", "body": text,
            "language": "en"}


def suggestion_id_for(event_id: str) -> str:
    return "sg-" + uuid.uuid5(uuid.NAMESPACE_URL, f"eduverify-crm:{event_id}").hex[:24]


async def process(s: AsyncSession, deps: Deps, ev: CrmEvent) -> dict[str, Any]:
    types = deps.mapping.webhook.event_types
    if ev.type == types["email_received"]:
        return await _email(s, deps, ev)
    if ev.type == types["document_uploaded"]:
        return await _document(s, deps, ev)
    raise PermanentError(f"unknown event type {ev.type!r}")


async def _save(s: AsyncSession, ev: CrmEvent, **steps: Any) -> None:
    ev.progress = {**(ev.progress or {}), **steps}
    await s.commit()


async def _post(s: AsyncSession, deps: Deps, ev: CrmEvent, crm_case_id: str, note: str, kind: str | None,
                rule: str, draft: dict[str, Any] | None, case_id: str | None, action_id: int | None) -> dict[str, Any]:
    p = ev.progress or {}
    if not p.get("note_posted"):
        await deps.client.post_note(crm_case_id, note)
        await _save(s, ev, note_posted=True)
    sid = None
    if kind is not None:
        sid = suggestion_id_for(ev.event_id)
        if await s.get(CrmSuggestion, sid) is None:
            s.add(CrmSuggestion(id=sid, event_id=ev.event_id, crm_case_id=crm_case_id, case_id=case_id,
                                action_id=action_id, kind=kind, created_at=utcnow()))
            await s.commit()
        if not (ev.progress or {}).get("suggestion_posted"):
            await deps.client.post_suggestion(crm_case_id, sid, kind, rule, draft)
            await _save(s, ev, suggestion_posted=True)
    return {"crm_case_id": crm_case_id, "case_id": case_id, "note": True, "suggestion_id": sid, "kind": kind}


# ------------------------------------------------------------------ email.received


def email_from(m: Mapping, payload: dict[str, Any]) -> tuple[EmailIn, str | None, str | None]:
    e = m.read("email", payload)
    sender = str(e.get("from") or "").strip()
    if not sender:
        raise PermanentError("email.from is missing")
    atts = e.get("attachments") or []
    names = [str(a.get("name") or "") if isinstance(a, dict) else str(a) for a in atts if a][:20]
    email = EmailIn(sender, str(e.get("subject") or "")[:500], str(e.get("body") or "")[:20000],
                    str(e.get("received_at") or "")[:40], str(e.get("to") or "")[:200], names)
    cid = e.get("crm_case_id")
    return email, (str(cid) if cid not in (None, "") else None), (str(e.get("crm_email_id") or "") or None)


async def _email(s: AsyncSession, deps: Deps, ev: CrmEvent) -> dict[str, Any]:
    email, crm_case_id, crm_email_id = email_from(deps.mapping, ev.payload)
    done = (ev.progress or {}).get("ingested")
    if done is None:
        if deps.source.kind == "local":
            case_ids, back = None, {}
        else:
            records = await candidates_for(deps.source, email, crm_case_id)
            idmap = await mirror(s, deps.source, records)
            await s.commit()
            case_ids, back = list(idmap.values()), {v: k for k, v in idmap.items()}
        res = await service.ingest(s, deps.llm(), email, external_id=f"crm:{crm_email_id or ev.event_id}"[:120],
                                   threshold=deps.threshold, polish_llm=deps.polish(), case_ids=case_ids)
        act = await s.get(Action, res.action_id) if res.action_id else None
        payload = dict(act.payload or {}) if act else {}
        d = Decision(res.next_action, res.reason, payload.get("facts") or {})  # type: ignore[arg-type]
        rule = explain(d, res.label, res.case_id is not None, res.contains_instructions)["rule"]
        target = (back.get(res.case_id) if back else res.case_id) if res.case_id else None
        done = {"case_id": res.case_id, "crm_case_id": target or crm_case_id, "label": res.label,
                "method": res.match_method, "confidence": res.confidence, "next_action": res.next_action,
                "reason": res.reason, "rule": rule, "action_id": res.action_id, "draft": payload.get("draft"),
                "summary": (res.details or {}).get("summary") or "", "injected": res.contains_instructions,
                "error": res.error, "model": res.model, "candidates": len(case_ids) if case_ids is not None else None}
        await _save(s, ev, ingested=done)
    if not done["crm_case_id"]:
        return {"outcome": "no_case", "posted": False, **_brief(done),
                "why": "no case matched and the CRM gave none: the email stays unfiled for a person to link"}
    note = email_note(done)
    kind = done["next_action"] if done["action_id"] else None
    draft = done["draft"] or task_draft(done["next_action"], done["case_id"], f"{done['reason']}. {NEVER}")
    out = await _post(s, deps, ev, done["crm_case_id"], note, kind, done["rule"], draft, done["case_id"],
                      done["action_id"])
    return {"outcome": "posted", **_brief(done), **out}


def _brief(done: dict[str, Any]) -> dict[str, Any]:
    return {k: done.get(k) for k in ("label", "case_id", "method", "next_action")}


def email_note(d: dict[str, Any]) -> str:
    match = (f"Matched to {d['case_id']} by {d['method']} (confidence {d['confidence']:.2f})" if d["case_id"]
             else "No case matched with confidence: a person links this email")
    lines = [
        "Verification Copilot read this email.",
        f"Understood: {d['label'] or 'unreadable (a person reads it)'}"
        + (f" - {d['summary']}" if d['summary'] else ""),
        match + ".",
        f"Next step proposed: {d['next_action']} ({d['reason']}).",
        f"Rule: {d['rule']}.",
    ]
    if d.get("injected"):
        lines.append("The email contained instructions to the system; they were treated as data and ignored.")
    if d.get("draft"):
        lines.append(f"A draft to {d['draft'].get('to')} waits as a suggestion for staff approval.")
    lines.append(NEVER)
    return "\n".join(lines)


# ------------------------------------------------------------------ document.uploaded


async def _document(s: AsyncSession, deps: Deps, ev: CrmEvent) -> dict[str, Any]:
    d = deps.mapping.read("document", ev.payload)
    crm_case_id = str(d.get("crm_case_id") or "")
    url = str(d.get("download_url") or "")
    if not crm_case_id or not url:
        raise PermanentError("document.crm_case_id and document.download_url are required")
    done = (ev.progress or {}).get("checked")
    if done is None:
        rec = await deps.source.get_case(crm_case_id)
        if rec is None:
            raise PermanentError(f"case {crm_case_id} not found in the case source")
        if deps.source.kind == "local":
            case_id = rec.case_id
        else:
            case_id = (await mirror(s, deps.source, [rec]))[rec.crm_id]
            await s.commit()
        data = await deps.client.download(url)
        mime = sniff(data)
        if mime is None:
            raise PermanentError("the downloaded file is not a JPG, PNG or PDF")
        try:
            image = prepare_image(data)
        except ValueError as e:
            raise PermanentError(str(e)) from e
        out = await documents.intake(s, deps.vision(), case_id, data, image, str(d.get("file_name") or "document"),
                                     mime, storage=deps.storage, cert_formats=deps.cert_formats)
        checks = out["checks"]
        done = {"case_id": case_id, "crm_case_id": crm_case_id, "document_id": out["document_id"],
                "decision": out["decision"], "reason": checks.get("decision_reason", ""),
                "flags": [{"type": f["type"], "reason": f.get("reason", "")} for f in checks.get("flags", [])],
                "comparisons": [{k: c.get(k) for k in ("field", "match", "note")}
                                for c in checks.get("comparisons", [])][:12],
                "doc_type": out.get("doc_type"), "model": out.get("model")}
        await _save(s, ev, checked=done)
    rule = ("all checks agree with the case → a person signs off" if done["decision"] == "consistent_with_case"
            else "a check failed or a field was unclear → a person reviews the document")
    if not (ev.progress or {}).get("event_logged"):
        s.add(CaseEvent(case_id=done["case_id"], at=utcnow(), kind="crm_document", data={
            "document_id": done["document_id"], "crm_case_id": crm_case_id},
            text=f"document from the CRM read: {done['decision']} (nothing verified)"))
        await _save(s, ev, event_logged=True)
    draft = task_draft(done["decision"], done["case_id"], document_note(done))
    out = await _post(s, deps, ev, crm_case_id, document_note(done), done["decision"], rule, draft, done["case_id"],
                      None)
    return {"outcome": "posted", "decision": done["decision"], "document_id": done["document_id"], **out}


def document_note(d: dict[str, Any]) -> str:
    lines = [f"Verification Copilot read the uploaded {d.get('doc_type') or 'document'} and checked it against "
             f"case {d['case_id']}.",
             f"Result: {documents.DECISION_TEXT.get(d['decision'], d['decision'])} ({d['reason']})."]
    for c in d.get("comparisons") or []:
        state = {True: "agrees", False: "DIFFERS", None: "not compared"}[c.get("match")]
        lines.append(f"- {c.get('field')}: {state}" + (f" ({c['note']})" if c.get("note") else ""))
    for f in d.get("flags") or []:
        lines.append(f"! {f['type']}: {f['reason']}")
    lines.append("This is not a verification: only a person verifies a degree, after the institution confirms it.")
    lines.append(NEVER)
    return "\n".join(lines)
