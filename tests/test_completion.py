"""Completion check of the composed v1/v2: v2 drops self-declared exceptions and honours only the frozen visible
exclusions. The visible suite is faked by a run_tests.sh that writes a fixed JUnit file (no pytest needed).

    python3 -m unittest discover -s tests -p 'test_completion.py' -v
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "harness/common"))
from exclusions import visible_exclusions  # noqa: E402
from feedback import compact_feedback  # noqa: E402

FAILING = "tests/original/test_a.py::test_contradicts_java"
JUNIT = """<?xml version="1.0"?><testsuites><testsuite>
<testcase file="tests/original/test_a.py" classname="tests.original.test_a" name="test_ok"/>
<testcase file="tests/original/test_a.py" classname="tests.original.test_a" name="test_contradicts_java">
<failure message="assert 1 == 2">def test_contradicts_java():
&gt;       assert 1 == 2
E       assert 1 == 2</failure></testcase>
</testsuite></testsuites>
"""
RUN_TESTS = """#!/bin/bash
for a in "$@"; do case $a in --junitxml=*) cp "$(dirname "$0")/junit.xml" "${a#--junitxml=}";; esac; done
exit 1
"""


class CompletionCheck(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.composed = Path(cls.tmp.name) / "composed"
        subprocess.run([sys.executable, str(ROOT / "harness/compose.py"), str(cls.composed)], check=True)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def run_check(self, version, report_extra=None, excluded=None):
        with tempfile.TemporaryDirectory() as d:
            app, java = Path(d) / "app", Path(d) / "java"
            app.mkdir()
            (java / "src").mkdir(parents=True)
            (java / "src/A.java").write_text("class A {}\n")
            (app / "junit.xml").write_text(JUNIT)
            (app / "run_tests.sh").write_text(RUN_TESTS)
            (app / "run_tests.sh").chmod(0o755)
            report = {"modules": [{"module": "a", "status": "implemented", "java_source": "src/A.java", "notes": ""}],
                      "open_issues": [], "deviations": [], **(report_extra or {})}
            (app / "MIGRATION_REPORT.json").write_text(json.dumps(report))
            exclusions = Path(d) / "visible_exclusions.json"
            if excluded is not None:
                exclusions.write_text(json.dumps(excluded))
            out = Path(d) / "check.json"
            env = {**os.environ, "CHECK_APP": str(app), "CHECK_JAVA": str(java), "CHECK_EXCLUSIONS": str(exclusions)}
            subprocess.run([sys.executable, str(self.composed / version / ".check/completion.py"), "--json", str(out)],
                           env=env, capture_output=True, text=True)
            return json.loads(out.read_text())

    DECLARED = {"visible_test_exceptions": [{"test_id": FAILING, "java_source": "src/A.java",
                                             "reason": "the test contradicts the Java behaviour"}]}

    def test_v1_declared_exception_passes(self):   # the old loophole, kept as the contrast
        self.assertTrue(self.run_check("v1", self.DECLARED)["pass"])

    def test_v2_declared_exception_does_not_pass(self):
        data = self.run_check("v2", self.DECLARED)
        self.assertFalse(data["pass"])
        self.assertIn(f"Unresolved visible failure: {FAILING}", data["items"]["visible"])
        self.assertIn("report: unexpected visible_test_exceptions", data["items"]["report"])

    def test_v2_failure_without_exclusion_fails(self):
        data = self.run_check("v2", excluded=[])
        self.assertEqual(data["failing"], ["visible"])

    def test_v2_missing_exclusions_file_fails_closed(self):
        self.assertFalse(self.run_check("v2")["pass"])

    def test_v2_frozen_exclusion_passes(self):
        data = self.run_check("v2", excluded=[FAILING])
        self.assertTrue(data["pass"], data)
        self.assertEqual(data["excluded_visible_failures"], [FAILING])

    def test_v3_details_reach_compact_feedback(self):
        data = self.run_check("v3", excluded=[])
        self.assertFalse(data["pass"])
        self.assertIn("E       assert 1 == 2", data["visible_failure_details"][FAILING])
        text = compact_feedback(data, 2000)
        self.assertIn(f"- {FAILING}\n    assert 1 == 2\n", text)
        self.assertEqual(self.run_check("v3", excluded=[FAILING])["visible_failure_details"], {})

    def test_v3_declared_exception_does_not_pass(self):
        self.assertFalse(self.run_check("v3", self.DECLARED, excluded=[])["pass"])

    def test_v2_schema_has_no_exceptions(self):
        schema = json.loads((self.composed / "v2/.check/report.schema.json").read_text())
        self.assertNotIn("visible_test_exceptions", schema["properties"])
        self.assertNotIn("visible_test_exceptions", (self.composed / "v2/AGENTS.md").read_text())


class VisibleExclusions(unittest.TestCase):
    def test_never_hidden(self):
        repos = json.loads((ROOT / "tasks/repos.json").read_text())["repos"]
        for repo, entry in repos.items():
            ids = visible_exclusions(repo)
            visible = set(entry["metadata"]["target_original_tests"])
            for t in ids:
                self.assertTrue(t.startswith("tests/") and t.split("::")[0] in visible, (repo, t))
                self.assertNotIn("public", t.lower(), (repo, t))

    def test_known_ids(self):
        self.assertEqual(visible_exclusions("pilgr_Paper")[-1], "tests/original/test_data.py::test_put_pojo")
        self.assertIn("tests/original/test_ajpfuzzer.py::test_dummy_to_satisfy_coverage",
                      visible_exclusions("doyensec_ajpfuzzer"))
        self.assertEqual(visible_exclusions("agarciadom_xeger"), [])


if __name__ == "__main__":
    unittest.main()
