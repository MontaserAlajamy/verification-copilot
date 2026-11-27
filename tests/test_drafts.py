from __future__ import annotations

import pytest

from eduverify.drafts import EMAIL_KINDS, escalation_task, language_for, missing_fields, polish, template_draft
from eduverify.llm import LLMResponse, ToolCall, Usage
from eduverify.seed import case_from, institution_from, read_json_list

from .conftest import FIXTURES, scripted

INSTS = {i.id: i for i in (institution_from(d) for d in read_json_list(FIXTURES / "institutions.json"))}
CASES = {c.id: c for c in (case_from(d)[0] for d in read_json_list(FIXTURES / "cases.json"))}


def test_language_by_region():
    assert language_for(INSTS["INST-A"]) == "ar"  # UAE
    assert language_for(INSTS["INST-B"]) == "ar"  # Egypt
    assert language_for(INSTS["INST-C"]) == "en"  # UK


@pytest.mark.parametrize("kind", sorted(EMAIL_KINDS))
@pytest.mark.parametrize("case_id", ["EV-2026-0101", "EV-2026-0105"])
def test_every_draft_has_required_fields_in_both_languages(kind, case_id):
    case = CASES[case_id]
    inst = INSTS[case.institution_id]
    d = template_draft(kind, case, inst, "x@u.test", facts={"requested": ["passport"], "amount": 150,
                                                            "currency": "AED", "sent_on": "2026-11-02"})
    assert missing_fields(d.body, case) == []
    assert case.id in d.subject
    assert d.language == language_for(inst)
    for lang in ("en", "ar"):
        assert missing_fields(template_draft(kind, case, inst, "x@u.test", lang=lang).body, case) == []


def test_arabic_draft_is_arabic():
    d = template_draft("reminder_1", CASES["EV-2026-0103"], INSTS["INST-B"], "verify@nilebend.edu.test",
                       facts={"sent_on": "2026-11-01"})
    assert "تذكير" in d.subject and "رقم الشهادة" in d.body and "2026-11-01" in d.body


def test_requested_items_are_listed():
    d = template_draft("send_requested_documents", CASES["EV-2026-0105"], INSTS["INST-C"], "x@u.test",
                       facts={"requested": ["copy of passport", "student ID"]})
    assert "copy of passport, student ID" in d.body


def test_escalation_is_a_task():
    t = escalation_task(CASES["EV-2026-0105"], INSTS["INST-C"], 30)
    assert t["task"] == "call_registrar" and "EV-2026-0105" in t["text"]


async def test_polish_that_drops_a_field_keeps_the_template():
    case = CASES["EV-2026-0105"]
    d = template_draft("reminder_1", case, INSTS["INST-C"], "x@u.test")
    bad = LLMResponse("", [ToolCall("p", "record_draft", {"subject": d.subject, "body": "Dear Registrar, any news?"})],
                      Usage())
    assert (await polish(scripted(bad), d, case)) is d


async def test_polish_that_keeps_fields_is_used():
    case = CASES["EV-2026-0105"]
    d = template_draft("reminder_1", case, INSTS["INST-C"], "x@u.test")
    good = LLMResponse("", [ToolCall("p", "record_draft", {"subject": d.subject, "body": "Hello.\n\n" + d.body})],
                       Usage())
    out = await polish(scripted(good), d, case)
    assert out.polished and out.body.startswith("Hello.")


async def test_polish_failure_keeps_the_template():
    case = CASES["EV-2026-0105"]
    d = template_draft("reminder_1", case, INSTS["INST-C"], "x@u.test")
    assert (await polish(scripted(), d, case)) is d  # the scripted model has nothing to say: it raises
