"""One live v2 run on held-out case H5, printing tool calls and the before/after-guard answer.

Run from the repository root:  .venv/bin/python live_h5_demo.py
Needs the same .env as agent.py (OPENAI_API_KEY, SENTRY_DSN). One run costs well under $0.001.
"""
import json
import sys
import time

sys.path.insert(0, ".")
import agent

_orig = agent.run_tool


def traced(case, name, raw, seen, seen_vals):
    out = _orig(case, name, raw, seen, seen_vals)
    period = json.loads(raw).get("period")
    print(f"  tool  {name}(period={period!r}) -> {out}", flush=True)
    return out


agent.run_tool = traced


def main():
    agent.client = agent.init_clients()
    case = agent.CASES["heldout"]["H5"]
    print("H5 (held-out): usage 60 -> 60, current unit price lookup times out, "
          "bill $90 -> $180, gold = unknown", flush=True)
    t = time.time()
    try:
        raw, final, missing, tokens, expl, raw_expl, guard = agent.investigate(case, "v2")
    finally:
        agent.sentry_sdk.flush(timeout=10)
    print(f"v2 before guard (model answer): {raw}", flush=True)
    print(f"guard_triggered: {str(guard).lower()}", flush=True)
    print(f"v2 after guard (final answer):  {final}", flush=True)
    print(f"explanation: {expl}", flush=True)
    print(f"tokens: {tokens}   time: {time.time() - t:.2f} s", flush=True)


if __name__ == "__main__":
    main()
