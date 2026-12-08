"""Langfuse tracing (optional: on only when LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY are set).

OpenInference instruments the OpenAI Agents SDK, so every agent run, LLM call (tokens, latency) and
tool call becomes an OpenTelemetry span; the Langfuse client exports those spans. `step()` wraps
one pipeline step (spec / run) in a named parent observation with session + tags, and
`guard_event()` records each guardrail decision so blocked SQL is visible in the trace.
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


def flush() -> None:
    if _client is not None:
        _client.flush()
