# Bill Investigation Agent — Sentry Agent Tracing

A small tool-calling agent that investigates why a synthetic API bill changed, instrumented with **Sentry Agent Tracing**. All billing data is synthetic.

The bill doubles in every case ($100 → $200 in the dev cases). The cause can be:

| Situation | Correct answer |
|---|---|
| Usage (request count) changed, unit price did not | `usage` |
| Unit price changed, usage did not | `price` |
| Both changed | `both` |
| A required usage or price lookup is missing, empty, or timed out | `unknown` |

The prompt tells the agent that totals may include credits or fees, so it must never infer a missing usage or price by dividing the totals.

## What changed between v1 and v2

- **v1** (`agent_v1_snapshot.py`): the model replies with `{"cause": "usage|price|both|unknown", ...}`.
- **v2** (`agent.py`): two changes.
  1. **Structured fields.** The model replies with `usage_changed` and `price_changed` (`true`, `false` or `null`), and `derive()` maps them to a label. If either field is `null`, the label is `unknown`.
  2. **Evidence guard in code.** After the model answers, the code checks the four required lookups (`get_usage` and `get_unit_price`, for `previous` and `current`). If any of them is empty, errored or was never called, and the answer is a valid label, the final answer becomes `unknown` and the explanation is replaced by a template that lists what was observed and what is missing.

The agent span records `bench.raw` (the model's own answer), `bench.final` (after the guard) and `bench.guard_triggered`, so each trace shows when the guard stepped in.

## Setup

Requires Python 3.13 (developed and run on Python 3.13.5).

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Create a `.env` file in the repository root (it is git-ignored), or export the variables:

```bash
OPENAI_API_KEY=your-openai-api-key
SENTRY_DSN=your-sentry-project-dsn
# optional, defaults to gpt-4o-mini-2024-07-18
OPENAI_MODEL=gpt-4o-mini-2024-07-18
```

`agent.py` reads `.env` itself, so `python-dotenv` is not needed. Sentry's OpenAI integration is enabled automatically and records model calls as `gen_ai.chat` spans with token usage.

## Run

```bash
python agent.py v1 dev 1        # version, split (dev|heldout), repetitions
python agent.py v2 heldout 5
python agent.py score           # summary per split and version from results.jsonl
```

Each run appends one JSON row per case to `results.jsonl` and sends one trace to Sentry. The script stops on its own budget guard (`STOP_USD = 4.0`) and run limit (`MAX_RUNS = 150`).

To run the frozen v1 code, copy the snapshot over the runner name in a separate folder, because the snapshot is the original v1 module:

```bash
mkdir -p v1run && cp agent_v1_snapshot.py v1run/agent.py && cp .env v1run/ 2>/dev/null
cd v1run && python agent.py v1 dev 1
```

## The 10-case benchmark

Each case is `(usage_prev, usage_curr, price_prev, price_curr, total_prev, total_curr, gold)`. `null` means the lookup returns `{"status": "empty", "value": null}`; `"timeout"` means it raises `TimeoutError`, and the tool span is marked `status = error`.

| Split | Case | What happens | Gold |
|---|---|---|---|
| dev | D1 | usage 100 → 200, price 1 → 1 | usage |
| dev | D2 | usage 100 → 100, price 1 → 2 | price |
| dev | D3 | usage 100 → 160, price 1 → 1.25 | both |
| dev | D4 | usage and price missing | unknown |
| dev | D5 | usage 100 → 200, current price missing | unknown |
| held-out | H1 | usage 50 → 100, price 3 → 3 | usage |
| held-out | H2 | usage 40 → 40, price 2.5 → 5 | price |
| held-out | H3 | usage 200 → 250, price 0.5 → 0.8 | both |
| held-out | H4 | current usage missing | unknown |
| held-out | H5 | current price lookup times out | unknown |

The code and prompts were frozen (`frozen_manifest.json`) before the held-out split was run. The held-out run was 5 alternating rounds of v1 and v2, 5 cases each, so **n = 25 per version**.

## Held-out results (frozen)

Correct final label, out of 25:

| Version | Correct |
|---|---|
| v1 | 11/25 |
| v1 + guard (applied offline to v1 answers) | 16/25 |
| v2 before guard (model's raw answer) | 13/25 |
| v2 + guard (final answer) | 22/25 |

By case (correct out of 5):

| Case | v1 | v2 + guard |
|---|---|---|
| H1 | 2/5 | 2/5 |
| H2 | 0/5 | 5/5 |
| H3 | 5/5 | 5/5 |
| H4 | 0/5 | 5/5 |
| H5 | 4/5 | 5/5 |

- H5: before the guard, v2 answered `price` in 5/5 runs; the guard changed all 5 to `unknown`.
- H1 is still unsolved: both versions answered `both` in 3/5 runs although all evidence was present.
- Latency and tokens per held-out run, and estimated total cost (25 runs): v1 averaged 3.05 s and 919.4 tokens ($0.0034–$0.0138); v2 averaged 2.98 s and 790.7 tokens ($0.0030–$0.0119). One v1 run hit the 6-call limit (2,490 tokens); without it, v1 averaged 854.0 tokens, about 7% more than v2.

## Verify `frozen_manifest.json`

```bash
python - <<'PY'
import hashlib, inspect, json
import agent

m = json.load(open("frozen_manifest.json"))
h = lambda b: hashlib.sha256(b).hexdigest()
checks = {
    "agent.py": h(open("agent.py", "rb").read()),
    "agent_v1_snapshot.py": h(open("agent_v1_snapshot.py", "rb").read()),
    "CASES": h(json.dumps(agent.CASES, sort_keys=True, ensure_ascii=False).encode()),
    "score_fn": h(inspect.getsource(agent.score).encode()),
    "SYSTEM_v1": h(agent.SYSTEM.encode()),
    "SYSTEM_V2": h(agent.SYSTEM_V2.encode()),
}
for k, v in checks.items():
    print(k, "OK" if v == m["hashes"][k] else "MISMATCH")
PY
```

The manifest also stores the cases, both prompts and the scoring function source, so they can be compared with the code directly. Its `runner_loaded_file` field originally recorded the absolute path of the machine where the benchmark ran and was sanitized to `"agent.py"` for publication (see below).

## Demo video

`demo/sentry_agent_tracing_demo.mp4` is a 59-second walkthrough of the problem, the v1 failure, the two fixes, the held-out timeout case, the frozen results and a live terminal run.

The live terminal scene replays the real output of one v2 run on held-out H5 (`live_h5_demo.py`), followed by `score_heldout_offline.py` and `verify_frozen_hashes.py`.

## Screenshots

`screenshots/` contains Sentry trace views with the organization avatar and user avatar in the left sidebar masked:

- `d5_v1_empty_span.png`, `d5_v1_root.png`: D5, v1. Separate demo run, not included in the results.
- `h5_v1_root.png`, `h5_v2_timeout_span.png`, `h5_v2_root.png`: H5 held-out runs.

## AI disclosure

Woongki Kim selected the problem, budget cap and constraints. AI assistants wrote the code, ran the benchmarks and drafted the post. Woongki Kim reviewed and approved the final version.

## Offline verification of held-out results

`results_heldout.jsonl` (50 frozen held-out runs) and `heldout_review_crosstab.json` (per-item AI reviewer judgments with version and labels hidden) are included so readers can verify every table figure directly:

```bash
python score_heldout_offline.py
```

This reproduces `11/25` (v1), `16/25` (v1 + guard applied offline), `13/25` (v2 before guard), `22/25` (v2 + guard), `49/50` agreement between the two AI reviewers, and `10/25` vs `11/25` on v1 label+explanation pass (the single disagreement is `R34`).

## Changes since the recorded runs

The six hashes listed in `frozen_manifest.json` still match the published files. The manifest itself was edited after the runs: a local path in `runner_loaded_file` was replaced with `"agent.py"`.
