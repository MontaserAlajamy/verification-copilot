"""Institution knowledge graph: a small typed graph built from the data we already hold.

Nodes   Institution, Name (English, Arabic, alias, abbreviation, old name), Country, Accreditation status,
        Contact (verification address, alternate, learned), CertFormat, Case, Person (holder), Document
Edges   HAS_NAME  LOCATED_IN  ACCREDITED_AS  CONTACT  USES_FORMAT  CASE_FOR  HOLDER_OF  ABOUT_CASE  FORWARDED_TO

Why not a graph database: 30 institutions, a few hundred names and cases. The graph is built in memory per request
from the tables we already have (plus `kg_edges`, the stored edges: contacts learned from replies and accreditation
history), so there is nothing extra to run, back up or keep in step. Every query is a short walk over adjacency
lists. If this grows to millions of nodes the node/edge shapes below map straight onto a property-graph store.

resolve(name)     the institution a printed name belongs to, with the path that explains it
                  ("Oasis University" -[old name, until 2015]-> Al Waha University -[LOCATED_IN]-> UAE) and a
                  confidence. It abstains ("unresolved") or says "ambiguous" (one name, two countries) instead of
                  guessing: a person decides those.
red_flags(...)    flags the checks use: not accredited in the graduation year, certificate number format,
                  ambiguous name, a former name on a certificate issued after the change.
Queries           profile, waiting, slow, unaccredited_open, neighbours.

Nothing here verifies a degree or sends anything. A contact learned from a reply is stored unverified: a person
confirms it before it is ever written to.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from sqlalchemy import JSON, Integer, String, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from . import chaser
from .db import Base, UTCDateTime, utcnow
from .matching import EMAIL_RE, domain_of, is_arabic, norm_ar

__all__ = ["KgEdge", "KnowledgeGraph", "Resolution", "build_graph", "resolve", "red_flags", "default_graph",
           "graph_for", "learn_forwards", "derive_forward_edges"]

NODE_TYPES = ("Institution", "Name", "Country", "Accreditation", "Contact", "CertFormat", "Case", "Person",
              "Document")
EDGE_TYPES = ("HAS_NAME", "LOCATED_IN", "ACCREDITED_AS", "CONTACT", "USES_FORMAT", "CASE_FOR", "HOLDER_OF",
              "ABOUT_CASE", "FORWARDED_TO")

RESOLVE_THRESHOLD = 0.86
RESOLVE_MARGIN = 0.06
AMBIGUOUS_FLOOR = 0.60
CLOSED_STATUSES = {"verified", "not_verified"}  # only a person closes a case
WAITING_STATUSES = {"awaiting_reply", "waiting_auto_reply"}
SLOW_RATIO = 1.25
# replies that are not an answer from the institution: unrelated mail, an out-of-office
NOT_A_REPLY = {"ignore", "wait_until"}


# ------------------------------------------------------------------ stored edges (Postgres / SQLite)


class KgEdge(Base):
    """An edge we keep: a contact learned from a reply (FORWARDED_TO), or accreditation history."""

    __tablename__ = "kg_edges"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    src: Mapped[str] = mapped_column(String(120), index=True)  # node id, e.g. "inst:INST-01"
    dst: Mapped[str] = mapped_column(String(200), index=True)  # node id, e.g. "contact:exams@x.test"
    type: Mapped[str] = mapped_column(String(32), index=True)
    props: Mapped[dict] = mapped_column(JSON, default=dict)
    owner: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)  # demo visitor, else NULL
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=utcnow)




# ------------------------------------------------------------------ name normalisation

_ABBR = {"univ": "university", "uni": "university", "coll": "college", "inst": "institute", "intl": "international",
         "tech": "technology", "sci": "science", "polytechnic": "polytechnic", "bs": "business school"}
_EN_DROP = {"the", "of", "for", "and", "in", "at", "de"}
_EN_GENERIC = {"university", "college", "institute", "school", "academy", "technology", "technical", "polytechnic",
               "science", "sciences", "international", "open", "distance", "higher", "business", "management",
               "commerce", "engineering"}
_AR_DROP = {"في", "من", "و", "ل"}
_AR_GENERIC = {"جامعه", "كليه", "معهد", "مدرسه", "اكاديميه", "الدوليه", "دوليه", "المفتوحه", "مفتوحه", "العليا",
               "للتكنولوجيا", "تكنولوجيا", "للعلوم", "للادارة", "للتجاره", "للاعمال", "الاعمال", "الادارة"}


def _phon(tok: str) -> str:
    """A coarse sound key so Fustat/Fostat, Qaraqoram/Karakoram, Kordofan/Kurdufan, Sinai/Sinay compare equal."""
    t = tok
    for a, b in (("ph", "f"), ("ck", "k"), ("q", "k"), ("kh", "k"), ("sh", "s"), ("th", "t"), ("gh", "g"),
                 ("ou", "u"), ("oo", "u"), ("ee", "i"), ("ie", "i"), ("ey", "i"), ("ay", "i"), ("ai", "i"),
                 ("ei", "i"), ("aw", "u")):
        t = t.replace(a, b)
    t = re.sub(r"c(?=[eiy])", "s", t).replace("c", "k")
    t = t.replace("y", "i").replace("o", "u").replace("e", "i").replace("z", "s").replace("v", "f")
    t = t[:1] + t[1:].replace("h", "")
    return re.sub(r"(.)\1+", r"\1", t)


@dataclass(frozen=True)
class NameForm:
    """A name ready to compare: the tokens it is made of, the distinctive part and the generic words."""

    script: str  # "en" | "ar"
    key: str  # normalised, readable
    raw_len: int  # letters in the distinctive part before sound-keying
    distinct: str  # distinctive tokens, sound-keyed, spaces removed
    generic: frozenset[str]


def _generic_fix(t: str) -> str:
    """A misspelt generic word ("Univercity", "Collage", "Insitute") is read as the word it was meant to be."""
    if len(t) < 5 or t in _EN_GENERIC:
        return t
    best = max(_EN_GENERIC, key=lambda g: SequenceMatcher(None, t, g).ratio())
    return best if SequenceMatcher(None, t, best).ratio() >= 0.8 else t


def _en_tokens(text: str) -> list[str]:
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch)).lower().replace("'", "").replace("’", "")
    text = re.sub(r"\(.*?\)", " ", text).replace("&", " and ")
    out = []
    for t in re.findall(r"[a-z]+", text):
        t = _ABBR.get(t, t)
        for piece in t.split():
            if piece in ("el",):
                piece = "al"
            if piece not in _EN_DROP:
                out.append(piece)
    return out


def _ar_tokens(text: str) -> list[str]:
    text = re.sub(r"\(.*?\)", " ", text)
    out = []
    for t in norm_ar(text).split():
        if t in _AR_DROP:
            continue
        if t.startswith("ال") and len(t) > 4 and not t.startswith("الله"):
            t = t[2:]
        out.append(t)
    return out


def name_form(text: str, script: str | None = None) -> NameForm:
    script = script or ("ar" if is_arabic(text) else "en")
    if script == "ar":
        toks = _ar_tokens(text)
        gen = {t for t in toks if t in _AR_GENERIC or ("ال" + t) in _AR_GENERIC}
        dist = [t for t in toks if t not in gen]
        return NameForm("ar", " ".join(toks), len("".join(dist)), "".join(dist), frozenset(gen))
    toks = _en_tokens(text)
    fixed = [_generic_fix(t) for t in toks]
    gen = {t for t in fixed if t in _EN_GENERIC}
    dist = [t for t, f in zip(toks, fixed, strict=True) if f not in _EN_GENERIC]
    return NameForm("en", " ".join(toks), len("".join(dist)), "".join(_phon(t) for t in dist), frozenset(gen))


def split_scripts(text: str) -> tuple[str, str]:
    latin = re.sub(r"[؀-ۿ]+", " ", text).strip()
    arabic = " ".join(re.findall(r"[؀-ۿ]+", text))
    return latin, arabic


def form_score(q: NameForm, c: NameForm) -> float:
    """0..1 similarity of two names of the same script. Distinctive words carry it; generic words ("University")
    only nudge it, and "College" against "University" caps it, so two different bodies do not merge."""
    if q.script != c.script or not q.distinct or not c.distinct:
        return 0.0
    if q.key == c.key:
        return 1.0
    if min(q.raw_len, c.raw_len) <= 4:  # abbreviations: exact or nothing
        return 0.0
    sd = 0.97 if q.distinct == c.distinct else SequenceMatcher(None, q.distinct, c.distinct).ratio()
    if q.generic and c.generic:
        sg = len(q.generic & c.generic) / len(q.generic | c.generic)
    else:
        sg = 1.0 if not q.generic and not c.generic else 0.5
    score = 0.85 * sd + 0.15 * sg
    if q.generic and c.generic and not (q.generic & c.generic):
        score = min(score, 0.84)
    return round(score, 3)


# ------------------------------------------------------------------ the graph


@dataclass
class Node:
    id: str
    type: str
    label: str
    props: dict[str, Any] = field(default_factory=dict)

    def out(self) -> dict[str, Any]:
        return {"id": self.id, "type": self.type, "label": self.label, "props": self.props}


@dataclass
class Edge:
    src: str
    dst: str
    type: str
    props: dict[str, Any] = field(default_factory=dict)

    def out(self) -> dict[str, Any]:
        return {"src": self.src, "dst": self.dst, "type": self.type, "props": self.props}


@dataclass
class Resolution:
    institution_id: str | None
    confidence: float
    status: str  # resolved | ambiguous | unresolved
    matched_name: str = ""
    kind: str = ""  # official_en | official_ar | alias | abbreviation | old_name
    path: list[dict[str, Any]] = field(default_factory=list)
    explanation: str = ""
    candidates: list[dict[str, Any]] = field(default_factory=list)
    valid_until: int | None = None  # the matched name was only in use until this year
    country: str = ""

    @property
    def resolved(self) -> bool:
        return self.status == "resolved"

    def out(self) -> dict[str, Any]:
        return {"institution_id": self.institution_id, "confidence": self.confidence, "status": self.status,
                "matched_name": self.matched_name, "kind": self.kind, "path": self.path,
                "explanation": self.explanation, "candidates": self.candidates, "valid_until": self.valid_until,
                "country": self.country}


def _slug(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip().lower())


def inst_id(i: str) -> str:
    return f"inst:{i}"


def _until_year(label: str) -> int | None:
    m = re.search(r"\((?:[^)]*?)(?:until|before|حتى|قبل)\s*(\d{4})\)", label, re.I)
    if m:
        return int(m.group(1))
    m = re.search(r"\((?:[^)]*?)(?:former(?:ly)?|سابقا)[^)]*?(\d{4})", label, re.I)
    return int(m.group(1)) if m else None


def _is_old(label: str) -> bool:
    return bool(re.search(r"\(.*(until|former|formerly|before|حتى|سابقا).*\)", label, re.I))


def _is_abbreviation(label: str) -> bool:
    words = re.findall(r"[A-Za-z]+", label)
    return bool(words) and len(words[0]) <= 5 and words[0].isupper() and len(words[0]) >= 2 and not is_arabic(label)


class KnowledgeGraph:
    def __init__(self) -> None:
        self.nodes: dict[str, Node] = {}
        self.edges: list[Edge] = []
        self.out_edges: dict[str, list[Edge]] = {}
        self.in_edges: dict[str, list[Edge]] = {}
        self._seen: set[tuple[str, str, str]] = set()
        self.forms: list[tuple[str, NameForm, Node, Edge]] = []  # (institution id, form, name node, HAS_NAME edge)

    # ---- building
    def add_node(self, node_id: str, type_: str, label: str, **props: Any) -> Node:
        n = self.nodes.get(node_id)
        if n is None:
            n = self.nodes[node_id] = Node(node_id, type_, label, dict(props))
        else:
            n.props.update({k: v for k, v in props.items() if k not in n.props})
        return n

    def add_edge(self, src: str, dst: str, type: str, **props: Any) -> Edge | None:
        key = (src, dst, type)
        if key in self._seen and type not in ("ACCREDITED_AS", "FORWARDED_TO"):
            return None
        self._seen.add(key)
        e = Edge(src, dst, type, dict(props))
        self.edges.append(e)
        self.out_edges.setdefault(src, []).append(e)
        self.in_edges.setdefault(dst, []).append(e)
        return e

    # ---- reading
    def node(self, id: str) -> Node | None:
        return self.nodes.get(id)

    def out_of(self, id: str, type: str | None = None) -> list[Edge]:
        return [e for e in self.out_edges.get(id, []) if type is None or e.type == type]

    def into(self, id: str, type: str | None = None) -> list[Edge]:
        return [e for e in self.in_edges.get(id, []) if type is None or e.type == type]

    def institutions(self) -> list[Node]:
        return [n for n in self.nodes.values() if n.type == "Institution"]

    def stats(self) -> dict[str, Any]:
        return {"nodes": len(self.nodes), "edges": len(self.edges),
                "node_types": dict(Counter(n.type for n in self.nodes.values())),
                "edge_types": dict(Counter(e.type for e in self.edges))}

    def neighbours(self, id: str, depth: int = 1, limit: int = 80) -> dict[str, Any] | None:
        """The node, what it connects to (up to `depth` steps, either direction) and the edges between them."""
        if id not in self.nodes:
            return None
        seen, frontier, truncated = {id: 0}, [id], False
        for d in range(1, max(1, depth) + 1):
            nxt = []
            for cur in frontier:
                for e in [*self.out_edges.get(cur, []), *self.in_edges.get(cur, [])]:
                    other = e.dst if e.src == cur else e.src
                    if other in seen:
                        continue
                    if len(seen) >= limit:
                        truncated = True
                        continue
                    seen[other] = d
                    nxt.append(other)
            frontier = nxt
        edges = [e for e in self.edges if e.src in seen and e.dst in seen]
        return {"center": id, "truncated": truncated,
                "nodes": [{**self.nodes[n].out(), "depth": dpt} for n, dpt in seen.items()],
                "edges": [e.out() for e in edges]}

    # ---- accreditation
    def accreditation_history(self, inst: str) -> list[dict[str, Any]]:
        out = []
        for e in self.out_of(inst_id(inst), "ACCREDITED_AS"):
            n = self.nodes[e.dst]
            out.append({"status": n.props.get("status"), "from": e.props.get("valid_from"),
                        "until": e.props.get("valid_until"), "source": e.props.get("source", "register")})
        return out

    def accredited_in(self, inst: str, year: int | None) -> tuple[bool | None, str]:
        """(accredited?, why) in a year. Dated history wins over the plain flag. None: nothing on file."""
        hist = self.accreditation_history(inst)
        if year is not None:
            for h in hist:
                lo, hi = h["from"], h["until"]
                if (lo is not None or hi is not None) and (lo is None or lo <= year) and (hi is None or year <= hi):
                    return h["status"] == "accredited", f"the register says {h['status'].replace('_', ' ')} in {year}"
            if any(h["from"] is not None or h["until"] is not None for h in hist):
                return None, f"no accreditation record covers {year}"
        base = next((h for h in hist if h["from"] is None and h["until"] is None), None)
        if base is None:
            return None, "no accreditation on file"
        return base["status"] == "accredited", f"the register says {base['status'].replace('_', ' ')}"

    # ---- resolving a name
    def resolve(self, name: str | None, *, year: int | None = None, country: str | None = None,
                threshold: float = RESOLVE_THRESHOLD, margin: float = RESOLVE_MARGIN) -> Resolution:
        if not name or not name.strip():
            return Resolution(None, 0.0, "unresolved", explanation="no institution name was given")
        latin, arabic = split_scripts(name)
        parts = [(latin, "en")] if latin else []
        if arabic:
            parts.append((arabic, "ar"))
        results = [self._resolve_part(t, s, year, country, threshold, margin) for t, s in parts
                   if name_form(t, s).distinct]
        if not results:
            return Resolution(None, 0.0, "unresolved", explanation=f"\"{name.strip()}\" has no usable words")
        if len(results) == 1:
            return results[0]
        a, b = results
        if a.resolved and b.resolved:
            if a.institution_id == b.institution_id:
                best = a if a.confidence >= b.confidence else b
                best.explanation += "; the Arabic and the English parts agree"
                best.confidence = round(min(0.99, max(a.confidence, b.confidence) + 0.02), 3)
                return best
            return Resolution(None, 0.0, "ambiguous", candidates=[*a.candidates[:1], *b.candidates[:1]],
                              explanation="the English and the Arabic parts of the name point to different "
                                          "institutions: a person decides")
        pick = a if a.resolved else b if b.resolved else None
        if pick is not None:
            return pick
        return a if a.status == "ambiguous" or a.confidence >= b.confidence else b

    def _resolve_part(self, text: str, script: str, year: int | None, country: str | None, threshold: float,
                      margin: float) -> Resolution:
        q = name_form(text, script)
        best: dict[str, tuple[float, NameForm, Node, Edge]] = {}
        for iid, form, nnode, edge in self.forms:
            s = form_score(q, form)
            if s > best.get(iid, (0.0,))[0]:
                best[iid] = (s, form, nnode, edge)
        ranked = sorted(best.items(), key=lambda kv: (-kv[1][0], kv[0]))
        if not ranked or ranked[0][1][0] <= 0:
            return Resolution(None, 0.0, "unresolved", explanation=f"no known name is close to \"{text.strip()}\"")

        def cand(iid: str, s: float, nnode: Node) -> dict[str, Any]:
            n = self.nodes[inst_id(iid)]
            return {"institution_id": iid, "name": n.label, "country": n.props.get("country", ""),
                    "score": round(s, 3), "matched": nnode.label}

        cands = [cand(i, v[0], v[2]) for i, v in ranked[:4]]
        top_id, (top, _tf, top_node, top_edge) = ranked[0]
        second = ranked[1][1][0] if len(ranked) > 1 else 0.0
        if top >= threshold and top - second >= margin:
            return self._explain(top_id, top, top_node, top_edge, text, cands, year)
        near = [(i, v) for i, v in ranked if v[0] >= max(AMBIGUOUS_FLOOR, top - 0.1)]
        if country and len(near) > 1:
            same = [(i, v) for i, v in near if _slug(self.nodes[inst_id(i)].props.get("country", "")) == _slug(country)]
            if len(same) == 1 and same[0][1][0] >= threshold * 0.9:
                i, v = same[0]
                res = self._explain(i, v[0], v[2], v[3], text, cands, year)
                res.explanation += f"; the name fits more than one institution, the country ({country}) decides"
                return res
        countries = {self.nodes[inst_id(i)].props.get("country", "") for i, _ in near}
        if len(near) > 1 and len(countries) > 1 and top >= AMBIGUOUS_FLOOR:
            where = ", ".join(f"{self.nodes[inst_id(i)].label} ({self.nodes[inst_id(i)].props.get('country', '')})"
                              for i, _ in near[:3])
            return Resolution(None, round(top, 3), "ambiguous", candidates=cands,
                              explanation=f"\"{text.strip()}\" fits institutions in different countries: {where}; "
                                          f"a person decides")
        if top >= threshold:
            why = f"\"{top_node.label}\" ({top:.2f}) and another institution ({second:.2f}) are too close to tell apart"
        else:
            why = f"closest is \"{top_node.label}\" at {top:.2f}, below {threshold}"
        return Resolution(None, round(top, 3), "unresolved", candidates=cands, explanation=why)

    def _explain(self, iid: str, score: float, nnode: Node, edge: Edge, text: str, cands: list[dict[str, Any]],
                 year: int | None) -> Resolution:
        inst = self.nodes[inst_id(iid)]
        kind = edge.props.get("kind", "alias")
        until = edge.props.get("valid_until")
        label = edge.props.get("label") or nnode.label
        exact = name_form(text).key == name_form(label).key
        kind_txt = {"old_name": "old name" + (f", until {until}" if until else ""), "official_en": "name",
                    "official_ar": "Arabic name", "alias": "alias", "abbreviation": "abbreviation"}.get(kind, kind)
        start = f"\"{text.strip()}\"" + ("" if exact else f" ≈ \"{label}\"")
        steps: list[dict[str, Any]] = [{
            "from": {"id": nnode.id, "type": "Name", "label": label}, "edge": "HAS_NAME", "reverse": True,
            "props": {"kind": kind, "valid_from": edge.props.get("valid_from"), "valid_until": until},
            "to": {"id": inst.id, "type": "Institution", "label": inst.label}, "note": kind_txt}]
        country = inst.props.get("country", "")
        text_path = f"{start} -[{kind_txt}]-> {inst.label}"
        for e in self.out_of(inst.id, "LOCATED_IN"):
            steps.append({"from": {"id": inst.id, "type": "Institution", "label": inst.label}, "edge": "LOCATED_IN",
                          "reverse": False, "props": {}, "to": {"id": e.dst, "type": "Country",
                                                                 "label": self.nodes[e.dst].label}, "note": ""})
            text_path += f" -[LOCATED_IN]-> {self.nodes[e.dst].label}"
        note = ""
        if kind == "old_name" and until and year is not None and year > until:
            note = f"; {label} was in use only until {until}, the document is from {year}"
        res = Resolution(iid, round(score, 3), "resolved", label, kind, steps,
                         f"{text_path}{note}", cands, until, country)
        return res


# ------------------------------------------------------------------ building from data


def _attr(o: Any, name: str, default: Any = None) -> Any:
    return o.get(name, default) if isinstance(o, dict) else getattr(o, name, default)


def build_graph(institutions: Iterable[Any], cases: Iterable[Any] = (), *, requests: Iterable[Any] = (),
                events: Iterable[Any] = (), documents: Iterable[Any] = (), stored_edges: Iterable[Any] = (),
                cert_formats: dict[str, dict[str, Any]] | None = None) -> KnowledgeGraph:
    """Build the graph from ORM rows (or dicts). `stored_edges` are KgEdge rows or equivalent dicts."""
    g = KnowledgeGraph()
    for inst in institutions:
        iid = str(_attr(inst, "id"))
        node = g.add_node(inst_id(iid), "Institution", _attr(inst, "name_en", iid), id=iid,
                          country=_attr(inst, "country", "") or "", accredited=bool(_attr(inst, "accredited", True)),
                          typical_response_days=int(_attr(inst, "typical_response_days", 5) or 5),
                          requires_consent_form=bool(_attr(inst, "requires_consent_form", False)),
                          fee_aed=_attr(inst, "fee_aed"), name_ar=_attr(inst, "name_ar", "") or "")
        _add_names(g, node, inst)
        country = node.props["country"]
        if country:
            cid = f"country:{_slug(country)}"
            g.add_node(cid, "Country", country)
            g.add_edge(node.id, cid, "LOCATED_IN")
        status = "accredited" if node.props["accredited"] else "not_accredited"
        sid = f"accreditation:{status}"
        g.add_node(sid, "Accreditation", status.replace("_", " "), status=status)
        g.add_edge(node.id, sid, "ACCREDITED_AS", source="register")
        for role, email in (("verification", _attr(inst, "verification_email")),
                            ("alternate", _attr(inst, "alt_contact_email"))):
            if email:
                cid = f"contact:{email.lower()}"
                g.add_node(cid, "Contact", email, address=email.lower(), domain=domain_of(email))
                g.add_edge(node.id, cid, "CONTACT", role=role)
        fmt = (cert_formats or {}).get(iid)
        if fmt and fmt.get("pattern"):
            fid = f"certformat:{iid}"
            g.add_node(fid, "CertFormat", fmt.get("example") or fmt["pattern"], pattern=fmt["pattern"],
                       example=fmt.get("example", ""))
            g.add_edge(node.id, fid, "USES_FORMAT")

    reqs_by_case: dict[str, list[Any]] = {}
    for r in requests:
        reqs_by_case.setdefault(_attr(r, "case_id"), []).append(r)
    for c in cases:
        cid_ = str(_attr(c, "id"))
        if inst_id(str(_attr(c, "institution_id"))) not in g.nodes:
            continue
        inst_node = g.nodes[inst_id(str(_attr(c, "institution_id")))]
        reqs = sorted(reqs_by_case.get(cid_, []), key=lambda r: _attr(r, "sent_at"))
        real = [r for r in reqs if _attr(r, "kind", "initial") not in chaser.CHASE_KINDS]
        anchor = (_attr(real[-1], "sent_at") if real else None)
        opened = _attr(c, "opened_at")
        anchor_day = anchor.date() if isinstance(anchor, datetime) else (opened if isinstance(opened, date) else None)
        case_node = g.add_node(f"case:{cid_}", "Case", cid_, id=cid_, status=_attr(c, "status", "awaiting_reply"),
                               institution_id=inst_node.props["id"], holder_en=_attr(c, "holder_name_en", ""),
                               holder_ar=_attr(c, "holder_name_ar", "") or "", degree=_attr(c, "degree", ""),
                               graduation_year=_attr(c, "graduation_year"),
                               certificate_number=_attr(c, "certificate_number", ""),
                               opened_at=opened.isoformat() if isinstance(opened, date) else None,
                               anchor_at=anchor_day.isoformat() if anchor_day else None,
                               wait_until=(_attr(c, "wait_until").isoformat() if _attr(c, "wait_until") else None))
        g.add_edge(case_node.id, inst_node.id, "CASE_FOR")
        holder = (_attr(c, "holder_name_en", "") or _attr(c, "holder_name_ar", "") or "").strip()
        if holder:
            pid = f"person:{' '.join(_en_tokens(holder)) or _slug(holder)}" if not is_arabic(holder) else \
                f"person:{' '.join(_ar_tokens(holder))}"
            p = g.add_node(pid, "Person", holder, name_ar=_attr(c, "holder_name_ar", "") or "")
            g.add_edge(p.id, case_node.id, "HOLDER_OF")
    for d in documents:
        case_node = g.nodes.get(f"case:{_attr(d, 'case_id')}")
        if case_node is None:
            continue
        ext = _attr(d, "extraction") or {}
        dn = g.add_node(f"doc:{_attr(d, 'id')}", "Document", _attr(d, "filename") or f"document {_attr(d, 'id')}",
                        doc_type=_attr(d, "doc_type"), decision=_attr(d, "decision"),
                        printed_institution=(ext.get("institution_name_printed") if isinstance(ext, dict) else None))
        g.add_edge(dn.id, case_node.id, "ABOUT_CASE")

    for e in stored_edges:
        src, dst, typ, props = _attr(e, "src"), _attr(e, "dst"), _attr(e, "type"), dict(_attr(e, "props") or {})
        if src not in g.nodes or typ not in EDGE_TYPES:
            continue
        if dst not in g.nodes:
            ntype = props.pop("dst_type", "Contact" if dst.startswith("contact:") else "Accreditation")
            label = props.pop("dst_label", dst.split(":", 1)[-1])
            extra = {"address": label.lower(), "domain": domain_of(label)} if ntype == "Contact" else \
                {"status": props.get("status", "accredited")}
            g.add_node(dst, ntype, label, **extra)
        if typ == "FORWARDED_TO":
            props.setdefault("verified", False)
        g.add_edge(src, dst, typ, **props)

    _reply_stats(g, events)
    return g


def _add_names(g: KnowledgeGraph, node: Node, inst: Any) -> None:
    iid = node.props["id"]
    names: list[tuple[str, str]] = [(node.label, "official_en")]
    if node.props.get("name_ar"):
        names.append((node.props["name_ar"], "official_ar"))
    for a in _attr(inst, "aliases", []) or []:
        names.append((a, "old_name" if _is_old(a) else "abbreviation" if _is_abbreviation(a) else "alias"))
    old_years = [y for y in (_until_year(a) for a, k in names if k == "old_name") if y]
    for label, kind in names:
        script = "ar" if is_arabic(label) else "en"
        form = name_form(label, script)
        if not form.key:
            continue
        nid = f"name:{script}:{form.key}"
        nn = g.add_node(nid, "Name", label, script=script)
        props: dict[str, Any] = {"kind": kind, "label": label, "script": script}
        if kind == "old_name":
            props["valid_until"] = _until_year(label)
        elif kind == "official_en" and old_years:
            props["valid_from"] = max(old_years) + 1
        edge = g.add_edge(node.id, nid, "HAS_NAME", **props)
        if edge is not None:
            g.forms.append((iid, form, nn, edge))


def _reply_stats(g: KnowledgeGraph, events: Iterable[Any]) -> None:
    """Days from each request to its first real reply, in business days of the institution's own week, from the
    case timeline (`request_sent` and `reply` events). Stored on the institution node."""
    by_case: dict[str, list[Any]] = {}
    for ev in events:
        if _attr(ev, "kind") in ("request_sent", "reply"):
            by_case.setdefault(_attr(ev, "case_id"), []).append(ev)
    per_inst: dict[str, list[int]] = {}
    for cid, evs in by_case.items():
        case = g.nodes.get(f"case:{cid}")
        if case is None:
            continue
        inst = g.nodes[inst_id(case.props["institution_id"])]
        weekend = chaser.weekend_for(inst.props.get("country", ""))
        last_sent: date | None = None
        for ev in sorted(evs, key=lambda x: _attr(x, "at")):
            day = _attr(ev, "at").date()
            if _attr(ev, "kind") == "request_sent":
                last_sent = day
            elif last_sent is not None and (_attr(ev, "data") or {}).get("next_action") not in NOT_A_REPLY:
                per_inst.setdefault(inst.props["id"], []).append(chaser.business_days_between(last_sent, day, weekend))
                last_sent = None  # one reply answers one request
    for iid, days in per_inst.items():
        g.nodes[inst_id(iid)].props["reply_days"] = days


# ------------------------------------------------------------------ queries


def _case_row(g: KnowledgeGraph, n: Node, today: date | None) -> dict[str, Any]:
    p = n.props
    row = {"case_id": p["id"], "holder_en": p.get("holder_en"), "holder_ar": p.get("holder_ar"),
           "status": p["status"], "graduation_year": p.get("graduation_year"), "degree": p.get("degree"),
           "institution_id": p["institution_id"]}
    w = waited_days(g, n, today)
    if w is not None:
        row["business_days_waiting"] = w
    return row


def waited_days(g: KnowledgeGraph, case: Node, today: date | None) -> int | None:
    """Business days since the last real request, for a case still waiting on the institution."""
    p = case.props
    if today is None or p["status"] not in WAITING_STATUSES or not p.get("anchor_at"):
        return None
    inst = g.nodes[inst_id(p["institution_id"])]
    return chaser.business_days_between(date.fromisoformat(p["anchor_at"]), today,
                                        chaser.weekend_for(inst.props.get("country", "")))


def cases_of(g: KnowledgeGraph, inst: str) -> list[Node]:
    return sorted((g.nodes[e.src] for e in g.into(inst_id(inst), "CASE_FOR")), key=lambda n: n.id)


def contacts_of(g: KnowledgeGraph, inst: str) -> list[dict[str, Any]]:
    out = []
    for e in g.out_of(inst_id(inst), "CONTACT"):
        out.append({"address": g.nodes[e.dst].props["address"], "role": e.props.get("role", "verification"),
                    "learned": False, "verified": True})
    for e in g.out_of(inst_id(inst), "FORWARDED_TO"):
        out.append({"address": g.nodes[e.dst].props["address"], "role": "learned", "learned": True,
                    "verified": bool(e.props.get("verified")), "case_id": e.props.get("case_id"),
                    "department": e.props.get("department"),
                    "note": "learned from a reply that forwarded the request; a person confirms it before use"})
    return out


def reply_summary(g: KnowledgeGraph, inst: str, today: date | None = None) -> dict[str, Any]:
    n = g.nodes[inst_id(inst)]
    replied: list[int] = list(n.props.get("reply_days", []))
    open_waits = [w for c in cases_of(g, inst) if (w := waited_days(g, c, today)) is not None]
    observed = replied + open_waits
    typical = n.props["typical_response_days"]
    avg_obs = sum(observed) / len(observed) if observed else None
    ratio = round(avg_obs / typical, 2) if avg_obs is not None and typical else None
    return {"typical_response_days": typical,
            "avg_reply_days": round(sum(replied) / len(replied), 1) if replied else None,
            "replies_measured": len(replied),
            "open_waiting": len(open_waits),
            "avg_open_wait_days": round(sum(open_waits) / len(open_waits), 1) if open_waits else None,
            "avg_observed_days": round(avg_obs, 1) if avg_obs is not None else None,
            "ratio_to_typical": ratio, "slow": bool(ratio is not None and ratio >= SLOW_RATIO)}


def profile(g: KnowledgeGraph, inst: str, today: date | None = None) -> dict[str, Any] | None:
    n = g.nodes.get(inst_id(inst))
    if n is None:
        return None
    names = []
    for e in g.out_of(n.id, "HAS_NAME"):
        p = e.props
        names.append({"label": p.get("label", g.nodes[e.dst].label), "kind": p.get("kind"), "script": p.get("script"),
                      "valid_from": p.get("valid_from"), "valid_until": p.get("valid_until"),
                      "current": p.get("kind") != "old_name"})
    cases = [_case_row(g, c, today) for c in cases_of(g, inst)]
    fmt = next((g.nodes[e.dst] for e in g.out_of(n.id, "USES_FORMAT")), None)
    acc = g.accreditation_history(inst)
    return {
        "institution": {"id": inst, "name_en": n.label, "name_ar": n.props.get("name_ar", ""),
                        "country": n.props.get("country", ""), "accredited": n.props["accredited"],
                        "typical_response_days": n.props["typical_response_days"],
                        "requires_consent_form": n.props["requires_consent_form"], "fee_aed": n.props.get("fee_aed")},
        "names": names,
        "accreditation": {"status": "accredited" if n.props["accredited"] else "not_accredited", "history": acc},
        "contacts": contacts_of(g, inst),
        "cert_format": ({"pattern": fmt.props["pattern"], "example": fmt.props.get("example", "")} if fmt else None),
        "cases": cases,
        "cases_by_status": dict(Counter(c["status"] for c in cases)),
        "reply": reply_summary(g, inst, today),
    }


def waiting(g: KnowledgeGraph, min_days: int, today: date, institution: str | None = None) -> list[dict[str, Any]]:
    """Cases still waiting on their institution for more than `min_days` business days, longest first."""
    out = []
    for c in (n for n in g.nodes.values() if n.type == "Case"):
        if institution and c.props["institution_id"] != institution:
            continue
        w = waited_days(g, c, today)
        if w is not None and w > min_days:
            inst = g.nodes[inst_id(c.props["institution_id"])]
            out.append({**_case_row(g, c, today), "institution": inst.label, "country": inst.props.get("country", ""),
                        "typical_response_days": inst.props["typical_response_days"]})
    return sorted(out, key=lambda r: (-r["business_days_waiting"], r["case_id"]))


def slow_institutions(g: KnowledgeGraph, today: date, min_ratio: float = SLOW_RATIO) -> list[dict[str, Any]]:
    """Institutions whose observed days (replies measured + open waits so far) run above their typical answer time."""
    out = []
    for n in g.institutions():
        r = reply_summary(g, n.props["id"], today)
        if r["ratio_to_typical"] is not None and r["ratio_to_typical"] >= min_ratio:
            out.append({"institution_id": n.props["id"], "name": n.label, "country": n.props.get("country", ""), **r})
    return sorted(out, key=lambda r: (-r["ratio_to_typical"], r["institution_id"]))


def unaccredited_open(g: KnowledgeGraph) -> list[dict[str, Any]]:
    out = []
    for n in g.institutions():
        if n.props["accredited"]:
            continue
        open_cases = [c for c in cases_of(g, n.props["id"]) if c.props["status"] not in CLOSED_STATUSES]
        if open_cases:
            out.append({"institution_id": n.props["id"], "name": n.label, "country": n.props.get("country", ""),
                        "open_cases": [_case_row(g, c, None) for c in open_cases]})
    return sorted(out, key=lambda r: (-len(r["open_cases"]), r["institution_id"]))


# ------------------------------------------------------------------ red flags


def cert_format_ok(number: str, pattern: str) -> bool:
    s = number.strip()
    bare = re.sub(r"^(?:No|NO|no)\.?\s*", "", s)
    return any(re.fullmatch(pattern, x) for x in {s, re.sub(r"\s+", "", s), s.upper(), bare, f"No. {bare}"})


def red_flags(g: KnowledgeGraph, *, institution_id: str | None = None, printed_name: str | None = None,
              graduation_year: int | None = None, certificate_number: str | None = None,
              country: str | None = None) -> list[dict[str, Any]]:
    """Flags only the graph can raise. Each has a type, a plain reason and the fields it concerns. None of them
    says "fake": they say a person must look."""
    flags: list[dict[str, Any]] = []
    res = g.resolve(printed_name, year=graduation_year, country=country) if printed_name else None
    if res is not None and res.status == "ambiguous":
        flags.append({"type": "ambiguous_institution", "reason": res.explanation, "fields": ["institution"]})
    if institution_id is None and res is not None and res.resolved:
        institution_id = res.institution_id
    if res is not None and res.resolved and res.kind == "old_name" and res.valid_until and graduation_year \
            and graduation_year > res.valid_until:
        new = g.nodes[inst_id(res.institution_id or "")].label
        flags.append({"type": "name_not_in_use", "fields": ["institution", "graduation_year"],
                      "reason": f"\"{res.matched_name}\" was the name only until {res.valid_until}; "
                                f"a {graduation_year} certificate should say {new}"})
    inst = g.nodes.get(inst_id(institution_id)) if institution_id else None
    if inst is None:
        return flags
    iid = inst.props["id"]
    ok, why = g.accredited_in(iid, graduation_year)
    if ok is False:
        when = f" in {graduation_year}" if graduation_year else ""
        flags.append({"type": "unaccredited_institution", "fields": ["institution"],
                      "reason": f"{inst.label} was not accredited{when} ({why})"})
    elif ok is None and graduation_year is not None:
        flags.append({"type": "accreditation_unknown", "fields": ["institution", "graduation_year"],
                      "reason": f"{inst.label}: {why}"})
    fmt = next((g.nodes[e.dst] for e in g.out_of(inst.id, "USES_FORMAT")), None)
    if fmt is not None and certificate_number and not cert_format_ok(certificate_number, fmt.props["pattern"]):
        flags.append({"type": "cert_number_format", "fields": ["certificate_number"],
                      "reason": f"\"{certificate_number}\" does not follow {inst.label}'s format "
                                f"(e.g. {fmt.props.get('example') or fmt.props['pattern']})"})
    return flags


# ------------------------------------------------------------------ learning contacts from replies


def derive_forward_edges(analyses: Iterable[Any], case_inst: dict[str, str],
                         known: dict[str, set[str]]) -> list[dict[str, Any]]:
    """FORWARDED_TO edges from replies that forwarded the request to a new contact. Only addresses that are not
    already one of the institution's contacts, once per (institution, address)."""
    out, seen = [], set()
    for a in analyses:
        if _attr(a, "label") != "forwarded" or not _attr(a, "case_id"):
            continue
        details = _attr(a, "details") or {}
        m = EMAIL_RE.search(str(details.get("new_contact") or ""))
        iid = case_inst.get(_attr(a, "case_id"))
        if not m or not iid:
            continue
        addr = m.group(0).lower()
        if addr in known.get(iid, set()) or (iid, addr) in seen:
            continue
        seen.add((iid, addr))
        out.append({"src": inst_id(iid), "dst": f"contact:{addr}", "type": "FORWARDED_TO",
                    "props": {"case_id": _attr(a, "case_id"), "analysis_id": _attr(a, "id"),
                              "department": details.get("department"), "verified": False, "dst_label": addr,
                              "dst_type": "Contact", "learned_at": (_attr(a, "created_at") or utcnow()).isoformat()}})
    return out


async def learn_forwards(s: AsyncSession, analyses: Sequence[Any], case_inst: dict[str, str],
                         known: dict[str, set[str]], owner: str | None) -> list[KgEdge]:
    """Store the new FORWARDED_TO edges (idempotent). The caller commits."""
    have = {(e.src, e.dst) for e in (await s.scalars(select(KgEdge).where(
        KgEdge.type == "FORWARDED_TO", KgEdge.owner.is_(None) if owner is None else KgEdge.owner == owner))).all()}
    added = []
    for d in derive_forward_edges(analyses, case_inst, known):
        if (d["src"], d["dst"]) in have:
            continue
        row = KgEdge(src=d["src"], dst=d["dst"], type=d["type"], props=d["props"], owner=owner)
        s.add(row)
        added.append(row)
        have.add((d["src"], d["dst"]))
    await s.flush()
    return added


# ------------------------------------------------------------------ module-level helpers for the checks

_CACHE: dict[tuple, KnowledgeGraph] = {}


def graph_for(institutions: Sequence[Any], cert_formats: dict[str, dict[str, Any]] | None = None) -> KnowledgeGraph:
    """An institutions-only graph, cached by content (the checks call this once per document)."""
    key = (tuple((_attr(i, "id"), _attr(i, "name_en"), _attr(i, "name_ar"), tuple(_attr(i, "aliases") or ()),
                  _attr(i, "country"), bool(_attr(i, "accredited"))) for i in institutions),
           tuple(sorted((k, v.get("pattern", "")) for k, v in (cert_formats or {}).items())))
    g = _CACHE.get(key)
    if g is None:
        if len(_CACHE) > 8:
            _CACHE.clear()
        g = _CACHE[key] = build_graph(institutions, cert_formats=cert_formats)
    return g


def default_graph(data_dir: Path | None = None) -> KnowledgeGraph:
    """The graph of data/institutions.json (no database), for scripts and the eval."""
    import json

    from .config import ROOT
    from .seed import institution_from, read_json_list
    d = data_dir or ROOT / "data"
    insts = [institution_from(x) for x in read_json_list(d / "institutions.json")]
    fmt = {}
    if (d / "cert_formats.json").exists():
        fmt = json.loads((d / "cert_formats.json").read_text(encoding="utf-8"))
    return build_graph(insts, cert_formats=fmt)


def resolve(name: str | None, institutions: Sequence[Any] | None = None, *, graph: KnowledgeGraph | None = None,
            year: int | None = None, country: str | None = None) -> Resolution:
    """graph.resolve(name): which institution a printed name is, with the path that explains it."""
    g = graph or (graph_for(institutions) if institutions is not None else default_graph())
    return g.resolve(name, year=year, country=country)


