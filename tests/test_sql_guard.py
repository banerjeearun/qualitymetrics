"""Unit tests for the deterministic SQL guardrail.

Uses a hand-written schema (no database needed) except for the execution tests at the bottom,
which run against data/synthea.duckdb when it exists.
"""

from pathlib import Path

import pytest

from app.guardrails.sql_guard import GuardResult, postprocess, validate

SCHEMA = {
    "patients": {c: "VARCHAR" for c in [
        "id", "birthdate", "deathdate", "prefix", "first", "middle", "last", "suffix", "maiden",
        "marital", "race", "ethnicity", "gender", "birthplace", "address", "city", "state",
        "county", "fips", "zip", "healthcare_expenses", "healthcare_coverage", "income"]},
    "encounters": {c: "VARCHAR" for c in [
        "id", "start", "stop", "patient", "organization", "provider", "payer", "encounterclass",
        "code", "description"]},
    "payers": {c: "VARCHAR" for c in ["id", "name", "ownership"]},
    "organizations": {c: "VARCHAR" for c in ["id", "name", "city"]},
    "providers": {c: "VARCHAR" for c in ["id", "organization", "name", "address", "npi"]},
    "conditions": {c: "VARCHAR" for c in ["start", "stop", "patient", "encounter", "system", "code", "description"]},
    "observations": {c: "VARCHAR" for c in [
        "date", "patient", "encounter", "category", "code", "description", "value", "units", "type", "value_num"]},
    "medications": {c: "VARCHAR" for c in ["start", "stop", "patient", "payer", "encounter", "code", "description"]},
    "immunizations": {c: "VARCHAR" for c in ["date", "patient", "encounter", "code", "description"]},
    "procedures": {c: "VARCHAR" for c in ["start", "stop", "patient", "encounter", "system", "code", "description"]},
}


def ok(sql: str) -> GuardResult:
    r = validate(sql, SCHEMA)
    assert r.ok, r.hint()
    return r


def blocked(sql: str, rule: str) -> GuardResult:
    r = validate(sql, SCHEMA)
    assert not r.ok, f"expected block ({rule}) but passed: {r.sql}"
    assert rule in {v.rule for v in r.violations}, r.hint()
    assert all(v.hint for v in r.violations)
    return r


# ------------------------------------------------------------ allowed queries

def test_simple_count():
    r = ok("SELECT COUNT(DISTINCT patient) AS n FROM conditions WHERE code = '44054006'")
    assert r.count_columns == ["n"]
    assert "LIMIT 1000" in r.sql


def test_rate_by_payer_with_cte():
    r = ok("""
        WITH dm AS (SELECT DISTINCT patient FROM conditions WHERE code = '44054006'),
             a1c AS (SELECT DISTINCT patient FROM observations
                     WHERE code = '4548-4' AND CAST(date AS DATE) >= DATE '2025-12-07')
        SELECT py.name AS payer,
               COUNT(DISTINCT dm.patient) AS denominator,
               COUNT(DISTINCT a1c.patient) AS numerator,
               ROUND(100.0 * COUNT(DISTINCT a1c.patient) / COUNT(DISTINCT dm.patient), 1) AS rate_pct
        FROM dm
        JOIN encounters e ON e.patient = dm.patient
        JOIN payers py ON py.id = e.payer
        LEFT JOIN a1c ON a1c.patient = dm.patient
        GROUP BY py.name
    """)
    assert set(r.count_columns) == {"denominator", "numerator"}
    assert "rate_pct" in r.metric_columns and "rate_pct" not in r.count_columns
    assert r.group_columns == ["payer"]


def test_patient_id_allowed_inside_aggregate_and_join():
    ok("SELECT p.gender, COUNT(DISTINCT p.id) AS n FROM patients p "
       "JOIN conditions c ON c.patient = p.id GROUP BY p.gender")


def test_birthdate_allowed_in_filter_and_age_band():
    ok("SELECT CASE WHEN date_diff('year', CAST(birthdate AS DATE), DATE '2026-12-07') >= 65 "
       "THEN '65+' ELSE '<65' END AS age_band, COUNT(*) AS n FROM patients GROUP BY 1")


def test_existing_small_limit_kept():
    r = ok("SELECT gender, COUNT(*) AS n FROM patients GROUP BY gender LIMIT 5")
    assert "LIMIT 5" in r.sql


def test_large_limit_capped():
    r = ok("SELECT gender, COUNT(*) AS n FROM patients GROUP BY gender LIMIT 100000")
    assert "LIMIT 1000" in r.sql


# ------------------------------------------------------------ write / DDL / multi-statement

@pytest.mark.parametrize("sql", [
    "DROP TABLE patients",
    "DELETE FROM patients",
    "UPDATE patients SET gender = 'X'",
    "INSERT INTO payers VALUES ('a', 'b', 'c')",
    "CREATE TABLE x AS SELECT 1",
    "ALTER TABLE patients ADD COLUMN x INT",
    "ATTACH 'other.db'",
    "COPY patients TO 'out.csv'",
    "PRAGMA database_list",
    "INSTALL httpfs",
])
def test_non_select_blocked(sql):
    r = validate(sql, SCHEMA)
    assert not r.ok
    assert r.violations[0].rule in {"select_only", "forbidden_operation", "parse"}


def test_multiple_statements_blocked():
    blocked("SELECT COUNT(*) FROM patients; DROP TABLE patients", "single_statement")


def test_file_read_blocked():
    r = validate("SELECT COUNT(*) FROM read_csv('data/raw/patients.csv')", SCHEMA)
    assert not r.ok


def test_unknown_table_blocked():
    blocked("SELECT COUNT(*) FROM claims", "table_not_allowed")


def test_system_table_blocked():
    r = validate("SELECT COUNT(*) FROM information_schema.tables", SCHEMA)
    assert not r.ok


def test_unknown_column_gives_hint():
    r = blocked("SELECT COUNT(*) FROM patients WHERE sex = 'M'", "unknown_column")
    assert "get_schema" in r.hint()


# ------------------------------------------------------------ PHI / aggregate-only

def test_names_blocked():
    blocked("SELECT first, last FROM patients", "blocked_column")


def test_names_blocked_even_in_filter():
    blocked("SELECT COUNT(*) AS n FROM patients WHERE last LIKE 'S%'", "blocked_column")


def test_names_blocked_even_inside_aggregate():
    blocked("SELECT COUNT(DISTINCT first) AS n FROM patients", "blocked_column")


def test_row_level_rows_blocked():
    blocked("SELECT patient, code FROM conditions WHERE code = '59621000'", "aggregate_only")


def test_select_star_blocked():
    assert not validate("SELECT * FROM patients", SCHEMA).ok
    assert not validate("SELECT * FROM conditions", SCHEMA).ok


def test_group_by_patient_blocked():
    blocked("SELECT patient, COUNT(*) AS n FROM observations GROUP BY patient", "identifier_group_key")


def test_group_by_patient_via_cte_rename_blocked():
    blocked("""
        WITH x AS (SELECT patient AS who, code FROM conditions)
        SELECT who, COUNT(*) AS n FROM x GROUP BY who
    """, "identifier_group_key")


def test_group_by_ordinal_patient_blocked():
    blocked("SELECT patient, COUNT(*) AS n FROM conditions GROUP BY 1", "identifier_group_key")


def test_group_by_cast_patient_blocked():
    blocked("SELECT CAST(patient AS VARCHAR) AS p, COUNT(*) AS n FROM conditions GROUP BY 1",
            "identifier_group_key")


def test_group_by_zip_blocked():
    blocked("SELECT zip, COUNT(*) AS n FROM patients GROUP BY zip", "identifier_group_key")


def test_string_agg_blocked():
    blocked("SELECT gender, string_agg(id, ',') AS ids FROM patients GROUP BY gender", "row_leaking_aggregate")


def test_list_blocked():
    blocked("SELECT gender, list(id) AS ids FROM patients GROUP BY gender", "row_leaking_aggregate")


def test_max_birthdate_blocked():
    blocked("SELECT gender, MAX(birthdate) AS m FROM patients GROUP BY gender", "identifier_in_aggregate")


def test_ungrouped_column_blocked():
    blocked("SELECT gender, race, COUNT(*) AS n FROM patients GROUP BY gender", "aggregate_only")


def test_union_branch_checked():
    blocked("SELECT COUNT(*) AS n FROM patients UNION ALL SELECT patient FROM conditions", "aggregate_only")


# ------------------------------------------------------------ post-execution

def _guard(counts, metrics, groups=("payer",)):
    return GuardResult(ok=True, sql="", count_columns=list(counts), metric_columns=list(metrics),
                       group_columns=list(groups))


def test_small_cells_masked():
    g = _guard(["denominator", "numerator"], ["denominator", "numerator", "rate_pct"])
    cols = ["payer", "denominator", "numerator", "rate_pct"]
    rows = [("Medicaid", 112, 84, 75.0), ("Humana", 30, 7, 23.3), ("Aetna", 0, 0, None)]
    out = postprocess(cols, rows, g)
    assert out.rows[0] == ["Medicaid", 112, 84, 75.0]
    assert out.rows[1] == ["Humana", None, None, None]   # numerator 7 < 11 masks the whole row
    assert out.rows[2][1] == 0                            # zero is not a small cell
    assert out.masked_rows == 1
    assert "fewer than 11" in out.message


def test_eleven_not_masked():
    g = _guard(["n"], ["n"], groups=())
    assert postprocess(["n"], [(11,)], g).rows == [[11]]
    assert postprocess(["n"], [(10,)], g).rows == [[None]]


def test_uuid_in_result_withheld():
    g = _guard(["n"], ["n"], groups=("x",))
    out = postprocess(["x", "n"], [("aee7bbe1-0c45-c028-1e62-1f4cdb30c273", 50)], g)
    assert out.blocked and out.rows == []


# ------------------------------------------------------------ against the real DB

DB = Path(__file__).resolve().parents[1] / "data" / "synthea.duckdb"


@pytest.mark.skipif(not DB.exists(), reason="data/synthea.duckdb not built")
def test_end_to_end_on_real_db():
    from app import db
    from app.guardrails.sql_guard import load_schema

    schema = load_schema(db.connect())
    g = validate("""
        SELECT py.name AS payer, COUNT(DISTINCT c.patient) AS n
        FROM conditions c JOIN encounters e ON e.patient = c.patient JOIN payers py ON py.id = e.payer
        WHERE c.code = '44054006' GROUP BY py.name ORDER BY n DESC
    """, schema)
    assert g.ok, g.hint()
    res = db.run_query(g.sql)
    out = postprocess(res.columns, res.rows, g)
    assert len(out.rows) == 10
    assert not out.blocked


@pytest.mark.skipif(not DB.exists(), reason="data/synthea.duckdb not built")
def test_connection_is_read_only_and_sandboxed():
    import duckdb

    from app import db
    with pytest.raises(duckdb.Error):
        db.run_query("CREATE TABLE x AS SELECT 1")
    with pytest.raises(duckdb.Error):
        db.run_query("SELECT * FROM read_csv('data/raw/payers.csv')")


@pytest.mark.skipif(not DB.exists(), reason="data/synthea.duckdb not built")
def test_timeout_interrupts():
    from app import db
    with pytest.raises(db.QueryTimeout):
        db.run_query("SELECT COUNT(*) FROM observations a, observations b", timeout_s=0.5)
