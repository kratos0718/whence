"""Shared helpers for the tests: run pytest on a small project, with Whence on PYTHONPATH.

WHENCE_SRC picks the folder that holds the whence package (default: this project), so the
same tests can be run against an older copy to show a failure before the fix.
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
SRC = os.environ.get("WHENCE_SRC", str(HERE.parent))


def make_project(root: Path, files: dict) -> Path:
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


def run(project: Path, *args, env=None, timeout=120, cache=False):
    """Runs pytest with the whence plugin loaded. Returns (exit code, combined output).
    cache=True keeps pytest's cache plugin on, for tests of options such as --lf."""
    full_env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONPATH=SRC)
    full_env.pop("PYTEST_ADDOPTS", None)
    full_env.update(env or {})
    cmd = [sys.executable, "-m", "pytest", "-p", "whence.pytest_plugin", *([] if cache else ["-p", "no:cacheprovider"]),
           *args]
    proc = subprocess.run(cmd, cwd=project, env=full_env, capture_output=True, timeout=timeout)
    return proc.returncode, proc.stdout.decode("utf-8", "replace") + proc.stderr.decode("utf-8", "replace")


def section(output: str, marker: str = "whence --why: traced rerun of") -> str:
    """The text of the whence --why section(s), from the first marker to the end of the output."""
    start = output.find(marker)
    return "" if start < 0 else output[start:]


@pytest.fixture
def project(tmp_path):
    return tmp_path
