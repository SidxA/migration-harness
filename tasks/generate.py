"""Compile the frozen repos (tasks/repos.json) into separate Harbor build contexts."""
from __future__ import annotations

import argparse
import ast
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EVAL = ROOT / "eval"
sys.path.insert(0, str(EVAL))
LOCK = EVAL / "test-requirements.lock"
SCORER = EVAL / "scorer.py"
CLASSIFIER = EVAL / "classify_failures.py"
ENV_IMPORT_NAMES = {"pytest", "_pytest", "pytest_timeout", "pytest_mock", "pluggy", "iniconfig", "packaging",
                    "Crypto", "Cryptodome"}  # must match eval/classify_failures.py ENV_PACKAGES

# python:3.11-slim as pulled 2026-11-23 (Python 3.11.18), pinned by digest.
PY_IMAGE = "python:3.11-slim@sha256:07d4824036af339fa1b6ef769cc99d9c10a141769538b52b3b597c84f7a7b535"
BASE_IMAGE = "rtb-eval-python:3.11.18"
AGENT_IMAGE = "rtb-eval-codex:0.171.0-node22"
BASE_DOCKERFILE = f"""FROM {PY_IMAGE}
ENV DEBIAN_FRONTEND=noninteractive PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_INDEX=1
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates procps git \
    && rm -rf /var/lib/apt/lists/*
COPY test-requirements.lock /opt/test-requirements.lock
RUN PIP_NO_INDEX=0 pip install --no-cache-dir -r /opt/test-requirements.lock
RUN printf '[global]\\nno-index = true\\n' > /etc/pip.conf
"""

PYTEST_INI = """\
[pytest]
testpaths = tests public_tests
pythonpath = . src
addopts = --import-mode=importlib -p no:cacheprovider --continue-on-collection-errors
timeout = 60
"""
# /app/run_tests.sh IS the graded pytest command; the verifier runs the pristine copy and
# only adds --junitxml. Agent and scorer therefore run byte-identical pytest invocations.
RUN_TESTS_SH = """#!/bin/bash
# Runs the tests exactly as grading does: same pytest.ini and flags, tests/ and public_tests/
# in one call, collection errors do not stop the run. Extra pytest arguments are passed
# through, e.g. ./run_tests.sh tests/original/test_foo.py -x
cd /app && exec python -m pytest --rootdir=/app -c /app/pytest.ini -q "$@"
"""
SCORER_PYTEST = "/app/run_tests.sh --junitxml=/logs/verifier/junit.xml"
ENV_PACKAGES_TEXT = "pytest, pytest-timeout, pytest-mock and pycryptodome (import name `Crypto`)"

INSTRUCTION_HIDDEN = """\
Migrate the Java project in `/java_src` to Python in `/app`.

- `/java_src` is the Java source. It is read-only.
- Put the Python code where `/app/project_structure.txt` says it belongs.
- The tests in `/app/tests/` can be read but must not be edited. Grading also runs additional hidden tests
  (`/app/public_tests/`) that are not shipped. Before grading, `/app/tests/`, `/app/pytest.ini` and `/app/run_tests.sh`
  are restored from a pristine copy, and every `conftest.py` is deleted.
- Run the tests with `/app/run_tests.sh`. It is the exact command used for grading; extra pytest arguments
  are passed through.
- Available: Python 3.11 standard library plus {env}. Installing packages is not possible.
- The score is the fraction of test functions that pass, hidden tests included.
""".format(env=ENV_PACKAGES_TEXT)


def strip_public_structure(text: str) -> str:
    """hidden_public: drop the public_tests/ subtree and every line naming public tests from project_structure.txt,
    keeping one annotated public_tests/ line (the instruction says hidden tests live there)."""
    out, skip_depth = [], None
    for line in text.splitlines():
        m = re.search(r"[\w.\-]", line)
        depth = m.start() if m else None
        if skip_depth is not None:
            if depth is not None and depth > skip_depth:
                continue
            skip_depth = None
        name = line[depth:].strip() if depth is not None else ""
        if re.match(r"public_tests/?(\s|$)", name):
            out.append(line[:depth] + "public_tests/   (hidden: not shipped, run only at grading)")
            skip_depth = depth
            continue
        if re.search(r"public[_ ]?test|_public\.py|PublicTest", line, re.I):
            continue
        out.append(line)
    return "\n".join(out) + ("\n" if text.endswith("\n") else "")


def ignore_java_public(_dir: str, names: list[str]) -> set[str]:
    # Also coverage/ reports: build artifacts whose indexes list (and may render) the public test classes.
    return {n for n in names if n in (".git", "coverage") or "publictest" in n.lower() or "public_test" in n.lower()}


def test_sh(pytest_cmd: str) -> str:
    return f"""#!/bin/bash
# Restore pristine tests + pytest.ini + run_tests.sh, drop conftests, run the graded command, score.
set -eu
mkdir -p /logs/verifier
cd /app
rm -rf /app/tests /app/public_tests /app/pytest.ini /app/run_tests.sh
cp -r /tests/pristine/. /app/
find /app -name conftest.py -delete   # agent-written conftests could patch pytest
find /app -name '__pycache__' -prune -exec rm -rf {{}} +
rc=0
{pytest_cmd} > /logs/verifier/pytest.txt 2>&1 || rc=$?
echo "pytest exit: $rc" >> /logs/verifier/pytest.txt
python /tests/scorer.py --junit /logs/verifier/junit.xml --manifest /tests/manifest.json --out /logs/verifier \\
    --pytest-stdout /logs/verifier/pytest.txt
"""


TEST_SH = test_sh(SCORER_PYTEST)

def count_collectable(path: Path) -> int:
    """Test functions pytest would collect (no parametrize expansion)."""
    try:
        tree = ast.parse(path.read_text(errors="ignore"))
    except SyntaxError:
        return 0
    n = 0
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
            n += 1
        elif isinstance(node, ast.ClassDef):
            is_tc = any("TestCase" in ast.unparse(b) for b in node.bases)
            has_init = any(isinstance(b, ast.FunctionDef) and b.name == "__init__" for b in node.body)
            if is_tc or (node.name.startswith("Test") and not has_init):
                n += sum(1 for b in node.body
                         if isinstance(b, (ast.FunctionDef, ast.AsyncFunctionDef)) and b.name.startswith("test"))
    return n


def target_modules(scaffold: Path) -> list[str]:
    """Top-level names the migration is expected to create: every dir / .py stem in
    project_structure.txt, plus non-stdlib names the tests import. Used to tell a missing
    target module apart from an unavailable third-party package."""
    names = set()
    for line in (scaffold / "project_structure.txt").read_text(errors="ignore").splitlines():
        m = re.search(r"([\w.\-]+)/?\s*$", line.replace("\u2502", " "))
        if not m:
            continue
        tok = m.group(1)
        if tok.endswith(".py"):
            names.add(tok[:-3])
        elif "." not in tok:
            names.add(tok.rstrip("/"))
    std = set(sys.stdlib_module_names)
    for p in list(scaffold.glob("tests/**/*.py")) + list(scaffold.glob("public_tests/**/*.py")):
        try:
            tree = ast.parse(p.read_text(errors="ignore"))
        except SyntaxError:
            continue
        for n in ast.walk(tree):
            mods = ([a.name for a in n.names] if isinstance(n, ast.Import)
                    else [n.module] if isinstance(n, ast.ImportFrom) and n.level == 0 and n.module else [])
            for mod in mods:
                top = mod.split(".")[0]
                if top not in std and top not in ENV_IMPORT_NAMES:
                    names.add(top)
    return sorted(x for x in names if x.isidentifier() and not x.startswith(("test_", "__")))


def build_task(bench: Path, meta: dict, out: Path, trivial: list[str]) -> None:
    repo = meta["project_name"]
    ws = bench / "workspace"
    scaffold = ws / "target_projects/Java/Python" / repo
    java = ws / "source_projects/Java" / repo
    task = out / repo
    if task.exists():
        raise FileExistsError(task)
    env, tests, sol = task / "environment", task / "tests", task / "solution"
    shutil.copytree(scaffold, env / "app", ignore=shutil.ignore_patterns(
        "run_tests.sh", "__pycache__", "public_tests", ".git"))
    shutil.copytree(java, env / "java_src", ignore=ignore_java_public)
    (env / "app/pytest.ini").write_text(PYTEST_INI)
    structure = env / "app/project_structure.txt"
    structure.write_text(strip_public_structure(structure.read_text(errors="ignore")))
    run_sh = RUN_TESTS_SH
    (env / "app/run_tests.sh").write_text(run_sh)
    (env / "app/run_tests.sh").chmod(0o755)
    (tests / "pristine").mkdir(parents=True, exist_ok=True)
    for d in ("tests", "public_tests"):
        if (scaffold / d).is_dir():
            shutil.copytree(scaffold / d, tests / "pristine" / d, ignore=shutil.ignore_patterns("__pycache__"))
    (tests / "pristine/pytest.ini").write_text(PYTEST_INI)
    (tests / "pristine/run_tests.sh").write_text(run_sh)
    (tests / "pristine/run_tests.sh").chmod(0o755)

    files = {}
    for kind, lst in (("orig", meta["target_original_tests"]), ("pub", meta["target_public_tests"])):
        for rel in lst:
            mod = rel[:-3].replace("/", ".")
            files[rel] = {"kind": kind, "n_tests": count_collectable(scaffold / rel),
                          "n_trivial": sum(1 for t in trivial if t.split("::")[0] == mod)}
    (tests / "manifest.json").write_text(json.dumps({"repo": repo, "files": files, "trivial_ids": trivial,
                                                     "target_modules": target_modules(scaffold)},
                                                    indent=1) + "\n")
    shutil.copy(SCORER, tests / "scorer.py")
    shutil.copy(CLASSIFIER, tests / "classify_failures.py")

    # The verifier uses the Python image without Codex.
    (env / "Dockerfile").write_text(f"FROM {AGENT_IMAGE}\n" + """COPY java_src /java_src
COPY app /app
RUN chmod -R a-w /java_src
WORKDIR /app
""")
    (tests / "Dockerfile").write_text(f"FROM {BASE_IMAGE}\nWORKDIR /app\nCOPY . /tests/\n")
    (tests / "test.sh").write_text(TEST_SH)
    (tests / "test.sh").chmod(0o755)
    sol.mkdir()
    (sol / "solve.sh").write_text("#!/bin/bash\ntrue\n")
    (sol / "solve.sh").chmod(0o755)
    (task / "instruction.md").write_text(INSTRUCTION_HIDDEN)
    (task / "task.toml").write_text(f"""schema_version = "1.4"
artifacts = ["/app"]

[task]
name = "repotransbench/{repo.lower().replace('_', '-')}"
version = "1.0.0"
description = "RepoTransBench Java->Python migration: {repo}"
authors = []
keywords = ["java", "python", "migration"]

[metadata]
source = "RepoTransBench v1.0 (arXiv 2412.17744)"
repo = "{repo}"
env_variant = "hidden_public"

[verifier]
timeout_sec = 600.0
environment_mode = "separate"
collect = []

[agent]
timeout_sec = 3600.0

[environment]
network_mode = "public"
build_timeout_sec = 1200.0
memory_mb = 3072
os = "linux"
mcp_servers = []
""")
def add_prebuilt_images(task: Path, repo: str, variant: str) -> None:
    """Prebuilt per-repo images (opt-in): tags = content hash of the build context (eval/build_task_images.py).
    The verifier table repeats the [environment] settings, because Harbor uses [verifier.environment] INSTEAD of a copy
    of [environment] when it is present; only docker_image differs from the default-built setup."""
    from build_task_images import tags_for
    tags = tags_for(task, repo, variant)
    toml = (task / "task.toml").read_text()
    toml = toml.replace('[environment]\nnetwork_mode = "public"',
                        f'[environment]\ndocker_image = "{tags["agent"]}"\nnetwork_mode = "public"', 1)
    toml += (f'\n[verifier.environment]\ndocker_image = "{tags["verifier"]}"\nnetwork_mode = "public"\n'
             'build_timeout_sec = 1200.0\nmemory_mb = 3072\nos = "linux"\nmcp_servers = []\n')
    (task / "task.toml").write_text(toml)


def write_base(out: Path) -> None:
    """Build context for the shared base image (used by eval/run)."""
    out.mkdir(parents=True, exist_ok=True)
    (out / "Dockerfile").write_text(BASE_DOCKERFILE)
    shutil.copy(LOCK, out / "test-requirements.lock")
    (out / "TAG").write_text(BASE_IMAGE + "\n")



REPOS = Path(__file__).with_name("repos.json")   # the 18 frozen repos, exclusions and their source


def config() -> dict:
    return json.loads(REPOS.read_text())


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bench", type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--repos", nargs="+")
    parser.add_argument("--prebuilt", action="store_true")
    parser.add_argument("--write-base", type=Path)
    args = parser.parse_args()
    if args.write_base:
        write_base(args.write_base)
        return
    if not args.bench or not args.out:
        parser.error("--bench and --out are required")
    frozen = config()
    repos = args.repos if args.repos is not None else list(frozen["repos"])
    if len(set(repos)) != len(repos) or not set(repos) <= frozen["repos"].keys():
        parser.error("select distinct repositories from tasks/repos.json")
    bench = args.bench.resolve()
    revision = subprocess.check_output(["git", "-C", str(bench), "rev-parse", "HEAD"], text=True).strip()
    if revision != frozen["benchmark_revision"]:
        parser.error(f"benchmark HEAD must be {frozen['benchmark_revision']}")
    args.out.mkdir(parents=True, exist_ok=False)
    for repo in repos:
        entry = frozen["repos"][repo]
        build_task(bench, entry["metadata"], args.out, entry["trivial_ids"])
        if args.prebuilt:
            add_prebuilt_images(args.out / repo, repo, "hidden_public")


if __name__ == "__main__":
    main()
