"""The institution knowledge graph: resolving names, the queries, the red flags, learned contacts, the API."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from eduverify import graph as kg
from eduverify import kg_eval, seed
from eduverify.api import create_app
from eduverify.checks import check_document
from eduverify.config import ROOT, Settings
from eduverify.db import Institution
from eduverify.llm import ScriptedLLM

from .conftest import FIXTURES, analysis
from .test_documents import BY_ID, CASES, fields

REAL = ROOT / "data"
G = kg.default_graph(REAL)  # the real synthetic institutions: 30, EN + AR, aliases, old names


def dt(day: str, hour: int = 9) -> datetime:
    return datetime.combine(date.fromisoformat(day), datetime.min.time(), UTC).replace(hour=hour)


# ------------------------------------------------------------------ resolving a name


def test_resolves_every_known_name_to_its_institution():
    rows = []
    for d in seed.read_json_list(REAL / "institutions.json"):
        rows += [(d["name_en"], d["id"]), (d["name_ar"], d["id"])] + [(a, d["id"]) for a in d["aliases"]]
    wrong = [(n, i, G.resolve(n).institution_id) for n, i in rows if G.resolve(n).institution_id != i]
    assert wrong == [] and len(rows) >= 120


def test_old_name_resolves_with_the_path_that_explains_it():
    r = G.resolve("Oasis University")
    assert r.resolved and r.institution_id == "INST-01" and r.kind == "old_name" and r.valid_until == 2015
    assert r.explanation == '"Oasis University" -[old name, until 2015]-> Al Waha University -[LOCATED_IN]-> UAE'
    assert [s["edge"] for s in r.path] == ["HAS_NAME", "LOCATED_IN"] and r.path[0]["props"]["valid_until"] == 2015
    assert r.country == "UAE" and r.confidence == 1.0


def test_english_and_arabic_variants_and_transliterations():
    for text, want in [
        ("El Waha University", "INST-01"),
        ("Alwaha Univ.", "INST-01"),
        ("AL WAHA UNIVERSITY", "INST-01"),
        ("Qaraqoram Bridge University", "INST-24"),
        ("Kurdufan Acacia University", "INST-09"),
        ("Karakoram Bridge Univercity", "INST-24"),
        ("Cyrene Valley Collage", "INST-14"),
        ("Sandcrest Inst of Tech", "INST-04"),
        ("جامعة الواحة", "INST-01"),
        ("جامعه الواحه", "INST-01"),
        ("جَامِعَةُ الْوَاحَةِ", "INST-01"),
        ("EHC", "INST-02"),
        ("Himavat Distance Univ.", "INST-21"),
    ]:
        r = G.resolve(text)
        assert r.institution_id == want and r.resolved, (text, r.explanation)
    fuzzy = G.resolve("Karakoram Bridge Univercity")
    assert fuzzy.confidence < 1.0 and "≈" in fuzzy.explanation  # a repaired spelling is not a perfect match


def test_bilingual_line_agrees_or_asks_a_person():
    ok = G.resolve("Al Waha University جامعة الواحة")
    assert ok.resolved and ok.institution_id == "INST-01" and "agree" in ok.explanation
    clash = G.resolve("Al Waha University جامعة الفسطاط الحديثة")
    assert (
        clash.status == "ambiguous" and clash.institution_id is None and "different institutions" in clash.explanation
    )


def test_unknown_or_weak_names_abstain():
    for text in ["Harvard University", "Northern Lights University", "جامعة النخيل الذهبية", "University", "", "   "]:
        r = G.resolve(text)
        assert r.institution_id is None and r.status in ("unresolved", "ambiguous"), text
    assert G.resolve("Al Waha College").institution_id is None  # College is not University


def test_one_name_two_countries_is_ambiguous_and_the_country_decides():
    r = G.resolve("Crescent University")
    assert r.status == "ambiguous" and {c["country"] for c in r.candidates} >= {"Egypt", "Pakistan"}
    assert "different countries" in r.explanation
    by_country = G.resolve("Crescent University", country="Egypt")
    assert by_country.resolved and by_country.institution_id == "INST-05" and "country" in by_country.explanation


def _twin_graph() -> kg.KnowledgeGraph:
    mk = lambda i, c, acc=True: Institution(  # noqa: E731
        id=i,
        name_en="Northgate University",
        name_ar="",
        aliases=[],
        country=c,
        accredited=acc,
        verification_email=f"r@{i}.test",
        alt_contact_email=None,
        typical_response_days=5,
    )
    return kg.build_graph([mk("T-1", "UAE"), mk("T-2", "Egypt")])


def test_the_same_name_in_two_countries_is_ambiguous_never_guessed():
    g = _twin_graph()
    r = g.resolve("Northgate University")
    assert r.status == "ambiguous" and r.institution_id is None
    assert g.resolve("Northgate University", country="Egypt").institution_id == "T-2"
    flags = kg.red_flags(g, printed_name="Northgate University")
    assert [f["type"] for f in flags] == ["ambiguous_institution"]


# ------------------------------------------------------------------ the graph itself


def test_graph_shape_has_every_node_and_edge_type():
    s = G.stats()
    assert {"Institution", "Name", "Country", "Accreditation", "Contact", "CertFormat"} <= set(s["node_types"])
    assert {"HAS_NAME", "LOCATED_IN", "ACCREDITED_AS", "CONTACT", "USES_FORMAT"} <= set(s["edge_types"])
    assert s["node_types"]["Institution"] == 30
    names = {e.props["label"]: e.props for e in G.out_of("inst:INST-01", "HAS_NAME")}
    assert names["Oasis University (until 2015)"]["kind"] == "old_name"
    assert names["Al Waha University"]["valid_from"] == 2016 and names["Al Waha University"]["kind"] == "official_en"
    assert names["جامعة الواحة"]["kind"] == "official_ar" and names["Alwaha Univ."]["kind"] == "alias"


def test_neighbours_centre_on_the_institution():
    n = G.neighbours("inst:INST-01")
    assert n and n["center"] == "inst:INST-01"
    types = {x["type"] for x in n["nodes"]}
    assert {"Institution", "Name", "Country", "Accreditation", "Contact", "CertFormat"} <= types
    assert all(e["src"] in {x["id"] for x in n["nodes"]} for e in n["edges"])
    assert G.neighbours("nope") is None
    small = G.neighbours("country:uae", limit=3)
    assert small["truncated"] and len(small["nodes"]) == 3


# ------------------------------------------------------------------ small world for the queries

INSTS = [
    Institution(
        id="I-1",
        name_en="Slow Reply University",
        name_ar="جامعة الرد البطيء",
        aliases=["Old Slow College (until 2010)"],
        country="Egypt",
        accredited=True,
        verification_email="reg@slow.test",
        alt_contact_email="rec@slow.test",
        typical_response_days=3,
    ),
    Institution(
        id="I-2",
        name_en="Quick Answer College",
        name_ar="",
        aliases=[],
        country="UAE",
        accredited=True,
        verification_email="reg@quick.test",
        alt_contact_email=None,
        typical_response_days=10,
    ),
    Institution(
        id="I-3",
        name_en="Unlisted Degree Institute",
        name_ar="",
        aliases=[],
        country="UAE",
        accredited=False,
        verification_email="reg@unlisted.test",
        alt_contact_email=None,
        typical_response_days=5,
    ),
]


class Row:
    def __init__(self, **kw):
        self.__dict__.update(kw)


def case(i, inst, status="awaiting_reply", year=2020, holder="Ola Hassan"):
    return Row(
        id=i,
        institution_id=inst,
        status=status,
        holder_name_en=holder,
        holder_name_ar="",
        degree="BSc",
        graduation_year=year,
        certificate_number="X-1",
        opened_at=date(2026, 11, 2),
        wait_until=None,
    )


def req(case_id, day, kind="initial"):
    return Row(case_id=case_id, kind=kind, sent_at=dt(day), to="reg@x.test")


def ev(case_id, kind, day, **data):
    return Row(case_id=case_id, kind=kind, at=dt(day), data=data)


def world(**extra) -> kg.KnowledgeGraph:
    cases = [
        case("C-1", "I-1"),
        case("C-2", "I-1", "needs_documents"),
        case("C-3", "I-2"),
        case("C-4", "I-3"),
        case("C-5", "I-3", "verified"),
        case("C-6", "I-1", "waiting_auto_reply"),
    ]
    reqs = [
        req("C-1", "2026-11-02"),
        req("C-1", "2026-11-09", "reminder_1"),
        req("C-2", "2026-10-01"),
        req("C-3", "2026-11-23"),
        req("C-4", "2026-11-02"),
        req("C-5", "2026-10-01"),
        req("C-6", "2026-11-02"),
    ]
    events = [
        ev("C-2", "request_sent", "2026-10-01"),
        ev("C-2", "reply", "2026-10-21", next_action="send_requested_documents"),
        ev("C-5", "request_sent", "2026-10-01"),
        ev("C-5", "reply", "2026-10-02", next_action="ready_for_signoff"),
        ev("C-6", "request_sent", "2026-11-02"),
        ev("C-6", "reply", "2026-11-03", next_action="wait_until"),
    ]
    return kg.build_graph(INSTS, cases, requests=reqs, events=events, **extra)


TODAY = date(2026, 11, 27)  # a Friday


def test_waiting_counts_business_days_in_the_institutions_own_week():
    g = world()
    rows = kg.waiting(g, 5, TODAY)
    by_id = {r["case_id"]: r for r in rows}
    # I-1 is in Egypt (Fri-Sat weekend): 2026-11-02 -> 2026-11-27 is 18 business days. Reminders do not restart it.
    assert by_id["C-1"]["business_days_waiting"] == 18 and by_id["C-1"]["institution"] == "Slow Reply University"
    assert "C-3" not in by_id  # waiting 4 days only
    assert "C-2" not in by_id and "C-5" not in by_id  # not waiting on the institution / closed
    # longest wait first: C-4 is in the UAE (Mon-Fri week), so the same dates are 19 business days there
    assert [r["case_id"] for r in rows] == ["C-4", "C-1", "C-6"] and by_id["C-4"]["business_days_waiting"] == 19
    assert all(r["business_days_waiting"] > 5 for r in rows)
    assert {r["case_id"] for r in kg.waiting(g, 5, TODAY, institution="I-3")} == {"C-4"}
    assert kg.waiting(g, 100, TODAY) == []


def test_reply_days_are_measured_from_the_timeline_and_out_of_office_does_not_count():
    g = world()
    r1 = kg.reply_summary(g, "I-1", TODAY)
    assert r1["replies_measured"] == 1 and r1["avg_reply_days"] == 14.0  # 2026-10-01 -> 10-21, Egypt week
    assert r1["open_waiting"] == 2  # C-1 and the out-of-office C-6 still wait
    assert kg.reply_summary(g, "I-3", TODAY)["avg_reply_days"] == 1.0


def test_slow_institutions_rank_by_observed_days_against_typical():
    g = world()
    slow = kg.slow_institutions(g, TODAY)
    assert [s["institution_id"] for s in slow][0] == "I-1" and slow[0]["slow"] is True
    assert slow[0]["ratio_to_typical"] >= kg.SLOW_RATIO
    assert "I-2" not in [s["institution_id"] for s in slow]  # 4 days against a typical 10
    assert kg.slow_institutions(g, TODAY, min_ratio=50) == []


def test_unaccredited_institutions_with_open_cases():
    g = world()
    out = kg.unaccredited_open(g)
    assert [o["institution_id"] for o in out] == ["I-3"]
    assert [c["case_id"] for c in out[0]["open_cases"]] == ["C-4"]  # C-5 is closed by a person
    only_closed = kg.build_graph(INSTS, [case("C-5", "I-3", "not_verified")])
    assert kg.unaccredited_open(only_closed) == []


def test_profile_gathers_names_accreditation_contacts_cases_and_reply_time():
    p = kg.profile(world(), "I-1", TODAY)
    assert p["institution"]["name_ar"] == "جامعة الرد البطيء" and p["accreditation"]["status"] == "accredited"
    assert {(n["label"], n["kind"]) for n in p["names"]} >= {("Old Slow College (until 2010)", "old_name")}
    assert [(c["address"], c["role"]) for c in p["contacts"]] == [
        ("reg@slow.test", "verification"),
        ("rec@slow.test", "alternate"),
    ]
    assert p["cases_by_status"] == {"awaiting_reply": 1, "needs_documents": 1, "waiting_auto_reply": 1}
    assert next(c for c in p["cases"] if c["case_id"] == "C-1")["business_days_waiting"] == 18
    assert p["reply"]["typical_response_days"] == 3 and kg.profile(world(), "nope") is None


# ------------------------------------------------------------------ red flags


def test_flag_not_accredited_in_the_graduation_year_uses_dated_history():
    history = [
        {
            "src": "inst:I-2",
            "dst": "accreditation:not_accredited",
            "type": "ACCREDITED_AS",
            "props": {
                "valid_from": 2018,
                "valid_until": 2021,
                "status": "not_accredited",
                "dst_label": "not accredited",
                "dst_type": "Accreditation",
            },
        }
    ]
    g = world(stored_edges=history)
    assert g.accredited_in("I-2", 2019)[0] is False
    assert g.accredited_in("I-2", 2015) == (None, "no accreditation record covers 2015")
    flags = kg.red_flags(g, institution_id="I-2", graduation_year=2019)
    assert [f["type"] for f in flags] == ["unaccredited_institution"] and "in 2019" in flags[0]["reason"]
    outside = {f["type"] for f in kg.red_flags(g, institution_id="I-2", graduation_year=2023)}
    assert "unaccredited_institution" not in outside
    plain = kg.red_flags(world(), institution_id="I-3", graduation_year=2020)
    assert [f["type"] for f in plain] == ["unaccredited_institution"]
    assert kg.red_flags(world(), institution_id="I-1", graduation_year=2020) == []


def test_flag_certificate_number_format_mismatch():
    fmt = {"I-1": {"pattern": r"^SRU-\d{4}-\d{4}$", "example": "SRU-2020-1234"}}
    g = world(cert_formats=fmt)
    assert kg.red_flags(g, institution_id="I-1", certificate_number="SRU-2020-1234") == []
    bad = kg.red_flags(g, institution_id="I-1", certificate_number="2020/1234")
    assert [f["type"] for f in bad] == ["cert_number_format"] and "SRU-2020-1234" in bad[0]["reason"]
    assert kg.red_flags(g, institution_id="I-2", certificate_number="anything") == []  # no format on file


def test_flag_former_name_on_a_certificate_issued_after_the_change():
    late = kg.red_flags(G, printed_name="Oasis University", graduation_year=2018)
    assert [f["type"] for f in late] == ["name_not_in_use"] and "2015" in late[0]["reason"]
    assert kg.red_flags(G, printed_name="Oasis University", graduation_year=2012) == []
    assert kg.red_flags(G, printed_name="Al Waha University", graduation_year=2018) == []


def test_flags_arrive_in_the_document_checks():
    insts = [seed.institution_from(d) for d in seed.read_json_list(FIXTURES / "institutions.json")]
    insts[0].aliases = ["Sandpiper Technical College (until 2015)"]
    f = fields(institution_name_printed="Sandpiper Technical College")
    res = check_document(f, BY_ID["EV-2026-0101"], insts, {}, CASES)
    types = {x.type for x in res.flags}
    assert "name_not_in_use" in types and res.decision == "needs_a_person"
    assert res.resolved_institution["id"] == "INST-A"
    clean = check_document(fields(), BY_ID["EV-2026-0101"], insts, {}, CASES)
    assert clean.flags == [] and clean.decision == "consistent_with_case"


def test_the_checks_resolve_a_misspelt_institution_through_the_graph():
    insts = [seed.institution_from(d) for d in seed.read_json_list(FIXTURES / "institutions.json")]
    res = check_document(
        fields(institution_name_printed="Sandpiper Univercity"), BY_ID["EV-2026-0101"], insts, {}, CASES
    )
    assert res.resolved_institution and res.resolved_institution["id"] == "INST-A"


# ------------------------------------------------------------------ learned contacts


def test_forwarded_replies_teach_new_contacts_once():
    a = [
        Row(
            id=1,
            label="forwarded",
            case_id="C-1",
            details={"new_contact": "Exams <exams@x.test>", "department": "Exams"},
            created_at=dt("2026-11-10"),
        ),
        Row(
            id=2, label="forwarded", case_id="C-1", details={"new_contact": "exams@x.test"}, created_at=dt("2026-11-11")
        ),
        Row(
            id=3,
            label="forwarded",
            case_id="C-1",
            details={"new_contact": "rec@slow.test"},
            created_at=dt("2026-11-12"),
        ),
        Row(id=4, label="confirmed", case_id="C-1", details={}, created_at=dt("2026-11-12")),
    ]
    known = {"I-1": {"reg@slow.test", "rec@slow.test"}}
    edges = kg.derive_forward_edges(a, {"C-1": "I-1"}, known)
    assert [(e["src"], e["dst"]) for e in edges] == [("inst:I-1", "contact:exams@x.test")]  # once; known one skipped
    assert edges[0]["props"]["verified"] is False and edges[0]["props"]["case_id"] == "C-1"
    g = world(stored_edges=edges)
    learned = [c for c in kg.contacts_of(g, "I-1") if c["learned"]]
    assert (
        learned[0]["address"] == "exams@x.test" and learned[0]["verified"] is False and learned[0]["role"] == "learned"
    )
    assert "FORWARDED_TO" in g.stats()["edge_types"]


async def test_learned_edges_are_stored_and_not_duplicated(sessions):
    rows = [
        Row(
            id=1,
            label="forwarded",
            case_id="EV-2026-0101",
            details={"new_contact": "alumni@sandpiper.edu.test"},
            created_at=dt("2026-11-10"),
        )
    ]
    async with sessions() as s:
        first = await kg.learn_forwards(s, rows, {"EV-2026-0101": "INST-A"}, {"INST-A": set()}, None)
        await s.commit()
    async with sessions() as s:
        again = await kg.learn_forwards(s, rows, {"EV-2026-0101": "INST-A"}, {"INST-A": set()}, None)
        mine = await kg.learn_forwards(s, rows, {"EV-2026-0101": "INST-A"}, {"INST-A": set()}, "visitor-aaaa-1111")
        await s.commit()
    assert len(first) == 1 and again == [] and len(mine) == 1  # a demo visitor's own copy is separate


# ------------------------------------------------------------------ the API


def data_dir(tmp_path: Path) -> Path:
    """The test fixtures plus an unaccredited institution with an open case and a twin name in another country."""
    d = tmp_path / "data"
    d.mkdir()
    insts = json.loads((FIXTURES / "institutions.json").read_text(encoding="utf-8"))
    insts += [
        {
            "id": "INST-D",
            "name_en": "Unlisted Degree Institute",
            "name_ar": "معهد الشهادات",
            "aliases": [],
            "country": "Egypt",
            "accredited": False,
            "verification_email": "reg@unlisted.edu.test",
            "alt_contact_email": None,
            "typical_response_days": 3,
            "requires_consent_form": False,
            "fee_aed": None,
        },
        {
            "id": "INST-E",
            "name_en": "Harrowgate College",
            "name_ar": "",
            "aliases": [],
            "country": "Canada",
            "accredited": True,
            "verification_email": "reg@harrowgate.ca.test",
            "alt_contact_email": None,
            "typical_response_days": 5,
            "requires_consent_form": False,
            "fee_aed": None,
        },
    ]
    cases = json.loads((FIXTURES / "cases.json").read_text(encoding="utf-8"))
    cases.append(
        {
            "case_id": "EV-2026-0106",
            "holder_name_en": "Sara Nabil",
            "holder_name_ar": "سارة نبيل",
            "institution_id": "INST-D",
            "degree": "BSc",
            "major": "Law",
            "graduation_year": 2019,
            "certificate_number": "UDI-1",
            "opened_at": "2026-10-01",
            "requests": [
                {
                    "request_id": "EV-2026-0106-R1",
                    "sent_at": "2026-10-01T09:00:00Z",
                    "to": "reg@unlisted.edu.test",
                    "subject": "Ref EV-2026-0106",
                    "reference": "Ref EV-2026-0106",
                }
            ],
        }
    )
    (d / "institutions.json").write_text(json.dumps(insts), encoding="utf-8")
    (d / "cases.json").write_text(json.dumps(cases), encoding="utf-8")
    (d / "cert_formats.json").write_text(
        json.dumps({"INST-A": {"pattern": r"^SPU-\d{4}-\d{4}$", "example": "SPU-2021-4471"}}), encoding="utf-8"
    )
    return d


def client(tmp_path, *script, **kw):
    settings = Settings(
        database_url=f"sqlite+aiosqlite:///{tmp_path}/kg.db", data_dir=data_dir(tmp_path), today="2026-11-27", **kw
    )
    return TestClient(create_app(settings, llm=ScriptedLLM(list(script))))


def test_api_search_resolve_and_summary(tmp_path):
    with client(tmp_path) as c:
        r = c.get("/v1/kg/search", params={"q": "Sandpiper Univ."}).json()
        assert r["status"] == "resolved" and r["institution_id"] == "INST-A" and r["path"][0]["edge"] == "HAS_NAME"
        amb = c.get("/v1/kg/resolve", params={"name": "Harrowgate College"}).json()
        assert amb["status"] == "ambiguous" and {x["country"] for x in amb["candidates"]} >= {
            "United Kingdom",
            "Canada",
        }
        pick = c.get("/v1/kg/resolve", params={"name": "Harrowgate College", "country": "Canada"}).json()
        assert pick["institution_id"] == "INST-E"
        none = c.get("/v1/kg/search", params={"q": "Moonbase Academy"}).json()
        assert none["institution_id"] is None and none["status"] == "unresolved"
        assert c.get("/v1/kg/search", params={"q": ""}).status_code == 422
        s = c.get("/v1/kg/summary").json()
        assert s["node_types"]["Institution"] == 5 and s["today"] == "2026-11-27"
        assert len(c.get("/v1/kg/institutions").json()) == 5


def test_api_profile_waiting_slow_unaccredited_and_neighbours(tmp_path):
    with client(tmp_path) as c:
        p = c.get("/v1/kg/institutions/INST-D").json()
        assert p["institution"]["accredited"] is False and p["cases"][0]["case_id"] == "EV-2026-0106"
        assert p["cases"][0]["business_days_waiting"] == 40 and p["contacts"][0]["address"] == "reg@unlisted.edu.test"
        assert c.get("/v1/kg/institutions/NOPE").status_code == 404
        w = c.get("/v1/kg/waiting", params={"min_days": 30}).json()
        assert [x["case_id"] for x in w["cases"]] == ["EV-2026-0106"] and w["today"] == "2026-11-27"
        assert c.get("/v1/kg/waiting", params={"min_days": 0, "institution": "INST-A"}).json()["count"] == 2
        assert c.get("/v1/kg/waiting", params={"on": "not-a-date"}).status_code == 422
        slow = c.get("/v1/kg/slow").json()["institutions"]
        assert "INST-D" in [x["institution_id"] for x in slow]
        un = c.get("/v1/kg/unaccredited-open").json()
        assert [i["institution_id"] for i in un["institutions"]] == ["INST-D"]
        n = c.get("/v1/kg/neighbours/INST-D").json()
        assert n["center"] == "inst:INST-D" and {x["type"] for x in n["nodes"]} >= {"Case", "Country", "Contact"}
        assert c.get("/v1/kg/neighbours/inst:INST-D").json()["center"] == "inst:INST-D"
        assert c.get("/v1/kg/neighbours/nothing").status_code == 404


def test_api_flags(tmp_path):
    with client(tmp_path) as c:
        f = c.get("/v1/kg/flags", params={"institution_id": "INST-A", "certificate_number": "2021/4471"}).json()
        assert f["needs_a_person"] and f["flags"][0]["type"] == "cert_number_format"
        d = c.get("/v1/kg/flags", params={"institution_id": "INST-D", "graduation_year": 2019}).json()
        assert [x["type"] for x in d["flags"]] == ["unaccredited_institution"]
        ok = c.get("/v1/kg/flags", params={"institution_id": "INST-A", "certificate_number": "SPU-2021-4471"}).json()
        assert ok == {"flags": [], "needs_a_person": False}
        assert c.get("/v1/kg/flags").status_code == 422


def test_api_reply_time_and_learned_contact_from_a_forwarded_reply(tmp_path):
    A = {"X-Demo-Session": "visitor-aaaa-1111"}
    email = {
        "id": "m1",
        "from": "registrar@sandpiper.edu.test",
        "subject": "Re: Ref EV-2026-0101",
        "body": "Please ask our alumni office, alumni@sandpiper.edu.test.",
    }
    settings = Settings(
        database_url=f"sqlite+aiosqlite:///{tmp_path}/kgr.db",
        data_dir=data_dir(tmp_path),
        demo_mode=True,
        demo_today="2026-11-10",
    )  # the visitor's clock: Tue 2026-11-10
    llm = ScriptedLLM([analysis("forwarded", new_contact="alumni@sandpiper.edu.test", department="Alumni")])
    with TestClient(create_app(settings, llm=llm)) as c:
        assert c.post("/v1/inbox", json=email, headers=A).status_code == 200
        p = c.get("/v1/kg/institutions/INST-A", headers=A).json()
        # request sent Mon 2026-11-02, reply Tue 2026-11-10: 6 business days (UAE week Mon-Fri)
        assert p["reply"]["replies_measured"] == 1 and p["reply"]["avg_reply_days"] == 6.0
        assert (
            c.get("/v1/kg/institutions/INST-A", headers={"X-Demo-Session": "visitor-bbbb-2222"}).json()["reply"][
                "replies_measured"
            ]
            == 0
        )  # another visitor's replies are not measured here
        learned = [x for x in p["contacts"] if x["learned"]]
        assert learned[0]["address"] == "alumni@sandpiper.edu.test" and learned[0]["verified"] is False
        stored = c.post("/v1/kg/learn", headers=A).json()
        assert stored["count"] == 1 and stored["stored"][0]["case_id"] == "EV-2026-0101"
        assert c.post("/v1/kg/learn", headers=A).json()["count"] == 0  # idempotent
        again = c.get("/v1/kg/institutions/INST-A", headers=A).json()
        assert len([x for x in again["contacts"] if x["learned"]]) == 1  # stored and derived are one edge
        assert c.get("/v1/kg/summary", headers=A).json()["edge_types"]["FORWARDED_TO"] == 1


def test_demo_visitors_do_not_see_each_others_learned_contacts(tmp_path):
    A, B = {"X-Demo-Session": "visitor-aaaa-1111"}, {"X-Demo-Session": "visitor-bbbb-2222"}
    email = {"from": "registrar@sandpiper.edu.test", "subject": "Re: Ref EV-2026-0101", "body": "ask alumni"}
    settings = Settings(
        database_url=f"sqlite+aiosqlite:///{tmp_path}/kgd.db",
        data_dir=FIXTURES,
        demo_mode=True,
        demo_today="2026-11-09",
    )
    llm = ScriptedLLM([analysis("forwarded", new_contact="alumni@sandpiper.edu.test")])
    with TestClient(create_app(settings, llm=llm)) as c:
        assert c.get("/v1/kg/summary").status_code == 400  # needs a session, like the rest of the API
        assert c.post("/v1/inbox", json=email, headers=A).status_code == 200
        assert c.post("/v1/kg/learn", headers=A).json()["count"] == 1
        mine = [x for x in c.get("/v1/kg/institutions/INST-A", headers=A).json()["contacts"] if x["learned"]]
        theirs = [x for x in c.get("/v1/kg/institutions/INST-A", headers=B).json()["contacts"] if x["learned"]]
        assert len(mine) == 1 and theirs == []
        c.post("/v1/demo/reset", headers=A)
        assert [x for x in c.get("/v1/kg/institutions/INST-A", headers=A).json()["contacts"] if x["learned"]] == []


# ------------------------------------------------------------------ the eval


def test_resolution_eval_is_deterministic_and_never_resolves_wrongly():
    r = kg_eval.run(7)
    again = kg_eval.run(7)
    assert r["sets"]["noisy"]["rows"] == again["sets"]["noisy"]["rows"] and r["sets"]["noisy"]["n"] == 40
    assert r["sets"]["names"]["accuracy"] == 1.0 and r["sets"]["names"]["wrong"] == 0
    assert r["sets"]["noisy"]["wrong"] == 0 and r["sets"]["noisy"]["accuracy"] >= 0.9
    assert r["sets"]["unknown"]["false_resolutions"] == 0 and r["sets"]["unknown"]["abstain"] == 10
    assert r["noisy_sweep_30_seeds"]["wrong"] == 0


@pytest.mark.parametrize("bad", [None, "", " "])
def test_empty_names_never_resolve(bad):
    assert kg.resolve(bad, graph=G).status == "unresolved"
