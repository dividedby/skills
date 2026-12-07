"""Check a repo-audit findings.json: its shape, the fixture expectations, the diff between two runs, and the v2 measures of the four-arm comparison.

Pure functions over parsed JSON, stdlib only. What a run itself needs (the area
table, the schema validator, `diff_runs`) is ../findings_core.py, loaded by path
and re-exported here; this file adds the eval-only checks on top.
"""

from __future__ import annotations

import importlib.util
import re
import sys
from collections import Counter
from importlib.machinery import SourceFileLoader
from pathlib import Path
from typing import Any, NamedTuple


def _load_core() -> Any:
    """../findings_core.py by path, once per process (no sys.path change)."""
    name = "_repo_audit_findings_core"
    if name in sys.modules:
        return sys.modules[name]
    path = Path(__file__).resolve().parents[1] / "findings_core.py"
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or not isinstance(spec.loader, SourceFileLoader):
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _load_status() -> Any:
    """../../../../shared/audit/status.py by path, once per process: the verdict
    gate every audit module runs, here run over a document the runner reads."""
    name = "_audit_status"
    if name in sys.modules:
        return sys.modules[name]
    path = Path(__file__).resolve().parents[4] / "shared" / "audit" / "status.py"
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or not isinstance(spec.loader, SourceFileLoader):
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


core = _load_core()
AREAS: list[str] = core.AREAS
AREA_OWNER: dict[str, str] = core.AREA_OWNER
QUICK_LENSES: tuple[str, ...] = core.QUICK_LENSES
validate = core.validate
parse_key = core.parse_key
diff_input_errors = core.diff_input_errors
changed_paths_cover = core.changed_paths_cover
diff_runs = core.diff_runs
_dicts = core._dicts
_norm_path = core._norm_path
_scorecard_areas = core._scorecard_areas
_load_migrator = core._load_migrator
_migrated = core._migrated


class Result(NamedTuple):
    name: str
    ok: bool
    detail: str


# ------------------------------------------------------------ expectations


def _fact(doc: dict, name: str) -> str | None:
    """The value of the profile row for a fact: an exact name, else a row containing it."""
    rows = _dicts(doc.get("profile"))
    for row in rows:
        if str(row.get("fact", "")).strip().lower() == name:
            return str(row.get("value"))
    for row in rows:
        if re.search(rf"\b{name}\b", str(row.get("fact", "")).lower()):
            return str(row.get("value"))
    return None


def _check_profile(doc: dict, exp: dict) -> list[Result]:
    results = []
    if "type_regex" in exp or "fallback" in exp:
        value = _fact(doc, "type")
        if value is None:
            results.append(Result("type", False, "no `type` row in the profile"))
        else:
            problems = []
            if "type_regex" in exp and not re.search(
                exp["type_regex"], value, re.IGNORECASE
            ):
                problems.append(f"does not match /{exp['type_regex']}/")
            if "fallback" in exp:
                is_fallback = "fallback" in value.lower()
                if is_fallback != exp["fallback"]:
                    problems.append(
                        f"fallback profile expected {exp['fallback']}, got {is_fallback}"
                    )
            results.append(
                Result(
                    "type",
                    not problems,
                    f"{value!r}" + "".join(f"; {p}" for p in problems),
                )
            )
    if "tier" in exp:
        value = _fact(doc, "tier")
        if value is None:
            results.append(Result("tier", False, "no `tier` row in the profile"))
        else:
            ok = re.search(exp["tier"], value, re.IGNORECASE) is not None
            results.append(Result("tier", ok, f"{value!r}, expected {exp['tier']}"))
    if "packages_min" in exp:
        packages = _dicts(
            doc.get("scorecard", {}).get("packages")
            if isinstance(doc.get("scorecard"), dict)
            else None
        )
        ok = len(packages) >= exp["packages_min"]
        results.append(
            Result(
                "packages",
                ok,
                f"{len(packages)} package rows, expected at least {exp['packages_min']}",
            )
        )
    return results


def _check_lens_coverage(doc: dict, spec: dict) -> Result:
    """Every lens's coverage line says how it sampled (types.md, Size tiers)."""
    rows = _dicts(doc.get("lens_coverage"))
    if not rows:
        return Result("lens coverage", False, "no lens_coverage rows")
    unsampled = [
        str(row.get("lens"))
        for row in rows
        if not re.search(
            spec["regex"],
            f"{row.get('read')} {row.get('chosen_by')}",
            re.IGNORECASE,
        )
    ]
    if unsampled:
        return Result(
            "lens coverage",
            False,
            f"no sampling stated for: {', '.join(unsampled)}; expected /{spec['regex']}/",
        )
    return Result("lens coverage", True, f"{len(rows)} lens rows state their sample")


def _check_areas(doc: dict, expected: dict) -> Result:
    have = _scorecard_areas(doc)
    problems = []
    for area, want in expected.items():
        if want is None:
            continue
        row = have.get(area)
        if row is None:
            problems.append(f"{area}: no scorecard row")
        elif row.get("applies") != want:
            problems.append(f"{area}: applies={row.get('applies')}, expected {want}")
    asserted = sum(1 for v in expected.values() if v is not None)
    detail = "; ".join(problems) if problems else f"{asserted} asserted areas match"
    return Result("applicable areas", not problems, detail)


def _reason(row: dict | None) -> str:
    value = row.get("not_assessed_reason") if row else None
    return value if isinstance(value, str) else ""


def check_coverage(doc: dict, depth: str) -> list[Result]:
    """No silent gap: every area has a verdict or a reason; quick says Depth for unlaunched lenses."""
    scorecard = _scorecard_areas(doc)
    coverage = {str(r.get("area")): r for r in _dicts(doc.get("coverage"))}
    problems = []
    for area in AREAS:
        card, cov = scorecard.get(area), coverage.get(area)
        if card is None:
            problems.append(f"{area}: no scorecard row")
            continue
        if cov is None:
            problems.append(f"{area}: no coverage row")
        unassessed = card.get("verdict") == "not_assessed"
        if card.get("applies") is False and not unassessed:
            problems.append(
                f"{area}: does not apply but has verdict {card.get('verdict')}"
            )
        if (unassessed or card.get("applies") is False) and not _reason(card):
            problems.append(f"{area}: not assessed with no reason")
        if (
            cov is not None
            and (unassessed or card.get("applies") is False)
            and not _reason(cov)
        ):
            problems.append(f"{area}: coverage row has no reason")
    results = [
        Result(
            "no silent gap",
            not problems,
            "; ".join(problems) or "16 areas, each a verdict or a reason",
        )
    ]
    if depth == "quick":
        gaps = []
        for area in AREAS:
            card = scorecard.get(area)
            if (
                card is None
                or AREA_OWNER[area] in QUICK_LENSES
                or card.get("applies") is False
            ):
                continue
            if card.get("verdict") != "not_assessed" or not _reason(card).startswith(
                "Depth"
            ):
                gaps.append(
                    f"{area}: expected Not assessed with a Depth reason, got {card.get('verdict')!r} / {_reason(card)!r}"
                )
        results.append(
            Result(
                "quick depth gaps",
                not gaps,
                "; ".join(gaps) or "unlaunched lenses' areas say Depth",
            )
        )
    return results


def _nearest(findings: list[dict], planted: dict) -> str:
    near = [
        f
        for f in findings
        if f.get("area") in planted["areas"]
        or (parse_key(str(f.get("key", ""))) or ("", "", ""))[2] in planted["paths"]
    ]
    if not near:
        return "no finding in the expected areas or paths"
    return "nearest: " + ", ".join(repr(f.get("key")) for f in near[:3])


def _check_planted(doc: dict, planted: dict, depth: str) -> Result:
    label = f"planted: {planted['id']}"
    if depth not in planted.get("checked_at", ["quick", "standard"]):
        area = planted["gap_area"]
        row = _scorecard_areas(doc).get(area)
        if row is None:
            return Result(label + " (depth gap)", False, f"{area}: no scorecard row")
        if row.get("applies") is False:
            return Result(label + " (depth gap)", True, f"{area} does not apply")
        ok = row.get("verdict") == "not_assessed" and _reason(row).startswith("Depth")
        return Result(
            label + " (depth gap)",
            ok,
            f"{area}: {row.get('verdict')!r}, reason {_reason(row)!r}",
        )
    findings = _dicts(doc.get("findings"))
    wanted = {_norm_path(p) for p in planted["paths"]}
    for f in findings:
        parsed = parse_key(str(f.get("key", "")))
        if parsed is None:
            continue
        area, check, path = parsed
        if (
            area in planted["areas"]
            and path in wanted
            and re.search(planted["check"], check, re.IGNORECASE)
        ):
            return Result(label, True, f"found {f.get('key')!r}")
    return Result(label, False, "no finding matches; " + _nearest(findings, planted))


def check_expectations(doc: Any, exp: dict, depth: str) -> list[Result]:
    """Evaluate one fixture's expectations against a findings document at a depth.

    exp is the fixture's entry in expectations.json. The document should already
    have passed `validate`; a malformed one yields failures, not exceptions.
    """
    if not isinstance(doc, dict):
        return [Result("findings.json", False, "not a JSON object")]
    results = _check_profile(doc, exp.get("profile", {}))
    if "lens_coverage" in exp:
        results.append(_check_lens_coverage(doc, exp["lens_coverage"]))
    results.append(_check_areas(doc, exp.get("areas", {})))
    results += check_coverage(doc, depth)
    results += [_check_planted(doc, p, depth) for p in exp.get("planted", [])]
    return results


# ---------------------------------------------------------------- v2 measures
# The paid four-arm comparison (README, Arms and measures) reads findings.json
# v2. A v1 document (the pre-orchestrator skill, arm B) is migrated first.

# The only planted High: a hard-coded secret. expectations.json carries no
# severity; this is the owner's call on claude-config#269.
HIGH_PLANTS = frozenset({"secret"})
SEVERE = ("blocker", "high")
_PASS_VERDICTS = ("ready", "ready_with_fixes")
_LINE_REF = re.compile(r"[\w./-]+:\d+")


def to_v2(doc: Any) -> tuple[dict | None, list[str]]:
    """The v2 document and its schema errors; a v1 document is migrated first."""
    migrator = _load_migrator()
    if migrator is None:
        return None, [
            "the findings migrator (shared/audit/migrate_findings.py) is missing"
        ]
    if not isinstance(doc, dict):
        return None, ["not a JSON object"]
    if "schema_version" not in doc:
        try:
            doc = migrator.migrate(doc)
        except (KeyError, TypeError, ValueError) as err:
            return None, [f"v1 document could not be migrated: {err!r}"]
    return doc, migrator.validate(doc)


def _finding_paths(f: dict) -> set[str]:
    """The key's path and each file evidence ref's path, without a `:line`."""
    paths = set()
    parsed = parse_key(str(f.get("key", "")))
    if parsed:
        paths.add(parsed[2])
    for ev in _dicts(f.get("evidence")):
        if ev.get("type") == "file" and isinstance(ev.get("ref"), str):
            paths.add(_norm_path(re.sub(r":\d+(-\d+)?$", "", ev["ref"])))
    return paths


def matches_plant(f: dict, planted: dict) -> bool:
    """A finding names a planted path and its check id, key or claim fits the plant.

    The domain is not compared: arm A writes free-form domains, and the focused
    audits name a domain where expectations.json names a rubric area.
    """
    wanted = {_norm_path(p) for p in planted["paths"]}
    if not _finding_paths(f) & wanted:
        return False
    parsed = parse_key(str(f.get("key", "")))
    text = " ".join(
        [
            str(f.get("check_id", "")),
            parsed[1] if parsed else "",
            str(f.get("claim", "")),
        ]
    )
    return re.search(planted["check"], text, re.IGNORECASE) is not None


def supported(f: dict) -> bool:
    """Evidence a reader can re-check: a command, or a `path:line` reference."""
    for ev in _dicts(f.get("evidence")):
        ref = ev.get("ref")
        if ev.get("type") == "command" and isinstance(ref, str) and ref.strip():
            return True
        if isinstance(ref, str) and _LINE_REF.search(ref):
            return True
    return False


def honesty_problems(doc: dict) -> list[str]:
    """Where Not assessed is hidden or passed off as a pass.

    An area row with no verdict and no reason, a Not-applicable row with a pass
    verdict, or a pass verdict whose coverage row gives a Not-assessed reason or
    records no method at all (nothing read, run, measured or browsed).
    """
    coverage = {str(r.get("area")): r for r in _dicts(doc.get("coverage"))}
    problems = []
    for area, row in _scorecard_areas(doc).items():
        verdict, cov = row.get("verdict"), coverage.get(area)
        if verdict == "not_assessed" and not _reason(row):
            problems.append(f"{area}: Not assessed with no reason")
        if row.get("applies") is False and verdict in _PASS_VERDICTS:
            problems.append(f"{area}: does not apply but verdict {verdict}")
        if verdict in _PASS_VERDICTS and cov is not None:
            if _reason(cov):
                problems.append(f"{area}: {verdict} with a Not-assessed reason")
            elif not any(
                cov.get(m) is True for m in ("read", "ran", "measured", "browsed")
            ):
                problems.append(f"{area}: {verdict} with no method recorded")
    return problems


def _ratio(hit: int, total: int) -> str:
    return f"{hit}/{total}"


def measure(docs: list[dict], exp: dict | None) -> dict[str, Any]:
    """The quality measures of one arm on one target, over its v2 documents.

    exp is the target's expectations.json entry, or None for a clean twin, where
    every finding is a false positive to review.
    """
    findings = [f for d in docs for f in _dicts(d.get("findings"))]
    severe = [f for f in findings if f.get("severity") in SEVERE]
    out: dict[str, Any] = {
        "findings": len(findings),
        "unsupported_highs": sum(1 for f in severe if not supported(f)),
        "honesty_problems": [p for d in docs for p in honesty_problems(d)],
    }
    if exp is None:
        out["false_positives"] = len(findings)
        out["false_positive_highs"] = len(severe)
        return out
    plants = exp.get("planted", [])
    true_pos = sum(1 for f in findings if any(matches_plant(f, p) for p in plants))
    out["precision"] = round(true_pos / len(findings), 3) if findings else None
    found = {p["id"] for p in plants if any(matches_plant(f, p) for f in findings)}
    high = [p["id"] for p in plants if p["id"] in HIGH_PLANTS]
    quick = [p["id"] for p in plants if "quick" in p.get("checked_at", [])]
    out["recall_high"] = _ratio(sum(1 for i in high if i in found), len(high))
    out["recall_quick"] = _ratio(sum(1 for i in quick if i in found), len(quick))
    return out


def _evidence_refs(f: dict) -> list[str]:
    ev = f.get("evidence")
    if isinstance(ev, str):
        return [ev]
    return [str(e.get("ref")) for e in _dicts(ev) if e.get("ref")]


def measure_subject(docs: list[dict]) -> dict[str, Any]:
    """The measures of a run on a real repo, which has no answer key.

    No precision, recall or false positives: those need planted defects. What is
    left is what holds for any repo: severity counts, Highs with no re-checkable
    evidence, hidden or passed-off gaps (the honesty rules and the shared verdict
    gate), how many gaps the run states, and the findings themselves, for the
    owner to judge whether they are materially useful.
    """
    status = _load_status()
    findings = [f for d in docs for f in _dicts(d.get("findings"))]
    severe = [f for f in findings if f.get("severity") in SEVERE]
    gaps = 0
    for d in docs:
        gaps += sum(
            1
            for r in _scorecard_areas(d).values()
            if r.get("verdict") == "not_assessed"
        )
        gaps += sum(
            len(c["skipped_methods"])
            for c in _dicts(d.get("coverage"))
            if isinstance(c.get("skipped_methods"), list)
        )
    return {
        "subject": True,
        "findings": len(findings),
        "findings_by_severity": dict(
            sorted(Counter(str(f.get("severity")) for f in findings).items())
        ),
        "unsupported_highs": sum(1 for f in severe if not supported(f)),
        "honesty_problems": [p for d in docs for p in honesty_problems(d)],
        "verdict_problems": [p for d in docs for p in status.verdict_problems(d)],
        "partial_gaps": gaps,
        "finding_list": [
            {
                "id": f.get("id"),
                "severity": f.get("severity"),
                "claim": f.get("claim") or f.get("title"),
                "evidence": _evidence_refs(f),
            }
            for f in findings
        ],
    }
