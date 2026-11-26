#!/usr/bin/env python3
"""Mechanical invented-API rule: candidate test exclusions per repo.

    python3 tasks/invented_api.py --bench ../RepoTransBench [--repos R ...] [--out candidates.json]

Rule (same for every repo and harness version): a test (visible or hidden) is an invented-API candidate if it calls a
class, method or constructor whose name + arity exists nowhere in that repo's Java source (the files the agent sees in
/java_src, i.e. tasks/generate.py's filter). Names that DO exist in Java (missed or misnamed by the agent) stay scored.

Static analysis of the Python test file (stdlib ast, no execution):
- Calls considered: `N(...)` and `N.m(...)` for names N imported from a target module (src.* or the manifest's
  target_modules), `v.m(...)` where v (a local, a `self.` attribute, or a pytest fixture parameter) was assigned or
  returned from `N(...)`. Calls on anything else (builtins, mocks, return values of unknown type) are not judged.
- A test "calls" what its own body, its class's setUp/setup_method/autouse fixtures, the fixtures it requests, the
  module level, and same-file helpers it invokes (transitively) call.
- Names are compared normalized (case and underscores ignored: set_min_delay == setMinDelay). Private names (leading
  underscore) are not judged. Arity = positional + keyword arguments; a call with *args/**kwargs matches any arity.
  Java arity: parameter count of any method / constructor of that name; varargs match n >= params - 1; a class without
  a declared constructor has arity 0; every class has toString/0, equals/1, hashCode/0; enums have values/0, valueOf/1.
- Each failing call is tagged `external_type` when the class is imported by the repo's Java code from a library
  (e.g. Spring's MapSqlParameterSource) but not defined in the repo, and `external_super` when the receiver's Java class (or an in-repo ancestor) extends or
  implements a type that is not defined in the repo (e.g. android.widget.ProgressBar): the method may be inherited from
  a framework the repo doesn't contain.
"""
from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tasks"))
import generate  # noqa: E402  (ignore_java_public: the same /java_src filter as the task build)

# strings/chars first in the same scan, so "http://..." is not taken for a comment
RE_CODE_NOISE = re.compile(r'"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\'|/\*.*?\*/|//[^\n]*', re.S)
RE_TYPE = re.compile(r"\b(class|interface|enum|@interface|record)\s+([A-Za-z_]\w*)([^{;]*)\{")
JAVA_KEYWORDS = {"if", "for", "while", "switch", "catch", "return", "new", "synchronized", "throw", "else", "do", "try",
                 "super", "this", "assert"}
RE_METHOD = re.compile(r"([A-Za-z_][\w<>\[\],.?\s]*?)\s+([A-Za-z_]\w*)\s*\(([^()]*(?:\([^()]*\)[^()]*)*)\)\s*"
                       r"(?:throws\s+[\w.,\s]+)?\s*(?:\{|;|default\b)")
RE_CTOR = r"(?:^|[\s;{{}}])(?:public\s+|protected\s+|private\s+)?{name}\s*\(([^()]*(?:\([^()]*\)[^()]*)*)\)\s*(?:throws\s+[\w.,\s]+)?\s*\{{"
OBJECT_METHODS = {"tostring": {0}, "equals": {1}, "hashcode": {0}}
ENUM_METHODS = {"values": {0}, "valueof": {1}, "name": {0}, "ordinal": {0}}


def norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.lower())


def n_params(params: str) -> tuple[int, bool]:
    depth, parts, cur = 0, [], ""
    for ch in params:
        depth += ch == "<"
        depth -= ch == ">"
        if ch == "," and depth == 0:
            parts.append(cur)
            cur = ""
        else:
            cur += ch
    parts.append(cur)
    parts = [p for p in parts if p.strip()]
    return len(parts), bool(parts) and "..." in parts[-1]


def body_end(code: str, start: int) -> int:
    depth = 0
    for i in range(start, len(code)):
        if code[i] == "{":
            depth += 1
        elif code[i] == "}":
            depth -= 1
            if depth == 0:
                return i
    return len(code)


class JavaIndex:
    """classes: norm name -> {name, kind, supers, methods {norm: [(arity, varargs)]}, ctors [(arity, varargs)]}."""

    def __init__(self, java_dir: Path):
        self.classes: dict[str, dict] = {}
        self.methods: dict[str, list[tuple[int, bool]]] = {}   # anywhere in the repo
        self.referenced: set[str] = set()   # types imported by the Java code but defined outside the repo
        for f in sorted(java_dir.rglob("*.java")):
            text = f.read_text(errors="ignore")
            self._parse(RE_CODE_NOISE.sub(lambda m: '""' if m.group(0)[0] in "\"'" else " ", text))
            self.referenced |= set(re.findall(r"^\s*import\s+(?:static\s+)?[\w.]*?\.([A-Z]\w*)\s*;", text, re.M))

    def _parse(self, code: str) -> None:
        spans = []
        for m in RE_TYPE.finditer(code):
            kind, name, header = m.group(1), m.group(2), m.group(3)
            supers = re.findall(r"[A-Za-z_][\w.]*", re.sub(r"<[^<>]*>", "", re.sub(r"\b(extends|implements)\b", " ", header)))
            start = m.end() - 1
            spans.append((start, body_end(code, start), name))
            info = self.classes.setdefault(norm(name), {"name": name, "kind": kind, "supers": set(), "methods": {},
                                                        "ctors": []})
            info["supers"] |= {s.split(".")[-1] for s in supers}
            for c in re.finditer(RE_CTOR.format(name=re.escape(name)), code[start:body_end(code, start)]):
                info["ctors"].append(n_params(c.group(1)))
        for m in RE_METHOD.finditer(code):
            name = m.group(2)
            if name in JAVA_KEYWORDS or m.group(1).strip().split()[-1:] in (["new"], ["return"], ["throw"]):
                continue
            if any(norm(name) == norm(s[2]) for s in spans):   # a constructor, not a method
                continue
            sig = n_params(m.group(3))
            self.methods.setdefault(norm(name), []).append(sig)
            inner = [s for s in spans if s[0] <= m.start() <= s[1]]
            if inner:
                owner = min(inner, key=lambda s: s[1] - s[0])[2]
                self.classes[norm(owner)]["methods"].setdefault(norm(name), []).append(sig)

    @staticmethod
    def _match(sigs, arity) -> bool:
        return arity is None or any(a == arity or (va and arity >= a - 1) for a, va in sigs)

    def method_anywhere(self, name: str, arity) -> bool:
        n = norm(name)
        if n in OBJECT_METHODS and (arity is None or arity in OBJECT_METHODS[n]):
            return True
        if n in ENUM_METHODS and (arity is None or arity in ENUM_METHODS[n]) and \
                any(c["kind"] == "enum" for c in self.classes.values()):
            return True
        return self._match(self.methods.get(n, []), arity)

    def ctor(self, cls: str, arity) -> bool | None:
        info = self.classes.get(norm(cls))
        if info is None:
            return None   # no such class
        if info["kind"] in ("interface", "@interface"):
            return False
        sigs = info["ctors"] or [(0, False)]
        if info["kind"] == "enum":
            return False
        return self._match(sigs, arity)

    def external_super(self, cls: str, seen=None) -> list[str]:
        seen = seen or set()
        info = self.classes.get(norm(cls))
        if info is None or norm(cls) in seen:
            return []
        seen.add(norm(cls))
        out = []
        for s in sorted(info["supers"]):
            if norm(s) in self.classes:
                out += self.external_super(s, seen)
            elif s not in ("Object", "Serializable", "Cloneable", "Comparable", "Runnable"):
                out.append(s)
        return out


# ------------------------------------------------------------------------------------------------ Python test side
def arity_of(call: ast.Call):
    if any(isinstance(a, ast.Starred) for a in call.args) or any(k.arg is None for k in call.keywords):
        return None
    return len(call.args) + len(call.keywords)


class TestFile:
    def __init__(self, path: Path, rel: str, targets: set[str]):
        self.rel = rel
        self.tree = ast.parse(path.read_text(errors="ignore"))
        self.imported: dict[str, str] = {}    # local name -> imported (class/function) name
        self.modules: set[str] = set()        # local aliases of target modules
        for node in ast.walk(self.tree):
            if isinstance(node, ast.ImportFrom) and node.module and node.level == 0 and self._target(node.module, targets):
                for a in node.names:
                    self.imported[a.asname or a.name] = a.name
            elif isinstance(node, ast.Import):
                for a in node.names:
                    if self._target(a.name, targets):
                        self.modules.add(a.asname or a.name.split(".")[0])
        self.funcs = {n.name: n for n in self.tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        self.classes = {n.name: n for n in self.tree.body if isinstance(n, ast.ClassDef)}
        self.local_defs = set(self.funcs) | set(self.classes) | {
            n.name for c in self.classes.values() for n in c.body if isinstance(n, ast.ClassDef)}

    @staticmethod
    def _target(module: str, targets: set[str]) -> bool:
        root = module.split(".")[0]
        not_targets = set(sys.stdlib_module_names) | generate.ENV_IMPORT_NAMES | {"tests", "public_tests", "original"}
        return root == "src" or (root in targets and root not in not_targets)

    def class_of(self, expr, env: dict) -> str | None:
        """The imported target class an expression constructs or names (None if unknown)."""
        if isinstance(expr, ast.Call):
            f = expr.func
            if isinstance(f, ast.Name) and f.id in self.imported and f.id not in self.local_defs:
                return self.imported[f.id]
            if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id in self.modules:
                return f.attr
        if isinstance(expr, ast.Name):
            return env.get(expr.id)
        if isinstance(expr, ast.Attribute) and isinstance(expr.value, ast.Name) and expr.value.id == "self":
            return env.get("self." + expr.attr)
        return None

    def bind(self, fn, env: dict) -> dict:
        env = dict(env)
        for node in ast.walk(fn):
            if isinstance(node, ast.Assign):
                cls = self.class_of(node.value, env)
                for t in node.targets:
                    key = t.id if isinstance(t, ast.Name) else (
                        "self." + t.attr if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name)
                        and t.value.id == "self" else None)
                    if key and cls:
                        env[key] = cls
        return env

    def fixture_types(self, scope_body) -> dict:
        out = {}
        for fn in scope_body:
            if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(
                    "fixture" in ast.unparse(d) for d in fn.decorator_list):
                env = self.bind(fn, {})
                for node in ast.walk(fn):
                    if isinstance(node, (ast.Return, ast.Yield)) and node.value is not None:
                        cls = self.class_of(node.value, env)
                        if cls:
                            out[fn.name] = cls
        return out

    def calls(self, fn, env: dict) -> list[tuple]:
        """(kind, class, name, arity) for each judged call in fn."""
        out = []
        for node in ast.walk(fn):
            if not isinstance(node, ast.Call):
                continue
            f, ar = node.func, arity_of(node)
            if isinstance(f, ast.Name) and f.id in self.imported and f.id not in self.local_defs:
                out.append(("call", None, self.imported[f.id], ar))
            elif isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id in self.modules:
                out.append(("call", None, f.attr, ar))
            elif isinstance(f, ast.Attribute):
                recv = f.value
                if isinstance(recv, ast.Name) and recv.id in self.imported and recv.id not in self.local_defs:
                    out.append(("method", self.imported[recv.id], f.attr, ar))
                else:
                    cls = self.class_of(recv, env)
                    if cls:
                        out.append(("method", cls, f.attr, ar))
        return [c for c in out if not c[2].startswith("_")]

    def helpers_called(self, fn, cls_node) -> list:
        names = set()
        for node in ast.walk(fn):
            if isinstance(node, ast.Call):
                f = node.func
                if isinstance(f, ast.Name) and f.id in self.funcs:
                    names.add(("mod", f.id))
                elif isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id == "self" and cls_node:
                    names.add(("cls", f.attr))
        out = []
        for scope, n in sorted(names):
            if scope == "mod":
                out.append(self.funcs[n])
            else:
                out += [m for m in cls_node.body if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)) and m.name == n]
        return out

    def tests(self):
        """(test id, [function nodes it runs], env) for every collectable test function."""
        mod_fixtures = self.fixture_types(self.tree.body)
        module_level = ast.Module(body=[n for n in self.tree.body if not isinstance(
            n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Import, ast.ImportFrom))], type_ignores=[])
        for name, fn in self.funcs.items():
            if name.startswith("test"):
                yield f"{self.rel}::{name}", [fn, module_level], self._env(fn, mod_fixtures, None), None
        for cname, cls in self.classes.items():
            if not cname.startswith("Test") and not any("TestCase" in ast.unparse(b) for b in cls.bases):
                continue
            methods = [m for m in cls.body if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))]
            setup = [m for m in methods if m.name in ("setUp", "setup_method", "setup", "setUpClass", "setup_class")
                     or any("autouse" in ast.unparse(d) for d in m.decorator_list)]
            fixtures = {**mod_fixtures, **self.fixture_types(cls.body)}
            base = {}
            for s in setup:
                base = self.bind(s, base)
            for m in methods:
                if m.name.startswith("test"):
                    yield f"{self.rel}::{cname}::{m.name}", [m, *setup, module_level], self._env(m, fixtures, base), cls

    def _env(self, fn, fixtures, base):
        env = dict(base or {})
        for a in fn.args.args:
            if a.arg in fixtures:
                env[a.arg] = fixtures[a.arg]
        return env


def judge(java: JavaIndex, call) -> dict | None:
    kind, cls, name, arity = call
    if kind == "call":
        ok = java.ctor(name, arity)
        if ok is None:   # not a class: a module-level function, judged as a method name anywhere
            ok = java.method_anywhere(name, arity)
            label = f"{name}/{arity}"
        else:
            label = f"{name}(…{arity})"
        ext = []   # constructors are not inherited
    elif norm(name) in java.classes and (norm(cls) not in java.classes or norm(cls) == norm(name)):
        # module.Class(...) (the module may share the class name, e.g. TextRecognition.TextRecognition()): a constructor
        ok = java.ctor(name, arity)
        label = f"{name}(…{arity})"
        ext = []
    else:
        ok = java.method_anywhere(name, arity)
        label = f"{cls}.{name}/{arity}"
        ext = java.external_super(cls) if not ok else []
    if ok:
        return None
    owner = name if kind == "call" else cls
    return {"call": label, "external_super": ext,
            "external_type": owner in java.referenced and norm(owner) not in java.classes}


def candidates(bench: Path, entry: dict) -> list[dict]:
    meta = entry["metadata"]
    repo = meta["project_name"]
    scaffold = bench / "workspace/target_projects/Java/Python" / repo
    java_src = bench / "workspace/source_projects/Java" / repo
    # the exact /java_src the agent sees: same ignore rule as tasks/generate.py
    import shutil
    import tempfile
    with tempfile.TemporaryDirectory() as tmp:
        shutil.copytree(java_src, Path(tmp) / "j", ignore=generate.ignore_java_public)
        java = JavaIndex(Path(tmp) / "j")
    targets = set(generate.target_modules(scaffold))
    out = []
    for kind, files in (("visible", meta["target_original_tests"]), ("hidden", meta["target_public_tests"])):
        for rel in files:
            tf = TestFile(scaffold / rel, rel, targets)
            for tid, fns, env, cls_node in tf.tests():
                seen, queue, calls = set(), list(fns), []
                while queue:
                    fn = queue.pop()
                    if id(fn) in seen:
                        continue
                    seen.add(id(fn))
                    calls += tf.calls(fn, tf.bind(fn, env))
                    queue += tf.helpers_called(fn, cls_node)
                bad = [j for c in dict.fromkeys(calls) if (j := judge(java, c))]
                if bad:
                    out.append({"test": tid, "kind": kind, "missing": bad,
                                # every missing call may come from a framework superclass or a library type
                                "only_external": all(b["external_super"] or b["external_type"] for b in bad)})
    return out


FREEZE_SOURCE = ("post-hoc mechanical invented-API rule, 2026-11-26 (tasks/invented_api.py; calls that may come from a "
                 "framework superclass or library type count as existing)")


def freeze(cfg: dict, result: dict) -> None:
    for repo, cands in result.items():
        entry = cfg["repos"][repo]
        if entry["seen_during_design"]:
            continue
        ids = sorted({c["test"] for c in cands if not c["only_external"]})
        entry["exclude"]["invented_api"] = ids
        entry["exclusion_source"] = (entry["exclusion_source"].split("; legacy broken_tests.json")[0]
                                     + "; legacy broken_tests.json not available; invented_api: " + FREEZE_SOURCE
                                     + "; java_contradiction not curated")
    generate.REPOS.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--bench", type=Path, required=True)
    ap.add_argument("--repos", nargs="+")
    ap.add_argument("--out", type=Path)
    ap.add_argument("--freeze", action="store_true",
                    help="write the candidates (minus only_external) into tasks/repos.json as exclude.invented_api of the "
                         "repos with seen_during_design = false; the design repos are never touched")
    a = ap.parse_args()
    cfg = generate.config()
    repos = a.repos or list(cfg["repos"])
    result = {r: candidates(a.bench.resolve(), cfg["repos"][r]) for r in repos}
    if a.freeze:
        freeze(cfg, result)
    text = json.dumps(result, indent=1) + "\n"
    if a.out:
        a.out.write_text(text)
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
