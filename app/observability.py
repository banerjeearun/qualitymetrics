"""Langfuse tracing (optional: on only when LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY are set).

OpenInference instruments the OpenAI Agents SDK, so every agent run, LLM call (tokens, latency) and
tool call becomes an OpenTelemetry span; the Langfuse client exports those spans. `step()` wraps
one pipeline step (spec / run) in a named parent observation with session + tags, and
`guard_event()` records each guardrail decision so blocked SQL is visible in the trace.

Online evals: `score()` attaches scores to live traffic. Deterministic ones on each trace (spec status,
spec valid, SQL attempts, guardrail blocks, share of groups masked, result ok, reused), and the human
decision (approved / approved_after_edit / rejected) on the session, so Langfuse can chart the approval
rate over time. On Cloud Run each trace is tagged with the revision that served it (LANGFUSE_RELEASE).
"""

from __future__ import annotations

import logging
import os
from contextlib import contextmanager
from typing import Any, Iterator

log = logging.getLogger("qualitymetrics")
_client = None


def init_tracing() -> bool:
    """Call once at startup. Returns True if Langfuse tracing is on."""
    global _client
    if _client is not None:
        return True
    if not (os.getenv("LANGFUSE_PUBLIC_KEY") and os.getenv("LANGFUSE_SECRET_KEY")):
        from agents import set_tracing_disabled  # noqa: PLC0415

        set_tracing_disabled(True)  # no OpenAI key either: don't try to export SDK traces anywhere
        log.info("Langfuse keys not set: tracing off")
        return False
    from langfuse import get_client  # noqa: PLC0415
    from openinference.instrumentation.openai_agents import OpenAIAgentsInstrumentor  # noqa: PLC0415

    if os.getenv("K_REVISION") and not os.getenv("LANGFUSE_RELEASE"):
        os.environ["LANGFUSE_RELEASE"] = os.environ["K_REVISION"]  # Cloud Run revision, e.g. qualitymetrics-git-00004-abc
    _client = get_client()  # reads LANGFUSE_* env vars (incl. LANGFUSE_BASE_URL, LANGFUSE_TRACING_ENVIRONMENT)
    OpenAIAgentsInstrumentor().instrument()  # exclusive processor: replaces the SDK's OpenAI exporter
    log.info("Langfuse tracing on")
    return True


@contextmanager
def step(name: str, *, input: Any = None, session_id: str | None = None,
         tags: list[str] | None = None, metadata: dict | None = None) -> Iterator[Any]:
    """Parent observation for one pipeline step. Yields the observation (or None if tracing is off)."""
    if _client is None:
        yield None
        return
    from langfuse import propagate_attributes  # noqa: PLC0415

    with propagate_attributes(trace_name=name, session_id=session_id, tags=tags,
                              metadata={k: str(v)[:200] for k, v in (metadata or {}).items()}):
        with _client.start_as_current_observation(name=name, as_type="chain", input=input) as obs:
            yield obs


def guard_event(sql: str, ok: bool, detail: str) -> None:
    """One guardrail observation per SQL attempt (nested under the current step)."""
    if _client is None:
        return
    with _client.start_as_current_observation(name="sql_guardrail", as_type="guardrail", input=sql,
                                              output={"ok": ok, "detail": detail[:1000]},
                                              level="DEFAULT" if ok else "WARNING"):
        pass


def score(name: str, value: float | str, *, data_type: str, comment: str | None = None,
          session_id: str | None = None) -> None:
    """Attach a score to the current trace (inside step()), or to a session if session_id is given.
    data_type: NUMERIC, BOOLEAN (value 0/1) or CATEGORICAL (value str). Never raises."""
    if _client is None:
        return
    try:
        if session_id:
            _client.create_score(name=name, value=value, session_id=session_id, data_type=data_type, comment=comment)
        else:
            _client.score_current_trace(name=name, value=value, data_type=data_type, comment=comment)
    except Exception as e:  # noqa: BLE001  scoring must never break a request
        log.warning("score %s failed: %s", name, e)


def flush() -> None:
    """Export queued spans and scores now. Never raises."""
    if _client is None:
        return
    try:
        _client.flush()
    except Exception as e:  # noqa: BLE001
        log.warning("langfuse flush failed: %s", e)
