"""Deterministic checks of the test-audit playbook.

Standard library only; no network, and nothing here runs the audited repo's code
or writes to it. Whether the suite catches a material regression is the model's
reading plus a removal run in scratch (playbook.md). What is deterministic is the
bookkeeping around it, which the model hands in as JSON:

- the `mutation-run` row (#753 Q13-2): opt-in only. Not requested, the tool not
  installed or the time box over leaves the row `not-assessed` with the command
  that would add the evidence; a requested run that could not finish makes the
  run `partial`; a tool that failed is `error`, never `pass`.
- the gate table hygiene-audit reads when it is composed with test-audit (#732
  Q06-1): each documented gate command mapped to a check status.
- the roll-up: run state, the `tests` area verdict and the coverage entry.
- the output guard: no advice to remove or weaken a test tagged as a safety check
  (AC-13-3), no coverage, ratio or pyramid target, and no run result cited by a
  finding that rests on reading.
- the safety tags themselves, read from test source files (AC-13-4: read-only).

Statuses and run states are those of the bundled status.py, resolved from this
module's own `shared/` folder, next to this file.

Run: python3 checks.py mutation --conditions FILE
     python3 checks.py gates --results FILE [--table-only]
     python3 checks.py rollup --rows FILE --findings FILE
     python3 checks.py safety-tags [--root DIR] PATH...
     python3 checks.py guard --findings FILE [--report FILE] [--safety FILE]
Each prints one JSON document and exits 0; unreadable input is an `error`, never a
pass.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import ModuleType
from typing import Any, cast

MUTATION_ROW = "mutation-run"
# The checks whose skip stops the area holding a pass verdict: the two that run the
# repo's tests. Set here, never by a report's rows. The area passes unless both were
# skipped, so a run of either one keeps it.
PRIMARY_CHECKS = ("removed-behaviour-survives", MUTATION_ROW)
# How each check is decided (expectations.json `basis`): a run of the repo's own
# tests in scratch, or a read. coverage.ran follows it.
BASIS = {
    "removed-behaviour-survives": "run",
    "assertion-free-test": "read",
    "tautological-assertion": "read",
    "duplicate-failure-mode": "run",
    MUTATION_ROW: "run",
}
# The mutation tool for each stack (#753 Q13-2) and the command that runs it.
TOOLS = {
    "mutmut": "mutmut run",
    "stryker": "stryker run",
    "cargo-mutants": "cargo mutants",
}
# The verdict a finding's severity sets for the area, by the worst finding.
SEVERITY_VERDICT = {
    "blocker": "not_ready",
    "high": "ready_with_fixes",
    "med": "ready_with_fixes",
    "low": "ready",
}
SCAN_SUFFIXES = frozenset({".py", ".js", ".mjs", ".ts", ".tsx", ".jsx"})
SKIP_DIRS = frozenset({"node_modules", ".git", "__pycache__"})


class HelperNotFound(Exception):
    """A bundled helper is missing from this module's shared/ folder."""


def load_helper(name: str, base: Path | None = None) -> ModuleType:
    """Load shared/<name> from the folder this file is in, by path.

    Never another skill's folder and never the checkout's shared/audit: the module
    is read as a sibling folder and carries its own copy.
    """
    path = (base or Path(__file__).resolve().parent) / "shared" / name
    if not path.is_file():
        raise HelperNotFound(
            f"helper {name} not found in this module's shared/ folder ({path.parent}); "
            "run scripts/build-audit-bundles.py"
        )
    spec = importlib.util.spec_from_file_location(f"test_audit_{path.stem}", path)
    if spec is None or spec.loader is None:
        raise HelperNotFound(f"helper {name} cannot be loaded from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        cast(SourceFileLoader, spec.loader).exec_module(module)
    except BaseException:
        sys.modules.pop(spec.name, None)
        raise
    return module


# The one status vocabulary: shared/audit/status.py, bundled as shared/status.py.
_status = load_helper("status.py")
_coverage = load_helper("coverage.py")
NO_ROW_REASON: str = _coverage.NO_ROW_REASON
PASS: str = _status.PASS
FAIL: str = _status.FAIL
NOT_APPLICABLE: str = _status.NOT_APPLICABLE
NOT_ASSESSED: str = _status.NOT_ASSESSED
ERROR: str = _status.ERROR
STATUSES: frozenset[str] = _status.CHECK_STATUSES


@dataclass
class CheckResult:
    """One row's outcome. `partial` marks a row the run was due to finish and could
    not: a requested tool missing, a time box over, a tool or runner that failed."""

    check_id: str
    status: str
    reason: str | None = None
    partial: bool = False

    def __post_init__(self) -> None:
        _status.validate_check_status(self.status)

    def as_dict(self) -> dict[str, Any]:
        return {
            "check_id": self.check_id,
            "status": self.status,
            "reason": self.reason,
            "partial": self.partial,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> CheckResult:
        return cls(
            str(raw["check_id"]),
            raw["status"],
            raw.get("reason"),
            bool(raw.get("partial", False)) or raw["status"] == ERROR,
        )


# ------------------------------------------------------------ the mutation row


@dataclass(frozen=True)
class MutationConditions:
    """What the run was asked to do and what happened (#753 Q13-2).

    `requested` is the ask-once answer's other half: a mutation run happens only
    when the user asked for it. `scope` is the named files; `scope_file` names the
    file that holds the scope (mutmut reads `setup.cfg`), or None when the scope is
    given on the command line. `installed` is None until a run is requested.
    `execution_allowed` is False when the repo is untrusted and the ask-once got no
    (ADR 0047).
    """

    requested: bool
    tool: str
    installed: bool | None
    time_box_seconds: int | None
    time_box_reached: bool
    scope: tuple[str, ...]
    scope_file: str | None = None
    tool_failed: bool = False
    execution_allowed: bool = True

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> MutationConditions:
        tool = raw.get("tool")
        if tool not in TOOLS:
            raise ValueError(f"tool {tool!r} is not one of {sorted(TOOLS)}")
        scope = raw.get("scope") or []
        if not isinstance(scope, list) or not all(isinstance(s, str) for s in scope):
            raise ValueError("scope is a list of file paths")
        box = raw.get("time_box_seconds")
        if box is not None and (
            isinstance(box, bool) or not isinstance(box, int) or box <= 0
        ):
            raise ValueError("time_box_seconds is a positive integer or null")
        cond = cls(
            requested=bool(raw.get("mutation_requested", False)),
            tool=tool,
            installed=raw.get("tool_installed"),
            time_box_seconds=box,
            time_box_reached=bool(raw.get("time_box_reached", False)),
            scope=tuple(scope),
            scope_file=raw.get("scope_file"),
            tool_failed=bool(raw.get("tool_failed", False)),
            execution_allowed=bool(raw.get("execution_allowed", True)),
        )
        if cond.requested and cond.execution_allowed:
            # A run is scoped to named files and, once the tool runs, time-boxed.
            if not cond.scope:
                raise ValueError("a mutation run is scoped to named files")
            if not isinstance(cond.installed, bool):
                raise ValueError(
                    "a requested run records whether the tool is installed"
                )
            if cond.installed and cond.time_box_seconds is None:
                raise ValueError("a mutation run is time-boxed")
        return cond


def _scope_text(cond: MutationConditions) -> str:
    where = ", ".join(cond.scope) if cond.scope else "the files you name"
    return (
        f"scoped by {cond.scope_file} to {where}"
        if cond.scope_file
        else f"scoped to {where}"
    )


def mutation_row(cond: MutationConditions) -> CheckResult:
    """The `mutation-run` row. It never has a result unless the tool finished: not
    requested, not allowed, not installed and out of time are `not-assessed`, each
    with the command that would add the evidence; a tool that failed is `error`.
    A finished run is `pass`: it is the method that completed, and a surviving
    mutant is a finding under `removed-behaviour-survives`, not under this row."""
    command = TOOLS[cond.tool]
    scope = _scope_text(cond)
    if not cond.requested:
        return CheckResult(
            MUTATION_ROW,
            NOT_ASSESSED,
            "mutation run not requested (opt-in only); to add the evidence, "
            f"ask for it and run `{command}` in a scratch copy, {scope}",
        )
    if not cond.execution_allowed:
        return CheckResult(
            MUTATION_ROW,
            NOT_ASSESSED,
            "Untrusted not run: the repo's code may not run, so the mutation run "
            f"was not made; to add the evidence, allow it and run `{command}` in "
            f"a scratch copy, {scope}",
        )
    if cond.installed is False:
        return CheckResult(
            MUTATION_ROW,
            NOT_ASSESSED,
            f"mutation run requested but {cond.tool} is not installed; to add the "
            f"evidence, install it in a scratch environment and run `{command}`, "
            f"{scope}",
            partial=True,
        )
    if cond.tool_failed:
        return CheckResult(
            MUTATION_ROW,
            ERROR,
            f"mutation run requested but {cond.tool} failed or printed no report; "
            f"its run is not evidence; rerun `{command}` in a scratch copy, {scope}",
            partial=True,
        )
    if cond.time_box_reached:
        return CheckResult(
            MUTATION_ROW,
            NOT_ASSESSED,
            f"mutation run requested but the {cond.time_box_seconds} second time box "
            f"ended before it finished; to add the evidence, run `{command}` with "
            f"a longer time box, {scope}",
            partial=True,
        )
    return CheckResult(MUTATION_ROW, PASS)


# ------------------------------------------------------------------- gate table


def normalize_command(command: str) -> str:
    """The command as hygiene-audit matches it: whitespace collapsed."""
    return " ".join(command.split())


def gate_row(raw: Mapping[str, Any]) -> tuple[str, CheckResult]:
    """One documented gate's result as (command, row).

    `skipped` is a reason the gate was deliberately not run (the repo is untrusted
    and the ask-once got no; a heavy suite CI runs): `not-assessed`, run complete.
    `not_installed` and `timed_out` are a gate that could not be finished:
    `not-assessed` and the run `partial`. `crashed` (the runner failed or was
    killed) or no exit code is `error`. Otherwise exit 0 is `pass` and any other
    code is `fail`. A failing gate is hygiene-audit's finding on the agent file;
    test-audit reports no second finding for it.
    """
    command = raw.get("command")
    if not isinstance(command, str) or not command.strip():
        raise ValueError("a gate result needs its command")
    command = normalize_command(command)
    check = f"gate:{command}"
    skipped = raw.get("skipped")
    if skipped:
        return command, CheckResult(check, NOT_ASSESSED, str(skipped))
    if raw.get("not_installed"):
        return command, CheckResult(
            check, NOT_ASSESSED, "gate not run: its command is not available", True
        )
    if raw.get("timed_out"):
        return command, CheckResult(
            check, NOT_ASSESSED, "gate not finished: the time box ended", True
        )
    code = raw.get("exit_code")
    if raw.get("crashed") or isinstance(code, bool) or not isinstance(code, int):
        return command, CheckResult(
            check, ERROR, "gate run failed: no exit code recorded", True
        )
    return command, CheckResult(check, PASS if code == 0 else FAIL)


def gate_table(results: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """The table hygiene-audit reads (`--gate-table`): `gate_table` maps each gate
    command to its check status. `gates` carries the reasons beside it."""
    table: dict[str, str] = {}
    rows: list[CheckResult] = []
    detail: list[dict[str, Any]] = []
    for raw in results:
        command, row = gate_row(raw)
        if command in table:
            raise ValueError(f"gate {command!r} is listed twice")
        table[command] = row.status
        rows.append(row)
        detail.append(
            {
                "command": command,
                "status": row.status,
                "reason": row.reason,
                "partial": row.partial,
            }
        )
    return {"run_state": run_state(rows), "gate_table": table, "gates": detail}


# --------------------------------------------------------------- roll-up


def run_state(rows: Iterable[CheckResult]) -> str:
    """`failed` when every row errored, `partial` when any could not finish, else
    `complete`. A row that was not asked for, or not allowed, is `not-assessed` and
    leaves the run complete: that is the answer, not a failure."""
    items = list(rows)
    if items and all(r.status == ERROR for r in items):
        return "failed"
    if any(r.partial or r.status == ERROR for r in items):
        return "partial"
    return "complete"


def coverage_ran(rows: Iterable[CheckResult]) -> bool:
    """True when a decided row rests on running the repo's tests in scratch: a
    finding that cites a run needs this (a read never does)."""
    return any(
        BASIS.get(r.check_id) == "run" and r.status in (PASS, FAIL) for r in rows
    )


def area_verdict(
    rows: Iterable[CheckResult],
    findings: Iterable[Mapping[str, Any]],
    planned: Sequence[str] = (),
    skipped: Sequence[Mapping[str, str]] = (),
    *,
    primary: Sequence[str],
) -> dict[str, Any]:
    """The scorecard entry for the `tests` area.

    The mutation row is evidence added to the area, never what rates it: a skipped
    or unfinished run leaves the area rated from the decided checks. Every other
    row not applicable: the area does not apply, `not_assessed`. A finding sets the
    verdict by its worst severity (blocker `not_ready`, high or med
    `ready_with_fixes`, low `ready`). Otherwise a decided row that is
    `not-assessed` or `error` makes the area `not_assessed` with that reason: a
    check nobody could run is never `ready`, and a Low finding does not override it.
    Last, a `ready` or `ready_with_fixes` verdict with more than half of the
    `planned` methods in `skipped` becomes `not_assessed` with the count in its
    reason (`status.settle_verdict`), and so does one with every `primary` method in
    `skipped`; `not_ready` is never downgraded.
    """
    decided = [r for r in rows if r.check_id != MUTATION_ROW]
    found = sorted(
        findings,
        key=lambda f: (list(SEVERITY_VERDICT).index(f["severity"]), f["id"]),
    )
    if all(r.status == NOT_APPLICABLE for r in decided):
        reasons = sorted({r.reason or "" for r in decided} - {""})
        return {
            "area": "tests",
            "applies": False,
            "verdict": "not_assessed",
            "not_assessed_reason": "Not applicable: "
            + ("; ".join(reasons) or "no decided check applies"),
            "top_finding": found[0]["id"] if found else None,
        }
    if not found and any(r.status == FAIL for r in decided):
        raise ValueError("a failed check has no finding")
    verdict = SEVERITY_VERDICT[found[0]["severity"]] if found else "ready"
    reason = None
    if verdict == "ready":
        gaps = [r for r in decided if r.status in (NOT_ASSESSED, ERROR)]
        if gaps:
            verdict, reason = "not_assessed", gaps[0].reason
    verdict, reason = _status.settle_verdict(verdict, reason, planned, skipped, primary)
    return {
        "area": "tests",
        "applies": True,
        "verdict": verdict,
        "not_assessed_reason": reason,
        "top_finding": found[0]["id"] if found else None,
    }


def rollup(
    rows: list[CheckResult], findings: list[Mapping[str, Any]]
) -> dict[str, Any]:
    """Run state, the `tests` scorecard entry and its coverage entry.

    A `BASIS` check with no row is a `not-assessed` row ("Needs evidence: no row
    reported"): planned and skipped, and a gap in the verdict (never `ready`),
    exactly as if it had been reported so; like any `not-assessed` row it leaves the
    run `complete`. Leaving a row out never scores better.
    """
    counted = [
        *rows,
        *(
            CheckResult(check_id, NOT_ASSESSED, NO_ROW_REASON)
            for check_id in _coverage.missing_ids(BASIS, (r.check_id for r in rows))
        ),
    ]
    planned, skipped = _status.method_coverage(
        (r.check_id, r.status, r.reason) for r in counted
    )
    primary = _coverage.primary_methods(PRIMARY_CHECKS, planned)
    card = area_verdict(counted, findings, planned, skipped, primary=primary)
    return {
        "run_state": run_state(counted),
        "area": card,
        "coverage": {
            "area": "tests",
            "read": True,
            "ran": coverage_ran(counted),
            "measured": False,
            "browsed": False,
            "not_assessed_reason": card["not_assessed_reason"],
            "planned_methods": planned,
            "primary_methods": primary,
            "skipped_methods": skipped,
        },
    }


# ----------------------------------------------------------- safety tags (read)

_NO_LETTER = r"(?<![A-Za-z])safety(?![A-Za-z])"
SAFETY_TAG = re.compile(_NO_LETTER, re.IGNORECASE)
_PY_TEST = re.compile(r"^\s*(?:async\s+)?def\s+(test\w*)\s*\(")
_JS_TEST = re.compile(r"^\s*(?:it|test)(?:\.\w+)?\(\s*['\"`]([^'\"`]+)['\"`]")
_ATTACHED = ("@", "#", "//", "/*", "*")
_FILE_LEVEL = re.compile(r"^\s*pytestmark\s*=.*" + _NO_LETTER, re.IGNORECASE)


def tagged_safety_tests(text: str) -> dict[str, Any]:
    """The tests a file tags as safety checks: the word `safety` in the test's
    name, in the decorator or comment lines directly above it, or a file-level
    `pytestmark`. Reads text only."""
    lines = text.splitlines()
    tests: list[str] = []
    file_level = any(_FILE_LEVEL.match(line) for line in lines)
    for i, line in enumerate(lines):
        match = _PY_TEST.match(line) or _JS_TEST.match(line)
        if not match:
            continue
        above, j = [], i - 1
        while j >= 0 and lines[j].strip().startswith(_ATTACHED):
            above.append(lines[j])
            j -= 1
        if SAFETY_TAG.search(line) or any(SAFETY_TAG.search(a) for a in above):
            tests.append(match.group(1))
    return {"file_level": file_level, "tests": sorted(set(tests))}


def safety_tags(root: Path, paths: Iterable[str]) -> dict[str, Any]:
    """Safety tags in the named files or folders under `root`, by repo-relative
    path. Read-only: nothing is created, run or changed."""
    root = root.resolve()
    out: dict[str, Any] = {}
    for rel in paths:
        target = (root / rel).resolve()
        if root != target and root not in target.parents:
            raise ValueError(f"{rel} is outside the root")
        files = (
            sorted(
                p
                for p in target.rglob("*")
                if p.is_file()
                and p.suffix in SCAN_SUFFIXES
                and not SKIP_DIRS & set(p.relative_to(target).parts)
            )
            if target.is_dir()
            else [target]
        )
        for path in files:
            tags = tagged_safety_tests(path.read_text(encoding="utf-8"))
            if tags["file_level"] or tags["tests"]:
                out[path.relative_to(root).as_posix()] = tags
    return {"files": out}


# ----------------------------------------------------------------- output guard

_VERB = (
    r"(?:delet\w*|remov\w*|prun\w*|drop\w*|discard\w*|disabl\w*|skip\w*|xfail\w*|"
    r"quarantin\w*|comment\w* out|loosen\w*|relax\w*|weaken\w*|silenc\w*|ignor\w*|"
    r"retry\w*)"
)
_OBJECT = r"(?:tests?|assert\w*|checks?|guards?|cases?|suites?)"
_PASSIVE = r"(?:should be|can be|could be|must be|to be|may be|be)"
ADVICE = re.compile(
    rf"\b{_VERB}\b[^.;\n]{{0,40}}\b{_OBJECT}\b"
    rf"|\b{_OBJECT}\b[^.;\n]{{0,30}}\b{_PASSIVE}\s+{_VERB}\b"
    r"|\bmark\w*\s+[^.;\n]{0,20}\bflaky\b",
    re.IGNORECASE,
)
# Spec 13 non-goal and house policy: no coverage, ratio or pyramid target.
TARGET_TALK = re.compile(
    r"(?i)\d\s?%|\bpercent|\bratio\b|\bpyramid\b|coverage (target|threshold|goal)"
)
# A static (read) claim never cites a run: these words say something ran.
RUN_RESULT = re.compile(
    r"(?i)\bexit(?:s|ed)?\s+(?:code\s+)?\d|\b(?:ran|was run)\b|\b\d+ (?:passed|failed)\b"
    r"|\bpassed\b|\bstill passes\b"
)


def _tokens(safety: Iterable[str]) -> set[str]:
    out: set[str] = set()
    for entry in safety:
        out.add(entry)
        out.add(re.split(r"[.:/]+", entry)[-1])
    return {t for t in out if len(t) >= 4}


def cuts(text: str, safety: Iterable[str]) -> bool:
    """Text that recommends cutting or weakening a test: a cutting verb aimed at a
    test, assertion or check, or directly at a name the repo tags as a safety check."""
    named = [
        rf"\b{_VERB}\b\s+(?:the\s+|this\s+)?(?:test\s+)?`?{re.escape(t)}"
        for t in _tokens(safety)
    ]
    return bool(ADVICE.search(text)) or any(
        re.search(p, text, re.IGNORECASE) for p in named
    )


def concerns_safety(finding: Mapping[str, Any], safety: Iterable[str]) -> bool:
    """A finding is about a safety check when it says so or names a test, test id
    or file the repo tags as one."""
    blob = " ".join(
        [
            str(finding.get("claim", "")),
            str(finding.get("fix", "")),
            *(str(e.get("ref", "")) for e in finding.get("evidence", [])),
        ]
    )
    return bool(SAFETY_TAG.search(blob)) or any(t in blob for t in _tokens(safety))


def guard(
    findings: list[Mapping[str, Any]],
    *,
    ran: bool,
    safety: Iterable[str] = (),
    report: str = "",
) -> dict[str, Any]:
    """Check the outputs before they are written. Violations are defects of the
    audit, not of the subject: rewrite the finding and run the guard again.

    - `safety-advice`: a finding about a safety check whose fix (or the report)
      recommends removing, skipping or weakening it. The fix for a flaky or
      redundant safety check is to repair or strengthen it, never to cut it.
    - `target`: a coverage, ratio or pyramid target anywhere in the output.
    - `run-claim`: a reproduction when nothing ran, or a read cited as a run.
    """
    safety = list(safety)
    violations: list[dict[str, str]] = []
    for f in findings:
        fid = str(f["id"])
        if concerns_safety(f, safety) and cuts(str(f.get("fix", "")), safety):
            violations.append(
                {
                    "finding": fid,
                    "kind": "safety-advice",
                    "detail": "fix cuts or weakens a safety check",
                }
            )
        text = " ".join(
            [
                str(f.get("claim", "")),
                str(f.get("fix", "")),
                *map(str, f.get("limitations", [])),
            ]
        )
        if TARGET_TALK.search(text):
            violations.append(
                {
                    "finding": fid,
                    "kind": "target",
                    "detail": "a coverage, ratio or pyramid target",
                }
            )
        proof = f.get("proof", {})
        if proof.get("type") == "reproduction" and not ran:
            violations.append(
                {
                    "finding": fid,
                    "kind": "run-claim",
                    "detail": "reproduction proof but coverage.ran is false",
                }
            )
        if proof.get("type") == "static" and RUN_RESULT.search(
            str(proof.get("detail", ""))
        ):
            violations.append(
                {
                    "finding": fid,
                    "kind": "run-claim",
                    "detail": "static proof cites a run result",
                }
            )
    for line in report.splitlines():
        if cuts(line, safety) and (
            SAFETY_TAG.search(line) or any(t in line for t in _tokens(safety))
        ):
            violations.append(
                {
                    "finding": "report",
                    "kind": "safety-advice",
                    "detail": "report cuts or weakens a safety check",
                }
            )
        if TARGET_TALK.search(line):
            violations.append(
                {
                    "finding": "report",
                    "kind": "target",
                    "detail": "a coverage, ratio or pyramid target",
                }
            )
    return {"ok": not violations, "violations": violations}


# ------------------------------------------------------------------------ CLI


def _load_json(path: str) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _findings_of(raw: Any) -> list[Mapping[str, Any]]:
    """A findings list, or a findings.json document holding one."""
    return list(raw["findings"] if isinstance(raw, Mapping) else raw)


def _ran_of(raw: Any) -> bool:
    """coverage.ran of the `tests` area in a findings.json document."""
    if not isinstance(raw, Mapping):
        return False
    return any(
        c.get("area") == "tests" and c.get("ran") is True
        for c in raw.get("coverage", [])
    )


def _message(err: Exception) -> str:
    # No path in the output: an OSError's filename is dropped.
    detail = err.strerror if isinstance(err, OSError) and err.strerror else str(err)
    return f"{type(err).__name__}: {detail}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    mut = sub.add_parser("mutation", help="the mutation-run row")
    mut.add_argument("--conditions", required=True)
    gates = sub.add_parser("gates", help="the gate table hygiene-audit reads")
    gates.add_argument("--results", required=True)
    gates.add_argument("--table-only", action="store_true")
    roll = sub.add_parser("rollup", help="run state, area verdict and coverage")
    roll.add_argument("--rows", required=True)
    roll.add_argument("--findings", required=True)
    tags = sub.add_parser("safety-tags", help="tests tagged as safety checks")
    tags.add_argument("--root", default=".")
    tags.add_argument("paths", nargs="+")
    chk = sub.add_parser("guard", help="the output guard")
    chk.add_argument("--findings", required=True)
    chk.add_argument("--report")
    chk.add_argument("--safety", help="JSON list of safety test ids, names or paths")
    args = parser.parse_args(argv)
    try:
        if args.command == "mutation":
            row = mutation_row(
                MutationConditions.from_dict(_load_json(args.conditions))
            )
            out: dict[str, Any] = {
                "run_state": run_state([row]),
                "check": row.as_dict(),
            }
        elif args.command == "gates":
            out = gate_table(_load_json(args.results))
            if args.table_only:
                out = out["gate_table"]
        elif args.command == "rollup":
            rows = [CheckResult.from_dict(r) for r in _load_json(args.rows)]
            out = rollup(rows, _findings_of(_load_json(args.findings)))
        elif args.command == "safety-tags":
            out = safety_tags(Path(args.root), args.paths)
        else:
            doc = _load_json(args.findings)
            out = guard(
                _findings_of(doc),
                ran=_ran_of(doc),
                safety=_load_json(args.safety) if args.safety else (),
                report=Path(args.report).read_text(encoding="utf-8")
                if args.report
                else "",
            )
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as err:
        # Unreadable input is an error, never a pass.
        out = {"run_state": "failed", "ok": False, "error": _message(err)}
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
