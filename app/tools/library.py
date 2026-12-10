"""Metric library: approved metrics saved for reuse (memory across sessions and users).

Storage is one JSON document:
- Cloud Run: LIBRARY_GCS_URI=gs://bucket/library.json. Writes use GCS generation preconditions
  (optimistic locking): a save based on a stale read is retried, so concurrent saves never overwrite
  each other.
- Local dev: LIBRARY_PATH (default data/library.json).

Entry: {id, name, question, spec (approved MetricSpec), sql (guardrail-approved), columns, rows (result
when saved), saved_at, version}. Saving a metric with the same name replaces it and bumps version.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger(__name__)

GCS_URI = os.getenv("LIBRARY_GCS_URI", "")
LOCAL_PATH = Path(os.getenv("LIBRARY_PATH", Path(__file__).resolve().parents[2] / "data" / "library.json"))
CACHE_S = 10.0
_lock = threading.Lock()
_cache: tuple[float, list[dict], int] | None = None  # (loaded_at, entries, generation)


class LibraryConflict(Exception):
    pass


# ---------- storage ----------
def _blob():
    from google.cloud import storage  # noqa: PLC0415

    bucket, _, name = GCS_URI[5:].partition("/")
    return storage.Client().bucket(bucket).blob(name)


def _read() -> tuple[list[dict], int]:
    """Returns (entries, generation). generation 0 = no library yet."""
    if GCS_URI.startswith("gs://"):
        from google.api_core.exceptions import NotFound  # noqa: PLC0415

        blob = _blob()
        try:
            text = blob.download_as_text()
        except NotFound:
            return [], 0
        return json.loads(text), int(blob.generation)
    if not LOCAL_PATH.exists():
        return [], 0
    return json.loads(LOCAL_PATH.read_text()), int(LOCAL_PATH.stat().st_mtime_ns)


def _write(entries: list[dict], generation: int) -> None:
    data = json.dumps(entries, indent=1, default=str)
    if GCS_URI.startswith("gs://"):
        from google.api_core.exceptions import PreconditionFailed  # noqa: PLC0415

        try:
            _blob().upload_from_string(data, content_type="application/json", if_generation_match=generation)
        except PreconditionFailed as e:
            raise LibraryConflict from e
        return
    current = int(LOCAL_PATH.stat().st_mtime_ns) if LOCAL_PATH.exists() else 0
    if current != generation:
        raise LibraryConflict
    LOCAL_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = LOCAL_PATH.with_suffix(".tmp")
    tmp.write_text(data)
    tmp.replace(LOCAL_PATH)


def _entries(fresh: bool = False) -> list[dict]:
    global _cache
    with _lock:
        if fresh or _cache is None or time.time() - _cache[0] > CACHE_S:
            entries, gen = _read()
            _cache = (time.time(), entries, gen)
        return _cache[1]


def _invalidate() -> None:
    global _cache
    with _lock:
        _cache = None


# ---------- public API ----------
def slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:60] or "metric"


def _live() -> list[dict]:
    """Entries that have not been deleted (deletes are soft: the entry stays in the file with deleted_at)."""
    return [e for e in _entries() if not e.get("deleted_at")]


def list_metrics() -> list[dict]:
    """Summaries, newest first (no SQL / full spec)."""
    out = []
    for e in sorted(_live(), key=lambda e: e["saved_at"], reverse=True):
        out.append({k: e.get(k) for k in ("id", "name", "question", "saved_at", "version", "columns", "rows")}
                   | {"grouping": e["spec"].get("grouping")})
    return out


def get(metric_id: str) -> dict | None:
    return next((e for e in _live() if e["id"] == metric_id), None)


def save(name: str, question: str, spec: dict, sql: str, columns: list[str], rows: list) -> dict:
    """Insert or replace (by name). Retries on concurrent writes."""
    metric_id = slugify(name)
    for _ in range(4):
        _invalidate()
        entries, gen = _read()
        old = next((e for e in entries if e["id"] == metric_id), None)
        entry = {"id": metric_id, "name": name, "question": question,
                 "spec": {**spec, "library_metric_id": metric_id}, "sql": sql,
                 "columns": columns, "rows": rows,
                 "saved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                 "version": (old["version"] + 1) if old else 1}
        new_entries = [e for e in entries if e["id"] != metric_id] + [entry]
        try:
            _write(new_entries, gen)
        except LibraryConflict:
            log.info("library write conflict, retrying")
            continue
        _invalidate()
        return entry
    raise LibraryConflict("Could not save: the library changed repeatedly. Try again.")


def delete(metric_id: str, by: str | None = None) -> bool:
    """Soft delete: hide the metric from list/get/search but keep it (and who deleted it) in the file.
    Saving a metric with the same name later brings it back as a new version."""
    for _ in range(4):
        _invalidate()
        entries, gen = _read()
        target = next((e for e in entries if e["id"] == metric_id and not e.get("deleted_at")), None)
        if target is None:
            return False
        target = {**target, "deleted_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "deleted_by": by}
        try:
            _write([target if e["id"] == metric_id else e for e in entries], gen)
        except LibraryConflict:
            continue
        _invalidate()
        return True
    raise LibraryConflict("Could not delete: the library changed repeatedly. Try again.")


STOPWORDS = {"the", "a", "an", "of", "for", "in", "on", "to", "and", "or", "with", "by", "among", "who",
             "what", "which", "how", "many", "much", "is", "are", "was", "were", "had", "have", "has", "did",
             "do", "does", "percent", "percentage", "rate", "share", "proportion", "patients", "patient", "people",
             "saved", "metric", "measure", "library", "our", "my", "but", "instead", "use", "using", "same",
             "last", "past", "this", "year", "months", "month", "12", "show", "me", "give", "please", "it", "that"}


def _stems(text: str) -> set[str]:
    """Content words, reduced to a 4-character stem (test/testing, diabetic/diabetics, hypertension/-ive)."""
    words = re.findall(r"[a-z0-9]+", text.lower())
    return {w[:4] for w in words if w not in STOPWORDS}


def _doc(e: dict) -> str:
    concepts = " ".join(c["concept"] for c in e["spec"].get("codes_used", []))
    return f"{e['name']} {e['question']} {concepts}"


def search(query: str, limit: int = 3, cutoff: float = 50) -> list[dict]:
    """Saved metrics sharing at least `cutoff`% of the query's content words. Returns full approved specs."""
    q = _stems(query)
    if not q:
        return []
    scored = []
    for e in _live():
        score = 100 * len(q & _stems(_doc(e))) / len(q)
        if score >= cutoff:
            scored.append((score, e))
    scored.sort(key=lambda t: (-t[0], t[1]["saved_at"]))
    return [{"id": e["id"], "name": e["name"], "question": e["question"], "score": round(score),
             "saved_at": e["saved_at"], "version": e["version"], "spec": e["spec"]}
            for score, e in scored[:limit]]
