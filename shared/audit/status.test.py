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


if __name__ == "__main__":
    unittest.main()
