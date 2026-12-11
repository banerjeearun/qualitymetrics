"""Online-eval scores: the right scores are attached for approve / reject / saved rerun (Langfuse faked)."""

import pytest
from fastapi.testclient import TestClient

from app import observability
from app.tools import library
from tests.test_library import GOLD_Q01, SPEC


class FakeClient:
    def __init__(self):
        self.scores = []

    def score_current_trace(self, **kw):
        self.scores.append(("trace", kw["name"], kw["value"]))

    def create_score(self, **kw):
        self.scores.append(("session", kw["name"], kw["value"]))

    def start_as_current_observation(self, **kw):
        from contextlib import nullcontext
        return nullcontext(None)


@pytest.fixture
def fake(monkeypatch, tmp_path):
    monkeypatch.setattr(library, "GCS_URI", "")
    monkeypatch.setattr(library, "LOCAL_PATH", tmp_path / "library.json")
    library._invalidate()
    f = FakeClient()
    monkeypatch.setattr(observability, "_client", f)
    yield f
    library._invalidate()


@pytest.fixture
def client():
    from app.main import app
    return TestClient(app)


def test_reject_scores_session_and_trace(fake, client):
    client.post("/api/run", json={"question": "q", "spec": SPEC, "approved": False, "session_id": "s1"})
    assert ("session", "human_decision", "rejected") in fake.scores
    assert ("trace", "human_decision", "rejected") in fake.scores


def test_saved_rerun_scores(fake, client):
    client.post("/api/library", json={"name": "A1c testing", "question": "q", "spec": SPEC, "sql": GOLD_Q01})
    fake.scores.clear()
    assert client.post("/api/library/a1c-testing/run").json()["ok"]
    names = {n: v for _, n, v in fake.scores}
    assert names["result_ok"] == 1.0 and names["reused_saved_sql"] == 1.0 and names["sql_attempts"] == 0
    assert names["human_decision"] == "approved_earlier"


def test_scoring_failure_never_breaks_request(monkeypatch, client):
    class Broken(FakeClient):
        def score_current_trace(self, **kw):
            raise RuntimeError("langfuse down")
    monkeypatch.setattr(observability, "_client", Broken())
    r = client.post("/api/run", json={"question": "q", "spec": SPEC, "approved": False})
    assert r.status_code == 200


def test_api_calls_flush_langfuse(monkeypatch):
    """Cloud Run throttles CPU between requests, so each API call must flush before responding."""
    from fastapi.testclient import TestClient
    from app import main, observability
    calls = []
    monkeypatch.setattr(observability, "flush", lambda: calls.append(1))
    c = TestClient(main.app)
    c.get("/api/health")
    assert calls == []          # GETs don't flush
    c.delete("/api/library/does-not-exist", headers={"x-demo-key": __import__("os").getenv("DEMO_KEY", "")})
    assert calls == [1]


def test_flush_never_raises(monkeypatch):
    from app import observability
    class Boom:
        def flush(self): raise RuntimeError("network down")
    monkeypatch.setattr(observability, "_client", Boom())
    observability.flush()
