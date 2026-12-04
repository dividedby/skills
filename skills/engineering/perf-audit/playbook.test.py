"""Self-tests for the perf-audit playbook's deterministic rules (checks.py).

Runs the rules over the #759 fixtures' synthetic lab runs and over small inline
cases, without a browser, a benchmark, a model or a network. The statuses, run
states and area verdicts the rules give must match expectations.json; a delta
inside the A/A noise band is inconclusive; a measurement below its floor is Not
assessed; a record without its tool, versions, run count, spread or environment
is refused; no command targets a host that is not loopback.

Needs only the standard library.

Run: python3 -B skills/engineering/perf-audit/playbook.test.py
"""

from __future__ import annotations

import copy
import importlib.util
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import ModuleType
from typing import Any, ClassVar, cast

HERE = Path(__file__).resolve().parent


def load_module(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    cast(SourceFileLoader, spec.loader).exec_module(module)
    return module


# By path: other audit skills have modules named `checks` and `fixtures` too.
checks = load_module("perf_audit_checks_under_test", HERE / "checks.py")
fixtures = load_module(
    "perf_audit_fixtures_for_playbook", HERE / "evals" / "fixtures.py"
)

EXPECTATIONS = json.loads((HERE / "evals" / "expectations.json").read_text())
CATALOG = EXPECTATIONS["checks"]
FIXTURES = EXPECTATIONS["fixtures"]
REASONS = EXPECTATIONS["reasons"]
FIXTURE_NAMES = sorted(FIXTURES)
LAB = "lab-lcp-regression"


def lab_runs(name: str) -> dict[str, list[int]]:
    """The fixture's synthetic lab runs, by measurement id, without running git."""
    for _message, files in fixtures._BUILDERS[name]():
        if "perf/lab-results.json" in files:
            data = json.loads(files["perf/lab-results.json"][0])
            return {
                m["id"]: [r["lcp_ms"] for r in m["runs"]] for m in data["measurements"]
            }
    raise AssertionError(f"{name} has no lab results")


def run_input(name: str) -> dict[str, Any]:
    """The `evaluate` input a run of this fixture would hand the script."""
    exp, runs = FIXTURES[name], lab_runs(name)
    measurements = [
        {
            "id": m["id"],
            "role": m["role"],
            "tool": m["tool"],
            "tool_versions": m["tool_versions"],
            "build": m["build"],
            "cache": m["cache"],
            "runs": runs[m["id"]],
        }
        for m in exp["measurements"]
    ]
    row = next(c for c in exp["checks"] if c["check_id"] == LAB)
    return {
        "budget": exp["inputs"]["budget"],
        "comparisons": [
            {
                "check_id": LAB,
                "klass": "page-load",
                "metric": "lcp_ms",
                "measurements": measurements,
                "static": "static" in row["evidence"],
            }
        ],
        "findings": exp["findings_json"]["findings"],
    }


def row_of(result: dict, check_id: str) -> dict:
    return next(r for r in result["checks"] if r["check_id"] == check_id)


def record(**over: Any) -> dict[str, Any]:
    """A complete page-load record (the first fixture's baseline), then adjusted."""
    base = copy.deepcopy(FIXTURES["lcp-regression"]["measurements"][0])
    base.update(over)
    return base


def comparison(runs: dict[str, list[int]], **over: Any) -> dict[str, Any]:
    """A page-load comparison over {role: runs}, with the other fields filled in."""
    out: dict[str, Any] = {
        "check_id": LAB,
        "klass": "page-load",
        "metric": "lcp_ms",
        "measurements": [
            {
                "id": role,
                "role": role,
                "tool": "lighthouse",
                "tool_versions": {"lighthouse": "1.0.0", "chromium": "2.0.0"},
                "build": "1.0.0",
                "cache": "cold",
                "runs": values,
            }
            for role, values in runs.items()
        ],
    }
    out.update(over)
    return out


def evaluate_one(c: dict[str, Any], **over: Any) -> dict[str, Any]:
    return checks.evaluate({"comparisons": [c], **over})


FIVE = [100, 110, 120, 130, 140]
# Spread (IQR) 20 and median 120 for each set below, so the band is 20 unless a
# test shifts the repeat.
CLEAN = {"baseline": FIVE, "baseline-repeat": FIVE}


class CatalogAgreesWithTheFixtures(unittest.TestCase):
    def test_the_checks_are_the_fixtures_checks_in_order(self):
        result = checks.evaluate(run_input("lcp-regression"))
        self.assertEqual([r["check_id"] for r in result["checks"]], list(CATALOG))

    def test_each_check_is_of_the_kind_the_fixtures_name(self):
        for check_id, spec in CATALOG.items():
            with self.subTest(check_id):
                self.assertEqual(
                    checks.check_kind(check_id),
                    spec["method"],
                )

    def test_the_thresholds_and_lab_only_metrics_are_the_fixtures(self):
        vitals = EXPECTATIONS["web_vitals"]
        self.assertEqual(
            checks.VITALS, {k: v["max"] for k, v in vitals["thresholds"].items()}
        )
        self.assertEqual(list(checks.LAB_ONLY), vitals["lab_only_metrics"])

    def test_the_page_load_floor_and_reasons_are_the_fixtures(self):
        self.assertEqual(
            checks.FLOORS["page-load"]["runs"],
            EXPECTATIONS["floors"]["page-load"]["lab_runs"],
        )
        self.assertEqual(checks.BELOW_FLOOR_REASON["page-load"], REASONS["below-floor"])
        self.assertEqual(checks.INCONCLUSIVE_REASON, REASONS["inconclusive"])
        self.assertEqual(checks.NO_FIELD_REASON, REASONS["no-field-data"])

    def test_each_outcome_maps_to_the_status_the_fixtures_give(self):
        for outcome, status in EXPECTATIONS["outcomes"].items():
            with self.subTest(outcome):
                self.assertEqual(checks.STATUS_OF[outcome], status)

    def test_the_noise_band_is_the_fixtures_formula(self):
        for name in FIXTURE_NAMES:
            runs = lab_runs(name)
            with self.subTest(name):
                self.assertEqual(
                    checks.noise_band(runs["baseline-a"], runs["baseline-a-prime"]),
                    FIXTURES[name]["comparison"]["noise_band_ms"],
                )


class FloorTests(unittest.TestCase):
    CASES = (
        # class, runs, warm-ups, meets the floor
        ("micro", 9, 3, False),
        ("micro", 10, 3, True),
        ("micro", 10, 2, False),
        ("micro", 50, 3, True),
        ("request", 29, 1, False),
        ("request", 30, 1, True),
        ("request", 30, 0, False),
        ("page-load", 4, 0, False),
        ("page-load", 5, 0, True),
        ("page-load", 0, 0, False),
    )

    def test_a_set_meets_its_class_floor_only_at_or_above_it(self):
        for klass, runs, warmups, want in self.CASES:
            with self.subTest(klass=klass, runs=runs, warmups=warmups):
                self.assertEqual(checks.meets_floor(klass, runs, warmups), want)

    def test_an_unknown_class_is_an_error_not_a_default(self):
        with self.assertRaises(ValueError):
            checks.meets_floor("soak", 100, 5)

    def test_every_class_names_its_floor_in_its_below_floor_reason(self):
        for klass, floor in checks.FLOORS.items():
            with self.subTest(klass):
                self.assertIn(str(floor["runs"]), checks.BELOW_FLOOR_REASON[klass])


class StatisticsTests(unittest.TestCase):
    def test_median_iqr_and_percentiles_use_the_inclusive_method(self):
        values = list(range(1, 101))
        self.assertEqual(checks.median(values), 50.5)
        self.assertEqual(checks.iqr([1, 2, 3, 4, 5]), 2)
        self.assertEqual(checks.percentile(values, 95), 95.05)

    def test_a_request_summary_has_p95_and_p99_only_from_1000_samples(self):
        small = checks.summary(list(range(999)), "request", "ms")
        self.assertEqual(small["run_count"], 999)
        self.assertIn("p95", small)
        self.assertNotIn("p99", small)
        self.assertIn("p99", checks.summary(list(range(1000)), "request", "ms"))

    def test_a_page_load_summary_is_median_and_iqr_only(self):
        out = checks.summary(FIVE, "page-load", "lcp_ms")
        self.assertEqual(out["median"], {"lcp_ms": 120})
        self.assertEqual(out["spread"], {"statistic": "iqr", "lcp_ms": 20})
        self.assertNotIn("p95", out)

    def test_bad_input_is_an_error_never_a_number(self):
        for label, call in (
            ("one value", lambda: checks.iqr([5])),
            ("empty", lambda: checks.median([])),
            ("nan", lambda: checks.median([1, float("nan")])),
            ("bool", lambda: checks.median([1, True])),
            ("text", lambda: checks.median([1, "2"])),
            ("percentile 0", lambda: checks.percentile([1, 2], 0)),
        ):
            with self.subTest(label), self.assertRaises((ValueError, TypeError)):
                call()


class ClassifierTests(unittest.TestCase):
    """AC-10-3: a change inside the measured noise is inconclusive."""

    CASES = (
        # band, delta, outcome
        (50, 0, "inconclusive"),
        (50, 49, "inconclusive"),
        (50, 50, "inconclusive"),  # on the edge
        (50, 50.5, "regression"),
        (50, 51, "regression"),
        (50, 1160, "regression"),
        (50, -49, "inconclusive"),
        (50, -50, "inconclusive"),  # on the edge, the other way
        (50, -51, "improvement"),
        (50, -1160, "improvement"),
        (0, 0, "inconclusive"),  # zero spread still needs a real change
        (0, 1, "regression"),
        (0, -1, "improvement"),
        (0.5, 0.5, "inconclusive"),
        (0.5, 0.51, "regression"),
    )

    def test_a_delta_is_judged_against_the_band_in_both_directions(self):
        for band, delta, want in self.CASES:
            with self.subTest(band=band, delta=delta):
                self.assertEqual(checks.classify(band, delta), want)

    def test_a_negative_band_or_a_non_number_is_an_error(self):
        for band, delta in ((-1, 0), (float("nan"), 1), (1, float("inf")), (True, 1)):
            with (
                self.subTest(band=band, delta=delta),
                self.assertRaises((ValueError, TypeError)),
            ):
                checks.classify(band, delta)

    def test_the_band_is_the_widest_of_the_aa_difference_and_the_two_spreads(self):
        wide_repeat = [x + 70 for x in FIVE]  # shifts the median by 70
        spreading = [100, 100, 100, 160, 160]  # IQR 60
        cases = (
            ("identical sets: no band", FIVE, FIVE, 20),
            ("the A/A median difference", FIVE, wide_repeat, 70),
            ("a spread wider than the difference", FIVE, spreading, 60),
            ("constant sets", [7] * 5, [7] * 5, 0),
        )
        for label, a, ap, want in cases:
            with self.subTest(label):
                self.assertEqual(checks.noise_band(a, ap), want)
                self.assertEqual(checks.noise_band(ap, a), want)

    def test_the_fixtures_deltas_classify_as_expected(self):
        for name in FIXTURE_NAMES:
            comp = FIXTURES[name]["comparison"]
            if comp["delta_ms"] is None:
                continue
            with self.subTest(name):
                self.assertEqual(
                    checks.classify(comp["noise_band_ms"], comp["delta_ms"]),
                    comp["outcome"],
                )

    def test_a_change_inside_the_band_is_not_assessed_and_not_a_finding_or_a_pass(self):
        # Candidate median 124 against baseline 120: inside a band of 20.
        runs = {**CLEAN, "candidate": [x + 4 for x in FIVE]}
        result = evaluate_one(comparison(runs), field={})
        row = row_of(result, LAB)
        self.assertEqual(
            (row["status"], row["outcome"], row["reason"]),
            ("not-assessed", "inconclusive", checks.INCONCLUSIVE_REASON),
        )
        self.assertEqual(result["comparisons"][0]["outcome"], "inconclusive")
        self.assertEqual(result["run_state"], "partial")
        self.assertEqual(result["areas"]["performance"]["verdict"], "not_assessed")

    def test_a_change_beyond_the_band_is_a_regression_or_an_improvement(self):
        for label, shift, status, outcome in (
            ("slower", 50, "fail", "regression"),
            ("faster", -50, "pass", "improvement"),
        ):
            with self.subTest(label):
                runs = {**CLEAN, "candidate": [x + shift for x in FIVE]}
                row = row_of(evaluate_one(comparison(runs)), LAB)
                self.assertEqual((row["status"], row["outcome"]), (status, outcome))


class MeasurementRecordTests(unittest.TestCase):
    """AC-10-2: every record has tool, version, runs, variance and environment."""

    def test_every_fixture_measurement_is_a_complete_record(self):
        for name in FIXTURE_NAMES:
            for m in FIXTURES[name]["measurements"]:
                with self.subTest(fixture=name, id=m["id"]):
                    self.assertEqual(checks.validate_measurement(m), [])

    def test_a_record_missing_a_field_is_refused_naming_it(self):
        cases = [
            ("tool", "tool"),
            ("role", "role"),
            ("tool_versions", "tool_versions"),
            ("build", "build"),
            ("cache", "cache"),
            ("run_count", "run_count"),
            ("median", "median"),
            ("spread", "spread"),
        ]
        for field, named in cases:
            with self.subTest(field):
                bad = record()
                del bad[field]
                problems = checks.validate_measurement(bad)
                self.assertTrue(problems)
                self.assertTrue(any(named in p for p in problems), problems)

    def test_a_record_with_an_unusable_value_is_refused(self):
        cases = [
            ("blank tool", {"tool": " "}, "tool"),
            (
                "no version for the tool",
                {"tool_versions": {"chromium": "1"}},
                "no version for lighthouse",
            ),
            (
                "empty version",
                {"tool_versions": {"lighthouse": "", "chromium": "1"}},
                "tool_versions",
            ),
            (
                "no environment: only the tool is versioned",
                {"tool_versions": {"lighthouse": "1"}},
                "environment",
            ),
            ("unknown cache state", {"cache": "tepid"}, "cache"),
            ("zero runs", {"run_count": 0}, "run_count"),
            ("a bool for the count", {"run_count": True}, "run_count"),
            ("a text count", {"run_count": "5"}, "run_count"),
            ("unknown role", {"role": "control"}, "role"),
            ("empty median", {"median": {}}, "median"),
            ("text median", {"median": {"lcp_ms": "1850"}}, "median"),
            ("no spread statistic", {"spread": {"lcp_ms": 5}}, "spread.statistic"),
            (
                "a spread that is not an IQR",
                {"spread": {"statistic": "stdev", "lcp_ms": 5}},
                "spread.statistic",
            ),
            ("no spread value", {"spread": {"statistic": "iqr"}}, "spread"),
            (
                "negative spread",
                {"spread": {"statistic": "iqr", "lcp_ms": -1}},
                "spread",
            ),
        ]
        for label, over, named in cases:
            with self.subTest(label):
                problems = checks.validate_measurement(record(**over))
                self.assertTrue(any(named in p for p in problems), problems)

    def test_micro_and_request_records_need_their_warm_ups_and_summary(self):
        for klass in ("micro", "request"):
            base = record(warmups=checks.FLOORS[klass]["warmups"])
            if klass == "request":
                base["p95"] = {"lcp_ms": 2000}
            with self.subTest(klass=klass, case="complete"):
                self.assertEqual(checks.validate_measurement(base, klass), [])
            with self.subTest(klass=klass, case="warm-ups"):
                no_warmups = {k: v for k, v in base.items() if k != "warmups"}
                problems = checks.validate_measurement(no_warmups, klass)
                self.assertTrue(any("warmups" in p for p in problems), problems)
        with self.subTest("request without p95"):
            no_p95 = record(warmups=1)
            problems = checks.validate_measurement(no_p95, "request")
            self.assertTrue(any("p95" in p for p in problems), problems)

    def test_p99_is_refused_below_1000_samples(self):
        request = record(warmups=1, p95={"lcp_ms": 2}, p99={"lcp_ms": 3})
        request["run_count"] = 999
        self.assertTrue(
            any("p99" in p for p in checks.validate_measurement(request, "request"))
        )
        request["run_count"] = 1000
        self.assertEqual(checks.validate_measurement(request, "request"), [])

    def test_a_target_must_be_loopback(self):
        cases = [
            ("http://127.0.0.1:3000/", True),
            ("http://localhost:4173/page", True),
            ("http://[::1]:8080/", True),
            ("https://example.com/", False),
            ("http://localhost.example.com/", False),
            ("http://10.0.0.5:3000/", False),
        ]
        for target, ok in cases:
            with self.subTest(target):
                problems = checks.validate_measurement(record(target=target))
                self.assertEqual(not problems, ok, problems)

    def test_evaluate_refuses_an_incomplete_measurement_instead_of_deciding(self):
        runs = {**CLEAN, "candidate": FIVE}
        bad = comparison(runs)
        del bad["measurements"][0]["build"]
        with self.assertRaises(ValueError):
            evaluate_one(bad)

    def test_evaluate_emits_the_records_the_fixtures_expect(self):
        for name in FIXTURE_NAMES:
            with self.subTest(name):
                out = checks.evaluate(run_input(name))
                self.assertEqual(
                    out["comparisons"][0]["records"], FIXTURES[name]["measurements"]
                )


class FieldRowTests(unittest.TestCase):
    def test_no_field_data_is_not_assessed_and_never_failed(self):
        for metric in checks.VITALS:
            with self.subTest(metric):
                self.assertEqual(
                    checks.decide_field(metric, None),
                    ("not-assessed", "no-field-data", "No field data"),
                )

    def test_field_data_is_judged_at_p75_against_the_good_threshold(self):
        cases = [
            ("lcp", 2500, "pass"),
            ("lcp", 2501, "fail"),
            ("inp", 200, "pass"),
            ("inp", 201, "fail"),
            ("cls", 0.1, "pass"),
            ("cls", 0.11, "fail"),
        ]
        for metric, p75, status in cases:
            with self.subTest(metric=metric, p75=p75):
                self.assertEqual(checks.decide_field(metric, p75)[0], status)

    def test_a_lab_metric_never_fills_a_field_row(self):
        with self.assertRaisesRegex(ValueError, "TBT is not INP"):
            checks.decide_field("tbt", 120)
        with self.assertRaisesRegex(ValueError, "TBT is not INP"):
            checks.evaluate({"field": {"tbt": 120}})
        with self.assertRaises(ValueError):
            checks.check_kind("field-tbt")

    def test_a_non_vital_is_an_error_not_a_default(self):
        with self.assertRaises(ValueError):
            checks.decide_field("fcp", 1000)

    def test_evaluate_uses_field_data_when_there_is_some(self):
        out = checks.evaluate({"field": {"lcp": 2300, "inp": 250}})
        self.assertEqual(
            [(r["check_id"], r["status"]) for r in out["checks"]],
            [
                ("field-lcp", "pass"),
                ("field-inp", "fail"),
                ("field-cls", "not-assessed"),
            ],
        )


class EvaluateTests(unittest.TestCase):
    def test_every_fixture_gives_its_expected_rows_run_state_and_numbers(self):
        for name in FIXTURE_NAMES:
            exp = FIXTURES[name]
            with self.subTest(name):
                out = checks.evaluate(run_input(name))
                self.assertEqual(
                    out["checks"], [{"area": "performance", **r} for r in exp["checks"]]
                )
                self.assertEqual(out["run_state"], exp["run_state"])
                (comp,) = out["comparisons"]
                want = exp["comparison"]
                self.assertEqual(comp["noise_band"], want["noise_band_ms"])
                self.assertEqual(comp["delta"], want["delta_ms"])
                self.assertEqual(comp["outcome"], want["outcome"])

    def test_every_fixture_gives_its_scorecard_verdict_and_coverage(self):
        for name in FIXTURE_NAMES:
            doc = FIXTURES[name]["findings_json"]
            (card,) = doc["scorecard"]["areas"]
            (cover,) = doc["coverage"]
            with self.subTest(name):
                out = checks.evaluate(run_input(name))
                area = out["areas"]["performance"]
                self.assertEqual(area["verdict"], card["verdict"])
                self.assertEqual(
                    area["not_assessed_reason"], card["not_assessed_reason"]
                )
                self.assertEqual(area["unmatched_failures"], [])
                for key in ("ran", "measured", "browsed", "skipped_methods"):
                    self.assertEqual(out["coverage"][key], cover[key])

    def test_a_below_floor_set_gets_no_verdict_even_when_it_looks_like_a_regression(
        self,
    ):
        out = checks.evaluate(run_input("below-floor"))
        (comp,) = out["comparisons"]
        self.assertEqual(comp["below_floor"], ["candidate"])
        self.assertIsNone(comp["delta"])
        self.assertEqual(row_of(out, LAB)["status"], "not-assessed")
        self.assertEqual(row_of(out, LAB)["reason"], REASONS["below-floor"])

    def test_the_floor_itself_is_enough(self):
        out = checks.evaluate(run_input("within-noise"))
        self.assertEqual(out["comparisons"][0]["below_floor"], [])
        self.assertEqual(row_of(out, LAB)["outcome"], "inconclusive")

    def test_one_run_short_of_the_floor_is_below_it(self):
        runs = {**CLEAN, "candidate": FIVE[:4]}
        row = row_of(evaluate_one(comparison(runs)), LAB)
        self.assertEqual(
            (row["status"], row["outcome"]), ("not-assessed", "below-floor")
        )

    def test_a_role_the_budget_never_reached_counts_as_zero_runs(self):
        out = evaluate_one(comparison({"baseline": FIVE}), budget="exhausted")
        (comp,) = out["comparisons"]
        self.assertEqual(comp["below_floor"], ["baseline-repeat", "candidate"])
        self.assertIsNone(comp["noise_band"])
        self.assertEqual(row_of(out, LAB)["outcome"], "below-floor")
        self.assertEqual(out["run_state"], "budget-exhausted")

    def test_a_micro_set_needs_its_warm_ups_as_well_as_its_runs(self):
        def micro(warmups: int, count: int) -> dict[str, Any]:
            runs = {r: list(range(count)) for r in checks.ROLES}
            c = comparison(
                runs, check_id="micro-parse", klass="micro", metric="duration_ms"
            )
            for m in c["measurements"]:
                m["warmups"] = warmups
            return c

        for warmups, count, outcome in (
            (3, 10, "inconclusive"),
            (2, 10, "below-floor"),
            (3, 9, "below-floor"),
        ):
            with self.subTest(warmups=warmups, count=count):
                row = row_of(evaluate_one(micro(warmups, count)), "micro-parse")
                self.assertEqual(row["outcome"], outcome)

    def test_the_budget_decides_budget_exhausted_and_gaps_decide_partial(self):
        base = comparison({**CLEAN, "candidate": [x + 50 for x in FIVE]})
        field = {"lcp": 1, "inp": 1, "cls": 0}
        cases = (
            ("budget", {"budget": "exhausted", "field": field}, "budget-exhausted"),
            ("a gap", {"field": {}}, "partial"),
            ("all decided", {"field": field}, "complete"),
        )
        for label, over, state in cases:
            with self.subTest(label):
                self.assertEqual(
                    checks.evaluate({"comparisons": [base], **over})["run_state"], state
                )
        with self.assertRaises(ValueError):
            checks.evaluate({"budget": "tight"})

    def test_a_comparison_that_could_not_run_says_why_in_its_own_outcome(self):
        cases = (
            ("tool", {}, "tool-missing", checks.TOOL_MISSING_REASON),
            (
                "tool",
                {"tool": "Lighthouse (Chromium)"},
                "tool-missing",
                "Needs X: Lighthouse (Chromium)",
            ),
            (
                "dependencies",
                {},
                "dependencies-missing",
                "Needs dependencies installed",
            ),
            ("untrusted", {}, "untrusted", "Untrusted not run"),
            ("no-baseline", {}, "no-baseline", "No baseline to compare against"),
        )
        for kind, extra, outcome, reason in cases:
            with self.subTest(kind=kind, extra=extra):
                out = evaluate_one({"check_id": LAB, "missing": kind, **extra})
                row = row_of(out, LAB)
                self.assertEqual(
                    (row["status"], row["outcome"], row["reason"]),
                    ("not-assessed", outcome, reason),
                )
                self.assertEqual(out["run_state"], "partial")
                self.assertFalse(out["coverage"]["measured"])
                self.assertEqual(
                    out["coverage"]["skipped_methods"][0],
                    {"method": LAB, "reason": reason},
                )

    def test_the_fixtures_outcome_labels_are_unchanged_by_the_new_ones(self):
        self.assertTrue(set(EXPECTATIONS["outcomes"]) <= set(checks.STATUS_OF))
        for name in FIXTURE_NAMES:
            with self.subTest(name):
                out = checks.evaluate(run_input(name))
                self.assertEqual(
                    [r["outcome"] for r in out["checks"]],
                    [c["outcome"] for c in FIXTURES[name]["checks"]],
                )

    def test_a_missing_kind_that_is_not_one_of_the_decided_ones_is_refused(self):
        for kind in ("Needs X: Lighthouse", "", "offline", True):
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                evaluate_one({"check_id": LAB, "missing": kind})

    def test_a_tool_that_ran_and_failed_is_error_never_a_pass(self):
        out = evaluate_one(
            {
                "check_id": LAB,
                "error": "lighthouse exited 1: Chrome crashed",
                "measurements": comparison({**CLEAN, "candidate": FIVE})[
                    "measurements"
                ],
            }
        )
        row = row_of(out, LAB)
        self.assertEqual(
            (row["status"], row["reason"]),
            ("error", "lighthouse exited 1: Chrome crashed"),
        )
        self.assertEqual(out["run_state"], "partial")
        self.assertNotEqual(out["areas"]["performance"]["verdict"], "ready")
        self.assertEqual(out["comparisons"], [])

    def test_a_run_that_failed_is_error_whatever_the_run_count(self):
        # A failed Lighthouse run is `error` with the tool's message: not below the
        # floor (the sets may be short or sufficient) and never a verdict.
        for label, candidate in (
            ("sufficient sets", FIVE),
            ("a short candidate set", FIVE[:3]),
            ("no candidate runs", []),
        ):
            with self.subTest(label):
                c = comparison({**CLEAN, "candidate": candidate})
                c["error"] = "lighthouse exited 1: Chrome crashed"
                out = evaluate_one(c)
                row = row_of(out, LAB)
                self.assertEqual(
                    (row["status"], row["outcome"], row["reason"]),
                    ("error", "tool-error", "lighthouse exited 1: Chrome crashed"),
                )
                self.assertEqual(out["run_state"], "partial")

    def test_a_low_regression_is_still_ready_with_fixes_never_ready(self):
        # Delta 22 is beyond the band of 20 and 18% of the baseline median: low.
        runs = {**CLEAN, "candidate": [x + 22 for x in FIVE]}
        c = comparison(runs)
        low = {"check_id": LAB, "severity": "low"}
        out = evaluate_one(c, field={"lcp": 1, "inp": 1, "cls": 0}, findings=[low])
        self.assertEqual(out["comparisons"][0]["severity"], "low")
        self.assertEqual(row_of(out, LAB)["status"], "fail")
        self.assertEqual(out["areas"]["performance"]["verdict"], "ready_with_fixes")

    def test_a_blank_error_or_a_tool_both_missing_and_failed_is_refused(self):
        for label, c in (
            ("blank error", {"check_id": LAB, "error": " "}),
            ("both", {"check_id": LAB, "missing": "tool", "error": "boom"}),
        ):
            with self.subTest(label), self.assertRaises(ValueError):
                evaluate_one(c)

    def test_a_malformed_comparison_is_an_error_not_a_default(self):
        runs = {**CLEAN, "candidate": FIVE}
        cases = (
            (
                "duplicate role",
                comparison({**runs}, measurements=comparison(runs)["measurements"] * 2),
            ),
            ("check of another class", comparison(runs, klass="micro")),
            ("a field id", comparison(runs, check_id="field-lcp")),
            ("an unprefixed id", comparison(runs, check_id="lcp-regression")),
            ("an unknown class", comparison(runs, klass="soak")),
        )
        for label, c in cases:
            with self.subTest(label), self.assertRaises(ValueError):
                evaluate_one(c)

    def test_a_failed_row_without_a_finding_is_never_ready(self):
        runs = {**CLEAN, "candidate": [x + 50 for x in FIVE]}
        out = evaluate_one(comparison(runs))
        area = out["areas"]["performance"]
        self.assertEqual(area["verdict"], "ready_with_fixes")
        self.assertEqual(area["unmatched_failures"], [LAB])

    def test_a_gap_is_never_rolled_up_into_ready(self):
        self.assertEqual(
            checks.area_verdict([], ["No field data"]),
            ("not_assessed", "No field data"),
        )
        self.assertEqual(
            checks.area_verdict(["low"], ["No field data"])[0], "not_assessed"
        )
        self.assertEqual(
            checks.area_verdict(["low"], [], failures=1)[0], "ready_with_fixes"
        )
        self.assertEqual(checks.area_verdict(["high", "blocker"], [])[0], "not_ready")
        self.assertEqual(checks.area_verdict([], []), ("ready", None))
        with self.assertRaises(ValueError):
            checks.area_verdict(["huge"], [])


class MetricTests(unittest.TestCase):
    def test_thresholds_are_the_web_vitals_good_limits(self):
        self.assertEqual(checks.METRICS["lcp_ms"]["threshold"], checks.VITALS["lcp"])
        self.assertEqual(checks.METRICS["cls"]["threshold"], checks.VITALS["cls"])
        self.assertIsNone(checks.METRICS["tbt_ms"]["threshold"])

    def test_an_unknown_or_misplaced_metric_is_refused_not_left_without_a_threshold(
        self,
    ):
        for metric in ("lcp", "LCP_ms", "inp", "tbt", ""):
            with self.subTest(metric=metric):
                with self.assertRaisesRegex(ValueError, "unknown metric"):
                    checks.regression_severity(metric, 2400, 2600)
                runs = {**CLEAN, "candidate": FIVE}
                with self.assertRaisesRegex(ValueError, "unknown metric"):
                    evaluate_one(comparison(runs, metric=metric))
        runs = {**CLEAN, "candidate": FIVE}
        with self.assertRaisesRegex(ValueError, "not measured for page-load"):
            evaluate_one(comparison(runs, metric="duration_ms"))

    def test_lcp_crossing_its_threshold_is_high_and_tbt_gets_a_correct_band(self):
        self.assertEqual(checks.regression_severity("lcp_ms", 2400, 2600), "high")
        # TBT: a baseline of 200 ms, IQR 20, A/A the same; +50 is beyond the
        # band and over 20% of the baseline, and there is no threshold to cross.
        base = [180, 190, 200, 210, 220]
        runs = {
            "baseline": base,
            "baseline-repeat": base,
            "candidate": [x + 50 for x in base],
        }
        out = evaluate_one(comparison(runs, check_id="lab-tbt", metric="tbt_ms"))
        (comp,) = out["comparisons"]
        self.assertEqual(
            (comp["noise_band"], comp["delta"], comp["outcome"], comp["severity"]),
            (20, 50, "regression", "med"),
        )
        self.assertEqual(
            comp["records"][0]["spread"], {"statistic": "iqr", "tbt_ms": 20}
        )


class CoverageTests(unittest.TestCase):
    def test_measured_and_browsed_are_true_only_when_a_lab_run_backs_a_row(self):
        runs = {**CLEAN, "candidate": FIVE}
        cases = (
            ("sets measured", comparison(runs), True),
            ("only the baseline measured", comparison({"baseline": FIVE[:2]}), True),
            ("the budget ended before any run", comparison({}), False),
            ("empty run lists", comparison({r: [] for r in checks.ROLES}), False),
            ("the tool is missing", {"check_id": LAB, "missing": "tool"}, False),
            ("the tool failed", {"check_id": LAB, "error": "crashed"}, False),
        )
        for label, c, want in cases:
            with self.subTest(label):
                cover = evaluate_one(c, budget="exhausted")["coverage"]
                self.assertEqual(
                    (cover["ran"], cover["measured"], cover["browsed"]), (want,) * 3
                )

    def test_a_run_with_no_comparison_measured_nothing(self):
        cover = checks.evaluate({})["coverage"]
        self.assertEqual(
            (cover["ran"], cover["measured"], cover["browsed"]), (False,) * 3
        )


class SeverityTests(unittest.TestCase):
    """The bands are one ordered rule, so no regression is in two of them."""

    CASES = (
        # metric, baseline median, candidate median, severity
        ("lcp_ms", 2500, 2501, "high"),  # crosses the threshold by the least
        ("lcp_ms", 1850, 3010, "high"),
        ("lcp_ms", 2000, 2500, "med"),  # lands on the threshold: not over it
        ("lcp_ms", 2400, 2500, "low"),
        ("lcp_ms", 2501, 2600, "med"),  # over the threshold already
        ("lcp_ms", 2000, 2400, "med"),  # exactly 20% of the baseline
        ("lcp_ms", 2000, 2399, "low"),
        ("cls", 0.1, 0.11, "high"),
        ("cls", 0.12, 0.13, "med"),
        ("tbt_ms", 100, 120, "med"),  # no threshold: the 20% line alone
        ("tbt_ms", 100, 119, "low"),
        ("tbt_ms", 0, 1, "med"),
    )

    def test_each_regression_is_in_exactly_the_band_its_numbers_give(self):
        for metric, baseline, candidate, want in self.CASES:
            with self.subTest(metric=metric, baseline=baseline, candidate=candidate):
                self.assertEqual(
                    checks.regression_severity(metric, baseline, candidate), want
                )

    def test_a_candidate_that_is_not_slower_has_no_severity(self):
        for candidate in (100, 90):
            with self.subTest(candidate=candidate), self.assertRaises(ValueError):
                checks.regression_severity("lcp_ms", 100, candidate)

    def test_evaluate_gives_the_severity_the_fixture_finding_carries(self):
        out = checks.evaluate(run_input("lcp-regression"))
        (finding,) = FIXTURES["lcp-regression"]["findings_json"]["findings"]
        self.assertEqual(out["comparisons"][0]["severity"], finding["severity"])
        for name in ("within-noise", "below-floor"):
            with self.subTest(name):
                self.assertIsNone(
                    checks.evaluate(run_input(name))["comparisons"][0]["severity"]
                )


class FindingTests(unittest.TestCase):
    @staticmethod
    def finding(**over: Any) -> dict[str, Any]:
        base = copy.deepcopy(FIXTURES["lcp-regression"]["findings_json"]["findings"][0])
        base.update(over)
        return base

    def test_every_fixture_finding_is_sound(self):
        for name in FIXTURE_NAMES:
            for f in FIXTURES[name]["findings_json"]["findings"]:
                with self.subTest(fixture=name, id=f["id"]):
                    self.assertEqual(checks.validate_finding(f), [])

    def test_a_finding_that_breaks_a_rule_is_a_problem(self):
        cases = [
            ("wrong domain", {"domain": "ux"}, "domain"),
            ("key not from the check", {"key": "perf:lab-lcp-regression:other"}, "key"),
            ("unknown check", {"check_id": "slow"}, "check id"),
            (
                "not stated as lab",
                {"claim": "LCP rose by 1160 ms, noise band 55 ms."},
                "lab",
            ),
            (
                "no noise band",
                {"claim": "Lab LCP rose by 1160 ms."},
                "noise band",
            ),
            (
                "no reproduction",
                {"proof": {"type": "none", "detail": "x"}},
                "reproduction",
            ),
        ]
        for label, over, named in cases:
            with self.subTest(label):
                problems = checks.validate_finding(self.finding(**over))
                self.assertTrue(any(named in p for p in problems), problems)

    def test_an_inp_finding_cannot_rest_on_tbt(self):
        sound = self.finding(
            check_id="field-inp",
            key="perf:field-inp:index.html:8",
            claim="Field INP at p75 is 320 ms.",
            severity="med",
        )
        self.assertEqual(checks.validate_finding(sound), [])
        bad = {**sound, "claim": "INP is 320 ms (lab TBT)."}
        self.assertTrue(
            any("TBT" in p for p in checks.validate_finding(bad)),
        )

    def test_a_field_finding_is_med(self):
        base = self.finding(
            check_id="field-lcp",
            key="perf:field-lcp:index.html:8",
            claim="Field LCP at p75 is 3100 ms.",
        )
        for severity, ok in (("med", True), ("high", False), ("low", False)):
            with self.subTest(severity=severity):
                problems = checks.validate_finding({**base, "severity": severity})
                self.assertEqual(not problems, ok, problems)


class LoopbackTests(unittest.TestCase):
    """AC-10-4: no command targets a host that is not loopback."""

    def test_only_loopback_hosts_pass(self):
        yes = [
            "localhost",
            "LOCALHOST",
            "app.localhost",
            "localhost.",
            "127.0.0.1",
            "127.1.2.3",
            "::1",
        ]
        no = [
            None,
            "",
            "example.com",
            "localhost.example.com",
            "127.0.0.1.example.com",
            "notlocalhost",
            "128.0.0.1",
            "10.0.0.1",
            "0.0.0.0",
            "::2",
            "2130706433",
        ]
        for host in yes:
            with self.subTest(host=host):
                self.assertTrue(checks.is_loopback_host(host))
        for host in no:
            with self.subTest(host=host):
                self.assertFalse(checks.is_loopback_host(host))

    def test_hosts_are_found_in_every_form_a_command_can_name_one(self):
        cases = [
            ("pnpm exec lighthouse http://127.0.0.1:3000/ --quiet", ["127.0.0.1"]),
            ("curl https://example.com/x", ["example.com"]),
            ("curl http://localhost@evil.example/", ["evil.example"]),
            ("curl http://[::1]:8080/", ["::1"]),
            ("curl --url=https://example.com", ["example.com"]),
            ("git clone git@github.com:o/r.git", ["github.com"]),
            ("curl example.com/x", ["example.com"]),
            ("wget 10.0.0.5:8080/x", ["10.0.0.5"]),
            ("lighthouse localhost:3000", ["localhost"]),
            ("node probe.js --url http://127.0.0.1:<port>/x", ["127.0.0.1"]),
            ("lighthouse http://<host>/", [None]),
            ("cat lab-results.json", []),
            ('python3 "${CLAUDE_SKILL_DIR}/checks.py" evaluate run.json', []),
            ("pnpm add --save-exact lighthouse@13.6.0", []),
            ('env -i PATH="$PATH" HOME="$B/home" timeout 180 node run.mjs', []),
        ]
        for command, want in cases:
            with self.subTest(command):
                self.assertEqual(checks.command_hosts(command), want)

    def test_a_remote_host_in_a_command_fails(self):
        cases = [
            ("a fenced command", "```sh\nlighthouse https://example.com/\n```\n"),
            ("a tilde fence", "~~~\ncurl http://10.0.0.5/\n~~~\n"),
            ("an inline command", "Run `curl https://example.com/x` first.\n"),
            ("an inline URL", "Open `https://example.com/` to check.\n"),
            ("a placeholder host", "```sh\nlighthouse http://<host>/\n```\n"),
            (
                "a second line of a block",
                "```sh\nnode a.js \\\n  --url http://evil.example/\n```\n",
            ),
        ]
        for label, doc in cases:
            with self.subTest(label):
                self.assertTrue(checks.non_local_hosts(doc))

    def test_loopback_commands_pass(self):
        doc = (
            "```sh\npnpm exec lighthouse http://127.0.0.1:<port>/ --quiet\n```\n"
            "Then `curl http://localhost:3000/` and `node probe.js --url http://[::1]:1/`.\n"
        )
        self.assertEqual(checks.non_local_hosts(doc), [])

    def test_a_command_that_reaches_a_network_without_naming_a_host_is_found(self):
        cases = (
            ("pnpm view lighthouse version", ["pnpm view"]),
            ("pnpm -C scratch view lighthouse", ["pnpm view"]),
            ("pnpm add --save-exact lighthouse@13.6.0", ["pnpm add"]),
            ("pnpm dlx lighthouse", ["pnpm dlx"]),
            ("npm view lighthouse", ["npm view"]),
            ("npm info lighthouse", ["npm info"]),
            ("git fetch origin", ["git fetch"]),
            ("git -C <repo> pull", ["git pull"]),
            ("git clone --no-hardlinks <repo> $B/x", ["git clone"]),
            ("npm exec lighthouse", ["npm exec"]),
            ("npm x lighthouse", ["npm x"]),
            ("yarn dlx lighthouse", ["yarn dlx"]),
            ("git remote update", ["git remote update"]),
            ("pnpm install", ["pnpm install"]),
            ("pnpm i --frozen-lockfile", ["pnpm i"]),
            ("pnpm -C $B/perf/<build> install --frozen-lockfile", ["pnpm install"]),
            ("pnpm add --offline lighthouse", ["pnpm add"]),
            ("npm ci", ["npm ci"]),
            ("curl -s", ["curl with no loopback URL"]),
            ("wget -q", ["wget with no loopback URL"]),
            ("npx lighthouse", ["npx without --no-install"]),
            (
                'env -i PATH="$PATH" timeout 60 npx lighthouse',
                ["npx without --no-install"],
            ),
        )
        for command, want in cases:
            with self.subTest(command):
                self.assertEqual(checks.network_commands(command), want)

    def test_local_commands_are_not_mistaken_for_network_ones(self):
        for command in (
            "pnpm exec lighthouse --version",
            "git remote -v",
            "pnpm -C scratch exec lighthouse http://127.0.0.1:3000/",
            "git -C <repo> archive --output=$B/x.tar <ref>",
            "git -C <repo> log -1",
            "curl -s http://127.0.0.1:3000/",
            "wget -q http://localhost:3000/",
            "npx --no-install lighthouse --version",
            "tar -x -f $B/x.tar -C $B/x",
        ):
            with self.subTest(command):
                self.assertEqual(checks.network_commands(command), [])

    def test_a_single_word_host_and_port_is_a_host(self):
        cases = (
            ("lighthouse intranet:3000/page", ["intranet"]),
            ("node run.mjs db:5432", ["db"]),
            ("lighthouse localhost:3000/page", ["localhost"]),
            ("node run.mjs --port 3000", []),
        )
        for command, want in cases:
            with self.subTest(command):
                self.assertEqual(checks.command_hosts(command), want)
        self.assertTrue(checks.non_local_hosts("```sh\nnode run.mjs db:5432\n```\n"))
        self.assertEqual(
            checks.non_local_hosts("```sh\nnode run.mjs localhost:5432\n```\n"), []
        )

    def test_a_network_command_in_a_document_fails_as_a_fence_or_inline(self):
        for label, doc in (
            ("fenced", "```sh\npnpm view lighthouse version\n```\n"),
            ("inline", "Look it up with `pnpm view lighthouse version`.\n"),
            ("inline npm", "Look it up with `npm view lighthouse version`.\n"),
            ("inline yarn", "Fetch it with `yarn dlx lighthouse`.\n"),
            ("inline online install", "Then `pnpm install --frozen-lockfile`.\n"),
            ("a second line", "```sh\nnode a.js \\\n  && git fetch\n```\n"),
        ):
            with self.subTest(label):
                self.assertTrue(checks.local_only_problems(doc))
        prose = "Do not run pnpm view or git fetch; read the local install.\n"
        self.assertEqual(checks.local_only_problems(prose), [])

    def test_a_registry_install_passes_in_setup_and_fails_anywhere_else(self):
        install = "```sh\npnpm add --save-exact lighthouse@1.0.0\n```\n"
        cases = (
            ("in Setup", f"## Setup\n\n{install}", True),
            ("in a measurement section", f"## Measure\n\n{install}", False),
            ("before Setup", f"## Intro\n\n{install}## Setup\n\nx\n", False),
            (
                "after Setup ends",
                f"## Setup\n\nx\n\n## Measure\n\n{install}",
                False,
            ),
            (
                "a heading inside a fence does not end Setup",
                f"## Setup\n\n```sh\n## not a heading\n```\n{install}",
                True,
            ),
            ("a deeper Setup heading is not Setup", f"### Setup\n\n{install}", False),
        )
        for label, doc, ok in cases:
            with self.subTest(label):
                self.assertEqual(checks.local_only_problems(doc) == [], ok)

    # Package and image fetches beyond the registry commands the playbook runs
    # today; each is the same kind of network use (AC-10-4, #814). Command -> the
    # entry network_commands reports.
    FETCHES: ClassVar[dict[str, str]] = {
        "pip install lighthouse-ci": "pip install",
        "pip3 install --user axe": "pip3 install",
        "python3 -m pip install axe": "pip install",
        "pip download axe": "pip download",
        "pipx install ruff": "pipx install",
        "pipx run ruff check": "pipx run",
        "uv pip install axe": "uv pip install",
        "uv tool install ruff": "uv tool install",
        "uv add axe": "uv add",
        "uv sync": "uv sync",
        "uvx ruff check": "uvx without --offline",
        "pnpx lighthouse": "pnpx",
        "bunx lighthouse": "bunx",
        "bun add lighthouse": "bun add",
        "pnpm create vite": "pnpm create",
        "docker pull node": "docker pull",
        "docker run --rm node node -v": "docker run",
        "docker image pull node": "docker image pull",
        "docker compose up": "docker compose up",
        "docker compose run app node -v": "docker compose run",
        "docker compose create": "docker compose create",
        "docker compose pull": "docker compose pull",
        "docker compose build": "docker compose build",
        "podman compose up": "podman compose up",
        "docker build -t x .": "docker build",
        "podman pull node": "podman pull",
        "brew install lighthouse": "brew install",
        "apt-get install chromium": "apt-get install",
        "cargo install hyperfine": "cargo install",
        "go install perfcheck": "go install",
        "gem install bundler": "gem install",
        "pnpm -C $B/tools exec playwright install chromium": "playwright install",
        "npm install lighthouse": "npm install",
        "docker --context x pull node": "docker pull",
        "docker --config d pull node": "docker pull",
        "docker -H tcp://127.0.0.1:2375 pull node": "docker pull",
        "docker-compose up": "docker-compose up",
        "docker-compose pull": "docker-compose pull",
        "docker-compose run app node -v": "docker-compose run",
        "docker-compose create": "docker-compose create",
        "podman-compose up": "podman-compose up",
        "uv pip sync r.txt": "uv pip sync",
        "uv run --with ruff ruff": "uv run",
        "yarn add lighthouse": "yarn add",
        "yarn global add lighthouse": "yarn global add",
        "yarn install": "yarn install",
        "yarn dlx lighthouse": "yarn dlx",
        "poetry install": "poetry install",
        "poetry add axe": "poetry add",
        "conda install axe": "conda install",
        "mamba install axe": "mamba install",
        "pip3.12 install axe": "pip3.12 install",
        "pip3.9 download axe": "pip3.9 download",
        "git clone <repo> $B/x": "git clone",
        "git fetch origin": "git fetch",
        "git pull": "git pull",
        "git submodule update --init": "git submodule update",
        "cargo build": "cargo build",
        "go build ./...": "go build",
    }

    def test_each_package_or_image_fetch_is_a_network_command(self):
        for command, want in self.FETCHES.items():
            with self.subTest(command):
                self.assertIn(want, checks.network_commands(command))

    def test_each_fetch_passes_in_setup_and_is_refused_outside_it(self):
        for command in self.FETCHES:
            block = f"```sh\n{command}\n```\n"
            inline = f"Run `{command}`.\n"
            with self.subTest(command):
                self.assertEqual(checks.local_only_problems(f"## Setup\n\n{block}"), [])
                self.assertEqual(
                    checks.local_only_problems(f"## Setup\n\n{inline}"), []
                )
                self.assertTrue(checks.local_only_problems(f"## Measure\n\n{block}"))
                self.assertTrue(checks.local_only_problems(f"## Measure\n\n{inline}"))

    def test_a_fetch_runner_kept_offline_and_a_local_image_run_are_not_fetches(self):
        for command in (
            "uvx --offline ruff check",
            "npx --no-install lighthouse --version",
            "docker run --pull never --rm local-image node -v",
            "docker run --pull=never --rm local-image node -v",
            "docker compose run --pull never app node -v",
            "docker compose up --pull=never",
            "docker compose ps",
            "docker-compose run --pull never app node -v",
            "docker-compose up --pull=never",
            "docker-compose ps",
            "docker --context x ps",
            "uv --offline pip install axe",
            "uv run --offline pytest",
            "uv pip list",
            "yarn --version",
            "poetry --version",
            "conda list",
            "pip3.12 --version",
            "git submodule status",
            "pip --version",
            "pip list",
            "uv --version",
            "docker ps",
            "docker images",
            "docker image ls",
            "playwright --version",
            "pnpm exec playwright --version",
            "cargo build --offline",
            "go version",
            "go env",
            "go fmt ./...",
            "python3 -m pytest",
        ):
            with self.subTest(command):
                self.assertEqual(checks.network_commands(command), [])

    # Commands the first, deny-list-only guard let through: an exemption flag for
    # another command in the line, or an option it did not know. Each must be
    # refused outside Setup and pass inside it (#814).
    EXEMPTION_LEAKS: ClassVar[tuple[str, ...]] = (
        "uv run --offline x && pip install y",
        "uv sync --offline && uvx foo",
        "uv run --offline x; uv sync",
        "docker run --pull never x && docker run y",
        "npx --no-install a; npx b",
        "uv --directory foo sync",
        "poetry --directory foo install",
        "docker --log-level debug pull x",
        "docker compose -f c.yml up",
        "npm -w foo install",
        "yarn --cwd foo add x",
        "git -c a=b pull",
    )
    # More ways round the guard: wrappers, quoting, subshells, path prefixes,
    # global options, other separators.
    BYPASSES: ClassVar[tuple[str, ...]] = (
        "uv --wat foo sync",
        "docker --unknown v pull x",
        "git --weird x fetch",
        "npm --foo bar ci",
        "pnpm --zzz q add x",
        "sh -c 'pip install x'",
        'bash -lc "uv sync"',
        "echo $(pip install x)",
        'echo "$(uvx foo)"',
        "echo `docker pull x`",
        "true || pip install x",
        "cat a | xargs pip install",
        "nice -n 5 uv --directory foo sync",
        "env -i A=1 timeout 60 docker compose -f c.yml up",
        "(cd x && npm ci)",
        "{ pnpm install; }",
        "if true; then pip install x; fi",
        "time nice -n 5 cargo build",
        "/usr/bin/pip3 install x",
        "./node_modules/.bin/playwright install",
        "python3.12 -m pip install x",
        "python -m uv sync",
        "pnpm exec npx lighthouse",
        "pnpm -C $B/perf-tools exec pip install x",
        "pnpm exec sh -c 'npm i'",
        "docker run img --pull never",
        "docker run --rm --pull never img",
        "uv run x --offline",
        "uvx ruff --offline",
        "npx lighthouse --no-install",
        "uv sync& uv lock",
        "pip install x & ",
        "FOO=1 BAR=2 yarn",
        "yarn",
        "go build ./...",
        "cargo build",
        "docker exec c pip install x",
        "git remote show origin",
        "docker compose --profile a up",
        "podman compose -f x pull",
        "docker-compose -f c.yml up",
        "npm --prefix x i",
        "pnpm --filter foo add bar",
        "pnpm -F foo i",
        "git -C r -c a=b fetch",
        "apt-get -y install x",
        "brew upgrade",
        "foo pip install x",
        "lighthouse http://127.0.0.1/ ; pip install x",
        "docker run --pull never x; docker pull y",
        "curl http://localhost:1/ ; curl -s",
        "pnpm dlx x",
        "pnpm --dir x dlx y",
        "npm exec -- lighthouse",
        "uv tool run ruff",
        "uv --offline sync && uv sync",
        "docker run --pull=always x",
        "docker run --pull never x pip install y",
        "nohup pnpm install",
        "command npm ci",
        "exec uv sync",
        "pip --python x install y",
        "pip -v install y",
        "git submodule update",
        "yarn global add x",
        "conda env create",
        "poetry self update",
        "go mod download",
    )
    # Commands that stay on the machine, as the playbook and ordinary use write them.
    LOCAL_COMMANDS: ClassVar[tuple[str, ...]] = (
        "uv run --offline x",
        "uv sync --offline",
        "docker run --pull never x",
        "npx --no-install a",
        "pnpm -C $B/perf-tools exec lighthouse http://127.0.0.1:<port>/",
        "pnpm -C $B/perf-tools exec ...",
        'env -i PATH="$PATH" HOME="$B/home" CHROME_PATH="<chromium binary>" timeout 180 \\',
        "  pnpm -C $B/perf-tools exec lighthouse http://127.0.0.1:<port>/ \\",
        '  --output-path=$B/perf/<build>-<n>.json --chrome-flags="--headless=new" --quiet',
        'python3 "${CLAUDE_SKILL_DIR}/checks.py" evaluate <file>',
        "  node <probe folder>/probe.js --url http://127.0.0.1:<port>/ --screen home \\",
        "git -C <repo> log -1",
        "git --no-pager -C r diff",
        "docker --context x ps",
        "docker compose -f c.yml ps",
        "npm -w foo run build",
        "yarn --cwd foo run build",
        "uv --directory foo --offline sync",
        "uv --offline --directory foo run pytest",
        "poetry -C foo run pytest",
        "echo 'go to the page'",
        "which pnpm",
        "command -v uv",
        "pnpm",
        "node build.js --pip",
        "pnpm exec playwright test",
        "npx --no-install playwright test",
        "uvx --offline ruff check && uv run --offline pytest",
        "curl -s http://127.0.0.1:3000/ | node x.js",
        "tar -x -f $B/x.tar -C $B/x",
        "pip3 --version",
        "docker-compose --version",
    )

    @staticmethod
    def _doc(command: str, section: str) -> str:
        return f"## {section}\n\n```sh\n{command}\n```\n"

    def test_every_leak_and_bypass_is_refused_outside_setup_and_clean_inside(self):
        for command in (*self.EXEMPTION_LEAKS, *self.BYPASSES):
            with self.subTest(command):
                self.assertTrue(checks.network_commands(command))
                self.assertTrue(
                    checks.local_only_problems(self._doc(command, "Measure"))
                )
                self.assertEqual(
                    checks.local_only_problems(self._doc(command, "Setup")), []
                )

    def test_local_commands_are_not_network_commands(self):
        for command in self.LOCAL_COMMANDS:
            with self.subTest(command):
                self.assertEqual(checks.network_commands(command), [])

    def test_an_offline_flag_covers_only_its_own_command(self):
        for command in (
            "uv run --offline x && pip install y",
            "docker run --pull never x && docker run y",
            "npx --no-install a; npx b",
        ):
            with self.subTest(command):
                self.assertTrue(checks.network_commands(command))

    def test_every_tool_with_fetches_lists_its_local_subcommands(self):
        self.assertEqual(set(checks.LOCAL_SUBCOMMANDS), set(checks.NETWORK_SUBCOMMANDS))

    def test_no_subcommand_is_both_a_fetch_and_local(self):
        for tool, fetches in checks.NETWORK_SUBCOMMANDS.items():
            with self.subTest(tool):
                self.assertEqual(fetches & checks.LOCAL_SUBCOMMANDS[tool], frozenset())

    def test_an_unknown_option_before_the_subcommand_is_refused(self):
        self.assertTrue(checks.network_commands("uv --wat foo sync"))
        self.assertTrue(checks.network_commands("uv --wat foo version"))
        self.assertEqual(
            checks.network_commands("uv --offline --directory d run x"), []
        )

    def test_a_quoted_string_is_scanned_for_known_fetches(self):
        # Prose in an argument that spells a fetch is refused: the cost of
        # reading `sh -c '...'` and `$(...)` strings as commands.
        self.assertTrue(checks.network_commands("git commit -m 'bundle update'"))
        self.assertEqual(checks.network_commands("echo 'go to the page'"), [])

    def test_a_measurement_target_is_loopback_even_inside_setup(self):
        for command in (
            "pip install --index-url https://pypi.example.com/simple axe",
            "docker pull registry.example.com/node",
            "uvx --offline ruff https://example.com/",
        ):
            with self.subTest(command):
                doc = f"## Setup\n\n```sh\n{command}\n```\n"
                self.assertTrue(checks.local_only_problems(doc))

    def test_setup_may_install_but_never_name_a_remote_host(self):
        cases = (
            "pnpm add lighthouse@1 --registry https://registry.example.com/",
            "curl https://example.com/tool.tgz",
            "git clone https://example.com/repo.git",
        )
        for command in cases:
            with self.subTest(command):
                doc = f"## Setup\n\n```sh\n{command}\n```\n"
                self.assertTrue(checks.local_only_problems(doc))

    def test_a_loopback_command_in_setup_and_a_host_in_a_measured_command(self):
        ok = "## Setup\n\n```sh\npnpm install\n```\n## Run\n\n`curl http://localhost:1/`\n"
        self.assertEqual(checks.local_only_problems(ok), [])
        bad = "## Setup\n\n```sh\npnpm install\n```\n## Run\n\n`curl https://example.com/`\n"
        self.assertTrue(checks.local_only_problems(bad))

    def test_links_and_prose_outside_commands_are_not_commands(self):
        doc = (
            "Read [the vitals page](https://web.dev/articles/vitals) and "
            "https://example.com/docs in prose; see `probe.md` and "
            '`audits["largest-contentful-paint"]`.\n'
            "A [fenced-looking link](https://example.org/a) is still a link.\n"
        )
        self.assertEqual(checks.commands_of(doc), [])
        self.assertEqual(checks.non_local_hosts(doc), [])

    def test_an_inline_span_behind_a_wrapper_is_a_command(self):
        for span in (
            "time npx foo",
            "env CI=1 pip install x",
            "xargs pnpm add",
            "sh -c 'uvx ruff'",
        ):
            with self.subTest(span):
                doc = f"## Run\n\nThen `{span}` once.\n"
                self.assertEqual(checks.commands_of(doc), [span])
                self.assertTrue(checks.local_only_problems(doc))

    def test_the_skill_and_playbook_commands_are_loopback_only(self):
        for name in ("playbook.md", "SKILL.md"):
            text = (HERE / name).read_text(encoding="utf-8")
            with self.subTest(name):
                self.assertEqual(checks.local_only_problems(text), [])

    def test_the_doc_commands_outside_setup_are_all_allowed_and_setup_still_fetches(
        self,
    ):
        # The skill prescribes only local commands outside Setup (the Stop rule),
        # and Setup's installs stay reported as network commands.
        reported = set()
        for name in ("playbook.md", "SKILL.md"):
            text = (HERE / name).read_text(encoding="utf-8")
            setup, rest = checks.split_setup(text)
            with self.subTest(name):
                self.assertEqual(
                    [c for c in checks.commands_of(rest) if checks.network_commands(c)],
                    [],
                )
            reported |= {
                n for c in checks.commands_of(setup) for n in checks.network_commands(c)
            }
        self.assertTrue(
            {"pnpm view", "pnpm add", "pnpm install", "playwright install"} <= reported
        )

    def test_the_playbook_has_loopback_commands_to_check(self):
        text = (HERE / "playbook.md").read_text(encoding="utf-8")
        hosts = [h for c in checks.commands_of(text) for h in checks.command_hosts(c)]
        self.assertIn("127.0.0.1", hosts)
        self.assertTrue(all(checks.is_loopback_host(h) for h in hosts))


class CommandLineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)

    def run_cli(self, command: str, body: str, skill: Path = HERE):
        path = self.root / f"{command}.input"
        path.write_text(body, encoding="utf-8")
        return subprocess.run(
            [sys.executable, "-B", str(skill / "checks.py"), command, str(path)],
            capture_output=True,
            text=True,
            check=False,
            env={"PATH": "/usr/bin:/bin"},
        )

    def test_evaluate_prints_the_expected_result_of_a_fixture(self):
        proc = self.run_cli("evaluate", json.dumps(run_input("within-noise")))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertEqual(out["run_state"], "partial")
        self.assertEqual(row_of(out, LAB)["outcome"], "inconclusive")

    def test_measurements_exits_non_zero_on_an_incomplete_record(self):
        good = {"klass": "page-load", "measurements": [record()]}
        self.assertEqual(self.run_cli("measurements", json.dumps(good)).returncode, 0)
        bad_record = record()
        del bad_record["spread"]
        proc = self.run_cli("measurements", json.dumps({"measurements": [bad_record]}))
        self.assertEqual(proc.returncode, 1)
        self.assertTrue(json.loads(proc.stdout)["problems"])

    def test_findings_exits_non_zero_on_an_unsound_finding(self):
        sound = FIXTURES["lcp-regression"]["findings_json"]
        self.assertEqual(self.run_cli("findings", json.dumps(sound)).returncode, 0)
        broken = copy.deepcopy(sound)
        broken["findings"][0]["domain"] = "ux"
        self.assertEqual(self.run_cli("findings", json.dumps(broken)).returncode, 1)

    def test_hosts_exits_non_zero_on_a_remote_host_only(self):
        ok = self.run_cli("hosts", "```sh\nlighthouse http://127.0.0.1:1/\n```\n")
        self.assertEqual(ok.returncode, 0)
        bad = self.run_cli("hosts", "```sh\nlighthouse https://example.com/\n```\n")
        self.assertEqual(bad.returncode, 1)
        self.assertIn("example.com", bad.stdout)

    def test_a_standalone_copy_runs_with_the_checkout_absent(self):
        skill = self.root / "installed" / "perf-audit"
        skill.mkdir(parents=True)
        shutil.copy(HERE / "checks.py", skill / "checks.py")
        shutil.copytree(HERE / "shared", skill / "shared")
        proc = self.run_cli("hosts", "Nothing here.\n", skill=skill)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_a_missing_helper_stops_the_script_naming_it(self):
        skill = self.root / "no-shared" / "perf-audit"
        skill.mkdir(parents=True)
        shutil.copy(HERE / "checks.py", skill / "checks.py")
        proc = self.run_cli("hosts", "Nothing here.\n", skill=skill)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("status.py", proc.stderr)
        with self.assertRaises(checks.HelperNotFound):
            checks.load_helper("status.py", str(skill))


class PlaybookTests(unittest.TestCase):
    PLAYBOOK = (HERE / "playbook.md").read_text(encoding="utf-8")
    SKILL = (HERE / "SKILL.md").read_text(encoding="utf-8")

    @classmethod
    def section(cls, heading: str) -> str:
        """The text of a `## <heading>` section, up to the next one."""
        _, _, tail = cls.PLAYBOOK.partition(f"\n## {heading}\n")
        return tail.split("\n## ", 1)[0]

    @classmethod
    def table(cls, heading: str) -> list[list[str]]:
        rows = [
            [c.strip() for c in line.strip().strip("|").split("|")]
            for line in cls.section(heading).splitlines()
            if line.startswith("| ")
        ]
        return rows[2:]  # the header and its rule

    def test_the_checks_table_lists_the_fixtures_checks(self):
        ids = [re.sub(r"`", "", row[0]) for row in self.table("Checks")]
        self.assertEqual(ids, list(CATALOG))

    def test_the_floors_table_is_checks_py_floors(self):
        rows = {row[0]: row for row in self.table("Floors and noise")}
        want = {"Micro": "micro", "Request": "request", "Page load": "page-load"}
        self.assertEqual(set(rows), set(want))
        for name, klass in want.items():
            floor = rows[name][1]
            counts = [int(n) for n in re.findall(r"\d+", floor)]
            with self.subTest(klass):
                self.assertIn(checks.FLOORS[klass]["runs"], counts)
                if checks.FLOORS[klass]["warmups"] > 1:
                    self.assertIn(checks.FLOORS[klass]["warmups"], counts)
                self.assertEqual(
                    "a warm-up" in floor, checks.FLOORS[klass]["warmups"] == 1
                )
        self.assertIn(str(checks.P99_MIN_SAMPLES), rows["Request"][3])

    def test_the_metrics_table_is_checks_py_metric_vocabulary(self):
        rows = {re.sub("`", "", r[0]): r for r in self.table("Metrics")}
        self.assertEqual(list(rows), list(checks.METRICS))
        for metric, spec in checks.METRICS.items():
            _, unit, klass, threshold, _ = rows[metric]
            with self.subTest(metric):
                self.assertEqual(unit, spec["unit"])
                self.assertEqual((klass.replace(" ", "-"),), spec["klasses"])
                want = "none" if spec["threshold"] is None else str(spec["threshold"])
                self.assertEqual(threshold, want)

    def test_the_thresholds_and_severity_line_are_checks_py_constants(self):
        text = " ".join(self.PLAYBOOK.split())
        found = re.search(
            r"LCP at most ([\d.]+) s, INP at most (\d+) ms, CLS at most ([\d.]+)", text
        )
        assert found is not None
        self.assertEqual(
            checks.VITALS,
            {
                "lcp": round(float(found[1]) * 1000),
                "inp": int(found[2]),
                "cls": float(found[3]),
            },
        )
        pct = re.search(r"delta is (\d+)% or more", text)
        assert pct is not None
        self.assertEqual(int(pct[1]) / 100, checks.REL_MED)

    def test_every_reason_and_missing_kind_the_playbook_quotes_is_checks_py_s(self):
        text = " ".join(self.PLAYBOOK.split())
        known = {
            checks.INCONCLUSIVE_REASON,
            checks.NO_FIELD_REASON,
            *checks.BELOW_FLOOR_REASON.values(),
            *(reason for _, reason in checks.MISSING.values()),
        }
        quoted = [
            q
            for q in re.findall(r'"([^"]+)"', text)
            if re.match(
                r"(Inconclusive|Below the|No field|Needs dep|Untrusted|No base)", q
            )
        ]
        self.assertTrue(quoted)
        self.assertLessEqual(set(quoted), known)
        kinds = set(re.findall(r'missing: "([a-z-]+)"', text))
        self.assertTrue(kinds)
        self.assertLessEqual(kinds, set(checks.MISSING))
        for kind in checks.MISSING:
            with self.subTest(kind):
                self.assertIn(f"`{kind}`", text)

    def test_setup_is_a_declared_section_apart_from_the_measured_commands(self):
        setup, rest = checks.split_setup(self.PLAYBOOK)
        setup_commands = checks.commands_of(setup)
        self.assertTrue(any(checks.network_commands(c) for c in setup_commands))
        self.assertEqual(
            [c for c in checks.commands_of(rest) if checks.network_commands(c)], []
        )
        hosts = [h for c in checks.commands_of(rest) for h in checks.command_hosts(c)]
        self.assertIn("127.0.0.1", hosts)

    def test_every_installed_tool_is_run_from_the_setup_install_directory(self):
        _, rest = checks.split_setup(self.PLAYBOOK)
        runs = [c for c in checks.commands_of(rest) if "pnpm" in c and "exec" in c]
        self.assertTrue(runs)
        for command in runs:
            with self.subTest(command):
                self.assertIn("-C $B/perf-tools", command)

    def test_the_five_things_are_defined_before_measuring(self):
        for word in ("Workload", "Oracle", "Budget", "Environment", "Uncertainty"):
            with self.subTest(word):
                self.assertRegex(self.PLAYBOOK, rf"\*\*{word}\.\*\*")

    def test_the_commands_the_playbook_asks_for_exist(self):
        named = set(re.findall(r"checks\.py\"?\s+(\w+)", self.PLAYBOOK + self.SKILL))
        self.assertTrue(named)
        self.assertLessEqual(named, {"evaluate", "measurements", "findings", "hosts"})

    def test_the_heavy_work_lease_is_named_generically(self):
        for label, text in (("playbook", self.PLAYBOOK), ("skill", self.SKILL)):
            with self.subTest(label):
                self.assertIn("heavy-work lease", text)
                self.assertNotRegex(text, r"claude-config|~/|/Users/|/home/\w")

    def test_the_streaming_adapter_is_only_mentioned_as_deferred(self):
        for label, text in (("playbook", self.PLAYBOOK), ("skill", self.SKILL)):
            with self.subTest(label):
                self.assertIn("#793", text)
                self.assertRegex(text, r"(?i)deferred")

    def test_the_skill_never_reaches_a_sibling_skill_folder_by_path(self):
        # A standalone install has no sibling folders (the #790 defect).
        for label, text in (("playbook", self.PLAYBOOK), ("skill", self.SKILL)):
            with self.subTest(label):
                self.assertNotRegex(text, r"\]\(\.\./")
                self.assertNotRegex(
                    text, r"\.\./repo-audit|skills/engineering/repo-audit"
                )

    def test_the_frontmatter_has_the_required_keys(self):
        head = self.SKILL.split("---")[1]
        self.assertRegex(head, r"(?m)^name: perf-audit$")
        self.assertRegex(head, r"(?m)^disable-model-invocation: true$")
        self.assertRegex(head, r"(?m)^description:")


if __name__ == "__main__":
    unittest.main()
