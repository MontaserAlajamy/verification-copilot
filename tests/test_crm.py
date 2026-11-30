"""CRM integration: signed webhooks, idempotency, the email and document flows, retries, the mapping, decisions,
the SQL adapter, and that nothing is ever sent. No network: the CRM is tests/fake_crm.py."""

from __future__ import annotations

import ast
import hashlib
import hmac
import json
import os
import time
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from eduverify import documents
from eduverify.api import create_app
from eduverify.config import Settings
from eduverify.crm.client import CrmClient, CrmError
from eduverify.crm.mapping import DEFAULT_PATH, MappingError, load_mapping, parse_mapping
from eduverify.crm.processor import suggestion_id_for
from eduverify.crm.setup import build_deps
from eduverify.crm.source import SqlCaseSource, search_terms
from eduverify.crm.worker import CrmWorker
from eduverify.db import Action, CrmEvent, create_schema, make_engine, make_sessionmaker
from eduverify.llm import ScriptedLLM
from eduverify.reader import EmailIn

from .conftest import FIXTURES, PG_URL, analysis
from .fake_crm import API_KEY, BASE, FakeCrm

SECRET = "s3cret-shared"


@pytest.fixture(autouse=True)
def crm_env(monkeypatch):
    monkeypatch.setenv("CRM_BASE_URL", BASE)
    monkeypatch.setenv("CRM_API_KEY", API_KEY)
    monkeypatch.setenv("CRM_WEBHOOK_SECRET", SECRET)


def fast_mapping(tmp_path: Path, **changes) -> Path:
    raw = yaml.safe_load(DEFAULT_PATH.read_text(encoding="utf-8"))
    raw["crm"]["retry"]["backoff_s"] = 0
    for k, v in changes.items():
        raw[k] = v if not isinstance(v, dict) or not isinstance(raw.get(k), dict) else {**raw[k], **v}
    p = tmp_path / "mapping.yaml"
    p.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    return p


def app_client(tmp_path, crm: FakeCrm, *script, source="http", mapping: Path | None = None, vision=None):
    settings = Settings(database_url=f"sqlite+aiosqlite:///{tmp_path}/crm.db", data_dir=FIXTURES,
                        storage_dir=tmp_path / "store", case_source=source,
                        crm_mapping=mapping or fast_mapping(tmp_path))
    return TestClient(create_app(settings, llm=ScriptedLLM(list(script)),
                                 vision=vision or documents.build_fake_vision(FIXTURES),
                                 crm_transport=crm.transport, crm_retry_delays=(0.05,)))


def sign(raw: bytes, secret: str = SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()


def post_event(c: TestClient, body: dict, headers: dict | None = None, secret: str = SECRET, signed: bool = True):
    raw = json.dumps(body).encode()
    h = {"Content-Type": "application/json", "X-Event-Id": body.get("event_id", "")}
    if signed:
        h["X-Signature"] = sign(raw, secret)
    h.update(headers or {})
    return c.post("/v1/integrations/crm/events", content=raw, headers=h)


def email_event(eid: str, subject: str, body: str, sender: str, crm_case_id: str | None = None) -> dict:
    return {"type": "email.received", "event_id": eid, "occurred_at": "2026-11-10T10:00:00Z",
            "email": {"crm_email_id": f"m-{eid}", "crm_case_id": crm_case_id, "from": sender, "to": "verify@co.test",
                      "subject": subject, "body": body, "received_at": "2026-11-10T10:00:00Z", "attachments": []}}


def doc_event(eid: str, crm_case_id: str, doc_id: str, url: str | None = None) -> dict:
    return {"type": "document.uploaded", "event_id": eid, "occurred_at": "2026-11-10T10:00:00Z",
            "document": {"crm_document_id": doc_id, "crm_case_id": crm_case_id, "file_name": f"{doc_id}.jpg",
                         "mime": "image/jpeg", "download_url": url or f"{BASE}/api/documents/{doc_id}/content"}}


def wait_done(c: TestClient, n: int, limit_s: float = 10.0) -> dict:
    end = time.monotonic() + limit_s
    while time.monotonic() < end:
        h = c.get("/v1/integrations/crm/health").json()
        if h["backlog"] == 0 and sum(h["by_status"].get(k, 0) for k in ("done", "dead")) >= n:
            return h
        time.sleep(0.02)
    raise AssertionError(f"events not processed: {h}")


NEEDS_INFO = ("Re: Ref EV-2026-0105", "Before we proceed we need a copy of the passport and the student ID.",
              "Registry <registry@harrowgate.ac.test>")


# ------------------------------------------------------------------ the mapping


def test_default_mapping_loads_and_maps_both_ways():
    m = load_mapping()
    assert m.endpoints.notes == "/api/cases/{case_id}/notes"
    assert m.read("case", {"case_id": "7", "holder_name_en": "A B"})["holder_name_en"] == "A B"
    assert m.write("note", {"author": "x", "body": "y", "kind": "z"}) == {"author": "x", "body": "y", "kind": "z"}


def test_mapping_nested_paths_and_kind_renames():
    raw = yaml.safe_load(DEFAULT_PATH.read_text(encoding="utf-8"))
    raw["fields"]["case"]["holder_name_en"] = "applicant.name.en"
    raw["fields"]["suggestion"]["kind"] = "type"
    raw["kinds"] = {"send_consent_form": "ConsentFormRequest"}
    m = parse_mapping(raw)
    assert m.read("case", {"applicant": {"name": {"en": "Fatima"}}})["holder_name_en"] == "Fatima"
    c = CrmClient(m)
    p = c.suggestion_payload("sg-1", "send_consent_form", "rule", {"to": "a@b", "subject": "s", "body": "b"})
    assert p["type"] == "ConsentFormRequest" and p["draft"]["to"] == "a@b" and p["status"] == "pending"


@pytest.mark.parametrize("change, words", [
    (lambda r: r["fields"]["case"].pop("crm_id"), "fields.case: missing ['crm_id']"),
    (lambda r: r["fields"].pop("suggestion"), "fields.suggestion is missing"),
    (lambda r: r["fields"]["note"].update(colour="x"), "unknown Copilot names ['colour']"),
    (lambda r: r["endpoints"].update(notes="/api/notes"), "endpoints.notes must contain {case_id}"),
    (lambda r: r["auth"].update(type="basic"), "auth.type"),
    (lambda r: r["sql"].update(cases_view="v; DROP TABLE x"), "not a plain identifier"),
])
def test_mapping_errors_are_readable(change, words):
    raw = yaml.safe_load(DEFAULT_PATH.read_text(encoding="utf-8"))
    change(raw)
    with pytest.raises(MappingError) as e:
        parse_mapping(raw)
    assert words in str(e.value)


def test_mapping_file_problems(tmp_path):
    bad = tmp_path / "m.yaml"
    bad.write_text("endpoints: [", encoding="utf-8")
    with pytest.raises(MappingError, match="not valid YAML"):
        load_mapping(bad)
    with pytest.raises(MappingError, match="cannot read"):
        load_mapping(tmp_path / "missing.yaml")


def test_bad_mapping_keeps_api_up_and_health_says_why(tmp_path):
    bad = tmp_path / "m.yaml"
    bad.write_text("endpoints: {case: /x}\nfields: {}\n", encoding="utf-8")
    with app_client(tmp_path, FakeCrm(), mapping=bad) as c:
        h = c.get("/v1/integrations/crm/health").json()
        assert h["configured"] is False and "MappingError" in h["error"]
        assert post_event(c, email_event("e1", *NEEDS_INFO)).status_code == 503
        assert c.get("/healthz").status_code == 200


def test_search_terms_take_references_certificates_and_names():
    t = search_terms(EmailIn("x@y.test", "Re: EV 2026 0101", "Certificate SPU-2021-4471 for Fatima Yousef"))
    assert t[:2] == ["EV-2026-0101", "SPU-2021-4471"] and "Fatima Yousef" in t


# ------------------------------------------------------------------ signatures and idempotency


def test_signature_valid_wrong_missing_and_replayed(tmp_path):
    crm = FakeCrm()
    with app_client(tmp_path, crm, analysis("needs_info", requested=["passport"])) as c:
        ev = email_event("sig-1", *NEEDS_INFO)
        assert post_event(c, ev, secret="wrong").status_code == 401
        assert post_event(c, ev, signed=False).status_code == 401
        assert post_event(c, ev, headers={"X-Signature": "sha256=" + "0" * 64}).status_code == 401
        old = post_event(c, ev, headers={"X-Timestamp": str(int(time.time()) - 3600)})
        assert old.status_code == 401 and "replay" in old.json()["detail"]
        assert post_event(c, ev, headers={"X-Event-Id": "other"}).status_code == 400
        ok = post_event(c, ev, headers={"X-Timestamp": str(int(time.time()))})
        assert ok.status_code == 202 and ok.json()["accepted"] is True and ok.json()["job_id"]
        wait_done(c, 1)
        tampered = json.dumps(ev).encode()
        r = c.post("/v1/integrations/crm/events", content=tampered.replace(b"passport", b"PASSPORT"),
                   headers={"X-Signature": sign(tampered), "Content-Type": "application/json"})
        assert r.status_code == 401  # the body changed after signing


def test_no_secret_configured_refuses(tmp_path, monkeypatch):
    monkeypatch.delenv("CRM_WEBHOOK_SECRET")
    with app_client(tmp_path, FakeCrm()) as c:
        r = post_event(c, email_event("x1", *NEEDS_INFO), secret="anything")
        assert r.status_code == 503 and "CRM_WEBHOOK_SECRET" in r.json()["detail"]


def test_same_event_twice_is_processed_once(tmp_path):
    crm = FakeCrm()
    with app_client(tmp_path, crm, analysis("needs_info", requested=["passport"])) as c:
        first = post_event(c, email_event("dup-1", *NEEDS_INFO))
        assert first.status_code == 202
        wait_done(c, 1)
        again = post_event(c, email_event("dup-1", *NEEDS_INFO))
        assert again.status_code == 200 and again.json()["duplicate"] is True
        assert again.json()["job_id"] == first.json()["job_id"]
        wait_done(c, 1)
    assert len(crm.notes) == 1 and len(crm.suggestions) == 1


def test_unknown_event_type_is_rejected(tmp_path):
    with app_client(tmp_path, FakeCrm()) as c:
        assert post_event(c, {"type": "case.deleted", "event_id": "t1"}).status_code == 422


# ------------------------------------------------------------------ email.received


def test_email_flow_posts_note_and_suggestion_with_mapped_fields(tmp_path):
    crm = FakeCrm()
    with app_client(tmp_path, crm, analysis("needs_info", requested=["passport", "student ID"])) as c:
        assert post_event(c, email_event("em-1", *NEEDS_INFO)).status_code == 202
        h = wait_done(c, 1)
    assert h["by_status"] == {"done": 1} and h["last_processed"]["event_id"] == "em-1"
    (case_n, note), = crm.notes
    (case_s, sug), = crm.suggestions
    assert case_n == case_s == "1105"  # the CRM's own key, not our reference
    assert note["author"] == "Verification Copilot" and note["kind"] == "ai_analysis"
    assert "needs_info" in note["body"] and "EV-2026-0105" in note["body"] and "Rule:" in note["body"]
    assert sug["suggestion_id"] == suggestion_id_for("em-1") and sug["status"] == "pending"
    assert sug["kind"] == "send_requested_documents" and "documents requested" in sug["rule"]
    d = sug["draft"]
    assert "registry@harrowgate.ac.test" in d["to"] and "EV-2026-0105" in d["body"] and d["language"] in ("en", "ar")
    assert set(d) == {"to", "subject", "body", "language"}


def test_matching_only_uses_the_sources_candidates(tmp_path):
    crm = FakeCrm()
    crm.cases.pop("1105")  # the CRM no longer has this case, though the Copilot's seed does
    with app_client(tmp_path, crm, analysis("needs_info", requested=["passport"])) as c:
        post_event(c, email_event("em-2", *NEEDS_INFO))
        wait_done(c, 1)
    assert crm.notes == [] and crm.suggestions == []  # no case: nothing to file it on, a person links it
    searched = [r.url.params.get("search") for r in crm.requests if r.url.path == "/api/cases"]
    assert "EV-2026-0105" in searched


def test_crm_link_is_used_when_the_email_has_no_reference(tmp_path):
    crm = FakeCrm()
    with app_client(tmp_path, crm, analysis("consent_required")) as c:
        ev = email_event("em-3", "Consent", "Please send the signed consent form for Fatima Yousef.",
                         "verify@nilebend.edu.test", crm_case_id="1102")
        post_event(c, ev)
        wait_done(c, 1)
    assert [x[0] for x in crm.suggestions] == ["1102"]
    assert crm.suggestions[0][1]["kind"] == "send_consent_form"


def test_custom_mapping_renamed_fields_bearer_and_list_wrapper(tmp_path):
    fields = {"crm_id": "caseKey", "reference": "refNo", "holder_name_en": "fullNameEnglish"}
    crm = FakeCrm(fields=fields, list_key="items", auth=("Authorization", f"Bearer {API_KEY}"))
    raw = yaml.safe_load(DEFAULT_PATH.read_text(encoding="utf-8"))
    raw["fields"]["case"].update(fields)
    raw["fields"]["note"] = {"author": "createdBy", "body": "text", "kind": "category"}
    raw["fields"]["suggestion"]["kind"] = "suggestionType"
    raw["auth"] = {"type": "bearer", "token_env": "CRM_API_KEY"}
    raw["list_path"] = "items"
    raw["kinds"] = {"send_requested_documents": "RequestDocuments"}
    raw["crm"]["retry"]["backoff_s"] = 0
    p = tmp_path / "custom.yaml"
    p.write_text(yaml.safe_dump(raw), encoding="utf-8")
    with app_client(tmp_path, crm, analysis("needs_info", requested=["passport"]), mapping=p) as c:
        post_event(c, email_event("cm-1", *NEEDS_INFO))
        wait_done(c, 1)
    (_, note), = crm.notes
    assert note["createdBy"] == "Verification Copilot" and "text" in note and note["category"] == "ai_analysis"
    assert crm.suggestions[0][1]["suggestionType"] == "RequestDocuments"


def test_local_source_is_the_default_behaviour(tmp_path):
    crm = FakeCrm()
    crm.cases["EV-2026-0105"] = crm.cases["1105"]  # a CRM whose keys are our references
    with app_client(tmp_path, crm, analysis("needs_info", requested=["passport"]), source="local") as c:
        post_event(c, email_event("lo-1", *NEEDS_INFO))
        h = wait_done(c, 1)
        assert h["case_source"] == "local"
    assert [x[0] for x in crm.notes] == ["EV-2026-0105"]
    assert not any(r.url.path == "/api/cases" for r in crm.requests)  # matched on the Copilot's own cases


# ------------------------------------------------------------------ document.uploaded


def test_document_flow_checks_and_never_says_verified(tmp_path):
    crm = FakeCrm()
    crm.files["D1"] = (FIXTURES / "documents" / "DOC-T001.jpg").read_bytes()
    with app_client(tmp_path, crm) as c:
        assert post_event(c, doc_event("doc-1", "1101", "D1")).status_code == 202
        wait_done(c, 1)
        timeline = c.get("/v1/cases/EV-2026-0101").json()
    (cid, note), = crm.notes
    (_, sug), = crm.suggestions
    assert cid == "1101" and sug["kind"] == "consistent_with_case" and sug["draft"]["to"] == ""
    assert "only a person verifies" in note["body"]
    assert "crm_document" in json.dumps(timeline)
    posted = json.dumps([n for _, n in crm.notes] + [s for _, s in crm.suggestions]).lower()
    assert '"verified"' not in posted and "kind\": \"verified" not in posted
    dl = [r for r in crm.requests if r.url.path.endswith("/content")]
    assert dl and dl[0].headers["X-Api-Key"] == API_KEY


def test_document_for_another_case_needs_a_person(tmp_path):
    crm = FakeCrm()
    crm.files["D2"] = (FIXTURES / "documents" / "DOC-T001.jpg").read_bytes()  # a 0101 certificate on case 0102
    with app_client(tmp_path, crm) as c:
        post_event(c, doc_event("doc-2", "1102", "D2"))
        wait_done(c, 1)
    assert crm.suggestions[0][1]["kind"] == "needs_a_person"


def test_document_url_on_another_host_is_never_fetched(tmp_path):
    crm = FakeCrm()
    with app_client(tmp_path, crm) as c:
        post_event(c, doc_event("doc-3", "1101", "D1", url="http://169.254.169.254/latest/meta-data"))
        h = wait_done(c, 1)
    assert h["failures"]["dead"] == 1 and "not the CRM" in h["failures"]["last_error"]["error"]
    assert not any(r.url.host != "crm.test" for r in crm.requests)


# ------------------------------------------------------------------ retries and the backlog


async def test_client_retries_503_then_succeeds():
    crm = FakeCrm()
    crm.fail = [503, 503]
    m = load_mapping()
    m.crm.retry.backoff_s = 0
    c = CrmClient(m, transport=crm.transport)
    await c.post_note("1101", "hello")
    assert [s for _, _, s in c.calls] == [503, 503, 201] and len(crm.notes) == 1
    crm.fail = [503] * 4
    with pytest.raises(CrmError) as e:
        await c.post_note("1101", "again")
    assert e.value.retryable and len(c.calls) == 7
    crm.fail = [400]
    with pytest.raises(CrmError) as e:  # a client error is not retried
        await c.post_note("1101", "bad")
    assert len(c.calls) == 8
    await c.aclose()


def test_outage_then_retry_posts_once(tmp_path):
    crm = FakeCrm()
    crm.fail = [503] * 4  # every retry of the first CRM call fails: the event fails, then the worker retries it
    with app_client(tmp_path, crm, analysis("needs_info", requested=["passport"])) as c:
        post_event(c, email_event("out-1", *NEEDS_INFO))
        h = wait_done(c, 1)
        assert h["by_status"] == {"done": 1}
    assert len(crm.notes) == 1 and len(crm.suggestions) == 1


async def test_drain_processes_the_backlog_without_double_posting(tmp_path):
    crm = FakeCrm()
    engine = make_engine(f"sqlite+aiosqlite:///{tmp_path}/drain.db")
    await create_schema(engine)
    sessions = make_sessionmaker(engine)
    from eduverify import seed
    async with sessions() as s:
        await seed.seed(s, FIXTURES)
        s.add(CrmEvent(event_id="bk-1", job_id="j1", type="email.received", status="queued",
                       payload=email_event("bk-1", *NEEDS_INFO)))
        await s.commit()
    settings = Settings(database_url="unused", data_dir=FIXTURES, case_source="http",
                        crm_mapping=fast_mapping(tmp_path))
    llm = ScriptedLLM([analysis("needs_info", requested=["passport"])])
    deps = build_deps(settings, sessions, llm=lambda: llm, transport=crm.transport)
    w = CrmWorker(sessions, deps)
    crm.down = True  # the note cannot be posted: the event fails after the reply was read once
    assert await w.drain() == {"failed": 1}
    crm.down = False
    assert await w.drain() == {"done": 1}
    assert len(crm.notes) == 1 and len(crm.suggestions) == 1
    async with sessions() as s:
        assert len((await s.scalars(select(Action))).all()) == 1  # the reply was not read twice
        ev = await s.get(CrmEvent, "bk-1")
        assert ev.status == "done" and ev.attempts == 2
    await deps.client.aclose()
    await engine.dispose()


# ------------------------------------------------------------------ decisions


def post_decision(c: TestClient, sid: str, body: dict, signed: bool = True):
    raw = json.dumps(body).encode()
    h = {"Content-Type": "application/json"} | ({"X-Signature": sign(raw)} if signed else {})
    return c.post(f"/v1/integrations/crm/suggestions/{sid}/decision", content=raw, headers=h)


def test_staff_decision_is_recorded_and_nothing_is_sent(tmp_path):
    crm = FakeCrm()
    with app_client(tmp_path, crm, analysis("needs_info", requested=["passport"])) as c:
        post_event(c, email_event("dc-1", *NEEDS_INFO))
        wait_done(c, 1)
        sid = crm.suggestions[0][1]["suggestion_id"]
        assert post_decision(c, sid, {"decision": "approved", "decided_by": "amna"}, signed=False).status_code == 401
        assert post_decision(c, sid, {"decision": "maybe", "decided_by": "amna"}).status_code == 422
        assert post_decision(c, "sg-nope", {"decision": "approved", "decided_by": "amna"}).status_code == 404
        before = len(crm.requests)
        r = post_decision(c, sid, {"decision": "edited", "decided_by": "amna",
                                   "draft": {"to": "records@harrowgate.ac.test", "subject": "S", "body": "B"}})
        assert r.status_code == 200 and r.json()["sent"] is False and r.json()["action_status"] == "edited"
        assert post_decision(c, sid, {"decision": "approved", "decided_by": "amna"}).status_code == 409
        timeline = json.dumps(c.get("/v1/cases/EV-2026-0105").json())
        acts = c.get("/v1/actions").json()
    assert len(crm.requests) == before  # deciding calls nothing in the CRM or anywhere else
    assert "crm_decision" in timeline and "amna" in timeline
    assert any(a["status"] == "edited" and a["payload"]["draft"]["body"] == "B"
               and a["payload"]["draft"]["to"] == "records@harrowgate.ac.test" for a in acts)
    assert "followup to records@harrowgate.ac.test" in timeline  # the recipient staff chose in the CRM


# ------------------------------------------------------------------ nothing is ever sent


def test_the_copilot_only_reads_and_posts_notes_and_suggestions(tmp_path):
    crm = FakeCrm()
    crm.files["D1"] = (FIXTURES / "documents" / "DOC-T001.jpg").read_bytes()
    with app_client(tmp_path, crm, analysis("needs_info", requested=["passport"]), analysis("consent_required")) as c:
        post_event(c, email_event("ns-1", *NEEDS_INFO))
        post_event(c, email_event("ns-2", "Ref EV-2026-0102", "Consent form needed.", "verify@nilebend.edu.test"))
        post_event(c, doc_event("ns-3", "1101", "D1"))
        wait_done(c, 3)
    for r in crm.requests:
        assert r.method in ("GET", "POST"), r
        if r.method == "POST":
            assert r.url.path.rsplit("/", 1)[1] in ("notes", "suggestions"), r.url
        assert "send" not in r.url.path.lower() and "mail" not in r.url.path.lower()


def test_no_send_function_in_the_crm_package():
    src = Path(__file__).resolve().parents[1] / "src" / "eduverify" / "crm"
    for py in src.glob("*.py"):
        tree = ast.parse(py.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import | ast.ImportFrom):
                names = [a.name for a in node.names] + [getattr(node, "module", "") or ""]
                assert not any(n.split(".")[0] in {"smtplib", "imaplib", "email"} for n in names), py.name
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                assert not node.name.startswith("send"), f"{py.name}: {node.name}"


def test_health_reports_reachability_and_queue(tmp_path):
    crm = FakeCrm()
    with app_client(tmp_path, crm) as c:
        h = c.get("/v1/integrations/crm/health").json()
        assert h["crm"]["reachable"] is True and h["queue_depth"] == 0 and h["sends_email"] is False
        assert h["webhook_secret_configured"] is True and h["last_processed"] is None
        crm.down = True
        assert c.get("/v1/integrations/crm/health").json()["crm"]["reachable"] is False


# ------------------------------------------------------------------ the read-only SQL adapter

SQL_BACKENDS = ["sqlite"] + (["postgres"] if PG_URL else [])


@pytest.mark.parametrize("backend", SQL_BACKENDS)
async def test_sql_case_source_reads_views(tmp_path, backend):
    url = f"sqlite+aiosqlite:///{tmp_path}/crm_src.db" if backend == "sqlite" else PG_URL
    engine = make_engine(url)
    async with engine.begin() as conn:
        for stmt in ("DROP VIEW IF EXISTS v_copilot_cases", "DROP VIEW IF EXISTS v_copilot_institutions",
                     "DROP TABLE IF EXISTS crm_case_tbl", "DROP TABLE IF EXISTS crm_inst_tbl"):
            await conn.execute(text(stmt))
        await conn.execute(text(
            "CREATE TABLE crm_case_tbl (case_id INTEGER PRIMARY KEY, reference VARCHAR(32), "
            "applicant_name_en VARCHAR(200), applicant_name_ar VARCHAR(200), institution_id VARCHAR(32), "
            "degree VARCHAR(100), major VARCHAR(100), graduation_year INTEGER, certificate_number VARCHAR(64), "
            "internal_notes VARCHAR(400))"))
        await conn.execute(text(
            "CREATE TABLE crm_inst_tbl (institution_id VARCHAR(32) PRIMARY KEY, name_en VARCHAR(200), "
            "name_ar VARCHAR(200), country VARCHAR(80), verification_email VARCHAR(200), "
            "alt_contact_email VARCHAR(200), typical_response_days INTEGER, accredited BOOLEAN)"))
        await conn.execute(text(
            "INSERT INTO crm_case_tbl VALUES (1101, 'EV-2026-0101', 'Mohamed Al-Hassan Abdelrahman', "
            "'محمد الحسن عبدالرحمن', 'INST-A', 'Bachelor of Science', 'Computer Science', 2021, 'SPU-2021-4471', "
            "'secret'), (1102, 'EV-2026-0102', 'Fatima Yousef', 'فاطمة يوسف', 'INST-B', 'BA', 'Law', 2019, "
            "'NBI/19/0042', 'secret')"))
        await conn.execute(text(
            "INSERT INTO crm_inst_tbl VALUES ('INST-A', 'Sandpiper University', 'جامعة طائر الرمل', 'UAE', "
            "'registrar@sandpiper.edu.test', NULL, 5, TRUE)"))
        # the views expose only what the Copilot needs (no internal_notes)
        await conn.execute(text(
            "CREATE VIEW v_copilot_cases AS SELECT case_id, reference, applicant_name_en, applicant_name_ar, "
            "institution_id, degree, major, graduation_year, certificate_number FROM crm_case_tbl"))
        await conn.execute(text("CREATE VIEW v_copilot_institutions AS SELECT * FROM crm_inst_tbl"))
    src = SqlCaseSource(load_mapping(), engine=engine)
    try:
        c = await src.get_case("1101")
        assert c is not None and c.reference == "EV-2026-0101" and c.graduation_year == 2021
        assert [x.crm_id for x in await src.search("ev-2026-0102")] == ["1102"]
        assert [x.crm_id for x in await src.search("nbi/19")] == ["1102"]
        assert [x.crm_id for x in await src.search("فاطمة")] == ["1102"]
        assert [x.crm_id for x in await src.search("hassan")] == ["1101"]
        assert await src.search("nobody") == [] and await src.get_case("9999") is None
        i = await src.get_institution("INST-A")
        assert i is not None and i.verification_email == "registrar@sandpiper.edu.test" and i.accredited is True
        if backend == "postgres":  # the adapter's connections are read-only transactions
            async with engine.connect() as conn:
                conn = await conn.execution_options(postgresql_readonly=True)
                with pytest.raises(Exception, match="read-only"):
                    await conn.execute(text("INSERT INTO crm_inst_tbl (institution_id) VALUES ('X')"))
    finally:
        async with engine.begin() as conn:
            for stmt in ("DROP VIEW IF EXISTS v_copilot_cases", "DROP VIEW IF EXISTS v_copilot_institutions",
                         "DROP TABLE IF EXISTS crm_case_tbl", "DROP TABLE IF EXISTS crm_inst_tbl"):
                await conn.execute(text(stmt))
        await engine.dispose()


async def test_sql_source_feeds_the_email_flow(tmp_path):
    """CASE_SOURCE=sql: cases from the views, notes and suggestions still go back over HTTP."""
    src_engine = make_engine(f"sqlite+aiosqlite:///{tmp_path}/src.db")
    async with src_engine.begin() as conn:
        await conn.execute(text("CREATE TABLE t (case_id INTEGER, reference TEXT, applicant_name_en TEXT, "
                                "applicant_name_ar TEXT, institution_id TEXT, degree TEXT, major TEXT, "
                                "graduation_year INTEGER, certificate_number TEXT)"))
        await conn.execute(text("INSERT INTO t VALUES (1105, 'EV-2026-0105', 'Omar Khaled', '', 'INST-C', 'MSc', "
                                "'Data', 2020, 'HGC-2020-77')"))
        await conn.execute(text("CREATE VIEW v_copilot_cases AS SELECT * FROM t"))
        await conn.execute(text("CREATE TABLE i (institution_id TEXT, name_en TEXT, name_ar TEXT, country TEXT, "
                                "verification_email TEXT, alt_contact_email TEXT, typical_response_days INTEGER, "
                                "accredited INTEGER)"))
        await conn.execute(text("INSERT INTO i VALUES ('INST-C', 'Harrowgate College', '', 'United Kingdom', "
                                "'registry@harrowgate.ac.test', NULL, 7, 1)"))
        await conn.execute(text("CREATE VIEW v_copilot_institutions AS SELECT * FROM i"))
    crm = FakeCrm()
    engine = make_engine(f"sqlite+aiosqlite:///{tmp_path}/copilot.db")
    await create_schema(engine)
    sessions = make_sessionmaker(engine)
    settings = Settings(database_url="unused", data_dir=FIXTURES, case_source="sql",
                        crm_mapping=fast_mapping(tmp_path))
    llm = ScriptedLLM([analysis("needs_info", requested=["passport"])])
    deps = build_deps(settings, sessions, llm=lambda: llm, transport=crm.transport,
                      source=SqlCaseSource(load_mapping(), engine=src_engine))
    async with sessions() as s:
        s.add(CrmEvent(event_id="sq-1", job_id="j", type="email.received", payload=email_event("sq-1", *NEEDS_INFO)))
        await s.commit()
    assert await CrmWorker(sessions, deps).drain() == {"done": 1}
    assert [x[0] for x in crm.suggestions] == ["1105"]
    assert "Omar Khaled" in crm.suggestions[0][1]["draft"]["body"]
    await deps.client.aclose()
    await src_engine.dispose()
    await engine.dispose()


def test_worker_survives_a_crash_in_one_event(tmp_path):
    crm = FakeCrm()
    with app_client(tmp_path, crm, analysis("needs_info", requested=["passport"])) as c:
        post_event(c, {"type": "email.received", "event_id": "bad-1", "email": {"subject": "no sender"}})
        post_event(c, email_event("good-1", *NEEDS_INFO))
        h = wait_done(c, 2)
    assert h["by_status"] == {"dead": 1, "done": 1} and "email.from" in h["failures"]["last_error"]["error"]


MSSQL_ADMIN_URL = os.environ.get("TEST_MSSQL_URL")  # e.g. mssql+aioodbc://sa:<pw>@localhost:1433/master?driver=...


@pytest.mark.skipif(not MSSQL_ADMIN_URL, reason="TEST_MSSQL_URL not set (SQL Server + ODBC Driver 18)")
async def test_sql_case_source_on_sql_server_with_a_read_only_login():
    """The EF Core + SQL Server case: views + a login that may SELECT the two views and nothing else."""
    from sqlalchemy.engine import make_url

    admin = make_engine(MSSQL_ADMIN_URL)
    db, login, pw = "CopilotSrcTest", "copilot_ro_test", "Ro!Passw0rd-test-1"
    async with admin.connect() as conn:
        conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
        await conn.execute(text(f"IF DB_ID('{db}') IS NOT NULL BEGIN ALTER DATABASE {db} SET SINGLE_USER WITH "
                                f"ROLLBACK IMMEDIATE; DROP DATABASE {db}; END"))
        await conn.execute(text(f"IF SUSER_ID('{login}') IS NOT NULL DROP LOGIN {login}"))
        await conn.execute(text(f"CREATE DATABASE {db}"))
        await conn.execute(text(f"CREATE LOGIN {login} WITH PASSWORD = '{pw}', CHECK_POLICY = OFF"))
    in_db = make_engine(make_url(MSSQL_ADMIN_URL).set(database=db).render_as_string(hide_password=False))
    async with in_db.connect() as conn:
        conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
        for stmt in (
            "CREATE TABLE dbo.Cases (Id NVARCHAR(32) PRIMARY KEY, HolderNameEn NVARCHAR(200), HolderNameAr "
            "NVARCHAR(200), InstitutionId NVARCHAR(32), Degree NVARCHAR(100), Major NVARCHAR(100), GraduationYear "
            "INT, CertificateNumber NVARCHAR(64), InternalNotes NVARCHAR(400))",
            "CREATE TABLE dbo.Institutions (Id NVARCHAR(32) PRIMARY KEY, NameEn NVARCHAR(200), NameAr NVARCHAR(200), "
            "Country NVARCHAR(80), VerificationEmail NVARCHAR(200), AltContactEmail NVARCHAR(200), "
            "TypicalResponseDays INT, Accredited BIT)",
            "INSERT INTO dbo.Cases VALUES (N'EV-2026-0102', N'Fatima Yousef', N'فاطمة يوسف', N'INST-B', N'BA', N'Law', "
            "2019, N'NBI/19/0042', N'internal')",
            "INSERT INTO dbo.Institutions VALUES (N'INST-B', N'Nile Bend Institute', N'معهد منحنى النيل', N'Egypt', "
            "N'verify@nilebend.edu.test', NULL, 3, 1)",
            "CREATE VIEW dbo.v_copilot_cases AS SELECT Id AS case_id, Id AS reference, HolderNameEn AS "
            "applicant_name_en, HolderNameAr AS applicant_name_ar, InstitutionId AS institution_id, Degree AS degree, "
            "Major AS major, GraduationYear AS graduation_year, CertificateNumber AS certificate_number FROM dbo.Cases",
            "CREATE VIEW dbo.v_copilot_institutions AS SELECT Id AS institution_id, NameEn AS name_en, NameAr AS "
            "name_ar, Country AS country, VerificationEmail AS verification_email, AltContactEmail AS "
            "alt_contact_email, TypicalResponseDays AS typical_response_days, Accredited AS accredited "
            "FROM dbo.Institutions",
            f"CREATE USER {login} FOR LOGIN {login}",
            f"GRANT SELECT ON dbo.v_copilot_cases TO {login}",
            f"GRANT SELECT ON dbo.v_copilot_institutions TO {login}",
        ):
            await conn.execute(text(stmt))
    await in_db.dispose()
    ro_url = make_url(MSSQL_ADMIN_URL).set(username=login, password=pw, database=db)
    ro = make_engine(ro_url.render_as_string(hide_password=False))
    src = SqlCaseSource(load_mapping(), engine=ro)
    try:
        c = await src.get_case("EV-2026-0102")
        assert c is not None and c.holder_name_ar == "فاطمة يوسف" and c.graduation_year == 2019
        assert [x.crm_id for x in await src.search("nbi/19")] == ["EV-2026-0102"]
        assert [x.crm_id for x in await src.search("فاطمة")] == ["EV-2026-0102"]
        i = await src.get_institution("INST-B")
        assert i is not None and i.accredited is True and i.typical_response_days == 3
        async with ro.connect() as conn:  # the login sees the views only: the table and writes are refused
            with pytest.raises(Exception, match="permission was denied"):
                await conn.execute(text("SELECT InternalNotes FROM dbo.Cases"))
        async with ro.connect() as conn:
            with pytest.raises(Exception, match="permission was denied"):
                await conn.execute(text("INSERT INTO dbo.Institutions (Id) VALUES (N'X')"))
    finally:
        await src.aclose()
        async with admin.connect() as conn:
            conn = await conn.execution_options(isolation_level="AUTOCOMMIT")
            await conn.execute(text(f"ALTER DATABASE {db} SET SINGLE_USER WITH ROLLBACK IMMEDIATE; DROP DATABASE {db}"))
            await conn.execute(text(f"DROP LOGIN {login}"))
        await admin.dispose()
