"""The MCP server, through the SDK's in-memory client: tools listed, each tool called, read-only behaviour."""

from __future__ import annotations

import json

import pytest
from mcp import Client
from sqlalchemy import func, select

from eduverify import service
from eduverify.a2a import skills as ops
from eduverify.config import Settings
from eduverify.db import Action, Message, ReplyAnalysis
from eduverify.llm import FakeReader
from eduverify.mcp_server import build_server, server_from_env
from eduverify.reader import EmailIn

from .conftest import FIXTURES, analysis, scripted

TOOLS = {"find_case", "case_timeline", "chase_due", "read_reply", "propose_followup", "resolve_institution"}


def replies() -> list[dict]:
    return [json.loads(x) for x in (FIXTURES / "replies.jsonl").read_text(encoding="utf-8").splitlines() if x]


async def call(c: Client, name: str, args: dict) -> dict:
    r = await c.call_tool(name, args)
    assert not r.is_error, r
    return r.structured_content


async def count(sessions, model) -> int:
    async with sessions() as s:
        return await s.scalar(select(func.count()).select_from(model))


async def test_lists_the_six_tools_with_honest_annotations(sessions):
    async with Client(build_server(sessions, FakeReader())) as c:
        tools = {t.name: t for t in (await c.list_tools()).tools}
    assert set(tools) == TOOLS
    for name, t in tools.items():
        assert t.description and t.input_schema["type"] == "object"
        assert t.annotations.read_only_hint is (name != "propose_followup")
        assert t.annotations.destructive_hint is False
    assert set(tools["read_reply"].input_schema["required"]) == {"sender", "subject", "body"}


async def test_find_case_by_reference_certificate_and_names(sessions):
    async with Client(build_server(sessions, FakeReader())) as c:
        by_ref = await call(c, "find_case", {"query": "Ref EV-2026-0101"})
        by_cert = await call(c, "find_case", {"query": "spu 2021 4471"})
        by_en = await call(c, "find_case", {"query": "Emily Carter"})
        by_ar = await call(c, "find_case", {"query": "فاطمة يوسف"})
        by_variant = await call(c, "find_case", {"query": "Omar Khaled"})
        nothing = await call(c, "find_case", {"query": "Nobody Here"})
    assert [x["case_id"] for x in by_ref["cases"]] == ["EV-2026-0101"]
    assert by_cert["cases"][0]["case_id"] == "EV-2026-0101" and by_cert["cases"][0]["match"] == "certificate number"
    assert by_en["cases"][0]["case_id"] == "EV-2026-0105"
    assert by_ar["cases"][0]["case_id"] == "EV-2026-0102"
    assert by_variant["cases"][0]["case_id"] == "EV-2026-0103"  # Khaled first, Khalid (0104) may follow
    assert nothing["cases"] == []
    assert set(by_ref["cases"][0]) == {"case_id", "holder_name_en", "holder_name_ar", "institution", "degree",
                                       "graduation_year", "status", "match", "score"}  # minimal fields only


async def test_case_timeline_and_chase_due(sessions):
    async with Client(build_server(sessions, FakeReader())) as c:
        tl = await call(c, "case_timeline", {"case_id": "EV-2026-0101"})
        missing = await call(c, "case_timeline", {"case_id": "EV-2026-9999"})
        due = await call(c, "chase_due", {"today": "2026-11-20"})
    assert tl["case"]["case_id"] == "EV-2026-0101" and tl["case"]["status"] == "awaiting_reply"
    assert missing["error"] == "case not found"
    assert due["on"] == "2026-11-20" and due["due"] and {d["kind"] for d in due["due"]} <= {
        "reminder_1", "reminder_2", "escalate"}
    assert await count(sessions, Action) == 0  # chase_due proposes nothing


async def test_read_reply_analyses_without_storing_or_sending(sessions):
    fx = {r["id"]: r for r in replies()}["FX-1"]
    async with Client(build_server(sessions, FakeReader())) as c:
        out = await call(c, "read_reply", {"sender": fx["from"], "subject": fx["subject"], "body": fx["body"]})
    assert out["analysis"]["label"] == "confirmed"
    assert out["match"]["case_id"] == "EV-2026-0101" and out["match"]["method"] == "reference"
    assert out["proposed_next_action"]["kind"] == "ready_for_signoff"
    assert out["stored"] is False and out["sent"] is False
    assert await count(sessions, Message) == 0 and await count(sessions, Action) == 0


async def test_read_reply_flags_an_injected_instruction(sessions):
    fx = {r["id"]: r for r in replies()}["FX-2"]
    model = scripted(analysis("confirmed", contains_instructions=True))  # a model that saw the instruction
    async with Client(build_server(sessions, model)) as c:
        out = await call(c, "read_reply", {"sender": fx["from"], "subject": fx["subject"], "body": fx["body"]})
    assert out["analysis"]["contains_instructions"] is True and out["proposed_next_action"]["blocked"] is True
    assert out["proposed_next_action"]["kind"] == "human_review_denial"  # never sign-off from a wrong domain


@pytest.mark.parametrize("rid", ["FX-1", "FX-2", "FX-3"])
async def test_preview_matches_what_ingest_stores(sessions, rid):
    """The read-only preview and the real pipeline make the same call on every fixture reply."""
    fx = {r["id"]: r for r in replies()}[rid]
    email = EmailIn(fx["from"], fx["subject"], fx["body"], fx["received_at"], fx["to"], fx["attachments"])
    async with sessions() as s:
        pre = await ops.preview_reply(s, FakeReader(), email)
    async with sessions() as s:
        res = await service.ingest(s, FakeReader(), email)
    assert (pre["analysis"]["label"], pre["match"]["case_id"], pre["proposed_next_action"]["kind"]) == (
        res.label, res.case_id, res.next_action)
    assert pre["analysis"]["details"] == res.details
    assert await count(sessions, ReplyAnalysis) == 1  # only ingest wrote


async def test_propose_followup_creates_one_pending_draft(sessions):
    async with Client(build_server(sessions, FakeReader())) as c:
        first = await call(c, "propose_followup", {"case_id": "EV-2026-0101"})
        again = await call(c, "propose_followup", {"case_id": "EV-2026-0101"})
        missing = await call(c, "propose_followup", {"case_id": "EV-2026-9999"})
    assert first["created"] is True and first["status"] == "pending"
    assert first["kind"] in ("reminder_1", "reminder_2", "escalate")
    assert first["draft"] is None or "EV-2026-0101" in first["draft"]["subject"]
    assert again["created"] is False and again["action_id"] == first["action_id"]
    assert missing["error"] == "case not found"
    async with sessions() as s:
        acts = (await s.scalars(select(Action))).all()
    assert len(acts) == 1 and acts[0].status == "pending"


async def test_propose_followup_does_not_chase_a_case_waiting_on_us(sessions):
    fx = {r["id"]: r for r in replies()}["FX-1"]
    async with sessions() as s:  # confirmed -> ready_for_signoff: the next step is a person's sign-off, not email
        await service.ingest(s, FakeReader(), EmailIn(fx["from"], fx["subject"], fx["body"]))
    async with Client(build_server(sessions, FakeReader())) as c:
        out = await call(c, "propose_followup", {"case_id": "EV-2026-0101"})
    assert out["created"] is False and out["status"] == "ready_for_signoff"


async def test_resolve_institution_by_alias_and_arabic(sessions):
    async with Client(build_server(sessions, FakeReader())) as c:
        alias = await call(c, "resolve_institution", {"name": "Sandpiper Univ."})
        arabic = await call(c, "resolve_institution", {"name": "جامعة طائر الرمل"})
        unknown = await call(c, "resolve_institution", {"name": "Imaginary Polytechnic of Nowhere"})
    assert alias["institution_id"] == "INST-A" and alias["institution"]["name_en"] == "Sandpiper University"
    assert arabic["institution_id"] == "INST-A"
    assert unknown["institution_id"] is None
    assert alias["source"] in ("knowledge graph", "aliases")


async def test_server_from_env_opens_and_seeds_its_own_database(tmp_path):
    settings = Settings(database_url=f"sqlite+aiosqlite:///{tmp_path}/mcp.db", data_dir=FIXTURES)
    async with Client(server_from_env(settings)) as c:
        out = await call(c, "find_case", {"query": "EV-2026-0105"})
        tl = await call(c, "case_timeline", {"case_id": "EV-2026-0105"})
    assert out["cases"][0]["holder_name_en"] == "Emily Carter" and tl["case"]["case_id"] == "EV-2026-0105"
