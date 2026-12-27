"""pytest --why: after the run, shows the chain of file:line steps behind each failing test.

Without --why this plugin does nothing. With --why, each failing test is run once more in a child
pytest process under the tracer (whence.project). The child only explains the failure: the results
of the real run are never changed, and the explanation is added to the failure as one more section.
The test body runs again, so its side effects (files written, requests sent) happen twice.

Use it with: pytest -p whence.pytest_plugin --why
"""
import ast
import json
import shutil
import os
import signal
import subprocess
import sys
import tempfile

import pytest

from whence.engine import _NOT_DATA, Recorder, _show
from whence.project import chain, event_at, install, locate

CHILD_ENV = "WHENCE_CHILD_OUT"   # set only in the child run: path of its JSON result
ROOT_ENV = "WHENCE_ROOT"         # project root of the child run
TIMEOUT = float(os.environ.get("WHENCE_TIMEOUT", 60))  # seconds for one traced rerun
MAX_EVENTS = 50000               # the child stops recording after this many events
STEPS = 12                       # chain length shown per failure
UNREADABLE = "the traced rerun wrote an unreadable result"


# ---- child run: pytest started by --why, traces one test and writes its result ----

_CHILD = {}


@pytest.hookimpl(tryfirst=True)
def pytest_load_initial_conftests(early_config, parser, args):
    """Installs the tracer before conftest files and test modules are imported."""
    if os.environ.get(CHILD_ENV):
        rec = Recorder(MAX_EVENTS)
        _CHILD.update(rec=rec, result=None)
        install(os.environ[ROOT_ENV], rec)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_makereport(item, call):
    report = yield
    if _CHILD and report.when == "call":
        # upto: the events made before the test body failed. Teardown code runs later and must not
        # be taken for the failing line.
        result = {"outcome": report.outcome, "exc_type": None, "file": None, "line": None, "upto": None,
                  "shown": {}}
        if call.excinfo is not None:
            exc = call.excinfo.value
            file, line = locate(exc)
            result.update(exc_type=type(exc).__name__, file=file, line=line,
                          upto=len(_CHILD["rec"].events),
                          shown=_shown_values(exc, os.environ[ROOT_ENV]))
        _CHILD["result"] = result
    return report


def pytest_sessionfinish(session):
    if not _CHILD:
        return
    rec = _CHILD["rec"]
    data = dict(_CHILD.get("result") or {"outcome": None}, events=rec.events, truncated=rec.truncated)
    with open(os.environ[CHILD_ENV], "w") as fh:
        json.dump(data, fh)


# ---- parent run: collects failures and adds the explanation at the end ----

class _WhyReport:
    def __init__(self, config):
        self.config = config
        self.failed = []     # one failing report per test
        self.seen = set()    # nodeids already in self.failed
        self.types = {}      # nodeid -> exception class name raised in the test body
        self.values = {}     # nodeid -> {name: text} shown by the failing line in this run

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_makereport(self, item, call):
        report = yield
        if call.when == "call" and call.excinfo is not None:
            exc = call.excinfo.value
            self.types[item.nodeid] = type(exc).__name__
            self.values[item.nodeid] = _shown_values(exc, str(self.config.rootpath))
        return report

    def pytest_runtest_logreport(self, report):
        if report.failed and report.nodeid not in self.seen:
            self.seen.add(report.nodeid)
            self.failed.append(report)

    def pytest_sessionfinish(self, session):
        for report in self.failed:
            try:
                text = _explain_failure(self.config, report, self.types.get(report.nodeid),
                                        self.values.get(report.nodeid, {}))
            except Exception as exc:  # an explanation must never cost the user the test summary
                text = f"whence --why: traced rerun of {report.nodeid}\n" \
                       f"could not trace: internal error ({type(exc).__name__}: {exc})"
            report.sections.append(("whence --why", text))


def pytest_addoption(parser):
    parser.addoption("--why", action="store_true", default=False,
                     help="after a failure, show the traced chain of file:line steps behind it "
                          "(runs each failing test once more, so its side effects happen again)")


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config):
    if os.environ.get(CHILD_ENV):
        # The child never writes the user's own reports (junit XML, log file).
        config.option.xmlpath = None
        config.option.log_file = os.devnull
    elif config.getoption("why"):
        config.pluginmanager.register(_WhyReport(config), "whence-why")


def _child_args(config):
    """The parent's options, without --why and without the test paths."""
    return [a for a in config.invocation_params.args if a != "--why" and a not in config.args]


def _kill_group(proc):
    """Kills the child and everything in its process group. A process that starts its own session
    is not in this group, so it can outlive the time limit (a documented limit, not fixed)."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    proc.wait()


def _read_result(path, exit_code):
    """The child's result dict, or a reason string. Never raises on a broken file."""
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError:
        data = b""
    if not data:
        return f"the traced rerun crashed (exit code {exit_code}) before it wrote a result"
    try:
        result = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return UNREADABLE
    if not isinstance(result, dict) or "outcome" not in result or not isinstance(result.get("events"), list):
        return UNREADABLE
    return result


def _rerun(config, nodeid):
    """Runs one test in a child pytest under the tracer. Returns its result dict, or a reason string.

    The child gets one work folder: its result file, its cache and its temp files. The folder is
    removed afterwards, and the user's own cache and temp folders are never touched.
    """
    root = os.path.realpath(str(config.rootpath))
    work = tempfile.mkdtemp(prefix="whence-")
    try:
        out = os.path.join(work, "result.json")
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # folder that holds whence/
        env = dict(os.environ, **{CHILD_ENV: out, ROOT_ENV: root})
        env["PYTHONPATH"] = os.pathsep.join(filter(None, [here, os.environ.get("PYTHONPATH")]))
        cmd = [sys.executable, "-m", "pytest", "-p", "whence.pytest_plugin", *_child_args(config),
               "-q", "--rootdir", root]
        if config.inipath:
            cmd += ["-c", str(config.inipath)]
        # These come last, so they win over anything forwarded (--basetemp would wipe the user's folder)
        cmd += ["-o", f"cache_dir={os.path.join(work, 'cache')}", f"--basetemp={os.path.join(work, 'tmp')}",
                nodeid]
        # Own process group, and no pipes: nothing the child starts can keep this call waiting.
        proc = subprocess.Popen(cmd, cwd=root, env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                start_new_session=True)
        try:
            proc.wait(timeout=TIMEOUT)
        except subprocess.TimeoutExpired:
            return f"the traced rerun did not finish within {TIMEOUT:g} s"
        finally:
            _kill_group(proc)
        return _read_result(out, proc.returncode)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _shown_values(exc, root):
    """Text of each plain name and name.attribute on the failing line, as the suite saw them.
    Returns {} rather than raise: this runs inside the user's test report."""
    try:
        return _shown_values_or_raise(exc, os.path.realpath(root))
    except Exception:
        return {}


def _shown_values_or_raise(exc, root):
    """Only values that can be read without running code are kept (names, and attributes stored on
    the object itself). The same text is made for the rerun, so the two can be compared."""
    found = None
    tb = exc.__traceback__
    while tb is not None:
        name = tb.tb_frame.f_code.co_filename
        if os.path.realpath(name).startswith(root + os.sep):
            found = tb
        tb = tb.tb_next
    if found is None:
        return {}
    frame, lineno = found.tb_frame, found.tb_lineno
    try:
        with open(frame.f_code.co_filename, encoding="utf-8") as fh:
            tree = ast.parse(fh.read())
    except (OSError, SyntaxError, ValueError):
        return {}
    spans = [n for n in ast.walk(tree) if isinstance(n, ast.stmt) and n.lineno <= lineno <= n.end_lineno]
    if not spans:
        return {}
    stmt = min(spans, key=lambda n: n.end_lineno - n.lineno)  # the innermost statement on that line
    values = {}
    for node in ast.walk(stmt):
        if isinstance(node, ast.Name) and _lookup(frame, node.id)[0]:
            value = _lookup(frame, node.id)[1]
            if not isinstance(value, _NOT_DATA):  # modules, functions and classes are not data
                values[node.id] = _show(value)
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            found, base = _lookup(frame, node.value.id)
            attrs = getattr(base, "__dict__", None) if found else None
            if isinstance(attrs, dict) and node.attr in attrs:
                values[f"{node.value.id}.{node.attr}"] = _show(attrs[node.attr])
    return values


def _lookup(frame, name):
    """(found, value) for a name in the frame's locals, then its module globals."""
    if name in frame.f_locals:
        return True, frame.f_locals[name]
    if name in frame.f_globals:
        return True, frame.f_globals[name]
    return False, None


def _first_difference(suite, rerun):
    """(name, suite text, rerun text) for the first name the two snapshots show differently, or None.
    A name that only one side has counts as a difference."""
    for name in sorted(set(suite) | set(rerun)):
        if suite.get(name) != rerun.get(name):
            return name, suite.get(name, "<not there>"), rerun.get(name, "<not there>")
    return None


def _explain_failure(config, report, expected, shown):
    """The text shown under one failure: the chain, or the reason it cannot be traced."""
    head = f"whence --why: traced rerun of {report.nodeid}"
    if report.when != "call":
        return f"{head}\ncould not trace: the failure is in setup or teardown (fixtures), not in the test body"
    if getattr(report, "context", None) is not None:
        return f"{head}\ncould not trace: a subtest failed; whence --why traces whole tests, not subtests"
    if expected is None:
        return (f"{head}\ncould not trace: the test failed without raising an exception "
                f"(for example xfail(strict=True) passed), so there is no failing line")
    got = _rerun(config, report.nodeid)
    if isinstance(got, str):
        return f"{head}\ncould not trace: {got}"
    if got["truncated"]:
        return f"{head}\ncould not trace: the trace reached the limit of {MAX_EVENTS} events"
    if got["outcome"] is None:
        return f"{head}\ncould not trace: the rerun did not run the test (deselected, or collection failed)"
    if got["outcome"] == "passed":
        return (f"{head}\ncould not trace: the test passed when rerun under the tracer, "
                f"so it depends on state, time or order")
    if got["exc_type"] != expected:
        return (f"{head}\ncould not trace: the rerun failed differently "
                f"(got {got['exc_type']}, expected {expected})")
    events = got["events"]
    start = event_at(events, got["file"], got["line"], got["upto"]) if got["file"] else None
    if start is None:
        return (f"{head}\ncould not trace: no traced statement at the failing line "
                f"(the code there is outside the project, or not instrumented)")
    diff = _first_difference(shown, got.get("shown", {}))
    if diff:
        name, suite, rerun = diff
        return (f"{head}\ncould not trace: the suite and the rerun disagree about {name} "
                f"({suite} in the suite, {rerun} in the rerun), so the test depends on order, state, "
                f"randomness or a temporary path, and no chain is shown")
    root = os.path.realpath(str(config.rootpath))
    lines = [head]
    for i, step in enumerate(chain({"events": events}, start, STEPS), 1):
        where = os.path.relpath(step["file"], root)
        lines.append(f"  {i}. {where}:{step['line']}  {step['text']}")
    return "\n".join(lines)
