"""The copilot's operations, shared by the MCP server and the A2A agents.

All of them read only, except propose_followup(), which may create one Action with status `pending` (a draft a
person approves, edits or rejects). Nothing here sends email, verifies a degree or closes a case.

preview_reply() is the read-only twin of service.ingest(): the same matcher, reader, model case choice and policy,
but nothing is stored. A test keeps the two in step.
"""

from __future__ import annotations

import importlib
import re
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import chaser, service
from ..checks import resolve_institution as resolve_by_aliases
from ..db import Action, Case, CaseEvent, Document, Institution, Message
from ..llm import LLM
from ..matching import ar_tokens, en_tokens, is_arabic, match_email, name_score, norm_cert, references_in
from ..policy import decide, explain
from ..reader import EmailIn, read_reply
from ..service import scoped

RULE = "the AI proposes; a person approves every send and every verification"


# ------------------------------------------------------------------ find a case


def _case_brief(c: Case, inst: Institution | None, why: str, score: float) -> dict[str, Any]:
    return {"case_id": c.id, "holder_name_en": c.holder_name_en, "holder_name_ar": c.holder_name_ar,
            "institution": inst.name_en if inst else c.institution_id, "degree": c.degree,
            "graduation_year": c.graduation_year, "status": c.status, "match": why, "score": round(score, 3)}


async def find_case(s: AsyncSession, query: str, owner: str | None = None, limit: int = 5) -> list[dict[str, Any]]:
    """Cases for a reference (EV-2026-0001), a certificate number or a holder name in English or Arabic."""
    q = (query or "").strip()
    if not q:
        return []
    cases = await service.load_cases(s, owner)
    insts = {i.id: i for i in (await s.scalars(select(Institution))).all()}
    by_id = {c.id: c for c in cases}
    refs = [r for r in references_in(q) if r in by_id]
    if refs:
        return [_case_brief(by_id[r], insts.get(by_id[r].institution_id), "reference", 1.0) for r in refs[:limit]]
    nq = norm_cert(q)
    if len(nq) >= 5 and re.search(r"\d", nq):
        hits = [c for c in cases if norm_cert(c.certificate_number) == nq]
        hits = hits or [c for c in cases if len(norm_cert(c.certificate_number)) >= 5
                        and (nq in norm_cert(c.certificate_number) or norm_cert(c.certificate_number) in nq)]
        if hits:
            return [_case_brief(c, insts.get(c.institution_id), "certificate number", 0.95) for c in hits[:limit]]
    toks = ar_tokens(q) if is_arabic(q) else en_tokens(q)
    scored = []
    for c in cases:
        name = c.holder_name_ar if is_arabic(q) else c.holder_name_en
        if not name:
            continue
        holder_toks = ar_tokens(name) if is_arabic(q) else en_tokens(name)
        sc = max(name_score(name, toks), name_score(q, holder_toks))
        if sc >= 0.6:
            scored.append((sc, c))
    scored.sort(key=lambda x: (-x[0], x[1].id))
    return [_case_brief(c, insts.get(c.institution_id), "holder name", sc) for sc, c in scored[:limit]]


# ------------------------------------------------------------------ timeline


async def case_timeline(s: AsyncSession, case_id: str, owner: str | None = None) -> dict[str, Any] | None:
    c = await service.get_case(s, case_id, owner)
    if c is None:
        return None
    inst = await s.get(Institution, c.institution_id)
    events = (await s.scalars(select(CaseEvent).where(CaseEvent.case_id == case_id, scoped(CaseEvent.owner, owner))
                              .order_by(CaseEvent.at, CaseEvent.id))).all()
    acts = (await s.scalars(select(Action).where(Action.case_id == case_id, scoped(Action.owner, owner))
                            .order_by(Action.id))).all()
    docs = (await s.scalars(select(Document).where(Document.case_id == case_id, scoped(Document.owner, owner))
                            .order_by(Document.id))).all()
    n_msgs = len((await s.scalars(select(Message.id).where(Message.case_id == case_id,
                                                           scoped(Message.owner, owner)))).all())
    return {"case": _case_brief(c, inst, "id", 1.0) | {"wait_until": c.wait_until.isoformat() if c.wait_until
                                                       else None},
            "timeline": [{"at": ev.at.isoformat(), "kind": ev.kind, "text": ev.text} for ev in events],
            "actions": [{"id": a.id, "kind": a.kind, "status": a.status, "created_at": a.created_at.isoformat(),
                         "decided_by": a.decided_by} for a in acts],
            "documents": [{"id": d.id, "doc_type": d.doc_type, "decision": d.decision,
                           "flags": [f["type"] for f in (d.checks or {}).get("flags", [])]} for d in docs],
            "messages": n_msgs, "rule": RULE}


# ------------------------------------------------------------------ chasing (read only)


async def chase_due(s: AsyncSession, today: date | None = None, owner: str | None = None) -> dict[str, Any]:
    today = today or datetime.now(UTC).date()
    res = await service.chase_due(s, today, owner)
    return {"on": today.isoformat(), **res, "note": "proposals only: nothing is stored or sent"}


# ------------------------------------------------------------------ read a reply without storing it


async def preview_reply(s: AsyncSession, llm: LLM, email: EmailIn, threshold: float = 0.85,
                        owner: str | None = None, now: datetime | None = None) -> dict[str, Any]:
    """Match, read and decide exactly as service.ingest() does, but store nothing and propose nothing."""
    now = now or datetime.now(UTC)
    cases = await service.load_cases(s, owner)
    insts = {i.id: i for i in (await s.scalars(select(Institution))).all()}
    by_id = {c.id: c for c in cases}
    m = match_email(email.sender, email.subject, email.body, cases, list(insts.values()), threshold)
    summaries = {c.case_id: service.case_summary(by_id[c.case_id]) for c in m.candidates if c.case_id in by_id}
    read = await read_reply(llm, email, m.candidates if m.ambiguous else None, summaries)
    a = read.analysis
    label = a.label if a else None
    case_id, method, conf = m.case_id, m.method, m.confidence
    if case_id is None and m.ambiguous and a and a.case_choice:
        pick = next(c for c in m.candidates if c.case_id == a.case_choice)
        case_id, method, conf = pick.case_id, "model", round(min(0.8, max(pick.score, 0.6) + 0.1), 3)
    if label == "unrelated" and method in ("name", "model"):
        case_id, method, conf = None, "none", 0.0
    case = by_id.get(case_id) if case_id else None
    inst = insts.get(case.institution_id) if case else service._inst_by_domain(email.sender, insts)
    received = service._parse_received(email.received_at, now)
    default_wait = None
    if label == "auto_reply" and inst is not None:
        default_wait = chaser.add_business_days(received, inst.typical_response_days,
                                                chaser.weekend_for(inst.country))
    d = decide(label, read.details, email.sender, case, inst, default_wait)
    injected = bool(a and a.contains_instructions)
    draft = None
    if case is not None and d.next_action not in ("ignore", "wait_until"):
        dr = service._draft_for(d.next_action, case, inst, email.sender, d.facts)
        draft = dr.as_dict() if dr else None
    return {"analysis": {"label": label, "language": a.language if a else None, "summary": a.summary if a else "",
                         "details": read.details, "contains_instructions": injected, "error": read.error},
            "match": {"case_id": case.id if case else None, "method": method, "confidence": conf,
                      "candidates": [c.__dict__ for c in m.candidates[:3]]},
            "proposed_next_action": {"kind": d.next_action, "reason": d.reason, "facts": d.facts,
                                     "wait_until": d.wait_until.isoformat() if d.wait_until else None,
                                     **explain(d, label, case is not None, injected)},
            "draft_preview": draft, "stored": False, "sent": False,
            "model": read.model, "tokens": {"in": read.usage.input_tokens, "out": read.usage.output_tokens},
            "latency_ms": read.latency_ms, "rule": RULE}


# ------------------------------------------------------------------ propose a follow-up (writes one pending Action)


def action_out(a: Action) -> dict[str, Any]:
    return {"action_id": a.id, "case_id": a.case_id, "kind": a.kind, "status": a.status,
            "draft": (a.payload or {}).get("draft"), "task": (a.payload or {}).get("task"),
            "reason": (a.payload or {}).get("reason", ""), "created_at": a.created_at.isoformat()}


async def propose_followup(s: AsyncSession, case_id: str, today: date | None = None, owner: str | None = None,
                           now: datetime | None = None) -> dict[str, Any]:
    """A follow-up for a person to approve. Reuses a pending one; else the chase stage due today; else an early
    first reminder for a case still waiting on the institution. Never sends."""
    today = today or (now.date() if now else datetime.now(UTC).date())
    now = now or datetime.combine(today, datetime.min.time(), UTC).replace(hour=8)
    case = await service.get_case(s, case_id, owner)
    if case is None:
        return {"error": "case not found", "case_id": case_id}
    pending = (await s.scalars(select(Action).where(Action.case_id == case_id, Action.status == "pending",
                                                    Action.owner.is_(None) if owner is None
                                                    else Action.owner == owner).order_by(Action.id))).all()
    existing = next((a for a in pending if (a.payload or {}).get("draft") or a.kind in chaser.CHASE_KINDS), None)
    if existing is not None:
        return {"created": False, "note": "a pending proposal already exists", **action_out(existing),
                "rule": RULE}
    states = {st.case_id: (st, c, inst) for st, c, inst in await service.chase_states(s, owner)}
    if case_id not in states:
        return {"created": False, "case_id": case_id, "status": case.status, "note": "institution not on file"}
    st, c, inst = states[case_id]
    res = chaser.next_chase(st, today)
    early = False
    if not isinstance(res, chaser.ChaseDue):
        if case.status != "awaiting_reply" or chaser.anchor_request(st.requests) is None:
            why = (f"waiting until {res.until.isoformat()} (out of office)" if isinstance(res, chaser.ChaseWait)
                   else f"case status is {case.status}: the next step is not a follow-up email")
            return {"created": False, "case_id": case_id, "status": case.status, "note": why, "rule": RULE}
        first = chaser.anchor_request(st.requests)
        res = chaser.ChaseDue(case_id, "reminder_1", 1, first.to or inst.verification_email, None, first.sent_on,
                              today, chaser.business_days_between(first.sent_on, today,
                                                                  chaser.weekend_for(inst.country)))
        early = True
    payload = service._chase_payload(res, c, inst, st)
    if early:
        payload["reason"] = f"early reminder asked for (waited {res.business_days_waited} business days, " \
                            f"typical {inst.typical_response_days})"
    payload["proposed_by"] = "propose_followup"
    act = Action(case_id=case_id, kind=res.kind, payload=payload, created_at=now, owner=owner)
    s.add(act)
    await s.flush()
    s.add(CaseEvent(case_id=case_id, at=now, kind="action_proposed", text=f"{res.kind} (pending a person)",
                    data={"action_id": act.id, "via": "propose_followup"}, owner=owner))
    await s.commit()
    return {"created": True, **action_out(act), "rule": RULE}


# ------------------------------------------------------------------ institutions


def _graph_module() -> Any | None:
    """The institution knowledge graph (eduverify.graph) when it is installed; else the alias resolver answers."""
    try:
        return importlib.import_module("eduverify.graph")
    except Exception:
        return None


async def resolve_institution(s: AsyncSession, name: str) -> dict[str, Any]:
    insts = list((await s.scalars(select(Institution))).all())
    by_id = {i.id: i for i in insts}
    graph = _graph_module()
    res: dict[str, Any] | None = None
    source = "aliases"
    if graph is not None and hasattr(graph, "resolve"):
        try:
            out = graph.resolve(name, insts)
            res = out.out() if hasattr(out, "out") else dict(out.__dict__)
            res["score"], res["reason"] = res.pop("confidence", None), res.pop("explanation", "")
            source = "knowledge graph"
        except Exception:  # a graph error must not hide the simpler answer
            res = None
    if res is None:
        r = resolve_by_aliases(name, insts)
        res = dict(r.__dict__)
        res["status"] = "resolved" if r.institution_id else "unresolved"
    iid = res.get("institution_id")
    inst = by_id.get(iid) if iid else None
    return {"query": name, "source": source, "institution_id": iid, "status": res.get("status"),
            "institution": None if inst is None else {
                "id": inst.id, "name_en": inst.name_en, "name_ar": inst.name_ar, "aliases": inst.aliases,
                "country": inst.country, "accredited": inst.accredited,
                "typical_response_days": inst.typical_response_days,
                "requires_consent_form": inst.requires_consent_form},
            "score": res.get("score"), "reason": res.get("reason", ""),
            "detail": {k: v for k, v in res.items() if k not in ("institution_id", "score", "reason", "status")}}
