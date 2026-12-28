# Whence

Whence is a Python debugger that answers "why?". After one run of a small program, you click a printed value, a variable or the crash, and it shows only the lines that produced that value in that run; everything else fades. It can also explain why a line that never ran did not run.

It then names up to five lines to check first. That shortlist is a guess, not proof.

It uses dynamic program slicing, not an AI model, and needs only the Python standard library.

**[Try it in your browser](https://kratos0718.github.io/whence/)**. Nothing to install: your code runs on your own computer, inside the page.

## Try it from the command line

You need Python 3.10 or later. The tests run on Python 3.10 to 3.14.

From the project folder, ask why line 12 of a bundled example did not run. The program reads its input from a pipe:

```
printf '120:12 80:9 200:15\n' | python3 -m whence examples/electricity_bill.py --line 12
```

First lines of the output from a real run (the answer continues with the rest of the chain):

```
paid on day 12: Rs 780.0
paid on day 9: Rs 520.0
paid on day 15: Rs 1300.0
--- whence ---
Line 12: the test on line 10 was false, so the if-branch did not run
Because of:
    10 | if paid_day > SETTINGS["due_day"]:
       line 10 test was false from paid_day ('15') and SETTINGS ('9')
```

Without `--line`, Whence explains the crash, or the last printed line. In a terminal, a program that reads input waits for you to type it and then press Ctrl-D. Outside a terminal, Whence reads standard input to its end, so add `</dev/null` when there is no input:

```
python3 -m whence examples/shop_bill.py </dev/null
```

The browser page runs the same engine in Pyodide. Serve the folder and open it:

```
python3 -m http.server 8000
```

Then open http://localhost:8000/. The first load needs internet access, because Pyodide 0.27.7 comes from cdn.jsdelivr.net. The page was checked in headless Chrome 159 on macOS, served from localhost.

## How it works

Whence runs your program once, from a copy of its source that was rewritten with Python's `ast` module. Before each statement, test, read, write, element access, call and return, the rewritten code calls a recorder. Each hook returns exactly what the original operation returned. Apart from the limits listed below, the output and any error stay the same.

The recorder keeps one event for each statement run. An event lists the values it read, the values it wrote, and the earlier event that produced each value. It also records the test that decided the statement ran, and the call that started its function.

`why` starts from the event you clicked and follows those links backwards. The set it reaches is the answer. Objects keep their own history: a store into a list or dict is recorded on that object, so an alias sees the same history.

Example:

```python
a = 2
b = 3
c = a * 10
d = b + 1
print(c)
```

Asking why the printed 20 appeared gives:

```
     5 | print(c)
       line 5 ran from c (20)
     3 | c = a * 10
       c became 20 here from a (2)
     1 | a = 2
       a became 2 here
```

Lines 2 and 4 are not in the answer, because `b` and `d` never reached `print(c)`.

To ask why a line did not run, `why_not` looks for the test, return, break or exception that stopped it.

## Benchmark

The benchmark uses QuixBugs (github.com/jkoppel/QuixBugs, MIT), commit 4257f44b0ff1181dedaedee6a447e133219fcebf. The checkout is not included in this repository. Rules and full results are in `bench/README.md`. Both runs below cover the same 34 programs that have a wrong output or a crash.

| Measure | First engine (1325 lines) | Current engine (1505 lines) |
|---|---|---|
| Faulty line in the answer | 31 of 34 (91.2%) | 32 of 34 (94.1%) |
| Median answer size (statement lines) | 7 | 7.5 |
| Median executed lines (statement lines) | 8 | 8 |
| Answer smaller than all executed lines | 10 programs, 7 hits | 8 programs, 6 hits |
| Showing every executed line, for comparison | 34 of 34 | 34 of 34 |

Limits:

* 31 of 34 is the untuned result. The engine was changed after it, to fix a loop case behind the `minimum_spanning_tree` miss, so 32 of 34 is not an independent test.
* Showing every executed line scores higher on hits than Whence does. Whence's only gain is a slightly shorter list.
* The misses are `shortest_paths` and `sieve`. In both, the bug is an omission: the correct write or append never happened, and `why` only follows writes that did happen.
* Each program has one bug, one reference fix and one failing input. The programs are small (17 to 64 lines).
* In 26 of the 34 answers, the answer has the same number of lines as the executed set, so it removed nothing.

Files: `bench/results_first_engine.json` (first run) and `bench/results.json` (current run).

## Which line to check first

The full answer can be long, so Whence sorts its lines. Lines close to the wrong value come first. Lines that feed almost everything, and lines that only name or pass on a value, are pushed down. The method is in `whence/rank.py`.

It was tested on 40 new small programs with one wrong line each. The ranking was built without seeing them. The table gives the place of the wrong line in the list.

| Order | Median place | In the first 3 | In the first 5 | In the first 10 |
|---|---|---|---|---|
| Nearest cause first | 17 | 1 | 5 | 9 |
| Whence's order | 6 | 11 | 18 | 29 |

* So the first five lines hold the wrong one in fewer than half of these programs.
* It was worse than nearest-first on 8 of the 40. Its weakest case is two names for the same list or dict. The bundled "shared cart" example shows this: the real cause is 12th.
* The programs were written for this test, so real code may give other numbers. They are not in this repository.

## In pytest

```
python3 -m pip install -e .
python3 -m pytest --why
```

Each failing test runs a second time, traced, and the report shows the lines behind the wrong value, across the project's files. The second run repeats any side effects of the test.

## For coding agents

`whence-mcp` is a small MCP server, so an agent can ask why a value came out wrong. Start it from the folder it should serve. It runs the program it is given with your own permissions, so use it only on code you trust. It passes its own protocol tests but has not been tried with a real agent.

Whether these answers help an AI model is not known. The one experiment so far could not show it, and `bench/AI_EXPERIMENT.md` says why.

## What is not supported

* `async def`, `await`, and threads are not traced.
* A `yield` inside a `lambda` runs untraced.
* `yield from` passes on `next()`, but not the values of `send()` or `throw()`.
* Iterators are followed only through plain names: `enumerate`, `zip`, `reversed`, and `items()`, `keys()`, `values()`. Others, such as `map`, are not followed.
* A store that never happened leaves no event, so `why` cannot blame it. `why_not` can explain that a line did not run.
* Reading a large container as a whole costs time that grows with its size.
* Helper names such as `_ws1` can appear in `globals()` and `locals()`.
* `__file__` is not defined, and `sys.stdout` has only `write` and `flush` (no `isatty`).
* Traced objects are kept alive until the run ends, so `__del__` and weakref timing can differ.

## Prior work

Whence builds on or relates to earlier work, and it does not claim to be first: Weiser's program slicing; the Whyline by Ko and Myers; Python Tutor; the slicer in The Debugging Book; Cyberbrain; and ipyflow.

## Run the tests

```
python3 -m unittest tests.test_engine tests.test_cli
python3 -m pytest tests
node tests/why_check.cjs
node tests/link_check.cjs
```

The first command runs 148 tests and needs only Python. The second needs pytest and runs all 215. The third needs Node.js and compares 725 answers and line orders from the page with the Python engine on the six examples. The fourth checks that a program put in a link comes back unchanged.

## Layout

* `whence/` the engine (`engine.py`), the shortlist (`rank.py`), the command line (`__main__.py`), the pytest plugin and the MCP server
* `web/` the browser page, which runs the engine in Pyodide
* `examples/` six bundled programs, with their hooks in `index.json`
* `bench/` the QuixBugs benchmark and its rules
* `tests/` unit tests and the page check

## License

MIT. See `LICENSE`.
