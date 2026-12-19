"""Deterministic checks of the data-audit playbook: the external-facts records.

Standard library only; no network, and nothing here reads or runs the audited
repo. The data-integrity checks (schema drift, idempotent ingest, pagination,
time zones, rounding, source-unavailable handling, sync deletion, persisted-store
integrity) are the model's reading and live in playbook.md. What is deterministic is the bookkeeping of
external facts (#749 Q11-1, Q11-2), which the model hands in as JSON:

- candidates: each hard-coded program value the model collected, with the
  citation the subject itself gives (`citation`: `url` and `year`) and, for a
  value the subject does not cite, the official page the run resolved
  (`resolved`: `url` and `year`).
- reads: one entry per source the model read, with the revision it read, the
  effective year the page states and, per value, whether it matched.

From these it groups the values by authoritative source (one read per source and
effective year), applies the 30-value fallback only to values with no
identifiable source, flags a hard-coded value the subject does not cite, turns
each read into a result record (source URL, effective year, revision read), and
gives the check statuses, the finding keys and the area verdict. A source that
could not be read is `not-assessed` with a reason and no revision; a read that
carries no revision is an `error`, never a pass. Statuses and run states are
those of shared/status.py, the bundled shared/audit/status.py, resolved from
${CLAUDE_SKILL_DIR}/shared (this folder's `shared/` when the variable is unset).

The eight data-integrity checks (the seven of the data paths and
`persisted-store-integrity`, one judged check over the store map) are judged by
the model, which hands its results in with `--judged` (`check_id`, `status`,
`reason`). With them the document's
`coverage` lists, per area, every check that applies as a planned method and each
planned check with no pass or fail as skipped, so the model copies both lists and
cannot shorten them; an area with more than half its planned methods skipped, or
every primary method (`PRIMARY_OF`) skipped, is `mostly_skipped` and carries the
Not-assessed reason to use.

Two more inputs carry what only the model can read. `--depth quick` applies the
quick-depth cap to every candidate: all marked values, then at most
`QUICK_EXTRA` more (user-facing first); the rest are listed as not checked with the
count, and a source whose values were all cut is not read. `--update-path FILE` is
the model's record of how the program values stay current (an update step, a test
that pins them or an expiry warning, or none), for the deterministic check
`update-path-recorded`: none is a finding.

Run: python3 checks.py --candidates FILE [--reads FILE] [--judged FILE] [--cap N]
         [--depth quick|standard] [--update-path FILE]
     python3 checks.py --validate-facts FILE
Prints one JSON document: the run state, the depth, the finding keys, the three
external-facts checks, the source plan, the result records and the per-area
coverage. The second form checks a list of result records for the three fields
AC-11-3 requires.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import ModuleType
from typing import Any, cast
from urllib.parse import urlsplit, urlunsplit

FALLBACK_CAP = 30
# At quick depth every marked value is checked, then at most this many more.
QUICK_EXTRA = 10
DEPTHS = ("quick", "standard")
NO_PROGRAM_VALUES = "no hard-coded program values"
CHECK_IDS = (
    "external-facts-by-source",
    "uncited-program-value",
    "update-path-recorded",
)
# What `--update-path` may record as the way the program values stay current.
UPDATE_KINDS = ("update-step", "pinning-test", "expiry-warning")
# The checks the model judges and hands in with --judged, and the area of each.
MODEL_CHECK_IDS = (
    "schema-drift",
    "idempotent-ingest",
    "pagination-complete",
    "time-zone-boundary",
    "rounding-boundary",
    "source-unavailable-handling",
    "sync-deletion-safety",
    "persisted-store-integrity",
)
AREA_OF = {
    **{check: "data-integrity" for check in MODEL_CHECK_IDS},
    **{check: "external-facts" for check in CHECK_IDS},
}
AREAS = ("data-integrity", "external-facts")
# The checks whose skip stops an area holding a pass verdict, set here and never by
# the model's `--judged` input. The data-integrity checks are all judged, so every
# planned one is primary.
PRIMARY_OF: dict[str, tuple[str, ...]] = {
    "data-integrity": (),
    "external-facts": ("external-facts-by-source",),
}
NO_JUDGMENT = "Needs the model's result for this check"
# The only reasons a judged check may be `not-applicable` for (the playbook's),
NA_REASONS: dict[str, tuple[str, ...]] = {
    "schema-drift": ("no schema-bound input",),
    "idempotent-ingest": ("no retried writes",),
    "pagination-complete": ("no paged source",),
    "time-zone-boundary": ("no day bucketing of timestamps",),
    "rounding-boundary": ("no rounded money amounts",),
    "source-unavailable-handling": ("no upstream fetch",),
    "sync-deletion-safety": ("no sync from a remote list",),
    "persisted-store-integrity": ("no persisted store",),
}
VERDICTS = ("not_ready", "ready_with_fixes", "ready", "not_assessed")
UNAVAILABLE = "official source unavailable"
# The verdict a finding's severity sets for its area, by the worst finding.
SEVERITY_VERDICT = {
    "blocker": "not_ready",
    "high": "ready_with_fixes",
    "med": "ready_with_fixes",
    "low": "ready",
}


class HelperNotFound(Exception):
    """A bundled helper is missing from ${CLAUDE_SKILL_DIR}/shared."""


def load_helper(name: str, skill_dir: str | None = None) -> ModuleType:
    """Load shared/<name> from ${CLAUDE_SKILL_DIR}/shared, by path.

    Never ${CLAUDE_PLUGIN_ROOT} and never the checkout's shared/audit: a per-skill
    install carries only its own folder.
    """
    base = (
        skill_dir
        or os.environ.get("CLAUDE_SKILL_DIR")
        or str(Path(__file__).resolve().parent)
    )
    path = Path(base) / "shared" / name
    if not path.is_file():
        raise HelperNotFound(
            f"helper {name} not found in ${{CLAUDE_SKILL_DIR}}/shared ({path.parent}); "
            "run scripts/build-audit-bundles.py"
        )
    spec = importlib.util.spec_from_file_location(f"data_{path.stem}", path)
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
PASS: str = _status.PASS
FAIL: str = _status.FAIL
NOT_APPLICABLE: str = _status.NOT_APPLICABLE
NOT_ASSESSED: str = _status.NOT_ASSESSED
ERROR: str = _status.ERROR
STATUSES: frozenset[str] = _status.CHECK_STATUSES


@dataclass
class CheckResult:
    """One check's outcome. `keys` are the finding keys when the status is `fail`;
    `partial` marks a check the run was due to finish and could not."""

    check_id: str
    status: str
    reason: str | None = None
    keys: list[str] = field(default_factory=list)
    detail: list[dict[str, Any]] = field(default_factory=list)
    partial: bool = False

    def __post_init__(self) -> None:
        _status.validate_check_status(self.status)

    def finding_keys(self) -> list[str]:
        return list(self.keys) if self.status == FAIL else []

    def as_dict(self) -> dict[str, Any]:
        return {
            "check_id": self.check_id,
            "status": self.status,
            "reason": self.reason,
            "keys": self.finding_keys(),
            "detail": self.detail,
            "partial": self.partial,
        }


# ------------------------------------------------------------------ candidates


def normalize_url(url: str) -> str:
    """The same page written two ways groups once: scheme and host lower-cased, the
    fragment and a trailing slash dropped, the query kept."""
    parts = urlsplit(url.strip())
    path = parts.path.rstrip("/")
    return urlunsplit(
        (parts.scheme.lower(), parts.netloc.lower(), path, parts.query, "")
    )


def host_of(url: str) -> str:
    return urlsplit(url).netloc.lower()


def _source(raw: Any) -> tuple[str, int] | None:
    """(normalized url, year) when a citation names both, else None."""
    if not isinstance(raw, Mapping):
        return None
    url, year = raw.get("url"), raw.get("year")
    if (
        isinstance(url, str)
        and urlsplit(url.strip()).scheme in ("http", "https")
        and urlsplit(url.strip()).netloc
        and isinstance(year, int)
        and not isinstance(year, bool)
    ):
        return normalize_url(url), year
    return None


@dataclass(frozen=True)
class Candidate:
    """A hard-coded value the subject takes from outside itself.

    `in_repo` is the value as the subject states it. `citation` is what the
    subject cites; `resolved` is the official page the run found for a value the
    subject does not cite. `marked` is a value the subject flags (VERIFY, "update
    yearly"); `estimate` one it labels an estimate; `user_facing` one that feeds a
    number the user sees or decides on.
    """

    value: str
    path: str
    line: int | None = None
    in_repo: str | None = None
    citation: tuple[str, int] | None = None
    resolved: tuple[str, int] | None = None
    marked: bool = False
    estimate: bool = False
    user_facing: bool = False

    @property
    def source(self) -> tuple[str, int] | None:
        """The (url, year) this value is verified against, the subject's own
        citation first."""
        return self.citation or self.resolved

    @property
    def key(self) -> str:
        return f"{self.path}:{self.value}"

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> Candidate:
        for name in ("value", "path"):
            if not isinstance(raw.get(name), str) or not raw[name]:
                raise ValueError(f"candidate needs a non-empty {name!r}: {dict(raw)}")
        line = raw.get("line")
        return cls(
            value=raw["value"],
            path=raw["path"],
            line=line if isinstance(line, int) and not isinstance(line, bool) else None,
            in_repo=None if raw.get("in_repo") is None else str(raw["in_repo"]),
            citation=_source(raw.get("citation")),
            resolved=_source(raw.get("resolved")),
            marked=bool(raw.get("marked", False)),
            estimate=bool(raw.get("estimate", False)),
            user_facing=bool(raw.get("user_facing", False)),
        )


@dataclass
class SourceGroup:
    """The values drawn from one source for one effective year: one read."""

    source_url: str
    effective_year: int
    candidates: list[Candidate] = field(default_factory=list)

    @property
    def values(self) -> list[str]:
        return [c.value for c in self.candidates]


@dataclass
class SourcePlan:
    """How the collected values are checked: one read per source group, then the
    fallback for values with no identifiable source."""

    groups: list[SourceGroup]
    fallback: list[Candidate]  # no source yet: the run resolves one for each
    not_checked: list[Candidate]  # over the cap and neither marked nor user-facing
    estimates: list[Candidate]  # labelled an estimate: listed, never searched
    quick_cut: list[Candidate] = field(default_factory=list)  # in not_checked

    def as_dict(self) -> dict[str, Any]:
        return {
            "sources": [
                {
                    "source_url": g.source_url,
                    "effective_year": g.effective_year,
                    "values": g.values,
                }
                for g in self.groups
            ],
            "fallback_to_resolve": [c.key for c in self.fallback],
            "not_checked": {
                "count": len(self.not_checked),
                "values": [c.key for c in self.not_checked],
            },
            "estimates": [c.key for c in self.estimates],
        }


def plan_sources(
    candidates: Iterable[Candidate], cap: int = FALLBACK_CAP, depth: str = "standard"
) -> SourcePlan:
    """Group the candidates by authoritative source (#749 Q11-1), in the order the
    subject first uses each source.

    A value with a source and an effective year joins the group for that
    (source, year), so each source is read once. A value labelled an estimate is
    listed and never searched. A value with no identifiable source falls back to
    the old rule: with `cap` or fewer such values every one is checked; with more,
    every marked or user-facing value is checked and the rest are listed as not
    checked with the count. The cap is a trigger, never a quota.

    At `quick` depth a read budget comes first, over every value that is not an
    estimate, sourced or not: all marked values, then at most `QUICK_EXTRA` more
    (user-facing first, then in path and line order). The rest are listed as not
    checked with the count, and a source whose values were all cut is never read.
    The 30-value rule then applies to what is left.
    """
    if depth not in DEPTHS:
        raise ValueError(f"depth must be one of {list(DEPTHS)}, got {depth!r}")
    ordered = sorted(candidates, key=lambda c: (c.path, c.line or 0, c.value))
    estimates = [c for c in ordered if c.estimate]
    live = [c for c in ordered if not c.estimate]
    cut: list[Candidate] = []
    if depth == "quick":
        unmarked = [i for i, c in enumerate(live) if not c.marked]
        unmarked.sort(key=lambda i: not live[i].user_facing)  # stable
        dropped = set(unmarked[QUICK_EXTRA:])
        cut = [c for i, c in enumerate(live) if i in dropped]
        live = [c for i, c in enumerate(live) if i not in dropped]
    groups: dict[tuple[str, int], SourceGroup] = {}
    pool: list[Candidate] = []
    for cand in live:
        if cand.source is not None:
            url, year = cand.source
            groups.setdefault((url, year), SourceGroup(url, year)).candidates.append(
                cand
            )
        else:
            pool.append(cand)
    if len(pool) <= cap:
        fallback, skipped = pool, []
    else:
        fallback = [c for c in pool if c.marked or c.user_facing]
        skipped = [c for c in pool if not (c.marked or c.user_facing)]
    return SourcePlan(
        groups=list(groups.values()),
        fallback=fallback,
        not_checked=sorted(
            [*cut, *skipped], key=lambda c: (c.path, c.line or 0, c.value)
        ),
        estimates=estimates,
        quick_cut=cut,
    )


def uncited(candidates: Iterable[Candidate]) -> list[tuple[Candidate, str]]:
    """Values the subject does not cite, with what is missing (#749 Q11-2). A
    citation needs a page and an effective year; a labelled estimate is the
    subject's own admission and is not a finding. A page the run resolved does not
    make the subject's citation: the subject still does not cite it."""
    out = []
    for cand in candidates:
        if cand.estimate or cand.citation is not None:
            continue
        out.append((cand, "no citation (page and effective year)"))
    return out


# --------------------------------------------------------------------- results


def _unavailable(group: SourceGroup) -> dict[str, Any]:
    return _record(
        group,
        NOT_ASSESSED,
        f"{UNAVAILABLE}: {host_of(group.source_url)} did not answer",
        None,
    )


def _record(
    group: SourceGroup,
    status: str,
    reason: str | None,
    revision: str | None,
    year_on_page: int | None = None,
    checked: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "source_url": group.source_url,
        "effective_year": group.effective_year,
        "values": group.values,
        "status": status,
        "reason": reason,
        "revision_read": revision,
        "year_on_page": year_on_page,
        "checked": checked or [],
    }


def source_result(group: SourceGroup, read: Mapping[str, Any] | None) -> dict[str, Any]:
    """One source's result record: its URL, effective year and the revision read.

    `read` is the model's reading of the source: `available` (False, or no read at
    all, is an unreadable source), `revision` (what was read: a revision date, a
    version, a release or an ETag; required), `year_on_page` (the effective year
    the page states) and `values` (per value, `match` true or false and `on_page`,
    the value as the page states it). A page whose year differs from the subject's
    effective year is a mismatch for every value: stale rules presented as current.
    A mismatch records both values. A value the page does not settle is
    `not-assessed`, never a match.
    """
    if read is None or read.get("available") is False:
        return _unavailable(group)
    revision = read.get("revision")
    if not isinstance(revision, str) or not revision.strip():
        return _record(
            group, ERROR, "the page was read but no revision read was recorded", None
        )
    revision = revision.strip()
    year = read.get("year_on_page")
    year = year if isinstance(year, int) and not isinstance(year, bool) else None
    if year is None:
        return _record(
            group,
            NOT_ASSESSED,
            "the page states no effective year, so no value was verified for "
            f"{group.effective_year}",
            revision,
        )
    judged = read.get("values")
    judged = judged if isinstance(judged, Mapping) else {}
    checked: list[dict[str, Any]] = []
    unsettled: list[str] = []
    for cand in group.candidates:
        verdict = judged.get(cand.value)
        row: dict[str, Any] = {
            "value": cand.value,
            "path": cand.path,
            "line": cand.line,
            "in_repo": cand.in_repo,
            "on_page": None,
            "match": None,
        }
        if isinstance(verdict, Mapping) and isinstance(verdict.get("match"), bool):
            row["match"] = verdict["match"]
            row["on_page"] = (
                None if verdict.get("on_page") is None else str(verdict["on_page"])
            )
        else:
            unsettled.append(cand.value)
        checked.append(row)
    if year != group.effective_year:
        for row in checked:
            row["match"] = False
        return _record(
            group,
            FAIL,
            f"the page states effective year {year}; the subject uses "
            f"{group.effective_year}",
            revision,
            year,
            checked,
        )
    missing = [r["value"] for r in checked if r["match"] is False and not r["on_page"]]
    if missing:
        return _record(
            group,
            ERROR,
            "a mismatch needs both values; no page value recorded for: "
            + ", ".join(missing),
            revision,
            year,
            checked,
        )
    wrong = [r["value"] for r in checked if r["match"] is False]
    if wrong:
        return _record(
            group,
            FAIL,
            "differs from the page: " + ", ".join(wrong),
            revision,
            year,
            checked,
        )
    if unsettled:
        return _record(
            group,
            NOT_ASSESSED,
            "the page does not settle: " + ", ".join(unsettled),
            revision,
            year,
            checked,
        )
    return _record(group, PASS, None, revision, year, checked)


def source_results(
    plan: SourcePlan, reads: Mapping[tuple[str, int], Mapping[str, Any]] | None = None
) -> list[dict[str, Any]]:
    """A result record per source group, in plan order. `reads` is keyed by
    (normalized url, effective year)."""
    given = reads or {}
    return [
        source_result(g, given.get((g.source_url, g.effective_year)))
        for g in plan.groups
    ]


def validate_result(record: Mapping[str, Any]) -> list[str]:
    """Problems with a result record; none when it satisfies AC-11-3: source URL,
    effective year and, for a source that was read, the revision read."""
    problems = []
    url = record.get("source_url")
    if not isinstance(url, str) or urlsplit(url).scheme not in ("http", "https"):
        problems.append("source_url is not an http(s) URL")
    year = record.get("effective_year")
    if not isinstance(year, int) or isinstance(year, bool):
        problems.append("effective_year is not an integer")
    values = record.get("values")
    if not isinstance(values, list) or not values:
        problems.append("values is empty")
    status = record.get("status")
    revision = record.get("revision_read")
    if status in (PASS, FAIL):
        if not isinstance(revision, str) or not revision.strip():
            problems.append(f"a {status} result needs the revision read")
    elif status == NOT_ASSESSED:
        if not record.get("reason"):
            problems.append("a not-assessed result needs a reason")
        if str(record.get("reason", "")).startswith(UNAVAILABLE) and revision:
            problems.append("an unreadable source has no revision read")
    elif status == ERROR:
        if not record.get("reason"):
            problems.append("an error result needs a reason")
    else:
        problems.append(f"status {status!r} is not pass, fail, not-assessed or error")
    return problems


def _join(items: list[str]) -> str:
    if len(items) <= 2:
        return " and ".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]


def external_facts_check(
    plan: SourcePlan, results: list[dict[str, Any]], *, has_values: bool
) -> CheckResult:
    """`external-facts-by-source`: pass only when every value was verified for its
    effective year. A mismatch is `fail`, one finding per differing value. A source
    that could not be read, a value with no source found and a value left not
    checked each keep the check `not-assessed`, with the reason; a read with no
    revision is `error`."""
    check = "external-facts-by-source"
    if not has_values:
        return CheckResult(check, NOT_APPLICABLE, NO_PROGRAM_VALUES)
    if not plan.groups and not plan.fallback and not plan.not_checked:
        reason = "every value is labelled an estimate; none was searched"
        return CheckResult(check, NOT_ASSESSED, reason)
    keys = [
        f"data:{check}:{row['path']}:{row['value']}"
        for rec in results
        if rec["status"] == FAIL
        for row in rec["checked"]
        if row["match"] is False
    ]
    errored = [r for r in results if r["status"] == ERROR]
    if keys:
        return CheckResult(
            check, FAIL, None, keys, detail=[r for r in results if r["status"] == FAIL]
        )
    if errored:
        return CheckResult(check, ERROR, errored[0]["reason"], partial=True)
    unread = [r for r in results if r["status"] == NOT_ASSESSED]
    leftover = len(plan.fallback) + len(plan.not_checked)
    if not unread and not leftover:
        return CheckResult(check, PASS)
    if (
        unread
        and len(unread) == len(results)
        and not leftover
        and all(str(r["reason"]).startswith(UNAVAILABLE) for r in unread)
    ):
        hosts = _join([host_of(r["source_url"]) for r in unread])
        noun = "source" if len(unread) == 1 else "sources"
        return CheckResult(
            check,
            NOT_ASSESSED,
            f"official {noun} unavailable: {hosts} did not answer, "
            "so no value was verified",
        )
    parts = []
    if unread:
        parts.append(f"{len(unread)} of {len(results)} sources not verified")
    if plan.fallback:
        parts.append(f"{len(plan.fallback)} values with no official source found")
    over_cap = len(plan.not_checked) - len(plan.quick_cut)
    if plan.quick_cut:
        parts.append(
            f"{len(plan.quick_cut)} values not checked (over the quick-depth cap)"
        )
    if over_cap:
        parts.append(f"{over_cap} values not checked (over the cap)")
    return CheckResult(check, NOT_ASSESSED, "; ".join(parts))


def uncited_check(candidates: list[Candidate]) -> CheckResult:
    """`uncited-program-value`: a hard-coded program value the subject does not
    cite is itself a finding (#749 Q11-2)."""
    check = "uncited-program-value"
    if not candidates:
        return CheckResult(check, NOT_APPLICABLE, NO_PROGRAM_VALUES)
    found = uncited(candidates)
    if not found:
        return CheckResult(check, PASS)
    return CheckResult(
        check,
        FAIL,
        None,
        [f"data:{check}:{c.path}:{c.value}" for c, _ in found],
        detail=[
            {"value": c.value, "path": c.path, "line": c.line, "missing": why}
            for c, why in found
        ],
    )


def update_path_check(candidates: list[Candidate], given: Any) -> CheckResult:
    """`update-path-recorded`: how the hard-coded program values stay current is
    recorded (#894). `given` is the model's record, `{kind, path, line}`: `kind` is
    an update step, a test that pins the values or a date after which the app warns
    (`UPDATE_KINDS`, each with the `path` that holds it), or `none`. Nothing to
    record when there are no values. No record is `not-assessed`, never a pass. `none`
    is a finding keyed on the file holding the values (`path`), or `.` for the repo.
    A kind outside the list, or one with no path, is an `error` (the run is
    partial): the script cannot tell what was meant."""
    check = "update-path-recorded"
    if not candidates:
        return CheckResult(check, NOT_APPLICABLE, NO_PROGRAM_VALUES)
    if given is None:
        return CheckResult(check, NOT_ASSESSED, NO_JUDGMENT)
    record = given if isinstance(given, Mapping) else {}
    kind = record.get("kind")
    path = record.get("path")
    path = path.strip() if isinstance(path, str) else ""
    if kind == "none":
        return CheckResult(
            check,
            FAIL,
            None,
            [f"data:{check}:{path or '.'}"],
            detail=[{"kind": kind, "path": path or None}],
        )
    if kind not in UPDATE_KINDS:
        reason = f"update path kind {kind!r} is not one of {[*UPDATE_KINDS, 'none']}"
        return CheckResult(check, ERROR, reason, partial=True)
    if not path:
        reason = f"update path of kind {kind} names no path"
        return CheckResult(check, ERROR, reason, partial=True)
    line = record.get("line")
    line = line if isinstance(line, int) and not isinstance(line, bool) else None
    return CheckResult(check, PASS, detail=[{"kind": kind, "path": path, "line": line}])


# ------------------------------------------------------------- run and verdict


def run_state(results: Iterable[CheckResult]) -> str:
    """`failed` when every check errored, `partial` when any could not finish, else
    `complete`. An official source that could not be read is `not-assessed` and
    leaves the run complete: that is the answer, not a failure."""
    items = list(results)
    if items and all(r.status == ERROR for r in items):
        return "failed"
    if any(r.partial or r.status == ERROR for r in items):
        return "partial"
    return "complete"


def judged_rows(raw: Any) -> list[CheckResult]:
    """One row per model-judged check, from a `--judged` list of `{check_id,
    status, reason}`. A check with no entry is `not-assessed`: it is planned and
    skipped, never a pass. An id outside `MODEL_CHECK_IDS`, an id given twice and
    a status that is not a check status are errors (ValueError)."""
    given = _coverage.parse_judged(
        raw,
        lambda check: check in MODEL_CHECK_IDS,
        "unknown judged check id {check!r}",
        lambda check, item: _coverage.judged_result(
            check, item, CheckResult, NA_REASONS
        ),
    )
    return [
        given.get(c) or CheckResult(c, NOT_ASSESSED, NO_JUDGMENT)
        for c in MODEL_CHECK_IDS
    ]


def area_coverage(rows: Iterable[CheckResult]) -> list[dict[str, Any]]:
    """Per area, the planned and skipped methods of its rows (`status.method_coverage`)
    and, when more than half were skipped, the Not-assessed reason to give the area."""
    items = list(rows)
    return [
        _coverage.coverage_row(
            area,
            (
                (r.check_id, r.status, r.reason)
                for r in items
                if AREA_OF[r.check_id] == area
            ),
            PRIMARY_OF[area],
        )
        for area in AREAS
    ]


def area_verdict(
    rows: Iterable[CheckResult],
    severities: Iterable[str],
    planned: Sequence[str] = (),
    skipped: Sequence[Mapping[str, str]] = (),
    *,
    primary: Sequence[str],
) -> dict[str, Any]:
    """The scorecard entry for one area from its check rows and its findings'
    severities. Every row not applicable: the area does not apply and is
    `not_assessed`. A finding sets the verdict by its worst severity (blocker is
    `not_ready`, high or med `ready_with_fixes`, low `ready`). A row that is
    not-assessed or error makes the area `not_assessed` with that row's reason
    unless a finding already sets a worse verdict: a fact nobody could read is
    never `ready`, so a Low finding never overrides it (the findings still list).
    Last, a `ready` or `ready_with_fixes` verdict with more than half of the
    `planned` methods in `skipped`, or with every `primary` method in `skipped`,
    becomes `not_assessed` with the count or the primary methods in its reason
    (`status.settle_verdict`); `not_ready` is never downgraded."""
    items = list(rows)
    ranked = sorted(severities, key=list(SEVERITY_VERDICT).index)
    if all(r.status == NOT_APPLICABLE for r in items):
        reasons = sorted({r.reason or "" for r in items} - {""})
        return {
            "applies": False,
            "verdict": "not_assessed",
            "not_assessed_reason": "Not applicable: " + "; ".join(reasons),
        }
    if not ranked and any(r.status == FAIL for r in items):
        raise ValueError("a failed check has no finding")
    gaps = [r for r in items if r.status in (NOT_ASSESSED, ERROR)]
    verdict = SEVERITY_VERDICT[ranked[0]] if ranked else "ready"
    reason = None
    if verdict == "ready" and gaps:
        verdict, reason = "not_assessed", gaps[0].reason
    verdict, reason = _status.settle_verdict(verdict, reason, planned, skipped, primary)
    return {"applies": True, "verdict": verdict, "not_assessed_reason": reason}


def run(
    candidates: list[Candidate],
    reads: Mapping[tuple[str, int], Mapping[str, Any]] | None = None,
    cap: int = FALLBACK_CAP,
    judged: Any = None,
    depth: str = "standard",
    update_path: Any = None,
) -> dict[str, Any]:
    plan = plan_sources(candidates, cap, depth)
    results = source_results(plan, reads)
    rows = [
        external_facts_check(plan, results, has_values=bool(candidates)),
        uncited_check(candidates),
        update_path_check(candidates, update_path),
    ]
    return {
        "run_state": run_state(rows),
        "depth": depth,
        "keys": sorted(k for r in rows for k in r.finding_keys()),
        "checks": [r.as_dict() for r in rows],
        "plan": plan.as_dict(),
        "external_facts": results,
        "coverage": area_coverage([*judged_rows(judged), *rows]),
    }


def reads_from(raw: Any) -> dict[tuple[str, int], Mapping[str, Any]]:
    """The reads file: a list of entries holding `source_url`, `effective_year`
    and the read (see source_result)."""
    out: dict[tuple[str, int], Mapping[str, Any]] = {}
    for entry in raw or []:
        out[(normalize_url(entry["source_url"]), int(entry["effective_year"]))] = entry
    return out


def _load_json(path: str) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("--candidates", help="JSON list of collected program values")
    parser.add_argument("--reads", help="JSON list of source reads")
    parser.add_argument(
        "--judged",
        help="JSON list of the model-judged checks' check_id, status, reason",
    )
    parser.add_argument("--cap", type=int, default=FALLBACK_CAP)
    parser.add_argument(
        "--depth",
        choices=DEPTHS,
        default="standard",
        help=f"quick checks every marked value and at most {QUICK_EXTRA} more",
    )
    parser.add_argument(
        "--update-path",
        help="JSON object {kind, path, line}: how the program values stay current",
    )
    parser.add_argument(
        "--validate-facts", help="JSON list of result records to check (AC-11-3)"
    )
    args = parser.parse_args(argv)
    try:
        if args.validate_facts:
            problems = {
                str(rec.get("source_url")): validate_result(rec)
                for rec in _load_json(args.validate_facts)
            }
            print(
                json.dumps(
                    {"valid": not any(problems.values()), "problems": problems},
                    indent=2,
                )
            )
            return 0
        if not args.candidates:
            parser.error("--candidates or --validate-facts is required")
        candidates = [Candidate.from_dict(c) for c in _load_json(args.candidates)]
        reads = reads_from(_load_json(args.reads)) if args.reads else None
        judged = _load_json(args.judged) if args.judged else None
        update_path = _load_json(args.update_path) if args.update_path else None
        output = run(candidates, reads, args.cap, judged, args.depth, update_path)
        print(json.dumps(output, indent=2))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as err:
        # Unreadable input is an error, never a pass.
        rows = [
            CheckResult(c, ERROR, f"{type(err).__name__}: {err}", partial=True)
            for c in CHECK_IDS
        ]
        print(
            json.dumps(
                {
                    "run_state": run_state(rows),
                    "depth": args.depth,
                    "keys": [],
                    "checks": [r.as_dict() for r in rows],
                    "plan": None,
                    "external_facts": [],
                    "coverage": area_coverage([*judged_rows(None), *rows]),
                },
                indent=2,
            )
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
