# Whence benchmark: rules

These rules were written before any engine existed and are fixed before the
first real run. Only the changelog at the end may record changes, with the
reason.

## What is measured

Whence answers "why did this value come out this way?" for one run of a
program. The benchmark asks: for a program with one known bug and a test
input that exposes it, does the backward slice from the wrong output (or from
the crash) contain the faulty line, and how many executed lines does the slice
leave the user to read?

Source: QuixBugs (github.com/jkoppel/QuixBugs, MIT). The benchmark reads it from
the path given on the command line and never copies it into this project.

* buggy program: `python_programs/<name>.py`
* correct program: `correct_python_programs/<name>.py`
* test inputs: `json_testcases/<name>.json`, one `[[args...], expected]` per line

Command:

    python3 bench/run.py PATH [--engine FILE] [--limit S] [--out FILE]

* `PATH` is the QuixBugs checkout.
* `--engine` defaults to `whence/engine.py` next to `bench/` in this project.
* `--limit` is the time limit for one engine call, in seconds (default 10).
* `--out` is the results file (default `bench/results.json`).

Units: every line number is turned into a **statement line** before any
measure. A physical line inside a multi-line statement maps to the statement's
first line. A compound statement maps only its header lines (for example
`while n:`). Docstrings are dropped. Lines not covered by a statement map to
themselves. The engine reports statements, so the reference (settrace) and the
faulty line use the same mapping.

## Which programs count

Each program in `python_programs/` (not `*_test.py`, not `node.py`) goes into
exactly one category, checked in this order:

1. **excluded: no-correct-version**, **multi-line-fix**, or **no-diff**, from
   the fix classification below.
2. **excluded: needs-test-code-inputs**, when there is neither a
   `json_testcases/<name>.json` nor a `python_testcases/test_<name>.py`. No
   program is excluded this way today.
3. **excluded: float-tolerance**, when the test file uses `pytest.approx` in
   any form other than `pytest.approx(expected, abs=input_data[-1])`, the form
   `sqrt` uses. That form is supported and compared as `abs(value - expected) <= tol`.
4. **excluded: no-failing-input**, when no input makes the buggy program fail.
   **excluded: oracle-never-passes**, when the correct version passes no input
   (a warning is printed). **excluded: reference-timeout**, when the reference
   child overruns 120 s.
5. **missing_line:** the fix adds a line. Run, reported separately.
6. **counted:** the fix replaces one logical line, and the buggy program fails
   on at least one input.
7. **hang:** the chosen failing input only makes the buggy program hang (see
   below). Reported separately.

Inputs come from one of two sources:

* JSON programs: each line of `json_testcases/<name>.json`. The oracle is
  `==` to the expected value (tuples are converted to lists on both sides), or
  the `approx` form above.
* Graph programs (`test_<name>.py` with no JSON file): each `test*` function in
  the test file is one input. The item is the test file's module-level setup
  (its imports and the `use_correct` switch are dropped), plus `node.py` from
  `python_programs/`, plus the test function and a call to it. The oracle is the
  test's own asserts: the test passes if it raises nothing. Since the program
  runs before the test's assert, a buggy run fails with `AssertionError`, and
  the outcome is a crash whose criterion is the assert statement.
  Program lines stay `1..N`. The test and node.py lines are outside that range
  and are not counted in any measure, but the number of them in a slice is
  reported as `outside_in_slice`.

Every excluded program is listed in `results.json` with its reason. Nothing is
dropped silently.

## How the faulty line is found

The buggy and correct files are normalised with `tokenize`: comments, blank
lines and bare string statements (docstrings) are dropped, and the tokens of
each logical line are joined with single spaces. Then
`difflib.SequenceMatcher` compares the two lists of logical lines.

* **counted:** exactly one differing block, a replacement of one logical line by
  one logical line. The faulty line is the first physical line of the buggy
  logical line, mapped to its statement line.
* **missing_line:** exactly one differing block, an insertion: the correct
  version has a logical line the buggy version lacks. A slice cannot contain a
  line that does not exist, so there is no hit column for these. They report
  slice size and executed count only.
* **multi-line-fix:** anything else. **no-diff:** the two versions are equal
  after normalisation (excluded, reason recorded).

## Which input is used

Each input in `json_testcases/<name>.json` is run on the buggy and the correct
program, in file order. The driver is appended after the program text:

```
_whence_result = NAME(*INPUT)
if hasattr(_whence_result, "__next__"):
    _whence_result = list(_whence_result)
print(_whence_result)
```

For JSON inputs, values are compared after converting tuples to lists,
recursively, on both sides (`hanoi` returns tuples, and its JSON uses lists).
Then:

* An input is **usable** only if the correct program passes it (its value
  equals the expected value). Unusable inputs are skipped and counted.
* An input is **failing** if the usable buggy run raises, returns a value that
  differs from the expected value, or hangs.
* Among failing inputs, prefer a non-hang input. Then take the one with the
  fewest line events in the buggy reference run. Ties go to the earlier file
  position. This choice depends only on the reference run, not on the engine.

Program lines are `1..N`, where N is the number of lines in the program file.
Driver lines (for JSON inputs) and test or node.py lines (for graph inputs) are
after N. They are never counted in any measure.

Docstrings are removed before any count. A bare string statement runs as a
line event in CPython, so the lines of every docstring are removed from the
reference executed set, the traceback set, the engine's executed lines and the
engine's slice. (`gcd` executes 3 statement lines, not 4.)

## Outcome classes

* **wrong:** the buggy run completes with a value that differs from the
  expected value. The criterion event is the event of the last stdout entry
  (the driver's print).
* **crash:** the buggy run raises. The criterion event is `error.event`.
* **hang:** the buggy run exceeds the reference limit. The limit is 500,000
  line events (deterministic, counted by settrace), with a 5 s wall-clock
  backup. Hangs are separate from the headline. The criterion is the last
  event of the engine's trace, and the table reports hit, slice and executed
  numbers for them.

The reference run is a child process that uses `sys.settrace` to get the
executed program lines, the line-event count, the traceback lines (for
crashes) and the last line of stdout. These baselines do not depend on the
engine.

## What is sent to the engine

The engine gets `source = program text + "\n\n" + driver`, with `stdin = ""` and
`max_events = 20000`. The harness calls `trace(source, stdin, max_events)` and
then `why(trace, criterion_event)` with no name.

Each engine call runs in its own child process with the time limit `--limit`
(default 10 s). Children run with `python3 -I`, in a fresh temporary working
directory, and write their results to a file, because traced programs print.
Only one child process runs at a time.

## Engine result checks

The engine must reproduce the reference failure. Otherwise the case is a tool
failure (a miss):

* crash: `error.type` equals the reference exception type name, and the
  criterion event is `error.event`.
* wrong: the engine's trace has no error, and its last stdout entry, stripped
  of whitespace, equals the reference's last stdout line. Both are compared
  after replacing `0x[0-9a-fA-F]+` with `0x?`.
* hang: the engine's trace is `truncated` true.

## Measures

For each counted program with a wrong or crash outcome:

1. **Hit:** the faulty statement line is in `why(...)["lines"]`, after mapping
   to statements, dropping docstrings and keeping `1..N`.
2. **Slice size:** the number of distinct program statement lines in that slice.
3. **Baseline, all executed:** the number of distinct program statement lines
   executed in the reference run.
4. **Baseline, traceback (crashes only):** the number of distinct program
   statement lines in the Python traceback of the reference run, and whether
   the faulty statement is in it (`traceback_hit`). For graph crashes the
   traceback holds only test frames, so this baseline is 0 for them.
5. **Fault executed:** whether the faulty statement ran in the failing run. A
   faulty line that never ran cannot be in any backward slice, so it is a miss.
6. **Engine executed-line agreement:** whether the engine's `executed_lines`
   (program lines, mapped) equal the reference set. This is a sanity check. It
   is not part of the score.

### Tool failures are misses

These count as misses (hit = false, slice size = 0, with the reason recorded):

* the engine call times out
* the engine child fails, returns something that is not valid JSON, or the
  trace or the `why` result is missing a required key or has the wrong type
* the engine raises an exception
* the trace is `truncated` before the criterion event is reached
* the trace has no stdout entry and no error event when the program should
  have produced one
* the engine's failure does not match the reference (see "Engine result checks")

Misses stay in the denominator.

### Headline numbers

* hit rate = hits / counted wrong and crash cases (misses included)
* fault-executed rate, so that misses caused by unexecuted faults are visible
* median slice size over answered cases (the engine returned a valid slice)
* median reference baseline (all executed) over the same cases
* median ratio = slice size / all executed, over answered cases
* traceback baseline for the crash cases, with the slice size beside it

Missing-line and hang cases are in their own tables and do not enter the
headline.

## Time limits

* engine call: `--limit` seconds (default 10)
* reference child (all inputs of one program): 120 s, killed on overrun.
  An overrun is recorded as `reference-timeout`, and the program is excluded.
* per run inside the reference child: 500,000 line events or 5 s.

## Output

`bench/results.json` holds the settings (including the QuixBugs commit), every
program's outcome and reason, and the summary numbers. The script also prints
one row per program and the summary. The table's miss column gives the reason
for each tool failure.

## Not tuned

The rules above were chosen before any engine existed. Nothing here is set
from a result. If the harness has a bug, the fix goes in the changelog with the
date and the reason. The rules themselves do not change.

## Changelog

* before first engine run: statement-line units, tuple normalisation, input
  choice by fewest line events, hang limit by line events, engine result checks,
  engine limit lowered from 60 s to 10 s. These came from a review of the first
  draft of these rules.
* during stub testing (no real engine yet, no real numbers): sys.stdin is swapped
  directly, because contextlib has no redirect_stdin; stdout writes are joined
  per print event, because the contract gives one entry per write; the
  miss summary is split into counted and hang.
* second review, before the first engine run: the graph programs are included,
  using the test functions as inputs and the test's own asserts as the oracle
  (this replaces the "known gap" line above). sqrt is included with its exact
  tolerance form. Docstring lines are removed from every count. A traceback
  hit column is added. The engine's slice is checked for outside lines, which
  are reported but not counted. The run now records the QuixBugs commit.
  None of these changes was made after seeing an engine result.
* after the first engine run, before the second: output metadata only. The
  `settings` block of `results.json` now records the QuixBugs folder name and
  the engine's project-relative path, not absolute machine paths. No rule, input,
  oracle or measure changed. Reason: the file should not carry machine paths.
  A second run with identical settings gave the same `summary` and the same
  `programs` list as the first.
* after the first engine run: the engine was changed (review fixes, 1325 to 1505 lines).
  The rules and the harness did not change. The rerun gives 32 of 34 hits, up from 31
  (minimum_spanning_tree now hit). The fix was made after the first run showed that miss,
  so 31 of 34 is the untuned score. The first results are kept in
  `results_first_engine.json`. A typo in the traceback median (1 for the nine program-frame
  crashes, correct value 2) was corrected in the results section.

## Results

QuixBugs commit 4257f44b0ff1181dedaedee6a447e133219fcebf (a checkout kept outside
the project). Command, run one process at a time, niced:

    nice -n 10 python3 bench/run.py PATH_TO_QUIXBUGS

There are two engine versions. The score is reported for both, because the
second was changed after the first run:

* **First engine** (1325 lines, before the review fixes). Output:
  `bench/results_first_engine.json`. Rerunning the pre-fix engine from a copy kept
  outside the project reproduces that file exactly (same summary, same 34 rows).
* **Current engine** (`whence/engine.py`, 1505 lines). Output: `bench/results.json`.
  Wall time for this run, measured with `time`: 3.4 s.

The fix that changed the score (a loop over a container that its body mutates)
was made after the first run had shown that miss. So the first score is the
untuned one, and the current one is not an independent test.

### Summary (34 counted programs: wrong output or crash)

| Measure | First engine | Current engine | Show every executed line |
|---|---|---|---|
| hits (hit rate) | 31 (91.2%) | 32 (94.1%) | 34 (100%) |
| crashes: hits of 13 | 11 | 12 | 13 |
| wrong output: hits of 21 | 20 | 20 | 21 |
| faulty line executed | 34 of 34 | 34 of 34 | 34 of 34 |
| engine executed lines = reference | 34 of 34 | 34 of 34 | n/a |
| median size (statement lines) | 7 | 7.5 | 8 |
| median ratio slice / executed | 1.0 | 1.0 | 1.0 |
| slice equals all executed lines | 24 of 34 | 26 of 34 | n/a |
| slice smaller than executed: count (hits) | 10 (7) | 8 (6) | n/a |
| traceback hits (crashes with a program-frame traceback) | 4 of 9 | 4 of 9 | n/a |
| hang programs (separate table) | 2 hits of 2 | 2 hits of 2 | n/a |
| missing-line fixes (separate, no hit column) | 4, median slice 6.5 | 4, median slice 6.5 | n/a |
| excluded | 0 | 0 | n/a |

The 13 crashes include 4 graph tests whose only traceback frames are in the test
file, so their traceback baseline is 0. The 9 program-frame crashes have traceback
sizes 1, 1, 1, 1, 2, 2, 2, 3, 4 (median 2 lines).

"Show every executed line" is a trivial baseline. It hits all 34 faulty lines,
so on this set the slicer scores below it on hits. Its only advantage is a
slightly smaller set of lines to read (median 7.5 against 8 for the current
engine).

### What changed between the two runs

| Program | First engine (hit, slice, executed) | Current engine (hit, slice, executed) |
|---|---|---|
| minimum_spanning_tree | miss, 6, 10 | **hit**, 8, 10 |
| detect_cycle | hit, 5, 7 | hit, 7, 7 |
| get_factors | hit, 3, 4 | hit, 4, 4 |

Nothing else changed in the 34 counted rows (`results_first_engine.json` and
`results.json` hold every row).

### The two misses in the current run

1. **shortest_paths** (graph input test2). The faulty line writes
   `weight_by_edge[u, v]` (the input dict) where the correct code writes
   `weight_by_node[v]`. The line runs, but its value never reaches the returned
   dict. **Limit of dynamic slicing:** the intended write never happens, so no
   backward slice from the output can contain it. `why_not` cannot help, because
   the line ran.
2. **sieve** (input `[2]`). The faulty test is `any(...)` where the correct one is
   `all(...)`. The append on line 5 never runs, so the output `[]` has no read
   that links it to line 4. `why_not(source, trace, 5)` gives the right reason
   (the test on line 4 was false), but the benchmark scores `why` on the output
   only. **Limit of dynamic slicing** (an omission); the benchmark's criterion
   is unchanged.

### What the result does not show

* The programs are small (QuixBugs, 17 to 64 physical lines including
  docstrings), with one bug each and one reference fix. Most slices equal the
  whole executed set, so the median ratio of 1.0 says little about larger code.
* Only 8 programs have a slice smaller than the executed set. On those, the
  current engine hits 6 of 8.
* Graph crashes are judged by test asserts, so slices can include test or
  `node.py` lines. These are reported as outside lines (142 in the counted
  programs) and not counted in any measure.
* The 2 hang programs show that the criterion lies in the last-event slice. They
  do not show that the hang was diagnosed.
* One failing input per program is used: the non-hang failing input with the
  fewest line events (ties go to the earlier file position). That favours tiny
  runs.
* This is one bug per program. Programs with several bugs are not measured.
* Timing is one wall-clock figure per run, with no variance measured.
* Python versions: the benchmark was run on Python 3.13.9 only.
