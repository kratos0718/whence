#!/usr/bin/env python3
"""Whence benchmark: runs QuixBugs Python programs through an engine and scores the slices.

The rules are in bench/README.md; this file implements them.

    python3 bench/run.py QUIXBUGS_PATH [--engine FILE] [--limit S] [--out FILE] [--only a,b]

One child process runs at a time (sequential), at nice level 10.
"""
import argparse
import ast
import difflib
import io
import json
import os
import re
import statistics
import subprocess
import sys
import tempfile
import tokenize
from pathlib import Path

BENCH = Path(__file__).resolve().parent
DEFAULT_ENGINE = BENCH.parent / "whence" / "engine.py"
MAX_EVENTS = 20000          # the engine contract's default
DRIVER = (
    "_whence_result = {name}(*{args})\n"
    "if hasattr(_whence_result, \"__next__\"):\n"
    "    _whence_result = list(_whence_result)\n"
    "print(_whence_result)\n"
)
SKIP_TOKENS = {tokenize.COMMENT, tokenize.NL, tokenize.INDENT, tokenize.DEDENT,
               tokenize.ENDMARKER}


def logical_lines(text):
    """(start line, normalised text) for each logical line; docstrings and comments dropped."""
    out, toks = [], []
    for tok in tokenize.generate_tokens(io.StringIO(text).readline):
        if tok.type in SKIP_TOKENS:
            continue
        if tok.type != tokenize.NEWLINE:
            toks.append(tok)
            continue
        # a bare string statement is a docstring; drop it
        if toks and not (len(toks) == 1 and toks[0].type == tokenize.STRING):
            out.append((toks[0].start[0], " ".join(t.string for t in toks)))
        toks = []
    return out


def classify_fix(buggy_text, correct_text):
    """Return (kind, faulty physical line). kind is counted, missing_line, or an exclusion."""
    b = logical_lines(buggy_text)
    c = logical_lines(correct_text)
    ops = [o for o in difflib.SequenceMatcher(
        None, [t for _, t in b], [t for _, t in c], autojunk=False).get_opcodes()
        if o[0] != "equal"]
    if not ops:
        return "no-diff", None
    if len(ops) != 1:
        return "multi-line-fix", None
    tag, i1, i2, j1, j2 = ops[0]
    if tag == "replace" and i2 - i1 == 1 and j2 - j1 == 1:
        return "counted", b[i1][0]
    if tag == "insert" and j2 - j1 == 1:
        return "missing_line", None
    return "multi-line-fix", None


def statement_map(text):
    """Physical line -> first line of its statement. Compound statements map only their header."""
    m = {}
    for node in ast.walk(ast.parse(text)):          # outer statements come first
        if not isinstance(node, ast.stmt):
            continue
        body = getattr(node, "body", None)
        if isinstance(body, list) and body and isinstance(body[0], ast.stmt):
            last = body[0].lineno - 1
        else:
            last = node.end_lineno
        for line in range(node.lineno, max(last, node.lineno) + 1):
            m.setdefault(line, node.lineno)
    return m


def docstring_lines(text):
    """Physical lines of bare string statements (docstrings). They run as events but are not code."""
    lines = set()
    for node in ast.walk(ast.parse(text)):
        if (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
                and isinstance(node.value.value, str)):
            lines.update(range(node.lineno, node.end_lineno + 1))
    return lines


def json_items(name, buggy_text, correct_text, json_path, test_path):
    """One item per JSON test case. Float tolerance is supported only in the exact form sqrt uses."""
    mode = "eq"
    if test_path.exists() and "approx" in test_path.read_text():
        if "pytest.approx(expected, abs=input_data[-1])" not in test_path.read_text():
            return None, "float-tolerance"
        mode = "approx_abs"
    items = []
    for i, line in enumerate(json_path.read_text().splitlines()):
        if not line.strip():
            continue
        args, expected = json.loads(line)
        items.append({"index": i, "name": repr(args),
                      "buggy": build_source(buggy_text, name, args),
                      "correct": build_source(correct_text, name, args),
                      "expected": expected, "mode": mode,
                      "tol": args[-1] if mode == "approx_abs" else None})
    return items, None


def test_items(buggy_text, correct_text, node_text, test_path):
    """Graph programs: one item per test function in test_<name>.py.

    Each item is the module setup, the test function, and a call to it. The
    oracle is the test's own assert: the test passes if it raises nothing.
    Program lines stay 1..N; node.py and the test code come after them.
    """
    test_text = test_path.read_text()
    tree = ast.parse(test_text)
    setup, tests = [], []
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        if isinstance(node, ast.If) and "pytest" in ast.unparse(node.test):
            continue                      # the use_correct switch
        if isinstance(node, ast.FunctionDef) and node.name.startswith("test"):
            tests.append(node)
        else:
            setup.append(ast.get_source_segment(test_text, node))
    setup_text = "\n\n".join(setup)
    items = []
    for i, fn in enumerate(tests):
        body = ast.get_source_segment(test_text, fn)
        def build(program_text):
            return (program_text.rstrip("\n") + "\n\n" + node_text.rstrip("\n") + "\n\n"
                    + setup_text + "\n\n" + body + "\n\n" + fn.name + "()\n")
        items.append({"index": i, "name": fn.name, "buggy": build(buggy_text),
                      "correct": build(correct_text), "expected": None,
                      "mode": "no_error", "tol": None})
    return items


def build_source(program_text, name, args):
    """Program lines are 1..N; the driver starts at N+2."""
    body = program_text.rstrip("\n")
    return body + "\n\n" + DRIVER.format(name=name, args=repr(args))


def program_length(text):
    return len(text.rstrip("\n").splitlines())


def call_child(script, job, limit):
    """Run one child (python3 -I) with a time limit. Returns (result dict or None, error text or None)."""
    with tempfile.TemporaryDirectory() as tmp:
        job_path = os.path.join(tmp, "job.json")
        out_path = os.path.join(tmp, "out.json")
        with open(job_path, "w") as fh:
            json.dump(job, fh)
        try:
            proc = subprocess.run(
                [sys.executable, "-I", str(script), job_path, out_path],
                cwd=tmp, timeout=limit, capture_output=True, text=True)
        except subprocess.TimeoutExpired:
            return None, "timeout"
        if not os.path.exists(out_path):
            return None, "no-output: " + proc.stderr.strip()[-300:]
        with open(out_path) as fh:
            return json.load(fh), None


def process(name, quix, engine, limit):
    """Return one result entry for a program (counted, missing_line, hang, or excluded)."""
    entry = {"name": name}

    def excluded(reason):
        entry.update(category="excluded", reason=reason)
        return entry

    buggy_path = quix / "python_programs" / f"{name}.py"
    correct_path = quix / "correct_python_programs" / f"{name}.py"
    json_path = quix / "json_testcases" / f"{name}.json"
    test_path = quix / "python_testcases" / f"test_{name}.py"
    if not correct_path.exists():
        return excluded("no-correct-version")
    buggy_text = buggy_path.read_text()
    correct_text = correct_path.read_text()
    fix, fault_line = classify_fix(buggy_text, correct_text)
    if fix in ("multi-line-fix", "no-diff"):
        return excluded(fix)
    if json_path.exists():
        items, reason = json_items(name, buggy_text, correct_text, json_path, test_path)
        if reason:
            return excluded(reason)
    elif test_path.exists():
        node_text = (quix / "python_programs" / "node.py").read_text()
        items = test_items(buggy_text, correct_text, node_text, test_path)
    else:
        return excluded("needs-test-code-inputs")
    ref, err = call_child(BENCH / "refrun.py", {"items": items}, 120)
    if err:
        return excluded("reference-" + err.split(":")[0])

    usable = [it for it in ref["items"] if it["usable"]]
    if not usable:
        print(f"WARNING {name}: the correct version passes no test input", file=sys.stderr)
        return excluded("oracle-never-passes")
    failing = [it for it in usable if not it["buggy"]["passes"]]
    if not failing:
        return excluded("no-failing-input")
    non_hang = [it for it in failing if it["buggy"]["status"] != "hang"]
    pick = min(non_hang or failing,
               key=lambda it: (it["buggy"]["line_events"], it["index"]))
    ref_bug = pick["buggy"]
    kind = {"hang": "hang", "raised": "crash"}.get(ref_bug["status"], "wrong")
    if fix == "missing_line":
        category = "missing_line"
    else:
        category = "hang" if kind == "hang" else "counted"

    source = items[pick["index"]]["buggy"]
    shown = items[pick["index"]]["name"]
    eng, eng_err = call_child(BENCH / "enginerun.py", {
        "engine": str(engine), "source": source, "stdin": "",
        "max_events": MAX_EVENTS,
        "criterion": "last" if kind == "hang" else "auto"}, limit)

    # statement-level measures: program code lines only, docstrings removed, one mapping
    n_lines = program_length(buggy_text)
    doc = docstring_lines(buggy_text)
    smap = statement_map(buggy_text)

    def code_line(line):
        """Program code line -> its statement line; None for driver, test, node.py or docstring lines."""
        if 1 <= line <= n_lines and line not in doc:
            return smap.get(line, line)
        return None

    def code_set(lines):
        return {c for c in (code_line(l) for l in lines) if c is not None}

    fault_stmt = code_line(fault_line) if fault_line else None
    ref_exec = code_set(ref_bug["executed"])
    ref_tb = code_set(ref_bug["tb_lines"])

    miss, slice_lines, eng_agree, outside = None, set(), None, None
    if eng_err:
        miss = "tool:" + eng_err.split(":")[0]
    elif not eng.get("ok"):
        miss = "tool:" + (eng.get("tool_error") or "error").strip().splitlines()[-1][:120]
    else:
        miss = mismatch(kind, eng, ref_bug)
    if miss is None:
        slice_lines = code_set(eng["why_lines"])
        eng_agree = code_set(eng["executed_lines"]) == ref_exec
        outside = len({l for l in eng["why_lines"] if code_line(l) is None})

    entry.update(
        category=category, kind=kind, fault_line=fault_line, fault_stmt=fault_stmt,
        program_lines=n_lines, input_index=pick["index"], input=shown,
        usable_inputs=len(usable), failing_inputs=len(failing),
        answered=miss is None, miss_reason=miss,
        hit=(fault_stmt in slice_lines) if (miss is None and fault_stmt) else (False if fault_stmt else None),
        fault_executed=(fault_stmt in ref_exec) if fault_stmt else None,
        slice_size=len(slice_lines) if miss is None else 0,
        outside_in_slice=outside,
        executed_size=len(ref_exec),
        traceback_size=len(ref_tb) if kind == "crash" else None,
        traceback_hit=((fault_stmt in ref_tb) if fault_stmt else None) if kind == "crash" else None,
        ratio=(len(slice_lines) / len(ref_exec)) if (miss is None and ref_exec) else None,
        engine_executed_agree=eng_agree,
    )
    return entry


def mismatch(kind, eng, ref_bug):
    """Return a miss reason if the engine did not reproduce the reference failure, else None."""
    if eng.get("target_kind") is None:
        return "no-target" + (" (truncated)" if eng.get("truncated") else "")
    if kind == "crash":
        if eng["target_kind"] != "crash":
            return "reproduction-mismatch: engine saw no error"
        if (eng["error"] or {}).get("type") != ref_bug["exc_type"]:
            return "reproduction-mismatch: error type"
    elif kind == "wrong":
        if eng["target_kind"] != "wrong" or eng.get("error") is not None:
            return "reproduction-mismatch: engine did not finish"
        if norm_out(eng.get("stdout_last")) != norm_out(ref_bug["stdout_last"]):
            return "reproduction-mismatch: output text"
    else:
        if not eng.get("truncated"):
            return "reproduction-mismatch: engine finished a hang"
    return None


def norm_out(text):
    return re.sub(r"0x[0-9a-fA-F]+", "0x?", (text or "").strip())


def med(values):
    values = [v for v in values if v is not None]
    return statistics.median(values) if values else None


def summarize(entries):
    counted = [e for e in entries if e["category"] == "counted"]
    hang = [e for e in entries if e["category"] == "hang"]
    missing = [e for e in entries if e["category"] == "missing_line"]
    excluded = [e for e in entries if e["category"] == "excluded"]
    reasons = {}
    for e in excluded:
        reasons[e["reason"]] = reasons.get(e["reason"], 0) + 1
    def miss_counts(rows):
        out = {}
        for e in rows:
            if e["miss_reason"]:
                key = e["miss_reason"].split(" (")[0].split(":")[0]   # tool, reproduction-mismatch, no-target
                out[key] = out.get(key, 0) + 1
        return out
    answered = [e for e in counted if e["answered"]]
    crash = [e for e in counted if e["kind"] == "crash"]
    wrong = [e for e in counted if e["kind"] == "wrong"]
    return {
        "counted": {
            "programs": len(counted),
            "hits": sum(1 for e in counted if e["hit"]),
            "hit_rate": round(sum(1 for e in counted if e["hit"]) / len(counted), 3) if counted else None,
            "fault_executed": sum(1 for e in counted if e["fault_executed"]),
            "answered": len(answered),
            "engine_executed_agree": sum(1 for e in answered if e["engine_executed_agree"]),
            "median_slice": med([e["slice_size"] for e in answered]),
            "median_executed": med([e["executed_size"] for e in answered]),
            "median_ratio": round(med([e["ratio"] for e in answered]), 3) if med([e["ratio"] for e in answered]) is not None else None,
            "crash": {"programs": len(crash), "hits": sum(1 for e in crash if e["hit"]),
                      "traceback_hits": sum(1 for e in crash if e["traceback_hit"]),
                      "median_slice": med([e["slice_size"] for e in crash if e["answered"]]),
                      "median_traceback": med([e["traceback_size"] for e in crash])},
            "wrong": {"programs": len(wrong), "hits": sum(1 for e in wrong if e["hit"]),
                      "median_slice": med([e["slice_size"] for e in wrong if e["answered"]])},
            "misses_by_kind": miss_counts(counted),
        },
        "hang": {"programs": len(hang), "hits": sum(1 for e in hang if e["hit"]),
                 "answered": sum(1 for e in hang if e["answered"]),
                 "misses_by_kind": miss_counts(hang)},
        "missing_line": {"programs": len(missing), "answered": sum(1 for e in missing if e["answered"]),
                         "misses_by_kind": miss_counts(missing),
                         "median_slice": med([e["slice_size"] for e in missing if e["answered"]]),
                         "median_executed": med([e["executed_size"] for e in missing if e["answered"]])},
        "excluded": {"programs": len(excluded), "reasons": reasons},
    }


def print_table(entries, summary):
    cols = ["program", "category", "kind", "fault", "hit", "fault_exec", "slice", "executed", "ratio", "traceback", "tb_hit", "miss"]
    rows = []
    for e in entries:
        if e["category"] == "excluded":
            rows.append([e["name"], "excluded: " + e["reason"]] + [""] * 10)
            continue
        ratio = f"{e['ratio']:.2f}" if e.get("ratio") is not None else ""
        rows.append([e["name"], e["category"], e["kind"], str(e["fault_line"] or "-"),
                     "" if e["hit"] is None else str(e["hit"]),
                     "" if e["fault_executed"] is None else str(e["fault_executed"]),
                     str(e["slice_size"]), str(e["executed_size"]), ratio,
                     "" if e.get("traceback_size") is None else str(e["traceback_size"]),
                     "" if e.get("traceback_hit") is None else str(e["traceback_hit"]),
                     e["miss_reason"] or ""])
    widths = [max(len(str(r[i])) for r in rows + [cols]) for i in range(len(cols))]
    fmt = "  ".join("{:<%d}" % w for w in widths)
    print(fmt.format(*cols))
    print(fmt.format(*["-" * w for w in widths]))
    for r in rows:
        print(fmt.format(*r))
    print()
    print(json.dumps(summary, indent=2))


def quixbugs_commit(quix):
    try:
        out = subprocess.run(["git", "-C", str(quix), "rev-parse", "HEAD"],
                             capture_output=True, text=True, timeout=10)
        return out.stdout.strip() or None
    except (OSError, subprocess.TimeoutExpired):
        return None


def main():
    p = argparse.ArgumentParser()
    p.add_argument("quixbugs", help="path to the QuixBugs checkout")
    p.add_argument("--engine", default=str(DEFAULT_ENGINE))
    p.add_argument("--limit", type=float, default=10.0, help="seconds per engine call")
    p.add_argument("--out", default=str(BENCH / "results.json"))
    p.add_argument("--only", default="", help="comma-separated program names (for testing)")
    args = p.parse_args()

    quix = Path(args.quixbugs).resolve()
    engine = Path(args.engine).resolve()
    if not (quix / "python_programs").is_dir():
        sys.exit(f"not a QuixBugs checkout: {quix}")
    if not engine.is_file():
        sys.exit(f"engine not found: {engine}")
    os.nice(10)

    names = sorted(p.stem for p in (quix / "python_programs").glob("*.py")
                   if not p.stem.endswith("_test") and p.stem != "node")
    if args.only:
        wanted = set(args.only.split(","))
        names = [n for n in names if n in wanted]
    entries = []
    for name in names:
        entry = process(name, quix, engine, args.limit)
        entries.append(entry)
        print(f"{name}: {entry['category']}", file=sys.stderr)

    summary = summarize(entries)
    result = {
        # Output metadata only: record the checkout's folder name and the engine's
        # project-relative path, not absolute machine paths.
        "settings": {"quixbugs": quix.name, "quixbugs_commit": quixbugs_commit(quix),
                     "engine": os.path.relpath(engine, Path(__file__).resolve().parent.parent),
                     "engine_limit_s": args.limit,
                     "max_events": MAX_EVENTS, "reference_line_cap": 500000, "wall_s": 5},
        "summary": summary,
        "programs": entries,
    }
    with open(args.out, "w") as fh:
        json.dump(result, fh, indent=2)
    print_table(entries, summary)


if __name__ == "__main__":
    main()
