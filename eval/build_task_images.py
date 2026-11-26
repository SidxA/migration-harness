#!/usr/bin/env python3
"""Prebuilt per-repo task images (agent + verifier), tagged by a content hash of their build context.

    python3 eval/build_task_images.py --tasks runs/<run>/tasks [--check]   # build missing tags

Tags:  rtb-task-<repo>-<variant>:<h>           agent image   (build context <task>/environment/, recipe = its Dockerfile)
       rtb-task-<repo>-<variant>-verifier:<h>  verifier image (build context <task>/tests/)
<h> = sha256[:12] over (relative path, bytes) of every file in the context + the image ID of each FROM image, so a
changed task file, Dockerfile or rebuilt base image (same tag, new ID) gives a new tag; an unchanged task reuses it.
The adapter (--prebuilt-images) computes the tags with `tags_for()` and writes them into task.toml as
[environment].docker_image and [verifier.environment].docker_image; the Dockerfiles stay in the task as the recipe
(`harbor run --force-build` rebuilds from them). Harbor's cleanup (`compose down --rmi local`) keeps these tags.
"""
from __future__ import annotations

import argparse
import hashlib
import re
import subprocess
import sys
import tomllib
from pathlib import Path


def image_id(ref: str) -> str:
    r = subprocess.run(["docker", "image", "inspect", "--format", "{{.Id}}", ref], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else f"missing:{ref}"


def context_hash(ctx: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(x for x in ctx.rglob("*") if x.is_file() and "__pycache__" not in x.parts):
        h.update(p.relative_to(ctx).as_posix().encode() + b"\0")
        h.update(p.read_bytes())
    df = (ctx / "Dockerfile").read_text()
    for base in re.findall(r"(?im)^\s*FROM\s+(\S+)", df):
        h.update(b"FROM\0" + base.encode() + b"\0" + image_id(base).encode())
    return h.hexdigest()[:12]


def slug(repo: str) -> str:
    return re.sub(r"[^a-z0-9._-]", "-", repo.lower())


def tags_for(task: Path, repo: str, variant: str) -> dict[str, str]:
    base = f"rtb-task-{slug(repo)}-{variant.replace('_', '-')}"
    return {"agent": f"{base}:{context_hash(task / 'environment')}",
            "verifier": f"{base}-verifier:{context_hash(task / 'tests')}"}


def build(tag: str, ctx: Path) -> None:
    subprocess.run(["docker", "build", "-q", "-t", tag, str(ctx)], check=True, stdout=subprocess.DEVNULL)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tasks", type=Path, required=True)
    ap.add_argument("--check", action="store_true", help="only report missing tags")
    a = ap.parse_args(argv)
    missing = 0
    for t in sorted(d for d in a.tasks.iterdir() if (d / "task.toml").exists()):
        cfg = tomllib.loads((t / "task.toml").read_text())
        for kind, ctx, ref in (("agent", t / "environment", cfg.get("environment", {}).get("docker_image")),
                               ("verifier", t / "tests", (cfg.get("verifier", {}).get("environment") or {}).get("docker_image"))):
            if not ref:
                print(f"{t.name}: no {kind} docker_image in task.toml (adapter without --prebuilt-images)", file=sys.stderr)
                return 2
            if not image_id(ref).startswith("missing:"):
                print(f"{t.name} {kind}: {ref} present")
                continue
            missing += 1
            if a.check:
                print(f"{t.name} {kind}: {ref} MISSING")
                continue
            print(f"{t.name} {kind}: building {ref}")
            build(ref, ctx)
    return 1 if (a.check and missing) else 0


if __name__ == "__main__":
    raise SystemExit(main())
