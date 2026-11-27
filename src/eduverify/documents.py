"""Document intake, the workflow: file -> vision model reads it -> code resolves the institution -> code checks it
against the case -> stored with a timeline entry. Shared by the API and the evals.

The result's decision is "consistent_with_case" or "needs_a_person". It is never "verified": only a person
verifies a degree, after the institution confirms it.

intake() takes an optional async `on_event` callback for the live flow: upload, extract_start, field (one per
field the model filled, sent when its answer arrives), extract, resolve, checks, decision.
"""

from __future__ import annotations

import hashlib
import io
import json
import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .checks import check_document
from .db import CaseEvent, Document, Institution, utcnow
from .extractor import FIELDS, ExtractResult, extract_document
from .llm import LLM, FakeVision, Image
from .service import get_case, load_cases
from .storage import Storage, key_for

OnEvent = Callable[[dict[str, Any]], Awaitable[None]]

DECISION_TEXT = {"consistent_with_case": "consistent with the case: a person signs off",
                 "needs_a_person": "needs a person"}


async def _quiet(_: dict[str, Any]) -> None:
    return None


# ------------------------------------------------------------------ data files


def load_manifest(data_dir: Path) -> list[dict[str, Any]]:
    path = data_dir / "documents" / "manifest.jsonl"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    rows = []
    for ln in lines:
        if ln.strip():
            try:
                rows.append(json.loads(ln))
            except ValueError:
                continue
    return [r for r in rows if r.get("doc_id") and r.get("file")]


def load_cert_formats(data_dir: Path) -> dict[str, dict[str, Any]]:
    try:
        d = json.loads((data_dir / "cert_formats.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return d if isinstance(d, dict) else {}


def sample_path(data_dir: Path, row: dict[str, Any]) -> Path | None:
    """The file of a manifest row, only inside data/documents (the name comes from a data file, still checked)."""
    base = (data_dir / "documents").resolve()
    p = (base / str(row.get("file", "")).split("/")[-1]).resolve()
    return p if p.parent == base and p.is_file() else None


def fake_answers(data_dir: Path, manifest: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """sha256 of each sample image -> its known fields, for FakeVision (offline demo and CI gate)."""
    out = {}
    for row in manifest:
        p = sample_path(data_dir, row)
        if p is None:
            continue
        exp = dict(row.get("expected") or {})
        fields = {k: exp.get(k) for k in FIELDS}
        fields.update(doc_type=row.get("doc_type", "certificate"), language=row.get("language", "en"),
                      notes="offline stand-in: the sample's known fields, not a model reading")
        out[hashlib.sha256(p.read_bytes()).hexdigest()] = fields
    return out


def build_fake_vision(data_dir: Path) -> FakeVision:
    return FakeVision(fake_answers(data_dir, load_manifest(data_dir)))


def pick_samples(manifest: list[dict[str, Any]], n: int = 10) -> list[dict[str, Any]]:
    """A spread for the demo: every quality and language, clean ones and each kind of planted issue."""
    picked: list[dict[str, Any]] = []

    def take(pred) -> None:
        for r in manifest:
            if len(picked) < n and r not in picked and pred(r):
                picked.append(r)
                return

    for issue in ("not_matching_case", "name_mismatch", "impossible_dates", "cert_number_format",
                  "unaccredited_institution"):
        take(lambda r, i=issue: i in (r.get("planted_issues") or []))
    for q in ("clean", "scan", "photo", "degraded"):
        for lang in ("en", "ar", "bilingual"):
            take(lambda r, q=q, lang=lang: r.get("quality") == q and r.get("language") == lang
                 and not r.get("planted_issues"))
    take(lambda r: r.get("doc_type") == "transcript")
    for r in manifest:
        if len(picked) >= n:
            break
        if r not in picked:
            picked.append(r)
    order = {r["doc_id"]: i for i, r in enumerate(manifest)}
    return sorted(picked, key=lambda r: order[r["doc_id"]])


def sample_out(row: dict[str, Any]) -> dict[str, Any]:
    lang = {"en": "EN", "ar": "AR", "bilingual": "EN/AR"}.get(row.get("language", ""), "")
    issues = row.get("planted_issues") or []
    return {"doc_id": row["doc_id"], "case_id": row.get("case_id"), "doc_type": row.get("doc_type"),
            "language": row.get("language"), "quality": row.get("quality"),
            "title": f"{(row.get('doc_type') or 'document').capitalize()} · {row.get('quality', '')} · {lang}",
            "tone": "trap" if issues else "",
            "thumb_url": f"v1/documents/samples/{row['doc_id']}/image?size=thumb",
            "image_url": f"v1/documents/samples/{row['doc_id']}/image"}


def thumbnail(data: bytes, side: int = 360) -> bytes:
    from PIL import Image as PILImage

    with PILImage.open(io.BytesIO(data)) as im:
        im.thumbnail((side, side))
        buf = io.BytesIO()
        im.convert("RGB").save(buf, "JPEG", quality=78)
        return buf.getvalue()


# ------------------------------------------------------------------ the intake


def document_out(d: Document) -> dict[str, Any]:
    image_url = (f"v1/documents/samples/{d.sample_id}/image" if d.sample_id else f"v1/documents/{d.id}/image")
    return {"document_id": d.id, "case_id": d.case_id, "filename": d.filename, "mime": d.mime, "size": d.size,
            "sha256": d.sha256, "sample_id": d.sample_id, "doc_type": d.doc_type, "extracted": d.extraction,
            "checks": d.checks, "decision": d.decision, "decision_text": DECISION_TEXT.get(d.decision, d.decision),
            "model": d.model, "tokens": {"in": d.input_tokens, "out": d.output_tokens}, "latency_ms": d.latency_ms,
            "created_at": d.created_at, "image_url": image_url,
            "rule": "the AI reads and the code checks; only a person verifies a degree"}


async def intake(s: AsyncSession, llm: LLM, case_id: str, original: bytes, image: Image, filename: str,
                 mime: str, storage: Storage | None = None, owner: str | None = None,
                 cert_formats: dict[str, dict[str, Any]] | None = None, sample_id: str | None = None,
                 on_event: OnEvent | None = None, now: datetime | None = None,
                 prices: tuple[float, float] = (0.0, 0.0)) -> dict[str, Any]:
    """Read, check and store one document for a case. Raises LookupError if the case does not exist."""
    emit = on_event or _quiet
    t0 = time.perf_counter()
    now = now or utcnow()
    case = await get_case(s, case_id, owner)
    if case is None:
        raise LookupError("case not found")
    sha = hashlib.sha256(original).hexdigest()
    await emit({"type": "upload", "case_id": case_id, "filename": filename, "mime": mime, "size": len(original),
                "sha256": sha, "sample_id": sample_id})
    await emit({"type": "extract_start", "model": llm.name})
    ex: ExtractResult = await extract_document(llm, image)
    f = ex.fields
    if f is not None:
        for name in FIELDS:
            v = getattr(f, name)
            if v is not None:
                await emit({"type": "field", "name": name, "value": v, "confidence": f.confidence.get(name)})
    await emit({"type": "extract", "ok": f is not None, "error": ex.error, "latency_ms": ex.latency_ms,
                "model": ex.model, "tokens": {"in": ex.usage.input_tokens, "out": ex.usage.output_tokens},
                "doc_type": f.doc_type if f else None, "language": f.language if f else None,
                "unreadable": f.unreadable if f else [], "confidence": f.confidence if f else {},
                "contains_instructions": bool(f and f.contains_instructions)})

    if f is None:
        checks: dict[str, Any] = {
            "extracted": None, "resolved_institution": None, "resolution": {}, "comparisons": [],
            "flags": [{"type": "unreadable_document", "reason": f"the model gave no valid reading ({ex.error})",
                       "fields": []}],
            "decision": "needs_a_person", "decision_reason": "the document could not be read: a person reads it",
            "other_case": None, "note": "Checks by code. Only a person verifies a degree."}
        await emit({"type": "resolve", "institution": None, "reason": "nothing was read"})
    else:
        insts = list((await s.scalars(select(Institution))).all())
        cases = await load_cases(s, owner)
        res = check_document(f, case, insts, cert_formats or {}, cases)
        checks = res.as_dict()
        await emit({"type": "resolve", "institution": checks["resolved_institution"],
                    "printed": f.institution_name_printed, "reason": res.resolution.get("reason", "")})
    await emit({"type": "checks", "comparisons": checks["comparisons"], "flags": checks["flags"]})

    storage_key = None
    if storage is not None and sample_id is None:
        storage_key = storage.put(key_for(sha, mime), original)
    doc = Document(case_id=case_id, owner=owner, filename=filename[:255], mime=mime, size=len(original),
                   storage_key=storage_key, sample_id=sample_id, sha256=sha, doc_type=f.doc_type if f else None,
                   extraction={"fields": f.model_dump() if f else None, "raw": ex.raw, "error": ex.error},
                   checks=checks, decision=checks["decision"], model=ex.model,
                   input_tokens=ex.usage.input_tokens, output_tokens=ex.usage.output_tokens,
                   latency_ms=ex.latency_ms, created_at=now)
    s.add(doc)
    await s.flush()
    flags = [fl["type"] for fl in checks["flags"]]
    s.add(CaseEvent(case_id=case_id, at=now, kind="document", owner=owner, data={
        "document_id": doc.id, "decision": doc.decision, "flags": flags,
        "rule": "checks by code; only a person verifies"},
        text=f"{(f.doc_type if f else 'document')} read ({filename}): {DECISION_TEXT[doc.decision]}"
             + (f" ({', '.join(flags)})" if flags else "")))
    await s.commit()
    tin, tout = ex.usage.input_tokens, ex.usage.output_tokens
    out = document_out(doc)
    await emit({"type": "decision", "decision": doc.decision, "decision_text": DECISION_TEXT[doc.decision],
                "reason": checks["decision_reason"], "document_id": doc.id,
                "latency_ms": round((time.perf_counter() - t0) * 1000, 1), "model_ms": ex.latency_ms,
                "cost_usd": round((tin * prices[0] + tout * prices[1]) / 1e6, 6), "result": out})
    return out
