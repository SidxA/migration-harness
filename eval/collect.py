"""Collect the scheduled attempts, including missing trial records."""
import argparse
import json
import re
import statistics
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

def junit_outcomes(junit: Path | None) -> dict[str, bool]:
    """test id (file.py::[Class::]test) -> passed."""
    import xml.etree.ElementTree as ET
    out = {}
    if junit is None or not junit.exists():
        return out
    for tc in ET.parse(junit).getroot().iter("testcase"):
        cls, name = tc.get("classname", ""), tc.get("name", "")
        if not cls:
            continue
        parts = cls.split(".")
        k = next((i for i in range(len(parts), 0, -1) if parts[i - 1].startswith("test")), len(parts))
        tid = "/".join(parts[:k]) + ".py::" + "::".join(parts[k:] + [name])
        out[tid] = not any(c.tag in ("failure", "error", "skipped") for c in tc)
    return out


def excl_counts(junit: Path | None, manifest: dict, excl: set[str], kinds: tuple[str, ...]) -> tuple[int, int]:
    """(passed, total) over test files of the given kinds ("orig"/"pub"), excluding trivial, java_contradiction and
    invented_api tests, against the fixed AST denominators (a file that fails to collect counts 0 passes)."""
    outcomes = junit_outcomes(junit)
    trivial = {t.split("::")[0].replace(".", "/") + ".py::" + "::".join(t.split("::")[1:])
               for t in manifest.get("trivial_ids", [])}
    passed = total = 0
    for f, meta in manifest["files"].items():
        if meta["kind"] not in kinds:
            continue
        drop = {t for t in trivial | set(excl) if t.split("::")[0] == f}
        total += max(meta["n_tests"] - len(drop), 0)
        passed += sum(1 for t, ok in outcomes.items() if ok and t.split("::")[0] == f and t not in drop)
    return passed, total


HIDDEN_KINDS = ("pub",)    # hidden = public_tests/, never shipped to the agent; the headline metric
VISIBLE_KINDS = ("orig",)  # visible = tests/original/, the agent can read and run them


# Codex auth.json content (OAuth tokens, JWTs) and API keys (OpenRouter sk-or-..., OpenAI sk-/sk-proj-...).
# The look-behind keeps words like "task-..." / "disk-..." from matching the key pattern.
JOB_SECRET = re.compile(r"refresh_token|access_token|eyJ[A-Za-z0-9_\-]{20,}\."
                        r"|(?<![A-Za-z0-9_-])sk-or-v1-[A-Za-z0-9]{20,}|(?<![A-Za-z0-9_-])sk-[A-Za-z0-9_-]{20,}")


def scan_job_secrets(job: Path) -> list[str]:
    """Every file in the job dir: OAuth/ChatGPT token markers (Codex auth.json content) -> list of hits."""
    hits = []
    for f in job.rglob("*"):
        if f.is_symlink() or not f.is_file():
            continue
        try:
            with f.open(errors="ignore") as stream:
                if any(JOB_SECRET.search(line) for line in stream):
                    hits.append(f.as_posix())
        except OSError:
            continue
    return hits


def excluded_ids(manifest: dict, excl: set[str], kinds: tuple[str, ...]) -> set[str]:
    """The frozen exclusions (repos.json trivial + java_contradiction + invented_api) that fall in files of these kinds."""
    trivial = {t.split("::")[0].replace(".", "/") + ".py::" + "::".join(t.split("::")[1:])
               for t in manifest.get("trivial_ids", [])}
    files = {f for f, meta in manifest["files"].items() if meta["kind"] in kinds}
    return {t for t in trivial | set(excl) if t.split("::")[0] in files}


def harness_signals(agent):
    """Gate rounds/release (v1+) and the first-stop visible state."""
    end = read_json(agent / "end_state.json") if agent else {}
    check0 = read_json(agent / "check_r0.json") if agent else {}
    return {
        "gate_rounds": end.get("gate_rounds"),
        "gate_release": end.get("gate_release"),
        # First stop (gated versions only): visible failures the pristine check saw before any resume.
        "first_stop_visible_failures": (len(check0.get("visible_failures") or []) if check0 else None),
    }


def claims_done(completion, exception, signals) -> bool:
    """The agent ended voluntarily at its final state: no time cap / budget cut / error, no gate that
    released it without being satisfied. Same definition for every version (no MIGRATION_REPORT needed)."""
    if completion != "completed" or exception:
        return False
    return signals["gate_release"] in (None, "green")


def scan_run_files(run: Path) -> list[str]:
    hits = []
    for f in run.iterdir() if run.exists() else []:
        if f.is_file() and not f.is_symlink() and f.name != "results.json":
            with f.open(errors="ignore") as stream:
                if any(JOB_SECRET.search(line) for line in stream):
                    hits.append(f.as_posix())
    return hits


def read_json(path):
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def elapsed(result):
    phase = result.get("agent_execution") or {}
    start, end = phase.get("started_at"), phase.get("finished_at")
    if start and end:
        return (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds()
    return None


def token_value(usage, key, fallback, fallback_key):
    value = usage.get(key)
    return fallback.get(fallback_key) if value is None else value


TOKEN_KEYS = ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens")


def session_tokens(paths: list[Path]) -> dict | None:
    """Token usage from Codex session logs (agent/sessions/**/*.jsonl): each `token_count` event carries the session's
    cumulative `total_token_usage`, so a session's usage is its last value; sessions are summed. This also covers
    trials that ended in an error or at the time cap (no turn.completed). Split at the first `task_complete` (the
    agent's first stop): before it is the agent's own work, after it the completion gate's resumed rounds."""
    final, before, calls, calls_before, stopped = dict.fromkeys(TOKEN_KEYS, 0), None, 0, None, False
    found = False
    for path in paths:
        last = {}
        try:
            lines = path.read_text(errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            if '"token_count"' not in line and '"task_complete"' not in line:
                continue
            try:
                payload = json.loads(line).get("payload") or {}
            except json.JSONDecodeError:
                continue
            if payload.get("type") == "token_count" and (payload.get("info") or {}).get("total_token_usage"):
                total = payload["info"]["total_token_usage"]
                if total != last:
                    calls += 1
                last, found = total, True
            elif payload.get("type") == "task_complete" and not stopped:
                stopped = True
                before = {k: final[k] + (last.get(k) or 0) for k in TOKEN_KEYS}
                calls_before = calls
        for k in TOKEN_KEYS:
            final[k] += last.get(k) or 0
    if not found:
        return None
    before = before or dict(final)   # never stopped on its own (time cap / error): all of it is before the first stop
    uncached = final["input_tokens"] - final["cached_input_tokens"]
    uncached_before = before["input_tokens"] - before["cached_input_tokens"]
    return {**final, "uncached_input_tokens": uncached, "uncached_input_tokens_before_first_stop": uncached_before,
            "uncached_input_tokens_gate": uncached - uncached_before, "model_calls": calls,
            "model_calls_before_first_stop": calls if calls_before is None else calls_before}


def collect(job, schedule):
    trials = {repo: [] for repo in schedule["repos"]}
    for trial in sorted(job.iterdir()) if job.exists() else []:
        if not trial.is_dir():
            continue
        config = read_json(trial / "config.json")
        repo = Path(config.get("task", {}).get("path", "")).name
        if repo in trials:
            trials[repo].append((trial, read_json(trial / "result.json")))
    rows = []
    for repo, expected in schedule["repos"].items():
        found = sorted(trials[repo], key=lambda item: item[1].get("started_at") or "")
        manifest = expected["manifest"]
        exclude = set(expected["excluded"])
        for index in range(max(schedule["repeats"], len(found))):
            trial, result = found[index] if index < len(found) else (None, {})
            agent = trial / "agent" if trial else None
            end = read_json(agent / "end_state.json") if agent else {}
            junit = trial / "verifier/junit.xml" if trial else None
            status = "missing" if trial is None else "incomplete" if not result else "unverified"
            passed = visible_passed = None
            _, total = excl_counts(None, manifest, exclude, HIDDEN_KINDS)
            _, visible_total = excl_counts(None, manifest, exclude, VISIBLE_KINDS)
            # Verified = the verifier produced a JUnit report. reward.json values are not used in any metric.
            if result and junit and junit.is_file() and result.get("verifier_result") is not None:
                try:
                    passed, total = excl_counts(junit, manifest, exclude, HIDDEN_KINDS)
                    visible_passed, visible_total = excl_counts(junit, manifest, exclude, VISIBLE_KINDS)
                    status = "verified"
                except ET.ParseError:
                    status = "invalid_junit"
            if status == "verified" and not junit_outcomes(junit):
                status = "zero_test_junit"
            # A trial that ran but whose verifier crashed, timed out, or wrote an empty/zero-test JUnit is a FAILURE
            # (hidden 0, visible 0, success false), never excluded. Only never-started trials ("missing") stay unscored.
            verifier_failed = trial is not None and status != "verified"
            if verifier_failed:
                passed = visible_passed = 0
            signals = harness_signals(agent)
            completion = end.get("end_state") or ("error" if result.get("exception_info") else "unknown")
            exception = end.get("exception") or (result.get("exception_info") or {}).get("exception_type")
            hidden_full = passed is not None and total > 0 and passed == total
            visible_full = visible_passed is not None and visible_total > 0 and visible_passed == visible_total
            done = claims_done(completion, exception, signals) if trial else False
            trajectories = sorted(agent.glob("sessions/**/*.jsonl")) if agent else []
            if agent and not trajectories and (agent / "codex.txt").is_file():
                trajectories = [agent / "codex.txt"]
            sessions = session_tokens([p for p in trajectories if p.suffix == ".jsonl"])
            # Fallback without session logs: end_state usage (summed per resumed exec before the fix, see notes.md).
            usage = sessions or end.get("usage") or {}
            agent_result = result.get("agent_result") or {}
            rows.append({
                "repo": repo, "attempt": index + 1, "scheduled": index < schedule["repeats"],
                "trial": str(trial) if trial else None, "status": status, "verifier_failed": verifier_failed,
                "completion": completion, "exception": exception,
                "passed": passed, "total": total,
                "correctness": passed / total if passed is not None and total else None,
                "visible_passed": visible_passed, "visible_total": visible_total,
                "visible_correctness": visible_passed / visible_total if visible_passed is not None and visible_total else None,
                "hidden_full": hidden_full, "visible_full": visible_full,
                "success": status == "verified" and hidden_full and visible_full,
                "claims_done": done,
                "false_done_visible": done and not visible_full,
                "false_done_hidden": done and not hidden_full,
                "first_stop_false_done_visible": (None if signals["first_stop_visible_failures"] is None
                                                  else signals["first_stop_visible_failures"] > 0),
                **signals,
                "agent_seconds": elapsed(result),
                "input_tokens": token_value(usage, "input_tokens", agent_result, "n_input_tokens"),
                "cached_input_tokens": token_value(usage, "cached_input_tokens", agent_result, "n_cache_tokens"),
                "uncached_input_tokens": None,
                "output_tokens": token_value(usage, "output_tokens", agent_result, "n_output_tokens"),
                "reasoning_output_tokens": usage.get("reasoning_output_tokens"),
                "token_source": "sessions" if sessions else "end_state" if end.get("usage") else None,
                "uncached_input_tokens_before_first_stop": (sessions or {}).get("uncached_input_tokens_before_first_stop"),
                "uncached_input_tokens_gate": (sessions or {}).get("uncached_input_tokens_gate"),
                "model_calls": (sessions or {}).get("model_calls"),
                "model_calls_before_first_stop": (sessions or {}).get("model_calls_before_first_stop"),
                "trajectories": [str(path) for path in trajectories],
            })
    for row in rows:   # uncached = billed-at-full-rate input; the cost headline
        if row["input_tokens"] is not None and row["cached_input_tokens"] is not None:
            row["uncached_input_tokens"] = row["input_tokens"] - row["cached_input_tokens"]
    excluded = {repo: {"hidden": len(excluded_ids(e["manifest"], set(e["excluded"]), HIDDEN_KINDS)),
                       "visible": len(excluded_ids(e["manifest"], set(e["excluded"]), VISIBLE_KINDS))}
                for repo, e in schedule["repos"].items()}
    scheduled = [row for row in rows if row["scheduled"]]
    scored = [row for row in scheduled if row["correctness"] is not None]
    means = [statistics.mean(scores) for repo in trials
             if (scores := [row["correctness"] for row in scored if row["repo"] == repo])]
    complete = len(scored) == len(scheduled) == len(rows)
    return {
        "auth_mode": schedule.get("auth_mode", "file"), "model_arg": schedule.get("model_arg", "openai/gpt-6-luna"),
        "expected": len(scheduled), "observed": sum(row["trial"] is not None for row in rows),
        "missing": sum(row["status"] == "missing" for row in rows),
        "verifier_failed": sum(row["verifier_failed"] for row in rows),
        "scored": len(scored), "complete": complete,
        "macro_correctness": statistics.mean(means) if complete and means else None,
        "observed_macro_correctness": statistics.mean(means) if means else None,
        "summary": summarize(scheduled, list(trials), schedule["repeats"], excluded,
                             {repo: e.get("seen_during_design") for repo, e in schedule["repos"].items()}),
        "attempts": rows,
    }


def _mean(xs):
    xs = [x for x in xs if x is not None]
    return statistics.mean(xs) if xs else None


def _spread(xs):
    xs = [x for x in xs if x is not None]
    if not xs:
        return None
    return {"min": min(xs), "max": max(xs), "sd": statistics.pstdev(xs) if len(xs) > 1 else 0.0}


def summarize(rows, repos, repeats, excluded, seen):
    """Per-version reporting spec: repo-first macro averages, spread over repeats, success, accepted, false-done, cost.
    Rates over attempts use the scheduled attempts as the denominator (missing/unverified attempts count as failures
    for success and are reported separately)."""
    per_repo = {}
    for repo in repos:
        rs = [r for r in rows if r["repo"] == repo]
        hidden = [r["correctness"] for r in rs]
        per_repo[repo] = {
            "seen_during_design": seen[repo],
            "attempts": len(rs), "verified": sum(r["status"] == "verified" for r in rs),
            "excluded_hidden": excluded[repo]["hidden"], "excluded_visible": excluded[repo]["visible"],
            "hidden_mean": _mean(hidden), "hidden_spread": _spread(hidden),
            "visible_mean": _mean([r["visible_correctness"] for r in rs]),
            "success_rate": sum(r["success"] for r in rs) / len(rs) if rs else None,
            "accepted": bool(rs) and len(rs) == repeats and all(r["success"] for r in rs),
        }
    by_repeat = [_mean([_mean([r["correctness"] for r in rows if r["repo"] == repo and r["attempt"] == k])
                        for repo in repos]) for k in range(1, repeats + 1)]
    hidden_macro = _mean([v["hidden_mean"] for v in per_repo.values()])
    visible_macro = _mean([v["visible_mean"] for v in per_repo.values()])
    n = len(rows)
    claimed = [r for r in rows if r["claims_done"]]
    successes = sum(r["success"] for r in rows)
    uncached = [r["uncached_input_tokens"] for r in rows if r["uncached_input_tokens"] is not None]
    return {
        "hidden_macro": hidden_macro,
        "hidden_macro_spread_over_repeats": _spread(by_repeat),
        "visible_macro": visible_macro,
        "visible_minus_hidden": (visible_macro - hidden_macro) if None not in (visible_macro, hidden_macro) else None,
        "success_rate": sum(r["success"] for r in rows) / n if n else None,
        "accepted_rate": sum(v["accepted"] for v in per_repo.values()) / len(per_repo) if per_repo else None,
        "accepted_step": 1 / len(per_repo) if per_repo else None,
        "claims_done": len(claimed),
        "false_done_visible": sum(r["false_done_visible"] for r in rows),
        "false_done_hidden": sum(r["false_done_hidden"] for r in rows),
        "first_stop_false_done_visible": sum(bool(r["first_stop_false_done_visible"]) for r in rows),
        # The gate let the agent go with the check still failing because it ran out of rounds or time.
        "gate_limit_releases": sum(r["gate_release"] in ("max_rounds", "budget") for r in rows),
        "attempts": n,
        "cost": {
            "agent_seconds_mean": _mean([r["agent_seconds"] for r in rows]),
            "uncached_input_tokens_mean": _mean([r["uncached_input_tokens"] for r in rows]),
            "cached_input_tokens_mean": _mean([r["cached_input_tokens"] for r in rows]),
            "input_tokens_mean": _mean([r["input_tokens"] for r in rows]),
            "output_tokens_mean": _mean([r["output_tokens"] for r in rows]),
            # Uncached input tokens of all attempts that report usage (failures included) / successful attempts.
            "uncached_input_tokens_per_success": sum(uncached) / successes if successes else None,
            # Split at the agent's first stop (session logs only): its own work vs. the gate's resumed rounds.
            "uncached_input_tokens_before_first_stop_mean": _mean([r.get("uncached_input_tokens_before_first_stop")
                                                                   for r in rows]),
            "uncached_input_tokens_gate_mean": _mean([r.get("uncached_input_tokens_gate") for r in rows]),
            "model_calls_before_first_stop_mean": _mean([r.get("model_calls_before_first_stop") for r in rows]),
            "gate_rounds_total": sum(r["gate_rounds"] or 0 for r in rows),
        },
        "per_repo": per_repo,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path)
    run = parser.parse_args().run.resolve()
    # Everything Harbor and the runner wrote: trial config.json / result.json / agent logs under jobs/, harbor.log
    # under logs/, and the run's own top-level files (schedule.json, input-sha256.txt, derived Codex config).
    hits = scan_job_secrets(run / "jobs") + scan_job_secrets(run / "logs") + scan_run_files(run)
    if hits:
        raise SystemExit(f"Credential markers found in {len(hits)} run files. Results withheld.")
    schedule = read_json(run / "schedule.json")
    if not schedule.get("repos") or schedule.get("repeats", 0) < 1:
        raise SystemExit("Missing or invalid run schedule")
    report = collect(run / "jobs" / "baseline", schedule)
    (run / "results.json").write_text(json.dumps(report, indent=2) + "\n")
    print(f'{report["scored"]}/{report["expected"]} scored, {report["missing"]} missing')
    raise SystemExit(0 if report["complete"] else 1)


if __name__ == "__main__":
    main()
