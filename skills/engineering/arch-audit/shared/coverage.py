"""Judged-row, coverage-row and verdict helpers the audit modules share.

Standard library only. Each module's `checks.py` loads this with its own
`load_helper("coverage.py")`, by path from ${CLAUDE_SKILL_DIR}/shared, never with
`import`. It loads its sibling `status.py` by path too, from this file's own folder,
so it works from the checkout's shared/audit/ and from a skill's bundled shared/.

What lives here is the part every module wrote the same way:

- `judged_result` and `parse_judged`: a model-judged `--judged` entry as a row, and
  the list of them checked (shape, known ids, no id twice). The caller passes its
  own result class and its table of allowed `not-applicable` reasons: neither has a
  default, so a module cannot lose its gate by leaving one out.
- `coverage_row`: the one place that turns a rows list into planned and skipped
  methods, the primary methods, the `mostly_skipped` flag and the Not-assessed
  reason. `primary_methods` turns a module's catalogue primaries into the row's.
- `missing_ids`: the catalogue ids a run reported no row for, which every module
  turns into a `not-assessed` row carrying `NO_ROW_REASON`.
- `area_verdict`: the severity and gap ordering ux-audit and perf-audit share.

A module keeps what is its own: its check ids, its `NA_REASONS`, the message for an
unknown id and the wording of its "nothing planned" reason.
"""

from __future__ import annotations

import importlib.util
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from importlib.machinery import SourceFileLoader
from pathlib import Path
from typing import Any, cast


def _load_status() -> Any:
    path = Path(__file__).resolve().parent / "status.py"
    spec = importlib.util.spec_from_file_location("audit_coverage_status", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"status.py cannot be loaded from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # a dataclass in the helper looks itself up
    try:
        cast(SourceFileLoader, spec.loader).exec_module(module)
    except BaseException:
        sys.modules.pop(spec.name, None)
        raise
    return module


# Statuses are compared by value, never by identity: this is a second load of the
# module a checks.py already holds.
_status = _load_status()

# A catalogue check the run reported no row for becomes a `not-assessed` row with
# this reason: planned and skipped, never a pass.
NO_ROW_REASON = "Needs evidence: no row reported"


def judged_result(
    check: str,
    item: Mapping[str, Any],
    result_cls: Callable[..., Any],
    na_reasons: Mapping[str, Sequence[str]],
) -> Any:
    """One judged entry as a row of `result_cls`. A gap status needs a reason, and
    `not-applicable` needs one of the reasons in `na_reasons` for that check (the
    only ones the playbook allows), so a judged check cannot be dropped from the
    planned list without a reason the code knows."""
    result = result_cls(check, str(item.get("status")), item.get("reason"))
    reason = result.reason.strip() if isinstance(result.reason, str) else ""
    if result.status == _status.NOT_APPLICABLE:
        allowed = na_reasons.get(check, ())
        if reason not in allowed:
            raise ValueError(
                f"{check}: not-applicable needs one of {list(allowed)}, got {reason!r}"
            )
    elif result.status in _status.GAP_STATUSES and not reason:
        raise ValueError(f"{check}: a {result.status} result needs its reason")
    return result


def parse_judged(
    raw: Any,
    accepted: Callable[[str], bool],
    unknown_message: str,
    build: Callable[[str, Mapping[str, Any]], Any],
) -> dict[str, Any]:
    """The `--judged` list as `{check id: row}`.

    `raw` is None (no list given, so no rows) or a list of `{check_id, status,
    reason}` objects. `accepted(check)` says whether the id may be judged;
    `unknown_message` is the module's error for one that may not, with a `{check!r}`
    field. `build(check, item)` makes the row, normally `judged_result` with the
    module's result class and reasons. A list or entry of the wrong type is a
    TypeError. An id the module does not accept, an id given twice and a bad entry
    are a ValueError.
    """
    if raw is None:
        raw = []
    if not isinstance(raw, list):
        raise TypeError("judged results must be a JSON list")
    given: dict[str, Any] = {}
    for item in raw:
        if not isinstance(item, dict):
            raise TypeError("a judged result must be an object")
        check = str(item.get("check_id"))
        if not accepted(check):
            raise ValueError(unknown_message.format(check=check))
        if check in given:
            raise ValueError(f"judged check {check} is listed twice")
        given[check] = build(check, item)
    return given


def primary_methods(catalogue: Iterable[str], planned: Sequence[str]) -> list[str]:
    """The primary methods of a coverage row: the area's catalogue primaries that
    are planned, in catalogue order. A primary that is `not-applicable` is not
    planned, so it never counts as skipped. When none of them is planned, every
    planned method is primary, so the list is empty only when nothing is planned.
    The module's code decides the catalogue; a `--judged` input never does."""
    chosen = [m for m in catalogue if m in planned]
    return chosen or list(planned)


def coverage_row(
    area: str, rows: Iterable[tuple[str, str, str | None]], primary: Iterable[str]
) -> dict[str, Any]:
    """An area's coverage entry from its `(method id, check status, reason)` rows:
    the planned and skipped methods (`status.method_coverage`), the primary methods
    (`primary_methods`, from the module's catalogue `primary` for the area) and,
    when more than half were skipped or every primary was, the Not-assessed reason
    to give the area (else None). `primary` has no default, so a module cannot
    leave it out."""
    planned, skipped = _status.method_coverage(rows)
    chosen = primary_methods(primary, planned)
    most = _status.mostly_skipped(len(planned), len(skipped))
    gone = _status.primary_skipped(chosen, (s["method"] for s in skipped))
    reason = None
    if most:
        reason = _status.skipped_reason(planned, skipped)
    elif gone:
        reason = _status.primary_reason(chosen, skipped)
    return {
        "area": area,
        "planned_methods": planned,
        "primary_methods": chosen,
        "skipped_methods": skipped,
        "mostly_skipped": most or gone,
        "not_assessed_reason": reason,
    }


def missing_ids(expected: Iterable[str], given: Iterable[str]) -> list[str]:
    """The catalogue ids in `expected` that `given` has none of, in catalogue order."""
    seen = set(given)
    return [c for c in expected if c not in seen]


def area_verdict(
    severities: Sequence[str],
    gap_reasons: Sequence[str],
    failures: int,
    planned: Sequence[str] | None,
    skipped: Sequence[Mapping[str, str]],
    nothing_planned_reason: str,
    primary: Sequence[str],
) -> tuple[str, str | None]:
    """An area's (verdict, not_assessed_reason) from its findings and gaps.

    Worst first: a blocker is `not_ready`; a high or med finding, or any failed
    check (`failures`), is `ready_with_fixes`; a gap is `not_assessed` with the
    first gap's reason; only a low finding with no failed check, or nothing, gives
    `ready`. A `ready` verdict with nothing planned (`planned` empty, every row not
    applicable) is `not_assessed` with `nothing_planned_reason`. Then a pass
    verdict with most methods skipped, or every `primary` method skipped, is
    `not_assessed` (`status.settle_verdict`); `not_ready` is never downgraded. A severity outside the four is a ValueError.
    """
    verdicts = {
        "blocker": "not_ready",
        "high": "ready_with_fixes",
        "med": "ready_with_fixes",
        "low": "ready",
    }
    for severity in severities:
        if severity not in verdicts:
            raise ValueError(f"unknown severity {severity!r}")
    verdict = (
        verdicts[min(severities, key=list(verdicts).index)] if severities else "ready"
    )
    if verdict == "ready" and failures:
        verdict = "ready_with_fixes"
    if verdict == "ready" and gap_reasons:
        return "not_assessed", gap_reasons[0]
    if verdict == "ready" and planned is not None and not planned:
        return "not_assessed", nothing_planned_reason
    return _status.settle_verdict(verdict, None, planned or (), skipped, primary)
