"""Contract tests for whence.engine: trace, why, why_not and explain.

The engine is tested only through its contract. Each program is tagged on
its lines:
    "# +"  the line must be in the slice of the criterion event
    "# -"  the line must not be in that slice
Untagged lines are not asserted. The criterion event is the last stdout
write's event, or the error event when the program crashes, unless a test
passes another event. Every traced run is also compared with a plain Python
run of the same source: stdout, success, exception type and message.

Run with PYTHONPATH set to the folder that contains the whence package:
    python3 -m unittest discover -s tests
"""

import faulthandler
import json
import signal
import subprocess
import sys
import time
import unittest

from whence import engine
from whence.rank import rank

HANG_SECONDS = 10  # a broken engine that loops must fail a test, not hang the run
KINDS = {"assign", "augassign", "expr", "if", "while", "for", "return",
         "param", "raise", "assert", "import", "def", "other"}


def _hang(signum, frame):
    raise TimeoutError("engine.trace did not return in time")


signal.signal(signal.SIGALRM, _hang)


def setUpModule():
    faulthandler.dump_traceback_later(900, exit=True)


def tearDownModule():
    faulthandler.cancel_dump_traceback_later()


# ---------------------------------------------------------------- helpers

def tags(src):
    """Line numbers marked '# +' (must be in the slice) and '# -' (must not)."""
    plus, minus = set(), set()
    for n, line in enumerate(src.splitlines(), 1):
        if line.rstrip().endswith("# +"):
            plus.add(n)
        elif line.rstrip().endswith("# -"):
            minus.add(n)
    return plus, minus


def line_of(src, text):
    """Number of the first source line containing text, so no line is counted by hand."""
    for n, line in enumerate(src.splitlines(), 1):
        if text in line:
            return n
    raise AssertionError("no line contains %r" % text)


def check_shape(t, max_events):
    """Shape rules that every trace must meet, whatever the program."""
    json.dumps(t)  # must be JSON-serialisable
    evs = t["events"]
    n = len(evs)
    assert n <= max_events, "more events than max_events"
    assert [e["id"] for e in evs] == list(range(n)), "ids must be 0..n-1 in start order"
    for e in evs:
        assert e["kind"] in KINDS, e["kind"]
        assert e["line"] <= e["end_line"]
        # control and call point at events that started earlier
        for ref in (e["control"], e["call"]):
            assert ref is None or 0 <= ref < e["id"], "control/call must be an earlier event"
        for r in e["reads"]:
            assert r["from"] is None or 0 <= r["from"] < n
            assert len(r["value"]) <= 120
        for w in e["writes"]:
            assert len(w["value"]) <= 120
    for s in t["stdout"]:
        assert 0 <= s["event"] < n
    if t["error"] is not None and t["error"]["event"] is not None:
        assert 0 <= t["error"]["event"] < n
    return t


def run(src, stdin="", max_events=20000):
    # trace() records a program's exception, so the alarm's own error can be swallowed there;
    # the elapsed-time check makes an over-long trace fail the test in any case
    start = time.time()
    signal.alarm(HANG_SECONDS)
    try:
        t = engine.trace(src, stdin, max_events)
    finally:
        signal.alarm(0)
    if time.time() - start > HANG_SECONDS:
        raise AssertionError("trace took longer than %d seconds" % HANG_SECONDS)
    return check_shape(t, max_events)


def plain(src, stdin=""):
    """What plain Python does: (stdout, succeeded, exception type, message)."""
    p = subprocess.run([sys.executable, "-I", "-c", src], input=stdin,
                       capture_output=True, text=True, timeout=20)
    if p.returncode == 0:
        return p.stdout, True, None, None
    etype, _, emsg = p.stderr.strip().splitlines()[-1].partition(": ")
    return p.stdout, False, etype, emsg


def criterion(t):
    """Default event to explain: the crash if there is one, else the last print."""
    if t["error"] is not None and t["error"]["event"] is not None:
        return t["error"]["event"]
    return t["stdout"][-1]["event"]


def event_line(t, res):
    """Line of the event that why_not returned, or None."""
    return None if res["event"] is None else t["events"][res["event"]]["line"]


class Base(unittest.TestCase):
    def assert_plain(self, src, t, stdin=""):
        out, ok, etype, emsg = plain(src, stdin)
        self.assertEqual("".join(s["text"] for s in t["stdout"]), out,
                         "stdout differs from plain Python")
        self.assertEqual(t["ok"], ok)
        if ok:
            self.assertIsNone(t["error"])
        else:
            self.assertEqual(t["error"]["type"], etype)
            self.assertEqual(t["error"]["message"], emsg)

    def check(self, src, stdin="", plus=(), minus=(), event=None, name=None):
        """Trace src, match plain Python, then check the slice against the tags."""
        t = run(src, stdin)
        self.assert_plain(src, t, stdin)
        p, m = tags(src)
        p = p | set(plus)
        m = m | set(minus)
        ev = criterion(t) if event is None else event
        lines = set(engine.why(t, ev, name)["lines"])
        self.assertTrue(p <= lines, "missing from slice: %s; slice is %s"
                        % (sorted(p - lines), sorted(lines)))
        self.assertFalse(lines & m, "should not be in slice: %s" % sorted(lines & m))
        return t


# ---------------------------------------------------------------- programs

CHAIN = """\
a = 1         # +
b = 2         # -
c = a + 1     # +
print(c)      # +
"""

OVERWRITE = """\
x = 1         # -
x = 2         # +
print(x)      # +
"""

UNRELATED = """\
a = 5         # +
b = 7         # -
print(a)      # +
"""

AUG = """\
total = 0     # +
total += 5    # +
total *= 2    # +
print(total)  # +
"""

NAMES = """\
x = 1         # +
y = 2         # -
print(x, y)   # +
"""

UNPACK = """\
a, b = 3, 4   # +
c = b         # +
d = a         # -
print(c)      # +
"""

GLOBAL = """\
x = 1             # +
y = 2             # -
def f():
    global x
    x = x + 1     # +
f()               # +
print(x)          # +
"""

SHADOW = """\
x = 1             # +
def f():
    x = 2         # -
    return x      # -
y = f()           # -
print(x)          # +
"""

FSTRING = """\
a = 2                          # +
b = 3                          # +
unused = 9                     # -
msg = f"{a} + {b} = {a + b}"   # +
print(msg)                     # +
"""

STDIN1 = """\
name = input()          # +
print("hi " + name)     # +
"""

STDIN_LOOP = """\
n = int(input())
for _ in range(n):      # +
    print(input())      # +
"""

ALIAS_APPEND = """\
xs = []           # +
ys = xs
ys.append(3)      # +
print(xs)         # +
"""

MUTATE_FN = """\
def add(lst, v):
    lst.append(v) # +
xs = [1]          # +
add(xs, 2)        # +
print(xs)         # +
"""

UNRELATED_OBJ = """\
xs = [1]          # +
ys = [2]          # -
ys.append(3)      # -
print(xs)         # +
"""

ALIAS_DICT = """\
inner = []            # +
d = {"k": inner}      # +
inner.append(1)       # +
print(d["k"])         # +
"""

DICT_ELEM = """\
d = {}           # +
d["a"] = 1       # +
d["b"] = 2       # -
print(d["a"])    # +
"""

DICT_OVERWRITE = """\
d = {"k": 1}
d["k"] = 2       # +
print(d["k"])    # +
"""

LIST_INDEX = """\
xs = [10, 20, 30]  # +
xs[1] = 99         # -
print(xs[0])       # +
"""

SLICE_COPY = """\
xs = [1, 2, 3, 4]  # +
ys = xs[1:3]       # +
xs[1] = 9
print(ys)          # +
"""

OBJ_ATTR = """\
class P:
    pass
p = P()          # +
p.x = 5          # +
p.y = 7          # -
print(p.x)       # +
"""

METHOD_SELF = """\
class Counter:
    def __init__(self):
        self.n = 0        # +
    def bump(self):
        self.n += 1       # +
c = Counter()             # +
c.bump()                  # +
c.bump()                  # +
print(c.n)                # +
"""

CLOSURE_PARAM = """\
def make(k):
    def f(x):
        return x + k     # +
    return f
g = make(10)             # +
print(g(1))              # +
"""

NONLOCAL = """\
def counter():
    n = 0                # +
    def inc():
        nonlocal n
        n += 1           # +
    inc()                # +
    inc()                # +
    return n             # +
print(counter())         # +
"""

LAMBDA = """\
k = 3                    # +
f = lambda x: x + k
print(f(2))              # +
"""

DEFAULT_ARG = """\
base = 10                # +
def add(x, y=base):
    return x + y        # +
print(add(1))            # +
"""

RETURN_VALUE = """\
def f():
    return 7             # +
y = f()                  # +
print(y)                 # +
"""

FACT = """\
def fact(n):
    if n <= 1:                # +
        return 1              # +
    return n * fact(n - 1)    # +
print(fact(3))                # +
"""

GEN = """\
def gen():
    for i in range(3):
        yield i * 2          # +
out = []                     # +
for v in gen():
    out.append(v)            # +
print(out)                   # +
"""

COMP = """\
xs = [1, 2, 3]                     # +
ys = [x * 2 for x in xs if x > 1]  # +
print(ys)                          # +
"""

COMP_UNUSED = """\
a = 5                        # +
b = 6                        # -
ys = [a for _ in range(2)]   # +
print(ys)                    # +
"""

GENEXP = """\
xs = [1, 2, 3]                   # +
total = sum(x * x for x in xs)   # +
print(total)                     # +
"""

WITH = """\
class Res:
    def __enter__(self):
        return 5
    def __exit__(self, *args):
        return False
with Res() as r:      # +
    print(r)          # +
"""

IMPORT = """\
import math                                   # +
from collections import Counter               # +
print(math.floor(2.5), Counter("aab")["a"])   # +
"""

RAISE_USER = """\
def check(v):
    if v < 0:                          # +
        raise ValueError("negative")   # +
    return v
check(-1)                              # +
"""

DIV_SLICE = """\
n = 0                 # +
unused = 5            # -
x = 10 // n           # +
"""

DIV_CALLEE = """\
def div(a, b):
    return a / b      # +
x = 4                 # +
y = 0                 # +
print(div(x, y))      # +
"""

ASSERT_FAIL = """\
x = -1                   # +
assert x > 0, "bad"      # +
"""

TRY_HANDLER = """\
try:
    x = int("zz")
except ValueError:
    x = -1               # +
print(x)                 # +
"""

FINALLY = """\
log = []                 # +
try:
    log.append(1)        # +
finally:
    log.append(2)        # +
print(log)               # +
"""

EXCEPT_AS = """\
try:
    raise KeyError("k")       # +
except KeyError as e:
    print("got", e)           # +
"""

BRANCH = """\
x = 5           # +
if x > 3:       # +
    y = 1       # +
else:
    y = 2       # -
print(y)        # +
"""

UNTAKEN = """\
flag = False     # -
x = 1            # +
if flag:         # -
    x = 2        # -
print(x)         # +
"""

WHILE = """\
n = 3            # +
while n > 0:     # +
    n -= 1       # +
print(n)         # +
"""

FOR_SUM = """\
total = 0            # +
for i in [1, 2]:     # +
    total += i       # +
print(total)         # +
"""

LOOP_IF = """\
x = 0                # -
for i in range(3):   # +
    if i == 1:       # +
        x = 100      # +
    else:
        pass         # -
print(x)             # +
"""

BREAK = """\
found = None           # -
for n in [4, 7, 9]:    # +
    if n % 2 == 0:     # +
        continue       # -
    found = n          # +
    break
print(found)           # +
"""

EDGE_PROG = """\
def f(a):
    if a > 0:
        return 1
    return 0
y = f(5)
print(y)
"""

EXPLAIN_CHAIN = """\
total = 50
price = -3
total = total + price
print(total)
"""

NESTED_FALSE = """\
x = 1
if x > 5:
    if x > 0:
        y = 2
print(x)
"""

ZERO_LOOP = """\
xs = []
for i in xs:
    y = 1
print("x")
"""

AFTER_RETURN = """\
def f():
    return 1
    print("never")
f()
"""

AFTER_EXC = """\
try:
    x = 1 / 0
    y = 5
except ZeroDivisionError:
    pass
"""

NEVER_CALLED = """\
def unused():
    z = 1
x = 3
"""

ELSE_TRUE = """\
x = 5
if x > 3:
    y = 1
else:
    y = 2
print(y)
"""

BREAK_WHY = """\
for n in [1]:
    break
    y = 1
"""

ENDLESS = """\
i = 0
while True:
    i += 1
"""

ENDLESS_EXCEPT = """\
i = 0
while True:
    try:
        i += 1
    except:
        pass
"""

# (name, source, stdin): traced output and errors must match plain Python
EQUIVALENT = [
    ("arithmetic", "print(7 // 2, 7 % 3, 2 ** 10, round(2.5), 1 / 4)\n", ""),
    ("strings", 'name = "Ada"\nprint(f"{name!r:>6}|{len(name)}", "ab".upper() * 2)\n', ""),
    ("classes",
     "class Animal:\n    def __init__(self, n):\n        self.n = n\n"
     "    def __str__(self):\n        return 'animal ' + self.n\n"
     "class Dog(Animal):\n    pass\nprint(str(Dog('rex')))\n", ""),
    ("sorted and dict", "d = {'b': 2, 'a': 1}\nprint(sorted(d.items()), list(d))\n", ""),
    ("uncaught error", "print('a')\nraise KeyError('k')\n", ""),
    ("finally order",
     "try:\n    print('t')\n    1 / 0\nexcept ZeroDivisionError:\n"
     "    print('e')\nfinally:\n    print('f')\n", ""),
    ("short circuit", "x = 0\nprint(x and 1 / x, x or 'y')\n", ""),
    ("generator laziness",
     "def noisy():\n    print('start')\n    yield 1\n    print('next')\n    yield 2\n"
     "g = noisy()\nprint('made')\nprint(next(g))\n", ""),
    ("main guard", "def main():\n    print('main')\nif __name__ == '__main__':\n    main()\n", ""),
    ("input prompt", "name = input('who? ')\nprint('hi', name)\n", "ann\n"),
    ("default at def time", "x = 1\ndef f(v=x):\n    return v\nx = 2\nprint(f())\n", ""),
    ("except as", "try:\n    raise KeyError('k')\nexcept KeyError as e:\n    print('got', e)\n", ""),
    ("star unpack", "a, *b = [1, 2, 3]\nprint(a, b, [1, 2, 3, 4][::-1])\n", ""),
    ("nested closures",
     "def outer():\n    n = 0\n    def inc():\n        nonlocal n\n        n += 1\n"
     "        return n\n    return inc\nf = outer()\n"
     "print(f(), f(), list(map(lambda v: v * 3, [1, 2])))\n", ""),
    ("sys.exit", "import sys\nprint('bye')\nsys.exit(0)\n", ""),
    ("user eq and hash",
     "class K:\n    def __init__(self, v):\n        self.v = v\n"
     "    def __eq__(self, other):\n        return self.v == other.v\n"
     "    def __hash__(self):\n        return hash(self.v)\n"
     "d = {K(1): 'one'}\nprint(d[K(1)])\n", ""),
]


# ---------------------------------------------------------------- tests

class ContractShapeTests(Base):
    def test_result_keys_and_json(self):
        src = "x = 1\nprint(x)\n"
        t = run(src)
        for key in ("ok", "truncated", "error", "stdout", "executed_lines", "events"):
            self.assertIn(key, t)
        self.assertTrue(t["ok"])
        self.assertFalse(t["truncated"])
        self.assertIsNone(t["error"])
        self.assert_plain(src, t)

    def test_event_and_read_fields(self):
        t = run("a = 1\nb = a + 1\nprint(b)\n")
        for e in t["events"]:
            for key in ("id", "line", "end_line", "kind", "func", "frame",
                        "control", "call", "taken", "reads", "writes"):
                self.assertIn(key, e)
            for r in e["reads"]:
                self.assertEqual(set(r), {"name", "value", "from"})
            for w in e["writes"]:
                self.assertEqual(set(w), {"name", "value"})
        self.assertIn({"name": "b", "value": "2"}, t["events"][1]["writes"])

    def test_read_comes_from_last_writer_and_values_are_reprs(self):
        src = 'a = 1\na = 2\nb = a\nprint(b)\ns = "hi"\nprint(s)\n'
        t = run(src)
        ev_a2 = [e for e in t["events"] if e["line"] == 2][0]
        ev_b = [e for e in t["events"] if e["line"] == 3][0]
        reads_a = [r for r in ev_b["reads"] if r["name"] == "a"]
        self.assertEqual(reads_a[0]["from"], ev_a2["id"])
        self.assertEqual(reads_a[0]["value"], "2")
        ev_s = [e for e in t["events"] if e["line"] == 5][0]
        self.assertIn({"name": "s", "value": "'hi'"}, ev_s["writes"])
        self.assert_plain(src, t)

    def test_ids_are_start_order_and_callee_follows_caller(self):
        src = "def f(a):\n    b = a + 1\n    return b\nx = f(1)\nprint(x)\n"
        t = run(src)
        call_ev = [e for e in t["events"] if e["line"] == 4][0]
        inner = [e for e in t["events"] if e["line"] == 2][0]
        self.assertLess(call_ev["id"], inner["id"])
        self.assertEqual(inner["call"], call_ev["id"])
        self.assertEqual(inner["func"], "f")
        self.assert_plain(src, t)

    def test_statement_kinds(self):
        src = (
            "import math\n"
            "def f(a):\n"
            "    return a\n"
            "x = 1\n"
            "x += 1\n"
            "print(f(x))\n"
            "n = 0\n"
            "while n < 1:\n"
            "    n += 1\n"
            "for i in range(1):\n"
            "    pass\n"
            "if x > 1:\n"
            "    assert x > 1\n"
            "try:\n"
            "    raise KeyError('k')\n"
            "except KeyError:\n"
            "    pass\n"
        )
        t = run(src)
        expect = {
            "import math": "import", "def f": "def", "return a": "return",
            "x = 1": "assign", "x += 1": "augassign", "print(f(x))": "expr",
            "while n < 1": "while", "for i in range": "for",
            "if x > 1": "if", "assert x > 1": "assert", "raise KeyError": "raise",
        }
        for text, kind in expect.items():
            n = line_of(src, text)
            kinds = {e["kind"] for e in t["events"] if e["line"] == n}
            self.assertIn(kind, kinds, text)
        self.assert_plain(src, t)

    def test_func_frame_and_call_fields(self):
        src = "def f(n):\n    return n * 2\nprint(f(1) + f(2))\n"
        t = run(src)
        call = [e for e in t["events"] if e["line"] == 3][0]
        inner = [e for e in t["events"] if e["line"] == 2]
        self.assertEqual(len(inner), 2)
        for e in inner:
            self.assertEqual(e["func"], "f")
            self.assertEqual(e["call"], call["id"])
        self.assertNotEqual(inner[0]["frame"], inner[1]["frame"])
        self.assertEqual(call["func"], "<module>")
        self.assert_plain(src, t)

    def test_end_line_spans_multiline_statement(self):
        src = "xs = [\n    1,\n    2,\n]\nprint(xs)\n"
        t = run(src)
        e = [e for e in t["events"] if e["line"] == 1][0]
        self.assertEqual(e["end_line"], 4)
        self.assertEqual(e["kind"], "assign")

    def test_executed_lines_are_the_lines_that_ran(self):
        src = "a = 1\nif a > 5:\n    b = 2\nprint(a)\n"
        t = run(src)
        ran = set(t["executed_lines"])
        self.assertTrue({1, 2, 4} <= ran)
        self.assertNotIn(3, ran)

    def test_stdout_entries_name_the_print_that_wrote_them(self):
        src = 'print("a")\nx = 2\nprint(x)\n'
        t = run(src)
        self.assert_plain(src, t)
        for s in t["stdout"]:
            line = t["events"][s["event"]]["line"]
            self.assertIn(line, {1, 3})
            if "a" in s["text"]:
                self.assertEqual(line, 1)
            if "2" in s["text"]:
                self.assertEqual(line, 3)

    def test_runtime_error_fields(self):
        src = 'x = 0\nprint("before")\ny = 1 // x\nprint("after")\n'
        t = run(src)
        self.assertFalse(t["ok"])
        self.assertEqual(t["error"]["type"], "ZeroDivisionError")
        self.assertEqual(t["error"]["line"], 3)
        self.assertEqual(t["error"]["event"], [e["id"] for e in t["events"] if e["line"] == 3][0])
        self.assertNotIn(4, t["executed_lines"])
        self.assert_plain(src, t)

    def test_syntax_error_has_no_event(self):
        t = run("x = (\n")
        self.assertFalse(t["ok"])
        self.assertEqual(t["error"]["type"], "SyntaxError")
        self.assertIsNone(t["error"]["event"])

    def test_why_result_is_sorted_and_matches_its_events(self):
        t = run(CHAIN)
        ev = criterion(t)
        w = engine.why(t, ev)
        self.assertIn(ev, w["events"])
        self.assertEqual(w["events"], sorted(w["events"]))
        self.assertEqual(w["lines"], sorted({t["events"][i]["line"] for i in w["events"]}))
        ids = set(w["events"])
        for edge in w["edges"]:
            self.assertIn(edge["type"], {"data", "control", "call"})
            self.assertIn(edge["from"], ids)
            self.assertIn(edge["to"], ids)

    def test_edges_cover_data_control_and_call(self):
        t = run(EDGE_PROG)
        w = engine.why(t, criterion(t))
        types = {e["type"] for e in w["edges"]}
        self.assertTrue({"data", "control", "call"} <= types)
        if_ev = [e["id"] for e in t["events"] if e["line"] == line_of(EDGE_PROG, "if a > 0")][0]
        ret_ev = [e["id"] for e in t["events"] if e["line"] == line_of(EDGE_PROG, "return 1")][0]
        control_pairs = {frozenset((e["from"], e["to"])) for e in w["edges"] if e["type"] == "control"}
        self.assertIn(frozenset((if_ev, ret_ev)), control_pairs)


class DataTests(Base):
    def test_chain_of_assignments(self):
        self.check(CHAIN)

    def test_overwritten_value_is_not_a_cause(self):
        self.check(OVERWRITE)

    def test_unrelated_statement_not_in_slice(self):
        self.check(UNRELATED)

    def test_augmented_assignments_chain(self):
        self.check(AUG)

    def test_name_restricts_slice_to_one_read(self):
        self.check(NAMES, name="x")

    def test_without_name_both_reads_count(self):
        self.check("x = 1\ny = 2\nprint(x, y)\n", plus=(1, 2, 3))

    def test_unpacking_then_name(self):
        self.check(UNPACK, name="c")

    def test_global_write_inside_function(self):
        self.check(GLOBAL)

    def test_local_name_does_not_leak(self):
        self.check(SHADOW)

    def test_fstring_value_and_slice(self):
        t = self.check(FSTRING)
        reads = [r for e in t["events"] for r in e["reads"] if r["name"] == "msg"]
        self.assertIn("'2 + 3 = 5'", [r["value"] for r in reads])

    def test_stdin_feeds_the_print(self):
        self.check(STDIN1, stdin="bob\n")

    def test_stdin_controls_a_loop(self):
        self.check(STDIN_LOOP, stdin="2\na\nb\n")

    def test_eof_on_input_is_an_error(self):
        src = "x = input()\nprint(x)\n"
        t = run(src)
        self.assert_plain(src, t)
        self.assertEqual(t["error"]["type"], "EOFError")
        self.assertEqual(t["error"]["line"], 1)


class AliasTests(Base):
    def test_append_through_alias_reaches_original(self):
        self.check(ALIAS_APPEND)

    def test_mutation_inside_function_flows_back(self):
        self.check(MUTATE_FN)

    def test_unrelated_object_not_in_slice(self):
        self.check(UNRELATED_OBJ)

    def test_mutating_methods_count_as_writes(self):
        cases = [
            ("xs = [1]", "xs.append(2)"), ("xs = [1]", "xs.extend([2])"),
            ("xs = [1]", "xs.insert(0, 2)"), ("xs = [2, 1]", "xs.sort()"),
            ("xs = [1, 2]", "xs.remove(1)"), ("xs = [1, 2]", "xs.pop()"),
            ("xs = {1}", "xs.add(2)"), ("xs = {'a': 1}", "xs.update({'b': 2})"),
        ]
        for setup, op in cases:
            with self.subTest(op=op):
                self.check(setup + "\n" + op + "\nprint(xs)\n", plus=(1, 2, 3))

    def test_alias_held_in_dict_value(self):
        self.check(ALIAS_DICT)

    def test_dict_element_depends_on_its_own_key(self):
        self.check(DICT_ELEM)

    def test_dict_element_overwrite(self):
        self.check(DICT_OVERWRITE, plus=(2, 3))

    def test_list_element_ignores_other_index(self):
        self.check(LIST_INDEX)

    def test_slice_is_a_copy_of_its_source(self):
        self.check(SLICE_COPY)

    def test_object_attribute_depends_on_its_own_attribute(self):
        self.check(OBJ_ATTR)

    def test_method_updates_self_attribute(self):
        self.check(METHOD_SELF)


class ClosureTests(Base):
    def test_closure_reads_enclosing_parameter(self):
        self.check(CLOSURE_PARAM)

    def test_nonlocal_counter_chain(self):
        self.check(NONLOCAL)

    def test_lambda_reads_enclosing_name(self):
        self.check(LAMBDA, plus=(1, 3))

    def test_default_argument_value_is_traced(self):
        self.check(DEFAULT_ARG)


class CallTests(Base):
    def test_return_value_reaches_caller(self):
        t = self.check(RETURN_VALUE)
        reads = [r["name"] for e in t["events"] for r in e["reads"]]
        self.assertIn("f()", reads)

    def test_call_field_names_the_caller_event(self):
        src = "def f(x):\n    return x\ny = f(3)\nprint(y)\n"
        t = run(src)
        self.assert_plain(src, t)
        ret = [e for e in t["events"] if e["kind"] == "return"][0]
        caller = [e for e in t["events"] if e["kind"] == "assign" and e["line"] == 3][0]
        self.assertEqual(ret["call"], caller["id"])
        self.assertEqual(ret["func"], "f")

    def test_one_param_event_per_binding(self):
        src = "def f(a, b):\n    return a + b\nprint(f(1, 2))\n"
        t = self.check(src, plus=(2, 3))
        params = [e for e in t["events"] if e["kind"] == "param"]
        self.assertEqual(len(params), 2)

    def test_recursion_slice(self):
        self.check(FACT)

    def test_recursion_frames_are_distinct(self):
        t = run(FACT)
        n = line_of(FACT, "if n <= 1")
        frames = [e["frame"] for e in t["events"] if e["line"] == n]
        self.assertEqual(len(frames), 3)
        self.assertEqual(len(set(frames)), 3)

    def test_generator_values_reach_the_print(self):
        self.check(GEN)

    def test_comprehension_slice(self):
        self.check(COMP)

    def test_comprehension_ignores_unused_name(self):
        self.check(COMP_UNUSED)

    def test_generator_expression_in_sum(self):
        self.check(GENEXP)

    def test_with_statement_binds_name(self):
        self.check(WITH, plus=(6,))

    def test_import_statement_binds_names(self):
        self.check(IMPORT)


class ExceptionTests(Base):
    def test_raise_slice_and_kind(self):
        t = self.check(RAISE_USER)
        err = t["error"]
        self.assertEqual(err["type"], "ValueError")
        self.assertEqual(err["message"], "negative")
        self.assertEqual(err["line"], 3)
        ev = t["events"][err["event"]]
        self.assertEqual(ev["kind"], "raise")
        self.assertEqual(ev["control"], [e["id"] for e in t["events"] if e["line"] == 2][0])

    def test_division_error_ignores_unused_write(self):
        self.check(DIV_SLICE)

    def test_error_raised_inside_callee(self):
        t = self.check(DIV_CALLEE)
        self.assertEqual(t["error"]["line"], 2)

    def test_assert_failure_message(self):
        t = self.check(ASSERT_FAIL)
        self.assertEqual(t["error"]["type"], "AssertionError")
        self.assertEqual(t["error"]["message"], "bad")

    def test_handled_exception_gives_no_error(self):
        t = self.check(TRY_HANDLER)
        self.assertTrue(t["ok"])
        self.assertIsNone(t["error"])

    def test_finally_block_runs_and_is_traced(self):
        self.check(FINALLY)

    def test_except_as_name_reaches_the_raise(self):
        self.check(EXCEPT_AS)


class ControlTests(Base):
    def test_taken_branch_controls_its_write(self):
        t = self.check(BRANCH)
        if_ev = [e for e in t["events"] if e["line"] == 2][0]
        self.assertIs(if_ev["taken"], True)
        self.assertNotIn(5, t["executed_lines"])

    def test_untaken_if_is_not_in_slice(self):
        self.check(UNTAKEN)

    def test_while_taken_values_and_control(self):
        t = self.check(WHILE)
        tests = [e for e in t["events"] if e["line"] == 2]
        self.assertEqual([e["taken"] for e in tests], [True, True, True, False])
        body = [e for e in t["events"] if e["line"] == 3]
        self.assertEqual([e["control"] for e in body], [e["id"] for e in tests[:3]])

    def test_for_loop_body_is_controlled_by_each_test(self):
        t = self.check(FOR_SUM)
        fors = [e for e in t["events"] if e["line"] == 2]
        self.assertEqual([e["taken"] for e in fors][:2], [True, True])
        body = [e for e in t["events"] if e["line"] == 3]
        self.assertEqual([e["control"] for e in body], [e["id"] for e in fors[:2]])

    def test_last_write_inside_if_in_loop(self):
        self.check(LOOP_IF)

    def test_break_and_continue_slice(self):
        self.check(BREAK)


class WhyNotTests(Base):
    def test_outer_false_test_explains_nested_line(self):
        t = run(NESTED_FALSE)
        res = engine.why_not(NESTED_FALSE, t, line_of(NESTED_FALSE, "y = 2"))
        self.assertTrue(res["reason"])
        self.assertEqual(event_line(t, res), line_of(NESTED_FALSE, "if x > 5"))

    def test_zero_iteration_loop(self):
        t = run(ZERO_LOOP)
        res = engine.why_not(ZERO_LOOP, t, line_of(ZERO_LOOP, "y = 1"))
        self.assertTrue(res["reason"])
        self.assertEqual(event_line(t, res), line_of(ZERO_LOOP, "for i in xs"))

    def test_line_after_return(self):
        t = run(AFTER_RETURN)
        res = engine.why_not(AFTER_RETURN, t, line_of(AFTER_RETURN, 'print("never")'))
        self.assertTrue(res["reason"])
        self.assertEqual(event_line(t, res), line_of(AFTER_RETURN, "return 1"))

    def test_line_after_exception(self):
        t = run(AFTER_EXC)
        res = engine.why_not(AFTER_EXC, t, line_of(AFTER_EXC, "y = 5"))
        self.assertTrue(res["reason"])
        self.assertEqual(event_line(t, res), line_of(AFTER_EXC, "x = 1 / 0"))

    def test_line_after_break_has_a_reason(self):
        t = run(BREAK_WHY)
        res = engine.why_not(BREAK_WHY, t, line_of(BREAK_WHY, "y = 1"))
        self.assertTrue(res["reason"])
        self.assertIn(event_line(t, res), (None, line_of(BREAK_WHY, "break")))

    def test_uncalled_function_has_no_event(self):
        t = run(NEVER_CALLED)
        res = engine.why_not(NEVER_CALLED, t, line_of(NEVER_CALLED, "z = 1"))
        self.assertTrue(res["reason"])
        self.assertIsNone(res["event"])

    def test_else_of_a_true_test(self):
        t = run(ELSE_TRUE)
        res = engine.why_not(ELSE_TRUE, t, line_of(ELSE_TRUE, "y = 2"))
        self.assertTrue(res["reason"])
        self.assertEqual(event_line(t, res), line_of(ELSE_TRUE, "if x > 3"))


class ExplainTests(Base):
    def test_nearest_cause_comes_first(self):
        t = run(EXPLAIN_CHAIN)
        ev = criterion(t)
        steps = engine.explain(t, ev)
        lines = [s["line"] for s in steps]
        closure = set(engine.why(t, ev)["events"])
        for s in steps:
            self.assertTrue(s["text"])
            self.assertIn(s["event"], closure)
        for n in (1, 2, 3):
            self.assertIn(n, lines)
        self.assertLess(lines.index(3), lines.index(1))
        self.assertLess(lines.index(3), lines.index(2))
        self.assertIn("total", [s["text"] for s in steps if s["line"] == 3][0])

    def test_name_limits_the_steps(self):
        t = run(NAMES)
        steps = engine.explain(t, criterion(t), "x")
        lines = {s["line"] for s in steps}
        self.assertIn(1, lines)
        self.assertNotIn(2, lines)


class LimitTests(Base):
    def test_endless_loop_stops_at_max_events(self):
        t = run(ENDLESS, max_events=50)
        self.assertTrue(t["truncated"])
        self.assertLessEqual(len(t["events"]), 50)

    def test_endless_loop_with_bare_except_still_stops(self):
        t = run(ENDLESS_EXCEPT, max_events=50)
        self.assertTrue(t["truncated"])
        self.assertLessEqual(len(t["events"]), 50)

    def test_small_program_not_truncated(self):
        self.assertFalse(run(CHAIN)["truncated"])

    def test_long_value_is_cut_to_120_characters(self):
        src = 's = "x" * 500\nprint(len(s))\n'
        t = run(src)
        self.assert_plain(src, t)
        vals = [r["value"] for e in t["events"] for r in e["reads"] if r["name"] == "s"]
        self.assertTrue(vals)
        self.assertTrue(all(len(v) <= 120 for v in vals))

    def test_huge_and_recursive_values(self):
        src = "a = []\na.append(a)\nbig = list(range(100000))\nprint(len(a), len(big))\n"
        t = run(src)
        self.assert_plain(src, t)
        big = [w["value"] for e in t["events"] for w in e["writes"] if w["name"] == "big"]
        self.assertTrue(big and big[0].startswith("[0, 1, 2"))


class BehaviourTests(Base):
    def test_output_and_errors_match_plain_python(self):
        for name, src, stdin in EQUIVALENT:
            with self.subTest(name):
                self.assert_plain(src, run(src, stdin), stdin)

    def test_repr_with_side_effects_is_not_run(self):
        src = ("calls = 0\n"
               "class Noisy:\n"
               "    def __repr__(self):\n"
               "        global calls\n"
               "        calls += 1\n"
               "        print('from repr')\n"
               "        return 'noisy'\n"
               "n = Noisy()\n"
               "print('done')\n"
               "print('calls', calls)\n")
        t = run(src)
        self.assert_plain(src, t)

    def test_repr_that_raises_does_not_crash_the_trace(self):
        src = ("class Bad:\n"
               "    def __repr__(self):\n"
               "        raise RuntimeError('no repr')\n"
               "b = Bad()\n"
               "print('ok')\n")
        t = run(src)
        self.assertTrue(t["ok"])
        self.assert_plain(src, t)


# ---------------------------------------------------------------- gaps found by review

CLASS_SHADOW = """\
n = 1              # +
class C:
    n = 99         # -
print(n)           # +
"""

TRY_LINK = """\
try:
    x = int("zz")  # +
except ValueError:
    x = -1         # +
print(x)           # +
"""

MATCH = """\
v = 3              # +
match v:           # +
    case 3:
        y = 10     # +
    case _:
        y = 0      # -
print(y)           # +
"""

PASS_WHY = """\
flag = False       # +
if flag:           # +
    pass           # -
print("done")
"""

DEQUE_HEAP = """\
from collections import deque    # +
import heapq                     # +
d = deque([1])                   # +
d.appendleft(0)                  # +
h = [5]                          # +
heapq.heappush(h, 2)             # +
other = [9]                      # -
print(d[0], h[0])                # +
"""

YIELD_FROM = """\
def inner():
    yield 1              # +
    yield 2              # +
    return 7
def outer():
    total = yield from inner()   # +
    yield total          # +
out = list(outer())      # +
print(out)               # +
"""

GEN_STEPS = """\
def count(n):
    for i in range(n):       # +
        yield i * 10         # +
g = count(3)
a = next(g)                  # +
b = next(g)                  # +
print(a + b)                 # +
"""

GRID = """\
grid = [[0, 0], [0, 0]]      # +
grid[0][1] = 5               # +
grid[1][0] = 7               # -
print(grid[0])               # +
"""

NEG_INDEX = """\
xs = [1, 2, 3]     # +
xs[-1] = 9         # +
xs[0] = 8          # -
print(xs[2])       # +
"""

DEEP = """\
def down(n):
    if n == 0:
        return 0
    return 1 + down(n - 1)
print(down(900))
"""

FOREVER = """\
def forever(n):
    return forever(n + 1)
forever(0)
"""


class ReviewFixTests(Base):
    def test_class_attribute_does_not_shadow_global(self):
        self.check(CLASS_SHADOW)

    def test_except_block_depends_on_the_raising_statement(self):
        self.check(TRY_LINK)

    def test_match_case_bindings_and_body_are_traced(self):
        self.check(MATCH)

    def test_skipped_pass_has_a_reason(self):
        t = run(PASS_WHY)
        res = engine.why_not(PASS_WHY, t, line_of(PASS_WHY, "pass"))
        self.assertEqual(event_line(t, res), line_of(PASS_WHY, "if flag"))

    def test_deque_and_heapq_changes_are_traced(self):
        self.check(DEQUE_HEAP)

    def test_yield_from_passes_values_and_return_value(self):
        self.check(YIELD_FROM)

    def test_generator_steps_reach_the_consumer(self):
        self.check(GEN_STEPS)

    def test_nested_element_ignores_other_row(self):
        self.check(GRID)

    def test_negative_index_is_the_same_element(self):
        self.check(NEG_INDEX)

    def test_deep_recursion_matches_plain_python(self):
        self.assert_plain(DEEP, run(DEEP))

    def test_infinite_recursion_ends_with_recursion_error(self):
        t = run(FOREVER)
        self.assertFalse(t["ok"])
        self.assertEqual(t["error"]["type"], "RecursionError")


# ---------------------------------------------------------------- second review round

PRIVATE = """\
class A:
    def __init__(self):
        self.__x = 1         # +
    def get(self):
        return self.__x      # +
a = A()                      # +
print(a.get())               # +
"""

SHOW_SAFE = """\
from collections import defaultdict
class K:
    def __init__(self, v):
        self.v = v
    def __lt__(self, other):
        print("lt called")
        return self.v < other.v
    def __repr__(self):
        return "K"
d = {K(2): "b", K(1): "a"}
print(len(d))
class V:
    def __repr__(self):
        print("repr called")
        return "v"
dd = defaultdict(list)
dd["a"] = V()
print(len(dd))
"""

COUNTS = """\
counts = {}                               # +
for w in ["a", "b", "a"]:
    counts[w] = counts.get(w, 0) + 1      # +
for k, v in counts.items():               # +
    print(k, v)                           # +
"""

ELEM_ALIAS = """\
a = {}                   # +
a["k"] = 1               # +
d = a                    # +
print(d["k"])            # +
"""

MAP_CALL = """\
def double(x):
    return x * 2        # +
xs = [1, 2]             # +
ys = list(map(double, xs))   # +
print(ys)               # +
"""

AUG_ALIAS = """\
xs = [1]                 # +
ys = xs                  # +
ys += [3]                # +
print(xs)                # +
"""

CALLEE_RAISE = """\
def parse(s):
    return int(s)       # +
try:
    v = parse("zz")     # +
except ValueError:
    v = -1              # +
print(v)                # +
"""

DEFAULTDICT = """\
from collections import defaultdict   # +
dd = defaultdict(list)                # +
dd["a"].append(1)                     # +
print(dict(dd))                       # +
"""

IS_PRIME = """\
def is_prime(k):
    for n in range(2, k):   # +
        if k % n == 0:      # +
            return False    # -
    return True             # +
print(is_prime(7))          # +
"""

MANY_KEYS = """\
d = {}
for i in range(2000):
    if i not in d:
        d[i] = i
print(len(d))
"""

WITH_WHY = """\
import io
flag = False                    # +
if flag:                        # +
    with io.StringIO("x") as f:
        y = f.read()
print("done")
"""

GEN_THROW = """\
def gen():
    try:
        yield 1
    except ValueError:
        yield 2
g = gen()
print(next(g))
print(g.throw(ValueError()))
"""

LONG_CHAIN = """\
total = 0
for i in range(5000):
    total += i
print(total)
"""


class ReviewRoundTwoTests(Base):
    def test_private_attribute_round_trip(self):
        self.check(PRIVATE)

    def test_display_does_not_run_user_code(self):
        self.assert_plain(SHOW_SAFE, run(SHOW_SAFE))

    def test_library_method_reads_whole_receiver(self):
        self.check(COUNTS)

    def test_element_read_keeps_name_binding(self):
        self.check(ELEM_ALIAS)

    def test_function_called_by_builtin_links_its_return(self):
        self.check(MAP_CALL)

    def test_augmented_assignment_through_alias_is_a_change(self):
        self.check(AUG_ALIAS)

    def test_exception_from_callee_links_the_raising_line(self):
        self.check(CALLEE_RAISE)

    def test_defaultdict_contents_are_walked(self):
        self.check(DEFAULTDICT)

    def test_return_after_loop_depends_on_inner_if(self):
        self.check(IS_PRIME)

    def test_many_keyed_stores_keep_reads_linear(self):
        t = self.check(MANY_KEYS)
        reads = sum(len(e["reads"]) for e in t["events"])
        self.assertLess(reads, 50000)

    def test_why_not_steps_out_of_with_statement(self):
        t = run(WITH_WHY)
        res = engine.why_not(WITH_WHY, t, line_of(WITH_WHY, 'y = f.read()'))
        self.assertEqual(event_line(t, res), line_of(WITH_WHY, "if flag"))

    def test_generator_throw_keeps_frames_balanced(self):
        t = run(GEN_THROW)
        self.assert_plain(GEN_THROW, t)
        self.assertTrue(t["ok"])

    def test_why_on_long_trace_is_fast(self):
        import time
        t = run(LONG_CHAIN)
        start = time.time()
        engine.why(t, criterion(t))
        engine.explain(t, criterion(t))
        self.assertLess(time.time() - start, 5.0)


SORTED_KEY = """\
def score(x):
    return -x           # +
xs = [1, 3, 2]          # +
print(sorted(xs, key=score))   # +
"""

ADD_DUNDER = """\
class V:
    def __init__(self, n):
        self.n = n
    def __add__(self, o):
        return V(self.n + o.n + 0)  # +
a = V(1)                # +
b = V(2)                # +
c = a + b               # +
print(c.n)              # +
"""

PROPERTY = """\
class Q:
    @property
    def area(self):
        return 3 * 4        # +
q = Q()                     # +
print(q.area)               # +
"""


class IndirectCallTests(Base):
    def test_sorted_key_function_return_is_linked(self):
        self.check(SORTED_KEY)

    def test_dunder_method_return_is_linked(self):
        self.check(ADD_DUNDER)

    def test_property_return_is_linked(self):
        self.check(PROPERTY)


# ---------------------------------------------------------------- reported engine faults

CLASS_BODY = """\
class K:
    a = 1       # +
    b = 2       # -
print(K.a)      # +
"""

CLASS_CHANGED_LATER = """\
class Counter:
    count = 0
    def show(self):
        return self.count   # +
c = Counter()               # +
Counter.count += 5          # +
print(c.show())             # +
"""

CLASS_INHERITED = """\
class A:
    x = 1       # -
class B(A):
    pass
A.x = 2         # +
print(B.x)      # +
"""

WALRUS_WHILE = """\
n = 5
while (n := n - 1) > 2:   # +
    pass
print(n)                  # +
"""

WALRUS_IF = """\
def g(v):
    return v * 3          # +
if (m := g(2)) > 2:       # +
    pass
print(m)                  # +
"""

WALRUS_COMP = """\
xs = [1, 2, 3]
ys = [y := x * 2 for x in xs]   # +
print(y)                        # +
"""

GROW_LIST = """\
xs = [1]
for x in xs:
    if x < 3:
        xs.append(x + 1)        # +
print(x)                        # +
"""

GROW_ENUMERATE = """\
xs = [1]
for i, x in enumerate(xs):
    if x < 3:
        xs.append(x + 1)        # +
print(x)                        # +
"""

GROW_SET = """\
s = {1}
for x in s:
    s.add(2)                    # +
"""

GROW_DICT_VIEW = """\
d = {1: 1}
for k, v in d.items():
    if k < 3:
        d[k + 1] = 1            # +
print(k)
"""

LOOP_UNRELATED = """\
xs = [1]
other = 9                       # -
for x in xs:
    if x < 3:
        xs.append(x + 1)        # +
print(x)                        # +
"""

EARLY_RETURN = """\
items = []                      # +
def find(t):
    for x in items:             # +
        if x == t:
            return "found"
    return "missing"            # +
print(find(1))                  # +
"""

EARLY_RETURN_NO_MATCH = """\
items = [5]                     # +
def find(t):
    for x in items:             # +
        if x == t:              # +
            return "found"
    return "missing"            # +
print(find(1))                  # +
"""

SETATTR_STORE = """\
class O:
    pass
o = O()
other = 9                       # -
setattr(o, "color", "red")      # +
print(o.color)                  # +
"""

VARS_STORE = """\
class O:
    pass
o = O()
vars(o)["x"] = 7                # +
print(o.x)                      # +
"""

DICT_DUNDER_SETITEM = """\
d = {}                          # +
d.__setitem__("k", 2)           # +
print(d["k"])                   # +
"""

YIELD_FROM_RETURN = """\
def gen():
    k = 10                      # +
    yield 1
    return k * 2                # +
def outer():
    r = yield from gen()
    print(r)                    # +
for _ in outer():
    pass
"""

SLOTS_LIST_APPEND = """\
from dataclasses import dataclass
@dataclass(slots=True)
class B:
    items: list
b = B([1])
b.items.append(3)               # +
print(b)                        # +
"""

TRY_THEN_RETURN = """\
def conv(s):
    try:                        # +
        int(s)
    except ValueError:
        return "bad"
    return "good"               # +
print(conv("5"))                # +
"""

LAMBDA_YIELD = """\
g = (lambda: (yield 1))()
print(next(g))
"""

WITH_SWALLOWED = """\
class Swallow:
    def __enter__(self):
        return self
    def __exit__(self, *a):
        return True
log = []
with Swallow():
    raise ValueError("boom")
    log.append(1)
print(len(log))
"""


class ReportedFaultTests(Base):
    """One test per engine fault found by the break tests and the benchmark. Each program is also
    compared with plain Python (stdout and error), so the rewrite is checked not to change behaviour."""

    def test_class_body_assignment_is_its_own_cause(self):
        self.check(CLASS_BODY)

    def test_class_attribute_changed_later_reaches_instance_read(self):
        self.check(CLASS_CHANGED_LATER)

    def test_inherited_class_attribute_store_is_found(self):
        self.check(CLASS_INHERITED)

    def test_walrus_in_while_test_is_recorded(self):
        self.check(WALRUS_WHILE)

    def test_walrus_in_if_test_is_recorded(self):
        self.check(WALRUS_IF)

    def test_walrus_in_comprehension_is_recorded(self):
        self.check(WALRUS_COMP)

    def test_explain_walrus_cause_is_the_test(self):
        t = run(WALRUS_WHILE)
        steps = engine.explain(t, t["stdout"][-1]["event"])
        test_line = line_of(WALRUS_WHILE, "while (n")
        self.assertEqual(steps[1]["line"], test_line)
        self.assertIn("n became 2 here", steps[1]["text"])

    def test_list_grown_in_loop_is_linked_to_later_items(self):
        self.check(GROW_LIST)

    def test_enumerate_over_growing_list_is_linked(self):
        self.check(GROW_ENUMERATE)

    def test_set_changed_in_loop_is_linked_to_crash(self):
        self.check(GROW_SET)

    def test_dict_items_grown_in_loop_is_linked_to_crash(self):
        self.check(GROW_DICT_VIEW)

    def test_unrelated_statement_stays_out_of_loop_slice(self):
        self.check(LOOP_UNRELATED)

    def test_early_return_after_empty_loop_keeps_loop_and_list(self):
        self.check(EARLY_RETURN)

    def test_early_return_after_loop_without_match_keeps_the_if(self):
        self.check(EARLY_RETURN_NO_MATCH)

    def test_setattr_store_is_linked_to_read(self):
        self.check(SETATTR_STORE)

    def test_vars_dict_store_is_linked_to_attribute_read(self):
        self.check(VARS_STORE)

    def test_explicit_dunder_setitem_is_linked(self):
        self.check(DICT_DUNDER_SETITEM)

    def test_yield_from_return_value_is_linked(self):
        self.check(YIELD_FROM_RETURN)

    def test_list_change_inside_slots_dataclass_is_linked_to_print(self):
        self.check(SLOTS_LIST_APPEND)

    def test_statement_after_try_with_returning_handler_is_controlled(self):
        self.check(TRY_THEN_RETURN)

    def test_lambda_with_yield_runs_as_plain_python(self):
        self.check(LAMBDA_YIELD)

    def test_user_getattribute_is_not_run_by_the_engine(self):
        # isinstance() looks up __class__, which would run this user hook on every check
        src = """\
class W:
    def __getattribute__(self, n):
        if n == "__class__":
            print("class asked")
        return object.__getattribute__(self, n)
w = W()
xs = [w]
print("done")
"""
        t = run(src)
        self.assert_plain(src, t)

    def test_why_not_names_raise_swallowed_by_with_block(self):
        t = run(WITH_SWALLOWED)
        res = engine.why_not(WITH_SWALLOWED, t, line_of(WITH_SWALLOWED, "log.append(1)"))
        self.assertEqual(event_line(t, res), line_of(WITH_SWALLOWED, 'raise ValueError'))
        self.assertIn("ended the with block", res["reason"])

    def test_why_not_does_not_call_uncaught_raise_suppressed(self):
        t = run(WITH_UNCAUGHT)
        res = engine.why_not(WITH_UNCAUGHT, t, line_of(WITH_UNCAUGHT, "log = 1"))
        self.assertNotIn("suppressed", res["reason"])
        self.assertNotIn("ended the with block", res["reason"])
        self.assertEqual(event_line(t, res), line_of(WITH_UNCAUGHT, 'raise ValueError'))


WHILE_EXIT = """\
def f(n):
    while n > 0:
        n -= 1
        if n == 100:            # +
            return "found"
    return "missing"            # +
print(f(3))                     # +
"""

NESTED_FOR_EXIT = """\
grid = [[]]
def first_hit(grid):
    for row in grid:            # +
        for x in row:           # +
            if x:
                return x
    return None                 # +
print(first_hit(grid))          # +
"""

TRY_HANDLER_LEAVES = """\
def parse(s):
    try:
        return int(s)
    except ValueError:          # +
        pass
    return 0                    # +
print(parse("x"))               # +
"""

WITH_UNCAUGHT = """\
class Plain:
    def __enter__(self):
        return self
    def __exit__(self, *a):
        return False
with Plain():
    raise ValueError("bad")
    log = 1
"""

SETATTR_ON_CLASS = """\
class K:
    a = 1
    b = 1
k = K()
setattr(K, "b", 2)
print(k.b)
print(K.a)
"""


class GuardAndStoreTests(Base):
    def test_while_exit_is_controlled_by_body_guard(self):
        self.check(WHILE_EXIT)

    def test_nested_loop_header_is_a_guard(self):
        self.check(NESTED_FOR_EXIT)

    def test_try_whose_handler_returns_cites_the_handler(self):
        self.check(TRY_HANDLER_LEAVES)

    def test_setattr_on_class_is_a_store_of_one_key(self):
        t = run(SETATTR_ON_CLASS)
        self.assert_plain(SETATTR_ON_CLASS, t)
        set_line = line_of(SETATTR_ON_CLASS, "setattr(K")
        values = [w for w in t["stdout"] if w["text"] != "\n"]  # print writes its newline separately
        by_k_b = set(engine.why(t, values[0]["event"])["lines"])
        by_K_a = set(engine.why(t, values[1]["event"])["lines"])
        self.assertIn(set_line, by_k_b)
        self.assertIn(line_of(SETATTR_ON_CLASS, "a = 1"), by_K_a)
        self.assertNotIn(line_of(SETATTR_ON_CLASS, "b = 1"), by_K_a)


class CallResultQuestionTests(Base):
    """Asking about one call result on a line: the arguments of that call are causes, its neighbours are not."""

    def test_argument_of_the_call_asked_about(self):
        self.check("x = 5         # +\ny = 7         # -\ndef f(a):     # +\n    return a + 1  # +\nprint(f(x), y)    # +\n", name="f()")

    def test_nested_calls_and_a_neighbour_before(self):
        self.check("x = 5         # +\ny = 7         # -\ndef f(a):\n    return a + 1  # +\ndef g(b):\n    return b * 2  # +\n"
                   "print(y, g(f(x)))  # +\n", name="g()")

    def test_argument_the_function_never_uses(self):
        self.check("x = 5         # -\ndef f(a):\n    return 1  # +\nprint(f(x))   # +\n", name="f()")

    def test_explain_and_the_shortlist_agree_with_why(self):
        src = "x = 5\ny = 7\ndef f(a):\n    return a + 1\nprint(f(x), y)\n"
        t = run(src)
        event = criterion(t)
        want = engine.why(t, event, "f()")["events"]
        self.assertEqual(sorted(s["event"] for s in engine.explain(t, event, "f()")), want)
        lines = engine.why(t, event, "f()")["lines"]
        self.assertEqual(sorted(rank(src, t, event, "f()")[:len(lines)]), lines)


if __name__ == "__main__":
    unittest.main()
