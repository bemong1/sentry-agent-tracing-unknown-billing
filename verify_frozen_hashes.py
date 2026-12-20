"""Check that the published files still match the 6 hashes in frozen_manifest.json."""
import hashlib
import inspect
import json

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
ok = 0
for k, v in checks.items():
    good = v == m["hashes"][k]
    ok += good
    print(k, "OK" if good else "MISMATCH")
print(f"{ok}/{len(checks)} hashes OK")
