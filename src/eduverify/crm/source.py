"""Where cases come from. CASE_SOURCE=local (default) | http | sql.

LocalCaseSource    the Copilot's own database, as before (the seeded or imported cases)
HttpCrmCaseSource  the CRM's REST API (CONTRACT.md section 2), through the mapping: the recommended path
SqlCaseSource      read-only SELECTs on views the CRM's DBA creates (SQLAlchemy async: SQL Server through
                   mssql+aioodbc, PostgreSQL through asyncpg, SQLite through aiosqlite). Optional, for CRMs
                   without an API. It never writes: there is no INSERT/UPDATE/DELETE in this module.

A source answers three questions: a case by its CRM id, candidate cases for some text, an institution by id. The
cases it returns are mirrored into the Copilot's own tables (`mirror()`), so the existing matching, policy, drafts
and timeline run unchanged; matching only looks at the source's candidates (`service.ingest(case_ids=...)`).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Protocol

from sqlalchemy import String, cast, column, func, or_, select, table
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

from ..db import Case, Institution, utcnow
from ..matching import REF_RE, is_arabic
from ..reader import EmailIn
from .client import CrmClient
from .mapping import Mapping


@dataclass
class InstitutionRecord:
    id: str
    name_en: str
    name_ar: str = ""
    country: str = ""
    verification_email: str = ""
    alt_contact_email: str | None = None
    typical_response_days: int = 5
    accredited: bool = True
    aliases: list[str] = field(default_factory=list)


@dataclass
class CaseRecord:
    crm_id: str
    reference: str
    holder_name_en: str
    holder_name_ar: str = ""
    institution_id: str = ""
    institution_name: str = ""
    degree: str = ""
    major: str = ""
    graduation_year: int | None = None
    certificate_number: str = ""
    opened_at: date | None = None
    institution: InstitutionRecord | None = None

    @property
    def case_id(self) -> str:
        """The Copilot's case id: the reference institutions quote, else the CRM's key."""
        return self.reference or self.crm_id


class CaseSource(Protocol):
    kind: str

    async def get_case(self, crm_case_id: str) -> CaseRecord | None: ...
    async def search(self, text: str) -> list[CaseRecord]: ...
    async def get_institution(self, institution_id: str) -> InstitutionRecord | None: ...


# ------------------------------------------------------------------ converting


def _str(v: Any) -> str:
    return "" if v is None else str(v).strip()


def _int(v: Any) -> int | None:
    try:
        return int(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _date(v: Any) -> date | None:
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v)[:10]) if v else None
    except ValueError:
        return None


def case_from(values: dict[str, Any]) -> CaseRecord | None:
    crm_id = _str(values.get("crm_id"))
    if not crm_id:
        return None
    return CaseRecord(crm_id=crm_id, reference=_str(values.get("reference")),
                      holder_name_en=_str(values.get("holder_name_en")),
                      holder_name_ar=_str(values.get("holder_name_ar")),
                      institution_id=_str(values.get("institution_id")),
                      institution_name=_str(values.get("institution_name")), degree=_str(values.get("degree")),
                      major=_str(values.get("major")), graduation_year=_int(values.get("graduation_year")),
                      certificate_number=_str(values.get("certificate_number")),
                      opened_at=_date(values.get("opened_at")))


def institution_from(values: dict[str, Any]) -> InstitutionRecord | None:
    iid = _str(values.get("id"))
    if not iid:
        return None
    aliases = values.get("aliases")
    acc = values.get("accredited")
    return InstitutionRecord(
        id=iid, name_en=_str(values.get("name_en")) or iid, name_ar=_str(values.get("name_ar")),
        country=_str(values.get("country")), verification_email=_str(values.get("verification_email")),
        alt_contact_email=_str(values.get("alt_contact_email")) or None,
        typical_response_days=_int(values.get("typical_response_days")) or 5,
        accredited=True if acc is None else (acc if isinstance(acc, bool) else _str(acc).lower() in
                                             {"1", "true", "yes", "y"}),
        aliases=[str(a) for a in aliases] if isinstance(aliases, list) else [])


# ------------------------------------------------------------------ what to search for in an email

CERT_RE = re.compile(r"\b(?=[A-Z0-9/\-]*\d)(?=[A-Z0-9/\-]*[A-Z])[A-Z0-9][A-Z0-9/\-]{5,24}\b")
EN_NAME_RE = re.compile(r"\b[A-Z][a-z'’]+(?:[ -](?:(?:Al|El|Bin|Abdul|Abdel|al|el|bin)[ -])?[A-Z][a-z'’]+){1,3}\b")
AR_WORDS_RE = re.compile(r"[ء-ي]{2,}(?:\s+[ء-ي]{2,}){1,3}")
NOT_NAMES = {"Dear Sir", "Best Regards", "Kind Regards", "Thank You", "Registrar Office", "Student Affairs"}


def search_terms(email: EmailIn, limit: int = 8) -> list[str]:
    """Strong keys first (our references, certificate-like tokens), then name-like phrases, at most `limit`."""
    text = f"{email.subject}\n{email.body}"
    terms: list[str] = []

    def add(t: str) -> None:
        t = " ".join(t.split())
        if t and t not in terms and len(terms) < limit:
            terms.append(t)

    for m in REF_RE.finditer(text):
        add(f"EV-{m.group(1)}-{m.group(2)}")
    for m in CERT_RE.finditer(text.upper() if not is_arabic(text) else text):
        if not REF_RE.fullmatch(m.group(0)):
            add(m.group(0))
    for m in EN_NAME_RE.finditer(text):
        if m.group(0) not in NOT_NAMES:
            add(m.group(0))
    for m in AR_WORDS_RE.finditer(text):
        words = m.group(0).split()
        add(" ".join(words[:2]))
    return terms


async def candidates_for(source: CaseSource, email: EmailIn, crm_case_id: str | None = None) -> list[CaseRecord]:
    """The CRM's own link first (if the CRM already filed the email on a case), then its search results."""
    out: dict[str, CaseRecord] = {}
    if crm_case_id:
        c = await source.get_case(crm_case_id)
        if c is not None:
            out[c.crm_id] = c
    for term in search_terms(email):
        for c in await source.search(term):
            out.setdefault(c.crm_id, c)
    return list(out.values())


# ------------------------------------------------------------------ the sources


class LocalCaseSource:
    """The Copilot's own tables (current behaviour). A CRM case id is the Copilot's case id."""

    kind = "local"

    def __init__(self, sessions: Any) -> None:
        self.sessions = sessions

    async def get_case(self, crm_case_id: str) -> CaseRecord | None:
        async with self.sessions() as s:
            c = await s.get(Case, crm_case_id)
            return None if c is None else _record_of(c)

    async def search(self, text: str) -> list[CaseRecord]:
        q = f"%{text.lower()}%"
        async with self.sessions() as s:
            rows = await s.scalars(select(Case).where(or_(
                func.lower(Case.id).like(q), func.lower(Case.certificate_number).like(q),
                func.lower(Case.holder_name_en).like(q), Case.holder_name_ar.like(f"%{text}%"))).limit(20))
            return [_record_of(c) for c in rows]

    async def get_institution(self, institution_id: str) -> InstitutionRecord | None:
        async with self.sessions() as s:
            i = await s.get(Institution, institution_id)
            if i is None:
                return None
            return InstitutionRecord(i.id, i.name_en, i.name_ar, i.country, i.verification_email,
                                     i.alt_contact_email, i.typical_response_days, i.accredited, list(i.aliases or []))


def _record_of(c: Case) -> CaseRecord:
    return CaseRecord(crm_id=c.id, reference=c.id, holder_name_en=c.holder_name_en, holder_name_ar=c.holder_name_ar,
                      institution_id=c.institution_id, degree=c.degree, major=c.major,
                      graduation_year=c.graduation_year, certificate_number=c.certificate_number, opened_at=c.opened_at)


class HttpCrmCaseSource:
    """Cases from the CRM's REST API, mapped by mapping.yaml."""

    kind = "http"

    def __init__(self, client: CrmClient) -> None:
        self.client, self.m = client, client.m

    async def get_case(self, crm_case_id: str) -> CaseRecord | None:
        data = await self.client.get_case(crm_case_id)
        return None if data is None else case_from(self.m.read("case", data))

    async def search(self, text: str) -> list[CaseRecord]:
        out = [case_from(self.m.read("case", row)) for row in await self.client.search_cases(text)]
        return [c for c in out if c is not None]

    async def get_institution(self, institution_id: str) -> InstitutionRecord | None:
        data = await self.client.get_institution(institution_id)
        return None if data is None else institution_from(self.m.read("institution", data))


class SqlCaseSource:
    """Read-only SELECTs on two views (names and columns from `mapping.sql`). Any SQLAlchemy async dialect.

    SQL Server (the expected target for EF Core CRMs): mssql+aioodbc://copilot_ro:<pw>@host/CrmDb?
    driver=ODBC+Driver+18+for+SQL+Server&Encrypt=yes&ApplicationIntent=ReadOnly
    """

    kind = "sql"

    def __init__(self, mapping: Mapping, url: str | None = None, engine: AsyncEngine | None = None) -> None:
        conf = mapping.sql
        if not conf.case_columns or not conf.institution_columns:
            raise ValueError("mapping.sql needs case_columns and institution_columns")
        self.conf = conf
        if engine is None:
            if not url:
                raise ValueError(f"CASE_SOURCE=sql needs a database URL in {conf.url_env}")
            engine = create_async_engine(url)
        self.engine = engine
        self.cases = _view(conf.cases_view, conf.case_columns.values())
        self.insts = _view(conf.institutions_view, conf.institution_columns.values())

    async def aclose(self) -> None:
        await self.engine.dispose()

    async def _rows(self, stmt: Any) -> list[dict[str, Any]]:
        async with self.engine.connect() as conn:
            if conn.dialect.name == "postgresql":
                conn = await conn.execution_options(postgresql_readonly=True)
            res = await conn.execute(stmt)
            rows = [dict(r._mapping) for r in res.fetchall()]
            await conn.rollback()  # nothing to keep: reads only
            return rows

    def _case(self, row: dict[str, Any]) -> CaseRecord | None:
        return case_from({name: row.get(col) for name, col in self.conf.case_columns.items()})

    async def get_case(self, crm_case_id: str) -> CaseRecord | None:
        key = self.cases.c[self.conf.case_columns["crm_id"]]  # compared as text: int or string keys alike
        rows = await self._rows(select(self.cases).where(cast(key, String(120)) == str(crm_case_id)).limit(1))
        return self._case(rows[0]) if rows else None

    async def search(self, text: str) -> list[CaseRecord]:
        cols = self.conf.case_columns
        q = text.strip().lower()
        if not q:
            return []
        conds = []
        for name in ("reference", "certificate_number", "holder_name_en"):
            if name in cols:
                conds.append(func.lower(self.cases.c[cols[name]]).like(f"%{q}%"))
        if "holder_name_ar" in cols:
            conds.append(self.cases.c[cols["holder_name_ar"]].like(f"%{text.strip()}%"))
        rows = await self._rows(select(self.cases).where(or_(*conds)).limit(self.conf.search_limit))
        return [c for c in (self._case(r) for r in rows) if c is not None]

    async def get_institution(self, institution_id: str) -> InstitutionRecord | None:
        cols = self.conf.institution_columns
        key = cast(self.insts.c[cols["id"]], String(120))
        rows = await self._rows(select(self.insts).where(key == str(institution_id)).limit(1))
        if not rows:
            return None
        return institution_from({name: rows[0].get(col) for name, col in cols.items()})


def _view(name: str, cols: Any) -> Any:
    schema, _, view = name.rpartition(".")
    return table(view, *(column(c) for c in dict.fromkeys(cols)), schema=schema or None)


# ------------------------------------------------------------------ mirroring into the Copilot's tables


async def mirror(s: AsyncSession, source: CaseSource, records: list[CaseRecord]) -> dict[str, str]:
    """Upsert the source's cases (and their institutions) into the Copilot's tables. Returns {crm_id: case_id}.

    The CRM is the source of truth for the case's facts; the Copilot keeps its own status and timeline."""
    out: dict[str, str] = {}
    inst_cache: dict[str, InstitutionRecord | None] = {}
    for r in records:
        iid = r.institution_id or (f"crm-{r.institution_name.lower().replace(' ', '-')[:50]}"
                                   if r.institution_name else "crm-unknown")
        if iid not in inst_cache:
            inst_cache[iid] = r.institution or (await source.get_institution(iid) if r.institution_id else None)
        ir = inst_cache[iid] or InstitutionRecord(id=iid, name_en=r.institution_name or iid)
        inst = await s.get(Institution, iid)
        if inst is None:
            inst = Institution(id=iid, name_en=ir.name_en, verification_email=ir.verification_email)
            s.add(inst)
        if inst_cache[iid] is not None or not inst.name_en:
            inst.name_en, inst.name_ar = ir.name_en, ir.name_ar or inst.name_ar
            inst.country = ir.country or inst.country
            inst.verification_email = ir.verification_email or inst.verification_email or ""
            inst.alt_contact_email = ir.alt_contact_email or inst.alt_contact_email
            inst.typical_response_days, inst.accredited = ir.typical_response_days, ir.accredited
            inst.aliases = ir.aliases or list(inst.aliases or [])
        cid = r.case_id[:32]
        c = await s.get(Case, cid)
        if c is None:
            c = Case(id=cid, opened_at=r.opened_at or utcnow().date(), status="awaiting_reply", institution_id=iid,
                     holder_name_en=r.holder_name_en)
            s.add(c)
        c.holder_name_en, c.holder_name_ar, c.institution_id = r.holder_name_en, r.holder_name_ar, iid
        c.degree, c.major, c.graduation_year = r.degree, r.major, r.graduation_year
        c.certificate_number = r.certificate_number
        out[r.crm_id] = cid
    await s.flush()
    return out
