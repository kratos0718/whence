"""Tests that talk to the real whence MCP server process over stdio.

Run from plus/mcp with:  python3 -B -m unittest discover -s tests -v
Every read has a timeout, so a frozen server fails the test instead of hanging it.
"""
import json
import os
import re
import select
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.join(os.path.dirname(HERE), "whence", "mcp_server.py")
EXAMPLES = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "examples")
READ_TIMEOUT = 40  # seconds; a reply slower than this counts as a frozen server
META = {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
        "io.modelcontextprotocol/clientCapabilities": {}}

CAUSE_PROGRAM = """\
base = 10
extra = 5
total = base + extra
print(total)
"""


class Server:
    """One running server, with the folder it was started in as its root."""

    def __init__(self, folder, limit="3"):
        env = dict(os.environ, WHENCE_MCP_TIMEOUT=limit)
        self.proc = subprocess.Popen(
            [sys.executable, "-I", SERVER], cwd=folder, env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.buf = b""
        self.next_id = 1

    def send_raw(self, data):
        self.proc.stdin.write(data)
        self.proc.stdin.flush()

    def send(self, method, params=None):
        msg_id = self.next_id
        self.next_id += 1
        msg = {"jsonrpc": "2.0", "id": msg_id, "method": method}
        if params is not None:
            msg["params"] = params
        self.send_raw(json.dumps(msg).encode("utf-8") + b"\n")
        return msg_id

    def recv_line(self):
        fd = self.proc.stdout.fileno()
        while b"\n" not in self.buf:
            ready, _, _ = select.select([fd], [], [], READ_TIMEOUT)
            if not ready:
                raise AssertionError("server did not answer within the read timeout")
            chunk = os.read(fd, 65536)
            if not chunk:
                raise AssertionError("server closed its output")
            self.buf += chunk
        line, self.buf = self.buf.split(b"\n", 1)
        return line

    def recv(self):
        """Next message. Every stdout line must be a valid JSON-RPC 2.0 message."""
        msg = json.loads(self.recv_line().decode("utf-8"))
        assert msg.get("jsonrpc") == "2.0", msg
        assert ("result" in msg) != ("error" in msg), msg
        return msg

    def call(self, method, params=None):
        """Send a request with the current per-request _meta unless the test gives its own."""
        if isinstance(params, dict) or params is None:
            params = dict(params or {})
            params.setdefault("_meta", META)
        msg_id = self.send(method, params)
        reply = self.recv()
        assert reply["id"] == msg_id, reply
        return reply

    def tool(self, name, arguments):
        return self.call("tools/call", {"name": name, "arguments": arguments})

    def close(self):
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        self.proc.stdout.close()


class ServerTestCase(unittest.TestCase):
    limit = "3"

    def setUp(self):
        self.folder = tempfile.mkdtemp(prefix="whence-mcp-test-")
        self.write("cause.py", CAUSE_PROGRAM)
        self.server = Server(self.folder, limit=self.limit)
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        self.server.close()
        shutil.rmtree(self.folder, ignore_errors=True)

    def write(self, name, text):
        with open(os.path.join(self.folder, name), "w", encoding="utf-8") as f:
            f.write(text)

    def text_of(self, reply):
        return reply["result"]["content"][0]["text"]

    def assertOk(self, reply):
        self.assertIn("result", reply, reply)
        self.assertFalse(reply["result"]["isError"], self.text_of(reply))
        return self.text_of(reply)

    def assertToolError(self, reply, fragment=""):
        self.assertIn("result", reply, reply)
        self.assertTrue(reply["result"]["isError"], reply)
        text = self.text_of(reply)
        self.assertIn(fragment, text)
        return text

    def assertStillAlive(self):
        self.assertEqual(self.server.call("ping")["result"]["resultType"], "complete")


class Handshake(ServerTestCase):
    def test_discover_lists_modern_version_and_tools(self):
        reply = self.server.call("server/discover")
        self.assertEqual(reply["result"]["supportedVersions"], ["2026-07-28"])
        self.assertIn("tools", reply["result"]["capabilities"])
        self.assertIn("not a sandbox", reply["result"]["instructions"])
        result = self.server.call("tools/list")["result"]
        self.assertEqual({t["name"] for t in result["tools"]}, {"why_value", "why_not_run", "why_crash"})
        for tool in result["tools"]:
            self.assertIn("not a sandbox", tool["description"])
        self.assertIn("ttlMs", result)
        self.assertEqual(result["cacheScope"], "public")

    def test_results_name_the_server(self):
        result = self.server.call("tools/list")["result"]
        self.assertEqual(result["_meta"]["io.modelcontextprotocol/serverInfo"]["name"], "whence")

    def test_legacy_initialize_echoes_supported_version(self):
        reply = self.server.call("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}})
        self.assertEqual(reply["result"]["protocolVersion"], "2025-06-18")
        reply = self.server.call("initialize", {"protocolVersion": "1900-01-01"})
        self.assertEqual(reply["result"]["protocolVersion"], "2025-11-25")

    def test_unsupported_version_is_refused_on_every_method(self):
        bad = {"_meta": {"io.modelcontextprotocol/protocolVersion": "1900-01-01",
                         "io.modelcontextprotocol/clientCapabilities": {}}}
        for method in ("server/discover", "tools/list", "ping"):
            with self.subTest(method=method):
                reply = self.server.call(method, dict(bad))
                self.assertEqual(reply["error"]["code"], -32022)
                self.assertEqual(reply["error"]["data"]["supported"], ["2026-07-28"])

    def test_modern_request_needs_client_capabilities(self):
        reply = self.server.call("tools/list", {"_meta": {
            "io.modelcontextprotocol/protocolVersion": "2026-07-28"}})
        self.assertEqual(reply["error"]["code"], -32602)

    def test_notifications_get_no_reply(self):
        self.server.send_raw(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
        self.server.send_raw(b'{"jsonrpc":"2.0","method":"notifications/unknown","params":{}}\n')
        msg_id = self.server.send("ping")
        reply = self.server.recv()  # the first thing back must be the ping reply
        self.assertEqual(reply["id"], msg_id)


class MalformedInput(ServerTestCase):
    def test_bad_json_then_valid_request(self):
        self.server.send_raw(b"{not json\n")
        reply = self.server.recv()
        self.assertEqual(reply["error"]["code"], -32700)
        self.assertIsNone(reply["id"])
        self.assertStillAlive()

    def test_bad_utf8_and_deep_nesting(self):
        self.server.send_raw(b"\xff\xfe\n")
        self.assertEqual(self.server.recv()["error"]["code"], -32700)
        self.server.send_raw(b"[" * 200000 + b"\n")  # RecursionError inside json
        self.assertEqual(self.server.recv()["error"]["code"], -32700)
        self.assertStillAlive()

    def test_wrong_shapes(self):
        self.server.send_raw(b"[1,2]\n")
        self.assertEqual(self.server.recv()["error"]["code"], -32600)
        self.server.send_raw(b'{"jsonrpc":"2.0","id":5}\n')  # no method, no result
        self.assertEqual(self.server.recv()["error"]["code"], -32600)
        self.server.send_raw(b'{"jsonrpc":"2.0","id":null,"method":"ping"}\n')  # null id
        self.assertEqual(self.server.recv()["error"]["code"], -32600)
        self.assertEqual(self.server.call("no/such/method")["error"]["code"], -32601)
        self.assertEqual(self.server.call("tools/list", "x")["error"]["code"], -32602)
        self.assertEqual(self.server.call("tools/call", {"name": "nope"})["error"]["code"], -32602)
        self.assertEqual(self.server.call("tools/call", {"name": "why_crash", "arguments": [1]})
                         ["error"]["code"], -32602)
        self.assertStillAlive()

    def test_bad_arguments_are_tool_errors(self):
        self.assertToolError(self.server.tool("why_crash", {}), "Give exactly one")
        self.assertToolError(self.server.tool("why_crash", {"source": "x", "path": "cause.py"}),
                             "Give exactly one")
        self.assertToolError(self.server.tool("why_crash", {"source": 5}), "source must be a string")
        self.assertToolError(self.server.tool("why_not_run", {"source": "x = 1"}), "line is required")
        self.assertToolError(self.server.tool("why_not_run", {"source": "x", "line": 0}), "1 or more")
        self.assertToolError(self.server.tool("why_not_run", {"source": "x", "line": True}), "1 or more")
        self.assertToolError(self.server.tool("why_crash", {"source": "x", "stdin": 3}), "stdin must be")
        self.assertToolError(self.server.tool("why_crash", {"source": "x" * 200001}), "too long")
        self.assertToolError(self.server.tool("why_value", {"source": "x", "name": "y" * 300}),
                             "at most 200")
        self.assertToolError(self.server.tool("why_value", {"source": "x", "variable": "y"}),
                             "Unknown argument(s): variable")
        self.assertToolError(self.server.tool("why_value", {"source": "x", "output": "", "line": 1}),
                             "non-empty")
        self.assertToolError(self.server.tool("why_value", {"source": "x", "output": "1", "line": 1}),
                             "not both")
        self.assertStillAlive()


class Paths(ServerTestCase):
    def test_paths_outside_the_folder_are_refused(self):
        outside = tempfile.mkdtemp(prefix="whence-outside-")
        self.addCleanup(shutil.rmtree, outside, True)
        secret = os.path.join(outside, "secret.py")
        with open(secret, "w", encoding="utf-8") as f:
            f.write("print(1)\n")
        os.symlink(secret, os.path.join(self.folder, "link.py"))
        escape = "../" + os.path.basename(outside) + "/secret.py"
        for path in [escape, secret, "link.py", ".", "missing.py"]:
            with self.subTest(path=path):
                reply = self.server.tool("why_crash", {"path": path})
                self.assertTrue(reply["result"]["isError"], reply)
        text = self.assertToolError(self.server.tool("why_crash", {"path": escape}), "outside the folder")
        self.assertNotIn(outside, text)

    def test_path_inside_the_folder_is_read(self):
        self.assertIn("did not crash", self.assertOk(self.server.tool("why_crash", {"path": "cause.py"})))

    def test_non_utf8_file_is_refused(self):
        with open(os.path.join(self.folder, "bad.py"), "wb") as f:
            f.write(b"\xff\xfe print(1)\n")
        self.assertToolError(self.server.tool("why_crash", {"path": "bad.py"}), "not valid UTF-8")


class Children(ServerTestCase):
    limit = "2"

    def test_hang_is_stopped_and_server_keeps_working(self):
        pid_file = os.path.join(self.folder, "pid.txt")
        kid_file = os.path.join(self.folder, "kid.txt")
        source = (
            "import os, subprocess, time\n"
            f"open({pid_file!r}, 'w').write(str(os.getpid()))\n"
            "kid = subprocess.Popen(['sleep', '60'])\n"
            f"open({kid_file!r}, 'w').write(str(kid.pid))\n"
            "time.sleep(60)  # one statement, so the step limit never stops it\n")
        start = time.time()
        reply = self.server.tool("why_crash", {"source": source})
        self.assertToolError(reply, "did not finish within")
        self.assertLess(time.time() - start, 30)
        self.assertStillAlive()
        for path in (pid_file, kid_file):
            self.assertTrue(os.path.exists(path), f"the program never wrote {path}")
            with open(path, encoding="utf-8") as f:
                pid = int(f.read())
            deadline = time.time() + 5
            while True:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                if time.time() > deadline:
                    self.fail(f"process {pid} from the program is still running")
                time.sleep(0.2)

    def test_endless_loop_stops_at_the_step_limit(self):
        text = self.assertOk(self.server.tool("why_crash", {"source": "while True:\n    pass\n"}))
        self.assertIn("step limit", text)
        self.assertStillAlive()

    def test_huge_output_does_not_block_or_flood(self):
        source = (
            "import os\n"
            "os.write(1, b'z' * 5000000)\n"  # bypasses print: goes straight to fd 1
            "open('after.txt', 'w').write('ok')\n"
            "print('p' * 100000)\n")
        reply = self.server.tool("why_crash", {"source": source})
        self.assertEqual(self.assertOk(reply), "The run did not crash.")
        self.assertTrue(os.path.exists(os.path.join(self.folder, "after.txt")),
                        "the program never reached its last line")
        self.assertLess(len(json.dumps(reply)), 20000)
        self.assertStillAlive()

    def test_os_exit_gives_clear_error(self):
        text = self.assertToolError(self.server.tool("why_crash", {"source": "import os\nos._exit(3)\n"}),
                                    "stopped without an answer")
        self.assertIn("exit code 3", text)
        self.assertStillAlive()

    def test_program_reads_stdin(self):
        source = "import sys\nprint(sys.stdin.read().upper())\n"
        text = self.assertOk(self.server.tool("why_value", {
            "source": source, "stdin": "abc\n", "output": "ABC"}))
        self.assertIn("Explaining line 2", text)
        self.assertStillAlive()

    def test_program_sees_its_own_argv(self):
        text = self.assertOk(self.server.tool("why_value", {
            "source": "import sys\nprint(sys.argv)\n", "output": "['program.py']"}))
        self.assertIn("Explaining line 2", text)

    def test_end_keyword_is_explained_by_its_own_print(self):
        source = "total = 15\nprint(total, end=' ')\nprint()\n"
        text = self.assertOk(self.server.tool("why_value", {"source": source, "output": "15"}))
        self.assertIn("Explaining line 2", text)
        self.assertNotIn("Explaining line 3", text)

    def test_sibling_import_works(self):
        self.write("helper.py", "VALUE = 42\n")
        self.write("main.py", "import helper\nprint(helper.VALUE)\n")
        text = self.assertOk(self.server.tool("why_value", {"path": "main.py", "output": "42"}))
        self.assertIn("Explaining line 2", text)

    def test_long_loop_finishes_in_time(self):
        source = "total = 0\nfor i in range(5000):\n    total += i\nprint(total)\n"
        start = time.time()
        text = self.assertOk(self.server.tool("why_value", {"source": source, "output": "12497500"}))
        self.assertLess(time.time() - start, 20)
        self.assertIn("(x5000)", text)  # the loop body is shown once, with its repeat count
        self.assertIn("- line 1: total became 0", text)

    def test_truncated_why_not_run_is_not_certain(self):
        source = "x = 0\nfor i in range(30000):\n    x += 1\nprint('done')\n"
        text = self.assertOk(self.server.tool("why_not_run", {"source": source, "line": 4}))
        self.assertIn("Cannot be sure", text)

    def test_truncated_miss_mentions_the_step_limit(self):
        source = "x = 0\nfor i in range(30000):\n    x += 1\nprint('done')\n"
        text = self.assertToolError(self.server.tool("why_value", {"source": source, "line": 4}),
                                    "did not run in this run")
        self.assertIn("step limit", text)

    def test_truncated_run_says_so(self):
        source = "x = 0\nfor i in range(30000):\n    x += 1\nprint(x)\n"
        text = self.assertOk(self.server.tool("why_value", {"source": source, "line": 1, "name": "x"}))
        self.assertIn("step limit", text)
        self.assertStillAlive()


class LegacySession(ServerTestCase):
    """A client that never sends _meta: initialize first, then plain requests."""

    def test_full_legacy_session(self):
        self.server.send("tools/list")  # before initialize: refused
        self.assertEqual(self.server.recv()["error"]["code"], -32602)
        self.server.send("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}})
        init = self.server.recv()
        self.assertEqual(init["result"]["protocolVersion"], "2025-06-18")
        self.assertNotIn("resultType", init["result"])
        self.server.send_raw(b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n')
        self.server.send("ping")
        self.assertEqual(self.server.recv()["result"], {})  # exactly {} for legacy clients
        self.server.send("tools/list")
        listed = self.server.recv()["result"]
        self.assertEqual(len(listed["tools"]), 3)
        self.assertNotIn("resultType", listed)
        self.server.send("tools/call", {"name": "why_crash", "arguments": {"path": "cause.py"}})
        reply = self.server.recv()
        self.assertEqual(self.assertOk(reply), "The run did not crash.")
        self.assertNotIn("resultType", reply["result"])


class Answers(ServerTestCase):
    """Real answers. Each names the cause line, so an agent can act on it."""

    def test_why_value_names_the_cause_line(self):
        text = self.assertOk(self.server.tool("why_value", {"path": "cause.py", "name": "total"}))
        self.assertIn("- line 3: total became 15", text)
        self.assertIn("- line 1: base became 10", text)
        self.assertLess(len(text.splitlines()), 41)

    def test_why_value_on_a_printed_line(self):
        text = self.assertOk(self.server.tool("why_value", {"path": "cause.py", "output": "15"}))
        self.assertIn("Explaining line 4", text)
        self.assertIn("- line 3: total became 15", text)

    def test_why_value_on_missing_output_is_a_tool_error(self):
        self.assertToolError(self.server.tool("why_value", {"path": "cause.py", "output": "nope"}),
                             "No printed text contains")

    def test_why_crash_names_the_cause(self):
        text = self.assertOk(self.server.tool("why_crash", {"source": "a = [1, 2]\nb = a[5]\nprint(b)\n"}))
        self.assertIn("Crash: IndexError on line 2", text)
        self.assertIn("- line 2:", text)

    def test_empty_tuple_value_is_kept(self):
        text = self.assertOk(self.server.tool("why_value", {"source": "t = ()\nprint(t)\n", "output": "()"}))
        self.assertIn("- line 1: t became () here", text)

    def test_why_crash_on_clean_run_says_so(self):
        self.assertEqual(self.assertOk(self.server.tool("why_crash", {"path": "cause.py"})),
                         "The run did not crash.")

    def test_why_not_run_names_the_test(self):
        text = self.assertOk(self.server.tool("why_not_run", {"source": "x = 1\nif x > 5:\n    y = 2\n", "line": 3}))
        self.assertIn("the test on line 2 was false", text)

    def test_why_not_run_on_a_line_that_ran(self):
        text = self.assertOk(self.server.tool("why_not_run", {"path": "cause.py", "line": 3}))
        self.assertIn("line 3 ran", text)

    def test_syntax_error_says_the_program_never_started(self):
        self.assertToolError(self.server.tool("why_not_run", {"source": "def (:\n", "line": 1}),
                             "stopped before any statement ran")


KNOWN_GAP = "electricity_bill"  # see test_known_gap_electricity_bill


class TeamExamples(ServerTestCase):
    """The team's own examples: the cause line must appear in the explanation."""

    def _example(self, entry):
        with open(os.path.join(EXAMPLES, entry["file"]), encoding="utf-8") as f:
            source = f.read()
        shown = re.search(r"\d+(?:\.\d+)?", entry["click"]).group(0)
        return self.server.tool("why_value", {
            "source": source, "stdin": entry["stdin"], "output": shown})

    def test_examples_point_at_their_cause_line(self):
        with open(os.path.join(EXAMPLES, "index.json"), encoding="utf-8") as f:
            entries = json.load(f)
        for entry in entries:
            if entry["id"] == KNOWN_GAP:
                continue
            with self.subTest(example=entry["id"]):
                text = self.assertOk(self._example(entry))
                self.assertIn(f"- line {entry['cause_line']}:", text)
        self.assertStillAlive()

    def test_electricity_fee_line_points_at_the_false_test(self):
        # why_value cannot show this bug: the printed total is explained by line 9,
        # and the branch that skipped line 12 is not in its slice. why_not_run can.
        with open(os.path.join(EXAMPLES, "electricity_bill.py"), encoding="utf-8") as f:
            source = f.read()
        text = self.assertOk(self.server.tool("why_not_run", {
            "source": source, "stdin": "120:12 80:9 200:15\n", "line": 12}))
        self.assertIn("the test on line 10 was false", text)
        self.assertIn("- line 3:", text)  # the setting it compares with


if __name__ == "__main__":
    unittest.main()
