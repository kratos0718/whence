# Does the Whence explanation help one AI model find the bug?

## Question

When one AI model is given a small buggy Python program and a wrong printed total, does
the Whence explanation of that run help it name the faulty line, compared with the model
alone?

## Rules

- **Design, as the saved data shows it:** 20 small programs, each with one known bug at
  one line (`bug_line`). Two arms, `alone` and `whence`. Two repeats per program per arm:
  80 runs. A run is right only if the answered line equals `bug_line` exactly.
- **Prompt, the same for both arms:** "A Python program prints a wrong value. Exactly one
  existing line is wrong. Find it. Answer from reading only: do not run code, open files,
  search, or use any tool other than the one that returns your answer." Then the program
  with line numbers, and the wrong output with the expected total.
- **Pre-registration:** I found no written rules record. I searched the run's workflow
  folder and the session folder (read only). The prompts above are the only protocol
  record, so "fixed in advance" cannot be confirmed.
- **One AI model**, at a low reasoning setting, as recorded for the run.

## What each arm received

- `alone`: the prompt above, nothing else.
- `whence`: the same prompt plus one paragraph from the debugger. By a setup mistake, this
  paragraph was the real explanation text for only 10 of the 20 programs. For the other
  10 it only said where the explanation was saved, without its content.

## Result

| Arm | Right | Total | No answer |
|---|---|---|---|
| alone | 40 | 40 | 0 |
| whence | 40 | 40 | 0 |

- Programs where the arms disagreed: 0 of 20. Paired difference 0; sign test p = 1.0.
- Upper bound (one-sided 95%) on the share of programs where the arms could differ:
  about 14%, assuming independent programs.
- The bug was inside the slice in 17 of 20 programs. Mean share of executed lines
  covered by the slice: 0.6305.

These counts were recomputed from `ai_experiment.json` by script and match the reported
figures.

## Why this shows nothing about usefulness

- **The model needed no help.** Alone it found all 20 bugs, both times. No tool could have
  shown a benefit on programs this easy.
- **Half of the treatment was missing.** Only 10 programs (20 runs) got the real
  explanation. Those 20 runs were all right, and so were the matching runs without it.

So this run cannot say whether the explanation helps. It must not be quoted as evidence
for or against.

## What this does not show

- Whether the explanation helps or hurts, on any program.
- Harder bugs, other models, higher reasoning settings, or realistic code.
- Anything about fairness of the explanation itself. Both prompts contain the
  symptom (the wrong total and the expected total).
- Run-to-run variance. Two repeats per program are too few to estimate it.

## Next step

Use bugs the model misses on its own, and check that every prompt really contains the
explanation text. Write the rules down before
the run, with the exact prompts. Add enough programs to produce discordant pairs.
