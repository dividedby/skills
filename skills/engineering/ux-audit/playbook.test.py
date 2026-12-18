"""Self-tests for the ux-audit playbook's deterministic rules (checks.py).

Runs the rules over the #758 fixtures' expected results and over small inline
cases, without a browser, a device or a model. The statuses, run states and area
verdicts the rules give must match expectations.json; automation alone never
passes; a Chromium result never stands in for a real-device row; a report never
claims conformance; objective and heuristic findings are told apart.

Needs only the standard library. No browser, device, model call or network.

Run: python3 -B skills/engineering/ux-audit/playbook.test.py
"""

from __future__ import annotations

import copy
import importlib.util
import json
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from collections.abc import Sequence
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import ModuleType
from typing import Any, ClassVar, cast

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[2]


def load_module(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    cast(SourceFileLoader, spec.loader).exec_module(module)
    return module


# By path: other audit skills have modules named `checks` and `fixtures` too.
checks = load_module("ux_audit_checks_under_test", HERE / "checks.py")
migrate_findings = load_module(
    "ux_audit_migrate_findings", HERE / "shared" / "migrate_findings.py"
)

EXPECTATIONS = json.loads((HERE / "evals" / "expectations.json").read_text())
CATALOG = EXPECTATIONS["checks"]
FIXTURES = EXPECTATIONS["fixtures"]
PLATFORMS = EXPECTATIONS["platforms"]
REASONS = EXPECTATIONS["reasons"]
FIXTURE_NAMES = sorted(FIXTURES)


def rows_of(exp: dict) -> list[dict]:
    return exp["checks"]


def run_input(exp: dict) -> dict[str, Any]:
    """The `evaluate` input a run of this fixture would hand the script."""
    inputs = exp["inputs"]
    return {
        "device_answer": "yes" if inputs["real_device"] == "available" else "no",
        "attended": inputs.get("manual_review") != "unavailable",
        "checks": [
            {
                "check_id": r["check_id"],
                "evidence": r["evidence"],
                "defect": r["status"] == "fail",
            }
            for r in rows_of(exp)
        ],
        "findings": exp["findings_json"]["findings"],
    }


def finding(check_id: str = "no-keyboard-trap", **over: Any) -> dict[str, Any]:
    """A sound objective finding from the keyboard-trap fixture, then adjusted."""
    base = copy.deepcopy(FIXTURES["keyboard-trap"]["findings_json"]["findings"][0])
    base["check_id"] = check_id
    base.update(over)
    return base


def heuristic(**over: Any) -> dict[str, Any]:
    base = finding(
        "usability-error-recovery",
        key="ux:usability-error-recovery:#signup",
        claim=(
            "Submitting the sign-up form with a bad address clears every field and "
            "shows only 'Error'. Error recovery heuristic."
        ),
        confidence="medium",
        rule_source={"source": None, "revision": None},
    )
    base["evidence"] = [{"type": "text", "ref": "#signup"}]
    base.update(over)
    return base


class CatalogAgreesWithTheFixtures(unittest.TestCase):
    def test_the_checks_are_the_fixtures_checks_in_order(self):
        self.assertEqual(list(checks.ACCESSIBILITY_CHECKS), list(CATALOG))

    def test_each_check_has_the_fixtures_criterion_and_method(self):
        for check_id, (criterion, method) in checks.ACCESSIBILITY_CHECKS.items():
            with self.subTest(check_id):
                self.assertEqual(criterion, CATALOG[check_id]["wcag"])
                self.assertEqual(method, CATALOG[check_id]["method"])
                self.assertEqual(checks.LEVELS[criterion], CATALOG[check_id]["level"])

    def test_the_web_table_is_the_decided_one(self):
        self.assertEqual(list(checks.WEB_AUTOMATED), PLATFORMS["web"]["automated"])
        self.assertEqual(list(checks.WEB_MANUAL), PLATFORMS["web"]["manual-required"])

    def test_the_reasons_and_later_steps_are_the_decided_wording(self):
        self.assertEqual(checks.REAL_DEVICE_REASON, REASONS["real-device"])
        self.assertEqual(checks.MANUAL_REASON, REASONS["manual-required"])
        self.assertEqual(
            list(checks.LATER_STEPS), FIXTURES["hidden-focus"]["later_steps"]
        )

    def test_every_criterion_named_has_a_level_and_a_wcag_id(self):
        for criterion, level in checks.LEVELS.items():
            with self.subTest(criterion):
                self.assertRegex(criterion, r"^\d\.\d\.\d+$")
                self.assertIn(level, ("A", "AA"))

    def test_levels_hold_every_a_and_aa_criterion_of_wcag_22_and_no_parsing(self):
        by_level = [list(checks.LEVELS.values()).count(x) for x in ("A", "AA")]
        self.assertEqual(by_level, [31, 24])
        self.assertNotIn("4.1.1", checks.LEVELS)
        # Spot checks across the four principles, including 2.2's additions.
        for criterion, level in (
            ("1.4.11", "AA"),
            ("2.1.1", "A"),
            ("2.4.6", "AA"),
            ("2.5.3", "A"),
            ("2.5.7", "AA"),
            ("3.2.6", "A"),
        ):
            with self.subTest(criterion):
                self.assertEqual(checks.LEVELS[criterion], level)


class PlatformDefaultTests(unittest.TestCase):
    def test_web_splits_automated_from_manual_required(self):
        for criterion in PLATFORMS["web"]["automated"]:
            with self.subTest(criterion):
                self.assertEqual(
                    checks.platform_handling("web", criterion), "automated"
                )
        for criterion in PLATFORMS["web"]["manual-required"]:
            with self.subTest(criterion):
                self.assertEqual(
                    checks.platform_handling("web", criterion), "manual-required"
                )

    def test_any_3_3_criterion_is_manual_and_an_unlisted_one_is_too(self):
        for criterion in ("3.3.1", "3.3.8", "1.3.1", "2.4.3"):
            with self.subTest(criterion):
                self.assertEqual(
                    checks.platform_handling("web", criterion), "manual-required"
                )

    def test_a_userscript_is_not_applicable_unless_it_injects_visible_ui(self):
        self.assertEqual(
            checks.platform_handling("userscript", "1.4.3"), "not-applicable"
        )
        self.assertEqual(
            checks.platform_handling("userscript", "1.4.3", injects_ui=True),
            "automated",
        )
        self.assertEqual(
            checks.platform_handling("userscript", "2.4.7", injects_ui=True),
            "manual-required",
        )

    def test_native_is_all_manual_required(self):
        for criterion in ("1.1.1", "2.1.2", "2.4.7"):
            with self.subTest(criterion):
                self.assertEqual(
                    checks.platform_handling("native", criterion), "manual-required"
                )

    def test_an_unknown_platform_is_an_error_not_a_default(self):
        with self.assertRaises(ValueError):
            checks.platform_handling("tv", "1.1.1")


class DecideTests(unittest.TestCase):
    def test_every_fixture_row_gets_the_status_and_reason_expected(self):
        for name, exp in FIXTURES.items():
            for row in rows_of(exp):
                with self.subTest(fixture=name, check=row["check_id"]):
                    self.assertEqual(
                        checks.decide(
                            row["check_id"], row["evidence"], row["status"] == "fail"
                        ),
                        (row["status"], row["reason"]),
                    )

    def test_automation_alone_never_passes_even_when_clean(self):
        for check_id in ("contrast-minimum", "no-keyboard-trap", "focus-visible"):
            for evidence in (["axe"], ["probe"], ["axe", "probe"], []):
                with self.subTest(check=check_id, evidence=evidence):
                    status, reason = checks.decide(check_id, evidence, defect=False)
                    self.assertEqual(status, "not-assessed")
                    self.assertEqual(reason, "Needs manual check")

    def test_a_reading_of_the_source_alone_does_not_pass_either(self):
        self.assertEqual(
            checks.decide("focus-visible", ["static"], False)[0], "not-assessed"
        )

    def test_a_manual_review_behind_clean_automation_passes(self):
        self.assertEqual(
            checks.decide("contrast-minimum", ["axe", "manual-review"], False),
            ("pass", None),
        )

    def test_automation_that_shows_a_defect_fails_without_a_reviewer(self):
        self.assertEqual(
            checks.decide("no-keyboard-trap", ["probe"], True), ("fail", None)
        )

    def test_chromium_never_stands_in_for_a_real_device_row(self):
        for evidence in ([], ["probe"], ["axe", "probe", "manual-review", "static"]):
            for defect in (False, True):
                with self.subTest(evidence=evidence, defect=defect):
                    self.assertEqual(
                        checks.decide("reflow-real-device", evidence, defect),
                        ("not-assessed", "Needs real-device check"),
                    )

    def test_the_device_decides_its_own_row_both_ways(self):
        self.assertEqual(
            checks.decide("reflow-real-device", ["real-device"], False), ("pass", None)
        )
        self.assertEqual(
            checks.decide("reflow-real-device", ["real-device"], True), ("fail", None)
        )

    def test_a_tool_that_ran_and_failed_is_error_never_a_pass(self):
        message = "page.goto: net::ERR_CONNECTION_REFUSED"
        for check_id in ("no-keyboard-trap", "focus-visible-real-device"):
            for evidence in ([], ["axe"], ["axe", "manual-review", "real-device"]):
                with self.subTest(check=check_id, evidence=evidence):
                    self.assertEqual(
                        checks.decide(check_id, evidence, False, error=message),
                        ("error", message),
                    )
        # It outranks a tool that "never ran", and a heuristic row is no different.
        self.assertEqual(
            checks.decide("reflow", [], False, missing="Needs X", error=message),
            ("error", message),
        )
        self.assertEqual(
            checks.decide(
                "usability-task-flow", ["manual-review"], False, error=message
            ),
            ("error", message),
        )
        # A defect that the evidence already shows still fails the row.
        self.assertEqual(
            checks.decide("no-keyboard-trap", ["static"], True, error=message),
            ("fail", None),
        )
        with self.assertRaises(ValueError):
            checks.decide("reflow", [], False, error="  ")

    def test_an_error_row_makes_the_run_partial_and_the_area_not_ready(self):
        got = checks.evaluate(
            {
                "attended": True,
                "device_answer": "no",
                "checks": [
                    {
                        "check_id": "contrast-minimum",
                        "evidence": ["manual-review"],
                        "defect": False,
                        "error": "probe exited 2: navigation error",
                    }
                ],
            }
        )
        row = got["checks"][0]
        self.assertEqual(
            (row["status"], row["reason"]),
            ("error", "probe exited 2: navigation error"),
        )
        self.assertEqual(got["run_state"], "partial")
        self.assertEqual(got["areas"]["accessibility"]["verdict"], "not_assessed")

    def test_a_row_whose_tool_never_ran_says_why(self):
        reason = "Needs X: the repo-audit UI probe (Chromium)"
        self.assertEqual(
            checks.decide("no-keyboard-trap", [], False, missing=reason),
            ("not-assessed", reason),
        )

    def test_nonsense_input_is_an_error_never_a_pass(self):
        with self.assertRaises(ValueError):
            checks.decide("colour-wheel", ["axe"], False)
        with self.assertRaises(ValueError):
            checks.decide("reflow", ["telepathy"], False)
        with self.assertRaises(ValueError):
            checks.decide("reflow", [], True)


class NonCatalogCheckTests(unittest.TestCase):
    def test_an_objective_check_outside_the_catalog_is_decided_like_the_rest(self):
        decide = checks.decide
        self.assertEqual(
            decide("target-size", ["axe"], False, criterion="2.5.8"),
            ("not-assessed", "Needs manual check"),
        )
        self.assertEqual(
            decide("target-size", ["axe", "manual-review"], False, criterion="2.5.8"),
            ("pass", None),
        )
        self.assertEqual(
            decide("target-size", ["axe"], True, criterion="2.5.8"), ("fail", None)
        )

    def test_a_real_device_row_outside_the_catalog_rests_on_the_device(self):
        self.assertEqual(
            checks.decide(
                "target-size-real-device", ["probe"], False, criterion="2.5.8"
            ),
            ("not-assessed", "Needs real-device check"),
        )
        self.assertEqual(
            checks.decide(
                "target-size-real-device", ["real-device"], True, criterion="2.5.8"
            ),
            ("fail", None),
        )

    def test_an_unknown_id_or_criterion_is_an_error_never_a_pass(self):
        for check_id, criterion in (
            ("target-size", None),
            ("target-size", "9.9.9"),
            ("Target Size", "2.5.8"),
        ):
            sub = self.subTest(check_id=check_id, criterion=criterion)
            with sub, self.assertRaises(ValueError):
                checks.decide(check_id, ["manual-review"], False, criterion=criterion)

    def test_a_heuristic_check_is_judged_and_never_cleared_by_automation(self):
        self.assertEqual(
            checks.decide("usability-task-flow", ["probe"], False),
            ("not-assessed", "Needs manual check"),
        )
        self.assertEqual(
            checks.decide("usability-task-flow", ["manual-review"], False),
            ("pass", None),
        )
        with self.assertRaises(ValueError):
            checks.decide(
                "usability-task-flow", ["manual-review"], False, criterion="2.4.7"
            )

    def test_a_heuristic_row_needs_a_judgement_to_pass_or_fail(self):
        for check_id in ("usability-task-flow", "visual-hierarchy"):
            for evidence in (["probe"], ["axe"], ["axe", "probe"], []):
                for defect in (False, True):
                    if defect and not evidence:
                        continue
                    with self.subTest(check=check_id, evidence=evidence, defect=defect):
                        self.assertEqual(
                            checks.decide(check_id, evidence, defect),
                            ("not-assessed", "Needs manual check"),
                        )
            self.assertEqual(
                checks.decide(check_id, ["probe", "static"], True), ("fail", None)
            )
            self.assertEqual(
                checks.decide(check_id, ["manual-review"], True), ("fail", None)
            )
            # A read of the source alone shows a defect but never clears one.
            self.assertEqual(
                checks.decide(check_id, ["static"], False)[0], "not-assessed"
            )


class AddedCriterionTests(unittest.TestCase):
    """A criterion outside the fixtures, 2.1.1 Keyboard, end to end."""

    def test_it_is_decided_and_its_finding_validated(self):
        self.assertEqual(
            checks.decide("keyboard-operable", ["probe"], True, criterion="2.1.1"),
            ("fail", None),
        )
        f = finding(
            "keyboard-operable",
            key="ux:keyboard-operable:menu.js:3",
            claim="The menu opens on hover only. WCAG 2.2 SC 2.1.1 (level A).",
            rule_source={
                "source": "https://www.w3.org/TR/WCAG22/",
                "revision": "WCAG 2.2 SC 2.1.1",
            },
        )
        f["evidence"][0]["ref"] = "menu.js:3"
        self.assertEqual(checks.validate_finding(f), [])
        self.assertTrue(
            checks.validate_finding({**f, "claim": "Hover only. SC 2.1.1 (level AA)."})
        )


def with_floor(rows: list[dict], findings: Sequence[dict] = ()) -> list[dict]:
    """The rows and every other floor check of the areas they touch as not
    applicable, so a test sees only the rows it gives."""
    given = {r["check_id"] for r in rows}
    areas = {checks.area_of(r["check_id"]) for r in [*rows, *findings]}
    return [
        *rows,
        *(
            {
                "check_id": c,
                "evidence": [],
                "defect": False,
                "applicable": False,
                "reason": "not under test",
            }
            for area in checks.AREAS
            if area in areas
            for c in checks.floor_checks(area)
            if c not in given
        ),
    ]


class AreaVerdictTests(unittest.TestCase):
    def evaluate(self, rows: list[dict], findings: list[dict], attended: bool = True):
        return checks.evaluate(
            {
                "attended": attended,
                "device_answer": "no",
                "checks": with_floor(rows, findings),
                "findings": findings,
            }
        )

    def test_each_assessment_gets_its_own_verdict(self):
        got = self.evaluate(
            [
                {
                    "check_id": "contrast-minimum",
                    "evidence": ["axe", "manual-review"],
                    "defect": False,
                },
                {
                    "check_id": "usability-error-recovery",
                    "evidence": ["manual-review"],
                    "defect": True,
                },
                {
                    "check_id": "visual-hierarchy",
                    "evidence": ["probe"],
                    "defect": False,
                },
            ],
            [{"check_id": "usability-error-recovery", "severity": "med"}],
        )
        self.assertEqual(
            {
                a: (v["verdict"], v["not_assessed_reason"])
                for a, v in got["areas"].items()
            },
            {
                "accessibility": ("ready", None),
                "usability": ("ready_with_fixes", None),
                "content-branding": ("not_assessed", "Needs manual check"),
            },
        )
        self.assertEqual(got["run_state"], "partial")

    def test_a_blocker_in_one_area_does_not_touch_another(self):
        got = self.evaluate(
            [
                {"check_id": "no-keyboard-trap", "evidence": ["probe"], "defect": True},
                {
                    "check_id": "usability-task-flow",
                    "evidence": ["manual-review"],
                    "defect": False,
                },
            ],
            [{"check_id": "no-keyboard-trap", "severity": "blocker"}],
        )
        self.assertEqual(got["areas"]["accessibility"]["verdict"], "not_ready")
        self.assertEqual(got["areas"]["usability"]["verdict"], "ready")

    def test_a_failed_row_with_no_finding_is_never_ready(self):
        for check_id, area in (
            ("no-keyboard-trap", "accessibility"),
            ("usability-task-flow", "usability"),
        ):
            with self.subTest(check_id):
                got = self.evaluate(
                    [
                        {
                            "check_id": check_id,
                            "evidence": ["probe", "manual-review"],
                            "defect": True,
                        }
                    ],
                    [],
                )
                self.assertEqual(got["areas"][area]["verdict"], "ready_with_fixes")
                self.assertEqual(got["areas"][area]["unmatched_failures"], [check_id])
        # ... also when another row of the area is a gap.
        got = self.evaluate(
            [
                {"check_id": "no-keyboard-trap", "evidence": ["probe"], "defect": True},
                {"check_id": "contrast-minimum", "evidence": ["axe"], "defect": False},
            ],
            [],
        )
        self.assertEqual(got["areas"]["accessibility"]["verdict"], "ready_with_fixes")

    def test_a_finding_for_the_failed_row_settles_the_verdict_by_severity(self):
        got = self.evaluate(
            [{"check_id": "no-keyboard-trap", "evidence": ["probe"], "defect": True}],
            [{"check_id": "no-keyboard-trap", "severity": "blocker"}],
        )
        self.assertEqual(got["areas"]["accessibility"]["verdict"], "not_ready")
        self.assertEqual(got["areas"]["accessibility"]["unmatched_failures"], [])

    def test_gaps_and_failed_rows_outrank_a_low_severity_finding(self):
        ok = {"check_id": "contrast-minimum", "evidence": ["axe"], "defect": False}
        bad = {"check_id": "no-keyboard-trap", "evidence": ["probe"], "defect": True}
        low = [{"check_id": "no-keyboard-trap", "severity": "low"}]
        # A low finding with a gap: never ready.
        got = self.evaluate([ok], low)
        self.assertEqual(
            (
                got["areas"]["accessibility"]["verdict"],
                got["areas"]["accessibility"]["not_assessed_reason"],
            ),
            ("not_assessed", "Needs manual check"),
        )
        # A low finding on a failed row: never ready, matched or not.
        got = self.evaluate([bad], low)
        self.assertEqual(got["areas"]["accessibility"]["verdict"], "ready_with_fixes")
        # Both: the failed row outranks the gap.
        got = self.evaluate([bad, ok], low)
        self.assertEqual(got["areas"]["accessibility"]["verdict"], "ready_with_fixes")

    def test_area_verdict_order_is_blocker_fixes_gap_then_ready(self):
        gap = ["Needs manual check"]
        cases = (
            ((["low"], gap, 0), ("not_assessed", "Needs manual check")),
            ((["low"], [], 1), ("ready_with_fixes", None)),
            ((["low"], gap, 1), ("ready_with_fixes", None)),
            (([], gap, 1), ("ready_with_fixes", None)),
            ((["med"], gap, 0), ("ready_with_fixes", None)),
            ((["blocker", "low"], gap, 1), ("not_ready", None)),
            ((["low"], [], 0), ("ready", None)),
            (([], [], 0), ("ready", None)),
        )
        for args, want in cases:
            with self.subTest(args=args):
                self.assertEqual(checks.area_verdict(*args, primary=()), want)

    def test_a_non_catalog_objective_row_counts_under_accessibility(self):
        got = self.evaluate(
            [
                {
                    "check_id": "target-size",
                    "criterion": "2.5.8",
                    "evidence": ["axe"],
                    "defect": False,
                }
            ],
            [],
        )
        self.assertEqual(got["areas"]["accessibility"]["verdict"], "not_assessed")
        self.assertNotIn("usability", got["areas"])


class RollUpTests(unittest.TestCase):
    def test_the_run_state_of_every_fixture_follows_its_statuses(self):
        for name, exp in FIXTURES.items():
            with self.subTest(name):
                self.assertEqual(
                    checks.run_state(r["status"] for r in rows_of(exp)),
                    exp["run_state"],
                )

    def test_an_unknown_status_is_rejected(self):
        with self.assertRaises(ValueError):
            checks.run_state(["pass", "green"])

    def test_not_applicable_is_not_a_gap(self):
        self.assertEqual(checks.run_state(["pass", "not-applicable"]), "complete")
        for gap in ("not-assessed", "error", "blocked"):
            with self.subTest(gap):
                self.assertEqual(checks.run_state(["pass", gap]), "partial")

    def test_each_fixtures_area_verdict_is_the_scorecards(self):
        for name, exp in FIXTURES.items():
            doc = exp["findings_json"]
            (card,) = doc["scorecard"]["areas"]
            gaps = [
                r["reason"]
                for r in rows_of(exp)
                if r["status"] in ("not-assessed", "error", "blocked")
            ]
            with self.subTest(name):
                self.assertEqual(
                    checks.area_verdict(
                        [f["severity"] for f in doc["findings"]], gaps, primary=()
                    ),
                    (card["verdict"], card["not_assessed_reason"]),
                )

    def test_a_gap_is_never_rolled_up_into_ready(self):
        verdict, reason = checks.area_verdict([], ["Needs manual check"], primary=())
        self.assertEqual((verdict, reason), ("not_assessed", "Needs manual check"))

    def test_the_worst_finding_sets_the_verdict(self):
        self.assertEqual(
            checks.area_verdict(["low", "blocker"], [], primary=())[0], "not_ready"
        )
        self.assertEqual(
            checks.area_verdict(["low", "med"], [], primary=())[0], "ready_with_fixes"
        )
        self.assertEqual(checks.area_verdict(["low"], [], primary=())[0], "ready")
        with self.assertRaises(ValueError):
            checks.area_verdict(["critical"], [], primary=())


class DevicePlanTests(unittest.TestCase):
    def test_only_a_yes_in_an_attended_run_uses_the_device(self):
        plan = checks.device_plan("yes", attended=True)
        self.assertEqual(plan, {"run": True, "reason": None, "later_steps": []})

    def test_no_answer_no_or_an_unattended_run_skips_the_device(self):
        for answer, attended in (
            ("no", True),
            (None, True),
            ("yes", False),
            ("no", False),
            (None, False),
        ):
            with self.subTest(answer=answer, attended=attended):
                plan = checks.device_plan(answer, attended)
                self.assertFalse(plan["run"])
                self.assertEqual(plan["reason"], "Needs real-device check")
                self.assertEqual(
                    plan["later_steps"], FIXTURES["hidden-focus"]["later_steps"]
                )

    def test_the_simulator_is_never_a_later_step(self):
        plan = checks.device_plan(None, attended=False)
        self.assertNotIn("imulator", " ".join(plan["later_steps"]))
        self.assertIn("mobile-safari", " ".join(plan["later_steps"]))

    def test_an_answer_that_is_not_yes_or_no_is_rejected(self):
        with self.assertRaises(ValueError):
            checks.device_plan("maybe", attended=True)


class EvaluateTests(unittest.TestCase):
    def test_a_whole_run_of_each_fixture_gives_its_expected_result(self):
        for name, exp in FIXTURES.items():
            got = checks.evaluate(run_input(exp))
            (card,) = exp["findings_json"]["scorecard"]["areas"]
            with self.subTest(name):
                self.assertEqual(
                    [(r["check_id"], r["status"], r["reason"]) for r in got["checks"]],
                    [(r["check_id"], r["status"], r["reason"]) for r in rows_of(exp)],
                )
                self.assertEqual(got["run_state"], exp["run_state"])
                self.assertEqual(
                    got["areas"],
                    {
                        "accessibility": {
                            "verdict": card["verdict"],
                            "not_assessed_reason": card["not_assessed_reason"],
                            "unmatched_failures": [],
                        }
                    },
                )
                self.assertEqual(
                    got["device"]["run"], exp["inputs"]["real_device"] == "available"
                )

    def test_a_manual_review_in_an_unattended_run_is_not_counted(self):
        got = checks.evaluate(
            {
                "attended": False,
                "device_answer": None,
                "checks": [
                    {
                        "check_id": "contrast-minimum",
                        "evidence": ["axe", "manual-review"],
                        "defect": False,
                    }
                ],
            }
        )
        row = got["checks"][0]
        self.assertEqual(
            (row["status"], row["reason"]), ("not-assessed", "Needs manual check")
        )
        self.assertEqual(got["run_state"], "partial")
        self.assertEqual(got["areas"]["accessibility"]["verdict"], "not_assessed")

    def test_device_evidence_without_a_yes_is_not_counted(self):
        got = checks.evaluate(
            {
                "attended": True,
                "device_answer": "no",
                "checks": [
                    {
                        "check_id": "reflow-real-device",
                        "evidence": ["real-device"],
                        "defect": False,
                    }
                ],
            }
        )
        self.assertEqual(got["checks"][0]["status"], "not-assessed")


class FindingTests(unittest.TestCase):
    """AC-09-3 and AC-09-4."""

    def test_every_fixture_finding_is_sound_and_a_valid_v2_finding(self):
        for name, exp in FIXTURES.items():
            doc = exp["findings_json"]
            with self.subTest(name):
                self.assertEqual(migrate_findings.validate(doc), [])
                for f in doc["findings"]:
                    self.assertEqual(checks.validate_finding(f), [])

    def test_an_objective_finding_names_its_criterion_and_level(self):
        for check_id, (criterion, _) in checks.ACCESSIBILITY_CHECKS.items():
            level = checks.LEVELS[criterion]
            sound = finding(
                check_id,
                key=f"ux:{check_id}:promo.js:7",
                claim=f"Something fails. WCAG 2.2 SC {criterion} (level {level}).",
                rule_source={
                    "source": "https://www.w3.org/TR/WCAG22/",
                    "revision": f"WCAG 2.2 SC {criterion}",
                },
            )
            sound["evidence"][0]["ref"] = "promo.js:7"
            with self.subTest(check_id):
                self.assertEqual(checks.validate_finding(sound), [])
                for claim in (
                    f"Something fails. WCAG 2.2 SC {criterion}.",
                    f"Something fails. (level {level}).",
                    "Something fails.",
                ):
                    self.assertTrue(
                        checks.validate_finding({**sound, "claim": claim}), claim
                    )

    def test_a_criterion_id_is_matched_on_boundaries(self):
        longer = finding(claim="Trap. WCAG 2.2 SC 2.1.21 (level A).")
        self.assertTrue(checks.validate_finding(longer))
        dotted = finding(claim="Trap. WCAG 2.2 SC 2.1.2.1 (level A).")
        self.assertTrue(checks.validate_finding(dotted))
        for claim in (
            "Trap. WCAG 2.2 SC 2.1.2 (level A).",
            "Trap, see WCAG 2.2 SC 2.1.2, (level A).",
        ):
            with self.subTest(claim):
                self.assertEqual(checks.validate_finding(finding(claim=claim)), [])

    def test_a_finding_citing_the_wrong_criterion_or_source_is_rejected(self):
        wrong_level = finding(claim="Trap. WCAG 2.2 SC 2.1.2 (level AA).")
        self.assertTrue(checks.validate_finding(wrong_level))
        wrong_source = finding(
            rule_source={
                "source": "https://www.w3.org/TR/WCAG22/",
                "revision": "WCAG 2.2",
            }
        )
        self.assertTrue(checks.validate_finding(wrong_source))

    def test_a_key_that_is_not_the_check_and_first_ref_is_rejected(self):
        self.assertTrue(
            checks.validate_finding(finding(key="ux:no-keyboard-trap:elsewhere"))
        )
        self.assertTrue(checks.validate_finding(finding(domain="hygiene")))

    def test_objective_and_heuristic_checks_are_different_classes(self):
        classes = {c: checks.finding_class(c) for c in checks.ACCESSIBILITY_CHECKS}
        self.assertEqual(set(classes.values()), {"objective"})
        for check_id in (
            "usability-task-flow",
            "usability-error-recovery",
            "visual-hierarchy",
        ):
            with self.subTest(check_id):
                self.assertEqual(checks.finding_class(check_id), "heuristic")
        self.assertNotEqual(checks.OBJECTIVE, checks.HEURISTIC)
        with self.assertRaises(ValueError):
            checks.finding_class("perf-lcp")

    def test_a_sound_heuristic_finding_passes_and_is_a_valid_v2_finding(self):
        f = heuristic()
        self.assertEqual(checks.validate_finding(f), [])
        doc = copy.deepcopy(FIXTURES["keyboard-trap"]["findings_json"])
        doc["findings"] = [f]
        self.assertEqual(migrate_findings.validate(doc), [])

    def test_a_heuristic_finding_cannot_smuggle_a_criterion_in_any_wording(self):
        def source(url: str | None, revision: str | None = None) -> dict[str, Any]:
            return {"rule_source": {"source": url, "revision": revision}}

        for over in (
            {"claim": "Errors are unclear. See success criterion 3.3.1."},
            {"claim": "Errors are unclear: 3.3.1 Error Identification (level A)."},
            {"claim": "Errors are unclear, a level AA issue."},
            {"claim": "Errors are unclear, a Level AA failure."},
            {"claim": "Errors are unclear. Success Criteria apply."},
            {"claim": "Errors are unclear and fail WCAG 2.2 Error Identification."},
            {"claim": "Errors are unclear: a WCAG AA issue."},
            {"claim": "Errors are unclear: a wcag22 issue."},
            {"fix": "Name the field, as 3.3.2 asks."},
            {"fix": "Fix per SC 3.3.2."},
            {"limitations": ["See SC 3.3.1"]},
            {"limitations": ["Chromium only.", "Also a Level A matter."]},
            {"proof": {"type": "static", "detail": "Fails WCAG 2.2 3.3.1."}},
            {"evidence": [{"type": "text", "ref": "wcag22 3.3.1"}]},
            source("https://www.w3.org/TR/WCAG22"),
            source("HTTPS://WWW.W3.ORG/tr/wcag21/"),
            source("https://www.w3.org/TR/2024/REC-WCAG22-20241212/"),
            source("https://www.w3.org/WAI/WCAG22/Understanding/error-identification"),
            source("https://www.w3.org/WAI/WCAG22/quickref/"),
            source("https://www.w3.org/WAI/tutorials/forms/"),
            source("https://www.w3.org/TR/css-text-3/"),
            source(None, "WCAG 2.2 SC 3.3.1"),
            source(None, "WCAG 2.2"),
            source(None, "WCAG22 Error Identification"),
            source(None, "SC 3.3.1"),
        ):
            with self.subTest(over=over):
                self.assertTrue(checks.validate_finding(heuristic(**over)))

    def test_ordinary_heuristic_prose_is_not_mistaken_for_a_criterion(self):
        sound = heuristic(
            claim=(
                "The form clears on error and shows 2.5 seconds of blank. A high "
                "level overview of the flow shows the same loss at every step."
            ),
            fix="Keep the typed values and name the field in the message.",
            limitations=["Judged on one 375 px screenshot of the sign-up state."],
            rule_source={
                "source": "https://www.nngroup.com/articles/ten-usability-heuristics/",
                "revision": "2020-01-01",
            },
        )
        self.assertEqual(checks.validate_finding(sound), [])

    def test_a_revision_may_record_the_edition_read_but_must_name_the_criterion(self):
        for revision, sound in (
            ("WCAG 2.2 SC 2.1.2", True),
            ("WCAG 2.2 (2024-12-12) SC 2.1.2", True),
            ("WCAG 2.2, W3C Recommendation 12 December 2024, SC 2.1.2", True),
            ("WCAG 2.2 (2024-12-12) SC 2.4.7", False),
            ("WCAG 2.2 (2024-12-12)", False),
            ("WCAG 2.2 SC 2.1.2 and SC 2.4.7", False),
            ("WCAG 2.1 SC 2.1.2", False),
        ):
            with self.subTest(revision):
                f = finding(
                    rule_source={
                        "source": "https://www.w3.org/TR/WCAG22/",
                        "revision": revision,
                    }
                )
                self.assertEqual(checks.validate_finding(f) == [], sound)

    def test_a_heuristic_finding_cannot_pose_as_a_criterion_or_claim_certainty(self):
        for over in (
            {"claim": "Clearing the form is bad. WCAG 2.2 SC 3.3.1 (level A)."},
            {
                "rule_source": {
                    "source": "https://www.w3.org/TR/WCAG22/",
                    "revision": "WCAG 2.2 SC 3.3.1",
                }
            },
            {"confidence": "high"},
        ):
            with self.subTest(over=list(over)):
                self.assertTrue(checks.validate_finding(heuristic(**over)))

    def test_an_unknown_check_id_is_a_problem(self):
        self.assertTrue(checks.validate_finding(finding("sparkle-index")))

    def test_a_check_outside_the_catalog_with_a_known_criterion_is_sound(self):
        sound = finding(
            "target-size",
            key="ux:target-size:index.html:12",
            claim="The close button is 16 by 16 px. WCAG 2.2 SC 2.5.8 (level AA).",
            rule_source={
                "source": "https://www.w3.org/TR/WCAG22/",
                "revision": "WCAG 2.2 SC 2.5.8",
            },
        )
        sound["evidence"][0]["ref"] = "index.html:12"
        self.assertEqual(checks.validate_finding(sound), [])
        self.assertEqual(checks.finding_class("target-size", "2.5.8"), "objective")
        # The criterion and level it names must hold together.
        wrong = {**sound, "claim": "Too small. WCAG 2.2 SC 2.5.8 (level A)."}
        self.assertTrue(checks.validate_finding(wrong))

    def test_an_id_that_names_no_known_criterion_or_is_malformed_is_rejected(self):
        for check_id, revision in (
            ("target-size", "WCAG 2.2 SC 9.9.9"),
            ("target-size", "WCAG 2.2"),
            ("Target Size!", "WCAG 2.2 SC 2.5.8"),
            ("target:size", "WCAG 2.2 SC 2.5.8"),
        ):
            with self.subTest(check_id=check_id, revision=revision):
                bad = finding(
                    check_id,
                    key=f"ux:{check_id}:promo.js:7",
                    rule_source={
                        "source": "https://www.w3.org/TR/WCAG22/",
                        "revision": revision,
                    },
                )
                self.assertTrue(checks.validate_finding(bad))
        with self.assertRaises(ValueError):
            checks.check_spec("target-size", "9.9.9")
        with self.assertRaises(ValueError):
            checks.check_spec("focus-visible", "2.1.2")

    def test_a_conformance_claim_in_a_finding_is_a_problem(self):
        for field, text in (
            (
                "claim",
                "Trap. WCAG 2.2 SC 2.1.2 (level A). Otherwise the page is compliant.",
            ),
            ("fix", "Remove the handler so the page conforms."),
            ("limitations", ["Chromium only; the page meets WCAG elsewhere."]),
        ):
            with self.subTest(field):
                over: dict[str, Any] = {field: text}
                self.assertTrue(checks.validate_finding(finding(**over)))


class ConformanceStringTests(unittest.TestCase):
    """AC-09-2: no report claims conformance, least of all from automation."""

    CLAIMS = (
        "The page is WCAG compliant.",
        "WCAG 2.2 AA compliance was confirmed by axe.",
        "This site conforms to WCAG 2.2.",
        "It complies with level AA.",
        "The page meets WCAG 2.2 AA.",
        "Passes all WCAG checks.",
        "Non-conformant on 2.4.7.",
        "The page meets the WCAG 2.2 AA standard.",
        "The UI satisfies the requirements of WCAG.",
        "It meets WCAG.",
        "The page passes WCAG at level AA.",
        "A WCAG 2.2 AA conformant site.",
        "WCAG 2.2 AA compliant.",
        "The site is not WCAG compliant.",
        "WCAG 2.2 AA: passed.",
        "WCAG 2.2 AA - all checks pass.",
        "WCAG 2.2 AA: met.",
        "WCAG 2.2 level AA passes.",
        "All WCAG 2.2 AA success criteria are satisfied.",
        "All WCAG 2.2 AA success criteria are fulfilled.",
        "All WCAG 2.2 Level AA success criteria checked were satisfied.",
        "All WCAG 2.2 Level AA success criteria evaluated on this page were satisfied.",
        "The WCAG 2.2 Level AA success criteria in scope are all satisfied.",
        "Every WCAG 2.2 A and AA success criterion we tested was met.",
        "The site meets WCAG 2.2 AA except SC 2.4.7.",
        "Passes WCAG 2.2 AA except SC 2.4.7 (focus visible).",
        "Meets WCAG 2.2 AA, including SC 2.5.8.",
        "The site meets WCAG2.2 AA.",
        "Met WCAG 2.2 SC 1.4.3 and every other level AA criterion.",
        "The checkout flow meets WCAG 2.2 Level AA; SC 2.4.7 needs a manual check.",
        "No conformance claim is made, but the page is conformant.",
    )
    HONEST = (
        "No axe findings. Needs manual check: contrast-minimum (axe only).",
        "Focus visible: fail (WCAG 2.2 SC 2.4.7, level AA).",
        "Target size: met (WCAG 2.2 SC 2.5.8, level AA).",
        "The listed checks on the listed flows; not a statement about the page as a whole.",
        "Needs real-device check: focus-visible-real-device.",
        "This report makes no conformance claim.",
        "No WCAG conformance claim is made.",
        "Conformance is not claimed.",
        "WCAG compliance is not stated; the listed checks ran on the listed flows.",
        "This audit does not claim WCAG conformance.",
        "This is not a conformance statement.",
        "focus-visible: pass (WCAG 2.2 SC 2.4.7, level AA).",
        "WCAG 2.2 SC 2.4.7 (level AA): pass, with a manual review behind it.",
        "No WCAG 2.2 conformance claim is made; the page was not tested as a whole.",
        "Axe passes: color-contrast. WCAG 2.2 SC 1.4.3 still needs a manual check.",
    )

    def test_each_claim_is_found(self):
        for text in self.CLAIMS:
            with self.subTest(text):
                self.assertTrue(checks.conformance_claims(text))

    def test_a_report_that_states_only_what_ran_has_no_claim(self):
        for text in self.HONEST:
            with self.subTest(text):
                self.assertEqual(checks.conformance_claims(text), [])

    def test_the_findings_of_every_fixture_make_no_claim(self):
        for name, exp in FIXTURES.items():
            with self.subTest(name):
                self.assertEqual(
                    checks.conformance_claims(json.dumps(exp["findings_json"])), []
                )

    def test_the_search_ignores_case(self):
        self.assertTrue(checks.conformance_claims("wcag COMPLIANT"))


class ConformanceStatusFormTests(unittest.TestCase):
    """A criterion's own status is not a claim; the three forms that say so are narrow.

    Each form binds one verdict to one WCAG anchor. A base `_CLAIM` match is
    dropped only when both are bound, so anything the base guard catches beyond
    that pair is still caught.
    """

    FORMS: ClassVar[dict[str, re.Pattern[str]]] = dict(checks._STATUS_FORMS)

    # form -> (texts it matches, texts it must not match)
    CASES: ClassVar[dict[str, tuple[tuple[str, ...], tuple[str, ...]]]] = {
        "status-then-bracket": (
            (
                "met (WCAG 1.4.3)",
                "- met (WCAG 1.4.3)",
                "Checkout page. Met (WCAG 2.2 SC 2.5.8, level AA).",
                "| Contrast | met (WCAG 1.4.3) |",
                "Focus visible: passed (WCAG 2.4.7, level AA).",
            ),
            (
                "Contrast met (WCAG 1.4.3)",
                "met (WCAG 2.2 AA)",
                "met (WCAG 1.4.3 and all other AA criteria)",
                "met (WCAG 1.4.3 to 4.1.3)",
                "met (WCAG 1.4.3-4.1.3)",
                "met (WCAG 1.4.312)",
            ),
        ),
        "bracket-then-status": (
            (
                "Contrast (WCAG 1.4.3): passed",
                "Contrast on the page (WCAG 1.4.3): met",
                "Contrast (WCAG 2.2 SC 1.4.3, AA): met.",
                "(WCAG 1.4.3): passed, after a manual review",
            ),
            (
                "(WCAG 2.2 AA): passed",
                "(WCAG 1.4.3 and 2.4.7): passed",
                "(WCAG 1.4.3): passed everything else",
                "Contrast (WCAG 1.4.3) passed",
            ),
        ),
        "label-then-status": (
            (
                "WCAG 2.4.7 (level AA): pass.",
                "WCAG 2.2 1.4.3: pass.",
                "WCAG 1.4.3: met; WCAG 2.4.7: passed.",
                "WCAG 2.4.7, level AA: passed, after a manual review.",
            ),
            (
                "WCAG 2.2 AA: passed.",
                "WCAG 1.4.3 and 2.4.7: passed",
                "WCAG 1.4.3-4.1.3: passed",
                "WCAG 1.4.3: passed everything else",
                "Contrast WCAG 1.4.3: passed",
            ),
        ),
    }
    # Claims the first rewrite of the guard lost, now caught again.
    LOST = (
        "WCAG 1.1.1 to 4.1.3: all met, the page passes",
        "WCAG 1.4.3 through 4.1.3, all passed",
        "Under WCAG 1.4.3 and all of level AA the page passed",
        "met (WCAG 1.4.3 and all other AA criteria)",
    )
    # One criterion's status, cited without "SC": not a claim.
    CITATIONS = (
        "met (WCAG 1.4.3)",
        "Contrast (WCAG 1.4.3): passed",
        "WCAG 2.4.7 (level AA): pass.",
        "Contrast: met (WCAG 1.4.3); focus: met (WCAG 2.4.7).",
        "Contrast: met (WCAG 1.4.3).",
        "Contrast: met (WCAG 2.2 1.4.3, level AA).",
        "Focus visible: passed (WCAG 2.4.7, level AA).",
        "WCAG 2.2 1.4.3: pass.",
        "Focus: passed (wcag 2.4.7).",
        "Target size: met (WCAG SC 2.5.8).",
        "- met (WCAG 1.4.3)",
        "| Contrast | met (WCAG 1.4.3) |",
        "Contrast (WCAG 2.2 SC 1.4.3, AA): met.",
        "WCAG 1.4.3: met; WCAG 2.4.7: passed.",
        "Line one.\nmet (WCAG 1.4.3)",
        "WCAG 2.4.7, level AA: passed, after a manual review.",
        "Focus visible on the checkout page: passed (WCAG 2.4.7).",
        "Checkout page. Contrast: met (WCAG 1.4.3).",
        "Contrast on the page (WCAG 1.4.3): met",
    )
    # A status next to a cited criterion must not hide a claim around it.
    HIDDEN = (
        "The page passes: met (WCAG 1.4.3)",
        "met (WCAG 1.4.3), the page passes",
        "Contrast: met (WCAG 1.4.3) and everything else passed",
        "Met (WCAG 1.4.3). The page meets WCAG.",
        "Meets (WCAG 2.2 AA).",
        "WCAG 2.4.7 (level AA): pass. WCAG 2.2 AA: passed.",
        "(WCAG 1.4.3): passed, as did all of WCAG 2.2 AA",
        "(WCAG 1.4.3): passes all WCAG checks",
        "WCAG 2.2 AA: passed (WCAG 1.4.3)",
        "WCAG 2.2 AA and WCAG 2.4.7: passed",
        "WCAG 4.1.3: all met, the page passes",
        "The page meets WCAG 2.4.7: pass",
        "The page passes (WCAG 1.4.3)",
        "All criteria are met (WCAG 1.4.3)",
        "met (WCAG 1.4.3-4.1.3)",
        "met (WCAG 1.4.3, 2.4.7 and the rest)",
        "met (WCAG 1.4.3 etc.)",
        "met (WCAG 2.2)",
        "met (WCAG 2.2 AA)",
        "met (WCAG)",
        "met (all of WCAG 1.4.3)",
        "met (WCAG 1.4.3 & all AA)",
        "WCAG 1.4.3 and 2.4.7: passed",
        "WCAG 1.4.3, 2.4.7: met",
        "WCAG 2.2 AA (1.4.3): passed",
        "WCAG 1.4.3 (every other criterion): passed",
        "WCAG 1.4.3: passed everything else too meets WCAG",
        "Contrast (WCAG 1.4.3): passed, so the page meets WCAG",
        "Contrast (WCAG 1.4.3): passed all of level AA under WCAG 2.2",
        "met (WCAG 1.4.3) is compliant",
        "Everything passed, see (WCAG 1.4.3)",
        "WCAG 2.2 AA; contrast: met (WCAG 1.4.3)",
        "Contrast: met (WCAG 1.4.3); the product passes",
        "Contrast: met (WCAG 1.4.3); all of level AA is met",
        "the page passes; WCAG 1.4.3: met",
        "Page passes WCAG; contrast (WCAG 1.4.3): passed",
        "met (WCAG 1.4.3)(WCAG 2.2 AA)",
        "met (WCAG 1.4.3) throughout WCAG 2.2 AA: passed",
    )
    # Whole-page labels: the form binds, but the label speaks for the page.
    WHOLE_LABEL = (
        "The page: passed (WCAG 1.4.3)",
        "Overall: passed (WCAG 1.4.3)",
        "All criteria: met (WCAG 1.4.3)",
        "the page (WCAG 1.4.3): passes",
        "Everything (WCAG 1.4.3): met",
        "This site: meets (WCAG 1.4.3)",
        "All of it - met (WCAG 1.4.3)",
        "Every check: WCAG 1.4.3: met",
        "Whole product: passed (WCAG 1.4.3)",
        "Entire app (WCAG 1.4.3): met",
        "Each page: passed (WCAG 2.4.7)",
        "Site: fully met WCAG 1.4.3",
    )

    def test_every_form_has_cases(self):
        self.assertEqual(set(self.FORMS), set(self.CASES))

    def test_each_form_matches_its_statuses(self):
        for name, (positive, _) in self.CASES.items():
            for text in positive:
                with self.subTest(name, text=text):
                    self.assertTrue(self.FORMS[name].search(text))

    def test_each_form_skips_what_is_not_its_status(self):
        for name, (_, negative) in self.CASES.items():
            for text in negative:
                with self.subTest(name, text=text):
                    self.assertIsNone(self.FORMS[name].search(text))

    def test_one_criterion_cited_without_sc_is_not_a_claim(self):
        for text in self.CITATIONS:
            with self.subTest(text):
                self.assertEqual(checks.conformance_claims(text), [])

    def test_the_claims_the_first_rewrite_lost_are_found(self):
        for text in self.LOST:
            with self.subTest(text):
                self.assertTrue(checks.conformance_claims(text))

    def test_a_cited_criterion_does_not_hide_a_claim_around_it(self):
        for text in self.HIDDEN:
            with self.subTest(text):
                self.assertTrue(checks.conformance_claims(text))

    def test_a_status_labelled_for_the_whole_page_is_a_claim(self):
        for text in self.WHOLE_LABEL:
            with self.subTest(text):
                self.assertTrue(checks.conformance_claims(text))

    def test_the_claim_reported_is_the_base_phrase(self):
        self.assertEqual(
            checks.conformance_claims("Met (WCAG 1.4.3). The page meets WCAG."),
            ["meets WCAG"],
        )

    def test_the_gap_between_verdict_and_wcag_is_capped(self):
        self.assertEqual(checks.conformance_claims("met " + "x" * 300 + " wcag"), [])
        self.assertTrue(checks.conformance_claims("met " + "x" * 150 + " wcag"))
        self.assertEqual(checks.conformance_claims("wcag " + "x" * 300 + " met"), [])

    def test_a_long_run_of_spaces_does_not_stall_the_guard(self):
        for text in (
            "(" + " " * 50_000 + "WCAG 1.4.3)",
            "met" + " " * 50_000 + "(WCAG 1.4.3)",
            "WCAG 1.4.3" + " " * 50_000 + ":",
            "wcag" + " " * 50_000,
        ):
            start = time.monotonic()
            checks.conformance_claims(text)
            self.assertLess(time.monotonic() - start, 2.0)

    def test_the_guard_never_flags_what_the_base_pattern_does_not(self):
        tables = (
            ConformanceStringTests.CLAIMS
            + ConformanceStringTests.HONEST
            + self.LOST
            + self.CITATIONS
            + self.HIDDEN
            + self.WHOLE_LABEL
        )
        words = (
            "met", "meets", "passed", "passes", "pass", "satisfied", "all",
            "the page", "WCAG", "WCAG 2.2", "WCAG 1.4.3", "(WCAG 1.4.3)",
            "(WCAG 2.2 SC 1.4.3, level AA)", "SC", "AA", "level AA", ":", ";",
            ",", ".", "(", ")", "to", "and", "4.1.3", "Contrast", "compliant",
            "no conformance claim", "\n", "-", "2.2",
        )  # fmt: skip
        rng = random.Random(814)
        generated = []
        for _ in range(3000):
            text = " ".join(rng.choice(words) for _ in range(rng.randint(2, 9)))
            for mark in (" :", " ;", " ,", " ."):
                text = text.replace(mark, mark[1])
            generated.append(text)
        for text in (*tables, *generated):
            flagged = checks.conformance_claims(text)
            masked = checks._DISCLAIMER.sub(" ", text)
            base = [m.group(0) for m in checks._CLAIM.finditer(masked)]
            if flagged:
                self.assertTrue(base, text)
            if not any(form.search(masked) for _, form in checks._STATUS_FORMS):
                self.assertEqual(flagged, base, text)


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
        exp = FIXTURES["no-safari"]
        proc = self.run_cli("evaluate", json.dumps(run_input(exp)))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertEqual(out["run_state"], "partial")
        self.assertEqual(out["areas"]["accessibility"]["verdict"], "not_assessed")
        self.assertEqual(
            [r["status"] for r in out["checks"]], [r["status"] for r in rows_of(exp)]
        )

    def test_report_exits_non_zero_on_a_claim_and_zero_without_one(self):
        bad = self.run_cli("report", "# Report\n\nThe page is WCAG compliant.\n")
        self.assertEqual(bad.returncode, 1)
        self.assertEqual(
            json.loads(bad.stdout)["conformance_claims"], ["WCAG compliant"]
        )
        good = self.run_cli("report", "# Report\n\nNeeds manual check.\n")
        self.assertEqual(good.returncode, 0)

    def test_findings_exits_non_zero_on_an_unsound_finding(self):
        sound = FIXTURES["hidden-focus"]["findings_json"]
        self.assertEqual(self.run_cli("findings", json.dumps(sound)).returncode, 0)
        broken = copy.deepcopy(sound)
        broken["findings"][0]["claim"] = "Outline removed."
        proc = self.run_cli("findings", json.dumps(broken))
        self.assertEqual(proc.returncode, 1)
        self.assertTrue(json.loads(proc.stdout)["problems"])

    def test_a_standalone_copy_runs_with_the_checkout_absent(self):
        skill = self.root / "installed" / "ux-audit"
        skill.mkdir(parents=True)
        shutil.copy(HERE / "checks.py", skill / "checks.py")
        shutil.copytree(HERE / "shared", skill / "shared")
        proc = self.run_cli("report", "Needs manual check.\n", skill=skill)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_a_missing_helper_stops_the_script_naming_it(self):
        skill = self.root / "no-shared" / "ux-audit"
        skill.mkdir(parents=True)
        shutil.copy(HERE / "checks.py", skill / "checks.py")
        proc = self.run_cli("report", "Needs manual check.\n", skill=skill)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("status.py", proc.stderr)
        with self.assertRaises(checks.HelperNotFound):
            checks.load_helper("status.py", str(skill))


class PlaybookTests(unittest.TestCase):
    PLAYBOOK = (HERE / "playbook.md").read_text(encoding="utf-8")
    SKILL = (HERE / "SKILL.md").read_text(encoding="utf-8")

    def test_the_playbook_names_every_check_and_the_web_criteria(self):
        for check_id in CATALOG:
            with self.subTest(check_id):
                self.assertIn(f"`{check_id}`", self.PLAYBOOK)
        for criterion in checks.WEB_AUTOMATED + checks.WEB_MANUAL:
            with self.subTest(criterion):
                self.assertIn(criterion, self.PLAYBOOK)

    def test_the_skill_never_reaches_a_sibling_skill_folder_by_path(self):
        # A standalone install has no sibling folders (the #790 defect).
        for label, text in (("playbook", self.PLAYBOOK), ("skill", self.SKILL)):
            with self.subTest(label):
                self.assertNotRegex(text, r"\]\(\.\./")
                self.assertNotRegex(
                    text, r"\.\./repo-audit|skills/engineering/repo-audit"
                )

    def test_the_decided_reason_wording_is_in_the_playbook(self):
        for reason in (checks.REAL_DEVICE_REASON, checks.MANUAL_REASON):
            with self.subTest(reason):
                self.assertIn(f'"{reason}"', self.PLAYBOOK)

    def test_the_device_rules_of_the_mobile_safari_skill_are_kept(self):
        for rule in ("--force", "needs", "--page", "lab down"):
            with self.subTest(rule):
                self.assertIn(rule, self.PLAYBOOK)

    def test_the_docs_hold_no_private_path(self):
        for label, text in (("playbook", self.PLAYBOOK), ("skill", self.SKILL)):
            with self.subTest(label):
                self.assertIsNone(re.search(r"/Users/|/home/\w", text))


# ------------------------------------------------------------ verdict gate (#851)

VERDICT_GATE = load_module("ux_verdict_gate", HERE / "shared" / "status.py")
GATE_AREAS = ("accessibility", "usability", "content-branding")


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
                    "accessibility",
                    {"verdict": verdict, "not_assessed_reason": why},
                    why,
                )
                self.assertEqual(VERDICT_GATE.verdict_problems(doc), [])


PROBE = "Needs X: the repo-audit UI probe (Chromium)"


def probe_row(check_id: str, criterion: str | None = None) -> dict[str, Any]:
    return {
        "check_id": check_id,
        "evidence": [],
        "defect": False,
        "missing": PROBE,
        **({"criterion": criterion} if criterion else {}),
    }


def manual_row(check_id: str, criterion: str | None = None) -> dict[str, Any]:
    return {
        "check_id": check_id,
        "evidence": [],
        "defect": False,
        **({"criterion": criterion} if criterion else {}),
    }


def failed_row(check_id: str, criterion: str | None = None) -> dict[str, Any]:
    return {
        "check_id": check_id,
        "evidence": ["static"],
        "defect": True,
        **({"criterion": criterion} if criterion else {}),
    }


# The rows a real run (the pilot) gave: 16 accessibility checks of which 1 ran,
# usability 4 of which 2 ran, visual design 3 of which 1 ran.
PILOT_ROWS = [
    probe_row("contrast-minimum"),
    probe_row("no-keyboard-trap"),
    manual_row("focus-visible"),
    manual_row("focus-visible-real-device"),
    manual_row("reflow"),
    manual_row("reflow-real-device"),
    probe_row("target-size", "2.5.8"),
    manual_row("target-size-real-device", "2.5.8"),
    probe_row("name-role-value", "4.1.2"),
    probe_row("non-text-content", "1.1.1"),
    manual_row("non-text-contrast", "1.4.11"),
    manual_row("text-spacing", "1.4.12"),
    manual_row("status-messages", "4.1.3"),
    manual_row("error-identification", "3.3.1"),
    manual_row("label-in-name", "2.5.3"),
    failed_row("focus-order", "2.4.3"),
    manual_row("usability-task-flow"),
    manual_row("usability-system-status"),
    failed_row("usability-error-recovery"),
    failed_row("usability-error-prevention"),
    manual_row("visual-hierarchy"),
    manual_row("visual-consistency"),
    failed_row("visual-type-scale"),
]
PILOT_FINDINGS = [
    {"check_id": "focus-order", "severity": "med"},
    {"check_id": "usability-error-recovery", "severity": "med"},
    {"check_id": "usability-error-prevention", "severity": "low"},
    {"check_id": "visual-type-scale", "severity": "low"},
]


class PlannedMethodsTests(unittest.TestCase):
    """Planned methods are the area's floor plus the rows given; a majority
    skipped is Not assessed."""

    def run_rows(self, rows, findings=(), **over):
        return checks.evaluate(
            {
                "attended": False,
                "device_answer": "no",
                "checks": rows,
                "findings": list(findings),
                **over,
            }
        )

    def test_a_run_that_mostly_did_not_run_is_not_assessed_with_the_count(self):
        out = self.run_rows(PILOT_ROWS, PILOT_FINDINGS)
        self.assertEqual(
            {a: v["verdict"] for a, v in out["areas"].items()},
            {
                "accessibility": "not_assessed",
                "usability": "ready_with_fixes",
                "content-branding": "not_assessed",
            },
        )
        self.assertEqual(
            out["areas"]["accessibility"]["not_assessed_reason"],
            f"15 of 16 planned methods not run: {PROBE}",
        )
        self.assertEqual(
            out["areas"]["content-branding"]["not_assessed_reason"],
            "2 of 3 planned methods not run: Needs manual check",
        )
        self.assertEqual(len(out["coverage"]["accessibility"]["planned_methods"]), 16)
        self.assertEqual(len(out["coverage"]["accessibility"]["skipped_methods"]), 15)

    def test_exactly_half_skipped_keeps_the_verdict(self):
        out = self.run_rows(PILOT_ROWS, PILOT_FINDINGS)
        usability = out["coverage"]["usability"]
        self.assertEqual(len(usability["planned_methods"]), 4)
        self.assertEqual(len(usability["skipped_methods"]), 2)
        self.assertEqual(out["areas"]["usability"]["verdict"], "ready_with_fixes")

    def test_skipping_exactly_the_accessibility_primaries_is_not_assessed(self):
        # The four other floor checks ran and one failed with a Med finding, so the
        # area is ready_with_fixes and only 2 of 6 planned methods are skipped.
        def ran(check_id: str, defect: bool = False) -> dict[str, Any]:
            kind = (
                "real-device" if check_id.endswith("-real-device") else "manual-review"
            )
            return {"check_id": check_id, "evidence": [kind], "defect": defect}

        def gap(check_id: str) -> dict[str, Any]:
            return {
                "check_id": check_id,
                "evidence": [],
                "defect": False,
                "missing": "no browser",
            }

        others = [
            ran(c, defect=c == "reflow")
            for c in checks.ACCESSIBILITY_CHECKS
            if c not in checks.PRIMARY_OF["accessibility"]
        ]
        finding = [{"check_id": "reflow", "severity": "med"}]
        doc = {"attended": True, "device_answer": "yes", "findings": finding}
        both = checks.evaluate(
            {**doc, "checks": [*others, *map(gap, checks.PRIMARY_OF["accessibility"])]}
        )
        cover = both["coverage"]["accessibility"]
        self.assertEqual(len(cover["skipped_methods"]), 2)
        self.assertEqual(
            cover["primary_methods"], list(checks.PRIMARY_OF["accessibility"])
        )
        self.assertEqual(both["areas"]["accessibility"]["verdict"], "not_assessed")
        self.assertEqual(
            both["areas"]["accessibility"]["not_assessed_reason"],
            "primary method(s) not run: contrast-minimum, no-keyboard-trap: no browser",
        )
        # One primary running leaves the verdict.
        one = checks.evaluate(
            {
                **doc,
                "checks": [*others, ran("contrast-minimum"), gap("no-keyboard-trap")],
            }
        )
        self.assertEqual(one["areas"]["accessibility"]["verdict"], "ready_with_fixes")

    def test_every_planned_usability_method_is_primary(self):
        out = self.run_rows(PILOT_ROWS, PILOT_FINDINGS)
        cover = out["coverage"]["usability"]
        self.assertEqual(cover["primary_methods"], cover["planned_methods"])

    def test_each_expectations_primaries_follow_the_codes_rule(self):
        for name, exp in FIXTURES.items():
            for cover in exp["findings_json"]["coverage"]:
                with self.subTest(fixture=name, area=cover["area"]):
                    planned = cover["planned_methods"]
                    want = [m for m in checks.PRIMARY_OF[cover["area"]] if m in planned]
                    self.assertEqual(cover["primary_methods"], want or planned)

    def test_a_blocker_stays_not_ready_with_most_methods_skipped(self):
        out = self.run_rows(
            [probe_row("contrast-minimum"), failed_row("no-keyboard-trap")],
            [{"check_id": "no-keyboard-trap", "severity": "blocker"}],
        )
        self.assertEqual(out["areas"]["accessibility"]["verdict"], "not_ready")

    def test_leaving_a_check_out_never_scores_better_than_reporting_it(self):
        for area in checks.AREAS:
            floor = checks.floor_checks(area)
            for check_id in floor:

                def passing(c: str) -> dict[str, Any]:
                    kind = (
                        "real-device" if c.endswith("-real-device") else "manual-review"
                    )
                    return {"check_id": c, "evidence": [kind], "defect": False}

                others = [passing(c) for c in floor if c != check_id]
                gap = {
                    "check_id": check_id,
                    "evidence": [],
                    "defect": False,
                    "missing": checks.NO_ROW_REASON,
                }
                runs = {
                    label: checks.evaluate(
                        {"attended": True, "device_answer": "yes", "checks": rows}
                    )
                    for label, rows in (("reported", [*others, gap]), ("left", others))
                }
                left, said = runs["left"], runs["reported"]
                with self.subTest(area=area, check_id=check_id):
                    self.assertEqual(left["run_state"], said["run_state"])
                    self.assertEqual(left["run_state"], "partial")
                    self.assertEqual(
                        left["areas"][area]["verdict"], said["areas"][area]["verdict"]
                    )
                    self.assertEqual(
                        left["coverage"][area]["planned_methods"],
                        said["coverage"][area]["planned_methods"],
                    )
                    self.assertEqual(
                        [
                            m["method"]
                            for m in left["coverage"][area]["skipped_methods"]
                        ],
                        [
                            m["method"]
                            for m in said["coverage"][area]["skipped_methods"]
                        ],
                    )

    def test_a_floor_check_with_no_row_is_planned_and_skipped(self):
        out = self.run_rows([manual_row("contrast-minimum")])
        cover = out["coverage"]["accessibility"]
        self.assertEqual(cover["planned_methods"], list(checks.ACCESSIBILITY_CHECKS))
        self.assertEqual(
            [m["method"] for m in cover["skipped_methods"]],
            list(checks.ACCESSIBILITY_CHECKS),
        )
        self.assertEqual(cover["skipped_methods"][1]["reason"], checks.NO_ROW_REASON)
        self.assertEqual(out["areas"]["accessibility"]["verdict"], "not_assessed")
        # An area with no row and no finding is left out, and plans nothing.
        self.assertNotIn("usability", out["coverage"])

    def test_a_not_applicable_row_is_in_neither_list(self):
        rows = [
            {
                "check_id": c,
                "evidence": [],
                "defect": False,
                "applicable": False,
                "reason": "no UI",
            }
            for c in checks.ACCESSIBILITY_CHECKS
        ]
        out = self.run_rows(rows)
        cover = out["coverage"]["accessibility"]
        self.assertEqual((cover["planned_methods"], cover["skipped_methods"]), ([], []))
        self.assertEqual([r["status"] for r in out["checks"]], ["not-applicable"] * 6)
        self.assertEqual(out["areas"]["accessibility"]["verdict"], "not_assessed")

    def test_a_defect_or_no_reason_on_a_not_applicable_row_is_an_error(self):
        base = {"check_id": "reflow", "evidence": ["static"], "applicable": False}
        for label, row in {
            "a defect": {**base, "defect": True, "reason": "no UI"},
            "no reason": {**base, "defect": False},
        }.items():
            with self.subTest(label), self.assertRaises(ValueError):
                self.run_rows([row])

    def test_the_printed_coverage_passes_the_strict_gate(self):
        out = self.run_rows(PILOT_ROWS, PILOT_FINDINGS)
        for area, v in out["areas"].items():
            cover = out["coverage"][area]
            doc = {
                "scorecard": {
                    "areas": [
                        {
                            "area": area,
                            "applies": True,
                            "verdict": v["verdict"],
                            "not_assessed_reason": v["not_assessed_reason"],
                        }
                    ],
                    "packages": [],
                },
                "coverage": [
                    {
                        "area": area,
                        "read": True,
                        "ran": False,
                        "measured": False,
                        "browsed": False,
                        "not_assessed_reason": v["not_assessed_reason"],
                        **cover,
                    }
                ],
                "findings": [],
            }
            with self.subTest(area):
                self.assertEqual(
                    VERDICT_GATE.verdict_problems(doc, require_planned=True), []
                )

    def test_the_heuristic_floor_is_the_ids_the_playbook_names(self):
        playbook = (HERE / "playbook.md").read_text(encoding="utf-8")
        for check_id in checks.HEURISTIC_CHECKS:
            with self.subTest(check_id):
                self.assertIn(f"`{check_id}`", playbook)
        self.assertEqual(
            sorted(checks.HEURISTIC_CHECKS),
            sorted(re.findall(r"- `((?:usability|visual)-[a-z-]+)`:", playbook)),
        )


if __name__ == "__main__":
    unittest.main()
