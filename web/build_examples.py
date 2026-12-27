"""Traces every example program and writes web/examples.json for the page.

Run from anywhere: python3 web/build_examples.py
Each example gets the trace of one real run, the thread's start (the printed number the user
clicks, as {event, name}), and the answers to "why did this line not run?" for every line that
never ran, so the page never waits for Python to answer a faded line.
"""
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from whence.engine import trace, why, why_not  # noqa: E402

# id -> the printed line to click, the number on it, and the read that the number came from.
# The read name is picked by hand after looking at the real reads; build() checks it exists.
TARGETS = {
    "shop_bill": ("Ravi", "89.25", "bill_total()"),
    "train_timetable": ("102", "48", "journey_minutes()"),
    "cricket_averages": ("Arjun", "43.33", "average"),
    "photo_booking": ("Rohit", "28000", "price"),
    "electricity_bill": ("day 15", "1300.0", "total"),
    "parking_fee": ("MH-12", "35", "car_report()"),
}
# Electricity: the slice of 1300.0 cannot reach the late-fee settings (the fee branch never ran).
# Its cause shows up only through the faded line 12, so that is checked separately.
WHY_NOT_CHECK = {"electricity_bill": (12, 3)}  # (never-run line, line that must be in its answer)
STDIN = {
    "photo_booking": "Ananya,gold,1\nRohit,gold,3\nDeepa,basic,2\nVikram,royal,2\n",
    "electricity_bill": "120:12 80:9 200:15\n",
}


def find_start(t, label, number, name):
    """The one printed line that has the label and the number as a whole token."""
    joined = {}
    for piece in t["stdout"]:
        joined[piece["event"]] = joined.get(piece["event"], "") + piece["text"]
    token = re.compile(r"(?<![\w.-])" + re.escape(number) + r"(?![\w.])")
    hits = [eid for eid, text in joined.items() if label in text and token.search(text)]
    if len(hits) != 1:
        raise SystemExit(f"start for {label!r} {number!r}: expected one printed line, found {hits}")
    eid = hits[0]
    if name not in [r["name"] for r in t["events"][eid]["reads"]]:
        raise SystemExit(f"start for {label!r}: read {name!r} not on event {eid}")
    return {"event": eid, "name": name}


def not_ran_answers(source, t):
    """why_not for each non-blank, non-comment line that never ran."""
    ran = set(t["executed_lines"])
    out = {}
    for n, text in enumerate(source.split("\n"), start=1):
        if n in ran or not text.strip() or text.strip().startswith("#"):
            continue
        answer = why_not(source, t, n)
        out[str(n)] = {"reason": answer["reason"], "event": answer["event"]}
    return out


def build(index_path, out_path):
    examples_dir = os.path.dirname(index_path)
    with open(index_path, encoding="utf-8") as f:
        index = json.load(f)
    result = []
    for entry in index:
        name = entry["id"]
        with open(os.path.join(examples_dir, entry["file"]), encoding="utf-8") as f:
            source = f.read()
        stdin = STDIN.get(name, entry.get("stdin", ""))
        t = trace(source, stdin, 20000)
        if t["error"] or t["truncated"]:
            raise SystemExit(f"{name}: run failed or truncated: {t['error']} {t['truncated']}")

        label, number, read = TARGETS[name]
        start = find_start(t, label, number, read)
        thread = why(t, start["event"], start["name"])
        ran = sorted(set(t["executed_lines"]))
        print(f"{name}: start event {start['event']} ({read}) slice lines {thread['lines']}")
        print(f"    executed lines {ran}")
        if entry["cause_line"] in thread["lines"]:
            print(f"    cause line {entry['cause_line']}: in the slice")
        else:
            print(f"    cause line {entry['cause_line']}: NOT in the slice")
            if name not in WHY_NOT_CHECK:
                raise SystemExit(f"{name}: cause line missing from the slice")

        answers = not_ran_answers(source, t)
        if name in WHY_NOT_CHECK:
            line, expect = WHY_NOT_CHECK[name]
            event = answers[str(line)]["event"]
            lines = why(t, event)["lines"]
            if expect not in lines:
                raise SystemExit(f"{name}: line {line} answer does not reach line {expect}")
            print(f"    why not line {line}: event {event} slice contains line {expect}")

        result.append({
            "id": name, "title": entry["title"], "hook": entry["hook"], "stdin": stdin,
            "source": source, "trace": t, "start": start,
            "number": number, "cause_line": entry["cause_line"], "not_ran": answers,
        })

    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False)
    print(f"wrote {out_path} with {len(result)} examples")


if __name__ == "__main__":
    build(os.path.join(ROOT, "examples", "index.json"), os.path.join(ROOT, "web", "examples.json"))
