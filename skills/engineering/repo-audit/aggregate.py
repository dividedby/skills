"""Aggregator for repo-audit: per-domain results in, one run record out.

Standard library only, with no network and no subprocess. Every function is
pure; only the `write` command line (`main`) reads and writes files. It is
self-contained because the skill folder is installed by copy, so it cannot
import the checkout's `shared/audit/`; the status values it needs are defined
here and the test asserts they match `shared/audit/status.py`. The domain list
comes from `selector_parser.py`, the one place the selector set lives.

What it decides
- Only the selected domains are reported. An unselected domain is not assessed
  and not counted against completeness.
- A selected domain with no usable module (outcome "unavailable", or no result
  at all) yields one `not-assessed` row with the reason "module unavailable".
  The aggregator never invents a verdict for it and never drops it.
- A domain that timed out keeps every finding it already reported. Each check
  or area it had not reported (`unreported`) is a `not-assessed` row with the
  reason "timeout"; with none listed, one domain-level row says so.
- The run is `complete` only when every selected domain completed; any
  unavailable or timed-out domain makes it `partial`.
- Duplicates (see `merge_duplicates`) across domains become one finding.
- Independent verification (see `require_verified`): the combined output is
  refused when a Blocker or High finding (severity after the merge), or a
  finding the plan's "Now" column rests on, has no verify record. The record
  comes from the verify stage, keyed by finding id; a module's own
  `verification` field never counts.
- The `write` command's verdict gate is strict (`require_planned`): a pass
  verdict needs the coverage row's `planned_methods` and `primary_methods`, no
  more than half of the planned methods skipped and not every primary method
  skipped. Coverage rows are the workers' own and are carried through whole, so
  `primary_methods` reaches the combined document as the module printed it.

Merge rule (stages/4-verify.md, "Merge duplicates"): two findings from
different domains are duplicates when they cite the same evidence, meaning the
same set of (type, ref) items and at least one item. A partial overlap is not a
duplicate, nor is a finding with no evidence. Same-domain findings are never
merged here: the group's keeper is its first finding in the domain that owns
its area (`owners`, area -> domain, area read from the key
`<area>:<check>:<path>`), else its first finding in input order, which is
selection order. Each other domain in the group folds at most one finding into
the keeper, its first in input order; every other finding of that domain, and
every other finding of the keeper's domain, stays separate and unchanged. Folded
findings' domains go into `also_reported_by`, and the highest severity among
the keeper and the folded findings is kept. No finding is dropped unless a
`Merge` records it. Which findings share "the same root cause" beyond
identical evidence (a fix that resolves both, at different lines) is a
judgement the verify stage makes; this module does not guess at it.

Lens names for the page (see `lens_reporters`): the aggregate's
`also_reported_by` holds domain names, but findings v2 and the page accept only
lens names. A folded finding's domain becomes the lens of the area it reported;
any other domain name the lens of that domain's first-listed area; a name that
is already a lens stays. The kept finding's own lens and repeats are dropped,
and a name that maps to no lens is refused rather than passed through.

The combined findings.json (see `combined_document`, run as `python3
aggregate.py write <input> -o <findings.json>`): the run's one `findings.json`
is built here and nowhere else, as findings schema v2. It sets `schema_version`
2 and gives every finding the run's `run_id`, `skill_commit` and
`subject_commit`, its rubric area as `domain` (its `area` when given, since a
reused key can keep an older area segment, else the key's first segment), and
`rule_source` as one flat `{source, revision}` object. It fills the v2 fields a
main-session finding lacks with "unknown", never a guessed value. It refuses a
v1 finding, a nested or unrecognised `rule_source`, a section it does not own
and any document that fails the v2 schema, and then writes nothing (#850).
"""

from __future__ import annotations

import argparse
import copy
import importlib.util
import json
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from importlib.machinery import SourceFileLoader
from pathlib import Path
from typing import Any

try:
    from selector_parser import DOMAINS
except ModuleNotFoundError:
    # `python3 -I aggregate.py write` leaves the script's folder off sys.path.
    _spec = importlib.util.spec_from_file_location(
        "selector_parser", Path(__file__).resolve().parent / "selector_parser.py"
    )
    assert _spec is not None and isinstance(_spec.loader, SourceFileLoader)
    _selector = importlib.util.module_from_spec(_spec)
    sys.modules["selector_parser"] = _selector
    _spec.loader.exec_module(_selector)
    DOMAINS = _selector.DOMAINS

# Mirrors shared/audit/status.py; aggregate.test.py fails if they drift.
NOT_ASSESSED = "not-assessed"
COMPLETE = "complete"
PARTIAL = "partial"

# Outcome of one domain's run, as reported to the aggregator.
OUTCOME_COMPLETE = "complete"
OUTCOME_TIMEOUT = "timeout"
OUTCOME_UNAVAILABLE = "unavailable"
OUTCOMES: tuple[str, ...] = (OUTCOME_COMPLETE, OUTCOME_TIMEOUT, OUTCOME_UNAVAILABLE)

REASON_UNAVAILABLE = "module unavailable"
REASON_TIMEOUT = "timeout"

# Mirrors $defs/lens in shared/audit/findings.v2.schema.json; aggregate.test.py
# fails if they drift.
LENSES: tuple[str, ...] = ("code", "architecture", "product", "design", "market")

# Highest first.
SEVERITIES: tuple[str, ...] = ("blocker", "high", "med", "low")

Finding = dict[str, Any]

# Verify-stage outcomes. Only a finding that survived re-checking is verified:
# "dropped" on a finding still in the output is a contradiction and is refused.
VERIFY_CONFIRMED = "confirmed"
VERIFY_CORRECTED = "corrected"
VERIFY_DROPPED = "dropped"
VERIFY_OUTCOMES: tuple[str, ...] = (VERIFY_CONFIRMED, VERIFY_CORRECTED, VERIFY_DROPPED)
_MUST_VERIFY_SEVERITIES = ("blocker", "high")


@dataclass(frozen=True)
class DomainResult:
    """What one domain module returned.

    `findings` are v2 finding dicts. `unreported` names the checks or areas a
    timed-out domain never got to. An unavailable domain carries neither.
    """

    domain: str
    outcome: str
    findings: tuple[Finding, ...] = ()
    unreported: tuple[str, ...] = ()


@dataclass(frozen=True)
class CoverageRow:
    domain: str
    area: str | None  # None: the whole domain
    status: str
    not_assessed_reason: str


@dataclass(frozen=True)
class Merge:
    kept: str  # id of the kept finding
    merged: tuple[str, ...]  # ids folded into it
    domains: tuple[str, ...]  # the kept finding's also_reported_by after this merge
    folded: tuple[
        tuple[str, str], ...
    ] = ()  # (domain, area) of each merged id, in order


@dataclass(frozen=True)
class Aggregate:
    run_state: str
    findings: list[Finding]
    coverage: list[CoverageRow]
    merges: list[Merge] = field(default_factory=list)


@dataclass(frozen=True)
class VerifyRecord:
    """The verify stage's re-check of one finding.

    `source` is what was re-read or re-run (a `file:line`, a command); it must
    be non-empty or the record does not count.
    """

    finding_id: str
    source: str
    outcome: str


def _evidence(finding: Finding) -> frozenset[tuple[str, str]]:
    return frozenset(
        (str(item.get("type")), str(item.get("ref")))
        for item in finding.get("evidence", [])
    )


def _area(finding: Finding) -> str:
    return str(finding.get("key", "")).split(":", 1)[0]


def _severity_rank(severity: str) -> int:
    return SEVERITIES.index(severity) if severity in SEVERITIES else len(SEVERITIES)


def merge_duplicates(
    findings: Sequence[Finding], owners: Mapping[str, str] | None = None
) -> tuple[list[Finding], list[Merge]]:
    """Fold cross-domain findings with identical evidence into one.

    Returns the findings in first-seen order (a merged group sits where its
    kept finding was first seen) and one `Merge` per group. Inputs are copied.
    """
    owners = owners or {}
    groups: dict[frozenset[tuple[str, str]], list[int]] = {}
    for i, finding in enumerate(findings):
        evidence = _evidence(finding)
        if evidence:
            groups.setdefault(evidence, []).append(i)

    folded: dict[int, int] = {}  # index of a finding folded away -> its group head
    out: dict[int, Finding] = {i: copy.deepcopy(f) for i, f in enumerate(findings)}
    merges: list[Merge] = []
    for indexes in groups.values():
        if len({findings[i].get("domain") for i in indexes}) < 2:
            continue
        keeper = next(
            (
                i
                for i in indexes
                if owners.get(_area(findings[i])) == findings[i].get("domain")
            ),
            indexes[0],
        )
        kept = out[keeper]
        reporters: list[str] = list(kept.get("also_reported_by", []))
        # Each other domain folds at most one finding (its first in input
        # order); every remaining finding stays separate and untouched.
        first_of: dict[Any, int] = {}
        for i in indexes:
            domain = findings[i].get("domain")
            if domain != kept.get("domain"):
                first_of.setdefault(domain, i)
        absorbed = sorted(first_of.values())
        if not absorbed:
            continue
        for i in absorbed:
            for name in [
                findings[i].get("domain"),
                *findings[i].get("also_reported_by", []),
            ]:
                if name and name != kept.get("domain") and name not in reporters:
                    reporters.append(name)
            if _severity_rank(findings[i].get("severity", "")) < _severity_rank(
                kept.get("severity", "")
            ):
                kept["severity"] = findings[i]["severity"]
            folded[i] = keeper
        kept["also_reported_by"] = reporters
        merges.append(
            Merge(
                kept=str(kept.get("id")),
                merged=tuple(str(findings[i].get("id")) for i in absorbed),
                domains=tuple(reporters),
                folded=tuple(
                    (str(findings[i].get("domain")), _area(findings[i]))
                    for i in absorbed
                ),
            )
        )
    return [f for i, f in out.items() if i not in folded], merges


def aggregate(
    selected: Iterable[str],
    results: Iterable[DomainResult],
    owners: Mapping[str, str] | None = None,
) -> Aggregate:
    """Combine the selected domains' results into one run record.

    `selected` is `Selection.domains`. A selected domain with no entry in
    `results` is treated as unavailable: it is reported, never skipped. Results
    for a domain that was not selected are ignored.
    """
    selected = tuple(selected)
    for domain in selected:
        if domain not in DOMAINS:
            raise ValueError(f"unknown domain {domain!r}; valid: {', '.join(DOMAINS)}")
    by_domain: dict[str, DomainResult] = {}
    for result in results:
        if result.outcome not in OUTCOMES:
            raise ValueError(
                f"unknown outcome {result.outcome!r} for {result.domain!r}; "
                f"valid: {', '.join(OUTCOMES)}"
            )
        if result.domain in by_domain:
            raise ValueError(f"two results for domain {result.domain!r}")
        by_domain[result.domain] = result

    findings: list[Finding] = []
    coverage: list[CoverageRow] = []
    complete = True
    for domain in selected:
        result = by_domain.get(domain) or DomainResult(domain, OUTCOME_UNAVAILABLE)
        if result.outcome == OUTCOME_UNAVAILABLE:
            if result.findings or result.unreported:
                raise ValueError(f"{domain!r} is unavailable but carries output")
            complete = False
            coverage.append(CoverageRow(domain, None, NOT_ASSESSED, REASON_UNAVAILABLE))
            continue
        for finding in result.findings:
            if finding.get("domain") != domain:
                raise ValueError(
                    f"finding {finding.get('id')!r} is in domain "
                    f"{finding.get('domain')!r}, reported by {domain!r}"
                )
        findings.extend(result.findings)
        if result.outcome == OUTCOME_TIMEOUT:
            complete = False
            for area in result.unreported or (None,):
                coverage.append(CoverageRow(domain, area, NOT_ASSESSED, REASON_TIMEOUT))

    merged, merges = merge_duplicates(findings, owners)
    return Aggregate(COMPLETE if complete else PARTIAL, merged, coverage, merges)


def lens_reporters(
    agg: Aggregate, owners: Mapping[str, str], area_lens: Mapping[str, str]
) -> list[Finding]:
    """Return copies of `agg.findings` with `also_reported_by` in lens names.

    `owners` is the roster's area -> domain map in roster order (the one given
    to `aggregate`); `area_lens` is area -> lens (`AREA_OWNER` in
    `findings_core.py`). Raises ValueError naming the finding and the
    name when a kept finding's area or a reporter maps to no lens.
    """
    first_area: dict[str, str] = {}
    for area, domain in owners.items():
        first_area.setdefault(domain, area)
    folded_by_kept = {m.kept: dict(m.folded) for m in agg.merges}

    def lens_of(fid: Any, area: str, what: str) -> str:
        lens = area_lens.get(area)
        if lens not in LENSES:
            raise ValueError(f"finding {fid!r}: {what} area {area!r} has no lens")
        return str(lens)

    out: list[Finding] = []
    for finding in agg.findings:
        fid = finding.get("id")
        own = lens_of(fid, _area(finding), "its")
        folded = folded_by_kept.get(str(fid), {})
        lenses: list[str] = []
        for name in finding.get("also_reported_by", []):
            if name in folded:
                lens = lens_of(fid, folded[name], f"folded {name!r}")
            elif name in first_area:
                lens = lens_of(fid, first_area[name], f"reporter {name!r}")
            elif name in LENSES and name not in DOMAINS:
                lens = name
            else:
                raise ValueError(
                    f"finding {fid!r}: reporter {name!r} is neither a lens nor a "
                    "domain that owns an area"
                )
            if lens != own and lens not in lenses:
                lenses.append(lens)
        page = copy.deepcopy(finding)
        page["also_reported_by"] = lenses
        out.append(page)
    return out


def require_verified(
    agg: Aggregate,
    records: Iterable[VerifyRecord],
    now_ids: Iterable[str] = (),
) -> None:
    """Refuse the combined output unless the findings that matter are verified.

    Required: every finding in `agg.findings` whose severity (after the merge)
    is blocker or high, and every id in `now_ids` (the findings the plan's
    "Now" column rests on). A required id counts as verified only with a
    `confirmed` or `corrected` record that has a non-empty `source`. A `now_id`
    that names no finding in the output is refused too, as is a `dropped`
    record for any finding still in the output. Raises ValueError
    naming every offending id; returns None when all hold. A finding with no
    id, a repeated id or an unknown severity is refused outright, since a
    record could not name it or its need for one could not be judged.
    """
    verified: set[str] = set()
    dropped: set[str] = set()
    for record in records:
        if record.outcome not in VERIFY_OUTCOMES:
            raise ValueError(
                f"unknown verify outcome {record.outcome!r} for "
                f"{record.finding_id!r}; valid: {', '.join(VERIFY_OUTCOMES)}"
            )
        if record.outcome == VERIFY_DROPPED:
            dropped.add(record.finding_id)
        elif record.source.strip():
            verified.add(record.finding_id)

    present: set[str] = set()
    required: set[str] = set()
    for f in agg.findings:
        fid, severity = f.get("id"), f.get("severity")
        if not isinstance(fid, str) or not fid:
            raise ValueError(f"a finding has no id; a record cannot name it: {f!r}")
        if fid in present:
            raise ValueError(f"two findings share the id {fid!r}")
        if severity not in SEVERITIES:
            raise ValueError(
                f"finding {fid!r} has severity {severity!r}; valid: {', '.join(SEVERITIES)}"
            )
        present.add(fid)
        if severity in _MUST_VERIFY_SEVERITIES:
            required.add(fid)
    now = set(now_ids)
    unknown = sorted(now - present)
    unverified = sorted((required | (now & present)) - verified)
    contradicted = sorted(dropped & present)
    problems: list[str] = []
    if unverified:
        problems.append(f"no verify record: {', '.join(unverified)}")
    if contradicted:
        problems.append(f"dropped but still in the output: {', '.join(contradicted)}")
    if unknown:
        problems.append(f"Now ids not in the output: {', '.join(unknown)}")
    if problems:
        raise ValueError("; ".join(problems))


# ------------------------------------------------------ combined findings.json

SCHEMA_VERSION = 2
UNKNOWN = "unknown"
# The document's sections besides `schema_version` and `findings`: those before
# `findings`, those after it, and the optional one, each list in page order.
SECTIONS_BEFORE: tuple[str, ...] = ("profile", "lens_coverage")
SECTIONS_AFTER: tuple[str, ...] = ("go_public", "scorecard", "coverage")
SECTIONS_REQUIRED: tuple[str, ...] = SECTIONS_BEFORE + SECTIONS_AFTER
SECTIONS_OPTIONAL: tuple[str, ...] = ("diff",)
_FINDING_REQUIRED = ("id", "key", "severity", "claim", "evidence", "fix", "effort")
# v1 page-shape field names; a finding carrying one was shaped by hand.
_V1_FIELDS = ("title",)
_FINDING_DEFAULTS: dict[str, Any] = {
    "package": None,
    "kind": UNKNOWN,
    "lifecycle": UNKNOWN,
    "confidence": UNKNOWN,
    "proof": {"type": UNKNOWN, "detail": None},
    "verification": UNKNOWN,
    "also_reported_by": [],
    "limitations": [],
}


def _rule_source(fid: Any, value: Any) -> dict[str, Any]:
    if value is None or isinstance(value, str):
        return {"source": value, "revision": None}
    if isinstance(value, Mapping) and set(value) <= {"source", "revision"}:
        source, revision = value.get("source"), value.get("revision")
        if (source is None or isinstance(source, str)) and (
            revision is None or isinstance(revision, str)
        ):
            return {"source": source, "revision": revision}
    raise ValueError(
        f"finding {fid!r}: rule_source must be a string, null or "
        f"{{source, revision}} with string or null values, got {value!r}"
    )


def _combined_finding(f: Any, run: Mapping[str, str]) -> Finding:
    if not isinstance(f, Mapping):
        raise TypeError(f"a finding is not an object: {f!r}")
    fid = f.get("id")
    v1 = [name for name in _V1_FIELDS if name in f]
    if v1:
        raise ValueError(
            f"finding {fid!r} has the v1 field(s) {', '.join(v1)}: pass the v2 "
            "finding (claim, domain), not the page shape"
        )
    missing = [name for name in _FINDING_REQUIRED if name not in f]
    if missing:
        raise ValueError(f"finding {fid!r} lacks {', '.join(missing)}")
    out: Finding = copy.deepcopy(dict(f))
    key = str(out["key"])
    parts = key.split(":", 2)
    if len(parts) != 3 or not all(parts):
        raise ValueError(f"finding {fid!r}: malformed key {key!r}")
    area = out.pop("area", None) or parts[0]
    out.update(run)
    out["domain"] = area
    out.setdefault("check_id", parts[1])
    for name, value in _FINDING_DEFAULTS.items():
        out.setdefault(name, copy.deepcopy(value))
    evidence = out["evidence"]
    entries = [evidence] if isinstance(evidence, str) else list(evidence)
    out["evidence"] = [
        {"type": "text", "ref": e} if isinstance(e, str) else e for e in entries
    ]
    out["rule_source"] = _rule_source(fid, out.get("rule_source"))
    return out


def combined_document(
    findings: Iterable[Finding],
    sections: Mapping[str, Any],
    *,
    run_id: str,
    skill_commit: str,
    subject_commit: str,
    validate: Callable[[Any], list[str]],
) -> dict[str, Any]:
    """Build the run's v2 `findings.json` from its findings and sections.

    `findings` are the v2 findings on the page: `lens_reporters()`'s output after
    the Stage 4 corrections, plus any the main session added (fleet fails
    included), each with its page `id`. `sections` holds `profile`,
    `lens_coverage`, `go_public`, `scorecard`, `coverage` and, when there is
    one, `diff`; nothing else. `validate` is the findings v2 validator
    (`validate` in `migrate_findings.py`; `main` composes the verdict gate into
    it). Inputs are copied. Raises ValueError
    naming every problem; the document is returned only when it is valid v2.
    """
    if not isinstance(run_id, str) or not run_id.strip():
        raise ValueError("run_id is empty")
    extra = sorted(set(sections) - set(SECTIONS_REQUIRED) - set(SECTIONS_OPTIONAL))
    if extra:
        raise ValueError(
            f"sections not written by hand: {', '.join(extra)}; "
            f"valid: {', '.join(SECTIONS_REQUIRED + SECTIONS_OPTIONAL)}"
        )
    missing = [name for name in SECTIONS_REQUIRED if name not in sections]
    if missing:
        raise ValueError(f"missing section(s): {', '.join(missing)}")
    run = {
        "run_id": run_id,
        "skill_commit": skill_commit,
        "subject_commit": subject_commit,
    }
    out_findings = [_combined_finding(f, run) for f in findings]
    seen: set[Any] = set()
    for f in out_findings:
        if f["id"] in seen:
            raise ValueError(f"two findings share the id {f['id']!r}")
        seen.add(f["id"])
    doc: dict[str, Any] = {"schema_version": SCHEMA_VERSION}
    for name in SECTIONS_BEFORE:
        doc[name] = copy.deepcopy(sections[name])
    doc["findings"] = out_findings
    for name in SECTIONS_AFTER + SECTIONS_OPTIONAL:
        if name in sections:
            doc[name] = copy.deepcopy(sections[name])
    errors = validate(doc)
    if errors:
        raise ValueError("not findings v2: " + "; ".join(errors))
    return doc


def _shared_candidates(name: str) -> list[Path]:
    """The skill's own `shared/` bundle, then the checkout's `shared/audit/`."""
    here = Path(__file__).resolve()
    return [
        here.parent / "shared" / name,
        here.parents[3] / "shared" / "audit" / name,
    ]


def _load_shared(name: str, attr: str) -> Callable[..., list[str]] | None:
    """`attr` from the shared helper file `name`, or None when no copy exists."""
    for path in _shared_candidates(name):
        if not path.is_file():
            continue
        mod_name = f"_agg_{path.stem}"
        spec = importlib.util.spec_from_file_location(mod_name, path)
        if spec is None or not isinstance(spec.loader, SourceFileLoader):
            continue
        module = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = module  # status.py's dataclasses look themselves up
        spec.loader.exec_module(module)
        return getattr(module, attr)
    return None


# A skill folder copied before the modules wrote `planned_methods` keeps the old
# playbook, so its rows reach the strict gate without the field.
REINSTALL_HINT = (
    "planned_methods missing: an audit skill installed before this version of "
    "repo-audit writes coverage rows without it. Update the dividedby-skills "
    "plugin, or reinstall repo-audit and every audit skill you use together "
    "(test-audit and research-audit are modules, installed only by the plugin), "
    "then re-run the module; do not add the field by hand"
)


PRIMARY_REINSTALL_HINT = (
    "primary_methods missing: an audit skill installed before this version of "
    "repo-audit writes coverage rows without it. Update the dividedby-skills "
    "plugin, or reinstall repo-audit and every audit skill you use together "
    "(test-audit and research-audit are modules, installed only by the plugin), "
    "then re-run the module; do not add the field by hand"
)


def _load_validator() -> Callable[[Any], list[str]] | None:
    """Schema validity, then the strict verdict gate: one callable listing every problem.

    The gate runs with `require_planned`: every area with a pass verdict must
    carry its `planned_methods` and `primary_methods`, and a document that lists a
    Med or higher finding may not be overall Ready. Combined coverage rows are the workers' own, so the
    flag is all this step adds.
    """
    schema = _load_shared("migrate_findings.py", "validate")
    verdicts = _load_shared("status.py", "verdict_problems")
    if schema is None or verdicts is None:
        return None

    def validate(doc: Any) -> list[str]:
        gate = verdicts(doc, require_planned=True)
        out = [*schema(doc), *(f"verdict gate: {p}" for p in gate)]
        if any(p.endswith("with no planned_methods") for p in gate):
            out.append(f"verdict gate: {REINSTALL_HINT}")
        if any(p.endswith("with no primary_methods") for p in gate):
            out.append(f"verdict gate: {PRIMARY_REINSTALL_HINT}")
        return out

    return validate


def main(argv: list[str] | None = None) -> int:
    """`write INPUT -o FINDINGS`: exit 0 written, 1 refused, 2 unreadable input.

    INPUT is one JSON object: `run_id`, `skill_commit`, `subject_commit`,
    `findings` and `sections`, as `combined_document` takes them. Nothing is
    written unless the document is valid v2 and `status.verdict_problems`, run
    with `require_planned`, finds no verdict that claims more than its coverage
    shows.
    """
    ap = argparse.ArgumentParser(
        description="Write repo-audit's combined findings.json (v2)."
    )
    sub = ap.add_subparsers(dest="command", required=True)
    write = sub.add_parser("write", help="build and validate findings.json")
    write.add_argument("input", type=Path)
    write.add_argument("-o", "--output", type=Path, required=True)
    args = ap.parse_args(argv)
    try:
        data = json.loads(args.input.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        print(f"aggregate: cannot read {args.input.name}: {exc}", file=sys.stderr)
        return 2
    validate = _load_validator()
    if validate is None:
        print(
            "aggregate: migrate_findings.py or status.py not found; nothing written",
            file=sys.stderr,
        )
        return 2
    if not isinstance(data, dict):
        print(f"aggregate: {args.input.name} is not a JSON object", file=sys.stderr)
        return 1
    try:
        doc = combined_document(
            data.get("findings", []),
            data.get("sections", {}),
            run_id=data.get("run_id", ""),
            skill_commit=data.get("skill_commit", UNKNOWN),
            subject_commit=data.get("subject_commit", UNKNOWN),
            validate=validate,
        )
    except (ValueError, TypeError) as exc:
        print(f"aggregate: {exc}; nothing written", file=sys.stderr)
        return 1
    args.output.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    print(f"aggregate: wrote {args.output.name} ({len(doc['findings'])} findings)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
