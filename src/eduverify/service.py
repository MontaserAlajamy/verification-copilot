"""The workflow, shared by the API and the evals.

ingest()          one inbound email -> stored message, match, reader analysis, next action by policy, a pending
                  Action with a draft, a timeline entry, the case status set by code
chase_due()       what needs chasing on a given day, with drafts (reads only)
run_chase()       the same, stored as pending Actions (idempotent: a stage is proposed once)
decide_action()   a person approves, edits or rejects an Action. Approving an email records it as a Request
                  (the person sends it from their own mailbox: nothing here sends email)

Every function takes `now` so a test or an eval can run on any day, and `owner` (demo mode: the visitor's session
id; None otherwise). With an owner, the seeded cases are read as that visitor's actions changed them (CaseOverlay)
and every row written carries the owner, so one visitor never sees or changes another's work.

ingest() takes an optional async `on_event` callback for the live flow (received, match, read, policy, draft,
done); with None it behaves exactly the same.
"""

from __future__ import annotations

import hashlib
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from . import chaser, drafts
from .db import Action, Case, CaseEvent, CaseOverlay, Institution, Message, ReplyAnalysis, Request, utcnow
from .llm import LLM
from .matching import Candidate, domain_of, institution_domains, is_arabic, match_email, spelled_as
from .policy import CASE_STATUS, decide, explain
from .reader import EmailIn, read_reply

OnEvent = Callable[[dict[str, Any]], Awaitable[None]]

PERSON_SET = {"verified", "not_verified"}  # statuses only a person's decision sets; code never leaves them


@dataclass
class IngestResult:
    message_id: int
    analysis_id: int
    label: str | None
    case_id: str | None
    match_method: str
    confidence: float
    next_action: str
    reason: str
    details: dict[str, Any]
    action_id: int | None
    candidates: list[dict[str, Any]] = field(default_factory=list)
    contains_instructions: bool = False
    model: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    latency_ms: float = 0.0
    error: str = ""


def case_summary(c: Case) -> str:
    return (f"{c.holder_name_en} / {c.holder_name_ar}, {c.degree} {c.graduation_year or ''}, "
            f"certificate {c.certificate_number}, institution {c.institution_id}")


def scoped(col: Any, owner: str | None) -> Any:
    """Rows a reader may see: the shared ones (owner NULL) and, in demo mode, the visitor's own."""
    return col.is_(None) if owner is None else or_(col.is_(None), col == owner)


def _overlay(s: AsyncSession, cases: list[Case], ovs: dict[str, CaseOverlay]) -> list[Case]:
    for c in cases:  # detached copies: changing them never touches the shared row
        s.expunge(c)
        o = ovs.get(c.id)
        if o is not None:
            c.status, c.wait_until = o.status, o.wait_until
    return cases


async def load_cases(s: AsyncSession, owner: str | None = None) -> list[Case]:
    cases = list((await s.scalars(select(Case).order_by(Case.id))).all())
    if owner is None:
        return cases
    ovs = {o.case_id: o for o in (await s.scalars(select(CaseOverlay).where(CaseOverlay.owner == owner))).all()}
    return _overlay(s, cases, ovs)


async def get_case(s: AsyncSession, case_id: str, owner: str | None = None) -> Case | None:
    c = await s.get(Case, case_id)
    if c is None or owner is None:
        return c
    o = await s.get(CaseOverlay, (owner, case_id))
    return _overlay(s, [c], {case_id: o} if o else {})[0]


async def _set_state(s: AsyncSession, case: Case, owner: str | None, status: str, wait_until: date | None) -> None:
    case.status, case.wait_until = status, wait_until
    if owner is not None:
        o = await s.get(CaseOverlay, (owner, case.id))
        if o is None:
            s.add(CaseOverlay(owner=owner, case_id=case.id, status=status, wait_until=wait_until))
        else:
            o.status, o.wait_until = status, wait_until


async def _load(s: AsyncSession, owner: str | None = None
                ) -> tuple[list[Case], dict[str, Institution], list[Request]]:
    cases = await load_cases(s, owner)
    insts = {i.id: i for i in (await s.scalars(select(Institution))).all()}
    reqs = list((await s.scalars(select(Request).where(scoped(Request.owner, owner)))).all())
    return cases, insts, reqs


def _event(s: AsyncSession, case_id: str | None, kind: str, text: str, now: datetime, owner: str | None = None,
           **data: Any) -> None:
    if case_id:
        s.add(CaseEvent(case_id=case_id, at=now, kind=kind, text=text, data=data, owner=owner))


async def _quiet(_: dict[str, Any]) -> None:
    return None


def _match_event(case_id: str | None, method: str, conf: float, candidates: list[Candidate], by_id: dict[str, Case],
                 insts: dict[str, Institution], text: str, stage: str) -> dict[str, Any]:
    c = by_id.get(case_id) if case_id else None
    inst = insts.get(c.institution_id) if c else None
    if c is None:
        detail = "no confident match" + (f" ({len(candidates)} candidates)" if candidates else "")
    elif method == "reference":
        detail = f"reference {c.id}"
    elif method == "certificate":
        detail = f"certificate no. {c.certificate_number}"
    elif method == "model":
        detail = f"the model picked 1 of {len(candidates)} candidates"
    else:
        name = c.holder_name_ar if is_arabic(text) and c.holder_name_ar else c.holder_name_en
        seen = spelled_as(name, text) or name
        detail = f"name: {seen} ≈ {c.holder_name_en}" if seen != c.holder_name_en else f"name: {seen}"
    return {"type": "match", "stage": stage, "method": method, "case_id": c.id if c else None,
            "confidence": conf, "detail": detail,
            "candidates": [{"case_id": x.case_id, "score": x.score, "why": x.why} for x in candidates[:3]],
            "case": None if c is None else {
                "case_id": c.id, "holder_name_en": c.holder_name_en, "holder_name_ar": c.holder_name_ar,
                "degree": c.degree, "major": c.major, "graduation_year": c.graduation_year,
                "certificate_number": c.certificate_number, "status": c.status,
                "institution_en": inst.name_en if inst else "", "institution_ar": inst.name_ar if inst else ""}}


async def ingest(s: AsyncSession, llm: LLM, email: EmailIn, external_id: str | None = None, threshold: float = 0.85,
                 polish_llm: LLM | None = None, now: datetime | None = None, owner: str | None = None,
                 on_event: OnEvent | None = None, prices: tuple[float, float] = (0.0, 0.0),
                 case_ids: list[str] | None = None) -> IngestResult:
    """`prices`: USD per million input / output tokens, for the cost estimate in the `done` event.

    `case_ids`: match only among these cases (a CRM case source's search results); None = every case."""
    emit = on_event or _quiet
    t0 = time.perf_counter()
    now = now or utcnow()
    text = f"{email.subject}\n{email.body}"
    await emit({"type": "received", "from": email.sender, "subject": email.subject,
                "language": "ar" if is_arabic(email.body or email.subject) else "en",
                "attachments": list(email.attachments)})
    received = _parse_received(email.received_at, now)
    cases, insts, _ = await _load(s, owner)
    if case_ids is not None:
        keep = set(case_ids)
        cases = [c for c in cases if c.id in keep]
    by_id = {c.id: c for c in cases}
    m = match_email(email.sender, email.subject, email.body, cases, list(insts.values()), threshold)
    await emit(_match_event(m.case_id, m.method, m.confidence, m.candidates, by_id, insts, text, "code"))

    summaries = {c.case_id: case_summary(by_id[c.case_id]) for c in m.candidates if c.case_id in by_id}
    read = await read_reply(llm, email, m.candidates if m.ambiguous else None, summaries)
    a = read.analysis
    label = a.label if a else None
    await emit({"type": "read", "label": label, "details": read.details, "summary": a.summary if a else "",
                "language": a.language if a else None, "contains_instructions": bool(a and a.contains_instructions),
                "latency_ms": read.latency_ms, "model": read.model, "error": read.error,
                "tokens": {"in": read.usage.input_tokens, "out": read.usage.output_tokens}})

    case_id, method, conf = m.case_id, m.method, m.confidence
    if case_id is None and m.ambiguous and a and a.case_choice:
        pick: Candidate = next(c for c in m.candidates if c.case_id == a.case_choice)
        case_id, method, conf = pick.case_id, "model", round(min(0.8, max(pick.score, 0.6) + 0.1), 3)
    if label == "unrelated" and method in ("name", "model"):
        case_id, method, conf = None, "none", 0.0  # an unrelated email is not filed on a case by a weak match
    if (case_id, method) != (m.case_id, m.method):
        await emit(_match_event(case_id, method, conf, m.candidates, by_id, insts, text, "model"))
    case = by_id.get(case_id) if case_id else None
    inst = insts.get(case.institution_id) if case else _inst_by_domain(email.sender, insts)

    default_wait = None
    if label == "auto_reply" and inst is not None:
        default_wait = chaser.add_business_days(received, inst.typical_response_days,
                                                chaser.weekend_for(inst.country))
    details = read.details
    d = decide(label, details, email.sender, case, inst, default_wait)
    injected = bool(a and a.contains_instructions)
    await emit({"type": "policy", "next_action": d.next_action, "reason": d.reason, "facts": d.facts,
                "wait_until": d.wait_until.isoformat() if d.wait_until else None,
                **explain(d, label, case is not None, injected)})

    msg = Message(external_id=external_id, from_addr=email.sender, to_addr=email.to, subject=email.subject,
                  body=email.body, received_at=_parse_dt(email.received_at, now) if email.received_at else now,
                  attachments=list(email.attachments), case_id=case.id if case else None, owner=owner)
    s.add(msg)
    await s.flush()
    ra = ReplyAnalysis(message_id=msg.id, label=label, case_id=case.id if case else None, match_method=method,
                       confidence=conf, details={**details, "summary": a.summary if a else "",
                                                 "contains_instructions": injected,
                                                 "candidates": [c.__dict__ for c in m.candidates]},
                       next_action=d.next_action, reason=d.reason or read.error, model=read.model,
                       input_tokens=read.usage.input_tokens, output_tokens=read.usage.output_tokens,
                       latency_ms=read.latency_ms, created_at=now, owner=owner)
    s.add(ra)
    await s.flush()

    action_id = None
    draft = None
    if case is not None:
        _event(s, case.id, "reply", f"{label or 'unreadable'} from {email.sender}: {d.reason}", now, owner,
               message_id=msg.id, next_action=d.next_action, rule=explain(d, label, True, injected)["rule"])
        if case.status not in PERSON_SET and d.next_action != "ignore":
            if d.next_action != "wait_until" or case.status in chaser.CHASABLE:
                await _set_state(s, case, owner, CASE_STATUS[d.next_action],
                                 d.wait_until if d.next_action == "wait_until" else None)
            if d.next_action != "wait_until":
                await _supersede_chases(s, case.id, now, owner)
    if d.next_action not in ("ignore", "wait_until"):
        payload = {"reason": d.reason, "facts": d.facts, "label": label, "match_method": method,
                   "from": email.sender, "subject": email.subject}
        if case is not None:
            draft = _draft_for(d.next_action, case, inst, email.sender, d.facts)
            if draft is not None:
                if polish_llm is not None:
                    draft = await drafts.polish(polish_llm, draft, case)
                payload["draft"] = draft.as_dict()
        act = Action(case_id=case.id if case else None, message_id=msg.id, kind=d.next_action, payload=payload,
                     created_at=now, owner=owner)
        s.add(act)
        await s.flush()
        action_id = act.id
        _event(s, case.id if case else None, "action_proposed", f"{d.next_action} (pending a person)", now, owner,
               action_id=act.id)
    await s.commit()
    if action_id is not None:
        dd = draft.as_dict() if draft is not None else {}
        await emit({"type": "draft", "action_id": action_id, "kind": d.next_action,
                    "is_email": draft is not None, "language": dd.get("language"), "subject": dd.get("subject"),
                    "to": dd.get("to"), "case_id": case.id if case else None})
    tin, tout = read.usage.input_tokens, read.usage.output_tokens
    await emit({"type": "done", "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
                "model_ms": read.latency_ms, "tokens": {"in": tin, "out": tout},
                "cost_usd": round((tin * prices[0] + tout * prices[1]) / 1e6, 6),
                "case_id": case.id if case else None, "case_status": case.status if case else None,
                "action_id": action_id, "next_action": d.next_action, "message_id": msg.id})
    return IngestResult(
        message_id=msg.id, analysis_id=ra.id, label=label, case_id=case.id if case else None, match_method=method,
        confidence=conf, next_action=d.next_action, reason=d.reason, details=details, action_id=action_id,
        candidates=[c.__dict__ for c in m.candidates], contains_instructions=injected,
        model=read.model, input_tokens=tin, output_tokens=tout,
        latency_ms=read.latency_ms, error=read.error)


def _parse_dt(raw: str, now: datetime) -> datetime:
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return now
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _parse_received(raw: str, now: datetime) -> date:
    return _parse_dt(raw, now).date() if raw else now.date()


def _inst_by_domain(sender: str, insts: dict[str, Institution]) -> Institution | None:
    dom = domain_of(sender)
    return next((i for i in insts.values() if dom and dom in institution_domains(i)), None)


def _draft_for(kind: str, case: Case, inst: Institution | None, sender: str,
               facts: dict[str, Any]) -> drafts.Draft | None:
    if kind == "send_requested_documents":
        return drafts.template_draft(kind, case, inst, sender, facts=facts)
    if kind in ("send_consent_form", "approve_fee_payment"):
        return drafts.template_draft(kind, case, inst, sender, facts=facts)
    if kind == "resend_to_new_contact":
        return drafts.template_draft(kind, case, inst, facts.get("new_contact"), cc=sender, facts=facts)
    return None


async def _supersede_chases(s: AsyncSession, case_id: str, now: datetime, owner: str | None = None) -> None:
    rows = await s.scalars(select(Action).where(Action.case_id == case_id, Action.status == "pending",
                                                Action.kind.in_(chaser.CHASE_KINDS), scoped(Action.owner, owner)))
    for a in rows:
        a.status, a.decided_by, a.decided_at, a.note = "rejected", "system", now, "superseded: the institution replied"


# ------------------------------------------------------------------ chasing


async def chase_states(s: AsyncSession, owner: str | None = None
                       ) -> list[tuple[chaser.ChaseState, Case, Institution]]:
    cases, insts, reqs = await _load(s, owner)
    acts = (await s.scalars(select(Action).where(Action.kind.in_(chaser.CHASE_KINDS),
                                                 scoped(Action.owner, owner)))).all()
    by_case_req: dict[str, list[chaser.SentRequest]] = {}
    for r in reqs:
        by_case_req.setdefault(r.case_id, []).append(chaser.SentRequest(r.kind, r.sent_at.date(), r.to))
    by_case_act: dict[str, list[chaser.ProposedChase]] = {}
    for a in acts:
        if a.case_id:
            by_case_act.setdefault(a.case_id, []).append(chaser.ProposedChase(a.kind, a.created_at.date(), a.status))
    out = []
    for c in cases:
        inst = insts.get(c.institution_id)
        if inst is None:
            continue
        out.append((chaser.ChaseState(c.id, c.status, inst.typical_response_days, inst.verification_email,
                                      inst.alt_contact_email, inst.country, by_case_req.get(c.id, []),
                                      by_case_act.get(c.id, []), c.wait_until), c, inst))
    return out


def _chase_payload(due: chaser.ChaseDue, case: Case, inst: Institution, st: chaser.ChaseState) -> dict[str, Any]:
    first = chaser.anchor_request(st.requests)
    payload: dict[str, Any] = {"reason": f"no answer after {due.business_days_waited} business days "
                                         f"(typical {inst.typical_response_days})",
                               "stage": due.stage, "anchor": due.anchor.isoformat(), "due_on": due.due_on.isoformat()}
    if due.kind == "escalate":
        payload["task"] = drafts.escalation_task(case, inst, due.business_days_waited)
    else:
        payload["draft"] = drafts.template_draft(due.kind, case, inst, due.to, due.cc, facts={
            "sent_on": first.sent_on.isoformat() if first else ""}).as_dict()
    return payload


async def chase_due(s: AsyncSession, today: date, owner: str | None = None) -> dict[str, list[dict[str, Any]]]:
    due, waiting = [], []
    for st, case, inst in await chase_states(s, owner):
        res = chaser.next_chase(st, today)
        if isinstance(res, chaser.ChaseWait):
            waiting.append({"case_id": case.id, "until": res.until.isoformat()})
        elif isinstance(res, chaser.ChaseDue):
            due.append({"case_id": case.id, "kind": res.kind, "to": res.to, "cc": res.cc,
                        "business_days_waited": res.business_days_waited, **_chase_payload(res, case, inst, st)})
    return {"due": due, "waiting": waiting}


async def run_chase(s: AsyncSession, today: date, now: datetime | None = None, owner: str | None = None) -> list[int]:
    now = now or datetime.combine(today, datetime.min.time(), UTC).replace(hour=8)
    created = []
    for st, case, inst in await chase_states(s, owner):
        res = chaser.next_chase(st, today)
        if isinstance(res, chaser.ChaseDue):
            for old in (await s.scalars(select(Action).where(  # a higher stage replaces an unanswered lower one
                    Action.case_id == case.id, Action.status == "pending", Action.kind.in_(chaser.CHASE_KINDS),
                    scoped(Action.owner, owner)))).all():
                old.status, old.decided_by, old.decided_at = "rejected", "system", now
                old.note = f"superseded by {res.kind}"
            act = Action(case_id=case.id, kind=res.kind, payload=_chase_payload(res, case, inst, st), created_at=now,
                         owner=owner)
            s.add(act)
            await s.flush()
            created.append(act.id)
            _event(s, case.id, "action_proposed", f"{res.kind} (pending a person)", now, owner, action_id=act.id)
    await s.commit()
    return created


# ------------------------------------------------------------------ a person decides


class DecisionError(Exception):
    pass


FOLLOWUP_KINDS = {"send_requested_documents", "send_consent_form", "approve_fee_payment", "resend_to_new_contact"}


async def decide_action(s: AsyncSession, action_id: int, approve: bool, by: str, edited_body: str | None = None,
                        note: str = "", now: datetime | None = None, owner: str | None = None,
                        edited_subject: str | None = None) -> Action:
    now = now or utcnow()
    act = await s.get(Action, action_id)
    if act is None or act.owner != owner:  # a demo visitor reaches only their own actions
        raise DecisionError("not found")
    if act.status != "pending":
        raise DecisionError(f"action is already {act.status}")
    if not by.strip():
        raise DecisionError("decided_by is required: a person decides")
    case = await get_case(s, act.case_id, owner) if act.case_id else None
    act.decided_by, act.decided_at, act.note = by, now, note
    if not approve:
        act.status = "rejected"
        if case is not None and act.kind in ("ready_for_signoff", "human_review_denial"):
            await _set_state(s, case, owner, "needs_person", case.wait_until)
        _event(s, act.case_id, "decision", f"{by} rejected {act.kind}", now, owner, action_id=act.id)
        await s.commit()
        return act
    payload = dict(act.payload or {})
    old = payload.get("draft") or {}
    if old and ((edited_body is not None and edited_body != old.get("body"))
                or (edited_subject is not None and edited_subject != old.get("subject"))):
        payload["draft"] = {**old, "body": old.get("body") if edited_body is None else edited_body,
                            "subject": old.get("subject") if edited_subject is None else edited_subject,
                            "edited": True}
        act.status = "edited"
    else:
        act.status = "approved"
    act.payload = payload
    draft = payload.get("draft")
    if case is not None:
        if act.kind == "ready_for_signoff":
            await _set_state(s, case, owner, "verified", case.wait_until)  # a person's sign-off, with their name
        elif act.kind == "human_review_denial":
            await _set_state(s, case, owner, "not_verified", case.wait_until)
        elif draft and draft.get("to") and (act.kind in chaser.CHASE_KINDS or act.kind in FOLLOWUP_KINDS):
            n = len((await s.scalars(select(Request.id).where(Request.case_id == case.id,
                                                              scoped(Request.owner, owner)))).all())
            kind = act.kind if act.kind in chaser.CHASE_KINDS else "followup"
            rid = f"{case.id}-R{n + 1}"
            if owner is not None:  # request ids are global: keep two visitors' copies apart
                rid += "-" + hashlib.sha1(owner.encode()).hexdigest()[:12]
            s.add(Request(id=rid, case_id=case.id, kind=kind, sent_at=now, to=draft["to"],
                          subject=draft.get("subject", ""), reference=case.id, body=draft.get("body", ""),
                          action_id=act.id, owner=owner))
            _event(s, case.id, "request_sent", f"{kind} to {draft['to']} (sent by {by} from their own mailbox)",
                   now, owner, action_id=act.id)
            if case.status not in PERSON_SET:
                await _set_state(s, case, owner, "awaiting_reply", None)
    _event(s, act.case_id, "decision", f"{by} {act.status} {act.kind}", now, owner, action_id=act.id)
    await s.commit()
    return act
