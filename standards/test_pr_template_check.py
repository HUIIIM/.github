"""Tests for standards/pr_template_check.py. No network.

    python3 -m unittest standards/test_pr_template_check.py
"""
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import pr_template_check as c

TEMPLATE = Path(__file__).resolve().parent.parent / ".github" / "PULL_REQUEST_TEMPLATE.md"
FILLED = "## What changed\nx\n\n## 文档影响（必填）\n无文档影响：只改测试\n\n## 结构结论\n不适用\n\n## 证据指针（必填）\nrun 123\n"
ALL = list(c.REQUIRED)


class Missing(unittest.TestCase):
    def test_filled_passes(self):
        self.assertEqual(c.missing(FILLED), [])
        self.assertEqual(c.missing(FILLED.replace("\n", "\r\n")), [])

    def test_no_description(self):
        self.assertEqual(c.missing(None), ALL)
        self.assertEqual(c.missing(""), ALL)

    def test_untouched_template_fails_on_every_section(self):
        body = TEMPLATE.read_text(encoding="utf-8")
        self.assertEqual(c.missing(body), ALL)
        self.assertEqual(c.missing(body.replace("\n", "\r\n")), ALL)
        self.assertEqual(sorted(c.sections(body)), sorted(ALL))  # the headings themselves are there

    def test_one_empty_section(self):
        self.assertEqual(c.missing(FILLED.replace("不适用", "")), ["结构结论"])

    def test_punctuation_or_comment_is_not_content(self):
        for text in (".", "---", "- [ ]", "<!-- run 123 -->", "<!-- never closed"):
            self.assertEqual(c.missing(FILLED.replace("run 123", text)), ["证据指针"], text)

    def test_headings_inside_a_code_block_do_not_count(self):
        self.assertEqual(c.missing("```\n" + FILLED + "```\n"), ALL)
        self.assertEqual(c.missing("````\n```\n" + FILLED + "````\n"), ALL)

    def test_evidence_in_a_code_block_counts(self):
        self.assertEqual(c.missing(FILLED.replace("run 123", "```\n# comment\nOK (3 tests)\n```")), [])

    def test_heading_level_is_free_and_subheadings_stay_inside(self):
        self.assertEqual(c.missing(FILLED.replace("## ", "### ")), [])
        self.assertEqual(c.missing(FILLED.replace("run 123", "### CI\nrun 123")), [])
        self.assertEqual(c.missing(FILLED.replace("run 123", "### CI")), ["证据指针"])

    def test_text_of_the_next_section_does_not_leak(self):
        self.assertEqual(c.missing(FILLED.replace("run 123", "## Notes\nrun 123")), ["证据指针"])


class Main(unittest.TestCase):
    def run_main(self, body="", kind="User", created="2027-02-01T00:00:00Z"):
        event = {"pull_request": {"body": body, "created_at": created, "user": {"login": "x", "type": kind}}}
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "event.json"
            path.write_text(json.dumps(event), encoding="utf-8")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = c.main(path)
        return code, out.getvalue()

    def test_exit_codes(self):
        self.assertEqual(self.run_main(FILLED)[0], 0)
        code, out = self.run_main("nothing")
        self.assertEqual(code, 1)
        for name in ALL:
            self.assertIn(name, out)

    def test_bots_and_older_pull_requests_are_exempt(self):
        self.assertEqual(self.run_main(kind="Bot")[0], 0)
        self.assertEqual(self.run_main(created="2026-12-31T23:59:59Z")[0], 0)
        self.assertEqual(self.run_main(created=c.ENFORCED_SINCE)[0], 1)


if __name__ == "__main__":
    unittest.main()
