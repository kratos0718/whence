"""Trace a whole multi-file project, not one source string.

An import hook instruments every module under one root directory. Modules outside the root (the
standard library, site-packages, a virtual environment) load normally and are never instrumented.
Each event has a "file" field, and why() follows a value from one file into another: a `from m
import x` reads the last write of x in m, and `m.x` reads it through the module's saved state.

Only the import loader is special. The rewritten code is the engine's own (whence.engine).
"""
import importlib
import importlib.abc
import importlib.machinery
import importlib.util
import os
import sys
from collections import deque

from whence.engine import Recorder, _causes, _describe, _instrument, _Out, _Stop

WHENCE_DIR = os.path.dirname(os.path.realpath(__file__))  # the whence package itself
EXCLUDED_DIRS = {"site-packages", "dist-packages", ".venv", "venv"}

_STATE = {}  # set by install(): root, recorder, and the files that were traced or not
_FINDER = None


def _under_root(path):
    """True if path is a project file: under the root, not in a library or environment folder."""
    real = os.path.realpath(path)
    root = _STATE["root"]
    if not real.startswith(root + os.sep) or real.startswith(WHENCE_DIR + os.sep):
        return False
    parts = real[len(root) + 1:].split(os.sep)
    return not EXCLUDED_DIRS & set(parts[:-1])


class _TracedLoader(importlib.machinery.SourceFileLoader):
    """Loads one project module. Its code is rewritten by the engine, then run in the module's own
    namespace. Nothing is read from or written to a .pyc, so instrumented code never gets cached."""

    def exec_module(self, module):
        rec = _STATE["rec"]
        path = os.path.realpath(self.path)
        source = importlib.util.decode_source(self.get_data(self.path))
        try:
            code = compile(_instrument(source, "mod:" + module.__name__), path, "exec", dont_inherit=True)
        except Exception as exc:  # the rewriter cannot handle this file: run it plain, and say so
            _STATE["untraced"].append([path, f"{type(exc).__name__}: {exc}"])
            exec(compile(source, path, "exec", dont_inherit=True), module.__dict__)
            return
        _STATE["traced"].append(path)
        module.__dict__["_W_"] = rec  # the rewritten code reports to this name
        rec.enter("<module>", (), 1, file=path)  # module-level code runs in its own frame
        try:
            exec(code, module.__dict__)
        finally:
            rec.leave()
            # Module state: `m.x` reads the last write of x in this module.
            state = rec._slot(module)
            for name in list(vars(module)):
                ev = rec.last.get(("mod:" + module.__name__, name))
                if ev is not None and not name.startswith("__") and name != "_W_":
                    state.keys[name] = ev


class _Finder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        spec = importlib.machinery.PathFinder.find_spec(fullname, path)
        if spec is None or not spec.origin or not spec.origin.endswith(".py"):
            return None  # packages without __init__, built-ins, extensions: not traced
        if not _under_root(spec.origin):
            return None
        spec.loader = _TracedLoader(fullname, spec.origin)
        return spec


def install(root, rec):
    """Makes imports of project modules under root go through the tracer. rec gets the events."""
    global _FINDER
    _STATE.clear()
    _STATE.update(root=os.path.realpath(root), rec=rec, traced=[], untraced=[])
    _FINDER = _FINDER or _Finder()
    if _FINDER not in sys.meta_path:
        sys.meta_path.insert(0, _FINDER)  # before pytest's assertion rewriter and the normal finders


def uninstall():
    if _FINDER in sys.meta_path:
        sys.meta_path.remove(_FINDER)


def locate(exc):
    """(file, line) of the innermost traced frame in an exception's traceback, else (None, None)."""
    found = (None, None)
    tb = exc.__traceback__
    while tb is not None:
        if tb.tb_frame.f_code.co_filename in _STATE.get("traced", []):
            found = (tb.tb_frame.f_code.co_filename, tb.tb_lineno)
        tb = tb.tb_next
    return found


def event_at(events, file, line, upto=None):
    """Id of the event for file:line, or None.

    The latest event on that exact line wins, but only among the first `upto` events (the events
    made before the failure, so a teardown that reuses the line is ignored). A line inside a
    multi-line statement has no event of its own: then the innermost statement that spans it is used.
    """
    events = events if upto is None else events[:upto]
    for e in reversed(events):
        if e["file"] == file and e["line"] == line:
            return e["id"]
    best = None
    for e in events:
        if e["file"] == file and e["line"] <= line <= e["end_line"]:
            span = e["end_line"] - e["line"]
            if best is None or span <= best[0]:  # the tightest statement; a later event wins a tie
                best = (span, e["id"])
    return None if best is None else best[1]


def trace_project(root, module, max_events=20000):
    """Imports module (dotted name under root) with every project module instrumented.

    Returns the engine's trace shape (ok, truncated, error, stdout, events, executed_lines), plus
    "untraced" (files that could not be instrumented). Each error has file and line as well.
    """
    root = os.path.realpath(root)
    rec = Recorder(max_events)
    before = set(sys.modules)
    install(root, rec)
    out = {"ok": False, "truncated": False, "error": None, "stdout": [],
           "executed_lines": [], "events": [], "untraced": []}
    real_stdout = sys.stdout
    sys.stdout = _Out(rec)  # the program's prints are kept with the event that made them
    sys.path.insert(0, root)
    error = None
    try:
        importlib.import_module(module)
    except _Stop:
        pass  # max_events reached
    except SystemExit as exc:
        if exc.code not in (None, 0):
            error = exc
    except BaseException as exc:
        error = exc
    finally:
        sys.stdout = real_stdout
        sys.path.remove(root)
        uninstall()
        for name in set(sys.modules) - before:  # do not keep traced modules for the next run
            f = getattr(sys.modules[name], "__file__", None)
            if f and _under_root(f):
                del sys.modules[name]

    if error is not None:
        file, line = locate(error)
        message = str(error)
        out["error"] = {"type": type(error).__name__, "message": message, "file": file, "line": line,
                        "event": event_at(rec.events, file, line) if file else rec.begun}
    out["truncated"] = rec.truncated
    out["events"] = rec.events
    out["stdout"] = rec.stdout
    out["executed_lines"] = [list(x) for x in sorted({(e["file"], e["line"]) for e in rec.events})]
    out["untraced"] = _STATE["untraced"]
    out["ok"] = error is None and not rec.truncated
    return out


def chain(trace, event, limit=12):
    """Short chain of the values behind an event: data reads only, nearest first. It skips def and
    import steps, which add noise to the slice but do not carry a value."""
    events = trace["events"]
    steps, seen, queue = [], {event}, deque([event])
    while queue and len(steps) < limit:
        eid = queue.popleft()
        ev = events[eid]
        if eid == event or ev["kind"] not in ("def", "import"):
            shown = dict(ev, reads=[r for r in ev["reads"] if not r["value"].startswith("<")],
                         writes=[w for w in ev["writes"] if not w["value"].startswith("<")])  # no code objects
            steps.append({"file": ev["file"], "line": ev["line"], "text": _describe(shown)})
        for src, edge in _causes(events, eid):
            if edge["type"] == "data" and src not in seen:
                seen.add(src)
                queue.append(src)
    return steps
