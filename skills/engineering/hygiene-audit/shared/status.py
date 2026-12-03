"""Check status and run state for audit runs, with validators.

Standard library only. Check status (the result of one check) and run state (how
far the whole run got) are separate fields, kept apart from lifecycle and
evidence type. A scanner that fails to run or report never yields `pass`: any
failure of the scanner itself is `error`.

Import: from status import validate_check_status, check_status_from_scanner
"""

from __future__ import annotations

from dataclasses import dataclass

PASS = "pass"
FAIL = "fail"
NOT_APPLICABLE = "not-applicable"
NOT_ASSESSED = "not-assessed"
ERROR = "error"
BLOCKED = "blocked"

CHECK_STATUSES = frozenset({PASS, FAIL, NOT_APPLICABLE, NOT_ASSESSED, ERROR, BLOCKED})
RUN_STATES = frozenset({"complete", "partial", "failed", "budget-exhausted"})


def _validate(value: object, allowed: frozenset[str], label: str) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise ValueError(
            f"invalid {label} {value!r}: expected one of {sorted(allowed)}"
        )
    return value


def validate_check_status(value: object) -> str:
    """Return `value` if it is a check status, else raise ValueError."""
    return _validate(value, CHECK_STATUSES, "check status")


def validate_run_state(value: object) -> str:
    """Return `value` if it is a run state, else raise ValueError."""
    return _validate(value, RUN_STATES, "run state")


@dataclass(frozen=True)
class ScannerOutcome:
    """What running a scanner produced.

    `findings` is the finding count parsed from the scanner's output, or None
    when the output could not be parsed. `findings_exit_codes` are the non-zero
    exit codes this scanner uses to say "I ran and found problems" (ruff and
    eslint exit 1); exit 0 is always a clean run.
    """

    exit_code: int | None = None
    findings: int | None = None
    raised: bool = False
    timed_out: bool = False
    findings_exit_codes: frozenset[int] = frozenset()


def check_status_from_scanner(outcome: ScannerOutcome) -> str:
    """Derive a check status from a scanner outcome.

    The scanner contract is: an exit code that is 0 or one of the scanner's
    declared findings codes, and a parsed, non-negative finding count. Zero
    findings is `pass`, more is `fail`. Raising, timing out, a missing or
    undeclared exit code, output with no valid count, or a findings exit code
    that reports zero findings (inconsistent) is `error`, never `pass`.
    """
    if outcome.raised or outcome.timed_out:
        return ERROR
    code = outcome.exit_code
    if (
        isinstance(code, bool)
        or not isinstance(code, int)
        or (code != 0 and code not in outcome.findings_exit_codes)
    ):
        return ERROR
    findings = outcome.findings
    if isinstance(findings, bool) or not isinstance(findings, int) or findings < 0:
        return ERROR
    if findings == 0:
        return PASS if code == 0 else ERROR
    return FAIL
