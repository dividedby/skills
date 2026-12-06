"""What a repo-audit run needs from findings.json: the area table, the page-shape
schema validator, and the cross-run diff.

Stages 3 and 6 and render.py load this file by path; the eval checker builds
on it. It sits beside SKILL.md, not in the eval folder, because a run never
reads that folder (the eval runner's plugin copy drops it, #856). Pure
functions over parsed JSON, standard library only. The validator implements
just the keywords page-findings.schema.json and page-extra.schema.json use; v2
documents are checked by the shared migrator's validator.
"""

from __future__ import annotations

import importlib.util
import re
from collections.abc import Iterable
from importlib.machinery import SourceFileLoader
from pathlib import Path
from typing import Any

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


def _dicts(value: Any) -> list[dict]:
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def _scorecard_areas(doc: dict) -> dict[str, dict]:
    card = doc.get("scorecard")
    rows = _dicts(card.get("areas")) if isinstance(card, dict) else []
    return {str(r.get("area")): r for r in rows}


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
    fixed depth repo-audit -> engineering -> skills -> root from this file;
    `resolve()` follows an installed symlink back into the checkout). The skill
    folder is bundled (#839), so a copy-installed skill finds the first.
    """
    here = Path(__file__).resolve()
    return [
        here.parent / "shared" / "migrate_findings.py",
        here.parents[3] / "shared" / "audit" / "migrate_findings.py",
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
