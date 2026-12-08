"""Load Synthea CSVs from data/raw/ into data/synthea.duckdb.

Usage:
    python scripts/load_data.py [--raw data/raw] [--out data/synthea.duckdb] [--obs-years 10] [--indexes]

- Column names are lower-cased.
- Code columns are forced to VARCHAR (CVX codes have leading zeros, e.g. "08").
- Direct identifiers that no metric needs (SSN, drivers, passport, lat/lon) are dropped from patients.
- observations, encounters, procedures, immunizations are trimmed to the last N years before the
  latest observation date. conditions and medications keep full history (a 2005 diagnosis or a
  long-running prescription still counts today).
- No indexes by default: DuckDB scans/hash-joins, and ART indexes added ~60 MB (pass --indexes).
  The DB must stay < 100 MB so it can be committed to GitHub for continuous deployment.
- observations gets a numeric column value_num = TRY_CAST(value AS DOUBLE).
"""

from __future__ import annotations

import argparse
import os
import time
from pathlib import Path

import duckdb

ROOT = Path(__file__).resolve().parents[1]

# table -> columns that must stay text
TEXT_COLS = {
    "conditions": ["CODE"],
    "observations": ["CODE", "VALUE"],
    "medications": ["CODE", "REASONCODE"],
    "immunizations": ["CODE"],
    "procedures": ["CODE", "REASONCODE"],
    "encounters": ["CODE", "REASONCODE"],
    "patients": ["ZIP", "FIPS"],
    "organizations": ["ZIP", "PHONE"],
    "providers": ["ZIP"],
    "payers": ["ZIP", "PHONE"],
}

TABLES = [
    "patients", "encounters", "organizations", "providers", "payers",
    "conditions", "observations", "medications", "immunizations", "procedures",
]

PATIENT_DROP = ["SSN", "DRIVERS", "PASSPORT", "LAT", "LON"]

INDEXES = {
    "patients": ["id"],
    "encounters": ["patient", "organization", "payer"],
    "conditions": ["patient", "code"],
    "observations": ["patient", "code"],
    "medications": ["patient", "code"],
    "immunizations": ["patient", "code"],
    "procedures": ["patient", "code"],
}


def load(raw: Path, out: Path, obs_years: int, indexes: bool = False) -> None:
    if out.exists():
        out.unlink()
    con = duckdb.connect(str(out))
    t0 = time.time()

    # cutoff for event tables, from the latest observation date
    max_obs = con.execute(f"SELECT max(DATE) FROM read_csv('{raw / 'observations.csv'}', header=true)").fetchone()[0]
    cutoff = f"TIMESTAMP '{max_obs}' - INTERVAL {obs_years} YEAR"
    trims = {  # table -> (date column, extra select)
        "observations": ("DATE", ", TRY_CAST(VALUE AS DOUBLE) AS value_num"),
        "encounters": ("START", ""),
        "procedures": ("START", ""),
        "immunizations": ("DATE", ""),
    }

    # each table is written exactly once (drop/recreate leaves dead space in the DuckDB file)
    for t in TABLES:
        path = raw / f"{t}.csv"
        types = ", ".join(f"'{c}': 'VARCHAR'" for c in TEXT_COLS.get(t, []))
        reader = f"read_csv('{path}', header=true, types={{{types}}})" if types else \
                 f"read_csv('{path}', header=true)"
        cols = [r[0] for r in con.execute(f"DESCRIBE SELECT * FROM {reader}").fetchall()]
        keep = [c for c in cols if not (t == "patients" and c in PATIENT_DROP)]
        select = ", ".join(f'"{c}" AS {c.lower()}' for c in keep)
        where, extra = "", ""
        if t in trims:
            col, extra = trims[t]
            where = f'WHERE "{col}" >= {cutoff}'
            total = con.execute(f"SELECT count(*) FROM {reader}").fetchone()[0]
        con.execute(f"CREATE TABLE {t} AS SELECT {select}{extra} FROM {reader} {where}")
        if t in trims:
            kept = con.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
            print(f"trim {t:<14} {total:>10,} -> {kept:>10,} rows (since {max_obs} - {obs_years}y)")

    if indexes:
        for t, cols in INDEXES.items():
            for c in cols:
                con.execute(f"CREATE INDEX idx_{t}_{c} ON {t}({c})")

    con.execute("CHECKPOINT")
    for t in TABLES:
        n = con.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
        print(f"  {t:<14} {n:>12,}")
    con.close()
    print(f"DB size: {os.path.getsize(out) / 1e6:.1f} MB  ({time.time() - t0:.1f}s)")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--raw", type=Path, default=ROOT / "data" / "raw")
    ap.add_argument("--out", type=Path, default=ROOT / "data" / "synthea.duckdb")
    ap.add_argument("--obs-years", type=int, default=10)
    ap.add_argument("--indexes", action="store_true")
    a = ap.parse_args()
    load(a.raw, a.out, a.obs_years, a.indexes)
