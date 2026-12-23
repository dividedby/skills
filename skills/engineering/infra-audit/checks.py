"""Deterministic checks of the infra-audit playbook.

Standard library and git only; no network and no scanner is started here. Reads
the audited repo (tracked files through `git ls-files`, file text from the
working tree) and never runs its code, writes a file or changes the repo. No
command here, and none in the skill, calls `gh` or anything else that carries a
credential: CI run history and billing arrive as a file the user supplies
(`--ci-cost`).

Checks: service-privilege, cis-docker, iac-validate and the four rows that need a
live collector (iac-drift, deployed-tls, backup-history, restore-evidence), which
are `not-assessed` with COLLECTOR_REASON wherever the repo has something to
assess and never `pass` or `fail` (#741, Q07-2); then the ops-readiness and
release-path checks of #897 (unbounded-dependency-range, version-pinning) and the CI cost review of #890 (ci-cost); `dependency-update-tool`
is judged, over the evidence `bot_coverage_evidence` reads, and so is `runbook-current`:
the code reads the state, runbook and reachability evidence where there is any, and a
pass there needs the model's judgment too (`_runbook_row`); where it finds none the row
is `not-assessed` until the model judges "no durable state". Each
yields a CheckResult with a status from the audit status vocabulary
(shared/status.py, the bundled shared/audit/status.py, loaded once by
`load_helper`) and the mode that produced its evidence. A check that could not run
is `error` or `not-assessed`, never `pass`.

The #897 checks judge each member of an over-inclusive inventory (`census`) as
GOOD, BAD or UNKNOWN, and `settle` is the one place such a check becomes `pass` or
`not-applicable`: a BAD member is a `fail`, an UNKNOWN one `not-assessed`, an
empty inventory `not-applicable`, and only all-GOOD is a `pass`; `runbook-current` is the
one exception, judged, and the code never asserts `not-applicable` for it. A file the check
has no strict reader for is UNKNOWN, never absent. Compose YAML and workflow files
are read only through shared/audit/yaml_subset.py, resolved at runtime from
${CLAUDE_SKILL_DIR}/shared (this folder's `shared/` when the variable is unset);
TOML through `tomllib` (Python 3.11+; older Pythons read it as `not-assessed`).

Every input document the model or the user hands in (`--judged`, `--ci-cost`,
`--scanner-results`) is a closed contract (shared/contract.py): exact keys at
every level, no key given twice, every value of its type and range. A document
that does not fit is refused with the reason and is an `error`, never a pass.

Scanner results (hadolint JSON, `trivy config` JSON, `tofu validate -json`) are
handed in as the captured exit code, output and tool version; `map_hadolint`,
`map_trivy_config` and `map_tofu_validate` turn them into a status through
`status.check_status_from_scanner`, so a scanner that raised, timed out or
printed output that is not what it should be is `error`, and one that is not
installed is `not-assessed`. `scanner_findings` turns a scanner's hits into v2
findings under the check ids `hadolint` and `trivy-config`.

The model hands its result for each judged check (`MODEL_CHECK_IDS`: thirteen, among
them `health-signal`, `failure-notification`, `undocumented-env-var` and
`dependency-update-tool`, judged over an inventory the code prints as
`judged_context`) back with `--judged`:
`check_id`, `status`, `reason`, `refs` and, for a `fail`, `severity`. A `pass` or `fail` needs
`refs` that code verified (a tracked file and a line in it). With them the
document's `coverage` lists every check that applies as a planned method (the
live-collector rows and each scanner with input files included) and each planned
check with no pass or fail as skipped, so the model copies both lists and cannot
shorten them; more than half skipped, or every primary method (`PRIMARY_CHECKS`:
the seven checks the area began with) skipped, is `mostly_skipped`, with the
Not-assessed reason to use.

Run: python3 checks.py <repo> [--mode static|sandboxed] [--docker-version V]
     [--cis-benchmark VERSION:DOCKER_MAJOR] [--cis-row RECOMMENDATION=PREDICATE]
     [--scanner-results FILE] [--judged FILE] [--ci-cost FILE]
Prints one JSON document: the run state, the finding keys, one entry per check
and one per scanner that has input files, with the scanner's findings, the CI cost
table, the `judged_context` and the area's coverage. A scanner row that is `error` or `not-assessed`
makes the run `partial`.
"""

from __future__ import annotations

import argparse
import fnmatch
import importlib.util
import itertools
import json
import math
import os
import posixpath
import re
import subprocess
import sys
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from dataclasses import replace as _replace
from fractions import Fraction
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import ModuleType
from typing import Any, cast

COLLECTOR_REASON = "Needs approved live collector"
SANDBOX_REASON = "Needs sandboxed mode: tofu init -backend=false and validate"
DOCKER_VERSION_REASON = "Needs a declared Docker version"
BENCHMARK_REASON = "Needs the benchmark's declared Docker version"
CIS_ROWS_REASON = "Needs CIS rows that Compose can answer"
CHECK_IDS = (
    "service-privilege",
    "cis-docker",
    "iac-validate",
    "iac-drift",
    "deployed-tls",
    "backup-history",
    "restore-evidence",
    "ci-cost",
    "unbounded-dependency-range",
    "version-pinning",
)
COLLECTOR_CHECKS = ("iac-drift", "deployed-tls", "backup-history", "restore-evidence")
# The checks the model judges and hands in with --judged; the one area.
MODEL_CHECK_IDS = (
    "exposure",
    "rollout-rollback",
    "update-path-tested",
    "install-steps-review",
    "config-start-validation",
    "log-levels-documented",
    "crash-reporting",
    "release-channel",
    "health-signal",
    "failure-notification",
    "undocumented-env-var",
    "dependency-update-tool",
    "runbook-current",
)
AREA = "ops-release"
# The checks whose skip stops the area holding a pass verdict: the seven the area
# began with. Written out, never `CHECK_IDS`: a check added to the catalogue is
# planned, not primary, until the owner decides it is. Set here, never by the
# model's `--judged` input.
PRIMARY_CHECKS = (
    "service-privilege",
    "cis-docker",
    "iac-validate",
    "iac-drift",
    "deployed-tls",
    "backup-history",
    "restore-evidence",
)
NO_JUDGMENT = "Needs the model's result for this check"
# `runbook-current` with no durable-state evidence in the repo: the code never says
# `not-applicable` itself, the model judges "no durable state" (`NA_REASONS`).
NO_STATE_JUDGMENT = "Needs the model's judgment: the code found no durable state"
# `runbook-current` where the code found state and its own reading passes: the code
# proves the runbook exists, is reachable and names tracked files, never that it is
# current, so a pass waits for the model.
RUNBOOK_JUDGMENT = (
    "Needs the model's judgment: read the runbook against the code (its commands, "
    "paths, service names and restore order)"
)
# The only reasons a judged check may be `not-applicable` for (the playbook's),
NA_REASONS: dict[str, tuple[str, ...]] = {
    "exposure": ("no published service",),
    "rollout-rollback": ("no deployment",),
    "update-path-tested": ("no automated update path",),
    "install-steps-review": ("no install steps",),
    "config-start-validation": ("no configuration",),
    "log-levels-documented": ("no runtime output",),
    "crash-reporting": ("users are not remote",),
    "release-channel": ("nothing is distributed",),
    "health-signal": ("nothing runs unattended",),
    "failure-notification": ("no scheduled jobs",),
    "undocumented-env-var": ("no environment variables read",),
    "dependency-update-tool": ("no dependency manifest",),
    "runbook-current": ("no durable state",),
}
MODES = ("static", "sandboxed")
# The scanners v1 ships (#741, Q07-1) and the files each reads, by base name.
SCANNER_GLOBS = {
    "hadolint": ("Dockerfile", "Dockerfile.*"),
    "trivy config": ("docker-compose.yml", "*.tf"),
}


class HelperNotFound(Exception):
    """A bundled helper is missing from ${CLAUDE_SKILL_DIR}/shared."""


@dataclass
class CheckResult:
    """One check's outcome.

    `paths` are the evidence paths: one finding key per path when the status is
    `fail`. `mode` is what produced the evidence ("static" or "sandboxed"), None
    for a check that produced none. `model_reads` marks a check left to the model
    because a Compose file is outside the parser's subset. `partial` marks a
    check the run was due to complete and could not, which makes the run
    `partial`. `rows` are the CIS rows a cis-docker result applied.
    """

    check_id: str
    status: str
    reason: str | None = None
    paths: list[str] = field(default_factory=list)
    detail: str | None = None
    mode: str | None = None
    model_reads: bool = False
    partial: bool = False
    rows: list[dict[str, Any]] = field(default_factory=list)
    severity: str | None = None
    data: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        _status.validate_check_status(self.status)
        if self.severity not in (None, "low", "med", "high"):
            raise ValueError(f"unknown severity {self.severity!r}")

    def finding_keys(self) -> list[str]:
        if self.status != FAIL:
            return []
        return [f"infra:{self.check_id}:{p}" for p in self.paths]

    def as_dict(self) -> dict[str, Any]:
        return {
            "check_id": self.check_id,
            "status": self.status,
            "reason": self.reason,
            "keys": self.finding_keys(),
            "detail": self.detail,
            "mode": self.mode,
            "model_reads": self.model_reads,
            "partial": self.partial,
            "cis_rows": self.rows,
            "severity": self.severity,
        }


def _error(check_id: str, err: Exception) -> CheckResult:
    return CheckResult(check_id, ERROR, _contract.error_message(err), partial=True)


def _guard(check_id: str, fn: Callable[[], CheckResult]) -> CheckResult:
    """Run a check; any exception is `error`, never `pass`."""
    try:
        return fn()
    except Exception as err:  # noqa: BLE001  a tool failure must read as error
        return _error(check_id, err)


# ------------------------------------------------------------------- the repo


def _link_kind(root: Path, path: str) -> str:
    """What a tracked symlink resolves to: `file` (a regular file inside the
    checkout, read as that file), `dir` (a directory inside it: its files are tracked
    under their own paths) or `unread` (outside the checkout, broken or not a regular
    file: there is nothing of this repo to read)."""
    target = (root / path).resolve()
    if not (root == target or root in target.parents):
        return "unread"
    if target.is_file():
        return "file"
    return "dir" if target.is_dir() else "unread"


LINK_REASON = "a symlink that resolves outside the repo or to nothing"


class Repo:
    """What the checks see of the audited repo: tracked paths and file text."""

    def __init__(
        self,
        tracked: Iterable[str],
        reader: Callable[[str], str],
        unreadable: Iterable[str] = (),
    ) -> None:
        self.tracked: list[str] = sorted(tracked)
        # Tracked symlinks with nothing to read; a check whose inventory lists a
        # path of this name by kind reports it UNKNOWN (`unread_links`).
        self.unreadable: list[str] = sorted(unreadable)
        self._reader = reader
        self._cache: dict[str, str] = {}

    def read(self, path: str) -> str:
        if path not in self._cache:
            self._cache[path] = self._reader(path)
        return self._cache[path]

    @classmethod
    def from_files(cls, files: Mapping[str, str]) -> Repo:
        def reader(path: str) -> str:
            try:
                return files[path]
            except KeyError:
                raise FileNotFoundError(path) from None

        return cls(files, reader)

    @classmethod
    def from_git(cls, root: Path) -> Repo:
        """Tracked files of a git checkout. Read-only git; the repo's code, hooks
        and configured helpers do not run."""
        root = Path(root).resolve()
        base = [
            "git",
            "--no-optional-locks",
            "-c",
            "core.fsmonitor=false",
            "-C",
            str(root),
        ]
        proc = subprocess.run(
            base + ["ls-files", "-s", "-z"], capture_output=True, text=True, check=False
        )
        if proc.returncode != 0:
            raise OSError(f"git failed: {proc.stderr.strip() or proc.returncode}")
        tracked: list[str] = []
        unreadable: list[str] = []
        for entry in proc.stdout.split("\0"):
            meta, _, path = entry.partition("\t")
            if not path:
                continue
            mode = meta.split(" ", 1)[0]
            if mode == "160000":
                continue  # a submodule: a commit of another repo, not a file of this one
            if mode == "120000":
                kind = _link_kind(root, path)
                if kind == "unread":
                    unreadable.append(path)
                if kind != "file":
                    continue
            tracked.append(path)

        def reader(path: str) -> str:
            target = (root / path).resolve()
            if root != target and root not in target.parents:
                raise OSError(f"{path} resolves outside the repo")
            return target.read_text(encoding="utf-8")

        return cls(tracked, reader, unreadable)


# -------------------------------------------------------------------- helpers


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
    spec = importlib.util.spec_from_file_location(f"infra_{path.stem}", path)
    if spec is None or spec.loader is None:
        raise HelperNotFound(f"helper {name} cannot be loaded from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # a dataclass in the helper looks itself up
    try:
        cast(SourceFileLoader, spec.loader).exec_module(module)
    except BaseException:
        sys.modules.pop(spec.name, None)
        raise
    return module


# The one status vocabulary: shared/audit/status.py, bundled as shared/status.py.
_status = load_helper("status.py")
_coverage = load_helper("coverage.py")
_contract = load_helper("contract.py")
BadInput = _contract.BadInput
PASS: str = _status.PASS
FAIL: str = _status.FAIL
NOT_APPLICABLE: str = _status.NOT_APPLICABLE
NOT_ASSESSED: str = _status.NOT_ASSESSED
ERROR: str = _status.ERROR
STATUSES: frozenset[str] = _status.CHECK_STATUSES

# ----------------------------------------------------------------- Compose

_COMPOSE = re.compile(r"^(?:.*/)?(?:docker-)?compose(?:\.[\w.-]+)?\.ya?ml$")
_DOC = re.compile(r"\.(?:md|markdown|txt|rst)$", re.IGNORECASE)
_TRUE = {"true", "yes", "on", "1"}
# Set on a service that took keys from an `extends` base: which checks read its
# own keys only treat it as one they did not read through.
_EXTENDED = "__extends__"


@dataclass
class ComposeFile:
    path: str
    parsed: bool
    services: dict[str, dict[str, Any]] = field(default_factory=dict)
    volumes: dict[str, Any] = field(default_factory=dict)
    reason: str | None = None
    top_extra: list[str] = field(default_factory=list)
    has_models: bool = False


# The top-level elements of the Compose Specification (`models` holds OCI artifacts,
# which this check does not read).
_COMPOSE_TOP = frozenset(
    ["version", "name", "include", "services", "networks", "volumes", "secrets",
     "configs", "models"]
)  # fmt: skip


def load_compose(repo: Repo, skill_dir: str | None = None) -> list[ComposeFile]:
    """Parse every tracked Compose file with the bundled YAML-subset parser.

    A file a Compose file `include`s or a service `extends` from is read too (a
    tracked, repo-relative path, read-only, up to five levels deep) and is one of
    the files returned, and an `extends` service takes its base's keys under its
    own. An include or extends that cannot be read (an interpolated or missing
    path, a file outside the subset, a base service that is not there) makes the
    including file `parsed` False with the reason, so the checks that read it are
    `not-assessed`.

    Raises when a file cannot be read or the parser is missing; a file outside
    the subset comes back with `parsed` False and the parser's reason.
    """
    paths = [p for p in repo.tracked if _COMPOSE.match(p)]
    links = [
        ComposeFile(p, False, reason=LINK_REASON)
        for p in repo.unreadable
        if _COMPOSE.match(p)
    ]
    if not paths:
        return links
    parser = load_helper("yaml_subset.py", skill_dir)
    tracked = set(repo.tracked)
    loaded: dict[str, ComposeFile] = {}

    def load(path: str, depth: int) -> ComposeFile:
        if path in loaded:
            return loaded[path]
        # Compose fragments (anchors, aliases, `<<`) are part of the Compose Specification
        result = parser.parse(repo.read(path), anchors=True)
        if not result.ok:
            loaded[path] = ComposeFile(path, False, reason=result.reason)
            return loaded[path]
        doc = result.value if isinstance(result.value, dict) else {}
        services = doc.get("services")
        volumes = doc.get("volumes")
        file = ComposeFile(
            path,
            True,
            services={
                n: dict(s)
                for n, s in (services or {}).items()
                if isinstance(services, dict) and isinstance(s, dict)
            },
            volumes=volumes if isinstance(volumes, dict) else {},
            has_models="models" in doc,
            top_extra=sorted(
                str(k)
                for k in doc
                if k not in _COMPOSE_TOP and not str(k).startswith("x-")
            ),
        )
        loaded[path] = file
        problems: list[str] = []
        folder = posixpath.dirname(path)

        def target(raw: Any, what: str) -> ComposeFile | None:
            if not isinstance(raw, str) or not raw or "$" in raw:
                problems.append(f"{what} {raw!r} is not a literal path")
                return None
            there = posixpath.normpath(posixpath.join(folder, raw))
            if there not in tracked or depth >= 5:
                problems.append(f"{what} {raw} is not a tracked file within reach")
                return None
            other = load(there, depth + 1)
            if not other.parsed:
                problems.append(f"{what} {raw} is not parsed ({other.reason})")
            return other

        include = doc.get("include")
        for item in include if isinstance(include, list) else [include]:
            if item is None:
                continue
            raw_paths = item.get("path") if isinstance(item, dict) else item
            for raw in raw_paths if isinstance(raw_paths, list) else [raw_paths]:
                target(raw, "include")
        pending = {n for n, svc in file.services.items() if "extends" in svc}
        for _ in range(5):
            for name in sorted(pending):
                svc = file.services[name]
                ext = svc["extends"]
                base_name = ext.get("service") if isinstance(ext, dict) else ext
                ext_file = ext.get("file") if isinstance(ext, dict) else None
                if ext_file is not None:
                    other = target(ext_file, "extends file")
                    pool = other.services if other and other.parsed else {}
                else:
                    pool = file.services
                base = pool.get(base_name) if isinstance(base_name, str) else None
                if base is None or "extends" in base:
                    continue
                file.services[name] = {
                    **base,
                    **{k: v for k, v in svc.items() if k != "extends"},
                    _EXTENDED: True,
                }
                pending.discard(name)
        for name in sorted(pending):
            problems.append(f"service {name} extends a service that cannot be read")
        if problems:
            file.parsed = False
            file.reason = "; ".join(sorted(set(problems)))
        return file

    for path in paths:
        load(path, 0)
    return [*loaded.values(), *links]


def _unparsed(files: list[ComposeFile]) -> list[ComposeFile]:
    return [f for f in files if not f.parsed]


def _not_parsed_reason(files: list[ComposeFile]) -> str:
    return "not parsed: " + "; ".join(f"{f.path} ({f.reason})" for f in files)


def privilege_settings(service: Mapping[str, Any]) -> list[str]:
    """The privileged settings of one Compose service, as the doc must name them:
    `privileged: true`, `network_mode: host`, and each added capability."""
    found: list[str] = []
    if str(service.get("privileged", "")).strip().lower() in _TRUE:
        found.append("privileged: true")
    if str(service.get("network_mode", "")).strip().lower() == "host":
        found.append("network_mode: host")
    caps = service.get("cap_add")
    if isinstance(caps, list):
        found.extend(c for c in caps if isinstance(c, str) and c.strip())
    return found


def documented_justification(
    repo: Repo, service: str, settings: list[str]
) -> str | None:
    """Path of a tracked doc that names the service and every setting, else None.

    This is the structural test only: the model reads the file and confirms it
    says why (see playbook.md, `service-privilege`).
    """
    name = re.compile(rf"(?<![\w-]){re.escape(service)}(?![\w-])", re.IGNORECASE)
    for path in repo.tracked:
        if not _DOC.search(path):
            continue
        text = repo.read(path)
        low = text.lower()
        if name.search(text) and all(s.lower() in low for s in settings):
            return path
    return None


def service_privilege(files: list[ComposeFile], repo: Repo, mode: str) -> CheckResult:
    check = "service-privilege"
    services = [(f, n, s) for f in files if f.parsed for n, s in f.services.items()]
    unparsed = _unparsed(files)
    flagged: dict[str, list[str]] = {}
    justified: list[str] = []
    for file, name, svc in services:
        settings = privilege_settings(svc)
        if not settings:
            continue
        doc = documented_justification(repo, name, settings)
        if doc is None:
            flagged.setdefault(file.path, []).append(f"{name}: {', '.join(settings)}")
        else:
            justified.append(f"{name} ({doc})")
    if flagged:
        detail = "; ".join(f"{p}: {', '.join(v)}" for p, v in sorted(flagged.items()))
        return CheckResult(
            check,
            FAIL,
            paths=sorted(flagged),
            detail=detail,
            mode=mode,
            model_reads=bool(unparsed),
        )
    if unparsed:
        return CheckResult(
            check,
            NOT_ASSESSED,
            _not_parsed_reason(unparsed),
            mode=mode,
            model_reads=True,
        )
    if not services:
        return CheckResult(check, NOT_APPLICABLE, "no Compose services")
    detail = "documented: " + ", ".join(justified) if justified else None
    return CheckResult(check, PASS, detail=detail, mode=mode)


# ------------------------------------------------------------------- CIS Docker

# What Compose can answer for a CIS recommendation. The model reads the benchmark
# fresh, picks the recommendations a Compose file can settle, and names one of
# these predicates for each; the benchmark's own text is never copied here.
CIS_PREDICATES: dict[str, Callable[[Mapping[str, Any]], bool]] = {
    "read_only": lambda s: str(s.get("read_only", "")).strip().lower() in _TRUE,
    "non-root-user": lambda s: bool(
        str(s.get("user", "")).strip()
        and str(s.get("user")).split(":")[0].strip() not in ("0", "root")
    ),
}
_DOCKER_VERSION = re.compile(
    r"(?im)^[\s>*_-]*docker(?:\s+engine)?(?:\s+version)?\s*:\s*\**\s*v?(\d+\.\d+(?:\.\d+)?)\b"
)


def declared_docker_versions(repo: Repo) -> list[str]:
    """Docker versions the repo's own docs declare (`Docker Engine: 23.0.6`)."""
    found: set[str] = set()
    for path in repo.tracked:
        if _DOC.search(path):
            found.update(_DOCKER_VERSION.findall(repo.read(path)))
    return sorted(found)


def docker_in_scope(repo: Repo) -> bool:
    return any(
        _COMPOSE.match(p) or re.match(r"^(?:.*/)?Dockerfile(?:\.[\w.-]+)?$", p)
        for p in repo.tracked
    )


def cis_docker(
    files: list[ComposeFile],
    repo: Repo,
    mode: str,
    *,
    docker_version: str | None = None,
    benchmark: tuple[str, int] | None = None,
    rows: Mapping[str, str] | None = None,
) -> CheckResult:
    """CIS Docker rows, applied only when the declared Docker major matches the
    major the benchmark version names. `benchmark` is (version, Docker major)
    as read from the benchmark page; `rows` maps a recommendation number to a
    predicate name in CIS_PREDICATES."""
    check = "cis-docker"
    if not docker_in_scope(repo):
        return CheckResult(check, NOT_APPLICABLE, "no Docker host in scope")
    declared = docker_version
    if declared is None:
        versions = declared_docker_versions(repo)
        if len(versions) > 1:
            return CheckResult(
                check,
                NOT_ASSESSED,
                "Needs one declared Docker version: " + ", ".join(versions),
            )
        declared = versions[0] if versions else None
    if declared is None:
        return CheckResult(check, NOT_ASSESSED, DOCKER_VERSION_REASON)
    if benchmark is None:
        return CheckResult(check, NOT_ASSESSED, BENCHMARK_REASON)
    version, major = benchmark
    if int(declared.split(".")[0]) != major:
        return CheckResult(
            check,
            NOT_APPLICABLE,
            f"declared Docker Engine {declared} is outside CIS Docker Benchmark "
            f"{version} (Docker {major})",
        )
    applied = [
        {"recommendation": r, "benchmark_version": version, "applied": True}
        for r in sorted(rows or {})
    ]
    unknown = sorted(p for p in (rows or {}).values() if p not in CIS_PREDICATES)
    if unknown:
        raise ValueError("unknown CIS predicate: " + ", ".join(unknown))
    if not rows:
        return CheckResult(check, NOT_ASSESSED, CIS_ROWS_REASON, mode=mode)
    unparsed = _unparsed(files)
    missed: dict[str, list[str]] = {}
    for file in files:
        for name, svc in file.services.items():
            for rec, pred in sorted(rows.items()):
                if not CIS_PREDICATES[pred](svc):
                    missed.setdefault(file.path, []).append(f"{name}: {rec} ({pred})")
    if missed:
        detail = (
            f"CIS Docker Benchmark {version}, declared Docker Engine {declared}; "
            + "; ".join(f"{p}: {', '.join(v)}" for p, v in sorted(missed.items()))
        )
        return CheckResult(
            check,
            FAIL,
            paths=sorted(missed),
            detail=detail,
            mode=mode,
            model_reads=bool(unparsed),
            rows=applied,
        )
    if unparsed:
        return CheckResult(
            check,
            NOT_ASSESSED,
            _not_parsed_reason(unparsed),
            mode=mode,
            model_reads=True,
            rows=applied,
        )
    return CheckResult(
        check,
        PASS,
        detail=f"CIS Docker Benchmark {version}, declared Docker Engine {declared}",
        mode=mode,
        rows=applied,
    )


# -------------------------------------------------------- IaC and live evidence

_IAC = re.compile(r"\.(?:tf|tf\.json|tofu)$")
_SOURCE = re.compile(r'(?m)^\s*source\s*=\s*"([^"]+)"')
_ENCRYPTION = re.compile(r"(?m)^\s*encryption\s*\{")
_CERT_RESOURCE = re.compile(r'(?m)^\s*resource\s+"[\w-]*certificate[\w-]*"')
_BACKUP_WORD = re.compile(r"(?i)\bbackups?\b")
_STATE_RESOURCE = re.compile(
    r'(?m)^\s*resource\s+"[\w-]*(?:volume|bucket|database|db_instance|snapshot)[\w-]*"'
)
_EDGE_CONFIG = re.compile(
    r"(?i)(?:^|/)(?:caddyfile|nginx[\w.-]*\.conf|traefik[\w.-]*\.ya?ml)$"
)
_EDGE_TLS = re.compile(r"(?m)\bssl_certificate\b|\blisten\s+443\b|\bcertresolver\b")


def iac_files(repo: Repo) -> list[str]:
    return [p for p in repo.tracked if _IAC.search(p)]


def iac_sources(repo: Repo) -> list[str]:
    """Provider and module sources the configuration names, for the review that
    precedes any `tofu init` (init downloads and runs provider code)."""
    found: set[str] = set()
    for path in iac_files(repo):
        found.update(_SOURCE.findall(repo.read(path)))
    return sorted(found)


def _compose_state(files: list[ComposeFile]) -> bool:
    """A named volume, or a bind mount other than a socket or a read-only one."""
    for file in files:
        if file.volumes:
            return True
        for svc in file.services.values():
            mounts = svc.get("volumes")
            for mount in mounts if isinstance(mounts, list) else []:
                if not isinstance(mount, str) or ":" not in mount:
                    continue
                source, *rest = mount.split(":")
                if source.endswith(".sock") or "docker.sock" in source:
                    continue
                if rest and rest[-1] == "ro":
                    continue
                return True
    return False


def has_durable_state(repo: Repo, files: list[ComposeFile]) -> bool:
    for path in iac_files(repo):
        text = repo.read(path)
        if _BACKUP_WORD.search(text) or _STATE_RESOURCE.search(text):
            return True
    return _compose_state(files)


def has_tls_endpoint(repo: Repo) -> bool:
    """A certificate the repo manages or an edge config that serves TLS. An
    `https://` URL a service calls is an outbound call, not an endpoint."""
    for path in repo.tracked:
        if _IAC.search(path) and _CERT_RESOURCE.search(repo.read(path)):
            return True
        if _EDGE_CONFIG.search(path) and _EDGE_TLS.search(repo.read(path)):
            return True
    return False


def iac_validate(repo: Repo, mode: str, tofu: _TofuResult | None) -> CheckResult:
    """`tofu init -backend=false` then `validate`, in scratch. Local only: it
    says nothing about live state, so it never stands in for iac-drift."""
    check = "iac-validate"
    if not iac_files(repo):
        return CheckResult(check, NOT_APPLICABLE, "no IaC in the repo")
    detail = "sources: " + (", ".join(iac_sources(repo)) or "none")
    for path in iac_files(repo):
        if _ENCRYPTION.search(repo.read(path)):
            return CheckResult(
                check,
                NOT_ASSESSED,
                "Needs X: state encryption key",
                detail=detail,
            )
    if mode != "sandboxed" or tofu is None:
        return CheckResult(check, NOT_ASSESSED, SANDBOX_REASON, detail=detail)
    return CheckResult(
        check,
        tofu.status,
        tofu.reason,
        detail=f"{detail}; tofu {tofu.version or 'version not recorded'}",
        mode="sandboxed",
        partial=tofu.status in (ERROR, NOT_ASSESSED),
    )


def collector_row(check_id: str, repo: Repo, files: list[ComposeFile]) -> CheckResult:
    """A row that needs a live collector (Q07-2). None is available in v1, so it
    is `not-assessed` wherever the repo has something to assess, and never pass
    or fail."""
    if check_id == "iac-drift":
        if not iac_files(repo):
            return CheckResult(check_id, NOT_APPLICABLE, "no IaC in the repo")
    elif check_id == "deployed-tls":
        if not has_tls_endpoint(repo):
            return CheckResult(check_id, NOT_APPLICABLE, "no TLS endpoint declared")
    elif not has_durable_state(repo, files):
        unread = _unread_state(repo, files)
        if unread:
            return CheckResult(check_id, NOT_ASSESSED, unread, model_reads=True)
        return CheckResult(check_id, NOT_APPLICABLE, "no durable state")
    return CheckResult(check_id, NOT_ASSESSED, COLLECTOR_REASON)


def _unread_state(repo: Repo, files: list[ComposeFile]) -> str | None:
    """Why durable state cannot be ruled out: a Compose file outside the parser's
    subset, or IaC written as JSON, which the text rules do not read. An empty
    answer from files nobody could read is never `not-applicable`."""
    unparsed = _unparsed(files)
    if unparsed:
        return _not_parsed_reason(unparsed)
    json_iac = [p for p in iac_files(repo) if p.endswith(".tf.json")]
    if json_iac:
        return "not parsed: " + ", ".join(json_iac)
    return None


# ------------------------------------------------------------ scanner mapping


@dataclass(frozen=True)
class _TofuResult:
    status: str
    reason: str | None
    version: str | None = None


def _outcome(
    code: int | None,
    findings: int | None,
    raised: bool,
    timed_out: bool,
    findings_exit_codes: Iterable[int],
) -> str:
    return _status.check_status_from_scanner(
        _status.ScannerOutcome(
            exit_code=code,
            findings=findings,
            raised=raised,
            timed_out=timed_out,
            findings_exit_codes=frozenset(findings_exit_codes),
        )
    )


def _json(text: str | None) -> Any:
    try:
        return json.loads(text or "")
    except ValueError:
        return None


def _missing(tool: str) -> tuple[str, str]:
    return NOT_ASSESSED, f"Needs {tool}: not installed"


def _hadolint_hits(data: Any) -> list[dict[str, Any]] | None:
    """The findings of a hadolint JSON report, None when it is not one."""
    if not isinstance(data, list):
        return None
    return (
        [h for h in data if isinstance(h, dict)]
        if all(isinstance(h, dict) for h in data)
        else None
    )


def _trivy_hits(data: Any) -> list[dict[str, Any]] | None:
    """The failed misconfigurations of a `trivy config` JSON report, each with
    its `Target` added; None when the output is not a report."""
    if not isinstance(data, dict) or "SchemaVersion" not in data:
        return None
    results = data.get("Results") or []
    if not isinstance(results, list):
        return None
    hits: list[dict[str, Any]] = []
    for result in results:
        if not isinstance(result, dict):
            continue
        for item in result.get("Misconfigurations") or []:
            if isinstance(item, dict) and item.get("Status", "FAIL") == "FAIL":
                hits.append({**item, "Target": result.get("Target")})
    return hits


def map_hadolint(
    exit_code: int | None,
    stdout: str | None,
    *,
    available: bool = True,
    raised: bool = False,
    timed_out: bool = False,
) -> tuple[str, str | None]:
    """hadolint with `--format json`: exit 0 clean, 1 when it printed findings,
    and a JSON list on stdout either way. Anything else is `error`."""
    if not available:
        return _missing("hadolint")
    hits = _hadolint_hits(_json(stdout))
    count = None if hits is None else len(hits)
    status = _outcome(exit_code, count, raised, timed_out, (1,))
    return status, None if status != ERROR else "hadolint did not produce a result"


def map_trivy_config(
    exit_code: int | None,
    stdout: str | None,
    *,
    available: bool = True,
    raised: bool = False,
    timed_out: bool = False,
) -> tuple[str, str | None]:
    """`trivy config --format json` without `--exit-code`: exit 0, and a JSON
    report with a `SchemaVersion` whose `Results` carry `Misconfigurations`."""
    if not available:
        return _missing("trivy")
    hits = _trivy_hits(_json(stdout))
    count = None if hits is None else len(hits)
    status = _outcome(exit_code, count, raised, timed_out, ())
    return status, None if status != ERROR else "trivy config did not produce a result"


def map_tofu_validate(
    init_exit: int | None,
    validate_exit: int | None,
    validate_stdout: str | None,
    *,
    available: bool = True,
    raised: bool = False,
    timed_out: bool = False,
    version: str | None = None,
) -> _TofuResult:
    """`tofu init -backend=false` then `tofu validate -json`. An init that failed
    is `error` (the tool did not get to validate); validate exits 0 when valid
    and 1 when not, and its JSON carries `error_count`."""
    if not available:
        return _TofuResult(*_missing("tofu"), version)
    if init_exit != 0 and not raised and not timed_out:
        return _TofuResult(ERROR, "tofu init did not succeed", version)
    data = _json(validate_stdout)
    count = data.get("error_count") if isinstance(data, dict) else None
    status = _outcome(validate_exit, count, raised, timed_out, (1,))
    return _TofuResult(
        status,
        "tofu validate did not produce a result" if status == ERROR else None,
        version,
    )


SCANNER_CHECK_IDS = {"hadolint": "hadolint", "trivy config": "trivy-config"}
SCANNER_SOURCES = {
    "hadolint": "https://github.com/hadolint/hadolint",
    "trivy config": "https://github.com/aquasecurity/trivy",
}
_SEVERITY_ORDER = ("low", "med", "high")
# The scanner's own level, mapped to the v2 severity scale. Neither scanner
# says "blocker": that stays a human call.
HADOLINT_SEVERITY = {"error": "high", "warning": "med", "info": "low", "style": "low"}
TRIVY_SEVERITY = {
    "CRITICAL": "high",
    "HIGH": "high",
    "MEDIUM": "med",
    "LOW": "low",
    "UNKNOWN": "low",
}


def _repo_path(raw: Any, tracked: Iterable[str]) -> str:
    """A scanner's file name as a repo-relative path: the tracked path it ends
    with, else the name if it is already relative, else its last component (an
    absolute path never reaches an output)."""
    text = str(raw or "").replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    best = ""
    for path in tracked:
        if (text == path or text.endswith("/" + path)) and len(path) > len(best):
            best = path
    if best:
        return best
    return text.rsplit("/", 1)[-1] if text.startswith("/") or ":" in text[:3] else text


def _line(raw: Any) -> int | None:
    return (
        raw if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0 else None
    )


def scanner_findings(
    tool: str,
    stdout: str | None,
    *,
    tracked: Iterable[str] = (),
    version: str | None = None,
) -> list[dict[str, Any]]:
    """The scanner's hits as v2 findings, one per file and rule, under the
    scanner's own check id (`hadolint`, `trivy-config`); the row carries the area
    `ops-release`, since a finding has no area field.

    The model adds `id`, `run_id` and the commits. The rule id and `path:line`
    are the evidence, the severity is mapped from the scanner's own level and the
    tool version is the rule source's revision. Nothing is returned for output
    that is not a report: that is an `error` row, not a clean run.
    """
    tracked = list(tracked)
    check = SCANNER_CHECK_IDS[tool]
    raw: list[tuple[str, str, str, str, int | None, str]] = []
    if tool == "hadolint":
        for hit in _hadolint_hits(_json(stdout)) or []:
            raw.append(
                (
                    _repo_path(hit.get("file"), tracked),
                    str(hit.get("code") or "unknown"),
                    HADOLINT_SEVERITY.get(str(hit.get("level")).lower(), "low"),
                    str(hit.get("message") or ""),
                    _line(hit.get("line")),
                    "Resolve the lint rule in the Dockerfile.",
                )
            )
    else:
        for hit in _trivy_hits(_json(stdout)) or []:
            cause = hit.get("CauseMetadata")
            raw.append(
                (
                    _repo_path(hit.get("Target"), tracked),
                    str(hit.get("AVDID") or hit.get("ID") or "unknown"),
                    TRIVY_SEVERITY.get(str(hit.get("Severity")).upper(), "low"),
                    str(hit.get("Message") or hit.get("Title") or ""),
                    _line(cause.get("StartLine") if isinstance(cause, dict) else None),
                    str(hit.get("Resolution") or "Resolve the misconfiguration."),
                )
            )
    grouped: dict[tuple[str, str], dict[str, Any]] = {}
    for path, rule, severity, message, line, fix in raw:
        found = grouped.setdefault(
            (path, rule),
            {
                "key": f"infra:{check}:{path}:{rule}",
                "check_id": check,
                "domain": "infra",
                "kind": "quality",
                "lifecycle": "new",
                "severity": severity,
                "confidence": "medium",
                "claim": f"{tool} rule {rule} in {path}: {message}".strip(),
                "evidence": [],
                "rule_source": {"source": SCANNER_SOURCES[tool], "revision": version},
                "proof": {
                    "type": "static",
                    "detail": f"{tool} {version or 'version not recorded'}: {rule}",
                },
                "fix": fix,
                "effort": "S",
                "verification": "unverified",
                "also_reported_by": [],
                "limitations": [] if version else ["tool version not recorded"],
            },
        )
        ref = f"{path}:{line}" if line else path
        if not any(e["ref"] == ref for e in found["evidence"]):
            found["evidence"].append({"type": "file", "ref": ref})
        if _SEVERITY_ORDER.index(severity) > _SEVERITY_ORDER.index(found["severity"]):
            found["severity"] = severity
    return list(grouped.values())


def scanner_inputs(repo: Repo) -> dict[str, list[str]]:
    """The tracked files each v1 scanner reads (nothing is run)."""
    return {
        tool: sorted(
            p
            for p in repo.tracked
            if any(fnmatch.fnmatchcase(p.rsplit("/", 1)[-1], g) for g in globs)
        )
        for tool, globs in SCANNER_GLOBS.items()
    }


def scanner_rows(
    repo: Repo, results: Mapping[str, Mapping[str, Any]] | None
) -> list[dict[str, Any]]:
    """One row per scanner that has input files: its status from the result
    handed in, or `not-assessed` when none was, the tool version the run
    recorded, and its findings. Never `pass` by default."""
    rows: list[dict[str, Any]] = []
    mappers = {"hadolint": map_hadolint, "trivy config": map_trivy_config}
    for tool, paths in scanner_inputs(repo).items():
        if not paths:
            continue
        given = (results or {}).get(tool)
        version = None
        found: list[dict[str, Any]] = []
        if given is None:
            status = NOT_ASSESSED
            reason: str | None = f"Needs {tool.split()[0]}: no result supplied"
        else:
            version = str(given["version"]) if given.get("version") else None
            status, reason = mappers[tool](
                given.get("exit_code"),
                given.get("stdout"),
                available=bool(given.get("available", True)),
                raised=bool(given.get("raised", False)),
                timed_out=bool(given.get("timed_out", False)),
            )
            if status == FAIL:
                found = scanner_findings(
                    tool, given.get("stdout"), tracked=repo.tracked, version=version
                )
        rows.append(
            {
                "tool": tool,
                "check_id": SCANNER_CHECK_IDS[tool],
                "area": "ops-release",
                "status": status,
                "reason": reason,
                "version": version,
                "inputs": paths,
                "findings": found,
            }
        )
    return rows


# ------------------------------------------------- ops readiness and release path
#
# The #897 checks. Every deterministic check here is quantified over an inventory
# the code computes (`census`), judged member by member as GOOD, BAD or UNKNOWN,
# and `settle` is the only place one of them becomes `pass` or `not-applicable`
# (`runbook-current` is judged: the code reads its evidence where there is any and
# never asserts `not-applicable` for it):
#
# - an evaluator is a chain of explicit GOOD and BAD branches that ends in
#   UNKNOWN; none ends in GOOD, and GOOD comes only from a fullmatch against the
#   format's own grammar (cited where it is written);
# - a loose recogniser (a keyword, a name pattern, a line of prose) may add a
#   member or an UNKNOWN, or move a row from fail to not-assessed. It never makes
#   a GOOD and never removes a member;
# - the inventory is over-inclusive and separate from what a check can read: a
#   member outside the check's reader is UNKNOWN ("format not read"), so a file
#   nobody listed is a not-assessed row, never a `not-applicable` one.
#
# None of them runs repo code. The three checks with no closed positive
# (`health-signal`, `failure-notification`, `undocumented-env-var`) are judged:
# code supplies the inventory and the floor (`judged_context`), the model the verdict.
# `dependency-update-tool` is judged too: bot behaviour (presets, regex package
# names, rule-scoped ignores, approval gates) outran any deterministic reading.
# So is `runbook-current`: "no durable state" is a claim about the whole repo, so the
# model makes it, and the code refuses it wherever it found any state evidence.

GOOD = "good"
BAD = "bad"
UNKNOWN = "unknown"
SEVERITY_ORDER = ("low", "med", "high")


@dataclass(frozen=True)
class Member:
    """One thing a check quantifies over, with what code could say about it."""

    path: str
    label: str
    state: str
    why: str = ""
    severity: str | None = None
    exact: bool = False  # a requirement pinned to one version or one commit

    def __post_init__(self) -> None:
        assert self.state in (GOOD, BAD, UNKNOWN), self.state
        assert (self.state == BAD) == (self.severity in SEVERITY_ORDER), self


def good(path: str, label: str = "", *, exact: bool = False) -> Member:
    return Member(path, label, GOOD, exact=exact)


def bad(path: str, label: str, why: str, severity: str = "low") -> Member:
    return Member(path, label, BAD, why, severity)


def unknown(path: str, label: str, why: str) -> Member:
    return Member(path, label, UNKNOWN, why)


def settle(check: str, members: list[Member], na_reason: str) -> CheckResult:
    """The one path to `pass` or `not-applicable` for a deterministic #897 check.

    First match: a BAD member is a `fail` (the evidence found is real, whatever
    else was not read), an UNKNOWN member is `not-assessed`, no member at all is
    `not-applicable` (the inventory is empty), and otherwise every member is GOOD.
    `runbook-current` never reaches the empty case: it is judged."""
    found = [m for m in members if m.state == BAD]
    unread = sorted(
        (m for m in members if m.state == UNKNOWN), key=lambda m: (m.path, m.label)
    )
    if found:
        worst = max((m.severity or "low" for m in found), key=SEVERITY_ORDER.index)
        parts = [f"{m.path}: {m.label}: {m.why}" for m in sorted(found, key=_key)]
        parts += [f"not read: {m.path}: {m.label}: {m.why}" for m in unread]
        return CheckResult(
            check,
            FAIL,
            paths=sorted({m.path for m in found}),
            detail="; ".join(parts),
            mode="static",
            model_reads=bool(unread),
            severity=worst,
        )
    if unread:
        seen = list(dict.fromkeys((m.path, m.why) for m in unread))
        shown = "; ".join(f"{path} ({why})" for path, why in seen[:3])
        more = f"; +{len(seen) - 3} more" if len(seen) > 3 else ""
        return CheckResult(
            check, NOT_ASSESSED, f"not read: {shown}{more}", model_reads=True
        )
    if not members:
        return CheckResult(check, NOT_APPLICABLE, na_reason)
    assert all(m.state == GOOD for m in members)
    return CheckResult(check, PASS, mode="static")


def _key(m: Member) -> tuple[str, str]:
    return (m.path, m.label)


# ------------------------------------------------------------------- the census

_TEXT_EXT = (
    ".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".go", ".rb", ".rs",
    ".php", ".java", ".kt", ".c", ".cc", ".cpp", ".h", ".sh", ".md", ".markdown",
    ".txt", ".rst", ".yml", ".yaml", ".toml", ".json", ".conf", ".service",
    ".timer", ".cron", ".tf", ".env", ".cfg", ".ini",
)  # fmt: skip
_SOURCE_EXT = _TEXT_EXT[:17]
_NOT_PRODUCT = re.compile(
    r"(?:^|/)(?:tests?|__tests__|spec|node_modules|vendor|third_party|fixtures?)/"
    r"|[._-]test\.|[._]spec\.|(?:^|/)test_[^/]*$"
)
_VENDORED = re.compile(r"(?:^|/)(?:node_modules|vendor|third_party)/")
# Binary and generated files, by a closed list: images, fonts, archives, media,
# lock files (a lock file is read by name where a check needs it) and licences.
_INERT_EXT = (
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".ico", ".webp", ".bmp", ".tiff",
    ".pdf", ".woff", ".woff2", ".ttf", ".otf", ".eot", ".zip", ".tar", ".gz",
    ".tgz", ".bz2", ".xz", ".7z", ".jar", ".war", ".whl", ".so", ".dylib", ".dll",
    ".exe", ".bin", ".class", ".pyc", ".mp3", ".mp4", ".mov", ".wasm", ".lock",
    ".lockb", ".map", ".snap", ".csv", ".tsv", ".css", ".scss", ".sass", ".less",
)  # fmt: skip
_LOCK_NAMES = re.compile(
    r"(?i)(?:^|/)(?:package-lock\.json|npm-shrinkwrap\.json|pnpm-lock\.yaml"
    r"|composer\.lock|Pipfile\.lock|poetry\.lock|uv\.lock|pdm\.lock|pylock\.toml"
    r"|Package\.resolved|packages\.lock\.json|\.terraform\.lock\.hcl|deno\.lock"
    r"|flake\.lock|Chart\.lock|mix\.lock|go\.sum|bun\.lockb?)$"
)
_LICENCE = re.compile(r"(?i)(?:^|/)(?:licen[sc]e|copying|notice)[^/]*$")


def _inert(path: str) -> bool:
    return bool(
        path.lower().endswith(_INERT_EXT)
        or _LOCK_NAMES.search(path)
        or _LICENCE.search(path)
    )


def _read(repo: Repo, path: str) -> str | None:
    """File text, None for a file that is not text (it is then matched by name only)."""
    try:
        return repo.read(path)
    except UnicodeDecodeError:
        return None


def unread_links(
    repo: Repo, *, manifests: bool = False, images: bool = False, iac: bool = False
) -> list[Member]:
    """An UNKNOWN member for each tracked symlink with nothing to read whose name is
    one the check's inventory lists by kind (a manifest, a Dockerfile, an IaC file)."""
    out: list[Member] = []
    for path in repo.unreadable:
        base = _basename(path)
        by_manifest = (
            base in MANIFEST_NAMES
            or bool(_REQ_NAME.fullmatch(base))
            or base.endswith(_MANIFEST_SUFFIX)
        )
        if (
            (manifests and by_manifest)
            or (images and bool(_DOCKERFILE_NAME.fullmatch(base)))
            or (iac and (bool(_IAC_NAME.fullmatch(base)) or bool(_IAC.search(path))))
        ):
            out.append(unknown(path, "symlink", LINK_REASON))
    return out


def _basename(path: str) -> str:
    return path.rsplit("/", 1)[-1]


def _ext(path: str) -> str:
    base = _basename(path)
    return base[base.rfind(".") :].lower() if "." in base else ""


# Manifest inventory: broad by name across ecosystems, one entry per name, no
# parser behind it. Extending it is a one-line change.
MANIFEST_NAMES = frozenset(
    [
        "package.json",
        "deno.json",
        "deno.jsonc",
        "bower.json",
        "pyproject.toml",
        "setup.py",
        "setup.cfg",
        "Pipfile",
        "environment.yml",
        "environment.yaml",
        "conda.yaml",
        "tox.ini",
        "Cargo.toml",
        "go.mod",
        "Gemfile",
        "pom.xml",
        "build.gradle",
        "build.gradle.kts",
        "settings.gradle",
        "libs.versions.toml",
        "build.sbt",
        "composer.json",
        "Package.swift",
        "Podfile",
        "Cartfile",
        "pubspec.yaml",
        "mix.exs",
        "rebar.config",
        "project.clj",
        "deps.edn",
        "stack.yaml",
        "flake.nix",
        "Chart.yaml",
        "conanfile.txt",
        "conanfile.py",
        "vcpkg.json",
        "Brewfile",
        "DESCRIPTION",
        "Project.toml",
        "shard.yml",
        "galaxy.yml",
        "packages.config",
        "Directory.Packages.props",
    ]
)
_MANIFEST_SUFFIX = (
    ".csproj", ".fsproj", ".vbproj", ".gemspec", ".cabal", ".nimble", ".rockspec",
    ".podspec",
)  # fmt: skip
_REQ_NAME = re.compile(r"(?i).*(?:requirements|constraints).*\.(?:txt|in)")
_REQ_DIR = re.compile(r"(?:^|/)requirements/[^/]+\.(?:txt|in)$")
_MANIFEST_MARK = re.compile(
    r"(?mi)^\s*[\[\"']*(?:dev-?|peer|optional|build-)?dependencies\b"
    r"|install_requires|<dependency>|<PackageReference"
)
_PIP_LINE = re.compile(r"[A-Za-z0-9][\w.-]*\s*(?:==|>=|~=|<=|<|>)\s*[0-9]\S*")
_DOCKERFILE_NAME = re.compile(r"(?i)(?:.*[.-])?(?:dockerfile|containerfile)(?:[.-].*)?")
_DOCKER_BODY = re.compile(
    r"(?im)^\s*(?:RUN|CMD|COPY|ADD|ENV|WORKDIR|EXPOSE|ENTRYPOINT|ARG|USER|LABEL)\s"
)
_FROM_LINE = re.compile(r"(?im)^\s*FROM\s+\S+")
# A deny-list, not an allow-list: an inventory is over-inclusive and a file leaves it
# only when its kind provably cannot hold the thing. These kinds cannot hold an image
# or durable state: source code in a general-purpose language (a build or deploy file
# such as `Tiltfile`, `Vagrantfile` or `Earthfile` has no such extension and stays),
# markup, logs and notebooks. Lock files, binaries and licences are `_inert`; prose is
# `_DOC`; tests and fixtures are `_NOT_PRODUCT`.
_CODE_EXT = _SOURCE_EXT + (
    ".swift", ".cs", ".fs", ".vb", ".m", ".mm", ".dart", ".scala", ".lua", ".pl",
    ".pm", ".ex", ".exs", ".erl", ".hs", ".clj", ".zig", ".nim", ".r", ".vue",
    ".svelte", ".html", ".htm", ".xhtml", ".log", ".ipynb",
)  # fmt: skip
# Build and deploy files that are code (a Python fabfile, a Capistrano recipe) or have
# no extension (Tilt, Vagrant, Earthly): the source-code exclusion does not apply.
_BUILD_FILE = re.compile(
    r"(?i)(?:^|/)(?:tiltfile|vagrantfile|earthfile|capfile|rakefile|fabfile\.py|jenkinsfile[\w.-]*"
    r"|config/deploy(?:/[\w.-]+)?\.rb|deploy\.rb)$"
)
_COMMENT = re.compile(r"(?m)^[ \t]*(?:#|//)[^\n]*$")
_SCRIPT_EXT = (".sh", ".bash", ".zsh", ".ksh")
_SCRIPT_NAME = re.compile(r"(?i)(?:^|/)(?:makefile|gnumakefile|justfile|[\w.-]+\.mk)$")
_CI_CONFIG = re.compile(
    r"(?i)(?:^|/)(?:\.gitlab-ci\.ya?ml|\.circleci/config\.ya?ml|bitbucket-pipelines\.ya?ml"
    r"|azure-pipelines[\w.-]*\.ya?ml|cloudbuild[\w.-]*\.ya?ml|\.drone\.ya?ml|\.travis\.ya?ml"
    r"|buildspec[\w.-]*\.ya?ml|\.woodpecker(?:/[\w.-]+)?\.ya?ml|jenkinsfile[\w.-]*"
    r"|skaffold\.ya?ml)$"
)
# Structural image forms, never a bare word: a key (`image:`, `container:`,
# `docker_container:`, `ImageUri:`, `image =`), `.image =`, a JSON `"image":`, a
# `docker://` reference, a Tilt `docker_build(`, a Helm `repository:` with a `tag:`,
# a Kustomize `images:` with `newName`, `newTag` or `digest`, and a `FROM` line.
_IMAGE_STRUCT = re.compile(
    r"(?mi)^[ \t]*(?:-[ \t]+)*[\"']?(?:[a-z0-9_]+\.)*(?:image|container|docker_container"
    r"|docker_image|imageuri|base_image)[\"']?[ \t]*[:=]|\.image[ \t]*=|\"image\"[ \t]*:"
    r"|docker(?:-image)?://|\bdocker_(?:build|compose)\("
    r"|(?<![\w-])--image[= ]|\bset[ \t]+image\b|\bimage[ \t]*=[ \t]*[\"']"
)
_HELM_IMAGE = re.compile(
    r"(?m)^[ \t]*repository[ \t]*:(?s:.*)^[ \t]*tag[ \t]*:"
    r"|^images[ \t]*:(?s:.*)^[ \t]*(?:newName|newTag|digest)[ \t]*:"
)
_FROM_MARK = re.compile(r"(?m)^[ \t]*FROM[ \t]+\S")
_DOCKER_CMD = re.compile(
    r"(?i)\b(?:docker|podman|nerdctl)\s+(?:container\s+)?(?:run|pull|create|build)\b"
    r"|\$\(?\{?(?:DOCKER|docker_bin)\}?\)?\"?\s+(?:run|pull|create|build)\b"
)
# A bare word is enough to inventory a file that is not excluded by kind (UNKNOWN until
# a strict reader fully reads it); the kinds that made words noisy (source, HTML,
# prose, logs, ignore files) are excluded above. Three kinds take structural markers
# only: documentation, eval and test-fixture folders (`docs/`, `evals/`, `tests/`,
# `fixtures/`), which quote what they describe, bot configs, which name ecosystems,
# and dependency manifests, which list packages. A folder is not a kind: `data/`,
# `roles/data/` and `k8s/data/` hold deploy files. A manifest's script values
# (`package.json` `scripts`, `[tool.poe.tasks]`, `composer.json` `scripts`) are command
# text, so commands and dump or mount tools count there.
_IMAGE_WORD = re.compile(
    r"(?i)(?<![a-z0-9])(?:images?|docker|podman|containers?|oci|registry|ghcr\.io"
    r"|quay\.io|docker\.io)(?![a-z0-9])|(?<![a-z0-9])(?:docker|podman)[a-z]*"
)
_DOC_DATA = re.compile(
    r"(?i)(?:^|/)(?:docs?|evals?|tests?|__tests__|fixtures?|__fixtures__|testdata)/"
    r"|(?:^|/)(?:dependabot\.ya?ml|renovate[\w.-]*\.json5?)$"  # bot configs name ecosystems
)


# Keys of a manifest whose values name packages or describe the project, skipped only
# where a manifest keeps them: the top level of a JSON manifest, the `project`,
# `package`, `workspace`, `tool.poetry` (and its `group.*`), `tool.pdm`, `tool.uv`
# and `target.*` tables of a TOML one. A script or task named `version`, `publish` or
# `dependencies` anywhere else (`scripts`, `wireit`, `[tool.poe.tasks]`, ...) is read:
# every other string value is command text, and there is no closed list of the
# places a task runner keeps its tasks.
_MANIFEST_DEPENDENCIES = re.compile(
    r"(?i)^(?:(?:[a-z]+[-_]?)?dependenc\w*(?:-groups)?|packages|dev-packages|features"
    r"|overrides|resolutions|engines|require(?:-dev)?|suggest|conflict|replace|provide"
    r"|imports|requires|requires-python|build-backend)$"
)
_MANIFEST_METADATA = re.compile(
    r"(?i)^(?:name|version|description|license|author|authors|homepage|repository|bugs"
    r"|keywords|main|module|types|files|bin|exports|funding|readme|classifiers|edition"
    r"|publish|\$schema|sources?|index)$"
)
_METADATA_HOMES = frozenset([(), ("project",), ("package",), ("tool", "poetry")])
_DEPENDENCY_HOMES = _METADATA_HOMES | {
    ("workspace",),
    ("workspaces",),
    ("pnpm",),
    ("tool", "pdm"),
    ("tool", "uv"),
}


def _dependency_home(where: tuple[str, ...]) -> bool:
    """Whether a table at `where` is one a manifest keeps its dependency tables in."""
    return (
        where in _DEPENDENCY_HOMES
        or (len(where) == 2 and where[0] == "target")
        or (len(where) == 4 and where[:3] == ("tool", "poetry", "group"))
    )


# Formats that only list packages: no command text.
_DEP_LIST_NAME = re.compile(
    r"(?i)(?:^|/)(?:go\.mod|gemfile|podfile|cartfile|packages\.config|brewfile|pubspec\.yaml"
    r"|[\w.-]*(?:requirements|constraints)[\w.-]*\.(?:txt|in))$|(?:^|/)requirements/[^/]+\.(?:txt|in)$"
)
_CONTINUATION = re.compile(r"\\\r?\n[ \t]*")


def _strings_outside(
    node: Any, out: list[str], key: str = "", where: tuple[str, ...] = ()
) -> None:
    """Each string value outside the non-command keys, led by its own key (a script
    named `backup` is read as one)."""
    if isinstance(node, str):
        out.append(f"{key} {node}")
    elif isinstance(node, dict):
        for name, value in node.items():
            label = str(name)
            # A dependency key holds a table or list of packages where a manifest
            # keeps them; anywhere else, or as a string, it is a command's name.
            if (
                _MANIFEST_DEPENDENCIES.match(label)
                and isinstance(value, (dict, list))
                and _dependency_home(where)
            ) or (where in _METADATA_HOMES and _MANIFEST_METADATA.match(label)):
                continue
            _strings_outside(value, out, label, (*where, label))
    elif isinstance(node, list):
        for value in node:
            _strings_outside(value, out, key, where)


def _json_comments(text: str) -> str:
    """`text` with `//` and `/* */` comments removed outside strings (JSONC)."""
    out: list[str] = []
    i, n, quote = 0, len(text), ""
    while i < n:
        c = text[i]
        if quote:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 1
            elif c == quote:
                quote = ""
        elif c == '"':
            quote = c
            out.append(c)
        elif text.startswith("//", i):
            while i < n and text[i] != "\n":
                i += 1
            continue
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = n if end < 0 else end + 1
        else:
            out.append(c)
        i += 1
    return "".join(out)


def _manifest_commands(path: str, text: str) -> str:
    """The command text of a manifest: every string value of a JSON, JSONC or TOML
    manifest outside the dependency and metadata keys, the whole text of any other
    format (`tox.ini`, `build.gradle`, `pom.xml`) and none for a format that only
    lists packages (requirements, `go.mod`, `Gemfile`). A line continuation is
    joined, so `docker \\` over `run` reads as one command."""
    base = _basename(path)
    if _DEP_LIST_NAME.search(path):
        return ""
    doc: Any = None
    if base.endswith((".json", ".jsonc")):
        try:
            doc = json.loads(_json_comments(text))
        except ValueError:
            return _CONTINUATION.sub(" ", text)
    elif base.endswith(".toml"):
        doc, _ = _toml(text)
        if doc is None:
            return _CONTINUATION.sub(" ", text)
    else:
        return _CONTINUATION.sub(" ", text)
    out: list[str] = []
    _strings_outside(doc, out)
    return _CONTINUATION.sub(" ", "\n".join(out))


def _bare_words_ok(path: str) -> bool:
    return not (
        _DOC_DATA.search(path) or _NOT_PRODUCT.search(path) or _manifest_name(path)
    )


def _is_script(path: str, ext: str, body: str) -> bool:
    return (
        ext in _SCRIPT_EXT
        or bool(_SCRIPT_NAME.search(path))
        or (not ext and body.startswith("#!"))
        or ext in (".service", ".socket")
    )


def _carries_image(path: str, base: str, ext: str, body: str) -> bool:
    """Whether a file may pull an image a build or deploy runs: an image word
    (`image`, `docker`, `podman`, `container`, `oci`, `registry`, `ghcr.io`, ...), an
    `image:`-style key, a `docker run|pull|create|build` command, a `FROM` line, a
    Helm or Kustomize image block, or a CI config by name, in a file kind that is not
    source code, markup, SQL or a log. Comments are not read; documentation, eval data
    need a structural marker, not a word, and a manifest's words are read in its command
    text (see `_manifest_commands`)."""
    if (
        (ext in _CODE_EXT and not _BUILD_FILE.search(path))
        or ext == ".sql"
        or _IGNORE_FILE.search(path)
    ):
        return False
    text = _COMMENT.sub("", body)
    manifest = _manifest_name(path)
    # A manifest's words are read in its command text only, never a package name.
    cmd = _manifest_commands(path, text) if manifest else _CONTINUATION.sub(" ", text)
    return bool(
        _BUILD_FILE.search(path)
        or (manifest and _IMAGE_WORD.search(cmd))
        or (_bare_words_ok(path) and _IMAGE_WORD.search(f"{path}\n{text}"))
        or _CI_CONFIG.search(path)
        or _IMAGE_STRUCT.search(text)
        or _IMAGE_STRUCT.search(cmd)
        or _FROM_MARK.search(text)
        or _HELM_IMAGE.search(text)
        or ((ext != ".json" or manifest) and _DOCKER_CMD.search(cmd))
    )


_IAC_NAME = re.compile(
    r"(?i)(?:.*\.(?:tf|tofu|hcl|bicep)|.*\.(?:tf|tofu)\.json|pulumi(?:\.[\w-]+)?\.ya?ml"
    r"|cdk\.json|kustomization\.ya?ml|helmfile\.ya?ml|chart\.yaml|requirements\.ya?ml)"
)
_IAC_MARK = re.compile(r"AWSTemplateFormatVersion|AWS::Serverless")
# Durable state: the same deny-list, then structural markers, never a bare word
# (`persist`, `backup`, a name such as Maria). IaC keeps the broad resource-name mark,
# since there a name is the declaration.
_STATE_MARK = re.compile(  # IaC: a resource or variable named for a store
    r"(?i)volume|persist|postgres|mysql|maria|mongo|redis|sqlite|\.db\b|bucket"
    r"|backup|pvc|PersistentVolume|dynamo|\brds\b|_rds_|efs_|elasticache|firestore"
    r"|cosmos|sql_|storage_account"
)
_DB_ENGINE = (
    r"(?:postgres\w*|mysql\w*|mariadb|sqlite\w*|mongo\w*|redis|oracle|mssql|sqlserver"
    r"|cockroach\w*|duckdb|pg|couch\w*|cassandra|influx\w*|clickhouse)"
)
_STATE_STRUCT = re.compile(
    r"(?im)new_sqlite_classes|\b(?:d1_databases|kv_namespaces|r2_buckets"
    r"|durable_objects)\b"  # Cloudflare bindings
    r"|^[ \t]*kind[ \t]*:[ \t]*['\"]?(?:PersistentVolume(?:Claim)?|StatefulSet"
    r"|VolumeSnapshot\w*)\b"
    r"|volumeClaimTemplates|persistentVolumeClaim|\bhostPath\b"
    r"|AWSTemplateFormatVersion|\bAWS::[A-Za-z0-9]+::[A-Za-z0-9]+"  # CloudFormation, SAM
    r"|^[ \t]*(?:postgresql|postgres|mysql|mariadb|mongodb|mongo|redis|valkey"
    r"|elasticsearch|cassandra|minio|memcached|rabbitmq)[ \t]*:[ \t]*(?:\{.*)?$"  # Helm
    r"|^[ \t]*(?:-[ \t]+)*image[ \t]*:[ \t]*[\"']?(?:[\w.-]+/)*(?:postgres|postgis"
    r"|timescaledb|mysql|mariadb|mongo|redis|valkey|cassandra|clickhouse|influxdb"
    r"|couchdb|neo4j|minio|elasticsearch|opensearch)\b"  # a database image
    r"|\bname[ \t]*:[ \t]*[\"']?(?:postgresql|mysql(?:-server)?|mariadb(?:-server)?"
    r"|mongodb|redis(?:-server)?)\b"  # a package manager installing a server
    r"|^[ \t]*\[(?:db|database)(?:\.[\w.]+)?\][ \t]*$"
    r"|^[ \t]*(?:-[ \t]+)*(?:[a-z0-9_]+\.)*(?:postgresql_\w+|mysql_\w+|mongodb_\w+"
    r"|docker_volume)[ \t]*:"  # Ansible database and volume modules
    r"|(?:^[ \t]*(?:-[ \t]+)?|[{,][ \t]*)[\"']?(?:volumes|volumeMounts"
    r"|volumeClaimTemplates|mounts|persistence|disks?|databases)[\"']?[ \t]*[:=]"
    r"|[\"'](?:volumes|volumeMounts|volumeClaimTemplates|mounts|persistence|disks?"
    r"|databases)[\"'][ \t]*[:=]"
    r"|^[ \t]*\[+mounts\]+|\bvolume[ \t]+[\"'][\w.-]+[\"'][ \t]*\{|^[ \t]*Volume[ \t]*="
    r"|jdbc:|persistence-unit|<datasource|\bsqlalchemy\.url\b|\bDATABASE_(?:URL|URI|PATH|FILE)\b"
    r"|\b(?:sqlite3?|postgres(?:ql)?|mysql|mariadb|mongodb(?:\+srv)?|rediss?)(?:\+\w+)?:/"
    r"|[\w./~-]\.(?:db|sqlite3?|rdb|duckdb)\b"
    r"|\b(?:adapter|engine|dialect|driver|provider|client|db_?type)[\"']?[ \t]*[:=][ \t]*"
    r"[\"']?" + _DB_ENGINE + r"\b"
    r"|\b(?:data_?directory|datadir|dbpath|appendonly)\b|\bpg_ctl\b"
    r"|\b(?:redis-server|mongod|mysqld)\b"
)
# `_` separates words here (`docker_volume`, `s3_bucket`, `DATABASE_URL`).
_STATE_WORD = re.compile(
    r"(?i)(?<![a-z0-9])(?:postgres[a-z]*|mysql[a-z]*|mariadb|mongo[a-z]*|redis|valkey"
    r"|sqlite[a-z0-9]*|cassandra|elasticsearch|opensearch|clickhouse|influx[a-z]*"
    r"|etcd|minio|s3|dynamodb|rds|volumes?|persistent[a-z]*|statedirectory|borg[a-z]*"
    r"|restic|litestream|rclone|pg_dump[a-z]*|mysqldump|mongodump|backups?|snapshots?"
    r"|databases?|pg(?:host|database|user|password|port|service)"
    r"|db_(?:host|name|user|port|password|url))(?![a-z0-9])"
)
_SQL_DDL = re.compile(
    r"(?i)\b(?:CREATE|ALTER|DROP)[ \t]+(?:UNIQUE[ \t]+|OR[ \t]+REPLACE[ \t]+)?"
    r"(?:TABLE|INDEX|VIEW|SCHEMA|DATABASE|SEQUENCE|TYPE|EXTENSION)\b"
)
# A committed copy of a file by another name (`alembic.ini.example`) is the same file.
_VARIANT = r"(?:\.(?:example|sample|dist|template))?$"
# Tools that exist to manage a database: evidence of one by their file name alone.
_STATE_TOOL_NAME = re.compile(
    r"(?i)(?:^|/)(?:alembic\.ini|flyway\.(?:conf|toml)|liquibase\.properties"
    r"|knexfile\.\w+|drizzle\.config\.\w+|ormconfig\.\w+|\.sequelizerc|schema\.prisma"
    r"|sqitch\.conf|dbmate\.\w+|goose\.\w+|atlas\.hcl|diesel\.toml"
    r"|kysely\.config\.\w+|mikro-orm\.config\.\w+|migrate-mongo-config\.\w+)" + _VARIANT
)
_STATE_CONF_NAME = re.compile(
    r"(?i)(?:^|/)(?:redis|valkey|sentinel|postgresql|pg_hba|mongod?|my|mysqld?|etcd"
    r"|litestream|litefs)[\w.-]*\.(?:conf|cnf|ya?ml|ini)"
    + _VARIANT
    + r"|(?:^|/)supabase/config\.toml"
    + _VARIANT
)
# A database's own file by extension (the file may be binary, so the name is all
# there is to read), and a folder a schema or its data lives in, whatever the file.
_STATE_FILE = re.compile(
    r"(?i)\.(?:db|sqlite3?|rdb|duckdb|mdb|accdb|realm|ldb|aof)(?:-wal|-shm|-journal)?$"
)
_STATE_FOLDER = re.compile(
    r"(?i)(?:^|/)(?:migrations?|migrate|schema|seeds?|seeders?)/"
)
# A database driver or ORM named as a dependency of a manifest (a name is not a
# command, but an application that depends on one keeps its state in a store).
_DB_DRIVER = re.compile(
    r"(?i)(?<![a-z0-9])(?:psycopg\w*|asyncpg|pg(?:-[\w-]+)?|pgx|pq|postgres\w*|mysql[\w-]*"
    r"|pymysql|mariadb\w*|sqlalchemy\w*|sqlmodel|sqlx\w*|sqlite[\w-]*|rusqlite|aiosqlite"
    r"|better-sqlite3|mongo\w*|pymongo|motor|redis[\w-]*|ioredis|valkey\w*|@prisma/client"
    r"|prisma|knex|kysely|drizzle[\w-]*|typeorm|sequelize\w*|mikro-orm|mongoose|diesel\w*"
    r"|gorm|activerecord|django|peewee|tortoise-orm|ecto\w*|cassandra[\w-]*"
    r"|elasticsearch\w*|clickhouse[\w-]*|influx\w*|dynamodb\w*|duckdb|etcd\w*|boltdb|bbolt"
    r"|badger|leveldb|rocksdb)(?![a-z0-9])"
)
_CRON_PATH = re.compile(
    r"(?i)(?:^|/)(?:cron\.d/|crontab$|cron\.(?:daily|hourly|weekly|monthly)/)"
)
_CRON_BACKUP = re.compile(r"(?i)backup|dump|snapshot|rsync|restic|borg|sync")
_UNIT_STATE = re.compile(r"(?m)^\s*StateDirectory\s*=")
_DOCKER_VOLUME = re.compile(r"(?mi)^\s*VOLUME\b")
_CONTAINER_MOUNT = re.compile(
    r"(?i)\b(?:docker|podman|nerdctl)\b[^\n]*?[ \t](?:-v|--volume|--mount)\b"
)
_STORE_TOOL = re.compile(
    r"(?i)\b(?:pg_dump(?:all)?|pg_basebackup|pg_restore|mysqldump|mariadb-dump|mongodump"
    r"|mongorestore|redis-cli|sqlite3|litestream|restic|borgmatic|borg|kopia|duplicity"
    r"|velero|pgbackrest|wal-g)\b|VACUUM\s+INTO|docker\s+volume\b"
)
_TRANSFER_TOOL = re.compile(
    r"(?i)\b(?:rsync|rclone|aws\s+s3|gsutil|s3cmd|scp|cp|ditto|tar|mv)\b"
)
_BACKUP_NAME = re.compile(r"(?i)backup|restore|snapshot|dump")


def _declares_state(path: str, base: str, ext: str, body: str) -> bool:
    """Whether a file may declare durable state (an UNKNOWN until read).

    A database tool's own file name (`knexfile.js`, `alembic.ini`), a database file
    (`.db`, `.sqlite3`, `.rdb`, ...) and any file in a `migrations`, `migrate`,
    `schema` or `seeds` folder are inventoried before any kind is excluded. Not inventoried, by kind: source code, markup and logs; ignore files (they list
    paths not to track); timer units (a schedule, no `[Service]`); Compose files (the
    parser decides, see `runbook_current`). Every other file is inventoried when it
    names a datastore or backup tool as a word (`postgres`, `redis`, `s3`, `volume`,
    `backup`, `database`, `restic`, ...) or holds a structural marker (a mount, claim,
    binding, `StateDirectory=`, `VOLUME`, a database URL, path or `adapter:`, a
    database server's own config, a cron backup, a dump tool, a container started
    with `-v`); SQL by any DDL. Documentation, eval data and dependency manifests
    take the structural markers only."""
    if _STATE_TOOL_NAME.search(path) or _STATE_FILE.search(path):
        # By name, whatever the kind: a `knexfile.js` is source and still a database's.
        return True
    if _STATE_FOLDER.search(path):
        return True  # migrations and seeds in any language
    if (
        _manifest_name(path)
        and not _DOC_DATA.search(path)
        and _DB_DRIVER.search(_COMMENT.sub("", body))
    ):
        return True  # an application that depends on a database driver has a store
    build = bool(_BUILD_FILE.search(path))
    if (ext in _CODE_EXT and not build) or _IGNORE_FILE.search(path) or ext == ".timer":
        return False
    if _COMPOSE.match(path):
        return False
    if _IAC.search(path):
        return bool(_STATE_MARK.search(body))
    if build or _IAC_NAME.fullmatch(base):
        # Pulumi, CDK, Helm, Kustomize, CloudFormation and build files: the resources
        # are in a format (or source) this check does not read.
        return True
    text = _COMMENT.sub("", body)
    manifest = _manifest_name(path)
    # A manifest's command text is its script values, never a dependency name.
    cmd = _manifest_commands(path, text) if manifest else _CONTINUATION.sub(" ", text)
    commands = (
        _is_script(path, ext, body)
        or manifest
        or bool(
            _WORKFLOW.match(path) or _CI_CONFIG.search(path) or _CRON_PATH.search(path)
        )
    )
    if ext == ".sql":
        return bool(_SQL_DDL.search(text))
    if ext == ".volume" or _STATE_CONF_NAME.search(path):
        return True
    if _CRON_PATH.search(path) and _CRON_BACKUP.search(text):
        return True
    return bool(
        (_bare_words_ok(path) and _STATE_WORD.search(f"{path}\n{text}"))
        or (manifest and _STATE_WORD.search(cmd))
        or _STATE_STRUCT.search(f"{path}\n{text}")
        or _UNIT_STATE.search(text)
        or (_DOCKERFILE_NAME.fullmatch(base) and _DOCKER_VOLUME.search(text))
        or (commands and (_STORE_TOOL.search(cmd) or _CONTAINER_MOUNT.search(cmd)))
        or (commands and _BACKUP_NAME.search(base) and _TRANSFER_TOOL.search(cmd))
    )


_IGNORE_FILE = re.compile(r"(?:^|/)\.[\w.-]*ignore$")
_HEALTH_NAME = re.compile(
    r"(?i)compose|dockerfile|containerfile|procfile|\.service$|\.socket$|\.nomad"
    r"|fly\.toml|render\.ya?ml|app\.ya?ml|supervisor|ecosystem\.config|\.plist$"
    r"|serverless|wrangler|Chart\.yaml|stack\.ya?ml"
)
_HEALTH_MARK = re.compile(
    r"(?im)^\s*kind:\s*\S|^\s*(?:services|containers|processes)\s*:"
    r"|ExecStart\s*=|^\s*(?:ENTRYPOINT|CMD)\b"
)
_BOT_CONFIG = re.compile(
    r"(?:^|/)(?:dependabot\.ya?ml|renovate[\w.-]*\.json5?|\.renovaterc[\w.-]*)$"
)
_FAIL_NAME = re.compile(r"(?i)cron|\.timer$|schedul")
_FAIL_MARK = re.compile(
    r"(?i)\bcron|schedule|OnCalendar|@(?:every|hourly|daily|weekly|monthly|yearly"
    r"|annually|reboot)\b|(?m:^\s*(?:[\d*/,-]+\s+){4}[\d*/,-]+\s+\S)"
    r"|[\"'](?:[\d*/,-]+\s+){4}[\d*/,-]+[\"']"
)
_ENV_MARK = re.compile(
    r"(?i)environ|getenv|dotenv|(?<![a-z])env(?![a-z])"
    r"|basesettings|pydantic.settings|decouple|dynaconf|viper|figment|envy\b|convict|nconf"
)
_ENV_DOLLAR = re.compile(r"\$\{?[A-Za-z_]")


@dataclass
class Census:
    """Over-inclusive inventories, one pass over the tracked files (not tests,
    vendored code, binaries or lock files; prose only by name for manifests)."""

    manifests: list[str] = field(default_factory=list)
    dockerfiles: list[str] = field(default_factory=list)
    images: list[str] = field(default_factory=list)
    iac: list[str] = field(default_factory=list)
    state: list[str] = field(default_factory=list)
    health: list[str] = field(default_factory=list)
    failure: list[str] = field(default_factory=list)
    env: list[str] = field(default_factory=list)


def _manifest_name(path: str) -> bool:
    base = _basename(path)
    return (
        base in MANIFEST_NAMES
        or bool(_REQ_NAME.fullmatch(base))
        or base.endswith(_MANIFEST_SUFFIX)
        or bool(_REQ_DIR.search(path))
    )


def census(repo: Repo) -> Census:
    cached = getattr(repo, "_census", None)
    if cached is not None:
        return cast(Census, cached)
    c = Census()
    for path in repo.tracked:
        base, ext = _basename(path), _ext(path)
        by_name = _manifest_name(path)
        # A manifest is inventoried whatever its name or folder says about tests, and
        # so is a Dockerfile or Compose file (CI builds `tests/Dockerfile`); only
        # vendored code is somebody else's.
        built = bool(_DOCKERFILE_NAME.fullmatch(base) or _COMPOSE.match(path))
        if _inert(path):
            continue
        if _NOT_PRODUCT.search(path) and not (
            (by_name or built) and not _VENDORED.search(path)
        ):
            # Test and fixture files are in no other inventory, but a structural
            # marker in one (a `volumes:` list, an `image:` key) still counts.
            if not _VENDORED.search(path) and not _DOC.search(path):
                tbody = _read(repo, path) or ""
                if (
                    not _COMPOSE.match(path)
                    and not _WORKFLOW.match(path)
                    and _carries_image(path, base, ext, tbody)
                ):
                    c.images.append(path)
                if _declares_state(path, base, ext, tbody):
                    c.state.append(path)
            continue
        text = _read(repo, path)
        body = text or ""
        if by_name:
            c.manifests.append(path)
        elif base == "CMakeLists.txt":
            if re.search(r"FetchContent|find_package", body):
                c.manifests.append(path)
        elif ext in (".txt", ".in", ".pip") or not ext:
            if (
                sum(bool(_PIP_LINE.fullmatch(s.strip())) for s in body.splitlines())
                >= 2
            ):
                c.manifests.append(path)
        elif ext in (
            (".toml", ".json", ".yaml", ".yml", ".cfg", ".xml", ".ini")
        ) and _MANIFEST_MARK.search(body):
            c.manifests.append(path)
        if _DOC.search(path):
            # Prose is in no other inventory; a `requirements.txt` is a manifest, and
            # the database driver it names is state evidence.
            if by_name and _declares_state(path, base, ext, body):
                c.state.append(path)
            continue
        if _DOCKERFILE_NAME.fullmatch(base) or (
            (not ext or ext not in _TEXT_EXT)
            and _FROM_LINE.search(body)
            and _DOCKER_BODY.search(body)
        ):
            c.dockerfiles.append(path)
        elif (
            not _COMPOSE.match(path)
            and not _WORKFLOW.match(path)
            and _carries_image(path, base, ext, body)
        ):
            c.images.append(path)
        if _IAC_NAME.fullmatch(base) or (
            ext in (".yaml", ".yml", ".json", ".template") and _IAC_MARK.search(body)
        ):
            c.iac.append(path)
        source = path.lower().endswith(_SOURCE_EXT)
        if _declares_state(path, base, ext, body):
            c.state.append(path)
        if _HEALTH_NAME.search(base) or (not source and _HEALTH_MARK.search(body)):
            c.health.append(path)
        # A Dependabot or Renovate schedule is the bot's, not a job of this repo's
        # (ng-29): nothing here runs and nothing can fail unnoticed.
        if not _BOT_CONFIG.search(path) and (
            _FAIL_NAME.search(base) or _FAIL_MARK.search(body)
        ):
            c.failure.append(path)
        plain = "\n".join(s for s in body.splitlines() if not s.startswith("#!"))
        shellish = (
            ext in (".sh", ".bash")
            or path in c.dockerfiles
            or bool(_COMPOSE.match(path) or _WORKFLOW.match(path))
        )
        if _ENV_MARK.search(plain) or (shellish and _ENV_DOLLAR.search(plain)):
            c.env.append(path)
    repo._census = c  # type: ignore[attr-defined]
    return c


# ---------------------------------------------------------------- TOML (3.11+)

try:  # pyright is pinned to 3.9: the module is looked up by name
    _tomllib: ModuleType | None = importlib.import_module("tomllib")
except ImportError:
    _tomllib = None
NO_TOML = "Needs Python 3.11 to read TOML"


def _toml(text: str) -> tuple[dict[str, Any] | None, str]:
    if _tomllib is None:
        return None, NO_TOML
    try:
        return _tomllib.loads(text), ""
    except ValueError as err:
        return None, f"not valid TOML ({str(err)[:60]})"


_DEP_KEY = re.compile(
    r"(?i)dependenc|(?:sources|overrides|resolutions|constraints)"
    r"|^(?:requires|deps?|requirements)$"
)


def _marker_keys(
    node: Any, consumed: Callable[[tuple[str, ...]], bool], path: tuple[str, ...] = ()
) -> list[str]:
    """Dotted paths of every key that matches the dependency marker and is not on a
    consumed path: a construct the reader has no rule for (total consumption)."""
    out: list[str] = []
    if isinstance(node, dict):
        for key, value in node.items():
            here = (*path, str(key))
            if consumed(here):
                continue
            if _DEP_KEY.search(str(key)):
                out.append(".".join(here))
            out += _marker_keys(value, consumed, here)
    return out


# --------------------------------------------------------- dependency specs

# node-semver range grammar (docs: github.com/npm/node-semver, "Range Grammar").
_NP = (
    r"v?(?:\d+|[xX*])(?:\.(?:\d+|[xX*])){0,2}(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?"
)
_NOP = r"(?:\^|~>?|<=|>=|<|>|=)"
_NSET = rf"(?:{_NOP}?\s*{_NP})(?:\s+{_NOP}?\s*{_NP})*"
_NALT = rf"(?:{_NP}\s+-\s+{_NP}|{_NSET})?"
_NRANGE = re.compile(rf"\s*{_NALT}\s*(?:\|\|\s*{_NALT}\s*)*")
_NCMP = re.compile(rf"({_NOP})?\s*({_NP})")
_WILD = re.compile(r"v?[xX*]")
_NPM_BLOCKS = (
    "dependencies",
    "devDependencies",
    "peerDependencies",
    "optionalDependencies",
)
# Keys of package.json that name packages and carry no range.
_NPM_NO_RANGE = frozenset(
    [
        "peerDependenciesMeta",
        "dependenciesMeta",
        "bundledDependencies",
        "bundleDependencies",
    ]
)
_SHA40 = re.compile(r"[0-9a-f]{40}")
_NPM_GIT = re.compile(
    r"(?:git\+[a-z]+://|git://|git@|github:|gitlab:|bitbucket:|gist:)\S*"
    r"|[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:#\S*)?"
)


def _npm_alt(alt: str) -> str:
    alt = alt.strip()
    if not alt:
        return BAD  # an empty range matches every version
    if re.fullmatch(rf"{_NP}\s+-\s+{_NP}", alt):
        upper = re.split(r"\s+-\s+", alt)[1]
        return BAD if _WILD.match(upper) else GOOD
    for op, partial in _NCMP.findall(alt):
        # An upper bound: a caret, tilde, `=`, `<`, `<=` or a bare version, on a
        # partial whose major number is not a wildcard (`1.x` is bounded).
        if op in ("", "^", "~", "~>", "=", "<", "<=") and not _WILD.match(partial):
            return GOOD
    return BAD


def npm_state(spec: Any) -> tuple[str, str]:
    """GOOD, BAD or UNKNOWN for one npm dependency value, with the reason."""
    if not isinstance(spec, str):
        return UNKNOWN, "a value that is not a string"
    text = spec.strip()
    if re.match(r"(?:workspace|file|link):|\.{1,2}/", text):
        return GOOD, ""
    alias = re.fullmatch(r"npm:((?:@[^/@\s]+/)?[^@\s/]+)(?:@(.*))?", text)
    if alias:
        if alias.group(2) is None:
            return UNKNOWN, "npm: alias with no range"
        return npm_state(alias.group(2))
    if _NRANGE.fullmatch(text):
        alts = text.split("||")
        if all(_npm_alt(a) == GOOD for a in alts):
            return GOOD, ""
        return BAD, f"{text or 'empty'!r} has no upper bound"
    if re.match(r"https?://", text):
        return UNKNOWN, "tarball URL"
    if _NPM_GIT.fullmatch(text):
        _, _, frag = text.partition("#")
        if _SHA40.fullmatch(frag):
            return GOOD, ""
        if frag.startswith("semver:"):
            return npm_state(frag[7:])
        return BAD, "git spec with no pinned commit"
    if re.fullmatch(r"[A-Za-z][A-Za-z0-9._-]*", text):
        return BAD, f"dist-tag {text!r} moves with the publisher"
    return UNKNOWN, "a spec this check does not read"


def strict_json(text: str) -> Any:
    """JSON with no key given twice: the reader never guesses which one a tool takes."""
    return json.loads(text, object_pairs_hook=_contract.once_each)


def read_package_json(path: str, text: str) -> list[Member]:
    try:
        doc = strict_json(text)
    except ValueError:
        return [unknown(path, "package.json", "not valid JSON")]
    if not isinstance(doc, dict):
        return [unknown(path, "package.json", "not a JSON object")]
    out: list[Member] = []
    for block in _NPM_BLOCKS:
        if block not in doc:
            continue
        deps = doc[block]
        if not isinstance(deps, dict):
            out.append(unknown(path, block, "not an object"))
            continue
        for name, spec in deps.items():
            state, why = npm_state(spec)
            out.append(_member(path, f"{block}.{name} {spec!r}", state, why))
    consumed = set(_NPM_BLOCKS) | _NPM_NO_RANGE
    for key in _marker_keys(doc, lambda p: len(p) == 1 and p[0] in consumed):
        out.append(unknown(path, key, "a dependency key this check has no rule for"))
    return out


def _member(path: str, label: str, state: str, why: str, sev: str = "low") -> Member:
    if state == GOOD:
        return good(path, label)
    return bad(path, label, why, sev) if state == BAD else unknown(path, label, why)


# PEP 508 / PEP 440 (packaging.python.org specifications), by fullmatch.
_PNAME = r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?"
_POP = r"(?:===|==|~=|!=|<=|>=|<|>)"
_PCLAUSE = rf"{_POP}\s*[A-Za-z0-9*+!._-]+"
_PSPEC = rf"{_PCLAUSE}(?:\s*,\s*{_PCLAUSE})*"
_PEP508 = re.compile(
    rf"({_PNAME})\s*(?:\[[^\]]*\])?\s*(?:\(\s*({_PSPEC})\s*\)|({_PSPEC}))?\s*(?:;.*)?"
)
_PEP508_URL = re.compile(rf"({_PNAME})\s*(?:\[[^\]]*\])?\s*@\s*(\S+)\s*(?:;.*)?")
_VCS_URL = re.compile(r"(?:git|hg|svn|bzr)\+\S+")


def _vcs_state(url: str) -> tuple[str, str, bool]:
    if re.search(r"@[0-9a-f]{40}(?:#\S*)?$", url):
        return GOOD, "", True
    return BAD, "a VCS reference with no pinned commit", False


# PEP 508 environment markers: variables and operators by the specification.
_MARKER_VARS = frozenset(
    ["python_version", "python_full_version", "os_name", "sys_platform",
     "platform_release", "platform_system", "platform_version", "platform_machine",
     "platform_python_implementation", "implementation_name",
     "implementation_version", "extra", "os.name", "sys.platform", "platform.version",
     "platform.machine", "platform.python_implementation", "python_implementation"]
)  # fmt: skip
_MARKER_TOKEN = re.compile(
    r"\s*(?:(?P<lp>\()|(?P<rp>\))|(?P<bool>(?:and|or)(?![\w.]))"
    r"|(?P<op>not\s+in(?![\w.])|in(?![\w.])|===|==|~=|!=|<=|>=|<|>)"
    r"|(?P<str>\"[^\"]*\"|'[^']*')|(?P<var>[A-Za-z_][\w.]*))"
)


def marker_valid(text: str) -> bool:
    """`text` is a PEP 508 marker: `var op value` atoms joined by and/or, grouped."""
    tokens: list[tuple[str, str]] = []
    i = 0
    while text[i:].strip():
        found = _MARKER_TOKEN.match(text, i)
        if not found or found.end() == i:
            return False
        kind = found.lastgroup or ""
        tokens.append((kind, found.group(kind)))
        i = found.end()
    pos = 0

    def value() -> bool:
        nonlocal pos
        if pos < len(tokens) and (
            tokens[pos][0] == "str"
            or (tokens[pos][0] == "var" and tokens[pos][1] in _MARKER_VARS)
        ):
            pos += 1
            return True
        return False

    def atom() -> bool:
        nonlocal pos
        if pos < len(tokens) and tokens[pos][0] == "lp":
            pos += 1
            if not expr() or pos >= len(tokens) or tokens[pos][0] != "rp":
                return False
            pos += 1
            return True
        if not value() or pos >= len(tokens) or tokens[pos][0] != "op":
            return False
        pos += 1
        return value()

    def and_expr() -> bool:
        nonlocal pos
        if not atom():
            return False
        while pos < len(tokens) and tokens[pos] == ("bool", "and"):
            pos += 1
            if not atom():
                return False
        return True

    def expr() -> bool:
        nonlocal pos
        if not and_expr():
            return False
        while pos < len(tokens) and tokens[pos] == ("bool", "or"):
            pos += 1
            if not and_expr():
                return False
        return True

    return expr() and pos == len(tokens)


def pep508_member(path: str, label: str, line: str, base: str = "") -> Member:
    """One PEP 508 requirement. GOOD needs `==`, `===`, `~=`, `<` or `<=`; none or
    only `>`, `>=`, `!=` is BAD; a direct URL is read only for a VCS commit."""
    text = line.strip()
    marker = text.partition(";")
    if marker[1] and not marker_valid(marker[2]):
        return unknown(path, label, "an environment marker that is not valid")
    url = _PEP508_URL.fullmatch(text)
    if url:
        if _VCS_URL.fullmatch(url.group(2)):
            state, why, exact = _vcs_state(url.group(2))
            return Member(
                path, label, state, why, "low" if state == BAD else None, exact
            )
        return unknown(path, label, "archive URL requirement")
    found = _PEP508.fullmatch(text)
    if not found:
        return unknown(path, label, "a requirement this check does not read")
    spec = found.group(2) or found.group(3) or ""
    ops = re.findall(_POP, spec)
    if any(op in ("===", "==", "~=", "<", "<=") for op in ops):
        exact = any(op in ("===", "==") for op in ops) and "*" not in spec
        return good(path, label, exact=exact)
    return bad(path, label, f"{spec or 'no version specifier'} has no upper bound")


_REQ_IGNORED_VALUE = re.compile(
    r"(?:-i|--index-url|--extra-index-url|-f|--find-links|--trusted-host"
    r"|--no-binary|--only-binary)(?:\s+|=)\S+"
)
_REQ_IGNORED_FLAG = re.compile(r"--pre|--prefer-binary|--require-hashes")


def _logical_lines(text: str) -> list[tuple[int, str]]:
    out: list[tuple[int, str]] = []
    buf: str | None = None
    start = 0
    for n, raw in enumerate(text.splitlines(), 1):
        if buf is None:
            start, buf = n, ""
        line = raw.rstrip()
        if line.endswith("\\"):
            buf += line[:-1] + " "
            continue
        out.append((start, buf + line))
        buf = None
    if buf is not None:
        out.append((start, buf))
    return out


def _local_dir(repo: Repo, folder: str, target: str) -> bool:
    there = posixpath.normpath(posixpath.join(folder, target))
    prefix = "" if there == "." else there + "/"
    return any(t.startswith(prefix) for t in repo.tracked)


def read_requirements(repo: Repo, path: str, text: str) -> list[Member]:
    """The pip requirements-file format: one member per requirement. An option
    outside the closed ignore list, and any line not understood, is UNKNOWN."""
    folder = posixpath.dirname(path)
    out: list[Member] = []
    for n, joined in _logical_lines(text):
        line = re.sub(r"(?:^|\s)#.*$", "", joined)
        line = re.sub(r"\s--hash[= ]\S+", "", line).strip()
        if not line:
            continue
        label = f"line {n}: {line}"
        if line.startswith("-"):
            ref = re.fullmatch(
                r"(?:-r|--requirement|-c|--constraint)\s*=?\s*(\S+)", line
            )
            edit = re.fullmatch(r"(?:-e|--editable)\s*=?\s*(\S+)", line)
            if ref:
                there = posixpath.normpath(posixpath.join(folder, ref.group(1)))
                known = there in census(repo).manifests
                out.append(
                    good(path, label, exact=True)
                    if known
                    else unknown(path, label, "includes a file this check cannot read")
                )
            elif edit:
                out.append(
                    _requirement_target(repo, path, folder, label, edit.group(1))
                )
            elif not (
                _REQ_IGNORED_VALUE.fullmatch(line) or _REQ_IGNORED_FLAG.fullmatch(line)
            ):
                out.append(unknown(path, label, "an option this check does not read"))
            continue
        out.append(_requirement_target(repo, path, folder, label, line))
    return out


def _requirement_target(
    repo: Repo, path: str, folder: str, label: str, target: str
) -> Member:
    if re.fullmatch(r"\.{1,2}(?:/\S*)?", target):
        if _local_dir(repo, folder, target):
            return good(path, label, exact=True)
        return unknown(path, label, "a local path that is not a tracked directory")
    if _VCS_URL.fullmatch(target):
        state, why, exact = _vcs_state(target)
        return Member(path, label, state, why, "low" if state == BAD else None, exact)
    return pep508_member(path, label, target)


# Cargo's requirement syntax (doc.rust-lang.org/cargo, "Specifying dependencies")
# and the Poetry forms that share it.
_CP = r"(?:\d+|[xX*])(?:\.(?:\d+|[xX*])){0,2}(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?"
_CCMP = re.compile(rf"(\^|~=?|==?|<=|>=|<|>)?\s*({_CP})")
_CREQ = re.compile(
    rf"\s*(?:\^|~=?|==?|<=|>=|<|>)?\s*{_CP}(?:\s*,\s*(?:\^|~=?|==?|<=|>=|<|>)?\s*{_CP})*\s*"
)


def cargo_state(spec: str, *, poetry: bool = False) -> tuple[str, str]:
    text = spec.strip()
    if text == "":
        return BAD, "no version requirement"
    if not _CREQ.fullmatch(text):
        return UNKNOWN, "a requirement this check does not read"
    parts = _CCMP.findall(text)
    if not poetry and any(op in ("~=", "==") for op, _ in parts):
        return UNKNOWN, "an operator Cargo does not have"
    for op, partial in parts:
        if op in ("", "^", "~", "~=", "=", "==", "<", "<=") and not _WILD.match(
            partial
        ):
            return GOOD, ""
    return BAD, f"{text!r} has no upper bound"


def _crate_members(
    path: str, label: str, value: Any, *, poetry: bool, workspace_ok: bool
) -> list[Member]:
    def one(spec: Any) -> Member:
        if not isinstance(spec, str):
            return unknown(path, label, "a version that is not a string")
        state, why = cargo_state(spec, poetry=poetry)
        return _member(path, f"{label} {spec!r}", state, why)

    if isinstance(value, str):
        return [one(value)]
    if isinstance(value, list):
        if (
            poetry
            and value
            and all(
                isinstance(v, dict) and isinstance(v.get("version"), str) for v in value
            )
        ):
            return [one(v["version"]) for v in value]
        return [unknown(path, label, "a list of constraints this check does not read")]
    if not isinstance(value, dict):
        return [unknown(path, label, "a dependency value this check does not read")]
    if "path" in value:
        return [good(path, label)]
    if value.get("workspace") is True:
        if workspace_ok:
            return [good(path, label)]
        return [unknown(path, label, "workspace root is not a tracked Cargo.toml")]
    if "git" in value:
        if isinstance(value.get("rev"), str) and value["rev"]:
            return [good(path, label)]
        return [bad(path, label, "git dependency with no rev")]
    if "url" in value:
        return [unknown(path, label, "url dependency")]
    if "version" in value:
        return [one(value["version"])]
    return [unknown(path, label, "a table shape this check does not read")]


def _cargo_workspace_root(repo: Repo, path: str) -> bool:
    folder = posixpath.dirname(path)
    while True:
        cand = posixpath.join(folder, "Cargo.toml") if folder else "Cargo.toml"
        if cand in repo.tracked:
            doc, _ = _toml(repo.read(cand))
            if doc is not None and isinstance(doc.get("workspace"), dict):
                return True
        if not folder:
            return False
        folder = posixpath.dirname(folder)


_CARGO_TABLES = ("dependencies", "dev-dependencies", "build-dependencies")


_NO_RULE = "a table or key this check has no rule for"
# The keys Cargo.toml's reference gives at the top level and under `[workspace]`;
# the dependency tables, `patch`, `replace` and `target` are read, the rest hold no
# dependency.
_CARGO_TOP = frozenset(
    ["package", "lib", "bin", "example", "test", "bench", "features", "badges",
     "lints", "profile", "cargo-features", "hints", "workspace", "patch", "replace",
     "target", *_CARGO_TABLES]
)  # fmt: skip
_CARGO_WORKSPACE = frozenset(
    ["members", "exclude", "default-members", "resolver", "package", "dependencies",
     "lints", "metadata"]
)  # fmt: skip


def read_cargo(repo: Repo, path: str, text: str) -> list[Member]:
    doc, why = _toml(text)
    if doc is None:
        return [unknown(path, "Cargo.toml", why)]
    ws = _cargo_workspace_root(repo, path)
    out: list[Member] = []

    def table(label: str, deps: Any) -> None:
        if not isinstance(deps, dict):
            out.append(unknown(path, label, "not a table"))
            return
        for name, value in deps.items():
            out.extend(
                _crate_members(
                    path, f"{label}.{name}", value, poetry=False, workspace_ok=ws
                )
            )

    for key in _CARGO_TABLES:
        if key in doc:
            table(key, doc[key])
    target = doc.get("target")
    if isinstance(target, dict):
        for cfg, tbl in target.items():
            for key in _CARGO_TABLES:
                if isinstance(tbl, dict) and key in tbl:
                    table(f"target.{cfg}.{key}", tbl[key])
    workspace = doc.get("workspace")
    if isinstance(workspace, dict):
        if "dependencies" in workspace:
            table("workspace.dependencies", workspace["dependencies"])
        for key in sorted(set(workspace) - _CARGO_WORKSPACE):
            out.append(unknown(path, f"workspace.{key}", _NO_RULE))
    elif workspace is not None:
        out.append(unknown(path, "workspace", "not a table"))
    patch = doc.get("patch")
    if isinstance(patch, dict):
        for source, deps in patch.items():
            table(f"patch.{source}", deps)
    elif patch is not None:
        out.append(unknown(path, "patch", "not a table"))
    if "replace" in doc:
        table("replace", doc["replace"])
    if isinstance(target, dict):
        for cfg, tbl in target.items():
            if not isinstance(tbl, dict):
                out.append(unknown(path, f"target.{cfg}", "not a table"))
                continue
            for key in sorted(set(tbl) - set(_CARGO_TABLES)):
                out.append(unknown(path, f"target.{cfg}.{key}", _NO_RULE))
    elif target is not None:
        out.append(unknown(path, "target", "not a table"))
    for key in sorted(set(doc) - _CARGO_TOP):
        out.append(unknown(path, key, _NO_RULE))

    def consumed(p: tuple[str, ...]) -> bool:
        return (
            p in {(k,) for k in _CARGO_TABLES}
            or p == ("workspace", "dependencies")
            or (len(p) == 3 and p[0] == "target" and p[2] in _CARGO_TABLES)
            or p[0] in ("patch", "replace")
        )

    for key in _marker_keys(doc, consumed):
        out.append(unknown(path, key, _NO_RULE))
    return out


def _pep_list(path: str, label: str, items: Any, groups: bool = False) -> list[Member]:
    if not isinstance(items, list):
        return [unknown(path, label, "not a list")]
    out: list[Member] = []
    for item in items:
        if isinstance(item, str):
            out.append(pep508_member(path, f"{label}: {item}", item))
        elif groups and isinstance(item, dict) and set(item) == {"include-group"}:
            continue  # a group included by name: that group is read in its own right
        else:
            out.append(unknown(path, label, "an entry this check does not read"))
    return out


def read_pyproject(repo: Repo, path: str, text: str) -> list[Member]:
    doc, why = _toml(text)
    if doc is None:
        return [unknown(path, "pyproject.toml", why)]
    out: list[Member] = []
    project = doc.get("project")
    if isinstance(project, dict):
        dynamic = project.get("dynamic")
        if dynamic is not None and (
            not isinstance(dynamic, list)
            or {"dependencies", "optional-dependencies"} & set(map(str, dynamic))
        ):
            out.append(unknown(path, "project.dynamic", "dependencies are dynamic"))
        if "dependencies" in project:
            out += _pep_list(path, "project.dependencies", project["dependencies"])
        optional = project.get("optional-dependencies")
        if isinstance(optional, dict):
            for group, items in optional.items():
                out += _pep_list(path, f"project.optional-dependencies.{group}", items)
        elif optional is not None:
            out.append(unknown(path, "project.optional-dependencies", "not a table"))
    groups = doc.get("dependency-groups")
    if isinstance(groups, dict):
        for group, items in groups.items():
            out += _pep_list(path, f"dependency-groups.{group}", items, True)
    elif groups is not None:
        out.append(unknown(path, "dependency-groups", "not a table"))
    tool = doc.get("tool")
    poetry = tool.get("poetry") if isinstance(tool, dict) else None
    if isinstance(poetry, dict):
        tables: list[tuple[str, Any]] = []
        for key in ("dependencies", "dev-dependencies"):
            if key in poetry:
                tables.append((f"tool.poetry.{key}", poetry[key]))
        pgroups = poetry.get("group")
        if isinstance(pgroups, dict):
            for name, grp in pgroups.items():
                if isinstance(grp, dict) and "dependencies" in grp:
                    tables.append(
                        (f"tool.poetry.group.{name}.dependencies", grp["dependencies"])
                    )
        for label, deps in tables:
            if not isinstance(deps, dict):
                out.append(unknown(path, label, "not a table"))
                continue
            for name, value in deps.items():
                if name == "python":
                    continue  # the interpreter constraint, not a dependency
                out += _crate_members(
                    path, f"{label}.{name}", value, poetry=True, workspace_ok=False
                )

    def consumed(p: tuple[str, ...]) -> bool:
        return (
            p
            in {
                ("project", "dependencies"),
                ("project", "optional-dependencies"),
                ("dependency-groups",),
                ("tool", "poetry", "dependencies"),
                ("tool", "poetry", "dev-dependencies"),
                ("build-system", "requires"),  # the build backend, not a dependency
            }
            or (
                len(p) == 5
                and p[:3] == ("tool", "poetry", "group")
                and p[4] == "dependencies"
            )
        )

    marked = _marker_keys(doc, consumed)
    for key in marked:
        out.append(unknown(path, key, "a dependency key this check has no rule for"))
    rest = {
        k: v
        for k, v in doc.items()
        if k not in ("project", "build-system", "dependency-groups")
    }
    for key in _shaped_keys(rest, consumed):
        if key not in marked:
            out.append(
                unknown(path, key, "requirements in a table this check has no rule for")
            )
    return out


def _requirement_shaped(value: Any) -> bool:
    if isinstance(value, str):
        text = value.strip()
        return (
            text == "*"
            or bool(re.fullmatch(_PSPEC, text))
            or bool(_PEP508.fullmatch(text) and re.search(_POP, text))
        )
    return isinstance(value, list) and any(
        isinstance(v, str) and _requirement_shaped(v) for v in value
    )


def _shaped_keys(
    node: Any, consumed: Callable[[tuple[str, ...]], bool], path: tuple[str, ...] = ()
) -> list[str]:
    """Dotted paths whose value looks like a requirement (a specifier, or a name with
    one) in a table the reader did not recognise: read none, so UNKNOWN."""
    out: list[str] = []
    if isinstance(node, dict):
        for key, value in node.items():
            here = (*path, str(key))
            if consumed(here):
                continue
            if _requirement_shaped(value):
                out.append(".".join(here))
            else:
                out += _shaped_keys(value, consumed, here)
    return out


_GO_DIRECTIVES = frozenset(
    [
        "module",
        "go",
        "toolchain",
        "require",
        "replace",
        "exclude",
        "retract",
        "godebug",
        "tool",
        "ignore",
    ]
)


def _go_statement(line: str) -> tuple[str, str]:
    """A go.mod or go.work line as (word, rest). Go needs no space before `(` and
    takes a tab; an empty block's rest is `()`."""
    word = re.split(r"[\s(]", line, maxsplit=1)[0]
    rest = line[len(word) :].strip()
    return word, "()" if re.fullmatch(r"\(\s*\)", rest) else rest


def read_go_mod(path: str, text: str) -> list[Member]:
    """go.mod: every statement is in the closed directive set, or the file is
    UNKNOWN. Each `require` is one member: Go selects the stated version."""
    out: list[Member] = []
    block: str | None = None
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.split("//", 1)[0].strip()
        if '"' in line or "`" in line:
            return [unknown(path, "go.mod", "a quoted module path")]
        if not line:
            continue
        if block:
            if line == ")":
                block = None
            elif "(" in line or ")" in line:
                return [unknown(path, "go.mod", f"line {n}: a stray parenthesis")]
            elif len(line.split()) > 1 and line.split()[0] in _GO_DIRECTIVES:
                return [unknown(path, "go.mod", f"line {n}: a statement in a block")]
            elif block == "require":
                parts = line.split()
                if len(parts) < 2 or not re.fullmatch(r"v\d\S*", parts[1]):
                    return [unknown(path, "go.mod", f"line {n} is not a requirement")]
                out.append(good(path, f"{parts[0]} {parts[1]}"))
            continue
        word, rest = _go_statement(line)
        if word not in _GO_DIRECTIVES:
            return [
                unknown(path, "go.mod", f"line {n}: statement {word!r} is not read")
            ]
        if rest == "(":
            block = word
        elif rest == "()":
            continue
        elif "(" in rest or ")" in rest:
            return [unknown(path, "go.mod", f"line {n}: a stray parenthesis")]
        elif word == "require":
            parts = rest.split()
            if len(parts) < 2 or not re.fullmatch(r"v\d\S*", parts[1]):
                return [unknown(path, "go.mod", f"line {n} is not a requirement")]
            out.append(good(path, f"{parts[0]} {parts[1]}"))
    if block:
        return [unknown(path, "go.mod", "a block that is not closed")]
    return out


def _supported_manifest(path: str) -> bool:
    base = _basename(path)
    return (
        base in ("package.json", "pyproject.toml", "Cargo.toml", "go.mod")
        or bool(_REQ_NAME.fullmatch(base))
        or bool(_REQ_DIR.search(path))
    )


def read_manifest(repo: Repo, path: str) -> list[Member] | None:
    """The members of a manifest this module reads, None for any other format.
    An empty list means the strict reader parsed it completely and found no
    dependency."""
    cache: dict[str, list[Member] | None] = repo.__dict__.setdefault("_reads", {})
    if path in cache:
        return cache[path]
    base = _basename(path)
    result: list[Member] | None
    if not _supported_manifest(path):
        result = None
    else:
        text = _read(repo, path)
        if text is None:
            result = [unknown(path, base, "not text")]
        elif base == "package.json":
            result = read_package_json(path, text)
        elif base == "pyproject.toml":
            result = read_pyproject(repo, path, text)
        elif base == "Cargo.toml":
            result = read_cargo(repo, path, text)
        elif base == "go.mod":
            result = read_go_mod(path, text)
        else:
            result = read_requirements(repo, path, text)
    cache[path] = result
    return result


def manifest_inventory(repo: Repo) -> list[str]:
    """The manifests of the census, less each one a strict reader proved declares
    nothing (a `pyproject.toml` with only tool tables): the only way a named file
    leaves the inventory."""
    return [
        p
        for p in census(repo).manifests
        if read_manifest(repo, p) != [] or not _supported_manifest(p)
    ]


def unbounded_dependency_range(repo: Repo) -> CheckResult:
    members: list[Member] = []
    for path in manifest_inventory(repo):
        read = read_manifest(repo, path)
        if read is None:
            members.append(
                unknown(path, _basename(path), "format not read by this check")
            )
        else:
            members += read
    members += unread_links(repo, manifests=True)
    return settle("unbounded-dependency-range", members, "no dependency manifest")


# --------------------------------------------------------------- version pinning

# Distribution reference grammar (github.com/distribution/reference, reference.go).
_DOM_PART = r"(?:[A-Za-z0-9]|[A-Za-z0-9][A-Za-z0-9-]*[A-Za-z0-9])"
_DOMAIN = rf"{_DOM_PART}(?:\.{_DOM_PART})*(?::[0-9]+)?"
_PATH_PART = r"[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*"
_REFERENCE = re.compile(
    rf"(?:{_DOMAIN}/)?{_PATH_PART}(?:/{_PATH_PART})*(?::[\w][\w.-]{{0,127}})?"
    r"(?:@[A-Za-z][A-Za-z0-9]*(?:[-_+.][A-Za-z][A-Za-z0-9]*)*:[0-9a-fA-F]{32,})?"
)
_SHA256 = re.compile(r"@sha256:[0-9a-f]{64}$")
_ARG = re.compile(r"(?i)ARG\s+([A-Za-z_][A-Za-z0-9_]*)(?:=(\S*))?\s*$")
_VAR = re.compile(
    r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)(?::?-([^}]*))?\}|([A-Za-z_][A-Za-z0-9_]*))"
)
_DOCKER_INSTRUCTIONS = frozenset(
    [
        "ADD",
        "ARG",
        "CMD",
        "COPY",
        "ENTRYPOINT",
        "ENV",
        "EXPOSE",
        "FROM",
        "HEALTHCHECK",
        "LABEL",
        "MAINTAINER",
        "ONBUILD",
        "RUN",
        "SHELL",
        "STOPSIGNAL",
        "USER",
        "VOLUME",
        "WORKDIR",
    ]
)


def image_state(ref: str) -> tuple[str, str]:
    """GOOD only for a reference that ends `@sha256:<64 hex>`. Any other reference
    that fullmatches the grammar is BAD (tagged, untagged and `:latest` alike); a
    `$` left in it, or no fullmatch, is UNKNOWN."""
    if "$" in ref:
        return UNKNOWN, "an image reference with a variable in it"
    if not _REFERENCE.fullmatch(ref):
        return UNKNOWN, "not an image reference this check reads"
    if _SHA256.search(ref):
        return GOOD, ""
    name = ref.split("@", 1)[0]
    last = name.rsplit("/", 1)[-1]
    tag = last.rsplit(":", 1)[1] if ":" in last else None
    if "@" in ref:
        return BAD, "the digest is not sha256"
    if tag is None:
        return BAD, "untagged: no digest"
    if tag == "latest":
        return BAD, ":latest: no digest"
    return BAD, f"tag {tag} with no digest"


def _image_member(
    path: str, label: str, ref: str, stages: Iterable[str] = ()
) -> Member:
    low = ref.lower()
    if low == "scratch" or low in {s.lower() for s in stages}:
        return good(path, label)
    state, why = image_state(ref)
    return _member(path, label, state, why)


def read_dockerfile(repo: Repo, path: str) -> list[Member]:
    text = _read(repo, path)
    if text is None:
        return [unknown(path, "Dockerfile", "not text")]
    for raw in text.splitlines():
        s = raw.strip()
        if re.match(r"#\s*escape\s*=", s, re.IGNORECASE):
            return [unknown(path, "Dockerfile", "a `# escape=` directive")]
        if s and not s.startswith("#"):
            break
    directives: list[Member] = []
    for raw in text.splitlines():  # parser directives end at the first other line
        found = re.fullmatch(r"#\s*([A-Za-z]+)\s*=\s*(.*?)\s*", raw.strip())
        if not found:
            break
        key, value = found.group(1).lower(), found.group(2)
        if key == "syntax":
            state, why = image_state(value)
            directives.append(
                _member(path, f"syntax directive {value}", state, why)
                if value and "$" not in value
                else unknown(path, "syntax directive", "no literal image reference")
            )
        elif key != "check":
            directives.append(
                unknown(
                    path,
                    f"{key} directive",
                    "a parser directive this check has no rule for",
                )
            )
    logical: list[tuple[int, str]] = []
    buf: str | None = None
    start = 0
    for n, raw in enumerate(text.splitlines(), 1):
        s = raw.strip()
        if s.startswith("#") or (buf is not None and not s):
            continue
        if buf is None:
            if not s:
                continue
            start, buf = n, ""
        if s.endswith("\\"):
            buf += s[:-1].rstrip() + " "
            continue
        logical.append((start, (buf + s).strip()))
        buf = None
    if buf is not None:
        logical.append((start, buf.strip()))
    head_args: dict[str, str] = {}
    unresolved: list[str] = []

    def resolve(value: str) -> str:
        def sub(match: re.Match[str]) -> str:
            name = match.group(1) or match.group(3)
            got = head_args.get(name, match.group(2))
            if got is None or "$" in got:
                unresolved.append(match.group(0))
                return match.group(0)
            return got

        return _VAR.sub(sub, value)

    out: list[Member] = []
    stages: list[str] = []
    seen_from = False
    for n, instr in logical:
        found = re.fullmatch(r"([A-Za-z]+)(?:\s+(.*))?", instr)
        keyword = found.group(1).upper() if found else ""
        rest = (found.group(2) or "") if found else ""
        if keyword not in _DOCKER_INSTRUCTIONS:
            return [unknown(path, "Dockerfile", f"line {n}: instruction not read")]
        if "<<" in instr:
            return [unknown(path, "Dockerfile", f"line {n}: a heredoc")]
        label = f"line {n}: {keyword} {rest[:60]}"
        if keyword == "ARG" and not seen_from:
            arg = _ARG.fullmatch(instr)
            if arg and arg.group(2):
                head_args[arg.group(1)] = arg.group(2)
        elif keyword == "FROM":
            seen_from = True
            tokens = [t for t in rest.split() if not t.startswith("--")]
            if len(tokens) == 1:
                alias = None
            elif len(tokens) == 3 and tokens[1].upper() == "AS":
                alias = tokens[2]
            else:
                return [unknown(path, "Dockerfile", f"line {n}: FROM not read")]
            unresolved.clear()
            ref = resolve(tokens[0])
            out.append(
                unknown(path, label, "an image reference with a variable in it")
                if unresolved
                else _image_member(path, label, ref, stages)
            )
            stages.append(alias or "")
        elif keyword in ("COPY", "RUN", "ONBUILD"):
            refs: list[str] = []
            if keyword == "RUN":
                for mount in re.findall(r"--mount=(\S+)", rest):
                    refs += [v[5:] for v in mount.split(",") if v.startswith("from=")]
            else:
                refs += re.findall(r"--from=(\S+)", rest)
            if keyword == "ONBUILD" and ("--from" in rest or "--mount" in rest):
                out.append(unknown(path, label, "ONBUILD with a stage reference"))
            for value in refs:
                unresolved.clear()
                ref = resolve(value)
                if unresolved:
                    out.append(unknown(path, label, "a variable in the reference"))
                elif ref.isdigit():
                    ok = int(ref) < len(stages)
                    out.append(
                        good(path, label)
                        if ok
                        else unknown(path, label, "a stage index that does not exist")
                    )
                else:
                    out.append(_image_member(path, label, ref, stages))
    if not seen_from:
        return [unknown(path, "Dockerfile", "no FROM instruction")]
    return directives + out


def _compose_image_members(
    repo: Repo, files: list[ComposeFile]
) -> tuple[list[Member], set[str]]:
    out: list[Member] = []
    built: set[str] = set()
    for file in files:
        if not file.parsed:
            out.append(
                unknown(file.path, "Compose file", f"not parsed ({file.reason})")
            )
            continue
        for key in file.top_extra:
            out.append(unknown(file.path, "Compose file", f"{_NO_RULE}: {key}"))
        if file.has_models:
            out.append(unknown(file.path, "Compose file", "models are OCI artifacts"))
        for name, svc in file.services.items():
            label = f"service {name}"
            for key in sorted(
                str(k)
                for k in svc
                if k != _EXTENDED
                and not str(k).startswith("x-")
                and k not in _COMPOSE_SERVICE_KEYS
            ):
                out.append(unknown(file.path, label, f"{_NO_RULE}: {key}"))
            build = svc.get("build")
            if isinstance(build, dict):
                out += _compose_build_members(file.path, label, build)
            if "extends" in svc or _EXTENDED in svc:
                out.append(unknown(file.path, label, "extends is not followed"))
            elif "build" in svc:
                dockerfile = _compose_dockerfile(file, svc["build"])
                if dockerfile and dockerfile in repo.tracked:
                    built.add(dockerfile)
                    out.append(good(file.path, label))
                else:
                    out.append(
                        unknown(
                            file.path, label, "the Dockerfile it builds is not tracked"
                        )
                    )
            elif isinstance(svc.get("image"), str):
                state, why = image_state(svc["image"])
                out.append(
                    _member(file.path, f"{label} image {svc['image']}", state, why)
                )
            else:
                out.append(unknown(file.path, label, "no image and no build"))
    return out, built


# The keys the Compose Specification gives a service and its `build` (docs.docker.com
# /reference/compose-file/services and /build); a key outside them is not read.
_COMPOSE_SERVICE_KEYS = frozenset(
    ["annotations", "attach", "blkio_config", "build", "cap_add", "cap_drop",
     "cgroup", "cgroup_parent", "command", "configs", "container_name", "cpu_count",
     "cpu_percent", "cpu_period", "cpu_quota", "cpu_rt_period", "cpu_rt_runtime",
     "cpu_shares", "cpus", "cpuset", "credential_spec", "depends_on", "deploy",
     "develop", "device_cgroup_rules", "devices", "dns", "dns_opt", "dns_search",
     "domainname", "entrypoint", "env_file", "environment", "expose", "extends",
     "external_links", "extra_hosts", "gpus", "group_add", "healthcheck", "hostname",
     "image", "init", "ipc", "isolation", "label_file", "labels", "links", "logging",
     "mac_address", "mem_limit", "mem_reservation", "mem_swappiness", "memswap_limit",
     "models", "network_mode", "networks", "oom_kill_disable", "oom_score_adj", "pid",
     "pids_limit", "platform", "ports", "post_start", "pre_stop", "privileged",
     "profiles", "provider", "pull_policy", "pull_refresh_after", "read_only",
     "restart", "runtime", "scale", "secrets", "security_opt", "shm_size",
     "stdin_open", "stop_grace_period", "stop_signal", "storage_opt", "sysctls",
     "tmpfs", "tty", "ulimits", "use_api_socket", "user", "userns_mode", "uts",
     "volumes", "volumes_from", "working_dir"]
)  # fmt: skip
_COMPOSE_BUILD_KEYS = frozenset(
    ["context", "dockerfile", "dockerfile_inline", "args", "ssh", "cache_from",
     "cache_to", "additional_contexts", "extra_hosts", "isolation", "network",
     "no_cache", "pull", "shm_size", "tags", "target", "secrets", "ulimits", "labels",
     "platforms", "privileged", "provenance", "sbom", "entitlements"]
)  # fmt: skip
_LOCAL_CONTEXT = re.compile(r"\.{0,2}/?[\w./-]*")


def _compose_build_members(
    path: str, label: str, build: dict[str, Any]
) -> list[Member]:
    out: list[Member] = []
    for key in sorted(str(k) for k in build if k not in _COMPOSE_BUILD_KEYS):
        if not key.startswith("x-"):
            out.append(unknown(path, label, f"build: {_NO_RULE}: {key}"))
    extra = build.get("additional_contexts")
    if extra is None:
        return out
    if isinstance(extra, dict):
        entries = [(str(k), v) for k, v in extra.items()]
    elif isinstance(extra, list) and all(
        isinstance(v, str) and "=" in v for v in extra
    ):
        entries = [tuple(v.split("=", 1)) for v in extra]  # type: ignore[misc]
    else:
        return [*out, unknown(path, label, "additional_contexts in a form not read")]
    for name, value in entries:
        where = f"{label} context {name}"
        if not isinstance(value, str) or "$" in value:
            out.append(unknown(path, where, "a context with a variable or no value"))
        elif value.startswith("docker-image://"):
            state, why = image_state(value[len("docker-image://") :])
            out.append(_member(path, f"{where} image {value[15:]}", state, why))
        elif value.startswith("service:") or _LOCAL_CONTEXT.fullmatch(value):
            out.append(good(path, where))
        else:
            out.append(unknown(path, where, "a remote or other context"))
    return out


def _compose_dockerfile(file: ComposeFile, build: Any) -> str | None:
    if isinstance(build, str):
        context, name = build, "Dockerfile"
    elif isinstance(build, dict) and "dockerfile_inline" not in build:
        context, name = (
            build.get("context") or ".",
            build.get("dockerfile") or "Dockerfile",
        )
    else:
        return None
    if (
        not isinstance(context, str)
        or not isinstance(name, str)
        or "$" in context + name
    ):
        return None
    return posixpath.normpath(
        posixpath.join(posixpath.dirname(file.path), context, name)
    )


def _workflow_image_members(workflows: list[Workflow]) -> list[Member]:
    out: list[Member] = []
    for wf in workflows:
        if not wf.parsed:
            out.append(unknown(wf.path, "workflow", f"not parsed ({wf.reason})"))
            continue
        for jname, job in _wf_jobs(wf.value).items():
            refs: list[tuple[str, Any]] = []
            container = job.get("container")
            if isinstance(container, dict):
                refs.append((f"job {jname} container", container.get("image")))
            elif container is not None:
                refs.append((f"job {jname} container", container))
            services = job.get("services")
            if isinstance(services, dict):
                for sname, svc in services.items():
                    image = svc.get("image") if isinstance(svc, dict) else None
                    refs.append((f"job {jname} service {sname}", image))
            elif services is not None:
                refs.append((f"job {jname} services", None))
            for step in _wf_steps(job):
                uses = step.get("uses")
                if isinstance(uses, str) and uses.startswith("docker://"):
                    refs.append((f"job {jname} step", uses[len("docker://") :]))
            for label, ref in refs:
                if isinstance(ref, str):
                    out.append(_image_member(wf.path, f"{label} {ref}", ref))
                else:
                    out.append(
                        unknown(wf.path, label, "an image this check does not read")
                    )
    return out


# Terraform and OpenTofu configuration (developer.hashicorp.com/terraform/language/syntax/configuration).
class _HclError(Exception):
    """The file holds a construct this reader does not understand."""


@dataclass
class HclBlock:
    type: str
    labels: list[str]
    attrs: dict[str, str]
    blocks: list[HclBlock]


class _Hcl:
    def __init__(self, text: str) -> None:
        self.t, self.i, self.n = text, 0, len(text)

    def ws(self, newlines: bool = True) -> None:
        t = self.t
        while self.i < self.n:
            c = t[self.i]
            if c in " \t\r" or (newlines and c == "\n"):
                self.i += 1
            elif c == "#" or t.startswith("//", self.i):
                j = t.find("\n", self.i)
                self.i = self.n if j < 0 else j
            elif t.startswith("/*", self.i):
                j = t.find("*/", self.i + 2)
                if j < 0:
                    raise _HclError("unterminated comment")
                self.i = j + 2
            else:
                break

    def string(self) -> str:
        t, i = self.t, self.i + 1
        start = i
        while i < self.n:
            if t.startswith(("$${", "%%{"), i):
                i += 3
            elif t.startswith(("${", "%{"), i):
                self.i = i + 2
                self._template()
                i = self.i
            elif t[i] == "\\":
                i += 2
            elif t[i] == '"':
                self.i = i + 1
                return t[start:i]
            elif t[i] == "\n":
                raise _HclError("newline in a string")
            else:
                i += 1
        raise _HclError("unterminated string")

    def _template(self) -> None:
        depth = 1
        while self.i < self.n:
            c = self.t[self.i]
            if c == '"':
                self.string()
                continue
            if c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    self.i += 1
                    return
            self.i += 1
        raise _HclError("unterminated template")

    def expr(self) -> str:
        t, depth, start = self.t, 0, self.i
        while self.i < self.n:
            c = t[self.i]
            if c == '"':
                self.string()
                continue
            if t.startswith("<<", self.i):
                raise _HclError("a heredoc")
            if c == "#" or t.startswith(("//", "/*"), self.i):
                if depth == 0:
                    break  # a comment after the expression is not part of it
                self.ws(newlines=False)
                continue
            if c in "([{":
                depth += 1
            elif c in ")]}":
                if depth == 0:
                    break
                depth -= 1
            elif c in ",\n" and depth == 0:
                break
            self.i += 1
        return t[start : self.i].strip()

    def word(self) -> str:
        if self.i < self.n and self.t[self.i] == '"':
            return self.string()
        found = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*").match(self.t, self.i)
        if not found:
            raise _HclError("an unexpected token")
        self.i = found.end()
        return found.group(0)

    def body(self, closing: bool) -> tuple[dict[str, str], list[HclBlock]]:
        attrs: dict[str, str] = {}
        blocks: list[HclBlock] = []
        while True:
            self.ws()
            if self.i >= self.n:
                if closing:
                    raise _HclError("a block that is not closed")
                return attrs, blocks
            c = self.t[self.i]
            if c == "}":
                if not closing:
                    raise _HclError("an unmatched brace")
                self.i += 1
                return attrs, blocks
            if c == ",":
                self.i += 1
                continue
            name = self.word()
            self.ws(newlines=False)
            c = self.t[self.i] if self.i < self.n else ""
            if c in ("=", ":") and not self.t.startswith("==", self.i):
                self.i += 1
                self.ws(newlines=False)
                attrs[name] = self.expr()
                continue
            labels: list[str] = []
            while True:
                self.ws(newlines=False)
                if self.i >= self.n:
                    raise _HclError("a block with no body")
                if self.t[self.i] == "{":
                    break
                labels.append(self.word())
            self.i += 1
            inner_attrs, inner_blocks = self.body(True)
            blocks.append(HclBlock(name, labels, inner_attrs, inner_blocks))


def parse_hcl(text: str) -> list[HclBlock]:
    attrs, blocks = _Hcl(text).body(False)
    if attrs:
        raise _HclError("an attribute outside a block")
    return blocks


def _hcl_object(expr: str) -> dict[str, str]:
    attrs, blocks = _Hcl(expr[1:-1]).body(False)
    if blocks:
        raise _HclError("a block inside an object")
    return attrs


def _hcl_literal(expr: str | None) -> str | None:
    found = re.fullmatch(r'"([^"\\$%]*)"', expr or "")
    return found.group(1) if found else None


_TF_CLAUSE = r"(?:=|!=|>=|<=|~>|>|<)?\s*\d+(?:\.\d+){0,2}(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?"
_TF_CONSTRAINT = re.compile(rf"\s*{_TF_CLAUSE}(?:\s*,\s*{_TF_CLAUSE})*\s*")
_TF_REGISTRY = re.compile(r"(?:[\w.-]+\.[\w.-]+/)?[\w-]+/[\w-]+/[\w-]+(?://[\w./-]+)?")
_TF_REF = re.compile(r"[?&]ref=[0-9a-f]{40}(?:$|[&#/])")


def terraform_constraint(text: str) -> tuple[str, str]:
    """A Terraform version constraint: GOOD with `=`, `~>`, `<`, `<=` or a bare
    version, BAD with only `>`, `>=` and `!=`."""
    if not _TF_CONSTRAINT.fullmatch(text):
        return UNKNOWN, "a version constraint this check does not read"
    ops = [
        m.group(1) or ""
        for clause in text.split(",")
        if (m := re.match(r"(=|!=|>=|<=|~>|>|<)?", clause.strip()))
    ]
    if any(op in ("", "=", "~>", "<", "<=") for op in ops):
        return GOOD, ""
    return BAD, f"{text.strip()!r} has no upper bound"


# The top-level block types the Terraform and OpenTofu language gives; a block of
# any other type is not read. `check` holds scoped `data` sources, read below.
_TF_TOP = frozenset(
    ["terraform", "provider", "resource", "data", "module", "variable", "output",
     "locals", "moved", "import", "removed", "check", "ephemeral"]
)  # fmt: skip
_TF_INNER = frozenset(
    ["backend", "cloud", "encryption", "provider_meta", "required_providers"]
)


def terraform_members(repo: Repo, files: list[str]) -> list[Member]:
    out: list[Member] = []
    parsed: dict[str, list[HclBlock]] = {}
    for path in files:
        text = _read(repo, path)
        try:
            if text is None:
                raise _HclError("not text")
            parsed[path] = parse_hcl(text)
        except _HclError as err:
            out.append(unknown(path, "HCL", f"{err}"))
    unreadable = len(parsed) < len(files)
    required: dict[str, dict[str, tuple[str, str]]] = {}
    used: dict[str, dict[str, str]] = {}
    local: set[str] = set()

    def use(folder: str, path: str, block: HclBlock) -> None:
        if not block.labels:
            return
        chosen = block.attrs.get("provider")
        name = chosen.split(".")[0].strip() if chosen else block.labels[0].split("_")[0]
        if name != "terraform":
            used.setdefault(folder, {}).setdefault(name, path)

    for path, blocks in parsed.items():
        folder = posixpath.dirname(path)
        for block in blocks:
            if block.type not in _TF_TOP:
                out.append(unknown(path, f"{block.type} block", _NO_RULE))
            elif block.type == "terraform":
                for inner in block.blocks:
                    if inner.type == "required_providers":
                        for name, expr in inner.attrs.items():
                            required.setdefault(folder, {})[name] = (path, expr)
                    elif inner.type not in _TF_INNER:
                        out.append(unknown(path, f"terraform.{inner.type}", _NO_RULE))
            elif block.type == "provider" and block.labels:
                used.setdefault(folder, {}).setdefault(block.labels[0], path)
            elif block.type in ("resource", "data", "ephemeral"):
                use(folder, path, block)
            elif block.type == "check":
                for inner in block.blocks:
                    if inner.type == "data":
                        use(folder, path, inner)
                    elif inner.type != "assert":
                        out.append(unknown(path, f"check.{inner.type}", _NO_RULE))
            elif block.type == "module":
                out.append(_module_member(path, folder, block, local))
    for folder, entries in required.items():
        for name, (path, expr) in sorted(entries.items()):
            out.append(_provider_member(path, name, expr))
    for folder, names in used.items():
        for name, path in sorted(names.items()):
            if name in required.get(folder, {}):
                continue
            why = "used with no required_providers entry in its directory"
            out.append(
                unknown(path, f"provider {name}", why + " (a file was not read)")
                if unreadable
                else bad(path, f"provider {name}", why, "med")
            )
    roots = sorted({posixpath.dirname(p) for p in files} - local)
    for folder in roots:
        lock = posixpath.join(folder, ".terraform.lock.hcl")
        first = next(p for p in files if posixpath.dirname(p) == folder)
        label = f"root module {folder or '.'}"
        if lock in repo.tracked:
            out.append(good(first, label))
        elif unreadable:
            out.append(
                unknown(first, label, "no .terraform.lock.hcl (a file was not read)")
            )
        else:
            out.append(bad(first, label, "no .terraform.lock.hcl is tracked"))
    return out


def _provider_member(path: str, name: str, expr: str) -> Member:
    label = f"provider {name}"
    try:
        entry = _hcl_object(expr) if expr.startswith("{") else None
    except _HclError as err:
        return unknown(path, label, f"{err}")
    if entry is None:  # the shorthand string is the version constraint
        version: str | None = _hcl_literal(expr)
    elif "version" not in entry:
        return bad(path, label, "required_providers entry with no version", "med")
    else:
        version = _hcl_literal(entry["version"])
    if version is None:
        return unknown(path, label, "a version that is not a literal")
    state, why = terraform_constraint(version)
    return _member(path, f"{label} {version}", state, why)


def _module_member(path: str, folder: str, block: HclBlock, local: set[str]) -> Member:
    label = f"module {block.labels[0] if block.labels else '?'}"
    source = _hcl_literal(block.attrs.get("source"))
    if source is None:
        return unknown(path, label, "a source that is not a literal")
    if re.match(r"\.{1,2}/", source):
        local.add(posixpath.normpath(posixpath.join(folder, source)))
        return good(path, label)
    if _TF_REGISTRY.fullmatch(source):
        if "version" not in block.attrs:
            return bad(path, label, "registry module with no version", "med")
        version = _hcl_literal(block.attrs["version"])
        if version is None:
            return unknown(path, label, "a version that is not a literal")
        state, why = terraform_constraint(version)
        return _member(path, f"{label} {version}", state, why)
    if _TF_REF.search(source):
        return good(path, label)
    return unknown(path, label, "a module source this check does not read")


_LOCK_ROWS: dict[str, tuple[str, ...]] = {
    "package.json": (
        "package-lock.json", "npm-shrinkwrap.json", "pnpm-lock.yaml", "yarn.lock",
        "bun.lockb", "bun.lock",
    ),
    "pyproject.toml": ("poetry.lock", "uv.lock", "pdm.lock", "pylock.toml"),
    "Cargo.toml": ("Cargo.lock",),
    "go.mod": ("go.sum",),
    "Gemfile": ("Gemfile.lock",),
    "composer.json": ("composer.lock",),
    "Pipfile": ("Pipfile.lock",),
    "pubspec.yaml": ("pubspec.lock",),
    "Package.swift": ("Package.resolved",),
    "mix.exs": ("mix.lock",),
    "deno.json": ("deno.lock",),
    "deno.jsonc": ("deno.lock",),
    "flake.nix": ("flake.lock",),
    "Chart.yaml": ("Chart.lock",),
}  # fmt: skip


def _lock_present(repo: Repo, path: str, names: Iterable[str]) -> bool:
    folder = posixpath.dirname(path)
    tracked = set(repo.tracked)
    while True:
        if any((posixpath.join(folder, n) if folder else n) in tracked for n in names):
            return True
        if not folder:
            return False
        folder = posixpath.dirname(folder)


def _member_glob(rel: str, pattern: Any, prefix: bool = False) -> bool | None:
    """Whether a Cargo `members` or `exclude` entry names the folder `rel`, None for
    a pattern this check does not read (`**`, a non-string). `exclude` is a path
    prefix (`examples` leaves out `examples/a`); `members` names the folder."""
    if not isinstance(pattern, str) or "**" in pattern:
        return None
    want = [seg for seg in rel.split("/") if seg]
    have = [
        seg for seg in pattern.replace("\\", "/").split("/") if seg not in ("", ".")
    ]
    if len(want) < len(have) or (not prefix and len(want) != len(have)):
        return False
    return all(fnmatch.fnmatchcase(w, h) for w, h in zip(want, have))


def _cargo_lock_member(repo: Repo, path: str, label: str) -> Member:
    """The lock rule for one Cargo.toml. Cargo writes `Cargo.lock` beside a
    workspace root, and a crate with no `[workspace]` of its own shares the lock of
    the workspace that lists it in `members`. A crate that is its own root (a
    `[workspace]` table, or `exclude`d) needs a lock beside it; one inside a
    workspace whose `members` do not decide it (a path dependency joins the
    workspace by itself) is UNKNOWN."""
    text = _read(repo, path)
    doc, _ = _toml(text) if text is not None else (None, "")
    if doc is None:
        return unknown(path, label, "dependencies not read")
    tracked = set(repo.tracked)

    def lock(folder: str) -> Member:
        name = posixpath.join(folder, "Cargo.lock") if folder else "Cargo.lock"
        if name in tracked:
            return good(path, label)
        return bad(path, label, "no lock file is tracked")

    folder = posixpath.dirname(path)
    if "workspace" in doc:
        return lock(folder)
    up = folder
    while up:
        up = posixpath.dirname(up)
        cand = posixpath.join(up, "Cargo.toml") if up else "Cargo.toml"
        root_doc, _ = _toml(_read(repo, cand) or "") if cand in tracked else (None, "")
        ws = root_doc.get("workspace") if root_doc else None
        if not isinstance(ws, dict):
            continue
        rel = folder[len(up) :].strip("/") if up else folder
        listed = ws.get("members")
        dropped = ws.get("exclude")
        out = [
            _member_glob(rel, e, True)
            for e in (dropped if isinstance(dropped, list) else [])
        ]
        if any(h is True for h in out):
            return lock(folder)
        if any(h is None for h in out):
            return unknown(path, label, f"an exclude entry of {cand} is not read")
        hits = [
            _member_glob(rel, e) for e in (listed if isinstance(listed, list) else [])
        ]
        if any(h is True for h in hits):
            return lock(up)
        return unknown(
            path, label, f"membership of the workspace at {cand} is not decided"
        )
    return lock(folder)


_GO_VERSION = re.compile(r"v\d+(?:\.\d+){0,2}(?:[-+][0-9A-Za-z.+-]+)?")
_GO_MODULE = re.compile(r"[A-Za-z0-9._~/-]+")
_CARGO_VERSION = re.compile(r"[\w.*^~<>=!, |+-]*")
_REMOTE_URL = re.compile(r"(?:git\+)?(?:https?|ssh|git)://|git@")
_NPM_SHORTHAND = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*/[A-Za-z0-9_.-]+(?:#\S*)?")
_ECOSYSTEMS = ("npm", "py", "cargo", "go")


def _dep_name(name: str) -> str:
    """One spelling for a package or module name across the ecosystems."""
    return re.sub(r"[-_.]+", "-", name.strip().strip("\"'")).lower()


def _table(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _aside(path: str) -> bool:
    """A file in a tests, fixtures, evals, docs, spec, vendor, node_modules or
    third_party folder (`_DOC_DATA`, `_NOT_PRODUCT`): its redirects and parse failures
    say nothing about a manifest outside those folders."""
    return bool(_DOC_DATA.search(path) or _NOT_PRODUCT.search(path))


class _Facts:
    """What the repo's manifests say about names, per ecosystem: the names every
    tracked manifest declares (a dependency on one is on a folder of the repo, in any
    folder) and the ecosystems left `undecided`, where a file that would say could not
    be parsed or a redirect mechanism is present. `main` holds those found outside
    the excluded folders and `aside` those inside them; a manifest outside them is
    decided by `main`, one inside by both."""

    def __init__(self) -> None:
        self.declared: dict[str, set[str]] = {e: set() for e in _ECOSYSTEMS}
        self.main: set[str] = set()
        self.aside: set[str] = set()
        self.undecided: set[str] = set()

    def for_manifest(self, path: str) -> _Facts:
        scoped = _Facts()
        scoped.declared = self.declared
        scoped.undecided = self.main | self.aside if _aside(path) else set(self.main)
        return scoped

    def counts(self, eco: str, name: str) -> bool:
        return eco not in self.undecided and _dep_name(name) not in self.declared[eco]


def _go_directives(text: str) -> list[tuple[str, str]]:
    """Each statement of a go.mod or go.work as (word, body), comments removed; a
    parenthesised block gives one per line under its keyword, and a bare keyword none."""
    out: list[tuple[str, str]] = []
    block = ""
    for raw in text.splitlines():
        line = raw.split("//", 1)[0].strip()
        if not line:
            continue
        if block:
            if line == ")":
                block = ""
            else:
                out.append((block, line))
            continue
        word, rest = _go_statement(line)
        if rest == "(":
            block = word
        elif rest and rest != "()":
            out.append((word, rest))
    return out


def _py_strings(doc: dict[str, Any]) -> list[str]:
    """Every string of the pyproject tables that list requirements."""
    project, tool = _table(doc.get("project")), _table(doc.get("tool"))
    lists: list[Any] = [
        project.get("dependencies"),
        _table(tool.get("uv")).get("dev-dependencies"),
    ]
    for table in (
        project.get("optional-dependencies"),
        doc.get("dependency-groups"),
        _table(tool.get("pdm")).get("dev-dependencies"),
    ):
        lists += list(_table(table).values())
    return [
        i
        for items in lists
        if isinstance(items, list)
        for i in items
        if isinstance(i, str)
    ]


def _cargo_tables(doc: dict[str, Any]) -> list[dict[str, Any]]:
    tables = [doc.get(k) for k in _CARGO_TABLES]
    for cfg in _table(doc.get("target")).values():
        tables += [_table(cfg).get(k) for k in _CARGO_TABLES]
    tables.append(_table(doc.get("workspace")).get("dependencies"))
    return [t for t in tables if isinstance(t, dict)]


def _cargo_crate(key: str, value: Any) -> str:
    renamed = value.get("package") if isinstance(value, dict) else None
    return renamed if isinstance(renamed, str) else key


# What can send a dependency somewhere else, by its exact key path in a file that
# parses. Go has no parsed form here: a `replace` directive in a go.mod or go.work,
# or any go.work, is found in the text.
_GO_REPLACE = re.compile(r"(?m)^[ \t]*replace(?![\w-])")
_NPM_TOP = ("overrides", "resolutions", "patchedDependencies", "catalog", "catalogs")
_UV_KEYS = ("sources", "override-dependencies", "constraint-dependencies")
_ECO_FILES = {
    "package.json": "npm",
    "pnpm-workspace.yaml": "npm",
    "pyproject.toml": "py",
    "uv.toml": "py",
    "Cargo.toml": "cargo",
    "go.mod": "go",
    "go.work": "go",
}


def _eco_of(path: str) -> str | None:
    base = _basename(path)
    if base.startswith(".pnpmfile."):
        return "npm"
    if path.endswith((".cargo/config", ".cargo/config.toml")):
        return "cargo"
    return _ECO_FILES.get(base)


def _py_redirect(doc: dict[str, Any], base: str) -> bool:
    tool = _table(doc.get("tool"))
    uv = doc if base == "uv.toml" else _table(tool.get("uv"))
    if any(k in uv for k in _UV_KEYS):
        return True
    if "overrides" in _table(_table(tool.get("pdm")).get("resolution")):
        return True
    poetry = _table(tool.get("poetry"))
    tables = [poetry.get("dependencies"), poetry.get("dev-dependencies")]
    tables += [
        _table(g).get("dependencies") for g in _table(poetry.get("group")).values()
    ]
    for table in tables:
        for value in _table(table).values():
            for entry in value if isinstance(value, list) else [value]:
                if not isinstance(entry, dict):
                    continue
                url = entry.get("url")
                # A `url` is a redirect only when it is not a remote one.
                if {"path", "file"} & set(entry) or (
                    isinstance(url, str) and not _REMOTE_URL.match(url)
                ):
                    return True
    return any(
        re.search(r"(?<![\w/.-])file:|^-e\b", i.strip()) for i in _py_strings(doc)
    )


def _npm_redirect(doc: dict[str, Any]) -> bool:
    pnpm, workspaces = _table(doc.get("pnpm")), _table(doc.get("workspaces"))
    return (
        any(k in doc for k in _NPM_TOP)
        or any(k in pnpm for k in ("overrides", "patchedDependencies"))
        or any(k in workspaces for k in ("catalog", "catalogs"))
    )


def _dependency_facts(repo: Repo) -> _Facts:
    cached = repo.__dict__.get("_dep_facts")
    if cached is not None:
        return cast(_Facts, cached)
    facts = _Facts()
    for path in repo.tracked:
        base = _basename(path)
        eco = "py" if base in ("setup.cfg", "setup.py") else _eco_of(path)
        if eco is None:
            continue
        gone = facts.aside if _aside(path) else facts.main
        text = _read(repo, path)
        if base in ("setup.cfg", "setup.py"):  # only names a tracked project declares
            for name in re.findall(
                r"\bname\s*=\s*[\"']?([A-Za-z0-9][\w.-]*)", text or ""
            ):
                facts.declared["py"].add(_dep_name(name))
            continue
        if text is None:
            gone.add(eco)
            continue
        if base == "go.work" or base.startswith(".pnpmfile."):
            gone.add(eco)
        elif base == "go.mod":
            # The strict reader's verdict: a file it cannot read leaves Go undecided.
            if _GO_REPLACE.search(text) or any(
                m.state == UNKNOWN for m in read_go_mod(path, text)
            ):
                gone.add(eco)
        elif base == "pnpm-workspace.yaml":
            parsed = load_helper("yaml_subset.py").parse(text)
            doc = parsed.value if parsed.ok else None
            first = next(
                (ln for ln in text.splitlines() if ln.strip() and ln.strip()[0] != "#"),
                "",
            )
            if (
                not parsed.ok
                or not isinstance(doc, (dict, type(None)))
                or first[:1] in (" ", "\t")
                or any(
                    k in _table(doc)
                    for k in ("overrides", "patchedDependencies", "catalog", "catalogs")
                )
            ):
                gone.add(eco)
        if base == "package.json":
            try:
                doc = strict_json(text)
            except ValueError:
                doc = None
            if not isinstance(doc, dict):
                gone.add(eco)
                continue
            if _npm_redirect(doc):
                gone.add(eco)
            name = doc.get("name")
            folder = posixpath.basename(posixpath.dirname(path))
            member = name if isinstance(name, str) else folder
            if member:
                facts.declared["npm"].add(_dep_name(member))
        elif base in ("pyproject.toml", "uv.toml", "Cargo.toml") or eco == "cargo":
            toml, _ = _toml(text)
            if toml is None:
                gone.add(eco)
            elif eco == "cargo":
                # `[source]` replacement (vendoring, a mirror) lives in `.cargo/config`.
                keys = ("patch", "replace", "paths") + (
                    () if base == "Cargo.toml" else ("source",)
                )
                if any(k in toml for k in keys):
                    gone.add(eco)
                name = _table(toml.get("package")).get("name")
                if isinstance(name, str):
                    facts.declared["cargo"].add(_dep_name(name))
            else:
                if _py_redirect(toml, base):
                    gone.add(eco)
                tool = _table(toml.get("tool"))
                for name in (
                    _table(toml.get("project")).get("name"),
                    _table(tool.get("poetry")).get("name"),
                ):
                    if isinstance(name, str):
                        facts.declared["py"].add(_dep_name(name))
        elif base == "go.mod":
            for word, body in _go_directives(text):
                if word == "module" and body.split():
                    facts.declared["go"].add(_dep_name(body.split()[0]))
    repo.__dict__["_dep_facts"] = facts
    return facts


def _npm_remote_spec(spec: Any) -> bool:
    """A package.json range that names a registry, a dist-tag or a remote source."""
    if not isinstance(spec, str):
        return False
    text = spec.strip()
    return bool(
        _NRANGE.fullmatch(text)
        or re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", text)
        or text.startswith("npm:")
        or re.match(r"(?:github|gitlab|bitbucket|gist):", text)
        or _REMOTE_URL.match(text)
        or (
            _NPM_SHORTHAND.fullmatch(text)
            and not re.search(r"\.(?:tgz|tar|tar\.gz|zip)(?:#|$)", text)
        )
    )


def _npm_remote(facts: _Facts, doc: dict[str, Any]) -> bool:
    return any(
        _npm_remote_spec(spec) and facts.counts("npm", name)
        for block in _NPM_BLOCKS
        for name, spec in _table(doc.get(block)).items()
    )


def _go_remote(facts: _Facts, text: str) -> bool:
    for word, body in _go_directives(text):
        parts = body.split()
        if (
            word == "require"
            and len(parts) >= 2
            and _GO_MODULE.fullmatch(parts[0])
            and _GO_VERSION.fullmatch(parts[1])
            and facts.counts("go", parts[0])
        ):
            return True
    return False


def _remote_entry(value: Any) -> bool:
    """A Cargo or Poetry entry that is a registry version or a remote git or URL."""
    if isinstance(value, str):
        return bool(_CARGO_VERSION.fullmatch(value))
    if isinstance(value, list):
        return any(_remote_entry(v) for v in value)
    if not isinstance(value, dict) or "path" in value or value.get("workspace") is True:
        return False
    for key in ("git", "url"):
        if isinstance(value.get(key), str):
            return bool(_REMOTE_URL.match(value[key]))
    version = value.get("version")
    return isinstance(version, str) and bool(_CARGO_VERSION.fullmatch(version))


def _cargo_remote(facts: _Facts, doc: dict[str, Any]) -> bool:
    return any(
        _remote_entry(value) and facts.counts("cargo", _cargo_crate(key, value))
        for table in _cargo_tables(doc)
        for key, value in table.items()
    )


def _py_remote(facts: _Facts, doc: dict[str, Any]) -> bool:
    for item in _py_strings(doc):
        text = item.strip()
        plain, direct = _PEP508.fullmatch(text), _PEP508_URL.fullmatch(text)
        if plain and not direct:
            name = plain.group(1)
        elif direct and _REMOTE_URL.match(direct.group(2)):
            name = direct.group(1)
        else:
            continue
        if facts.counts("py", name):
            return True
    poetry = _table(_table(doc.get("tool")).get("poetry"))
    tables = [poetry.get("dependencies"), poetry.get("dev-dependencies")]
    tables += [
        _table(g).get("dependencies") for g in _table(poetry.get("group")).values()
    ]
    return any(
        name != "python" and _remote_entry(value) and facts.counts("py", name)
        for table in tables
        for name, value in _table(table).items()
    )


def _has_dependency(repo: Repo, path: str, read: list[Member] | None) -> bool:
    """Whether a manifest declares a dependency that is positively remote, so that a
    lock would pin something. Only a manifest this module parses (`package.json`,
    `pyproject.toml`, `Cargo.toml`, `go.mod`) can, and one of its dependencies must
    (a) have a spec that is a registry version or range, a dist-tag, an `npm:` alias
    or a remote git or http(s) URL, and (c) not be named for a manifest the repo
    tracks, in any folder (a workspace member, `go.work use`, the project's own extra).
    (b) The ecosystem must hold no redirect: by exact key path, a `go.mod` or
    `go.work` `replace` (or any go.work), npm `overrides`, `resolutions`,
    `patchedDependencies`, `catalog(s)`, `workspaces.catalog(s)`, `pnpm.overrides`
    and `pnpm.patchedDependencies` (and `pnpm-workspace.yaml`'s), uv `sources`,
    `override-dependencies` and `constraint-dependencies` (also in `uv.toml`), PDM
    `resolution.overrides`, a `path` or `file` key, a non-remote `url` or a `file:`
    reference in a uv, PDM or Poetry dependency, Cargo `patch`, `replace` and `paths` (also in
    `.cargo/config(.toml)`, with `source`), and no file of it that cannot be parsed. Any other
    table of that name (`tool.mypy.overrides`, `eslintConfig.overrides`) redirects
    nothing. A file under a tests, fixtures, evals, docs, spec, vendor,
    node_modules or third_party folder counts for manifests inside those folders
    only, and its declared names count everywhere. With a redirect or a parse
    failure no dependency counts and the lock is undecided."""
    if read is None:
        return False
    facts = _dependency_facts(repo).for_manifest(path)
    base = _basename(path)
    text = _read(repo, path) or ""
    if base == "package.json":
        try:
            doc = strict_json(text)
        except ValueError:
            return False
        return isinstance(doc, dict) and _npm_remote(facts, doc)
    if base == "go.mod":
        return _go_remote(facts, text)
    doc, _ = _toml(text)
    if doc is None:
        return False
    if base == "Cargo.toml":
        return _cargo_remote(facts, doc)
    return _py_remote(facts, doc) if base == "pyproject.toml" else False


def _lock_member(repo: Repo, path: str) -> Member:
    base = _basename(path)
    label = f"lock for {base}"
    read = read_manifest(repo, path)
    if _supported_manifest(path) and (
        _REQ_NAME.fullmatch(base) or _REQ_DIR.search(path)
    ):
        stem, ext = path.rsplit(".", 1)
        partner = f"{stem}.{'txt' if ext == 'in' else 'in'}"
        if any(m.state == UNKNOWN for m in read or []):
            return unknown(path, label, "requirements not fully read")
        if all(m.exact for m in read or []) or partner in repo.tracked:
            return good(path, label)
        return bad(path, label, "neither pinned nor locked")
    names = (
        ("packages.lock.json",) if base.endswith(".csproj") else _LOCK_ROWS.get(base)
    )
    if base == "Cargo.toml":
        member = _cargo_lock_member(repo, path, label)
    elif names is None:
        return unknown(path, label, f"no lock file rule for {base}")
    elif base == "pyproject.toml" and any(
        m.state == UNKNOWN and (m.why == NO_TOML or m.why.startswith("not valid"))
        for m in read or []
    ):
        return unknown(path, label, "dependencies not read")
    elif _lock_present(repo, path, names):
        return good(path, label)
    else:
        member = bad(path, label, "no lock file is tracked")
    if member.state == BAD and not _has_dependency(repo, path, read):
        # A key that only looks like a dependency table (a script or a task named
        # `deps`) is no reason to ask for a lock; the file is still not read.
        return unknown(
            path, label, "no dependency entry is read, so a lock is undecided"
        )
    return member


def lock_members(repo: Repo) -> list[Member]:
    return [_lock_member(repo, path) for path in manifest_inventory(repo)]


def version_pinning(
    repo: Repo, files: list[ComposeFile], workflows: list[Workflow]
) -> CheckResult:
    """Images, IaC and lock files, one member list. A Dockerfile, Compose file,
    workflow or `.tf` file is read by a strict reader; any other file in the image
    or IaC inventory, and any manifest with no lock file rule, is UNKNOWN."""
    c = census(repo)
    members, built = _compose_image_members(repo, files)
    members += _workflow_image_members(workflows)
    dockerfiles = sorted(set(c.dockerfiles) | built)
    for path in dockerfiles:
        members += read_dockerfile(repo, path)
    read_composes = {f.path for f in files}
    for path in c.images:
        if path in read_composes:
            continue  # an included Compose file, read above
        members.append(
            unknown(path, "image reference", "format not read by this check")
        )
    tf = [p for p in c.iac if p.endswith((".tf", ".tofu")) and not p.endswith(".json")]
    members += terraform_members(repo, tf)
    for path in c.iac:
        if path not in tf:
            members.append(unknown(path, "IaC file", "format not read by this check"))
    members += lock_members(repo)
    members += unread_links(repo, manifests=True, images=True, iac=True)
    return settle("version-pinning", members, "no images, IaC or manifests")


# ------------------------------------------------------ dependency-update-tool

_ROUTINE = re.compile(
    r"(?i)\b(?:update|upgrade|bump)\w*\b[^.\n]{0,60}\b(?:dependenc\w*|packages?"
    r"|lock\s?files?|requirements|crates)\b|\b(?:renovate|dependabot)\b"
)
# Renovate reads the first of these that exists, in this order, and ignores the rest
# (docs.renovatebot.com/configuration-options/). `package.json` counts only with a
# `renovate` key. JSON5 and the bare rc file are not read here (UNKNOWN).
_RENOVATE_ORDER = (
    "renovate.json", "renovate.json5", ".github/renovate.json", ".github/renovate.json5",
    ".gitlab/renovate.json", ".gitlab/renovate.json5", ".renovaterc", ".renovaterc.json",
    ".renovaterc.json5", "package.json",
)  # fmt: skip
_RENOVATE_JSON = frozenset(
    (
        "renovate.json",
        ".github/renovate.json",
        ".gitlab/renovate.json",
        ".renovaterc.json",
    )
)


# Renovate: the documented options that leave every manager and path enabled
# (docs.renovatebot.com/configuration-options). A key outside this list may narrow or
# switch off what is updated, so the config is not read (UNKNOWN).
_RENOVATE_KEYS = frozenset(
    ["$schema", "extends", "description", "labels", "addLabels", "assignees",
     "reviewers", "reviewersFromCodeOwners", "schedule", "timezone", "automerge",
     "automergeType", "platformAutomerge", "prConcurrentLimit", "prHourlyLimit",
     "prCreation", "rebaseWhen", "commitMessagePrefix", "commitMessageAction",
     "commitMessageTopic", "commitMessageExtra", "commitMessageSuffix",
     "semanticCommits", "semanticCommitType", "semanticCommitScope",
     "dependencyDashboard", "dependencyDashboardTitle", "branchPrefix", "ignoreDeps",
     "packageRules", "lockFileMaintenance", "vulnerabilityAlerts",
     "osvVulnerabilityAlerts", "rangeStrategy", "separateMajorMinor",
     "separateMultipleMajor", "separateMinorPatch", "minimumReleaseAge",
     "stabilityDays", "prBodyNotes", "prTitle", "gitAuthor", "enabled",
     "postUpdateOptions", "fetchChangeLogs", "configMigration", "onboarding",
     "major", "minor", "patch", "pin", "digest", "pinDigests", "groupName",
     "updateNotScheduled", "ignoreTests", "rebaseLabel", "stopUpdatingLabel",
     "branchTopic", "commitBody", "hostRules", "prFooter", "prHeader"]
)  # fmt: skip
_RENOVATE_PRESET = re.compile(
    r"(?:(?:config|group|schedule|helpers|workarounds|security|replacements|monorepo"
    r"|default):[\w.-]+|:[\w.-]+(?:\([^)]*\))?)"
)
_RENOVATE_OFF = re.compile(r"(?i)disable|never|pause|ignore")
_PLAIN_NAME = re.compile(r"[\w@./-]+")


# Renovate scans a file only when an enabled manager's default `managerFilePatterns`
# matches its path. Read 2026-12-20 from docs.renovatebot.com/modules/manager/<name>/
# ("File Matching", S24 in shared/audit/sources.md), for the managers of the manifest
# kinds this module inventories. `nix` (flake.nix) is left out because its default
# config is `enabled: false`; `pip-compile` matches no file by default. A path no
# pattern matches is UNKNOWN for a Renovate entry, never BAD: this table may be
# incomplete. Patterns are searched against the repo-relative path, as Renovate does.
_RENOVATE_MANAGER_PATTERNS: dict[str, tuple[str, ...]] = {
    "ansible-galaxy": (r"(^|/)(galaxy|requirements)(\.ansible)?\.ya?ml$",),
    "bundler": (r"(^|/)Gemfile$",),
    "cargo": (r"(^|/)Cargo\.toml$",),
    "cocoapods": (r"(^|/)Podfile$",),
    "composer": (r"(^|/)([\w-]*)composer\.json$",),
    "conan": (r"(^|/)conanfile\.(txt|py)$",),
    "deno": (r"(^|/)deno\.lock$", r"(^|/)deno\.(json|jsonc)$"),
    "deps-edn": (r"(^|/)(?:deps|bb)\.edn$",),
    "gemspec": (r"\.gemspec$",),
    "gomod": (r"(^|/)go\.mod$",),
    "gradle": (
        r"\.gradle(\.kts)?$",
        r"(^|/)gradle\.properties$",
        r"(^|/)gradle/.+\.toml$",
        r"(^|/)buildSrc/.+\.kt$",
        r"\.versions\.toml$",
        r"(^|/)versions.props$",
        r"(^|/)versions.lock$",
    ),
    "haskell-cabal": (r"\.cabal$",),
    "helmv3": (r"(^|/)Chart\.ya?ml$",),
    "julia": (r"(^|/)(Julia)?Project\.toml$",),
    "leiningen": (r"(^|/)project\.clj$",),
    "maven": (
        r"(^|/|\.)pom\.xml$",
        r"(^|/)pom\.template\.xml$",
        r"^(((\.mvn)|(\.m2))/)?settings\.xml$",
        r"(^|/)\.mvn/extensions\.xml$",
    ),
    "mix": (r"(^|/)mix\.exs$",),
    "npm": (
        r"(^|/)package\.json$",
        r"(^|/)pnpm-workspace\.yaml$",
        r"(^|/)\.yarnrc\.yml$",
    ),
    "nuget": (
        r"\.(?:cs|fs|vb|sql)proj$",
        r"\.(?:props|targets)$",
        r"(^|/)dotnet-tools\.json$",
        r"(^|/)global\.json$",
    ),
    "pep621": (r"(^|/)pyproject\.toml$",),
    "pip_requirements": (r"(^|/)[\w-]*requirements([-._]\w+)?\.(txt|pip)$",),
    "pip_setup": (r"(^|/)setup\.py$",),
    "pipenv": (r"(^|/)Pipfile$",),
    "pixi": (r"(^|/)pyproject\.toml$", r"(^|/)pixi\.toml$"),
    "poetry": (r"(^|/)pyproject\.toml$",),
    "pub": (r"(^|/)pubspec\.ya?ml$",),
    "rebar": (r"(^|/)rebar\.config$",),
    "sbt": (
        r"\.sbt$",
        r"project/[^/]*\.scala$",
        r"project/build\.properties$",
        r"(^|/)repositories$",
    ),
    "setup-cfg": (r"(^|/)setup\.cfg$",),
    "swift": (r"(^|/)Package\.swift",),
}  # fmt: skip
_RENOVATE_PATTERNS = [
    re.compile(p) for ps in _RENOVATE_MANAGER_PATTERNS.values() for p in ps
]


_RENOVATE_NUGET = [re.compile(p) for p in _RENOVATE_MANAGER_PATTERNS["nuget"]]


def _renovate_scans(manifest: str) -> bool:
    """Whether a default-enabled Renovate manager's file pattern matches the path."""
    return any(p.search(manifest) for p in _RENOVATE_PATTERNS)


# Renovate `ignorePaths`, read 2026-12-20 (S24): docs.renovatebot.com/configuration-options
# (the default is node_modules and bower_components only), /presets-default/
# (`:ignoreModulesAndTests`, with its nuget exception for test directories) and
# /presets-config/ (`config:recommended` extends it; `config:best-practices`,
# `config:js-app` and `config:js-lib` extend `config:recommended`). `config:base` is
# the old name of `config:recommended`. A path under an ignored one is UNKNOWN for a
# Renovate entry. `:includeNodeModules` resets the list, so it is UNKNOWN.
_RENOVATE_IGNORE_BASE = ("**/node_modules/**", "**/bower_components/**")
_RENOVATE_IGNORE_TESTS = ("**/__tests__/**", "**/test/**", "**/tests/**")
_RENOVATE_IGNORE_MODULES = (
    "**/vendor/**",
    "**/examples/**",
    "**/__fixtures__/**",
    "**/.mise/locks/**",
    "**/.config/mise/locks/**",
)
_RENOVATE_IGNORING_PRESETS = frozenset(
    [
        "config:recommended",
        "config:best-practices",
        "config:js-app",
        "config:js-lib",
        "config:base",
        ":ignoreModulesAndTests",
    ]
)
_RENOVATE_UNMODELLED_PRESETS = frozenset([":includeNodeModules"])
_RENOVATE_WAITS_FOR_APPROVAL = frozenset([":dependencyDashboardApproval"])


def _renovate_preset(preset: str) -> str:
    """`default:name` is `:name`."""
    return ":" + preset[len("default:") :] if preset.startswith("default:") else preset


def _renovate_extends(doc: dict[str, Any]) -> list[str]:
    extends = doc.get("extends", [])
    return (
        [_renovate_preset(p) for p in extends]
        if isinstance(extends, list)
        else [_renovate_preset(extends)]
    )


def _renovate_ignore_globs(
    doc: dict[str, Any],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """The `ignorePaths` a config ends with: for every manager, and for nuget."""
    if _RENOVATE_IGNORING_PRESETS.isdisjoint(_renovate_extends(doc)):
        return _RENOVATE_IGNORE_BASE, _RENOVATE_IGNORE_BASE
    general = _RENOVATE_IGNORE_BASE + _RENOVATE_IGNORE_MODULES + _RENOVATE_IGNORE_TESTS
    return general, _RENOVATE_IGNORE_BASE + _RENOVATE_IGNORE_MODULES


_GLOBS: dict[str, re.Pattern[str]] = {}


def _glob_regex(glob: str) -> re.Pattern[str]:
    if glob not in _GLOBS:
        out = re.escape(glob)
        out = out.replace(r"\*\*/", "(?:.*/)?").replace(r"\*\*", ".*")
        _GLOBS[glob] = re.compile(out.replace(r"\*", "[^/]*"))
    return _GLOBS[glob]


def _renovate_ignored(
    manifest: str, general: Iterable[str], nuget: Iterable[str]
) -> bool:
    is_nuget = any(p.search(manifest) for p in _RENOVATE_NUGET)
    return any(
        _glob_regex(g).fullmatch(manifest) for g in (nuget if is_nuget else general)
    )


def _has_value(node: Any, key: str, value: Any) -> bool:
    """Whether `key` is set to `value` anywhere in a config."""
    if isinstance(node, dict):
        return node.get(key) == value or any(
            _has_value(v, key, value) for v in node.values()
        )
    if isinstance(node, list):
        return any(_has_value(v, key, value) for v in node)
    return False


def _renovate_preset_off(doc: dict[str, Any]) -> bool:
    """Whether `extends` leaves Renovate disabled: the last preset that sets `enabled`
    is `:disableRenovate` (a later `:enableRenovate` undoes it). A preset the code
    cannot read after it might set `enabled` again, so it leaves this False; so does
    `ignorePresets`, which may drop it. Presets of Renovate's own groups that this
    check reads are taken not to set a top-level `enabled`."""
    extends = doc.get("extends", [])
    presets = [extends] if isinstance(extends, str) else extends
    if not isinstance(presets, list) or "ignorePresets" in doc:
        return False
    state = None
    for preset in presets:
        if isinstance(preset, str) and _renovate_preset(preset) == ":disableRenovate":
            state = "off"
        elif isinstance(preset, str) and _renovate_preset(preset) == ":enableRenovate":
            state = "on"
        elif not isinstance(preset, str) or not _RENOVATE_PRESET.fullmatch(preset):
            state = "unread"
    return state == "off"


_RENOVATE_NO_REENABLE = _RENOVATE_IGNORING_PRESETS | {":dependencyDashboard"}


def _renovate_rule_off(doc: dict[str, Any]) -> str | None:
    """A packageRule that switches off every package: `enabled: false` with
    `matchPackageNames` naming `*` (no negation) and no other key but a description.
    Rules apply in order and a later one wins, so it counts only when no later rule
    sets `enabled: true` (an earlier one does not stop it), nothing outside
    `packageRules` sets it below the top level, `extends` holds only modelled
    presets, and no security path can still raise PRs: `osvVulnerabilityAlerts`
    truthy, or a `vulnerabilityAlerts` that is not exactly `{enabled: false}`. The
    default of an absent `vulnerabilityAlerts` is not modelled; absent does not
    exempt the rule."""
    rules = doc.get("packageRules")
    outside = {k: v for k, v in doc.items() if k not in ("enabled", "packageRules")}
    extends = doc.get("extends", [])
    presets = [extends] if isinstance(extends, str) else extends
    # A preset may pair its own rule with `vulnerabilityAlerts` or an enable (as
    # `security:only-security-updates` does), and one the code cannot read may do
    # anything: only the presets this check models are taken not to switch it back on.
    alerts = doc.get("vulnerabilityAlerts")
    alerts_off = isinstance(alerts, dict) and alerts.get("enabled") is False
    if (
        not isinstance(rules, list)
        or ("vulnerabilityAlerts" in doc and not alerts_off)
        or doc.get("osvVulnerabilityAlerts")
        or _has_value(outside, "enabled", True)
        or not isinstance(presets, list)
        or any(
            not isinstance(p, str) or _renovate_preset(p) not in _RENOVATE_NO_REENABLE
            for p in presets
        )
    ):
        return None
    for n, rule in enumerate(rules):
        names = rule.get("matchPackageNames") if isinstance(rule, dict) else None
        if (
            isinstance(rule, dict)
            and rule.get("enabled") is False
            and set(rule) <= {"enabled", "matchPackageNames", "description"}
            and isinstance(names, list)
            and "*" in names
            and all(isinstance(x, str) and not x.startswith("!") for x in names)
            and not _has_value(rules[n + 1 :], "enabled", True)
        ):
            return f"packageRules[{n}] switches off every package (matchPackageNames *)"
    return None


def _renovate_off(doc: dict[str, Any]) -> str | None:
    """Why Renovate does nothing for this repo, decided before anything the code
    cannot read: the config's own top-level `enabled: false` wins over any preset,
    `:disableRenovate` counts when it is the last preset to set `enabled`, and a
    rule that disables every package."""
    own = doc.get("enabled")
    if own is False:
        return "Renovate is disabled (enabled: false)"
    if own is not True and _renovate_preset_off(doc):
        return "Renovate is disabled (:disableRenovate)"
    return _renovate_rule_off(doc)


def _renovate_member(path: str, label: str, doc: Any, corpus: str = "") -> Member:
    """Renovate runs every default-enabled manager on every path it matches, so a
    config that narrows or disables nothing is GOOD for the manifests those managers
    scan (see `_renovate_scans`). Anything it cannot prove either way is UNKNOWN; a
    top-level `enabled: false` or `:disableRenovate` is BAD."""
    if not isinstance(doc, dict):
        return unknown(path, label, "not a JSON object")
    off = _renovate_off(doc)
    if off:
        return bad(path, label, off)
    extends = doc.get("extends", [])
    for preset in [extends] if isinstance(extends, str) else extends:
        if not isinstance(preset, str):
            return unknown(path, label, "extends is not a list of presets")
        modelled = _renovate_preset(preset) in _RENOVATE_IGNORING_PRESETS
        if not _RENOVATE_PRESET.fullmatch(preset) or (
            _RENOVATE_OFF.search(preset) and not modelled  # `ignoreModulesAndTests`
        ):
            return unknown(path, label, f"preset {preset} is not read")
        if _renovate_preset(preset) in (
            _RENOVATE_UNMODELLED_PRESETS | _RENOVATE_WAITS_FOR_APPROVAL
        ):
            return unknown(
                path, label, f"preset {preset} changes what is scanned or raised"
            )
    if _has_value(doc, "prCreation", "approval"):
        return unknown(path, label, "prCreation: approval holds PRs for a person")
    if doc.get("enabled") is False:
        return bad(path, label, "Renovate is disabled (enabled: false)")
    if "enabled" in doc and doc["enabled"] is not True:
        return unknown(path, label, "enabled is not a boolean")
    for key in sorted(set(doc) - _RENOVATE_KEYS):
        return unknown(path, label, f"option {key} is not read")
    rules = doc.get("packageRules", [])
    if not isinstance(rules, list):
        return unknown(path, label, "packageRules is not a list")
    for n, rule in enumerate(rules):
        if not isinstance(rule, dict):
            return unknown(path, label, f"packageRules[{n}] is not an object")
        # A rule may scope itself with match* keys; any other option is held to the
        # same list as the top level, so a rule cannot narrow coverage unread.
        for key in sorted(
            k for k in rule if not k.startswith("match") and k not in _RENOVATE_KEYS
        ):
            return unknown(
                path, label, f"option {key} in packageRules[{n}] is not read"
            )
    # A schedule anywhere (top level, a packageRule, major/minor/patch, lock file
    # maintenance) that is not a plain list of times may hold updates back for good.
    for where, schedule in _renovate_schedules(doc):
        if not isinstance(schedule, list) or any(
            not isinstance(x, str) or _RENOVATE_OFF.search(x) for x in schedule
        ):
            return unknown(
                path, label, f"a schedule this check does not read at {where}"
            )
    for where in _renovate_disabled(doc):
        if not where[1]:
            return unknown(path, label, f"enabled is switched off at {where[0]}")
        names = where[1]
        if any(_name_may_be_ignored(n, corpus) for n in names):
            return unknown(path, label, f"enabled is switched off at {where[0]}")
    if "ignoreDeps" in doc:
        ignored = doc["ignoreDeps"]
        if not isinstance(ignored, list) or not all(
            isinstance(n, str) for n in ignored
        ):
            return unknown(path, label, "ignoreDeps is not a list of names")
        if any(_name_may_be_ignored(n, corpus) for n in ignored):
            return unknown(
                path, label, "ignoreDeps names a dependency this check cannot rule out"
            )
    return good(path, label)


def _name_may_be_ignored(name: str, corpus: str) -> bool:
    """A name that is not a plain package name (a glob, a regex), or that appears in
    a manifest, may switch off a dependency the repo declares; one found in no
    manifest is harmless."""
    return not _PLAIN_NAME.fullmatch(name) or _normal(name) in _normal_text(corpus)


_NORMAL_TEXT = ["", ""]  # the last corpus and its normal form


def _normal(name: str) -> str:
    """PEP 503: case folded, every run of `-`, `_` and `.` one `-`."""
    return re.sub(r"[-_.]+", "-", name.lower())


def _normal_text(text: str) -> str:
    if _NORMAL_TEXT[0] != text:
        _NORMAL_TEXT[:] = [text, _normal(text)]
    return _NORMAL_TEXT[1]


def _renovate_schedules(node: Any, path: str = "") -> list[tuple[str, Any]]:
    """Every `schedule` value in a Renovate config, with where it sits."""
    out: list[tuple[str, Any]] = []
    if isinstance(node, dict):
        for key, value in node.items():
            where = f"{path}.{key}".strip(".")
            if key == "schedule":
                out.append((where, value))
            else:
                out += _renovate_schedules(value, where)
    elif isinstance(node, list):
        for n, value in enumerate(node):
            out += _renovate_schedules(value, f"{path}[{n}]")
    return out


def _renovate_disabled(
    node: Any, path: str = "", top: bool = True
) -> list[tuple[str, list[str]]]:
    """Every `enabled` below the top level that is not `true`: with the literal
    package names its rule is scoped to when it is a plain packageRule, else none."""
    out: list[tuple[str, list[str]]] = []
    if isinstance(node, dict):
        if not top and "enabled" in node and node["enabled"] is not True:
            names = node.get("matchPackageNames")
            scoped = (
                node["enabled"] is False
                and isinstance(names, list)
                and names
                and all(isinstance(n, str) for n in names)
                and set(node) <= {"enabled", "matchPackageNames", "description"}
            )
            listed = [str(n) for n in names] if scoped and names else []
            out.append((path or "the config", listed))
        for key, value in node.items():
            if top and key == "enabled":
                continue
            out += _renovate_disabled(value, f"{path}.{key}".strip("."), False)
    elif isinstance(node, list):
        for n, value in enumerate(node):
            out += _renovate_disabled(value, f"{path}[{n}]", False)
    return out


# Dependabot (docs.github.com, "Dependabot options reference"): the keys at each
# level. A key outside them is not read.
_DB_TOP = frozenset(
    [
        "version",
        "updates",
        "registries",
        "enable-beta-ecosystems",
        "multi-ecosystem-groups",
    ]
)
_DB_UPDATE = frozenset(
    ["package-ecosystem", "directory", "directories", "schedule", "allow", "assignees",
     "commit-message", "cooldown", "exclude-paths", "groups", "ignore",
     "insecure-external-code-execution", "labels", "milestone",
     "open-pull-requests-limit", "pull-request-branch-name", "rebase-strategy",
     "registries", "reviewers", "target-branch", "vendor", "versioning-strategy",
     "multi-ecosystem-group", "patterns"]
)  # fmt: skip
_DB_SCHEDULE = frozenset(["interval", "day", "time", "timezone", "cronjob"])
_DB_INTERVALS = frozenset(
    ["daily", "weekly", "monthly", "quarterly", "semiannually", "yearly", "cron"]
)
_DB_ALLOW = frozenset(["dependency-name", "dependency-type", "update-type"])
_DB_IGNORE = frozenset(["dependency-name", "versions", "update-types"])
_DB_COMMIT = frozenset(["prefix", "prefix-development", "include"])
_DB_COOLDOWN = frozenset(
    ["default-days", "semver-major-days", "semver-minor-days", "semver-patch-days",
     "include", "exclude"]
)  # fmt: skip
_DB_GROUP = frozenset(
    ["applies-to", "dependency-type", "patterns", "exclude-patterns", "update-types",
     "group-by"]
)  # fmt: skip
_DB_ECOSYSTEMS = {
    "package.json": ("npm", "bun"), "Pipfile": ("pip",), "setup.py": ("pip",),
    "setup.cfg": ("pip",), "pyproject.toml": ("pip", "uv"), "Cargo.toml": ("cargo",),
    "go.mod": ("gomod",), "Gemfile": ("bundler",), "composer.json": ("composer",),
    "pom.xml": ("maven",), "build.gradle": ("gradle",), "build.gradle.kts": ("gradle",),
    "settings.gradle": ("gradle",), "settings.gradle.kts": ("gradle",),
    "libs.versions.toml": ("gradle",), "packages.config": ("nuget",),
    "Directory.Packages.props": ("nuget",), "pubspec.yaml": ("pub",),
    "mix.exs": ("mix",), "Package.swift": ("swift",), "Chart.yaml": ("helm",),
}  # fmt: skip


def _dependabot_ecosystems(path: str) -> tuple[str, ...] | None:
    base = _basename(path)
    if base in _DB_ECOSYSTEMS:
        return _DB_ECOSYSTEMS[base]
    if _REQ_NAME.fullmatch(base) or _REQ_DIR.search(path):
        return ("pip",)
    if base.endswith((".csproj", ".fsproj", ".vbproj")):
        return ("nuget",)
    if base.endswith(".gemspec"):
        return ("bundler",)
    return None


def _dependabot_plausible(path: str) -> tuple[str, ...] | None:
    """The ecosystems whose update may reach a manifest: the table's, and for a Python
    manifest both `pip` and `uv`. Dependabot's `uv` update may reach requirements
    files, setup files and a Pipfile (unverified), so a `uv` item is may-cover for
    them, never a floor entry."""
    wanted = _dependabot_ecosystems(path)
    if wanted and {"pip", "uv"} & set(wanted):
        return ("pip", "uv")
    return wanted


def _db_covers(pattern: str, folder: str) -> bool | None:
    """Whether a Dependabot `directory` (or one of `directories`) names `folder`:
    True, False, or None when only a lenient reading of a glob matches."""
    if not pattern.startswith("/") or "$" in pattern:
        return None
    pat = "/" + pattern.strip("/")
    target = "/" + folder
    if "*" not in pat:
        return pat == target
    strict = re.escape(pat).replace(r"\*\*/", "(?:.+/)?").replace(r"\*\*", ".+")
    strict = strict.replace(r"\*", "[^/]+")
    if re.fullmatch(strict, target):
        return True
    lenient = re.escape(pat).replace(r"\*\*/", "(?:.*/)?").replace(r"\*\*", ".*")
    lenient = lenient.replace(r"\*", "[^/]*")
    return None if re.fullmatch(lenient, target) else False


@dataclass
class _Entry:
    """One bot entry that updates something: the ecosystems it names (None for
    every one), the folders (None for every one) and whether a caveat leaves
    its coverage not provable. A Renovate entry names no ecosystem: it covers a
    manifest when a default-enabled manager's file pattern matches the path."""

    path: str
    ecosystems: tuple[str, ...] | None = None
    dirs: list[str] | None = None
    caveat: str = ""
    renovate: bool = False
    ignore: tuple[str, ...] = ()
    ignore_nuget: tuple[str, ...] = ()

    def covers(self, manifest: str) -> bool | None:
        if self.renovate:  # every folder, but only the files a default manager scans
            if not _renovate_scans(manifest):
                return None
            return (
                None
                if _renovate_ignored(manifest, self.ignore, self.ignore_nuget)
                else True
            )
        if self.ecosystems is None:
            return True
        wanted = _dependabot_ecosystems(manifest)
        if wanted is None:
            return False
        if not set(wanted) & set(self.ecosystems):
            may = set(_dependabot_plausible(manifest) or ()) & set(self.ecosystems)
            # An ecosystem that may cover the manifest still has to reach its
            # folder: one that cannot reach it covers nothing.
            return None if may and self._reach(manifest) is not False else False
        return self._reach(manifest)

    def _reach(self, manifest: str) -> bool | None:
        """Whether a folder of this entry reaches the manifest: True when one is the
        manifest's own (and no caveat), None when one may (a folder above it, a
        lenient glob), False when none can."""
        hits = [_db_covers(d, posixpath.dirname(manifest)) for d in self.dirs or []]
        if True in hits and not self.caveat:
            return True
        if None in hits or True in hits:
            return None
        # No folder is the manifest's own, but one above it may still reach it: a
        # workspace member, a fixture or a manifest Dependabot finds from the root
        # (gradle/libs.versions.toml). Not provable either way. A folder that is not
        # above the manifest cannot reach it.
        here = posixpath.dirname(manifest)
        for d in self.dirs or []:
            top = d.strip().strip("/")
            if "*" not in top and (
                not top or here == top or here.startswith(top + "/")
            ):
                return None
        return False


def _allows_everything(allow: Any) -> bool:
    """A Dependabot `allow` list limits updates to what it names; only an entry for
    every dependency (`dependency-name: "*"` with no type, or `dependency-type: all`)
    keeps the update covering the whole manifest."""
    if not isinstance(allow, list):
        return False
    return any(
        isinstance(item, dict)
        and (
            (set(item) == {"dependency-name"} and item["dependency-name"] == "*")
            or (set(item) == {"dependency-type"} and item["dependency-type"] == "all")
        )
        for item in allow
    )


def _closed(node: Any, allowed: frozenset[str], where: str, notes: list[str]) -> None:
    if isinstance(node, dict):
        for key in sorted(str(k) for k in node if k not in allowed):
            notes.append(f"{where} has a key this check does not read: {key}")


def _dependabot_entries(
    path: str, doc: Any, corpus: str = ""
) -> tuple[list[_Entry], list[str], list[tuple[str, str]], set[str], bool, set[str]]:
    """The entries that update, what is unread (notes), what is switched off (the
    ecosystem and a note), every
    ecosystem an update item names (even one that is switched off or has no readable
    directory), whether the file may name an ecosystem the code did not read: a
    file or an `updates` that is not the documented shape, a version other than 2, or
    an item that is not a mapping or has no string `package-ecosystem`."""
    entries: list[_Entry] = []
    notes: list[str] = []
    off: list[tuple[str, str]] = []
    named: set[str] = set()
    unreach: set[str] = set()  # named by an item whose directory is unreadable
    if not isinstance(doc, dict):
        return [], ["not a mapping"], [], named, True, unreach
    _closed(doc, _DB_TOP, "the file", notes)
    unread_eco = str(doc.get("version")) != "2"
    if unread_eco:
        notes.append("version is not 2")
    updates = doc.get("updates")
    if not isinstance(updates, list) or not updates:
        unread_eco = unread_eco or ("updates" in doc and not isinstance(updates, list))
        return [], [*notes, "no updates list"], [], named, unread_eco, unreach
    for n, update in enumerate(updates):
        where = f"updates[{n}]"
        if not isinstance(update, dict):
            notes.append(f"{where} is not a mapping")
            unread_eco = True
            continue
        _closed(update, _DB_UPDATE, where, notes)
        eco = update.get("package-ecosystem")
        if not isinstance(eco, str):
            notes.append(f"{where} has no package-ecosystem")
            unread_eco = True
            continue
        named.add(eco)
        schedule = update.get("schedule")
        if isinstance(schedule, dict):
            _closed(schedule, _DB_SCHEDULE, f"{where}.schedule", notes)
            if schedule.get("interval") not in _DB_INTERVALS:
                notes.append(f"{where}.schedule.interval is not read")
        else:
            notes.append(f"{where} has no schedule")
        for key, allowed in (("allow", _DB_ALLOW), ("ignore", _DB_IGNORE)):
            for item in update.get(key) or []:
                _closed(item, allowed, f"{where}.{key}", notes)
        _closed(
            update.get("commit-message"), _DB_COMMIT, f"{where}.commit-message", notes
        )
        _closed(update.get("cooldown"), _DB_COOLDOWN, f"{where}.cooldown", notes)
        groups = update.get("groups")
        for name, group in groups.items() if isinstance(groups, dict) else []:
            _closed(group, _DB_GROUP, f"{where}.groups.{name}", notes)
        raw = update.get("open-pull-requests-limit")
        limit = (
            int(raw)
            if isinstance(raw, (int, str)) and re.fullmatch(r"\d+", str(raw))
            else None
        )
        if raw is not None and limit is None:
            notes.append(f"{where}.open-pull-requests-limit is not a number")
        elif limit == 0:
            off.append((eco, f"{eco} (open-pull-requests-limit: 0)"))
            continue
        ignored = [
            i
            for i in update.get("ignore") or []
            if isinstance(i, dict) and i.get("dependency-name") == "*"
        ]
        swallowed = False
        for item in ignored:
            kinds = item.get("update-types")
            if item.get("versions"):
                notes.append(
                    f"{where}.ignore of every dependency by version is not read"
                )
            elif not kinds or {
                "version-update:semver-major",
                "version-update:semver-minor",
                "version-update:semver-patch",
            } <= set(kinds):
                swallowed = True
        if swallowed:
            off.append((eco, f"{eco} (ignores every dependency)"))
            continue
        dirs = update.get("directories")
        if dirs is None and "directory" in update:
            dirs = [update["directory"]]
        if (
            not isinstance(dirs, list)
            or not all(isinstance(d, str) for d in dirs)
            or not dirs
        ):
            notes.append(f"{where} has no readable directory")
            unreach.add(eco)
            continue
        caveat = "exclude-paths" if update.get("exclude-paths") else ""
        for item in update.get("ignore") or []:
            name = item.get("dependency-name") if isinstance(item, dict) else None
            if name not in (None, "*") and (
                not isinstance(name, str) or _name_may_be_ignored(name, corpus)
            ):
                caveat = caveat or f"an ignore of {name}, which may be a dependency"
        allow = update.get("allow")
        if allow is not None and not _allows_everything(allow):
            caveat = caveat or "an allow list that names only some dependencies"
        entries.append(_Entry(path, (eco,), dirs, caveat))
    return entries, notes, off, named, unread_eco, unreach


# Bot configs the code does not read: a self-hosted Renovate config, PyUp, Mend's
# `.whitesource`. Present means "may cover", never absent.
_OTHER_BOT = re.compile(
    r"(?i)(?:^|/)(?:renovate[-.]config\.(?:c|m)?js|\.?pyup\.ya?ml|\.whitesource)$"
)


@dataclass(frozen=True)
class _Off:
    """A bot config read as switched off: the Dependabot ecosystem of the item (None
    for a Renovate config, which covers every ecosystem) and a note for the finding."""

    ecosystem: str | None
    note: str


@dataclass
class _BotRead:
    """Every bot config: the entries that update, the configs it could not read
    (UNKNOWN), what a readable config switches off (notes for the finding), the
    paths of the bot config files found, every ecosystem a Dependabot update item
    names, and whether some config may cover a manifest the code cannot tell:
    `eco_unread` for a Dependabot file or item whose ecosystem is unread,
    `renovate_unread` for a Renovate config the code could not read."""

    entries: list[_Entry] = field(default_factory=list)
    unread: list[Member] = field(default_factory=list)
    off: list[_Off] = field(default_factory=list)
    configs: list[str] = field(default_factory=list)
    named: set[str] = field(default_factory=set)
    unreach: set[str] = field(default_factory=set)
    eco_unread: bool = False
    renovate_unread: bool = False


def _bot_entries(repo: Repo, corpus: str) -> _BotRead:
    read = _BotRead()
    entries, unread, off, configs = read.entries, read.unread, read.off, read.configs
    parser = load_helper("yaml_subset.py")

    def renovate(path: str, label: str, doc: Any) -> None:
        configs.append(path)
        member = _renovate_member(path, label, doc, corpus)
        if member.state == GOOD:
            general, nuget = _renovate_ignore_globs(doc)
            entries.append(
                _Entry(
                    path,
                    caveat="Renovate may not scan this path (no default manager "
                    "pattern matches it, or an ignored path)",
                    renovate=True,
                    ignore=general,
                    ignore_nuget=nuget,
                )
            )
        elif member.state == BAD:
            off.append(_Off(None, f"{path}: {member.why}"))
        else:
            read.renovate_unread = True
            unread.append(member)

    for path in repo.tracked:
        if path in (".github/dependabot.yml", ".github/dependabot.yaml"):
            label = "Dependabot config"
            configs.append(path)
            result = parser.parse(repo.read(path))
            if not result.ok:
                read.eco_unread = True
                unread.append(unknown(path, label, "outside the YAML subset"))
                continue
            found, notes, switched, named, eco_unread, unreach = _dependabot_entries(
                path, result.value, corpus
            )
            read.named |= named
            read.unreach |= unreach
            read.eco_unread = read.eco_unread or eco_unread
            for entry in found:
                if notes:  # a part of the file is unread: coverage is not provable
                    entry.caveat = entry.caveat or "unread keys"
            entries += found
            off += [_Off(e, f"{path}: {x}") for e, x in switched]
            if notes:
                unread.append(unknown(path, label, notes[0]))
    for path in repo.tracked:
        # A self-hosted Renovate config, another bot's file, a root `config.js` that
        # names renovate: a bot config the code does not read, so it may cover a
        # manifest and the absence of a bot is not proven.
        if path not in configs and (
            _OTHER_BOT.search(path)
            or (path == "config.js" and "renovate" in (_read(repo, path) or "").lower())
        ):
            configs.append(path)
            read.renovate_unread = True
            unread.append(unknown(path, "bot config", "not a config this check reads"))
    tracked = set(repo.tracked)
    for path in _RENOVATE_ORDER:
        if path not in tracked:
            continue
        if path == "package.json":
            try:
                pkg = strict_json(repo.read(path))
            except ValueError:
                read.renovate_unread = True
                unread.append(unknown(path, "package.json", "not valid JSON"))
                break
            if isinstance(pkg, dict) and pkg.get("renovate") is not None:
                renovate(path, "package.json renovate", pkg["renovate"])
            break
        configs.append(path)
        if path not in _RENOVATE_JSON:
            read.renovate_unread = True
            unread.append(unknown(path, "Renovate config", "JSON5 or rc file not read"))
            break
        try:
            doc = strict_json(repo.read(path))
        except ValueError:
            read.renovate_unread = True
            unread.append(unknown(path, "Renovate config", "not valid JSON"))
            break
        renovate(path, "Renovate config", doc)
        break  # Renovate uses the first config it finds and ignores the rest
    return read


@dataclass(frozen=True)
class BotEvidence:
    """What the code read of dependency-update coverage: the manifests (path and
    ecosystem), the bot config files, one reading per manifest (GOOD covered, BAD
    uncovered, UNKNOWN unread) and the `floor`: what code proves is wrong."""

    manifests: list[tuple[str, str]]
    configs: list[str]
    members: list[Member]
    floor: list[str]

    def reading(self) -> list[str]:
        word = {GOOD: "covered", BAD: "uncovered", UNKNOWN: "unread"}
        return [
            f"{m.path}: {word[m.state]}" + (f": {m.why}" if m.why else "")
            for m in self.members
        ]


def _ecosystem_label(path: str) -> str:
    return "/".join(_dependabot_ecosystems(path) or ()) or "unknown"


def bot_coverage_evidence(repo: Repo) -> BotEvidence:
    """Evidence for the judged `dependency-update-tool`; it never gives a status.
    Each inventoried manifest is read against the bot entries: a Dependabot update
    with that `package-ecosystem` and a `directory` that reaches it, or a Renovate
    config (every manager is on by default). A config the code cannot fully read,
    or a routine described in prose, leaves a manifest UNKNOWN. The floor holds
    what code proves: no bot config at all, a manifest no entry names, a config
    read as switched off."""
    found = manifest_inventory(repo)
    manifests = [(p, _ecosystem_label(p)) for p in found]
    if not found:
        return BotEvidence([], [], [], [])
    members: list[Member] = []
    if _tomllib is None:
        unread_toml = [p for p in found if _basename(p) == "pyproject.toml"]
        found = [p for p in found if p not in unread_toml]
        members += [unknown(p, "pyproject.toml", NO_TOML) for p in unread_toml]
    corpus = "\n".join(_read(repo, p) or "" for p in found)
    bot = _bot_entries(repo, corpus)
    entries, unread, off, configs = bot.entries, bot.unread, bot.off, bot.configs
    bots = {m.path for m in unread} | {e.path for e in entries}
    routines: list[Member] = []
    for path in repo.tracked:
        prose = (
            _DOC.search(path)
            or path.endswith((".sh", ".bash"))
            or _basename(path) == "Makefile"
            or _WORKFLOW.match(path)
        )
        if path in bots or not prose or _NOT_PRODUCT.search(path):
            continue
        text = _read(repo, path) or ""
        for number, line in enumerate(text.splitlines(), 1):
            if _ROUTINE.search(line):
                routines.append(
                    unknown(
                        path,
                        f"line {number}",
                        "a routine may be described here; prose is the reader's to judge",
                    )
                )
                break
    floor: list[str] = []
    if not configs and not unread:
        floor.append("no bot config file is tracked")
    live = {x for e in entries for x in e.ecosystems or ()}
    for manifest in found:
        covered = [e.covers(manifest) for e in entries]
        eco = _dependabot_ecosystems(manifest)
        if True in covered:
            members.append(good(manifest, "updated by a bot entry"))
            continue
        doubt = [m for m in unread] + routines
        # A floor entry is exactly a manifest the code reads as definitely uncovered:
        # no entry covers or may cover it (every entry that names an ecosystem that may
        # cover it returns not-covered: its folder is not above the manifest, or it is
        # switched off) and nothing is unread that might (an item or file whose
        # ecosystem or directory is unread, an unread Renovate or other bot config). A
        # manifest with no known Dependabot ecosystem is not provable against
        # Dependabot items.
        plausible = set(_dependabot_plausible(manifest) or ())
        if (
            None not in covered
            and not bot.eco_unread
            and not bot.renovate_unread
            and (eco is not None or not bot.named)
            and not plausible & bot.unreach
        ):
            notes = [
                o.note for o in off if o.ecosystem is None or o.ecosystem in plausible
            ]
            if notes:
                where = (
                    "; no live entry's folder reaches it" if plausible & live else ""
                )
                floor.append(f"{manifest}: switched off: " + "; ".join(notes) + where)
            elif plausible & live:
                floor.append(f"{manifest}: no live entry's folder reaches it")
            else:
                floor.append(f"{manifest}: no bot entry names its ecosystem")
        if None in covered:
            why = next(
                (e.caveat for e, c in zip(entries, covered) if c is None and e.caveat),
                "no entry's directory provably reaches it",
            )
            members.append(
                unknown(manifest, "bot coverage", f"an entry may not reach it ({why})")
            )
        elif doubt:
            members.append(
                unknown(manifest, "bot coverage", f"{doubt[0].path}: {doubt[0].why}")
            )
        elif entries and eco is None and any(e.ecosystems for e in entries):
            members.append(
                unknown(
                    manifest,
                    "bot coverage",
                    "no Dependabot ecosystem is known for this manifest",
                )
            )
        else:
            why = "no bot entry covers it" + "".join(f"; {o.note}" for o in off)
            members.append(bad(manifest, "bot coverage", why))
    return BotEvidence(
        manifests,
        sorted(set(configs)),
        sorted(members, key=_key),
        list(dict.fromkeys(floor)),
    )


# ----------------------------------------------------------------- runbook-current

_RUNBOOK = re.compile(r"(?i)runbook|restore|rebuild|recover|disaster")
_MD_LINK = re.compile(r"\]\(\s*<?([^)\s>]+)")
_TICKED = re.compile(r"`([^`\n]+)`")
_PATHLIKE = re.compile(r"[\w.-]+(?:/[\w.-]+)*")
_PATH_EXT = (
    ".tf", ".yml", ".yaml", ".sh", ".py", ".json", ".toml", ".service", ".timer",
    ".conf", ".sql", ".env", ".md", ".txt", ".cfg", ".ini", ".js", ".ts",
)  # fmt: skip


def durable_state_files(repo: Repo, files: list[ComposeFile]) -> list[str]:
    """The files that declare durable state: IaC with a backup option or a state
    resource, and Compose files with a volume or a writable bind mount."""
    out = [
        p
        for p in iac_files(repo)
        if _BACKUP_WORD.search(repo.read(p)) or _STATE_RESOURCE.search(repo.read(p))
    ]
    out += [f.path for f in files if f.parsed and _compose_state([f])]
    return sorted(set(out))


_DB_IMAGE = re.compile(
    r"(?i)(?:^|/)(?:postgres|postgis|timescaledb|mysql|mariadb|mongo|mongodb|redis"
    r"|valkey|keydb|couchdb|cassandra|scylla|influxdb|clickhouse|cockroach|neo4j"
    r"|surrealdb|rethinkdb|minio|etcd|elasticsearch|opensearch|rabbitmq)(?:[:@]|$)"
)


def database_compose_files(files: list[ComposeFile]) -> list[str]:
    """Parsed Compose files with a service from a database or object-store image: a
    declared store the file's volumes do not confirm as durable (UNKNOWN)."""
    return sorted(
        f.path
        for f in files
        if f.parsed
        and any(
            isinstance(svc.get("image"), str) and _DB_IMAGE.search(svc["image"])
            for svc in f.services.values()
        )
    )


def doc_links(repo: Repo, path: str) -> set[str]:
    """The tracked files a Markdown file links to by a relative path."""
    out: set[str] = set()
    folder = posixpath.dirname(path)
    for target in _MD_LINK.findall(repo.read(path)):
        target = target.split("#", 1)[0].split("?", 1)[0]
        if not target or "://" in target or target.startswith(("mailto:", "#")):
            continue
        joined = (
            target.lstrip("/")
            if target.startswith("/")
            else posixpath.join(folder, target)
        )
        out.add(posixpath.normpath(joined))
    return out & set(repo.tracked)


def reachable_from_readme(repo: Repo) -> set[str]:
    seen: set[str] = set()
    todo = [p for p in repo.tracked if re.fullmatch(r"(?i)readme(?:\.\w+)?", p)]
    while todo:
        path = todo.pop()
        if path in seen:
            continue
        seen.add(path)
        if re.search(r"(?i)\.(?:md|markdown)$", path):
            todo += sorted(doc_links(repo, path) - seen)
    return seen


def named_paths(text: str) -> set[str]:
    """Repo paths a doc names: backticked tokens and link targets that read as a
    path (a `/`, or a known file extension)."""
    tokens = set(_TICKED.findall(text))
    tokens |= {t.split("#", 1)[0] for t in _MD_LINK.findall(text)}
    out = set()
    for token in tokens:
        token = token.strip().removeprefix("./")
        if (
            token
            and "://" not in token
            and _PATHLIKE.fullmatch(token)
            and not set(token) <= {"."}
            and ("/" in token or token.endswith(_PATH_EXT))
        ):
            out.add(token)
    return out


def _unread_state_files(repo: Repo, files: list[ComposeFile]) -> list[Member]:
    """Files that may hold state and that no reader here parses (an UNKNOWN each)."""
    members: list[Member] = [
        unknown(f.path, "Compose file", f"not parsed ({f.reason})")
        for f in _unparsed(files)
    ]
    members += [
        unknown(p, "IaC file", "JSON IaC is not read")
        for p in iac_files(repo)
        if p.endswith(".tf.json")
    ]
    return members + unread_links(repo, iac=True)


def runbook_evidence(repo: Repo, files: list[ComposeFile]) -> list[str]:
    """Every file the code found that bears on durable state: the confirmed state
    files, the suspects (every detector `_declares_state` uses) and the files it
    could not read. A judged `not-applicable` is refused while this is not empty."""
    state = durable_state_files(repo, files)
    suspects = set(census(repo).state) | set(database_compose_files(files))
    unread = {m.path for m in _unread_state_files(repo, files)}
    return sorted({*state, *suspects, *unread})


def runbook_docs(repo: Repo) -> list[str]:
    """The tracked docs whose names say they are a runbook."""
    return [p for p in repo.tracked if _DOC.search(p) and _RUNBOOK.search(p)]


def runbook_current(repo: Repo, files: list[ComposeFile]) -> CheckResult:
    """A runbook is present, reachable from the README, and every path it names is
    tracked. That it is current against the code beyond those paths is the
    model's reading: `_runbook_row` turns this row's pass into `not-assessed` until
    the model has judged it. The state inventory is the confirmed state
    files and every config file that may hold state; a suspect with no runbook is
    `not-assessed`. This never returns `not-applicable`: with an empty inventory the
    row awaits the model's judgment of "no durable state" (`judged_rows` takes it, and
    refuses it wherever `runbook_evidence` finds a file)."""
    check = "runbook-current"
    state = durable_state_files(repo, files)
    suspects = sorted(
        (set(census(repo).state) | set(database_compose_files(files))) - set(state)
    )
    members: list[Member] = []
    if not state and not suspects:
        members = _unread_state_files(repo, files)
        if not members:
            # The code never gives `not-applicable` here: `judged_rows` takes the
            # model's "no durable state", and refuses it wherever code found evidence.
            return CheckResult(check, NOT_ASSESSED, NO_STATE_JUDGMENT)
        return settle(check, members, "no durable state")
    books = runbook_docs(repo)
    if not books:
        for p in state:
            members.append(
                bad(p, "durable state", "no runbook-named doc is tracked", "med")
            )
        for p in suspects:
            members.append(unknown(p, "state", f"state not confirmed: {p}"))
        return settle(check, members, "no durable state")
    tracked = set(repo.tracked)
    reach = reachable_from_readme(repo)
    for book in books:
        folder = posixpath.dirname(book)
        found = False
        for token in sorted(named_paths(repo.read(book))):
            here = posixpath.normpath(posixpath.join(folder, token))
            if not any(
                c in tracked or any(t.startswith(c + "/") for t in tracked)
                for c in (token, here)
            ):
                found = True
                members.append(
                    bad(book, f"names {token}", "which is not tracked", "med")
                )
        if book not in reach:
            found = True
            members.append(
                bad(
                    book,
                    "reachability",
                    "not reachable from the README by a relative link",
                )
            )
        if not found:
            members.append(good(book, "runbook"))
    return settle(check, members, "no durable state")


# --------------------------------------------------------------- judged inventories

# Strict environment reads (a literal name at a read site). The code floor of
# `undocumented-env-var`: a name read like this and written in no doc is a finding;
# its absence proves nothing, so it can lower a row and never raise one.
_ENV_READ = re.compile(
    r"""(?x)
    (?:\benviron(?:\.(?:get|setdefault|pop))?\s*[\[(]\s*|\bgetenv\s*\(\s*
      |\b(?:Getenv|LookupEnv)\s*\(\s*|\bprocess\.env\s*\[\s*
      |\bENV(?:\.fetch\s*\(|\s*\[)\s*
      |\benv::var(?:_os)?\s*\(\s*|\$_ENV\s*\[\s*)
    ["']([A-Za-z_][A-Za-z0-9_]*)["']
    |\bprocess\.env\.([A-Za-z_][A-Za-z0-9_]*)
    """
)
_ENV_DESTRUCT = re.compile(r"\{([^{}]*)\}\s*=\s*process\.env\b")
_COMMENT_LINE = re.compile(r"^\s*(?://|#|\*|/\*)")
_OS_ENV = frozenset(
    [
        "PATH",
        "HOME",
        "USER",
        "PWD",
        "SHELL",
        "TERM",
        "LANG",
        "TMPDIR",
        "TEMP",
        "TMP",
        "HOSTNAME",
    ]
)
_ENV_EXAMPLE = re.compile(
    r"(?i)(?:^|/)\.?env[\w.-]*\.(?:example|sample|template|dist)$"
)


def env_reads(text: str) -> dict[str, int]:
    """The names a source file reads by a literal name, each with its first line."""
    out: dict[str, int] = {}
    for number, line in enumerate(text.splitlines(), 1):
        if _COMMENT_LINE.match(line):
            continue
        for a, b in _ENV_READ.findall(line):
            out.setdefault(a or b, number)
        for group in _ENV_DESTRUCT.findall(line):
            for part in (p.strip() for p in group.split(",")):
                found = re.match(r"[A-Za-z_][A-Za-z0-9_]*", part)
                if found:
                    out.setdefault(found.group(0), number)
    return {k: v for k, v in out.items() if k not in _OS_ENV}


def env_floor(repo: Repo) -> list[str]:
    doc_paths = [p for p in repo.tracked if _DOC.search(p) or _ENV_EXAMPLE.search(p)]
    texts = {p: _read(repo, p) for p in doc_paths}
    docs = "\n".join(t for t in texts.values() if t is not None)
    unread = [p for p, t in texts.items() if t is None]
    suffix = f" (not read: {', '.join(unread[:3])})" if unread else ""
    out: list[str] = []
    for path in repo.tracked:
        if _NOT_PRODUCT.search(path) or not path.endswith(_SOURCE_EXT):
            continue
        text = _read(repo, path) or ""
        for name, line in sorted(env_reads(text).items(), key=lambda kv: kv[1]):
            if not re.search(
                rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])", docs
            ):
                out.append(f"{path}:{line} {name} is read and named in no doc{suffix}")
    return out


JUDGED_INVENTORY = {
    "health-signal": "health",
    "failure-notification": "failure",
    "undocumented-env-var": "env",
}


def _runbook_members(repo: Repo) -> list[str]:
    try:
        return runbook_evidence(repo, load_compose(repo))
    except Exception:  # noqa: BLE001  a Compose loader that failed is no proof of none
        return ["a Compose file that could not be loaded"]


def judged_context(repo: Repo) -> dict[str, dict[str, list[str]]]:
    """Per judged-over-inventory check, the files the code found that bear on it
    (`members`, over-inclusive) and what it can already prove is wrong (`floor`).
    `runbook-current`'s members are every file bearing on durable state (the floor
    for a judged `not-applicable`). `dependency-update-tool` adds the evidence it was read from: `manifests` (path
    and ecosystem), `bot_configs` (paths) and `reading` (per manifest: covered,
    uncovered or unread, with the reason). Printed in every report, with or without
    `--judged`."""
    c = census(repo)
    out: dict[str, dict[str, list[str]]] = {
        check: {
            "members": sorted(getattr(c, attr)),
            "floor": env_floor(repo) if check == "undocumented-env-var" else [],
        }
        for check, attr in JUDGED_INVENTORY.items()
    }
    bots = bot_coverage_evidence(repo)
    out["runbook-current"] = {"members": _runbook_members(repo), "floor": []}
    out["dependency-update-tool"] = {
        "members": sorted(path for path, _ in bots.manifests),
        "floor": bots.floor,
        "manifests": [f"{path} ({eco})" for path, eco in bots.manifests],
        "bot_configs": bots.configs,
        "reading": bots.reading(),
    }
    return out


# ----------------------------------------------------------- workflow helpers


def _on_triggers(doc: Any) -> list[str]:
    on = doc.get("on") if isinstance(doc, dict) else None
    if isinstance(on, str):
        return [on]
    if isinstance(on, list):
        return [t for t in on if isinstance(t, str)]
    if isinstance(on, dict):
        return [str(k) for k in on]
    return []


def _wf_jobs(doc: Any) -> dict[str, dict[str, Any]]:
    jobs = doc.get("jobs") if isinstance(doc, dict) else None
    return (
        {str(n): j for n, j in jobs.items() if isinstance(j, dict)}
        if isinstance(jobs, dict)
        else {}
    )


def _wf_steps(job: Mapping[str, Any]) -> list[dict[str, Any]]:
    steps = job.get("steps")
    return [s for s in steps if isinstance(s, dict)] if isinstance(steps, list) else []


# ------------------------------------------------------------------- ci-cost (#890)
#
# What the check reads: every `.github/workflows/*.y(a)ml` through the YAML-subset
# parser (the static half, per workflow, with a `file:line`) and, when the user
# supplies it, a closed JSON export of the run history and billing (`--ci-cost`).
# Nothing here calls `gh` or any other credentialed command: the export is
# collected by the user or an approved collector, and the budget for collecting it
# is the playbook's guidance. Without the export the minutes are "not measured" and
# the reason is "Needs X: workflow runs".

_WORKFLOW = re.compile(r"^\.github/workflows/[^/]+\.ya?ml$")
# Included Linux-equivalent minutes a month, by plan (the billing page's table;
# the included-minutes page, S20 in shared/audit/sources.md).
PLAN_INCLUDED = {"free": 2000, "pro": 3000, "team": 3000, "enterprise": 50000}
# USD per minute in thousandths, by billing SKU, from
# https://docs.github.com/en/billing/reference/actions-runner-pricing (S20, read
# 2026-12-18). The export names a SKU per job; the code derives the rate from it.
RATES: dict[str, int] = {
    "actions_linux_slim": 2, "actions_linux": 6, "actions_linux_arm": 5,
    "actions_windows": 10, "actions_windows_arm": 10, "actions_macos": 62,
    "linux_2_core_advanced": 6, "linux_4_core": 12, "linux_8_core": 22,
    "linux_16_core": 42, "linux_32_core": 82, "linux_64_core": 162,
    "linux_96_core": 252, "windows_4_core": 22, "windows_8_core": 42,
    "windows_16_core": 82, "windows_32_core": 162, "windows_64_core": 322,
    "windows_96_core": 552, "macos_l": 77,
    "linux_2_core_arm": 5, "linux_4_core_arm": 8, "linux_8_core_arm": 14,
    "linux_16_core_arm": 26, "linux_32_core_arm": 50, "linux_64_core_arm": 98,
    "windows_2_core_arm": 8, "windows_4_core_arm": 14, "windows_8_core_arm": 26,
    "windows_16_core_arm": 50, "windows_32_core_arm": 98, "windows_64_core_arm": 194,
    "macos_xl": 102, "linux_4_core_gpu": 52, "windows_4_core_gpu": 102,
}  # fmt: skip
# The standard runners (free on a public repo); every other SKU is a larger runner,
# billed on a public repo too.
STANDARD_SKUS = frozenset(
    [
        "actions_linux_slim", "actions_linux", "actions_linux_arm",
        "actions_windows", "actions_windows_arm", "actions_macos",
    ]
)  # fmt: skip
SELF_HOSTED = "self-hosted"
# The runner labels GitHub fixes and the SKU each bills as (the supported-runners and
# larger-runners tables of /en/actions/reference/runners/github-hosted-runners and
# /larger-runners, read 2026-12-18). Linux and Windows larger runners carry
# admin-chosen names: no label implies their SKU.
LABEL_SKU: dict[str, str] = {
    **dict.fromkeys(
        ["ubuntu-latest", "ubuntu-26.04", "ubuntu-24.04", "ubuntu-22.04"],
        "actions_linux",
    ),
    **dict.fromkeys(
        ["ubuntu-26.04-arm", "ubuntu-24.04-arm", "ubuntu-22.04-arm"],
        "actions_linux_arm",
    ),
    "ubuntu-slim": "actions_linux_slim",
    **dict.fromkeys(
        ["windows-latest", "windows-2025", "windows-2025-vs2026", "windows-2022"],
        "actions_windows",
    ),
    **dict.fromkeys(["windows-11-arm", "windows-11-vs2026-arm"], "actions_windows_arm"),
    **dict.fromkeys(
        [
            "macos-latest",
            "macos-26",
            "macos-15",
            "macos-26-intel",
            "macos-15-intel",
            "xcode-27",
        ],
        "actions_macos",
    ),
    **dict.fromkeys(
        ["macos-latest-large", "macos-26-large", "macos-15-large"], "macos_l"
    ),
    **dict.fromkeys(
        [
            "macos-latest-xlarge",
            "macos-26-xlarge",
            "macos-15-xlarge",
            "xcode-27-xlarge",
        ],
        "macos_xl",
    ),
}
RATES_STATES = ("confirmed", "unconfirmed", "changed")
VISIBILITIES = ("public", "private")
BASES = ("measured", "estimated")
CUT_BASES = (*BASES, "projected")
STATIC_CUT_KINDS = (
    "os-matrix",
    "heavy-runner",
    "no-concurrency",
    "no-cache",
    "frequent-schedule",
    "no-timeout",
    "artifact-retention",
)
# Cuts only a reader of the run data can see. None is `paths` or `paths-ignore`:
# the fleet rule keeps the always-reporting `ci-ok` job and never skips a
# pull_request workflow by path.
MODEL_CUT_KINDS = (
    "bot-full-suite",
    "no-doc-skip",
    "many-small-jobs",
    "duplicate-version-legs",
    "long-timeout",
    "self-hosted-runner",
)
# These two rest on a change nobody has made (a shorter time-out, a runner of one's
# own), so their saving is a projection and nothing else.
PROJECTED_ONLY_KINDS = ("long-timeout", "self-hosted-runner")
CUT_KINDS = STATIC_CUT_KINDS + MODEL_CUT_KINDS
PATHS_ADVICE = re.compile(
    r"(?i)\bpaths(?:-ignore)?\s*:|\bpaths-ignore\b|\bpath filters?\b|\.paths\b"
    r"|\bby paths?\b"
)
# More than this share of the included minutes wasted is High; more than this a
# month used is Med; a public repo with no larger runner never rates above Low.
WASTE_HIGH = Fraction(1, 20)
USAGE_MED = Fraction(1, 10)
MAX_MINUTES = Fraction(10**9)
# No export given (distinct from a JSON `null`, which is a refused document).
NOT_GIVEN: Any = object()
NO_RUNS_REASON = "Needs X: workflow runs"
NO_RUNS_IN_WINDOW = "Needs X: workflow runs (none in the last 30 days)"
UNCONFIRMED_RATES_REASON = "Needs X: GitHub billing docs (rates of 2026-12-18 used)"
RATES_CHANGED_REASON = "Needs X: rate table update"
SKU_REASON = "Needs X: billing SKU for runner label"
PLAN_ASSUMED_REASON = "Needs X: billing scope (plan assumed)"


@dataclass
class Workflow:
    path: str
    text: str
    parsed: bool
    value: Any = None
    reason: str | None = None


def load_workflows(repo: Repo, skill_dir: str | None = None) -> list[Workflow]:
    """Parse every tracked workflow file with the bundled YAML-subset parser.

    Raises when a file cannot be read or the parser is missing; a file outside the
    subset comes back with `parsed` False and the parser's reason."""
    paths = [p for p in repo.tracked if _WORKFLOW.match(p)]
    out: list[Workflow] = [
        Workflow(p, "", False, reason=LINK_REASON)
        for p in repo.unreadable
        if _WORKFLOW.match(p)
    ]
    if not paths:
        return out
    parser = load_helper("yaml_subset.py", skill_dir)
    for path in paths:
        text = repo.read(path)
        result = parser.parse(text)
        if result.ok:
            out.append(Workflow(path, text, True, value=result.value))
        else:
            out.append(Workflow(path, text, False, reason=result.reason))
    return out


def cron_field(field_text: str, low: int, high: int) -> set[int] | None:
    """The values a cron field names, None when it is not valid cron."""
    out: set[int] = set()
    for part in field_text.split(","):
        step = 1
        stepped = "/" in part
        if stepped:
            part, _, step_text = part.partition("/")
            if not re.fullmatch(r"[0-9]+", step_text) or int(step_text) < 1:
                return None
            step = int(step_text)
        if part == "*":
            first, last = low, high
        elif re.fullmatch(r"[0-9]+-[0-9]+", part):
            first, last = (int(x) for x in part.split("-"))
        elif re.fullmatch(r"[0-9]+", part):
            first = int(part)
            last = high if stepped else first
        else:
            return None
        if not (low <= first <= last <= high):
            return None
        out.update(range(first, last + 1, step))
    return out


def cron_runs_per_day(expr: str) -> int | None:
    """How many times a day a five-field cron expression can fire (minute times
    hour; the day and month fields only take days away), None when invalid."""
    fields = expr.split()
    if len(fields) != 5:
        return None
    minutes, hours = cron_field(fields[0], 0, 59), cron_field(fields[1], 0, 23)
    if minutes is None or hours is None:
        return None
    return len(minutes) * len(hours)


@dataclass(frozen=True)
class StaticCut:
    path: str
    line: int
    kind: str
    detail: str

    @property
    def ref(self) -> str:
        return f"{self.path}:{self.line}"


def _runner_family(text: str) -> str | None:
    low = text.lower()
    if "ubuntu" in low or "linux" in low:
        return "linux"
    if "windows" in low:
        return "windows"
    if "macos" in low or "mac-" in low:
        return "macos"
    return None


def _matrix_values(matrix: Any) -> list[str]:
    out: list[str] = []
    if not isinstance(matrix, dict):
        return out
    for key, value in matrix.items():
        # An `exclude` only removes combinations: an OS it names alone is no leg.
        if key == "include" and isinstance(value, list):
            for item in value:
                out += _matrix_values(
                    {k: v for k, v in item.items() if k != "include"}
                    if isinstance(item, dict)
                    else {}
                )
        elif key in ("os", "runner", "runs-on", "platform", "image"):
            out += (
                [v for v in value if isinstance(v, str)]
                if isinstance(value, list)
                else [str(value)]
            )
    return out


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _job_block(lines: list[str], job: str) -> tuple[int, int] | None:
    """The line range (0-based, end exclusive) of one job's block: inside the
    top-level `jobs:` mapping, at the indent its first entry sets, whether the key is
    quoted or has a trailing comment. A same-named key elsewhere in the file (an
    `env:` entry, a step's `with:`) is not the job."""
    comment = r"\s*(?:#.*)?"
    top = next(
        (
            i
            for i, ln in enumerate(lines)
            if re.fullmatch(rf"""(?:"jobs"|'jobs'|jobs)\s*:{comment}""", ln)
        ),
        None,
    )
    if top is None:
        return None
    name = re.escape(job)
    child: int | None = None
    start: int | None = None
    for i in range(top + 1, len(lines)):
        ln = lines[i]
        if not ln.strip() or ln.lstrip().startswith("#"):
            continue
        indent = _indent(ln)
        if indent == 0:
            if start is not None:
                return start, i
            break  # the next top-level key: the jobs mapping ended
        if child is None:
            child = indent
        if indent == child:
            if start is not None:
                return start, i
            if re.fullmatch(rf"""\s*(?:"{name}"|'{name}'|{name})\s*:{comment}""", ln):
                start = i
    if start is None:
        return None
    return start, len(lines)


def _line_after(lines: list[str], job: str, pattern: str) -> int:
    """The line of `pattern` inside the job's own block, else the job's line, else
    the `jobs:` line, else 1."""
    block = _job_block(lines, job)
    if block is None:
        return next(
            (i + 1 for i, ln in enumerate(lines) if re.match(r"jobs\s*:", ln)), 1
        )
    start, end = block
    for i in range(start + 1, end):
        if re.match(rf"\s*{pattern}", lines[i]):
            return i + 1
    return start + 1


def _first_line(lines: list[str], pattern: str) -> int:
    for i, ln in enumerate(lines):
        if re.search(pattern, ln) and not ln.lstrip().startswith("#"):
            return i + 1
    return 1


_OS_SPECIFIC = re.compile(
    r"(?i)macos|windows|xcode|powershell|pwsh|\.exe\b|brew\b|winget|choco\b|msbuild|\.app\b|swift"
)


def static_cuts(wf: Workflow) -> list[StaticCut]:
    """The cuts a workflow's own text shows, each with its `file:line`. The kinds
    are `STATIC_CUT_KINDS`; there is no cut that skips a pull_request workflow by
    path (the fleet rule). A heavy runner is a candidate: the model reads whether
    a step needs the OS."""
    doc = wf.value if isinstance(wf.value, dict) else {}
    lines = wf.text.splitlines()
    jobs = _wf_jobs(doc)
    found: list[StaticCut] = []

    def add(kind: str, line: int, detail: str) -> None:
        found.append(StaticCut(wf.path, line, kind, detail))

    triggers = _on_triggers(doc)
    for name, job in jobs.items():
        strategy = job.get("strategy")
        matrix = strategy.get("matrix") if isinstance(strategy, dict) else None
        families = {f for v in _matrix_values(matrix) if (f := _runner_family(v))}
        if len(families) >= 2:
            add(
                "os-matrix",
                _line_after(lines, name, r"matrix\s*:"),
                f"job {name} runs on {', '.join(sorted(families))}",
            )
        runs_on = job.get("runs-on")
        steps_text = " ".join(
            f"{s.get('run', '')} {s.get('shell', '')} {s.get('uses', '')}"
            for s in _wf_steps(job)
        )
        if (
            isinstance(runs_on, str)
            and "$" not in runs_on
            and _runner_family(runs_on) in ("windows", "macos")
            and not _OS_SPECIFIC.search(steps_text)
        ):
            add(
                "heavy-runner",
                _line_after(lines, name, r"runs-on\s*:"),
                f"job {name} runs on {runs_on} with no step that needs that OS",
            )
    names = [n for n, j in jobs.items() if "uses" not in j]
    for name in names:
        if "timeout-minutes" not in jobs[name]:
            add(
                "no-timeout",
                _line_after(lines, name, r"runs-on\s*:"),
                f"job {name} has no timeout-minutes",
            )
            break
    if "pull_request" in triggers or "pull_request_target" in triggers:
        top = doc.get("concurrency")
        cancelling = [top] + [j.get("concurrency") for j in jobs.values()]
        if not any(
            isinstance(c, dict)
            and str(c.get("cancel-in-progress", "")).strip().lower()
            not in ("", "false")
            for c in cancelling
        ):
            add(
                "no-concurrency",
                _first_line(lines, r"\bpull_request(?:_target)?\b"),
                "no concurrency group that cancels in progress",
            )
    cached = False
    uncached: tuple[int, str] | None = None
    for job in jobs.values():
        for step in _wf_steps(job):
            uses = step.get("uses")
            if not isinstance(uses, str):
                continue
            with_raw = step.get("with")
            with_: dict[str, Any] = with_raw if isinstance(with_raw, dict) else {}
            if uses.startswith("actions/cache"):
                cached = True
            if re.match(
                r"(?:actions/setup-(?:node|python|java|dotnet)|ruby/setup-ruby)@", uses
            ):
                if "cache" in with_ or "bundler-cache" in with_:
                    cached = True
                elif uncached is None:
                    uncached = (_first_line(lines, re.escape(uses)), uses)
            if uses.startswith("actions/upload-artifact"):
                days = with_.get("retention-days")
                if (
                    days is None
                    or not re.fullmatch(r"[0-9]+", str(days))
                    or int(str(days)) > 30
                ):
                    add(
                        "artifact-retention",
                        _first_line(lines, re.escape(uses)),
                        "artifact retention is unset or above 30 days",
                    )
    if uncached and not cached:
        add("no-cache", uncached[0], f"{uncached[1]} with no dependency cache")
    schedule = (
        doc.get("on", {}).get("schedule") if isinstance(doc.get("on"), dict) else None
    )
    for entry in schedule if isinstance(schedule, list) else []:
        cron = entry.get("cron") if isinstance(entry, dict) else None
        runs = cron_runs_per_day(cron) if isinstance(cron, str) else None
        if isinstance(cron, str) and runs is not None and runs > 1:
            add(
                "frequent-schedule",
                _first_line(lines, re.escape(cron)),
                f"cron `{cron}` can run {runs} times a day",
            )
    return sorted(found, key=lambda c: (c.path, c.line, c.kind))


def _number(
    raw: Any, what: str, *, positive: bool = False, maximum: Fraction = MAX_MINUTES
) -> Fraction:
    """A finite non-negative JSON number as an exact fraction (a bool is not one)."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise BadInput(f"{what} is a number")
    if isinstance(raw, float) and not math.isfinite(raw):
        raise BadInput(f"{what} is a finite number")
    value = Fraction(str(raw)) if isinstance(raw, float) else Fraction(raw)
    if value < 0 or value > maximum or (positive and value == 0):
        raise BadInput(
            f"{what} is a number {'above' if positive else 'from'} 0 up to {maximum}"
        )
    return value


def _enum(raw: Any, allowed: Iterable[str], what: str) -> str:
    value = _contract.text(raw, what)
    options = list(allowed)
    if value not in options:
        raise BadInput(f"{what} is one of {options}")
    return value


def _whole(raw: Any, what: str, *, maximum: int = 10**9) -> int:
    value = _contract.count(raw, what, minimum=0)
    if value > maximum:
        raise BadInput(f"{what} is at most {maximum}")
    return value


_MATRIX_RUNNER = re.compile(r"\$\{\{\s*matrix\.([A-Za-z_][A-Za-z0-9_-]*)\s*\}\}")
MAX_LEGS = 256


def resolve_label(label: str) -> str | None:
    """The billing SKU of a label GitHub fixes (`self-hosted` for the self-hosted
    label), None for any other label: a custom one, a retired one or a larger
    runner's own name, whose SKU only the billing usage report states."""
    low = label.lower()
    return SELF_HOSTED if low == SELF_HOSTED else LABEL_SKU.get(low)


def _literal(value: Any) -> bool:
    """No expression anywhere inside the value."""
    if isinstance(value, str):
        return "${{" not in value
    if isinstance(value, list):
        return all(_literal(v) for v in value)
    if isinstance(value, dict):
        return all(_literal(k) and _literal(v) for k, v in value.items())
    return isinstance(value, (int, float, bool)) or value is None


def matrix_legs(matrix: Any) -> list[dict[str, Any]] | None:
    """Every leg of a literal `strategy.matrix`: the product of its axes less the
    `exclude` entries, with each `include` entry added to the legs it matches and
    standing as a leg of its own when it matches none. None when the matrix is not
    literal (an expression, `fromJSON`, a value that is not a list) or has more
    than `MAX_LEGS` legs."""
    if matrix is None:
        return [{}]
    if not isinstance(matrix, dict) or not _literal(matrix):
        return None
    axes = {k: v for k, v in matrix.items() if k not in ("include", "exclude")}
    include = matrix.get("include", [])
    exclude = matrix.get("exclude", [])
    if not isinstance(include, list) or not isinstance(exclude, list):
        return None
    if not all(isinstance(e, dict) and e for e in [*include, *exclude]):
        return None
    if any(not isinstance(v, list) or not v for v in axes.values()):
        return None
    size = 1
    for v in axes.values():
        size *= len(v)
    if size > MAX_LEGS:
        return None
    legs = (
        [dict(zip(axes, vals)) for vals in itertools.product(*axes.values())]
        if axes
        else []
    )
    legs = [
        leg
        for leg in legs
        if not any(all(k in leg and leg[k] == v for k, v in e.items()) for e in exclude)
    ]
    base = list(legs)
    for entry in include:
        keys = [k for k in entry if k in axes]
        hits = [leg for leg in base if all(leg[k] == entry[k] for k in keys)]
        if not hits:
            legs.append(dict(entry))
            continue
        for leg in hits:
            for k, v in entry.items():
                leg.setdefault(k, v)
    if not legs or len(legs) > MAX_LEGS:
        return None
    return legs


def _leg_runner(runs_on: Any, leg: Mapping[str, Any]) -> str | None:
    """The one runner label a leg runs on, or None when it cannot be read: an
    expression other than `matrix.<axis>`, a runner group, or a list of labels
    (`self-hosted` when the list holds it)."""
    if isinstance(runs_on, str):
        if "${{" in runs_on:
            match = _MATRIX_RUNNER.fullmatch(runs_on.strip())
            value = leg.get(match.group(1)) if match else None
            return value if isinstance(value, str) and "${{" not in value else None
        return runs_on
    if isinstance(runs_on, list):
        labels = [x for x in runs_on if isinstance(x, str) and "${{" not in x]
        if len(labels) != len(runs_on) or not labels:
            return None
        if any(x.strip().lower() == SELF_HOSTED for x in labels):
            return SELF_HOSTED
    return None


@dataclass(frozen=True)
class JobPlan:
    legs: Mapping[str, int]  # runner label -> matrix legs on it
    conditional: bool  # an `if:` on the job, or on a job it needs


@dataclass(frozen=True)
class WorkflowPlan:
    jobs: Mapping[str, JobPlan]
    unclear: tuple[str, ...]  # why a job cannot be rated, one line per job


def plan_workflow(wf: Workflow) -> WorkflowPlan:
    """What the workflow file says about each job: the runner labels and the legs
    a literal matrix gives each, and whether the job can be skipped. A job the
    code does not fully understand (a reusable workflow, an expression, a runner
    outside what `_leg_runner` reads) is listed in `unclear`, and the check is `not-assessed`:
    a guess is never evidence."""
    doc = wf.value if isinstance(wf.value, dict) else {}
    raw = doc.get("jobs")
    if not isinstance(raw, dict) or not raw:
        return WorkflowPlan({}, ("no jobs the code can read",))
    plans: dict[str, JobPlan] = {}
    unclear: list[str] = []
    skippable = {str(n): isinstance(j, dict) and "if" in j for n, j in raw.items()}
    for name, job in raw.items():
        name = str(name)
        if not isinstance(job, dict):
            unclear.append(f"job {name} is not a mapping")
            continue
        if "uses" in job:
            unclear.append(
                f"job {name} calls a reusable workflow (its minutes are the called workflow's)"
            )
            continue
        strategy = job.get("strategy")
        if strategy is not None and not isinstance(strategy, dict):
            unclear.append(f"job {name} has a strategy the code cannot read")
            continue
        legs = matrix_legs(strategy.get("matrix") if strategy else None)
        if legs is None:
            unclear.append(f"job {name} has a matrix that is not a literal")
            continue
        count: dict[str, int] = {}
        bad: str | None = None
        for leg in legs:
            label = _leg_runner(job.get("runs-on"), leg)
            if label is None:
                bad = f"job {name} has a runs-on the code cannot resolve"
                break
            count[label] = count.get(label, 0) + 1
        if bad:
            unclear.append(bad)
            continue
        plans[name] = JobPlan(count, False)
    needs: dict[str, list[str]] = {}
    for name, job in raw.items():
        n = job.get("needs") if isinstance(job, dict) else None
        needs[str(name)] = (
            [n]
            if isinstance(n, str)
            else [x for x in n if isinstance(x, str)]
            if isinstance(n, list)
            else []
        )

    def can_skip(name: str, seen: frozenset[str] = frozenset()) -> bool:
        if skippable.get(name) or name in seen:
            return skippable.get(name, False)
        return any(can_skip(p, seen | {name}) for p in needs.get(name, []))

    return WorkflowPlan(
        {n: JobPlan(p.legs, can_skip(n)) for n, p in plans.items()}, tuple(unclear)
    )


@dataclass(frozen=True)
class CiJob:
    name: str
    runner: str
    sku: str | None  # the billing SKU; None: not known, the job is unrated
    larger: bool
    multiplier: Fraction
    legs: int
    runs: int
    minutes: Fraction
    billable: Fraction
    basis: str


@dataclass(frozen=True)
class CiWorkflow:
    path: str
    runs: int
    median: Fraction
    jobs: tuple[CiJob, ...]
    sample_runs: int
    sample_calls: int


@dataclass(frozen=True)
class CiCut:
    path: str
    line: int
    job: str
    runner: str
    kind: str
    saved: Fraction
    basis: str
    fix: str


@dataclass(frozen=True)
class CiCostDoc:
    visibility: str
    plan: str
    included: int
    included_basis: str
    rates: str
    window_days: int
    workflows: tuple[CiWorkflow, ...]
    cuts: tuple[CiCut, ...]


_CI_KEYS = frozenset(
    [
        "repo_visibility",
        "plan",
        "included_minutes",
        "included_basis",
        "rates",
        "window_days",
        "workflows",
        "cuts",
    ]
)
_CI_WORKFLOW_KEYS = frozenset(
    ["path", "runs_month", "median_minutes", "jobs", "sample"]
)
_CI_JOB_KEYS = frozenset(
    [
        "name",
        "runner",
        "sku",
        "legs",
        "runs_month",
        "job_minutes",
        "billable_minutes_month",
        "basis",
    ]
)
_CI_SAMPLE_KEYS = frozenset({"runs", "calls"})
_CI_CUT_KEYS = frozenset(
    ["ref", "job", "runner", "kind", "minutes_saved_month", "basis", "fix"]
)
_CI_REF = re.compile(r"(.+?):([1-9][0-9]*)(?::[1-9][0-9]*)?")


def parse_ci_cost(
    raw: Any,
    found: Mapping[str, list[str]],
    static: Mapping[str, set[str]] | None = None,
    plans: Mapping[str, WorkflowPlan] | None = None,
) -> CiCostDoc:
    """The `--ci-cost` export as a closed document, or BadInput.

    `found` is every workflow the code found, with its lines; the export lists
    each of them once and every cut names one of them with a line that exists.
    `static` is the static cut kinds the code found per parsed workflow: a cut of
    a static kind must be one the code can find in that file. The billable
    minutes of each job are recomputed (each leg's median rounded up to the whole
    minute, times its multiplier, times its legs, times the month's runs) and an
    export whose figure is more than half a minute off is refused, as is a
    workflow whose cuts save more than it costs.

    `plans` is, per workflow the code fully understands, `plan_workflow`'s reading
    of it. The export lists every job of it and no other, once for each runner
    label its matrix uses, with `legs` equal to the legs on that label. A job
    without an `if:` (and none it needs) ran as often as the workflow; a skippable
    one ran at most that often. A runner's rate comes from its label: a standard
    label GitHub fixes must carry the billing `sku` the pinned table gives it, a
    self-hosted one `self-hosted` (not billed), and any other label a `sku` from
    the billing usage report or null; a `sku` outside `RATES` is refused. The rate
    is derived from the `sku`, never stated. A job with a null `sku` is unrated and
    the row is `not-assessed`. A workflow with runs in the month and no jobs
    listed is refused."""
    doc = _contract.closed(raw, "ci-cost document", _CI_KEYS)
    visibility = _enum(doc["repo_visibility"], VISIBILITIES, "repo_visibility")
    plan = _enum(doc["plan"], PLAN_INCLUDED, "plan")
    stated = _contract.optional(
        lambda r, w: _whole(r, w), doc["included_minutes"], "included_minutes"
    )
    basis = _enum(
        doc["included_basis"], ("billing", "plan-table", "assumed"), "included_basis"
    )
    if stated is None and basis == "billing":
        raise BadInput("included_basis billing needs included_minutes")
    if stated is not None and basis != "billing":
        raise BadInput(
            "included_minutes is the billing figure: included_basis is billing"
        )
    rates = _enum(doc["rates"], RATES_STATES, "rates")
    window = _whole(doc["window_days"], "window_days", maximum=366)
    if window < 1:
        raise BadInput("window_days is at least 1")
    listed = _contract.listed(doc["workflows"], "workflows")
    workflows: list[CiWorkflow] = []
    for n, item in enumerate(listed):
        where = f"workflows[{n}]"
        row = _contract.closed(item, where, _CI_WORKFLOW_KEYS)
        path = _contract.text(row["path"], f"{where}.path")
        if path not in found:
            raise BadInput(f"{where}.path is not a workflow in the repo")
        sample = _contract.closed(row["sample"], f"{where}.sample", _CI_SAMPLE_KEYS)
        runs = _whole(row["runs_month"], f"{where}.runs_month")
        jobs: list[CiJob] = []
        for m, job_raw in enumerate(_contract.listed(row["jobs"], f"{where}.jobs")):
            here = f"{where}.jobs[{m}]"
            job = _contract.closed(job_raw, here, _CI_JOB_KEYS)
            runner = _contract.text(job["runner"], f"{here}.runner")
            job_name = _contract.text(job["name"], f"{here}.name")
            sku = _contract.optional(_contract.text, job["sku"], f"{here}.sku")
            expected = resolve_label(runner)
            if expected is not None:
                if sku != expected:
                    raise BadInput(f"{here}.sku is {expected!r} for the label {runner}")
            elif sku is not None and sku != SELF_HOSTED and sku not in RATES:
                raise BadInput(
                    f"{here}.sku is a billing SKU from the pricing page, self-hosted or null"
                )
            larger = sku is not None and sku != SELF_HOSTED and sku not in STANDARD_SKUS
            rate = Fraction(RATES[sku], 6) if sku in RATES else Fraction(0)
            legs = _contract.count(job["legs"], f"{here}.legs", minimum=1)
            if legs > 10**6:
                raise BadInput(f"{here}.legs is at most 1000000")
            job_runs = _whole(job["runs_month"], f"{here}.runs_month")
            if job_runs > runs:
                raise BadInput(f"{here}.runs_month is more than the workflow's {runs}")
            jplan = ((plans or {}).get(path) or WorkflowPlan({}, ())).jobs.get(job_name)
            if plans and path in plans:
                if jplan is None:
                    raise BadInput(
                        f"{here}.name {job_name} is not a job of the workflow"
                    )
                if runner not in jplan.legs:
                    raise BadInput(
                        f"{here}: job {job_name} runs on {sorted(jplan.legs)}, not {runner}"
                    )
                if legs != jplan.legs[runner]:
                    raise BadInput(
                        f"{here}.legs is {legs}, but the matrix gives {jplan.legs[runner]} on {runner}"
                    )
                if not jplan.conditional and job_runs != runs:
                    raise BadInput(
                        f"{here}.runs_month is {job_runs}: a job with no `if:` runs "
                        f"as often as its workflow ({runs})"
                    )
            minutes = _number(job["job_minutes"], f"{here}.job_minutes", positive=True)
            billable = _number(
                job["billable_minutes_month"], f"{here}.billable_minutes_month"
            )
            want = math.ceil(minutes) * rate * legs * job_runs
            if abs(billable - want) > Fraction(1, 2):
                raise BadInput(
                    f"{here}.billable_minutes_month is {float(billable):g}, but "
                    f"{math.ceil(minutes)} min x {float(rate):g} x {legs} legs x {job_runs} runs is {float(want):g}"
                )
            jobs.append(
                CiJob(
                    job_name,
                    runner,
                    sku,
                    larger,
                    rate,
                    legs,
                    job_runs,
                    minutes,
                    billable,
                    _enum(job["basis"], BASES, f"{here}.basis"),
                )
            )
        _contract.once([f"{j.name} on {j.runner}" for j in jobs], f"{where} job")
        if plans and path in plans and (jobs or runs > 0):
            for job_id, jp in plans[path].jobs.items():
                used = {j.runner for j in jobs if j.name == job_id}
                if used != set(jp.legs):
                    raise BadInput(
                        f"{where}.jobs: job {job_id} runs on {sorted(jp.legs)}, "
                        f"the export lists {sorted(used)}"
                    )
        workflows.append(
            CiWorkflow(
                path,
                runs,
                _number(row["median_minutes"], f"{where}.median_minutes"),
                tuple(jobs),
                _whole(sample["runs"], f"{where}.sample.runs"),
                _whole(sample["calls"], f"{where}.sample.calls"),
            )
        )
    _contract.once([w.path for w in workflows], "workflow path")
    missing = sorted(set(found) - {w.path for w in workflows})
    if missing:
        raise BadInput(f"workflows lists every workflow in the repo; missing {missing}")
    cuts: list[CiCut] = []
    for n, item in enumerate(_contract.listed(doc["cuts"], "cuts")):
        where = f"cuts[{n}]"
        row = _contract.closed(item, where, _CI_CUT_KEYS)
        ref = _contract.ref(row["ref"], f"{where}.ref")
        match = _CI_REF.fullmatch(ref)
        assert match is not None  # `ref` matched the same grammar
        path, line = match.group(1), int(match.group(2))
        if path not in found or line > len(found[path]):
            raise BadInput(f"{where}.ref is not a line of a workflow in the repo")
        job = _contract.text(row["job"], f"{where}.job")
        runner = _contract.text(row["runner"], f"{where}.runner")
        # A cut belongs to one entry of the export (a job on one runner): the
        # entries differ in what they bill, and a free leg's saving is no waste.
        if not any(
            (j.name, j.runner) == (job, runner)
            for w in workflows
            if w.path == path
            for j in w.jobs
        ):
            raise BadInput(
                f"{where} names job {job} on {runner}, which is no job entry of {path}"
            )
        kind = _enum(row["kind"], CUT_KINDS, f"{where}.kind")
        basis = _enum(row["basis"], CUT_BASES, f"{where}.basis")
        if kind in PROJECTED_ONLY_KINDS and basis != "projected":
            raise BadInput(f"{where}.basis of a {kind} cut is projected")
        if (
            kind in STATIC_CUT_KINDS
            and static is not None
            and path in static
            and kind not in static[path]
        ):
            raise BadInput(f"{where}.kind {kind} is not a cut the code finds in {path}")
        fix = _contract.text(row["fix"], f"{where}.fix")
        if PATHS_ADVICE.search(fix):
            raise BadInput(
                f"{where}.fix recommends a path filter; use a changed-files check inside a job"
            )
        cuts.append(
            CiCut(
                path,
                line,
                job,
                runner,
                kind,
                _number(row["minutes_saved_month"], f"{where}.minutes_saved_month"),
                basis,
                fix,
            )
        )
    _contract.once(
        [f"{c.path}:{c.line}:{c.kind}:{c.job}:{c.runner}" for c in cuts], "cut"
    )
    for w in workflows:
        for j in w.jobs:
            saved = sum(
                (
                    c.saved
                    for c in cuts
                    if (c.path, c.job, c.runner) == (w.path, j.name, j.runner)
                ),
                Fraction(0),
            )
            if saved > j.billable:
                raise BadInput(
                    f"the cuts of job {j.name} on {j.runner} in {w.path} save more "
                    "minutes than it costs"
                )
    return CiCostDoc(
        visibility,
        plan,
        stated if stated is not None else PLAN_INCLUDED[plan],
        basis,
        rates,
        window,
        tuple(workflows),
        tuple(cuts),
    )


@dataclass(frozen=True)
class CiRating:
    severity: str | None  # low, med or high; None is a pass
    total: Fraction  # Linux-equivalent minutes a month, every job
    billed: Fraction  # what is billed: every job, or a public repo's larger runners
    waste: Fraction  # measured and estimated savings, capped at what is billed
    projected: Fraction  # listed beside the waste, never counted
    included: int
    cut_paths: tuple[str, ...]
    larger: Fraction  # minutes on larger runners: they stay billed on a public repo


def rate_ci_cost(doc: CiCostDoc, static: Iterable[StaticCut] = ()) -> CiRating:
    """The severity rules, in order. A public repo with no larger-runner job is
    capped at Low (standard runners are free there); a larger-runner job is billed
    on a public repo too and is rated as a private repo's. Waste above 5% of the
    included minutes is High, usage above 10% is Med, any cut at all is Low, none
    is a pass. A projected saving is listed and never counted."""
    static = list(static)
    larger = any(j.larger for w in doc.workflows for j in w.jobs)
    private = doc.visibility == "private"

    def billed(job: CiJob) -> Fraction:
        return job.billable if private or job.larger else Fraction(0)

    total = sum((j.billable for w in doc.workflows for j in w.jobs), Fraction(0))
    billed_total = sum((billed(j) for w in doc.workflows for j in w.jobs), Fraction(0))
    # A saving counts only on the entry it names, and only where that entry is
    # billed: any entry of a private repo, a larger-runner one of a public repo
    # (a standard runner's minutes there are free).
    waste = sum(
        (
            min(
                sum(
                    (
                        c.saved
                        for c in doc.cuts
                        if (c.path, c.job, c.runner) == (w.path, j.name, j.runner)
                        and c.basis != "projected"
                    ),
                    Fraction(0),
                ),
                billed(j),
            )
            for w in doc.workflows
            for j in w.jobs
        ),
        Fraction(0),
    )
    projected = sum((c.saved for c in doc.cuts if c.basis == "projected"), Fraction(0))
    paths = sorted({c.path for c in doc.cuts} | {c.path for c in static})
    cuts_exist = bool(paths)
    severity: str | None
    if not private and not larger:
        severity = "low" if cuts_exist else None
    elif waste > doc.included * WASTE_HIGH:
        severity = "high"
    elif billed_total > doc.included * USAGE_MED:
        severity = "med"
    else:
        severity = "low" if cuts_exist else None
    if severity and not paths:
        paths = sorted(
            w.path for w in doc.workflows if any(billed(j) > 0 for j in w.jobs)
        )
    larger_minutes = sum(
        (j.billable for w in doc.workflows for j in w.jobs if j.larger), Fraction(0)
    )
    return CiRating(
        severity,
        total,
        billed_total,
        waste,
        projected,
        doc.included,
        tuple(paths),
        larger_minutes,
    )


def _figure(value: Fraction) -> int | float:
    return int(value) if value.denominator == 1 else round(float(value), 2)


def ci_cost_report(
    workflows: list[Workflow],
    cuts: list[StaticCut],
    doc: CiCostDoc | None,
    rating: CiRating | None,
    reason: str | None,
) -> dict[str, Any]:
    """What Stage 6 reads: the CI cost table, the total, the waste and the sample.
    Without measured data every minute column reads "not measured"."""
    rows = []
    for wf in workflows:
        triggers = _on_triggers(wf.value) if wf.parsed else []
        row: dict[str, Any] = {
            "workflow": wf.path,
            "triggers": triggers,
            "static_cuts": [
                {"ref": c.ref, "kind": c.kind, "detail": c.detail}
                for c in cuts
                if c.path == wf.path
            ],
        }
        measured = (
            next((w for w in doc.workflows if w.path == wf.path), None) if doc else None
        )
        if measured is None or doc is None:
            row.update(
                runner="not measured",
                matrix_legs="not measured",
                median_minutes="not measured",
                runs_month="not measured",
                billable_minutes_month="not measured",
                basis="not measured",
                cuts=[],
            )
        else:
            row.update(
                runner=", ".join(
                    f"{j.sku or 'unrated'} {_figure(j.multiplier)}x{' (larger runner)' if j.larger else ''}"
                    for j in measured.jobs
                ),
                matrix_legs=sum(j.legs for j in measured.jobs),
                median_minutes=_figure(measured.median),
                runs_month=measured.runs,
                billable_minutes_month=_figure(
                    sum((j.billable for j in measured.jobs), Fraction(0))
                ),
                basis="measured"
                if measured.jobs and all(j.basis == "measured" for j in measured.jobs)
                else "estimated",
                cuts=[
                    {
                        "ref": f"{c.path}:{c.line}",
                        "job": c.job,
                        "runner": c.runner,
                        "kind": c.kind,
                        "minutes_saved_month": _figure(c.saved),
                        "basis": c.basis,
                    }
                    for c in doc.cuts
                    if c.path == wf.path
                ],
            )
        rows.append(row)
    out: dict[str, Any] = {
        "table": rows,
        "total_billable_minutes_month": None,
        "billed_minutes_month": None,
        "larger_runner_minutes_month": None,
        "waste_minutes_month": None,
        "projected_minutes_month": None,
        "share_of_included": None,
        "included_minutes": None,
        "sample": None,
        "basis_reason": reason,
    }
    if doc is not None and rating is not None:
        out.update(
            total_billable_minutes_month=_figure(rating.total),
            billed_minutes_month=_figure(rating.billed),
            larger_runner_minutes_month=_figure(rating.larger),
            waste_minutes_month=_figure(rating.waste),
            projected_minutes_month=_figure(rating.projected),
            share_of_included=round(float(rating.billed / rating.included), 4)
            if rating.included
            else None,
            included_minutes=rating.included,
            sample="; ".join(
                f"{w.path}: {w.sample_runs} runs, {w.sample_calls} calls"
                for w in doc.workflows
            )
            + f"; window {doc.window_days} days",
        )
    return out


def _basis_reason(doc: CiCostDoc) -> str | None:
    reasons = []
    if doc.included_basis == "assumed":
        reasons.append(PLAN_ASSUMED_REASON)
    if doc.rates == "unconfirmed":
        reasons.append(UNCONFIRMED_RATES_REASON)
    return "; ".join(reasons) or None


def ci_cost(workflows: list[Workflow], raw: Any = NOT_GIVEN) -> CheckResult:
    """The CI cost review. Decided in this order: no workflow is `not-applicable`;
    a refused export is `error`; a workflow outside the parser's subset is
    `not-assessed`; no export (or no run in the window) is `fail` Low when the
    workflows alone show a cut and `not-assessed` ("Needs X: workflow runs")
    when they show none; otherwise the severity rules of `rate_ci_cost`. A `pass`
    needs measured minutes and no cut, static or in the export."""
    check = "ci-cost"
    lines = {w.path: w.text.splitlines() for w in workflows}
    cuts: list[StaticCut] = []
    for wf in workflows:
        if wf.parsed:
            cuts += static_cuts(wf)
    static_kinds: dict[str, set[str]] = {}
    for c in cuts:
        static_kinds.setdefault(c.path, set()).add(c.kind)
    plans = {w.path: plan_workflow(w) for w in workflows if w.parsed}
    given = raw is not NOT_GIVEN
    try:
        doc = (
            parse_ci_cost(
                raw,
                lines,
                {
                    w.path: static_kinds.get(w.path, set())
                    for w in workflows
                    if w.parsed
                },
                {p: wp for p, wp in plans.items() if not wp.unclear},
            )
            if given
            else None
        )
    except Exception as err:  # noqa: BLE001  a refused export is an error row, never a pass
        message = _contract.error_message(err)
        return CheckResult(
            check,
            ERROR,
            message,
            partial=True,
            data=ci_cost_report(
                workflows,
                cuts,
                None,
                None,
                f"the --ci-cost export was refused: {message}",
            ),
        )
    if not workflows:
        return settle(check, [], "no CI workflows")
    unparsed = [w for w in workflows if not w.parsed]
    if unparsed:
        reason = "not parsed: " + "; ".join(f"{w.path} ({w.reason})" for w in unparsed)
        return CheckResult(
            check,
            NOT_ASSESSED,
            reason,
            mode="static",
            model_reads=True,
            partial=True,
            data=ci_cost_report(workflows, cuts, None, None, reason),
        )
    unclear = [f"{p}: {why}" for p, wp in plans.items() for why in wp.unclear]
    if unclear:
        reason = "not understood: " + "; ".join(unclear)
        return CheckResult(
            check,
            NOT_ASSESSED,
            reason,
            mode="static",
            model_reads=True,
            partial=True,
            data=ci_cost_report(workflows, cuts, None, None, reason),
        )
    no_data = doc is None or all(w.runs == 0 for w in doc.workflows)
    if doc is None or no_data:
        reason = NO_RUNS_REASON if doc is None else NO_RUNS_IN_WINDOW
        data = ci_cost_report(workflows, cuts, None, None, reason)
        paths = sorted(
            {c.path for c in cuts} | {c.path for c in (doc.cuts if doc else ())}
        )
        if paths:
            return CheckResult(
                check,
                FAIL,
                paths=paths,
                detail=f"{len(cuts)} cut(s) read from the workflows; minutes not measured. {reason}",
                mode="static",
                severity="low",
                data=data,
            )
        return CheckResult(check, NOT_ASSESSED, reason, mode="static", data=data)
    if doc.rates == "changed":
        return CheckResult(
            check,
            NOT_ASSESSED,
            RATES_CHANGED_REASON,
            mode="static",
            model_reads=True,
            partial=True,
            data=ci_cost_report(workflows, cuts, None, None, RATES_CHANGED_REASON),
        )
    unrated = sorted({j.runner for w in doc.workflows for j in w.jobs if j.sku is None})
    if unrated:
        reason = f"{SKU_REASON} {', '.join(unrated)}"
        return CheckResult(
            check,
            NOT_ASSESSED,
            reason,
            mode="static",
            model_reads=True,
            partial=True,
            data=ci_cost_report(workflows, cuts, None, None, reason),
        )
    rating = rate_ci_cost(doc, cuts)
    data = ci_cost_report(workflows, cuts, doc, rating, _basis_reason(doc))
    detail = (
        f"billable {_figure(rating.billed)} of {rating.included} included minutes a month, "
        f"waste {_figure(rating.waste)}, projected {_figure(rating.projected)}"
    )
    if rating.severity is None:
        measured = settle(check, [good(w.path, "measured") for w in doc.workflows], "")
        return _replace(measured, detail=detail, data=data)
    return CheckResult(
        check,
        FAIL,
        paths=list(rating.cut_paths),
        detail=detail,
        mode="static",
        severity=rating.severity,
        data=data,
    )


# ------------------------------------------------------------------------ run


def run_state(results: Iterable[CheckResult]) -> str:
    """`failed` when every check errored, `partial` when any could not finish,
    else `complete`. A collector row left not-assessed does not make a run
    partial: it is the v1 answer, not a failure."""
    items = list(results)
    if items and all(r.status == ERROR for r in items):
        return "failed"
    if any(r.partial or r.status == ERROR for r in items):
        return "partial"
    return "complete"


def run(
    repo: Repo,
    *,
    mode: str = "static",
    docker_version: str | None = None,
    benchmark: tuple[str, int] | None = None,
    cis_rows: Mapping[str, str] | None = None,
    tofu: _TofuResult | None = None,
    skill_dir: str | None = None,
    ci_cost: Any = NOT_GIVEN,
) -> list[CheckResult]:
    """Every deterministic check, in CHECK_IDS order. `mode` is the run's mode;
    `tofu` is the sandboxed validate outcome when it was run; `ci_cost` is the
    parsed `--ci-cost` export (`NOT_GIVEN` when there is none: a JSON `null` is a
    document, and refused)."""
    if mode not in MODES:
        raise ValueError(f"unknown mode {mode!r}: expected one of {list(MODES)}")
    compose: list[ComposeFile] | None = None
    workflows: list[Workflow] | None = None
    load_error: BaseException | None = None
    flow_error: BaseException | None = None
    try:
        compose = load_compose(repo, skill_dir)
    except Exception as err:  # noqa: BLE001
        load_error = err
    try:
        workflows = load_workflows(repo, skill_dir)
    except Exception as err:  # noqa: BLE001
        flow_error = err

    def with_compose(
        check_id: str, fn: Callable[[list[ComposeFile]], CheckResult]
    ) -> CheckResult:
        def go() -> CheckResult:
            if compose is None:
                assert load_error is not None
                raise load_error
            return fn(compose)

        return _guard(check_id, go)

    def with_workflows(
        check_id: str, fn: Callable[[list[Workflow]], CheckResult]
    ) -> CheckResult:
        def go() -> CheckResult:
            if workflows is None:
                assert flow_error is not None
                raise flow_error
            return fn(workflows)

        return _guard(check_id, go)

    def with_both(
        check_id: str,
        fn: Callable[[list[ComposeFile], list[Workflow]], CheckResult],
    ) -> CheckResult:
        def go() -> CheckResult:
            if compose is None:
                assert load_error is not None
                raise load_error
            if workflows is None:
                assert flow_error is not None
                raise flow_error
            return fn(compose, workflows)

        return _guard(check_id, go)

    return [
        with_compose("service-privilege", lambda c: service_privilege(c, repo, mode)),
        with_compose(
            "cis-docker",
            lambda c: cis_docker(
                c,
                repo,
                mode,
                docker_version=docker_version,
                benchmark=benchmark,
                rows=cis_rows,
            ),
        ),
        _guard("iac-validate", lambda: iac_validate(repo, mode, tofu)),
        *(
            with_compose(cid, lambda c, cid=cid: collector_row(cid, repo, c))
            for cid in COLLECTOR_CHECKS
        ),
        with_workflows("ci-cost", lambda w: ci_cost_row(w, ci_cost)),
        _guard("unbounded-dependency-range", lambda: unbounded_dependency_range(repo)),
        with_both("version-pinning", lambda c, w: version_pinning(repo, c, w)),
    ]


def ci_cost_row(workflows: list[Workflow], raw: Any = NOT_GIVEN) -> CheckResult:
    return ci_cost(workflows, raw)


def finding_keys(results: Iterable[CheckResult]) -> list[str]:
    return sorted(k for r in results for k in r.finding_keys())


# ------------------------------------------------------------------ judged input

_JUDGED_KEYS = frozenset({"check_id", "status", "reason", "refs", "severity"})


def verified_ref(repo: Repo, value: str, what: str) -> str:
    """The file of a `path:line[:col]` ref, once code has checked that the file is
    tracked and has that line. A ref nobody can open is not evidence."""
    match = _CI_REF.fullmatch(value)
    assert match is not None  # `contract.ref` matched the same grammar
    path, line = match.group(1), int(match.group(2))
    if path not in repo.tracked:
        raise BadInput(f"{what} {value} is not a tracked file")
    if line > len(repo.read(path).splitlines()):
        raise BadInput(f"{what} {value} is past the end of the file")
    return path


def judged_rows(
    raw: Any, repo: Repo, context: Mapping[str, Mapping[str, list[str]]] | None = None
) -> list[CheckResult]:
    """One row per model-judged check, from a closed `--judged` list of `{check_id,
    status, reason, refs, severity}` (an empty list judges nothing). A check with no entry is
    `not-assessed`: it is planned and skipped, never a pass. `pass` and `fail` need `refs` the code verified
    against the repo (a tracked file and a line in it), `fail` and every other
    status but `pass` need a reason, `not-applicable` takes only the reasons in
    `NA_REASONS`, and a `pass` has no reason. A `fail` carries the model's `severity` (low, med
    or high), every other status has it null. Anything else is BadInput: a `null`, a bare id, an id outside `MODEL_CHECK_IDS`, an id twice, a key missing or
    unknown, a status that is not a check status.

    The five checks judged over an inventory (`judged_context`) have two guards
    that need no trust in the model: `not-applicable` while the code found members
    is refused (answer `not-assessed` with the reason), and `pass` while the code's
    floor is not empty is refused (evidence from code can lower a row, never raise
    it)."""
    ctx = judged_context(repo) if context is None else context
    items = _contract.listed(raw, "judged results")
    given: dict[str, CheckResult] = {}
    for n, item in enumerate(items):
        where = f"judged[{n}]"
        row = _contract.closed(item, where, _JUDGED_KEYS)
        check = _contract.text(row["check_id"], f"{where}.check_id")
        if check not in MODEL_CHECK_IDS:
            raise BadInput(f"{where}.check_id is one of {list(MODEL_CHECK_IDS)}")
        if check in given:
            raise BadInput(f"judged check {check} is listed twice")
        state = _contract.text(row["status"], f"{where}.status")
        if state not in STATUSES:
            raise BadInput(f"{where}.status is one of {sorted(STATUSES)}")
        reason = _contract.optional(_contract.text, row["reason"], f"{where}.reason")
        refs = _contract.optional(_contract.listed, row["refs"], f"{where}.refs")
        severity = _contract.optional(
            _contract.text, row["severity"], f"{where}.severity"
        )
        if state == FAIL:
            if severity not in ("low", "med", "high"):
                raise BadInput(f"{where}.severity of a fail is low, med or high")
        elif severity is not None:
            raise BadInput(f"{where}.severity goes with a fail, not {state}")
        paths: list[str] = []
        if state in (PASS, FAIL):
            if not refs:
                raise BadInput(f"{where}: a {state} needs refs the code can verify")
            values = [
                _contract.ref(r, f"{where}.refs[{i}]") for i, r in enumerate(refs)
            ]
            _contract.once(values, f"{where} ref")
            paths = sorted({verified_ref(repo, v, f"{where}.refs") for v in values})
        elif refs is not None:
            raise BadInput(f"{where}: refs go with a pass or a fail, not {state}")
        if state == PASS and reason is not None:
            raise BadInput(f"{where}: a pass has no reason")
        members = ctx.get(check, {}).get("members", [])
        floor = ctx.get(check, {}).get("floor", [])
        if state == NOT_APPLICABLE and members:
            raise BadInput(
                f"{where}: not-applicable while the code found {', '.join(members[:3])}"
                f"{' and more' if len(members) > 3 else ''}: answer not-assessed with the reason"
            )
        if state == PASS and floor:
            raise BadInput(
                f"{where}: a pass while the code found {'; '.join(floor[:3])}"
            )
        if state == NOT_APPLICABLE:
            if reason not in NA_REASONS[check]:
                raise BadInput(
                    f"{where}: not-applicable needs one of {list(NA_REASONS[check])}"
                )
        elif state != PASS and reason is None:
            raise BadInput(f"{where}: a {state} result needs its reason")
        given[check] = CheckResult(
            check,
            state,
            reason,
            paths=paths,
            detail="refs: " + ", ".join(refs) if refs else None,
            mode="static" if state in (PASS, FAIL) else None,
            severity=severity,
        )
    return [
        _runbook_row(repo, given.get(c))
        if c == "runbook-current"
        else given.get(c) or CheckResult(c, NOT_ASSESSED, NO_JUDGMENT)
        for c in MODEL_CHECK_IDS
    ]


def _runbook_row(repo: Repo, model: CheckResult | None) -> CheckResult:
    """`runbook-current`'s row. Where the code found no state evidence the row is the
    model's judgment of "no durable state", or `not-assessed` while there is none.
    Where it found state the model never raises the code's reading, and a pass
    needs both:

    - the code's `fail` stays a `fail` (a model `fail` adds its refs and severity);
    - a model `fail` makes a `fail` whatever the code's reading was;
    - the code's `pass` is `not-assessed` until the model passes it, citing the
      runbook (a model that is `not-assessed` leaves it so);
    - the code's `not-assessed` stays so under a model `pass`;
    - a model `not-applicable` is refused."""
    det = _guard("runbook-current", lambda: runbook_current(repo, load_compose(repo)))
    pending = det.status == NOT_ASSESSED and det.reason == NO_STATE_JUDGMENT
    if pending:
        return model or det
    if model is not None and model.status == NOT_APPLICABLE:
        raise BadInput("runbook-current: not-applicable while the code found state")
    if (
        model is not None
        and model.status == PASS
        and det.status == PASS
        and not set(model.paths) & set(runbook_docs(repo))
    ):
        raise BadInput(
            "runbook-current: a pass cites the runbook it read, one of "
            f"{', '.join(runbook_docs(repo)) or 'a tracked runbook doc'}"
        )
    if model is not None and model.status == FAIL:
        if det.status != FAIL:
            return model
        rank = {"low": 0, "med": 1, "high": 2}
        return _replace(
            det,
            paths=sorted({*det.paths, *model.paths}),
            severity=max(
                det.severity, model.severity, key=lambda v: rank.get(v or "", -1)
            ),
        )
    if det.status == PASS:
        if model is not None and model.status == PASS:
            return _replace(det, detail=model.detail)
        return (
            model
            if model is not None
            else CheckResult(det.check_id, NOT_ASSESSED, RUNBOOK_JUDGMENT)
        )
    return det


def coverage(
    results: Iterable[CheckResult],
    scanners: Iterable[Mapping[str, Any]] | None = None,
    judged: Iterable[CheckResult] | None = None,
) -> dict[str, Any]:
    """The area's planned and skipped methods (`status.method_coverage`) over the
    checks, the scanners that have input files and the model-judged checks
    (`judged_rows`; none given is every one planned and skipped), and, when more
    than half were skipped or every primary was, the Not-assessed reason to give
    the area."""
    rows = [
        *((r.check_id, r.status, r.reason) for r in results),
        *((r["check_id"], r["status"], r["reason"]) for r in scanners or []),
        *(
            (r.check_id, r.status, r.reason)
            for r in (
                judged
                if judged is not None
                else [
                    CheckResult(c, NOT_ASSESSED, NO_JUDGMENT) for c in MODEL_CHECK_IDS
                ]
            )
        ),
    ]
    return primary_majority(_coverage.coverage_row(AREA, rows, PRIMARY_CHECKS))


def primary_majority(row: dict[str, Any]) -> dict[str, Any]:
    """This module's rule on top of the shared ones (ADR 0053, note of 2026-12-18):
    an area with more than half of its primary methods skipped is Not assessed (a
    tie passes). The live collectors are the primaries, so a static run that
    cannot see them is never rated as having assessed recovery. The reason names
    the skipped primaries."""
    skipped = {s["method"]: s["reason"] for s in row["skipped_methods"]}
    primary = row["primary_methods"]
    gone = [m for m in primary if m in skipped]
    # With none of the area's own primaries planned the shared rule already counts
    # every planned method as primary, and its reason stands.
    if (
        any(m in PRIMARY_CHECKS for m in primary)
        and primary
        and len(gone) * 2 > len(primary)
    ):
        return {
            **row,
            "mostly_skipped": True,
            "not_assessed_reason": (
                f"{len(gone)} of {len(primary)} primary methods not run: "
                f"{', '.join(gone)}: {skipped[gone[0]]}"
            ),
        }
    return row


def report(
    results: list[CheckResult],
    scanners: list[dict[str, Any]] | None = None,
    judged: list[CheckResult] | None = None,
    context: Mapping[str, Any] | None = None,
    refused: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The run's document. A scanner row that is `error` or `not-assessed`
    (not installed, no result supplied, a failed run) makes the run `partial`:
    the run was due to complete it. `judged` is `judged_rows`' result. `ci_cost`
    is the table Stage 6 reads."""
    rows = scanners or []
    # A judged row the code itself read (`runbook-current`) that failed to run counts too.
    state = run_state(
        [*results, *(r for r in judged or [] if r.partial or r.status == ERROR)]
    )
    if state == "complete" and any(r["status"] in (ERROR, NOT_ASSESSED) for r in rows):
        state = "partial"
    scanner_keys = [f["key"] for r in rows for f in r.get("findings", [])]
    spend = next((r.data for r in results if r.check_id == "ci-cost" and r.data), None)
    spend = spend or (dict(refused) if refused else None)
    return {
        "run_state": state,
        "keys": sorted(finding_keys([*results, *(judged or [])]) + scanner_keys),
        "checks": [r.as_dict() for r in results],
        "judged": [r.as_dict() for r in judged or []],
        "judged_context": dict(context or {}),
        "scanners": rows,
        "ci_cost": spend,
        "coverage": coverage(results, rows, judged),
    }


# ------------------------------------------------------------- scanner results

_SCANNER_KEYS = frozenset(
    ["exit_code", "stdout", "version", "available", "raised", "timed_out"]
)
_TOFU_KEYS = frozenset(
    [
        "init_exit",
        "validate_exit",
        "validate_stdout",
        "version",
        "available",
        "raised",
        "timed_out",
    ]
)
MAX_OUTPUT = 5_000_000


def _exit_code(raw: Any, what: str) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int) or not -255 <= raw <= 255:
        raise BadInput(f"{what} is an exit code (-255 to 255) or null")
    return raw


def _output(raw: Any, what: str) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str) or len(raw) > MAX_OUTPUT:
        raise BadInput(f"{what} is the captured output as a string, or null")
    return raw


def parse_scanner_results(raw: Any) -> dict[str, dict[str, Any]]:
    """The `--scanner-results` document, closed: an object whose keys are some of
    `hadolint`, `trivy config` and `tofu`, each an object with every key of its
    tool (a tool left out has no result, which is `not-assessed`)."""
    top = raw
    if not isinstance(top, Mapping):
        raise BadInput("scanner results is an object")
    unknown = sorted(set(top) - {"hadolint", "trivy config", "tofu"}, key=str)
    if unknown:
        raise BadInput(f"scanner results: unknown tools {unknown}")
    out: dict[str, dict[str, Any]] = {}
    for tool, item in top.items():
        keys = _TOFU_KEYS if tool == "tofu" else _SCANNER_KEYS
        entry = _contract.closed(item, f"scanner results {tool}", keys)
        parsed: dict[str, Any] = {
            "version": _contract.optional(
                _contract.text, entry["version"], f"{tool}.version"
            ),
            "available": _contract.flag(entry["available"], f"{tool}.available"),
            "raised": _contract.flag(entry["raised"], f"{tool}.raised"),
            "timed_out": _contract.flag(entry["timed_out"], f"{tool}.timed_out"),
        }
        if tool == "tofu":
            parsed["init_exit"] = _exit_code(entry["init_exit"], f"{tool}.init_exit")
            parsed["validate_exit"] = _exit_code(
                entry["validate_exit"], f"{tool}.validate_exit"
            )
            parsed["validate_stdout"] = _output(
                entry["validate_stdout"], f"{tool}.validate_stdout"
            )
        else:
            parsed["exit_code"] = _exit_code(entry["exit_code"], f"{tool}.exit_code")
            parsed["stdout"] = _output(entry["stdout"], f"{tool}.stdout")
        out[str(tool)] = parsed
    return out


def _pair(text: str, sep: str) -> tuple[str, str]:
    left, found, right = text.partition(sep)
    if not found or not left or not right:
        raise ValueError(f"expected A{sep}B, got {text!r}")
    return left, right


def refused_ci_cost(repo: Repo | None, err: Exception) -> dict[str, Any]:
    """The `ci_cost` object of a run whose input was refused: the static table the
    workflows alone give, and a `basis_reason` naming the refusal."""
    reason = f"the input was refused: {_contract.error_message(err)}"
    workflows: list[Workflow] = []
    cuts: list[StaticCut] = []
    try:
        if repo is not None:
            workflows = load_workflows(repo)
            for wf in workflows:
                if wf.parsed:
                    cuts += static_cuts(wf)
    except Exception:  # noqa: BLE001  the table is a courtesy beside the refusal
        workflows, cuts = [], []
    return ci_cost_report(workflows, cuts, None, None, reason)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("repo")
    parser.add_argument("--mode", choices=MODES, default="static")
    parser.add_argument("--docker-version", help="override the repo's declared version")
    parser.add_argument(
        "--cis-benchmark", help="VERSION:DOCKER_MAJOR, as the benchmark page names it"
    )
    parser.add_argument(
        "--cis-row",
        action="append",
        default=[],
        help="RECOMMENDATION=PREDICATE (" + ", ".join(CIS_PREDICATES) + ")",
    )
    parser.add_argument(
        "--scanner-results",
        help="JSON file: hadolint / trivy config / tofu -> captured exit code and output",
    )
    parser.add_argument(
        "--judged",
        help="JSON list of the model-judged checks' check_id, status, reason, refs",
    )
    parser.add_argument(
        "--ci-cost",
        help="JSON file: the CI run history and billing export (the playbook's closed schema)",
    )
    args = parser.parse_args(argv)
    repo: Repo | None = None
    try:
        repo = Repo.from_git(Path(args.repo))
        benchmark = None
        if args.cis_benchmark:
            version, major = _pair(args.cis_benchmark, ":")
            benchmark = (version, int(major))
        rows = dict(_pair(r, "=") for r in args.cis_row)
        given = (
            parse_scanner_results(_contract.load_input(args.scanner_results))
            if args.scanner_results
            else None
        )
        tofu = None
        if given and "tofu" in given:
            t = given["tofu"]
            tofu = map_tofu_validate(
                t["init_exit"],
                t["validate_exit"],
                t["validate_stdout"],
                available=t["available"],
                raised=t["raised"],
                timed_out=t["timed_out"],
                version=t["version"],
            )
        context = judged_context(repo)
        judged = judged_rows(
            _contract.load_input(args.judged) if args.judged else [], repo, context
        )
        exported = _contract.load_input(args.ci_cost) if args.ci_cost else NOT_GIVEN
        scanners = scanner_rows(repo, given)
        results = run(
            repo,
            mode=args.mode,
            docker_version=args.docker_version,
            benchmark=benchmark,
            cis_rows=rows,
            tofu=tofu,
            ci_cost=exported,
        )
    except Exception as err:  # noqa: BLE001  unreadable input is an error, not a pass
        errors = [_error(c, err) for c in CHECK_IDS]
        refused = refused_ci_cost(repo, err)
        print(json.dumps(report(errors, refused=refused), indent=2))
        return 0
    print(json.dumps(report(results, scanners, judged, context), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
