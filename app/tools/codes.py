"""Named entity matching: clinical term -> codes that exist in this dataset.

1. exact alias match (hand-curated aliases in data/code_map.json, every code verified against the data)
2. fuzzy match over the descriptions of all 1,342 codes present in the data (rapidfuzz)

Candidates carry n_patients so the agent can tell a common code from a rare one.
"""

from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path

from rapidfuzz import fuzz, process

CODE_MAP = Path(__file__).resolve().parents[2] / "data" / "code_map.json"
FUZZY_LIMIT = 8
FUZZY_CUTOFF = 60


@lru_cache(maxsize=1)
def _load() -> dict:
    data = json.loads(CODE_MAP.read_text())
    data["_by_code"] = {(c["table"], c["code"]): c for c in data["codes"]}
    # strip trailing "(disorder)" etc. so they don't dilute fuzzy scores
    data["_choices"] = [re.sub(r"\s*\((disorder|finding|procedure|situation)\)\s*$", "", c["description"]).lower()
                        for c in data["codes"]]
    return data


STOPWORDS = {"the", "and", "with", "for", "test", "tests", "of", "in", "on", "to", "a", "an", "by", "patients",
             "patient", "level", "levels", "rate", "count", "number"}


def _norm(term: str) -> str:
    return re.sub(r"\s+", " ", term.strip().lower())


def _words(text: str) -> list[str]:
    return [w for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) >= 3 and w not in STOPWORDS]


def _shares_word(query_words: list[str], choice: str) -> bool:
    """Guard against fuzzy noise ('A1c' ~ 'Acute', 'flu shot' ~ 'Gunshot'): require a real word overlap."""
    cw = _words(choice)
    return any(c == q or c.startswith(q) or (len(q) >= 5 and (q in c or fuzz.ratio(q, c) >= 85))
               for q in query_words for c in cw)


def lookup_codes(term: str, table: str | None = None) -> dict:
    """Return {"term", "alias_match": {...} | None, "candidates": [...]} for a clinical term."""
    data = _load()
    t = _norm(term)
    alias = data["aliases"].get(t)
    if alias is None:  # longest alias contained as a whole phrase, e.g. "hemoglobin a1c test"
        inside = [a for a in data["aliases"] if re.search(rf"\b{re.escape(a)}\b", t)]
        if inside:
            alias = data["aliases"][max(inside, key=len)]
    alias_out = None
    if alias and (table is None or alias["table"] == table):
        alias_out = {
            "concept": alias["concept"], "table": alias["table"], "system": alias["system"],
            "codes": [{"code": c, "description": data["_by_code"][(alias["table"], c)]["description"],
                       "n_patients": data["_by_code"][(alias["table"], c)]["n_patients"]} for c in alias["codes"]],
            "note": alias["note"],
        }

    idx = [i for i, c in enumerate(data["codes"]) if table is None or c["table"] == table]
    choices = {i: data["_choices"][i] for i in idx}
    qw = _words(t)
    choices = {i: ch for i, ch in choices.items() if _shares_word(qw, ch)}
    hits = process.extract(t, choices, scorer=fuzz.WRatio, limit=FUZZY_LIMIT, score_cutoff=FUZZY_CUTOFF)
    candidates = []
    alias_codes = {c["code"] for c in (alias_out or {}).get("codes", [])}
    for _, score, i in hits:
        c = data["codes"][i]
        if c["code"] in alias_codes:
            continue
        candidates.append({"code": c["code"], "description": c["description"], "table": c["table"],
                           "system": c["system"], "n_patients": c["n_patients"], "score": round(score)})
    return {"term": term, "alias_match": alias_out, "candidates": candidates}


def describe_codes(table: str, codes: list[str]) -> list[dict]:
    """Validate codes against the data. Unknown codes come back with found=False."""
    data = _load()
    out = []
    for code in codes:
        c = data["_by_code"].get((table, code))
        out.append({"code": code, "found": c is not None,
                    "description": c["description"] if c else None,
                    "n_patients": c["n_patients"] if c else 0})
    return out
