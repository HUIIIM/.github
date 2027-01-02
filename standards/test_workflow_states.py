"""What GitHub runs, not what the files say: disabled workflows and CodeQL default setup.

    python3 -m unittest standards/test_workflow_states.py
"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import audit
import bootstrap
import workflow_states

NAME = "echowatch"
SHA = "3d3c42e5aac5ba805825da76410c181273ba90b1"
SECURITY_WF = f"""name: security
on: pull_request
permissions:
  contents: read
jobs:
  all:
    runs-on: ubuntu-latest
    timeout-minutes: 5
    steps:
      - uses: trufflesecurity/trufflehog@{SHA}
      - uses: github/codeql-action/init@{SHA}
      - uses: actions/dependency-review-action@{SHA}
      - run: pytest
"""
PATH = ".github/workflows/security.yml"


class DisabledWorkflowsAndDefaultSetup(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(audit.WORKFLOW_STATES.clear)
        self.root = Path(self.tmp.name) / NAME

    def write(self, files):
        for rel, text in files.items():
            p = self.root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf-8")

    def state(self, disabled=(), active=False, languages=None):
        audit.WORKFLOW_STATES[NAME] = {
            "disabled": list(disabled), "codeql_default": {"active": active, "languages": languages}}

    def check(self, cid):
        row = audit.audit(self.root, audit.REGISTRY[NAME])
        return next((c["ok"], c["evidence"]) for c in row["checks"] if c["id"] == cid)

    def test_a_disabled_workflow_earns_nothing(self):
        self.write({PATH: SECURITY_WF, "a.py": "x = 1\n"})
        for cid in ("SEC-1", "SEC-3", "SEC-4", "QA-1"):
            self.assertTrue(self.check(cid)[0], cid)
        self.state(disabled=[PATH])
        for cid in ("SEC-1", "SEC-3", "SEC-4", "QA-1"):
            self.assertFalse(self.check(cid)[0], cid)
        self.assertIn("security.yml", self.check("SEC-1")[1])

    def test_a_disabled_workflow_is_still_held_to_how_it_is_written(self):
        self.write({PATH: SECURITY_WF.replace("    timeout-minutes: 5\n", "").replace(SHA, "v1")})
        self.state(disabled=[PATH])
        self.assertFalse(self.check("SEC-8")[0])
        self.assertFalse(self.check("SEC-11")[0])

    def test_default_setup_counts_when_it_scans_the_source(self):
        self.write({"a.py": "x = 1\n"})
        self.assertFalse(self.check("SEC-3")[0])
        self.state(active=True, languages=["actions", "python"])
        self.assertTrue(self.check("SEC-3")[0])

    def test_default_setup_that_misses_the_source_fails(self):
        self.write({"a.js": "1\n"})
        for languages in (["actions"], ["actions", "python"], [], None):
            self.state(active=True, languages=languages)
            self.assertFalse(self.check("SEC-3")[0], languages)
        self.state(active=False, languages=["javascript-typescript"])
        self.assertFalse(self.check("SEC-3")[0])

    def test_unreadable_state_judges_the_files(self):
        self.write({PATH: SECURITY_WF})
        audit.WORKFLOW_STATES[NAME] = None
        self.assertTrue(self.check("SEC-1")[0])
        self.assertTrue(self.check("SEC-3")[0])

    def test_bootstrap_adds_no_codeql_workflow_next_to_default_setup(self):
        self.write({"a.py": "x = 1\n"})
        wanted = self.root / ".github/workflows/codeql.yml"
        self.assertIn(wanted, [p for p, _, _ in bootstrap.plan(self.root)])
        on = {NAME: {"codeql_default": {"active": True}}}
        self.assertNotIn(wanted, [p for p, _, _ in bootstrap.plan(self.root, on)])
        self.assertIn(wanted, [p for p, _, _ in bootstrap.plan(self.root, {NAME: None})])


class Collector(unittest.TestCase):
    FLOWS = {"workflows": [  # noqa: RUF012
        {"id": 1, "path": PATH, "state": "disabled_manually"},
        {"id": 2, "path": ".github/workflows/ci.yml", "state": "active"},
        {"id": 3, "path": workflow_states.DEFAULT_SETUP, "state": "active"}]}

    def fake(self, **override):
        replies = {
            "r/actions/workflows?per_page=100": self.FLOWS, "r": {"default_branch": "主要"},
            "r/actions/workflows/3/runs?branch=%E4%B8%BB%E8%A6%81&status=success&per_page=1": {"workflow_runs": [{"id": 9}]},
            "r/actions/runs/9/jobs?per_page=100": {"jobs": [
                {"name": "Analyze (python)", "conclusion": "success"},
                {"name": "Analyze (java-kotlin)", "conclusion": "failure"},
                {"name": "Adjust Configuration", "conclusion": "success"}]}}
        replies.update(override)
        return replies.get

    def test_reports_disabled_files_and_languages_that_succeeded(self):
        self.assertEqual(workflow_states.state_of("r", self.fake()), {
            "disabled": [PATH], "codeql_default": {"active": True, "languages": ["python"]}})

    def test_unreadable_is_none_never_empty(self):
        self.assertIsNone(workflow_states.state_of("r", lambda _: None))
        got = workflow_states.state_of("r", self.fake(r=None))
        self.assertIsNone(got["codeql_default"]["languages"])


if __name__ == "__main__":
    unittest.main()
