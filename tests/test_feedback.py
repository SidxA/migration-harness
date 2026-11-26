"""v3 compact gate feedback: every failing id, first assertion lines, ~2,000-character cap; timeouts survive the cap.

    python3 -m unittest discover -s tests -p 'test_feedback.py' -v
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "harness/common"))
from feedback import HEAD, compact_feedback  # noqa: E402

TRACE = "def test_x():\n>       assert f(1) == 2\nE       assert 3 == 2\nE        +  where 3 = f(1)\nE       more\nE       hidden\n"


def check(n, detail=TRACE, other=()):
    ids = [f"tests/original/test_m{i:03d}.py::TestCase::test_case_number_{i}" for i in range(n)]
    visible = [f"Unresolved visible failure: {t}" for t in ids]
    return ids, {"pass": False, "failing": ["report", "visible"] if other else ["visible"],
                 "items": {"syntax": [], "report": list(other), "visible": visible},
                 "visible_failure_details": {t: detail for t in ids}}


class CompactFeedback(unittest.TestCase):
    def test_cap_holds_and_all_ids_present(self):
        for n in (1, 3, 10, 25):
            ids, data = check(n, detail=TRACE * 50, other=["report: missing deviations"])
            text = compact_feedback(data, 2000)
            self.assertLessEqual(len(text), 2000, n)
            self.assertTrue(text.startswith(HEAD))
            self.assertIn("report: missing deviations", text)
            for t in ids:
                self.assertIn(f"- {t}\n", text)

    def test_first_assertion_lines(self):
        _, data = check(2)
        text = compact_feedback(data, 2000)
        self.assertIn("    assert 3 == 2\n", text)
        self.assertIn("    +  where 3 = f(1)\n", text)
        self.assertNotIn("hidden", text)          # only the first 3 lines
        self.assertNotIn("def test_x", text)

    def test_ids_kept_beyond_cap(self):   # too many failures for the cap: ids stay complete, details are dropped
        ids, data = check(60)
        text = compact_feedback(data, 2000)
        self.assertTrue(all(f"- {t}\n" in text for t in ids))
        self.assertNotIn("assert 3 == 2", text)

    def test_message_fallback(self):
        _, data = check(1, detail="AssertionError: expected 'a'\n")
        self.assertIn("    AssertionError: expected 'a'\n", compact_feedback(data, 2000))

    def test_timeout_item_survives_line_cap(self):
        cmd = "['/app/run_tests.sh', " + ", ".join(f"'tests/original/test_module_{i}.py'" for i in range(20)) + "]"
        item = f"Visible test run did not produce usable JUnit: Command '{cmd}' timed out after 45 seconds"
        self.assertGreater(len(item), 300)
        _, data = check(0, other=[item])
        data["failing"], data["items"]["visible"], data["items"]["report"] = ["visible"], [item], []
        text = compact_feedback(data, 2000)
        self.assertIn("timed out after 45 seconds\n", text)
        self.assertIn("Visible test run did not produce usable JUnit", text)
        self.assertTrue(all(len(line) <= 300 for line in text.splitlines()))

    def test_timeout_assertion_line_survives_line_cap(self):
        line = "E       Failed: " + "x" * 400 + " Timeout >30.0s: timed out after 30 seconds"
        _, data = check(1, detail=line + "\n")
        self.assertIn("timed out after 30 seconds\n", compact_feedback(data, 2000))


if __name__ == "__main__":
    unittest.main()
