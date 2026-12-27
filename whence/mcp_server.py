"""whence MCP server: answers "why?" for coding agents, over stdio.

Speaks JSON-RPC 2.0 (one message per line) with the standard library only.
Supports the current protocol revision (2026-07-28: per-request _meta and
server/discover) and the older initialize handshake (2025-11-25, 2025-06-18).

WARNING: the tools RUN the program they are given, with this user's
permissions, in a child process with a time limit. This is not a sandbox.
The folder check limits only the files named by path. Source text is run as it is, so a
program given as source can read any file this user can read.
Limits that are documented, not fixed: a program that starts its own session (setsid, or
Popen with start_new_session) can outlive the time limit; requests run one at a time, so a
slow run delays the replies behind it.

Run it with the folder of the program as the working directory:
    python3 -I /path/to/whence/mcp_server.py
"""
import json
import math
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

PROTOCOL_MODERN = "2026-07-28"
PROTOCOL_LEGACY = ("2025-11-25", "2025-06-18")
KEY_VERSION = "io.modelcontextprotocol/protocolVersion"
KEY_CAPS = "io.modelcontextprotocol/clientCapabilities"
SERVER_INFO = {"name": "whence", "version": "0.1.0"}
RUN_WARNING = ("Runs the program it is given, with this user's permissions, "
               "in a child process with a time limit. It is not a sandbox.")
INSTRUCTIONS = ("whence answers why a value, or a crash, came out the way it did. "
                + RUN_WARNING + " Pass source text (run as it is, not checked), or a file "
                "path inside the folder the server was started in.")

TIME_LIMIT = float(os.environ.get("WHENCE_MCP_TIMEOUT", "10"))
MAX_SOURCE = 200_000        # characters of program text
MAX_STDIN = 100_000         # characters of stdin text
MAX_MESSAGE = 1_000_000     # bytes in one JSON-RPC line
MAX_ANSWER_LINES = 40
MAX_ANSWER_CHARS = 4000
MAX_RESULT_FILE = 5_000_000
ROOT = ""                   # set in main(): the folder the server was started in


class ToolError(Exception):
    """A tool failed because of its input or the program. Sent as isError."""


class RpcError(Exception):
    """A protocol-level error, sent as a JSON-RPC error object."""

    def __init__(self, code, message, data=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


# ---------------------------------------------------------------- JSON-RPC

def _result(req_id, result, modern):
    if modern:  # only current-revision requests get the modern result fields
        result = {"resultType": "complete", **result}
        result.setdefault("_meta", {})["io.modelcontextprotocol/serverInfo"] = SERVER_INFO
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _is_modern(params):
    meta = params.get("_meta") if isinstance(params, dict) else None
    return isinstance(meta, dict) and meta.get(KEY_VERSION) is not None


def _error(req_id, code, message, data=None):
    err = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": err}


def _valid_request_id(value):
    """Requests need a string or integer id; null is not allowed."""
    return isinstance(value, str) or (isinstance(value, int) and not isinstance(value, bool))


def _refuse_constant(name):
    raise ValueError(f"{name} is not JSON")


def _finite_float(text):
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("number out of range")
    return value


def handle_line(raw):
    """Return the reply dict for one incoming line, or None if none is due."""
    if not raw.strip():
        return None
    if len(raw) > MAX_MESSAGE:
        return _error(None, -32600, "Invalid request: message too large.")
    try:
        msg = json.loads(raw.decode("utf-8"), parse_constant=_refuse_constant, parse_float=_finite_float)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return _error(None, -32700, "Parse error: the line is not valid JSON.")
    if not isinstance(msg, dict):
        return _error(None, -32600, "Invalid request: expected a JSON object.")
    req_id = msg.get("id")
    if msg.get("jsonrpc") != "2.0":
        return _error(req_id if _valid_request_id(req_id) else None, -32600,
                      'Invalid request: "jsonrpc" must be "2.0".')
    if "method" not in msg:
        if "result" in msg or "error" in msg:
            return None  # a reply to something we never sent
        return _error(req_id if _valid_request_id(req_id) else None, -32600,
                      "Invalid request: no method.")
    if "id" not in msg:
        return None  # a notification is never answered
    method = msg["method"]
    if not isinstance(method, str) or not _valid_request_id(req_id):
        return _error(req_id if _valid_request_id(req_id) else None, -32600,
                      "Invalid request.")
    try:
        params = msg.get("params")
        return _result(req_id, dispatch(method, params), _is_modern(params))
    except RpcError as exc:
        return _error(req_id, exc.code, exc.message, exc.data)
    except Exception as exc:  # keep the server alive whatever happens
        print(f"whence-mcp internal error: {exc!r}", file=sys.stderr, flush=True)
        return _error(req_id, -32603, "Internal error.")


def dispatch(method, params):
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise RpcError(-32602, "params must be an object.")
    if method == "initialize":  # legacy handshake; carries no per-request metadata
        return _initialize(params)
    _check_request_meta(method, params)
    if method == "server/discover":
        return _discover()
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": TOOLS, "ttlMs": 3600000, "cacheScope": "public"}
    if method == "tools/call":
        return _call_tool(params)
    raise RpcError(-32601, f"Method not found: {method}")


def _discover():
    return {
        "supportedVersions": [PROTOCOL_MODERN],
        "capabilities": {"tools": {}},
        "_meta": {"io.modelcontextprotocol/serverInfo": SERVER_INFO},
        "instructions": INSTRUCTIONS,
        "ttlMs": 3600000,
        "cacheScope": "public",
    }


INITIALIZED = False  # set by the legacy handshake; per process, as the legacy protocol is


def _initialize(params):
    global INITIALIZED
    INITIALIZED = True
    asked = params.get("protocolVersion")
    version = asked if asked in PROTOCOL_LEGACY else PROTOCOL_LEGACY[0]
    return {
        "protocolVersion": version,
        "capabilities": {"tools": {}},
        "serverInfo": SERVER_INFO,
        "instructions": INSTRUCTIONS,
    }


def _check_request_meta(method, params):
    """Modern requests name their version and capabilities in _meta.

    A request with no version in _meta is a legacy request: it is accepted only
    after initialize (ping always is). A request that names a version we lack
    gets -32022; a modern request without clientCapabilities gets -32602.
    """
    meta = params.get("_meta")
    if not isinstance(meta, dict) or meta.get(KEY_VERSION) is None:
        if not INITIALIZED and method != "ping":
            raise RpcError(-32602, "Send initialize first, or name the protocol version in _meta.")
        return
    asked = meta[KEY_VERSION]
    if asked != PROTOCOL_MODERN:
        raise RpcError(-32022, "Unsupported protocol version",
                       {"supported": [PROTOCOL_MODERN], "requested": asked})
    if not isinstance(meta.get(KEY_CAPS), dict):
        raise RpcError(-32602, f"Missing required _meta field: {KEY_CAPS}")


def _call_tool(params):
    name = params.get("name")
    args = params.get("arguments")
    if args is None:
        args = {}
    if not isinstance(name, str) or name not in TOOL_FUNCTIONS:
        raise RpcError(-32602, f"Unknown tool: {name}")
    if not isinstance(args, dict):
        raise RpcError(-32602, "arguments must be an object.")
    try:
        text, is_error = TOOL_FUNCTIONS[name](args), False
    except ToolError as exc:
        text, is_error = str(exc), True
    return {
        "content": [{"type": "text", "text": _cap(text)}],
        "isError": is_error,
    }


def _lines(text):
    """Lines the way the engine counts them: CR LF, CR and LF end a line; nothing else does."""
    lines = re.split(r"\r\n|\r|\n", text)
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def _cap(text):
    lines = _lines(text)
    if len(lines) > MAX_ANSWER_LINES:
        hidden = len(lines) - MAX_ANSWER_LINES
        lines = lines[:MAX_ANSWER_LINES] + [f"... {hidden} more lines not shown."]
    out = "\n".join(lines)
    if len(out) > MAX_ANSWER_CHARS:
        out = out[:MAX_ANSWER_CHARS] + "\n... answer cut short."
    return out


# ---------------------------------------------------------------- inputs

def _check_keys(args, allowed):
    extra = sorted(set(args) - set(allowed))
    if extra:
        raise ToolError(f"Unknown argument(s): {', '.join(extra)}. "
                        f"Allowed: {', '.join(sorted(allowed))}.")


def _read_inside_root(path):
    """Return (text, folder) for a file inside ROOT, or raise ToolError."""
    if not isinstance(path, str) or not path or "\0" in path:
        raise ToolError("path must be a non-empty string without NUL bytes.")
    try:
        full = Path(os.path.realpath(os.path.join(ROOT, path)))
        if not full.is_relative_to(ROOT):
            raise ToolError("path is outside the folder the server was started in.")
        if not full.is_file():
            raise ToolError("path is not a file inside that folder.")
        if full.stat().st_size > MAX_SOURCE:
            raise ToolError("file is too large to run as a program.")
        text = full.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        raise ToolError("file is not valid UTF-8 text.")
    except (OSError, ValueError):
        raise ToolError("path cannot be read.")
    return text, str(full.parent)


def _program_args(args):
    """Return (source, stdin, folder). Exactly one of source or path is required."""
    has_source, has_path = "source" in args, "path" in args
    if has_source == has_path:
        raise ToolError("Give exactly one of source or path.")
    if has_source:
        source = args["source"]
        if not isinstance(source, str):
            raise ToolError("source must be a string.")
        folder = ROOT
    else:
        source, folder = _read_inside_root(args["path"])
    if len(source) > MAX_SOURCE:
        raise ToolError("source is too long.")
    stdin = args.get("stdin", "")
    if not isinstance(stdin, str):
        raise ToolError("stdin must be a string.")
    if len(stdin) > MAX_STDIN:
        raise ToolError("stdin is too long.")
    return source, stdin, folder


def _int_arg(args, key, required=False):
    if key not in args:
        if required:
            raise ToolError(f"{key} is required.")
        return None
    value = args[key]
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ToolError(f"{key} must be a whole number, 1 or more.")
    return value


def _str_arg(args, key, limit=200):
    if key not in args:
        return None
    value = args[key]
    if not isinstance(value, str) or not value or len(value) > limit:
        raise ToolError(f"{key} must be a non-empty string of at most {limit} characters.")
    return value


# ---------------------------------------------------------------- child process

def _kill_group(proc):
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    proc.wait()


def _read_answer(path):
    """The child's answer as a dict, or None. A FIFO, a symlink, a huge or broken file gives None:
    the open never waits for a writer, and the file is checked before it is read."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    except OSError:
        return None
    with os.fdopen(fd, "rb") as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_RESULT_FILE:
            return None
        data = f.read(MAX_RESULT_FILE + 1)
    try:
        answer = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    if not isinstance(answer, dict) or not isinstance(answer.get("ok"), bool):
        return None
    if answer["ok"] and not isinstance(answer.get("text"), str):
        return None
    return answer


def _run_child(op, source, stdin, folder, **extra):
    """Run one engine call in a child process and return its answer text.

    The child gets no stdin, and its stdout and stderr go to /dev/null, so
    user output can never corrupt protocol messages or fill memory. The
    answer comes back through a file. The child runs in its own process
    group, so a timeout kills everything it started.
    """
    work = tempfile.mkdtemp(prefix="whence-mcp-")
    try:
        req_path = os.path.join(work, "request.json")
        res_path = os.path.join(work, "result.json")
        request = {"op": op, "source": source, "stdin": stdin,
                   "folder": folder, "limit": TIME_LIMIT, **extra}
        with open(req_path, "w", encoding="utf-8") as f:
            json.dump(request, f)
        proc = subprocess.Popen(
            [sys.executable, "-I", "-B", os.path.abspath(__file__),
             "--worker", req_path, res_path],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, cwd=ROOT, start_new_session=True)
        try:
            proc.wait(timeout=TIME_LIMIT)
        except subprocess.TimeoutExpired:
            raise ToolError(f"The program did not finish within {TIME_LIMIT:g} "
                            "seconds, so it was stopped. No answer.")
        finally:
            _kill_group(proc)  # also reaps any grandchildren left behind
        answer = _read_answer(res_path)
        if answer is None:
            raise ToolError("The program stopped without an answer. It may have "
                            "called exit or crashed the interpreter "
                            f"(exit code {proc.returncode}).")
        if not answer.get("ok"):
            raise ToolError(str(answer.get("error", "whence could not answer.")))
        return answer["text"]
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _worker_main(req_path, res_path):
    """Child side: run the engine on the request and write the answer file."""
    with open(req_path, encoding="utf-8") as f:
        req = json.load(f)
    os.nice(10)  # be polite to the machine: one run at a time, at low priority
    signal.alarm(math.ceil(req["limit"]) + 2)  # last line of defence against a hang
    # The folder holding the whence package goes first, so the engine copy is used.
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    sys.argv = ["program.py"]  # the program sees its own argv, not this server's
    try:
        from whence import engine
        sys.path[0] = req["folder"]  # the program's folder first, so sibling imports work
        text = WORKER_OPS[req["op"]](engine, req)
        answer = {"ok": True, "text": text}
    except Miss as exc:
        answer = {"ok": False, "error": str(exc)}
    except Exception as exc:
        answer = {"ok": False, "error": f"whence could not answer: {type(exc).__name__}: {exc}"}
    tmp = res_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(answer, f)
    os.replace(tmp, res_path)


# ---------------------------------------------------------------- tools

SOURCE_KEYS = ("source", "path", "stdin")


def _tool_why_value(args):
    _check_keys(args, SOURCE_KEYS + ("line", "name", "output"))
    line = _int_arg(args, "line")
    name = _str_arg(args, "name")
    output = _str_arg(args, "output", limit=2000)
    if output is not None and (line is not None or name is not None):
        raise ToolError("Give output on its own, or line and/or name, not both.")
    source, stdin, folder = _program_args(args)
    return _run_child("why_value", source, stdin, folder,
                      line=line, name=name, output=output)


def _tool_why_not_run(args):
    _check_keys(args, SOURCE_KEYS + ("line",))
    line = _int_arg(args, "line", required=True)
    source, stdin, folder = _program_args(args)
    return _run_child("why_not_run", source, stdin, folder, line=line)


def _tool_why_crash(args):
    _check_keys(args, SOURCE_KEYS)
    source, stdin, folder = _program_args(args)
    return _run_child("why_crash", source, stdin, folder)


_SOURCE_PROPS = {
    "source": {"type": "string", "description": "Python source code to run. Give exactly one of source or path."},
    "path": {"type": "string", "description": "Python file inside the folder the server was started in. Give exactly one of source or path."},
    "stdin": {"type": "string", "description": "Text given to the program on stdin. Default empty."},
}
TOOLS = [
    {
        "name": "why_value",
        "description": ("Explain why a value came out as it did in one run, by tracing the "
                        "lines that produced it. Pick the spot with output (text the program "
                        "printed), or line and/or name. With none, the last printed text is "
                        "used. If a line should have run but did not, use why_not_run. " + RUN_WARNING),
        "inputSchema": {
            "type": "object",
            "properties": {
                **_SOURCE_PROPS,
                "line": {"type": "integer", "minimum": 1, "description": "Line number of the value to explain."},
                "name": {"type": "string", "description": "Variable name to explain."},
                "output": {"type": "string", "description": "Printed text to explain, e.g. the wrong total. Use alone."},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "why_not_run",
        "description": ("Explain why a line never ran in one run. " + RUN_WARNING),
        "inputSchema": {
            "type": "object",
            "properties": {
                **_SOURCE_PROPS,
                "line": {"type": "integer", "minimum": 1, "description": "Line number that did not run."},
            },
            "required": ["line"],
            "additionalProperties": False,
        },
    },
    {
        "name": "why_crash",
        "description": ("Explain how a run that raised an error got to the crash. " + RUN_WARNING),
        "inputSchema": {
            "type": "object",
            "properties": dict(_SOURCE_PROPS),
            "additionalProperties": False,
        },
    },
]

TOOL_FUNCTIONS = {
    "why_value": _tool_why_value,
    "why_not_run": _tool_why_not_run,
    "why_crash": _tool_why_crash,
}


# ---------------------------------------------------------------- engine answers (child side)
# Each takes (engine, request) and returns the answer text. Miss means "nothing to
# answer": it is sent back as a tool error, not as an answer.

MAX_EVENTS = 20000       # the step limit in the engine's trace()
MAX_STEPS = 20           # distinct source lines shown per answer
MAX_STEP_CHARS = 120     # characters of one step's text
LIMIT_NOTE = (f"The run hit the step limit ({MAX_EVENTS}), so the answer may be "
              "incomplete. Try a smaller input.")


class Miss(Exception):
    """The question does not match anything in this run. Sent as a tool error."""


def _where(err):
    return f" on line {err['line']}" if err.get("line") else ""


def _short(text, limit=200):
    return text if len(text) <= limit else text[:limit] + "..."


def _status(trace):
    notes = []
    if trace["error"]:
        notes.append(f"The run stopped with {trace['error']['type']}{_where(trace['error'])}.")
    if trace["truncated"]:
        notes.append(LIMIT_NOTE)
    return " ".join(notes)


def _miss(message, trace):
    status = _status(trace)
    return Miss(message + (" " + status if status else ""))


def _require_started(trace):
    if trace["error"] and not trace["events"]:
        err = trace["error"]
        raise Miss(f"The program stopped before any statement ran: {err['type']}"
                   f"{_where(err)}: {_short(err['message'])}")


def _code(src_lines, line):
    if 1 <= line <= len(src_lines):
        return src_lines[line - 1].strip()[:80]
    return ""


def _clean(text, line):
    """Drop memory addresses and the engine's empty-value marker; drop a repeated 'line N'."""
    text = re.sub(r" at 0x[0-9a-fA-F]+", "", text)
    text = re.sub(r" \(\)(?= and |$)", "", text)
    prefix = f"line {line} "
    if text.startswith(prefix):
        text = text[len(prefix):]
    return _short(text, MAX_STEP_CHARS)


def _step_lines(src_lines, steps):
    """One entry per source line, nearest cause first, with a repeat count."""
    order, groups = [], {}
    for step in steps:
        line = step["line"]
        if line not in groups:
            order.append(line)
            groups[line] = [0, _clean(step["text"], line)]
        groups[line][0] += 1
    out = []
    for line in order[:MAX_STEPS]:
        count, text = groups[line]
        repeat = f" (x{count})" if count > 1 else ""
        code = _code(src_lines, line)
        out.append(f"- line {line}: {text}{repeat}" + (f"  | {code}" if code else ""))
    if len(order) > MAX_STEPS:
        out.append(f"... {len(order) - MAX_STEPS} more lines not shown.")
    return out


def _fed_by_if_hidden(steps, limit=15):
    """The full line list, only when the step list will hide some lines."""
    lines = sorted({s["line"] for s in steps})
    if len(lines) <= MAX_STEPS:
        return []
    shown = ", ".join(str(n) for n in lines[:limit])
    more = len(lines) - limit
    return ["Lines that fed it: " + shown + (f" and {more} more" if more > 0 else "")]


def _run(engine, req):
    return engine.trace(req["source"], stdin=req["stdin"], max_events=MAX_EVENTS)


def _touches(ev, name):
    return any(r["name"] == name for r in ev["reads"]) or any(w["name"] == name for w in ev["writes"])


def _name_for(ev, name):
    """Explain only the reads of name, when this event reads it; else the whole slice."""
    if name is not None and any(r["name"] == name for r in ev["reads"]):
        return name
    return None


def _printed_text(stdout):
    """Full printed text, and (start, end, event) for each write fragment."""
    full, spans, pos = "", [], 0
    for item in stdout:
        text = item["text"]
        spans.append((pos, pos + len(text), item["event"]))
        full += text
        pos += len(text)
    return full, spans


def _event_at(spans, index):
    for start, end, event in spans:
        if start <= index < end:
            return event
    return None


def _pick_value_event(trace, req):
    """Return (event id, how it was chosen, name to explain or None)."""
    events = trace["events"]
    output, line, name = req.get("output"), req.get("line"), req.get("name")
    if output is not None:
        full, spans = _printed_text(trace["stdout"])
        pos = full.rfind(output)
        if pos < 0:
            raise _miss(f"No printed text contains {_short(output, 60)!r}.", trace)
        event = _event_at(spans, pos + len(output) - 1)
        if event is None:
            raise _miss(f"The printed text {_short(output, 60)!r} was not made by a traced statement.", trace)
        return event, f"last printed text {_short(output, 60)!r}", None
    if line is not None:
        runs = [e for e in events if e["line"] == line]
        if not runs:
            raise _miss(f"Line {line} did not run in this run. Use why_not_run to ask why.", trace)
        if name is not None:
            runs = [e for e in runs if _touches(e, name)]
            if not runs:
                raise _miss(f"Line {line} did not read or write {name}.", trace)
        ev = runs[-1]
        return ev["id"], f"last run of line {line}, of {len(runs)}", _name_for(ev, name)
    if name is not None:
        writes = [e for e in events if any(w["name"] == name for w in e["writes"])]
        if not writes:
            raise _miss(f"No statement wrote {name} in this run.", trace)
        ev = writes[-1]
        return ev["id"], f"last write to {name}", _name_for(ev, name)
    for item in reversed(trace["stdout"]):
        if item["text"].strip() and item["event"] is not None:
            return item["event"], "last printed text", None
    if not events:
        raise _miss("The program ran no traced statements.", trace)
    return events[-1]["id"], "last statement that ran", None


def _answer_why_value(engine, req):
    trace = _run(engine, req)
    _require_started(trace)
    event, how, name = _pick_value_event(trace, req)
    steps = engine.explain(trace, event, name)
    head = [f"Explaining line {trace['events'][event]['line']} ({how})."]
    if trace["error"]:
        head.append(f"The run stopped with {trace['error']['type']}{_where(trace['error'])}.")
    if trace["truncated"]:
        head.append(LIMIT_NOTE)
    return "\n".join(head + _fed_by_if_hidden(steps) + _step_lines(_lines(req["source"]), steps))


def _answer_why_not_run(engine, req):
    line = req["line"]
    src_lines = _lines(req["source"])
    if line > len(src_lines):
        raise Miss(f"The program has only {len(src_lines)} lines.")
    trace = _run(engine, req)
    _require_started(trace)
    result = engine.why_not(req["source"], trace, line)
    reason = result["reason"]
    if trace["truncated"] and reason != f"line {line} ran":
        reason = "Cannot be sure, the run hit the step limit first. " + reason
    out = [f"Line {line}: {reason}."]
    if result["event"] is not None:
        out += _step_lines(src_lines, engine.explain(trace, result["event"]))
    return "\n".join(out)


def _answer_why_crash(engine, req):
    trace = _run(engine, req)
    src_lines = _lines(req["source"])
    err = trace["error"]
    if err is None:
        if trace["truncated"]:
            return (f"The run did not crash, but it hit the step limit ({MAX_EVENTS}) "
                    "and was cut short.")
        return "The run did not crash."
    head = [f"Crash: {err['type']}{_where(err)}: {_short(err['message'])}"]
    if trace["truncated"]:
        head.append(LIMIT_NOTE)
    if err["event"] is None:
        return "\n".join(head + ["No statement ran before the error."])
    steps = engine.explain(trace, err["event"])
    return "\n".join(head + _fed_by_if_hidden(steps) + _step_lines(src_lines, steps))


WORKER_OPS = {
    "why_value": _answer_why_value,
    "why_not_run": _answer_why_not_run,
    "why_crash": _answer_why_crash,
}


# ---------------------------------------------------------------- main loop

def main():
    global ROOT
    if len(sys.argv) == 4 and sys.argv[1] == "--worker":
        _worker_main(sys.argv[2], sys.argv[3])
        return
    ROOT = os.path.realpath(os.getcwd())
    print(f"whence MCP server on {ROOT}. {RUN_WARNING}", file=sys.stderr, flush=True)
    stream = sys.stdin.buffer
    while True:
        raw = stream.readline(MAX_MESSAGE + 1)  # at most one byte over the limit is held in memory
        if not raw:
            break
        if len(raw) > MAX_MESSAGE and not raw.endswith(b"\n"):
            _skip_to_newline(stream)
            reply = _error(None, -32600, "Invalid request: message too large.")
        else:
            reply = handle_line(raw)
        if reply is not None:
            sys.stdout.buffer.write(json.dumps(reply, allow_nan=False).encode("utf-8") + b"\n")
            sys.stdout.buffer.flush()


def _skip_to_newline(stream):
    """Reads and drops the rest of an oversized line, in small chunks."""
    while True:
        chunk = stream.readline(65536)
        if not chunk or chunk.endswith(b"\n"):
            return


if __name__ == "__main__":
    main()
