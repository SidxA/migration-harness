#!/usr/bin/env python3
"""Deterministic failure taxonomy from a pytest JUnit XML (+ optional pytest stdout).

stdlib only, < 1 s; runs inside the verifier container.

    python eval/classify_failures.py --junit junit.xml [--stdout pytest.txt] \
        [--manifest manifest.json | --targets src,pkg] [--top 10] [--json]

Output (JSON): {"n_failed": .., "n_passed": .., "counts": {category: n}, "top": ["file::test — category — first error line", ...],
                "failures": [{"id", "file", "category", "line"}]}

Categories (first matching rule wins, rules ordered most specific first):
  timeout                                  pytest-timeout fired
  environment/unavailable_package          ModuleNotFoundError for a module that is not stdlib, not in the
                                           fixed env set, and not a target module (collection or runtime)
  environment                              other environment problems (permissions, read-only fs, memory)
  collection: missing module               test file can't import a target module
  collection: missing symbol (API surface) target module imports but lacks a name the test imports
  collection: syntax error                 SyntaxError/IndentationError while importing
  collection: other                        any other collection failure
  api: missing/mismatched symbol (runtime) AttributeError 'no attribute', TypeError on call signature
  wrong or missing exception               DID NOT RAISE / wrong type inside pytest.raises
  None semantics                           NoneType errors, None on one side of a comparison
  byte/int semantics                       bytes/bytearray/struct/overflow/unicode-decode problems
  equality/hash                            unhashable, default object identity in a comparison
  assertion: exact format/string           assertion comparing two strings
  assertion: value mismatch                any other assertion
  runtime: other exception                 anything else raised in the test
  skipped                                  test was skipped (scored as not passed)
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

# Import names provided by the fixed Python environment (see tasks/generate.py ENV_PACKAGES).
ENV_PACKAGES = {"pytest", "_pytest", "pytest_timeout", "pytest_mock", "pluggy", "iniconfig", "packaging",
                "Crypto", "Cryptodome"}
STDLIB = set(getattr(sys, "stdlib_module_names", ())) | {"__future__"}

CATEGORIES = [
    "timeout", "environment/unavailable_package", "environment",
    "collection: missing module", "collection: missing symbol (API surface)", "collection: syntax error",
    "collection: other", "api: missing/mismatched symbol (runtime)", "wrong or missing exception",
    "None semantics", "byte/int semantics", "equality/hash", "assertion: exact format/string",
    "assertion: value mismatch", "runtime: other exception", "skipped",
]

RE_NOMOD = re.compile(r"No module named '([\w.]+)'")
# string literal on both sides of a comparison / containment, e.g. assert 'a' == 'b', 'x' not in 'y'
RE_STR_CMP = re.compile(r"""(?:b?'[^']*'|b?"[^"]*"|\.\.\.')\s*(?:==|!=|in|not in|not found in|is)\s*(?:b?'|b?"|'\.\.\.)""")
RE_OBJ = re.compile(r"<[\w.<>]+ object at 0x[0-9a-f]+>")
RE_SIG = re.compile(r"TypeError: .*(?:takes \d+ positional argument|missing \d+ required (?:positional|keyword)"
                    r"|got an unexpected keyword argument|takes no arguments|object is not callable"
                    r"|positional arguments? but)")
RE_BYTES = re.compile(r"\bbytes\b|bytearray|struct\.error|OverflowError|UnicodeDecodeError|UnicodeEncodeError"
                      r"|\bb'|\bb\"|int too (?:large|big)|can't concat|to_bytes|from_bytes")
RE_BIGINT = re.compile(r"(?<![\w.])-?\d{10,}(?![\w.])")
RE_EXPLAIN = re.compile(r"^\+\s+(?:where|and)\b")


def error_lines(text: str) -> list[str]:
    return [l[1:].strip() for l in text.splitlines() if l.startswith("E ")]


def first_line(message: str, text: str) -> str:
    for l in error_lines(text):
        if l:
            return l[:200]
    m = (message or "").strip().splitlines()
    return (m[0] if m else (text.strip().splitlines() or [""])[-1])[:200]


def _big_int(head: str) -> bool:
    return any(abs(int(x)) >= 2**31 for x in RE_BIGINT.findall(head))


def classify(kind: str, collection: bool, message: str, text: str, targets: set[str]) -> str:
    """kind: failure|error|skipped. Pure function of one JUnit entry.

    Most rules look only at the headline error line (first `E` line, else the message), because
    pytest's assertion explanation lines (`+  where x = f(...)`) mention arbitrary objects."""
    if kind == "skipped":
        return "skipped"
    blob = f"{message}\n{text}"
    lines = error_lines(text)
    el = "\n".join(lines) or message or ""
    head = first_line(message, text)
    if re.search(r"Failed: Timeout|Timeout >|pytest_timeout|TimeoutError", blob):
        return "timeout"
    m = RE_NOMOD.search(el) or RE_NOMOD.search(blob)
    if m:
        top = m.group(1).split(".")[0]
        if top not in STDLIB and top not in ENV_PACKAGES and top not in targets and top != "src":
            return "environment/unavailable_package"
        if collection:
            return "collection: missing module"
    if re.search(r"PermissionError|Read-only file system|MemoryError|No space left|Errno 28|Errno 30", head):
        return "environment"
    if collection:
        if re.search(r"cannot import name|ImportError|has no attribute", el):
            return "collection: missing symbol (API surface)"
        if re.search(r"SyntaxError|IndentationError|TabError", el):
            return "collection: syntax error"
        return "collection: other"
    if "DID NOT RAISE" in blob:
        return "wrong or missing exception"
    raise_line = any(l.startswith(">") and "raises" in l for l in text.splitlines())
    is_assert = head.startswith(("assert ", "AssertionError")) or "AssertionError" in (message or "")
    if raise_line and not is_assert:
        return "wrong or missing exception"
    if "NoneType" in head or re.search(r"assert None\b|\bNone (?:==|!=|is)\b|(?:==|!=|is|is not) None\b", head):
        return "None semantics"
    if re.search(r"AttributeError: .*has no attribute", head) or RE_SIG.search(head) \
            or "ImportError: cannot import name" in head or "NotImplementedError" in head:
        return "api: missing/mismatched symbol (runtime)"
    if RE_BYTES.search(head) or (is_assert and _big_int(head)):
        return "byte/int semantics"
    if is_assert and RE_STR_CMP.search(head):
        return "assertion: exact format/string"
    if "unhashable type" in head or RE_OBJ.search(head):
        return "equality/hash"
    if is_assert:
        diff = [l for l in lines if re.match(r"^[-+?] ", l) and not RE_EXPLAIN.match(l)]
        if RE_STR_CMP.search(head) or diff or "Strings contain" in el:
            return "assertion: exact format/string"
        return "assertion: value mismatch"
    return "runtime: other exception"


def module_to_file(mod: str) -> str:
    return mod.replace(".", "/") + ".py"


def target_modules(manifest: dict | None, targets_arg: str | None) -> set[str]:
    t = set()
    if manifest:
        t |= set(manifest.get("target_modules", []))
    if targets_arg:
        t |= {x for x in targets_arg.split(",") if x}
    return t


def analyse(junit: Path, targets: set[str], stdout_text: str = "", top: int = 10) -> dict:
    fails, n_passed = [], 0
    if junit.exists():
        root = ET.parse(junit).getroot()
        for tc in root.iter("testcase"):
            cls, name = tc.get("classname", ""), tc.get("name", "")
            bad = [c for c in tc if c.tag in ("failure", "error", "skipped")]
            if not bad:
                n_passed += 1
                continue
            c = bad[0]
            collection = not cls
            cat = classify(c.tag, collection, c.get("message", ""), c.text or "", targets)
            if collection:
                tid, f = f"{module_to_file(name)}::<collection>", module_to_file(name)
            else:
                # classname = dotted module path (+ .ClassName for class-based tests)
                parts = cls.split(".")
                k = next((i for i in range(len(parts), 0, -1) if parts[i - 1].startswith("test")), len(parts))
                f = module_to_file(".".join(parts[:k]))
                tid = f"{f}::{'::'.join(parts[k:] + [name])}"
            fails.append({"id": tid, "file": f, "category": cat,
                          "line": first_line(c.get("message", ""), c.text or "")})
    elif stdout_text:
        # No JUnit (pytest crashed before writing it): one coarse entry from the stdout.
        el = [l for l in stdout_text.splitlines() if l.startswith("E ")]
        fails.append({"id": "<pytest>", "file": "", "category": classify("error", True, "", stdout_text, targets),
                      "line": (el[-1][1:].strip() if el else stdout_text.strip().splitlines()[-1:] or [""])[0][:200]})
    counts = {k: 0 for k in CATEGORIES}
    for x in fails:
        counts[x["category"]] += 1
    counts = {k: v for k, v in counts.items() if v}
    # Top-N: collection errors first (they hide whole files), then by category frequency, then id.
    order = sorted(fails, key=lambda x: (not x["id"].endswith("<collection>"), -counts[x["category"]], x["id"]))
    return {"n_failed": len(fails), "n_passed": n_passed, "counts": counts,
            "top": [f"{x['id']} — {x['category']} — {x['line']}" for x in order[:top]], "failures": fails}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--junit", type=Path, required=True)
    ap.add_argument("--stdout", type=Path, help="optional pytest stdout (used if the JUnit file is missing)")
    ap.add_argument("--manifest", type=Path, help="task manifest.json (for target_modules)")
    ap.add_argument("--targets", help="comma-separated target top-level module names")
    ap.add_argument("--top", type=int, default=10)
    ap.add_argument("--json", action="store_true", help="print the full JSON incl. every failure")
    a = ap.parse_args(argv)
    man = json.loads(a.manifest.read_text()) if a.manifest and a.manifest.exists() else None
    out = analyse(a.junit, target_modules(man, a.targets),
                  a.stdout.read_text(errors="replace") if a.stdout and a.stdout.exists() else "", a.top)
    if not a.json:
        out = {k: v for k, v in out.items() if k != "failures"}
    print(json.dumps(out, indent=1, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
