"""eval/collect.py withholds results when credentials leak into a run directory (auth.json tokens or API keys)."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "eval"))
import collect  # noqa: E402

# Fake keys assembled at runtime, so this file itself holds no key-shaped literal.
OPENROUTER = "sk-" + "or-v1-" + "0123456789abcdef" * 4
OPENAI = "sk-" + "proj-" + "AbCdEf0123456789_-xyz" * 2
BENIGN = ["task-management-system-module-abcdefgh", "disk-0123456789abcdefghijkl", "risk_sk-short",
          "the ask-for-help-section-of-the-readme-file"]


class SecretScan(unittest.TestCase):
    def test_patterns(self):
        for key in (OPENROUTER, OPENAI, '"refresh_token": "x"', "eyJ" + "a" * 30 + ".b"):
            self.assertTrue(collect.JOB_SECRET.search(f"OPENROUTER_API_KEY={key}"), key)
        for text in BENIGN:
            self.assertIsNone(collect.JOB_SECRET.search(text), text)

    def run_dir(self, where: str, text: str) -> Path:
        run = Path(tempfile.mkdtemp())
        (run / "jobs/baseline/t1").mkdir(parents=True)
        (run / "logs").mkdir()
        (run / "schedule.json").write_text(json.dumps({"repeats": 1, "repos": {}}))
        target = run / where
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
        return run

    def test_each_location_withholds_results(self):
        for where in ("jobs/baseline/t1/config.json", "jobs/baseline/t1/result.json", "logs/harbor.log",
                      "input-sha256.txt", "auth-mode.txt"):
            for key in (OPENROUTER, OPENAI):
                run = self.run_dir(where, json.dumps({"env": {"OPENROUTER_API_KEY": key}}))
                p = subprocess.run([sys.executable, str(ROOT / "eval/collect.py"), str(run)],
                                   capture_output=True, text=True)
                self.assertNotEqual(p.returncode, 0, where)
                self.assertIn("Credential markers found", p.stdout + p.stderr, where)
                self.assertFalse((run / "results.json").exists(), where)

    def test_benign_text_is_not_flagged(self):
        run = self.run_dir("logs/harbor.log", "\n".join(BENIGN))
        self.assertEqual(collect.scan_job_secrets(run / "logs") + collect.scan_run_files(run), [])


if __name__ == "__main__":
    unittest.main()
