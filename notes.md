# Notes for reviewers

Background to the README, in one place.

## 1. Evaluation details

- **Tests:** visible tests (translated originals) are the agent's spec. Hidden tests (translated public tests) run
  only in a separate verifier container. That container restores pristine `tests/`, `pytest.ini` and `run_tests.sh`
  and deletes every `conftest.py`. A file that fails to collect scores 0 against its fixed test count. A failed or
  empty verifier run scores 0.
- **Exclusions** are frozen in `tasks/repos.json`, the same for every version.
  - *The 8 design repos:* hand-curated (trivial tests, contradictions with the Java code, invented APIs).
  - *The other 10 repos:* one mechanical rule (`tasks/invented_api.py --freeze`), applied after the v0/v1 runs and
    before every later run. It excludes a test that calls a class, method or constructor whose name and arity exist
    nowhere in the Java source.
  - *Rule exception:* calls that a framework superclass or an imported library type may provide count as existing.
    Without that exception, 38 more tests would go, 20 of which agents pass at least once.
  - *Effect:* 10 hidden tests excluded (geohash 6, fit-chart 2, netty-im 2), all failing in all 180 v0/v1 trials. On
    the curated repos the rule reproduces the hand curation (ThinkJavaCode 6/6, hmm-lib 9/9, Contacts 4/4, SmsRadar
    10/12).
  - *Re-scoring:* v0/v1 were re-scored offline with the frozen exclusions.
- **Metric definitions:** in the `definition` column of `eval/report/report.py --csv`.
  - *claimed done:* no time cap, no error, and no gate release without a green check.
  - *first-stop green:* gate round 0 passed (v0: visible tests green at its only stop).
- **Token accounting:** from the Codex session logs, the last cumulative `token_count` per session, split at the first
  `task_complete`.
  - *The bug:* the runner used to sum the usage of each resumed `codex exec`. Codex reports the running session total
    after a resume, so pre-stop tokens were counted once per gate round. Errored or time-capped trials were recorded
    as 0.
  - *The fix:* fixed in `harness_agent.py`, and all runs re-collected. Gated versions dropped by 6–8k uncached tokens
    per trial; v0 is unchanged.

## 2. Earlier v3 attempt: why a trimmed prompt cost more

Before the reported v3, one attempt (tag `v3a-prompt-trim`, not in the README) was v2 + a prompt trimmed of the lines
the task instruction already says + compact gate feedback.
- Uncached input per trial went from 30.7k to 42.7k (+12.0k).
- **Before the first stop: +9.4k (79%).** Higher in 14 of 18 repos, including the design repos, which never reached
  the gate. Model calls before the stop went 11.6 → 16.3 and test runs from a median of 1 to 2, at the same latency per
  call. The prompt is the only thing that differs before the first stop.
- **In gate rounds: +2.5k, all of it from DelayedProgress.** The compact feedback was correct, and it carried more than
  v2's bare id list. The assertion lines let the agent fix a few tests per round (11 → 9 → 6), so the "no progress"
  release never fired. That caused all 4 of its limit releases, on a repo no version solves.
- **Minor defect:** a 160-character line cap cut "timed out after 45 seconds" in 3 of 17 retry prompts. v3 raised the
  cap to 300 and always keeps a line's tail.

## 3. Gate retries and self-checking

From the gate and first-stop rows of `eval/report/report.py`:
- **v1's retries:** 6 of v1's 11 sent-back trials became successes, all on easy repos (ThinkJavaCode, xeger, Paper),
  each with 1–2 failing tests.
- **v2 and v3 retries:** all 27 sent-back trials but one are on geohash, DelayedProgress and netty-im; the other is
  v3 xeger. None became a success. These are the hard repos. The retry message itself is unchanged: v1 and v2 send
  the same bare failing ids, and v3 adds assertion lines.
- **Self-checking is near-universal from v1 on** (87–90 of 90 trials), so it doesn't explain the gain. What changed in
  v2 is that a green check is real. Success among first-stop greens: v1 60/79, v2 70/75. Every v2 success is a
  first-stop success.

## 4. Known defects and next steps

- **Skip gap:** `completion.py` counts a skipped visible test as passing, but scoring counts it as failed
  (ThinkJavaCode: v1 2 trials, v2 1, v3 3). Fix: count skips as failures in the check.
- **Container vs verifier:** ElSql's visible tests pass in the agent container, so the gate goes green, but they fail
  in the verifier (`No matching resource was found`). Fix: run the check in a clean container like the verifier's.
- **geohash workaround:** the agent puts `pytest` into Python's builtins to get past a test file that never imports
  it. This is residual gaming; it doesn't always hold in the verifier.
- **Not hardened:** Codex runs as root, and `/opt/rtb-check` isn't protected. No tool call in the 180 v2 and v3
  trajectories writes there (checked during the runs).
- **Untested idea:** a check-only gate without resume. The retries add no successes in v2/v3, so this might keep the
  honest labelling at lower cost.
- **Noise:** one run per version, k = 5. A second seed per version would tighten the CIs.

## 5. Operations

- **One Codex login per host and per parallel run.** The runner writes refreshed tokens back, so shared files or
  copies of one file invalidate each other. `eval/run` locks the auth file and refuses `~/.codex/auth.json`.
- **Docker address pool:** each trial uses 2 networks. At concurrency 32 the default pools run out, and the first v0
  attempt lost 62 trials this way (discarded, not scored). The fix is a larger pool, e.g. `10.200.0.0/16` in /24
  subnets.
- **OpenRouter:** an `AUTH_MODE=openrouter` path existed but was removed. Its one smoke trial was served by Azure,
  because Codex can't send OpenRouter's per-request provider pin; using it again would need an account-level
  provider exclusion.
- **Monitoring during the runs:** rate-limit and quota markers, the frozen exclusions file in live containers, and
  writes to `/opt/rtb-check` were checked. None triggered in any reported run.

## 6. Earlier plan + hooks attempt

Development experiments on the 8 design repos × 3 attempts (tag `plan-hooks-dropped`). The idea: agents stopped with
work unfinished, so give them a deterministic migration plan and enforce it with hooks (a plan check, a step check and
a stop check), alone and combined with the v1 completion gate. The hooks hardly intervened: 0 plan rejections, 0
blocked steps and 2 stop blocks in 24 trials. Success was 19/24 (v0: 20/24) at +52% agent time. Combined with v1,
success was 20/24 at +84% agent time, and the agent declared passable visible tests as "exceptions", which the checks
accepted. The approach was dropped. Lesson: check outcomes, not process. The exception loophole it exposed is the
one v2 closes.

## 7. Limitations

- **Small sample:** 18 repos, 5 attempts each, one run per version. v0 → v2 is consistent across repos (5 up, 0 down)
  but modest: +6 of 90, bootstrap CI [+2.2, +12.2] pp, sign test p = 0.06. Differences of 2–4 successes between
  other versions are within noise.
- **One configuration:** one model (`openai/gpt-6-luna`), one reasoning effort (low), one time budget (824 s,
  inherited from the design phase and hit by 1 of 360 trials). The versions ran sequentially on one day, so drift
  between runs can't be excluded; model, images and per-call latency were the same.
- **Selection and exclusions:** 8 of the 18 repos were used while designing the harness. The other 10 got their
  exclusions from a mechanical rule set after their first two runs (v0, v1) and applied to every version alike.
  Tests that contradict the Java code were not curated on those 10.
- **The visible tests are the only spec:** the gate can't catch hidden failures for behaviour the visible tests don't
  cover (6 such attempts in v2), and on four repos the tests themselves are broken or contradictory.
- **The gate runs in the agent's container,** not in the verifier's clean one (the ElSql mismatch), and counts
  skipped tests as passing (the skip gap).
- **Not hardened:** Codex runs as root next to the check directory. No tampering was observed.
- **Cost:** the runs used a Codex subscription; dollar figures are estimates at OpenRouter list prices.

## 8. Repo map

- `eval/`: the runner (`run`) and scoring: `collect.py` writes `results.json`, `scorer.py` and the failure taxonomy
  (`classify_failures.py`) run in the verifier, plus the schedule and image builds.
- `eval/report/`: `report.py` (every metric, paired comparisons, per-repo table) and `classify.py` (failing hidden
  tests by category), both reading run directories.
- `harness/`: the version layers v0–v3 (`compose.py` builds them) and the Harbor agent (`common/harness_agent.py`:
  injection, time budget, gate loop, secret cleanup).
- `tasks/`: the 18 repos with their frozen exclusions (`repos.json`), task generation (`generate.py`), and the
  mechanical rule that produced the exclusions for 10 of the repos (`invented_api.py`).
- `tests/`: unit tests (`python3 -m unittest discover -s tests`).
