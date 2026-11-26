"""Unit tests for eval/classify_failures.py (stdlib unittest; also runs under pytest).

    python3 -m unittest discover -s tests -v

Fixtures are real JUnit entries from earlier runs, reduced to the relevant cases; labels in
fixtures/expected.json are hand-reviewed golden labels.
"""
import json
import subprocess
import sys
import tempfile
import time
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

HERE = Path(__file__).resolve().parent
EVAL = HERE.parent / "eval"   # the classifier copied into every verifier
sys.path.insert(0, str(EVAL))
import classify_failures as cf  # noqa: E402

FIX = HERE / "fixtures"
EXPECTED = json.loads((FIX / "expected.json").read_text())


def entries(xml_path):
    for tc in ET.parse(xml_path).getroot().iter("testcase"):
        bad = [c for c in tc if c.tag in ("failure", "error", "skipped")]
        if bad:
            yield tc, bad[0]


class GoldenLabels(unittest.TestCase):
    def test_fixture_labels(self):
        for fname, spec in EXPECTED.items():
            targets = set(spec.get("targets", []))
            got = {}
            for tc, c in entries(FIX / fname):
                tid = f"{tc.get('classname')}::{tc.get('name')}"
                got[tid] = cf.classify(c.tag, not tc.get("classname"), c.get("message", ""), c.text or "", targets)
            self.assertEqual(set(got), set(spec["expected"]), f"{fname}: fixture ids changed")
            wrong = {k: (got[k], v) for k, v in spec["expected"].items() if got[k] != v}
            self.assertEqual(wrong, {}, f"{fname}: (got, expected)")

    def test_every_category_is_known(self):
        for spec in EXPECTED.values():
            for v in spec["expected"].values():
                self.assertIn(v, cf.CATEGORIES)


class Rules(unittest.TestCase):
    NOMOD = "E   ModuleNotFoundError: No module named 'bmwcarit_hmm'"

    def test_target_vs_unavailable_package(self):
        self.assertEqual(cf.classify("error", True, "collection failure", self.NOMOD, {"bmwcarit_hmm"}),
                         "collection: missing module")
        self.assertEqual(cf.classify("error", True, "collection failure", self.NOMOD, set()),
                         "environment/unavailable_package")
        numpy = "E   ModuleNotFoundError: No module named 'numpy'"
        self.assertEqual(cf.classify("error", True, "", numpy, {"bmwcarit_hmm"}), "environment/unavailable_package")
        crypto = "E   ModuleNotFoundError: No module named 'Crypto.Util.foo'"
        self.assertEqual(cf.classify("error", True, "", crypto, set()), "collection: missing module")

    def test_missing_symbol_and_syntax(self):
        self.assertEqual(cf.classify("error", True, "", "E   ImportError: cannot import name 'Foo' from 'src.x'", set()),
                         "collection: missing symbol (API surface)")
        self.assertEqual(cf.classify("error", True, "", "E     SyntaxError: invalid syntax", set()),
                         "collection: syntax error")

    def test_explanation_lines_are_ignored(self):
        text = "E   assert 50 < 1e-06\nE    +  where 50 = <x.Y object at 0x7f00>.dist"
        self.assertEqual(cf.classify("failure", False, "assert 50 < 1e-06", text, set()), "assertion: value mismatch")

    def test_timeout_bigint_none(self):
        self.assertEqual(cf.classify("failure", False, "Failed: Timeout >60.0s", "E   Failed: Timeout >60.0s", set()),
                         "timeout")
        self.assertEqual(cf.classify("failure", False, "", "E   assert 4021661486 == 3308416167", set()),
                         "byte/int semantics")
        self.assertEqual(cf.classify("failure", False, "", "E   AttributeError: 'NoneType' object has no attribute 'x'",
                                     set()), "None semantics")


class Analyse(unittest.TestCase):
    def test_output_shape_and_order(self):
        out = cf.analyse(FIX / "sanity.xml", set(), top=5)
        self.assertEqual(sum(out["counts"].values()), out["n_failed"])
        self.assertEqual(len(out["top"]), 5)
        for line in out["top"]:
            parts = line.split(" — ")
            self.assertEqual(len(parts), 3, line)
            self.assertIn("::", parts[0])
            self.assertIn(parts[1], cf.CATEGORIES)
        self.assertTrue(out["top"][0].split(" — ")[0].endswith("<collection>"))

    def test_class_based_test_id(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "j.xml"
            p.write_text('<testsuites><testsuite><testcase classname="tests.original.test_x.TestFoo" name="test_a">'
                         '<failure message="assert 1 == 2">E   assert 1 == 2</failure></testcase></testsuite></testsuites>')
            out = cf.analyse(p, set())
            self.assertEqual(out["failures"][0]["id"], "tests/original/test_x.py::TestFoo::test_a")

    def test_missing_junit_uses_stdout(self):
        out = cf.analyse(Path("/nonexistent.xml"), set(), "E   ModuleNotFoundError: No module named 'numpy'\n")
        self.assertEqual(out["counts"], {"environment/unavailable_package": 1})

    def test_runtime_under_one_second(self):
        # 3000 testcases (40x the fixture) through analyse(), and the CLI end to end.
        root = ET.parse(FIX / "sanity.xml").getroot()
        suite = root.find("testsuite")
        for tc in list(suite):
            for _ in range(40):
                suite.append(tc)
        with tempfile.TemporaryDirectory() as d:
            big = Path(d) / "big.xml"
            ET.ElementTree(root).write(big)
            t0 = time.perf_counter()
            cf.analyse(big, set())
            self.assertLess(time.perf_counter() - t0, 1.0)
            t0 = time.perf_counter()
            r = subprocess.run([sys.executable, str(EVAL / "classify_failures.py"), "--junit", str(big)],
                               capture_output=True, text=True, check=True)
            self.assertLess(time.perf_counter() - t0, 1.0)
            self.assertIn('"counts"', r.stdout)


if __name__ == "__main__":
    unittest.main()
