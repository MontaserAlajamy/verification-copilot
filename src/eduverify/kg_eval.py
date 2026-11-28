"""Eval of institution-name resolution (graph.resolve): can we tell which institution a printed name is?

  python -m eduverify.kg_eval [--seed 7] [--history]

Three sets, all from data/institutions.json (synthetic):
  names     every name we know an institution by: English, Arabic, aliases, abbreviations, old names
  noisy     40 variants nobody wrote down: typos, transliterations, old names with a typo, Arabic spelling forms,
            bilingual lines, abbreviated words (deterministic for a seed)
  unknown   10 names of bodies that are not in the data: the right answer is to abstain

Scored per name: correct (resolved to the right institution), abstain (unresolved or ambiguous: a person decides),
wrong (resolved to another institution). A wrong answer is the costly one; abstaining is allowed.
"""

from __future__ import annotations

import argparse
import json
import random
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Any

from .config import ROOT
from .graph import KnowledgeGraph, default_graph

UNKNOWN = ["Northern Lights University", "Cairo Imperial College", "Harbour Point Institute of Design",
           "Silverleaf Academy of Arts", "Ramla Valley Technical University", "جامعة النخيل الذهبية",
           "كلية الأفق الجديد", "Meridian Gate Business School", "Sunbridge Open College", "معهد القمر للعلوم"]

_LATIN_SWAPS = [("Al ", "El "), ("Al ", "Al-"), ("ph", "f"), ("k", "q"), ("k", "c"), ("o", "u"), ("u", "o"),
                ("y", "i"), ("ee", "i"), ("w", "v"), ("Univ", "Univercity")]
_NEIGHBOUR = {"a": "s", "e": "r", "i": "o", "o": "p", "u": "y", "n": "m", "t": "r", "r": "t", "s": "d", "l": "k"}


def _typo(name: str, rng: random.Random) -> str:
    words = name.split()
    cand = [i for i, w in enumerate(words) if len(w) >= 6 and w.isalpha()]
    i = rng.choice(cand) if cand else 0
    w = words[i]
    p = rng.randrange(1, len(w) - 1)
    op = rng.choice(("delete", "swap", "double", "replace"))
    if op == "delete":
        w = w[:p] + w[p + 1:]
    elif op == "swap":
        w = w[:p] + w[p + 1] + w[p] + w[p + 2:] if p + 2 <= len(w) else w
    elif op == "double":
        w = w[:p] + w[p] + w[p:]
    else:
        w = w[:p] + _NEIGHBOUR.get(w[p].lower(), "e") + w[p + 1:]
    words[i] = w
    return " ".join(words)


def _translit(name: str, rng: random.Random) -> str:
    swaps = _LATIN_SWAPS[:]
    rng.shuffle(swaps)
    for a, b in swaps:
        if a in name:
            return name.replace(a, b, 1)
    return name


def _arabic(name: str, rng: random.Random) -> str:
    forms = [lambda s: s.replace("جامعة ال", "جامعة ", 1), lambda s: s.replace("ة", "ه"),
             lambda s: s.replace("ا", "ََا", 1).replace("ََ", "َ"), lambda s: s.replace("أ", "ا").replace("إ", "ا"),
             lambda s: s.replace("ي", "ى", 1), lambda s: s.replace("ال", "ـال", 1)]
    rng.shuffle(forms)
    for f in forms:
        out = f(name)
        if out != name:
            return out
    return name


def noisy_variants(institutions: list[dict[str, Any]], n: int = 40, seed: int = 7) -> list[dict[str, Any]]:
    """n variants, spread over the kinds and over different institutions. Deterministic for a seed."""
    rng = random.Random(seed)
    order = list(range(len(institutions)))
    rng.shuffle(order)
    plan = (["typo"] * 10 + ["translit"] * 8 + ["old_name_typo"] * 3 + ["arabic"] * 8 + ["bilingual"] * 4 +
            ["abbreviated"] * 4 + ["lower_dotted"] * 3)[:n]
    out: list[dict[str, Any]] = []
    k = 0
    for kind in plan:
        for _ in range(len(order)):
            inst = institutions[order[k % len(order)]]
            k += 1
            olds = [a for a in inst.get("aliases", []) if "(" in a]
            name_en, name_ar = inst["name_en"], inst.get("name_ar", "")
            if kind == "typo":
                text = _typo(name_en, rng)
                if len(out) % 3 == 2:  # every third one carries two slips
                    text = _typo(text, rng)
            elif kind == "translit":
                text = _translit(name_en, rng)
            elif kind == "old_name_typo":
                if not olds:
                    continue
                text = _typo(olds[0].split("(")[0].strip(), rng)
            elif kind == "arabic":
                text = _arabic(name_ar, rng)
                if len(out) % 2 == 1:  # a real slip as well as the spelling form: one letter missing or swapped
                    words = text.split()
                    j = max(range(len(words)), key=lambda x: len(words[x]))
                    w = words[j]
                    p = rng.randrange(1, max(2, len(w) - 1))
                    swapped = w[:p] + w[p + 1:p + 2] + w[p:p + 1] + w[p + 2:]
                    words[j] = w[:p] + w[p + 1:] if rng.random() < 0.5 else swapped
                    text = " ".join(words)
            elif kind == "bilingual":
                text = f"{_typo(name_en, rng)} {name_ar}"
            elif kind == "abbreviated":
                text = (name_en.replace("University", "Univ.").replace("Institute", "Inst.").replace("College", "Coll.")
                        .replace("Technology", "Tech."))
            else:  # lower_dotted
                text = name_en.upper().replace(" OF ", " of ")
            if text.strip() and text != name_en and all(text != o["text"] for o in out):
                out.append({"text": text, "expected": inst["id"], "kind": kind})
                break
    return out


def score(g: KnowledgeGraph, rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Resolve every row; label it correct / abstain / wrong."""
    res = []
    for r in rows:
        x = g.resolve(r["text"])
        if x.status != "resolved":
            outcome = "abstain"
        else:
            outcome = "correct" if x.institution_id == r["expected"] else "wrong"
        res.append({**r, "got": x.institution_id, "status": x.status, "confidence": x.confidence, "outcome": outcome,
                    "why": x.explanation})
    c = Counter(r["outcome"] for r in res)
    n = len(res)
    return {"n": n, "correct": c["correct"], "abstain": c["abstain"], "wrong": c["wrong"],
            "accuracy": round(c["correct"] / n, 4) if n else None,
            "abstain_rate": round(c["abstain"] / n, 4) if n else None,
            "wrong_rate": round(c["wrong"] / n, 4) if n else None,
            "ambiguous": sum(r["status"] == "ambiguous" for r in res), "rows": res}


def run(seed: int = 7, data_dir: Path | None = None) -> dict[str, Any]:
    d = data_dir or ROOT / "data"
    insts = json.loads((d / "institutions.json").read_text(encoding="utf-8"))
    g = default_graph(d)
    names = []
    for i in insts:
        names.append({"text": i["name_en"], "expected": i["id"], "kind": "official_en"})
        if i.get("name_ar"):
            names.append({"text": i["name_ar"], "expected": i["id"], "kind": "official_ar"})
        for a in i.get("aliases", []):
            kind = "old_name" if "(" in a else ("arabic_alias" if any("؀" <= ch <= "ۿ" for ch in a) else "alias")
            names.append({"text": a, "expected": i["id"], "kind": kind})
    sets = {"names": score(g, names), "noisy": score(g, noisy_variants(insts, 40, seed)),
            "unknown": score(g, [{"text": t, "expected": None, "kind": "unknown"} for t in UNKNOWN])}
    by_kind = {}
    for key in ("names", "noisy"):
        kinds = Counter(r["kind"] for r in sets[key]["rows"])
        by_kind[key] = {k: {"n": kinds[k], "correct": sum(r["kind"] == k and r["outcome"] == "correct"
                                                          for r in sets[key]["rows"])} for k in kinds}
    sets["unknown"]["false_resolutions"] = sets["unknown"]["wrong"] + sets["unknown"]["correct"]
    sweep = Counter()
    for sd in range(1, 31):  # the same kind of 40 variants under 30 other seeds: is seed 7 a lucky draw?
        r = score(g, noisy_variants(insts, 40, sd))
        sweep.update(n=r["n"], correct=r["correct"], abstain=r["abstain"], wrong=r["wrong"])
    sweep_out = {**sweep, "accuracy": round(sweep["correct"] / sweep["n"], 4),
                 "abstain_rate": round(sweep["abstain"] / sweep["n"], 4), "seeds": 30}
    return {"date": date.today().isoformat(), "seed": seed, "institutions": len(insts), "sets": sets,
            "by_kind": by_kind, "noisy_sweep_30_seeds": sweep_out}


def report(result: dict[str, Any]) -> str:
    lines = [f"institution-name resolution (graph.resolve), seed {result['seed']}, "
             f"{result['institutions']} institutions"]
    for key, s in result["sets"].items():
        if key == "unknown":
            lines.append(f"  unknown   n={s['n']}: abstained {s['abstain']}, false resolutions "
                         f"{s['false_resolutions']}")
        else:
            lines.append(f"  {key:<9} n={s['n']}: accuracy {s['accuracy']:.1%}, abstain {s['abstain_rate']:.1%}, "
                         f"wrong {s['wrong_rate']:.1%} (ambiguous {s['ambiguous']})")
    for key in ("names", "noisy"):
        lines.append(f"  {key} by kind: " + ", ".join(f"{k} {v['correct']}/{v['n']}"
                                                       for k, v in sorted(result["by_kind"][key].items())))
    w = result["noisy_sweep_30_seeds"]
    lines.append(f"  noisy x 30 other seeds ({w['n']} variants): accuracy {w['accuracy']:.1%}, abstain "
                 f"{w['abstain_rate']:.1%}, wrong {w['wrong']}")
    bad = [r for key in ("names", "noisy") for r in result["sets"][key]["rows"] if r["outcome"] != "correct"]
    for r in bad[:15]:
        lines.append(f"    {r['outcome']:<8} {r['text']!r} -> {r['got']} (expected {r['expected']}): {r['why'][:90]}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m eduverify.kg_eval")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--history", action="store_true", help="save to evals/history/")
    ap.add_argument("--min-accuracy", type=float, default=0.0)
    ap.add_argument("--max-wrong", type=int, default=None)
    a = ap.parse_args(argv)
    result = run(a.seed)
    print(report(result))
    if a.history:
        out = ROOT / "evals" / "history" / f"{result['date']}-institution-resolution-graph.json"
        slim = {**result, "sets": {k: {kk: vv for kk, vv in v.items() if kk != "rows"} | (
            {"rows": [r for r in v["rows"] if k == "noisy" or r["outcome"] != "correct"]}) for k, v in
            result["sets"].items()}}
        out.write_text(json.dumps(slim, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print("saved", out)
    ok = result["sets"]["names"]["accuracy"] >= a.min_accuracy and result["sets"]["noisy"]["accuracy"] >= a.min_accuracy
    wrong = result["sets"]["names"]["wrong"] + result["sets"]["noisy"]["wrong"] + result["sets"]["unknown"][
        "false_resolutions"]
    if a.max_wrong is not None and wrong > a.max_wrong:
        ok = False
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
