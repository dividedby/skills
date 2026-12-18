"""Self-tests for aggregate.py, the repo-audit aggregator.

Standard library only. The aggregator is pure, so every case is results in and
a run record out.

Run: python3 -B skills/engineering/repo-audit/aggregate.test.py
"""

from __future__ import annotations

import copy
import importlib.util
import json
import subprocess
import sys
import tempfile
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

    def test_lenses_match_the_v2_schema(self):
        schema = json.loads(
            (REPO / "shared" / "audit" / "findings.v2.schema.json").read_text()
        )
        self.assertEqual(ag.LENSES, tuple(schema["$defs"]["lens"]["enum"]))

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
        self.assertEqual(
            out.merges,
            [ag.Merge("h1", ("t1",), ("tests",), (("tests", "code-quality"),))],
        )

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
        self.assertEqual(
            out.merges,
            [ag.Merge("h1", ("t1",), ("tests",), (("tests", "code-quality"),))],
        )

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
        self.assertEqual(
            out.merges,
            [ag.Merge("h1", ("t1",), ("tests",), (("tests", "code-quality"),))],
        )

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


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and isinstance(spec.loader, SourceFileLoader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


# The roster's area -> domain owners, in roster order.
ROSTER_OWNERS = {
    "code-quality": "arch",
    "architecture": "arch",
    "tests": "tests",
    "security": "security",
    "repo-hygiene": "hygiene",
    "ops-release": "infra",
    "usability": "ux",
    "performance": "perf",
}


class LensReporters(unittest.TestCase):
    """`also_reported_by` leaves the aggregate as domain names and reaches the
    page as the lens names findings v2 accepts (#843)."""

    SHARED = (("file", "cli.py:12"),)

    @classmethod
    def setUpClass(cls):
        cls.check = _load("_agg_findings_core", HERE / "findings_core.py")
        cls.mf = _load(
            "_agg_migrate", REPO / "shared" / "audit" / "migrate_findings.py"
        )
        sample = json.loads((HERE / "evals" / "sample-findings.json").read_text())
        cls.v2 = cls.mf.migrate(sample)

    def v2_finding(self, fid: str, domain: str, area: str, also=()) -> dict:
        f = copy.deepcopy(self.v2["findings"][0])
        f.update(
            id=fid,
            key=f"{area}:{fid}:src/app.py",
            domain=domain,
            check_id=fid,
            severity="med",
            evidence=[{"type": "file", "ref": "cli.py:12"}],
            also_reported_by=list(also),
        )
        return f

    def combine(self, *findings: dict) -> ag.Aggregate:
        domains = tuple(dict.fromkeys(f["domain"] for f in findings))
        return ag.aggregate(
            domains,
            [done(d, *(f for f in findings if f["domain"] == d)) for d in domains],
            ROSTER_OWNERS,
        )

    def lenses(self, agg: ag.Aggregate) -> list[list[str]]:
        out = ag.lens_reporters(agg, ROSTER_OWNERS, self.check.AREA_OWNER)
        return [f["also_reported_by"] for f in out]

    def test_aggregate_through_the_page_step_validates_as_v2(self):
        agg = self.combine(
            self.v2_finding("t1", "tests", "tests"),
            self.v2_finding("h1", "hygiene", "repo-hygiene", also=["security"]),
            self.v2_finding("u1", "ux", "usability"),
        )
        self.assertEqual(
            agg.findings[0]["also_reported_by"][:2], ["hygiene", "security"]
        )
        doc = copy.deepcopy(self.v2)
        doc["findings"] = agg.findings
        self.assertTrue(self.mf.validate(doc), "domain names must fail v2")

        doc["findings"] = ag.lens_reporters(agg, ROSTER_OWNERS, self.check.AREA_OWNER)
        self.assertEqual(self.mf.validate(doc), [])
        self.assertEqual(
            doc["findings"][0]["also_reported_by"],
            ["product", "architecture", "design"],
        )
        page = self.mf.downgrade(doc)
        self.assertEqual(
            page["findings"][0]["also_reported_by"],
            ["product", "architecture", "design"],
        )

    def test_mapping(self):
        cases = {
            # folded finding: the lens of its own area, not of its domain's first area
            "folded by its area": (
                [
                    self.v2_finding("h1", "hygiene", "repo-hygiene"),
                    self.v2_finding("a1", "arch", "architecture"),
                ],
                [["architecture"]],
            ),
            "kept finding's own lens is left out": (
                [
                    self.v2_finding("t1", "tests", "tests"),
                    self.v2_finding("p1", "perf", "performance"),
                ],
                [[]],
            ),
            "carried name by its domain's first-listed area": (
                [self.v2_finding("t1", "tests", "tests", also=["arch", "infra"])],
                [["product"]],  # arch -> code-quality -> code, the kept lens
            ),
            "duplicates collapse in first-seen order": (
                [
                    self.v2_finding("t1", "tests", "tests", also=["ux"]),
                    self.v2_finding("h1", "hygiene", "repo-hygiene", also=["infra"]),
                    self.v2_finding("u1", "ux", "usability"),
                ],
                [["design", "product"]],
            ),
            "a lens name already there is kept": (
                [self.v2_finding("t1", "tests", "tests", also=["market"])],
                [["market"]],
            ),
            "no reporters": ([self.v2_finding("t1", "tests", "tests")], [[]]),
        }
        for name, (findings, expected) in cases.items():
            with self.subTest(name):
                self.assertEqual(self.lenses(self.combine(*findings)), expected)

    def test_does_not_mutate_the_aggregate(self):
        agg = self.combine(
            self.v2_finding("t1", "tests", "tests"),
            self.v2_finding("h1", "hygiene", "repo-hygiene"),
        )
        before = copy.deepcopy(agg)
        self.lenses(agg)
        self.assertEqual(agg, before)

    def test_unmappable_name_is_refused(self):
        cases = {
            "unknown reporter": self.combine(
                self.v2_finding("t1", "tests", "tests", also=["nope"])
            ),
            "domain with no area": self.combine(
                self.v2_finding("t1", "tests", "tests", also=["data"])
            ),
            "area with no lens": self.combine(
                self.v2_finding("t1", "tests", "nowhere")
            ),
        }
        for name, agg in cases.items():
            with self.subTest(name), self.assertRaises(ValueError):
                self.lenses(agg)


RUN = {"run_id": "abc1234-20261205T1600Z", "skill_commit": "b823dac"}
RUN["subject_commit"] = "1234567"


class CombinedDocument(unittest.TestCase):
    """The combined `findings.json` is built by `combined_document`, never by hand
    (#850): v2, one run id on every finding, `rule_source` flat."""

    @classmethod
    def setUpClass(cls):
        cls.check = _load("_agg_cd_check", HERE / "evals" / "findings_check.py")
        cls.mf = _load(
            "_agg_cd_migrate", REPO / "shared" / "audit" / "migrate_findings.py"
        )
        planned = _load("_agg_cd_planned", HERE / "evals" / "sample_planned.py")
        v2 = planned.with_planned_methods(
            cls.mf.migrate(
                json.loads((HERE / "evals" / "sample-findings.json").read_text())
            )
        )
        cls.sections = {
            k: v for k, v in v2.items() if k not in ("schema_version", "findings")
        }
        cls.worker = v2["findings"][0]

    def worker_finding(self, fid: str, domain: str, area: str, **kw) -> dict:
        f = copy.deepcopy(self.worker)
        f.update(
            id=fid,
            key=f"{area}:{fid}:src/app.py",
            domain=domain,
            check_id=fid,
            run_id="worker-run",
            evidence=[{"type": "file", "ref": f"{fid}.py:1"}],
            rule_source={"source": "docs/rules.md:3", "revision": "abc1234"},
        )
        f.update(kw)
        return f

    def page_findings(self) -> list[dict]:
        agg = ag.aggregate(
            ("tests", "hygiene"),
            [
                done("tests", self.worker_finding("tests-1", "tests", "tests")),
                done(
                    "hygiene",
                    self.worker_finding("repo-hygiene-1", "hygiene", "repo-hygiene"),
                ),
            ],
            ROSTER_OWNERS,
        )
        return ag.lens_reporters(agg, ROSTER_OWNERS, self.check.AREA_OWNER)

    def build(self, findings=None, sections=None, **run) -> dict:
        return ag.combined_document(
            self.page_findings() if findings is None else findings,
            copy.deepcopy(self.sections) if sections is None else sections,
            validate=self.mf.validate,
            **{**RUN, **run},
        )

    def test_output_is_v2_with_the_run_id_on_every_finding(self):
        doc = self.build()
        self.assertEqual(doc["schema_version"], 2)
        self.assertEqual(self.mf.validate(doc), [])
        self.assertEqual(len(doc["findings"]), 2)
        for f in doc["findings"]:
            self.assertEqual(f["run_id"], RUN["run_id"])
            self.assertEqual(f["skill_commit"], RUN["skill_commit"])
            self.assertEqual(f["subject_commit"], RUN["subject_commit"])
            self.assertIsInstance(f["rule_source"]["source"], str)
        # domain is the rubric area, as the migrator and render.py read it
        self.assertEqual(
            [f["domain"] for f in doc["findings"]], ["tests", "repo-hygiene"]
        )
        # the eval harness scores it as it is, with no migration step
        v2, errors = self.check.to_v2(doc)
        self.assertEqual((v2, errors), (doc, []))

    def test_rule_source_is_flattened_from_every_accepted_form(self):
        cases = {
            "string": (
                "docs/rules.md:3",
                {"source": "docs/rules.md:3", "revision": None},
            ),
            "null": (None, {"source": None, "revision": None}),
            "v2 object": (
                {"source": "OWASP ASVS 4.0.3", "revision": "4.0.3"},
                {"source": "OWASP ASVS 4.0.3", "revision": "4.0.3"},
            ),
        }
        for name, (given, expected) in cases.items():
            with self.subTest(name):
                f = self.worker_finding("tests-1", "tests", "tests", rule_source=given)
                self.assertEqual(
                    self.build([f])["findings"][0]["rule_source"], expected
                )

    def test_area_decides_the_domain_over_a_reused_keys_segment(self):
        f = self.worker_finding("tests-1", "tests", "tests")
        f["area"] = "code-quality"
        out = self.build([f])["findings"][0]
        self.assertEqual((out["domain"], out["key"]), ("code-quality", f["key"]))
        self.assertNotIn("area", out)

    def test_a_main_session_finding_gets_the_v2_fields_it_lacks(self):
        f = {
            "id": "fs-R3",
            "key": "repo-hygiene:R3:README.md",
            "severity": "low",
            "claim": "README has no licence line",
            "evidence": ["README.md:1"],
            "fix": "Add one",
            "effort": "S",
        }
        out = self.build([f])["findings"][0]
        self.assertEqual(out["check_id"], "R3")
        self.assertEqual(out["evidence"], [{"type": "text", "ref": "README.md:1"}])
        self.assertEqual(out["rule_source"], {"source": None, "revision": None})
        self.assertEqual((out["kind"], out["verification"]), ("unknown", "unknown"))
        self.assertEqual((out["package"], out["also_reported_by"]), (None, []))

    def test_hand_shaped_input_is_refused(self):
        worker = self.worker_finding
        cases = {
            # as the workspace-clean run of the #850 eval wrote it
            "nested rule_source.source": {
                "findings": [
                    worker(
                        "tests-1",
                        "tests",
                        "tests",
                        rule_source={
                            "source": {"source": None, "revision": None},
                            "revision": None,
                        },
                    )
                ]
            },
            "rule_source object with other keys": {
                "findings": [
                    worker("tests-1", "tests", "tests", rule_source={"url": "x"})
                ]
            },
            # as the single-script run of the #850 eval wrote it
            "a schema_version in the sections": {
                "sections": {**self.sections, "schema_version": "repo-audit/1"}
            },
            "findings in the sections": {"sections": {**self.sections, "findings": []}},
            "a missing section": {
                "sections": {k: v for k, v in self.sections.items() if k != "scorecard"}
            },
            "a v1 finding": {"findings": [self.mf.downgrade_finding(self.worker)]},
            "a finding missing its claim": {
                "findings": [{k: v for k, v in self.worker.items() if k != "claim"}]
            },
            "two findings with one id": {
                "findings": [
                    worker("t-1", "tests", "tests"),
                    worker("t-1", "tests", "tests"),
                ]
            },
            "no run id": {"run_id": ""},
            "a malformed commit": {"subject_commit": "HEAD"},
            "a section that fails the schema": {
                "sections": {**self.sections, "lens_coverage": [{"lens": "nope"}]}
            },
        }
        for name, kwargs in cases.items():
            with self.subTest(name), self.assertRaises(ValueError):
                self.build(**kwargs)

    def test_inputs_are_not_mutated(self):
        findings, sections = self.page_findings(), copy.deepcopy(self.sections)
        before = copy.deepcopy((findings, sections))
        self.build(findings, sections)
        self.assertEqual((findings, sections), before)


class WriteCli(unittest.TestCase):
    """`python3 aggregate.py write` writes findings.json only when it is valid v2."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        CombinedDocument.setUpClass()
        fixture = CombinedDocument("test_inputs_are_not_mutated")
        self.input = {
            **RUN,
            "findings": fixture.page_findings(),
            "sections": copy.deepcopy(fixture.sections),
        }
        self.src = self.dir / "findings-input.json"
        self.out = self.dir / "findings.json"

    def run_cli(self, doc=None, text=None) -> subprocess.CompletedProcess:
        self.src.write_text(json.dumps(doc) if text is None else text)
        cmd = [sys.executable, "-I", str(HERE / "aggregate.py"), "write"]
        return subprocess.run(
            [*cmd, str(self.src), "-o", str(self.out)],
            capture_output=True,
            text=True,
            check=False,
        )

    def test_writes_valid_v2(self):
        proc = self.run_cli(self.input)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        doc = json.loads(self.out.read_text())
        self.assertEqual(doc["schema_version"], 2)
        self.assertTrue(all(f["run_id"] == RUN["run_id"] for f in doc["findings"]))

    def test_refuses_and_writes_nothing(self):
        bad = copy.deepcopy(self.input)
        bad["findings"][0]["rule_source"] = {
            "source": {"source": None},
            "revision": None,
        }
        proc = self.run_cli(bad)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("rule_source", proc.stderr)
        self.assertFalse(self.out.exists())

    def test_refuses_a_ready_area_that_gives_a_not_assessed_reason(self):
        bad = copy.deepcopy(self.input)
        row = next(
            r for r in bad["sections"]["scorecard"]["areas"] if r["verdict"] == "ready"
        )
        row["not_assessed_reason"] = "no manifest to read"
        proc = self.run_cli(bad)
        self.assertEqual(proc.returncode, 1)
        self.assertIn(f"{row['area']}: ready with a Not-assessed reason", proc.stderr)
        self.assertIn("nothing written", proc.stderr)
        self.assertFalse(self.out.exists())

    def test_every_verdict_problem_is_named(self):
        bad = copy.deepcopy(self.input)
        areas = bad["sections"]["scorecard"]["areas"]
        ready = [r for r in areas if r["verdict"] in ("ready", "ready_with_fixes")]
        ready[0]["applies"] = False
        ready[1]["not_assessed_reason"] = "unreadable"
        proc = self.run_cli(bad)
        self.assertEqual(proc.returncode, 1)
        self.assertIn(f"{ready[0]['area']}: does not apply", proc.stderr)
        self.assertIn(
            f"{ready[1]['area']}: {ready[1]['verdict']} with a Not-assessed reason",
            proc.stderr,
        )
        self.assertFalse(self.out.exists())

    def pass_row(self, doc, area="architecture"):
        """The scorecard and coverage rows of an area with a pass verdict."""
        sections = doc["sections"]
        rows = (sections["scorecard"]["areas"], sections["coverage"])
        return [next(r for r in group if r["area"] == area) for group in rows]

    def test_refuses_a_pass_area_whose_planned_methods_are_mostly_skipped(self):
        bad = copy.deepcopy(self.input)
        card, cov = self.pass_row(bad)
        self.assertIn(card["verdict"], ("ready", "ready_with_fixes"))
        cov["skipped_methods"] = [
            {"method": m, "reason": "Needs a tool"} for m in cov["planned_methods"][:5]
        ]
        proc = self.run_cli(bad)
        self.assertEqual(proc.returncode, 1)
        self.assertIn(
            f"{card['area']}: {card['verdict']} with 5 of 8 planned methods skipped",
            proc.stderr,
        )
        self.assertFalse(self.out.exists())

    def test_refuses_a_pass_area_whose_primary_methods_were_all_skipped(self):
        # 1 of 8 planned skipped is nowhere near a majority: only the primary rule
        # can refuse it.
        bad = copy.deepcopy(self.input)
        card, cov = self.pass_row(bad)
        self.assertEqual(cov["primary_methods"], ["import-cycle"])
        cov["skipped_methods"] = [{"method": "import-cycle", "reason": "Needs a tool"}]
        proc = self.run_cli(bad)
        self.assertEqual(proc.returncode, 1)
        self.assertIn(
            f"{card['area']}: {card['verdict']} with every primary method skipped",
            proc.stderr,
        )
        self.assertFalse(self.out.exists())

    def test_a_primary_method_that_ran_keeps_the_area_and_survives_the_write(self):
        doc = copy.deepcopy(self.input)
        card, cov = self.pass_row(doc)
        cov["skipped_methods"] = [{"method": "test-seam", "reason": "Needs a tool"}]
        self.assertEqual(self.run_cli(doc).returncode, 0)
        written = json.loads(self.out.read_text())
        row = next(r for r in written["coverage"] if r["area"] == card["area"])
        self.assertEqual(row["primary_methods"], ["import-cycle"])

    def test_refuses_a_pass_area_with_no_primary_methods_and_says_to_reinstall(self):
        bad = copy.deepcopy(self.input)
        card, cov = self.pass_row(bad)
        del cov["primary_methods"]
        proc = self.run_cli(bad)
        self.assertEqual(proc.returncode, 1)
        self.assertIn(
            f"{card['area']}: {card['verdict']} with no primary_methods", proc.stderr
        )
        self.assertIn(ag.PRIMARY_REINSTALL_HINT, proc.stderr)
        self.assertNotIn(ag.REINSTALL_HINT, proc.stderr)
        self.assertFalse(self.out.exists())

    def test_half_skipped_still_passes(self):
        doc = copy.deepcopy(self.input)
        _, cov = self.pass_row(doc)
        cov["skipped_methods"] = [
            {"method": m, "reason": "Needs a tool"} for m in cov["planned_methods"][:4]
        ]
        self.assertEqual(self.run_cli(doc).returncode, 0)

    def test_refuses_a_pass_area_with_no_planned_methods_and_says_to_reinstall(self):
        # the row an older module install writes: no planned_methods
        bad = copy.deepcopy(self.input)
        card, cov = self.pass_row(bad)
        del cov["planned_methods"]
        proc = self.run_cli(bad)
        self.assertEqual(proc.returncode, 1)
        self.assertIn(
            f"{card['area']}: {card['verdict']} with no planned_methods", proc.stderr
        )
        self.assertIn(
            "Update the dividedby-skills plugin, or reinstall repo-audit and every audit skill",
            proc.stderr,
        )
        self.assertFalse(self.out.exists())

    def test_the_reinstall_hint_is_only_for_missing_planned_methods(self):
        bad = copy.deepcopy(self.input)
        _, cov = self.pass_row(bad)
        cov["skipped_methods"] = [{"method": "elsewhere", "reason": "Needs a tool"}]
        proc = self.run_cli(bad)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("skipped method elsewhere is not in planned_methods", proc.stderr)
        self.assertNotIn(ag.REINSTALL_HINT, proc.stderr)
        self.assertNotIn("planned_methods missing", proc.stderr)

    def test_refuses_overall_ready_with_a_med_or_higher_finding_listed(self):
        bad = copy.deepcopy(self.input)
        bad["sections"]["scorecard"]["overall"] = "ready"
        rank = {"blocker": 0, "high": 1, "med": 2}
        worst = min(
            (f for f in bad["findings"] if f.get("severity") in rank),
            key=lambda f: rank[f["severity"]],
        )
        proc = self.run_cli(bad)
        self.assertEqual(proc.returncode, 1)
        self.assertIn(
            f"overall: ready with a {worst['severity']} finding listed ({worst['id']})",
            proc.stderr,
        )
        self.assertFalse(self.out.exists())

    def test_unreadable_input_exits_2(self):
        proc = self.run_cli(text="{not json")
        self.assertEqual(proc.returncode, 2)
        self.assertFalse(self.out.exists())


class SelectorIntoAggregate(unittest.TestCase):
    """Wrapper fixture rows: tokens through the selector parser, then aggregate."""

    @staticmethod
    def results(*domains: str) -> list[ag.DomainResult]:
        return [done(d, finding(f"{d}-1", d, [("file", f"{d}.py:1")])) for d in domains]

    def run_tokens(
        self, tokens: list[str], available: Sequence[str] = sp.DOMAINS
    ) -> ag.Aggregate:
        return ag.aggregate(sp.parse(tokens).domains, self.results(*available))

    def test_explicit_pair_runs_exactly_those_two_domains(self):
        out = self.run_tokens(["ux", "perf"])
        self.assertEqual(out.run_state, "complete")
        self.assertEqual([f["domain"] for f in out.findings], ["ux", "perf"])

    def test_explicit_pair_with_one_unavailable_reports_it_and_runs_the_other(self):
        out = self.run_tokens(["ux", "perf"], available=["ux"])
        self.assertEqual(out.run_state, "partial")
        self.assertEqual([f["domain"] for f in out.findings], ["ux"])
        self.assertEqual(
            out.coverage,
            [ag.CoverageRow("perf", None, "not-assessed", "module unavailable")],
        )

    def test_duplicate_aliases_dedupe_to_one_domain_aggregated_once(self):
        for tokens in (["ux", "uiux", "ux"], ["uiux", "ux"], ["architecture", "arch"]):
            with self.subTest(tokens):
                out = self.run_tokens(tokens)
                domain = sp.parse(tokens).domains
                self.assertEqual(len(domain), 1)
                self.assertEqual([f["domain"] for f in out.findings], list(domain))
                self.assertEqual(out.run_state, "complete")


def rec(fid: str, source: str = "src/app.py:1", outcome: str = "confirmed"):
    return ag.VerifyRecord(fid, source, outcome)


class RequireVerified(unittest.TestCase):
    def out(self, *findings: dict) -> ag.Aggregate:
        domains = tuple(dict.fromkeys(f["domain"] for f in findings))
        return ag.aggregate(
            domains,
            [done(d, *(f for f in findings if f["domain"] == d)) for d in domains],
        )

    def test_blocker_and_high_without_a_record_are_refused_by_id(self):
        for severity in ("blocker", "high"):
            with self.subTest(severity):
                out = self.out(finding("f1", "ux", [("file", "a:1")], severity))
                with self.assertRaisesRegex(ValueError, "f1"):
                    ag.require_verified(out, [])

    def test_every_missing_id_is_named(self):
        out = self.out(
            finding("f1", "ux", [("file", "a:1")], "high"),
            finding("f2", "ux", [("file", "b:1")], "blocker"),
            finding("f3", "ux", [("file", "c:1")], "high"),
        )
        with self.assertRaises(ValueError) as caught:
            ag.require_verified(out, [rec("f3")])
        self.assertIn("f1", str(caught.exception))
        self.assertIn("f2", str(caught.exception))
        self.assertNotIn("f3", str(caught.exception))

    def test_severity_after_merge_decides(self):
        shared = [("file", "cli.py:12")]
        out = self.out(
            finding("h1", "hygiene", shared, "low"),
            finding("t1", "tests", shared, "high"),
        )
        self.assertEqual(out.findings[0]["severity"], "high")
        with self.assertRaisesRegex(ValueError, "h1"):
            ag.require_verified(out, [])
        ag.require_verified(out, [rec("h1")])

    def test_a_folded_findings_record_does_not_verify_the_kept_one(self):
        shared = [("file", "cli.py:12")]
        out = self.out(
            finding("h1", "hygiene", shared, "high"),
            finding("t1", "tests", shared, "high"),
        )
        with self.assertRaisesRegex(ValueError, "h1"):
            ag.require_verified(out, [rec("t1")])

    def test_findings_a_record_cannot_name_or_judge_are_refused(self):
        for name, findings in [
            ("no id", [{**finding("f1", "ux", [("file", "a:1")], "low"), "id": None}]),
            (
                "repeated id",
                [
                    finding("f1", "ux", [("file", "a:1")], "low"),
                    finding("f1", "ux", [("file", "b:1")], "low"),
                ],
            ),
            ("unknown severity", [finding("f1", "ux", [("file", "a:1")], "High")]),
        ]:
            out = ag.Aggregate(ag.COMPLETE, findings, [])
            with self.subTest(name), self.assertRaises(ValueError):
                ag.require_verified(out, [rec("f1")])

    def test_med_and_low_need_no_record(self):
        out = self.out(
            finding("f1", "ux", [("file", "a:1")], "med"),
            finding("f2", "ux", [("file", "b:1")], "low"),
        )
        ag.require_verified(out, [])

    def test_now_item_needs_a_record_whatever_its_severity(self):
        out = self.out(finding("f1", "ux", [("file", "a:1")], "low"))
        with self.assertRaisesRegex(ValueError, "f1"):
            ag.require_verified(out, [], now_ids=["f1"])
        ag.require_verified(out, [rec("f1", outcome="corrected")], now_ids=["f1"])

    def test_now_item_naming_no_finding_is_refused_even_with_a_record(self):
        out = self.out(finding("f1", "ux", [("file", "a:1")], "low"))
        with self.assertRaisesRegex(ValueError, "ghost"):
            ag.require_verified(out, [rec("ghost")], now_ids=["ghost"])

    def test_record_that_does_not_count(self):
        out = self.out(finding("f1", "ux", [("file", "a:1")], "high"))
        for name, record in [
            ("empty source", rec("f1", "")),
            ("blank source", rec("f1", "  ")),
            ("another finding's record", rec("f2")),
        ]:
            with self.subTest(name), self.assertRaisesRegex(ValueError, "f1"):
                ag.require_verified(out, [record])

    def test_dropped_record_for_a_finding_in_the_output_is_refused(self):
        out = self.out(finding("f1", "ux", [("file", "a:1")], "low"))
        for name, records in [
            ("dropped alone", [rec("f1", outcome="dropped")]),
            ("dropped and confirmed", [rec("f1"), rec("f1", outcome="dropped")]),
        ]:
            with self.subTest(name), self.assertRaisesRegex(ValueError, "dropped.*f1"):
                ag.require_verified(out, records)

    def test_dropped_record_for_a_finding_not_in_the_output_is_accepted(self):
        out = self.out(finding("f1", "ux", [("file", "a:1")], "low"))
        ag.require_verified(out, [rec("gone", outcome="dropped")])

    def test_unknown_outcome_is_rejected(self):
        out = self.out(finding("f1", "ux", [("file", "a:1")], "high"))
        with self.assertRaises(ValueError):
            ag.require_verified(out, [rec("f1", outcome="looks-fine")])

    def test_the_modules_own_verification_field_does_not_count(self):
        f = finding("f1", "ux", [("file", "a:1")], "high")
        f["verification"] = "verified"
        with self.assertRaisesRegex(ValueError, "f1"):
            ag.require_verified(self.out(f), [])

    def test_all_recorded_passes(self):
        out = self.out(
            finding("f1", "ux", [("file", "a:1")], "high"),
            finding("f2", "ux", [("file", "b:1")], "med"),
        )
        ag.require_verified(out, [rec("f1"), rec("f2")], now_ids=["f2"])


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
