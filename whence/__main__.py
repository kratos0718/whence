"""Command line: python3 -m whence FILE [--line N]

Runs FILE, then explains in the terminal the crash or the last printed line: the chain of lines
that really produced it during this run. With --line N it explains why line N did not run.
"""
import argparse
import os
import sys

from .engine import explain, trace, why, why_not
from .rank import rank

MAX_STEPS = 25  # a loop can put hundreds of events in a slice; the rest stay in why()


FIRST = 5  # how many likely lines to name before the full chain


def _print_first(source, trace_result, event):
    """The lines to read first. A guess from the shape of the run, not proof."""
    here = trace_result["events"][event]["line"]
    reached = set(why(trace_result, event)["lines"]) - {here}
    lines = [n for n in rank(source, trace_result, event) if n in reached][:FIRST]
    if len(reached) > FIRST:  # a short chain needs no shortlist
        print(f"Check these lines first (a guess): {', '.join(map(str, lines))}")


def _print_steps(source, trace_result, event):
    """Nearest cause first, one step per program line (the first event on a line is the nearest)."""
    lines = source.splitlines()
    shown = set()
    steps = [s for s in explain(trace_result, event) if not (s["line"] in shown or shown.add(s["line"]))]
    for step in steps[:MAX_STEPS]:
        code = lines[step["line"] - 1].strip() if 0 < step["line"] <= len(lines) else ""
        print(f"  {step['line']:>4} | {code}")
        print(f"       {step['text']}")
    if len(steps) > MAX_STEPS:
        print(f"  ... {len(steps) - MAX_STEPS} more lines took part (whence.why lists them all)")


def _read_stdin(source):
    """Input for input(): a pipe or file is read whole. At a terminal, the user types it and ends with Ctrl-D."""
    if not sys.stdin.isatty():
        return sys.stdin.read()
    if "input(" in source or "stdin" in source:
        print("The program reads input. Type it, then press Ctrl-D:", file=sys.stderr)
        return sys.stdin.read()
    return ""


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python3 -m whence",
                                     description="Explain why a Python program printed or did what it did.")
    parser.add_argument("file", help="the Python program to run")
    parser.add_argument("--line", type=int, help="explain why this line did not run")
    parser.add_argument("--max-events", type=int, default=20000,
                        help="stop tracing after this many events (default 20000)")
    args = parser.parse_args(argv)

    with open(args.file, encoding="utf-8") as f:
        source = f.read()
    sys.path.insert(0, os.path.dirname(os.path.abspath(args.file)))  # imports next to the program

    t = trace(source, _read_stdin(source), args.max_events)
    output = "".join(s["text"] for s in t["stdout"])
    print(output, end="" if output.endswith("\n") or not output else "\n")
    print("--- whence ---")

    error = t["error"]
    if error is not None and error["event"] is None:
        print(f"{error['type']}: {error['message']} (line {error['line']}); the program did not run")
        return 1
    if args.line is not None:
        reason = why_not(source, t, args.line)
        print(f"Line {args.line}: {reason['reason']}")
        if reason["event"] is not None:
            print("Because of:")
            _print_steps(source, t, reason["event"])
    elif error is not None:
        print(f"Crash on line {error['line']}: {error['type']}: {error['message']}")
        _print_first(source, t, error["event"])
        _print_steps(source, t, error["event"])
    elif t["stdout"]:
        lines = output.splitlines()
        print(f"Last printed line: {lines[-1] if lines else ''}")
        _print_first(source, t, t["stdout"][-1]["event"])
        _print_steps(source, t, t["stdout"][-1]["event"])
    else:
        print("The program printed nothing and did not crash. Use --line N to ask about a line.")

    if t["truncated"]:
        print(f"Stopped after {args.max_events} events, so the program may loop forever.")
    return 1 if error is not None else 0


if __name__ == "__main__":
    sys.exit(main())
