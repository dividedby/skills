"""Convert an audit findings.json from schema version 1 to version 2, and back.

Standard library only. `migrate` maps every version 1 finding field into the
version 2 shape and fills a placeholder ("unknown", or null) for each version 2
field version 1 never carried, naming each in the finding's `limitations`.
`downgrade` is the inverse: a document whose evidence entries are strings
round-trips exactly; a one-entry evidence list comes back as a string, and a
non-string entry as JSON text (`migrate` states this in the v2 finding's
`limitations`). The
validator implements only the keywords findings.v2.schema.json uses.

Run: python3 shared/audit/migrate_findings.py IN.json [-o OUT.json]
"""

from __future__ import annotations

import argparse
import copy
import json
import re
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
SCHEMA_PATH = HERE / "findings.v2.schema.json"
UNKNOWN = "unknown"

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
    if "const" in schema and (
        value != schema["const"]
        or isinstance(value, bool) != isinstance(schema["const"], bool)
    ):
        errors.append(f"{path}: {value!r} is not {schema['const']!r}")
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


def load_schema() -> dict:
    return json.loads(SCHEMA_PATH.read_text())


def validate(doc: Any, schema: dict | None = None) -> list[str]:
    """Return the version 2 schema violations of doc, empty when it is valid."""
    schema = schema if schema is not None else load_schema()
    errors: list[str] = []
    _walk(doc, schema, "$", schema, errors)
    return errors


# ----------------------------------------------------------------- migrate


def _subject_commit(doc: dict) -> str | None:
    for row in doc.get("profile", []):
        if isinstance(row, dict) and row.get("fact") == "commit":
            value = row.get("value")
            if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{7,40}", value):
                return value
    return None


def _lifecycles(doc: dict) -> dict[str, str]:
    diff = doc.get("diff")
    out: dict[str, str] = {}
    if isinstance(diff, dict):
        for bucket in ("new", "still_open"):
            for key in diff.get(bucket, []):
                out[key] = bucket
    return out


def _check_id(key: str) -> str:
    parts = key.split(":", 2)
    if len(parts) != 3 or not all(parts):
        raise ValueError(f"malformed finding key {key!r}")
    return parts[1]


def _evidence(value: Any) -> tuple[list[dict], list[str]]:
    entries = [value] if isinstance(value, str) else list(value)
    refs: list[dict] = []
    notes: list[str] = []
    for entry in entries:
        if isinstance(entry, str):
            refs.append({"type": "text", "ref": entry})
        else:
            refs.append({"type": "text", "ref": json.dumps(entry, sort_keys=True)})
            notes.append("a non-string v1 evidence entry was stored as its JSON text")
    return refs, notes


def migrate_finding(
    f: dict, *, run_id: str, skill_commit: str, subject_commit: str, lifecycle: str
) -> dict:
    evidence, limitations = _evidence(f["evidence"])
    limitations = [
        "kind not recorded in v1",
        "confidence not recorded in v1",
        "proof (reproduction or static) not recorded in v1",
        "verification status not recorded in v1",
        *limitations,
    ]
    if run_id == UNKNOWN:
        limitations.append("run id not recorded in v1")
    if skill_commit == UNKNOWN:
        limitations.append("skill commit not recorded in v1")
    if subject_commit == UNKNOWN:
        limitations.append("subject commit not found in the v1 profile")
    if lifecycle == UNKNOWN:
        limitations.append("lifecycle not derivable: the v1 document has no diff entry")
    if f["rule_source"] is not None:
        limitations.append("rule revision not recorded in v1")
    return {
        "id": f["id"],
        "key": f["key"],
        "run_id": run_id,
        "skill_commit": skill_commit,
        "subject_commit": subject_commit,
        "package": f["package"],
        "domain": f["area"],
        "check_id": _check_id(f["key"]),
        "kind": UNKNOWN,
        "lifecycle": lifecycle,
        "severity": f["severity"],
        "confidence": UNKNOWN,
        "claim": f["title"],
        "evidence": evidence,
        "rule_source": {"source": f["rule_source"], "revision": None},
        "proof": {"type": UNKNOWN, "detail": None},
        "fix": f["fix"],
        "effort": f["effort"],
        "verification": UNKNOWN,
        "also_reported_by": list(f["also_reported_by"]),
        "limitations": limitations,
    }


def migrate(v1: dict, *, run_id: str = UNKNOWN, skill_commit: str = UNKNOWN) -> dict:
    """Return the version 2 document for a version 1 one; v1 is left untouched."""
    if "schema_version" in v1:
        raise ValueError(
            f"not a v1 document: schema_version is {v1['schema_version']!r}"
        )
    subject = _subject_commit(v1) or UNKNOWN
    lifecycles = _lifecycles(v1)
    out: dict[str, Any] = {"schema_version": 2}
    for name, value in v1.items():
        if name != "findings":
            out[name] = copy.deepcopy(value)
    out["findings"] = [
        migrate_finding(
            f,
            run_id=run_id,
            skill_commit=skill_commit,
            subject_commit=subject,
            lifecycle=lifecycles.get(f["key"], UNKNOWN),
        )
        for f in v1["findings"]
    ]
    return out


def downgrade_finding(f: dict) -> dict:
    refs = [e["ref"] for e in f["evidence"]]
    return {
        "id": f["id"],
        "key": f["key"],
        "area": f["domain"],
        "severity": f["severity"],
        "title": f["claim"],
        # A one-entry list is the v1 string form; a v1 list of one entry comes back as a string.
        "evidence": refs[0] if len(refs) == 1 else refs,
        "fix": f["fix"],
        "effort": f["effort"],
        "rule_source": f["rule_source"]["source"],
        "also_reported_by": list(f["also_reported_by"]),
        "package": f["package"],
    }


def downgrade(v2: dict) -> dict:
    """Return the version 1 document a version 2 one was migrated from (fields v1 lacks are dropped)."""
    out: dict[str, Any] = {}
    for name, value in v2.items():
        if name == "schema_version":
            continue
        out[name] = copy.deepcopy(value)
    out["findings"] = [downgrade_finding(f) for f in v2["findings"]]
    return out


# --------------------------------------------------------------------- cli


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("input", type=Path, help="a v1 findings.json")
    parser.add_argument(
        "-o", "--output", type=Path, help="write here (default: stdout)"
    )
    parser.add_argument("--run-id", default=UNKNOWN)
    parser.add_argument("--skill-commit", default=UNKNOWN)
    args = parser.parse_args(argv)
    try:
        v2 = migrate(
            json.loads(args.input.read_text()),
            run_id=args.run_id,
            skill_commit=args.skill_commit,
        )
    except (OSError, ValueError, KeyError, TypeError) as err:
        print(f"cannot migrate {args.input}: {err!r}", file=sys.stderr)
        return 1
    errors = validate(v2)
    if errors:
        print("migrated document is invalid:", *errors, sep="\n  ", file=sys.stderr)
        return 1
    text = json.dumps(v2, indent=2) + "\n"
    if args.output:
        args.output.write_text(text)
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
