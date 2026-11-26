"""harness/compose.py builds v0, v1 (v0 + completion check and gate), v2 (v1 without self-declared exceptions) and v3
(v2 + self-check checklist in the prompt + compact gate feedback)."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class TestCompose(unittest.TestCase):
    def test_v0_v1(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "composed"
            p = subprocess.run([sys.executable, str(ROOT / "harness/compose.py"), str(output)],
                               capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertEqual(sorted(d.name for d in output.iterdir()), ["v0", "v1", "v2", "v3"])
            self.assertTrue((output / "v0/AGENTS.md").is_file())
            self.assertFalse((output / "v0/.check").exists())
            self.assertFalse((output / "v0/gate.json").exists())
            self.assertTrue((output / "v1/.check/completion.py").is_file())
            self.assertTrue((output / "v1/gate.json").is_file())
            v0 = (output / "v0/AGENTS.md").read_text()
            self.assertTrue((output / "v1/AGENTS.md").read_text().startswith(v0))
            self.assertTrue((output / "v2/AGENTS.md").read_text().startswith(v0))
            for same in (".check/check.py", "codex_config.toml"):
                self.assertEqual((output / "v1" / same).read_bytes(), (output / "v2" / same).read_bytes())
            self.assertIn('"visible_exclusions": true', (output / "v2/gate.json").read_text())
            self.assertNotIn("visible_exclusions", (output / "v1/gate.json").read_text())
            # v3 = v2 + the checklist (inserted before the completion-check line) + the feedback setting
            for same in (".check/check.py", ".check/report.schema.json", "codex_config.toml"):
                self.assertEqual((output / "v2" / same).read_bytes(), (output / "v3" / same).read_bytes())
            v2, v3 = (output / "v2/AGENTS.md").read_text(), (output / "v3/AGENTS.md").read_text()
            marker = "- Run `python3 /app/.check/completion.py` before finishing."
            head, tail = v2.split(marker)
            self.assertTrue(v3.startswith(head) and v3.endswith(marker + tail))
            inserted = v3[len(head):-len(marker + tail)]
            self.assertTrue(inserted.startswith("\nBefore you finish, compare your Python code with the Java source"))
            self.assertTrue(inserted.endswith("Fix every gap you find, then run the completion check.\n\n"))
            g2 = json.loads((output / "v2/gate.json").read_text())
            self.assertEqual(json.loads((output / "v3/gate.json").read_text()), {**g2, "compact_feedback_chars": 2000})


if __name__ == "__main__":
    unittest.main()
