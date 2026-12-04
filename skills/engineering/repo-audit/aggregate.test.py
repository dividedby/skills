"""Self-tests for aggregate.py, the repo-audit aggregator.

Standard library only. The aggregator is pure, so every case is results in and
a run record out.

Run: python3 -B skills/engineering/repo-audit/aggregate.test.py
"""

from __future__ import annotations

import copy
import importlib.util
import sys
import unittest
from collections.abc import Sequence
from importlib.machinery import SourceFileLoader
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import aggregate as ag
import selector_parser as sp

REPO = HERE.parents[2]


def finding(
    fid: str,
    domain: str,
    evidence: Sequence[tuple[str, str]],
    severity: str = "med",
    area: str = "code-quality",
    also: list[str] | None = None,
) -> dict:
    return {
        "id": fid,
        "key": f"{area}:{fid}:src/app.py",
        "domain": domain,
        "check_id": fid,
        "severity": severity,
        "claim": f"claim {fid}",
        "evidence": [{"type": t, "ref": r} for t, r in evidence],
        "also_reported_by": list(also or []),
    }


def done(domain: str, *findings: dict) -> ag.DomainResult:
    return ag.DomainResult(domain, ag.OUTCOME_COMPLETE, tuple(findings))


def unavailable(domain: str) -> ag.DomainResult:
    return ag.DomainResult(domain, ag.OUTCOME_UNAVAILABLE)


class StatusValues(unittest.TestCase):
    def test_values_match_shared_status_module(self):
        path = REPO / "shared" / "audit" / "status.py"
        spec = importlib.util.spec_from_file_location("audit_status", path)
        assert spec is not None and isinstance(spec.loader, SourceFileLoader)
        status = importlib.util.module_from_spec(spec)
        sys.modules["audit_status"] = status
        spec.loader.exec_module(status)
        self.assertEqual(ag.NOT_ASSESSED, status.NOT_ASSESSED)
        self.assertIn(ag.NOT_ASSESSED, status.CHECK_STATUSES)
        self.assertIn(ag.COMPLETE, status.RUN_STATES)
        self.assertIn(ag.PARTIAL, status.RUN_STATES)

    def test_uses_the_selector_parsers_domains(self):
        self.assertIs(ag.DOMAINS, sp.DOMAINS)


class RunState(unittest.TestCase):
    def test_all_selected_complete_is_complete(self):
        out = ag.aggregate(("ux", "perf"), [done("ux"), done("perf")])
        self.assertEqual(out.run_state, "complete")
        self.assertEqual(out.coverage, [])

    def test_unselected_domains_are_not_reported_or_counted(self):
        out = ag.aggregate(
            ("ux",),
            [
                done("ux"),
                unavailable("perf"),
                done("data", finding("d1", "data", [("file", "a:1")])),
            ],
        )
        self.assertEqual(out.run_state, "complete")
        self.assertEqual(out.coverage, [])
        self.assertEqual(out.findings, [])

    def test_nothing_selected_is_complete_and_empty(self):
        out = ag.aggregate((), [])
        self.assertEqual(
            (out.run_state, out.findings, out.coverage), ("complete", [], [])
        )


class MissingModule(unittest.TestCase):
    def test_unavailable_module_is_not_assessed_and_run_partial(self):
        out = ag.aggregate(
            ("ux", "perf"),
            [
                done("ux", finding("f1", "ux", [("file", "a.css:3")])),
                unavailable("perf"),
            ],
        )
        self.assertEqual(out.run_state, "partial")
        self.assertEqual(
            out.coverage,
            [ag.CoverageRow("perf", None, "not-assessed", "module unavailable")],
        )
        self.assertEqual([f["id"] for f in out.findings], ["f1"])

    def test_selected_domain_with_no_result_is_reported_not_skipped(self):
        out = ag.aggregate(("arch",), [])
        self.assertEqual(out.run_state, "partial")
        self.assertEqual(out.coverage[0].not_assessed_reason, "module unavailable")

    def test_unavailable_module_never_carries_a_verdict(self):
        bad = ag.DomainResult(
            "perf", ag.OUTCOME_UNAVAILABLE, (finding("p1", "perf", [("file", "a:1")]),)
        )
        with self.assertRaises(ValueError):
            ag.aggregate(("perf",), [bad])


class Timeout(unittest.TestCase):
    def test_timeout_keeps_partial_output_and_marks_the_rest(self):
        timed_out = ag.DomainResult(
            "security",
            ag.OUTCOME_TIMEOUT,
            (finding("s1", "security", [("file", "auth.py:9")], "high"),),
            unreported=("secrets", "advisories"),
        )
        out = ag.aggregate(("security", "ux"), [timed_out, done("ux")])
        self.assertEqual(out.run_state, "partial")
        self.assertEqual([f["id"] for f in out.findings], ["s1"])
        self.assertEqual(
            out.coverage,
            [
                ag.CoverageRow("security", "secrets", "not-assessed", "timeout"),
                ag.CoverageRow("security", "advisories", "not-assessed", "timeout"),
            ],
        )

    def test_timeout_with_no_findings_still_marks_unreported_checks(self):
        timed_out = ag.DomainResult(
            "perf", ag.OUTCOME_TIMEOUT, unreported=("lcp", "inp")
        )
        out = ag.aggregate(("perf",), [timed_out])
        self.assertEqual(out.run_state, "partial")
        self.assertEqual(out.findings, [])
        self.assertEqual(
            out.coverage,
            [
                ag.CoverageRow("perf", "lcp", "not-assessed", "timeout"),
                ag.CoverageRow("perf", "inp", "not-assessed", "timeout"),
            ],
        )

    def test_timeout_with_nothing_listed_still_shows_in_coverage(self):
        out = ag.aggregate(("perf",), [ag.DomainResult("perf", ag.OUTCOME_TIMEOUT)])
        self.assertEqual(out.run_state, "partial")
        self.assertEqual(
            out.coverage, [ag.CoverageRow("perf", None, "not-assessed", "timeout")]
        )


class Dedupe(unittest.TestCase):
    SHARED = (("file", "cli.py:12"),)

    def run_pair(self, a: dict, b: dict, owners=None) -> ag.Aggregate:
        return ag.aggregate(
            (a["domain"], b["domain"]),
            [done(a["domain"], a), done(b["domain"], b)],
            owners,
        )

    def test_same_evidence_across_domains_is_one_finding(self):
        a = finding("h1", "hygiene", self.SHARED, "low")
        b = finding("t1", "tests", self.SHARED, "high")
        out = self.run_pair(a, b)
        self.assertEqual(len(out.findings), 1)
        kept = out.findings[0]
        self.assertEqual(kept["id"], "h1")  # first in selection order, no owner given
        self.assertEqual(kept["also_reported_by"], ["tests"])
        self.assertEqual(kept["severity"], "high")  # highest survives
        self.assertEqual(out.merges, [ag.Merge("h1", ("t1",), ("tests",))])

    def test_owner_of_the_area_is_kept(self):
        a = finding("h1", "hygiene", self.SHARED, "high")
        b = finding("t1", "tests", self.SHARED, "low", area="tests")
        out = self.run_pair(a, b, owners={"tests": "tests", "code-quality": "arch"})
        self.assertEqual(
            [(f["id"], f["domain"], f["also_reported_by"]) for f in out.findings],
            [("t1", "tests", ["hygiene"])],
        )
        self.assertEqual(out.findings[0]["severity"], "high")

    def test_three_domains_merge_and_keep_earlier_reporters(self):
        a = finding("a1", "arch", self.SHARED, also=["ux"])
        b = finding("h1", "hygiene", self.SHARED)
        c = finding("t1", "tests", self.SHARED)
        out = ag.aggregate(
            ("arch", "hygiene", "tests"),
            [done("arch", a), done("hygiene", b), done("tests", c)],
        )
        self.assertEqual(len(out.findings), 1)
        self.assertEqual(
            out.findings[0]["also_reported_by"], ["ux", "hygiene", "tests"]
        )

    def test_not_duplicates(self):
        cases = [
            ("different evidence", self.SHARED, [("file", "cli.py:13")]),
            ("partial overlap", [*self.SHARED, ("file", "README.md:40")], self.SHARED),
            ("same ref, other type", [("file", "x")], [("command", "x")]),
            ("no evidence", [], []),
        ]
        for name, ev_a, ev_b in cases:
            with self.subTest(name):
                out = self.run_pair(
                    finding("h1", "hygiene", ev_a), finding("t1", "tests", ev_b)
                )
                self.assertEqual([f["id"] for f in out.findings], ["h1", "t1"])
                self.assertEqual(out.merges, [])

    def test_same_domain_findings_are_not_merged(self):
        a = finding("h1", "hygiene", self.SHARED)
        b = finding("h2", "hygiene", self.SHARED)
        out = ag.aggregate(("hygiene",), [done("hygiene", a, b)])
        self.assertEqual(len(out.findings), 2)

    def test_same_domain_finding_in_a_cross_domain_group_is_not_lost(self):
        h1 = finding("h1", "hygiene", self.SHARED, "med")
        h2 = finding("h2", "hygiene", self.SHARED, "blocker")
        t1 = finding("t1", "tests", self.SHARED, "low")
        out = ag.aggregate(
            ("hygiene", "tests"), [done("hygiene", h1, h2), done("tests", t1)]
        )
        self.assertEqual([f["id"] for f in out.findings], ["h1", "h2"])
        kept, other = out.findings
        self.assertEqual(
            (kept["severity"], kept["also_reported_by"]), ("med", ["tests"])
        )
        self.assertEqual(
            (other["severity"], other["also_reported_by"]), ("blocker", [])
        )
        self.assertEqual(out.merges, [ag.Merge("h1", ("t1",), ("tests",))])

    def test_each_other_domain_folds_at_most_one_finding(self):
        h1 = finding("h1", "hygiene", self.SHARED, "med")
        t1 = finding("t1", "tests", self.SHARED, "high")
        t2 = finding("t2", "tests", self.SHARED, "blocker")
        out = ag.aggregate(
            ("hygiene", "tests"), [done("hygiene", h1), done("tests", t1, t2)]
        )
        self.assertEqual([f["id"] for f in out.findings], ["h1", "t2"])
        kept, other = out.findings
        self.assertEqual(
            (kept["severity"], kept["also_reported_by"]), ("high", ["tests"])
        )
        self.assertEqual(other, t2)
        self.assertEqual(out.merges, [ag.Merge("h1", ("t1",), ("tests",))])

    def test_no_finding_is_lost_without_a_merge_record(self):
        s = self.SHARED
        scenarios = {
            "pair": [finding("h1", "hygiene", s), finding("t1", "tests", s)],
            "two in each domain": [
                finding("h1", "hygiene", s),
                finding("h2", "hygiene", s),
                finding("t1", "tests", s),
                finding("t2", "tests", s),
            ],
            "three domains, two in one": [
                finding("a1", "arch", s),
                finding("t1", "tests", s),
                finding("t2", "tests", s),
                finding("h1", "hygiene", s),
            ],
            "partial overlap": [
                finding("h1", "hygiene", [*s, ("file", "b:2")]),
                finding("t1", "tests", s),
            ],
        }
        for name, findings in scenarios.items():
            with self.subTest(name):
                domains = tuple(dict.fromkeys(f["domain"] for f in findings))
                out = ag.aggregate(
                    domains,
                    [
                        done(d, *(f for f in findings if f["domain"] == d))
                        for d in domains
                    ],
                )
                kept = [f["id"] for f in out.findings]
                folded = [i for m in out.merges for i in m.merged]
                self.assertEqual(
                    sorted(kept + folded), sorted(f["id"] for f in findings)
                )
                self.assertFalse(set(kept) & set(folded))

    def test_merge_does_not_mutate_inputs(self):
        a = finding("h1", "hygiene", self.SHARED, "low")
        b = finding("t1", "tests", self.SHARED, "high")
        before = copy.deepcopy((a, b))
        self.run_pair(a, b)
        self.assertEqual((a, b), before)

    def test_merged_finding_keeps_the_finding_shape(self):
        a = finding("h1", "hygiene", self.SHARED, "low")
        b = finding("t1", "tests", self.SHARED, "high")
        kept = self.run_pair(a, b).findings[0]
        self.assertEqual(set(kept), set(a))
        self.assertIn(kept["severity"], ag.SEVERITIES)

    def test_dedupe_applies_to_a_timed_out_domains_findings(self):
        a = finding("h1", "hygiene", self.SHARED)
        b = finding("t1", "tests", self.SHARED)
        out = ag.aggregate(
            ("hygiene", "tests"),
            [
                done("hygiene", a),
                ag.DomainResult("tests", ag.OUTCOME_TIMEOUT, (b,), ("mutation",)),
            ],
        )
        self.assertEqual(out.run_state, "partial")
        self.assertEqual(out.findings[0]["also_reported_by"], ["tests"])


class BadInput(unittest.TestCase):
    def test_rejected(self):
        cases = [
            ("unknown selected domain", lambda: ag.aggregate(("nope",), [])),
            (
                "unknown outcome",
                lambda: ag.aggregate(("ux",), [ag.DomainResult("ux", "crashed")]),
            ),
            (
                "duplicate result",
                lambda: ag.aggregate(("ux",), [done("ux"), done("ux")]),
            ),
            (
                "finding in another domain",
                lambda: ag.aggregate(
                    ("ux",), [done("ux", finding("f", "perf", [("file", "a:1")]))]
                ),
            ),
        ]
        for name, call in cases:
            with self.subTest(name), self.assertRaises(ValueError):
                call()


if __name__ == "__main__":
    unittest.main()
