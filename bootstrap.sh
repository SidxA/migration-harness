#!/usr/bin/env bash
# Prepare a host for eval/run. Checks everything, installs only into this checkout (.venv, .venv-test) and into
# $BENCH, and fails loudly with the reason. Safe to re-run.
#
#   ./bootstrap.sh            # BENCH defaults to ../RepoTransBench; PYTHON defaults to python3 (needs >= 3.12)
#
# Needs: Linux, Docker (daemon + compose plugin), git, flock, and Python >= 3.12 (Harbor 0.27.0 requires it).
set -euo pipefail
die() { echo "bootstrap: FAIL: $*" >&2; exit 1; }
ok() { echo "bootstrap: ok: $*" >&2; }
cd "$(dirname "$0")"
ROOT=$PWD
REV=$(python3 -c 'import json; print(json.load(open("tasks/repos.json"))["benchmark_revision"])' 2>/dev/null) ||
    die "python3 is needed to read tasks/repos.json"
BENCH=${BENCH:-$ROOT/../RepoTransBench}
HARBOR_VERSION=0.27.0

# --- system tools
[[ $(uname -s) == Linux ]] || die "Linux required"
for tool in git flock docker; do command -v "$tool" >/dev/null || die "$tool not found on PATH"; done
docker info --format '{{.ServerVersion}}' >/dev/null 2>&1 || die "Docker daemon not reachable (is it running, is $USER in the docker group?)"
docker compose version >/dev/null 2>&1 || die "Docker compose plugin missing (Harbor's docker environment needs it)"
ok "docker $(docker info --format '{{.ServerVersion}}'), $(docker compose version --short)"

# --- interpreter: one Python >= 3.12 for the Harbor venv, the test venv and the runner (the reported runs used 3.14)
PY=$(command -v "${PYTHON:-python3}") || die "${PYTHON:-python3} not found on PATH"
"$PY" -c 'import sys; sys.exit(sys.version_info < (3, 12))' || die "$PY is older than 3.12 (Harbor $HARBOR_VERSION requires >= 3.12)"
ok "python = $PY ($("$PY" -c 'import platform; print(platform.python_version())'))"

# --- Harbor venv (.venv)
if [[ ! -x .venv/bin/harbor ]] || [[ $(.venv/bin/harbor --version 2>/dev/null) != *$HARBOR_VERSION* ]]; then
    rm -rf .venv
    "$PY" -m venv .venv || die "could not create .venv with $PY"
    .venv/bin/pip install -q --upgrade pip >/dev/null
    .venv/bin/pip install -q -r eval/requirements.txt || die "pip install -r eval/requirements.txt failed"
fi
[[ $(.venv/bin/harbor --version 2>&1) == *$HARBOR_VERSION* ]] || die "Harbor $HARBOR_VERSION not installed in .venv"
.venv/bin/python -c 'import harbor.agents.installed.codex' || die "Harbor Codex agent not importable"
ok "Harbor $HARBOR_VERSION in .venv"

# --- test venv (.venv-test, the same pytest pins as the task containers)
if ! .venv-test/bin/python -c 'import pytest, pytest_timeout' 2>/dev/null; then
    rm -rf .venv-test
    "$PY" -m venv .venv-test || die "could not create .venv-test"
    .venv-test/bin/pip install -q -r eval/test-requirements.lock || die "pip install -r eval/test-requirements.lock failed"
fi
ok "test venv .venv-test"

# --- RepoTransBench at the pinned revision, plus its untracked workspace/ data
if [[ ! -d $BENCH/.git ]]; then
    git clone -q https://github.com/DeepSoftwareAnalytics/RepoTransBench.git "$BENCH" || die "clone of RepoTransBench failed"
fi
if [[ $(git -C "$BENCH" rev-parse HEAD) != "$REV" ]]; then
    [[ -z $(git -C "$BENCH" status --porcelain --untracked-files=no) ]] || die "$BENCH has local changes; not switching revision"
    git -C "$BENCH" fetch -q origin || die "fetch in $BENCH failed"
    git -C "$BENCH" checkout -q "$REV" || die "checkout $REV in $BENCH failed"
fi
[[ $(git -C "$BENCH" rev-parse HEAD) == "$REV" ]] || die "RepoTransBench is not at $REV"
missing=$("$PY" - "$BENCH" <<'PY'
import json, sys
from pathlib import Path
bench = Path(sys.argv[1]); s = json.load(open("tasks/repos.json"))
need = [bench / "workspace/target_projects/projects_summary.jsonl"]
for r in s["repos"]:
    need += [bench / f"workspace/source_projects/Java/{r}", bench / f"workspace/target_projects/Java/Python/{r}"]
print("\n".join(str(p) for p in need if not p.exists()))
PY
)
[[ -z $missing ]] || die "RepoTransBench workspace data missing (git does not track it). Download the v1.0 release
  dataset per $BENCH/README.md. First missing: $(head -1 <<<"$missing")"
ok "RepoTransBench $REV with workspace data for 18 repos at $BENCH"

# --- unit tests
.venv-test/bin/python -m unittest discover -s tests >/dev/null 2>&1 ||
    die "unit tests fail: run .venv-test/bin/python -m unittest discover -s tests -v"
ok "unit tests pass"

echo "bootstrap: done. Next: export CODEX_AUTH_FILE (a dedicated Codex login copy, mode 600) and run eval/run (README)." >&2
