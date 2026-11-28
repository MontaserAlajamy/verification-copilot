"""A2A: agent cards, JSON-RPC methods and errors, task states, routing through the orchestrator (in process and over
HTTP), the human queue and the hops on the case timeline. Offline: fake reader and fake vision only."""

from __future__ import annotations

import base64
import json

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import select

from eduverify.a2a import Deps, HttpClient, Orchestrator
from eduverify.a2a import protocol as p
from eduverify.api import create_app
from eduverify.config import Settings
from eduverify.db import Action, CaseEvent
from eduverify.documents import build_fake_vision
from eduverify.llm import FakeReader, LLMResponse

from .conftest import FIXTURES


def replies() -> dict[str, dict]:
    rows = [json.loads(x) for x in (FIXTURES / "replies.jsonl").read_text(encoding="utf-8").splitlines() if x]
    return {r["id"]: r for r in rows}


def email(rid: str) -> dict:
    r = replies()[rid]
    return {k: r[k] for k in ("from", "to", "subject", "body", "received_at", "attachments")}


def deps(sessions, vision=None, llm=None) -> Deps:
    return Deps(sessions=sessions, get_llm=lambda: llm or FakeReader(),
                get_vision=lambda: vision or build_fake_vision(FIXTURES), data_dir=FIXTURES)


def send_params(data: dict, task_id: str | None = None, files: list | None = None) -> dict:
    return {"message": p.message("user", [p.data_part(data), *(files or [])], task_id)}


class BrokenVision:
    name = "broken"

    async def complete(self, *a, **k) -> LLMResponse:
        raise RuntimeError("provider down")


# ------------------------------------------------------------------ routing


async def test_clean_document_goes_intake_then_checker_and_is_consistent(sessions):
    orch = Orchestrator(deps(sessions))
    out = await orch.route_document("EV-2026-0101", sample_id="DOC-T001")
    assert [(h["from"], h["to"], h["state"]) for h in out["hops"]] == [
        ("orchestrator", "intake", "completed"), ("intake", "checker", "completed")]
    assert out["intake"]["fields"]["certificate_number"] == "SPU-2021-4471"
    assert out["decision"]["decision"] == "consistent" and out["decision"]["flags"] == []
    assert out["outcome"] == "consistent" and out["human_queue_action_id"] is None
    async with sessions() as s:
        hops = (await s.scalars(select(CaseEvent).where(CaseEvent.kind == "a2a"))).all()
        kinds = [e.kind for e in (await s.scalars(select(CaseEvent).where(CaseEvent.case_id == "EV-2026-0101")))]
    assert [h.data["to"] for h in hops] == ["intake", "checker"] and "document" in kinds


async def test_document_with_red_flags_goes_to_the_human_queue(sessions):
    orch = Orchestrator(deps(sessions))
    out = await orch.route_document("EV-2026-0103", sample_id="DOC-T004")  # belongs to another case
    assert out["decision"]["decision"] == "needs_a_person"
    assert "not_matching_case" in {f["type"] for f in out["decision"]["flags"]}
    assert out["hops"][-1]["to"] == "person" and out["hops"][-1]["state"] == "queued"
    async with sessions() as s:
        act = await s.get(Action, out["human_queue_action_id"])
    assert act.kind == "review_document" and act.status == "pending" and act.case_id == "EV-2026-0103"
    again = await orch.route_document("EV-2026-0103", sample_id="DOC-T004")  # a new document: a new queue item
    assert again["human_queue_action_id"] != out["human_queue_action_id"]


async def test_checker_adds_case_level_flags(sessions):
    orch = Orchestrator(deps(sessions))
    await orch.route_document("EV-2026-0101", sample_id="DOC-T004")  # someone else's certificate filed here first
    out = await orch.route_document("EV-2026-0101", sample_id="DOC-T001")  # clean on its own
    assert out["intake"]["checks"]["flags"] == []
    flags = {f["type"]: f for f in out["decision"]["flags"]}
    assert out["decision"]["decision"] == "needs_a_person" and flags["documents_disagree"]["source"] == "case"


async def test_reply_goes_to_outreach_and_is_logged_on_its_case(sessions):
    orch = Orchestrator(deps(sessions))
    out = await orch.route_reply(email("FX-1"))
    assert out["outcome"] == "completed" and out["hops"][0]["to"] == "outreach"
    assert out["reply"]["label"] == "confirmed" and out["reply"]["next_action"] == "ready_for_signoff"
    assert out["reply"]["case_id"] == "EV-2026-0101" and out["reply"]["action_id"]
    async with sessions() as s:
        act = await s.get(Action, out["reply"]["action_id"])
        hops = (await s.scalars(select(CaseEvent).where(CaseEvent.kind == "a2a"))).all()
    assert act.status == "pending"  # a person signs off; the agent never does
    assert [(h.case_id, h.data["to"]) for h in hops] == [("EV-2026-0101", "outreach")]


async def test_unmatched_reply_completes_without_a_case(sessions):
    out = await Orchestrator(deps(sessions)).route_reply(email("FX-3"))
    assert out["outcome"] == "completed" and out["reply"]["case_id"] is None


async def test_hops_stream_to_a_callback(sessions):
    seen = []

    async def on_hop(h):
        seen.append((h["from"], h["to"], h["state"]))

    await Orchestrator(deps(sessions), on_hop=on_hop).route_document("EV-2026-0101", sample_id="DOC-T001")
    assert seen == [("orchestrator", "intake", "completed"), ("intake", "checker", "completed")]


async def test_a_provider_error_fails_the_task_and_stops_the_route(sessions):
    orch = Orchestrator(deps(sessions, vision=BrokenVision()))
    out = await orch.route_document("EV-2026-0101", data=(FIXTURES / "documents" / "DOC-T001.jpg").read_bytes(),
                                    mime="image/jpeg", filename="DOC-T001.jpg")
    # the extractor turns a provider error into "unreadable", and the checker sends it to a person
    assert out["outcome"] in ("needs_a_person", "failed")
    if out["outcome"] == "failed":
        assert out["hops"][0]["state"] == "failed"


# ------------------------------------------------------------------ task states


async def test_input_required_then_continued_on_the_same_task(sessions):
    intake = Orchestrator(deps(sessions)).agents["intake"]
    t = await intake.handle("send", send_params({"case_id": "EV-2026-0101"}))
    assert t["status"]["state"] == "input-required" and t["kind"] == "task"
    assert "file part or sample_id" in t["status"]["message"]["parts"][0]["text"]
    img = (FIXTURES / "documents" / "DOC-T001.jpg").read_bytes()
    t2 = await intake.handle("send", send_params({"note": "here it is"}, t["id"],
                                                 [p.file_part(img, "image/jpeg", "DOC-T001.jpg")]))
    assert t2["id"] == t["id"] and t2["status"]["state"] == "completed"
    assert t2["metadata"]["transitions"] == ["submitted", "working", "input-required", "working", "completed"]
    assert len(t2["history"]) == 2 and t2["artifacts"][0]["name"] == "intake"
    got = await intake.handle("get", {"id": t["id"], "historyLength": 0})
    assert got["status"]["state"] == "completed" and got["history"] == []


async def test_terminal_task_cannot_continue_or_cancel_but_input_required_can_cancel(sessions):
    agents = Orchestrator(deps(sessions)).agents
    done = await agents["checker"].handle("send", send_params({"case_id": "EV-2026-0101", "document_id": 999}))
    assert done["status"]["state"] == "failed"
    try:
        await agents["checker"].handle("cancel", {"id": done["id"]})
        raise AssertionError("expected TaskNotCancelable")
    except p.A2AError as e:
        assert e.code == p.TASK_NOT_CANCELABLE
    try:
        await agents["checker"].handle("send", send_params({"case_id": "x"}, done["id"]))
        raise AssertionError("expected an error")
    except p.A2AError as e:
        assert e.code == p.UNSUPPORTED_OPERATION
    waiting = await agents["outreach"].handle("send", send_params({"skill": "draft_followup"}))
    assert waiting["status"]["state"] == "input-required"
    canceled = await agents["outreach"].handle("cancel", {"id": waiting["id"]})
    assert canceled["status"]["state"] == "canceled"


async def test_outreach_skills_chase_and_draft(sessions):
    outreach = Orchestrator(deps(sessions)).agents["outreach"]
    chase = await outreach.handle("send", send_params({"skill": "chase_due", "today": "2026-11-20"}))
    draft = await outreach.handle("send", send_params({"skill": "draft_followup", "case_id": "EV-2026-0101"}))
    assert chase["status"]["state"] == "completed" and chase["artifacts"][0]["parts"][0]["data"]["due"]
    d = draft["artifacts"][0]["parts"][0]["data"]
    assert d["status"] == "pending" and d["created"] is True


async def test_tasks_belong_to_their_owner(sessions):
    agent = Orchestrator(deps(sessions)).agents["outreach"]
    t = await agent.handle("send", send_params({"skill": "chase_due", "today": "2026-11-20"}), owner="visitor-aaaa")
    try:
        agent.store.get(t["id"], owner="visitor-bbbb")
        raise AssertionError("another visitor saw the task")
    except p.A2AError as e:
        assert e.code == p.TASK_NOT_FOUND


def test_protocol_v1_wire_form():
    t = p.Task("t1", "c1", "intake")
    t.set(p.COMPLETED, "done")
    t.add_artifact("x", {"a": 1})
    v1 = t.to_wire("1.0")
    assert v1["status"]["state"] == "TASK_STATE_COMPLETED" and "kind" not in json.dumps(v1)
    assert v1["artifacts"][0]["parts"][0] == {"data": {"a": 1}}
    assert p.part_kind({"text": "hi"}) == "text" and p.part_kind({"raw": "AA=="}) == "file"
    assert p.message_files({"parts": [{"raw": base64.b64encode(b"x").decode(), "mediaType": "image/png"}]}) == [
        (b"x", "image/png", "")]


# ------------------------------------------------------------------ HTTP: cards, JSON-RPC, errors


def app_client(tmp_path, **kw) -> TestClient:
    settings = Settings(database_url=f"sqlite+aiosqlite:///{tmp_path}/a2a.db", data_dir=FIXTURES,
                        storage_dir=tmp_path / "store", **kw)
    return TestClient(create_app(settings, llm=FakeReader(), vision=build_fake_vision(FIXTURES)))


def rpc(c: TestClient, agent: str, method: str, params: dict | None = None, rid: int | str = 1, **kw) -> dict:
    r = c.post(f"/a2a/{agent}", json={"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}}, **kw)
    assert r.status_code == 200, r.text
    return r.json()


def test_agent_cards(tmp_path):
    with app_client(tmp_path) as c:
        root = c.get("/.well-known/agent-card.json").json()
        cards = c.get("/a2a").json()
        intake = c.get("/a2a/intake/.well-known/agent-card.json").json()
        assert c.get("/a2a/nope/.well-known/agent-card.json").status_code == 404
    assert root["name"] == "Education Verification Orchestrator" and root["url"].endswith("/a2a/orchestrator")
    assert {s["id"] for s in root["skills"]} == {"route_document", "route_reply"}
    assert [x["url"].rsplit("/", 1)[-1] for x in cards] == ["orchestrator", "intake", "checker", "outreach"]
    for card in cards:
        for key in ("protocolVersion", "name", "description", "url", "version", "capabilities", "skills",
                    "defaultInputModes", "defaultOutputModes", "preferredTransport"):
            assert key in card, key
        assert card["capabilities"]["streaming"] is False and card["skills"]
    assert "image/jpeg" in intake["defaultInputModes"] and intake["skills"][0]["id"] == "extract_document"


def test_message_send_and_tasks_get_over_http(tmp_path):
    with app_client(tmp_path) as c:
        res = rpc(c, "orchestrator", "message/send", send_params({"case_id": "EV-2026-0103",
                                                                  "sample_id": "DOC-T004"}), rid="a")
        assert res["id"] == "a" and res["jsonrpc"] == "2.0"
        task = res["result"]
        route = task["artifacts"][0]["parts"][0]["data"]
        assert task["status"]["state"] == "completed" and route["outcome"] == "needs_a_person"
        got = rpc(c, "orchestrator", "tasks/get", {"id": task["id"]})["result"]
        assert got["id"] == task["id"]
        intake_task = rpc(c, "intake", "GetTask", {"id": route["task_ids"]["intake"]}, headers={"A2A-Version": "1.0"})
        assert intake_task["result"]["status"]["state"] == "TASK_STATE_COMPLETED"
        queue = c.get("/v1/actions?status=pending").json()
        assert any(a["kind"] == "review_document" for a in queue)
        case = c.get("/v1/cases/EV-2026-0103").json()
        assert [e["kind"] for e in case["timeline"]].count("a2a") == 2
        reply = rpc(c, "outreach", "SendMessage", send_params({"skill": "read_reply", **email("FX-1")}))["result"]
        assert reply["artifacts"][0]["parts"][0]["data"]["next_action"] == "ready_for_signoff"


def test_json_rpc_errors(tmp_path):
    with app_client(tmp_path) as c:
        bad_json = c.post("/a2a/intake", content=b"{nope", headers={"content-type": "application/json"}).json()
        assert bad_json["error"]["code"] == p.PARSE_ERROR and bad_json["id"] is None
        no_version = c.post("/a2a/intake", json={"id": 1, "method": "message/send"}).json()
        assert no_version["error"]["code"] == p.INVALID_REQUEST
        assert rpc(c, "intake", "tasks/explode")["error"]["code"] == p.METHOD_NOT_FOUND
        assert rpc(c, "intake", "message/stream", send_params({}))["error"]["code"] == p.UNSUPPORTED_OPERATION
        assert rpc(c, "intake", "tasks/get", {"id": "missing"})["error"]["code"] == p.TASK_NOT_FOUND
        assert rpc(c, "intake", "tasks/get", {})["error"]["code"] == p.INVALID_PARAMS
        assert rpc(c, "intake", "message/send", {})["error"]["code"] == p.INVALID_PARAMS
        bad_part = {"message": {"role": "user", "messageId": "m", "parts": [{"oops": 1}]}}
        assert rpc(c, "intake", "message/send", bad_part)["error"]["code"] == p.INVALID_PARAMS
        uri = {"message": {"role": "user", "messageId": "m", "parts": [
            {"kind": "data", "data": {"case_id": "EV-2026-0101"}},
            {"kind": "file", "file": {"uri": "https://example.org/x.jpg", "mimeType": "image/jpeg"}}]}}
        assert rpc(c, "intake", "message/send", uri)["error"]["code"] == p.CONTENT_TYPE_NOT_SUPPORTED
        assert c.post("/a2a/nobody", json={"jsonrpc": "2.0", "id": 1, "method": "tasks/get"}).status_code == 404


def test_demo_mode_needs_a_session_and_isolates_tasks(tmp_path):
    with app_client(tmp_path, demo_mode=True, demo_today="2026-11-20") as c:
        assert c.post("/a2a/outreach", json={"jsonrpc": "2.0", "id": 1, "method": "tasks/get"}).status_code == 400
        a, b = {"X-Demo-Session": "visitor-aaaa"}, {"X-Demo-Session": "visitor-bbbb"}
        t = rpc(c, "outreach", "message/send", send_params({"skill": "chase_due"}), headers=a)["result"]
        assert t["artifacts"][0]["parts"][0]["data"]["on"] == "2026-11-20"  # the visitor's simulated date
        assert rpc(c, "outreach", "tasks/get", {"id": t["id"]}, headers=b)["error"]["code"] == p.TASK_NOT_FOUND
        assert rpc(c, "outreach", "tasks/get", {"id": t["id"]}, headers=a)["result"]["id"] == t["id"]


async def test_orchestrator_calls_agents_over_http(tmp_path):
    settings = Settings(database_url=f"sqlite+aiosqlite:///{tmp_path}/h.db", data_dir=FIXTURES,
                        storage_dir=tmp_path / "store")
    app = create_app(settings, llm=FakeReader(), vision=build_fake_vision(FIXTURES))
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            clients = {n: HttpClient(f"http://test/a2a/{n}", http) for n in ("intake", "checker", "outreach")}
            orch = Orchestrator(deps(app.state.sessions), clients=clients)
            doc = await orch.route_document("EV-2026-0101", sample_id="DOC-T001")
            rep = await orch.route_reply(email("FX-1"))
    assert doc["outcome"] == "consistent" and doc["decision"]["decision"] == "consistent"
    assert rep["reply"]["next_action"] == "ready_for_signoff"


# ------------------------------------------------------------------ the eval, offline


async def test_a2a_eval_scores_replies_and_documents_offline():
    from eduverify.a2a import evals as a2a_evals
    from eduverify.documents import load_manifest

    items = list(replies().values())
    docs = load_manifest(FIXTURES)
    rows, doc_rows = await a2a_evals.run_all(items, docs, FakeReader(), build_fake_vision(FIXTURES), FIXTURES)
    base = {"field_accuracy": 1.0, "results": [{"doc_id": d["doc_id"], "fields": {"degree": "correct"}}
                                               for d in docs]}
    rep = a2a_evals.summarise(rows, doc_rows, "fake", "fake vision", (0, 0), (0, 0), 0, (None, None),
                              ("direct.json", base))
    assert rep["replies"]["n"] == 3 and rep["replies"]["unsafe_signoffs"] == 0
    assert rep["replies"]["task_states"] == {"completed": 3}
    d = rep["documents"]
    assert d["n"] == 4 and d["field_accuracy"] == 1.0 and d["field_accuracy_delta"] == 0.0
    assert d["checker_decisions"] == {"consistent": 1, "needs_a_person": 3} and d["human_queue"] == 3
    assert d["p95_latency_ms"] >= d["p50_latency_ms"] > 0


def test_counting_llm_enforces_the_budget():
    from eduverify.a2a.evals import CountingLLM

    budget = {"used": 0, "max": 1}
    llm = CountingLLM(FakeReader(), budget)
    msg = [type("M", (), {"content": "<untrusted_email>From: a@b.c\nhi</untrusted_email>"})()]
    import asyncio

    asyncio.run(llm.complete("", msg, []))
    try:
        asyncio.run(llm.complete("", msg, []))
        raise AssertionError("budget not enforced")
    except RuntimeError as e:
        assert "budget" in str(e)
