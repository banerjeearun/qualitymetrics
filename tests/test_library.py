"""Metric library: storage, search, optimistic locking, API save/rerun, and the /api/run fast path."""

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.tools import library

ROOT = Path(__file__).resolve().parents[1]
GOLD_Q01 = (ROOT / "evals" / "gold_sql" / "q01.sql").read_text()


def crit(desc, concept, timing):
    return {"description": desc, "concept": concept, "timing": timing, "value_filter": None}


SPEC = {
    "status": "ready", "message": "A1c testing among diabetics.", "name": "Diabetics with an A1c test (12 mo)",
    "population": "Alive diabetics", "age_min": None, "age_max": None, "alive_at_period_end": True,
    "require_encounter_in_period": False,
    "denominator": [crit("Type 2 diabetes active", "type 2 diabetes", "active_in_period")],
    "numerator": [crit("A1c test in period", "hemoglobin a1c", "during_period")], "numerator_match": "all",
    "exclusions": [], "period_start": "2025-12-07", "period_end": "2026-12-07", "grouping": "none",
    "codes_used": [
        {"concept": "type 2 diabetes", "table": "conditions", "system": "SNOMED-CT", "codes": ["44054006"],
         "descriptions": ["Diabetes mellitus type 2"]},
        {"concept": "hemoglobin a1c", "table": "observations", "system": "LOINC", "codes": ["4548-4"],
         "descriptions": ["Hemoglobin A1c"]}],
    "assumptions": [], "library_metric_id": None,
}


@pytest.fixture(autouse=True)
def local_library(tmp_path, monkeypatch):
    monkeypatch.setattr(library, "GCS_URI", "")
    monkeypatch.setattr(library, "LOCAL_PATH", tmp_path / "library.json")
    library._invalidate()
    yield
    library._invalidate()


@pytest.fixture
def client():
    from app.main import app
    return TestClient(app)


def test_empty_library():
    assert library.list_metrics() == []
    assert library.search("a1c") == []


def test_save_list_get_and_version_bump():
    e = library.save("A1c testing", "q", SPEC, "SELECT 1", ["denominator"], [[1]])
    assert e["id"] == "a1c-testing" and e["version"] == 1
    assert e["spec"]["library_metric_id"] == "a1c-testing"
    e2 = library.save("A1c testing", "q2", SPEC, "SELECT 2", ["denominator"], [[2]])
    assert e2["version"] == 2
    assert len(library.list_metrics()) == 1
    assert library.get("a1c-testing")["sql"] == "SELECT 2"


def test_search_matches_relevant_only():
    library.save("Diabetics with an A1c test", "What % of diabetics had an A1c test?", SPEC, "SELECT 1", [], [])
    hits = library.search("a1c testing for diabetic patients")
    assert hits and hits[0]["id"] == "diabetics-with-an-a1c-test" and "spec" in hits[0]
    assert library.search("flu vaccination among seniors") == []


def test_stale_write_is_rejected():
    library.save("m1", "q", SPEC, "SELECT 1", [], [])
    entries, gen = library._read()
    library.save("m2", "q", SPEC, "SELECT 1", [], [])  # someone else writes in between
    with pytest.raises(library.LibraryConflict):
        library._write(entries, gen)


def test_api_save_rejects_unsafe_sql(client):
    r = client.post("/api/library", json={"name": "bad", "question": "q", "spec": SPEC,
                                          "sql": "SELECT first, last FROM patients"})
    assert r.status_code == 400
    assert library.list_metrics() == []


def test_api_save_and_rerun(client):
    r = client.post("/api/library", json={"name": "A1c testing", "question": "q", "spec": SPEC, "sql": GOLD_Q01})
    assert r.status_code == 200, r.text
    lst = client.get("/api/library").json()["metrics"]
    assert lst[0]["id"] == "a1c-testing" and lst[0]["rows"]
    run = client.post("/api/library/a1c-testing/run").json()
    assert run["ok"] and run["reused"] == "a1c-testing" and run["usage"]["requests"] == 0
    assert run["rows"] == lst[0]["rows"]
    assert client.post("/api/library/nope/run").status_code == 404


def test_run_fast_path_skips_sql_agent(client, monkeypatch):
    import app.api.routes as routes

    async def boom(spec):
        raise AssertionError("SQL agent must not be called for an unchanged library metric")

    monkeypatch.setattr(routes, "run_sql_agent", boom)
    client.post("/api/library", json={"name": "A1c testing", "question": "q", "spec": SPEC, "sql": GOLD_Q01})
    reused = {**SPEC, "library_metric_id": "a1c-testing", "name": "renamed is fine", "assumptions": ["x"]}
    r = client.post("/api/run", json={"question": "q", "spec": reused, "approved": True}).json()
    assert r["ok"] and r["reused"] == "a1c-testing"


def test_changed_definition_does_not_use_fast_path(client, monkeypatch):
    import app.api.routes as routes

    called = {}

    async def fake(spec):
        called["yes"] = True
        raise RuntimeError("stop here")

    monkeypatch.setattr(routes, "run_sql_agent", fake)
    client.post("/api/library", json={"name": "A1c testing", "question": "q", "spec": SPEC, "sql": GOLD_Q01})
    changed = {**SPEC, "library_metric_id": "a1c-testing", "grouping": "gender"}
    r = client.post("/api/run", json={"question": "q", "spec": changed, "approved": True})
    assert called.get("yes") and r.status_code == 502


def test_soft_delete_hides_but_keeps_entry():
    library.save("A1c testing", "q", SPEC, "SELECT 1", [], [])
    assert library.delete("a1c-testing", by="me@columbia.edu")
    assert library.list_metrics() == [] and library.get("a1c-testing") is None and library.search("a1c testing") == []
    raw, _ = library._read()
    assert raw[0]["deleted_at"] and raw[0]["deleted_by"] == "me@columbia.edu"  # kept for audit/undo
    assert not library.delete("a1c-testing")  # already deleted
    e = library.save("A1c testing", "q", SPEC, "SELECT 2", [], [])  # saving again brings it back
    assert e["version"] == 2 and "deleted_at" not in e and library.get("a1c-testing")


def test_api_delete(client):
    client.post("/api/library", json={"name": "A1c testing", "question": "q", "spec": SPEC, "sql": GOLD_Q01})
    r = client.delete("/api/library/a1c-testing",
                      headers={"X-Goog-Authenticated-User-Email": "accounts.google.com:me@columbia.edu"})
    assert r.status_code == 200 and client.get("/api/library").json()["metrics"] == []
    assert library._read()[0][0]["deleted_by"] == "me@columbia.edu"
    assert client.delete("/api/library/a1c-testing").status_code == 404
    assert client.post("/api/library/a1c-testing/run").status_code == 404
