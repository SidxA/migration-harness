"""eval/collect.py summary: uncached input tokens per success and gate releases at the round/budget limit."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "eval"))
import collect  # noqa: E402


def row(attempt, success, uncached, release):
    return {"repo": "r", "attempt": attempt, "success": success, "uncached_input_tokens": uncached,
            "gate_release": release, "gate_rounds": 0, "claims_done": success,
            "false_done_visible": False, "false_done_hidden": False, "first_stop_false_done_visible": None,
            "correctness": 1.0, "visible_correctness": 1.0, "status": "verified", "agent_seconds": 1,
            "cached_input_tokens": 0, "input_tokens": uncached, "output_tokens": 0}


class Summary(unittest.TestCase):
    def summary(self, rows):
        return collect.summarize(rows, ["r"], len(rows), {"r": {"hidden": 0, "visible": 0}}, {"r": True})

    def test_new_metrics(self):
        s = self.summary([row(1, True, 100, "green"), row(2, False, 300, "max_rounds"),
                          row(3, True, None, "budget"), row(4, False, 50, "no_progress")])
        self.assertEqual(s["cost"]["uncached_input_tokens_per_success"], 225)   # (100 + 300 + 50) / 2
        self.assertEqual(s["gate_limit_releases"], 2)

    def test_no_success_no_gate(self):
        s = self.summary([row(1, False, 100, None)])
        self.assertIsNone(s["cost"]["uncached_input_tokens_per_success"])
        self.assertEqual(s["gate_limit_releases"], 0)


if __name__ == "__main__":
    unittest.main()
