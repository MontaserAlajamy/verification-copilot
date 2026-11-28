"""API for the institution knowledge graph, under /v1/kg. Read-only except POST /v1/kg/learn, which stores the
contacts learned from replies that forwarded a request. Nothing here sends email or verifies a degree.

The graph is built per request from the tables we already hold (see graph.py for why), so it always agrees with the
chase board: same cases, same statuses, same demo visitor.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import date
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import select

from . import graph as kg
from . import service
from .db import CaseEvent, Document, Institution, ReplyAnalysis
from .db import Request as SentRequest
from .service import scoped

TodayFn = Callable[[Any, str | None, str | None], Awaitable[date]]


async def load_graph(s: Any, owner: str | None, cert_formats: dict[str, dict[str, Any]] | None = None
                     ) -> tuple[kg.KnowledgeGraph, list[Any]]:
    """The graph for a visitor: institutions, cases as they see them, their timeline, documents, stored edges and
    the contacts the replies taught us. Returns the graph and the reply analyses it learned from."""
    insts = list((await s.scalars(select(Institution).order_by(Institution.id))).all())
    cases = await service.load_cases(s, owner)
    reqs = list((await s.scalars(select(SentRequest).where(scoped(SentRequest.owner, owner)))).all())
    events = list((await s.scalars(select(CaseEvent).where(CaseEvent.kind.in_(("request_sent", "reply")),
                                                           scoped(CaseEvent.owner, owner)))).all())
    docs = list((await s.scalars(select(Document).where(scoped(Document.owner, owner)))).all())
    stored = list((await s.scalars(select(kg.KgEdge).where(scoped(kg.KgEdge.owner, owner)))).all())
    analyses = list((await s.scalars(select(ReplyAnalysis).where(
        ReplyAnalysis.label == "forwarded", ReplyAnalysis.case_id.is_not(None),
        scoped(ReplyAnalysis.owner, owner)).order_by(ReplyAnalysis.id))).all())
    case_inst = {c.id: c.institution_id for c in cases}
    known: dict[str, set[str]] = {}
    for i in insts:
        known[i.id] = {a.lower() for a in (i.verification_email, i.alt_contact_email) if a}
    for e in stored:  # already stored: do not derive twice
        if e.type == "FORWARDED_TO" and e.src.startswith("inst:"):
            known.setdefault(e.src[5:], set()).add(e.dst.removeprefix("contact:"))
    derived = kg.derive_forward_edges(analyses, case_inst, known)
    g = kg.build_graph(insts, cases, requests=reqs, events=events, documents=docs,
                       stored_edges=[*stored, *derived], cert_formats=cert_formats)
    return g, analyses


def make_router(get_owner: Callable[..., Any], today: TodayFn) -> APIRouter:
    router = APIRouter(prefix="/v1/kg", tags=["knowledge graph"])
    Owner = Depends(get_owner)

    async def graph_of(request: Request, owner: str | None):
        async with request.app.state.sessions() as s:
            g, _ = await load_graph(s, owner, getattr(request.app.state, "cert_formats", None))
            day = await today(s, owner, None)
        return g, day

    def need(g: kg.KnowledgeGraph, institution_id: str) -> None:
        if kg.inst_id(institution_id) not in g.nodes:
            raise HTTPException(404, "institution not found")

    @router.get("/summary")
    async def summary(request: Request, owner: str | None = Owner) -> dict:
        g, day = await graph_of(request, owner)
        return {**g.stats(), "today": day.isoformat(), "slow": len(kg.slow_institutions(g, day)),
                "unaccredited_with_open_cases": len(kg.unaccredited_open(g))}

    @router.get("/search")
    async def search(request: Request, q: str = Query(min_length=1, max_length=200), country: str | None = None,
                     year: int | None = Query(default=None, ge=1900, le=2100), limit: int = Query(5, ge=1, le=10),
                     owner: str | None = Owner) -> dict:
        """The institution a name is (English, Arabic, alias, abbreviation or former name), with the path that
        explains it; or the closest candidates when it will not say."""
        g, _ = await graph_of(request, owner)
        res = g.resolve(q, year=year, country=country)
        out = res.out()
        out["candidates"] = out["candidates"][:limit]
        out["query"] = q
        return out

    @router.get("/resolve")
    async def resolve(request: Request, name: str = Query(min_length=1, max_length=200), country: str | None = None,
                      year: int | None = Query(default=None, ge=1900, le=2100), owner: str | None = Owner) -> dict:
        g, _ = await graph_of(request, owner)
        res = g.resolve(name, year=year, country=country)
        return {**res.out(), "query": name}

    @router.get("/institutions")
    async def institutions(request: Request, owner: str | None = Owner) -> list[dict]:
        g, day = await graph_of(request, owner)
        out = []
        for n in g.institutions():
            cases = kg.cases_of(g, n.props["id"])
            out.append({"id": n.props["id"], "name_en": n.label, "name_ar": n.props.get("name_ar", ""),
                        "country": n.props.get("country", ""), "accredited": n.props["accredited"],
                        "cases": len(cases), "open_cases": sum(c.props["status"] not in kg.CLOSED_STATUSES
                                                               for c in cases)})
        return out

    @router.get("/institutions/{institution_id}")
    async def institution(institution_id: str, request: Request, owner: str | None = Owner) -> dict:
        """Names (with valid-from/until), accreditation, contacts (including the learned ones), cases and their
        states, and the average reply time measured from the case timelines."""
        g, day = await graph_of(request, owner)
        need(g, institution_id)
        return {**(kg.profile(g, institution_id, day) or {}), "today": day.isoformat()}

    @router.get("/waiting")
    async def waiting(request: Request, min_days: int = Query(5, ge=0, le=365), institution: str | None = None,
                      on: str | None = None, owner: str | None = Owner) -> dict:
        """Open cases waiting on their institution for more than `min_days` business days."""
        g, day = await graph_of(request, owner)
        if on:
            try:
                day = date.fromisoformat(on)
            except ValueError as e:
                raise HTTPException(422, "on must be an ISO date") from e
        if institution:
            need(g, institution)
        rows = kg.waiting(g, min_days, day, institution)
        return {"today": day.isoformat(), "min_days": min_days, "count": len(rows), "cases": rows}

    @router.get("/slow")
    async def slow(request: Request, min_ratio: float = Query(kg.SLOW_RATIO, ge=0.1, le=20),
                   owner: str | None = Owner) -> dict:
        """Institutions whose observed days (replies measured plus open waits so far) run above their typical
        answer time."""
        g, day = await graph_of(request, owner)
        rows = kg.slow_institutions(g, day, min_ratio)
        return {"today": day.isoformat(), "min_ratio": min_ratio, "count": len(rows), "institutions": rows}

    @router.get("/unaccredited-open")
    async def unaccredited_open(request: Request, owner: str | None = Owner) -> dict:
        g, _ = await graph_of(request, owner)
        rows = kg.unaccredited_open(g)
        return {"count": len(rows), "institutions": rows}

    @router.get("/flags")
    async def flags(request: Request, institution_id: str | None = None, printed_name: str | None = None,
                    graduation_year: int | None = Query(default=None, ge=1900, le=2100),
                    certificate_number: str | None = Query(default=None, max_length=80),
                    country: str | None = None, owner: str | None = Owner) -> dict:
        """Red flags the graph raises for a document's claims. A flag means a person looks; none says "fake"."""
        g, _ = await graph_of(request, owner)
        if institution_id:
            need(g, institution_id)
        if not institution_id and not printed_name:
            raise HTTPException(422, "give institution_id or printed_name")
        rows = kg.red_flags(g, institution_id=institution_id, printed_name=printed_name,
                            graduation_year=graduation_year, certificate_number=certificate_number, country=country)
        return {"flags": rows, "needs_a_person": bool(rows)}

    @router.get("/neighbours/{node_id:path}")
    async def neighbours(node_id: str, request: Request, depth: int = Query(1, ge=1, le=2),
                         limit: int = Query(60, ge=5, le=200), owner: str | None = Owner) -> dict:
        """A node and what it connects to, for the neighbourhood picture."""
        g, _ = await graph_of(request, owner)
        if node_id not in g.nodes and kg.inst_id(node_id) in g.nodes:
            node_id = kg.inst_id(node_id)  # "INST-01" is accepted for "inst:INST-01"
        out = g.neighbours(node_id, depth, limit)
        if out is None:
            raise HTTPException(404, "node not found")
        return out

    @router.post("/learn")
    async def learn(request: Request, owner: str | None = Owner) -> dict:
        """Store the contacts learned from replies that forwarded a request. They stay unverified until a person
        confirms them; the chaser never writes to them on its own."""
        async with request.app.state.sessions() as s:
            g, analyses = await load_graph(s, owner, getattr(request.app.state, "cert_formats", None))
            case_inst = {n.props["id"]: n.props["institution_id"] for n in g.nodes.values() if n.type == "Case"}
            known: dict[str, set[str]] = {}
            for n in g.institutions():
                known[n.props["id"]] = {g.nodes[e.dst].props["address"] for e in g.out_of(n.id, "CONTACT")}
            added = await kg.learn_forwards(s, analyses, case_inst, known, owner)
            await s.commit()
        return {"stored": [{"institution": r.src.removeprefix("inst:"), "contact": r.dst.removeprefix("contact:"),
                            "case_id": (r.props or {}).get("case_id")} for r in added], "count": len(added)}

    return router
