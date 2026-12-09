"""Call each spec-agent tool the way the Agents SDK does. The SDK swallows tool exceptions
(the model only sees "An error occurred"), so a broken tool would otherwise fail silently."""

import asyncio
import json

import pytest
from agents.tool_context import ToolContext

from app.agents import spec_agent as sa


def invoke(tool, args: dict, run: sa.SpecRun) -> str:
    ctx = ToolContext(context=run, tool_name=tool.name, tool_call_id="t", tool_arguments=json.dumps(args))
    return asyncio.run(tool.on_invoke_tool(ctx, json.dumps(args)))


@pytest.mark.parametrize("term", ["hypertension", "statin", "A1c", "wheezing", "blarg"])
def test_lookup_codes_tool(term):
    run = sa.SpecRun()
    out = invoke(sa.lookup_codes, {"term": term}, run)
    assert "error occurred" not in out
    assert json.loads(out)["term"] == term
    assert run.calls and run.calls[0]["name"] == "lookup_codes"


def test_get_schema_tool():
    run = sa.SpecRun()
    out = invoke(sa.get_schema, {}, run)
    assert "error occurred" not in out and "tables" in json.loads(out)
    assert run.calls[0]["name"] == "get_schema"


def test_search_metric_library_tool():
    run = sa.SpecRun()
    out = invoke(sa.search_metric_library, {"query": "a1c testing"}, run)
    assert "error occurred" not in out and isinstance(json.loads(out), list)
    assert run.calls[0]["name"] == "search_metric_library"
