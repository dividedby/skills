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
- the `recorded-response-age` row: each recorded API response's dates (its stated
  recording date, its file date) against the newest change to the code it stands
  in for and the repo's own refresh rule, and whether a schema check exists. A
  read; today's date is never used, so the same input gives the same output.
- the `feature-works` row: which documented features are run (every one no test
  names or whose named test did not pass, plus a seeded sample of the rest), the
  counts, and the row from the results the model hands back. The sample is picked
  by a hash of the seed and the feature id, not by `random`, so it is the same on
  every Python version and in any input order.
- the roll-up: run state, the `tests` area verdict and the coverage entry.
- the output guard: no advice to remove or weaken a test tagged as a safety check
  (AC-13-3), no coverage, ratio or pyramid target, and no run result cited by a
  finding that rests on reading.
- the safety tags themselves, read from test source files (AC-13-4: read-only).

Statuses and run states are those of the bundled status.py, resolved from this
module's own `shared/` folder, next to this file.

Run: python3 checks.py mutation --conditions FILE
     python3 checks.py recordings --recordings FILE
     python3 checks.py features --features FILE
     python3 checks.py gates --results FILE [--table-only]
     python3 checks.py rollup --rows FILE --findings FILE
     python3 checks.py safety-tags [--root DIR] PATH...
     python3 checks.py guard --findings FILE [--report FILE] [--safety FILE]
Each prints one JSON document and exits 0; unreadable input is an `error`, never a
pass.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import importlib.util
import json
import re
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import ModuleType
from typing import Any, TypeVar, cast

MUTATION_ROW = "mutation-run"
RECORDED_RESPONSE = "recorded-response-age"
FEATURE_WORKS = "feature-works"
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
    RECORDED_RESPONSE: "read",
    FEATURE_WORKS: "run",
    MUTATION_ROW: "run",
}
MUTATION_INPUTS = frozenset(
    {
        "mutation_requested",
        "tool",
        "tool_installed",
        "time_box_seconds",
        "time_box_reached",
        "scope",
        "scope_file",
        "tool_failed",
        "execution_allowed",
    }
)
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
    scope_file: str | None
    tool_failed: bool
    execution_allowed: bool

    @classmethod
    def from_dict(cls, raw: Any) -> MutationConditions:
        r = _closed(raw, "the mutation conditions", MUTATION_INPUTS)
        tool = r["tool"]
        if not isinstance(tool, str) or tool not in TOOLS:
            raise BadInput(f"tool is one of {sorted(TOOLS)}")
        scope = _listed(r["scope"], "scope")
        installed = r["tool_installed"]
        if installed is not None:
            installed = _flag(installed, "tool_installed")
        box = r["time_box_seconds"]
        cond = cls(
            requested=_flag(r["mutation_requested"], "mutation_requested"),
            tool=tool,
            installed=installed,
            time_box_seconds=(
                None if box is None else _count(box, "time_box_seconds", minimum=1)
            ),
            time_box_reached=_flag(r["time_box_reached"], "time_box_reached"),
            scope=tuple(_text(s, "a scope path") for s in scope),
            scope_file=_opt(_text, r["scope_file"], "scope_file"),
            tool_failed=_flag(r["tool_failed"], "tool_failed"),
            execution_allowed=_flag(r["execution_allowed"], "execution_allowed"),
        )
        if cond.requested and cond.execution_allowed:
            # A run is scoped to named files and, once the tool runs, time-boxed.
            if not cond.scope:
                raise BadInput("a mutation run is scoped to named files")
            if not isinstance(cond.installed, bool):
                raise BadInput("a requested run records whether the tool is installed")
            if cond.installed and cond.time_box_seconds is None:
                raise BadInput("a mutation run is time-boxed")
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


# ---------------------------------------------- input documents (closed, strict)
#
# The recordings and features documents, and the mutation conditions, are read the
# same way. Every level has an exact key set; every key is present, and "optional"
# means the value is `null`, never that the key is left out; every value is of its
# type and range. After `_closed`, a key is read with `raw[k]`: a `.get` cannot tell
# absent from misspelt from null, which is how a typo became the benign case.
#
# The author of a document is honest but sloppy. These parsers defend against an
# omission, a typo, a default, the wrong type, a contradiction and an out-of-range
# value. They do not defend against fabrication: a false date, a feature left out of
# the list, a made-up `path:line`, or a row typed into `rollup --rows`.


class BadInput(ValueError):
    """An input document of the wrong shape or with a bad value."""


# Control characters and the Unicode line and paragraph separators: no string is
# more than one line.
_CONTROL = re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029]")
# `[0-9]`, not `\d`: `\d` also matches digits of other scripts.
_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
# path ":" line [ ":" column ]; the path may start with a drive ("C:\", "C:/") and
# otherwise holds no ":", no control character and no space at either end.
_REF = re.compile(
    r"(?:[A-Za-z]:(?=[\\/]))?[^:\s\x00-\x1f](?:[^:\x00-\x1f]*[^:\s\x00-\x1f])?"
    r":[1-9][0-9]*(?::[1-9][0-9]*)?"
)
# The seed of the sample is the subject commit's SHA: it is fixed before any result
# exists, so nobody picks it after seeing which features it selects.
# A SHA-1 commit is 40 digits, a SHA-256 one 64.
_SEED = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")

T = TypeVar("T")


def _closed(raw: Any, what: str, keys: frozenset[str]) -> Mapping[str, Any]:
    """`raw` if it is an object with exactly `keys`; else BadInput naming both the
    missing and the unknown ones."""
    if not isinstance(raw, Mapping):
        raise BadInput(f"{what} is an object")
    missing = sorted(keys - set(raw))
    unknown = sorted((k for k in raw if k not in keys), key=str)
    if missing or unknown:
        raise BadInput(f"{what}: missing {missing}, unknown {unknown}")
    return raw


def _opt(parse: Callable[[Any, str], T], raw: Any, what: str) -> T | None:
    """`parse(raw)`, or None for a `null`."""
    return None if raw is None else parse(raw, what)


def _text(raw: Any, what: str) -> str:
    if (
        not isinstance(raw, str)
        or not raw
        or raw != raw.strip()
        or _CONTROL.search(raw)
    ):
        raise BadInput(
            f"{what} is a non-empty string with no space at either end and no "
            "control character"
        )
    return raw


def _flag(raw: Any, what: str) -> bool:
    if not isinstance(raw, bool):
        raise BadInput(f"{what} is true or false")
    return raw


def _date(raw: Any, what: str) -> dt.date:
    """An ISO `YYYY-MM-DD` date."""
    if not isinstance(raw, str) or not _ISO_DATE.fullmatch(raw):
        raise BadInput(f"{what} is an ISO date (YYYY-MM-DD)")
    try:
        return dt.date.fromisoformat(raw)
    except ValueError:
        raise BadInput(f"{what} {raw!r} is not a date") from None


def _ref(raw: Any, what: str) -> str:
    """A `path:line` or `path:line:column` reference such as tests/t.py:12. The
    column is kept as given; nothing reads it."""
    text = _text(raw, what)
    if not _REF.fullmatch(text):
        raise BadInput(f"{what} is a file:line reference such as tests/t.py:12")
    return text


def _count(raw: Any, what: str, *, minimum: int) -> int:
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < minimum:
        raise BadInput(f"{what} is an integer of at least {minimum}")
    return raw


def _seed(raw: Any) -> str:
    if not isinstance(raw, str) or not _SEED.fullmatch(raw):
        raise BadInput(
            "seed is the subject commit's full SHA: 40 (SHA-1) or 64 (SHA-256) "
            "lowercase hexadecimal digits"
        )
    return raw


def _listed(raw: Any, what: str) -> list[Any]:
    if not isinstance(raw, list):
        raise BadInput(f"{what} is a list")
    return raw


def _once(names: Iterable[str], what: str) -> None:
    seen = list(names)
    if len(set(seen)) != len(seen):
        raise BadInput(f"{what} is listed twice")


# ------------------------------------------------- recorded responses (a read)

RECORDING_INPUTS = frozenset({"as_of", "refresh_rule_days", "recordings"})
RECORDING_KEYS = frozenset(
    {
        "path",
        "file_date",
        "stated_date",
        "source",
        "source_changed",
        "schema_check",
        "backs_user_number",
    }
)
# The class of a recording, in the order the rules test them.
FINDING, STALE_CHECKED, UNJUDGED, FRESH = (
    "finding",
    "stale-checked",
    "unjudged",
    "fresh",
)


@dataclass(frozen=True)
class Recording:
    """One recorded API response (a cassette, saved JSON).

    `file_date` is `git log -1 --format=%cs -- <path>`, None when unknown;
    `stated_date` the date the recording states, None for "no date"; `source` the
    code or API it stands in for and `source_changed` the newest change date of it,
    as the model identified them, both None when it could not (a change date with
    no code named is an unevidenced claim, so they are given or null together). A
    schema check is a test that fails when the recording's shape changes;
    `schema_check` is the `file:line` of it, None when there is none.
    """

    path: str
    file_date: dt.date | None
    stated_date: dt.date | None
    source: str | None
    source_changed: dt.date | None
    schema_check: str | None
    backs_user_number: bool

    @classmethod
    def from_dict(cls, raw: Any, what: str = "a recording") -> Recording:
        r = _closed(raw, what, RECORDING_KEYS)
        path = _text(r["path"], f"{what}: path")
        source = _opt(_text, r["source"], f"{path}: source")
        changed = _opt(_date, r["source_changed"], f"{path}: source_changed")
        if (source is None) != (changed is None):
            raise BadInput(
                f"{path}: source and source_changed are both given or both null"
            )
        return cls(
            path=path,
            file_date=_opt(_date, r["file_date"], f"{path}: file_date"),
            stated_date=_opt(_date, r["stated_date"], f"{path}: stated_date"),
            source=source,
            source_changed=changed,
            schema_check=_opt(_ref, r["schema_check"], f"{path}: schema_check"),
            backs_user_number=_flag(
                r["backs_user_number"], f"{path}: backs_user_number"
            ),
        )


def judge_recording(
    rec: Recording, as_of: dt.date, refresh_rule_days: int | None
) -> dict[str, Any]:
    """One recording's result: its class, and for a finding its severity.

    Staleness is computed over whatever dates are known, so a missing date never
    hides what another one shows. The older of the stated and file dates is stale
    when it is before the newest change to the code or API the recording stands in
    for, or past the repo's own refresh rule. The first rule that holds sets the
    class:

    1. stale, no schema check: `finding`, Med, High when it backs a number users
       decide on;
    2. stale, a schema check: `stale-checked`, no finding (the check is what
       notices a change);
    3. no file date: `unjudged`;
    4. no source change date: `unjudged`;
    5. otherwise `fresh`.
    """
    known = [d for d in (rec.stated_date, rec.file_date) if d is not None]
    why: list[str] = []
    if known:
        oldest = min(known)
        if rec.source_changed is not None and oldest < rec.source_changed:
            why.append(
                f"dated {oldest.isoformat()}, before the source changed on "
                f"{rec.source_changed.isoformat()}"
            )
        if refresh_rule_days is not None and (as_of - oldest).days > refresh_rule_days:
            why.append(
                f"dated {oldest.isoformat()}, past the {refresh_rule_days} day "
                "refresh rule"
            )
    kind: str
    reason: str | None = None
    severity: str | None = None
    if why and rec.schema_check is None:
        kind = FINDING
        severity = "high" if rec.backs_user_number else "med"
    elif why:
        kind = STALE_CHECKED
    elif rec.file_date is None:
        kind = UNJUDGED
        reason = "the recording has no file date (`git log -1 --format=%cs`)"
    elif rec.source_changed is None:
        kind = UNJUDGED
        reason = "the date the code it stands in for last changed is missing"
    else:
        kind = FRESH
    return {
        "path": rec.path,
        "source": rec.source,
        "status": kind,
        "reason": reason,
        "stale_because": why,
        "schema_check": rec.schema_check,
        "severity": severity,
    }


def _recording_row(results: Sequence[Mapping[str, Any]]) -> CheckResult:
    """The row from the classes: `fail` when any is a finding, else `not-assessed`
    when any could not be judged, else `pass`; none is `not-applicable`. Pass is
    returned from its own guarded branch only."""
    kinds = [r["status"] for r in results]
    if not results:
        return CheckResult(RECORDED_RESPONSE, NOT_APPLICABLE, "no recorded responses")
    if FINDING in kinds:
        return CheckResult(RECORDED_RESPONSE, FAIL)
    if UNJUDGED in kinds:
        first = next(r for r in results if r["status"] == UNJUDGED)
        return CheckResult(
            RECORDED_RESPONSE,
            NOT_ASSESSED,
            f"{kinds.count(UNJUDGED)} of {len(results)} recordings could not be "
            f"judged: {first['path']}: {first['reason']}",
        )
    if all(k in (FRESH, STALE_CHECKED) for k in kinds):
        return CheckResult(RECORDED_RESPONSE, PASS)
    raise AssertionError(f"a recording class no rule handles: {sorted(set(kinds))}")


def recorded_responses(doc: Any) -> dict[str, Any]:
    """The `recorded-response-age` row and each recording's result.

    `as_of` is the subject commit's date, never today's, so the output is
    reproducible. Any recording that is a finding makes the row `fail`; otherwise
    one that could not be judged makes it `not-assessed`; no recording is
    `not-applicable`.
    """
    d = _closed(doc, "the recordings document", RECORDING_INPUTS)
    as_of = _date(d["as_of"], "as_of")
    rule = (
        None
        if d["refresh_rule_days"] is None
        else _count(d["refresh_rule_days"], "refresh_rule_days", minimum=1)
    )
    listed = _listed(d["recordings"], "recordings")
    recs = [Recording.from_dict(r, f"recordings[{i}]") for i, r in enumerate(listed)]
    _once((r.path for r in recs), "a recording")
    for r in recs:
        later = (r.file_date, r.stated_date, r.source_changed)
        if any(x is not None and x > as_of for x in later):
            raise BadInput(f"{r.path}: a date after as_of ({as_of.isoformat()})")
    results = [judge_recording(r, as_of, rule) for r in recs]
    row = _recording_row(results)
    return {
        "run_state": run_state([row]),
        "check": row.as_dict(),
        "recordings": results,
    }


# ------------------------------------------------- documented features (a run)

TEST_RESULTS = ("pass", "fail", "skipped", "not-run")
RUN_RESULTS = ("works", "broken", "not-checkable")
# The sample is fixed: a caller who could set it could shrink it to nothing.
SAMPLE_SIZE = 10
FEATURE_INPUTS = frozenset({"seed", "execution_allowed", "features"})
FEATURE_KEYS = frozenset(
    {
        "id",
        "doc",
        "command",
        "named_by_test",
        "test_result",
        "run_result",
        "reason",
        "primary_flow",
        "harm",
    }
)
# A `not-checkable` feature's reason is one of the Not-assessed reasons, never free
# text: "Needs X: " (X is the literal, the credential or service follows), "Refused: ",
# "Tool unavailable: " or "Depth: ", then what it was, on one line. "Untrusted not
# run" is the document's `execution_allowed: false`, not a per-feature reason.
NOT_CHECKABLE_REASON = re.compile(
    r"(?:Needs X|Refused|Tool unavailable|Depth): \S(?:.*\S)?"
)


@dataclass(frozen=True)
class Feature:
    """One feature or command the README documents.

    `doc` is the `file:line` that documents it; `named_by_test` the `file:line` of
    a test that names it, None when no test does, and `test_result` that test's
    result in scratch (`not-run` when it was named and not run; None exactly when no
    test names it). `run_result` is what running the feature gave, None until it was
    run; a `not-checkable` one carries its `reason` and no other result does.
    `primary_flow` and `harm` (money, authorization or data loss) rate a broken
    feature High.
    """

    id: str
    doc: str
    command: str | None
    named_by_test: str | None
    test_result: str | None
    run_result: str | None
    reason: str | None
    primary_flow: bool
    harm: bool

    @property
    def covered(self) -> bool:
        """A named test passed: the feature counts as works without a run, unless
        it is drawn into the sample."""
        return self.named_by_test is not None and self.test_result == "pass"

    @classmethod
    def from_dict(cls, raw: Any, what: str = "a feature") -> Feature:
        r = _closed(raw, what, FEATURE_KEYS)
        ident = _text(r["id"], f"{what}: id")
        named = _opt(_ref, r["named_by_test"], f"{ident}: named_by_test")
        test_result = r["test_result"]
        if named is None:
            if test_result is not None:
                raise BadInput(f"{ident}: a test result needs the test that gave it")
        elif test_result not in TEST_RESULTS:
            raise BadInput(
                f"{ident}: test_result is one of {list(TEST_RESULTS)} for a named test"
            )
        run_result = r["run_result"]
        if run_result is not None and run_result not in RUN_RESULTS:
            raise BadInput(f"{ident}: run_result is one of {list(RUN_RESULTS)} or null")
        reason = r["reason"]
        if run_result == "not-checkable":
            reason = _text(reason, f"{ident}: a not-checkable feature's reason")
            if not NOT_CHECKABLE_REASON.fullmatch(reason):
                raise BadInput(
                    f"{ident}: a not-checkable reason is 'Needs X: ...', 'Refused: "
                    "...', 'Tool unavailable: ...' or 'Depth: ...' on one line, got "
                    f"{reason!r}"
                )
        elif reason is not None:
            raise BadInput(f"{ident}: a reason goes with a not-checkable result only")
        return cls(
            id=ident,
            doc=_ref(r["doc"], f"{ident}: doc"),
            command=_opt(_text, r["command"], f"{ident}: command"),
            named_by_test=named,
            test_result=test_result,
            run_result=run_result,
            reason=reason,
            primary_flow=_flag(r["primary_flow"], f"{ident}: primary_flow"),
            harm=_flag(r["harm"], f"{ident}: harm"),
        )


def select_features(
    features: Sequence[Feature], seed: str, sample_size: int
) -> tuple[list[Feature], list[Feature], list[Feature]]:
    """The features to run and the ones counted by their test, as
    (must run, sampled, left out).

    Must run: every feature no test names, and every one whose named test failed,
    was skipped or was not run. The rest are drawn by a hash of the seed and the
    feature id, the first `sample_size` of them; with that many or fewer left, all
    are drawn. Not `random`: the same seed gives the same set on every Python
    version and in any input order.
    """
    must = sorted((f for f in features if not f.covered), key=lambda f: f.id)
    rest = sorted(
        (f for f in features if f.covered),
        key=lambda f: (hashlib.sha256(f"{seed}:{f.id}".encode()).hexdigest(), f.id),
    )
    return must, rest[:sample_size], rest[sample_size:]


def _feature_row(
    allowed: bool,
    must: Sequence[Mapping[str, Any]],
    sampled: Sequence[Mapping[str, Any]],
    left: Sequence[Mapping[str, Any]],
) -> CheckResult:
    """The `feature-works` row from the three groups' details, first match:

    1. no feature: `not-applicable`;
    2. the repo may not run: `not-assessed` ("Untrusted not run");
    3. any feature broken, selected or not: `fail`;
    4. a selected feature with no result: `not-assessed`, run `partial`;
    5. features that had to be run, none works; sampled ones, none works; or more
       than half of the selected not checkable (a tie passes): `not-assessed`;
    6. otherwise `pass`.

    Only the selected features count toward works and not-checkable: a result
    reported for one the sample left out is kept in the output and counted nowhere.
    Pass is returned from its own guarded branch only.
    """
    selected = [*must, *sampled]
    states = [d["status"] for d in selected]
    in_m = [d["status"] for d in must]
    in_p = [d["status"] for d in sampled]
    if not selected and not left:
        return CheckResult(FEATURE_WORKS, NOT_APPLICABLE, "no documented features")
    if not allowed:
        return CheckResult(
            FEATURE_WORKS,
            NOT_ASSESSED,
            "Untrusted not run: the repo's code may not run, so no documented "
            "feature was run; to add the evidence, allow it and run the selected "
            "features in a scratch copy",
        )
    if "broken" in states or any(d["status"] == "broken" for d in left):
        return CheckResult(FEATURE_WORKS, FAIL)
    if "missing" in states:
        ids = [d["id"] for d in selected if d["status"] == "missing"]
        return CheckResult(
            FEATURE_WORKS,
            NOT_ASSESSED,
            f"{len(ids)} of {len(selected)} selected features have no run result: "
            f"{', '.join(ids)}",
            partial=True,
        )

    def why(group: Sequence[Mapping[str, Any]]) -> str:
        return next(d["reason"] for d in group if d["status"] == "not-checkable")

    if must and "works" not in in_m:
        return CheckResult(
            FEATURE_WORKS,
            NOT_ASSESSED,
            f"none of the {len(must)} features that had to be run works: {why(must)}",
        )
    if sampled and "works" not in in_p:
        return CheckResult(
            FEATURE_WORKS,
            NOT_ASSESSED,
            f"none of the {len(sampled)} sampled features works: {why(sampled)}",
        )
    unchecked = states.count("not-checkable")
    if 2 * unchecked > len(selected):
        return CheckResult(
            FEATURE_WORKS,
            NOT_ASSESSED,
            f"{unchecked} of {len(selected)} selected features could not be "
            f"checked, more than half: {why(selected)}",
        )
    if (
        all(s in ("works", "not-checkable") for s in states)
        and (not in_m or "works" in in_m)
        and (not in_p or "works" in in_p)
        and 2 * unchecked <= len(selected)
        and not any(d["status"] == "broken" for d in left)
    ):
        return CheckResult(FEATURE_WORKS, PASS)
    raise AssertionError(f"a feature state no rule handles: {sorted(set(states))}")


def feature_ledger(doc: Any) -> dict[str, Any]:
    """The `feature-works` row, each feature's status and the selection.

    Called once without results it names what to run (`selection.to_run`); called
    again with `run_result` filled in it gives the row (`_feature_row`). The
    sample size is fixed, the seed is the subject commit and `execution_allowed`
    is required; a result handed in while the repo may not run is refused.
    """
    d = _closed(doc, "the features document", FEATURE_INPUTS)
    seed = _seed(d["seed"])
    allowed = _flag(d["execution_allowed"], "execution_allowed")
    listed = _listed(d["features"], "features")
    features = [Feature.from_dict(f, f"features[{i}]") for i, f in enumerate(listed)]
    _once((f.id for f in features), "a feature")
    if not allowed and any(f.run_result is not None for f in features):
        raise BadInput(
            "a run result is given while execution_allowed is false: results of "
            "a run that was not allowed contradict it"
        )
    must, sampled, left = select_features(features, seed, SAMPLE_SIZE)
    chosen = {f.id for f in [*must, *sampled]}
    detail: dict[str, dict[str, Any]] = {}
    for f in features:
        if f.id in chosen:
            status, basis, reported = f.run_result or "missing", "run", None
        elif f.run_result == "broken":
            status, basis, reported = "broken", "run", None
        else:
            # Counted by its passing test; anything else reported is kept as given.
            status, basis, reported = "covered", "test", f.run_result
        detail[f.id] = {
            "id": f.id,
            "doc": f.doc,
            "command": f.command,
            "status": status,
            "basis": basis,
            "test": f.named_by_test,
            "reported": reported,
            "reason": f.reason if status == "not-checkable" else None,
            "severity": (
                ("high" if f.primary_flow or f.harm else "med")
                if status == "broken"
                else None
            ),
        }
    groups = [[detail[f.id] for f in g] for g in (must, sampled, left)]
    g_must, g_sampled, g_left = groups
    row = _feature_row(allowed, g_must, g_sampled, g_left)
    selected = [*g_must, *g_sampled]
    selection = {
        "seed": seed,
        "sample_size": SAMPLE_SIZE,
        "run": len(must),
        "sampled": len(sampled),
        "covered": len(left),
        "works": sum(d["status"] == "works" for d in selected),
        "not_checkable": sum(d["status"] == "not-checkable" for d in selected),
        "to_run": [f.id for f in [*must, *sampled]],
    }
    return {
        "run_state": run_state([row]),
        "check": row.as_dict(),
        "selection": selection,
        "features": [detail[f.id] for f in features],
    }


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


def _once_each(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    keys = [k for k, _ in pairs]
    if len(set(keys)) != len(keys):
        dup = sorted({k for k in keys if keys.count(k) > 1})
        # json.loads keeps the last of two equal keys and drops the first.
        raise BadInput(f"a key is given twice: {dup}")
    return dict(pairs)


def _load_input(path: str) -> Any:
    """An input document: as `_load_json`, but a key given twice is refused."""
    return json.loads(
        Path(path).read_text(encoding="utf-8"), object_pairs_hook=_once_each
    )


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
    rec = sub.add_parser("recordings", help="the recorded-response-age row")
    rec.add_argument("--recordings", required=True)
    feats = sub.add_parser("features", help="the feature-works row and its sample")
    feats.add_argument("--features", required=True)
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
                MutationConditions.from_dict(_load_input(args.conditions))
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
        elif args.command == "recordings":
            out = recorded_responses(_load_input(args.recordings))
        elif args.command == "features":
            out = feature_ledger(_load_input(args.features))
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
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        AssertionError,  # a row function reached a state no rule handles
        RecursionError,  # input nested too deep to parse
    ) as err:
        # Unreadable input is an error, never a pass.
        out = {"run_state": "failed", "ok": False, "error": _message(err)}
        row_id = {"recordings": RECORDED_RESPONSE, "features": FEATURE_WORKS}.get(
            args.command
        )
        if row_id is not None:
            # A row to carry to `rollup`: a document that could not be read is an
            # error row, never a missing one.
            out["check"] = CheckResult(row_id, ERROR, _message(err), True).as_dict()
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
