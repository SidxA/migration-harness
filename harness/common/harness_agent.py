"""Shared Harbor Codex wrapper with harness injection, budgets and capture."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shlex
import shutil
import tempfile
import time
from pathlib import Path

from pydantic import Field

from harbor.agents.installed.codex import Codex, CodexOptions

from exclusions import visible_exclusions
from feedback import compact_feedback

WORKSPACE = "/app"
CODEX_SECRET_PATHS = ("/tmp/codex-secrets", "/installed-agent/codex-home")


def final_usage(events: list[dict]) -> dict[str, dict]:
    """Usage per Codex thread from `codex exec --json` events. After `codex exec resume`, turn.completed reports the
    thread's running total, so the last value per thread is its usage (summing them counts earlier turns again).
    Approximate: a time-capped or errored exec has no turn.completed; collect.py reads the session logs instead."""
    usage, thread = {}, None
    for e in events:
        if e.get("type") == "thread.started":
            thread = e.get("thread_id")
        elif e.get("type") == "turn.completed":
            usage[thread] = e.get("usage") or {}
    return usage


def _harness_path(kwargs: dict) -> Path:
    raw = kwargs.pop("harness_dir", None) or os.environ.get("HARNESS_DIR")
    if not raw:
        raise ValueError("harness_dir (--ak harness_dir=...) or HARNESS_DIR is required")
    p = Path(raw).resolve()
    if not p.is_dir():
        raise FileNotFoundError(f"harness dir not found: {p}")
    return p


def _digest(root: Path) -> str:
    h = hashlib.sha256()
    for f in sorted(p for p in root.rglob("*") if p.is_file()):
        h.update(f.relative_to(root).as_posix().encode())
        h.update(f.read_bytes())
    return h.hexdigest()[:16]


def _filtered(harness: Path) -> Path:
    """Stage only the files Codex should see in its workspace."""
    other = {"gate.json", "codex_config.toml"}
    tmp = Path(tempfile.mkdtemp(prefix="harness-codex-"))
    shutil.copytree(harness, tmp, dirs_exist_ok=True,
                    ignore=lambda d, names: {n for n in names if n in other} if Path(d) == harness else set())
    return tmp


async def inject_harness(agent, environment, harness: Path) -> None:
    src = _filtered(harness)
    try:
        await environment.upload_dir(src, WORKSPACE)
    finally:
        shutil.rmtree(src, ignore_errors=True)
    if (harness / ".check").is_dir():   # pristine copy for the runner gate (the agent can't weaken it)
        await environment.upload_dir(harness / ".check", "/opt/rtb-check")
    excluded = None
    if (gate_config(harness) or {}).get("visible_exclusions"):
        excluded = visible_exclusions(Path(environment.environment_dir).parent.name)
        with tempfile.TemporaryDirectory(prefix="harness-excl-") as stage:
            (Path(stage) / "visible_exclusions.json").write_text(json.dumps(excluded) + "\n")
            await environment.upload_file(Path(stage) / "visible_exclusions.json", "/opt/rtb-check/visible_exclusions.json")
        await environment.exec(command="chown root:root /opt/rtb-check/visible_exclusions.json && "
                               "chmod 444 /opt/rtb-check/visible_exclusions.json", user="root")
    meta = {"agent": "codex", "harness_dir": str(harness), "harness_name": harness.name, "sha256_16": _digest(harness),
            "files": sorted(p.relative_to(harness).as_posix() for p in harness.rglob("*") if p.is_file())}
    if excluded is not None:
        meta["visible_exclusions"] = excluded
    agent.logs_dir.mkdir(parents=True, exist_ok=True)
    (agent.logs_dir / "harness.json").write_text(json.dumps(meta, indent=1) + "\n")


# ------------------------------------------------------------------ runner gate (v1+)
def gate_config(harness: Path) -> dict | None:
    """harnesses/vN/gate.json -> gate settings (None = no gate)."""
    p = harness / "gate.json"
    if not p.exists():
        return None
    cfg = {"max_rounds": 5, "no_progress_rounds": 2}
    cfg.update(json.loads(p.read_text()))
    return cfg


async def run_check(environment, cfg: dict, rnd: int) -> tuple[str, dict]:
    j = f"/logs/agent/check_r{rnd}.json"
    res = await environment.exec(command=f"cd /app && timeout {int(cfg.get('check_timeout_s', 60))} {cfg['cmd']} --json {j} 2>&1 | head -40; true", user="root")
    text = (res.stdout or "").strip()
    js = await environment.exec(command=f"cat {j} 2>/dev/null", user="root")
    try:
        data = json.loads(js.stdout or "{}")
    except json.JSONDecodeError:
        data = {}
    return text, data


async def gate_loop(agent, environment, cfg: dict, resume, budget_left) -> dict:
    """Run the completion check and resume the same session after an unresolved failure."""
    rounds, best, no_prog, release = 0, None, 0, None
    log = []
    while True:
        text, data = await run_check(environment, cfg, rounds)
        n_fail = sum((data.get("counts") or {}).get(k, 0) for k in data.get("failing", [])) if data else None
        entry = {"round": rounds, "pass": data.get("pass"), "counts": data.get("counts"), "failing": data.get("failing"),
                 "n_fail": n_fail, "check_seconds": data.get("seconds"), "output_lines": len(text.splitlines())}
        if data.get("pass"):
            release = "green"
        elif not data:
            release = "check_error"
        else:
            if best is not None:
                no_prog = no_prog + 1 if n_fail >= best else 0
            best = n_fail if best is None else min(best, n_fail)
            if rounds > 0 and no_prog >= cfg["no_progress_rounds"]:
                release = "no_progress"
            elif rounds >= cfg["max_rounds"]:
                release = "max_rounds"
            elif not budget_left():
                release = "budget"
        entry["release"] = release
        log.append(entry)
        await environment.exec(command=f"echo {shlex.quote(json.dumps(entry))} >> /logs/agent/gate.jsonl", user="root")
        if release:
            break
        rounds += 1
        if cfg.get("compact_feedback_chars"):   # v3: failing ids + first assertion lines, capped
            prompt = compact_feedback(data, int(cfg["compact_feedback_chars"]))
        else:
            prompt = "Completion check failed. Fix the following and run the completion check again.\n" + text
        if await resume(prompt) is False:
            return {"gate_rounds": rounds, "gate_release": "resume_error", "gate_log": log}
    return {"gate_rounds": rounds, "gate_release": release, "gate_log": log}


async def keep_log(environment, path: str, rnd: int) -> None:
    """Harbor's agents `tee` (overwrite) their log on every launch: keep each launch, concatenate at the end."""
    await environment.exec(command=f"[ -f {path} ] && cp {path} {path}.r{rnd}; true", user="root")


async def join_logs(environment, path: str, n: int) -> None:
    parts = " ".join(f"{path}.r{i}" for i in range(n + 1))
    await environment.exec(command=f"cat {parts} > {path}.all 2>/dev/null && mv {path}.all {path}; rm -f {parts}; true",
                           user="root")


class HarnessCodexOptions(CodexOptions):
    harness_dir: str | None = Field(default=None, description="Harness config dir uploaded into /app.")
    time_budget_s: float | None = Field(default=824.0, description="Wall-clock budget for all codex exec calls "
                                        "(Codex has no turn limit; fixed for every version).")


class HarnessCodex(Codex):
    """Harbor's built-in Codex agent + harness injection, a wall-clock budget, secret clean-up checks, and
    write-back of a refreshed auth.json to $CODEX_AUTH_FILE only."""

    options_model = HarnessCodexOptions

    def __init__(self, *args, **kwargs):
        self._harness = _harness_path(kwargs)
        self._budget = float(kwargs.pop("time_budget_s", None) or 824.0)
        self._t0: float | None = None
        self._uploaded_auth_sha: str | None = None
        super().__init__(*args, **kwargs)

    @staticmethod
    def name() -> str:
        return "harness-codex"

    def parse_version(self, stdout: str) -> str:
        """Harbor takes the FIRST output line as the version; in the container `codex --version` can print
        "WARNING: failed to clean up stale arg0 temp dirs ..." first, so the baked 0.171.0 was never recognized and
        install() re-ran nvm/node/npm/codex in every trial (agent setup ~172 s at -n 1, up to 262 s at -n 3).
        Take the `codex-cli X.Y.Z` line wherever it is; fall back to Harbor's parser."""
        import re as _re
        m = _re.search(r"codex-cli\s+(\S+)", stdout or "")
        return m.group(1) if m else super().parse_version(stdout)

    def _remaining(self) -> int:
        if self._t0 is None:
            return int(self._budget)
        return max(1, int(self._budget - (time.monotonic() - self._t0)))

    async def exec_as_agent(self, environment, command, env=None, cwd=None, timeout_sec=None):
        if "codex exec" in command:
            self._uploaded_auth_sha = None
            if self._resolve_auth_json_path():
                uploaded = await environment.exec(command="sha256sum /tmp/codex-secrets/auth.json 2>/dev/null",
                                                  user="root")
                fields = (uploaded.stdout or "").split()
                if fields:
                    self._uploaded_auth_sha = fields[0]
            env = {**(env or {}), "RTB_BUDGET_S": str(self._budget)}
            if self._t0 is None:
                self._t0 = time.monotonic()
            log = (self.environment_logs_dir / self._OUTPUT_FILENAME).as_posix()
            command = (f"timeout -k 10 {self._remaining()} bash -c {shlex.quote('set -o pipefail; ' + command)}; rc=$?; "
                       f"if [ $rc -eq 124 ]; then echo '{{\"type\":\"rtb.time_budget_exhausted\"}}' >> {log}; exit 0; fi; exit \"$rc\"")
        return await super().exec_as_agent(environment, command, env=env, cwd=cwd, timeout_sec=timeout_sec)

    async def exec_as_root(self, environment, command, env=None, cwd=None, timeout_sec=None):
        if command.startswith("rm -rf /tmp/codex-secrets"):
            await self._write_back_refreshed_auth(environment)
        return await super().exec_as_root(environment, command, env=env, cwd=cwd, timeout_sec=timeout_sec)

    async def _write_back_refreshed_auth(self, environment) -> None:
        """If Codex refreshed its tokens in the container, the uploaded refresh token may have rotated: copy the new file
        back to $CODEX_AUTH_FILE (never ~/.codex). Only hashes cross the exec channel; the file goes via download_file."""
        host = self._resolve_auth_json_path()
        info = {"refreshed": False}
        try:
            if host and self._uploaded_auth_sha:
                res = await environment.exec(command="sha256sum /tmp/codex-secrets/auth.json "
                                             "$(readlink -f /installed-agent/codex-home/auth.json) 2>/dev/null | sort -u",
                                             user="root")
                shas = {ln.split()[1]: ln.split()[0] for ln in (res.stdout or "").splitlines() if len(ln.split()) == 2}
                changed = [path for path, sha in shas.items() if sha != self._uploaded_auth_sha]
                if changed:
                    host = Path(host)
                    with tempfile.TemporaryDirectory(prefix=".codex-refresh-", dir=host.parent) as stage:
                        incoming = Path(stage) / "auth.json"
                        await environment.download_file(changed[0], incoming)
                        json.loads(incoming.read_text())
                        with host.with_name(host.name + ".lock").open("a") as lock:
                            fcntl.flock(lock, fcntl.LOCK_EX)
                            if hashlib.sha256(host.read_bytes()).hexdigest() == self._uploaded_auth_sha:
                                incoming.chmod(0o600)
                                os.replace(incoming, host)
                                info = {"refreshed": True}
        except Exception as e:   # never fail the trial over this
            info = {"refreshed": None, "error": type(e).__name__}
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        (self.logs_dir / "auth_refresh.json").write_text(json.dumps(info) + "\n")

    async def _codex_events(self, environment) -> list[dict]:
        """Harness-level events of codex.txt, read inside the container (the host copy arrives after run())."""
        log = (self.environment_logs_dir / self._OUTPUT_FILENAME).as_posix()
        out = []
        try:
            res = await environment.exec(command=f"grep -E '^\\{{\"type\":\"(thread|turn|rtb|error)' {log} 2>/dev/null",
                                         user="root")
            for ln in (res.stdout or "").splitlines():
                try:
                    out.append(json.loads(ln))
                except json.JSONDecodeError:
                    pass
        except Exception:
            pass
        return out

    async def run(self, instruction, environment, context) -> None:
        await inject_harness(self, environment, self._harness)
        exc = None
        try:
            await super().run(instruction, environment, context)
        except Exception as e:   # noqa: BLE001 - recorded, re-raised below
            exc = e
        gate = {"gate_rounds": 0, "gate_release": None}
        cfg = gate_config(self._harness)
        log = (self.environment_logs_dir / self._OUTPUT_FILENAME).as_posix()
        if cfg and exc is None:
            launches = 0

            async def resume(prompt):
                nonlocal launches, exc
                await keep_log(environment, log, launches)
                launches += 1
                self._resume = True
                try:
                    await super(HarnessCodex, self).run(prompt, environment, context)
                except Exception as e:   # noqa: BLE001
                    exc = e
                    return False
                return True

            gate = await gate_loop(self, environment, cfg, resume,
                                   lambda: self._t0 is None or (self._budget - (time.monotonic() - self._t0)) > 30)
            if launches:
                await keep_log(environment, log, launches)
                await join_logs(environment, log, launches)
        # Secrets must be gone before artifacts are collected (Harbor's finally deletes them; enforce + verify).
        res = await environment.exec(
            command=("rm -rf " + " ".join(CODEX_SECRET_PATHS) + "; for p in " + " ".join(CODEX_SECRET_PATHS)
                     + "; do [ -e $p ] && echo LEFT:$p; done; "
                     "grep -rlE 'refresh_token|access_token|(^|[^A-Za-z0-9_-])sk-[A-Za-z0-9_-]{20,}' /app 2>/dev/null "
                     "| head -5 | sed 's/^/HIT:/'; true"),
            user="root")
        leftovers = (res.stdout or "").split()
        ev = await self._codex_events(environment)
        types = [e.get("type") for e in ev]
        state = ("time_cap" if "rtb.time_budget_exhausted" in types else
                 "error" if exc or "turn.completed" not in types or types[-1] in ("turn.failed", "error")
                 else "completed")
        usage = list(final_usage(ev).values())
        info = {"agent": "codex", "end_state": state, "exception": type(exc).__name__ if exc else None,
                "auth_mode": "file" if self._resolve_auth_json_path() else "api_key_env",
                "time_budget_s": self._budget,
                "elapsed_s": round(time.monotonic() - self._t0, 1) if self._t0 else None,
                "exec_calls": sum(1 for t in types if t == "thread.started"),
                "usage": {k: sum(u.get(k) or 0 for u in usage) for k in
                          ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens")},
                "secret_leftovers": leftovers, **{k: v for k, v in gate.items() if k != "gate_log"}}
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        (self.logs_dir / "end_state.json").write_text(json.dumps(info, indent=1) + "\n")
        if leftovers:
            raise RuntimeError(f"codex secrets left in the container: {leftovers}")
        if exc:
            raise exc

