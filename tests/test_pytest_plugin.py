"""Tests for the --why pytest plugin. One test per failure found in review (named after it)."""
import glob
import os
import re
import subprocess
import tempfile
import uuid

from conftest import make_project, run, section

INI = "[pytest]\n"
FAILING = "def test_fails():\n    assert 1 == 2\n"


def test_plain_run_is_unchanged(project):
    make_project(project, {"pytest.ini": INI, "test_a.py": "def test_ok():\n    assert True\n" + FAILING})
    code, out = run(project)
    assert code == 1 and "1 failed, 1 passed" in out and "whence --why" not in out


def test_why_adds_a_chain_for_a_plain_failure(project):
    make_project(project, {"pytest.ini": INI, "test_a.py": "x = 1\n\n\ndef test_fails():\n    y = x + 1\n    assert y == 3\n"})
    code, out = run(project, "--why")
    assert code == 1
    assert "could not trace" not in section(out)
    assert "y" in section(out)


def test_junit_report_is_the_same_with_and_without_why(project):
    """Review problem 1: --why overwrote the user's junit report (tests=1 instead of 3)."""
    make_project(project, {
        "pytest.ini": "[pytest]\naddopts = --junitxml=report.xml\n",
        "test_three.py": "def test_a():\n    pass\n\n\ndef test_b():\n    pass\n\n\n" + FAILING,
    })
    run(project)
    plain = (project / "report.xml").read_text()
    run(project, "--why")
    why = (project / "report.xml").read_text()
    assert re.search(r'tests="3"', plain) and re.search(r'tests="3"', why)


def test_junit_from_environment_is_kept(project):
    """Review problem 1 (PYTEST_ADDOPTS variant): the child must not write the report either."""
    make_project(project, {"pytest.ini": INI, "test_three.py": "def test_a():\n    pass\n\n\n" + FAILING})
    env = {"PYTEST_ADDOPTS": "--junitxml=report.xml"}
    run(project, env=env)
    plain = (project / "report.xml").read_text()
    run(project, "--why", env=env)
    assert re.search(r'tests="2"', plain) and re.search(r'tests="2"', (project / "report.xml").read_text())


def test_log_file_keeps_the_parent_lines(project):
    """Review problem 1 (log_file): the traced rerun kept only its own log line."""
    make_project(project, {
        "pytest.ini": "[pytest]\nlog_file = run.log\nlog_file_level = INFO\n",
        "test_logs.py": ("import logging\n\n\ndef test_a():\n    logging.getLogger().warning('from-a')\n\n\n"
                         "def test_fails():\n    logging.getLogger().warning('from-fails')\n    assert 1 == 2\n"),
    })
    run(project, "--why")
    assert "from-a" in (project / "run.log").read_text()


def test_partial_child_result_does_not_crash_the_parent(project):
    """Review problem 2: a child that writes partial JSON raised a traceback and lost the summary."""
    make_project(project, {
        "pytest.ini": INI,
        "test_partial.py": ("import os\n\n\ndef test_fails():\n"
                            "    out = os.environ.get('WHENCE_CHILD_OUT')\n"
                            "    if out:\n"
                            "        open(out, 'w').write('{\"outcome\": \"fa')\n"
                            "        os._exit(0)\n"
                            "    assert 1 == 2\n"),
    })
    code, out = run(project, "--why")
    assert code == 1 and "1 failed" in out and "Traceback" not in out
    assert "could not trace: the traced rerun wrote an unreadable result" in out


def test_non_utf8_child_output_does_not_crash_the_parent(project):
    """Review problem 2: non-UTF-8 output of the child under -s raised UnicodeDecodeError."""
    make_project(project, {
        "pytest.ini": "[pytest]\naddopts = -s\n",
        "test_bytes.py": ("import os\n\n\ndef test_fails():\n"
                          "    if os.environ.get('WHENCE_CHILD_OUT'):\n"
                          "        os.write(1, b'\\xff\\xfe')\n"
                          "    assert 1 == 2\n"),
    })
    code, out = run(project, "--why")
    assert code == 1 and "1 failed" in out and "Traceback" not in out
    assert "whence --why" in out


def test_teardown_on_the_same_line_is_not_blamed(project):
    """Review problem 3: a yield-fixture teardown ran the failing helper line with good data."""
    make_project(project, {
        "pytest.ini": INI,
        "helpers.py": "def check(value):\n    assert value == 'good', 'bad value ' + value\n",
        "test_teardown.py": ("import pytest\nfrom helpers import check\n\n\n"
                             "@pytest.fixture\ndef fixed():\n    yield\n    check('good')\n\n\n"
                             "def test_fails(fixed):\n    check('bad')\n"),
    })
    code, out = run(project, "--why")
    text = section(out)
    assert "could not trace" not in text
    assert "'bad'" in text and "'good'" not in text.split("\n", 1)[1]


def test_order_dependent_state_is_not_explained_as_a_chain(project):
    """Review problem 4: the rerun alone had state.value 0, the suite had 1 (assert 1 == 2)."""
    make_project(project, {
        "pytest.ini": INI,
        "app.py": "class State:\n    value = 0\n\n\nstate = State()\n",
        "test_order.py": ("from app import state\n\n\n"
                          "def test_a():\n    state.value = 1\n\n\n"
                          "def test_b():\n    assert state.value == 2\n"),
    })
    code, out = run(project, "--why")
    text = section(out)
    assert "depends on order, state" in text, text
    assert "value became 0" not in text


def test_a_change_made_by_the_failing_line_is_not_order_dependence(project):
    """The suite shows values after the line ran; the rerun must be compared the same way."""
    make_project(project, {"pytest.ini": INI, "test_pop.py": "def test_fails():\n    s = [1, 2, 3]\n    assert s.pop() == 5\n"})
    code, out = run(project, "--why")
    text = section(out)
    assert "could not trace" not in text and "disagree" not in text and "  1. " in text, text


def test_passed_rerun_says_state_or_order(project):
    make_project(project, {"pytest.ini": INI, "test_flaky.py": "def test_x():\n    import os\n    assert os.environ.get('WHENCE_CHILD_OUT') is not None\n"})
    code, out = run(project, "--why")
    assert "could not trace" in section(out)


def test_marker_option_from_the_command_line_reaches_the_rerun(project):
    """Review problem 5a: CLI -m slow with addopts -m 'not slow' was reported as 'did not reach'."""
    make_project(project, {
        "pytest.ini": "[pytest]\naddopts = -m 'not slow'\nmarkers =\n    slow: slow test\n",
        "test_slow.py": "import pytest\n\n\n@pytest.mark.slow\ndef test_fails():\n    assert 1 == 2\n",
    })
    code, out = run(project, "-m", "slow", "--why")
    assert "could not trace" not in section(out), section(out)


def test_conftest_cli_option_reaches_the_rerun(project):
    """Review problem 5b: a conftest option given only on the command line made the rerun fail."""
    make_project(project, {
        "pytest.ini": INI,
        "conftest.py": "def pytest_addoption(parser):\n    parser.addoption('--env', default='dev')\n",
        "test_env.py": "def test_fails(request):\n    env = request.config.getoption('env')\n    assert env == 'dev'\n",
    })
    code, out = run(project, "--env", "prod", "--why")
    text = section(out)
    assert "could not trace" not in text and "prod" in text, text


def test_import_time_limit_gets_the_limit_message(project):
    """Review problem 5c: a 60,000-event import gave 'did not reach the test' instead of the limit."""
    make_project(project, {
        "pytest.ini": INI,
        "test_big.py": "total = 0\nfor i in range(60000):\n    total += i\n\n\n" + FAILING,
    })
    code, out = run(project, "--why")
    assert "limit of 50000 events" in section(out), section(out)


def test_subtests_get_one_section(project):
    """Review problem 6: three failing subtests printed the same false 'passed when rerun' three times."""
    make_project(project, {
        "pytest.ini": INI,
        "test_sub.py": ("def test_many(subtests):\n    for i in range(3):\n"
                        "        with subtests.test(i=i):\n            assert i == 9\n"),
    })
    code, out = run(project, "--why")
    assert out.count("whence --why: traced rerun of") == 1
    assert "passed when rerun" not in out


def test_multiline_assert_gets_a_chain(project):
    """Review problem 7: a multi-line assert said 'no traced statement at the failing line'."""
    make_project(project, {
        "pytest.ini": INI,
        "test_multi.py": ("def test_fails():\n    value = 1\n    assert (\n        value\n"
                          "        == 2\n    )\n"),
    })
    code, out = run(project, "--why")
    text = section(out)
    assert "no traced statement" not in text and "could not trace" not in text, text


def test_strict_xpass_has_its_own_reason(project):
    """Review problem 7 (XPASS(strict) part): the reason was the misleading 'no traced statement'."""
    make_project(project, {
        "pytest.ini": INI,
        "test_xpass.py": "import pytest\n\n\n@pytest.mark.xfail(strict=True)\ndef test_x():\n    assert True\n",
    })
    code, out = run(project, "--why")
    text = section(out)
    assert "no traced statement" not in text and "xfail" in text, text


def test_timeout_removes_temp_file_and_kills_grandchildren(project):
    """Review problem 8: the temp file stayed and a grandchild survived the rerun timeout."""
    marker = "whence-marker-" + uuid.uuid4().hex
    make_project(project, {
        "pytest.ini": INI,
        "test_hang.py": ("import os, subprocess, sys, time\n\n\ndef test_fails():\n"
                         "    if os.environ.get('WHENCE_CHILD_OUT'):\n"
                         f"        subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(600)', '{marker}'])\n"
                         "        time.sleep(600)\n"
                         "    assert 1 == 2\n"),
    })
    before = set(glob.glob(os.path.join(tempfile.gettempdir(), "whence-*")))
    code, out = run(project, "--why", env={"WHENCE_TIMEOUT": "2"}, timeout=120)
    after = set(glob.glob(os.path.join(tempfile.gettempdir(), "whence-*")))
    assert "did not finish within 2" in out
    assert after - before == set()
    # No shell: on Linux, pgrep would find the shell that carries the marker in its own command line.
    ps = subprocess.run(["pgrep", "-f", marker], capture_output=True, text=True).stdout.strip()
    assert ps == "", f"grandchild still running: {ps}"


def test_last_failed_option_works_with_why(project):
    """--lf needs the cache plugin: the rerun must keep it on, or the option is unknown there."""
    make_project(project, {"pytest.ini": INI, "test_a.py": "def test_a():\n    pass\n" + FAILING})
    run(project, cache=True)
    code, out = run(project, "--lf", "--why", cache=True)
    text = section(out)
    assert "could not trace" not in text and "traced rerun of test_a.py::test_fails" in text, out


def test_cross_file_chain_reaches_the_other_module(project):
    """A failure whose value was set in another file: the chain must name that file."""
    make_project(project, {
        "pytest.ini": INI,
        "config.py": "RATE = 3\n",
        "pricing.py": "from config import RATE\n\n\ndef price(n):\n    return n * RATE\n",
        "test_price.py": "from pricing import price\n\n\ndef test_fails():\n    assert price(2) == 5\n",
    })
    code, out = run(project, "--why")
    text = section(out)
    assert "config.py" in text and "could not trace" not in text, text


def test_why_help_says_the_test_runs_again(project):
    """Review problem 9: the side effects of the rerun are now documented in --help."""
    make_project(project, {"pytest.ini": INI, "test_a.py": "def test_a():\n    pass\n"})
    code, out = run(project, "--help")
    assert "once more" in out
