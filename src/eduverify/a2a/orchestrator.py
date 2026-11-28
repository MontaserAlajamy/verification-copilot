"""The orchestrator: routes work between the three agents over A2A and puts "needs a person" in the human queue.

  new document  -> IntakeAgent (fields + checks) -> CheckerAgent (decision)
                   decision needs_a_person -> a pending Action `review_document` (the human queue)
  new reply     -> OutreachAgent (read, match, next step, pending draft)

It talks to each agent through a client with one method, `send(message, owner) -> task` (A2A wire form):
InProcessClient calls the agent object; HttpClient posts JSON-RPC `message/send` to /a2a/{agent}. Every hop is
written on the case timeline as a CaseEvent (kind "a2a"), and can be streamed with `on_hop`.

The orchestrator is an A2A agent too (/a2a/orchestrator): data {from, subject, body} routes a reply, data
{case_id, sample_id} or a file part routes a document.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any, Protocol

import httpx
from sqlalchemy import select

from ..db import Action, CaseEvent
from .agents import Agent, CheckerAgent, Deps, IntakeAgent, OnHop, OutreachAgent
from .protocol import (
    COMPLETED,
    FAILED,
    INPUT_REQUIRED,
    A2AError,
    Skill,
    Task,
    TaskStore,
    data_part,
    file_part,
    message,
    message_data,
    message_files,
)


class AgentClient(Protocol):
    async def send(self, msg: dict[str, Any], owner: str | None = None) -> dict[str, Any]: ...


class InProcessClient:
    def __init__(self, agent: Agent) -> None:
        self.agent = agent

    async def send(self, msg: dict[str, Any], owner: str | None = None) -> dict[str, Any]:
        return await self.agent.handle("send", {"message": msg}, owner)


class HttpClient:
    """JSON-RPC over HTTP to /a2a/{agent}. `client` may carry an ASGI transport in tests."""

    def __init__(self, url: str, client: httpx.AsyncClient | None = None, headers: dict[str, str] | None = None,
                 timeout: float = 120.0) -> None:
        self.url, self.client, self.headers, self.timeout = url, client, headers or {}, timeout
        self._n = 0

    async def send(self, msg: dict[str, Any], owner: str | None = None) -> dict[str, Any]:
        self._n += 1
        body = {"jsonrpc": "2.0", "id": self._n, "method": "message/send", "params": {"message": msg}}
        headers = dict(self.headers)
        if owner:
            headers["X-Demo-Session"] = owner
        if self.client is not None:
            r = await self.client.post(self.url, json=body, headers=headers, timeout=self.timeout)
        else:
            async with httpx.AsyncClient() as c:
                r = await c.post(self.url, json=body, headers=headers, timeout=self.timeout)
        r.raise_for_status()
        out = r.json()
        if "error" in out:
            raise A2AError(out["error"].get("code", -32603), out["error"].get("message", "error"),
                           out["error"].get("data"))
        return out["result"]


def _state(task: dict[str, Any]) -> str:
    s = (task.get("status") or {}).get("state", "")
    return s.removeprefix("TASK_STATE_").lower().replace("_", "-")


def _artifact(task: dict[str, Any], name: str) -> dict[str, Any] | None:
    for a in reversed(task.get("artifacts") or []):
        if a.get("name") == name:
            return a["parts"][0].get("data")
    return None


def _status_text(task: dict[str, Any]) -> str:
    m = (task.get("status") or {}).get("message") or {}
    return " ".join(p.get("text", "") for p in m.get("parts") or [] if "text" in p)


class Orchestrator(Agent):
    name = "orchestrator"
    title = "Education Verification Orchestrator"
    description = ("Routes a new document to Intake then Checker, a new reply to Outreach, and anything that needs "
                   "a person to the human queue. The AI proposes; a person approves every send and verification.")
    input_modes = ["application/json", "image/jpeg", "image/png", "application/pdf"]
    skills = [Skill("route_document", "New document", "case_id + file part or sample_id -> Intake -> Checker -> "
                    "human queue when it needs a person", ["routing", "documents"],
                    ['{"case_id": "EV-2026-0001", "sample_id": "DOC-0001"}'], input_modes),
              Skill("route_reply", "New reply", "from/subject/body -> Outreach (read, match, next step, pending "
                    "draft)", ["routing", "email"], ['{"from": "registrar@example.edu", "subject": "...", '
                                                     '"body": "..."}'])]

    def __init__(self, deps: Deps, store: TaskStore | None = None,
                 clients: dict[str, AgentClient] | None = None, on_hop: OnHop | None = None) -> None:
        super().__init__(deps, store)
        self.agents = {a.name: a for a in (IntakeAgent(deps, self.store), CheckerAgent(deps, self.store),
                                           OutreachAgent(deps, self.store))}
        self.clients: dict[str, AgentClient] = {n: InProcessClient(a) for n, a in self.agents.items()}
        self.clients.update(clients or {})
        self.on_hop = on_hop

    def cards(self, base_url: str = "http://localhost:8000/") -> list[dict[str, Any]]:
        return [self.card(base_url)] + [a.card(base_url) for a in self.agents.values()]

    # -------------------------------------------------- hops

    async def _hop(self, frm: str, to: str, skill: str, task: dict[str, Any] | None, case_id: str | None,
                   owner: str | None, ms: float = 0.0, error: str = "") -> dict[str, Any]:
        state = _state(task) if task else FAILED
        hop = {"type": "hop", "from": frm, "to": to, "skill": skill, "task_id": task.get("id") if task else None,
               "state": state, "case_id": case_id, "ms": round(ms, 1), "status": error or (_status_text(task)
                                                                                         if task else "")}
        if case_id:
            async with self.deps.sessions() as s:
                s.add(CaseEvent(case_id=case_id, at=self.deps.now() or datetime.now(UTC), kind="a2a", owner=owner,
                                text=f"{frm} → {to}: {skill} ({state})",
                                data={k: hop[k] for k in ("from", "to", "skill", "task_id", "state", "ms")}))
                await s.commit()
        if self.on_hop is not None:
            await self.on_hop(hop)
        return hop

    async def _call(self, frm: str, to: str, skill: str, msg: dict[str, Any], case_id: str | None,
                    owner: str | None) -> tuple[dict[str, Any] | None, dict[str, Any]]:
        t0 = time.perf_counter()
        try:
            task = await self.clients[to].send(msg, owner)
        except Exception as e:
            hop = await self._hop(frm, to, skill, None, case_id, owner, (time.perf_counter() - t0) * 1000,
                                  f"{type(e).__name__}: {e}"[:300])
            return None, hop
        return task, await self._hop(frm, to, skill, task, case_id, owner, (time.perf_counter() - t0) * 1000)

    # -------------------------------------------------- routes

    async def route_document(self, case_id: str, *, sample_id: str | None = None, data: bytes | None = None,
                             mime: str = "", filename: str = "", owner: str | None = None,
                             frm: str = "orchestrator") -> dict[str, Any]:
        parts: list[dict[str, Any]] = [data_part({"case_id": case_id, **({"sample_id": sample_id} if sample_id
                                                                          else {})})]
        if data is not None:
            parts.append(file_part(data, mime, filename))
        hops, tasks = [], {}
        intake, hop = await self._call(frm, "intake", "extract_document", message("user", parts), case_id, owner)
        hops.append(hop)
        tasks["intake"] = intake
        out: dict[str, Any] = {"route": "document", "case_id": case_id, "hops": hops, "tasks": tasks,
                               "intake": _artifact(intake, "intake") if intake else None, "decision": None,
                               "human_queue_action_id": None}
        if intake is None or _state(intake) != COMPLETED:
            out["outcome"] = _state(intake) if intake else FAILED
            return out
        doc_id = out["intake"]["document_id"]
        checker, hop = await self._call("intake", "checker", "check_case",
                                        message("user", [data_part({"case_id": case_id, "document_id": doc_id})]),
                                        case_id, owner)
        hops.append(hop)
        tasks["checker"] = checker
        dec = _artifact(checker, "decision") if checker and _state(checker) == COMPLETED else None
        out["decision"] = dec
        if dec is None:
            out["outcome"] = _state(checker) if checker else FAILED
            return out
        if dec["decision"] == "needs_a_person":
            out["human_queue_action_id"] = await self._queue_for_person(case_id, doc_id, dec, tasks, owner)
            hops.append(await self._hop("checker", "person", "review_document", None, None, owner)
                        | {"state": "queued", "case_id": case_id})
        out["outcome"] = dec["decision"]
        return out

    async def _queue_for_person(self, case_id: str, doc_id: int, dec: dict[str, Any], tasks: dict[str, Any],
                                owner: str | None) -> int:
        now = self.deps.now() or datetime.now(UTC)
        async with self.deps.sessions() as s:
            for a in (await s.scalars(select(Action).where(Action.case_id == case_id, Action.kind == "review_document",
                                                           Action.status == "pending"))).all():
                if (a.payload or {}).get("document_id") == doc_id and a.owner == owner:
                    return a.id
            act = Action(case_id=case_id, kind="review_document", created_at=now, owner=owner, payload={
                "document_id": doc_id, "reason": dec["reason"], "flags": dec["flags"],
                "tasks": {k: v.get("id") for k, v in tasks.items() if v},
                "task": {"task": "review_document", "text": f"Review document {doc_id} on {case_id}: {dec['reason']}"}})
            s.add(act)
            await s.flush()
            s.add(CaseEvent(case_id=case_id, at=now, kind="action_proposed", owner=owner,
                            text="review_document (pending a person)", data={"action_id": act.id, "via": "a2a"}))
            await s.commit()
            return act.id

    async def route_reply(self, email: dict[str, Any], owner: str | None = None,
                          frm: str = "orchestrator") -> dict[str, Any]:
        msg = message("user", [data_part({"skill": "read_reply", **email})])
        task, hop = await self._call(frm, "outreach", "read_reply", msg, None, owner)
        reply = _artifact(task, "reply") if task else None
        if reply and reply.get("case_id"):  # the case is known only after the reply was matched
            async with self.deps.sessions() as s:
                s.add(CaseEvent(case_id=reply["case_id"], at=self.deps.now() or datetime.now(UTC), kind="a2a",
                                owner=owner, text=f"{frm} → outreach: read_reply ({hop['state']})",
                                data={k: hop[k] for k in ("from", "to", "skill", "task_id", "state", "ms")}))
                await s.commit()
            hop["case_id"] = reply["case_id"]
        return {"route": "reply", "hops": [hop], "tasks": {"outreach": task}, "reply": reply,
                "outcome": _state(task) if task else FAILED}

    # -------------------------------------------------- as an A2A agent

    async def run(self, task: Task, msg: dict[str, Any], owner: str | None) -> None:
        data = self.gathered(task)
        files = []
        for m in task.history:
            files = message_files(m) or files
        if data.get("from"):
            res = await self.route_reply({k: v for k, v in data.items() if k not in ("skill", "text")}, owner,
                                         frm="orchestrator")
        elif data.get("case_id") and (files or data.get("sample_id")):
            f = files[-1] if files else None
            res = await self.route_document(str(data["case_id"]), sample_id=data.get("sample_id") if not f else None,
                                            data=f[0] if f else None, mime=f[1] if f else "",
                                            filename=f[2] if f else "", owner=owner)
        else:
            task.set(INPUT_REQUIRED, "send a reply (from, subject, body) or a document (case_id + file part or "
                                     "sample_id) on this taskId")
            return
        summary = {k: v for k, v in res.items() if k != "tasks"}
        summary["task_ids"] = {k: v.get("id") for k, v in res["tasks"].items() if v}
        task.add_artifact("route", summary)
        if res["outcome"] in (FAILED, INPUT_REQUIRED):
            task.set(FAILED, f"the {res['route']} route stopped: " + "; ".join(h["status"] for h in res["hops"]))
        else:
            task.set(COMPLETED, f"{res['route']}: {res['outcome']}")


__all__ = ["HttpClient", "InProcessClient", "Orchestrator", "message_data"]
