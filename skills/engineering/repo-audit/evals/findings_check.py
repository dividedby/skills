"""Check a repo-audit findings.json: its shape, the fixture expectations, the diff between two runs, and the v2 measures of the four-arm comparison.

Pure functions over parsed JSON, stdlib only. The schema validator implements
just the keywords findings.schema.json uses; v2 documents are checked by the
shared migrator's validator.
"""

from __future__ import annotations

import importlib.util
import re
from collections.abc import Iterable
from importlib.machinery import SourceFileLoader
from pathlib import Path
from typing import Any, NamedTuple

AREAS = [
    "code-quality",
    "architecture",
    "tech-stack",
    "tests",
    "security",
    "privacy",
    "data-integrity",
    "performance",
    "accessibility",
    "content-branding",
    "usability",
    "feature-completeness",
    "repo-hygiene",
    "ops-release",
    "external-facts",
    "agent-readiness",
]

# The lens that owns each area (rubric.md, Areas table).
AREA_OWNER = {
    "code-quality": "code",
    "architecture": "architecture",
    "tech-stack": "architecture",
    "tests": "code",
    "security": "architecture",
    "privacy": "architecture",
    "data-integrity": "architecture",
    "performance": "code",
    "accessibility": "design",
    "content-branding": "design",
    "usability": "design",
    "feature-completeness": "product",
    "repo-hygiene": "product",
    "ops-release": "product",
    "external-facts": "architecture",
    "agent-readiness": "product",
}

QUICK_LENSES = ("code", "architecture")


class Result(NamedTuple):
    name: str
    ok: bool
    detail: str


# ------------------------------------------------------------------ schema


def _type_ok(value: Any, name: str) -> bool:
    if name == "object":
        return isinstance(value, dict)
    if name == "array":
        return isinstance(value, list)
    if name == "string":
        return isinstance(value, str)
    if name == "boolean":
        return isinstance(value, bool)
    if name == "null":
        return value is None
    if name == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if name == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return False


def _resolve(ref: str, root: dict) -> dict:
    if not ref.startswith("#/"):
        raise ValueError(f"unsupported $ref: {ref}")
    node: Any = root
    for part in ref[2:].split("/"):
        node = node[part]
    return node


def _walk(value: Any, schema: dict, path: str, root: dict, errors: list[str]) -> None:
    if "$ref" in schema:
        _walk(value, _resolve(schema["$ref"], root), path, root, errors)
        return
    if "type" in schema:
        names = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
        if not any(_type_ok(value, n) for n in names):
            errors.append(
                f"{path}: expected {'|'.join(names)}, got {type(value).__name__}"
            )
            return
    if "enum" in schema and value not in schema["enum"]:
        errors.append(f"{path}: {value!r} is not one of {schema['enum']}")
    if (
        "pattern" in schema
        and isinstance(value, str)
        and not re.search(schema["pattern"], value)
    ):
        errors.append(f"{path}: {value!r} does not match {schema['pattern']}")
    if isinstance(value, dict):
        for name in schema.get("required", []):
            if name not in value:
                errors.append(f"{path}: missing required {name!r}")
        props = schema.get("properties", {})
        for name, sub in props.items():
            if name in value:
                _walk(value[name], sub, f"{path}.{name}", root, errors)
        if schema.get("additionalProperties") is False:
            for name in value:
                if name not in props:
                    errors.append(f"{path}: unexpected property {name!r}")
    if isinstance(value, list) and "items" in schema:
        for i, item in enumerate(value):
            _walk(item, schema["items"], f"{path}[{i}]", root, errors)


def validate(doc: Any, schema: dict) -> list[str]:
    """Return the schema violations of doc, empty when it is valid."""
    errors: list[str] = []
    _walk(doc, schema, "$", schema, errors)
    return errors


# -------------------------------------------------------------------- keys


def parse_key(key: str) -> tuple[str, str, str] | None:
    """Split `<area>:<check>:<path>` on its first two colons; None if malformed."""
    parts = key.split(":", 2)
    if len(parts) != 3 or not all(parts):
        return None
    area, check, path = parts
    while path.startswith("./"):
        path = path[2:]
    return area, check, path


def _norm_path(path: str) -> str:
    while path.startswith("./"):
        path = path[2:]
    return path


# ------------------------------------------------------------ expectations


def _dicts(value: Any) -> list[dict]:
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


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


def _scorecard_areas(doc: dict) -> dict[str, dict]:
    card = doc.get("scorecard")
    rows = _dicts(card.get("areas")) if isinstance(card, dict) else []
    return {str(r.get("area")): r for r in rows}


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


# -------------------------------------------------------------------- diff


def _keys(doc: dict) -> list[str]:
    seen: list[str] = []
    for f in _dicts(doc.get("findings")):
        key = f.get("key")
        if isinstance(key, str) and key not in seen:
            seen.append(key)
    return seen


def _migrator_candidates() -> list[Path]:
    """The two places the findings migrator may be, and nowhere else.

    The skill's own `shared/` bundle, then the checkout's `shared/audit/` (the
    fixed depth evals -> repo-audit -> engineering -> skills -> root from this file;
    `resolve()` follows an installed symlink back into the checkout). The skill
    folder is bundled (#839), so a copy-installed skill finds the first.
    """
    here = Path(__file__).resolve()
    return [
        here.parents[1] / "shared" / "migrate_findings.py",
        here.parents[4] / "shared" / "audit" / "migrate_findings.py",
    ]


def _load_migrator() -> Any | None:
    """The migrator module loaded by path (no sys.path change), or None when none loads."""
    for path in _migrator_candidates():
        if not path.is_file():
            continue
        spec = importlib.util.spec_from_file_location("_audit_migrate_findings", path)
        if spec is None or not isinstance(spec.loader, SourceFileLoader):
            continue
        module = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(module)
        except (ImportError, OSError, SyntaxError):
            continue
        return module
    return None


def _migrated(doc: dict) -> dict | None:
    """A v1 document (no `schema_version`) as v2, or None if it is not v1 or cannot be converted."""
    if "schema_version" in doc:
        return None
    migrator = _load_migrator()
    if migrator is None:
        return None
    try:
        return migrator.migrate(doc)
    except (KeyError, TypeError, ValueError):
        return None


def diff_input_errors(doc: Any) -> list[str]:
    """Why a previous findings.json cannot be diffed, empty when it can.

    Checks only what the diff reads, not the full schema: a baseline from an older
    schema (no `go_public`, retired lens names) still diffs. `area` and `severity`
    are optional; a string when present. A v1 document (no `schema_version`) and a
    `schema_version` 2 one both pass; any other version is refused.
    """
    if not isinstance(doc, dict):
        return ["not a JSON object"]
    findings = doc.get("findings")
    if not isinstance(findings, list):
        return ["`findings` is not a list"]
    errors: list[str] = []
    for i, f in enumerate(findings):
        if not isinstance(f, dict):
            errors.append(f"findings[{i}]: not an object")
            continue
        key = f.get("key")
        if not isinstance(key, str):
            errors.append(f"findings[{i}]: `key` is not a string")
        elif parse_key(key) is None:
            errors.append(f"findings[{i}]: malformed key {key!r}")
        for name in ("area", "severity"):
            if name in f and not isinstance(f[name], str):
                errors.append(f"findings[{i}]: `{name}` is not a string")
    if "schema_version" in doc:
        version = doc["schema_version"]
        if type(version) is not int or version != 2:
            errors.append(f"unsupported schema_version {version!r}: expected 2 or none")
    return errors


def changed_paths_cover(path: str, changed: list[str]) -> bool:
    """Whether a change touches a key's path: a file or a directory; `.` is the whole repo."""
    path = _norm_path(path).rstrip("/")
    if path in ("", "."):
        return bool(changed)
    return any(c == path or c.startswith(path + "/") for c in map(_norm_path, changed))


def _areas_by_key(doc: dict, field: str = "area") -> dict[str, str]:
    """Each key's area, read from `field`: `domain` in a migrated v1 document,
    where migration put the v1 finding's own `area`."""
    out: dict[str, str] = {}
    for f in _dicts(doc.get("findings")):
        key, area = f.get("key"), f.get(field)
        if isinstance(key, str) and isinstance(area, str):
            out.setdefault(key, area)
    return out


def diff_runs(
    prev: dict,
    cur: dict,
    *,
    not_rechecked: Iterable[str] = (),
    changed: list[str] | None = None,
) -> dict[str, list[str]]:
    """Compare two runs on `key`.

    new: only in cur. still_open: in both. A key in prev only is:
    - not_rechecked: its area was not assessed in cur, or a lens named it in
      `not_rechecked` (sampled out, not read). Absence proves nothing. The area is
      the key's prefix, except in a v1 prev, where it is the finding's own `area`
      (kept in the migrated `domain`) when set.
    - not_reraised: the code did not change under its path, or the commits could not
      be compared (`changed` is None). Absence is noise, not a fix.
    - fixed: re-checked, and a changed file lies under its path.

    changed is the files changed between the two pinned commits (`git diff
    --name-only --no-renames <prev>..<cur>`), [] when the commits are equal. A key
    named in `not_rechecked` that is still in cur stays still_open.

    A v1 prev (no `schema_version`) is migrated to v2 first, so it diffs against a
    v2 cur. A v1 baseline that cannot be migrated (the migrator is not found, or a
    field it needs is missing) is diffed on its `key` and `area`, as before.
    """
    migrated = _migrated(prev)
    if migrated is not None:
        before, prev_area = _keys(migrated), _areas_by_key(migrated, "domain")
    else:
        before, prev_area = _keys(prev), _areas_by_key(prev)
    after = _keys(cur)
    areas = _scorecard_areas(cur)
    named = set(not_rechecked)
    out: dict[str, list[str]] = {
        "new": [k for k in after if k not in before],
        "fixed": [],
        "still_open": [k for k in before if k in after],
        "not_rechecked": [],
        "not_reraised": [],
    }
    for key in before:
        if key in after:
            continue
        parsed = parse_key(key)
        area = prev_area.get(key) or (parsed[0] if parsed else "")
        row = areas.get(area)
        assessed = (
            row is not None
            and row.get("applies") is True
            and row.get("verdict") != "not_assessed"
        )
        if not assessed or key in named:
            out["not_rechecked"].append(key)
        elif changed is None or not (
            parsed and changed_paths_cover(parsed[2], changed)
        ):
            out["not_reraised"].append(key)
        else:
            out["fixed"].append(key)
    return out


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
