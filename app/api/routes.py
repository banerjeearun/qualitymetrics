"""HTTP API. Stateless: the browser holds the spec between steps, so any Cloud Run instance can serve.

Human-in-the-loop approval:
  POST /api/spec  question (+ optional edit feedback on a previous spec) -> MetricSpec. No DB access.
  POST /api/run   the analyst-APPROVED spec -> re-validated in code -> SQL agent -> guardrail -> result.
Nothing touches the database until /api/run is called with approved=true.
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import time

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel

from app import observability
from app.agents.spec_agent import run_spec_agent, validate_spec
from app.agents.sql_agent import run_sql_agent
from app.models import MetricSpec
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
            if obs:
                obs.update(output=spec.model_dump(), metadata={"status": spec.status})
    except Exception as e:  # model/provider failure: tell the user, don't 500 silently
        event("spec_error", error=f"{type(e).__name__}: {e}")
        raise HTTPException(502, f"The spec agent failed: {type(e).__name__}. Please try again.")
    elapsed = round((time.perf_counter() - t0) * 1000)
    problems = validate_spec(spec)
    event("spec", status=spec.status, edit=bool(req.feedback), ms=elapsed, **usage)
    return {"spec": spec.model_dump(), "problems": problems, "usage": usage, "elapsed_ms": elapsed,
            "lookups": [{"term": l["term"], "alias": (l["alias_match"] or {}).get("concept")} for l in run.lookups]}


@router.post("/run", dependencies=[Depends(require_key)])
async def run_metric(req: RunRequest) -> dict:
    spec = req.spec
    if not req.approved:
        event("rejected", name=spec.name)
        return {"ok": False, "error": "Spec was not approved; nothing was run."}
    if spec.status != "ready":
        raise HTTPException(400, f"Spec status is '{spec.status}', not 'ready'.")
    problems = validate_spec(spec)  # the browser could send anything: re-check before touching data
    if problems:
        raise HTTPException(400, "Spec failed validation: " + "; ".join(problems))
    event("approved", name=spec.name, edited=req.edited)

    t0 = time.perf_counter()
    try:
        with observability.step("run", input=spec.model_dump(), session_id=req.session_id,
                                tags=["api", "edited" if req.edited else "approved"]) as obs:
            r = await run_sql_agent(spec)
            if obs:
                obs.update(output={"ok": r.ok, "sql": r.sql, "attempts": [a.outcome for a in r.attempts],
                                   "rows": r.result.rows if r.ok else None, "error": r.error or None})
    except Exception as e:
        event("sql_error", error=f"{type(e).__name__}: {e}")
        raise HTTPException(502, f"The SQL agent failed: {type(e).__name__}. Please try again.")
    elapsed = round((time.perf_counter() - t0) * 1000)
    attempts = [{"outcome": a.outcome, "detail": a.detail, "sql": a.sql, "ms": round(a.elapsed_ms)} for a in r.attempts]
    event("sql", ok=r.ok, attempts=[a["outcome"] for a in attempts], ms=elapsed, **r.usage)
    if not r.ok:
        return {"ok": False, "error": r.error, "attempts": attempts, "usage": r.usage, "elapsed_ms": elapsed}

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
    }
