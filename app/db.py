"""Read-only DuckDB access with a query timeout.

Where the database comes from:
- Local dev: data/synthea.duckdb (built by scripts/load_data.py).
- Cloud Run: the DB is not in the repo/image. If DUCKDB_GCS_URI is set (gs://bucket/path.duckdb)
  and the local file is missing, it is downloaded once to DUCKDB_PATH (default /tmp/synthea.duckdb)
  at startup.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import duckdb

log = logging.getLogger(__name__)

LOCAL_DB = Path(__file__).resolve().parents[1] / "data" / "synthea.duckdb"
GCS_URI = os.getenv("DUCKDB_GCS_URI", "")
DB_PATH = Path(os.getenv("DUCKDB_PATH", LOCAL_DB if LOCAL_DB.exists() or not GCS_URI else "/tmp/synthea.duckdb"))
TIMEOUT_S = float(os.getenv("QUERY_TIMEOUT_S", "10"))


class QueryTimeout(Exception):
    pass


@dataclass
class QueryResult:
    columns: list[str]
    rows: list[tuple]
    elapsed_ms: float


def ensure_db() -> Path:
    """Make sure the DuckDB file exists locally, downloading it from GCS if configured."""
    if DB_PATH.exists():
        return DB_PATH
    if not GCS_URI.startswith("gs://"):
        raise FileNotFoundError(
            f"{DB_PATH} not found. Run scripts/load_data.py, or set DUCKDB_GCS_URI=gs://bucket/synthea.duckdb.")
    from google.cloud import storage  # only needed on Cloud Run

    bucket, _, blob = GCS_URI[5:].partition("/")
    t0 = time.perf_counter()
    tmp = DB_PATH.with_suffix(".part")
    storage.Client().bucket(bucket).blob(blob).download_to_filename(str(tmp))
    tmp.rename(DB_PATH)  # atomic: a half-downloaded file is never opened
    log.info("downloaded %s (%.1f MB) in %.1fs", GCS_URI, DB_PATH.stat().st_size / 1e6, time.perf_counter() - t0)
    return DB_PATH


@lru_cache(maxsize=1)
def _base_connection() -> duckdb.DuckDBPyConnection:
    path = ensure_db()
    # read_only: no writes possible; enable_external_access=False: no read_csv/httpfs/ATTACH of files
    return duckdb.connect(str(path), read_only=True,
                          config={"enable_external_access": False, "lock_configuration": True})


def connect() -> duckdb.DuckDBPyConnection:
    """A cursor on the shared read-only connection (safe to use per request/thread)."""
    return _base_connection().cursor()


def run_query(sql: str, timeout_s: float = TIMEOUT_S, max_rows: int = 1000) -> QueryResult:
    con = connect()
    timer = threading.Timer(timeout_s, con.interrupt)
    t0 = time.perf_counter()
    timer.start()
    try:
        cur = con.execute(sql)
        rows = cur.fetchmany(max_rows)
        cols = [d[0] for d in cur.description]
    except duckdb.InterruptException as e:
        raise QueryTimeout(f"Query exceeded {timeout_s:.0f}s and was cancelled.") from e
    finally:
        timer.cancel()
        con.close()
    return QueryResult(cols, rows, (time.perf_counter() - t0) * 1000)
