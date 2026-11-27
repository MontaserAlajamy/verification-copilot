from __future__ import annotations

from fastapi.testclient import TestClient

from eduverify.api import create_app
from eduverify.config import Settings
from eduverify.llm import ScriptedLLM

from .conftest import FIXTURES, analysis


def client(tmp_path, *script, data_dir=FIXTURES, **kw):
    settings = Settings(database_url=f"sqlite+aiosqlite:///{tmp_path}/api.db", data_dir=data_dir, **kw)
    return TestClient(create_app(settings, llm=ScriptedLLM(list(script))))


def test_ingest_then_approve_flow(tmp_path):
    email = {"id": "m1", "from": "Registry <registry@harrowgate.ac.test>", "subject": "Re: Ref EV-2026-0105",
             "body": "Before we proceed we need a copy of the passport and the student ID.",
             "received_at": "2026-11-10T10:00:00Z"}
    with client(tmp_path, analysis("needs_info", requested=["copy of passport", "student ID"])) as c:
        assert c.get("/healthz").json()["status"] == "ok"
        meta = c.get("/v1/meta").json()
        assert meta["counts"]["cases"] == 5 and meta["sends_email"] is False
        r = c.post("/v1/inbox", json=email)
        assert r.status_code == 200, r.text
        res = r.json()
        assert (res["case_id"], res["next_action"]) == ("EV-2026-0105", "send_requested_documents")
        pending = c.get("/v1/actions", params={"status": "pending"}).json()
        assert [a["id"] for a in pending] == [res["action_id"]]
        assert "copy of passport, student ID" in pending[0]["payload"]["draft"]["body"]
        assert c.get("/v1/cases", params={"status": "needs_documents"}).json()[0]["case_id"] == "EV-2026-0105"

        assert c.post(f"/v1/actions/{res['action_id']}/approve", json={"decided_by": ""}).status_code == 422
        ok = c.post(f"/v1/actions/{res['action_id']}/approve", json={"decided_by": "Sara"}).json()
        assert ok["status"] == "approved" and ok["decided_by"] == "Sara"
        assert c.post(f"/v1/actions/{res['action_id']}/reject", json={"decided_by": "Sara"}).status_code == 409
        assert c.get("/v1/actions", params={"status": "pending"}).json() == []

        case = c.get("/v1/cases/EV-2026-0105").json()
        kinds = [e["kind"] for e in case["timeline"]]
        assert kinds[:2] == ["opened", "request_sent"] and "reply" in kinds and kinds[-1] == "decision"
        assert case["status"] == "awaiting_reply"  # documents went out (by a person): the clock restarts


def test_batch_and_chase(tmp_path):
    emails = [{"from": "verify@nilebend.edu.test", "subject": "Ref EV-2026-0103", "body": "Out of office until "
               "2026-11-20", "received_at": "2026-11-05T08:00:00Z"},
              {"from": "news@example.test", "subject": "Newsletter", "body": "Spring gala"}]
    with client(tmp_path, analysis("auto_reply", back_on="2026-11-20"), analysis("unrelated")) as c:
        out = c.post("/v1/inbox/batch", json={"emails": emails}).json()["results"]
        assert [o["next_action"] for o in out] == ["wait_until", "ignore"]
        assert out[1]["action_id"] is None
        due = c.get("/v1/chase/due", params={"on": "2026-11-10"}).json()
        assert {"case_id": "EV-2026-0103", "until": "2026-11-20"} in due["waiting"]
        kinds = {d["case_id"]: d["kind"] for d in due["due"]}
        assert kinds["EV-2026-0104"] == "reminder_2" and "EV-2026-0103" not in kinds
        assert due["due"][0]["draft"]["subject"] or due["due"][0].get("task")
        made = c.post("/v1/chase/run", params={"on": "2026-11-10"}).json()["created_action_ids"]
        assert len(made) == len(due["due"])
        assert c.post("/v1/chase/run", params={"on": "2026-11-10"}).json()["created_action_ids"] == []


def test_validation_and_404(tmp_path):
    with client(tmp_path) as c:
        assert c.post("/v1/inbox", json={"subject": "no sender"}).status_code == 422
        assert c.get("/v1/cases/EV-0").status_code == 404
        assert c.post("/v1/actions/99/approve", json={"decided_by": "x"}).status_code == 404


def test_starts_without_data_files(tmp_path):
    with client(tmp_path, data_dir=tmp_path / "missing") as c:
        assert c.get("/v1/meta").json()["counts"]["cases"] == 0


def test_missing_llm_config_is_503(tmp_path):
    settings = Settings(database_url=f"sqlite+aiosqlite:///{tmp_path}/x.db", llm_provider="openai", llm_model="",
                        data_dir=FIXTURES)
    with TestClient(create_app(settings)) as c:
        assert c.post("/v1/inbox", json={"from": "a@b.test", "subject": "x"}).status_code == 503
