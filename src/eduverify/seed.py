"""Load the synthetic institutions and cases (data/*.json) into the database.

Tolerant on purpose: a missing file means an empty list, unknown keys are ignored, records that already exist
are left alone (so seeding twice is harmless).
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .db import Case, CaseEvent, Institution, Request


def read_json_list(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    data = json.loads(path.read_text(encoding="utf-8") or "[]")
    if isinstance(data, dict):  # {"institutions": [...]} is accepted too
        data = next((v for v in data.values() if isinstance(v, list)), [])
    return [d for d in data if isinstance(d, dict)]


def parse_dt(raw: str | None) -> datetime:
    if not raw:
        return datetime.now(UTC)
    dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def parse_date(raw: str | None) -> date:
    if not raw:
        return datetime.now(UTC).date()
    return date.fromisoformat(str(raw)[:10])


def institution_from(d: dict[str, Any]) -> Institution:
    return Institution(
        id=str(d["id"]), name_en=d.get("name_en", ""), name_ar=d.get("name_ar", "") or "",
        aliases=list(d.get("aliases") or []), country=d.get("country", "") or "",
        accredited=bool(d.get("accredited", True)), verification_email=d.get("verification_email", ""),
        alt_contact_email=d.get("alt_contact_email") or None,
        typical_response_days=int(d.get("typical_response_days") or 5),
        requires_consent_form=bool(d.get("requires_consent_form", False)), fee_aed=d.get("fee_aed"),
    )


def case_from(d: dict[str, Any]) -> tuple[Case, list[Request]]:
    case = Case(
        id=d["case_id"], holder_name_en=d.get("holder_name_en", ""), holder_name_ar=d.get("holder_name_ar", "") or "",
        institution_id=str(d["institution_id"]), degree=d.get("degree", "") or "", major=d.get("major", "") or "",
        graduation_year=d.get("graduation_year"), certificate_number=str(d.get("certificate_number") or ""),
        opened_at=parse_date(d.get("opened_at")), status="awaiting_reply",
    )
    reqs, reminders = [], 0
    rows = sorted(d.get("requests") or [], key=lambda r: str(r.get("sent_at") or ""))
    for i, r in enumerate(rows):
        kind = str(r.get("kind") or "")
        if not kind:
            if i == 0:
                kind = "initial"
            elif any(w in str(r.get("subject", "")).lower() for w in ("remind", "تذكير")) and reminders < 2:
                reminders += 1
                kind = f"reminder_{reminders}"
            else:
                kind = "followup"
        reqs.append(Request(
            id=str(r.get("request_id") or f"{case.id}-R{i + 1}"), case_id=case.id, kind=kind,
            sent_at=parse_dt(r.get("sent_at")), to=r.get("to", ""), subject=r.get("subject", ""),
            reference=r.get("reference", "") or case.id,
        ))
    return case, reqs


async def seed(s: AsyncSession, data_dir: Path) -> dict[str, int]:
    inst_rows = read_json_list(data_dir / "institutions.json")
    case_rows = read_json_list(data_dir / "cases.json")
    have_inst = set((await s.scalars(select(Institution.id))).all())
    have_case = set((await s.scalars(select(Case.id))).all())
    added_i = added_c = 0
    for d in inst_rows:
        if str(d.get("id")) not in have_inst:
            s.add(institution_from(d))
            have_inst.add(str(d.get("id")))
            added_i += 1
    await s.flush()
    for d in case_rows:
        if d.get("case_id") in have_case or str(d.get("institution_id")) not in have_inst:
            continue
        case, reqs = case_from(d)
        s.add(case)
        s.add(CaseEvent(case_id=case.id, at=datetime.combine(case.opened_at, datetime.min.time(), UTC),
                        kind="opened", text=f"Case opened for {case.holder_name_en}"))
        for r in reqs:
            s.add(r)
            s.add(CaseEvent(case_id=case.id, at=r.sent_at, kind="request_sent", text=f"{r.kind} to {r.to}",
                            data={"request_id": r.id}))
        have_case.add(case.id)
        added_c += 1
    await s.commit()
    return {"institutions": added_i, "cases": added_c}
