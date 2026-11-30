"""An in-process fake CRM implementing CONTRACT.md section 2 (httpx.MockTransport: no network).

Cases come from tests/fixtures (with CRM keys "1101".. that differ from our EV references, to prove the mapping),
in the default mapping's snake_case (as the .NET mock). Every request is recorded; `fail` queues status codes to
answer first.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx

FIXTURES = Path(__file__).parent / "fixtures"
BASE = "http://crm.test"
API_KEY = "test-api-key"


def crm_id(ref: str) -> str:
    return str(1000 + int(ref.rsplit("-", 1)[1]))  # EV-2026-0101 -> "1101"


class FakeCrm:
    def __init__(self, fields: dict[str, str] | None = None, list_key: str | None = None,
                 auth: tuple[str, str] = ("X-Api-Key", API_KEY)) -> None:
        same = ("reference", "holder_name_en", "holder_name_ar", "institution_id", "degree", "major",
                "graduation_year", "certificate_number", "opened_at")
        f = {k: k for k in same} | {"crm_id": "case_id"} | (fields or {})
        self.list_key, self.auth = list_key, auth
        self.cases: dict[str, dict[str, Any]] = {}
        for c in json.loads((FIXTURES / "cases.json").read_text(encoding="utf-8")):
            self.cases[crm_id(c["case_id"])] = {
                f["crm_id"]: crm_id(c["case_id"]), f["reference"]: c["case_id"],
                f["holder_name_en"]: c["holder_name_en"], f["holder_name_ar"]: c.get("holder_name_ar", ""),
                f["institution_id"]: c["institution_id"], f["degree"]: c.get("degree", ""),
                f["major"]: c.get("major", ""), f["graduation_year"]: c.get("graduation_year"),
                f["certificate_number"]: c.get("certificate_number", ""), f["opened_at"]: c.get("opened_at")}
        insts = json.loads((FIXTURES / "institutions.json").read_text(encoding="utf-8"))
        self.institutions = {i["id"]: i for i in insts}
        self.files: dict[str, bytes] = {}
        self.notes: list[tuple[str, dict[str, Any]]] = []
        self.suggestions: list[tuple[str, dict[str, Any]]] = []
        self.requests: list[httpx.Request] = []
        self.fail: list[int] = []  # status codes to answer before the real answer (one per request)
        self.down = False
        self.ref_field = f["reference"]
        self.name_fields = (f["holder_name_en"], f["holder_name_ar"], f["certificate_number"], f["reference"])

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.down:
            raise httpx.ConnectError("CRM down", request=request)
        if self.fail:
            return httpx.Response(self.fail.pop(0), headers={"Retry-After": "0"})
        name, value = self.auth
        if request.headers.get(name) != value:
            return httpx.Response(401, json={"error": "unauthorised"})
        path, method = request.url.path, request.method
        parts = path.strip("/").split("/")
        if method == "GET" and path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if method == "GET" and path == "/api/cases":
            q = request.url.params.get("search", "").lower()
            hits = [c for c in self.cases.values()
                    if q and any(q in str(c.get(k) or "").lower() for k in self.name_fields)]
            return httpx.Response(200, json={self.list_key: hits} if self.list_key else hits)
        if method == "GET" and len(parts) == 3 and parts[:2] == ["api", "cases"]:
            c = self.cases.get(parts[2])
            return httpx.Response(200, json=c) if c else httpx.Response(404)
        if method == "GET" and len(parts) == 3 and parts[:2] == ["api", "institutions"]:
            i = self.institutions.get(parts[2])
            return httpx.Response(200, json=i) if i else httpx.Response(404)
        if method == "GET" and len(parts) == 4 and parts[:2] == ["api", "documents"] and parts[3] == "content":
            data = self.files.get(parts[2])
            return httpx.Response(200, content=data, headers={"Content-Type": "image/jpeg"}) if data else \
                httpx.Response(404)
        if method == "POST" and len(parts) == 4 and parts[:2] == ["api", "cases"] and parts[2] in self.cases:
            body = json.loads(request.content)
            if parts[3] == "notes":
                self.notes.append((parts[2], body))
                return httpx.Response(201, json={"id": len(self.notes)})
            if parts[3] == "suggestions":
                self.suggestions.append((parts[2], body))
                return httpx.Response(201, json={"id": len(self.suggestions)})
        return httpx.Response(404, json={"error": f"no route {method} {path}"})
