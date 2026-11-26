"""Python syntax checks for the completion intervention."""
from __future__ import annotations

import ast
import os
from pathlib import Path

APP = Path(os.environ.get("CHECK_APP", "/app"))
JAVA = Path(os.environ.get("CHECK_JAVA", "/java_src"))
SKIP_DIRS = {"tests", "public_tests", "tests_agent", ".check", ".claude", "__pycache__", ".git", "node_modules"}


def py_files() -> list[Path]:
    out = []
    for p in APP.rglob("*.py"):
        rel = p.relative_to(APP).parts
        if not any(x in SKIP_DIRS for x in rel[:-1]):
            out.append(p)
    return sorted(out)


def level0(files: list[Path]) -> list[str]:
    errs = []
    for p in files:
        try:
            ast.parse(p.read_text(errors="replace"), filename=str(p))
        except SyntaxError as e:
            errs.append(f"{p.relative_to(APP)}:{e.lineno}: SyntaxError: {e.msg}")
    return errs
