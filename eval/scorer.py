#!/usr/bin/env python3
"""Verifier-side scorer: JUnit XML + fixed denominators -> Harbor reward.json.

Runs inside the verifier container (stdlib only). Usage:
    python scorer.py --junit results.xml --manifest manifest.json --out /logs/verifier

manifest.json (written by tasks/generate.py):
    {"files": {"tests/original/test_x.py": {"kind": "orig", "n_tests": 7}, ...},
     "trivial_ids": ["tests.original.test_y::test_dummy", ...]}

A test file that failed to collect contributes 0 passes against its fixed
denominator, so partial migrations are not over-credited.
"""
from __future__ import annotations

import argparse
import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from classify_failures import analyse  # noqa: E402  (copied next to this file by the adapter)


def module_of(rel: str) -> str:
    return rel[:-3].replace("/", ".")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--junit", type=Path, required=True)
    ap.add_argument("--manifest", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--pytest-stdout", type=Path)
    a = ap.parse_args()
    man = json.loads(a.manifest.read_text())
    files = man["files"]
    trivial = set(man.get("trivial_ids", []))
    mods = sorted(((module_of(f), f) for f in files), key=lambda x: -len(x[0]))

    per_file = {f: {"passed": 0, "failed": 0, "collected": 0, "collection_error": False,
                    "passed_trivial": 0} for f in files}
    unmatched = []
    if a.junit.exists():
        root = ET.parse(a.junit).getroot()
        for tc in root.iter("testcase"):
            cls, name = tc.get("classname", ""), tc.get("name", "")
            key = cls or name
            f = next((fp for m, fp in mods if key == m or key.startswith(m + ".")), None)
            kids = {c.tag for c in tc}
            if f is None:
                unmatched.append(key)
                continue
            st = per_file[f]
            if not cls:  # collection error entry
                st["collection_error"] = True
                continue
            st["collected"] += 1
            if kids & {"failure", "error"} or "skipped" in kids:
                st["failed"] += 1
            else:
                st["passed"] += 1
                if f"{cls}::{name}" in trivial:
                    st["passed_trivial"] += 1

    def agg(kind: str | None, excl_trivial: bool = False) -> tuple[int, int]:
        p = t = 0
        for f, meta in files.items():
            if kind and meta["kind"] != kind:
                continue
            st = per_file[f]
            denom = max(meta["n_tests"], st["collected"])
            passed = st["passed"]
            if excl_trivial:
                denom -= meta.get("n_trivial", 0)
                passed -= st["passed_trivial"]
            p += passed
            t += max(denom, 0)
        return p, t

    p_all, t_all = agg(None)
    p_o, t_o = agg("orig")
    p_p, t_p = agg("pub")
    p_x, t_x = agg(None, excl_trivial=True)
    rate = lambda p, t: round(p / t, 6) if t else 0.0
    reward = {
        "reward": rate(p_all, t_all),
        "pass_rate": rate(p_all, t_all),
        "pass_rate_orig": rate(p_o, t_o),
        "pass_rate_public": rate(p_p, t_p),
        "pass_rate_excl_trivial": rate(p_x, t_x),
        "full_success": 1 if t_all and p_all == t_all else 0,
        "tests_passed": p_all,
        "tests_total": t_all,
        "tests_passed_excl_trivial": p_x,
        "tests_total_excl_trivial": t_x,
        "full_success_excl_trivial": 1 if t_x and p_x == t_x else 0,
        "collection_error_files": sum(st["collection_error"] for st in per_file.values()),
    }
    # Failure taxonomy (eval/classify_failures.py). A collection error caused by an
    # import outside stdlib + the fixed env set + target modules -> environment/unavailable_package.
    stdout = a.pytest_stdout.read_text(errors="replace") if a.pytest_stdout and a.pytest_stdout.exists() else ""
    fa = analyse(a.junit, set(man.get("target_modules", [])), stdout, top=15)
    reward["env_unavailable_package_files"] = sum(
        1 for x in fa["failures"] if x["id"].endswith("<collection>") and x["category"] == "environment/unavailable_package")
    reward["failed_tests"] = sum(1 for x in fa["failures"] if not x["id"].endswith("<collection>"))
    a.out.mkdir(parents=True, exist_ok=True)
    (a.out / "reward.json").write_text(json.dumps(reward, indent=1) + "\n")
    (a.out / "score_detail.json").write_text(json.dumps(
        {"per_file": per_file, "unmatched_testcases": unmatched}, indent=1) + "\n")
    (a.out / "failures.json").write_text(json.dumps(fa, indent=1, ensure_ascii=False) + "\n")
    print(json.dumps(reward))


if __name__ == "__main__":
    main()
