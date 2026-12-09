"""Schema description for the agents: tables, usable columns, code systems, conventions.

Built from the live DuckDB schema (so it never drifts), minus blocked columns, plus hand notes.
"""

from __future__ import annotations

from functools import lru_cache

from app import config, db
from app.guardrails.sql_guard import BLOCKED_COLUMNS, IDENTIFIER_COLUMNS, load_schema

TABLE_NOTES = {
    "patients": "One row per patient (id). gender 'M'/'F'. deathdate NULL = alive. Age = date_sub('year', birthdate, period_end) (completed years; never date_diff, which counts year boundaries).",
    "encounters": "Visits. patient -> patients.id, organization -> organizations.id, payer -> payers.id. start/stop TIMESTAMPTZ. Last 10 years only.",
    "organizations": "Clinics/hospitals (2,314; too small for by-clinic breakdowns).",
    "providers": "Clinicians. Not needed for metrics.",
    "payers": "10 insurers. name e.g. 'Medicare', 'Medicaid', 'NO_INSURANCE'.",
    "conditions": "Diagnoses, SNOMED-CT codes. start/stop DATE; stop NULL = still active. Full history.",
    "observations": "Labs/vitals, LOINC codes. date TIMESTAMPTZ. value is text; use value_num (DOUBLE) for numbers. Last 10 years only.",
    "medications": "Prescriptions, RxNorm codes. start/stop TIMESTAMPTZ; stop NULL = still active. Full history.",
    "immunizations": "Vaccines, CVX codes (text, e.g. '140'). date TIMESTAMPTZ. Last 10 years only.",
    "procedures": "Procedures, SNOMED-CT codes. start/stop TIMESTAMPTZ. Last 10 years only.",
}


@lru_cache(maxsize=1)
def get_schema() -> dict:
    schema = load_schema(db.connect())
    tables = {}
    for t, cols in sorted(schema.items()):
        blocked = BLOCKED_COLUMNS.get(t, set())
        ident = IDENTIFIER_COLUMNS.get(t, set())
        tables[t] = {
            "note": TABLE_NOTES.get(t, ""),
            "columns": {c: ty for c, ty in cols.items() if c not in blocked},
            "join_or_filter_only": sorted(ident & set(cols)),
        }
    return {
        "as_of_date": config.AS_OF_DATE,
        "default_window_months": config.DEFAULT_WINDOW_MONTHS,
        "groupings": {
            "payer": "payers.name of the patient's most recent encounter in the period",
            "gender": "patients.gender",
            "race": "patients.race",
            "ethnicity": "patients.ethnicity",
            "age_band": "age at period_end: 0-17, 18-44, 45-64, 65+",
            "county": "patients.county",
        },
        "privacy": ("Only aggregate results are allowed. Patient names and addresses do not exist for you. "
                    "Ids, birthdate, zip may be used in joins/filters but never output. Groups with fewer "
                    "than 11 patients are masked."),
        "tables": tables,
    }
