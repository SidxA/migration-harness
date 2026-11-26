#!/usr/bin/env python3
"""Classify every failing, scored hidden test of a run.

    python3 eval/report/classify.py RUN_DIR [RUN_DIR ...] [--tsv DIR]     # --tsv: one <run>.tsv per run with every row

Input per trial: verifier/failures.json (eval/classify_failures.py taxonomy, computed in the verifier) and the run's
schedule.json (manifest + frozen exclusions) and tasks/ (the Java sources).
Categories (totals equal the scored failing hidden tests, the sum of total - passed over the attempts):
- missing/misnamed API: a missing module, class or member (class (a) of the taxonomy)
- constructor mismatch: (a) where the failing call is a constructor of a Java class
- framework-inherited method: (a) where the receiver's Java class extends a type outside the repo and the name exists
  nowhere in the repo's Java code
- wrong behaviour: the API exists, the result or exception is wrong (class (b))
- other: timeout, environment, syntax, skipped (class (c)), and file-level collection errors that pytest reports
  without one entry per test
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tasks"))
from invented_api import JavaIndex  # noqa: E402

CATEGORIES = ("missing/misnamed API", "constructor mismatch", "framework-inherited method", "wrong behaviour", "other")

A = {"collection: missing module", "collection: missing symbol (API surface)", "api: missing/mismatched symbol (runtime)"}
C = {"timeout", "environment/unavailable_package", "environment", "collection: syntax error", "collection: other",
     "skipped"}
# everything else (assertions, exceptions, None/bytes/equality semantics, runtime: other exception) -> (b)

NAME_RES = [re.compile(r"has no attribute '(\w+)'"), re.compile(r"cannot import name '(\w+)'"),
            re.compile(r"No module named '([\w.]+)'"), re.compile(r"unexpected keyword argument '(\w+)'"),
            re.compile(r"(\w+)\(\) (?:takes|missing)")]


def norm(s):
    return re.sub(r"[^a-z0-9]", "", s.lower())


TEST_PATH = re.compile(r"(^|/)(test|androidTest|tests|testFixtures)/|(Test|Tests|TestCase|IT)\.java$")


def java_index(java_dir: Path) -> dict:
    """Main (non-test) Java sources: class name (normalized) -> normalized identifiers in that file; plus all types."""
    classes, allid = {}, set()
    for f in java_dir.rglob("*.java"):
        rel = f.relative_to(java_dir).as_posix()
        if TEST_PATH.search(rel):
            continue
        ids = {norm(t) for t in re.findall(r"[A-Za-z_]\w*", f.read_text(errors="ignore"))}
        allid |= ids
        for t in re.findall(r"\b(?:class|interface|enum)\s+(\w+)", f.read_text(errors="ignore")) + [f.stem]:
            classes.setdefault(norm(t), set()).update(ids)
    return {"classes": classes, "all": allid}


RE_OWNER = re.compile(r"'(\w+)' object has no attribute '(\w+)'|type object '(\w+)' has no attribute '(\w+)'"
                      r"|(\w+)\.(\w+)\(\) (?:takes|missing|got)")


def java_has(index: dict, line: str, name: str) -> str:
    m = RE_OWNER.search(line)
    if m:
        owner, attr = next((m.group(i), m.group(i + 1)) for i in (1, 3, 5) if m.group(i))
        if attr == "__init__":
            return "ctor" if norm(owner) in index["classes"] else "no-class"
        members = index["classes"].get(norm(owner))
        if members is None:
            return "no-class"
        return "yes" if norm(attr.lstrip("_")) in members else "no"
    if name:   # import of a module or name
        last = name.split(".")[-1]
        return "yes" if norm(last) in index["classes"] or norm(last) in index["all"] else "no"
    return ""


def tid(file, test_id):
    return test_id if "::" in test_id else f"{file}::{test_id}"


def failure_rows(run: Path) -> list[dict]:
    """One row per failing scored hidden test, plus a "<N more failed ...>" row per attempt when the listed entries
    don't add up to (total - passed)."""
    sched = json.loads((run / "schedule.json").read_text())
    res = json.loads((run / "results.json").read_text())
    idents = {}
    rows = []
    for att in res["attempts"]:
        if not att["trial"] or att["hidden_full"]:
            continue
        repo, trial = att["repo"], run / "jobs" / att["trial"].split("/jobs/", 1)[1]
        exp = sched["repos"][repo]
        man = exp["manifest"]
        trivial = {t.split("::")[0].replace(".", "/") + ".py::" + "::".join(t.split("::")[1:]) for t in man["trivial_ids"]}
        drop = trivial | set(exp["excluded"])
        pub = {f for f, m in man["files"].items() if m["kind"] == "pub"}
        fj = trial / "verifier/failures.json"
        fails = json.loads(fj.read_text())["failures"] if fj.exists() else []
        hidden = [f for f in fails if f["file"] in pub and tid(f["file"], f["id"]) not in drop]
        gave_up = bool(hidden) and all(f["category"] == "collection: missing module" for f in hidden) and \
            {f["file"] for f in hidden} == {f for f in pub if man["files"][f]["n_tests"]}
        if repo not in idents:
            idents[repo] = java_index(run / "tasks" / repo / "environment/java_src")
        for f in hidden:
            cat = f["category"]
            cls = "a" if cat in A else "c" if cat in C else "b"
            name, java = "", ""
            if cls == "a":
                for rx in NAME_RES:
                    m = rx.search(f["line"])
                    if m:
                        name = m.group(1)
                        break
                java = java_has(idents[repo], f["line"], name)
            rows.append({"repo": repo, "attempt": att["attempt"], "test": tid(f["file"], f["id"]), "class": cls,
                         "category": cat, "missing_name": name, "java_has_name": java, "gave_up": gave_up,
                         "seen_during_design": exp.get("seen_during_design"), "line": f["line"][:160]})
        # collection failures of a whole file: pytest reports one error per file, not per test function
        n_scored_missing = (att["total"] or 0) - (att["passed"] or 0)
        listed = sum(1 for r in rows if r["repo"] == repo and r["attempt"] == att["attempt"])
        if n_scored_missing != listed:
            rows.append({"repo": repo, "attempt": att["attempt"], "test": f"<{n_scored_missing - listed} more failed "
                         "hidden tests without a separate JUnit entry (file-level collection errors)>",
                         "class": "", "category": "", "missing_name": "", "java_has_name": "", "gave_up": gave_up,
                         "seen_during_design": exp.get("seen_during_design"), "line": ""})
    return rows


def category(row: dict, java: JavaIndex) -> str:
    if row["class"] == "b":
        return "wrong behaviour"
    if row["class"] != "a":
        return "other"
    if row["java_has_name"] == "ctor":
        return "constructor mismatch"
    m = RE_OWNER.search(row["line"])
    if m:
        owner, attr = next((m.group(i), m.group(i + 1)) for i in (1, 3, 5) if m.group(i))
        if attr != "__init__" and java.external_super(owner) and not java.method_anywhere(attr.lstrip("_"), None):
            return "framework-inherited method"
    return "missing/misnamed API"


def categories(run: Path) -> Counter:
    """Counts per category. A "<N more ...>" row with N > 0 counts as "other"; with N < 0 it marks a listed collection
    error of a file whose tests are all excluded, and that many such rows are dropped."""
    counts, index, attempts = Counter(), {}, {}
    for row in failure_rows(run):
        attempts.setdefault((row["repo"], row["attempt"]), []).append(row)
    for (repo, _), rows in attempts.items():
        if repo not in index:
            index[repo] = JavaIndex(run / "tasks" / repo / "environment/java_src")
        extra = sum(int(r["test"][1:].split()[0]) for r in rows if r["test"].startswith("<"))
        listed = [r for r in rows if not r["test"].startswith("<")]
        if extra < 0:
            for r in [r for r in listed if r["test"].endswith("::<collection>")][:-extra]:
                listed.remove(r)
        counts["other"] += max(extra, 0)
        for r in listed:
            counts[category(r, index[repo])] += 1
    return counts


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("runs", nargs="+", type=Path)
    ap.add_argument("--tsv", type=Path, help="write every row to DIR/<run name>.tsv")
    a = ap.parse_args()
    print("| run | " + " | ".join(CATEGORIES) + " | total |")
    print("|---|" + "---|" * (len(CATEGORIES) + 1))
    for run in a.runs:
        if a.tsv:
            rows = failure_rows(run)
            a.tsv.mkdir(parents=True, exist_ok=True)
            with (a.tsv / f"{run.name}.tsv").open("w", newline="") as f:
                w = csv.DictWriter(f, fieldnames=list(rows[0]) if rows else ["repo"], delimiter="\t")
                w.writeheader()
                w.writerows(rows)
        c = categories(run)
        print(f"| {run.name} | " + " | ".join(str(c[k]) for k in CATEGORIES) + f" | {sum(c.values())} |")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
