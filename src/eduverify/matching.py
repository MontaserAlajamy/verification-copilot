"""Match an inbound email to a case. Deterministic first; the model only breaks a tie it is shown.

Order (the first strong hit wins):
  a) our reference "EV-YYYY-NNNN" in the subject or body (only references that exist)
  b) the certificate number, compared without spaces, dashes or slashes
  c) the holder's name, English or Arabic, after normalisation, among cases of the institution the sender's
     domain belongs to (or, for an unknown domain, an institution named in the email, at a lower score)
  d) still ambiguous: up to 3 candidates go to the reader, which may pick one of them (and only one of them)

Below the threshold the answer is "no case" (needs a person). A match is never forced.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Literal

from .db import Case, Institution

Method = Literal["reference", "certificate", "name", "model", "none"]

REF_RE = re.compile(r"\bEV\s*[-‐–_ ]?\s*(\d{4})\s*[-‐–_ ]?\s*(\d{4})\b", re.IGNORECASE)
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
AR_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")

# ------------------------------------------------------------------ normalisation

_AR_DIACRITICS = re.compile(r"[ؐ-ًؚ-ٰٟۖ-ۭـ]")  # + tatweel
_AR_MAP = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ة": "ه", "ى": "ي", "ئ": "ي", "ؤ": "و",
                         "ی": "ي", "ک": "ك"})

# transliteration families -> one spelling (lower case, after punctuation is removed)
_EN_VARIANTS: dict[str, tuple[str, ...]] = {
    "muhammad": ("mohamed", "mohammed", "mohammad", "muhammed", "mohamad", "muhamad", "muhamed", "mohamd",
                 "mohammet", "mehmet", "mohd", "md"),
    "ahmad": ("ahmed", "ahmet"),
    "mahmud": ("mahmoud", "mahmood"),
    "mustafa": ("mostafa", "moustafa", "mustapha", "mostapha"),
    "yusuf": ("yousef", "youssef", "yousif", "yusef", "youssif", "yousuf", "josef"),
    "husayn": ("hussein", "hussain", "husain", "hossein", "husein", "houssein", "hussien"),
    "hasan": ("hassan", "hasen"),
    "umar": ("omar", "omer", "umer"),
    "uthman": ("othman", "osman", "usman"),
    "khalid": ("khaled",),
    "fatima": ("fatma", "fatimah", "fatemah", "fatema"),
    "aisha": ("aysha", "ayesha", "aicha", "aischa", "aishah"),
    "ibrahim": ("ebrahim", "ibraheem", "brahim"),
    "abdullah": ("abdallah", "abdulla", "abdalla"),
    "ali": ("aly",),
    "said": ("saeed", "saied", "sayed", "sayyid", "saeid"),
    "salih": ("saleh",),
    "yasin": ("yassin", "yaseen", "yassine"),
    "zaynab": ("zainab", "zeinab", "zaineb"),
    "maryam": ("mariam", "miriam", "meryem"),
    "nur": ("noor", "nour"),
    "huda": ("hoda",),
    "layla": ("leila", "laila", "leyla", "lyla"),
    "amal": ("amel",),
    "tariq": ("tarek", "tareq", "tarik"),
    "hamza": ("hamzah", "hamzeh"),
    "rashid": ("rashed", "rachid"),
    "karim": ("kareem", "karem"),
    "jamal": ("gamal",),
    "jamil": ("gamil", "jameel"),
    "nasir": ("nasser", "naser"),
    "faisal": ("faysal", "faisel"),
    "sulayman": ("suleiman", "sulaiman", "soliman", "suliman", "suleyman"),
    "ismail": ("ismael", "esmail"),
    "yahya": ("yehia", "yahia", "yehya"),
    "isa": ("eisa", "issa"),
    "musa": ("mousa", "moussa"),
    "abd": ("abdul", "abdel", "abdal", "abdol"),
}
_EN_CANON = {v: k for k, vs in _EN_VARIANTS.items() for v in vs} | {k: k for k in _EN_VARIANTS}
_EN_STOP = {"al", "el", "bin", "ben", "ibn", "bint", "binti", "mr", "mrs", "ms", "dr", "miss"}
_AR_STOP = {"بن", "ابن", "بنت", "السيد", "السيده", "الدكتور", "د"}


def is_arabic(text: str) -> bool:
    return any("؀" <= ch <= "ۿ" for ch in text)


def norm_ar(text: str) -> str:
    text = unicodedata.normalize("NFKC", text)
    text = _AR_DIACRITICS.sub("", text).translate(_AR_MAP)
    text = re.sub(r"[^ء-ي\s]", " ", text)
    text = re.sub(r"\bعبد\s+ال", "عبدال", text)  # عبد الرحمن == عبدالرحمن
    text = re.sub(r"\bابو\s+", "ابو", text)
    return " ".join(text.split())


def ar_tokens(text: str) -> list[str]:
    out = []
    for t in norm_ar(text).split():
        if t in _AR_STOP:
            continue
        if t.startswith("ال") and len(t) > 4 and not t.startswith("الله"):
            t = t[2:]
        out.append(t)
    return out


def _squeeze_en(tok: str) -> str:
    tok = re.sub(r"(.)\1+", r"\1", tok)  # doubled letters
    for a, b in (("ou", "u"), ("oo", "u"), ("ee", "i"), ("ie", "i"), ("ei", "ay"), ("ai", "ay"), ("ph", "f"),
                 ("q", "k"), ("ck", "k")):
        tok = tok.replace(a, b)
    return tok.rstrip("h") if len(tok) > 3 else tok


def en_tokens(text: str) -> list[str]:
    text = unicodedata.normalize("NFKD", text)
    text = "".join(ch for ch in text if not unicodedata.combining(ch)).lower().replace("'", "").replace("’", "")
    raw = re.findall(r"[a-z]+", text)
    out: list[str] = []
    for t in raw:
        if t in _EN_STOP:
            continue
        for pre in ("abdul", "abdel", "abdal", "abd"):  # Abdulrahman / Abdel-Rahman / Abd al-Rahman -> abd + rahman
            if t.startswith(pre) and len(t) > len(pre) + 2:
                out.append("abd")
                t = t[len(pre):]
                break
        for pre in ("al", "el"):  # Al-Hassan written as one word: AlHassan / Elhassan
            if t.startswith(pre) and len(t) > 5 and _EN_CANON.get(t[2:]):
                t = t[2:]
        t = _EN_CANON.get(t, t)
        out.append(_squeeze_en(t))
    # "abd" + "rahman" and "abdrahman" should compare equal: join abd with what follows
    joined: list[str] = []
    for t in out:
        if joined and joined[-1] == "abd":
            joined[-1] = "abd" + t
        else:
            joined.append(t)
    return joined


def name_tokens(text: str) -> list[str]:
    return ar_tokens(text) if is_arabic(text) else en_tokens(text)


def norm_cert(text: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", text.translate(AR_DIGITS).upper())


def domain_of(addr: str) -> str:
    m = EMAIL_RE.search(addr or "")
    return m.group(0).split("@", 1)[1].lower() if m else ""


def address_of(addr: str) -> str:
    m = EMAIL_RE.search(addr or "")
    return m.group(0).lower() if m else ""


def institution_domains(inst: Institution) -> set[str]:
    return {d for d in (domain_of(inst.verification_email), domain_of(inst.alt_contact_email or "")) if d}


def references_in(text: str) -> list[str]:
    found: list[str] = []
    for m in REF_RE.finditer(text.translate(AR_DIGITS)):
        ref = f"EV-{m.group(1)}-{m.group(2)}"
        if ref not in found:
            found.append(ref)
    return found


# ------------------------------------------------------------------ name similarity


def _tok_sim(a: str, b: str) -> float:
    if a == b:
        return 1.0
    if min(len(a), len(b)) <= 2:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


def name_score(name: str, text_tokens: Sequence[str]) -> float:
    """How well a holder name appears in a text: first and last name must be there, middle names help."""
    toks = name_tokens(name)
    if len(toks) < 2 or not text_tokens:
        return 0.0
    best = [max((_tok_sim(t, w) for w in text_tokens), default=0.0) for t in toks]
    first, last = best[0], best[-1]
    if min(first, last) < 0.8:
        return round(sum(best) / len(best) * 0.5, 3)
    middle = best[1:-1]
    mid = sum(middle) / len(middle) if middle else 1.0
    return round(0.85 * min(first, last) + 0.15 * mid, 3)


def spelled_as(name: str, text: str) -> str:
    """How the email spells a holder name (for display: "Leila Mansour" for the case's "Layla Mansour")."""
    toks = name_tokens(name)
    words = re.findall(r"[\w'’-]+", text)
    found: list[str] = []
    for t in toks:
        best, best_w = 0.0, ""
        for w in words:
            for wt in name_tokens(w):
                sim = _tok_sim(t, wt)
                if sim > best:
                    best, best_w = sim, w
        if best >= 0.8 and best_w not in found:
            found.append(best_w)
    return " ".join(found)


# ------------------------------------------------------------------ the match


@dataclass
class Candidate:
    case_id: str
    score: float
    why: str


@dataclass
class MatchResult:
    case_id: str | None
    method: Method
    confidence: float
    candidates: list[Candidate] = field(default_factory=list)

    @property
    def ambiguous(self) -> bool:
        return self.case_id is None and bool(self.candidates)


def institutions_for_sender(sender: str, text: str, institutions: Iterable[Institution]) -> tuple[set[str], bool]:
    """Institution ids the email can belong to, and whether that came from the sender's domain (strong)."""
    dom = domain_of(sender)
    insts = list(institutions)
    by_domain = {i.id for i in insts if dom and dom in institution_domains(i)}
    if by_domain:
        return by_domain, True
    low, ar = text.lower(), norm_ar(text)
    named = set()
    for i in insts:
        names = [i.name_en, *(i.aliases or [])]
        if any(n and len(n) > 3 and n.lower() in low for n in names):
            named.add(i.id)
        elif i.name_ar and norm_ar(i.name_ar) and norm_ar(i.name_ar) in ar:
            named.add(i.id)
    return named, False


def match_email(sender: str, subject: str, body: str, cases: Sequence[Case], institutions: Sequence[Institution],
                threshold: float = 0.85) -> MatchResult:
    text = f"{subject}\n{body}"
    by_id = {c.id: c for c in cases}

    # a) reference
    refs = [r for r in references_in(text) if r in by_id]
    if len(refs) == 1:
        return MatchResult(refs[0], "reference", 0.99, [Candidate(refs[0], 0.99, "reference in the email")])
    if len(refs) > 1:  # a thread that quotes several of our cases: let the subject decide, else ask
        in_subject = [r for r in references_in(subject) if r in by_id]
        if len(in_subject) == 1:
            return MatchResult(in_subject[0], "reference", 0.95, [Candidate(r, 0.9, "reference") for r in refs[:3]])
        return MatchResult(None, "none", 0.0, [Candidate(r, 0.9, "one of several references") for r in refs[:3]])

    # b) certificate number
    ntext = norm_cert(text)
    certs = [c for c in cases if len(norm_cert(c.certificate_number)) >= 5 and norm_cert(c.certificate_number) in ntext]
    if len(certs) == 1:
        return MatchResult(certs[0].id, "certificate", 0.95, [Candidate(certs[0].id, 0.95, "certificate number")])

    # c) name within the sender's institution (+ the sender being the address we wrote to)
    inst_ids, strong_domain = institutions_for_sender(sender, text, institutions)
    pool = [c for c in cases if c.institution_id in inst_ids] if inst_ids else list(cases)
    penalty = 1.0 if strong_domain else (0.9 if inst_ids else 0.8)
    en_toks, ar_toks = en_tokens(text), ar_tokens(text)
    scored: list[Candidate] = []
    for c in pool:
        s_en = name_score(c.holder_name_en, en_toks) if c.holder_name_en else 0.0
        s_ar = name_score(c.holder_name_ar, ar_toks) if c.holder_name_ar else 0.0
        s = max(s_en, s_ar) * penalty
        why = f"name {'ar' if s_ar > s_en else 'en'} {max(s_en, s_ar):.2f}"
        if c in certs:
            s, why = max(s, 0.9), why + ", certificate number"
        if s >= 0.5:
            scored.append(Candidate(c.id, round(s, 3), why))
    scored.sort(key=lambda x: -x.score)
    if scored:
        top = scored[0]
        second = scored[1].score if len(scored) > 1 else 0.0
        if top.score >= threshold and top.score - second >= 0.05:
            return MatchResult(top.case_id, "name", top.score, scored[:3])
        if top.score >= 0.6:
            return MatchResult(None, "none", 0.0, scored[:3])

    return MatchResult(None, "none", 0.0, [])
