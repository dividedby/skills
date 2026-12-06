"""Check status and run state for audit runs, with validators.

Standard library only. Check status (the result of one check) and run state (how
far the whole run got) are separate fields, kept apart from lifecycle and
evidence type. A scanner that fails to run or report never yields `pass`: any
failure of the scanner itself is `error`.

It also holds the verdict gate every module runs on its `findings.json` before
writing it: an area or package verdict never claims readiness its own coverage
does not support (`verdict_problems`, or `status.py check-verdicts <file>`).

Import: from status import validate_check_status, check_status_from_scanner
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from typing import Any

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


# ---------------------------------------------------------------- verdicts

PASS_VERDICTS = frozenset({"ready", "ready_with_fixes"})
COVERAGE_METHODS = ("read", "ran", "measured", "browsed")


def _rows(value: Any) -> list[dict]:
    return [r for r in value if isinstance(r, dict)] if isinstance(value, list) else []


def _reason(row: dict | None) -> str:
    value = row.get("not_assessed_reason") if row else None
    return value.strip() if isinstance(value, str) else ""


def verdict_problems(doc: Any) -> list[str]:
    """Where a findings v2 document's verdicts claim more than its coverage shows.

    A `ready` or `ready_with_fixes` area is refused when the area does not apply,
    when its scorecard or coverage row gives a Not-assessed reason, or when its
    coverage row records no method (nothing read, run, measured or browsed). A
    package with a pass verdict and a Not-assessed reason is refused, and so is a
    `not_assessed` area or package with no reason. A gap in an area that was
    otherwise judged belongs under the coverage row's `skipped_methods`; an
    area-level reason says the area itself could not be judged.
    """
    if not isinstance(doc, dict):
        return ["not a findings document (expected a JSON object)"]
    card = doc.get("scorecard")
    card = card if isinstance(card, dict) else {}
    coverage = {str(r.get("area")): r for r in _rows(doc.get("coverage"))}
    problems = []
    for row in _rows(card.get("areas")):
        area, verdict = str(row.get("area")), row.get("verdict")
        cov = coverage.get(area)
        if verdict == "not_assessed" and not (_reason(row) or _reason(cov)):
            problems.append(f"{area}: not_assessed with no reason")
        if verdict not in PASS_VERDICTS:
            continue
        if row.get("applies") is False:
            problems.append(f"{area}: does not apply but verdict {verdict}")
        elif _reason(row) or _reason(cov):
            problems.append(f"{area}: {verdict} with a Not-assessed reason")
        elif cov is not None and not any(cov.get(m) is True for m in COVERAGE_METHODS):
            problems.append(f"{area}: {verdict} with no method recorded")
    for pkg in _rows(card.get("packages")):
        name, verdict = str(pkg.get("package")), pkg.get("verdict")
        if verdict in PASS_VERDICTS and _reason(pkg):
            problems.append(f"package {name}: {verdict} with a Not-assessed reason")
        if verdict == "not_assessed" and not _reason(pkg):
            problems.append(f"package {name}: not_assessed with no reason")
    return problems


def main(argv: list[str] | None = None) -> int:
    """`check-verdicts <findings.json>`: 0 when honest, 1 with problems, 2 unreadable."""
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2 or args[0] != "check-verdicts":
        print("usage: status.py check-verdicts <findings.json>", file=sys.stderr)
        return 2
    try:
        with open(args[1], encoding="utf-8") as handle:
            doc = json.load(handle)
    except (OSError, ValueError) as err:
        print(f"cannot read {args[1]}: {err}", file=sys.stderr)
        return 2
    problems = verdict_problems(doc)
    for problem in problems:
        print(problem)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
