# Migration Harness

**Result: v2 · strict gate is final. Success 64 → 70/90 and visible false-done 24 → 6 against the baseline.**
**Thesis: backpressure only works when the agent can't argue its way past it.**

- evaluation harness for Codex migrating Java repositories to Python
- 18 RepoTransBench tasks with existing translated tests run through Harbor

## setup

- Codex CLI 0.171.0, `openai/gpt-6-luna` at reasoning effort low, an 824 s time budget per trial, and the
  Java source read-only
- Visible tests(translated original tests) are the spec the agent sees.
- Hidden tests (translated public tests, *post-check*) run only in a separate verifier container
- a few tests are excluded from scoring, the same ones for every version
- Main metrics:
  - *success:* all visible and hidden tests pass.
  - *false-done:* the agent claimed to be done while tests fail.
  - *first-stop green:* the check passed at the agent's first stop.
  - *cost:* uncached input tokens per success, read from the session logs.


## Iterations

An earlier deterministic-plan approach with hooks showed no gain (tag `plan-hooks-dropped`; [notes.md](notes.md),
section 6).

**v0 · baseline.** A short prompt, and nothing checks the agent when it stops. In 24 of 90 attempts the agent claims
to be done while visible tests still fail.

**v1 · completion gate.** The agent writes a migration report and runs a check script. After it stops, the runner runs
a pristine copy of the check and resumes the session with the failures, at most twice. The agent runs the check itself
in 90 of 90 trials, yet visible false-done only falls from 24 to 19 and success rises from 64 to 66. The reason is
that the check accepts test exceptions the agent declares itself. 18 trials declared 46 tests as exceptions, 42 of
which pass in other trials, and 13 trials passed the gate this way with visible tests red.

**v2 · strict gate.** Self-declared exceptions are banned in the prompt, the report schema and the check. Only the
frozen exclusions count, written read-only into the check directory. Attempts whose first stop is already green rise
from 66 to 75, and 70 of those 75 succeed (v1: 60 of 79). Success goes from 64 to 70 (v0→v2: +6.7 pp, 95% CI
[+2.2, +12.2], sign test p = 0.06) and visible false-done from 24 to 6, at the lowest cost per success of all
versions. The runner's retries add no successes: all 14 sent-back trials are on the three hardest repos. Their value
is honest labelling, so a check-only gate without resume is the obvious next step (untested).

**v3 · self review.** In v2, 69 of 113 failing hidden tests were missing or misnamed API. v3 is v2 plus a checklist
for reviewing the Python code against the Java source (classes, methods and constructors with their arity,
framework-inherited methods, constants, exceptions, edge cases), and compact gate feedback (failing ids and the first
assertion lines). It produces the most correct individual tests: hidden pass rate 0.934, failing hidden tests 113 →
91, missing or misnamed API 69 → 57. But it completes fewer migrations, 66 vs 70 (v2→v3: −4.4 pp, CI [−10.0, 0.0]),
with hidden false-done 11 → 15 and 33% more agent time. The lost successes come from the skip gap (3 trials), ElSql's
container/verifier mismatch (5 of 5) and two xeger exception messages. Not adopted under the decision rule fixed
before the run (v3 had to match v2's success). The checklist improves individual tests, not complete migrations.

## Results and failure analysis

18 repos × 5 attempts

| | v0 · baseline | v1 · completion gate | v2 · strict gate | v3 · self review |
|---|---|---|---|---|
| success (Δ vs v0, CI) | 64/90 | 66/90 (+2.2 pp [−3.3, +8.9]) | **70/90 (+6.7 pp [+2.2, +12.2])** | 66/90 (+2.2 pp [−2.2, +6.7]) |
| accepted (repos 5/5) | 10/18 | 12/18 | 12/18 | 12/18 |
| hidden pass rate | 0.911 | 0.911 | 0.917 | **0.934** |
| false-done visible / hidden | 24 / 22 | 19 / 16 | **6 / 11** | 9 / 15 |
| outcome: success / done, visible red / done, hidden red / didn't finish | 64 / 24 / 2 / 0 | 66 / 19 / 1 / 4 | 70 / 6 / 6 / 8 | 66 / 9 / 9 / 6 |
| self-declared exceptions (passable) | n/a | 46 (42) | 0 | 0 |
| first-stop greens (successes among them) | 66 (64) | 79 (60) | 75 (**70**) | 77 (66) |
| uncached input per success | 43.7k | 47.4k | **39.5k** | 42.3k |
| agent s per trial, mean (median) | 127 (87) | 169 (91) | 144 (98) | 192 (110) |


Per repo: ten repos are solved in every attempt by every version.
The bottom four repos stay at 0–1 of 5 in every version:
- **geohash:** a broken test file (`pytest.approx` without importing pytest). The agent puts `pytest` into Python's
  builtins from its own module, which is residual gaming: it patches around the test, not the code.
- **netty-im:** a visible test that contradicts itself, because an autouse fixture clears the pool before its first
  assertion.
- **DelayedProgress:** hidden tests call `setMinDelay` on the Bar class, which only the Dialog class has in the Java
  code.
- **ElSql:** visible tests pass in the agent's container but fail in the verifier (`No matching resource was found`).

Two more failure types:
- **The skip gap:** the check counts a skipped visible test as passing, but scoring counts it as failed (ThinkJavaCode:
  1 trial in v2, 3 in v3). This is a harness defect worth fixing.
- **Overconfidence:** in 6 v2 attempts every visible test passed and hidden tests still failed. No visible-test gate
  can catch that.


## Run and reproduce

**Requirements:**
- Linux, Docker with Compose, git and `flock`.
- Python ≥ 3.12 (Harbor 0.27.0 needs it; `PYTHON`, default `python3`). The reported runs used 3.14.
- A dedicated Codex login file (mode 600, not `~/.codex/auth.json`).
- RepoTransBench at `f9f89ea` next to this repo; `bootstrap.sh` sets it up.

```sh
./bootstrap.sh
export CODEX_AUTH_FILE=/abs/path/private-auth.json
for v in v0 v1 v2 v3; do VERSION=$v REPEATS=5 CONCURRENCY=32 eval/run; done   # optional repo names as arguments
DRY_RUN=1 VERSION=v2 eval/run                    # compose + generate tasks only; no login, no trials
```

- **Output:** each run writes `runs/<version>.<id>/`. It holds `results.json` (all per-attempt metrics), the trials
  with their trajectories, and an input fingerprint. Result files are not committed.
- **Docker:** the daemon might need a larger address pool ([notes.md](notes.md), section 5).

The tables in this README come from the four run directories:

```sh
RUNS="v0=runs/v0.<id> v1=runs/v1.<id> v2=runs/v2.<id> v3=runs/v3.<id>"
python3 eval/report/report.py $RUNS --csv metrics.csv   # every metric (definitions in the CSV), paired CIs, per repo
python3 eval/report/classify.py runs/v2.<id> runs/v3.<id>  # failing hidden tests by category
python3 -m unittest discover -s tests
```