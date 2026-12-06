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


if __name__ == "__main__":
    unittest.main()
