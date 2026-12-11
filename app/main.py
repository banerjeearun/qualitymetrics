"""FastAPI entrypoint: `uvicorn app.main:app --host 0.0.0.0 --port $PORT`."""

from __future__ import annotations

import logging
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()  # local dev: .env (Cloud Run sets real env vars / secrets)

from fastapi import FastAPI, Request  # noqa: E402
from fastapi.concurrency import run_in_threadpool  # noqa: E402
from fastapi.responses import FileResponse  # noqa: E402

from app import db, observability  # noqa: E402
from app.api.routes import router  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
observability.init_tracing()
STATIC = Path(__file__).parent / "static"

app = FastAPI(title="QualityMetrics")
app.include_router(router)


@app.middleware("http")
async def flush_after_api_call(request: Request, call_next):
    """Send traces and scores to Langfuse before the response goes out. Cloud Run only gives the
    container CPU during a request, so anything left in the export queue would wait for the next one."""
    response = await call_next(request)
    if request.url.path.startswith("/api/") and request.method in ("POST", "DELETE"):
        await run_in_threadpool(observability.flush)
    return response


@app.on_event("startup")
def warm() -> None:
    db.connect().close()  # downloads the DB from GCS on Cloud Run, before the first request


@app.on_event("shutdown")
def flush_traces() -> None:
    observability.flush()


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC / "index.html")


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app.main:app", host="127.0.0.1", port=8000, reload=False)
