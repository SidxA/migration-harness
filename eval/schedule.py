"""Save the expected attempts and scoring inputs before Harbor starts."""
import json
import os
import sys
from pathlib import Path

from generate import config


def main():
    run = Path(sys.argv[1])
    frozen = config()
    repos = {}
    for task in sorted((run / "tasks").iterdir()):
        entry = frozen["repos"][task.name]
        repos[task.name] = {
            "excluded": sorted(set().union(*entry["exclude"].values())),
            "seen_during_design": entry["seen_during_design"],
            "manifest": json.loads((task / "tests/manifest.json").read_text()),
        }
    schedule = {"repeats": int(sys.argv[2]), "repos": repos,
                "benchmark_revision": frozen["benchmark_revision"], "variant": "hidden_public",
                "auth_mode": os.environ.get("AUTH_MODE", "file"),
                "model_arg": os.environ.get("MODEL_ARG", "openai/gpt-6-luna"),
                "model": "openai/gpt-6-luna", "codex_version": "0.171.0", "effort": os.environ["EFFORT"],
                "budget_seconds": 824, "concurrency": int(os.environ["CONCURRENCY"])}
    (run / "schedule.json").write_text(json.dumps(schedule, indent=2) + "\n")


if __name__ == "__main__":
    main()
