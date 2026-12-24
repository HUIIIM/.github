"""Tests for standards/check_messaging_dns.py with stubbed DNS (no network).

    python3 -m unittest standards/test_messaging_dns.py
"""
import sys
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_messaging_dns as dns

GOOD = {
    "example.com": ["v=spf1 include:_spf.example.net -all"],
    "_dmarc.example.com": ["v=DMARC1; p=reject; rua=mailto:d@example.com"],
    "_mta-sts.example.com": ["v=STSv1; id=1"],
    "_smtp._tls.example.com": ["v=TLSRPTv1; rua=mailto:t@example.com"],
}


def run(records, selector=None, caa=("0 issue \"letsencrypt.org\"",),
        policy=("version: STSv1\nmode: enforce\n", "")):
    def txt(name):
        return list(records.get(name, []))

    def resolve(name, rtype):
        return list(caa) if rtype == "CAA" else txt(name)

    with mock.patch.object(dns, "resolve_txt", txt), mock.patch.object(dns, "_resolve", resolve), \
            mock.patch.object(dns, "https_get", lambda url: policy):
        return dns.check("example.com", selector)


class UnevaluatedMustFails(unittest.TestCase):
    def status(self, rep, rule):
        return next(st for r, _lvl, st, _d in rep.rows if r == rule)

    def test_missing_selector_is_unmet_and_fails(self):
        rep = run(GOOD)
        self.assertEqual(self.status(rep, "AUTH-2 DKIM"), "UNMET")
        self.assertTrue(rep.fail)

    def test_dmarc_quarantine_is_unmet_and_fails(self):
        recs = dict(GOOD, **{"_dmarc.example.com": ["v=DMARC1; p=quarantine; rua=mailto:d@example.com"]})
        rep = run(recs)
        self.assertEqual(self.status(rep, "AUTH-3 DMARC"), "UNMET")
        self.assertTrue(rep.fail)

    def test_should_without_evidence_is_only_a_warning(self):
        rep = dns.Report()
        rep.add("AUTH-6 BIMI", "SHOULD", None, "none")
        self.assertEqual(rep.rows[0][2], "WARN")
        self.assertFalse(rep.fail)


class MtaStsEvidence(unittest.TestCase):
    def row(self, policy):
        rep = run(GOOD, policy=policy)
        return next((st, d) for r, _lvl, st, d in rep.rows if r == "AUTH-4 MTA-STS")

    def test_enforce_passes(self):
        self.assertEqual(self.row(("version: STSv1\nmode: enforce\n", "")), ("PASS", "mode=enforce"))

    def test_testing_mode_fails_and_names_the_mode(self):
        st, detail = self.row(("version: STSv1\nmode: testing\n", ""))
        self.assertEqual(st, "FAIL")
        self.assertIn("mode=testing", detail)

    def test_unreachable_policy_fails_and_names_the_error(self):
        st, detail = self.row(("", "HTTP 403"))
        self.assertEqual(st, "FAIL")
        self.assertIn("HTTP 403", detail)

    def test_policy_without_mode_is_not_called_unreachable(self):
        st, detail = self.row(("version: STSv1\n", ""))
        self.assertEqual(st, "FAIL")
        self.assertNotIn("取不到", detail)


class HttpsGet(unittest.TestCase):
    def test_sends_the_assessor_user_agent_and_reports_http_errors(self):
        seen = []

        def refuse(req, timeout):
            seen.append(req.get_header("User-agent"))
            raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", None, None)

        with mock.patch.object(dns.urllib.request, "urlopen", refuse):
            self.assertEqual(dns.https_get("https://mta-sts.example.com/x"), ("", "HTTP 403"))
        self.assertEqual(seen, [dns.USER_AGENT])


if __name__ == "__main__":
    unittest.main()
