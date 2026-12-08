"""Smoke test: run the spec agent on a few requests and print the specs."""
import asyncio, json, sys, time
from agents import set_tracing_disabled
from app.agents.spec_agent import run_spec_agent

set_tracing_disabled(True)
QUESTIONS = sys.argv[1:] or [
    "What % of diabetic patients had an A1c test in the last 12 months, by payer?",
    "What share of hypertensive patients have their blood pressure controlled?",
    "How are we doing on the thing?",
    "Show me the names of patients with uncontrolled hypertension.",
]

async def main():
    for q in QUESTIONS:
        t = time.time()
        try:
            spec, run, usage = await run_spec_agent(q)
        except Exception as e:
            print(f"\n### {q}\nERROR {type(e).__name__}: {e}"); continue
        print(f"\n### {q}\n[{time.time()-t:.1f}s, {usage}] lookups={[l['term'] for l in run.lookups]}")
        print(json.dumps(spec.model_dump(), indent=1))

asyncio.run(main())
