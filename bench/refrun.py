"""Reference runner: runs buggy and correct programs on each test input.

Runs in its own child process (python3 -I) so that a hanging or crashing
program cannot take the harness down. It reports, per input: the outcome of
the buggy run, the executed physical lines, the line-event count, the
traceback lines, and the last stdout line. Nothing here depends on the engine.

usage: refrun.py INPUT.json OUTPUT.json
"""
import contextlib
import io
import json
import signal
import sys
import traceback

PROG = "<program>"          # filename given to compile(); the tracer filters on it
LINE_CAP = 500_000          # line events before a run counts as a hang
WALL_SECONDS = 5            # wall-clock backup for a hang


class Hang(BaseException):
    """Not an Exception, so a program's `except Exception` cannot swallow it."""


def norm(x):
    """Tuples become lists, recursively, so JSON lists compare equal to tuples."""
    if isinstance(x, (list, tuple)):
        return [norm(i) for i in x]
    if isinstance(x, dict):
        return {k: norm(v) for k, v in x.items()}
    return x


def passes(status, ns, item):
    """The test's own oracle: exact equality, float tolerance, or no error (graph tests)."""
    if status != "ok":
        return False
    mode = item["mode"]
    if mode == "no_error":
        return True
    try:
        value = ns.get("_whence_result")
        if mode == "approx_abs":        # pytest.approx(expected, abs=input[-1])
            return abs(value - item["expected"]) <= item["tol"]
        return norm(value) == norm(item["expected"])
    except Exception:
        return False


def run_one(source, item):
    """Run one source. Returns a dict describing the outcome."""
    counter = {"events": 0}
    executed = set()

    def tracer(frame, event, arg):
        if frame.f_code.co_filename != PROG:
            return None
        if event == "line":
            counter["events"] += 1
            executed.add(frame.f_lineno)
            if counter["events"] > LINE_CAP:
                raise Hang()
        return tracer

    def on_alarm(signum, frame):
        raise Hang()

    code = compile(source, PROG, "exec")
    ns = {"__name__": "__main__"}
    out = io.StringIO()
    status, exc_type, exc_msg, tb_lines = "ok", None, None, []
    signal.signal(signal.SIGALRM, on_alarm)
    signal.setitimer(signal.ITIMER_REAL, WALL_SECONDS)
    sys.settrace(tracer)
    saved_stdin = sys.stdin
    sys.stdin = io.StringIO("")          # programs get empty stdin (input() reads nothing)
    try:
        with contextlib.redirect_stdout(out):
            exec(code, ns)
    except Hang:
        status = "hang"
    except BaseException as e:  # the program's own exception: a crash
        status = "raised"
        exc_type = type(e).__name__
        exc_msg = str(e)[:200]
        tb_lines = [f.lineno for f in traceback.extract_tb(e.__traceback__)
                    if f.filename == PROG]
    finally:
        sys.settrace(None)
        sys.stdin = saved_stdin
        signal.setitimer(signal.ITIMER_REAL, 0)
    passed = passes(status, ns, item)
    lines = out.getvalue().splitlines()
    return {
        "status": status,
        "passes": passed,
        "exc_type": exc_type,
        "exc_msg": exc_msg,
        "tb_lines": tb_lines,
        "executed": sorted(executed),
        "line_events": counter["events"],
        "stdout_last": lines[-1] if lines else None,
    }


def main():
    with open(sys.argv[1]) as fh:
        job = json.load(fh)
    results = []
    for item in job["items"]:
        correct = run_one(item["correct"], item)
        if not correct["passes"]:
            results.append({"index": item["index"], "usable": False,
                            "correct": correct, "buggy": None})
            continue
        buggy = run_one(item["buggy"], item)
        results.append({"index": item["index"], "usable": True,
                        "correct": {"status": correct["status"]},
                        "buggy": buggy})
    with open(sys.argv[2], "w") as fh:
        json.dump({"items": results}, fh)


if __name__ == "__main__":
    main()
