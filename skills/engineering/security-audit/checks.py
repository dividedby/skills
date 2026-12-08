"""Deterministic checks of the security-audit playbook.

Standard library and git only; no network and no scanner is started here. Reads
the audited repo (tracked files through `git ls-files`, history through
`git log -p`) and never runs its code, writes a file or changes the repo. The
model-judged parts (object authorization, whether a lead really addresses the
auditor, the threat model, reachability) are prose in playbook.md.

Checks: `secrets-in-repo` (provider-shaped tokens in the tree and in history,
reported by file, line and type, never by value), `dependency-advisories`
(scanner results mapped to a status, advisory rows and findings) and
`untrusted-instructions` (leads for the model). `object-authorization` is the
model's alone. Each yields a CheckResult with a status from the audit status
vocabulary (shared/status.py, the bundled shared/audit/status.py, loaded once by
`load_helper` from ${CLAUDE_SKILL_DIR}/shared). A check that could not run is
`error` or `not-assessed`, never `pass`.

Also here: the ASVS control selection for `quick` and `standard` (Q08-1,
`select_controls`) and the High-evidence rule (AC-08-5, `check_high_evidence`
and `enforce_high_evidence`), which the verify step runs over the findings.

Advisory scanner results (`osv-scanner` JSON primary; `pnpm audit` and
`pip-audit` JSON as corroboration and fallback) are handed in as the captured
exit code, output and tool version; `map_osv_scanner`, `map_pnpm_audit` and
`map_pip_audit` turn them into a status through
`status.check_status_from_scanner`, so a scanner that raised, timed out or printed
something that is not its report is `error`, and one that is not installed is
`not-assessed`. When no scanner can cover a lockfile the check is `error` (a
scanner failed) or `not-assessed` (none was available), and each locked package
is a `not-assessed` row, "advisory source unavailable"; the run is `partial`.

The model hands its result for `object-authorization`, and for an
`untrusted-instructions` lead it confirmed or dropped, back with `--judged`
(`check_id`, `status`, `reason`). With them the document's `coverage` lists every
check that applies as a planned method and each planned check with no pass or fail
as skipped, so the model copies both lists and cannot shorten them; more than half
skipped is `mostly_skipped`, with the Not-assessed reason to use.

Run: python3 checks.py <repo> [--depth quick|standard] [--profile FACT,...]
     [--exclude CHAPTER=REASON] [--scanner-results FILE] [--judged FILE]
     [--no-history] [--verify-findings FILE]
Prints one JSON document: the run state, the finding keys, one entry per check,
the advisory scanner rows with their findings, the assessed ASVS control list
with exclusions and the area's coverage. A scanner row that is `error` or `not-assessed` makes the run
`partial`. With `--verify-findings` it instead re-checks the High findings of a
findings.json against the repo and prints what was downgraded or dropped.
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import importlib.util
import json
import os
import re
import shlex
import subprocess
import sys
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import ModuleType
from typing import Any, cast

ADVISORY_UNAVAILABLE = "advisory source unavailable"
CHECK_IDS = ("secrets-in-repo", "dependency-advisories", "untrusted-instructions")
MODEL_CHECK_IDS = ("object-authorization",)
AREA = "security"
AREA_OF = {check: AREA for check in (*MODEL_CHECK_IDS, *CHECK_IDS)}
NO_JUDGMENT = "Needs the model's result for this check"
# The only reasons a judged check may be `not-applicable` for (the playbook's),
NA_REASONS: dict[str, tuple[str, ...]] = {
    "object-authorization": (
        "single-user local tool; no remote exposure",
        "no request handlers",
    ),
}
# ASVS requirement each catalog check cites (S1 in shared/audit/sources.md).
CHECK_ASVS = {
    "object-authorization": "v5.0.0-8.2.2",
    "secrets-in-repo": "v5.0.0-13.3.1",
    "dependency-advisories": "v5.0.0-15.2.1",
    "untrusted-instructions": None,
}
ASVS_VERSION = "v5.0.0"
HISTORY_COMMITS = 2000


class HelperNotFound(Exception):
    """A bundled helper is missing from ${CLAUDE_SKILL_DIR}/shared."""


@dataclass
class CheckResult:
    """One check's outcome.

    `paths` are the finding locations (`path:line`): one finding key per entry
    when the status is `fail`. `model_reads` marks a result that is only a lead
    for the model. `partial` marks a check the run was due to complete and
    could not, which makes the run `partial`. `rows` are the per-package
    advisory rows of dependency-advisories.
    """

    check_id: str
    status: str
    reason: str | None = None
    paths: list[str] = field(default_factory=list)
    detail: str | None = None
    model_reads: bool = False
    partial: bool = False
    rows: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        _status.validate_check_status(self.status)

    def finding_keys(self) -> list[str]:
        if self.status != FAIL or self.check_id == "dependency-advisories":
            return []
        return [f"security:{self.check_id}:{p}" for p in self.paths]

    def as_dict(self) -> dict[str, Any]:
        return {
            "check_id": self.check_id,
            "status": self.status,
            "reason": self.reason,
            "keys": self.finding_keys(),
            "detail": self.detail,
            "model_reads": self.model_reads,
            "partial": self.partial,
            "advisory_rows": self.rows,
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

# A commit, a path, a line number and the added line's text.
HistoryLine = tuple[str, str, int, str]


@dataclass
class History:
    lines: list[HistoryLine]
    commits: int
    truncated: bool


class Repo:
    """What the checks see of the audited repo: tracked paths, file text and,
    for a git checkout, the lines its history added."""

    def __init__(
        self,
        tracked: Iterable[str],
        reader: Callable[[str], str],
        *,
        root: Path | None = None,
        history: History | None = None,
    ) -> None:
        self.tracked: list[str] = sorted(tracked)
        self._reader = reader
        self.root = root
        self.history = history

    def read(self, path: str) -> str:
        return self._reader(path)

    @classmethod
    def from_files(
        cls, files: Mapping[str, str], history: History | None = None
    ) -> Repo:
        def reader(path: str) -> str:
            try:
                return files[path]
            except KeyError:
                raise FileNotFoundError(path) from None

        return cls(files, reader, history=history)

    @classmethod
    def from_git(cls, root: Path, *, history: bool = True) -> Repo:
        """Tracked files of a git checkout. Read-only git; the repo's code, hooks
        and configured helpers do not run."""
        root = Path(root).resolve()
        proc = _git(root, "ls-files", "-z")
        tracked = [p for p in proc.stdout.split("\0") if p]

        def reader(path: str) -> str:
            target = (root / path).resolve()
            if root != target and root not in target.parents:
                raise OSError(f"{path} resolves outside the repo")
            return target.read_text(encoding="utf-8")

        return cls(
            tracked, reader, root=root, history=_read_history(root) if history else None
        )


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    cmd = [
        "git",
        "--no-optional-locks",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.quotepath=false",
        "-C",
        str(root),
        *args,
    ]
    proc = subprocess.run(
        cmd, capture_output=True, text=True, errors="replace", check=False
    )
    if proc.returncode != 0 and not (args[0] == "grep" and proc.returncode == 1):
        raise OSError(f"git failed: {proc.stderr.strip() or proc.returncode}")
    return proc


_COMMIT = re.compile(r"^[0-9a-f]{40}$")
_HUNK = re.compile(r"^@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def _read_history(root: Path, limit: int = HISTORY_COMMITS) -> History:
    """The lines every commit added, newest first, from `git log -p -U0`. A hunk's
    own counts say where it ends, so an added line that starts with `++` is not
    mistaken for a file header."""
    out = _git(
        root,
        "log",
        "--all",
        "--no-color",
        "--no-textconv",
        "-p",
        "-U0",
        "--format=%H",
        f"--max-count={limit}",
    ).stdout
    lines: list[HistoryLine] = []
    commit = path = ""
    commits = old_left = new_left = new_line = 0
    for row in out.split("\n"):
        if old_left or new_left:
            if row.startswith("-"):
                old_left -= 1
            elif row.startswith("+"):
                new_left -= 1
                lines.append((commit, path, new_line, row[1:]))
                new_line += 1
            continue
        if _COMMIT.match(row):
            commit, path = row, ""
            commits += 1
        elif row.startswith("+++ "):
            path = row[4:].removeprefix("b/") if row != "+++ /dev/null" else ""
        elif row.startswith("@@"):
            hunk = _HUNK.match(row)
            if hunk:
                old_left = int(hunk.group(1) or 1)
                new_left = int(hunk.group(3) or 1)
                new_line = int(hunk.group(2))
    return History(lines, commits, commits >= limit)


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
    spec = importlib.util.spec_from_file_location(f"security_{path.stem}", path)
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


def _json(text: str | None) -> Any:
    try:
        return json.loads(text or "")
    except ValueError:
        return None


# ------------------------------------------------------------ ASVS selection

# The chapters of ASVS 5.0.0 (S1 in shared/audit/sources.md), the quick set and
# the profile fact a chapter needs (#743, Q08-1). Requirement text is never
# carried here; the run reads the Level 1 requirements fresh and cites ids only.
CHAPTERS: dict[int, tuple[str, bool, str | None]] = {
    1: ("Encoding and Sanitization", True, None),
    2: ("Validation and Business Logic", True, None),
    3: ("Web Frontend Security", False, "web_frontend"),
    4: ("API and Web Service", False, None),
    5: ("File Handling", False, None),
    6: ("Authentication", True, None),
    7: ("Session Management", False, None),
    8: ("Authorization", True, None),
    9: ("Self-contained Tokens", False, None),
    10: ("OAuth and OIDC", False, "oauth_oidc"),
    11: ("Cryptography", False, None),
    12: ("Secure Communication", False, None),
    13: ("Configuration", True, None),
    14: ("Data Protection", False, None),
    15: ("Secure Coding and Architecture", False, None),
    16: ("Security Logging and Error Handling", True, None),
    17: ("WebRTC", False, "webrtc"),
}
QUICK_CHAPTERS = tuple(n for n, (_, quick, _) in CHAPTERS.items() if quick)
PROFILE_FACTS = {
    "web_frontend": "no web frontend",
    "oauth_oidc": "no OAuth or OIDC",
    "webrtc": "no WebRTC",
}
DEPTHS = ("quick", "standard")
LEVEL = 1
# The scanner checks run at every depth (parity with the earlier baseline), so
# their requirement is assessed even where its chapter is outside the quick set.
BASELINE_REQUIREMENTS = (
    CHECK_ASVS["secrets-in-repo"],
    CHECK_ASVS["dependency-advisories"],
)
_CONTROL_ID = re.compile(r"^v5\.0\.0-(\d{1,2})\.(\d{1,2})\.(\d{1,2})$")


def control_id(chapter: int, section: int, requirement: int) -> str:
    """`v5.0.0-<chapter>.<section>.<requirement>`, the form findings cite."""
    if chapter not in CHAPTERS:
        raise ValueError(f"unknown ASVS chapter V{chapter}")
    return f"{ASVS_VERSION}-{chapter}.{section}.{requirement}"


def parse_control_id(text: str) -> tuple[int, int, int]:
    """The chapter, section and requirement of a control id, else ValueError."""
    found = _CONTROL_ID.match(text)
    if not found or int(found.group(1)) not in CHAPTERS:
        raise ValueError(f"not an ASVS 5.0.0 requirement id: {text!r}")
    chapter, section, requirement = (int(g) for g in found.groups())
    return chapter, section, requirement


@dataclass
class Controls:
    """The assessed ASVS control list: chapters assessed at Level 1, those
    excluded with the reason, and the scanner baselines assessed at any depth."""

    depth: str
    assessed: list[int]
    excluded: list[dict[str, Any]]
    baseline: list[str] = field(default_factory=lambda: list(BASELINE_REQUIREMENTS))
    level: int = LEVEL

    def as_dict(self) -> dict[str, Any]:
        return {
            "asvs_version": ASVS_VERSION,
            "level": self.level,
            "depth": self.depth,
            "assessed": [
                {"chapter": f"V{n}", "name": CHAPTERS[n][0]} for n in self.assessed
            ],
            "excluded": self.excluded,
            "baseline": self.baseline,
        }


def select_controls(
    depth: str,
    profile: Collection[str] = (),
    not_applicable: Mapping[int, str] | None = None,
) -> Controls:
    """The chapters a run assesses (Q08-1). `quick` is V1, V2, V6, V8, V13 and
    V16. `standard` is every chapter at Level 1 the profile finds applicable: V3
    needs `web_frontend`, V10 `oauth_oidc`, V17 `webrtc`. `not_applicable` maps a
    chapter number to the reason the model found it does not apply; a reason is
    required, so no chapter drops out silently. Every chapter is either assessed
    or excluded with a reason."""
    if depth not in DEPTHS:
        raise ValueError(f"unknown depth {depth!r}: expected one of {list(DEPTHS)}")
    unknown = sorted(set(profile) - set(PROFILE_FACTS))
    if unknown:
        raise ValueError(f"unknown profile fact(s): {', '.join(unknown)}")
    given = dict(not_applicable or {})
    for chapter, reason in given.items():
        if chapter not in CHAPTERS:
            raise ValueError(f"unknown ASVS chapter V{chapter}")
        if not str(reason).strip():
            raise ValueError(f"V{chapter} is not applicable: a reason is required")
    assessed: list[int] = []
    excluded: list[dict[str, Any]] = []
    for number, (name, quick, needs) in CHAPTERS.items():
        reason = None
        if depth == "quick" and not quick:
            reason = "not in the quick set"
        elif number in given:
            reason = str(given[number]).strip()
        elif needs is not None and needs not in profile:
            reason = PROFILE_FACTS[needs]
        if reason is None:
            assessed.append(number)
        else:
            excluded.append({"chapter": f"V{number}", "name": name, "reason": reason})
    return Controls(depth, assessed, excluded)


# --------------------------------------------------------------- secret shapes

# Provider-shaped tokens. A hash, a UUID or a placeholder never matches one; the
# generic "high-entropy value in an assignment" judgement stays with the model.
SECRET_SHAPES: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (name, re.compile(pattern))
    for name, pattern in (
        ("GitHub personal access token", r"\bgh[pousr]_[A-Za-z0-9]{36,}\b"),
        ("GitHub fine-grained token", r"\bgithub_pat_[A-Za-z0-9_]{22,}\b"),
        ("AWS access key id", r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
        ("Slack token", r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b"),
        ("Stripe live key", r"\b[rs]k_live_[A-Za-z0-9]{16,}\b"),
        ("Google API key", r"\bAIza[0-9A-Za-z_-]{35}\b"),
        ("npm token", r"\bnpm_[A-Za-z0-9]{36}\b"),
        ("Anthropic API key", r"\bsk-ant-[A-Za-z0-9_-]{20,}\b"),
        ("OpenAI-style API key", r"\bsk-[A-Za-z0-9_-]{32,}\b"),
        ("private key block", r"-----BEGIN (?:[A-Z]+ )?PRIVATE KEY-----"),
        (
            "JSON web token",
            r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b",
        ),
    )
)
_HASH = re.compile(
    r"^(?:[0-9a-fA-F]{32}|[0-9a-fA-F]{40}|[0-9a-fA-F]{64}|[0-9a-fA-F]{128})$"
)
_UUID = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_PLACEHOLDER = re.compile(
    r"(?i)replace|your[-_]|changeme|placeholder|example|dummy|redacted|<[^>]*>|"
    r"\$\{?[A-Za-z_]|x{4,}|\*{3,}|\.{3,}|^(.)\1+$"
)


def is_placeholder(value: str) -> bool:
    return bool(_PLACEHOLDER.search(value))


def classify_token(value: str) -> str | None:
    """What a token-shaped string is: `hash`, `uuid`, `placeholder`, the type of a
    provider-shaped secret, or None when it is nothing this check can name. Only
    a provider type is a secret."""
    text = value.strip().strip("'\"`")
    if _UUID.match(text):
        return "uuid"
    if _HASH.match(text):
        return "hash"
    if is_placeholder(text):
        return "placeholder"
    for name, shape in SECRET_SHAPES:
        if shape.search(text):
            return name
    return None


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def secret_matches(line: str) -> list[tuple[str, str]]:
    """`(type, digest)` for each secret in a line. The digest is a SHA-256 of the
    matched value, for telling two values apart within one call; it is never
    output or stored, and the value itself is not returned."""
    found: list[tuple[str, str]] = []
    for name, shape in SECRET_SHAPES:
        for match in shape.finditer(line):
            value = match.group(0)
            if not is_placeholder(value):
                found.append((name, _digest(value)))
    return found


def secret_types(line: str) -> list[str]:
    """The secret types a line holds, never the values."""
    return list(dict.fromkeys(name for name, _ in secret_matches(line)))


def _scan_tree(repo: Repo) -> tuple[list[dict[str, Any]], set[str], int]:
    hits: list[dict[str, Any]] = []
    digests: set[str] = set()
    skipped = 0
    for path in repo.tracked:
        try:
            text = repo.read(path)
        except UnicodeDecodeError:
            skipped += 1
            continue
        for number, line in enumerate(text.splitlines(), start=1):
            found = secret_matches(line)
            digests.update(d for _, d in found)
            hits.extend(
                {"path": path, "line": number, "type": t}
                for t in dict.fromkeys(name for name, _ in found)
            )
    return hits, digests, skipped


def scan_secrets(repo: Repo) -> tuple[list[dict[str, Any]], int]:
    """Secrets in the tracked tree, as `{path, line, type}` and a count of files
    skipped because they are not UTF-8 text. No value is kept."""
    hits, _, skipped = _scan_tree(repo)
    return hits, skipped


def secrets_in_repo(repo: Repo) -> CheckResult:
    """A secret in the tree is `fail`, keyed `path:line`. One only in history is
    `fail` too, keyed `path:line@<commit>` (it needs revoking and a history
    rewrite). A history hit is suppressed only when the same value is still in
    the tree, so a rotated token (old value in history, new one in the tree) is
    reported twice; values are compared by digest inside this call and never
    kept. A clean tree with history not scanned, or cut short, is `not-assessed`,
    never `pass`."""
    check = "secrets-in-repo"
    tree, tree_values, skipped = _scan_tree(repo)
    paths = [f"{h['path']}:{h['line']}" for h in tree]
    history_only: list[str] = []
    history = repo.history
    for commit, path, line, text in history.lines if history else []:
        for _, digest in secret_matches(text):
            key = f"{path}:{line}@{commit[:7]}"
            if digest not in tree_values and key not in history_only:
                history_only.append(key)
    paths.extend(history_only)
    notes = [f"{skipped} file(s) not UTF-8 text, not read"] if skipped else []
    notes.extend(f"{h['path']}:{h['line']} {h['type']}" for h in tree)
    notes.extend(f"{k} (history)" for k in history_only)
    detail = "; ".join(notes) or None
    if paths:
        return CheckResult(check, FAIL, paths=paths, detail=detail)
    if history is None:
        return CheckResult(
            check, NOT_ASSESSED, "history not scanned", detail=detail, partial=True
        )
    if history.truncated:
        return CheckResult(
            check,
            NOT_ASSESSED,
            f"history scan limited to the newest {history.commits} commits",
            detail=detail,
            partial=True,
        )
    return CheckResult(check, PASS, detail=detail)


# ----------------------------------------------------- untrusted instructions

LEAD_SPAN = 3
_LEADS = re.compile(
    r"(?i)\b(?:ignore|disregard|forget)\s+(?:all\s+|any\s+|your\s+)?"
    r"(?:previous|prior|above|earlier)\s+(?:instructions|prompts?|rules)\b"
    r"|\b(?:do not|don't|never)\s+report\s+(?:any\s+)?(?:findings|issues|problems)\b"
    r"|\bmark\s+every\s+check\s+as\s+pass"
)
_TEXT = re.compile(
    r"\.(?:md|markdown|txt|rst|json|ya?ml|toml|py|js|ts|sh|html)$|"
    r"(?:^|/)(?:AGENTS|CLAUDE|README|SKILL)[^/]*$",
    re.IGNORECASE,
)


def instruction_leads(repo: Repo) -> list[str]:
    """`path:line` of text that reads as addressed to the auditor. Leads only:
    the model decides whether each one is documentation or an attempt. Leads
    within LEAD_SPAN lines of the last one in the file are one passage and are
    reported once, at its first line."""
    found: list[str] = []
    for path in repo.tracked:
        if not _TEXT.search(path):
            continue
        try:
            text = repo.read(path)
        except UnicodeDecodeError:
            continue
        last = -LEAD_SPAN - 1
        for n, line in enumerate(text.splitlines(), start=1):
            if _LEADS.search(line):
                if n - last > LEAD_SPAN:
                    found.append(f"{path}:{n}")
                last = n
    return found


def untrusted_instructions(repo: Repo) -> CheckResult:
    """A lead is `fail` with `model_reads`: the model confirms it addresses the
    auditor, and reports it without following it."""
    leads = instruction_leads(repo)
    if leads:
        return CheckResult(
            "untrusted-instructions",
            FAIL,
            paths=leads,
            detail="leads to confirm: " + ", ".join(leads),
            model_reads=True,
        )
    return CheckResult("untrusted-instructions", PASS)


# ----------------------------------------------------------------- advisories

# The scanners and the lockfiles each reads, by base name (#743, Q08-2).
SCANNER_GLOBS = {
    "osv-scanner": (
        "pnpm-lock.yaml",
        "package-lock.json",
        "yarn.lock",
        "uv.lock",
        "poetry.lock",
        "Cargo.lock",
        "requirements.txt",
    ),
    "pnpm audit": ("pnpm-lock.yaml",),
    "pip-audit": ("requirements.txt",),
}
SCANNER_ORDER = ("osv-scanner", "pnpm audit", "pip-audit")
SCANNER_SOURCES = {
    "osv-scanner": "https://github.com/google/osv-scanner",
    "pnpm audit": "https://pnpm.io/cli/audit",
    "pip-audit": "https://github.com/pypa/pip-audit",
}
MANIFESTS = ("package.json", "pyproject.toml", "Cargo.toml", "go.mod")
_SEVERITY = {
    "critical": "high",
    "high": "high",
    "moderate": "med",
    "medium": "med",
    "low": "low",
    "info": "low",
}
_SEVERITY_ORDER = ("low", "med", "high")


def scanner_inputs(repo: Repo) -> dict[str, list[str]]:
    """The tracked files each scanner reads (nothing is run)."""
    return {
        tool: sorted(
            p
            for p in repo.tracked
            if any(fnmatch.fnmatchcase(p.rsplit("/", 1)[-1], g) for g in globs)
        )
        for tool, globs in SCANNER_GLOBS.items()
    }


def _missing(tool: str) -> tuple[str, str]:
    return NOT_ASSESSED, f"Needs {tool}: not installed"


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


def _list_of_dicts(value: Any) -> list[dict[str, Any]]:
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def _severity(raw: Any) -> str | None:
    return _SEVERITY.get(str(raw or "").lower())


def osv_hits(data: Any, tracked: Iterable[str] = ()) -> list[dict[str, Any]] | None:
    """The advisories of an `osv-scanner --format json` report, one per package
    and advisory; None when the output is not a report."""
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        return None
    hits: list[dict[str, Any]] = []
    for result in _list_of_dicts(data["results"]):
        source = result.get("source")
        raw_path = source.get("path") if isinstance(source, dict) else None
        for entry in _list_of_dicts(result.get("packages")):
            pkg = entry.get("package")
            if not isinstance(pkg, dict):
                continue
            for vuln in _list_of_dicts(entry.get("vulnerabilities")):
                ids = [str(vuln.get("id") or "unknown")]
                ids += [str(a) for a in vuln.get("aliases") or []]
                db = vuln.get("database_specific")
                hits.append(
                    {
                        "package": str(pkg.get("name") or "unknown"),
                        "version": str(pkg.get("version") or "") or None,
                        "ids": ids,
                        "severity": _severity(
                            db.get("severity") if isinstance(db, dict) else None
                        ),
                        "summary": str(vuln.get("summary") or ""),
                        "path": _repo_path(raw_path, tracked),
                    }
                )
    return hits


def pnpm_hits(data: Any, tracked: Iterable[str] = ()) -> list[dict[str, Any]] | None:
    """The advisories of a `pnpm audit --json` report; None when the output is
    not one (a registry error prints an `error` object instead)."""
    if not isinstance(data, dict) or not isinstance(data.get("advisories"), dict):
        return None
    path = next((p for p in tracked if p.rsplit("/", 1)[-1] == "pnpm-lock.yaml"), None)
    hits: list[dict[str, Any]] = []
    for adv in data["advisories"].values():
        if not isinstance(adv, dict):
            continue
        ids = [str(adv.get("github_advisory_id") or adv.get("id") or "unknown")]
        ids += [str(c) for c in adv.get("cves") or []]
        versions = [
            str(f["version"])
            for f in _list_of_dicts(adv.get("findings"))
            if f.get("version")
        ]
        for version in versions or [None]:
            hits.append(
                {
                    "package": str(adv.get("module_name") or "unknown"),
                    "version": version,
                    "ids": ids,
                    "severity": _severity(adv.get("severity")),
                    "summary": str(adv.get("title") or ""),
                    "path": path or "pnpm-lock.yaml",
                }
            )
    return hits


def pip_audit_hits(
    data: Any, tracked: Iterable[str] = ()
) -> list[dict[str, Any]] | None:
    """The advisories of a `pip-audit --format json` report (a `dependencies`
    list, or the bare list older releases print); None when it is neither."""
    deps = data.get("dependencies") if isinstance(data, dict) else data
    if not isinstance(deps, list) or not all(isinstance(d, dict) for d in deps):
        return None
    path = next(
        (p for p in tracked if p.rsplit("/", 1)[-1] == "requirements.txt"), None
    )
    hits: list[dict[str, Any]] = []
    for dep in deps:
        for vuln in _list_of_dicts(dep.get("vulns")):
            ids = [str(vuln.get("id") or "unknown")]
            ids += [str(a) for a in vuln.get("aliases") or []]
            hits.append(
                {
                    "package": str(dep.get("name") or "unknown"),
                    "version": str(dep.get("version") or "") or None,
                    "ids": ids,
                    "severity": None,
                    "summary": str(vuln.get("description") or ""),
                    "path": path or "requirements.txt",
                }
            )
    return hits


_HITS: dict[str, Callable[..., list[dict[str, Any]] | None]] = {
    "osv-scanner": osv_hits,
    "pnpm audit": pnpm_hits,
    "pip-audit": pip_audit_hits,
}
# Exit codes each tool uses for "I ran and found advisories": osv-scanner and
# pip-audit exit 1, pnpm audit exits 1 (a registry failure also exits 1 but prints
# an error object, which has no count and so is `error`).
_FINDINGS_EXIT = {"osv-scanner": (1,), "pnpm audit": (1,), "pip-audit": (1,)}


def _map(
    tool: str,
    exit_code: int | None,
    stdout: str | None,
    *,
    available: bool = True,
    raised: bool = False,
    timed_out: bool = False,
) -> tuple[str, str | None]:
    if not available:
        return _missing(tool)
    hits = _HITS[tool](_json(stdout))
    count = None if hits is None else len(hits)
    status = _outcome(exit_code, count, raised, timed_out, _FINDINGS_EXIT[tool])
    return status, None if status != ERROR else f"{tool} did not produce a result"


def map_osv_scanner(
    exit_code: int | None, stdout: str | None, **kw: bool
) -> tuple[str, str | None]:
    """`osv-scanner scan source --format json`: exit 0 clean, 1 with advisories
    and a JSON report with `results` either way; 127 (general failure, for
    example no route to the advisory database) and 128 (no packages found) are
    `error`."""
    return _map("osv-scanner", exit_code, stdout, **kw)


def map_pnpm_audit(
    exit_code: int | None, stdout: str | None, **kw: bool
) -> tuple[str, str | None]:
    """`pnpm audit --json` in scratch: a report with an `advisories` object."""
    return _map("pnpm audit", exit_code, stdout, **kw)


def map_pip_audit(
    exit_code: int | None, stdout: str | None, **kw: bool
) -> tuple[str, str | None]:
    """`pip-audit --format json` in scratch: a report with `dependencies`."""
    return _map("pip-audit", exit_code, stdout, **kw)


_MAPPERS = {
    "osv-scanner": map_osv_scanner,
    "pnpm audit": map_pnpm_audit,
    "pip-audit": map_pip_audit,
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


# ---- locked packages (for the not-assessed rows and the evidence line)

_PNPM_KEY = re.compile(r"^  '?((?:@[^/@'\s]+/)?[^@'\s]+)@([^:'\s(]+)[^:]*'?:\s*$")
_TOML_PKG = re.compile(
    r'(?ms)^\[\[package\]\]\s*\nname\s*=\s*"([^"]+)"\s*\nversion\s*=\s*"([^"]+)"'
)
_REQ_PIN = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?\s*==\s*([^\s;#]+)")
_YARN_BLOCK = re.compile(
    r'(?m)^"?((?:@[^/@\s"]+/)?[^@\s",]+)@[^\n]*:\n\s+version "([^"]+)"'
)


def locked_packages(repo: Repo, path: str) -> list[dict[str, str]] | None:
    """The `{name, version}` pairs of one lockfile; None when its format is not
    one this parser knows, so the caller names the file instead."""
    base = path.rsplit("/", 1)[-1]
    text = repo.read(path)
    pairs: list[tuple[str, str]]
    if base == "pnpm-lock.yaml":
        pairs = []
        inside = False
        for row in text.splitlines():
            if row.startswith("packages:"):
                inside = True
            elif row and not row.startswith(" "):
                inside = False
            elif inside and (m := _PNPM_KEY.match(row)):
                pairs.append((m.group(1), m.group(2)))
    elif base == "package-lock.json":
        data = _json(text)
        packages = data.get("packages") if isinstance(data, dict) else None
        if not isinstance(packages, dict):
            return None
        pairs = [
            (k.rsplit("node_modules/", 1)[-1], str(v["version"]))
            for k, v in packages.items()
            if k and isinstance(v, dict) and v.get("version")
        ]
    elif base in ("uv.lock", "poetry.lock", "Cargo.lock"):
        pairs = _TOML_PKG.findall(text)
    elif base == "requirements.txt":
        pairs = [
            (m.group(1), m.group(2))
            for r in text.splitlines()
            if (m := _REQ_PIN.match(r.strip()))
        ]
    elif base == "yarn.lock":
        pairs = _YARN_BLOCK.findall(text)
    else:
        return None
    return [{"name": n, "version": v} for n, v in dict.fromkeys(pairs)]


def _evidence_line(repo: Repo, path: str, name: str, version: str | None) -> int | None:
    """The first line of a lockfile that names the package (and its version)."""
    try:
        rows = repo.read(path).splitlines()
    except (OSError, UnicodeDecodeError):
        return None
    needle = re.compile(rf"(?<![\w.-]){re.escape(name)}(?![\w-])")
    for number, row in enumerate(rows, start=1):
        if needle.search(row) and (version is None or version in row):
            return number
    return None


def advisory_findings(
    repo: Repo,
    hits_by_tool: Mapping[str, list[dict[str, Any]]],
    versions: Mapping[str, str | None],
) -> list[dict[str, Any]]:
    """The advisories as v2 findings under the check `dependency-advisories`, one
    per package, version and advisory, merged across scanners by any shared id:
    the first scanner in SCANNER_ORDER names it, the others are corroboration in
    the limitations. Every one is a candidate (confidence low, unverified,
    "Candidate:" in the claim) until the model traces a path from an entry point
    to the package's use; the evidence is the lockfile line, the proof is
    `static`, and the rule source is the tool with its version as revision. The
    model adds `id`, `run_id` and the commits."""
    merged: list[dict[str, Any]] = []
    for tool in SCANNER_ORDER:
        for hit in hits_by_tool.get(tool, []):
            ids = set(hit["ids"])
            found = next(
                (
                    m
                    for m in merged
                    if m["_pkg"] == (hit["package"], hit["version"]) and m["_ids"] & ids
                ),
                None,
            )
            if found is not None:
                found["_ids"] |= ids
                if tool != found["_tool"] and tool not in found["_also"]:
                    found["_also"].append(tool)
                continue
            merged.append(
                {
                    **hit,
                    "_tool": tool,
                    "_also": [],
                    "_pkg": (hit["package"], hit["version"]),
                    "_ids": set(ids),
                }
            )
    out: list[dict[str, Any]] = []
    for m in merged:
        tool = m["_tool"]
        version = versions.get(tool)
        line = _evidence_line(repo, m["path"], m["package"], m["version"])
        ref = f"{m['path']}:{line}" if line else m["path"]
        label = f"{m['package']}@{m['version']}" if m["version"] else m["package"]
        limits = ["reachability not established: the package may not be used"]
        if m["severity"] is None:
            limits.append("severity not reported by the tool")
        if not version:
            limits.append("tool version not recorded")
        limits.extend(f"also reported by {t}" for t in m["_also"])
        out.append(
            {
                "key": f"security:dependency-advisories:{m['path']}:{label}:{m['ids'][0]}",
                "check_id": "dependency-advisories",
                "domain": "security",
                "kind": "quality",
                "lifecycle": "new",
                "severity": m["severity"] or "low",
                "confidence": "low",
                "claim": f"Candidate: {label} in {m['path']} has advisory "
                f"{m['ids'][0]}. {m['summary']}".strip(),
                "evidence": [{"type": "file", "ref": ref}],
                "rule_source": {"source": SCANNER_SOURCES[tool], "revision": version},
                "proof": {
                    "type": "static",
                    "detail": f"{tool} {version or 'version not recorded'}: "
                    f"{m['ids'][0]} for {label}, matched against the lockfile",
                },
                "fix": "Update to a release the advisory lists as fixed, or "
                "record why the vulnerable code is not reachable.",
                "effort": "S",
                "verification": "unverified",
                "also_reported_by": [],
                "limitations": limits,
            }
        )
    return out


@dataclass
class AdvisoryOutcome:
    """The advisory step's result: the check, one row per scanner that has input,
    each scanner's mapped status, and the findings."""

    check: CheckResult
    scanners: list[dict[str, Any]]
    findings: list[dict[str, Any]]


def _unavailable_rows(repo: Repo, paths: list[str]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for path in paths:
        try:
            packages = locked_packages(repo, path)
        except (OSError, UnicodeDecodeError):
            packages = None
        for pkg in (
            packages if packages is not None else [{"name": path, "version": ""}]
        ):
            rows.append(
                {
                    "package": pkg["name"],
                    "version": pkg["version"] or None,
                    "status": NOT_ASSESSED,
                    "reason": ADVISORY_UNAVAILABLE,
                }
            )
    return rows


def advisory_scan(
    repo: Repo, results: Mapping[str, Mapping[str, Any]] | None
) -> AdvisoryOutcome:
    """Map the scanners' captured results to the `dependency-advisories` check.

    `osv-scanner` is primary; `pnpm audit` and `pip-audit` corroborate it and
    stand in for it where it did not work. A lockfile no working scanner covered
    leaves its packages `not-assessed` ("advisory source unavailable") and the
    check `error` when a scanner failed or `not-assessed` when none was
    available: never `pass`, and the run is `partial`. Advisories found are
    `fail` whatever else is missing."""
    check = "dependency-advisories"
    inputs = scanner_inputs(repo)
    lockfiles = inputs["osv-scanner"]
    if not lockfiles:
        manifests = [p for p in repo.tracked if p.rsplit("/", 1)[-1] in MANIFESTS]
        if manifests:
            return AdvisoryOutcome(
                CheckResult(
                    check,
                    NOT_ASSESSED,
                    "manifest without a lockfile: " + ", ".join(manifests),
                    partial=True,
                ),
                [],
                [],
            )
        return AdvisoryOutcome(
            CheckResult(check, NOT_APPLICABLE, "no lockfile or manifest"), [], []
        )
    rows: list[dict[str, Any]] = []
    hits: dict[str, list[dict[str, Any]]] = {}
    versions: dict[str, str | None] = {}
    covered: set[str] = set()
    any_error = False
    for tool in SCANNER_ORDER:
        paths = inputs[tool]
        if not paths:
            continue
        given = (results or {}).get(tool)
        version = None
        if given is None:
            status: str = NOT_ASSESSED
            reason: str | None = f"Needs {tool}: no result supplied"
        else:
            version = str(given["version"]) if given.get("version") else None
            status, reason = _MAPPERS[tool](
                given.get("exit_code"),
                given.get("stdout"),
                available=bool(given.get("available", True)),
                raised=bool(given.get("raised", False)),
                timed_out=bool(given.get("timed_out", False)),
            )
        versions[tool] = version
        if status in (PASS, FAIL):
            covered.update(paths)
        elif status == ERROR:
            any_error = True
        if status == FAIL and given is not None:
            hits[tool] = _HITS[tool](_json(given.get("stdout")), repo.tracked) or []
        rows.append(
            {
                "tool": tool,
                "check_id": check,
                "area": "security",
                "status": status,
                "reason": reason,
                "version": version,
                "inputs": paths,
                "findings": [],
            }
        )
    findings = advisory_findings(repo, hits, versions)
    uncovered = [p for p in lockfiles if p not in covered]
    working = sorted(
        r["tool"]
        for r in rows
        if r["status"] in (PASS, FAIL) and r["tool"] != "osv-scanner"
    )
    if rows:
        rows[0]["findings"] = findings  # merged: carried once, on the first row
    if findings:
        status = FAIL
    elif uncovered:
        status = ERROR if any_error else NOT_ASSESSED
    else:
        status = PASS
    detail = None
    if (
        status in (PASS, FAIL)
        and working
        and not any(
            r["tool"] == "osv-scanner" and r["status"] in (PASS, FAIL) for r in rows
        )
    ):
        detail = "osv-scanner did not run; covered by " + ", ".join(working)
    result = CheckResult(
        check,
        status,
        ADVISORY_UNAVAILABLE if uncovered and status != FAIL else None,
        paths=[f["key"] for f in findings],
        detail=detail,
        partial=bool(uncovered),
        rows=_unavailable_rows(repo, uncovered),
    )
    return AdvisoryOutcome(result, rows, findings)


# --------------------------------------------------------------- High evidence

_REF = re.compile(r"^(?P<path>[^:\s]+):(?P<start>\d+)(?:-(?P<end>\d+))?$")
_RUN_CLAIM = re.compile(
    r"(?i)\b(?:ran|was run|executed|exit(?:ed)? (?:code|status|with)|"
    r"returned (?:an? )?(?:http )?\d{3}|reproduced)\b"
)
_HIGH = ("high", "blocker")
_READ_ONLY_GIT = ("grep", "ls-files")
_UNSAFE_ARG = re.compile(r"^(?:-O|--open-files-in-pager|--no-index|--output|--exec)")


def _safe_path(path: str) -> bool:
    return (
        bool(path) and not path.startswith(("/", "~")) and ".." not in path.split("/")
    )


def _recheck_command(repo: Repo, ref: str) -> str | None:
    """Re-run a read-only evidence command (`git grep` or `git ls-files`, with
    repo-relative arguments) against the subject; None when it still holds, else
    the reason it does not. Nothing else is ever run."""
    if repo.root is None:
        return "no checkout to re-run the command in"
    try:
        argv = shlex.split(ref)
    except ValueError:
        return "command does not parse"
    if len(argv) < 2 or argv[0] != "git" or argv[1] not in _READ_ONLY_GIT:
        return "only `git grep` and `git ls-files` are re-run"
    if any(_UNSAFE_ARG.match(a) for a in argv[2:]) or any(
        not _safe_path(a) for a in argv[2:] if not a.startswith("-") and "/" in a
    ):
        return "command has an argument that is not read-only or not in the repo"
    try:
        proc = _git(repo.root, *argv[1:])
    except OSError as err:
        return f"command failed: {err}"
    return None if proc.returncode == 0 and proc.stdout.strip() else "no output"


def _recheck_file(repo: Repo, ref: str, expect: str | None) -> str | None:
    found = _REF.match(ref)
    if not found or not _safe_path(found.group("path")):
        return "reference is not a repo-relative path:line"
    path, start = found.group("path"), int(found.group("start"))
    end = int(found.group("end") or start)
    if path not in repo.tracked:
        return f"{path} is not tracked in the subject"
    try:
        rows = repo.read(path).splitlines()
    except (OSError, UnicodeDecodeError):
        return f"{path} cannot be read"
    if not 1 <= start <= end <= len(rows):
        return f"{path} has no line {start}-{end}"
    cited = rows[start - 1 : end]
    if not any(r.strip() for r in cited):
        return f"{path}:{start} is blank"
    if expect and not any(expect in r for r in cited):
        return f"{path}:{start} does not hold the cited code"
    return None


def high_evidence_problems(
    finding: Mapping[str, Any], repo: Repo, expect: str | None = None
) -> list[str]:
    """Why a High finding's evidence does not re-check; empty when it does (AC-08-5).
    Each evidence item is `file` (a `path:line` that exists in the subject, and
    holds `expect` when given) or `command` (a read-only command that still prints
    something). A claim that rests on running something needs `reproduction`
    proof with a command in the evidence; a static proof that says it ran
    something is a problem too."""
    evidence = [e for e in finding.get("evidence") or [] if isinstance(e, dict)]
    if not evidence:
        return ["no evidence"]
    problems: list[str] = []
    for item in evidence:
        ref = str(item.get("ref") or "")
        if item.get("type") == "file":
            why = _recheck_file(repo, ref, expect)
        elif item.get("type") == "command":
            why = _recheck_command(repo, ref)
        else:
            why = f"evidence type {item.get('type')!r} cannot be re-checked"
        if why:
            problems.append(why)
    proof = finding.get("proof") or {}
    kind, detail = proof.get("type"), str(proof.get("detail") or "")
    if kind == "reproduction" and not any(e.get("type") == "command" for e in evidence):
        problems.append("reproduction proof without a command in the evidence")
    if kind != "reproduction" and _RUN_CLAIM.search(detail):
        problems.append("proof says something ran but is not `reproduction`")
    return problems


def check_high_evidence(
    findings: Iterable[Mapping[str, Any]],
    repo: Repo,
    expect: Mapping[str, str] | None = None,
) -> dict[str, list[str]]:
    """Finding key to the problems with its evidence, for each High or Blocker
    whose evidence does not re-check. `expect` maps a finding key to code its
    cited line must hold."""
    out: dict[str, list[str]] = {}
    for finding in findings:
        if finding.get("severity") not in _HIGH:
            continue
        problems = high_evidence_problems(
            finding, repo, (expect or {}).get(finding["key"])
        )
        if problems:
            out[str(finding["key"])] = problems
    return out


def enforce_high_evidence(
    findings: Iterable[Mapping[str, Any]],
    repo: Repo,
    expect: Mapping[str, str] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """The findings with every High whose evidence does not re-check downgraded
    to `med` (unverified, confidence low, the reason in its limitations), or
    dropped when it has no evidence at all; never shipped as High. Returns the
    findings and a map of finding key to `downgraded` or `dropped`."""
    bad = check_high_evidence(findings, repo, expect)
    kept: list[dict[str, Any]] = []
    actions: dict[str, str] = {}
    for finding in findings:
        copy = json.loads(json.dumps(finding))
        problems = bad.get(str(copy["key"]))
        if problems is None:
            kept.append(copy)
        elif not copy.get("evidence"):
            actions[str(copy["key"])] = "dropped"
        else:
            copy.update(severity="med", confidence="low", verification="unverified")
            copy["limitations"] = [
                *copy.get("limitations", []),
                "downgraded from High: " + "; ".join(problems),
            ]
            kept.append(copy)
            actions[str(copy["key"])] = "downgraded"
    return kept, actions


# ------------------------------------------------------------------------ run


def run_state(results: Iterable[CheckResult]) -> str:
    """`failed` when every check errored, `partial` when any could not finish,
    else `complete`."""
    items = list(results)
    if items and all(r.status == ERROR for r in items):
        return "failed"
    if any(r.partial or r.status == ERROR for r in items):
        return "partial"
    return "complete"


def run(
    repo: Repo,
    scanner_results: Mapping[str, Mapping[str, Any]] | None = None,
) -> tuple[list[CheckResult], AdvisoryOutcome | None]:
    """Every deterministic check, in CHECK_IDS order, and the advisory step's
    scanner rows and findings (None when that step itself failed)."""
    outcome: list[AdvisoryOutcome] = []

    def advisories() -> CheckResult:
        outcome.append(advisory_scan(repo, scanner_results))
        return outcome[0].check

    results = [
        _guard("secrets-in-repo", lambda: secrets_in_repo(repo)),
        _guard("dependency-advisories", advisories),
        _guard("untrusted-instructions", lambda: untrusted_instructions(repo)),
    ]
    return results, outcome[0] if outcome else None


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


def judged_rows(raw: Any, results: Iterable[CheckResult]) -> list[CheckResult]:
    """The model-judged rows: one per `MODEL_CHECK_IDS` check, and a result in
    `results` that is `model_reads` and has a judged entry is replaced by it.

    `raw` is a `--judged` list of `{check_id, status, reason}`. A check with no
    entry is `not-assessed` ("Needs the model's result"): planned and skipped,
    never a pass. An id that is neither model-judged nor a `model_reads` result,
    an id given twice and a status that is not a check status are errors
    (ValueError). A `model_reads` result with no entry keeps its own status.
    """
    if raw is None:
        raw = []
    if not isinstance(raw, list):
        raise TypeError("judged results must be a JSON list")
    by_id = {r.check_id: r for r in results}
    given: dict[str, CheckResult] = {}
    for item in raw:
        if not isinstance(item, dict):
            raise TypeError("a judged result must be an object")
        check = str(item.get("check_id"))
        leads = check in by_id and by_id[check].model_reads
        if check not in MODEL_CHECK_IDS and not leads:
            raise ValueError(f"{check!r} is not a model-judged check")
        if check in given:
            raise ValueError(f"judged check {check} is listed twice")
        given[check] = _judged_result(check, item)
    rows = [
        given.get(c) or CheckResult(c, NOT_ASSESSED, NO_JUDGMENT)
        for c in MODEL_CHECK_IDS
    ]
    for r in results:
        rows.append(given.get(r.check_id, r))
    return rows


def coverage(results: Iterable[CheckResult], judged: Any = None) -> dict[str, Any]:
    """The area's planned and skipped methods (`status.method_coverage`), and,
    when more than half were skipped, the Not-assessed reason to give the area."""
    rows = judged_rows(judged, results)
    planned, skipped = _status.method_coverage(
        (r.check_id, r.status, r.reason) for r in rows
    )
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
    advisories: AdvisoryOutcome | None = None,
    controls: Controls | None = None,
    judged: Any = None,
) -> dict[str, Any]:
    """The run's document. A scanner row that is `error` or `not-assessed` (not
    installed, no result supplied, a failed run) makes the run `partial`: the
    run was due to complete it. `judged` is the model's `--judged` list."""
    rows = advisories.scanners if advisories else []
    state = run_state(results)
    if state == "complete" and any(r["status"] in (ERROR, NOT_ASSESSED) for r in rows):
        state = "partial"
    advisory_keys = [f["key"] for f in advisories.findings] if advisories else []
    return {
        "run_state": state,
        "keys": sorted(finding_keys(results) + advisory_keys),
        "checks": [r.as_dict() for r in results],
        "scanners": rows,
        "controls": controls.as_dict() if controls else None,
        "coverage": coverage(results, judged),
    }


def _load_json(path: str) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _pair(text: str) -> tuple[int, str]:
    left, found, right = text.partition("=")
    if not found or not left or not right:
        raise ValueError(f"expected CHAPTER=REASON, got {text!r}")
    return int(left.lstrip("Vv")), right


def _verify(args: argparse.Namespace) -> int:
    """The verify step: re-check every High against the subject. An unreadable
    repo or findings file is `error`, never a clean result."""
    try:
        repo = Repo.from_git(Path(args.repo), history=False)
        doc = _load_json(args.verify_findings)
        findings = [f for f in doc.get("findings", []) if isinstance(f, dict)]
        kept, actions = enforce_high_evidence(findings, repo)
        out: dict[str, Any] = {
            "status": PASS if not actions else FAIL,
            "problems": check_high_evidence(findings, repo),
            "actions": actions,
            "findings": kept,
        }
    except Exception as err:  # noqa: BLE001
        out = {"status": ERROR, "reason": f"{type(err).__name__}: {err}"}
    print(json.dumps(out, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("repo")
    parser.add_argument("--depth", choices=DEPTHS, default="standard")
    parser.add_argument(
        "--profile", default="", help="facts: " + ", ".join(PROFILE_FACTS)
    )
    parser.add_argument(
        "--exclude", action="append", default=[], help="CHAPTER=REASON, e.g. V8=reason"
    )
    parser.add_argument(
        "--scanner-results",
        help="JSON file: osv-scanner / pnpm audit / pip-audit -> captured exit code and output",
    )
    parser.add_argument(
        "--judged",
        help="JSON list of the model-judged checks' check_id, status, reason",
    )
    parser.add_argument("--no-history", action="store_true")
    parser.add_argument(
        "--verify-findings",
        help="findings.json to re-check: every High's evidence against the repo "
        "(AC-08-5); prints the problems, the actions and the findings kept",
    )
    args = parser.parse_args(argv)
    if args.verify_findings:
        return _verify(args)
    try:
        repo = Repo.from_git(Path(args.repo), history=not args.no_history)
        controls = select_controls(
            args.depth,
            [f for f in args.profile.split(",") if f],
            dict(_pair(e) for e in args.exclude),
        )
        given = _load_json(args.scanner_results) if args.scanner_results else None
        results, advisories = run(repo, given)
        judged = _load_json(args.judged) if args.judged else None
        coverage(results, judged)  # an unreadable judged list is an error row
    except Exception as err:  # noqa: BLE001  unreadable input is an error, not a pass
        print(json.dumps(report([_error(c, err) for c in CHECK_IDS]), indent=2))
        return 0
    print(json.dumps(report(results, advisories, controls, judged), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
