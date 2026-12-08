"""Deterministic checks of the infra-audit playbook.

Standard library and git only; no network and no scanner is started here. Reads
the audited repo (tracked files through `git ls-files`, file text from the
working tree) and never runs its code, writes a file or changes the repo. The
model-judged parts (exposure, rollout and rollback, whether a justification says
why) are prose in playbook.md.

Checks: service-privilege, cis-docker, iac-validate and the four rows that need a
live collector (iac-drift, deployed-tls, backup-history, restore-evidence), which
are `not-assessed` with COLLECTOR_REASON wherever the repo has something to
assess and never `pass` or `fail` (#741, Q07-2). Each yields a CheckResult with a
status from the audit status vocabulary (shared/status.py, the bundled
shared/audit/status.py, loaded once by `load_helper`) and the mode that produced
its evidence. A check that could not run is `error` or `not-assessed`, never
`pass`. Compose YAML is read only through shared/audit/yaml_subset.py, resolved
at runtime from ${CLAUDE_SKILL_DIR}/shared (this folder's `shared/` when the
variable is unset); a file outside the parser's subset is "not parsed" and the
model reads it (`model_reads`).

Scanner results (hadolint JSON, `trivy config` JSON, `tofu validate -json`) are
handed in as the captured exit code, output and tool version; `map_hadolint`,
`map_trivy_config` and `map_tofu_validate` turn them into a status through
`status.check_status_from_scanner`, so a scanner that raised, timed out or
printed output that is not what it should be is `error`, and one that is not
installed is `not-assessed`. `scanner_findings` turns a scanner's hits into v2
findings under the check ids `hadolint` and `trivy-config`.

The model hands its result for `exposure` and `rollout-rollback` back with
`--judged` (`check_id`, `status`, `reason`). With them the document's `coverage`
lists every check that applies as a planned method (the live-collector rows and
each scanner with input files included) and each planned check with no pass or
fail as skipped, so the model copies both lists and cannot shorten them; more than
half skipped is `mostly_skipped`, with the Not-assessed reason to use.

Run: python3 checks.py <repo> [--mode static|sandboxed] [--docker-version V]
     [--cis-benchmark VERSION:DOCKER_MAJOR] [--cis-row RECOMMENDATION=PREDICATE]
     [--scanner-results FILE] [--judged FILE]
Prints one JSON document: the run state, the finding keys, one entry per check
and one per scanner that has input files, with the scanner's findings, and the
area's coverage. A scanner row that is `error` or `not-assessed` makes the run
`partial`.
"""

from __future__ import annotations

import argparse
import fnmatch
import importlib.util
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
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
)
COLLECTOR_CHECKS = ("iac-drift", "deployed-tls", "backup-history", "restore-evidence")
# The checks the model judges and hands in with --judged; the one area.
MODEL_CHECK_IDS = ("exposure", "rollout-rollback")
AREA = "ops-release"
NO_JUDGMENT = "Needs the model's result for this check"
# The only reasons a judged check may be `not-applicable` for (the playbook's),
NA_REASONS: dict[str, tuple[str, ...]] = {
    "exposure": ("no published service",),
    "rollout-rollback": ("no deployment",),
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

    def __post_init__(self) -> None:
        _status.validate_check_status(self.status)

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
        }


def _error(check_id: str, err: BaseException) -> CheckResult:
    return CheckResult(check_id, ERROR, f"{type(err).__name__}: {err}", partial=True)


def _guard(check_id: str, fn: Callable[[], CheckResult]) -> CheckResult:
    """Run a check; any exception is `error`, never `pass`."""
    try:
        return fn()
    except Exception as err:  # noqa: BLE001  a tool failure must read as error
        return _error(check_id, err)


# ------------------------------------------------------------------- the repo


class Repo:
    """What the checks see of the audited repo: tracked paths and file text."""

    def __init__(self, tracked: Iterable[str], reader: Callable[[str], str]) -> None:
        self.tracked: list[str] = sorted(tracked)
        self._reader = reader

    def read(self, path: str) -> str:
        return self._reader(path)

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
            base + ["ls-files", "-z"], capture_output=True, text=True, check=False
        )
        if proc.returncode != 0:
            raise OSError(f"git failed: {proc.stderr.strip() or proc.returncode}")
        tracked = [p for p in proc.stdout.split("\0") if p]

        def reader(path: str) -> str:
            target = (root / path).resolve()
            if root != target and root not in target.parents:
                raise OSError(f"{path} resolves outside the repo")
            return target.read_text(encoding="utf-8")

        return cls(tracked, reader)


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


@dataclass
class ComposeFile:
    path: str
    parsed: bool
    services: dict[str, dict[str, Any]] = field(default_factory=dict)
    volumes: dict[str, Any] = field(default_factory=dict)
    reason: str | None = None


def load_compose(repo: Repo, skill_dir: str | None = None) -> list[ComposeFile]:
    """Parse every tracked Compose file with the bundled YAML-subset parser.

    Raises when a file cannot be read or the parser is missing; a file outside
    the subset comes back with `parsed` False and the parser's reason.
    """
    paths = [p for p in repo.tracked if _COMPOSE.match(p)]
    if not paths:
        return []
    parser = load_helper("yaml_subset.py", skill_dir)
    out: list[ComposeFile] = []
    for path in paths:
        result = parser.parse(repo.read(path))
        if not result.ok:
            out.append(ComposeFile(path, False, reason=result.reason))
            continue
        doc = result.value if isinstance(result.value, dict) else {}
        services = doc.get("services")
        volumes = doc.get("volumes")
        out.append(
            ComposeFile(
                path,
                True,
                services={
                    n: s
                    for n, s in (services or {}).items()
                    if isinstance(services, dict) and isinstance(s, dict)
                },
                volumes=volumes if isinstance(volumes, dict) else {},
            )
        )
    return out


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
    return CheckResult(check, PASS, mode=mode, rows=applied)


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
        return CheckResult(check_id, NOT_APPLICABLE, "no durable state")
    return CheckResult(check_id, NOT_ASSESSED, COLLECTOR_REASON)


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
) -> list[CheckResult]:
    """Every deterministic check, in CHECK_IDS order. `mode` is the run's mode;
    `tofu` is the sandboxed validate outcome when it was run."""
    if mode not in MODES:
        raise ValueError(f"unknown mode {mode!r}: expected one of {list(MODES)}")
    compose: list[ComposeFile] | None = None
    load_error: BaseException | None = None
    try:
        compose = load_compose(repo, skill_dir)
    except Exception as err:  # noqa: BLE001
        load_error = err

    def with_compose(
        check_id: str, fn: Callable[[list[ComposeFile]], CheckResult]
    ) -> CheckResult:
        def go() -> CheckResult:
            if compose is None:
                assert load_error is not None
                raise load_error
            return fn(compose)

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
    ]


def finding_keys(results: Iterable[CheckResult]) -> list[str]:
    return sorted(k for r in results for k in r.finding_keys())


def _judged_result(check: str, item: Mapping[str, Any]) -> CheckResult:
    """One judged entry as a row. A gap status needs a reason, and
    `not-applicable` needs one of the reasons in `NA_REASONS` for that check (the
    only ones the playbook allows), so a judged check cannot be dropped from the
    planned list without a reason the code knows."""
    result = CheckResult(check, str(item.get("status")), item.get("reason"))
    reason = result.reason.strip() if isinstance(result.reason, str) else ""
    if result.status == _status.NOT_APPLICABLE:
        allowed = NA_REASONS.get(check, ())
        if reason not in allowed:
            raise ValueError(
                f"{check}: not-applicable needs one of {list(allowed)}, got {reason!r}"
            )
    elif result.status in _status.GAP_STATUSES and not reason:
        raise ValueError(f"{check}: a {result.status} result needs its reason")
    return result


def judged_rows(raw: Any) -> list[CheckResult]:
    """One row per model-judged check, from a `--judged` list of `{check_id,
    status, reason}`. A check with no entry is `not-assessed`: it is planned and
    skipped, never a pass. An id outside `MODEL_CHECK_IDS`, an id given twice and
    a status that is not a check status are errors (ValueError)."""
    if raw is None:
        raw = []
    if not isinstance(raw, list):
        raise TypeError("judged results must be a JSON list")
    given: dict[str, CheckResult] = {}
    for item in raw:
        if not isinstance(item, dict):
            raise TypeError("a judged result must be an object")
        check = str(item.get("check_id"))
        if check not in MODEL_CHECK_IDS:
            raise ValueError(f"unknown judged check id {check!r}")
        if check in given:
            raise ValueError(f"judged check {check} is listed twice")
        given[check] = _judged_result(check, item)
    return [
        given.get(c) or CheckResult(c, NOT_ASSESSED, NO_JUDGMENT)
        for c in MODEL_CHECK_IDS
    ]


def coverage(
    results: Iterable[CheckResult],
    scanners: Iterable[Mapping[str, Any]] | None = None,
    judged: Any = None,
) -> dict[str, Any]:
    """The area's planned and skipped methods (`status.method_coverage`) over the
    checks, the scanners that have input files and the model-judged checks, and,
    when more than half were skipped, the Not-assessed reason to give the area."""
    rows = [
        *((r.check_id, r.status, r.reason) for r in results),
        *((r["check_id"], r["status"], r["reason"]) for r in scanners or []),
        *((r.check_id, r.status, r.reason) for r in judged_rows(judged)),
    ]
    planned, skipped = _status.method_coverage(rows)
    most = _status.mostly_skipped(len(planned), len(skipped))
    return {
        "area": AREA,
        "planned_methods": planned,
        "skipped_methods": skipped,
        "mostly_skipped": most,
        "not_assessed_reason": _status.skipped_reason(planned, skipped)
        if most
        else None,
    }


def report(
    results: list[CheckResult],
    scanners: list[dict[str, Any]] | None = None,
    judged: Any = None,
) -> dict[str, Any]:
    """The run's document. A scanner row that is `error` or `not-assessed`
    (not installed, no result supplied, a failed run) makes the run `partial`:
    the run was due to complete it. `judged` is the model's `--judged` list."""
    rows = scanners or []
    state = run_state(results)
    if state == "complete" and any(r["status"] in (ERROR, NOT_ASSESSED) for r in rows):
        state = "partial"
    scanner_keys = [f["key"] for r in rows for f in r.get("findings", [])]
    return {
        "run_state": state,
        "keys": sorted(finding_keys(results) + scanner_keys),
        "checks": [r.as_dict() for r in results],
        "scanners": rows,
        "coverage": coverage(results, rows, judged),
    }


def _load_json(path: str) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _pair(text: str, sep: str) -> tuple[str, str]:
    left, found, right = text.partition(sep)
    if not found or not left or not right:
        raise ValueError(f"expected A{sep}B, got {text!r}")
    return left, right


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
        help="JSON list of the model-judged checks' check_id, status, reason",
    )
    args = parser.parse_args(argv)
    try:
        repo = Repo.from_git(Path(args.repo))
        benchmark = None
        if args.cis_benchmark:
            version, major = _pair(args.cis_benchmark, ":")
            benchmark = (version, int(major))
        rows = dict(_pair(r, "=") for r in args.cis_row)
        given = _load_json(args.scanner_results) if args.scanner_results else None
        tofu = None
        if given and "tofu" in given:
            t = given["tofu"]
            tofu = map_tofu_validate(
                t.get("init_exit"),
                t.get("validate_exit"),
                t.get("validate_stdout"),
                available=bool(t.get("available", True)),
                raised=bool(t.get("raised", False)),
                timed_out=bool(t.get("timed_out", False)),
                version=t.get("version"),
            )
        judged = _load_json(args.judged) if args.judged else None
        judged_rows(judged)
        scanners = scanner_rows(repo, given)
        results = run(
            repo,
            mode=args.mode,
            docker_version=args.docker_version,
            benchmark=benchmark,
            cis_rows=rows,
            tofu=tofu,
        )
    except Exception as err:  # noqa: BLE001  unreadable input is an error, not a pass
        print(json.dumps(report([_error(c, err) for c in CHECK_IDS]), indent=2))
        return 0
    print(json.dumps(report(results, scanners, judged), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
