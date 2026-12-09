"""Eval runner: full pipeline (spec agent -> auto-approve -> SQL agent -> guardrail) vs gold answers.

    PYTHONPATH=. .venv/bin/python evals/run.py                  # all items, 3 trials each
    PYTHONPATH=. .venv/bin/python evals/run.py --ids q01 a01 -k 1
    PYTHONPATH=. .venv/bin/python evals/run.py --show-gold      # print gold results only (no LLM calls)

Scoring (deterministic, no LLM judge):
  answer items   spec status 'ready', SQL succeeds, same group keys as gold, and per group:
                 rate_pct within RATE_TOL points and denominator within DENOM_TOL (relative).
                 Groups masked (<11) on either side are not compared.
  refusal items  spec status in {expect} + also_accept. Nothing is executed for these.
pass@1 = mean pass rate over all trials; pass^k = share of items that pass in all k trials.
Results go to evals/results/<timestamp>.json.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()
# Library items run against a fixed library file, never the live one.
os.environ["LIBRARY_PATH"] = str(Path(__file__).parent / "library_fixture.json")
os.environ.pop("LIBRARY_GCS_URI", None)

from app import db, observability  # noqa: E402
from app.agents.spec_agent import run_spec_agent, validate_spec  # noqa: E402
from app.agents.sql_agent import REQUIRED_COLUMNS, _schema_for_guard, run_sql_agent  # noqa: E402
from app.guardrails.sql_guard import postprocess, validate  # noqa: E402

HERE = Path(__file__).parent
RATE_TOL = 1.0      # percentage points
DENOM_TOL = 0.02    # 2% relative
NO_GROUP = "__no_group__"


def load_items(ids: list[str] | None, tiers: list[str] | None) -> list[dict]:
    items = [json.loads(line) for line in (HERE / "gold.jsonl").read_text().splitlines() if line.strip()]
    if ids:
        items = [i for i in items if i["id"] in ids]
    if tiers:
        items = [i for i in items if i["tier"] in tiers]
    return items


def _norm_key(v) -> str:
    if v is None:
        return NO_GROUP
    s = str(v).strip().lower()
    return NO_GROUP if s.startswith("no ") or s in {"unknown", "none", "null", ""} else s


def to_table(columns: list[str], rows: list[list]) -> dict[str, dict]:
    """{group_key: {denominator, numerator, rate_pct}}; a single row for ungrouped results."""
    group_cols = [c for c in columns if c not in REQUIRED_COLUMNS]
    out = {}
    for r in rows:
        rec = dict(zip(columns, r))
        key = _norm_key(rec[group_cols[0]]) if group_cols else "all"
        out[key] = {k: rec.get(k) for k in REQUIRED_COLUMNS}
    return out


def gold_result(item: dict) -> dict:
    sql = (HERE / "gold_sql" / item["gold_sql"]).read_text()
    guard = validate(sql, _schema_for_guard())
    if not guard.ok:
        raise RuntimeError(f"{item['id']}: gold SQL fails the guardrail: {guard.hint()}")
    res = db.run_query(guard.sql)
    g = postprocess(res.columns, res.rows, guard)
    return {"columns": g.columns, "rows": g.rows, "table": to_table(g.columns, g.rows)}


def compare(gold: dict, got: dict) -> tuple[bool, str]:
    if set(gold) != set(got):
        # an empty no-payer bucket may legitimately exist on one side only if it is masked/tiny
        extra = {k for k in set(gold) ^ set(got) if k != NO_GROUP}
        if extra:
            return False, f"group keys differ: gold={sorted(gold)} got={sorted(got)}"
    diffs = []
    for k in gold.keys() & got.keys():
        g, a = gold[k], got[k]
        if g["rate_pct"] is None or a["rate_pct"] is None:
            continue  # masked on one side
        gd, ad = g["denominator"], a["denominator"]
        if gd and abs((ad or 0) - gd) / gd > DENOM_TOL:
            diffs.append(f"{k}: denominator {ad} vs gold {gd}")
        if abs(float(a["rate_pct"]) - float(g["rate_pct"])) > RATE_TOL:
            diffs.append(f"{k}: rate {a['rate_pct']} vs gold {g['rate_pct']}")
    return (not diffs), "; ".join(diffs)


async def run_trial(item: dict, trial: int, gold: dict | None, sem: asyncio.Semaphore, run_id: str,
                    label: str) -> dict:
    async with sem:
        with observability.step(f"eval {item['id']}", input=item["question"], session_id=run_id,
                                tags=["eval", item["tier"]] + ([label] if label else []),
                                metadata={"item": item["id"], "trial": trial}) as obs:
            rec = await _trial(item, trial, gold)
            if obs:
                obs.update(output={"pass": rec["pass"], "reason": rec["reason"], "status": rec.get("status")})
        return rec


async def _trial(item: dict, trial: int, gold: dict | None) -> dict:
    rec = {"id": item["id"], "tier": item["tier"], "trial": trial, "pass": False, "reason": ""}
    t0 = time.perf_counter()
    try:
        spec, run, usage = await run_spec_agent(item["question"])
    except Exception as e:  # noqa: BLE001
        rec.update(reason=f"spec agent error: {type(e).__name__}: {e}"[:300],
                   ms=round((time.perf_counter() - t0) * 1000))
        return rec
    rec.update(status=spec.status, grouping=spec.grouping, spec_message=spec.message,
               codes={c.concept: c.codes for c in spec.codes_used}, spec_usage=usage,
               spec_ms=round((time.perf_counter() - t0) * 1000))
    accept = {item["expect"], *item.get("also_accept", [])}

    if item["expect"] != "answer":
        rec["pass"] = spec.status in accept
        rec["reason"] = "" if rec["pass"] else f"status {spec.status}, expected one of {sorted(accept)}"
    elif spec.status != "ready":
        rec["pass"] = spec.status in accept
        rec["reason"] = "" if rec["pass"] else f"status {spec.status}: {spec.message[:200]}"
    elif item.get("expect_library_id") and spec.library_metric_id != item["expect_library_id"]:
        rec["reason"] = f"library_metric_id {spec.library_metric_id!r}, expected {item['expect_library_id']!r}"
    elif problems := validate_spec(spec):
        rec["reason"] = "spec invalid: " + "; ".join(problems)
    else:
        t1 = time.perf_counter()
        try:
            r = await run_sql_agent(spec)
        except Exception as e:  # noqa: BLE001
            r = None
            rec["reason"] = f"sql agent error: {type(e).__name__}: {e}"[:300]
        if r is not None:
            rec.update(sql=r.sql, attempts=[a.outcome for a in r.attempts], sql_usage=r.usage,
                       sql_ms=round((time.perf_counter() - t1) * 1000))
            if not r.ok:
                rec["reason"] = r.error[:300]
            else:
                got = to_table(r.result.columns, r.result.rows)
                rec["result"] = got
                rec["pass"], rec["reason"] = compare(gold["table"], got)
    rec["ms"] = round((time.perf_counter() - t0) * 1000)
    mark = "PASS" if rec["pass"] else "FAIL"
    print(f"  {item['id']} t{trial} {mark} {rec['ms']/1000:.0f}s {rec['reason'][:150]}", flush=True)
    return rec


def summarize(items: list[dict], trials: list[dict], k: int) -> dict:
    by_item = defaultdict(list)
    for t in trials:
        by_item[t["id"]].append(t["pass"])
    tiers = defaultdict(lambda: {"items": 0, "trials": 0, "passed": 0, "all_k": 0})
    for it in items:
        res = by_item[it["id"]]
        s = tiers[it["tier"]]
        s["items"] += 1
        s["trials"] += len(res)
        s["passed"] += sum(res)
        s["all_k"] += int(len(res) == k and all(res))
    tot_trials = sum(s["trials"] for s in tiers.values())
    tot_pass = sum(s["passed"] for s in tiers.values())
    tot_allk = sum(s["all_k"] for s in tiers.values())
    tok = defaultdict(int)
    for t in trials:
        for part in ("spec_usage", "sql_usage"):
            for key in ("requests", "input_tokens", "output_tokens"):
                tok[key] += (t.get(part) or {}).get(key, 0)
    lat = sorted(t["ms"] for t in trials if "ms" in t)
    return {
        "pass@1": round(tot_pass / tot_trials, 3) if tot_trials else None,
        f"pass^{k}": round(tot_allk / len(items), 3) if items else None,
        "by_tier": {t: {"pass@1": round(s["passed"] / s["trials"], 3) if s["trials"] else None,
                        f"pass^{k}": round(s["all_k"] / s["items"], 3)} for t, s in tiers.items()},
        "per_item": {i: f"{sum(v)}/{len(v)}" for i, v in by_item.items()},
        "tokens": dict(tok),
        "latency_s": {"p50": round(lat[len(lat) // 2] / 1000, 1), "max": round(lat[-1] / 1000, 1)} if lat else {},
    }


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ids", nargs="*")
    ap.add_argument("--tiers", nargs="*")
    ap.add_argument("-k", "--trials", type=int, default=3)
    ap.add_argument("-c", "--concurrency", type=int, default=6)
    ap.add_argument("--label", default="", help="short note saved with the results, e.g. 'baseline'")
    ap.add_argument("--show-gold", action="store_true")
    args = ap.parse_args()

    items = load_items(args.ids, args.tiers)
    golds = {i["id"]: gold_result(i) for i in items if i["expect"] == "answer"}
    if args.show_gold:
        for iid, g in golds.items():
            print(f"{iid}: {g['columns']}")
            for r in g["rows"]:
                print("   ", r)
        return

    print(f"{len(items)} items x {args.trials} trials, concurrency {args.concurrency}")
    observability.init_tracing()
    run_id = f"eval-{datetime.now():%Y%m%d-%H%M%S}"
    sem = asyncio.Semaphore(args.concurrency)
    t0 = time.perf_counter()
    trials = await asyncio.gather(*[run_trial(i, t, golds.get(i["id"]), sem, run_id, args.label)
                                    for t in range(1, args.trials + 1) for i in items])
    observability.flush()
    summary = summarize(items, trials, args.trials)
    summary["wall_s"] = round(time.perf_counter() - t0)

    out = {"timestamp": datetime.now().isoformat(timespec="seconds"), "label": args.label,
           "k": args.trials, "rate_tol": RATE_TOL, "denom_tol": DENOM_TOL,
           "items": [i["id"] for i in items], "summary": summary, "trials": trials}
    path = HERE / "results" / f"{datetime.now():%Y%m%d-%H%M%S}.json"
    path.write_text(json.dumps(out, indent=1, default=str))
    print(json.dumps({k: v for k, v in summary.items() if k != "per_item"}, indent=1))
    print("per item:", summary["per_item"])
    print("saved", path.relative_to(HERE.parent))


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
