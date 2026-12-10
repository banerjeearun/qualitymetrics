"""HTTP API. Stateless: the browser holds the spec between steps, so any Cloud Run instance can serve.

Human-in-the-loop approval:
  POST /api/spec  question (+ optional edit feedback on a previous spec) -> MetricSpec. No DB access.
  POST /api/run   the analyst-APPROVED spec -> re-validated in code -> SQL agent -> guardrail -> result.
Nothing touches the database until /api/run is called with approved=true.

Metric library (memory across sessions):
  GET  /api/library            saved metrics (newest first)
  POST /api/library            save an approved spec + its guardrail-approved SQL (re-checked, re-run)
  POST /api/library/{id}/run   re-run a saved metric's SQL through the guardrail (no LLM)
  /api/run fast path: if the approved spec has the same definition as the saved metric it came from,
  the saved SQL is reused and the SQL agent is skipped.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import time

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel

import duckdb

from app import db, observability
from app.agents.spec_agent import run_spec_agent, validate_spec
from app.agents.sql_agent import REQUIRED_COLUMNS, _schema_for_guard, run_sql_agent
from app.guardrails.sql_guard import postprocess, validate
from app.models import MetricSpec
from app.tools import library
from app.tools.chart import build_chart

log = logging.getLogger("qualitymetrics")
router = APIRouter(prefix="/api")


def require_key(x_demo_key: str | None = Header(default=None)) -> None:
    expected = os.getenv("DEMO_KEY")
    if expected and not (x_demo_key and secrets.compare_digest(x_demo_key, expected)):
        raise HTTPException(401, "Missing or wrong demo key.")


def event(event_name: str, **fields) -> None:
    """One JSON log line per pipeline event (Cloud Logging picks these up)."""
    log.info(json.dumps({"event": event_name, **fields}, default=str))


class SpecRequest(BaseModel):
    question: str
    feedback: str | None = None
    previous_spec: MetricSpec | None = None
    session_id: str | None = None   # one id per question in the UI: links spec, edits and run in Langfuse


class RunRequest(BaseModel):
    question: str
    spec: MetricSpec
    approved: bool
    edited: bool = False
    session_id: str | None = None


@router.get("/health")
def health() -> dict:
    return {"ok": True}


@router.post("/spec", dependencies=[Depends(require_key)])
async def make_spec(req: SpecRequest) -> dict:
    if not req.question.strip():
        raise HTTPException(400, "Empty question.")
    feedback = req.feedback
    if req.previous_spec is not None and feedback:
        feedback = f"{feedback}\nPrevious spec: {req.previous_spec.model_dump_json()}"
    t0 = time.perf_counter()
    try:
        with observability.step("spec_edit" if req.feedback else "spec", input=req.question,
                                session_id=req.session_id, tags=["api"]) as obs:
            spec, run, usage = await run_spec_agent(req.question[:2000], feedback)
            problems = validate_spec(spec)
            if obs:
                obs.update(output=spec.model_dump(), metadata={"status": spec.status})
            observability.score("spec_status", spec.status, data_type="CATEGORICAL")
            observability.score("spec_valid", float(not problems), data_type="BOOLEAN",
                                comment="; ".join(problems) or None)
            observability.score("reuses_library", float(bool(spec.library_metric_id)), data_type="BOOLEAN")
    except Exception as e:  # model/provider failure: tell the user, don't 500 silently
        event("spec_error", error=f"{type(e).__name__}: {e}")
        raise HTTPException(502, f"The spec agent failed: {type(e).__name__}. Please try again.")
    elapsed = round((time.perf_counter() - t0) * 1000)
    event("spec", status=spec.status, edit=bool(req.feedback), ms=elapsed, **usage)
    return {"spec": spec.model_dump(), "problems": problems, "usage": usage, "elapsed_ms": elapsed, "trace": run.calls,
            "lookups": [{"term": l["term"], "alias": (l["alias_match"] or {}).get("concept")} for l in run.lookups]}


@router.post("/run", dependencies=[Depends(require_key)])
async def run_metric(req: RunRequest) -> dict:
    spec = req.spec
    if not req.approved:
        event("rejected", name=spec.name)
        with observability.step("rejected", input={"name": spec.name}, session_id=req.session_id, tags=["api"]):
            observability.score("human_decision", "rejected", data_type="CATEGORICAL")
        if req.session_id:
            observability.score("human_decision", "rejected", data_type="CATEGORICAL", session_id=req.session_id)
        return {"ok": False, "error": "Spec was not approved; nothing was run."}
    if spec.status != "ready":
        raise HTTPException(400, f"Spec status is '{spec.status}', not 'ready'.")
    problems = validate_spec(spec)  # the browser could send anything: re-check before touching data
    if problems:
        raise HTTPException(400, "Spec failed validation: " + "; ".join(problems))
    event("approved", name=spec.name, edited=req.edited)
    decision = "approved_after_edit" if req.edited else "approved"
    if req.session_id:
        observability.score("human_decision", decision, data_type="CATEGORICAL", session_id=req.session_id)

    saved = library.get(spec.library_metric_id) if spec.library_metric_id else None
    if saved and definition_key(saved["spec"]) == definition_key(spec.model_dump()):
        with observability.step("run_saved", input={"library_metric_id": saved["id"]},
                                session_id=req.session_id, tags=["api", "library"]):
            out = execute_sql(saved["sql"], spec.name, spec.grouping)
            _score_result(out.get("ok"), 0, 0, out.get("masked_rows", 0), len(out.get("rows") or []), reused=True,
                          decision=decision)
        out["reused"] = saved["id"]
        out["notes"] = f"Same definition as library metric '{saved['name']}' (v{saved['version']}): reused its approved SQL, no SQL agent call."
        event("run_saved", id=saved["id"], ok=out["ok"], ms=out.get("elapsed_ms"))
        return out

    t0 = time.perf_counter()
    try:
        with observability.step("run", input=spec.model_dump(), session_id=req.session_id,
                                tags=["api", "edited" if req.edited else "approved"]) as obs:
            r = await run_sql_agent(spec)
            if obs:
                obs.update(output={"ok": r.ok, "sql": r.sql, "attempts": [a.outcome for a in r.attempts],
                                   "rows": r.result.rows if r.ok else None, "error": r.error or None})
            _score_result(r.ok, len(r.attempts), sum(a.outcome == "guard_blocked" for a in r.attempts),
                          r.result.masked_rows if r.ok else 0, len(r.result.rows) if r.ok else 0, reused=False,
                          decision=decision)
    except Exception as e:
        event("sql_error", error=f"{type(e).__name__}: {e}")
        raise HTTPException(502, f"The SQL agent failed: {type(e).__name__}. Please try again.")
    elapsed = round((time.perf_counter() - t0) * 1000)
    attempts = [{"outcome": a.outcome, "detail": a.detail, "sql": a.sql, "ms": round(a.elapsed_ms)} for a in r.attempts]
    event("sql", ok=r.ok, attempts=[a["outcome"] for a in attempts], ms=elapsed, **r.usage)
    if not r.ok:
        return {"ok": False, "error": r.error, "attempts": attempts, "usage": r.usage, "elapsed_ms": elapsed,
                "trace": r.trace}

    group_col = None if spec.grouping == "none" else spec.grouping
    if group_col and group_col not in r.result.columns:
        group_col = r.result.columns[0]
    return {
        "ok": True,
        "sql": r.sql,
        "notes": r.notes,
        "columns": r.result.columns,
        "rows": r.result.rows,
        "masked_rows": r.result.masked_rows,
        "message": r.result.message,
        "chart": build_chart(r.result, group_col, spec.name),
        "attempts": attempts,
        "usage": r.usage,
        "elapsed_ms": elapsed,
        "trace": r.trace,
    }


# ---------- shared helpers ----------

def _score_result(ok: bool, attempts: int, guard_blocks: int, masked: int, groups: int, *, reused: bool,
                  decision: str) -> None:
    """Online evals on one run trace (deterministic, no LLM judge)."""
    observability.score("human_decision", decision, data_type="CATEGORICAL")
    observability.score("result_ok", float(bool(ok)), data_type="BOOLEAN")
    observability.score("reused_saved_sql", float(reused), data_type="BOOLEAN")
    observability.score("sql_attempts", attempts, data_type="NUMERIC")
    observability.score("guard_blocks", guard_blocks, data_type="NUMERIC")
    if ok and groups:
        observability.score("masked_share", round(masked / groups, 3), data_type="NUMERIC",
                            comment=f"{masked} of {groups} groups hidden (<11)")

def _crit_key(c: dict) -> tuple:
    vf = c.get("value_filter") or {}
    return (c["concept"], c["timing"], vf.get("op"), vf.get("value"))


def definition_key(spec: dict) -> tuple:
    """Everything that changes the number; ignores prose (name, messages, descriptions, assumptions)."""
    return (
        spec.get("age_min"), spec.get("age_max"), spec.get("alive_at_period_end"),
        spec.get("require_encounter_in_period"), spec.get("numerator_match"),
        spec.get("period_start"), spec.get("period_end"), spec.get("grouping"),
        tuple(sorted(_crit_key(c) for c in spec.get("denominator", []))),
        tuple(sorted(_crit_key(c) for c in spec.get("numerator", []))),
        tuple(sorted(_crit_key(c) for c in spec.get("exclusions", []))),
        tuple(sorted((cs["concept"], cs["table"], tuple(sorted(cs["codes"]))) for cs in spec.get("codes_used", []))),
    )


def execute_sql(sql: str, title: str, grouping: str) -> dict:
    """Run stored SQL through the same guardrail + small-cell masking as agent SQL. No LLM."""
    t0 = time.perf_counter()
    trace = [{"agent": "library", "name": "load saved SQL", "args": {}, "gist": "approved earlier · no model call",
              "detail": sql, "ms": 0, "status": "ok"}]
    guard = validate(sql, _schema_for_guard())
    g_ms = round((time.perf_counter() - t0) * 1000)
    if not guard.ok:
        trace.append({"agent": "guardrail", "name": "sqlglot checks", "args": {}, "gist": "blocked", "detail": guard.hint(),
                      "ms": g_ms, "status": "bad"})
        return {"ok": False, "error": "Saved SQL failed the guardrail: " + guard.hint(), "attempts": [], "trace": trace}
    trace.append({"agent": "guardrail", "name": "sqlglot checks", "args": {}, "gist": "passed (re-checked on every run)",
                  "detail": guard.sql, "ms": g_ms, "status": "ok"})
    t1 = time.perf_counter()
    try:
        res = db.run_query(guard.sql)
    except (db.QueryTimeout, duckdb.Error) as e:
        return {"ok": False, "error": f"Saved SQL failed to run: {str(e)[:300]}", "attempts": [], "trace": trace}
    trace.append({"agent": "DuckDB", "name": "read-only query", "args": {}, "gist": f"{len(res.rows)} rows",
                  "detail": {"columns": res.columns, "rows": len(res.rows)}, "ms": round((time.perf_counter() - t1) * 1000),
                  "status": "ok"})
    if REQUIRED_COLUMNS - set(res.columns):
        return {"ok": False, "error": f"Saved SQL returned columns {res.columns}.", "attempts": []}
    g = postprocess(res.columns, res.rows, guard)
    if g.blocked:
        return {"ok": False, "error": g.message, "attempts": [], "trace": trace}
    trace.append({"agent": "privacy mask", "name": "small-cell rule (<11)", "args": {},
                  "gist": f"{g.masked_rows} of {len(g.rows)} groups hidden" if g.masked_rows else "nothing to hide",
                  "detail": g.message or "no groups masked", "ms": 0, "status": "ok"})
    group_col = None if grouping == "none" else (grouping if grouping in g.columns else g.columns[0])
    elapsed = round((time.perf_counter() - t0) * 1000)
    return {"ok": True, "sql": guard.sql, "notes": "", "columns": g.columns, "rows": g.rows,
            "masked_rows": g.masked_rows, "message": g.message, "chart": build_chart(g, group_col, title),
            "attempts": [{"outcome": "ok", "detail": "saved SQL re-checked by the guardrail", "sql": guard.sql,
                          "ms": elapsed}],
            "usage": {"requests": 0, "input_tokens": 0, "output_tokens": 0}, "elapsed_ms": elapsed, "trace": trace}


# ---------- metric library ----------
class SaveRequest(BaseModel):
    name: str
    question: str
    spec: MetricSpec
    sql: str


@router.get("/library", dependencies=[Depends(require_key)])
def list_library() -> dict:
    return {"metrics": library.list_metrics()}


@router.post("/library", dependencies=[Depends(require_key)])
def save_metric(req: SaveRequest) -> dict:
    name = req.name.strip()[:120]
    if not name:
        raise HTTPException(400, "A name is required.")
    if req.spec.status != "ready" or validate_spec(req.spec):
        raise HTTPException(400, "Only a valid, approved (ready) spec can be saved.")
    out = execute_sql(req.sql, name, req.spec.grouping)  # never store SQL that the guardrail rejects
    if not out["ok"]:
        raise HTTPException(400, out["error"])
    try:
        entry = library.save(name, req.question[:2000], req.spec.model_dump(), out["sql"], out["columns"], out["rows"])
    except library.LibraryConflict as e:
        raise HTTPException(409, str(e))
    event("library_save", id=entry["id"], version=entry["version"])
    return {"id": entry["id"], "version": entry["version"], "saved_at": entry["saved_at"]}


@router.delete("/library/{metric_id}", dependencies=[Depends(require_key)])
def delete_metric(metric_id: str, x_goog_authenticated_user_email: str | None = Header(default=None)) -> dict:
    # Behind IAP, Google adds the signed-in user's email ("accounts.google.com:me@columbia.edu").
    by = (x_goog_authenticated_user_email or "").split(":")[-1] or None
    try:
        if not library.delete(metric_id, by=by):
            raise HTTPException(404, "No saved metric with that id.")
    except library.LibraryConflict as e:
        raise HTTPException(409, str(e))
    event("library_delete", id=metric_id)
    return {"deleted": metric_id}


@router.post("/library/{metric_id}/run", dependencies=[Depends(require_key)])
def run_saved(metric_id: str) -> dict:
    saved = library.get(metric_id)
    if not saved:
        raise HTTPException(404, "No saved metric with that id.")
    with observability.step("run_saved", input={"library_metric_id": metric_id}, tags=["api", "library"]):
        out = execute_sql(saved["sql"], saved["name"], saved["spec"].get("grouping", "none"))
        _score_result(out.get("ok"), 0, 0, out.get("masked_rows", 0), len(out.get("rows") or []), reused=True,
                      decision="approved_earlier")
    out.update(reused=metric_id, name=saved["name"], spec=saved["spec"], version=saved["version"],
               notes=f"Library metric '{saved['name']}' v{saved['version']}, saved {saved['saved_at']}: approved SQL re-run, no LLM call.")
    event("run_saved", id=metric_id, ok=out["ok"], ms=out.get("elapsed_ms"))
    return out
