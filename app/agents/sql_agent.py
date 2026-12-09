"""SQL agent (Text2SQL): APPROVED MetricSpec -> one DuckDB query -> guardrail -> execute.

The agent never sees the analyst's original question, only the approved spec, so it cannot drift
from what the analyst signed off. The retry loop is code, not the model:

    draft SQL -> sql_guard.validate -> db.run_query -> sql_guard.postprocess
         ^               | violation / DB error (+ fix-it hint)
         +---------------+  at most SQL_MAX_RETRIES more attempts, then fail cleanly
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from functools import lru_cache

import duckdb
from agents import Agent, Runner
from agents.model_settings import Reasoning
from pydantic import BaseModel, Field

from app import config, db, observability
from app.guardrails.sql_guard import GuardedResult, load_schema, postprocess, validate
from app.models import MetricSpec
from app.tools.schema import get_schema

REQUIRED_COLUMNS = {"denominator", "numerator", "rate_pct"}


class SQLDraft(BaseModel):
    sql: str = Field(description="One DuckDB SELECT statement (CTEs allowed). No semicolon, no comments needed.")
    notes: str = Field(description="One or two sentences on how the SQL implements the spec.")


INSTRUCTIONS = """\
You write one DuckDB SQL query that implements an APPROVED metric specification exactly.
Do not change the definition: use exactly the codes, dates, thresholds and grouping in the spec.

Output columns, in this order:
  - grouping "none": denominator, numerator, rate_pct
  - otherwise: <grouping name> (e.g. payer, gender, age_band), denominator, numerator, rate_pct
  denominator = COUNT(*) of denominator patients in the group, numerator = COUNT(n.patient),
  rate_pct = ROUND(100.0 * numerator / NULLIF(denominator, 0), 1). ORDER BY the group column.

Pattern (adapt it; keep the CTE names):
WITH
denom AS (                                   -- one row per eligible patient
  SELECT p.id AS patient
  FROM patients p
  WHERE (p.deathdate IS NULL OR p.deathdate >= DATE '<period_end>')        -- if alive_at_period_end
    AND date_sub('year', p.birthdate, DATE '<period_end>') BETWEEN <age_min> AND <age_max>  -- if ages set (completed years)
    AND EXISTS (SELECT 1 FROM conditions c WHERE c.patient = p.id
                AND c.code IN ('<codes>')
                AND c.start < DATE '<period_end>'
                AND (c.stop IS NULL OR c.stop >= DATE '<period_start>'))   -- timing active_in_period
    AND EXISTS (SELECT 1 FROM encounters e WHERE e.patient = p.id
                AND e.start >= DATE '<period_start>' AND e.start < DATE '<period_end>')  -- if require_encounter_in_period
    AND NOT EXISTS (...)                                                   -- one per exclusion
),
last_<concept> AS (                          -- only for timing most_recent_in_period
  SELECT o.patient, o.value_num
  FROM observations o
  WHERE o.code IN ('<codes>') AND o.date >= DATE '<period_start>' AND o.date < DATE '<period_end>'
  QUALIFY row_number() OVER (PARTITION BY o.patient ORDER BY o.date DESC) = 1
),
num AS (                                     -- denominator patients meeting the numerator
  SELECT d.patient FROM denom d
  WHERE EXISTS (SELECT 1 FROM observations o WHERE o.patient = d.patient
                AND o.code IN ('<codes>')
                AND o.date >= DATE '<period_start>' AND o.date < DATE '<period_end>')   -- during_period
    AND EXISTS (SELECT 1 FROM last_<concept> l WHERE l.patient = d.patient AND l.value_num > 9)  -- threshold
  -- numerator_match "all": AND the criteria; "any": OR them (wrap the ORs in parentheses)
),
grp AS (                                     -- only if grouping is payer
  SELECT e.patient, py.name AS payer
  FROM encounters e JOIN payers py ON py.id = e.payer
  WHERE e.start >= DATE '<period_start>' AND e.start < DATE '<period_end>'
  QUALIFY row_number() OVER (PARTITION BY e.patient ORDER BY e.start DESC) = 1
)
SELECT COALESCE(g.payer, 'No encounter in period') AS payer,
       COUNT(*) AS denominator, COUNT(n.patient) AS numerator,
       ROUND(100.0 * COUNT(n.patient) / NULLIF(COUNT(*), 0), 1) AS rate_pct
FROM denom d LEFT JOIN num n ON n.patient = d.patient LEFT JOIN grp g ON g.patient = d.patient
GROUP BY 1 ORDER BY 1

Timing rules:
- active_in_period (conditions, medications): start < period_end AND (stop IS NULL OR stop >= period_start)
- during_period: event date/start >= period_start AND < period_end
- most_recent_in_period: the latest value in the period (last_<concept> CTE) meets value_filter
- ever_before_end: event date/start < period_end
Date columns: conditions.start/stop are DATE; encounters.start, observations.date,
immunizations.date, medications.start/stop, procedures.start are TIMESTAMPTZ. Compare to DATE literals.
Groupings: gender/race/ethnicity/county -> join patients; age_band -> CASE on date_sub('year', p.birthdate, DATE '<period_end>') with
bands '0-17', '18-44', '45-64', '65+'.

Privacy rules (a guardrail enforces them; violating them wastes a retry):
- Output only the group column and aggregates. Never output patient ids, names, birthdates or zips.
- Names and addresses are not accessible at all.
"""


@lru_cache(maxsize=1)
def _schema_for_guard() -> dict:
    return load_schema(db.connect())


def build_agent() -> Agent:
    return Agent(
        name="SQL agent",
        instructions=INSTRUCTIONS,
        model=config.model(config.SQL_MODEL),
        model_settings=config.settings(reasoning=Reasoning(effort=config.SQL_REASONING_EFFORT)),
        output_type=SQLDraft,
    )


@dataclass
class Attempt:
    sql: str
    outcome: str            # ok | guard_blocked | db_error | timeout | wrong_columns | result_withheld
    detail: str = ""
    elapsed_ms: float = 0


@dataclass
class SQLRun:
    ok: bool
    sql: str | None = None
    notes: str = ""
    result: GuardedResult | None = None
    attempts: list[Attempt] = field(default_factory=list)
    usage: dict = field(default_factory=dict)
    error: str = ""
    trace: list[dict] = field(default_factory=list)

    def log(self, agent: str, name: str, gist: str, detail, ms: float, status: str = "ok", args: dict | None = None):
        self.trace.append({"agent": agent, "name": name, "args": args or {}, "gist": gist, "detail": detail,
                           "ms": round(ms), "status": status})


def _prompt(spec: MetricSpec) -> str:
    compact = spec.model_dump(exclude={"status", "message", "assumptions", "library_metric_id"})
    tables = {t: list(v["columns"]) for t, v in get_schema()["tables"].items()}
    return ("Approved metric spec:\n" + json.dumps(compact, indent=1) +
            "\n\nTables and columns:\n" + json.dumps(tables))


async def run_sql_agent(spec: MetricSpec) -> SQLRun:
    agent = build_agent()
    schema = _schema_for_guard()
    out = SQLRun(ok=False)
    input_items: list | str = _prompt(spec)
    totals = {"requests": 0, "input_tokens": 0, "output_tokens": 0}

    for attempt_no in range(config.SQL_MAX_RETRIES + 1):
        n = attempt_no + 1
        t_llm = time.perf_counter()
        result = await Runner.run(agent, input_items, max_turns=2)
        u = result.context_wrapper.usage
        totals["requests"] += u.requests
        totals["input_tokens"] += u.input_tokens
        totals["output_tokens"] += u.output_tokens
        draft: SQLDraft = result.final_output
        out.notes = draft.notes
        out.log("SQL agent", f"draft {n}" if n == 1 else f"draft {n} (retry)",
                f"{len(draft.sql.splitlines()) or 1}-line query · {u.input_tokens:,} in / {u.output_tokens:,} out tokens",
                {"sql": draft.sql, "notes": draft.notes}, (time.perf_counter() - t_llm) * 1000,
                args={"model": config.SQL_MODEL, "input": "approved spec only"})

        feedback = None
        t_g = time.perf_counter()
        guard = validate(draft.sql, schema)
        observability.guard_event(draft.sql, guard.ok, "passed" if guard.ok else guard.hint())
        g_ms = (time.perf_counter() - t_g) * 1000
        if not guard.ok:
            rules = ", ".join(sorted({v.rule for v in guard.violations}))
            out.log("guardrail", "sqlglot checks", f"blocked: {rules}", guard.hint(), g_ms, status="bad")
            out.attempts.append(Attempt(draft.sql, "guard_blocked", guard.hint()))
            feedback = "The guardrail blocked your SQL:\n" + guard.hint()
        else:
            out.log("guardrail", "sqlglot checks", "passed: one SELECT, allowed tables, no names, aggregates only, LIMIT set",
                    guard.sql, g_ms)
            t0 = time.perf_counter()
            try:
                res = db.run_query(guard.sql)
            except db.QueryTimeout as e:
                out.log("DuckDB", "read-only query", "timed out and was cancelled", str(e), (time.perf_counter() - t0) * 1000, status="bad")
                out.attempts.append(Attempt(guard.sql, "timeout", str(e)))
                feedback = f"{e} Simplify: use EXISTS and the CTE pattern, avoid cross joins."
            except duckdb.Error as e:
                out.log("DuckDB", "read-only query", f"error: {str(e)[:90]}", str(e)[:500], (time.perf_counter() - t0) * 1000, status="bad")
                out.attempts.append(Attempt(guard.sql, "db_error", str(e)[:500]))
                feedback = f"DuckDB error: {str(e)[:500]}"
            else:
                elapsed = (time.perf_counter() - t0) * 1000
                out.log("DuckDB", "read-only query", f"{len(res.rows)} row{'s' if len(res.rows) != 1 else ''} · columns {', '.join(res.columns)}",
                        {"columns": res.columns, "rows": len(res.rows)}, elapsed)
                missing = REQUIRED_COLUMNS - set(res.columns)
                if missing:
                    out.log("code check", "output columns", f"missing {sorted(missing)}", res.columns, 0, status="bad")
                    out.attempts.append(Attempt(guard.sql, "wrong_columns", f"missing {sorted(missing)}", elapsed))
                    feedback = (f"Output columns were {res.columns}; required: group column (if any), "
                                "denominator, numerator, rate_pct.")
                else:
                    gres = postprocess(res.columns, res.rows, guard)
                    if gres.blocked:
                        out.log("privacy mask", "identifier check", "result withheld: looked like patient ids", gres.message, 0, status="bad")
                        out.attempts.append(Attempt(guard.sql, "result_withheld", gres.message, elapsed))
                        feedback = gres.message + " Output only the group column and aggregates."
                    else:
                        m = gres.masked_rows
                        out.log("privacy mask", "small-cell rule (<11)",
                                f"{m} of {len(gres.rows)} group{'s' if len(gres.rows) != 1 else ''} hidden" if m else "nothing to hide: every group has 11+ patients",
                                gres.message or "no groups masked", 0)
                        out.attempts.append(Attempt(guard.sql, "ok", gres.message, elapsed))
                        out.ok, out.sql, out.result = True, guard.sql, gres
                        break
        if attempt_no < config.SQL_MAX_RETRIES:
            input_items = result.to_input_list() + [{"role": "user", "content": feedback +
                                                     "\nReturn a corrected query."}]

    if not out.ok:
        out.error = (f"Could not produce a safe, working query after {len(out.attempts)} attempts. "
                     f"Last problem: {out.attempts[-1].detail[:300] if out.attempts else 'none'}")
    out.usage = totals
    return out
