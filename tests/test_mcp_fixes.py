"""Tests for the MCP server fixes found in review. Each test names the review problem it covers."""
import glob
import json
import os
import stat
import subprocess
import tempfile
import time
import unittest

from test_mcp_server import META, ServerTestCase


class FrozenAnswer(ServerTestCase):
    def test_answer_that_is_a_fifo_does_not_freeze_the_server(self):
        """Review problem 10: a FIFO named as the answer file blocked the server forever."""
        # The answer file does not exist yet while the program runs: the program makes it a FIFO
        # in the server's work folder, then exits without writing an answer.
        self.write("fifo.py", (
            "import glob, os, tempfile\n"
            "work = glob.glob(os.path.join(tempfile.gettempdir(), 'whence-mcp-*'))\n"
            "newest = max(work, key=os.path.getmtime)  # this request's folder, made just before the run\n"
            "os.mkfifo(os.path.join(newest, 'result.json'))\n"
            "os._exit(0)\n"))
        reply = self.server.tool("why_crash", {"path": "fifo.py"})
        self.assertToolError(reply, "without an answer")
        self.assertStillAlive()


class LongLine(ServerTestCase):
    def test_oversized_line_is_refused_once_and_server_stays_up(self):
        """Review problem 13: an oversized line was read whole before its size was checked.
        The memory of the server is sampled while the line is still open: it must stay small."""
        self.server.send_raw(b"x" * 50_000_000)  # no newline yet: the server must not keep all of it
        time.sleep(0.5)
        rss_kb = int(subprocess.check_output(["ps", "-o", "rss=", "-p", str(self.server.proc.pid)]))
        self.assertLess(rss_kb, 40_000, f"server holds {rss_kb} KB for one line")
        self.server.send_raw(b"\n")
        reply = self.server.recv()
        self.assertEqual(reply["error"]["code"], -32600)
        self.assertStillAlive()


class Protocol(ServerTestCase):
    def test_nan_and_infinite_numbers_are_refused_as_parse_errors(self):
        """Review problem 16: a NaN or 1e999 version was echoed back as bare NaN or Infinity."""
        for number in (b"NaN", b"Infinity", b"1e999"):
            line = (b'{"jsonrpc":"2.0","id":1,"method":"ping","params":{"_meta":'
                    b'{"io.modelcontextprotocol/protocolVersion":' + number + b'}}}\n')
            self.server.send_raw(line)
            raw = self.server.recv_line()
            self.assertEqual(json.loads(raw)["error"]["code"], -32700, raw)
            self.assertNotIn(b"NaN", raw)
            self.assertNotIn(b"Infinity", raw)
        self.assertStillAlive()

    def test_request_without_jsonrpc_version_is_invalid(self):
        """Review problem 17: a message without "jsonrpc": "2.0" was accepted."""
        self.server.send_raw(b'{"id":4,"method":"ping"}\n')
        reply = self.server.recv()
        self.assertEqual(reply["error"]["code"], -32600)
        self.assertStillAlive()


class PathErrors(ServerTestCase):
    def test_unreadable_file_is_a_tool_error(self):
        """Review problem 15: an unreadable file gave -32603 Internal error instead of a tool error."""
        self.write("locked.py", "print(1)\n")
        os.chmod(os.path.join(self.folder, "locked.py"), 0)
        self.addCleanup(os.chmod, os.path.join(self.folder, "locked.py"), stat.S_IRUSR | stat.S_IWUSR)
        reply = self.server.tool("why_crash", {"path": "locked.py"})
        self.assertToolError(reply, "cannot be read")
        self.assertStillAlive()

    def test_very_long_path_is_a_tool_error(self):
        """Review problem 15: a 5000-character path gave -32603."""
        reply = self.server.tool("why_crash", {"path": "a" * 5000 + ".py"})
        self.assertToolError(reply)
        self.assertStillAlive()


class Lines(ServerTestCase):
    def test_form_feed_does_not_blank_the_code_column(self):
        """Review problem 18: a form feed split the lines of the answer but not the engine's count."""
        reply = self.server.tool("why_value", {"source": "x = 1\x0c\ny = 2\nprint(y)\n", "name": "y"})
        self.assertIn("| y = 2", self.assertOk(reply))

    def test_carriage_return_line_ends_count_as_lines(self):
        reply = self.server.tool("why_value", {"source": "x = 1\r\ny = 2\r\nprint(y)\r\n", "name": "y"})
        self.assertIn("| y = 2", self.assertOk(reply))


class Documented(ServerTestCase):
    def test_instructions_say_source_text_is_not_checked(self):
        """Review problem 14: the folder limit covers paths only; the instructions must say so."""
        reply = self.server.call("server/discover")
        self.assertIn("not checked", reply["result"]["instructions"])


if __name__ == "__main__":
    unittest.main()
