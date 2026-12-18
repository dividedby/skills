"""Check status and run state for audit runs, with validators.

Standard library only. Check status (the result of one check) and run state (how
far the whole run got) are separate fields, kept apart from lifecycle and
evidence type. A scanner that fails to run or report never yields `pass`: any
failure of the scanner itself is `error`.

It also holds the verdict gate every module runs on its `findings.json` before
writing it: an area or package verdict never claims readiness its own coverage
does not support (`verdict_problems`, or `status.py check-verdicts
[--require-planned] <file>`). The counting helpers the gate shares with the
modules that print a coverage row's `planned_methods` and `skipped_methods` are
here too (`method_coverage`, `mostly_skipped`, `primary_skipped`, `settle_verdict`).

Import: from status import validate_check_status, check_status_from_scanner
"""

from __future__ import annotations

import json
import sys
from collections.abc import Iterable, Mapping, Sequence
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
    return value if isinstance(value, str) else ""


# A check that was planned but produced no result.
GAP_STATUSES = frozenset({NOT_ASSESSED, ERROR, BLOCKED})
# A pass verdict holds only while skipped methods are at most this share of the
# planned ones: a tie passes.
MAX_SKIPPED_SHARE = 0.5
OVERALL_SEVERITIES = ("blocker", "high", "med")


def mostly_skipped(planned: int, skipped: int) -> bool:
    """True when more than half the planned methods were skipped (a tie is not)."""
    return skipped > planned * MAX_SKIPPED_SHARE


def method_coverage(
    rows: Iterable[tuple[str, str, str | None]],
) -> tuple[list[str], list[dict[str, str]]]:
    """`(planned_methods, skipped_methods)` from `(method id, check status, reason)` rows.

    Planned is every method with a row that is not `not-applicable`. Skipped is a
    planned method none of whose rows is `pass` or `fail` (so a skipped method is
    always planned); a status in `GAP_STATUSES` is such a gap. An id counts once,
    in first-seen order. A gap with no reason gets "no reason given". Raises
    ValueError on an unknown status.
    """
    order: list[str] = []
    ran: set[str] = set()
    reasons: dict[str, str] = {}
    for method, status, reason in rows:
        validate_check_status(status)
        if status == NOT_APPLICABLE:
            continue
        if method not in order:
            order.append(method)
        if status in GAP_STATUSES:
            reasons.setdefault(method, reason or "no reason given")
        else:
            ran.add(method)
    skipped = [{"method": m, "reason": reasons[m]} for m in order if m not in ran]
    return order, skipped


def skipped_reason(planned: Sequence[str], skipped: Sequence[Mapping[str, str]]) -> str:
    """The Not-assessed reason for an area whose methods were mostly skipped."""
    first = (skipped[0].get("reason") if skipped else None) or "no reason given"
    return f"{len(skipped)} of {len(planned)} planned methods not run: {first}"


def primary_skipped(primary: Iterable[str], skipped: Iterable[str]) -> bool:
    """True when `primary` is not empty and every id in it is in `skipped`.

    A primary method is one the module's code names as the area's own check: an
    area whose primaries were all skipped cannot hold a pass verdict, however few
    of its other methods were skipped. An empty `primary` (no primaries recorded)
    is never skipped.
    """
    wanted = list(primary)
    gone = set(skipped)
    return bool(wanted) and all(m in gone for m in wanted)


def primary_reason(primary: Sequence[str], skipped: Sequence[Mapping[str, str]]) -> str:
    """The Not-assessed reason for an area whose primary methods were all skipped."""
    reasons = {s.get("method"): s.get("reason") for s in skipped}
    first = reasons.get(primary[0]) or "no reason given"
    return f"primary method(s) not run: {', '.join(primary)}: {first}"


def settle_verdict(
    verdict: str,
    reason: str | None,
    planned: Sequence[str],
    skipped: Sequence[Mapping[str, str]],
    primary: Sequence[str] = (),
) -> tuple[str, str | None]:
    """A pass verdict that is mostly skipped, or whose primary methods were all
    skipped, becomes `not_assessed` with its reason.

    The mostly-skipped reason wins when both apply. Any other verdict and its
    reason are returned as given, so a `not_ready` area stays `not_ready` and an
    area already Not assessed keeps its own reason. `primary` is the coverage
    row's `primary_methods`; empty means the area has none recorded.
    """
    if verdict in PASS_VERDICTS:
        if mostly_skipped(len(planned), len(skipped)):
            return "not_assessed", skipped_reason(planned, skipped)
        if primary_skipped(primary, (s.get("method", "") for s in skipped)):
            return "not_assessed", primary_reason(primary, skipped)
    return verdict, reason


def _names(value: Any) -> list[str]:
    """The distinct strings of a list, in order."""
    out: list[str] = []
    for item in value if isinstance(value, list) else []:
        if isinstance(item, str) and item not in out:
            out.append(item)
    return out


def _planned_problems(
    area: str, verdict: str, cov: dict | None, require_planned: bool
) -> list[str]:
    """The planned-methods rules for one area that holds a pass verdict."""
    planned = _names(cov.get("planned_methods")) if cov else []
    primary = _names(cov.get("primary_methods")) if cov else []
    has_primary = bool(cov) and cov.get("primary_methods") is not None
    problems = []
    if has_primary and not primary:
        problems.append(f"{area}: primary_methods is empty")
    for method in primary:
        if method not in planned:
            problems.append(
                f"{area}: primary method {method} is not in planned_methods"
            )
    if not planned:
        if require_planned:
            problems.append(f"{area}: {verdict} with no planned_methods")
        return problems
    skipped = []
    asked = _names([r.get("method") for r in _rows((cov or {}).get("skipped_methods"))])
    for method in asked:
        if method in planned:
            skipped.append(method)
        else:
            problems.append(
                f"{area}: skipped method {method} is not in planned_methods"
            )
    if mostly_skipped(len(planned), len(skipped)):
        problems.append(
            f"{area}: {verdict} with {len(skipped)} of {len(planned)} planned methods skipped"
        )
    elif primary_skipped(primary, skipped):
        problems.append(f"{area}: {verdict} with every primary method skipped")
    if require_planned and not has_primary:
        problems.append(f"{area}: {verdict} with no primary_methods")
    return problems


def _overall_problems(doc: dict, card: dict) -> list[str]:
    """An overall `ready` while a Med or higher finding is listed."""
    if card.get("overall") != "ready":
        return []
    listed = _rows(doc.get("findings"))
    for severity in OVERALL_SEVERITIES:
        for found in listed:
            if found.get("severity") == severity:
                return [
                    f"overall: ready with a {severity} finding listed ({found.get('id')})"
                ]
    return []


def verdict_problems(doc: Any, require_planned: bool = False) -> list[str]:
    """Where a findings v2 document's verdicts claim more than its coverage shows.

    A `ready` or `ready_with_fixes` area is refused when the area does not apply,
    when its scorecard or coverage row gives a Not-assessed reason, or when its
    coverage row records no method (nothing read, run, measured or browsed). A
    package with a pass verdict and a Not-assessed reason is refused, and so is a
    `not_assessed` area or package with no reason. A gap in an area that was
    otherwise judged belongs under the coverage row's `skipped_methods`; an
    area-level reason says the area itself could not be judged.

    A coverage row that carries `planned_methods` is also held to them: a skipped
    method outside the planned list is refused, and so is a pass verdict with more
    than half the planned methods skipped (a tie passes). A row that carries
    `primary_methods` is refused when a primary is not planned, when the list is
    empty, or when a pass verdict has every primary skipped (a tie in the majority
    rule does not save it). By default an area with no `planned_methods` (field
    absent, empty list or no coverage row) or no `primary_methods` is not checked,
    so a document written before those fields existed still passes. With
    `require_planned` such an area is refused, and so is an overall `ready` while a
    Med, High or Blocker finding is listed.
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
        if verdict == "not_assessed" and not _reason(row):
            problems.append(f"{area}: not_assessed with no reason")
        if verdict not in PASS_VERDICTS:
            continue
        if row.get("applies") is False:
            problems.append(f"{area}: does not apply but verdict {verdict}")
        elif _reason(row) or _reason(cov):
            problems.append(f"{area}: {verdict} with a Not-assessed reason")
        elif cov is not None and not any(cov.get(m) is True for m in COVERAGE_METHODS):
            problems.append(f"{area}: {verdict} with no method recorded")
        else:
            problems += _planned_problems(area, verdict, cov, require_planned)
    for pkg in _rows(card.get("packages")):
        name, verdict = str(pkg.get("package")), pkg.get("verdict")
        if verdict in PASS_VERDICTS and _reason(pkg):
            problems.append(f"package {name}: {verdict} with a Not-assessed reason")
        if verdict == "not_assessed" and not _reason(pkg):
            problems.append(f"package {name}: not_assessed with no reason")
    if require_planned:
        problems += _overall_problems(doc, card)
    return problems


def main(argv: list[str] | None = None) -> int:
    """`check-verdicts [--require-planned] <findings.json>`: 0 when honest, 1 with problems, 2 unreadable.

    The flag may come before or after the path.
    """
    args = sys.argv[1:] if argv is None else argv
    strict = "--require-planned" in args
    rest = [a for a in args if a != "--require-planned"]
    if len(rest) != 2 or rest[0] != "check-verdicts":
        print(
            "usage: status.py check-verdicts [--require-planned] <findings.json>",
            file=sys.stderr,
        )
        return 2
    path = rest[1]
    try:
        with open(path, encoding="utf-8") as handle:
            doc = json.load(handle)
    except (OSError, ValueError) as err:
        print(f"cannot read {path}: {err}", file=sys.stderr)
        return 2
    problems = verdict_problems(doc, require_planned=strict)
    for problem in problems:
        print(problem)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
