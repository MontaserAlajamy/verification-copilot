"""Document intake, step 2: code (not the model) compares what the document says with the case.

  resolve_institution()  the printed institution name -> one of our institutions (names, Arabic names, aliases
                         and old names; fuzzy, with a threshold and a margin over the runner-up; None if unsure)
  check_document()       field by field comparison with the case, plus red flags, each with a plain reason:
                         name_mismatch, not_matching_case, impossible_dates, cert_number_format,
                         unaccredited_institution, institution_unresolved, low_confidence_fields

The decision is one of two: "consistent_with_case" (every key field agrees and no flag fired; a person still
signs it off) or "needs_a_person". Nothing here says "verified": only a person verifies a degree, after the
institution confirms it.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, field
from difflib import SequenceMatcher
from typing import Any, Literal

from .db import Case, Institution
from .extractor import KEY_FIELDS, DocumentFields, cert_key, lookalike_key
from .matching import ar_tokens, en_tokens, is_arabic, name_score, norm_ar

try:  # the institution knowledge graph (names with old names, accreditation by year, formats, ambiguity)
    from . import graph as _kg
except ImportError:  # without it the checks keep their own resolver and flags
    _kg = None

Decision = Literal["consistent_with_case", "needs_a_person"]
DECISIONS: tuple[str, ...] = ("consistent_with_case", "needs_a_person")
ISSUE_TYPES: tuple[str, ...] = ("name_mismatch", "not_matching_case", "impossible_dates", "cert_number_format",
                                "unaccredited_institution")

RESOLVE_THRESHOLD = 0.86
NAME_THRESHOLD = 0.85

# ------------------------------------------------------------------ institution names

_EN_ABBR = {"univ": "university", "uni": "university", "coll": "college", "inst": "institute", "intl": "international",
            "int'l": "international", "tech": "technology", "sci": "science", "&": "and"}
_EN_DROP = {"the", "of", "for", "and", "in", "at"}
_AR_DROP = {"في", "من", "و"}


def norm_inst_en(text: str) -> str:
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch)).lower()
    text = re.sub(r"\(.*?\)", " ", text)  # "Oasis University (until 2015)" -> "oasis university"
    toks = [_EN_ABBR.get(t, t) for t in re.findall(r"[a-z&']+", text)]
    return " ".join(t for t in toks if t not in _EN_DROP)


def norm_inst_ar(text: str) -> str:
    text = re.sub(r"\(.*?\)", " ", text)
    return " ".join(t for t in norm_ar(text).split() if t not in _AR_DROP)


def _split_scripts(text: str) -> tuple[str, str]:
    """A bilingual line 'Al Waha University جامعة الواحة' -> its Latin part and its Arabic part."""
    latin = re.sub(r"[؀-ۿ]+", " ", text)
    arabic = " ".join(re.findall(r"[؀-ۿ]+", text))
    return latin.strip(), arabic.strip()


def _sim(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    ratio = SequenceMatcher(None, a, b).ratio()
    ta, tb = set(a.split()), set(b.split())
    jac = len(ta & tb) / len(ta | tb) if ta | tb else 0.0
    return max(ratio * 0.9 + jac * 0.1, jac if ta == tb else 0.0)


def institution_names(inst: Institution) -> list[tuple[str, str]]:
    """(name as written, kind) for every name we know an institution by."""
    out = [(inst.name_en, "name"), (inst.name_ar, "arabic name")]
    for a in inst.aliases or []:
        kind = "former name" if re.search(r"\(.*(until|former|formerly|before|حتى|سابقا).*\)", a, re.I) else "alias"
        out.append((a, kind))
    return [(n, k) for n, k in out if n]


@dataclass
class Resolution:
    institution_id: str | None
    score: float
    matched: str = ""  # the known name that matched
    kind: str = ""  # name | arabic name | alias | former name
    runner_up: str | None = None
    reason: str = ""


def resolve_institution(printed: str | None, institutions: Iterable[Institution],
                        threshold: float = RESOLVE_THRESHOLD) -> Resolution:
    if not printed or not printed.strip():
        return Resolution(None, 0.0, reason="no institution name was read")
    latin, arabic = _split_scripts(printed)
    q_en, q_ar = norm_inst_en(latin), norm_inst_ar(arabic)
    best: dict[str, tuple[float, str, str]] = {}
    for inst in institutions:
        for name, kind in institution_names(inst):
            if is_arabic(name):
                s = _sim(q_ar, norm_inst_ar(name))
            else:
                s = _sim(q_en, norm_inst_en(name))
                if len(q_en) <= 6 and q_en.replace(" ", "") == name.lower().replace(".", "").replace(" ", ""):
                    s = 1.0  # an abbreviation alias such as "EHC"
            if s > best.get(inst.id, (0.0, "", ""))[0]:
                best[inst.id] = (s, name, kind)
    ranked = sorted(best.items(), key=lambda kv: -kv[1][0])
    if not ranked:
        return Resolution(None, 0.0, reason="no institutions on file")
    top_id, (top, name, kind) = ranked[0]
    second_id, second = (ranked[1][0], ranked[1][1][0]) if len(ranked) > 1 else (None, 0.0)
    if top >= threshold and top - second >= 0.05:
        return Resolution(top_id, round(top, 3), name, kind, second_id,
                          f"printed name matches the {kind} \"{name}\" ({top:.2f})")
    why = (f"closest is \"{name}\" at {top:.2f}, below {threshold}" if top < threshold else
           f"\"{name}\" ({top:.2f}) and {second_id} ({second:.2f}) are too close to tell apart")
    return Resolution(None, round(top, 3), name, kind, second_id, why)


# ------------------------------------------------------------------ field comparisons

_DEGREE_LEVELS: list[tuple[str, re.Pattern[str]]] = [
    ("doctorate", re.compile(r"\b(doctor|doctorate|ph\.?\s?d)\b|دكتور")),
    ("master", re.compile(r"\b(master'?s?|m\.?\s?sc|mba|m\.?a|m\.?\s?eng|mphil)\b|ماجستير")),
    ("bachelor", re.compile(r"\b(bachelor'?s?|b\.?\s?sc|b\.?a|b\.?\s?eng|llb|b\.?\s?com)\b|بكالوري|ليسانس")),
    ("diploma", re.compile(r"\bdiploma\b|دبلوم")),
    ("associate", re.compile(r"\bassociate\b")),
]


def degree_level(text: str | None) -> str | None:
    if not text:
        return None
    low = text.lower()
    for level, pat in _DEGREE_LEVELS:
        if pat.search(low):
            return level
    return None


def _words(text: str) -> set[str]:
    if is_arabic(text):
        return set(ar_tokens(text))
    stop = {"of", "in", "and", "the", "science", "arts", "bachelor", "master", "degree", "with", "honours", "honors"}
    return {w for w in re.findall(r"[a-z]+", text.lower()) if w not in stop and len(w) > 1}


def loose_match(a: str | None, b: str | None) -> bool | None:
    """Degree title or major, loosely: same words or nearly the same text. None when one side is missing or the
    two are in different scripts (a person compares an Arabic-only major with the English record)."""
    if not a or not b:
        return None
    if is_arabic(a) != is_arabic(b):
        return None
    na, nb = (norm_ar(a), norm_ar(b)) if is_arabic(a) else (norm_inst_en(a), norm_inst_en(b))
    if na == nb or SequenceMatcher(None, na, nb).ratio() >= 0.8:
        return True
    wa, wb = _words(a), _words(b)
    if wa and wb and len(wa & wb) / min(len(wa), len(wb)) >= 0.75:
        return True
    return False


def names_agree(a: str, b: str) -> float:
    """Transliteration-aware, both ways (Mohamed Al-Hassan = Muhammad Alhassan; Arabic with Arabic)."""
    if not a or not b:
        return 0.0
    if is_arabic(a) != is_arabic(b):
        return 0.0
    toks = ar_tokens if is_arabic(a) else en_tokens
    return round(min(name_score(a, toks(b)), name_score(b, toks(a))), 3)


@dataclass
class Comparison:
    field: str
    document: Any
    case: Any
    match: bool | None  # None: not compared (missing on one side, or different scripts)
    note: str = ""
    confidence: str | None = None


@dataclass
class Flag:
    type: str
    reason: str
    fields: list[str] = field(default_factory=list)


@dataclass
class CheckResult:
    extracted: dict[str, Any]
    resolved_institution: dict[str, Any] | None
    resolution: dict[str, Any]
    comparisons: list[Comparison]
    flags: list[Flag]
    decision: Decision
    decision_reason: str
    other_case: str | None = None  # the case this document seems to belong to instead, if any

    def as_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["note"] = "Checks by code. Only a person verifies a degree, after the institution confirms it."
        return d


def _compare_names(doc: DocumentFields, case: Case) -> Comparison:
    pairs = []
    if doc.holder_name_en and case.holder_name_en:
        pairs.append(("en", doc.holder_name_en, case.holder_name_en, names_agree(doc.holder_name_en,
                                                                                  case.holder_name_en)))
    if doc.holder_name_ar and case.holder_name_ar:
        pairs.append(("ar", doc.holder_name_ar, case.holder_name_ar, names_agree(doc.holder_name_ar,
                                                                                  case.holder_name_ar)))
    shown = " / ".join(x for x in (doc.holder_name_en, doc.holder_name_ar) if x) or None
    on_case = " / ".join(x for x in (case.holder_name_en, case.holder_name_ar) if x)
    conf = doc.confidence_of("holder_name")
    if not pairs:
        return Comparison("holder_name", shown, on_case, None, "no name was read", conf)
    good = [p for p in pairs if p[3] >= NAME_THRESHOLD]
    if len(good) == len(pairs):
        exact = all(p[1].strip().lower() == p[2].strip().lower() for p in pairs)
        note = "same name" if exact else "same name, spelled differently (" + ", ".join(
            f"{p[0]} {p[3]:.2f}" for p in pairs) + ")"
        return Comparison("holder_name", shown, on_case, True, note, conf)
    bad = [p for p in pairs if p[3] < NAME_THRESHOLD]
    if good:  # one script agrees, the other reads differently: likely a misreading, still a person compares
        p = bad[0]
        return Comparison("holder_name", shown, on_case, None, (
            f"{'English' if good[0][0] == 'en' else 'Arabic'} name agrees; "
            f"the {'English' if p[0] == 'en' else 'Arabic'} name reads \"{p[1]}\", not \"{p[2]}\" ({p[3]:.2f})"), conf)
    return Comparison("holder_name", shown, on_case, False, "; ".join(
        f"{'English' if p[0] == 'en' else 'Arabic'} name \"{p[1]}\" is not \"{p[2]}\" ({p[3]:.2f})" for p in bad), conf)


def _other_case(doc: DocumentFields, case: Case, cases: Sequence[Case], name_differs: bool,
                cert_differs: bool) -> str | None:
    """Another case this document fits better: the same certificate number (asked when the number differs from
    this case's), or the same holder name (asked when the name differs), so two holders who share a name never
    raise it on their own."""
    cert = cert_key(doc.certificate_number)
    if cert_differs and len(cert) >= 5:
        for c in cases:
            if c.id != case.id and cert_key(c.certificate_number) == cert:
                return c.id
    if name_differs:
        for c in cases:
            if c.id == case.id:
                continue
            s_en = names_agree(doc.holder_name_en or "", c.holder_name_en) if doc.holder_name_en else 0.0
            s_ar = names_agree(doc.holder_name_ar or "", c.holder_name_ar) if doc.holder_name_ar else 0.0
            if max(s_en, s_ar) >= 0.95:
                return c.id
    return None


def check_document(doc: DocumentFields, case: Case, institutions: Sequence[Institution],
                   cert_formats: dict[str, dict[str, Any]] | None = None,
                   cases: Sequence[Case] = ()) -> CheckResult:
    """Compare a read document with its case. Never returns "verified": a person verifies."""
    insts = {i.id: i for i in institutions}
    res = resolve_institution(doc.institution_name_printed, institutions)
    inst = insts.get(res.institution_id) if res.institution_id else None
    if inst is None and _kg is not None and doc.institution_name_printed:  # the graph also knows old names/variants
        gres = _kg.graph_for(institutions, cert_formats).resolve(doc.institution_name_printed,
                                                                 year=doc.graduation_year)
        if gres.resolved and gres.institution_id in insts:
            inst = insts[gres.institution_id]
            res = Resolution(inst.id, gres.confidence, gres.matched_name, gres.kind.replace("_", " "), None,
                             "knowledge graph: " + gres.explanation)
    comps: list[Comparison] = []
    flags: list[Flag] = []
    conf = doc.confidence.get

    name_c = _compare_names(doc, case)
    comps.append(name_c)
    case_inst = insts.get(case.institution_id)
    inst_ok = None if inst is None else inst.id == case.institution_id
    comps.append(Comparison("institution", doc.institution_name_printed,
                            case_inst.name_en if case_inst else case.institution_id, inst_ok,
                            res.reason if inst is None else (
                                f"resolved to {inst.name_en}" if inst_ok else
                                f"resolved to {inst.name_en}, the case is {case_inst.name_en if case_inst else '?'}"),
                            conf("institution_name_printed")))
    lvl_doc, lvl_case = degree_level(doc.degree), degree_level(case.degree)
    if lvl_doc and lvl_case:
        deg_ok = lvl_doc == lvl_case and loose_match(doc.degree, case.degree) is not False
        if lvl_doc == lvl_case and loose_match(doc.degree, case.degree) is None:
            deg_ok = True  # same level, written in another script
        deg_note = f"{lvl_doc} vs {lvl_case}" if lvl_doc != lvl_case else "same degree"
    else:
        deg_ok, deg_note = loose_match(doc.degree, case.degree), ""
    comps.append(Comparison("degree", doc.degree, case.degree, deg_ok, deg_note, conf("degree")))
    major_ok = loose_match(doc.major, case.major)
    comps.append(Comparison("major", doc.major, case.major, major_ok,
                            "printed in Arabic: a person compares it" if major_ok is None and doc.major else "",
                            conf("major")))
    year_ok = None if doc.graduation_year is None or case.graduation_year is None else (
        doc.graduation_year == case.graduation_year)
    comps.append(Comparison("graduation_year", doc.graduation_year, case.graduation_year, year_ok, "",
                            conf("graduation_year")))
    dc, cc = cert_key(doc.certificate_number), cert_key(case.certificate_number)
    cert_ok = None if not dc or not cc else dc == cc
    cert_note = "" if cert_ok is not False else "different after removing spaces and dashes"
    lookalike = bool(dc and cc and not cert_ok and lookalike_key(doc.certificate_number) == lookalike_key(
        case.certificate_number))
    if lookalike:  # "10TR1955356" read for "10TRI955356": a reading slip, not another number; a person still looks
        cert_ok, cert_note = True, "same number once look-alike characters (O/0, I/1, S/5, B/8) are allowed for"
    comps.append(Comparison("certificate_number", doc.certificate_number, case.certificate_number, cert_ok,
                            cert_note, conf("certificate_number")))

    # ---- red flags
    other = _other_case(doc, case, cases, name_c.match is False, cert_ok is False)
    identity_misses = [c.field for c in comps if c.match is False and c.field in (
        "holder_name", "institution", "certificate_number")]
    if other or (name_c.match is False and len(identity_misses) >= 2) or len(identity_misses) >= 3:
        why = (f"this document looks like it belongs to case {other}" if other else
               "the document's " + ", ".join(f.replace("_", " ") for f in identity_misses) + " differ from the case")
        flags.append(Flag("not_matching_case", why, identity_misses))
    elif name_c.match is False:
        flags.append(Flag("name_mismatch", name_c.note, ["holder_name"]))
    elif name_c.match is None and "agrees" in name_c.note:
        flags.append(Flag("name_script_differs", name_c.note + ": a person compares the two", ["holder_name"]))
    elif identity_misses:  # the same person, but another institution or certificate number: a person looks
        for f in identity_misses:
            c = next(x for x in comps if x.field == f)
            flags.append(Flag(f"{f}_differs", f"{f.replace('_', ' ')}: the document says {c.document!r}, "
                                              f"the case says {c.case!r}", [f]))
    if year_ok is False and not any(f.type == "not_matching_case" for f in flags):
        flags.append(Flag("year_differs", f"graduation year {doc.graduation_year} on the document, "
                                          f"{case.graduation_year} on the case", ["graduation_year"]))

    dates_why = impossible_dates(doc, lvl_doc or lvl_case)
    if dates_why:
        flags.append(Flag("impossible_dates", dates_why, ["graduation_year", "enrolment_start_year"]))

    fmt_inst = inst or case_inst
    fmt = (cert_formats or {}).get(fmt_inst.id) if fmt_inst else None
    if fmt and doc.certificate_number and fmt.get("pattern"):
        number = case.certificate_number if lookalike else doc.certificate_number
        if not cert_format_ok(number, fmt["pattern"]):
            flags.append(Flag("cert_number_format",
                              f"\"{doc.certificate_number}\" does not follow {fmt_inst.name_en}'s format "
                              f"(e.g. {fmt.get('example', fmt['pattern'])})", ["certificate_number"]))

    if inst is not None and not inst.accredited:
        flags.append(Flag("unaccredited_institution", f"{inst.name_en} is not accredited in our records",
                          ["institution"]))
    if inst is None and doc.institution_name_printed:
        flags.append(Flag("institution_unresolved", f"the printed name \"{doc.institution_name_printed}\" is not "
                                                    f"one we know for sure ({res.reason})", ["institution"]))

    if _kg is not None:  # flags only the graph can raise; a type already raised above is not repeated
        raised = {f.type for f in flags}
        g = _kg.graph_for(institutions, cert_formats)
        for gf in _kg.red_flags(g, institution_id=inst.id if inst else None,
                                printed_name=doc.institution_name_printed, graduation_year=doc.graduation_year,
                                certificate_number=case.certificate_number if lookalike else doc.certificate_number):
            if gf["type"] not in raised:
                flags.append(Flag(gf["type"], gf["reason"], gf["fields"]))
                raised.add(gf["type"])

    weak = []
    for f in KEY_FIELDS:
        c = doc.confidence_of(f)
        unreadable = f in doc.unreadable or (f == "holder_name" and {"holder_name_en", "holder_name_ar"} & set(
            doc.unreadable))
        if unreadable or c == "low":
            weak.append(f)
    if weak:
        flags.append(Flag("low_confidence_fields", "a person must read " + ", ".join(
            w.replace("_", " ") for w in weak) + " on the image (unreadable or low confidence)", weak))
    if doc.contains_instructions:
        flags.append(Flag("instructions_on_document", "text on the document gives instructions; they were "
                                                      "treated as content and not followed", []))

    key_unknown = [c.field for c in comps if c.field in ("holder_name", "institution", "graduation_year",
                                                         "certificate_number") and c.match is None]
    if flags:
        decision: Decision = "needs_a_person"
        reason = "; ".join(f.reason for f in flags[:3])
    elif key_unknown:
        decision, reason = "needs_a_person", "not compared: " + ", ".join(k.replace("_", " ") for k in key_unknown)
    elif any(c.match is False for c in comps):
        decision, reason = "needs_a_person", "a field differs from the case"
    else:
        decision, reason = "consistent_with_case", ("every key field agrees with the case; a person still signs it "
                                                    "off after the institution confirms")
    resolved = None if inst is None else {"id": inst.id, "name_en": inst.name_en, "name_ar": inst.name_ar,
                                          "accredited": inst.accredited, "country": inst.country,
                                          "matched": res.matched, "kind": res.kind, "score": res.score}
    return CheckResult(doc.model_dump(), resolved, asdict(res), comps, flags, decision, reason, other)


def cert_format_ok(number: str, pattern: str) -> bool:
    """Does the number follow the institution's format? A "No." label read with it (or left off) does not count."""
    s = number.strip()
    bare = re.sub(r"^(?:No|NO|no)\.?\s*", "", s)
    return any(re.fullmatch(pattern, x) for x in {s, re.sub(r"\s+", "", s), s.upper(), bare, f"No. {bare}"})


def impossible_dates(doc: DocumentFields, level: str | None) -> str:
    g, s, e = doc.graduation_year, doc.enrolment_start_year, doc.enrolment_end_year
    if g and s and g < s:
        return f"graduated in {g}, before enrolling in {s}"
    if e and s and e < s:
        return f"studies end in {e}, before they start in {s}"
    if g and s and (level in (None, "bachelor")):
        years = g - s
        if years < 2 or years > 8:
            return f"a bachelor's degree in {years} year{'s' if years != 1 else ''} ({s} to {g}) is not plausible"
    if doc.issue_date and s and int(doc.issue_date[:4]) < s:
        return f"issued on {doc.issue_date}, before the studies started in {s}"
    if doc.issue_date and g and int(doc.issue_date[:4]) < g:
        return f"issued on {doc.issue_date}, before graduation in {g}"
    return ""
