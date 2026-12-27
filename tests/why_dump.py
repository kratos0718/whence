"""Prints the engine's why() for every event and every read name of every example, as JSON.

tests/why_check.cjs compares these answers with the page's why() on the same traces.
"""
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from whence.engine import why  # noqa: E402
from whence.rank import rank  # noqa: E402

with open(os.path.join(ROOT, "web", "examples.json"), encoding="utf-8") as f:
    examples = json.load(f)

out = {}
for ex in examples:
    t = ex["trace"]
    answers = {}
    for e in t["events"]:
        for name in [None] + sorted({r["name"] for r in e["reads"]}):
            w = why(t, e["id"], name)
            edges = sorted({json.dumps([x["from"], x["to"], x["name"], x["type"]], separators=(",", ":"), ensure_ascii=False)
                            for x in w["edges"]})
            answers[f"{e['id']}|{name or ''}"] = {"events": w["events"], "lines": w["lines"], "edges": edges,
                                               "rank": [n for n in rank(ex["source"], t, e["id"], name) if n in set(w["lines"])]}
    out[ex["id"]] = answers
print(json.dumps(out, ensure_ascii=False))
