"""Three A2A agents with narrow contracts, and the base they share.

IntakeAgent    in:  data {case_id, sample_id?} + a file part (JPG/PNG/PDF) or a sample_id
               out: artifact "intake" {document_id, case_id, doc_type, fields, checks{flags, comparisons,
                    resolved_institution, decision}, model, tokens, latency_ms}
               input-required when the case id or the document is missing (send them on the same taskId)
CheckerAgent   in:  data {case_id, document_id}
               out: artifact "decision" {case_id, document_id, decision: consistent | needs_a_person, flags[], reason}
                    It adds case-level checks to the document's own: earlier documents on the case that disagree,
                    an institution that already denied the record. "consistent" is never "verified".
OutreachAgent  in:  data {skill: read_reply, from, subject, body, to?, received_at?, attachments?}
                    | {skill: chase_due, today?} | {skill: draft_followup, case_id, today?}
               out: artifact "reply" (label, case match, next action, pending action id) | "chase" | "followup"
                    Every outbound email is a pending draft: nothing is sent.

Each agent runs a task synchronously inside message/send: submitted -> working -> completed | failed |
input-required. The orchestrator (orchestrator.py) is an A2A agent too and calls these through a client, in
process or over HTTP, with the same messages.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from .. import __version__, documents, service
from ..config import ROOT
from ..db import Document, Institution
from ..extractor import DocumentError, prepare_image, sniff
from ..llm import LLM
from ..reader import EmailIn
from ..service import scoped
from ..storage import Storage
from . import skills as ops
from .protocol import CANCELED as CANCELED_STATE
from .protocol import (
    COMPLETED,
    FAILED,
    INPUT_REQUIRED,
    INVALID_PARAMS,
    TASK_NOT_CANCELABLE,
    TERMINAL,
    UNSUPPORTED_OPERATION,
    WORKING,
    A2AError,
    Skill,
    Task,
    TaskStore,
    agent_card,
    message_data,
    message_files,
    validate_message,
)

OnHop = Callable[[dict[str, Any]], Awaitable[None]]


@dataclass
class Deps:
    """What the agents need from the app. `get_llm` / `get_vision` are called only when a model is needed."""

    sessions: async_sessionmaker
    get_llm: Callable[[], LLM]
    get_vision: Callable[[], LLM]
    storage: Storage | None = None
    data_dir: Path = ROOT / "data"
    cert_formats: dict[str, dict[str, Any]] = field(default_factory=dict)
    threshold: float = 0.85
    prices: tuple[float, float] = (0.0, 0.0)
    vision_prices: tuple[float, float] | None = None
    now: Callable[[], datetime | None] = lambda: None
    polish: bool = False


class Agent:
    name = "agent"
    title = "Agent"
    description = ""
    skills: list[Skill] = []
    input_modes = ["application/json"]

    def __init__(self, deps: Deps, store: TaskStore | None = None) -> None:
        self.deps = deps
        self.store = store or TaskStore()

    def card(self, base_url: str = "http://localhost:8000/") -> dict[str, Any]:
        return agent_card(self.title, self.description, base_url.rstrip("/") + f"/a2a/{self.name}", __version__,
                          self.skills, self.input_modes)

    # -------------------------------------------------- JSON-RPC operations

    async def handle(self, op: str, params: dict[str, Any], owner: str | None = None,
                     version: str = "0.3") -> dict[str, Any]:
        if op == "send":
            task = await self.send(params, owner)
        elif op == "get":
            task = self._get(params, owner)
        elif op == "cancel":
            task = self._get(params, owner)
            if task.state in TERMINAL:
                raise A2AError(TASK_NOT_CANCELABLE, "Task cannot be canceled", {"taskId": task.id,
                                                                                 "state": task.state})
            task.set(CANCELED_STATE, "canceled by the client")
        else:
            raise A2AError(UNSUPPORTED_OPERATION, f"{op} is not supported")
        hl = params.get("historyLength", (params.get("configuration") or {}).get("historyLength"))
        return task.to_wire(version, hl if isinstance(hl, int) and hl >= 0 else None)

    def _get(self, params: dict[str, Any], owner: str | None) -> Task:
        tid = params.get("id") or params.get("name", "").removeprefix("tasks/")
        if not isinstance(tid, str) or not tid:
            raise A2AError(INVALID_PARAMS, "params.id (the task id) is required")
        return self.store.get(tid, owner, self.name)

    async def send(self, params: dict[str, Any], owner: str | None = None) -> Task:
        msg = validate_message(params.get("message"))
        if msg.get("taskId"):
            task = self.store.get(msg["taskId"], owner, self.name)
            if task.state in TERMINAL:
                raise A2AError(UNSUPPORTED_OPERATION, f"Task is {task.state}: start a new task",
                               {"taskId": task.id, "state": task.state})
        else:
            task = self.store.create(self.name, msg.get("contextId"), owner)
        msg["taskId"], msg["contextId"] = task.id, task.context_id
        task.history.append(msg)
        task.set(WORKING)
        t0 = time.perf_counter()
        try:
            await self.run(task, msg, owner)
        except A2AError:
            task.history.pop()
            task.set(FAILED, "invalid input")
            raise
        except Exception as e:  # a model or database error ends the task honestly
            task.set(FAILED, f"{type(e).__name__}: {e}"[:300])
        task.metadata["elapsed_ms"] = round((time.perf_counter() - t0) * 1000, 1)
        if task.state == WORKING:  # an agent that forgot to finish
            task.set(COMPLETED)
        return task

    def gathered(self, task: Task) -> dict[str, Any]:
        """Data from every user message of the task, oldest first (a continuation adds what was missing)."""
        out: dict[str, Any] = {}
        for m in task.history:
            if m.get("role") in ("user", "ROLE_USER"):
                out.update(message_data(m))
        return out

    async def run(self, task: Task, msg: dict[str, Any], owner: str | None) -> None:  # pragma: no cover
        raise NotImplementedError


# ------------------------------------------------------------------ intake


class IntakeAgent(Agent):
    name = "intake"
    title = "Intake Agent"
    description = ("Reads a certificate or transcript (vision model) into printed fields and runs the code checks "
                   "against the case. It never says a degree is verified.")
    input_modes = ["application/json", "image/jpeg", "image/png", "application/pdf"]
    skills = [Skill("extract_document", "Read and check a document",
                    "A document for a case -> extracted fields with confidence, resolved institution, comparisons "
                    "with the case and red flags. The document is stored and filed on the case timeline.",
                    ["documents", "vision", "extraction"],
                    ['{"case_id": "EV-2026-0001", "sample_id": "DOC-0001"}', "data {case_id} + file part"],
                    input_modes)]

    async def run(self, task: Task, msg: dict[str, Any], owner: str | None) -> None:
        data = self.gathered(task)
        files = []
        for m in task.history:
            files = message_files(m) or files
        case_id, sample_id = data.get("case_id"), data.get("sample_id")
        if not case_id or not (files or sample_id):
            missing = [n for n, ok in (("case_id", case_id), ("a file part or sample_id", files or sample_id))
                       if not ok]
            task.set(INPUT_REQUIRED, "send " + " and ".join(missing) + " on this taskId")
            return
        if files:
            original, mime, name = files[-1]
            mime = sniff(original) or mime
        else:
            row = {r["doc_id"]: r for r in documents.load_manifest(self.deps.data_dir)}.get(str(sample_id))
            path = documents.sample_path(self.deps.data_dir, row) if row else None
            if path is None:
                task.set(FAILED, f"sample {sample_id} not found")
                return
            original, name = path.read_bytes(), path.name
            mime = sniff(original) or "image/jpeg"
        try:
            image = prepare_image(original)
        except DocumentError as e:
            task.set(FAILED, str(e))
            return
        vision = self.deps.get_vision()
        async with self.deps.sessions() as s:
            try:
                out = await documents.intake(s, vision, str(case_id), original, image, name, mime,
                                             storage=self.deps.storage, owner=owner,
                                             cert_formats=self.deps.cert_formats,
                                             sample_id=str(sample_id) if sample_id and not files else None,
                                             now=self.deps.now(), prices=self.deps.vision_prices or self.deps.prices)
            except LookupError:
                task.set(FAILED, f"case {case_id} not found")
                return
        checks = out.get("checks") or {}
        task.add_artifact("intake", {
            "document_id": out["document_id"], "case_id": out["case_id"], "doc_type": out["doc_type"],
            "fields": (out.get("extracted") or {}).get("fields"),
            "checks": {"flags": checks.get("flags", []), "comparisons": checks.get("comparisons", []),
                       "resolved_institution": checks.get("resolved_institution"),
                       "decision": checks.get("decision"), "decision_reason": checks.get("decision_reason", "")},
            "model": out.get("model"), "tokens": out.get("tokens"), "latency_ms": out.get("latency_ms"),
            "error": (out.get("extracted") or {}).get("error", "")}, "fields read and checked by code")
        task.set(COMPLETED, f"{out['doc_type'] or 'document'} read: {len(checks.get('flags', []))} flag(s)")


# ------------------------------------------------------------------ checker


class CheckerAgent(Agent):
    name = "checker"
    title = "Checker Agent"
    description = ("Decides whether a document is consistent with its case or needs a person, from the document's "
                   "red flags and case-level checks. Its strongest answer is 'consistent', never 'verified'.")
    skills = [Skill("check_case", "Check a case's consistency",
                    "case_id + document_id -> decision consistent | needs_a_person with every red flag and its "
                    "reason (document flags; earlier documents that disagree; an institution that denied it).",
                    ["red flags", "consistency", "human in the loop"],
                    ['{"case_id": "EV-2026-0001", "document_id": 12}'])]

    async def run(self, task: Task, msg: dict[str, Any], owner: str | None) -> None:
        data = self.gathered(task)
        case_id, doc_id = data.get("case_id"), data.get("document_id")
        if not case_id or doc_id is None:
            task.set(INPUT_REQUIRED, "send case_id and document_id on this taskId")
            return
        async with self.deps.sessions() as s:
            case = await service.get_case(s, str(case_id), owner)
            doc = await s.get(Document, int(doc_id))
            if case is None or doc is None or doc.owner != owner or doc.case_id != case.id:
                task.set(FAILED, "case or document not found")
                return
            others = (await s.scalars(select(Document).where(Document.case_id == case.id, Document.id != doc.id,
                                                            scoped(Document.owner, owner)))).all()
            inst = await s.get(Institution, case.institution_id)
        flags = [{**f, "source": "document"} for f in (doc.checks or {}).get("flags", [])]
        fields = ((doc.extraction or {}).get("fields") or {})
        cert = (fields.get("certificate_number") or "").replace(" ", "").upper()
        for o in others:
            ocert = ((((o.extraction or {}).get("fields") or {}).get("certificate_number")) or "").replace(" ", "")
            if cert and ocert and ocert.upper() != cert:
                flags.append({"type": "documents_disagree", "source": "case", "fields": ["certificate_number"],
                              "reason": f"document {o.id} on this case shows certificate {ocert}, this one {cert}"})
                break
        if case.status in ("review_denial", "not_verified"):
            flags.append({"type": "institution_denied", "source": "case", "fields": [],
                          "reason": f"the case is {case.status}: the institution did not confirm the record"})
        if inst is not None and not inst.accredited and not any(f["type"] == "unaccredited_institution"
                                                                for f in flags):
            flags.append({"type": "unaccredited_institution", "source": "case", "fields": [],
                          "reason": f"{inst.name_en} is not accredited on file"})
        if doc.decision != "consistent_with_case" and not flags:
            flags.append({"type": "document_checks", "source": "document", "fields": [],
                          "reason": (doc.checks or {}).get("decision_reason", "the document checks need a person")})
        decision = "needs_a_person" if flags else "consistent"
        reason = ("; ".join(f["reason"] for f in flags[:4]) if flags else
                  "every printed field agrees with the case and no red flag was raised")
        task.add_artifact("decision", {"case_id": case.id, "document_id": doc.id, "decision": decision,
                                       "flags": flags, "reason": reason,
                                       "rule": "consistent is not verified: a person verifies after the "
                                               "institution confirms"})
        task.set(COMPLETED, f"{decision}: {reason}"[:300])


# ------------------------------------------------------------------ outreach


class OutreachAgent(Agent):
    name = "outreach"
    title = "Outreach Agent"
    description = ("Reads institution replies (match to a case, classify, next step by rule), finds what needs "
                   "chasing and drafts follow-ups. Every email it writes is a pending draft for a person.")
    skills = [
        Skill("read_reply", "Read an institution's reply",
              "from/subject/body -> label, matched case, next action by rule and a pending draft. Stored on the "
              "case; nothing is sent.", ["email", "classification", "matching"],
              ['{"skill": "read_reply", "from": "registrar@example.edu", "subject": "Ref EV-2026-0001", '
               '"body": "We confirm..."}']),
        Skill("chase_due", "What needs chasing", "today? -> reminders, alternate contacts and escalations due "
              "(proposals only)", ["chasing", "sla"], ['{"skill": "chase_due", "today": "2026-12-04"}']),
        Skill("draft_followup", "Draft a follow-up", "case_id -> a pending follow-up draft (reused if one is "
              "pending)", ["drafts", "human in the loop"], ['{"skill": "draft_followup", "case_id": "EV-2026-0001"}']),
    ]

    def _today(self, data: dict[str, Any]) -> date | None:
        if data.get("today"):
            return date.fromisoformat(str(data["today"]))
        now = self.deps.now()  # demo: the visitor's simulated date
        return now.date() if now else None

    async def run(self, task: Task, msg: dict[str, Any], owner: str | None) -> None:
        data = self.gathered(task)
        skill = data.get("skill") or ("read_reply" if data.get("from") else None)
        if skill == "read_reply":
            if not data.get("from") or not (data.get("subject") or data.get("body")):
                task.set(INPUT_REQUIRED, "send from and a subject or body on this taskId")
                return
            email = EmailIn(str(data["from"]), str(data.get("subject", "")), str(data.get("body", "")),
                            str(data.get("received_at", "")), str(data.get("to", "")),
                            [str(a) for a in data.get("attachments") or []])
            llm = self.deps.get_llm()
            async with self.deps.sessions() as s:
                res = await service.ingest(s, llm, email, external_id=data.get("id"), threshold=self.deps.threshold,
                                           polish_llm=llm if self.deps.polish else None, now=self.deps.now(),
                                           owner=owner, prices=self.deps.prices)
            out = {k: getattr(res, k) for k in ("message_id", "label", "case_id", "match_method", "confidence",
                                                "next_action", "reason", "details", "action_id",
                                                "contains_instructions", "model", "input_tokens", "output_tokens",
                                                "latency_ms", "error")}
            task.add_artifact("reply", out, "the reply read, matched and decided by rule; a pending proposal")
            task.set(COMPLETED, f"{res.label or 'unreadable'} -> {res.next_action}"
                     + (f" on {res.case_id}" if res.case_id else " (no case matched)"))
        elif skill == "chase_due":
            today = self._today(data)
            async with self.deps.sessions() as s:
                out = await ops.chase_due(s, today, owner)
            task.add_artifact("chase", out)
            task.set(COMPLETED, f"{len(out['due'])} due, {len(out['waiting'])} waiting")
        elif skill == "draft_followup":
            if not data.get("case_id"):
                task.set(INPUT_REQUIRED, "send case_id on this taskId")
                return
            today = self._today(data)
            async with self.deps.sessions() as s:
                out = await ops.propose_followup(s, str(data["case_id"]), today, owner, self.deps.now())
            if out.get("error"):
                task.set(FAILED, out["error"])
                return
            task.add_artifact("followup", out)
            task.set(COMPLETED, out.get("note") or f"{out.get('kind')} drafted (pending a person)")
        else:
            task.set(INPUT_REQUIRED, "send skill: read_reply | chase_due | draft_followup")
