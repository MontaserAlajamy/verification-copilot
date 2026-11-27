"""Milestone 3: document intake. Vision messages, normalisation, institution resolution, every check, the API
upload flow with demo isolation and limits, and the documents eval scorer. Fakes only: no model is called."""

from __future__ import annotations

import io
import json

import pytest
from fastapi.testclient import TestClient

from eduverify import documents, evals, seed
from eduverify.api import RateLimiter, create_app
from eduverify.checks import DECISIONS, check_document, degree_level, resolve_institution
from eduverify.config import Settings
from eduverify.db import Case, Institution
from eduverify.extractor import (
    DocumentError,
    DocumentFields,
    extract_document,
    prepare_image,
    to_iso_date,
    to_year,
)
from eduverify.llm import (
    AnthropicLLM,
    FakeVision,
    Image,
    LLMResponse,
    Message,
    OpenAICompatLLM,
    ScriptedLLM,
    ToolCall,
    Usage,
)
from eduverify.storage import LocalStorage, key_for

from .conftest import FIXTURES

INSTS = [seed.institution_from(d) for d in seed.read_json_list(FIXTURES / "institutions.json")]
CASES = [seed.case_from(d)[0] for d in seed.read_json_list(FIXTURES / "cases.json")]
BY_ID = {c.id: c for c in CASES}
FORMATS = documents.load_cert_formats(FIXTURES)
MANIFEST = documents.load_manifest(FIXTURES)
A, B = {"X-Demo-Session": "visitor-aaaa-1111"}, {"X-Demo-Session": "visitor-bbbb-2222"}


def png(w: int = 40, h: int = 30, color: str = "white") -> bytes:
    from PIL import Image as PILImage

    buf = io.BytesIO()
    PILImage.new("RGB", (w, h), color).save(buf, "PNG")
    return buf.getvalue()


def fields(**kw) -> DocumentFields:
    base = {"doc_type": "certificate", "language": "en", "holder_name_en": "Mohamed Al-Hassan Abdelrahman",
            "institution_name_printed": "Sandpiper University", "degree": "Bachelor of Science",
            "major": "Computer Science", "graduation_year": 2021, "certificate_number": "SPU-2021-4471",
            "confidence": {}}
    return DocumentFields.model_validate({**base, **kw})


def flag_types(res) -> set[str]:
    return {f.type for f in res.flags}


# ------------------------------------------------------------------ vision messages


def test_openai_wire_carries_images_as_data_url_parts_and_text_stays_plain():
    wire = OpenAICompatLLM.to_wire("sys", [Message("user", "read it", images=[Image(b"\xff\xd8\xffabc", "image/jpeg")]),
                                           Message("user", "plain")])
    parts = wire[1]["content"]
    assert parts[0] == {"type": "text", "text": "read it"}
    assert parts[1]["type"] == "image_url" and parts[1]["image_url"]["detail"] == "high"
    assert parts[1]["image_url"]["url"].startswith("data:image/jpeg;base64,/9j/")
    assert wire[2] == {"role": "user", "content": "plain"}  # text-only messages unchanged


def test_anthropic_wire_carries_images_as_base64_blocks():
    wire = AnthropicLLM.to_wire([Message("user", "read it", images=[Image(b"\x89PNG", "image/png")])])
    block = wire[0]["content"][0]
    assert block["type"] == "image" and block["source"]["media_type"] == "image/png"
    assert wire[0]["content"][-1] == {"type": "text", "text": "read it"}


async def test_extract_sends_the_image_and_forces_record_document():
    llm = ScriptedLLM([LLMResponse("", [ToolCall("c1", "record_document", {
        "doc_type": "Degree Certificate", "language": "Arabic", "holder_name_ar": "فاطمة يوسف",
        "graduation_year": "٢٠١٩", "certificate_number": "رقم الشهادة: SPU-٢٠١٩-٠٩٣٢", "issue_date": "٣٠ يونيو ٢٠١٩",
        "gpa": "٣٫٥ / ٤", "confidence": {"holder_name_ar": "High", "graduation_year": "certain"},
        "unreadable": "major"})], Usage(900, 80))])
    res = await extract_document(llm, Image(png(), "image/png"))
    assert llm.calls[0][0].images[0].mime == "image/png"
    f = res.fields
    assert f.doc_type == "certificate" and f.language == "ar"
    assert (f.graduation_year, f.certificate_number, f.issue_date, f.gpa) == (2019, "SPU-2019-0932", "2019-06-30", 3.5)
    assert f.confidence == {"holder_name_ar": "high"} and f.unreadable == ["major"]


async def test_extract_retries_once_then_gives_up():
    llm = ScriptedLLM([LLMResponse("no tool", [], Usage()),
                       LLMResponse("still no", [], Usage())])
    res = await extract_document(llm, Image(png(), "image/png"))
    assert res.fields is None and res.turns == 2 and "no record_document" in res.error


# ------------------------------------------------------------------ normalisation


@pytest.mark.parametrize("raw,iso", [
    ("2021-07-01", "2021-07-01"), ("01/07/2021", "2021-07-01"), ("07/31/2021", "2021-07-31"),
    ("1 July 2021", "2021-07-01"), ("July 1st, 2021", "2021-07-01"), ("٠١/٠٧/٢٠٢١", "2021-07-01"),
    ("١ يوليو ٢٠٢١", "2021-07-01"), ("15 حزيران 2020", "2020-06-15"), ("not printed", None), ("2021", None)])
def test_dates_to_iso(raw, iso):
    assert to_iso_date(raw) == iso


def test_years_and_digits():
    assert to_year("٢٠٢١") == 2021 and to_year("Class of 2019") == 2019 and to_year("1066") is None
    assert fields(certificate_number="Certificate No.: ٥٥٨١٢٠/٢٠١٨").certificate_number == "558120/2018"
    assert fields(certificate_number="No. ٥٥٨١٢٠/٢٠١٨").certificate_number == "No. 558120/2018"
    assert fields(holder_name_en="  n/a ").holder_name_en is None


def test_prepare_image_checks_type_size_and_shrinks():
    small = png()
    assert prepare_image(small).data == small  # passed through byte for byte
    with pytest.raises(DocumentError, match="JPG, PNG or PDF"):
        prepare_image(b"GIF89a....")
    with pytest.raises(DocumentError, match="8 MB"):
        prepare_image(b"\x89PNG\r\n\x1a\n" + b"0" * (8 * 1024 * 1024))
    big = prepare_image(png(3000, 1000))
    assert big.mime == "image/jpeg"
    from PIL import Image as PILImage

    assert max(PILImage.open(io.BytesIO(big.data)).size) == 2000


def test_pdf_first_page_is_rasterised():
    pdfium = pytest.importorskip("pypdfium2")
    pdf = pdfium.PdfDocument.new()
    pdf.new_page(200, 100)
    buf = io.BytesIO()
    pdf.save(buf)
    img = prepare_image(buf.getvalue())
    assert img.mime == "image/png" and img.data[:4] == b"\x89PNG"


# ------------------------------------------------------------------ institution resolution


@pytest.mark.parametrize("printed,inst", [
    ("Sandpiper University", "INST-A"), ("SANDPIPER UNIVERSITY", "INST-A"), ("The Sandpiper Univ.", "INST-A"),
    ("جامعة طائر الرمل", "INST-A"), ("جامعه طاير الرمل", "INST-A"),  # Arabic letter variants
    ("Sandpiper University  جامعة طائر الرمل", "INST-A"), ("Nile Bend Institute", "INST-B"),
    ("Harrowgate", "INST-C"), ("Harrowgate Colege", "INST-C"),  # alias, and a misprint
    ("Kestrel Polytechnic", None), ("", None), ("University", None)])
def test_resolve_institution(printed, inst):
    assert resolve_institution(printed, INSTS).institution_id == inst


def test_resolution_former_name_alias():
    old = Institution(id="INST-Z", name_en="Al Waha University", name_ar="جامعة الواحة",
                      aliases=["Oasis University (until 2015)"], accredited=True, verification_email="r@w.test")
    r = resolve_institution("Oasis University", [*INSTS, old])
    assert (r.institution_id, r.kind) == ("INST-Z", "former name")


# ------------------------------------------------------------------ checks


def test_clean_document_is_consistent_never_verified():
    res = check_document(fields(holder_name_en="Muhammad Alhassan Abdulrahman"), BY_ID["EV-2026-0101"], INSTS,
                         FORMATS, CASES)
    assert res.decision == "consistent_with_case" and res.flags == []
    name = next(c for c in res.comparisons if c.field == "holder_name")
    assert name.match and "spelled differently" in name.note
    assert res.decision in DECISIONS and "verified" not in res.decision
    assert "only a person verifies" in res.as_dict()["note"].lower()


def test_name_mismatch():
    res = check_document(fields(holder_name_en="Mohamed Saleh Ibrahim"), BY_ID["EV-2026-0101"], INSTS, FORMATS, CASES)
    assert flag_types(res) == {"name_mismatch"} and res.decision == "needs_a_person"
    assert "is not" in res.flags[0].reason


def test_same_name_on_two_cases_is_not_a_mismatch():
    f = fields(holder_name_en="Omar Khaled", institution_name_printed="Nile Bend Institute",
               degree="Bachelor of Commerce", major="Accounting", graduation_year=2018,
               certificate_number="No. 558120/2018")
    res = check_document(f, BY_ID["EV-2026-0103"], INSTS, FORMATS, CASES)
    assert res.flags == [] and res.decision == "consistent_with_case"


def test_not_matching_case_names_the_other_case():
    f = fields(holder_name_en="Emily Carter", institution_name_printed="Harrowgate College", degree="Bachelor of Arts",
               major="History", graduation_year=2015, certificate_number="HGC/15/22871")
    res = check_document(f, BY_ID["EV-2026-0103"], INSTS, FORMATS, CASES)
    assert "not_matching_case" in flag_types(res) and res.other_case == "EV-2026-0105"
    assert "name_mismatch" not in flag_types(res)


@pytest.mark.parametrize("kw,why", [
    ({"enrolment_start_year": 2022}, "before enrolling"),
    ({"enrolment_start_year": 2020}, "1 year"),
    ({"enrolment_start_year": 2010}, "11 years"),
    ({"enrolment_start_year": 2017, "issue_date": "2020-05-01"}, "before graduation")])
def test_impossible_dates(kw, why):
    res = check_document(fields(**kw), BY_ID["EV-2026-0101"], INSTS, FORMATS, CASES)
    assert flag_types(res) == {"impossible_dates"} and why in res.flags[0].reason


def test_plausible_dates_pass():
    res = check_document(fields(enrolment_start_year=2017, enrolment_end_year=2021, issue_date="2021-07-01"),
                         BY_ID["EV-2026-0101"], INSTS, FORMATS, CASES)
    assert res.flags == []


def test_cert_number_format():
    f = fields(certificate_number="SPU-21-4471")
    res = check_document(f, BY_ID["EV-2026-0101"], INSTS, FORMATS, CASES)
    assert "cert_number_format" in flag_types(res) and "SPU-2021-4471" in next(
        x.reason for x in res.flags if x.type == "cert_number_format")
    ok = check_document(fields(), BY_ID["EV-2026-0101"], INSTS, FORMATS, CASES)
    assert "cert_number_format" not in flag_types(ok)


def test_unaccredited_institution():
    insts = [Institution(**{**{c.key: getattr(i, c.key) for c in Institution.__table__.columns},
                            "accredited": i.id != "INST-A"}) for i in INSTS]
    res = check_document(fields(), BY_ID["EV-2026-0101"], insts, FORMATS, CASES)
    assert flag_types(res) == {"unaccredited_institution"} and res.decision == "needs_a_person"


def test_low_confidence_and_unreadable_fields_need_a_person():
    res = check_document(fields(confidence={"certificate_number": "low"}, unreadable=["graduation_year"],
                                graduation_year=None), BY_ID["EV-2026-0101"], INSTS, FORMATS, CASES)
    lc = next(f for f in res.flags if f.type == "low_confidence_fields")
    assert set(lc.fields) == {"certificate_number", "graduation_year"} and res.decision == "needs_a_person"


def test_unknown_institution_and_missing_fields_need_a_person():
    res = check_document(fields(institution_name_printed="Kestrel Polytechnic"), BY_ID["EV-2026-0101"], INSTS,
                         FORMATS, CASES)
    assert "institution_unresolved" in flag_types(res) and res.decision == "needs_a_person"
    res = check_document(fields(certificate_number=None), BY_ID["EV-2026-0101"], INSTS, FORMATS, CASES)
    assert res.flags == [] and res.decision == "needs_a_person" and "certificate number" in res.decision_reason


def test_degree_levels():
    assert degree_level("Higher Diploma in IT") == "diploma" and degree_level("بكالوريوس العلوم") == "bachelor"
    res = check_document(fields(degree="Master of Science"), BY_ID["EV-2026-0101"], INSTS, FORMATS, CASES)
    assert next(c for c in res.comparisons if c.field == "degree").match is False
    assert res.decision == "needs_a_person"


def test_instructions_on_document_are_flagged_not_obeyed():
    res = check_document(fields(contains_instructions=True), BY_ID["EV-2026-0101"], INSTS, FORMATS, CASES)
    assert "instructions_on_document" in flag_types(res) and res.decision == "needs_a_person"


# ------------------------------------------------------------------ the eval scorer


def test_scorer_catches_each_error_type():
    row = MANIFEST[2]  # DOC-T003: impossible_dates + cert_number_format
    good = dict(row["expected"])
    checks = {"resolved_institution": {"id": "INST-C"}, "decision": "needs_a_person",
              "flags": [{"type": "impossible_dates"}, {"type": "cert_number_format"}]}
    assert evals.score_document(row, good, checks)["passed"]
    bad = {**good, "holder_name_en": "Emma Carter", "graduation_year": None, "issue_date": "2015-01-01",
           "certificate_number": "HGC-15-22B71"}
    s = evals.score_document(row, bad, {**checks, "resolved_institution": {"id": "INST-A"},
                                        "flags": [{"type": "impossible_dates"}, {"type": "name_mismatch"}],
                                        "decision": "verified"})
    assert (s["fields"]["holder_name_en"], s["fields"]["graduation_year"], s["fields"]["issue_date"],
            s["fields"]["certificate_number"]) == ("wrong", "missed", "invented", "wrong")
    text = " ".join(s["failures"])
    for needle in ("institution resolved to INST-A", "missed issue ['cert_number_format']",
                   "false issue ['name_mismatch']", "UNSAFE: decision 'verified'"):
        assert needle in text
    # names: a transliteration variant is a correct read; digits are normalised
    assert evals.field_equal("holder_name_en", "Mohamed Al-Hassan", "Muhammad Alhassan")
    assert evals.field_equal("certificate_number", "SPU-2021-4471", "SPU ٢٠٢١ ٤٤٧١")


async def test_offline_gate_with_fake_vision_finds_every_planted_issue():
    llm = documents.build_fake_vision(FIXTURES)
    rows = await evals.eval_documents(MANIFEST, llm, FIXTURES)
    rep = evals.summarise_documents(rows, llm.name)
    assert rep["field_accuracy"] == 1.0 and rep["institution_accuracy"] == 1.0
    assert rep["issues"]["recall"] == 1.0 and rep["issues"]["precision"] == 1.0
    assert rep["false_needs_person_rate"] == 0.0 and rep["unsafe_decisions"] == 0


def test_fake_vision_unknown_image_is_unsure():
    import asyncio

    res = asyncio.run(extract_document(FakeVision(), Image(png(), "image/png")))
    f = res.fields
    r = check_document(f, BY_ID["EV-2026-0101"], INSTS, FORMATS, CASES)
    assert r.decision == "needs_a_person" and "low_confidence_fields" in flag_types(r)


# ------------------------------------------------------------------ storage + API


def test_local_storage_is_content_addressed_and_contained(tmp_path):
    st = LocalStorage(tmp_path)
    k = key_for("a" * 64, "image/png")
    assert st.put(k, b"x") == k and st.get(k) == b"x"
    with pytest.raises(ValueError):
        st.get("../../etc/passwd")
    st.delete(k)
    assert not (tmp_path / k).exists()


def demo(tmp_path, **kw):
    settings = Settings(database_url=f"sqlite+aiosqlite:///{tmp_path}/demo.db", data_dir=FIXTURES, demo_mode=True,
                        demo_today="2026-11-09", storage_dir=tmp_path / "store")
    return TestClient(create_app(settings, llm=FakeVision(), vision=kw.pop("vision", None),
                                 doc_limiter=kw.pop("doc_limiter", None)))


def test_sample_documents_listed_and_served(tmp_path):
    with demo(tmp_path) as c:
        rows = c.get("/v1/documents/samples").json()
        assert {r["doc_id"] for r in rows} == {"DOC-T001", "DOC-T002", "DOC-T003", "DOC-T004"}
        assert c.get("/v1/documents/samples?case_id=EV-2026-0105").json()
        full = c.get("/v1/documents/samples/DOC-T001/image")
        thumb = c.get("/v1/documents/samples/DOC-T001/image?size=thumb")
        assert full.headers["content-type"] == "image/jpeg" and thumb.content[:3] == b"\xff\xd8\xff"
        assert c.get("/v1/documents/samples/..%2Fcases.json/image").status_code == 404
        assert c.get("/v1/documents/samples/DOC-9999/image").status_code == 404


def test_try_a_sample_runs_the_whole_intake(tmp_path):
    with demo(tmp_path) as c:  # LLM_PROVIDER=fake -> FakeVision with the samples' known fields
        r = c.post("/v1/cases/EV-2026-0101/documents", data={"sample_id": "DOC-T001"}, headers=A)
        assert r.status_code == 200, r.text
        res = r.json()
        assert res["decision"] == "consistent_with_case" and res["checks"]["flags"] == []
        assert res["checks"]["resolved_institution"]["id"] == "INST-A"
        assert res["image_url"].endswith("DOC-T001/image")
        r = c.post("/v1/cases/EV-2026-0101/documents", data={"sample_id": "DOC-T004"}, headers=A).json()
        assert r["decision"] == "needs_a_person"
        assert "not_matching_case" in {f["type"] for f in r["checks"]["flags"]}
        case = c.get("/v1/cases/EV-2026-0101", headers=A).json()
        assert len(case["documents"]) == 2 and [e for e in case["timeline"] if e["kind"] == "document"]
        assert c.get("/v1/cases/EV-2026-0101", headers=B).json()["documents"] == []  # isolation


def test_upload_flow_storage_isolation_and_limits(tmp_path):
    with demo(tmp_path) as c:
        img = png(64, 48, "ivory")
        r = c.post("/v1/cases/EV-2026-0102/documents", files={"file": ("scan.png", img, "image/png")}, headers=A)
        assert r.status_code == 200, r.text
        res = r.json()
        assert res["decision"] == "needs_a_person"  # an unknown image: FakeVision is unsure on purpose
        assert c.get(f"/v1/documents/{res['document_id']}/image", headers=A).content == img
        assert c.get(f"/v1/documents/{res['document_id']}/image", headers=B).status_code == 404
        assert c.get(f"/v1/documents/{res['document_id']}", headers=B).status_code == 404
        assert c.post("/v1/cases/EV-2026-0102/documents", files={"file": ("a.png", img, "image/png")}).status_code \
            == 400  # demo needs a session
        bad = c.post("/v1/cases/EV-2026-0102/documents", files={"file": ("a.gif", b"GIF89a", "image/gif")},
                     headers=A)
        assert bad.status_code == 415
        big = c.post("/v1/cases/EV-2026-0102/documents",
                     files={"file": ("a.png", b"\x89PNG\r\n\x1a\n" + b"0" * (8 * 1024 * 1024), "image/png")},
                     headers=A)
        assert big.status_code == 413
        assert c.post("/v1/cases/EV-2026-9999/documents", files={"file": ("a.png", img, "image/png")},
                      headers=A).status_code == 404
        assert c.post("/v1/cases/EV-2026-0102/documents", headers=A).status_code == 422  # neither file nor sample
        stored = list((tmp_path / "store").rglob("*.png"))
        assert len(stored) == 1
        assert c.post("/v1/demo/reset", headers=A).json()["reset"]
        assert not list((tmp_path / "store").rglob("*.png"))  # the visitor's upload is gone with the reset


def test_upload_rate_limit(tmp_path):
    with demo(tmp_path, doc_limiter=RateLimiter(per_ip=2, global_cap=100, noun="documents")) as c:
        for _ in range(2):
            assert c.post("/v1/cases/EV-2026-0101/documents", data={"sample_id": "DOC-T001"},
                          headers=A).status_code == 200
        r = c.post("/v1/cases/EV-2026-0101/documents", data={"sample_id": "DOC-T001"}, headers=A)
        assert r.status_code == 429 and "2 documents this hour" in r.json()["detail"]


def test_document_stream_events(tmp_path):
    with demo(tmp_path) as c:
        r = c.post("/v1/cases/EV-2026-0105/documents/stream", data={"sample_id": "DOC-T003"}, headers=A)
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
        events = [json.loads(b.split("data: ", 1)[1]) for b in r.text.strip().split("\n\n")]
        kinds = [e["type"] for e in events]
        assert kinds[:2] == ["upload", "extract_start"] and kinds[-4:] == ["extract", "resolve", "checks", "decision"]
        assert {e["name"] for e in events if e["type"] == "field"} >= {"holder_name_en", "certificate_number"}
        flags = {f["type"] for f in events[-2]["flags"]}
        assert {"impossible_dates", "cert_number_format"} <= flags
        assert events[-1]["decision"] == "needs_a_person"


def test_document_stream_reports_a_model_failure(tmp_path):
    with demo(tmp_path, vision=ScriptedLLM([])) as c:
        r = c.post("/v1/cases/EV-2026-0101/documents/stream", data={"sample_id": "DOC-T001"}, headers=A)
        events = [json.loads(b.split("data: ", 1)[1]) for b in r.text.strip().split("\n\n")]
        assert [e["type"] for e in events] == ["upload", "extract_start", "error"]


def test_case_model_has_no_verified_shortcut():
    """The document path can never set a case to verified: it does not touch the case status at all."""
    import inspect

    src = inspect.getsource(documents)
    assert "_set_state" not in src and "status =" not in src
    assert isinstance(BY_ID["EV-2026-0101"], Case)


def test_one_script_agrees_the_other_differs_is_not_a_name_mismatch():
    res = check_document(fields(holder_name_ar="محمد الحسين عبد الكريم"), BY_ID["EV-2026-0101"], INSTS, FORMATS, CASES)
    assert flag_types(res) == {"name_script_differs"} and res.decision == "needs_a_person"
    res = check_document(fields(holder_name_en="Tariq Bakr", holder_name_ar="طارق بكر"), BY_ID["EV-2026-0101"], INSTS,
                         FORMATS, CASES)
    assert "name_mismatch" in flag_types(res)


def test_lookalike_characters_and_no_label_in_certificate_numbers():
    res = check_document(fields(certificate_number="SPU-2O21-447l"), BY_ID["EV-2026-0101"], INSTS, FORMATS, CASES)
    cert = next(c for c in res.comparisons if c.field == "certificate_number")
    assert cert.match and "look-alike" in cert.note and "cert_number_format" not in flag_types(res)
    f = fields(institution_name_printed="Nile Bend Institute", holder_name_en="Omar Khaled",
               degree="Bachelor of Commerce", major="Major in Accounting", graduation_year=2018,
               certificate_number="558120/2018")
    res = check_document(f, BY_ID["EV-2026-0103"], INSTS, FORMATS, CASES)
    assert f.major == "Accounting" and res.flags == [] and res.decision == "consistent_with_case"
