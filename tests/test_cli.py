"""Command line tests: python3 -m whence FILE [--line N], run as a subprocess from the project root."""

import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def run_cli(source, *args, stdin=""):
    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, "prog.py")
        with open(path, "w", encoding="utf-8") as f:
            f.write(source)
        p = subprocess.run([sys.executable, "-m", "whence", path, *args], cwd=ROOT, input=stdin,
                           capture_output=True, text=True, timeout=60)
    return p.returncode, p.stdout, p.stderr


class CliTests(unittest.TestCase):
    def test_print_only_program_does_not_fail(self):
        code, out, err = run_cli("print()\n")
        self.assertEqual(code, 0)
        self.assertIn("--- whence ---", out)
        self.assertNotIn("Traceback", err)

    def test_last_printed_line_has_steps(self):
        code, out, _ = run_cli("x = 2\ny = x * 3\nprint(y)\n")
        self.assertEqual(code, 0)
        self.assertIn("Last printed line: 6", out)
        self.assertIn("   3 | print(y)", out)

    def test_line_question_is_answered_after_a_crash(self):
        code, out, _ = run_cli("x = 1\nif x > 5:\n    y = 2\nz = 1 / 0\n", "--line", "3")
        self.assertIn("Line 3: the test on line 2 was false", out)
        self.assertEqual(code, 1)  # the program still crashed

    def test_crash_is_explained(self):
        code, out, _ = run_cli("total = 0\nprint(10 / total)\n")
        self.assertEqual(code, 1)
        self.assertIn("Crash on line 2: ZeroDivisionError", out)

    def test_piped_input_reaches_input(self):
        code, out, _ = run_cli("n = int(input())\nprint('twice', n * 2)\n", stdin="21\n")
        self.assertEqual(code, 0)
        self.assertIn("twice 42", out)

    def test_syntax_error_is_reported_without_steps(self):
        code, out, _ = run_cli("x = (1 +\n")
        self.assertEqual(code, 1)
        self.assertIn("SyntaxError", out)
        self.assertNotIn("Last printed line", out)

    def test_truncation_is_reported(self):
        code, out, _ = run_cli("while True:\n    pass\n", "--max-events", "200")
        self.assertIn("Stopped after 200 events", out)


if __name__ == "__main__":
    unittest.main()
