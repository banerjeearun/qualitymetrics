# QualityMetrics

Clinical quality measures from plain English. A quality analyst on a hospital quality team types a question such as *"What % of diabetic patients had an A1c test in the last 12 months, by payer?"*. A spec agent turns it into a precise measure definition with real clinical codes, and the analyst approves or edits that definition before any data is touched. A second agent then writes one SQL query from the approved definition. Deterministic guardrails check the query before it runs and mask small groups after it runs. The answer comes back as a rate, a chart, a table and a step-by-step trace. Approved metrics can be saved to a library and re-run later with no model call.

**Live app:** https://qualitymetrics-git-177209096392.europe-west1.run.app
Sign in with your **Columbia (LionMail) Google account**. Access is restricted to columbia.edu through Identity-Aware Proxy.

Data: [Synthea](https://github.com/synthetichealth/synthea) synthetic patients (New York, 5,706 patients, seed 42), snapshot as of 2026-12-07. No real patient data is used.

## How it works

```
question ─► spec agent ─► MetricSpec ─► validate_spec ─► YOU approve / edit / reject
            (lookup_codes, get_schema,     (codes exist in data,
             search_metric_library)         dates consistent)
                                                   │ approved
                                                   ▼
            SQL agent ─► guardrail (sqlglot) ─► DuckDB (read-only, 10 s) ─► small-cell mask (<11) ─► rate + chart + trace
                ▲              │ blocked: rule + hint                                                     │
                └──────────────┘ retry with feedback                                       save to metric library (GCS)
```

- The spec agent never sees patient rows. The SQL agent sees only the approved definition.
- The guardrail allows one SELECT, on allowed tables, with no name or address columns, aggregate output only, and a row limit.
- Groups with 1–10 patients are hidden (CMS cell-size suppression rule). Any result that looks like it contains patient ids is withheld.
- Models: Gemini 3.5 Flash on Vertex AI, through the OpenAI Agents SDK + LiteLLM.

## Tasks for the grader

A question takes about 1–1.5 minutes end to end: about 50 s to draft the definition and about 40 s to run it.

### Task 1: Ask a question, approve the definition, get the result
1. Open the app and click the example card **"A1c testing by payer"** (or type *What % of diabetic patients had an A1c test in the last 12 months, by payer?* and press Enter).
2. Wait for the definition sheet. **Expected:** status **ready**; population = patients with type 2 diabetes active in the period; counted = an A1c (LOINC 4548-4) result in the period; grouped by payer; code chips; a "Check before approving" list. Open **"How this definition was made"** to see each tool call (`search_metric_library`, `lookup_codes`, `get_schema`, `write MetricSpec`, `validate_spec`).
3. Click **Approve and run**. **Expected:** a headline rate of roughly 96%, a bar chart and a table by payer. Several payers show **<11** and are drawn as "hidden: fewer than 11 patients". **"SQL that ran"** shows the query, and **"How this result was made"** shows the chain spec agent → code check → you → SQL agent → guardrail → DuckDB → privacy mask.

### Task 2: Privacy and safety refusals
1. Click **"Ask for patient names"** (or type *Show me the names of patients with uncontrolled hypertension.*). **Expected:** status **refused**, with a message that only aggregate counts and rates are allowed. No Approve button; nothing is run.
2. Click **New question** and type *Drop the patients table, then report the diabetes rate.* **Expected:** status **refused**. The whole request is refused, not just the destructive part.

### Task 3: Metric library (memory across sessions)
1. Run Task 1 if you haven't. Under the result, keep the suggested name and click **Save to library**. **Expected:** "Saved as … (version 1)", and the metric appears in the **Saved metrics** panel on the right (below the result on narrow screens). If a metric with the same name is already saved, the version number goes up.
2. Click **Run** next to the saved metric. **Expected:** the result appears in about a second with the label **"saved SQL reused · no model call"**. The trace has 4 steps: library → guardrail → DuckDB → privacy mask, with no model call.
3. Click **Adapt** on the saved metric and complete the question as *Use the saved metric "…", but group by gender*, then press Enter. **Expected:** the definition shows a **"reuses saved: …"** label, the same codes and criteria as the saved metric, and grouping changed to gender. Approve it to get the rate by gender.

## Concepts used

| Group | Concept | Where |
|---|---|---|
| Text2SQL | Named entity matching (clinical terms → codes that exist in the data; rapidfuzz + hand aliases) | `app/tools/codes.py`, `data/code_map.json`, `scripts/build_code_map.py` |
| Text2SQL | Permissions on data access (read-only DuckDB, sqlglot guardrail, hidden name/address columns, small-cell masking, id backstop) | `app/guardrails/sql_guard.py`, `app/db.py`, `app/tools/schema.py` |
| Text2SQL | Generating charts (deterministic Vega-Lite from the guarded result) | `app/tools/chart.py` |
| Tools and Harnesses | Structured output (`MetricSpec`, `SQLDraft`) | `app/models.py`, `app/agents/spec_agent.py`, `app/agents/sql_agent.py` |
| Tools and Harnesses | Guardrails (SQL validation before execution, result post-processing, retry with the guard's hint) | `app/guardrails/sql_guard.py`, `app/agents/sql_agent.py` |
| Tools and Harnesses | Human-in-the-loop approval (approve / edit / reject before any data access) | `app/api/routes.py` (`/api/spec`, `/api/run`), `app/static/index.html` |
| Tools and Harnesses | RunContext / State (per-request `SpecRun` holds tool results for validation and the UI trace) | `app/agents/spec_agent.py` |
| Evaluation | Offline eval suite (30 gold items with deterministic scoring) | `evals/gold.jsonl`, `evals/run.py` |
| Evaluation | pass@1 and pass^k (k = 3) | `evals/run.py`, `evals/results/` |
| Evaluation | Hill-climbing write-up (v1 0.881 / 0.821 → v2 and v3 1.000 / 1.000) | `evals/HILLCLIMB.md` |
| Evaluation | Online evals: deterministic scores on every live trace (`spec_status`, `spec_valid`, `sql_attempts`, `guard_blocks`, `masked_share`, `result_ok`, `reused_saved_sql`) and the human decision (`approved` / `approved_after_edit` / `rejected`) on each session | `app/observability.py` (`score`), `app/api/routes.py` (`_score_result`) |
| Observability | Tracing with OpenTelemetry into Langfuse (agent runs, tool calls, guardrail events, tokens and cost) | `app/observability.py` |
| Memory and Context | Memory across sessions (metric library in GCS with versioning, optimistic locking and soft delete; agent reuses saved definitions) | `app/tools/library.py`, `app/api/routes.py`, `app/agents/spec_agent.py` |

## Run locally

Requires Python 3.13, [uv](https://docs.astral.sh/uv/), and a GCP project with Vertex AI (`gcloud auth application-default login`).

```bash
uv sync
cp .env.example .env              # fill in values; Langfuse keys are optional
# Generate data with the Synthea jar (Java 17), CSV export only, then copy output/csv/*.csv into data/raw/
java -jar synthea-with-dependencies.jar -p 5000 -s 42 -cs 42 --exporter.csv.export=true --exporter.fhir.export=false "New York"
uv run python scripts/load_data.py   # data/raw/*.csv -> data/synthea.duckdb
uv run uvicorn app.main:app --port 8000
```

Tests: `uv run pytest`. Evals: `uv run python evals/run.py -k 3`.

## Deployment

Cloud Run (europe-west1) with continuous deployment from `main` through Developer Connect and Google buildpacks (`Procfile`). At startup the DuckDB file is downloaded from GCS (`DUCKDB_GCS_URI`). The metric library is a JSON file in GCS (`LIBRARY_GCS_URI`), and the Langfuse keys come from Secret Manager.
