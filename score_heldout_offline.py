"""Reproduce held-out label scores (including offline v1+guard) and explanation review crosstab."""
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CAUSES = {"usage", "price", "both", "unknown"}


def main() -> None:
    rows = [
        json.loads(line)
        for line in (ROOT / "results_heldout.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    v1 = [r for r in rows if r["version"] == "v1"]
    v2 = [r for r in rows if r["version"] == "v2"]

    v1_final = sum(1 for r in v1 if r["final"] == r["gold"])
    v1_offline_guard = sum(
        1
        for r in v1
        if (("unknown" if (r.get("missing") and r["raw"] in CAUSES) else r["raw"]) == r["gold"])
    )
    v2_raw = sum(1 for r in v2 if r["raw"] == r["gold"])
    v2_final = sum(1 for r in v2 if r["final"] == r["gold"])

    print(f"v1: {v1_final}/{len(v1)}")
    print(f"v1 + guard (applied offline): {v1_offline_guard}/{len(v1)}")
    print(f"v2 before guard (raw answer): {v2_raw}/{len(v2)}")
    print(f"v2 + guard (final answer): {v2_final}/{len(v2)}")

    ct = json.loads((ROOT / "heldout_review_crosstab.json").read_text(encoding="utf-8"))
    items = ct["items"]
    agreed = sum(1 for it in items if it["dotsPass"] == it["claudePass"])
    s = ct["summary"]
    print(f"AI reviewer agreement: {agreed}/{len(items)}")
    print(
        f"v1 label+explanation pass: reviewer1={s['v1']['both_pass_dots']}/25, "
        f"reviewer2={s['v1']['both_pass_claude']}/25 (disagreement: {s['v1']['label_pass_exp_fail_dots']})"
    )
    print(
        f"v2 label+explanation pass: reviewer1={s['v2']['both_pass_dots']}/25, "
        f"reviewer2={s['v2']['both_pass_claude']}/25"
    )


if __name__ == "__main__":
    main()
