#!/usr/bin/env python3
"""Deterministic generator for the SYNTHETIC document images (milestone 3).

Every institution, person and number is fictional (data/institutions.json, data/cases.json). Each image carries a
diagonal watermark (3 bands, EN + AR), a footer strip and a top strip saying SPECIMEN / FICTIONAL / NOT A REAL
DOCUMENT. Crests, seals and signatures are invented geometric shapes and squiggles.

Pipeline: HTML/SVG (templates in scripts/doc_templates) -> Playwright PNG (render.js) -> Pillow degradation -> JPEG.
Needs: python3 + Pillow + numpy, node + playwright (headless chromium).
Run:   python3 scripts/make_documents.py        (writes data/documents/*.jpg, manifest.jsonl, data/cert_formats.json)
"""
import html, json, math, os, random, re, subprocess, sys, tempfile, collections
import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageChops

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TPL = os.path.join(ROOT, "scripts", "doc_templates")
sys.path.insert(0, TPL)
from content import *  # noqa

SEED = 20261127
DOCS = os.path.join(ROOT, "data", "documents")
SHEET = os.path.join(os.path.dirname(ROOT), "out", "eduverify", "docs-sheet.jpg")
WM_EN = "SPECIMEN · FICTIONAL · NOT A REAL DOCUMENT"
WM_AR = "نموذج · وهمي · ليس مستنداً حقيقياً"
esc = lambda s: html.escape(str(s), quote=True)

INST = json.load(open(os.path.join(ROOT, "data", "institutions.json"), encoding="utf-8"))
CASES = json.load(open(os.path.join(ROOT, "data", "cases.json"), encoding="utf-8"))
INST_BY = {i["id"]: i for i in INST}
CASE_BY = {c["case_id"]: c for c in CASES}

# ---------------------------------------------------------------- certificate-number formats
def shape_regex(num):
    """digit runs -> \\d{n}, everything else literal."""
    out, i = "", 0
    while i < len(num):
        if num[i].isdigit():
            j = i
            while j < len(num) and num[j].isdigit():
                j += 1
            out += r"\d{%d}" % (j - i); i = j
        else:
            out += re.escape(num[i]); i += 1
    return "^" + out + "$"

def derive_formats():
    per = collections.defaultdict(list)
    for c in CASES:
        per[c["institution_id"]].append(c["certificate_number"])
    fm = {}
    for iid in sorted(INST_BY):
        pats = {shape_regex(n) for n in per[iid]}
        assert len(pats) == 1, (iid, pats, per[iid])
        fm[iid] = {"pattern": pats.pop(), "example": per[iid][0]}
    for c in CASES:
        assert re.match(fm[c["institution_id"]]["pattern"], c["certificate_number"]), c["case_id"]
    return fm
FORMATS = derive_formats()

# ---------------------------------------------------------------- helpers
def degree_len(deg):
    if re.search(r"Master|MBA|M\.Sc|MSc|^MS$", deg): return 2
    if re.search(r"LLB|B\.Com|Hons", deg): return 3
    return 4

def inst_kind_ar(name_en):
    if "University" in name_en: return "الجامعة"
    if "College" in name_en or "School" in name_en: return "الكلية"
    return "المعهد"

def fmt_date(iso, lang):
    y, m, d = map(int, iso.split("-"))
    return f"{d} {(MONTHS_EN if lang == 'en' else MONTHS_AR)[m - 1]} {y}"

def bad_number(num, fmt, rng):
    for _ in range(50):
        k = rng.choice(["nosep", "short", "prefix", "suffix"])
        if k == "nosep": n = re.sub(r"[-/ .]", "", num).replace("No", "")
        elif k == "short": n = num[:-1] if num[-1].isdigit() else num + "0"
        elif k == "prefix":
            n = re.sub(r"[A-Z]{3}", "".join(rng.choice("QXZW") for _ in range(3)), num, count=1)
            if n == num: n = "X" + num
        else: n = num + "-B"
        if not re.match(fmt, n): return n
    raise RuntimeError(num)

PAL = [("#1b2a49", "#b08d3c", "#fbf8ef"), ("#6b1e2e", "#b8964f", "#fcf8f0"), ("#1f4d3a", "#c29a3b", "#f9f8f0"),
       ("#0f5257", "#c9892f", "#f6f9f8"), ("#3a3f4b", "#a0792c", "#f8f7f4"), ("#4a2352", "#b9953f", "#faf6f9"),
       ("#5b3a1e", "#b5883a", "#fbf6ec"), ("#1e4fa1", "#c7a247", "#f6f8fc")]
STYLES = ["classic", "sidebar", "banner", "ornate", "twocol", "minimal"]
FONTS = {  # style -> (latin stack, arabic stack)
    "classic": ("'Cormorant','Amiri'", "'Amiri'"), "sidebar": ("'Amiri'", "'NotoNaskh'"),
    "banner": ("'Cairo'", "'Cairo'"), "ornate": ("'Cormorant','NotoKufi'", "'NotoKufi'"),
    "twocol": ("'Plex'", "'Plex'"), "minimal": ("'Inter','Tajawal'", "'Tajawal'"),
    "tr1": ("'Plex'", "'Plex'"), "tr2": ("'Inter','Tajawal'", "'Tajawal'")}
LANDSCAPE = {"ornate", "twocol"}

def fontface_css():
    fam = {"Amiri": "amiri", "NotoNaskh": "noto-naskh-arabic", "Cairo": "cairo", "NotoKufi": "noto-kufi-arabic",
           "Plex": "ibm-plex-sans-arabic", "Tajawal": "tajawal"}
    AR = "U+0600-06FF,U+0750-077F,U+FB50-FDFF,U+FE70-FEFF,U+200C-200F"
    LA = "U+0000-05FF,U+2000-206F,U+20AC,U+2212"
    out = []
    for name, f in fam.items():
        for w in (400, 700):
            for sub, rng_ in (("arabic", AR), ("latin", LA)):
                out.append(f"@font-face{{font-family:'{name}';font-weight:{w};src:url('file://{TPL}/fonts/{f}-{sub}-{w}-normal.woff2');unicode-range:{rng_}}}")
    for name, f in (("Cormorant", "cormorant-garamond"), ("Inter", "inter")):
        for w in (400, 700):
            out.append(f"@font-face{{font-family:'{name}';font-weight:{w};src:url('file://{TPL}/fonts/{f}-latin-{w}-normal.woff2')}}")
    return "\n".join(out)

# ---------------------------------------------------------------- invented graphics
def crest(idx, fg, bg, size=84):
    shape = (idx // 8) % 3
    if shape == 0: base = '<path d="M50 4 L92 18 V58 C92 84 70 100 50 106 C30 100 8 84 8 58 V18 Z"'
    elif shape == 1: base = '<circle cx="50" cy="55" r="47"'
    else: base = '<polygon points="50,6 90,28 90,82 50,104 10,82 10,28"'
    m = idx % 8
    g = f'<g fill="none" stroke="{fg}" stroke-width="3.5" stroke-linecap="round" stroke-linejoin="round">'
    if m == 0: g += '<path d="M28 38 H48 V76 H28 Z M52 38 H72 V76 H52 Z M50 38 V76"/>'
    elif m == 1: g += '<circle cx="50" cy="56" r="11" fill="%s"/>' % fg + "".join(
        f'<line x1="{50 + 17 * math.cos(a * math.pi / 4):.1f}" y1="{56 + 17 * math.sin(a * math.pi / 4):.1f}" x2="{50 + 27 * math.cos(a * math.pi / 4):.1f}" y2="{56 + 27 * math.sin(a * math.pi / 4):.1f}"/>' for a in range(8))
    elif m == 2: g += '<path d="M34 80 V46 H42 V38 H48 V30 H52 V38 H58 V46 H66 V80 Z M46 80 V64 H54 V80"/>'
    elif m == 3: g += '<path d="M24 46 q8 -9 13 0 t13 0 t13 0 t13 0 M24 60 q8 -9 13 0 t13 0 t13 0 t13 0 M24 74 q8 -9 13 0 t13 0 t13 0 t13 0"/>'
    elif m == 4: g += '<path d="M26 44 L50 30 L74 44 M26 60 L50 46 L74 60 M26 76 L50 62 L74 76"/>'
    elif m == 5: g += '<polygon fill="%s" points="50,28 57,48 78,48 61,60 68,80 50,67 32,80 39,60 22,48 43,48"/>' % fg
    elif m == 6: g += '<path fill="%s" d="M62 34 A26 26 0 1 0 62 80 A20 20 0 1 1 62 34 Z"/>' % fg
    else: g += '<path d="M20 80 L40 44 L52 64 L62 50 L80 80 Z"/><circle cx="68" cy="36" r="6"/>'
    g += "</g>"
    return (f'<svg width="{size}" height="{size * 1.1:.0f}" viewBox="0 0 100 110" style="flex:none">{base} fill="{bg}" stroke="{fg}" stroke-width="4"/>{g}</svg>')

def seal(color, size=104, spikes=26):
    pts = []
    for i in range(spikes * 2):
        r = 48 if i % 2 == 0 else 43
        a = math.pi * i / spikes
        pts.append(f"{50 + r * math.cos(a):.1f},{50 + r * math.sin(a):.1f}")
    star = " ".join(f"{50 + (22 if i % 2 == 0 else 9) * math.cos(math.pi * i / 5 - math.pi / 2):.1f},{50 + (22 if i % 2 == 0 else 9) * math.sin(math.pi * i / 5 - math.pi / 2):.1f}" for i in range(10))
    return (f'<svg width="{size}" height="{size}" viewBox="0 0 100 100" style="flex:none;opacity:.88"><polygon points="{" ".join(pts)}" fill="{color}"/>'
            f'<circle cx="50" cy="50" r="36" fill="none" stroke="#fff" stroke-width="1.6" opacity=".8"/><circle cx="50" cy="50" r="31" fill="none" stroke="#fff" stroke-width=".8" opacity=".8"/>'
            f'<polygon points="{star}" fill="#fff" opacity=".85"/></svg>')

def squiggle(rng, w=130, h=44):
    x, y = 6, h / 2 + rng.uniform(-6, 6)
    d = f"M{x:.0f} {y:.0f}"
    for _ in range(rng.randint(4, 6)):
        nx = min(w - 6, x + rng.uniform(14, 30))
        d += f" C{x + rng.uniform(0, 14):.0f} {rng.uniform(2, h - 2):.0f} {nx - rng.uniform(0, 12):.0f} {rng.uniform(2, h - 2):.0f} {nx:.0f} {rng.uniform(8, h - 8):.0f}"
        x = nx
    d += f" l{-rng.uniform(40, 70):.0f} {rng.uniform(-3, 3):.0f}"
    return f'<svg width="{w}" height="{h}" viewBox="0 0 {w} {h}"><path d="{d}" fill="none" stroke="#1d2c72" stroke-width="2" stroke-linecap="round" opacity=".85"/></svg>'

def watermark(h):
    tops = ("13%", "43%", "73%")
    bands = "".join(f'<div class="band" style="top:{t}"><div class="e">{WM_EN}</div><div class="a">{WM_AR}</div></div>' for t in tops)
    strip = f"{WM_EN} &nbsp;|&nbsp; {WM_AR}"
    return f'<div class="wm">{bands}<div class="strip t">{strip}</div><div class="strip b">{strip}</div></div>'

# ---------------------------------------------------------------- text blocks
LBL = {"name": ("Name", "الاسم"), "degree": ("Degree", "الدرجة العلمية"), "major": ("Major", "التخصص"),
       "date": ("Date of award", "تاريخ المنح"), "num": ("Certificate Ref.", "رقم الشهادة"),
       "sid": ("Student ID", "الرقم الجامعي"), "from": ("Enrolled", "سنة الالتحاق"), "to": ("Completed", "سنة الإنهاء"),
       "ref": ("Certificate Ref.", "مرجع الشهادة")}

def date_text(sp, L):
    if sp["issue_date"]: return fmt_date(sp["issue_date"], L)
    y = sp["graduation_year"]
    return f"Academic year {y - 1}/{y}" if L == "en" else f"العام الأكاديمي {y - 1}/{y}"

def numtag(n): return f'<span class="num">{esc(n)}</span>'

def prose(sp, L):
    i = sp["wording"]; inst = sp["inst"]; k = inst_kind_ar(inst["name_en"])
    if L == "en":
        intro = ["This is to certify that", "The Academic Council hereby certifies that", "It is hereby certified that"][i]
        mid = ["has satisfied all requirements of the programme and is awarded the degree of",
               "has fulfilled the requirements for graduation and is conferred the degree of",
               "has successfully completed the prescribed course of study and is admitted to the degree of"][i]
        name, deg, maj = sp["name_en"], sp["degree"], f"Major in {sp['major']}"
        meta = (f"Conferred on {date_text(sp, 'en')}" if sp["issue_date"] else date_text(sp, "en"))
        num = f"Certificate Ref. {numtag(sp['certificate_number'])}"
    else:
        intro = [f"يشهد مجلس {k} بأن", f"تشهد {k} بأن", "يُشهد بموجب هذه الوثيقة بأن"][i]
        mid = ["وقد استُكملت متطلبات التخرج وتقرر منح الدرجة العلمية", "بعد إتمام الخطة الدراسية المقررة، تُمنح الدرجة العلمية",
               "وذلك لاستيفاء شروط التخرج، وتُمنح الدرجة العلمية"][i]
        name, deg, maj = sp["name_ar"], DEG_AR[sp["degree"]], f"التخصص: {MAJOR_AR[sp['major']]}"
        meta = (f"تاريخ المنح: {date_text(sp, 'ar')}" if sp["issue_date"] else date_text(sp, "ar"))
        num = f"رقم الشهادة: {numtag(sp['certificate_number'])}"
    return (f'<div class="blk {L}"><div class="intro">{intro}</div><div class="nm">{esc(name)}</div><div class="mid">{mid}</div>'
            f'<div class="deg">{esc(deg)}</div><div class="maj">{esc(maj)}</div><div class="meta">{esc(meta)}</div><div class="meta">{num}</div></div>')

def fields(sp, L):
    j = 0 if L == "en" else 1
    if L == "en": name, deg, maj, dt = sp["name_en"], sp["degree"], sp["major"], date_text(sp, "en")
    else: name, deg, maj, dt = sp["name_ar"], DEG_AR[sp["degree"]], MAJOR_AR[sp["major"]], date_text(sp, "ar")
    lead = ("This certificate is issued in respect of the following graduate:" if L == "en" else "صدرت هذه الشهادة بحق الخريج المذكور أدناه:")
    rows = [("name", name, "big"), ("degree", deg, ""), ("major", maj, ""), ("date", dt, ""), ("num", numtag(sp["certificate_number"]), "raw")]
    t = "".join(f'<tr class="{"big" if c == "big" else ""}"><td class="k">{LBL[k][j]}</td><td class="v">{v if c == "raw" else esc(v)}</td></tr>' for k, v, c in rows)
    return f'<div class="{L}" style="text-align:start"><div class="lead">{lead}</div><table class="fields">{t}</table></div>'

def sigs(sp, rng, with_seal=True, size=100):
    langs = sp["langs"]
    def lab(en, ar): return "".join(f"<span class='{l}'>{en if l == 'en' else ar}</span>" for l in langs)
    one = lambda en, ar: f'<div class="sig">{squiggle(rng)}<div class="ln"></div><div class="lab">{lab(en, ar)}</div></div>'
    mid = seal(sp["pal"][0], size) if with_seal else ""
    return f'<div class="sigrow">{one("Registrar", "أمين السجل")}{mid}{one("Dean of the Faculty", "عميد الكلية")}</div>'

def inst_names(sp, extra=""):
    o = ""
    if "en" in sp["langs"]: o += f'<div class="inst en {extra}">{esc(sp["inst_en_print"])}</div>'
    if "ar" in sp["langs"]: o += f'<div class="inst ar {extra}">{esc(sp["inst_ar_print"])}</div>'
    return o

def title_text(sp):
    t = sp["title_i"]
    en = ["Certificate of Graduation", "Degree Certificate"][t]; ar = ["شهادة تخرج", "شهادة الدرجة العلمية"][t]
    return "".join(f'<div class="title {l}">{en if l == "en" else ar}</div>' for l in sp["langs"])

def body_blocks(sp, kind, landscape):
    fn = prose if kind == "prose" else fields
    bl = [fn(sp, l) for l in sp["langs"]]
    if len(bl) == 1: return bl[0]
    if landscape or kind == "fields" and False: return f'<div class="cols" style="width:100%"><div class="col">{bl[0]}</div><div class="vr"></div><div class="col">{bl[1]}</div></div>'
    return f'{bl[0]}<div style="height:1px;background:rgba(0,0,0,.25);width:70%;margin:2px auto"></div>{bl[1]}'

def page_open(sp, cls, w_h, st):
    fe, fa = FONTS[st]
    base = "ar" if sp["lang"] == "ar" else "en"
    bi = " bi" if sp["lang"] == "bilingual" else ""
    p, a, paper = sp["pal"]
    return (f'<div class="page {cls} {base}{bi} {"ls" if st in LANDSCAPE else "pt"}" style="--p:{p};--a:{a};--paper:{paper};--fe:{fe};--fa:{fa}">'
            f'<div class="paper-tex"></div>')

def cert_html(sp, rng):
    st = sp["style"]; idx = sp["idx"]; p, a, paper = sp["pal"]
    ls = st in LANDSCAPE
    o = page_open(sp, f"s-{st}", None, st)
    cr = lambda fg, bg, s=84: crest(idx, fg, bg, s)
    if st == "classic":
        o += (f'<div class="frame"><div class="inner">{cr(p, paper, 78)}<div style="height:8px"></div>{inst_names(sp)}{title_text(sp)}'
              f'<div class="body">{body_blocks(sp, "prose", False)}</div>{sigs(sp, rng)}</div></div>')
    elif st == "sidebar":
        o += (f'<div class="side">{cr("#fff", p, 96)}<div>{inst_names(sp)}</div>{seal(a, 96)}</div>'
              f'<div class="main">{title_text(sp)}<div class="body">{body_blocks(sp, "prose", False)}</div>{sigs(sp, rng, False)}</div>')
    elif st == "banner":
        o += (f'<div class="top">{cr(a, p, 76)}<div>{inst_names(sp)}</div></div><div class="main">{title_text(sp)}'
              f'<div class="body">{body_blocks(sp, "fields", False)}</div><div style="margin-top:14px">{sigs(sp, rng)}</div></div>')
    elif st == "ornate":
        W, H = 1123, 794
        fr = (f'<svg class="frame" width="{W}" height="{H}"><rect x="14" y="14" width="{W - 28}" height="{H - 28}" fill="none" stroke="{p}" stroke-width="9"/>'
              f'<rect x="26" y="26" width="{W - 52}" height="{H - 52}" fill="none" stroke="{a}" stroke-width="5" stroke-dasharray="1 7" stroke-linecap="round"/>'
              f'<rect x="36" y="36" width="{W - 72}" height="{H - 72}" fill="none" stroke="{p}" stroke-width="1.5"/>' +
              "".join(f'<circle cx="{x}" cy="{y}" r="13" fill="{a}" stroke="{p}" stroke-width="3"/>' for x in (36, W - 36) for y in (36, H - 36)) + "</svg>")
        o += (fr + f'<div class="in">{cr(p, paper, 64)}{inst_names(sp)}{title_text(sp)}<div class="body">{body_blocks(sp, "prose", True)}</div>{sigs(sp, rng, True, 84)}</div>')
    elif st == "twocol":
        big = re.sub(r"[^A-Z]", "", "".join(w[0] for w in sp["inst"]["name_en"].split() if w[0].isupper()))[:3]
        o += (f'<div class="left">{cr(a, p, 110)}<div>{inst_names(sp)}</div><div class="big en">{big}</div></div>'
              f'<div class="right">{title_text(sp)}<div class="body">{body_blocks(sp, "fields", True)}</div>{sigs(sp, rng, True, 80)}</div>')
    else:  # minimal
        o += (f'<div class="in"><div class="hd">{cr(p, paper, 52)}<div style="flex:1">{inst_names(sp)}</div></div>'
              f'{title_text(sp)}<div class="body">{body_blocks(sp, "prose", False)}</div>'
              f'<div class="foot"><div style="flex:1">{sigs(sp, rng, False)}</div>{seal(p, 110)}</div></div>')
    return o + watermark(0) + "</div>"

# ---------------------------------------------------------------- transcripts
def make_courses(sp, rng):
    major = sp["major"]; spec = list(SPECIFIC[major]); gen = list(GENERAL)
    rng.shuffle(spec); rng.shuffle(gen)
    years = degree_len(sp["degree"]); per = 3 if years >= 3 else 4
    pool, k = [], 0
    while len(pool) < years * 2 * per:   # alternate general / specific, repeat with level II if the pool runs out
        pool += [x for pair in zip(gen, spec) for x in pair]
        if len(pool) < years * 2 * per:
            gen = [(a + " II", b + " 2") for a, b in gen]; spec = [(a + " II", b + " 2") for a, b in spec]
    tier = sp["gpa_tier"]
    grades, w = list(GRADE_PTS), None
    weights = {0: [1, 2, 3, 4, 2, 1, 1, 0], 1: [4, 4, 4, 3, 2, 1, 0, 0], 2: [8, 5, 3, 2, 1, 0, 0, 0]}[tier]
    terms, n = [], 0
    for y in range(1, years + 1):
        for s in (1, 2):
            cs = []
            for j in range(per):
                en, ar = pool[n]; n += 1
                cs.append((f"{CODE[major]}{y}{s}{j + 1}", en, ar, rng.choice([3, 3, 3, 4]), rng.choices(grades, weights)[0]))
            terms.append({"y": y, "s": s, "courses": cs})
    tot = sum(c[3] for t in terms for c in t["courses"])
    gpa = sum(c[3] * GRADE_PTS[c[4]] for t in terms for c in t["courses"]) / tot
    return terms, tot, round(gpa, 2)

def transcript_html(sp, rng):
    st = sp["style"]; p, a, paper = sp["pal"]; langs = sp["langs"]; lang = sp["lang"]
    o = page_open(sp, f"tr {'t2' if st == 'tr2' else 't1'}", None, st).replace("pt", "pt")
    cell = lambda en, ar: "".join(f'<span class="{l}" style="display:block">{esc(en if l == "en" else ar)}</span>' for l in langs)
    def lab(k): return cell(LBL[k][0], LBL[k][1])
    name_cell = "".join(f'<span class="{l}" style="display:block">{esc(sp["name_en"] if l == "en" else sp["name_ar"])}</span>' for l in langs)
    t_en, t_ar = "ACADEMIC TRANSCRIPT", "كشف الدرجات الأكاديمي"
    hd = (f'<div class="hd">{crest(sp["idx"], "#fff" if st == "tr2" else p, p if st == "tr2" else paper, 64)}<div class="grow">{inst_names(sp)}</div>{seal(a, 70)}</div>'
          f'<div class="tt">{"".join(f"<span class={chr(34)}{l}{chr(34)}>{t_en if l == chr(101) + chr(110) else t_ar}</span>" for l in langs)}</div>')
    degv = "".join(f'<span class="{l}" style="display:block">{esc(sp["degree"] if l == "en" else DEG_AR[sp["degree"]])}</span>' for l in langs)
    majv = "".join(f'<span class="{l}" style="display:block">{esc(sp["major"] if l == "en" else MAJOR_AR[sp["major"]])}</span>' for l in langs)
    dt = "".join(f'<span class="{l}" style="display:block">{esc(date_text(sp, l))}</span>' for l in langs)
    info = ('<div class="info"><table>'
            f'<tr><td class="k">{lab("name")}</td><td class="v">{name_cell}</td><td class="k">{lab("sid")}</td><td class="v"><span class="num">{sp["student_id"]}</span></td></tr>'
            f'<tr><td class="k">{lab("degree")}</td><td class="v">{degv}</td><td class="k">{lab("major")}</td><td class="v">{majv}</td></tr>'
            f'<tr><td class="k">{lab("from")}</td><td class="v"><span class="num">{sp["enrolment_start_year"]}</span></td><td class="k">{lab("to")}</td><td class="v"><span class="num">{sp["enrolment_end_year"]}</span></td></tr>'
            f'<tr><td class="k">{lab("date")}</td><td class="v">{dt}</td><td class="k">{lab("ref")}</td><td class="v">{numtag(sp["certificate_number"])}</td></tr></table></div>')
    terms = ""
    for t in sp["terms"]:
        yr = (f"Year {t['y']} · {'Fall' if t['s'] == 1 else 'Spring'}", f"السنة {t['y']} · {'الخريف' if t['s'] == 1 else 'الربيع'}")
        th = "".join(f'<span class="{l}">{yr[0] if l == "en" else yr[1]}</span>' for l in langs)
        rows = ""
        for code, en, ar, cr_, g in t["courses"]:
            title = "".join(f'<span class="{l}{" sub" if (l == "ar" and lang == "bilingual") else ""}" style="display:block">{esc(en if l == "en" else ar)}</span>' for l in langs)
            rows += f'<tr><td class="cd">{code}</td><td>{title}</td><td class="n">{cr_}</td><td class="n">{g}</td></tr>'
        hdr = (cell("Code", "الرمز"), cell("Course", "المقرر"), cell("Cr.", "س.م"), cell("Grade", "التقدير"))
        terms += (f'<div class="term"><div class="th">{th}</div><table class="c"><tr><th>{hdr[0]}</th><th>{hdr[1]}</th><th class="n">{hdr[2]}</th><th class="n">{hdr[3]}</th></tr>{rows}</table></div>')
    gpa_t = cell(f"Total credits {sp['credits']} · Cumulative GPA {sp['gpa']:.2f} / 4.00", f"مجموع الساعات {sp['credits']} · المعدل التراكمي {sp['gpa']:.2f} / 4.00")
    sg = "".join(f'<div class="sig" style="width:180px">{squiggle(rng, 120, 40)}<div class="ln"></div><div class="lab">{cell("Registrar", "أمين السجل")}</div></div>')
    o += hd + info + f'<div class="terms">{terms}</div><div class="sum"><div class="gpa">{gpa_t}</div>{sg}</div>'
    return o + watermark(0) + "</div>"

def doc_html(sp, rng):
    body = transcript_html(sp, rng) if sp["doc_type"] == "transcript" else cert_html(sp, rng)
    ls = sp["style"] in LANDSCAPE
    return (f'<!doctype html><html><head><meta charset="utf-8"><style>{fontface_css()}\n{open(os.path.join(TPL, "style.css")).read()}</style></head>'
            f'<body>{body}</body></html>', (1123, 794) if ls else (794, 1123))

# ---------------------------------------------------------------- planning
def plan():
    rng = random.Random(SEED)
    unacc = [c["case_id"] for c in CASES if not INST_BY[c["institution_id"]]["accredited"]]
    acc = [c["case_id"] for c in CASES if INST_BY[c["institution_id"]]["accredited"]]
    un3 = rng.sample(unacc, 3)
    dups = rng.sample(acc, 5)
    items = [(c, None) for c in un3] + [(c, None) for c in acc if c not in dups]
    rng.shuffle(items)
    types = ["certificate"] * 35 + ["transcript"] * 15
    rng.shuffle(types)
    items = [(c, t) for (c, _), t in zip(items, types)] + [(c, t) for c in dups for t in ("certificate", "transcript")]
    rng.shuffle(items)
    n = len(items); assert n == 60
    langs = ["ar"] * 21 + ["en"] * 21 + ["bilingual"] * 18; rng.shuffle(langs)
    quals = ["clean"] * 15 + ["scan"] * 15 + ["photo"] * 18 + ["degraded"] * 12; rng.shuffle(quals)
    docs = [{"i": i + 1, "case_id": c, "doc_type": t, "lang": langs[i], "quality": quals[i], "issues": [], "unacc": c in un3}
            for i, (c, t) in enumerate(items)]
    for d in docs:
        if d["unacc"]: d["issues"].append("unaccredited_institution")
    free = lambda pred: [d for d in docs if not d["issues"] and pred(d)]
    for d in rng.sample(free(lambda d: d["doc_type"] == "transcript"), 3): d["issues"].append("impossible_dates")
    for d in rng.sample(free(lambda d: True), 3): d["issues"].append("name_mismatch")
    for d in rng.sample(free(lambda d: d["doc_type"] == "certificate"), 3): d["issues"].append("cert_number_format")
    for d in rng.sample(free(lambda d: True), 3): d["issues"].append("not_matching_case")
    return docs

def build_specs(docs):
    specs = []
    mism_i = 0; alt_variant = collections.Counter()
    for d in docs:
        rng = random.Random(SEED * 1000 + d["i"])
        case = CASE_BY[d["case_id"]]
        src = case
        if "not_matching_case" in d["issues"]:
            cands = [c for c in CASES if INST_BY[c["institution_id"]]["accredited"] and c["institution_id"] != case["institution_id"]
                     and c["holder_name_en"] != case["holder_name_en"]]
            src = rng.choice(cands)
        inst = INST_BY[src["institution_id"]]
        idx = int(inst["id"][5:]) - 1
        lang = d["lang"]
        langs = ["en"] if lang == "en" else ["ar"] if lang == "ar" else ["en", "ar"]
        name_en, name_ar = src["holder_name_en"], src["holder_name_ar"]
        notes = []
        if "name_mismatch" in d["issues"]:
            name_en, name_ar = OTHER_NAMES[mism_i % len(OTHER_NAMES)]; mism_i += 1
            notes.append(f"printed holder is an unrelated person ({name_en}); case holder is {case['holder_name_en']}")
        elif "Al-" in name_en and rng.random() < 0.3 and not d["issues"]:
            name_en = name_en.replace("Al-", "Al "); notes.append("spelling variant: hyphen dropped in printed English name")
        inst_en, inst_ar = inst["name_en"], inst["name_ar"]
        if not d["issues"] and rng.random() < 0.2:
            en_al = [a for a in inst["aliases"] if "(" not in a and re.match(r"^[A-Za-z .]+$", a) and len(a) > 11]
            ar_al = [a for a in inst["aliases"] if re.search("[؀-ۿ]", a) and "(" not in a]
            if lang == "en" and en_al: inst_en = en_al[0]; notes.append("institution printed under an alias")
            elif lang == "ar" and ar_al: inst_ar = ar_al[0]; notes.append("institution printed under an alias")
        cert = src["certificate_number"]
        if "cert_number_format" in d["issues"]:
            cert = bad_number(cert, FORMATS[inst["id"]]["pattern"], rng)
            notes.append(f"certificate number printed as {cert}, institution format is {FORMATS[inst['id']]['pattern']}")
        if "not_matching_case" in d["issues"]:
            notes.append(f"document belongs to {src['case_id']} ({src['holder_name_en']}, {inst['id']}), not to {case['case_id']}")
        if "unaccredited_institution" in d["issues"]:
            notes.append(f"{inst['id']} is not accredited")
        grad = src["graduation_year"]
        issue = None
        if d["doc_type"] == "transcript" or rng.random() > 0.12:
            issue = f"{grad}-{rng.choice([5, 6, 6, 7, 7, 9]):02d}-{rng.randint(1, 28):02d}"
        st = rng.randint(0, 100)
        sp = dict(d, idx=idx, inst=inst, pal=PAL[idx % len(PAL)], lang=lang, langs=langs, name_en=name_en, name_ar=name_ar,
                  degree=src["degree"], major=src["major"], graduation_year=grad, certificate_number=cert, issue_date=issue,
                  inst_en_print=inst_en, inst_ar_print=inst_ar, wording=rng.randint(0, 2), title_i=rng.randint(0, 1),
                  src_case=src["case_id"], gpa=None, enrolment_start_year=None, enrolment_end_year=None)
        if d["doc_type"] == "certificate":
            sp["style"] = STYLES[(idx + idx // 6) % 6]
        else:
            sp["style"] = "tr1" if idx % 2 == 0 else "tr2"
            L = degree_len(src["degree"])
            sp["enrolment_start_year"], sp["enrolment_end_year"] = grad - L, grad
            if "impossible_dates" in d["issues"]:
                if rng.random() < 0.5:
                    sp["enrolment_start_year"] = grad + rng.randint(1, 2); notes.append("graduation printed before enrolment")
                else:
                    sp["enrolment_start_year"] = grad - 1; notes.append(f"{L}-year degree completed in 1 year")
            sp["gpa_tier"] = rng.randint(0, 2)
            sp["terms"], sp["credits"], sp["gpa"] = make_courses(sp, rng)
            sp["student_id"] = f"{rng.randint(10, 99)}{rng.randint(10000, 99999)}"
        if lang != "bilingual":
            deg_note = ""
        sp["notes"] = notes
        specs.append(sp)
    return specs

# ---------------------------------------------------------------- degradation
def persp_coeffs(out_pts, in_pts):
    A, B = [], []
    for (x, y), (u, v) in zip(out_pts, in_pts):
        A.append([x, y, 1, 0, 0, 0, -u * x, -u * y]); B.append(u)
        A.append([0, 0, 0, x, y, 1, -v * x, -v * y]); B.append(v)
    return np.linalg.solve(np.array(A, float), np.array(B, float))

def noise(img, sigma, rng):
    a = np.asarray(img).astype(np.float32)
    a += rng.normal(0, sigma, a.shape[:2])[..., None]
    return Image.fromarray(np.clip(a, 0, 255).astype(np.uint8))

def grad_light(w, h, rng, lo=0.78, hi=1.05, vign=0.0):
    ang = rng.uniform(0, 2 * math.pi)
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    t = ((xx / w - .5) * math.cos(ang) + (yy / h - .5) * math.sin(ang)) + .5
    L = lo + (hi - lo) * np.clip(t, 0, 1)
    if vign:
        r = np.sqrt(((xx / w - .5) ** 2 + (yy / h - .5) ** 2)) / .7071
        L *= 1 - vign * r ** 2
    return L[..., None]

def shade(img, L):
    return Image.fromarray(np.clip(np.asarray(img).astype(np.float32) * L, 0, 255).astype(np.uint8))

def fit_long(img, n=1600):
    if max(img.size) > n:
        s = n / max(img.size); img = img.resize((round(img.width * s), round(img.height * s)), Image.LANCZOS)
    return img

def degrade(page, quality, rng, nrng):
    page = page.convert("RGB")
    if quality == "clean":
        return fit_long(page), 82
    if quality == "scan":
        a = np.asarray(page).astype(np.float32) * np.array([0.93, 0.925, 0.89])
        im = Image.fromarray(np.clip(a, 0, 255).astype(np.uint8))
        im = noise(im.rotate(rng.uniform(-1.5, 1.5), resample=Image.BICUBIC, expand=True, fillcolor=(226, 226, 224)), 4.5, nrng)
        # scanner edge shadow
        im = shade(im, grad_light(im.width, im.height, rng, .94, 1.0))
        return fit_long(im.filter(ImageFilter.GaussianBlur(.7))), 78
    if quality == "photo":
        w, h = page.size
        CW, CH = (1300, 1500) if h > w else (1500, 1200)
        yy, xx = np.mgrid[0:CH, 0:CW].astype(np.float32)
        grain = np.sin(yy * .045 + np.sin(xx * .004) * 6) * 9 + np.sin(yy * .19) * 4
        desk = np.stack([118 + grain, 84 + grain * .8, 54 + grain * .6], -1) + nrng.normal(0, 4, (CH, CW, 1))
        bg = Image.fromarray(np.clip(desk, 0, 255).astype(np.uint8))
        sc = min(CW * .82 / w, CH * .84 / h)
        pw, ph = int(w * sc), int(h * sc)
        pg = page.resize((pw, ph), Image.LANCZOS)
        ox, oy = (CW - pw) / 2 + rng.uniform(-30, 30), (CH - ph) / 2 + rng.uniform(-30, 30)
        j = lambda: rng.uniform(-.045, .045)
        quad = [(ox + pw * (0 + j()), oy + ph * (0 + j())), (ox + pw * (1 + j()), oy + ph * (0 + j())),
                (ox + pw * (1 + j()), oy + ph * (1 + j())), (ox + pw * (0 + j()), oy + ph * (1 + j()))]
        co = persp_coeffs(quad, [(0, 0), (pw, 0), (pw, ph), (0, ph)])
        warped = pg.transform((CW, CH), Image.PERSPECTIVE, co, Image.BICUBIC)
        mask = Image.new("L", (pw, ph), 255).transform((CW, CH), Image.PERSPECTIVE, co, Image.BILINEAR)
        shadow = mask.filter(ImageFilter.GaussianBlur(22)).point(lambda v: int(v * .55))
        bg = Image.composite(Image.new("RGB", (CW, CH), (20, 14, 8)), bg, ImageChops.offset(shadow, 16, 22))
        bg.paste(warped, (0, 0), mask)
        out = shade(bg, grad_light(CW, CH, rng, .72, 1.08, .45))
        out = noise(out.filter(ImageFilter.GaussianBlur(.9)), 3.2, nrng)
        return fit_long(out), 70
    # degraded
    im = page.rotate(rng.uniform(-.9, .9), resample=Image.BICUBIC, expand=True, fillcolor=(228, 226, 220))
    s = 900 / max(im.size)
    im = im.resize((round(im.width * s), round(im.height * s)), Image.BILINEAR)
    im = shade(im, grad_light(im.width, im.height, rng, .86, 1.0))
    w, h = im.size
    # stain
    st = Image.new("L", (w, h), 0)
    cx, cy, rx, ry = rng.randint(w // 5, w * 4 // 5), rng.randint(h // 5, h * 4 // 5), rng.randint(40, 90), rng.randint(30, 70)
    ImageDraw.Draw(st).ellipse([cx - rx, cy - ry, cx + rx, cy + ry], fill=120)
    st = st.filter(ImageFilter.GaussianBlur(18))
    im = Image.composite(Image.new("RGB", (w, h), (120, 82, 40)), im, st)
    # fold line
    fy = rng.randint(h // 3, h * 2 // 3)
    a = np.asarray(im).astype(np.float32)
    dist = np.abs(np.arange(h) - fy)[:, None, None]
    a *= 1 - .22 * np.exp(-dist / 3.0); a += 26 * np.exp(-np.abs(dist - 5) / 2.5)
    im = Image.fromarray(np.clip(a, 0, 255).astype(np.uint8))
    im = noise(im.filter(ImageFilter.GaussianBlur(1.2)), 6, nrng)
    return im, 32

# ---------------------------------------------------------------- main
def run():
    os.makedirs(DOCS, exist_ok=True)
    json.dump(FORMATS, open(os.path.join(ROOT, "data", "cert_formats.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    specs = build_specs(plan())
    tmp = tempfile.mkdtemp(prefix="docs_")
    jobs = []
    for sp in specs:
        h, (w, hh) = doc_html(sp, random.Random(SEED * 7 + sp["i"]))
        base = os.path.join(tmp, f"DOC-{sp['i']:04d}")
        open(base + ".html", "w", encoding="utf-8").write(h)
        jobs.append({"html": base + ".html", "png": base + ".png", "w": w, "h": hh})
    json.dump(jobs, open(os.path.join(tmp, "jobs.json"), "w"))
    subprocess.run(["node", os.path.join(TPL, "render.js"), os.path.join(tmp, "jobs.json")], check=True)
    for f in os.listdir(DOCS):
        if re.match(r"DOC-\d{4}\.jpg$", f): os.remove(os.path.join(DOCS, f))
    rows = []
    for sp, j in zip(specs, jobs):
        rng = random.Random(SEED * 13 + sp["i"]); nrng = np.random.default_rng(SEED + sp["i"])
        img, q = degrade(Image.open(j["png"]), sp["quality"], rng, nrng)
        fn = f"DOC-{sp['i']:04d}.jpg"
        img.save(os.path.join(DOCS, fn), "JPEG", quality=q)
        en, ar = "en" in sp["langs"], "ar" in sp["langs"]
        deg = sp["degree"] if en else DEG_AR[sp["degree"]]
        maj = sp["major"] if en else MAJOR_AR[sp["major"]]
        notes = list(sp["notes"])
        notes.insert(0, f"{sp['style']} layout; {sp['inst']['id']}")
        if not en: notes.append(f"degree/major printed in Arabic only (case: {sp['degree']} / {sp['major']})")
        rows.append({"doc_id": f"DOC-{sp['i']:04d}", "file": f"documents/{fn}", "doc_type": sp["doc_type"], "case_id": sp["case_id"],
                     "language": sp["lang"], "quality": sp["quality"],
                     "expected": {"holder_name_en": sp["name_en"] if en else None, "holder_name_ar": sp["name_ar"] if ar else None,
                                  "institution_name_printed": sp["inst_en_print"] if en else sp["inst_ar_print"],
                                  "institution_id": sp["inst"]["id"], "degree": deg, "major": maj,
                                  "graduation_year": sp["graduation_year"], "certificate_number": sp["certificate_number"],
                                  "issue_date": sp["issue_date"], "gpa": sp["gpa"],
                                  "enrolment_start_year": sp["enrolment_start_year"], "enrolment_end_year": sp["enrolment_end_year"]},
                     "planted_issues": sp["issues"], "notes": "; ".join(notes)})
    with open(os.path.join(DOCS, "manifest.jsonl"), "w", encoding="utf-8") as f:
        for r in rows: f.write(json.dumps(r, ensure_ascii=False) + "\n")
    validate(rows)
    contact_sheet(rows)

def validate(rows):
    assert len(rows) == 60 and len({r["doc_id"] for r in rows}) == 60
    for r in rows:
        p = os.path.join(ROOT, "data", r["file"]); assert os.path.exists(p), p
        im = Image.open(p); assert max(im.size) <= 1600, (p, im.size)
        e = r["expected"]; iss = r["planted_issues"]
        ok = re.match(FORMATS[e["institution_id"]]["pattern"], e["certificate_number"]) is not None
        assert ok == ("cert_number_format" not in iss), r["doc_id"]
        c = CASE_BY[r["case_id"]]
        same = (e["institution_id"] == c["institution_id"] and e["certificate_number"] == c["certificate_number"]) if not iss else True
        assert same or iss, r["doc_id"]
        if "unaccredited_institution" in iss: assert not INST_BY[e["institution_id"]]["accredited"]
        else: assert INST_BY[e["institution_id"]]["accredited"], r["doc_id"]
        if "impossible_dates" in iss:
            assert r["doc_type"] == "transcript" and (e["enrolment_start_year"] >= e["enrolment_end_year"] or e["enrolment_end_year"] - e["enrolment_start_year"] < 2)
        if "not_matching_case" in iss: assert e["institution_id"] != c["institution_id"]
        if "name_mismatch" in iss: assert e["holder_name_en"] != c["holder_name_en"] and e["holder_name_ar"] != c["holder_name_ar"]
    cnt = lambda k: dict(collections.Counter(r[k] for r in rows))
    print("docs", len(rows), "| type", cnt("doc_type"), "| lang", cnt("language"), "| quality", cnt("quality"))
    print("issues", dict(collections.Counter(i for r in rows for i in r["planted_issues"])), "| docs with issues",
          sum(1 for r in rows if r["planted_issues"]))
    sizes = [os.path.getsize(os.path.join(DOCS, f)) for f in os.listdir(DOCS) if f.endswith(".jpg")]
    print("jpg bytes min/max", min(sizes), max(sizes), "| formats", len(FORMATS))

def contact_sheet(rows):
    os.makedirs(os.path.dirname(SHEET), exist_ok=True)
    cw, ch, cols = 230, 300, 10
    sheet = Image.new("RGB", (cols * cw, 6 * ch), (40, 40, 40))
    for k, r in enumerate(rows):
        im = Image.open(os.path.join(ROOT, "data", r["file"])).convert("RGB"); im.thumbnail((cw - 6, ch - 6))
        sheet.paste(im, ((k % cols) * cw + 3, (k // cols) * ch + 3))
    sheet.save(SHEET, quality=85)
    print("sheet", SHEET)

if __name__ == "__main__":
    run()
