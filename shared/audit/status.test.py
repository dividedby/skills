"""Self-tests for status.py.

Standard library only.

Run: python3 -B shared/audit/status.test.py
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import status as st


class ValidatorTests(unittest.TestCase):
    CHECK_STATUSES = (
        "pass",
        "fail",
        "not-applicable",
        "not-assessed",
        "error",
        "blocked",
    )
    RUN_STATES = ("complete", "partial", "failed", "budget-exhausted")

    def test_every_check_status_is_accepted_and_returned(self):
        for value in self.CHECK_STATUSES:
            with self.subTest(value=value):
                self.assertEqual(st.validate_check_status(value), value)

    def test_every_run_state_is_accepted_and_returned(self):
        for value in self.RUN_STATES:
            with self.subTest(value=value):
                self.assertEqual(st.validate_run_state(value), value)

    def test_value_sets_are_exactly_the_specified_ones(self):
        self.assertEqual(st.CHECK_STATUSES, frozenset(self.CHECK_STATUSES))
        self.assertEqual(st.RUN_STATES, frozenset(self.RUN_STATES))

    def test_invalid_check_status_is_rejected(self):
        # Run states and near-misses are not check statuses.
        for value in (
            "complete",
            "passed",
            "PASS",
            "not_applicable",
            "",
            None,
            1,
            True,
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                st.validate_check_status(value)

    def test_invalid_run_state_is_rejected(self):
        # Check statuses and near-misses are not run states.
        for value in ("pass", "completed", "Complete", "budget_exhausted", "", None, 0):
            with self.subTest(value=value), self.assertRaises(ValueError):
                st.validate_run_state(value)


class ScannerStatusTests(unittest.TestCase):
    def test_failed_scanner_is_error_never_pass(self):
        # Each outcome is a scanner that did not run or report cleanly; some
        # also carry findings == 0, which must not be read as a clean pass.
        failed = {
            "non-zero exit": st.ScannerOutcome(exit_code=2, findings=0),
            "non-zero exit, no output": st.ScannerOutcome(exit_code=1),
            "killed by signal": st.ScannerOutcome(exit_code=-9, findings=0),
            "no exit code": st.ScannerOutcome(findings=0),
            "boolean exit code": st.ScannerOutcome(exit_code=False, findings=0),
            "boolean exit code declared as findings": st.ScannerOutcome(
                exit_code=True, findings=3, findings_exit_codes=frozenset({1})
            ),
            "raised": st.ScannerOutcome(exit_code=0, findings=0, raised=True),
            "timed out": st.ScannerOutcome(exit_code=0, findings=0, timed_out=True),
            "unparseable output": st.ScannerOutcome(exit_code=0, findings=None),
            "negative count": st.ScannerOutcome(exit_code=0, findings=-1),
            "boolean count": st.ScannerOutcome(exit_code=0, findings=False),
            "undeclared exit code": st.ScannerOutcome(
                exit_code=2, findings=3, findings_exit_codes=frozenset({1})
            ),
            "findings exit code but zero findings": st.ScannerOutcome(
                exit_code=1, findings=0, findings_exit_codes=frozenset({1})
            ),
            "findings exit code, unparseable output": st.ScannerOutcome(
                exit_code=1, findings=None, findings_exit_codes=frozenset({1})
            ),
        }
        for name, outcome in failed.items():
            with self.subTest(name):
                self.assertEqual(st.check_status_from_scanner(outcome), "error")

    def test_clean_run_with_no_findings_is_pass(self):
        outcome = st.ScannerOutcome(exit_code=0, findings=0)
        self.assertEqual(st.check_status_from_scanner(outcome), "pass")

    def test_clean_run_with_findings_is_fail(self):
        outcome = st.ScannerOutcome(exit_code=0, findings=3)
        self.assertEqual(st.check_status_from_scanner(outcome), "fail")

    def test_declared_findings_exit_code_with_findings_is_fail(self):
        # ruff and eslint exit 1 when they find problems; that is a real result.
        outcome = st.ScannerOutcome(
            exit_code=1, findings=3, findings_exit_codes=frozenset({1})
        )
        self.assertEqual(st.check_status_from_scanner(outcome), "fail")

    def test_findings_exit_scanner_that_exits_clean_is_pass(self):
        outcome = st.ScannerOutcome(
            exit_code=0, findings=0, findings_exit_codes=frozenset({1})
        )
        self.assertEqual(st.check_status_from_scanner(outcome), "pass")


def _doc(card: dict, cov: dict | None = None, packages: list | None = None) -> dict:
    """A findings v2 document holding one area row and its coverage row."""
    row = {
        "area": "repo-hygiene",
        "applies": True,
        "verdict": "ready",
        "not_assessed_reason": None,
        "top_finding": None,
        **card,
    }
    coverage = {
        "area": row["area"],
        "read": True,
        "ran": False,
        "measured": False,
        "browsed": False,
        "not_assessed_reason": None,
        "skipped_methods": [],
        **(cov or {}),
    }
    return {
        "scorecard": {"areas": [row], "packages": packages or []},
        "coverage": [coverage],
    }


class VerdictProblemTests(unittest.TestCase):
    """An area can never claim readiness that its own coverage does not support."""

    def test_pass_verdicts_with_a_gap_or_no_applicability_are_refused(self):
        cases = {
            "area row reason": ({"not_assessed_reason": "Needs X: a remote"}, None),
            "coverage row reason": ({}, {"not_assessed_reason": "3 values unsourced"}),
            "does not apply": ({"applies": False}, None),
            "no method recorded": ({}, {"read": False}),
        }
        for verdict in ("ready", "ready_with_fixes"):
            for name, (card, cov) in cases.items():
                with self.subTest(verdict=verdict, case=name):
                    problems = st.verdict_problems(
                        _doc({"verdict": verdict, **card}, cov)
                    )
                    self.assertEqual(len(problems), 1, problems)
                    self.assertIn("repo-hygiene", problems[0])

    def test_honest_rows_pass(self):
        cases = {
            "ready, nothing skipped": ({}, None),
            "gap declared as a skipped method": (
                {"verdict": "ready_with_fixes"},
                {"skipped_methods": [{"method": "fleet-standards", "reason": "x"}]},
            ),
            "not assessed with its reason": (
                {"verdict": "not_assessed", "not_assessed_reason": "Needs X"},
                {"not_assessed_reason": "Needs X"},
            ),
            "does not apply, not assessed": (
                {
                    "applies": False,
                    "verdict": "not_assessed",
                    "not_assessed_reason": "n/a",
                },
                None,
            ),
            "not ready despite a gap": (
                {"verdict": "not_ready", "not_assessed_reason": "Needs X"},
                None,
            ),
        }
        for name, (card, cov) in cases.items():
            with self.subTest(case=name):
                self.assertEqual(st.verdict_problems(_doc(card, cov)), [])

    def test_not_assessed_needs_a_reason_on_its_scorecard_row(self):
        for cov in (None, {"not_assessed_reason": "Needs X"}):
            with self.subTest(cov=cov):
                doc = _doc({"verdict": "not_assessed"}, cov)
                self.assertEqual(len(st.verdict_problems(doc)), 1)

    def test_package_pass_verdict_with_a_reason_is_refused(self):
        pkg = {
            "package": "web",
            "type": "app",
            "verdict": "ready",
            "not_assessed_reason": "not built",
            "top_finding": None,
        }
        problems = st.verdict_problems(_doc({}, None, [pkg]))
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("web", problems[0])

    def test_cli_exit_code_follows_the_problems(self):
        import json
        import subprocess
        import tempfile

        script = Path(st.__file__)
        for card, code in (({}, 0), ({"applies": False}, 1)):
            with self.subTest(card=card), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "findings.json"
                path.write_text(json.dumps(_doc(card)))
                proc = subprocess.run(
                    [sys.executable, "-B", str(script), "check-verdicts", str(path)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, code, proc.stdout + proc.stderr)

    def test_cli_unreadable_document_is_an_error_not_a_pass(self):
        import subprocess

        proc = subprocess.run(
            [
                sys.executable,
                "-B",
                str(Path(st.__file__)),
                "check-verdicts",
                "/nonexistent.json",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 2)


def _methods(total: int, skipped: int, primary: list[str] | None = None) -> dict:
    """A coverage row planning `total` methods, the first `skipped` of them skipped.

    The primary is the last planned method unless `primary` says otherwise, so the
    majority rule is what a case exercises until every method is skipped."""
    planned = [f"m{i}" for i in range(total)]
    row = {
        "planned_methods": planned,
        "skipped_methods": [
            {"method": m, "reason": "Needs X"} for m in planned[:skipped]
        ],
    }
    if planned:
        row["primary_methods"] = planned[-1:] if primary is None else primary
    return row


class PlannedMethodTests(unittest.TestCase):
    """A pass verdict holds only while at most half the planned methods are skipped."""

    def test_majority_rule_has_its_edge_at_a_tie(self):
        # (planned, skipped, refused)
        for planned, skipped, refused in (
            (2, 1, False),
            (2, 2, True),
            (3, 2, True),
            (6, 3, False),
            (7, 4, True),
            (4, 0, False),
            (0, 0, False),
        ):
            self.assertEqual(st.mostly_skipped(planned, skipped), refused)
            for verdict in ("ready", "ready_with_fixes"):
                for strict in (False, True):
                    with self.subTest(
                        planned=planned, skipped=skipped, verdict=verdict, strict=strict
                    ):
                        doc = _doc({"verdict": verdict}, _methods(planned, skipped))
                        problems = st.verdict_problems(doc, require_planned=strict)
                        if planned == 0:
                            # An empty list is "no planned_methods".
                            self.assertEqual(len(problems), 1 if strict else 0)
                        else:
                            self.assertEqual(
                                len(problems), 1 if refused else 0, problems
                            )
                        if refused:
                            self.assertIn(
                                f"{skipped} of {planned} planned methods skipped",
                                problems[0],
                            )

    def test_no_planned_methods_is_lenient_by_default_and_refused_when_strict(self):
        cases = {
            "field absent": lambda doc: None,
            "empty list": lambda doc: doc["coverage"][0].update(planned_methods=[]),
            "no coverage row": lambda doc: doc.update(coverage=[]),
        }
        for name, mutate in cases.items():
            with self.subTest(case=name):
                doc = _doc({})
                mutate(doc)
                self.assertEqual(st.verdict_problems(doc), [])
                strict = st.verdict_problems(doc, require_planned=True)
                self.assertEqual(len(strict), 1, strict)
                self.assertIn("no planned_methods", strict[0])

    def test_skipped_method_outside_planned_is_refused_in_both_modes(self):
        cov = {
            "planned_methods": ["a", "b"],
            "primary_methods": ["b"],
            "skipped_methods": [{"method": "c", "reason": "x"}],
        }
        for strict in (False, True):
            with self.subTest(strict=strict):
                problems = st.verdict_problems(_doc({}, cov), require_planned=strict)
                self.assertEqual(len(problems), 1, problems)
                self.assertIn("skipped method c is not in planned_methods", problems[0])

    def test_duplicate_ids_count_once(self):
        cov = {
            "planned_methods": ["a", "a", "b", "c"],
            "primary_methods": ["c"],
            "skipped_methods": [
                {"method": "a", "reason": "x"},
                {"method": "a", "reason": "y"},
            ],
        }
        # One of three distinct methods is skipped.
        self.assertEqual(st.verdict_problems(_doc({}, cov), require_planned=True), [])

    def test_verdicts_that_do_not_pass_are_untouched(self):
        cases = {
            "not_ready": {"verdict": "not_ready"},
            "not_assessed": {
                "verdict": "not_assessed",
                "not_assessed_reason": "Needs X",
            },
        }
        for name, card in cases.items():
            for strict in (False, True):
                with self.subTest(case=name, strict=strict):
                    doc = _doc(card, _methods(2, 2))
                    self.assertEqual(
                        st.verdict_problems(doc, require_planned=strict), []
                    )

    def test_packages_are_untouched_by_the_planned_rules(self):
        pkg = {"package": "web", "type": "app", "verdict": "ready", "top_finding": None}
        doc = _doc({"verdict": "not_ready"}, None, [pkg])
        self.assertEqual(st.verdict_problems(doc, require_planned=True), [])

    def test_overall_ready_with_a_listed_med_or_higher_finding_is_refused_only_when_strict(
        self,
    ):
        for severity in ("blocker", "high", "med"):
            with self.subTest(severity=severity):
                doc = _doc({}, _methods(2, 0))
                doc["scorecard"]["overall"] = "ready"
                doc["findings"] = [
                    {"id": "f-low", "severity": "low"},
                    {"id": "f-1", "severity": severity},
                ]
                self.assertEqual(st.verdict_problems(doc), [])
                problems = st.verdict_problems(doc, require_planned=True)
                self.assertEqual(
                    problems, [f"overall: ready with a {severity} finding listed (f-1)"]
                )

    def test_overall_rule_leaves_other_overalls_and_low_findings_alone(self):
        for overall, severity in (
            ("ready", "low"),
            ("ready_with_fixes", "med"),
            ("not_assessed", "high"),
        ):
            with self.subTest(overall=overall, severity=severity):
                doc = _doc({}, _methods(2, 0))
                doc["scorecard"]["overall"] = overall
                doc["findings"] = [{"id": "f-1", "severity": severity}]
                self.assertEqual(st.verdict_problems(doc, require_planned=True), [])


class PrimaryMethodGateTests(unittest.TestCase):
    """A pass verdict cannot rest on an area whose primary methods were all skipped."""

    def _cov(self, planned, primary, skipped):
        return {
            "planned_methods": planned,
            "primary_methods": primary,
            "skipped_methods": [{"method": m, "reason": "Needs X"} for m in skipped],
        }

    def test_every_primary_skipped_is_refused_even_at_a_tie(self):
        # (planned, primary, skipped, refused): a tie of 1 of 2 passes the majority
        # rule, so only the primary rule can refuse the first row.
        for planned, primary, skipped, refused in (
            (["a", "b"], ["a"], ["a"], True),
            (["a", "b"], ["a"], ["b"], False),
            (["a", "b", "c", "d"], ["a", "b"], ["a", "b"], True),
            (["a", "b", "c", "d"], ["a", "b"], ["a"], False),
            (["a", "b"], ["a", "b"], [], False),
        ):
            for verdict in ("ready", "ready_with_fixes"):
                for strict in (False, True):
                    with self.subTest(
                        primary=primary, skipped=skipped, verdict=verdict, strict=strict
                    ):
                        doc = _doc(
                            {"verdict": verdict}, self._cov(planned, primary, skipped)
                        )
                        problems = st.verdict_problems(doc, require_planned=strict)
                        if refused:
                            self.assertEqual(
                                problems,
                                [
                                    f"repo-hygiene: {verdict} with every primary method skipped"
                                ],
                            )
                        else:
                            self.assertEqual(problems, [])

    def test_a_mostly_skipped_area_is_refused_once(self):
        doc = _doc({}, self._cov(["a", "b", "c"], ["a"], ["a", "b"]))
        problems = st.verdict_problems(doc, require_planned=True)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("2 of 3 planned methods skipped", problems[0])

    def test_a_primary_outside_planned_or_an_empty_list_is_refused_in_both_modes(self):
        cases = {
            "not planned": (["z"], "primary method z is not in planned_methods"),
            "empty": ([], "primary_methods is empty"),
        }
        for name, (primary, message) in cases.items():
            for strict in (False, True):
                with self.subTest(case=name, strict=strict):
                    doc = _doc({}, self._cov(["a", "b"], primary, []))
                    problems = st.verdict_problems(doc, require_planned=strict)
                    self.assertEqual(len(problems), 1, problems)
                    self.assertIn(message, problems[0])

    def test_absent_primary_methods_is_lenient_by_default_and_refused_when_strict(self):
        cov = self._cov(["a", "b"], ["a"], ["a"])
        del cov["primary_methods"]
        doc = _doc({}, cov)
        self.assertEqual(st.verdict_problems(doc), [])
        problems = st.verdict_problems(doc, require_planned=True)
        self.assertEqual(problems, ["repo-hygiene: ready with no primary_methods"])

    def test_not_ready_and_not_assessed_keep_their_verdict(self):
        cards = (
            {"verdict": "not_ready"},
            {"verdict": "not_assessed", "not_assessed_reason": "Needs X"},
        )
        for card in cards:
            for strict in (False, True):
                with self.subTest(card=card, strict=strict):
                    doc = _doc(card, self._cov(["a", "b"], ["a"], ["a"]))
                    self.assertEqual(
                        st.verdict_problems(doc, require_planned=strict), []
                    )


class MethodCoverageTests(unittest.TestCase):
    def test_not_applicable_is_in_neither_list(self):
        planned, skipped = st.method_coverage(
            [("a", "pass", None), ("b", "not-applicable", "no field data")]
        )
        self.assertEqual((planned, skipped), (["a"], []))

    def test_every_gap_status_is_skipped_and_pass_or_fail_is_not(self):
        rows = [
            ("a", "pass", None),
            ("b", "fail", None),
            ("c", "not-assessed", "Needs X"),
            ("d", "error", "tool crashed"),
            ("e", "blocked", None),
        ]
        planned, skipped = st.method_coverage(rows)
        self.assertEqual(planned, ["a", "b", "c", "d", "e"])
        self.assertEqual(
            skipped,
            [
                {"method": "c", "reason": "Needs X"},
                {"method": "d", "reason": "tool crashed"},
                {"method": "e", "reason": "no reason given"},
            ],
        )

    def test_an_id_counts_once_and_is_skipped_only_if_no_row_ran(self):
        rows = [
            ("a", "not-assessed", "Needs X"),
            ("a", "pass", None),
            ("b", "not-assessed", "first"),
            ("b", "error", "second"),
            ("c", "not-applicable", "n/a"),
            ("c", "not-assessed", "Needs Y"),
        ]
        planned, skipped = st.method_coverage(rows)
        self.assertEqual(planned, ["a", "b", "c"])
        self.assertEqual(
            skipped,
            [{"method": "b", "reason": "first"}, {"method": "c", "reason": "Needs Y"}],
        )

    def test_unknown_status_is_refused(self):
        with self.assertRaises(ValueError):
            st.method_coverage([("a", "passed", None)])

    def test_skipped_is_always_a_subset_of_planned(self):
        planned, skipped = st.method_coverage(
            [
                ("a", "not-assessed", "x"),
                ("b", "not-applicable", "y"),
                ("c", "pass", None),
            ]
        )
        self.assertLessEqual({s["method"] for s in skipped}, set(planned))


class SettleVerdictTests(unittest.TestCase):
    PLANNED = ("a", "b", "c", "d")

    def _skipped(self, n: int) -> list[dict[str, str]]:
        return [{"method": m, "reason": f"why {m}"} for m in self.PLANNED[:n]]

    def test_a_pass_verdict_over_half_skipped_becomes_not_assessed(self):
        for verdict in ("ready", "ready_with_fixes"):
            with self.subTest(verdict=verdict):
                self.assertEqual(
                    st.settle_verdict(verdict, None, self.PLANNED, self._skipped(3)),
                    ("not_assessed", "3 of 4 planned methods not run: why a"),
                )

    def test_a_tie_and_other_verdicts_are_returned_as_given(self):
        self.assertEqual(
            st.settle_verdict("ready_with_fixes", None, self.PLANNED, self._skipped(2)),
            ("ready_with_fixes", None),
        )
        for verdict, reason in (
            ("not_ready", "Needs X"),
            ("not_assessed", "own reason"),
        ):
            with self.subTest(verdict=verdict):
                self.assertEqual(
                    st.settle_verdict(verdict, reason, self.PLANNED, self._skipped(4)),
                    (verdict, reason),
                )

    def test_a_pass_verdict_whose_primaries_were_all_skipped_becomes_not_assessed(self):
        # A tie (2 of 4) that the majority rule passes.
        skipped = self._skipped(2)
        for verdict in ("ready", "ready_with_fixes"):
            with self.subTest(verdict=verdict):
                self.assertEqual(
                    st.settle_verdict(verdict, None, self.PLANNED, skipped, ["a", "b"]),
                    (
                        "not_assessed",
                        "primary method(s) not run: a, b: why a",
                    ),
                )

    def test_a_primary_that_ran_or_no_primary_leaves_the_verdict(self):
        skipped = self._skipped(2)
        for primary in (["a", "c"], ["c"], []):
            with self.subTest(primary=primary):
                self.assertEqual(
                    st.settle_verdict("ready", None, self.PLANNED, skipped, primary),
                    ("ready", None),
                )

    def test_the_mostly_skipped_reason_wins_over_the_primary_reason(self):
        self.assertEqual(
            st.settle_verdict("ready", None, self.PLANNED, self._skipped(3), ["a"]),
            ("not_assessed", "3 of 4 planned methods not run: why a"),
        )

    def test_not_ready_is_kept_when_every_primary_was_skipped(self):
        self.assertEqual(
            st.settle_verdict("not_ready", None, self.PLANNED, self._skipped(2), ["a"]),
            ("not_ready", None),
        )

    def test_a_settled_area_passes_the_strict_gate(self):
        verdict, reason = st.settle_verdict(
            "ready", None, self.PLANNED, self._skipped(3)
        )
        cov = {
            "planned_methods": list(self.PLANNED),
            "primary_methods": ["d"],
            "skipped_methods": self._skipped(3),
        }
        doc = _doc({"verdict": verdict, "not_assessed_reason": reason}, cov)
        self.assertEqual(st.verdict_problems(doc, require_planned=True), [])


class RequirePlannedCliTests(unittest.TestCase):
    def _run(self, doc: dict | None, *flags: str, after: bool = False) -> int:
        import json
        import subprocess
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "findings.json"
            if doc is not None:
                path.write_text(json.dumps(doc))
            tail = [str(path), *flags] if after else [*flags, str(path)]
            proc = subprocess.run(
                [sys.executable, "-B", str(Path(st.__file__)), "check-verdicts", *tail],
                capture_output=True,
                text=True,
                check=False,
            )
            return proc.returncode

    def test_flag_works_before_or_after_the_path_with_exit_codes_0_1_2(self):
        for after in (False, True):
            with self.subTest(after=after):
                honest = _doc({}, _methods(4, 1))
                self.assertEqual(self._run(honest, "--require-planned", after=after), 0)
                # No planned_methods: lenient passes, strict refuses.
                bare = _doc({})
                self.assertEqual(self._run(bare, after=after), 0)
                self.assertEqual(self._run(bare, "--require-planned", after=after), 1)
                self.assertEqual(self._run(None, "--require-planned", after=after), 2)


if __name__ == "__main__":
    unittest.main()
