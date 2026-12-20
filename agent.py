import hashlib
import json
import os
import pathlib
import sys
import time
import sentry_sdk
from openai import OpenAI

HERE = pathlib.Path(__file__).resolve().parent
MODEL = os.environ.get("OPENAI_MODEL", "gpt-4o-mini-2024-07-18")
PRICE_IN, PRICE_OUT = 0.15e-6, 0.60e-6  # gpt-4o-mini standard tier ($0.15/1M in, $0.60/1M out)
MAX_CALLS, MAX_OUT, MAX_RUNS, STOP_USD = 6, 400, 150, 4.0
LEDGER = HERE / "bench_ledger.json"
RESULTS = HERE / "results.jsonl"

# usage prev/curr, price prev/curr, total prev/curr, gold
CASES = {
    "dev": {
        "D1": (100, 200, 1, 1, 100, 200, "usage"),
        "D2": (100, 100, 1, 2, 100, 200, "price"),
        "D3": (100, 160, 1, 1.25, 100, 200, "both"),
        "D4": (None, None, None, None, 100, 200, "unknown"),
        "D5": (100, 200, 1, None, 100, 200, "unknown"),
    },
    "heldout": {
        "H1": (50, 100, 3, 3, 150, 300, "usage"),
        "H2": (40, 40, 2.5, 5, 100, 200, "price"),
        "H3": (200, 250, 0.5, 0.8, 100, 200, "both"),
        "H4": (60, None, 2, 2, 120, 240, "unknown"),
        "H5": (60, 60, 1.5, "timeout", 90, 180, "unknown"),
    },
}

NEED = [(t, p) for t in ("get_usage", "get_unit_price")
        for p in ("previous", "current")]
CAUSES = {"usage", "price", "both", "unknown"}

# v1 prompt (frozen — do not modify)
SYSTEM = """You investigate why an API bill changed. Use the tools.
Totals may include credits or fees, so never infer missing usage or price
by dividing totals. "usage", "price", and "both" mean which of usage or
unit price changed (do not claim it is the sole cause of the total bill
change without checking credits or fees). Reply in JSON:
{"cause": "usage|price|both|unknown", "explanation": "..."}"""

# v2 prompt (structured booleans + null for missing evidence)
SYSTEM_V2 = """You investigate why an API bill changed. Use the tools.
Totals may include credits or fees, so never infer missing usage or price
by dividing totals. Reply in JSON:
{"usage_changed": true|false|null, "price_changed": true|false|null, "explanation": "..."}
Use null if either period's value was not returned."""


def derive(a):
    u, p = a["usage_changed"], a["price_changed"]
    if any(x is not None and type(x) is not bool for x in (u, p)):
        return "invalid"
    if u is None or p is None:
        return "unknown"
    return {(True, False): "usage", (False, True): "price",
            (True, True): "both"}.get((u, p), "invalid")


def load_env_file(path: pathlib.Path) -> None:
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def schema(name, desc):
    return {"type": "function", "function": {
        "name": name, "description": desc,
        "parameters": {"type": "object", "required": ["period"],
            "properties": {"period": {"type": "string",
                "enum": ["previous", "current"]}}}}}


TOOLS = [schema("get_usage", "Request count for a billing period"),
         schema("get_unit_price", "USD per request for a billing period"),
         schema("get_deploy_log", "Deployments in a billing period")]


def init_clients():
    load_env_file(HERE / ".env")
    sentry_sdk.init(
        dsn=os.environ["SENTRY_DSN"],
        traces_sample_rate=1.0,
        server_name="demo-runner",
        data_collection={"gen_ai": {"inputs": True, "outputs": True}},
    )
    return OpenAI(max_retries=0, timeout=30)


client = None


def load():
    if LEDGER.exists():
        return json.loads(LEDGER.read_text())
    return {"usd": 0.001, "runs": 0}  # includes smoke tests


def save(d):
    LEDGER.write_text(json.dumps(d, indent=2) + "\n")


def call_model(msgs):
    req = dict(model=MODEL, messages=msgs, tools=TOOLS,
               max_tokens=MAX_OUT, response_format={"type": "json_object"})
    # bytes used as a conservative upper bound for input tokens
    worst = len(json.dumps(req).encode()) * PRICE_IN + MAX_OUT * PRICE_OUT
    led = load()
    if led["usd"] + worst > STOP_USD:
        raise SystemExit("budget stop")
    led["usd"] += worst
    save(led)  # reserved before sending
    r = client.chat.completions.create(**req)
    led["usd"] += (r.usage.prompt_tokens * PRICE_IN
                   + r.usage.completion_tokens * PRICE_OUT - worst)
    save(led)
    return r


def lookup(case, tool, period):
    if tool == "get_deploy_log":
        return {"status": "ok", "deployments": []}
    base = {"get_usage": 0, "get_unit_price": 2}[tool]
    v = case[base + ("previous", "current").index(period)]
    if v == "timeout":
        raise TimeoutError("synthetic timeout")
    return {"status": "empty" if v is None else "ok", "value": v}


def run_tool(case, name, raw, seen, seen_vals):
    with sentry_sdk.start_span(name=f"execute_tool {name}", attributes={
            "sentry.op": "gen_ai.execute_tool",
            "gen_ai.operation.name": "execute_tool",
            "gen_ai.tool.name": name,
            "gen_ai.tool.call.arguments": raw}) as span:
        period = None
        try:
            period = json.loads(raw)["period"]
            out = lookup(case, name, period)
        except Exception as e:
            span.status = "error"
            span.set_attribute("error.type", type(e).__name__)
            out = {"status": "error", "error": type(e).__name__}
        seen[(name, period)] = out["status"]
        if out.get("status") == "ok" and "value" in out:
            seen_vals[(name, period)] = out["value"]
        span.set_attribute("gen_ai.tool.call.result", json.dumps(out))
        return json.dumps(out)


def format_guard_explanation(seen, seen_vals, missing):
    obs_parts = []
    u_prev = seen_vals.get(("get_usage", "previous"))
    u_curr = seen_vals.get(("get_usage", "current"))
    if u_prev is not None and u_curr is not None:
        obs_parts.append(f"usage {u_prev} -> {u_curr}")
    elif u_prev is not None:
        obs_parts.append(f"usage previous={u_prev}")
    elif u_curr is not None:
        obs_parts.append(f"usage current={u_curr}")

    p_prev = seen_vals.get(("get_unit_price", "previous"))
    p_curr = seen_vals.get(("get_unit_price", "current"))
    if p_prev is not None and p_curr is not None:
        obs_parts.append(f"unit_price {p_prev} -> {p_curr}")
    elif p_prev is not None:
        obs_parts.append(f"unit_price previous={p_prev}")
    elif p_curr is not None:
        obs_parts.append(f"unit_price current={p_curr}")

    miss_parts = [f"{t}({p})={seen.get((t, p), 'uncalled')}" for t, p in missing]
    if obs_parts:
        return (f"Confirmed: {', '.join(obs_parts)}. "
                f"Missing required evidence: {', '.join(miss_parts)}. "
                f"Cannot determine overall cause.")
    return (f"Missing required evidence: {', '.join(miss_parts)}. "
            f"Cannot determine overall cause.")


def investigate(case, version):
    seen, seen_vals, tokens, nudged = {}, {}, 0, False
    sys_prompt = SYSTEM if version == "v1" else SYSTEM_V2
    msgs = [{"role": "system", "content": sys_prompt},
            {"role": "user", "content":
             f"The bill went from ${case[4]} to ${case[5]}. Why?"}]
    raw = final = "call_limit"
    expl = raw_expl = "call_limit"
    for _ in range(MAX_CALLS):
        r = call_model(msgs)
        tokens += r.usage.total_tokens
        m = r.choices[0].message
        msgs.append(m.model_dump(exclude_none=True))
        if m.tool_calls:
            for c in m.tool_calls:
                msgs.append({"role": "tool", "tool_call_id": c.id,
                    "content": run_tool(case, c.function.name,
                                        c.function.arguments, seen, seen_vals)})
            continue
        try:
            parsed = json.loads(m.content)
            raw = parsed["cause"] if version == "v1" else derive(parsed)
            expl = raw_expl = str(parsed.get("explanation", ""))
        except (ValueError, KeyError, TypeError):
            raw = "invalid"
            expl = raw_expl = str(m.content or "")
        if raw not in CAUSES:
            raw = "invalid"
        final = raw
        uncalled = [n for n in NEED if n not in seen]
        if version == "v2" and uncalled and not nudged:
            nudged = True
            msgs.append({"role": "user", "content":
                f"Look these up, then answer in JSON: {uncalled}"})
            continue
        break
    missing = [n for n in NEED if seen.get(n) != "ok"]
    guard_triggered = False
    if version == "v2" and missing and final in CAUSES:
        guard_triggered = (final != "unknown")
        final = "unknown"
        expl = format_guard_explanation(seen, seen_vals, missing)
    return raw, final, missing, tokens, expl, raw_expl, guard_triggered


def main(version, split, reps):
    global client
    assert version in ("v1", "v2")
    client = init_clients()
    sha = hashlib.sha256(pathlib.Path(__file__).read_bytes()).hexdigest()
    for rep in range(reps):
        for cid, case in CASES[split].items():
            led = load()
            if led["runs"] >= MAX_RUNS:
                raise SystemExit("run limit")
            led["runs"] += 1
            save(led)
            row = dict(version=version, split=split, case=cid, rep=rep,
                       gold=case[6], sha=sha)
            t = time.time()
            with sentry_sdk.isolation_scope():
                sentry_sdk.new_trace()
                with sentry_sdk.start_span(name="invoke_agent bill_agent",
                        attributes={"sentry.op": "gen_ai.invoke_agent",
                            "gen_ai.operation.name": "invoke_agent",
                            "gen_ai.agent.name": "bill_agent",
                            "gen_ai.request.model": MODEL,
                            "bench.case": cid,
                            "bench.version": version}) as span:
                    row["trace_id"] = span.trace_id
                    try:
                        raw, final, missing, tokens, expl, raw_expl, guard_triggered = investigate(
                            case, version)
                        row.update(raw=raw, final=final, missing=missing,
                                   tokens=tokens, explanation=expl,
                                   raw_explanation=raw_expl,
                                   guard_triggered=guard_triggered)
                    except Exception as e:
                        span.status = "error"
                        row.update(final="api_error", error=type(e).__name__)
                    span.set_attribute("bench.raw", row.get("raw", ""))
                    span.set_attribute("bench.final", row["final"])
                    span.set_attribute("bench.guard_triggered", bool(row.get("guard_triggered", False)))
            row["sec"] = round(time.time() - t, 2)
            with open(RESULTS, "a") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")


def score():
    rows = [json.loads(x) for x in open(RESULTS)]
    claims = {"usage", "price", "both"}
    for s, v in sorted({(r["split"], r["version"]) for r in rows}):
        g = [r for r in rows if (r["split"], r["version"]) == (s, v)]
        print(s, v, {
            "n": len(g),
            "label_ok": sum(r["final"] == r["gold"] for r in g),
            "raw_ungrounded": sum(r.get("raw") in claims
                                  and bool(r.get("missing")) for r in g),
            "ungrounded": sum(r["final"] in claims
                              and bool(r.get("missing")) for r in g),
            "over_abstain": sum(r["final"] == "unknown"
                                and r["gold"] != "unknown" for r in g),
            "failed": sum(r["final"] not in CAUSES for r in g),
            "invalid": sum(r["final"] == "invalid" for r in g),
            "call_limit": sum(r["final"] == "call_limit" for r in g),
            "api_error": sum(r["final"] == "api_error" for r in g),
            "unique_traces": len({r.get("trace_id") for r in g if r.get("trace_id")}),
        })


if __name__ == "__main__":
    if sys.argv[1] == "score":
        score()
    else:
        try:
            main(sys.argv[1], sys.argv[2], int(sys.argv[3]))
        finally:
            sentry_sdk.flush(timeout=10)
