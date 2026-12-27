"""Engine runner: calls trace() and why() of one engine file on one source.

Runs in its own child process (python3 -I) with a time limit set by the
parent. Checks the trace shape before using it, so that a malformed result
is reported as a tool failure instead of being sliced.

usage: enginerun.py INPUT.json OUTPUT.json
input keys: engine (path), source, stdin, max_events, criterion ("auto" or "last")
"""
import importlib.util
import json
import sys
import traceback


def fail(out_path, message):
    with open(out_path, "w") as fh:
        json.dump({"ok": False, "tool_error": message}, fh)


def check_trace(t):
    """Raise ValueError if the trace does not match the contract's shape."""
    for key in ("ok", "truncated", "error", "stdout", "executed_lines", "events"):
        if key not in t:
            raise ValueError(f"trace missing key {key!r}")
    if not isinstance(t["events"], list) or not isinstance(t["stdout"], list):
        raise ValueError("events and stdout must be lists")
    for e in t["events"]:
        if not isinstance(e.get("id"), int) or not isinstance(e.get("line"), int):
            raise ValueError("event without integer id or line")


def main():
    with open(sys.argv[1]) as fh:
        job = json.load(fh)
    out_path = sys.argv[2]
    try:
        spec = importlib.util.spec_from_file_location("whence_engine", job["engine"])
        engine = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(engine)
        t = engine.trace(job["source"], job["stdin"], job["max_events"])
        check_trace(t)
        if job["criterion"] == "last":
            # hang case: the last event the engine recorded before the cut-off
            if not t["events"]:
                return fail(out_path, "hang case: trace has no events")
            target, kind = max(e["id"] for e in t["events"]), "hang"
        elif t["error"] is not None and t["error"].get("event") is not None:
            target, kind = t["error"]["event"], "crash"
        elif t["stdout"]:
            target, kind = t["stdout"][-1]["event"], "wrong"
        else:
            target, kind = None, None
        why_lines, why_events = [], 0
        if target is not None:
            w = engine.why(t, target)
            if not isinstance(w.get("lines"), list) or not all(isinstance(x, int) for x in w["lines"]):
                raise ValueError("why() result has no integer 'lines' list")
            why_lines = w["lines"]
            why_events = len(w.get("events", []))
    except Exception:
        return fail(out_path, traceback.format_exc()[-1500:])
    with open(out_path, "w") as fh:
        json.dump({
            "ok": True,
            "truncated": t["truncated"],
            "error": t["error"],
            # one stdout entry per write: join the writes that belong to the last print
            "stdout_last": "".join(s["text"] for s in t["stdout"]
                                   if t["stdout"] and s["event"] == t["stdout"][-1]["event"]) or None,
            "executed_lines": t["executed_lines"],
            "target": target,
            "target_kind": kind,
            "why_lines": why_lines,
            "why_events": why_events,
        }, fh)


if __name__ == "__main__":
    main()
