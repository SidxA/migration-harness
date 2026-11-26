"""Frozen visible exclusions per task, for the v2+ completion gate (stdlib only, unit-testable without Harbor)."""
from __future__ import annotations

import json
from pathlib import Path

REPOS = Path(__file__).resolve().parents[2] / "tasks/repos.json"


def visible_exclusions(repo: str, repos: Path = REPOS) -> list[str]:
    """The frozen exclusions of a task (tasks/repos.json: trivial_ids + every exclude list, as collect.py scores them)
    restricted to VISIBLE test files (target_original_tests under tests/). Hidden ids never enter the agent container."""
    entry = json.loads(repos.read_text())["repos"][repo]
    visible = {f for f in entry["metadata"]["target_original_tests"] if f.startswith("tests/")}
    trivial = {t.split("::")[0].replace(".", "/") + ".py::" + "::".join(t.split("::")[1:]) for t in entry["trivial_ids"]}
    ids = trivial.union(*entry["exclude"].values())
    return sorted(t for t in ids if t.split("::")[0] in visible)
