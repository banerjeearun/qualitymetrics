"""Build data/code_map.json from the codes that actually appear in data/synthea.duckdb.

Output shape:
{
  "codes":   [{"system", "table", "code", "description", "n_patients"}, ...],
  "aliases": {"<lowercase term>": {"concept", "system", "table", "codes": [...], "note"}}
}

Aliases are hand-curated, but every alias code is checked against the data;
the script fails if an alias points at a code that does not exist.
"""

from __future__ import annotations

import json
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "synthea.duckdb"
OUT = ROOT / "data" / "code_map.json"

SOURCES = [
    ("SNOMED-CT", "conditions"),
    ("LOINC", "observations"),
    ("RxNorm", "medications"),
    ("CVX", "immunizations"),
    ("SNOMED-CT", "procedures"),
]

T2DM_COMPLICATIONS = [
    "127013003", "90781000119102", "157141000119108", "368581000119106",
    "1551000119108", "97331000119101", "1501000119109", "60951000119105",
]

# concept -> (system, table, codes, note); terms are the aliases that map to it
CONCEPTS = {
    "type 2 diabetes": {
        "system": "SNOMED-CT", "table": "conditions",
        "codes": ["44054006"],
        "note": "Default diabetes definition = 44054006 only (project decision). 389 more patients have a "
                "T2DM complication code with no 44054006 row; add concept 'type 2 diabetes complications' "
                "only if the analyst asks. Excludes prediabetes (714628002).",
        "terms": ["diabetes", "diabetic", "diabetics", "t2dm", "type 2 diabetes", "type ii diabetes",
                  "dm", "dm2", "sugar", "diabetes mellitus"],
    },
    "type 2 diabetes complications": {
        "system": "SNOMED-CT", "table": "conditions", "codes": T2DM_COMPLICATIONS,
        "note": "Kidney, eye, nerve complications coded as 'due to type 2 diabetes'. Not in the default "
                "diabetes definition; none of the 389 complication-only patients has an A1c >= 6.5.",
        "terms": ["diabetes complications", "diabetic complications", "diabetic kidney disease",
                  "diabetic retinopathy", "diabetic neuropathy", "diabetic nephropathy"],
    },
    "prediabetes": {
        "system": "SNOMED-CT", "table": "conditions", "codes": ["714628002"], "note": "",
        "terms": ["prediabetes", "pre-diabetes", "prediabetic"],
    },
    "hypertension": {
        "system": "SNOMED-CT", "table": "conditions", "codes": ["59621000"],
        "note": "Only essential hypertension appears in this data.",
        "terms": ["hypertension", "htn", "high blood pressure", "hypertensive", "essential hypertension"],
    },
    "hemoglobin a1c": {
        "system": "LOINC", "table": "observations", "codes": ["4548-4"], "note": "Units: %",
        "terms": ["a1c", "hba1c", "hemoglobin a1c", "glycated hemoglobin", "glycohemoglobin", "a1c test"],
    },
    "systolic blood pressure": {
        "system": "LOINC", "table": "observations", "codes": ["8480-6"], "note": "Units: mm[Hg]",
        "terms": ["systolic", "systolic bp", "sbp", "systolic blood pressure"],
    },
    "diastolic blood pressure": {
        "system": "LOINC", "table": "observations", "codes": ["8462-4"], "note": "Units: mm[Hg]",
        "terms": ["diastolic", "diastolic bp", "dbp", "diastolic blood pressure"],
    },
    "blood pressure": {
        "system": "LOINC", "table": "observations", "codes": ["8480-6", "8462-4"],
        "note": "Systolic and diastolic are separate rows; join on patient + date/encounter.",
        "terms": ["bp", "blood pressure", "bp reading"],
    },
    "influenza vaccine": {
        "system": "CVX", "table": "immunizations", "codes": ["140"],
        "note": "Only CVX 140 (trivalent, preservative free) appears in this data.",
        "terms": ["flu shot", "flu vaccine", "flu vaccination", "influenza vaccine", "influenza", "flu"],
    },
    "ldl cholesterol": {
        "system": "LOINC", "table": "observations", "codes": ["18262-6"], "note": "Units: mg/dL (direct assay).",
        "terms": ["ldl", "ldl cholesterol", "ldl-c", "bad cholesterol"],
    },
    "total cholesterol": {
        "system": "LOINC", "table": "observations", "codes": ["2093-3"], "note": "Units: mg/dL.",
        "terms": ["cholesterol", "total cholesterol", "high cholesterol"],
    },
    "body mass index": {
        "system": "LOINC", "table": "observations", "codes": ["39156-5"], "note": "Units: kg/m2. Obesity = BMI >= 30.",
        "terms": ["bmi", "body mass index", "obesity", "obese"],
    },
    "statin": {
        "system": "RxNorm", "table": "medications", "codes": [],  # filled from the data below
        "pattern": "%statin%", "exclude": "%nystatin%",
        "note": "Every RxNorm code whose description contains 'statin' (simva/atorva/prava/rosuva/lova/pitava), excluding nystatin.",
        "terms": ["statin", "statins", "statin therapy", "lipid lowering"],
    },
    "diabetes medication": {
        "system": "RxNorm", "table": "medications", "codes": ["106892", "860975", "311034"],
        "note": "Humulin 70/30, metformin ER 500 MG, regular insulin.",
        "terms": ["diabetes medication", "diabetes meds", "metformin", "insulin", "antidiabetic"],
    },
}


def main() -> None:
    con = duckdb.connect(str(DB), read_only=True)
    codes = []
    for system, table in SOURCES:
        rows = con.execute(f"""
            SELECT code, any_value(description), count(DISTINCT patient)
            FROM {table} GROUP BY code ORDER BY 3 DESC
        """).fetchall()
        codes += [{"system": system, "table": table, "code": c, "description": d, "n_patients": n}
                  for c, d, n in rows]

    present = {(c["table"], c["code"]) for c in codes}
    aliases = {}
    for concept, spec in CONCEPTS.items():
        if spec.get("pattern"):
            spec["codes"] = [r[0] for r in con.execute(
                f"SELECT DISTINCT code FROM {spec['table']} WHERE description ILIKE ? AND description NOT ILIKE ? "
                "ORDER BY code", [spec["pattern"], spec.get("exclude", "")]).fetchall()]
        if not spec["codes"]:
            raise SystemExit(f"alias '{concept}' matched no codes")
        missing = [c for c in spec["codes"] if (spec["table"], c) not in present]
        if missing:
            raise SystemExit(f"alias '{concept}' has codes not in data: {missing}")
        for term in spec["terms"]:
            aliases[term] = {"concept": concept, "system": spec["system"], "table": spec["table"],
                             "codes": spec["codes"], "note": spec["note"]}

    OUT.write_text(json.dumps({"codes": codes, "aliases": aliases}, indent=1))
    by_table = {}
    for c in codes:
        by_table[c["table"]] = by_table.get(c["table"], 0) + 1
    print(f"wrote {OUT.relative_to(ROOT)}: {len(codes)} codes {by_table}, {len(aliases)} aliases, "
          f"{OUT.stat().st_size / 1e3:.0f} KB")


if __name__ == "__main__":
    main()
