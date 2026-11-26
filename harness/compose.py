#!/usr/bin/env python3
"""Materialize Harbor bundles from version manifests."""
from __future__ import annotations

import argparse
import shutil
import tomllib
from pathlib import Path

SOURCE = Path(__file__).resolve().parent
VERSIONS = ("v0", "v1", "v2", "v3")


def layers(source: Path, version: str) -> list[str]:
    ordered = []

    def visit(name: str, visiting: set[str]) -> None:
        if name not in VERSIONS or name in visiting:
            raise ValueError(f"Invalid inheritance for {version}: {name}")
        if name in ordered:
            return
        config = manifest(source, name)
        for parent in config["extends"]:
            visit(parent, visiting | {name})
        ordered.append(name)

    visit(version, set())
    return ordered


def manifest(source: Path, version: str) -> dict:
    return tomllib.loads((source / version / "version.toml").read_text())


def materialize(source: Path, output: Path, versions=VERSIONS) -> dict:
    resolved = {version: {"layers": layers(source, version)} for version in versions}
    output.mkdir(parents=True, exist_ok=False)
    for version, config in resolved.items():
        target = output / version
        target.mkdir()
        for name in config["layers"]:
            layer = source / name
            replace = {Path(p) for p in manifest(source, name).get("replace", [])}
            for relative in sorted(replace):
                if not (target / relative).is_file() or not (layer / relative).is_file():
                    raise ValueError(f"{version}: {name} replaces {relative}, which must exist in the layer and its parents")
            for item in sorted(layer.rglob("*")):
                relative = item.relative_to(layer)
                if not item.is_file() or "__pycache__" in relative.parts or relative == Path("version.toml"):
                    continue
                dest = target / relative
                dest.parent.mkdir(parents=True, exist_ok=True)
                if relative in replace:
                    dest.unlink()
                elif dest.exists() and relative == Path("AGENTS.md"):
                    with dest.open("a") as prompt:
                        prompt.write(item.read_text())
                    continue
                if dest.exists():
                    raise ValueError(f"{version}: {name} conflicts with inherited {relative}")
                shutil.copy2(item, dest)
        if not all((target / name).is_file() for name in ("AGENTS.md", "codex_config.toml")):
            raise ValueError(f"{version}: missing instructions or Codex configuration")
    return resolved


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    materialize(SOURCE, args.output)
