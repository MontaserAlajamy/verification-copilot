"""The Copilot's REST client for the CRM (CONTRACT.md section 2), driven by the mapping.

Reads (case, search, institution, document bytes) and the only two writes the Copilot ever makes: a note and a
suggestion. There is no call that sends anything to an applicant or an institution: suggestions wait for staff.

Retries: 429, 5xx and network errors are retried with exponential backoff (Retry-After wins, capped); 4xx is not.
Documents are only downloaded from the CRM's own host(s) (`crm.download_hosts`, default: the base URL's host), so a
webhook cannot make the Copilot fetch an arbitrary URL.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any
from urllib.parse import quote, urljoin, urlsplit

import httpx

from .mapping import Mapping

RETRY_STATUS = {429, 500, 502, 503, 504}
MAX_DOCUMENT_BYTES = 8 * 1024 * 1024


class CrmError(RuntimeError):
    def __init__(self, message: str, status: int | None = None, retryable: bool = False) -> None:
        super().__init__(message)
        self.status, self.retryable = status, retryable


class CrmClient:
    def __init__(self, mapping: Mapping, transport: httpx.AsyncBaseTransport | None = None,
                 sleep: Any = asyncio.sleep) -> None:
        self.m = mapping
        self.base_url = mapping.base_url()
        self._sleep = sleep
        self.http = httpx.AsyncClient(base_url=self.base_url, timeout=mapping.crm.timeout_s, transport=transport,
                                      headers={"Accept": "application/json", "User-Agent": "eduverify-crm/1"},
                                      follow_redirects=False)
        self.calls: list[tuple[str, str, int]] = []  # (method, path, status): health and tests

    async def aclose(self) -> None:
        await self.http.aclose()

    # ---------------------------------------------------------------- transport

    async def request(self, method: str, url: str, **kw: Any) -> httpx.Response:
        r = self.m.crm.retry
        last: Exception | None = None
        for attempt in range(r.attempts):
            try:
                resp = await self.http.request(method, url, headers=self.m.auth_headers(), **kw)
            except httpx.TransportError as e:  # connect / read timeouts, refused, reset
                last = CrmError(f"{method} {url}: {type(e).__name__}", None, True)
                self.calls.append((method, url, 0))
                delay = None
            else:
                self.calls.append((method, url, resp.status_code))
                if resp.status_code < 400:
                    return resp
                retryable = resp.status_code in RETRY_STATUS
                last = CrmError(f"{method} {url}: HTTP {resp.status_code}", resp.status_code, retryable)
                if not retryable:
                    raise last
                delay = _retry_after(resp.headers.get("retry-after"))
            if attempt + 1 < r.attempts:
                wait = delay if delay is not None else r.backoff_s * (2 ** attempt)
                await self._sleep(min(wait, r.max_backoff_s))
        assert last is not None
        raise last

    async def _json(self, method: str, url: str, **kw: Any) -> Any:
        resp = await self.request(method, url, **kw)
        if not resp.content:
            return None
        try:
            return resp.json()
        except ValueError as e:
            raise CrmError(f"{method} {url}: the answer is not JSON") from e

    # ---------------------------------------------------------------- reads

    async def get_case(self, crm_case_id: str) -> dict[str, Any] | None:
        try:
            return await self._json("GET", self.m.endpoints.case.format(case_id=quote(str(crm_case_id), safe="")))
        except CrmError as e:
            if e.status == 404:
                return None
            raise

    async def search_cases(self, text: str) -> list[Any]:
        data = await self._json("GET", self.m.endpoints.search, params={self.m.endpoints.search_param: text})
        return self.m.items(data)

    async def get_institution(self, institution_id: str) -> dict[str, Any] | None:
        try:
            return await self._json("GET", self.m.endpoints.institution.format(
                institution_id=quote(str(institution_id), safe="")))
        except CrmError as e:
            if e.status == 404:
                return None
            raise

    def allowed_download(self, url: str) -> str:
        """An absolute URL on the CRM's own host(s), or a CrmError. Relative URLs are joined to the base URL."""
        full = urljoin(self.base_url + "/", url)
        parts = urlsplit(full)
        allowed = {h.lower() for h in self.m.crm.download_hosts} or {urlsplit(self.base_url).netloc.lower()}
        if parts.scheme not in ("http", "https") or parts.netloc.lower() not in allowed:
            raise CrmError(f"download_url host {parts.netloc!r} is not the CRM's (allowed: {sorted(allowed)})")
        return full

    async def download(self, url: str) -> bytes:
        resp = await self.request("GET", self.allowed_download(url))
        if len(resp.content) > MAX_DOCUMENT_BYTES:
            raise CrmError("the document is larger than 8 MB")
        return resp.content

    async def health(self) -> dict[str, Any]:
        t0 = time.perf_counter()
        try:
            resp = await self.http.get(self.m.endpoints.health, headers=self.m.auth_headers(), timeout=3)
        except httpx.HTTPError as e:
            return {"reachable": False, "error": type(e).__name__, "base_url": self.base_url}
        return {"reachable": resp.status_code < 500, "status": resp.status_code, "base_url": self.base_url,
                "latency_ms": round((time.perf_counter() - t0) * 1000, 1)}

    # ---------------------------------------------------------------- the only writes: a note and a suggestion

    async def post_note(self, crm_case_id: str, body: str) -> Any:
        c = self.m.constants
        payload = self.m.write("note", {"author": c.note_author, "body": body, "kind": c.note_kind})
        return await self._json("POST", self.m.endpoints.notes.format(case_id=quote(str(crm_case_id), safe="")),
                                json=payload)

    def suggestion_payload(self, suggestion_id: str, kind: str, rule: str,
                           draft: dict[str, Any] | None) -> dict[str, Any]:
        d = None if draft is None else self.m.write("draft", {k: draft.get(k) for k in ("to", "subject", "body",
                                                                                         "language")})
        return self.m.write("suggestion", {"suggestion_id": suggestion_id, "kind": self.m.crm_kind(kind),
                                           "rule": rule, "draft": d, "status": self.m.constants.suggestion_status})

    async def post_suggestion(self, crm_case_id: str, suggestion_id: str, kind: str, rule: str,
                              draft: dict[str, Any] | None) -> Any:
        return await self._json("POST", self.m.endpoints.suggestions.format(case_id=quote(str(crm_case_id), safe="")),
                                json=self.suggestion_payload(suggestion_id, kind, rule, draft))


def _retry_after(raw: str | None) -> float | None:
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        return None
