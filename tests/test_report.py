"""eval/report/report.py: run arguments and the paired per-repo comparison (synthetic runs, no result files needed)."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "eval/report"))
import report  # noqa: E402


def run(per_repo_successes):
    return {"attempts": [{"repo": r, "attempt": k, "scheduled": True, "success": k <= n}
                         for r, n in per_repo_successes.items() for k in range(1, 6)]}


class TestSummary(unittest.TestCase):
    def test_parse_runs(self):
        self.assertEqual(report.parse_runs(["v0=runs/v0.a", "v2=runs/v2.b"]),
                         {"v0": Path("runs/v0.a"), "v2": Path("runs/v2.b")})
        with self.assertRaises(SystemExit):
            report.parse_runs(["v9=runs/x"])

    def test_paired(self):
        a = run({f"r{i}": 3 for i in range(18)})
        b = run({**{f"r{i}": 3 for i in range(18)}, "r0": 5, "r1": 4, "r2": 4, "r3": 4, "r4": 4})
        p = report.paired(a, b, 5)
        self.assertEqual((p["up"], p["same"], p["down"]), (5, 13, 0))
        self.assertAlmostEqual(p["delta"], 6 / 90)
        self.assertAlmostEqual(p["sign_p"], 0.0625)   # 5 of 5 changed repos up, two-sided
        self.assertGreater(p["ci"][0], 0)


if __name__ == "__main__":
    unittest.main()
