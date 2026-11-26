#!/usr/bin/env python3
"""Check the visible suite and migration report. The verifier grades independently."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path

from check import APP, JAVA, level0, py_files

SCHEMA = json.loads(Path(__file__).with_name("report.schema.json").read_text())
# Frozen visible exclusions of this task (tasks/repos.json), written by the runner into the pristine check dir.
EXCLUSIONS = Path(os.environ.get("CHECK_EXCLUSIONS", "/opt/rtb-check/visible_exclusions.json"))


def validate(value, schema: dict, path: str = "report") -> list[str]:
    if "enum" in schema:
        return [] if value in schema["enum"] else [f"{path}: expected one of {schema['enum']}"]
    kind = schema["type"]
    if not isinstance(value, {"object": dict, "array": list, "string": str}[kind]):
        return [f"{path}: expected {kind}"]
    if kind == "object":
        properties = schema["properties"]
        errors = [f"{path}: missing {key}" for key in schema["required"] if key not in value]
        errors += [f"{path}: unexpected {key}" for key in sorted(value.keys() - properties.keys())]
        for key in sorted(value.keys() & properties.keys()):
            errors.extend(validate(value[key], properties[key], f"{path}.{key}"))
        return errors
    if kind == "array":
        if len(value) < schema.get("minItems", 0):
            return [f"{path}: add at least one item"]
        return [error for i, item in enumerate(value)
                for error in validate(item, schema["items"], f"{path}[{i}]")]
    if len(value.strip()) < schema.get("minLength", 0):
        return [f"{path}: supply at least {schema['minLength']} characters"]
    return []


def frozen_exclusions() -> set[str]:
    try:
        return set(json.loads(EXCLUSIONS.read_text()))
    except (OSError, ValueError):
        return set()


def report_errors() -> list[str]:
    try:
        report = json.loads((APP / "MIGRATION_REPORT.json").read_text())
    except (OSError, ValueError) as exc:
        return [f"MIGRATION_REPORT.json: {exc}"]
    errors = validate(report, SCHEMA)
    if errors:
        return errors
    for row in report["modules"]:
        path = (JAVA / row["java_source"].removeprefix("/java_src/")).resolve()
        if not path.is_relative_to(JAVA.resolve()) or not path.is_file() or path.suffix != ".java":
            errors.append(f"Java source path does not name a source file: {row['java_source']}")
    return errors


def visible_tests() -> tuple[set[str], list[str], dict[str, str]]:
    with tempfile.TemporaryDirectory() as directory:
        junit = Path(directory) / "visible.xml"
        try:
            result = subprocess.run(
                [str(APP / "run_tests.sh"), "tests", f"--junitxml={junit}", "-o", "junit_family=xunit1"],
                cwd=APP, capture_output=True, text=True, timeout=45,
            )
            cases = ET.parse(junit).getroot().findall(".//testcase")
        except (OSError, subprocess.TimeoutExpired, ET.ParseError) as exc:
            return set(), [f"Visible test run did not produce usable JUnit: {exc}"], {}
    ids = set()
    details = {}
    skipped = 0
    for case in cases:
        problem = case.find("failure") if case.find("failure") is not None else case.find("error")
        if problem is not None:
            path = case.get("file", "")
            name = case.get("name", "")
            cls = case.get("classname", "")
            prefix = path.removesuffix(".py").replace("/", ".")
            scoped = cls.removeprefix(prefix + ".") + "::" if cls.startswith(prefix + ".") else ""
            test_id = f"{path}::{scoped}{name}" if path else f"<collection error>::{name}"
            ids.add(test_id)
            details[test_id] = ((problem.get("message") or "") + "\n" + (problem.text or ""))[:4000]
        skipped += case.find("skipped") is not None
    if not cases or result.returncode not in (0, 1) or (result.returncode == 1 and not ids):
        return ids, [f"Visible suite did not complete normally (exit {result.returncode})"], details
    if skipped == len(cases):
        return ids, ["Visible suite skipped every test"], details
    return ids, [], details


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--json", type=Path)
    args = parser.parse_args()
    start = time.monotonic()
    excluded = frozen_exclusions()
    failed, test_errors, details = visible_tests()
    test_errors.extend(f"Unresolved visible failure: {test}" for test in sorted(failed - excluded))
    checks = {"syntax": level0(py_files()), "report": report_errors(), "visible": test_errors}
    failing = [name for name, errors in checks.items() if errors]
    data = {"pass": not failing, "failing": failing, "counts": {k: len(v) for k, v in checks.items()},
            "seconds": round(time.monotonic() - start, 3), "items": checks,
            "excluded_visible_failures": sorted(failed & excluded), "visible_failures": sorted(failed),
            "visible_failure_details": {test: details.get(test, "") for test in sorted(failed - excluded)}}
    if args.json:
        args.json.write_text(json.dumps(data) + "\n")
    print("Completion check: " + ("PASS" if data["pass"] else "FAIL"))
    for items in checks.values():
        for item in items[:15]:
            print(item)
    return int(not data["pass"])


if __name__ == "__main__":
    raise SystemExit(main())
