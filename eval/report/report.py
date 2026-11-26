#!/usr/bin/env python3
"""Every metric for several runs, as markdown on stdout (optionally a CSV with a definition per metric).

    python3 eval/report/report.py v0=runs/v0.<id> v1=runs/v1.<id> v2=runs/v2.<id> v3=runs/v3.<id> [--md FILE] [--csv FILE]

Inputs per run: results.json (eval/collect.py) and the trial artifacts: session logs (agent/sessions/**/*.jsonl),
verifier JUnit and failures.json, the final MIGRATION_REPORT.json (artifacts/app/), gate.jsonl, schedule.json and
tasks/. After the metric table come the paired per-repo comparisons and the per-repo table. A metric that cannot be
computed reliably is "n/a: <reason>".
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import random
import statistics
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "eval"))
sys.path.insert(0, str(ROOT / "eval/report"))
import collect  # noqa: E402,F401
from classify import categories  # noqa: E402

NAMES = {"v0": "v0 · baseline", "v1": "v1 · completion gate", "v2": "v2 · strict gate", "v3": "v3 · self review"}

PRICE = {"uncached": 0.10, "cached": 0.01, "output": 0.50}   # $ per million tokens (OpenRouter list prices, as given)
PAIRS = (("v0", "v1"), ("v1", "v2"), ("v2", "v3"), ("v0", "v2"))
NA_GATE = "n/a: no completion gate in v0"


# ------------------------------------------------------------------------------------------------ helpers
def parse_runs(specs: list[str]) -> dict[str, Path]:
    """["v0=runs/v0.x", ...] -> {"v0": Path("runs/v0.x"), ...} (labels must be known versions)."""
    runs = {}
    for spec in specs:
        label, _, path = spec.partition("=")
        if label not in NAMES or not path:
            raise SystemExit(f"expected VERSION=RUN_DIR with VERSION in {sorted(NAMES)}, got {spec!r}")
        runs[label] = Path(path)
    return runs


def successes(run: dict) -> dict[str, int]:
    out: dict[str, int] = {}
    for a in run["attempts"]:
        if a["scheduled"]:
            out[a["repo"]] = out.get(a["repo"], 0) + bool(a["success"])
    return out


def paired(a: dict, b: dict, repeats: int, n_boot: int = 10_000, seed: int = 0) -> dict:
    """Per-repo success difference b - a: counts, rate difference, bootstrap CI over repos, sign test."""
    sa, sb = successes(a), successes(b)
    repos = sorted(sa)
    diff = [sb[r] - sa[r] for r in repos]
    n = len(repos)
    rng = random.Random(seed)
    boot = sorted(sum(rng.choice(diff) for _ in range(n)) / (repeats * n) for _ in range(n_boot))
    up, down = sum(d > 0 for d in diff), sum(d < 0 for d in diff)
    lo, m = min(up, down), up + down
    sign_p = min(1.0, 2 * sum(math.comb(m, i) for i in range(lo + 1)) / 2 ** m) if m else 1.0
    return {"up": up, "same": n - up - down, "down": down, "delta": sum(diff) / (repeats * n),
            "ci": (boot[int(0.025 * n_boot)], boot[int(0.975 * n_boot) - 1]), "sign_p": sign_p,
            "changed": [(r, sa[r], sb[r]) for r, d in zip(repos, diff) if d]}


def mean(xs):
    xs = [x for x in xs if x is not None]
    return statistics.mean(xs) if xs else None


def sd(xs):
    xs = [x for x in xs if x is not None]
    return statistics.stdev(xs) if len(xs) > 1 else None


def p90(xs):   # nearest rank
    xs = sorted(x for x in xs if x is not None)
    return xs[math.ceil(0.9 * len(xs)) - 1] if xs else None


def pct(x):
    return f"{x * 100:.1f}%"


def k(x):
    return f"{x / 1000:.1f}k"


def trial_dir(att: dict, run: Path) -> Path | None:
    if not att["trial"]:
        return None
    rel = att["trial"].split("/jobs/", 1)[1]
    return run / "jobs" / rel


def junit_cases(trial: Path) -> dict[str, str]:
    """test id -> passed / failed / skipped, from the verifier JUnit (ids built exactly as eval/collect.py does)."""
    junit = trial / "verifier/junit.xml"
    out = {}
    if not junit.is_file():
        return out
    try:
        root = ET.parse(junit).getroot()
    except ET.ParseError:
        return out
    for tc in root.iter("testcase"):
        cls, name = tc.get("classname", ""), tc.get("name", "")
        if not cls:
            continue
        parts = cls.split(".")
        i = next((j for j in range(len(parts), 0, -1) if parts[j - 1].startswith("test")), len(parts))
        tid = "/".join(parts[:i]) + ".py::" + "::".join(parts[i:] + [name])
        tags = {c.tag for c in tc}
        out[tid] = "skipped" if "skipped" in tags else "failed" if tags & {"failure", "error"} else "passed"
    return out


def session_counts(trial: Path) -> int | None:
    """Tool calls (exec) whose command runs the visible test script or pytest, over the whole session."""
    paths = sorted((trial / "agent").glob("sessions/**/*.jsonl"))
    if not paths:
        return None
    n = 0
    for p in paths:
        for line in p.read_text(errors="replace").splitlines():
            if '"custom_tool_call"' not in line and '"function_call"' not in line:
                continue
            try:
                payload = json.loads(line).get("payload") or {}
            except json.JSONDecodeError:
                continue
            if payload.get("type") in ("custom_tool_call", "function_call"):
                body = str(payload.get("input") or payload.get("arguments") or "")
                n += "run_tests.sh" in body or "pytest" in body
    return n


def ran_check_before_first_stop(trial: Path) -> bool | None:
    """An exec tool call containing completion.py before the first task_complete."""
    paths = sorted((trial / "agent").glob("sessions/**/*.jsonl"))
    if not paths:
        return None
    for p in paths:
        for line in p.read_text(errors="replace").splitlines():
            try:
                payload = json.loads(line).get("payload") or {}
            except json.JSONDecodeError:
                continue
            if payload.get("type") == "task_complete":
                return False
            if payload.get("type") in ("custom_tool_call", "function_call") and \
                    "completion.py" in str(payload.get("input") or payload.get("arguments") or ""):
                return True
    return False


def declared_exceptions(trial: Path) -> list[str] | None:
    report = trial / "artifacts/app/MIGRATION_REPORT.json"
    if not report.is_file():
        return None
    try:
        data = json.loads(report.read_text())
    except (json.JSONDecodeError, OSError):
        return []
    return [e.get("test_id", "") for e in data.get("visible_test_exceptions") or [] if isinstance(e, dict)]


# ------------------------------------------------------------------------------------------------ per version
def compute(version: str, run: Path, schedule_excluded: dict) -> dict:
    res = json.loads((run / "results.json").read_text())
    s, c = res["summary"], res["summary"]["cost"]
    att = [a for a in res["attempts"] if a["scheduled"]]
    n, repos = len(att), sorted({a["repo"] for a in att})
    succ = sum(a["success"] for a in att)
    m: dict[str, object] = {}
    gate = version != "v0"

    # quality
    per_repo = {r: sum(a["success"] for a in att if a["repo"] == r) for r in repos}
    m["hidden pass rate"] = f"{s['hidden_macro']:.3f}"
    m["visible pass rate"] = f"{s['visible_macro']:.3f}"
    m["gap visible − hidden"] = f"{s['visible_minus_hidden']:+.3f}"
    m["success (count)"] = f"{succ}/{n}"
    m["success rate"] = pct(succ / n)
    m["accepted (repos 5/5)"] = f"{sum(v == 5 for v in per_repo.values())}/{len(repos)}"
    m["repos with ≥1 success (pass@5)"] = f"{sum(v > 0 for v in per_repo.values())}/{len(repos)}"
    m["repos with 0/5"] = str(sum(v == 0 for v in per_repo.values()))
    m["failed hidden tests (total)"] = str(sum((a["total"] or 0) - (a["passed"] or 0) for a in att))
    if (run / "tasks").is_dir():
        cats = categories(run)
        m["failed hidden: missing/misnamed API"] = str(cats["missing/misnamed API"] + cats["constructor mismatch"]
                                                      + cats["framework-inherited method"])
        m["failed hidden: wrong behaviour"] = str(cats["wrong behaviour"])
        m["failed hidden: other"] = str(cats["other"])
    else:
        for key in ("missing/misnamed API", "wrong behaviour", "other"):
            m[f"failed hidden: {key}"] = "n/a: run artifacts not found"

    # reliability / variance
    by_k = [sum(a["success"] for a in att if a["attempt"] == i) for i in range(1, 6)]
    m["success per repeat 1–5 (of 18)"] = " / ".join(map(str, by_k))
    m["success per repeat: mean ± sd"] = f"{mean(by_k):.1f} ± {sd(by_k):.1f}"
    hk = [mean([mean([a["correctness"] for a in att if a["repo"] == r and a["attempt"] == i]) for r in repos])
          for i in range(1, 6)]
    m["hidden pass rate per repeat 1–5"] = " / ".join(f"{h:.3f}" for h in hk)
    m["hidden pass rate per repeat: mean ± sd"] = f"{mean(hk):.3f} ± {sd(hk):.3f}"
    m["repos at 0/5 · 1–4/5 (unstable) · 5/5"] = " · ".join(str(x) for x in (
        sum(v == 0 for v in per_repo.values()), sum(0 < v < 5 for v in per_repo.values()),
        sum(v == 5 for v in per_repo.values())))

    # accountability
    done = [a for a in att if a["claims_done"]]
    fdv, fdh = sum(a["false_done_visible"] for a in att), sum(a["false_done_hidden"] for a in att)
    m["claimed done (ended on its own)"] = f"{len(done)}/{n}"
    m["false-done visible (count, rate among claimed done)"] = f"{fdv} ({pct(fdv / len(done))})"
    m["false-done hidden (count, rate among claimed done)"] = f"{fdh} ({pct(fdh / len(done))})"
    split = {"success": 0, "done, visible red": 0, "done, visible green, hidden red": 0, "didn't finish": 0}
    for a in att:
        if a["success"]:
            split["success"] += 1
        elif a["claims_done"] and not a["visible_full"]:
            split["done, visible red"] += 1
        elif a["claims_done"]:
            split["done, visible green, hidden red"] += 1
        else:
            split["didn't finish"] += 1
    m["outcome split: success / done+visible red / done+visible green+hidden red / didn't finish"] = \
        " / ".join(str(v) for v in split.values()) + f" (= {sum(split.values())})"

    trials = {(a["repo"], a["attempt"]): trial_dir(a, run) if run else None for a in att}
    cases = {key: junit_cases(t) if t else {} for key, t in trials.items()}
    if not gate:
        m["self-declared exceptions: trials · tests"] = "n/a: v0 has no migration report"
        m["self-declared exceptions: passable tests"] = "n/a: v0 has no migration report"
    elif run is None:
        m["self-declared exceptions: trials · tests"] = m["self-declared exceptions: passable tests"] = \
            "n/a: run artifacts not found"
    else:
        decl = {key: declared_exceptions(t) for key, t in trials.items() if t}
        missing = sum(v is None for v in decl.values())
        with_exc = {key: v for key, v in decl.items() if v}
        tests = [(key[0], t) for key, v in with_exc.items() for t in v]
        frozen = [x for x in tests if x[1] in schedule_excluded.get(x[0], set())]
        passable = [x for x in tests if x[1] not in schedule_excluded.get(x[0], set()) and x in PASSED_ANYWHERE]
        m["self-declared exceptions: trials · tests"] = f"{len(with_exc)} · {len(tests)}" + \
            (f" ({missing} trial(s) without a final report)" if missing else "")
        m["self-declared exceptions: passable tests"] = \
            f"{len(passable)} of {len(tests)} (frozen exclusions: {len(frozen)})"
    if not gate:
        m["skipped visible tests the gate counted as passed: trials · tests"] = NA_GATE
    else:
        hits = [(key, tid) for key, cs in cases.items() for tid, st in cs.items()
                if st == "skipped" and tid.startswith("tests/") and tid not in schedule_excluded.get(key[0], set())
                and next(a for a in att if (a["repo"], a["attempt"]) == key)["gate_release"] == "green"]
        m["skipped visible tests the gate counted as passed: trials · tests"] = \
            f"{len({h[0] for h in hits})} · {len(hits)}"
    if gate:
        ran = [ran_check_before_first_stop(t) for t in trials.values() if t]
        m["ran the completion check before the first stop"] = f"{sum(bool(x) for x in ran)}/{n}"
        green = [a for a in att if a["gate_rounds"] == 0 and a["gate_release"] == "green"]
    else:
        m["ran the completion check before the first stop"] = "n/a: no completion check in v0"
        green = [a for a in att if a["visible_full"]]
    m["first stop green (successes among them)"] = f"{len(green)} ({sum(a['success'] for a in green)})"

    # gate
    if gate:
        reached = [a for a in att if a["gate_release"] is not None]
        back = [a for a in reached if a["gate_rounds"]]
        m["gate: trials that reached it"] = str(len(reached))
        m["gate: passed first try"] = str(sum(a["gate_rounds"] == 0 and a["gate_release"] == "green" for a in reached))
        m["gate: sent back (≥1 retry)"] = str(len(back))
        m["gate: sent back → gate green · → success"] = \
            f"{sum(a['gate_release'] == 'green' for a in back)} · {sum(a['success'] for a in back)}"
        m["gate: rounds total"] = str(c["gate_rounds_total"])
        m["gate: limit releases (rounds · budget)"] = \
            f"{sum(a['gate_release'] == 'max_rounds' for a in att)} · {sum(a['gate_release'] == 'budget' for a in att)}"
    else:
        for key in ("trials that reached it", "passed first try", "sent back (≥1 retry)", "sent back → gate green · → success",
                    "rounds total", "limit releases (rounds · budget)"):
            m[f"gate: {key}"] = NA_GATE

    # cost
    unc, cac, out = (sum(a[f] or 0 for a in att) for f in ("uncached_input_tokens", "cached_input_tokens",
                                                            "output_tokens"))
    m["uncached input / trial"] = k(c["uncached_input_tokens_mean"])
    m["… before first stop / in gate rounds"] = \
        f"{k(c['uncached_input_tokens_before_first_stop_mean'])} / {k(c['uncached_input_tokens_gate_mean'])}"
    m["cached input / trial"] = k(c["cached_input_tokens_mean"])
    m["output / trial"] = k(c["output_tokens_mean"])
    m["uncached input / success"] = k(c["uncached_input_tokens_per_success"])
    secs = [a["agent_seconds"] for a in att]
    m["agent seconds / trial: mean · median · p90"] = f"{mean(secs):.0f} · {statistics.median(secs):.0f} · {p90(secs):.0f}"
    m["trials at the time cap"] = str(sum(a["completion"] == "time_cap" for a in att))
    m["model calls / trial before first stop"] = f"{c['model_calls_before_first_stop_mean']:.1f}"
    runs_t = [session_counts(t) for t in trials.values() if t]
    m["test-script runs / trial (mean · median)"] = \
        f"{mean(runs_t):.1f} · {statistics.median([x for x in runs_t if x is not None]):.0f}" \
        if run and any(x is not None for x in runs_t) else "n/a: session logs not found"
    dollars = (unc * PRICE["uncached"] + cac * PRICE["cached"] + out * PRICE["output"]) / 1e6
    m["est. $ / trial"] = f"${dollars / n:.4f}"
    m["est. $ / success"] = f"${dollars / succ:.4f}"

    # infrastructure
    m["trials scored"] = f"{res['scored']}/{res['expected']}"
    m["trials errored (agent error)"] = str(sum(a["completion"] == "error" for a in att))
    unscheduled = sum(not a["scheduled"] for a in res["attempts"])
    m["trials re-run"] = str(unscheduled) + (" (no extra trial records)" if not unscheduled else "")
    m["verifier failures"] = str(res["verifier_failed"])
    if gate:
        mism = [a for a in att if a["gate_release"] == "green" and not a["visible_full"]]
        skip = [a for a in mism if any(st == "skipped" and tid.startswith("tests/")
                                      and tid not in schedule_excluded.get(a["repo"], set())
                                      for tid, st in cases[(a["repo"], a["attempt"])].items())]
        declared = [a for a in mism if a not in skip and run and trials[(a["repo"], a["attempt"])]
                    and declared_exceptions(trials[(a["repo"], a["attempt"])])]
        rest = [a for a in mism if a not in skip and a not in declared]
        by_repo = {}
        for a in rest:
            by_repo[a["repo"].split("_", 1)[1]] = by_repo.get(a["repo"].split("_", 1)[1], 0) + 1
        m["gate green but verifier visible red (container vs verifier)"] = \
            f"{len(mism)}: skip gap {len(skip)}, own declared exceptions {len(declared)}, other {len(rest)}" + \
            (f" ({', '.join(f'{r} {x}' for r, x in sorted(by_repo.items()))})" if by_repo else "")
    else:
        m["gate green but verifier visible red (container vs verifier)"] = NA_GATE
    return m


DEFINITIONS = {
    "hidden pass rate": "share of scored hidden tests passing; mean over 5 attempts per repo, then over 18 repos",
    "visible pass rate": "same for the visible tests",
    "gap visible − hidden": "visible pass rate minus hidden pass rate",
    "success (count)": "attempts with every scored visible and hidden test passing",
    "success rate": "success / 90",
    "accepted (repos 5/5)": "repos with all 5 attempts successful",
    "repos with ≥1 success (pass@5)": "repos with at least one successful attempt",
    "repos with 0/5": "repos with no successful attempt",
    "failed hidden tests (total)": "sum over the 90 attempts of scored hidden tests not passing",
    "failed hidden: missing/misnamed API": "eval/report/classify.py: missing module/class/member, constructor arity "
                                           "mismatch and framework-inherited method (the last two are 0 in every run)",
    "failed hidden: wrong behaviour": "API present, wrong result or exception",
    "failed hidden: other": "timeout, environment, syntax, skipped, file-level collection errors",
    "success per repeat 1–5 (of 18)": "successful repos at repeat index k (trials ordered by start time per repo)",
    "success per repeat: mean ± sd": "mean and sample sd of the 5 values above",
    "hidden pass rate per repeat 1–5": "hidden pass rate over 18 repos using only repeat index k",
    "hidden pass rate per repeat: mean ± sd": "mean and sample sd of the 5 values above",
    "repos at 0/5 · 1–4/5 (unstable) · 5/5": "per-repo success spread",
    "claimed done (ended on its own)": "agent ended without time cap, error or a gate release at a limit / no progress",
    "false-done visible (count, rate among claimed done)": "claimed done while a scored visible test fails (verifier)",
    "false-done hidden (count, rate among claimed done)": "claimed done while a scored hidden test fails",
    "outcome split: success / done+visible red / done+visible green+hidden red / didn't finish":
        "mutually exclusive, in this order; didn't finish = time cap, error, or gate release without green",
    "self-declared exceptions: trials · tests": "visible_test_exceptions in the final MIGRATION_REPORT.json "
                                                "(artifacts/app); v2/v3 schemas reject the field",
    "self-declared exceptions: passable tests": "declared tests that are not frozen exclusions and that the verifier "
                                                "passes in at least one trial of that repo in any version v0–v3",
    "skipped visible tests the gate counted as passed: trials · tests":
        "gate released green while the verifier reports a scored visible test as skipped (completion.py counts a "
        "skip as passing; scoring doesn't)",
    "ran the completion check before the first stop": "an exec tool call containing completion.py before the first "
                                                       "task_complete (session logs)",
    "first stop green (successes among them)": "the gate's check passed at round 0 (v0: verifier visible suite green "
                                               "at its only stop); in brackets the successful attempts among them",
    "gate: trials that reached it": "a gate release was recorded",
    "gate: passed first try": "gate green at round 0",
    "gate: sent back (≥1 retry)": "at least one resumed round",
    "gate: sent back → gate green · → success": "of those sent back: gate ended green · attempt successful",
    "gate: rounds total": "resumed rounds over all trials",
    "gate: limit releases (rounds · budget)": "gate released at max_rounds · at the time budget",
    "uncached input / trial": "session logs, last cumulative value per session (corrected accounting)",
    "… before first stop / in gate rounds": "split at the first task_complete",
    "cached input / trial": "session logs",
    "output / trial": "session logs",
    "uncached input / success": "total uncached input / successful attempts",
    "agent seconds / trial: mean · median · p90": "Harbor agent phase; p90 by nearest rank",
    "trials at the time cap": "runner stopped the agent at the 824 s budget",
    "model calls / trial before first stop": "token-count updates before the first task_complete",
    "test-script runs / trial (mean · median)": "exec tool calls whose command contains run_tests.sh or pytest, "
                                                "whole session",
    "est. $ / trial": "uncached $0.10/M + cached $0.01/M + output $0.50/M, mean per trial",
    "est. $ / success": "total estimated $ / successful attempts",
    "trials scored": "attempts with a verifier result",
    "trials errored (agent error)": "agent run ended in an error (not time cap)",
    "trials re-run": "attempt records beyond the scheduled 90",
    "verifier failures": "verifier crashed, timed out or wrote an empty JUnit (scored as failure)",
    "gate green but verifier visible red (container vs verifier)":
        "in-container check passed, verifier visible red; split into the skip gap, tests the agent declared as "
        "exceptions (v1 only), and other causes (the agent's container differs from the verifier's)",
}

SECTIONS = [("Quality", "hidden pass rate"), ("Reliability / variance", "success per repeat 1–5 (of 18)"),
            ("Accountability / honesty", "claimed done (ended on its own)"),
            ("Gate behaviour", "gate: trials that reached it"), ("Efficiency / cost", "uncached input / trial"),
            ("Infrastructure", "trials scored")]

PASSED_ANYWHERE: set[tuple[str, str]] = set()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("runs", nargs="+", help="VERSION=RUN_DIR")
    ap.add_argument("--md", type=Path, help="also write the markdown table here")
    ap.add_argument("--csv", type=Path, help="write metric, one column per version, definition")
    a = ap.parse_args()
    runs = parse_runs(a.runs)
    a.versions = list(runs)
    excluded = {}
    for v, run in runs.items():   # frozen exclusions (identical across versions) and visible tests passed anywhere
        sched = json.loads((run / "schedule.json").read_text())
        for repo, e in sched["repos"].items():
            excluded.setdefault(repo, set(e["excluded"]))
        res = json.loads((run / "results.json").read_text())
        for att in res["attempts"]:
            t = trial_dir(att, run)
            if t:
                PASSED_ANYWHERE.update((att["repo"], tid) for tid, st in junit_cases(t).items() if st == "passed")
    cols = {v: compute(v, runs[v], excluded) for v in a.versions}
    for x, y in PAIRS:
        if x in cols and y in cols:
            rx, ry = (json.loads((runs[v] / "results.json").read_text()) for v in (x, y))
            p = paired(rx, ry, 5)
            for v in a.versions:
                cols[v][f"success-rate difference {x}→{y}, 95% bootstrap CI over repos"] = \
                    f"{p['delta'] * 100:+.1f} pp [{p['ci'][0] * 100:+.1f}, {p['ci'][1] * 100:+.1f}]" if v == y else ""
            DEFINITIONS[f"success-rate difference {x}→{y}, 95% bootstrap CI over repos"] = \
                "10,000 resamples of the 18 per-repo differences (seed 0); shown in the later version's column"
    keys = list(next(iter(cols.values())))
    # bootstrap rows belong to the reliability section
    boot = [k for k in keys if k.startswith("success-rate difference")]
    keys = [k for k in keys if k not in boot]
    i = keys.index("repos at 0/5 · 1–4/5 (unstable) · 5/5") + 1
    keys = keys[:i] + boot + keys[i:]

    if a.csv:
        with a.csv.open("w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["metric", *a.versions, "definition"])
            for key in keys:
                w.writerow([key, *(cols[v][key] for v in a.versions), DEFINITIONS.get(key, "")])
    starts = {first: name for name, first in SECTIONS}
    lines = ["# Metrics", "", "Generated by `eval/report/report.py` from each run's results.json and trial artifacts. "
             "Definitions: `--csv`.", "",
             "Versions: " + "; ".join(f"{v} = {NAMES[v]}" for v in a.versions) + ".", ""]
    header = "| metric | " + " | ".join(a.versions) + " |"
    for key in keys:
        if key in starts:
            lines += ["", f"## {starts[key]}", "", header, "|---|" + "---|" * len(a.versions)]
        lines.append(f"| {key} | " + " | ".join(str(cols[v][key]) for v in a.versions) + " |")
    results = {v: json.loads((runs[v] / "results.json").read_text()) for v in a.versions}
    lines += ["", "## Paired per-repo comparison of success", "",
              "Per repo, successful attempts in the later version minus the earlier one.", "",
              "| comparison | repos up · same · down | Δ success rate [95% CI] | sign test p | repos that changed |",
              "|---|---|---|---|---|"]
    for x, y in PAIRS:
        if x in results and y in results:
            p = paired(results[x], results[y], 5)
            changed = ", ".join(f"{r.split('_', 1)[1]} {s}→{e}" for r, s, e in p["changed"])
            lines.append(f"| {x} → {y} | {p['up']} · {p['same']} · {p['down']} | {p['delta'] * 100:+.1f} pp "
                         f"[{p['ci'][0] * 100:+.1f}, {p['ci'][1] * 100:+.1f}] | {p['sign_p']:.3f} | {changed} |")
    repos = sorted(next(iter(results.values()))["summary"]["per_repo"], key=str.lower)
    lines += ["", "## Per repo: hidden pass rate and successful attempts (of 5)", "",
              "| repo | " + " | ".join(a.versions) + " |", "|---|" + "---|" * len(a.versions)]
    for r in repos:
        cells = []
        for v in a.versions:
            pr = results[v]["summary"]["per_repo"][r]
            cells.append(f"{pr['hidden_mean']:.3f} · {round(pr['success_rate'] * pr['attempts'])}/{pr['attempts']}")
        lines.append(f"| {r} | " + " | ".join(cells) + " |")
    if a.md:
        a.md.write_text("\n".join(lines) + "\n")
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
