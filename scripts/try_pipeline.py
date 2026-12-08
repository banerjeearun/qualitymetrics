"""Smoke test: question -> spec agent -> (auto-approve) -> SQL agent -> guarded result."""
import asyncio, sys, time
from agents import set_tracing_disabled
from app.agents.spec_agent import run_spec_agent
from app.agents.sql_agent import run_sql_agent

set_tracing_disabled(True)
QUESTIONS = sys.argv[1:] or [
    "What % of diabetic patients had an A1c test in the last 12 months, by payer?",
    "Percent of hypertensive patients with uncontrolled blood pressure",
]

async def main():
    for q in QUESTIONS:
        t = time.time()
        spec, _, su = await run_spec_agent(q)
        t_spec = time.time() - t
        print(f"\n### {q}\nspec: {spec.status} '{spec.name}' grouping={spec.grouping} ({t_spec:.1f}s, {su['input_tokens']}/{su['output_tokens']} tok)")
        if spec.status != "ready":
            print("  message:", spec.message); continue
        t = time.time()
        r = await run_sql_agent(spec)
        print(f"sql: ok={r.ok} attempts={[a.outcome for a in r.attempts]} ({time.time()-t:.1f}s, {r.usage})")
        for a in r.attempts:
            if a.outcome != "ok": print("  ✗", a.outcome, a.detail[:300].replace("\n", " | "))
        if r.ok:
            print(r.sql)
            print(r.result.columns)
            for row in r.result.rows: print("  ", row)
            if r.result.message: print("  note:", r.result.message)
        else:
            print("  ERROR:", r.error)

asyncio.run(main())
