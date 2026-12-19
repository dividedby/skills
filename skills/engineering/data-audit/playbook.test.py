"""Self-tests for the data-audit playbook's deterministic checks (checks.py).

Runs the external-facts bookkeeping over the #760 fixtures and over small inline
cases, without a model, a network or the subject's code, and holds the playbook to
what the fixtures and expectations.json say: values grouped by authoritative source
(#749 Q11-1), the 30-value fallback only for values with no identifiable source, the
quick-depth cap on every value (#894), an uncited program value a finding (Q11-2), a
missing update path a finding (#894), the persisted-store check's planned and skipped
methods, each external-fact result carrying its
source URL, effective year and revision read (AC-11-3), an unreadable source
`not-assessed` with a reason and no revision, and the area verdict rule. It also
holds the prose to the catalog and the outputs to the shared scrub.

Needs only the standard library and git. No model call, no network.

Run: python3 -B skills/engineering/data-audit/playbook.test.py
"""

from __future__ import annotations

import ast
import contextlib
import importlib.util
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path
from typing import Any, cast
from unittest import mock

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[2]
SCRUB = REPO_ROOT / "shared" / "audit" / "scrub.py"
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "evals"))
import checks
import fixtures


def load_status():
    path = HERE / "shared" / "status.py"
    spec = importlib.util.spec_from_file_location("data_test_status", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    cast(SourceFileLoader, spec.loader).exec_module(module)
    return module


status = load_status()
EXPECTATIONS = json.loads((HERE / "evals" / "expectations.json").read_text())
CATALOG = EXPECTATIONS["checks"]
FIXTURE_EXPECTATIONS = EXPECTATIONS["fixtures"]
OWNED = ("external-facts-by-source", "uncited-program-value", "update-path-recorded")
DOCS = ("SKILL.md", "playbook.md")
LIMITS = "https://rules.example.invalid/sample-aid/limits"
BULLETIN = "https://bulletins.example.invalid/sample-aid/enrollment"


def row_of(name: str, check_id: str) -> dict[str, Any]:
    return next(
        c for c in FIXTURE_EXPECTATIONS[name]["checks"] if c["check_id"] == check_id
    )


def update_path_for(name: str) -> Any:
    """The update path a model would record for a fixture (its expectations)."""
    return FIXTURE_EXPECTATIONS[name]["update_path"]


def judged_for(name: str) -> list[dict[str, Any]]:
    """The model's `--judged` list for a fixture: its data-integrity rows."""
    return [
        {"check_id": c["check_id"], "status": c["status"], "reason": c["reason"]}
        for c in FIXTURE_EXPECTATIONS[name]["checks"]
        if c["check_id"] in checks.MODEL_CHECK_IDS
    ]


def candidates_for(repo: Path) -> list[checks.Candidate]:
    """The values a model would collect from a fixture: each upper-case constant in
    src/program.py with the citation validity.json gives it."""
    program = repo / "src" / "program.py"
    if not program.is_file():
        return []
    validity = repo / "validity.json"
    cited = json.loads(validity.read_text()) if validity.is_file() else {}
    out = []
    for number, line in enumerate(program.read_text().splitlines(), 1):
        match = re.match(r"([A-Z][A-Z_]*) = (.+)$", line)
        if not match:
            continue
        citation = cited.get(match.group(1))
        out.append(
            checks.Candidate.from_dict(
                {
                    "value": match.group(1),
                    "path": "src/program.py",
                    "line": number,
                    "in_repo": match.group(2),
                    "citation": None
                    if citation is None
                    else {
                        "url": citation["source_url"],
                        "year": citation["effective_year"],
                    },
                }
            )
        )
    return out


def cand(value: str, **kwargs: Any) -> checks.Candidate:
    return checks.Candidate.from_dict(
        {"value": value, "path": "src/program.py", "line": 1, **kwargs}
    )


def cited(value: str, url: str = LIMITS, year: int = 2026, **kwargs: Any):
    return cand(value, citation={"url": url, "year": year}, **kwargs)


def group_of(*values: str, url: str = LIMITS, year: int = 2026) -> checks.SourceGroup:
    return checks.SourceGroup(
        checks.normalize_url(url),
        year,
        [cited(v, url, year, in_repo="1") for v in values],
    )


def good_read(group: checks.SourceGroup, **overrides: Any) -> dict[str, Any]:
    read = {
        "revision": "revised 2026-01-05",
        "year_on_page": group.effective_year,
        "values": {v: {"match": True, "on_page": "1"} for v in group.values},
    }
    read.update(overrides)
    return read


class FixtureCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.repos = fixtures.generate(cls.root / "fx")


class FixtureResultTests(FixtureCase):
    """The external-facts rows, the source records and the area verdicts agree
    with expectations.json for every fixture."""

    def test_the_check_rows_match_the_expectations_for_every_fixture(self):
        for name, repo in self.repos.items():
            out = checks.run(candidates_for(repo), update_path=update_path_for(name))
            for row in out["checks"]:
                want = row_of(name, row["check_id"])
                with self.subTest(fixture=name, check=row["check_id"]):
                    self.assertEqual(row["status"], want["status"])
                    self.assertEqual(row["reason"], want["reason"])

    def test_the_sources_and_records_match_the_expected_external_facts(self):
        for name, repo in self.repos.items():
            out = checks.run(candidates_for(repo))
            got = [
                {k: rec[k] for k in ("source_url", "effective_year", "values")}
                | {
                    "status": rec["status"],
                    "reason": rec["reason"],
                    "revision_read": rec["revision_read"],
                }
                for rec in out["external_facts"]
            ]
            with self.subTest(fixture=name):
                self.assertEqual(got, FIXTURE_EXPECTATIONS[name]["external_facts"])

    def test_three_values_from_two_pages_are_two_reads(self):
        plan = checks.plan_sources(
            candidates_for(self.repos["official-source-unavailable"])
        )
        self.assertEqual(
            [(g.source_url, g.effective_year, g.values) for g in plan.groups],
            [
                (LIMITS, 2026, ["INCOME_LIMIT_CENTS", "ASSET_LIMIT_CENTS"]),
                (BULLETIN, 2026, ["ENROLLMENT_DEADLINE"]),
            ],
        )
        self.assertEqual(plan.fallback, [])
        self.assertEqual(plan.not_checked, [])

    def test_an_unreadable_source_has_a_reason_and_no_revision(self):
        out = checks.run(candidates_for(self.repos["official-source-unavailable"]))
        self.assertEqual(out["run_state"], "complete")
        self.assertEqual(out["keys"], [])
        for rec in out["external_facts"]:
            with self.subTest(source=rec["source_url"]):
                self.assertEqual(rec["status"], "not-assessed")
                self.assertIsNone(rec["revision_read"])
                self.assertTrue(rec["reason"].startswith(checks.UNAVAILABLE))

    def test_the_area_verdicts_match_the_expected_scorecard(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            doc = exp["findings_json"]
            for card in doc["scorecard"]["areas"]:
                area = card["area"]
                rows = [
                    checks.CheckResult(c["check_id"], c["status"], c["reason"])
                    for c in exp["checks"]
                    if CATALOG[c["check_id"]]["area"] == area
                ]
                severities = [
                    f["severity"]
                    for f in doc["findings"]
                    if CATALOG[f["check_id"]]["area"] == area
                ]
                cover = next(c for c in doc["coverage"] if c["area"] == area)
                planned, skipped = status.method_coverage(
                    (r.check_id, r.status, r.reason) for r in rows
                )
                with self.subTest(fixture=name, area=area):
                    self.assertEqual(
                        checks.area_verdict(
                            rows,
                            severities,
                            planned,
                            skipped,
                            primary=cover["primary_methods"],
                        ),
                        {
                            "applies": card["applies"],
                            "verdict": card["verdict"],
                            "not_assessed_reason": card["not_assessed_reason"],
                        },
                    )

    def test_the_coverage_printed_for_each_fixture_matches_the_expectations(self):
        for name, repo in self.repos.items():
            out = checks.run(
                candidates_for(repo),
                judged=judged_for(name),
                update_path=update_path_for(name),
            )
            want = FIXTURE_EXPECTATIONS[name]["findings_json"]["coverage"]
            self.assertEqual(len(out["coverage"]), len(want), name)
            for printed, expected in zip(out["coverage"], want):
                with self.subTest(fixture=name, area=expected["area"]):
                    self.assertEqual(printed["area"], expected["area"])
                    for field in (
                        "planned_methods",
                        "primary_methods",
                        "skipped_methods",
                    ):
                        self.assertEqual(printed[field], expected[field])

    def test_an_area_whose_only_substantive_check_is_not_assessed_is_never_ready(self):
        rows = [
            checks.CheckResult("external-facts-by-source", checks.NOT_ASSESSED, "r"),
            checks.CheckResult("uncited-program-value", checks.PASS),
        ]
        verdict = checks.area_verdict(rows, [], primary=())
        self.assertEqual(verdict["verdict"], "not_assessed")
        self.assertEqual(verdict["not_assessed_reason"], "r")

    def test_an_uncited_value_in_a_fixture_is_a_finding(self):
        repo = self.repos["official-source-unavailable"]
        values = [c for c in candidates_for(repo) if c.value != "ASSET_LIMIT_CENTS"]
        dropped = next(
            c for c in candidates_for(repo) if c.value == "ASSET_LIMIT_CENTS"
        )
        uncited_value = checks.Candidate(
            dropped.value, dropped.path, dropped.line, dropped.in_repo
        )
        out = checks.run([*values, uncited_value])
        row = {c["check_id"]: c for c in out["checks"]}["uncited-program-value"]
        self.assertEqual(row["status"], "fail")
        self.assertEqual(
            out["keys"], ["data:uncited-program-value:src/program.py:ASSET_LIMIT_CENTS"]
        )
        # The uncited value has no source, so it falls back to the cap rule.
        self.assertEqual(
            out["plan"]["fallback_to_resolve"], ["src/program.py:ASSET_LIMIT_CENTS"]
        )


class ExpectedRecordTests(FixtureCase):
    """AC-11-3: each external-fact result records source URL, effective year and
    the revision read."""

    def test_every_expected_record_satisfies_the_requirement(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            for rec in exp["external_facts"]:
                with self.subTest(fixture=name, source=rec["source_url"]):
                    self.assertEqual(checks.validate_result(rec), [])

    def test_a_record_missing_a_required_field_is_rejected(self):
        read = checks.source_result(group_of("A"), good_read(group_of("A")))
        self.assertEqual(checks.validate_result(read), [])
        for field, broken, expect in (
            ("source_url", None, "source_url"),
            ("source_url", "rules.example.invalid/x", "source_url"),
            ("effective_year", None, "effective_year"),
            ("effective_year", "2026", "effective_year"),
            ("revision_read", None, "revision"),
            ("revision_read", "  ", "revision"),
            ("values", [], "values"),
        ):
            with self.subTest(field=field, broken=broken):
                problems = checks.validate_result({**read, field: broken})
                self.assertTrue(any(expect in p for p in problems), problems)

    def test_an_unreadable_source_with_a_revision_is_rejected(self):
        rec = checks.source_result(group_of("A"), None)
        self.assertEqual(checks.validate_result(rec), [])
        problems = checks.validate_result({**rec, "revision_read": "2026-01-05"})
        self.assertTrue(any("no revision" in p for p in problems), problems)

    def test_not_assessed_and_error_records_need_a_reason(self):
        rec = checks.source_result(group_of("A"), None)
        for state in (checks.NOT_ASSESSED, checks.ERROR):
            self.assertTrue(
                checks.validate_result({**rec, "status": state, "reason": None})
            )

    def test_the_script_validates_a_record_list_from_a_file(self):
        good = checks.source_result(group_of("A"), good_read(group_of("A")))
        bad = {**good, "source_url": BULLETIN, "revision_read": None}
        path = self.root / "records.json"
        path.write_text(json.dumps([good, bad]))
        done = subprocess.run(
            [
                sys.executable,
                "-B",
                str(HERE / "checks.py"),
                "--validate-facts",
                str(path),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        report = json.loads(done.stdout)
        self.assertFalse(report["valid"])
        self.assertEqual(report["problems"][LIMITS], [])
        self.assertTrue(report["problems"][BULLETIN])


class SourceResultTests(unittest.TestCase):
    def test_a_source_that_matches_is_a_pass_with_its_revision(self):
        group = group_of("A", "B")
        rec = checks.source_result(group, good_read(group))
        self.assertEqual(rec["status"], "pass")
        self.assertEqual(rec["revision_read"], "revised 2026-01-05")
        self.assertEqual(rec["effective_year"], 2026)
        self.assertEqual(rec["source_url"], LIMITS)
        self.assertEqual([r["match"] for r in rec["checked"]], [True, True])

    def test_a_differing_value_is_a_fail_that_records_both_values(self):
        group = group_of("A", "B")
        read = good_read(group)
        read["values"]["B"] = {"match": False, "on_page": "2"}
        rec = checks.source_result(group, read)
        self.assertEqual(rec["status"], "fail")
        bad = [r for r in rec["checked"] if r["match"] is False]
        self.assertEqual(
            [(r["value"], r["in_repo"], r["on_page"]) for r in bad], [("B", "1", "2")]
        )
        result = checks.external_facts_check(
            checks.plan_sources(group.candidates), [rec], has_values=True
        )
        self.assertEqual(result.status, "fail")
        self.assertEqual(
            result.finding_keys(), ["data:external-facts-by-source:src/program.py:B"]
        )

    def test_a_mismatch_with_no_page_value_is_an_error_not_a_fail(self):
        group = group_of("A")
        rec = checks.source_result(
            group, good_read(group, values={"A": {"match": False}})
        )
        self.assertEqual(rec["status"], "error")

    def test_a_page_for_another_year_fails_every_value_drawn_from_it(self):
        group = group_of("A", "B", year=2026)
        rec = checks.source_result(group, good_read(group, year_on_page=2025))
        self.assertEqual(rec["status"], "fail")
        self.assertEqual(rec["year_on_page"], 2025)
        self.assertEqual([r["match"] for r in rec["checked"]], [False, False])
        self.assertIn("2025", rec["reason"])

    def test_a_page_with_no_year_is_not_assessed_but_keeps_its_revision(self):
        group = group_of("A")
        rec = checks.source_result(group, good_read(group, year_on_page=None))
        self.assertEqual(rec["status"], "not-assessed")
        self.assertEqual(rec["revision_read"], "revised 2026-01-05")

    def test_a_value_the_page_does_not_settle_is_never_a_match(self):
        group = group_of("A", "B")
        rec = checks.source_result(
            group, good_read(group, values={"A": {"match": True}})
        )
        self.assertEqual(rec["status"], "not-assessed")
        self.assertIn("B", rec["reason"])

    def test_a_read_with_no_revision_is_an_error_never_a_pass(self):
        group = group_of("A")
        for revision in (None, "", "   "):
            with self.subTest(revision=revision):
                rec = checks.source_result(group, good_read(group, revision=revision))
                self.assertEqual(rec["status"], "error")
                self.assertIsNone(rec["revision_read"])

    def test_no_read_and_available_false_are_unavailable(self):
        group = group_of("A")
        for read in (None, {"available": False, "revision": "ignored"}):
            with self.subTest(read=read):
                rec = checks.source_result(group, read)
                self.assertEqual(rec["status"], "not-assessed")
                self.assertIsNone(rec["revision_read"])
                self.assertEqual(
                    rec["reason"],
                    "official source unavailable: rules.example.invalid did not answer",
                )


class GroupingTests(unittest.TestCase):
    def test_values_from_one_source_and_year_are_one_group(self):
        plan = checks.plan_sources(
            [cited(f"V{i}") for i in range(40)] + [cited("W", BULLETIN)]
        )
        self.assertEqual([len(g.candidates) for g in plan.groups], [40, 1])
        self.assertEqual(plan.fallback, [])
        self.assertEqual(plan.not_checked, [])

    def test_the_same_page_written_two_ways_is_one_group(self):
        plan = checks.plan_sources(
            [
                cited("A", "https://Rules.Example.Invalid/sample-aid/limits/"),
                cited("B", LIMITS + "#table-2"),
            ]
        )
        self.assertEqual(len(plan.groups), 1)

    def test_one_source_for_two_years_is_two_reads(self):
        plan = checks.plan_sources([cited("A", year=2025), cited("B", year=2026)])
        self.assertEqual(
            [(g.effective_year, g.values) for g in plan.groups],
            [(2025, ["A"]), (2026, ["B"])],
        )

    def test_a_resolved_source_groups_with_the_subjects_own_citation(self):
        plan = checks.plan_sources(
            [cited("A"), cand("B", resolved={"url": LIMITS, "year": 2026})]
        )
        self.assertEqual([g.values for g in plan.groups], [["A", "B"]])

    def test_the_subjects_citation_wins_over_a_resolved_page(self):
        both = cand(
            "A",
            citation={"url": LIMITS, "year": 2026},
            resolved={"url": BULLETIN, "year": 2026},
        )
        self.assertEqual(checks.plan_sources([both]).groups[0].source_url, LIMITS)

    def test_up_to_the_cap_every_value_with_no_source_is_resolved(self):
        pool = [cand(f"V{i:02d}") for i in range(checks.FALLBACK_CAP)]
        plan = checks.plan_sources(pool)
        self.assertEqual(len(plan.fallback), 30)
        self.assertEqual(plan.not_checked, [])

    def test_over_the_cap_marked_and_user_facing_come_first_and_the_rest_are_counted(
        self,
    ):
        pool = [cand(f"V{i:02d}") for i in range(31)]
        pool[3] = cand("V03", marked=True)
        pool[20] = cand("V20", user_facing=True)
        plan = checks.plan_sources(pool)
        self.assertEqual([c.value for c in plan.fallback], ["V03", "V20"])
        self.assertEqual(len(plan.not_checked), 29)

    def test_sourced_values_never_count_against_the_cap(self):
        plan = checks.plan_sources(
            [cited(f"V{i}") for i in range(100)] + [cand(f"U{i}") for i in range(30)]
        )
        self.assertEqual(len(plan.fallback), 30)
        self.assertEqual(plan.not_checked, [])

    def test_a_labelled_estimate_is_listed_and_never_searched(self):
        plan = checks.plan_sources(
            [cited("A", estimate=True), cand("B", estimate=True, marked=True)]
        )
        self.assertEqual([c.value for c in plan.estimates], ["A", "B"])
        self.assertEqual((plan.groups, plan.fallback, plan.not_checked), ([], [], []))

    def test_a_citation_with_no_year_or_a_bad_url_is_not_a_source(self):
        for citation in (
            {"url": LIMITS},
            {"url": "not a url", "year": 2026},
            {"year": 2026},
        ):
            with self.subTest(citation=citation):
                plan = checks.plan_sources([cand("A", citation=citation)])
                self.assertEqual(plan.groups, [])
                self.assertEqual(len(plan.fallback), 1)

    def test_a_candidate_needs_a_value_and_a_path(self):
        with self.assertRaises(ValueError):
            checks.Candidate.from_dict({"value": "A"})


class UncitedTests(unittest.TestCase):
    def test_a_value_with_no_citation_is_a_finding_with_a_key(self):
        result = checks.uncited_check([cited("A"), cand("B")])
        self.assertEqual(result.status, "fail")
        self.assertEqual(
            result.finding_keys(), ["data:uncited-program-value:src/program.py:B"]
        )

    def test_a_citation_with_no_effective_year_does_not_count(self):
        result = checks.uncited_check([cand("A", citation={"url": LIMITS})])
        self.assertEqual(result.status, "fail")

    def test_a_page_the_run_resolved_does_not_cure_an_uncited_value(self):
        result = checks.uncited_check(
            [cand("A", resolved={"url": LIMITS, "year": 2026})]
        )
        self.assertEqual(result.status, "fail")

    def test_a_labelled_estimate_is_not_a_finding(self):
        self.assertEqual(
            checks.uncited_check([cand("A", estimate=True)]).status, "pass"
        )

    def test_all_cited_is_a_pass_and_no_values_is_not_applicable(self):
        self.assertEqual(checks.uncited_check([cited("A")]).status, "pass")
        empty = checks.uncited_check([])
        self.assertEqual(
            (empty.status, empty.reason), ("not-applicable", checks.NO_PROGRAM_VALUES)
        )


class ExternalFactsCheckTests(unittest.TestCase):
    def verdict(self, candidates, reads=None):
        out = checks.run(candidates, reads)
        return {c["check_id"]: c for c in out["checks"]}[
            "external-facts-by-source"
        ], out

    def read_for(self, *candidates, **overrides):
        plan = checks.plan_sources(candidates)
        return {
            (g.source_url, g.effective_year): {
                "source_url": g.source_url,
                "effective_year": g.effective_year,
                **good_read(g, **overrides),
            }
            for g in plan.groups
        }

    def test_every_value_verified_is_a_pass(self):
        values = [cited("A", in_repo="1"), cited("B", BULLETIN, in_repo="1")]
        row, out = self.verdict(values, self.read_for(*values))
        self.assertEqual(row["status"], "pass")
        self.assertEqual(out["run_state"], "complete")
        self.assertEqual(
            [r["revision_read"] for r in out["external_facts"]],
            ["revised 2026-01-05"] * 2,
        )

    def test_one_unreadable_source_among_readable_ones_keeps_it_not_assessed(self):
        values = [cited("A", in_repo="1"), cited("B", BULLETIN, in_repo="1")]
        reads = self.read_for(values[0])
        row, _ = self.verdict(values, reads)
        self.assertEqual(row["status"], "not-assessed")
        self.assertEqual(row["reason"], "1 of 2 sources not verified")

    def test_a_mismatch_wins_over_an_unreadable_source(self):
        values = [cited("A", in_repo="1"), cited("B", BULLETIN, in_repo="1")]
        reads = self.read_for(values[0], year_on_page=2025)
        row, out = self.verdict(values, reads)
        self.assertEqual(row["status"], "fail")
        self.assertEqual(
            out["keys"], ["data:external-facts-by-source:src/program.py:A"]
        )

    def test_a_read_with_no_revision_makes_the_run_partial(self):
        values = [cited("A", in_repo="1")]
        row, out = self.verdict(values, self.read_for(*values, revision=None))
        self.assertEqual(row["status"], "error")
        self.assertEqual(out["run_state"], "partial")

    def test_values_left_not_checked_keep_a_clean_read_from_passing(self):
        values = [cited("A", in_repo="1")] + [cand(f"U{i}") for i in range(31)]
        row, out = self.verdict(values, self.read_for(values[0]))
        self.assertEqual(row["status"], "not-assessed")
        self.assertIn("31 values not checked", row["reason"])
        self.assertEqual(out["plan"]["not_checked"]["count"], 31)

    def test_a_value_with_no_source_found_is_not_assessed(self):
        row, _ = self.verdict([cand("A")])
        self.assertEqual(row["status"], "not-assessed")
        self.assertIn("no official source found", row["reason"])

    def test_two_unreadable_sources_read_the_way_the_fixture_does(self):
        row, _ = self.verdict([cited("A"), cited("B", BULLETIN)])
        self.assertEqual(
            row["reason"],
            "official sources unavailable: rules.example.invalid and "
            "bulletins.example.invalid did not answer, so no value was verified",
        )

    def test_nothing_to_check_is_not_applicable(self):
        row, out = self.verdict([])
        self.assertEqual(
            (row["status"], row["reason"]), ("not-applicable", checks.NO_PROGRAM_VALUES)
        )
        self.assertEqual(out["run_state"], "complete")


class AreaVerdictTests(unittest.TestCase):
    def rows(self, *states):
        return [
            checks.CheckResult(f"c{i}", s, f"why {i}") for i, s in enumerate(states)
        ]

    def test_the_worst_finding_sets_the_verdict(self):
        rows = self.rows("fail", "pass")
        for severities, want in (
            (["low"], "ready"),
            (["med"], "ready_with_fixes"),
            (["low", "high", "med"], "ready_with_fixes"),
            (["med", "blocker"], "not_ready"),
        ):
            with self.subTest(severities=severities):
                self.assertEqual(
                    checks.area_verdict(rows, severities, primary=())["verdict"], want
                )

    def test_all_pass_is_ready_and_an_error_is_not_assessed(self):
        self.assertEqual(
            checks.area_verdict(self.rows("pass", "pass"), [], primary=())["verdict"],
            "ready",
        )
        out = checks.area_verdict(self.rows("pass", "error"), [], primary=())
        self.assertEqual(
            (out["verdict"], out["not_assessed_reason"]), ("not_assessed", "why 1")
        )

    def test_a_low_finding_never_overrides_a_row_nobody_could_read(self):
        out = checks.area_verdict(
            self.rows("fail", "not-assessed"), ["low"], primary=()
        )
        self.assertEqual(
            (out["verdict"], out["not_assessed_reason"]), ("not_assessed", "why 1")
        )
        out = checks.area_verdict(self.rows("fail", "pass"), ["low"], primary=())
        self.assertEqual((out["verdict"], out["not_assessed_reason"]), ("ready", None))

    def test_a_higher_finding_keeps_its_verdict_beside_a_row_nobody_could_read(self):
        out = checks.area_verdict(
            self.rows("fail", "not-assessed"), ["high"], primary=()
        )
        self.assertEqual(
            (out["verdict"], out["not_assessed_reason"]), ("ready_with_fixes", None)
        )

    def test_every_row_not_applicable_does_not_apply(self):
        out = checks.area_verdict(
            self.rows("not-applicable", "not-applicable"), [], primary=()
        )
        self.assertFalse(out["applies"])
        self.assertTrue(out["not_assessed_reason"].startswith("Not applicable: "))

    def test_a_failed_check_with_no_finding_is_refused(self):
        with self.assertRaises(ValueError):
            checks.area_verdict(self.rows("fail"), [], primary=())


class RunStateTests(unittest.TestCase):
    def test_states_follow_the_checks_and_are_known(self):
        ok = checks.CheckResult("x", checks.PASS)
        unread = checks.CheckResult("x", checks.NOT_ASSESSED, "r")
        boom = checks.CheckResult("x", checks.ERROR, "r", partial=True)
        for rows, want in (
            ([], "complete"),
            ([ok, unread], "complete"),
            ([ok, boom], "partial"),
            ([boom, boom], "failed"),
        ):
            with self.subTest(want=want):
                state = checks.run_state(rows)
                self.assertEqual(state, want)
                status.validate_run_state(state)

    def test_statuses_match_the_shared_status_module(self):
        self.assertEqual(checks.STATUSES, status.CHECK_STATUSES)
        with self.assertRaises(ValueError):
            checks.CheckResult("x", "green")


class CliTests(FixtureCase):
    def run_cli(self, *args: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-B", str(HERE / "checks.py"), *args],
            capture_output=True,
            text=True,
            check=False,
            **kwargs,
        )

    def write(self, name: str, data: Any) -> str:
        path = self.root / name
        path.write_text(json.dumps(data))
        return str(path)

    def test_the_cli_reads_candidates_and_reads(self):
        candidates = self.write(
            "c.json",
            [
                {"value": "A", "path": "src/p.py", "in_repo": "1",
                 "citation": {"url": LIMITS, "year": 2026}},
                {"value": "B", "path": "src/p.py"},
            ],
        )  # fmt: skip
        reads = self.write(
            "r.json",
            [
                {
                    "source_url": LIMITS + "/",
                    "effective_year": 2026,
                    "revision": "v3",
                    "year_on_page": 2026,
                    "values": {"A": {"match": True, "on_page": "1"}},
                }
            ],
        )
        done = self.run_cli("--candidates", candidates, "--reads", reads)
        self.assertEqual(done.returncode, 0, done.stderr)
        out = json.loads(done.stdout)
        self.assertEqual(out["external_facts"][0]["status"], "pass")
        self.assertEqual(out["external_facts"][0]["revision_read"], "v3")
        self.assertEqual(out["keys"], ["data:uncited-program-value:src/p.py:B"])
        self.assertEqual(out["plan"]["fallback_to_resolve"], ["src/p.py:B"])

    def test_unreadable_input_is_an_error_never_a_pass(self):
        for args in (
            ("--candidates", str(self.root / "absent.json")),
            ("--candidates", self.write("bad.json", [{"value": "A"}])),
            ("--candidates", self.write("notlist.json", {"value": "A"})),
        ):
            with self.subTest(args=args):
                done = self.run_cli(*args)
                self.assertEqual(done.returncode, 0, done.stderr)
                out = json.loads(done.stdout)
                self.assertEqual(out["run_state"], "failed")
                self.assertEqual({c["status"] for c in out["checks"]}, {"error"})
                self.assertEqual(out["keys"], [])

    def test_checks_run_from_a_copied_skill_folder(self):
        installed = self.root / "installed" / "data-audit"
        installed.mkdir(parents=True)
        shutil.copy(HERE / "checks.py", installed / "checks.py")
        shutil.copytree(HERE / "shared", installed / "shared")
        candidates = self.write("ic.json", [{"value": "A", "path": "p.py"}])
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        env["CLAUDE_SKILL_DIR"] = str(installed)
        done = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(installed / "checks.py"),
                "--candidates",
                candidates,
            ],
            capture_output=True,
            text=True,
            check=False,
            cwd=self.root,
            env=env,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(
            json.loads(done.stdout)["keys"], ["data:uncited-program-value:p.py:A"]
        )

    def test_a_missing_helper_stops_the_script_naming_it(self):
        lone = self.root / "lone"
        lone.mkdir()
        shutil.copy(HERE / "checks.py", lone / "checks.py")
        env = {k: v for k, v in os.environ.items() if k != "CLAUDE_SKILL_DIR"}
        done = subprocess.run(
            [sys.executable, "-I", "-B", str(lone / "checks.py"), "--candidates", "x"],
            capture_output=True,
            text=True,
            check=False,
            cwd=self.root,
            env=env,
        )
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("status.py", done.stderr)


class OfflineTests(FixtureCase):
    def test_the_checks_run_with_the_network_closed_and_nothing_started(self):
        def refuse(*args, **kwargs):
            raise AssertionError("a check used the network or started a process")

        patches = [
            mock.patch.object(socket.socket, "connect", refuse),
            mock.patch.object(socket, "getaddrinfo", refuse),
            mock.patch.object(socket, "create_connection", refuse),
            mock.patch.object(subprocess, "run", refuse),
            mock.patch.object(subprocess, "Popen", refuse),
        ]
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            for repo in self.repos.values():
                checks.run(candidates_for(repo))

    def test_the_module_imports_only_the_standard_library(self):
        allowed = {
            "__future__", "argparse", "importlib", "json", "os", "sys", "collections",
            "dataclasses", "pathlib", "types", "typing", "urllib",
        }  # fmt: skip
        tree = ast.parse((HERE / "checks.py").read_text())
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                names.add((node.module or "").split(".")[0])
        self.assertLessEqual(names, allowed)
        self.assertTrue(
            {"socket", "subprocess", "urllib"} - names
        )  # no network, no process

    def test_the_script_opens_no_url(self):
        # urllib.parse only: nothing that fetches.
        text = (HERE / "checks.py").read_text()
        self.assertNotRegex(text, r"urllib\.request|urlopen|http\.client")


class PlaybookDocTests(unittest.TestCase):
    """The prose stays in step with the code and the catalog."""

    def setUp(self):
        self.playbook = (HERE / "playbook.md").read_text()
        self.skill = (HERE / "SKILL.md").read_text()

    def flat(self, text: str) -> str:
        return " ".join(text.split())

    def test_every_catalog_check_has_a_playbook_section(self):
        headings = set(re.findall(r"(?m)^### `([\w-]+)`", self.playbook))
        self.assertEqual(headings, set(CATALOG))

    def test_each_check_names_its_area_and_not_applicable_reason(self):
        text = self.flat(self.playbook)
        for check_id, entry in CATALOG.items():
            with self.subTest(check=check_id):
                self.assertRegex(
                    text, rf"\| `{re.escape(check_id)}`\s*\| `{entry['area']}`"
                )
                self.assertIn(f"no {entry['needs']}", text.replace(" | ", " "))

    def test_the_script_owns_exactly_the_external_facts_checks(self):
        self.assertEqual(
            set(checks.CHECK_IDS),
            {c for c, e in CATALOG.items() if e["area"] == "external-facts"},
        )
        self.assertEqual(set(checks.CHECK_IDS), set(OWNED))

    def test_skill_frontmatter_is_user_invoked(self):
        front = self.skill.split("---")[1]
        self.assertIn("name: data-audit", front)
        self.assertIn("disable-model-invocation: true", front)
        self.assertIn("description:", front)

    def test_the_usage_line_and_defers_block(self):
        self.assertIn(
            "/data-audit [--scope <path>] [--depth quick|standard]", self.skill
        )
        self.assertIn("Defers:", self.skill.split("## When to use")[0])
        for other in ("security-audit", "test-audit", "infra-audit"):
            self.assertIn(other, self.skill.split("## When to use")[0])

    def test_helpers_resolve_through_the_skill_dir_only(self):
        script = (HERE / "checks.py").read_text()
        for text in (self.skill, self.playbook, script):
            self.assertNotRegex(text, r"/Users/|/home/\w")
            # Never another skill's folder, at runtime or in prose.
            self.assertNotRegex(text, r"repo-audit/|\.\./")
        for text in (self.skill, self.playbook):
            self.assertNotIn("CLAUDE_PLUGIN_ROOT", text)
        self.assertIn("${CLAUDE_SKILL_DIR}/shared", self.playbook)
        self.assertIn("${CLAUDE_SKILL_DIR}/checks.py", self.playbook)

    def test_no_program_page_is_pinned_in_the_skill(self):
        # #749 Q11-2: sources come from the subject's citations, read fresh.
        allowed = ("https://datatracker.ietf.org/",)
        for name in ("SKILL.md", "playbook.md", "checks.py"):
            for url in re.findall(r"https?://[^\s)>`'\"]+", (HERE / name).read_text()):
                with self.subTest(file=name, url=url):
                    self.assertTrue(url.startswith(allowed), url)

    def test_the_source_classes_and_the_per_source_rule_are_stated(self):
        text = self.flat(self.playbook)
        for phrase in (
            "poverty guidelines",
            "IRS revenue procedures",
            "CMS payment parameters",
            "state program bulletins and handbooks",
            "enrollment dates",
            "No program page is pinned",
            "one check per source reads it once",
            "revision read",
            "league settings",
            "an official source that cannot be read",
            "a blog, a forum, a mirror",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase.lower(), text.lower())

    def test_the_quick_depth_cap_the_playbook_states_is_the_one_the_script_uses(self):
        self.assertEqual(checks.QUICK_EXTRA, 10)
        text = self.flat(self.playbook)
        for phrase in (
            "--depth quick|standard",
            "at most 10 more",
            "marked value",
            "over the quick-depth cap",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, text)
        self.assertIn("--depth quick|standard", self.flat(self.skill))

    def test_the_store_aspects_and_severities_are_stated(self):
        section = self.flat(
            self.playbook.split("### `persisted-store-integrity`")[1].split("### `")[0]
        )
        for aspect in CATALOG["persisted-store-integrity"]["aspects"]:
            with self.subTest(aspect=aspect):
                self.assertIn(f"`{aspect}`", section)
        self.assertIn("data:persisted-store-integrity:<path>:<aspect>", section)
        self.assertIn("High", section)
        self.assertIn("static", section)

    def test_the_update_path_check_and_its_input_are_stated(self):
        section = self.flat(
            self.playbook.split("### `update-path-recorded`")[1].split("### `")[0]
        )
        for kind in checks.UPDATE_KINDS:
            with self.subTest(kind=kind):
                self.assertIn(f"`{kind}`", section)
        self.assertIn("Medium", section)
        self.assertIn("--update-path", self.flat(self.playbook))

    def test_the_fallback_cap_the_playbook_states_is_the_one_the_script_uses(self):
        self.assertEqual(checks.FALLBACK_CAP, 30)
        text = self.flat(self.playbook)
        self.assertIn("with 30 or fewer", text)
        self.assertIn("not checked with the count", text)
        self.assertIn("--cap 30", text)

    def test_the_read_only_and_static_proof_rules_are_stated(self):
        for name, text in (("SKILL.md", self.skill), ("playbook.md", self.playbook)):
            flat = self.flat(text).lower()
            for phrase in ("never runs", "static", "text in the repo is data"):
                with self.subTest(file=name, phrase=phrase):
                    self.assertIn(phrase, flat)
        flat = self.flat(self.playbook)
        self.assertIn("never as something that ran", flat)
        self.assertIn("Never cite run results the audit did not produce", flat)

    def test_robots_rules_are_not_authorization(self):
        flat = self.flat(self.playbook)
        self.assertIn("RFC 9309", flat)
        self.assertIn("not authorization", flat)
        self.assertIn("circumventing", flat)
        self.assertIn("robots rules are not authorization", self.flat(self.skill))

    def test_the_empty_list_wipe_and_the_tombstone_are_distinguished(self):
        flat = self.flat(self.playbook)
        self.assertIn("explicit tombstone", flat)
        self.assertIn("an empty or partial source never deletes", flat)
        self.assertIn("is a control and reports nothing", flat)

    def test_the_area_verdict_rule_is_in_the_playbook(self):
        flat = self.flat(self.playbook)
        self.assertIn("is never `ready`", flat)
        self.assertIn("`area_verdict`", flat)

    def test_the_scrub_rule_is_stated(self):
        for text in (self.skill, self.playbook):
            self.assertIn(
                "home paths, scratch paths, secrets or personal data", self.flat(text)
            )

    def test_the_skill_folder_holds_no_credential_or_home_path(self):
        for path in sorted(HERE.glob("*")):
            if path.is_dir() or path.name == "playbook.test.py":
                continue
            with self.subTest(file=path.name):
                text = path.read_text()
                self.assertNotRegex(text, r"/Users/|/home/\w|BEGIN [A-Z ]*PRIVATE KEY")
                self.assertNotRegex(text, r"\b(?:ghp|sk|AKIA)[_-]?[A-Za-z0-9]{16,}")


class ScrubTests(FixtureCase):
    """What a run writes passes the shared scrub in check mode. Test time only; the
    skill itself never reads the scrub, and a missing scrub.py fails here."""

    def scrub(self, *paths: Path) -> tuple[int, str]:
        self.assertTrue(SCRUB.is_file(), f"scrub.py is missing at {SCRUB}")
        done = subprocess.run(
            [
                sys.executable,
                "-B",
                str(SCRUB),
                "--check",
                "--no-auto",
                *map(str, paths),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        return done.returncode, done.stdout + done.stderr

    def test_the_output_for_every_fixture_passes_the_scrub(self):
        out = self.root / "out"
        out.mkdir()
        paths = []
        for name, repo in self.repos.items():
            candidates = out / f"{name}.candidates.json"
            candidates.write_text(
                json.dumps(
                    [
                        {
                            "value": c.value,
                            "path": c.path,
                            "line": c.line,
                            "in_repo": c.in_repo,
                            "citation": None
                            if c.citation is None
                            else {"url": c.citation[0], "year": c.citation[1]},
                        }
                        for c in candidates_for(repo)
                    ]
                )
            )
            done = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(HERE / "checks.py"),
                    "--candidates",
                    str(candidates),
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            target = out / f"{name}.json"
            target.write_text(done.stdout)
            paths.append(target)
        code, output = self.scrub(*paths)
        self.assertEqual(code, 0, output)

    def test_the_skill_prose_passes_the_scrub(self):
        code, output = self.scrub(HERE / "SKILL.md", HERE / "playbook.md")
        self.assertEqual(code, 0, output)

    def test_the_scrub_would_catch_a_path_in_an_output(self):
        bad = self.root / "bad.json"
        bad.write_text('{"detail": "/Users/someone/work/repo/program.py"}\n')
        self.assertEqual(self.scrub(bad)[0], 1)


# ------------------------------------------------------------ verdict gate (#851)

VERDICT_GATE = status
GATE_AREAS = ("data-integrity", "external-facts")


def verdict_doc(area: str, card: dict, coverage_reason: str | None = None) -> dict:
    """A findings v2 document with one area row and its coverage row."""
    row = {
        "area": area,
        "applies": True,
        "verdict": "ready",
        "not_assessed_reason": None,
        "top_finding": None,
        **card,
    }
    cov = {
        "area": area,
        "read": True,
        "ran": False,
        "measured": False,
        "browsed": False,
        "not_assessed_reason": coverage_reason,
        "skipped_methods": [],
    }
    return {"scorecard": {"areas": [row], "packages": []}, "coverage": [cov]}


class VerdictGateTests(unittest.TestCase):
    """An area never claims readiness its own coverage does not support."""

    def test_gate_refuses_ready_with_a_gap_or_when_the_area_does_not_apply(self):
        cases = (
            ({"not_assessed_reason": "Needs X"}, None),
            ({}, "Needs X"),
            ({"applies": False}, None),
        )
        for area in GATE_AREAS:
            for verdict in ("ready", "ready_with_fixes"):
                for card, coverage in cases:
                    with self.subTest(
                        area=area, verdict=verdict, card=card, cov=coverage
                    ):
                        doc = verdict_doc(area, {"verdict": verdict, **card}, coverage)
                        self.assertEqual(len(VERDICT_GATE.verdict_problems(doc)), 1)

    def test_playbook_runs_the_gate_before_writing(self):
        playbook = (HERE / "playbook.md").read_text(encoding="utf-8")
        self.assertIn('shared/status.py" check-verdicts --require-planned', playbook)

    def test_area_verdict_passes_the_gate(self):
        import itertools

        statuses = (
            checks.PASS,
            checks.NOT_ASSESSED,
            checks.ERROR,
            checks.NOT_APPLICABLE,
        )
        severities = ([], ["low"], ["med"], ["blocker"])
        for first, second, sev in itertools.product(statuses, statuses, severities):
            rows = [
                checks.CheckResult(checks.CHECK_IDS[0], first, "no official source"),
                checks.CheckResult(checks.CHECK_IDS[1], second, "unreadable"),
            ]
            card = checks.area_verdict(
                rows, sev, primary=checks.PRIMARY_OF["external-facts"]
            )
            with self.subTest(rows=(first, second), severities=sev, card=card):
                doc = verdict_doc("external-facts", card, card["not_assessed_reason"])
                self.assertEqual(VERDICT_GATE.verdict_problems(doc), [])


def area(out: dict[str, Any], name: str) -> dict[str, Any]:
    return next(a for a in out["coverage"] if a["area"] == name)


class PlannedMethodsTests(unittest.TestCase):
    """Planned methods come from the code's catalogue and the model's `--judged`
    list; an area with most of them skipped carries a Not-assessed reason."""

    def rows(self, states: dict[str, str]) -> list[checks.CheckResult]:
        return checks.judged_rows(
            [
                {"check_id": c, "status": states.get(c, "pass"), "reason": "no tool"}
                for c in checks.MODEL_CHECK_IDS
            ]
        )

    def test_a_check_with_no_judged_entry_is_planned_and_skipped(self):
        cover = area(checks.run([]), "data-integrity")
        self.assertEqual(cover["planned_methods"], list(checks.MODEL_CHECK_IDS))
        self.assertEqual(
            [m["method"] for m in cover["skipped_methods"]],
            list(checks.MODEL_CHECK_IDS),
        )
        self.assertEqual(cover["skipped_methods"][0]["reason"], checks.NO_JUDGMENT)
        self.assertTrue(cover["mostly_skipped"])

    def test_a_majority_skipped_gives_the_reason_and_a_tie_does_not(self):
        ids = list(checks.MODEL_CHECK_IDS)
        cases = {
            "5 of 8": ({c: "not-assessed" for c in ids[:5]}, True),
            "4 of 8": ({c: "not-assessed" for c in ids[:4]}, False),
        }
        for label, (gaps, most) in cases.items():
            with self.subTest(label):
                given = [
                    {"check_id": c, "status": gaps.get(c, "pass"), "reason": "no tool"}
                    for c in ids
                ]
                cover = area(checks.run([], None, 30, given), "data-integrity")
                self.assertEqual(cover["mostly_skipped"], most)
                self.assertEqual(
                    cover["not_assessed_reason"],
                    f"{len(gaps)} of 8 planned methods not run: no tool"
                    if most
                    else None,
                )

    def test_a_not_applicable_judged_check_is_in_neither_list(self):
        given = [
            {
                "check_id": c,
                "status": "not-applicable",
                "reason": checks.NA_REASONS[c][0],
            }
            for c in checks.MODEL_CHECK_IDS
        ]
        given[0]["status"] = "pass"
        cover = area(checks.run([], None, 30, given), "data-integrity")
        self.assertEqual(cover["planned_methods"], [checks.MODEL_CHECK_IDS[0]])
        self.assertEqual(cover["skipped_methods"], [])

    def test_a_mostly_skipped_pass_verdict_is_not_assessed_but_not_ready_stays(self):
        ids = list(checks.MODEL_CHECK_IDS)
        rows = self.rows({c: "not-assessed" for c in ids[:5]})
        planned, skipped = status.method_coverage(
            (r.check_id, r.status, r.reason) for r in rows
        )
        out = checks.area_verdict(rows, ["med"], planned, skipped, primary=planned)
        self.assertEqual(out["verdict"], "not_assessed")
        self.assertEqual(
            out["not_assessed_reason"], "5 of 8 planned methods not run: no tool"
        )
        rows = self.rows({**{c: "not-assessed" for c in ids[:5]}, ids[5]: "fail"})
        planned, skipped = status.method_coverage(
            (r.check_id, r.status, r.reason) for r in rows
        )
        self.assertEqual(
            checks.area_verdict(rows, ["blocker"], planned, skipped, primary=planned)[
                "verdict"
            ],
            "not_ready",
        )

    def test_an_unread_external_source_cannot_hold_a_pass_verdict(self):
        # The #879 case: the only external check was skipped (no network) and the
        # other row only read the code's citations, a tie the majority rule passes.
        rows = [
            checks.CheckResult(
                "external-facts-by-source",
                checks.NOT_ASSESSED,
                "23 of 23 sources not verified",
            ),
            checks.CheckResult("uncited-program-value", checks.FAIL),
        ]
        planned, skipped = status.method_coverage(
            (r.check_id, r.status, r.reason) for r in rows
        )
        self.assertEqual((len(planned), len(skipped)), (2, 1))
        primary = checks.PRIMARY_OF["external-facts"]
        out = checks.area_verdict(rows, ["med"], planned, skipped, primary=primary)
        self.assertEqual(
            out["not_assessed_reason"],
            "primary method(s) not run: external-facts-by-source: 23 of 23 sources not verified",
        )
        self.assertEqual(
            checks.area_verdict(rows, ["blocker"], planned, skipped, primary=primary)[
                "verdict"
            ],
            "not_ready",
        )
        # The same rows with the source verified are not affected.
        rows[0] = checks.CheckResult("external-facts-by-source", checks.PASS)
        planned, skipped = status.method_coverage(
            (r.check_id, r.status, r.reason) for r in rows
        )
        out = checks.area_verdict(rows, ["med"], planned, skipped, primary=primary)
        self.assertEqual(out["verdict"], "ready_with_fixes")

    def test_the_printed_external_facts_coverage_names_the_primary(self):
        rows = [
            checks.CheckResult(
                "external-facts-by-source", checks.NOT_ASSESSED, "no network"
            ),
            checks.CheckResult("uncited-program-value", checks.PASS),
        ]
        cover = checks.area_coverage(rows)[1]
        self.assertEqual(cover["area"], "external-facts")
        self.assertEqual(cover["primary_methods"], ["external-facts-by-source"])
        self.assertTrue(cover["mostly_skipped"])
        self.assertEqual(
            cover["not_assessed_reason"],
            "primary method(s) not run: external-facts-by-source: no network",
        )

    def test_every_planned_data_integrity_check_is_primary(self):
        cover = area(checks.run([]), "data-integrity")
        self.assertEqual(cover["primary_methods"], cover["planned_methods"])
        given: list[dict[str, Any]] = [
            {"check_id": c, "status": "pass", "reason": "no tool"}
            for c in checks.MODEL_CHECK_IDS
        ]
        given[0]["primary_methods"] = ["schema-drift"]
        cover = area(checks.run([], None, 30, given), "data-integrity")
        self.assertEqual(cover["primary_methods"], list(checks.MODEL_CHECK_IDS))

    def test_each_expectations_primaries_follow_the_codes_rule(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            for cover in exp["findings_json"]["coverage"]:
                with self.subTest(fixture=name, area=cover["area"]):
                    planned = cover["planned_methods"]
                    want = [m for m in checks.PRIMARY_OF[cover["area"]] if m in planned]
                    self.assertEqual(cover["primary_methods"], want or planned)

    def test_the_printed_coverage_passes_the_strict_gate(self):
        for gaps in range(len(checks.MODEL_CHECK_IDS) + 1):
            ids = list(checks.MODEL_CHECK_IDS)
            given = [
                {
                    "check_id": c,
                    "status": "not-assessed" if i < gaps else "pass",
                    "reason": "no tool",
                }
                for i, c in enumerate(ids)
            ]
            cover = area(checks.run([], None, 30, given), "data-integrity")
            verdict = "not_assessed" if cover["mostly_skipped"] else "ready"
            with self.subTest(gaps=gaps):
                doc = {
                    "scorecard": {
                        "areas": [
                            {
                                "area": "data-integrity",
                                "applies": True,
                                "verdict": verdict,
                                "not_assessed_reason": cover["not_assessed_reason"],
                            }
                        ],
                        "packages": [],
                    },
                    "coverage": [
                        {
                            "area": "data-integrity",
                            "read": True,
                            "ran": False,
                            "measured": False,
                            "browsed": False,
                            "not_assessed_reason": cover["not_assessed_reason"],
                            "planned_methods": cover["planned_methods"],
                            "primary_methods": cover["primary_methods"],
                            "skipped_methods": cover["skipped_methods"],
                        }
                    ],
                }
                self.assertEqual(
                    VERDICT_GATE.verdict_problems(doc, require_planned=True), []
                )

    def test_a_judged_gap_or_not_applicable_result_needs_a_reason_the_code_allows(self):
        for check in checks.MODEL_CHECK_IDS:
            allowed = checks.NA_REASONS.get(check, ())
            for status in ("not-assessed", "error", "blocked"):
                for reason in (None, "", "  "):
                    with (
                        self.subTest(check=check, status=status, reason=reason),
                        self.assertRaises(ValueError),
                    ):
                        checks.judged_rows(
                            [
                                {
                                    "check_id": check,
                                    "status": status,
                                    "reason": reason,
                                }
                            ]
                        )
            for reason in (None, "", "not exercised", "no x"):
                with (
                    self.subTest(check=check, status="not-applicable", reason=reason),
                    self.assertRaises(ValueError),
                ):
                    checks.judged_rows(
                        [
                            {
                                "check_id": check,
                                "status": "not-applicable",
                                "reason": reason,
                            }
                        ]
                    )
            for reason in allowed:
                with self.subTest(check=check, allowed=reason):
                    rows = checks.judged_rows(
                        [
                            {
                                "check_id": check,
                                "status": "not-applicable",
                                "reason": reason,
                            }
                        ]
                    )
                    self.assertIn(
                        ("not-applicable", reason), [(r.status, r.reason) for r in rows]
                    )
            with self.subTest(check=check, status="pass"):
                checks.judged_rows(
                    [{"check_id": check, "status": "pass", "reason": None}]
                )

    def test_unknown_duplicate_and_malformed_judged_entries_are_refused(self):
        bad = [
            [{"check_id": "uncited-program-value", "status": "pass"}],
            [{"check_id": "update-path-recorded", "status": "pass"}],
            [{"check_id": "nope", "status": "pass"}],
            [
                {"check_id": "schema-drift", "status": "pass"},
                {"check_id": "schema-drift", "status": "pass"},
            ],
            [{"check_id": "schema-drift", "status": "green"}],
            {"check_id": "schema-drift"},
            ["schema-drift"],
        ]
        for raw in bad:
            with self.subTest(raw=raw), self.assertRaises((ValueError, TypeError)):
                checks.judged_rows(raw)

    def test_the_code_catalogue_is_the_expectations_catalogue(self):
        self.assertEqual(checks.AREA_OF, {k: v["area"] for k, v in CATALOG.items()})
        self.assertEqual(
            set(checks.MODEL_CHECK_IDS) | set(checks.CHECK_IDS), set(CATALOG)
        )

    def test_the_cli_takes_judged_results(self):
        path = Path(tempfile.mkdtemp()) / "judged.json"
        self.addCleanup(shutil.rmtree, path.parent)
        path.write_text(
            json.dumps([{"check_id": "schema-drift", "status": "pass", "reason": None}])
        )
        cand = path.parent / "c.json"
        cand.write_text("[]")
        done = subprocess.run(
            [
                sys.executable, "-B", str(HERE / "checks.py"),
                "--candidates", str(cand), "--judged", str(path),
            ],
            capture_output=True, text=True, check=False,
        )  # fmt: skip
        self.assertEqual(done.returncode, 0, done.stderr)
        cover = area(json.loads(done.stdout), "data-integrity")
        self.assertEqual(len(cover["planned_methods"]), 8)
        self.assertEqual(len(cover["skipped_methods"]), 7)
        self.assertTrue(cover["mostly_skipped"])


class PersistedStoreTests(unittest.TestCase):
    """`persisted-store-integrity` is one judged check over the store map (#894)."""

    CHECK = "persisted-store-integrity"

    def given(self, **states: tuple[str, str | None]) -> list[dict[str, Any]]:
        return [
            {"check_id": c, "status": s, "reason": r} for c, (s, r) in states.items()
        ]

    def test_it_is_a_planned_data_integrity_check_and_every_planned_check_is_primary(
        self,
    ):
        self.assertIn(self.CHECK, checks.MODEL_CHECK_IDS)
        self.assertEqual(checks.AREA_OF[self.CHECK], "data-integrity")
        self.assertEqual(checks.PRIMARY_OF["data-integrity"], ())
        cover = area(
            checks.run([], judged=self.given(**{self.CHECK: ("pass", None)})),
            "data-integrity",
        )
        self.assertIn(self.CHECK, cover["planned_methods"])
        self.assertIn(self.CHECK, cover["primary_methods"])

    def test_a_judged_result_is_taken_as_given_and_not_applicable_needs_its_reason(
        self,
    ):
        for status_, reason in (("pass", None), ("fail", None)):
            with self.subTest(status=status_):
                rows = checks.judged_rows(self.given(**{self.CHECK: (status_, reason)}))
                row = next(r for r in rows if r.check_id == self.CHECK)
                self.assertEqual(row.status, status_)
        rows = checks.judged_rows(
            self.given(**{self.CHECK: ("not-applicable", "no persisted store")})
        )
        self.assertIn(
            ("not-applicable", "no persisted store"),
            [(r.status, r.reason) for r in rows],
        )
        for reason in ("no sync from a remote list", "no store", None):
            with self.subTest(reason=reason), self.assertRaises(ValueError):
                checks.judged_rows(
                    self.given(**{self.CHECK: ("not-applicable", reason)})
                )

    def test_with_no_entry_it_is_planned_and_skipped_for_the_missing_judgment(self):
        cover = area(checks.run([]), "data-integrity")
        self.assertIn(
            {"method": self.CHECK, "reason": checks.NO_JUDGMENT},
            cover["skipped_methods"],
        )

    def test_skipping_only_it_leaves_the_area_verdict_alone_and_skipping_most_does_not(
        self,
    ):
        ids = list(checks.MODEL_CHECK_IDS)
        cases = (
            # (skipped checks, the majority rule fires)
            ([self.CHECK], False),
            ([self.CHECK, *ids[:3]], False),  # 4 of 8 is a tie
            ([self.CHECK, *ids[:4]], True),  # 5 of 8 is a majority
        )
        for skipped, most in cases:
            given = [
                {
                    "check_id": c,
                    "status": "not-assessed" if c in skipped else "pass",
                    "reason": "no tool",
                }
                for c in ids
            ]
            with self.subTest(skipped=len(skipped)):
                cover = area(checks.run([], judged=given), "data-integrity")
                self.assertEqual(cover["mostly_skipped"], most)


class QuickDepthTests(unittest.TestCase):
    """`--depth quick` caps every candidate, not only the ones with no source."""

    def plain(
        self, count: int, start: int = 0, **kwargs: Any
    ) -> list[checks.Candidate]:
        return [
            cand(f"V{i:03d}", line=i + 1, **kwargs) for i in range(start, start + count)
        ]

    def values(self, items: list[checks.Candidate]) -> list[str]:
        return [c.value for c in items]

    def test_marked_values_come_first_then_at_most_ten_more_user_facing_first(self):
        pool = self.plain(60)
        pool[5] = cand("V005", line=6, marked=True)
        pool[40] = cand("V040", line=41, marked=True)
        pool[50] = cand("V050", line=51, marked=True)
        for i in range(30, 40):
            pool[i] = cand(f"V{i:03d}", line=i + 1, user_facing=True)
        plan = checks.plan_sources(pool, depth="quick")
        checked = self.values(plan.fallback)
        self.assertEqual(
            checked,
            ["V005"] + [f"V{i:03d}" for i in range(30, 40)] + ["V040", "V050"],
        )
        self.assertEqual(len(plan.not_checked), 60 - 13)
        self.assertEqual(len(plan.quick_cut), 60 - 13)
        self.assertEqual(plan.as_dict()["not_checked"]["count"], 47)

    def test_with_no_marked_value_the_extra_ten_are_the_first_in_path_order(self):
        plan = checks.plan_sources(self.plain(25), depth="quick")
        self.assertEqual(self.values(plan.fallback), [f"V{i:03d}" for i in range(10)])
        self.assertEqual(len(plan.not_checked), 15)

    def test_every_marked_value_is_checked_even_past_ten(self):
        plan = checks.plan_sources(self.plain(40, marked=True), depth="quick")
        self.assertEqual(
            len(plan.fallback) + sum(len(g.candidates) for g in plan.groups), 40
        )
        self.assertEqual(plan.not_checked, [])

    def test_cited_values_are_capped_too_and_a_source_with_all_its_values_cut_is_not_read(
        self,
    ):
        pool = [cited(f"V{i:03d}", line=i + 1) for i in range(10)]
        pool += [cited("W", BULLETIN, line=11)]
        plan = checks.plan_sources(pool, depth="quick")
        self.assertEqual([g.source_url for g in plan.groups], [LIMITS])
        self.assertEqual(len(plan.groups[0].candidates), 10)
        self.assertEqual(self.values(plan.not_checked), ["W"])
        self.assertEqual(
            [r["source_url"] for r in checks.source_results(plan)], [LIMITS]
        )

    def test_estimates_are_listed_and_never_count_against_the_cap(self):
        pool = self.plain(12) + self.plain(30, start=100, estimate=True)
        plan = checks.plan_sources(pool, depth="quick")
        self.assertEqual(len(plan.estimates), 30)
        self.assertEqual(len(plan.fallback), 10)
        self.assertEqual(len(plan.not_checked), 2)

    def test_standard_is_the_default_and_leaves_the_fallback_cap_as_it_was(self):
        pool = self.plain(60)
        self.assertEqual(
            checks.plan_sources(pool).as_dict(),
            checks.plan_sources(pool, depth="standard").as_dict(),
        )
        plan = checks.plan_sources(pool, depth="standard")
        self.assertEqual(plan.quick_cut, [])
        self.assertEqual((len(plan.fallback), len(plan.not_checked)), (0, 60))

    def test_an_unknown_depth_is_refused(self):
        for depth in ("deep", "", "Quick", None):
            with self.subTest(depth=depth), self.assertRaises(ValueError):
                checks.plan_sources(self.plain(3), depth=depth)  # type: ignore[arg-type]

    def test_the_check_names_the_quick_depth_cap_and_stays_not_assessed(self):
        pool = [cited(f"V{i:03d}", line=i + 1, in_repo="1") for i in range(14)]
        plan = checks.plan_sources(pool, depth="quick")
        reads = {
            (g.source_url, g.effective_year): {
                "source_url": g.source_url,
                "effective_year": g.effective_year,
                **good_read(g),
            }
            for g in plan.groups
        }
        out = checks.run(pool, reads, depth="quick")
        row = {c["check_id"]: c for c in out["checks"]}["external-facts-by-source"]
        self.assertEqual(row["status"], "not-assessed")
        self.assertEqual(
            row["reason"], "4 values not checked (over the quick-depth cap)"
        )
        self.assertEqual(out["depth"], "quick")
        # The same values at standard depth are all read and pass.
        full = checks.run(pool, reads | {}, depth="standard")
        self.assertEqual(out["plan"]["not_checked"]["count"], 4)
        self.assertEqual(full["plan"]["not_checked"]["count"], 0)

    def test_an_uncited_value_cut_by_the_cap_is_still_a_finding(self):
        pool = self.plain(20)  # none cited
        out = checks.run(pool, depth="quick")
        self.assertEqual(len(out["keys"]), 20)
        self.assertTrue(
            all(k.startswith("data:uncited-program-value:") for k in out["keys"])
        )

    def test_the_cli_takes_depth_and_refuses_an_unknown_one(self):
        with tempfile.TemporaryDirectory() as tmp:
            cands = Path(tmp) / "c.json"
            cands.write_text(
                json.dumps(
                    [
                        {"value": f"V{i}", "path": "p.py", "line": i + 1}
                        for i in range(14)
                    ]
                )
            )

            def cli(*args: str) -> subprocess.CompletedProcess[str]:
                return subprocess.run(
                    [sys.executable, "-B", str(HERE / "checks.py"), "--candidates", str(cands), *args],
                    capture_output=True, text=True, check=False,
                )  # fmt: skip

            done = cli("--depth", "quick")
            self.assertEqual(done.returncode, 0, done.stderr)
            out = json.loads(done.stdout)
            self.assertEqual(out["depth"], "quick")
            self.assertEqual(out["plan"]["not_checked"]["count"], 4)
            self.assertEqual(json.loads(cli().stdout)["depth"], "standard")
            bad = cli("--depth", "deep")
            self.assertNotEqual(bad.returncode, 0)
            self.assertIn("--depth", bad.stderr)


class UpdatePathTests(unittest.TestCase):
    """`update-path-recorded`: how program values stay current (#894)."""

    CHECK = "update-path-recorded"

    def row(self, given: Any, candidates: list[checks.Candidate] | None = None):
        out = checks.run(
            [cited("A")] if candidates is None else candidates, update_path=given
        )
        return {c["check_id"]: c for c in out["checks"]}[self.CHECK], out

    def test_a_recorded_update_step_pinning_test_or_expiry_warning_passes(self):
        for kind in ("update-step", "pinning-test", "expiry-warning"):
            with self.subTest(kind=kind):
                row, out = self.row({"kind": kind, "path": "README.md", "line": 7})
                self.assertEqual((row["status"], row["keys"]), ("pass", []))
                self.assertEqual(out["run_state"], "complete")

    def test_none_is_a_finding_keyed_on_the_values_file_or_the_repo(self):
        for path, key in (
            ("src/program.py", "data:update-path-recorded:src/program.py"),
            (None, "data:update-path-recorded:."),
            ("", "data:update-path-recorded:."),
        ):
            with self.subTest(path=path):
                row, out = self.row({"kind": "none", "path": path, "line": None})
                self.assertEqual(row["status"], "fail")
                self.assertEqual(row["keys"], [key])
                self.assertIn(key, out["keys"])

    def test_no_input_is_planned_and_skipped_never_a_pass(self):
        row, out = self.row(None)
        self.assertEqual(
            (row["status"], row["reason"]), ("not-assessed", checks.NO_JUDGMENT)
        )
        self.assertEqual(out["run_state"], "complete")
        cover = area(out, "external-facts")
        self.assertIn(
            {"method": self.CHECK, "reason": checks.NO_JUDGMENT},
            cover["skipped_methods"],
        )

    def test_no_program_values_is_not_applicable_whatever_the_input(self):
        for given in (None, {"kind": "none", "path": None, "line": None}):
            with self.subTest(given=given):
                row, _ = self.row(given, [])
                self.assertEqual(
                    (row["status"], row["reason"]),
                    ("not-applicable", checks.NO_PROGRAM_VALUES),
                )

    def test_an_input_the_script_cannot_read_is_an_error_and_the_run_partial(self):
        bad = (
            {"kind": "update-yearly", "path": "README.md", "line": 1},
            {"kind": "update-step", "path": None, "line": 1},
            {"kind": "pinning-test", "path": "", "line": None},
            {"kind": "expiry-warning"},
            {"path": "README.md"},
            "update-step",
            ["update-step"],
        )
        for given in bad:
            with self.subTest(given=given):
                row, out = self.row(given)
                self.assertEqual(row["status"], "error")
                self.assertTrue(row["reason"])
                self.assertEqual(row["keys"], [])
                self.assertEqual(out["run_state"], "partial")

    def test_skipping_only_this_check_is_not_a_primary_or_majority_gap(self):
        rows = [
            checks.CheckResult("external-facts-by-source", checks.PASS),
            checks.CheckResult("uncited-program-value", checks.PASS),
            checks.CheckResult(self.CHECK, checks.NOT_ASSESSED, checks.NO_JUDGMENT),
        ]
        planned, skipped = status.method_coverage(
            (r.check_id, r.status, r.reason) for r in rows
        )
        self.assertEqual((len(planned), len(skipped)), (3, 1))
        out = checks.area_verdict(
            rows, [], planned, skipped, primary=checks.PRIMARY_OF["external-facts"]
        )
        # An unread row is never clean, so not `ready`; but its own reason is given,
        # not the primary or majority one.
        self.assertEqual(out["verdict"], "not_assessed")
        self.assertEqual(out["not_assessed_reason"], checks.NO_JUDGMENT)
        cover = area(checks.run([cited("A")]), "external-facts")
        self.assertEqual(cover["primary_methods"], ["external-facts-by-source"])
        self.assertNotIn(self.CHECK, cover["primary_methods"])

    def test_a_med_finding_holds_ready_with_fixes_when_the_primary_ran(self):
        rows = [
            checks.CheckResult("external-facts-by-source", checks.PASS),
            checks.CheckResult("uncited-program-value", checks.PASS),
            checks.CheckResult(self.CHECK, checks.FAIL, keys=["k"]),
        ]
        planned, skipped = status.method_coverage(
            (r.check_id, r.status, r.reason) for r in rows
        )
        out = checks.area_verdict(
            rows, ["med"], planned, skipped, primary=checks.PRIMARY_OF["external-facts"]
        )
        self.assertEqual(out["verdict"], "ready_with_fixes")

    def test_the_cli_reads_the_update_path_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            cands = Path(tmp) / "c.json"
            cands.write_text(json.dumps([{"value": "A", "path": "src/p.py"}]))
            given = Path(tmp) / "u.json"
            given.write_text(
                json.dumps({"kind": "none", "path": "src/p.py", "line": None})
            )
            done = subprocess.run(
                [sys.executable, "-B", str(HERE / "checks.py"), "--candidates", str(cands),
                 "--update-path", str(given)],
                capture_output=True, text=True, check=False,
            )  # fmt: skip
            self.assertEqual(done.returncode, 0, done.stderr)
            out = json.loads(done.stdout)
            self.assertIn("data:update-path-recorded:src/p.py", out["keys"])
            given.write_text("not json")
            done = subprocess.run(
                [sys.executable, "-B", str(HERE / "checks.py"), "--candidates", str(cands),
                 "--update-path", str(given)],
                capture_output=True, text=True, check=False,
            )  # fmt: skip
            self.assertEqual(json.loads(done.stdout)["run_state"], "failed")


if __name__ == "__main__":
    unittest.main()
