"""Deterministic checks of the hygiene-audit playbook.

Standard library and git only. Reads the audited repo (tracked files through
`git ls-files`, file text from the working tree) and never runs its code, writes
a file or changes the repo. The model-judged checks (onboarding, docs-command-
drift, agent-instructions) are not here; they are prose in playbook.md.

Checks: ci-tests-wired, ci-gate-wiring, workflow-parse, lockfile,
duplicate-file, gate-rows and fleet-standards. Each yields a CheckResult with a
status from the audit status vocabulary (shared/status.py, the bundled
shared/audit/status.py, loaded once by `load_helper`). A check that could not
run is `error`, never `pass`. Workflow YAML is read only through
shared/audit/yaml_subset.py, resolved at runtime from ${CLAUDE_SKILL_DIR}/shared
(this folder's `shared/` when the variable is unset); a file outside the
parser's subset is "not parsed" and the model reads it (`model_reads`).

The model hands its result for each model-judged check back with `--judged`
(`check_id`, `status`, `reason`). With them the document's `coverage` lists, per
area, every check that applies as a planned method and each planned check with no
pass or fail as skipped, so the model copies both lists and cannot shorten them;
an area with more than half its planned methods skipped is `mostly_skipped`, with
the Not-assessed reason to use.

Run: python3 checks.py <repo> [--gate-table FILE] [--fleet FILE] [--exempt IDS]
     [--gate-job NAME] [--judged FILE]
Prints one JSON document: the run state, one entry per check and the per-area
coverage.
"""

from __future__ import annotations

import argparse
import contextlib
import fnmatch
import importlib.util
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, field
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import ModuleType
from typing import Any, cast

GATE_REASON = "Needs test-audit gate results"
NO_REMOTE_REASON = "Needs X: a remote"
CHECK_IDS = (
    "ci-tests-wired",
    "ci-gate-wiring",
    "workflow-parse",
    "lockfile",
    "duplicate-file",
    "gate-rows",
    "fleet-standards",
)
# The checks the model judges and hands in with --judged, and the area of each
# check (the three areas of the scorecard, in its order).
MODEL_CHECK_IDS = ("onboarding", "docs-command-drift", "agent-instructions")
AREAS = ("repo-hygiene", "agent-readiness", "feature-completeness")
AREA_OF = {
    "onboarding": "repo-hygiene",
    "docs-command-drift": "feature-completeness",
    "agent-instructions": "agent-readiness",
    "gate-rows": "agent-readiness",
    "ci-tests-wired": "repo-hygiene",
    "ci-gate-wiring": "repo-hygiene",
    "workflow-parse": "repo-hygiene",
    "lockfile": "repo-hygiene",
    "duplicate-file": "repo-hygiene",
    "fleet-standards": "repo-hygiene",
}
NO_JUDGMENT = "Needs the model's result for this check"
# The only reasons a judged check may be `not-applicable` for (the playbook's),
NA_REASONS: dict[str, tuple[str, ...]] = {
    "docs-command-drift": ("no commands documented",),
    "agent-instructions": ("no agent instruction file",),
}
DEFAULT_GATE_JOBS = ("ci-ok",)
# The second required check the branch policy allows: the format check in its
# own job. Required by default; a --gate-job list that omits it says otherwise.
FORMAT_JOB = "format"
GATE_WIRING_SEVERITY = "med"  # a gap lets a failing job merge; fixed, not judged
AGENT_FILES = ("CLAUDE.md", "AGENTS.md", "GEMINI.md", ".github/copilot-instructions.md")


class HelperNotFound(Exception):
    """A bundled helper is missing from ${CLAUDE_SKILL_DIR}/shared."""


class StructureError(Exception):
    """A parsed file is not shaped the way the check needs."""


class ChecklistUnreadable(Exception):
    """The fleet checklist has no table with the required columns."""


@dataclass
class CheckResult:
    """One check's outcome.

    `paths` are the evidence paths: one finding key per path when the status is
    `fail`. `model_reads` marks a check left to the model because a workflow file
    is outside the parser's subset. `partial` marks a check the run was due to
    complete and could not (an error, an unreadable checklist), which makes the
    run `partial`. `severity` is the finding's severity when the check fixes one
    (`ci-gate-wiring`), so the model does not choose it.
    """

    check_id: str
    status: str
    reason: str | None = None
    paths: list[str] = field(default_factory=list)
    detail: str | None = None
    model_reads: bool = False
    partial: bool = False
    severity: str | None = None

    def __post_init__(self) -> None:
        _status.validate_check_status(self.status)

    def finding_keys(self) -> list[str]:
        if self.status != FAIL:
            return []
        return [f"hygiene:{self.check_id}:{p}" for p in self.paths]

    def as_dict(self) -> dict[str, Any]:
        return {
            "check_id": self.check_id,
            "status": self.status,
            "reason": self.reason,
            "keys": self.finding_keys(),
            "detail": self.detail,
            "model_reads": self.model_reads,
            "partial": self.partial,
            "severity": self.severity if self.status == FAIL else None,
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

    def __init__(
        self,
        tracked: Iterable[str],
        reader: Callable[[str], str],
        has_remote: bool = False,
        special: Iterable[str] = (),
    ) -> None:
        self.tracked: list[str] = sorted(tracked)
        self._reader = reader
        self.has_remote = has_remote
        # Tracked symlinks and submodules: not files whose text can be compared.
        self.special: frozenset[str] = frozenset(special)

    def read(self, path: str) -> str:
        return self._reader(path)

    def has(self, path: str) -> bool:
        return path in self.tracked

    @classmethod
    def from_files(cls, files: Mapping[str, str], has_remote: bool = False) -> Repo:
        def reader(path: str) -> str:
            try:
                return files[path]
            except KeyError:
                raise FileNotFoundError(path) from None

        return cls(files, reader, has_remote)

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
        listing = _git(base + ["ls-files", "-s", "-z"])
        tracked: dict[str, None] = {}  # ordered; one entry per merge stage
        special: list[str] = []
        for entry in filter(None, listing.split("\0")):
            meta, _, path = entry.partition("\t")
            if path in tracked:
                continue
            tracked[path] = None
            if meta.split(" ")[0] in ("120000", "160000"):
                special.append(path)
        has_remote = bool(_git(base + ["remote"]).strip())

        def reader(path: str) -> str:
            target = (root / path).resolve()
            if root != target and root not in target.parents:
                raise OSError(f"{path} resolves outside the repo")
            return target.read_text(encoding="utf-8")

        return cls(tracked, reader, has_remote, special)


def _git(cmd: list[str]) -> str:
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise OSError(f"git failed: {proc.stderr.strip() or proc.returncode}")
    return proc.stdout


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
    spec = importlib.util.spec_from_file_location(f"hygiene_{path.stem}", path)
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

# ------------------------------------------------------------------ workflows

_WORKFLOW = re.compile(r"^\.github/workflows/[^/]+\.ya?ml$")


@dataclass
class Workflow:
    path: str
    text: str
    parsed: bool
    value: Any = None
    reason: str | None = None


def load_workflows(repo: Repo, skill_dir: str | None = None) -> list[Workflow]:
    """Parse every tracked workflow file with the bundled YAML-subset parser.

    Raises when a file cannot be read or the parser is missing; a file outside
    the subset is returned with `parsed` False and the parser's reason.
    """
    paths = [p for p in repo.tracked if _WORKFLOW.match(p)]
    if not paths:
        return []
    parser = load_helper("yaml_subset.py", skill_dir)
    out: list[Workflow] = []
    for path in paths:
        text = repo.read(path)
        result = parser.parse(text)
        if result.ok:
            out.append(Workflow(path, text, True, value=result.value))
        else:
            out.append(Workflow(path, text, False, reason=result.reason))
    return out


def _jobs(wf: Workflow) -> dict[str, dict[str, Any]]:
    doc = wf.value
    jobs = doc.get("jobs") if isinstance(doc, dict) else None
    if not isinstance(jobs, dict) or not all(
        isinstance(j, dict) for j in jobs.values()
    ):
        raise StructureError(f"{wf.path}: no `jobs` map of jobs")
    return jobs


def _needs(job: Mapping[str, Any]) -> list[str]:
    needs = job.get("needs")
    if isinstance(needs, str):
        return [needs]
    if isinstance(needs, list):
        return [n for n in needs if isinstance(n, str)]
    return []


def _steps_run(job: Mapping[str, Any]) -> list[str]:
    steps = job.get("steps")
    if not isinstance(steps, list):
        return []
    return [
        s["run"] for s in steps if isinstance(s, dict) and isinstance(s.get("run"), str)
    ]


_RUNNERS = {
    "pnpm", "npm", "yarn", "bun", "npx", "cargo", "go", "make", "uv", "uvx",
    "poetry", "pipenv", "mvn", "gradle", "./gradlew", "dotnet", "swift", "deno",
    "python", "python3", "node", "bundle", "rake",
}  # fmt: skip
_TEST_RUNNERS = {
    "pytest",
    "py.test",
    "vitest",
    "jest",
    "phpunit",
    "rspec",
    "bats",
    "tox",
    "nox",
}
_TEST_WORDS = {"test", "tests", "pytest", "unittest", "vitest", "jest", "--test"}


def is_test_command(command: str) -> bool:
    """Whether one shell line runs a test suite (a runner and a test word)."""
    for segment in re.split(r"&&|\|\||[;|\n]", command.replace("\\\n", " ")):
        tokens = segment.split()
        while tokens and (
            re.match(r"[A-Za-z_]\w*=", tokens[0]) or tokens[0] in ("sudo", "time")
        ):
            tokens = tokens[1:]
        if not tokens:
            continue
        first, rest = tokens[0], tokens[1:]
        if first in _TEST_RUNNERS:
            return True
        if first in _RUNNERS and any(
            t in _TEST_WORDS or t.startswith("test:") for t in rest
        ):
            return True
    return False


def _commented_test(wf: Workflow) -> int | None:
    """Line number of a commented-out test command, else None."""
    for number, line in enumerate(wf.text.splitlines(), 1):
        stripped = line.strip()
        if not stripped.startswith("#"):
            continue
        body = re.sub(r"^#+\s*(-\s*)?(run:\s*)?", "", stripped)
        if is_test_command(body):
            return number
    return None


def _not_parsed_reason(workflows: Iterable[Workflow]) -> str | None:
    bad = [f"{w.path}: {w.reason}" for w in workflows if not w.parsed]
    if not bad:
        return None
    return "not parsed: " + "; ".join(bad) + "; the model reads the file"


def workflow_parse(workflows: list[Workflow]) -> CheckResult:
    if not workflows:
        return CheckResult("workflow-parse", NOT_APPLICABLE, "no workflow files")
    reason = _not_parsed_reason(workflows)
    if reason:
        return CheckResult("workflow-parse", NOT_ASSESSED, reason)
    return CheckResult("workflow-parse", PASS)


_MERGE_TRIGGERS = frozenset({"push", "pull_request"})


def _triggers(wf: Workflow) -> set[str]:
    """Event names a parsed workflow runs on: `on:` as a string, a sequence or a
    map (the parser keeps `on` a string key)."""
    doc = wf.value
    on = doc.get("on") if isinstance(doc, dict) else None
    if isinstance(on, str):
        return {on}
    if isinstance(on, (list, dict)):
        return {e for e in on if isinstance(e, str)}
    return set()


def _local_call(uses: Any, local: set[str]) -> str | None:
    """Path of the same-repo reusable workflow a `uses:` names, if tracked."""
    if isinstance(uses, str) and uses.startswith("./"):
        path = uses[2:].split("@")[0]
        if path in local:
            return path
    return None


def _on_merge_path(workflows: list[Workflow]) -> set[str]:
    """Parsed workflow paths that run on push or pull_request, plus the local
    reusable workflows they call, transitively."""
    local = {w.path for w in workflows}
    parsed = {w.path: w for w in workflows if w.parsed}
    reached = {p for p, w in parsed.items() if _triggers(w) & _MERGE_TRIGGERS}
    todo = list(reached)
    while todo:
        for job in _jobs(parsed[todo.pop()]).values():
            called = _local_call(job.get("uses"), local)
            if called in parsed and called not in reached:
                reached.add(called)
                todo.append(called)
    return reached


def ci_tests_wired(workflows: list[Workflow], exempt: bool = False) -> CheckResult:
    check = "ci-tests-wired"
    declared = "exempt: README Exemptions declares no tests or CI"
    if not workflows:
        return CheckResult(
            check, NOT_APPLICABLE, declared if exempt else "no workflow files"
        )
    local = {w.path for w in workflows}
    live = _on_merge_path(workflows)
    reusable: list[str] = []
    off_path: list[Workflow] = []  # run tests, but not on push or pull_request
    for wf in (w for w in workflows if w.parsed):
        for job in _jobs(wf).values():
            if any(is_test_command(run) for run in _steps_run(job)):
                if wf.path in live:
                    return CheckResult(check, PASS)
                off_path.append(wf)
                continue
            uses = job.get("uses")
            if (
                wf.path in live
                and isinstance(uses, str)
                and _local_call(uses, local) is None
            ):
                reusable.append(uses)
    unparsed = _not_parsed_reason(workflows)
    if unparsed:
        return CheckResult(check, NOT_ASSESSED, unparsed, model_reads=True)
    if reusable:
        return CheckResult(
            check,
            NOT_ASSESSED,
            "Needs X: the resolved implementation of the reusable workflow "
            + ", ".join(reusable),
        )
    if exempt:
        return CheckResult(check, NOT_APPLICABLE, declared)
    path, detail = workflows[0].path, "no step runs a test command"
    if off_path:
        wf = off_path[0]
        events = ", ".join(sorted(_triggers(wf))) or "no trigger"
        path = wf.path
        detail = f"{wf.path}: runs tests only on {events}, not on push or pull_request"
    else:
        for wf in workflows:
            line = _commented_test(wf)
            if line is not None:
                path, detail = (
                    wf.path,
                    f"{wf.path}:{line}: the only test command is commented out",
                )
                break
    return CheckResult(check, FAIL, paths=[path], detail=detail)


def _covered(jobs: Mapping[str, Mapping[str, Any]], gate: str) -> set:
    """Jobs the aggregate waits on, directly or through other needs."""
    seen: set = set()
    todo = list(_needs(jobs[gate]))
    while todo:
        job = todo.pop()
        if job in seen or job not in jobs:
            continue
        seen.add(job)
        todo.extend(_needs(jobs[job]))
    return seen


_FORMAT_CHECK = re.compile(
    r"format:check|\bruff\s+format\b[^\n;|&]*--check|\bprettier\b[^\n;|&]*--check"
    r"|\bblack\b[^\n;|&]*--check|\bcargo\s+fmt\b[^\n;|&]*--check"
)


def _has_format_check(job: Mapping[str, Any]) -> bool:
    return any(_FORMAT_CHECK.search(run) for run in _steps_run(job))


def _is_named(jid: str, job: Mapping[str, Any], names: Collection[str]) -> bool:
    """The job reports one of these check names (its id, or its `name:`)."""
    name = job.get("name")
    return jid in names or (isinstance(name, str) and name in names)


def ci_gate_wiring(
    workflows: list[Workflow], gate_jobs: Iterable[str] | None = None
) -> CheckResult:
    """The aggregate gate must wait on every job that gates a merge. `needs`
    reaches only jobs in the same file, so a format check in another workflow
    file is outside the gate unless a covered job calls that file, or unless it
    is a check the ruleset requires on its own.

    `gate_jobs` is the ruleset's required checks, when the run could read them.
    A required check is an aggregate gate when it is a job with `needs` (or
    `ci-ok`); every other required check is a job the ruleset requires itself,
    so it is not a gap outside the gate. Without `gate_jobs` the ruleset is
    unread: `ci-ok` is the gate, and a separate `format` job, the branch
    policy's second check, is `not-assessed` ("Needs X: the ruleset"), never a
    pass on an assumption."""
    check = "ci-gate-wiring"
    if not workflows:
        return CheckResult(check, NOT_APPLICABLE, "no workflow files")
    explicit = gate_jobs is not None
    required = list(gate_jobs) if gate_jobs is not None else list(DEFAULT_GATE_JOBS)
    # Checks that stand on their own in a file other than the gate's. Unread
    # ruleset: only the policy's `format`.
    own_checks = set(required) if explicit else {FORMAT_JOB}

    def is_gate(jid: str, job: Mapping[str, Any]) -> bool:
        return jid in required and (jid in DEFAULT_GATE_JOBS or bool(_needs(job)))

    local = {w.path for w in workflows}
    parsed = [w for w in workflows if w.parsed]
    failed: list[tuple[str, str]] = []  # (evidence path, detail)
    gate_files: set[str] = set()
    gates: set[str] = set()
    called: set[str] = set()  # files a covered job calls: inside the gate
    for wf in parsed:
        jobs = _jobs(wf)
        for gate in (g for g, job in jobs.items() if is_gate(g, job)):
            gates.add(gate)
            gate_files.add(wf.path)
            covered = _covered(jobs, gate)
            for jid in covered:
                target = _local_call(jobs[jid].get("uses"), local)
                if target:
                    called.add(target)
            missing = sorted(
                jid
                for jid, job in jobs.items()
                if jid != gate
                and jid not in covered
                and gate not in _covered(jobs, jid)  # runs after the gate (deploy)
                # Same file: a required check of its own is no gap. Unread
                # ruleset, nothing is assumed: adding the job to `needs` works.
                and not (
                    explicit and not is_gate(jid, job) and _is_named(jid, job, required)
                )
                and (_steps_run(job) or isinstance(job.get("uses"), str))
            )
            if missing:
                failed.append(
                    (
                        wf.path,
                        f"{wf.path}: jobs outside the gate's needs: {', '.join(missing)}",
                    )
                )
    separate: list[str] = []  # separate `format` jobs the ruleset was not read for
    if gate_files:
        for wf in parsed:
            if wf.path in gate_files or wf.path in called:
                continue
            checking = {
                jid: job for jid, job in _jobs(wf).items() if _has_format_check(job)
            }
            own = [
                jid for jid, job in checking.items() if _is_named(jid, job, own_checks)
            ]
            outside = sorted(set(checking) - set(own))
            if not explicit:
                separate += [f"{wf.path}:{jid}" for jid in own]
            if outside:
                where = ", ".join(sorted(gate_files))
                if explicit:
                    why = (
                        f"the job is not among the required checks "
                        f"({', '.join(required)}) and `needs` cannot reach across files"
                    )
                else:
                    why = (
                        "`needs` cannot reach across files and the job is not "
                        f"named `{FORMAT_JOB}`, the policy's second required check"
                    )
                detail = (
                    f"{wf.path}: format check in job {', '.join(outside)} is in a "
                    f"different file from the gate ({where}); {why}"
                )
                failed.append((wf.path, detail))
    if failed:
        return CheckResult(
            check,
            FAIL,
            paths=sorted({p for p, _ in failed}),
            detail="; ".join(d for _, d in failed),
            severity=GATE_WIRING_SEVERITY,
        )
    unparsed = _not_parsed_reason(workflows)
    if unparsed:
        return CheckResult(check, NOT_ASSESSED, unparsed, model_reads=True)
    if not gate_files:
        return CheckResult(check, NOT_APPLICABLE, "no aggregate gate job")
    if separate:
        return CheckResult(
            check,
            NOT_ASSESSED,
            "Needs X: the ruleset",
            detail=(
                f"the shape is the policy's two checks, {', '.join(sorted(gates))} "
                f"and `{FORMAT_JOB}` in its own job ({', '.join(separate)}), but "
                "whether the ruleset requires `format` was not read; pass the "
                "ruleset's required checks with --gate-job"
            ),
        )
    return CheckResult(check, PASS)


# ------------------------------------------------------------------- lockfile

_NODE_LOCKS = (
    "pnpm-lock.yaml",
    "package-lock.json",
    "yarn.lock",
    "bun.lock",
    "bun.lockb",
    "npm-shrinkwrap.json",
)
_PY_LOCKS = ("uv.lock", "poetry.lock", "pdm.lock", "Pipfile.lock")
_LOCKS = {
    "package.json": _NODE_LOCKS,
    "pyproject.toml": _PY_LOCKS,
    "requirements.txt": _PY_LOCKS,
    "Cargo.toml": ("Cargo.lock",),
    "go.mod": ("go.sum",),
}
_VENDORED = ("node_modules/", "vendor/", ".venv/", "venv/")


def _dir(path: str) -> str:
    return path.rpartition("/")[0]


def _array_after(text: str, start: int) -> str:
    """Text of the TOML array whose `[` is at text[start], quotes respected."""
    depth, quote, i = 0, "", start
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == quote:
                quote = ""
        elif ch in "\"'":
            quote = ch
        elif ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                return text[start + 1 : i]
        i += 1
    raise ValueError("unterminated array in pyproject.toml")


def _toml_section(text: str, name: str) -> str | None:
    match = re.search(rf"(?m)^\[{re.escape(name)}\][ \t]*(?:#.*)?$", text)
    if not match:
        return None
    rest = text[match.end() :]
    nxt = re.search(r"(?m)^\[", rest)
    return rest[: nxt.start()] if nxt else rest


def _strip_toml_comments(text: str) -> str:
    return "\n".join(re.sub(r"^\s*#.*$", "", line) for line in text.splitlines())


def _requirement_lines(text: str) -> list[str]:
    lines = [ln.split(" #")[0].strip() for ln in text.splitlines()]
    return [ln for ln in lines if ln and not ln.startswith(("#", "-"))]


def _needs_lock(repo: Repo, manifest: str) -> tuple[bool, str]:
    """(a lockfile is expected, why not when it is not) for one manifest."""
    name = manifest.rpartition("/")[2]
    text = repo.read(manifest)
    if name == "package.json":
        doc = json.loads(text)
        keys = (
            "dependencies",
            "devDependencies",
            "peerDependencies",
            "optionalDependencies",
        )
        has = isinstance(doc, dict) and any(doc.get(k) for k in keys)
        return has, "no dependencies"
    if name == "pyproject.toml":
        body = _strip_toml_comments(text)
        for match in re.finditer(r"(?m)^\s*dependencies\s*=\s*\[", body):
            if re.search(r"[\"']", _array_after(body, match.end() - 1)):
                return True, ""
        for section in ("dependency-groups", "project.optional-dependencies"):
            part = _toml_section(body, section)
            if part and re.search(r"[\"']", part):
                return True, ""
        poetry = _toml_section(body, "tool.poetry.dependencies")
        if poetry and any(
            k.strip().split("=")[0].strip() not in ("", "python")
            for k in poetry.splitlines()
            if "=" in k
        ):
            return True, ""
        return False, "no dependencies"
    if name == "requirements.txt":
        lines = _requirement_lines(text)
        if not lines:
            return False, "no dependencies"
        pinned = all("==" in ln or " @ " in ln or "--hash" in ln for ln in lines)
        return (not pinned), "every requirement is pinned"
    if name == "Cargo.toml":
        body = _strip_toml_comments(text)
        for section in ("dependencies", "dev-dependencies", "build-dependencies"):
            part = _toml_section(body, section)
            if part and part.strip():
                return True, ""
        binary = repo.has(
            _dir(manifest) + "/src/main.rs" if _dir(manifest) else "src/main.rs"
        )
        return (binary or "[[bin]]" in body), "a library with no dependencies"
    if name == "go.mod":
        return bool(re.search(r"(?m)^\s*require\b", text)), "no dependencies"
    return False, "not a manifest"


def _gitignored(repo: Repo, names: Iterable[str]) -> str | None:
    if not repo.has(".gitignore"):
        return None
    lines = {ln.strip() for ln in repo.read(".gitignore").splitlines()}
    for name in names:
        if lines & {name, "/" + name, "**/" + name}:
            return name
    return None


def lockfile(repo: Repo, exempt: bool = False) -> CheckResult:
    check = "lockfile"
    manifests = [
        p
        for p in repo.tracked
        if p.rpartition("/")[2] in _LOCKS
        and not any(v in "/" + p for v in ("/" + x for x in _VENDORED))
    ]
    if not manifests:
        return CheckResult(check, NOT_APPLICABLE, "no manifest")
    paths: list[str] = []
    details: list[str] = []
    needing = 0
    for manifest in manifests:
        needed = _needs_lock(repo, manifest)[0]
        if not needed:
            continue
        needing += 1
        candidates = _LOCKS[manifest.rpartition("/")[2]]
        directory = _dir(manifest)
        found = False
        while True:
            if any(
                repo.has(f"{directory}/{c}" if directory else c) for c in candidates
            ):
                found = True
                break
            if not directory:
                break
            directory = _dir(directory)
        if found:
            continue
        ignored = _gitignored(repo, candidates)
        paths.append(".gitignore" if ignored else manifest)
        details.append(
            f"{manifest}: no committed lockfile"
            + (f" ({ignored} is in .gitignore)" if ignored else "")
        )
    if not needing:
        return CheckResult(check, NOT_APPLICABLE, "no dependencies")
    if paths:
        if exempt:
            return CheckResult(
                check, NOT_APPLICABLE, "exempt: README Exemptions declares no lockfile"
            )
        return CheckResult(
            check, FAIL, paths=sorted(set(paths)), detail="; ".join(details)
        )
    return CheckResult(check, PASS)


# ------------------------------------------------------------- duplicate-file

_BACKUP_SUFFIX = re.compile(r"^(?P<live>.+?)(?:\.orig|\.bak|\.old|~)$")
_BACKUP_STEM = re.compile(
    r"^(?P<stem>.+?)(?:\.orig|\.bak|\.old|[_-]old| copy(?: \d+)?)(?P<ext>\.[^.]+)$"
)
_BACKUP_NOEXT = re.compile(r"^(?P<live>[^.]+?) copy(?: \d+)?$")
_DUP_VENDORED = _VENDORED + ("third_party/", "third-party/", "vendored/")
_GENERATED_DIRS = ("dist/", "build/", "out/", "generated/", "__generated__/")
_GENERATED_NAMES = re.compile(
    r"(\.min\.(js|css)|\.map|_pb2\.pyi?|\.pb\.go|\.generated\.[^.]+|\.g\.dart)$"
)
_LICENCE = re.compile(r"^(LICEN[CS]E|COPYING|NOTICE)([.-].*)?$", re.IGNORECASE)
_LOCKFILES = frozenset(_NODE_LOCKS + _PY_LOCKS + ("Cargo.lock", "go.sum"))
# A copy shorter than this many non-blank lines is boilerplate (an empty
# __init__.py, a .nvmrc), not a maintained duplicate.
DUP_MIN_LINES = 3


def live_twins(path: str) -> list[str]:
    """Paths a backup-style name is a copy of, in the same folder: tool.orig.py
    -> tool.py, alu_old.v -> alu.v, x.bak -> x, 'a copy 2.md' -> a.md, x~ -> x."""
    folder, _, name = path.rpartition("/")
    names = []
    for pattern in (_BACKUP_SUFFIX, _BACKUP_NOEXT):
        m = pattern.match(name)
        if m:
            names.append(m["live"])
    m = _BACKUP_STEM.match(name)
    if m:
        names.append(m["stem"] + m["ext"])
    return [f"{folder}/{n}" if folder else n for n in names if n and n != name]


def _gitattribute_patterns(repo: Repo) -> list[str]:
    """Patterns `.gitattributes` marks linguist-generated or linguist-vendored."""
    if not repo.has(".gitattributes"):
        return []
    out = []
    for line in repo.read(".gitattributes").splitlines():
        parts = line.split()
        if not parts or parts[0].startswith("#"):
            continue
        for attr in parts[1:]:
            name, _, value = attr.partition("=")
            if name in ("linguist-generated", "linguist-vendored") and value in (
                "",
                "true",
            ):
                out.append(parts[0])
    return out


def _gitattr_matches(pattern: str, path: str) -> bool:
    """A `.gitattributes` pattern against a path, close to git's rules: with no
    slash it matches the file name at any depth; otherwise the whole path, `**/`
    matching zero or more folders. (`*` crossing a slash is looser than git.)"""
    if "/" not in pattern:
        return fnmatch.fnmatchcase(path.rpartition("/")[2], pattern)
    pattern = pattern.lstrip("/")
    return fnmatch.fnmatchcase(path, pattern.replace("**", "*")) or (
        "**/" in pattern and fnmatch.fnmatchcase(path, pattern.replace("**/", ""))
    )


def _excluded(path: str, marked: list[str]) -> bool:
    """Generated, vendored, a lockfile or a licence: copies on purpose."""
    name = path.rpartition("/")[2]
    slashed = "/" + path
    return (
        any("/" + d in slashed for d in _DUP_VENDORED + _GENERATED_DIRS)
        or bool(_GENERATED_NAMES.search(name))
        or name in _LOCKFILES
        or bool(_LICENCE.match(name))
        or any(_gitattr_matches(p, path) for p in marked)
    )


def _normalised(text: str) -> str:
    """Text with line endings, trailing whitespace and blank lines ignored."""
    lines = (ln.rstrip() for ln in text.replace("\r\n", "\n").split("\n"))
    return "\n".join(ln for ln in lines if ln)


def duplicate_file(repo: Repo) -> CheckResult:
    """Tracked copies: a backup-style name beside its live file, or files whose
    text is the same once line endings, trailing whitespace and blank lines are
    ignored. Generated, vendored, lockfile and licence paths, symlinks,
    submodules, binary files and copies under DUP_MIN_LINES lines are out."""
    check = "duplicate-file"
    if not repo.tracked:
        return CheckResult(check, NOT_APPLICABLE, "no tracked files")
    marked = _gitattribute_patterns(repo)
    candidates = [
        p for p in repo.tracked if p not in repo.special and not _excluded(p, marked)
    ]
    live = set(candidates)
    copies: dict[str, str] = {}
    lone: list[str] = []
    for path in candidates:
        twins = live_twins(path)
        present = [t for t in twins if t in live]
        if present:
            copies[path] = f"{path}: backup-style name beside {present[0]}"
        elif twins:
            lone.append(path)
    groups: dict[str, list[str]] = {}
    for path in candidates:
        try:
            text = repo.read(path)
        except UnicodeDecodeError:
            continue  # binary: only its name is checked
        body = _normalised(text)
        if body.count("\n") + 1 < DUP_MIN_LINES or not body:
            continue
        groups.setdefault(body, []).append(path)
    for paths in groups.values():
        first = next((p for p in paths if p not in copies), paths[0])
        for path in paths:
            if path == first:
                continue
            if path in copies:
                copies[path] += " (same content)"
            else:
                copies[path] = f"{path}: same content as {first}"
    notes = []
    if lone:
        notes.append(
            "backup-style names with no live twin, not duplicates: " + ", ".join(lone)
        )
    if copies:
        detail = "; ".join(copies[p] for p in sorted(copies))
        return CheckResult(
            check,
            FAIL,
            paths=sorted(copies),
            detail="; ".join([detail, *notes]),
        )
    return CheckResult(check, PASS, detail="; ".join(notes) or None)


# ----------------------------------------------------------------- exemptions

_EXEMPTION_WORDS = {
    "ci-tests-wired": re.compile(r"\bno (?:tests?|ci)\b", re.IGNORECASE),
    "lockfile": re.compile(r"\bno lock ?files?\b", re.IGNORECASE),
}


def declared_exemptions(repo: Repo) -> frozenset:
    """Check ids the README's Exemptions section says are absent on purpose."""
    if not repo.has("README.md"):
        return frozenset()
    lines = repo.read("README.md").splitlines()
    section: list[str] = []
    inside = False
    for line in lines:
        heading = re.match(r"^#{1,6}\s*(.*?)\s*#*\s*$", line)
        if heading:
            inside = heading.group(1).lower() in ("exemptions", "exemption")
            continue
        if inside:
            section.append(line)
    text = "\n".join(section)
    return frozenset(
        c for c, pattern in _EXEMPTION_WORDS.items() if pattern.search(text)
    )


# ------------------------------------------------------------------ gate rows

_GATE_HEADING = re.compile(
    r"^#{1,6}\s*(?:gates?|checks?|verify|verification)\b", re.IGNORECASE
)


def documented_gates(repo: Repo) -> dict[str, list[str]]:
    """Agent file path -> the commands its gates section lists (first code span
    of each bullet). Files with no such section are left out."""
    out: dict[str, list[str]] = {}
    for path in AGENT_FILES:
        if not repo.has(path):
            continue
        inside, commands = False, []
        for line in repo.read(path).splitlines():
            if re.match(r"^#{1,6}\s", line):
                inside = bool(_GATE_HEADING.match(line))
            elif inside and re.match(r"^\s*[-*]\s", line):
                span = re.search(r"`([^`]+)`", line)
                if span:
                    commands.append(" ".join(span.group(1).split()))
        if commands:
            out[path] = commands
    return out


def gate_rows(repo: Repo, gate_table: Mapping[str, str] | None = None) -> CheckResult:
    """Standalone (no table): not assessed. Composed: judged from test-audit's
    gate table, a mapping of gate command to check status."""
    check = "gate-rows"
    documented = documented_gates(repo)
    if not documented:
        return CheckResult(check, NOT_APPLICABLE, "no agent file documents a gate")
    if gate_table is None:
        return CheckResult(check, NOT_ASSESSED, GATE_REASON)
    table = {" ".join(c.split()): s for c, s in gate_table.items()}
    failed: list[str] = []
    errored: list[str] = []
    unknown: list[str] = []
    for path, commands in documented.items():
        for command in commands:
            status = table.get(command)
            if status is not None:
                try:
                    _status.validate_check_status(status)
                except ValueError as err:
                    raise ValueError(f"{err} for gate {command!r}") from None
            if status == FAIL:
                failed.append(path)
            elif status == ERROR:
                errored.append(command)
            elif status not in (PASS, NOT_APPLICABLE):
                unknown.append(command)
    if errored:
        return CheckResult(
            check, ERROR, "gate run failed: " + ", ".join(errored), partial=True
        )
    if failed:
        return CheckResult(check, FAIL, paths=sorted(set(failed)))
    if unknown:
        return CheckResult(check, NOT_ASSESSED, f"{GATE_REASON}: " + ", ".join(unknown))
    return CheckResult(check, PASS)


# -------------------------------------------------------------- fleet section

_CHECKLIST_COLUMNS = ("id", "requirement", "applies to", "check", "source")


def parse_checklist(text: str) -> list[dict[str, str]]:
    """Rows of the fleet checklist, found by header name. Raises
    ChecklistUnreadable when no table has the required columns."""
    header: list[str] | None = None
    rows: list[dict[str, str]] = []
    for line in text.splitlines():
        if not line.lstrip().startswith("|"):
            if rows:
                break
            header = None
            continue
        cells = [c.strip() for c in re.split(r"(?<!\\)\|", line.strip().strip("|"))]
        if header is None:
            names = [c.lower() for c in cells]
            header = names if all(c in names for c in _CHECKLIST_COLUMNS) else None
            continue
        if all(re.fullmatch(r":?-{2,}:?", c) for c in cells if c):
            continue
        rows.append(dict(zip(header, cells)))
    if header is None or not rows:
        raise ChecklistUnreadable(
            "no table with the columns " + ", ".join(_CHECKLIST_COLUMNS)
        )
    return rows


@dataclass
class FleetInput:
    """What the model hands the fleet section.

    `ownership` is the ownership test's result: "pass", "fail" or "no-remote"
    (None: not run). `checklist` is the text read fresh from the checklist
    repo, `commit` the commit it was read at, `read_error` why it could not be
    read. `row_results` maps each row id to its status once the model has run
    the rows.
    """

    ownership: str | None = None
    checklist: str | None = None
    commit: str | None = None
    read_error: str | None = None
    row_results: Mapping[str, str] | None = None


def fleet_standards(fleet: FleetInput) -> CheckResult:
    check = "fleet-standards"
    if fleet.ownership == "no-remote":
        return CheckResult(check, NOT_ASSESSED, NO_REMOTE_REASON)
    if fleet.ownership == "fail":
        return CheckResult(check, NOT_APPLICABLE, "not a fleet repo")
    if fleet.ownership is None:
        return CheckResult(
            check, NOT_ASSESSED, "Needs X: the ownership test result", partial=True
        )
    if fleet.ownership != "pass":
        raise ValueError(f"unknown ownership result {fleet.ownership!r}")

    def unreadable(why: str) -> CheckResult:
        return CheckResult(
            check, NOT_ASSESSED, f"checklist unreadable: {why}", partial=True
        )

    if fleet.checklist is None:
        return unreadable(fleet.read_error or "not read")
    if not fleet.commit:
        return unreadable("its commit was not recorded")
    try:
        rows = parse_checklist(fleet.checklist)
    except ChecklistUnreadable as err:
        return unreadable(str(err))
    if fleet.row_results is None:
        return CheckResult(check, NOT_ASSESSED, "rows not run", partial=True)
    results = dict(fleet.row_results)
    ids = [r.get("id", "") for r in rows]
    for status in results.values():
        _status.validate_check_status(status)
    errored = [i for i in ids if results.get(i) == ERROR]
    failed = [i for i in ids if results.get(i) == FAIL]
    open_rows = [
        i for i in ids if results.get(i) not in (PASS, FAIL, ERROR, NOT_APPLICABLE)
    ]
    if errored:
        return CheckResult(
            check, ERROR, "rows failed to run: " + ", ".join(errored), partial=True
        )
    if failed:
        return CheckResult(
            check, FAIL, paths=failed, detail=f"checklist {fleet.commit}"
        )
    if open_rows:
        return CheckResult(
            check,
            NOT_ASSESSED,
            "rows not checked: " + ", ".join(open_rows),
            partial=True,
        )
    return CheckResult(check, PASS)


# ------------------------------------------------------------------------ run


def run_state(results: Iterable[CheckResult]) -> str:
    """`failed` when every check errored, `partial` when any could not finish,
    else `complete`. A check left to the model (not parsed) or to test-audit
    (gate rows alone) does not make a run partial."""
    items = list(results)
    if items and all(r.status == ERROR for r in items):
        return "failed"
    if any(r.partial or r.status == ERROR for r in items):
        return "partial"
    return "complete"


def run(
    repo: Repo,
    *,
    gate_table: Mapping[str, str] | None = None,
    fleet: FleetInput | None = None,
    exemptions: Iterable[str] = (),
    gate_jobs: Iterable[str] | None = None,
    skill_dir: str | None = None,
) -> list[CheckResult]:
    """Every deterministic check, in CHECK_IDS order. Standalone passes no
    `gate_table`; composed passes test-audit's. Everything else is the same."""
    exempt = set(exemptions)
    with contextlib.suppress(Exception):  # an unreadable README exempts nothing
        exempt |= declared_exemptions(repo)
    workflows: list[Workflow] | None = None
    load_error: BaseException | None = None
    try:
        workflows = load_workflows(repo, skill_dir)
    except Exception as err:  # noqa: BLE001
        load_error = err

    def with_workflows(
        check_id: str, fn: Callable[[list[Workflow]], CheckResult]
    ) -> CheckResult:
        def go() -> CheckResult:
            if workflows is None:
                assert load_error is not None
                raise load_error
            return fn(workflows)

        return _guard(check_id, go)

    if fleet is None:
        fleet = FleetInput(ownership=None if repo.has_remote else "no-remote")
    gates = list(gate_jobs) if gate_jobs is not None else None
    return [
        with_workflows(
            "ci-tests-wired", lambda w: ci_tests_wired(w, "ci-tests-wired" in exempt)
        ),
        with_workflows("ci-gate-wiring", lambda w: ci_gate_wiring(w, gates)),
        with_workflows("workflow-parse", workflow_parse),
        _guard("lockfile", lambda: lockfile(repo, "lockfile" in exempt)),
        _guard("duplicate-file", lambda: duplicate_file(repo)),
        _guard("gate-rows", lambda: gate_rows(repo, gate_table)),
        _guard("fleet-standards", lambda: fleet_standards(fleet)),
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


def area_coverage(
    results: Iterable[CheckResult], judged: Any = None
) -> list[dict[str, Any]]:
    """Per area, the planned and skipped methods of its rows (`status.method_coverage`)
    and, when more than half were skipped, the Not-assessed reason to give the area."""
    rows = [*judged_rows(judged), *results]
    out = []
    for area in AREAS:
        planned, skipped = _status.method_coverage(
            (r.check_id, r.status, r.reason)
            for r in rows
            if AREA_OF[r.check_id] == area
        )
        most = _status.mostly_skipped(len(planned), len(skipped))
        out.append(
            {
                "area": area,
                "planned_methods": planned,
                "skipped_methods": skipped,
                "mostly_skipped": most,
                "not_assessed_reason": _status.skipped_reason(planned, skipped)
                if most
                else None,
            }
        )
    return out


def report(results: list[CheckResult], judged: Any = None) -> dict[str, Any]:
    return {
        "run_state": run_state(results),
        "keys": finding_keys(results),
        "checks": [r.as_dict() for r in results],
        "coverage": area_coverage(results, judged),
    }


def _load_json(path: str) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("repo")
    parser.add_argument(
        "--gate-table", help="JSON file: gate command -> check status (composed run)"
    )
    parser.add_argument("--fleet", help="JSON file with FleetInput fields")
    parser.add_argument(
        "--exempt", default="", help="comma-separated check ids the README exempts"
    )
    parser.add_argument(
        "--gate-job",
        action="append",
        help=(
            "check name the default-branch ruleset requires (repeatable). "
            "Omit when the ruleset was not read: ci-ok and a job named "
            "format are assumed"
        ),
    )
    parser.add_argument(
        "--judged",
        help="JSON file: the model-judged checks' check_id, status, reason",
    )
    args = parser.parse_args(argv)
    exempt = [c for c in args.exempt.split(",") if c]
    try:
        repo = Repo.from_git(Path(args.repo))
    except Exception as err:  # noqa: BLE001
        results = [_error(c, err) for c in CHECK_IDS]
        print(json.dumps(report(results), indent=2))
        return 0
    try:
        table = _load_json(args.gate_table) if args.gate_table else None
        fleet = FleetInput(**_load_json(args.fleet)) if args.fleet else None
        judged = _load_json(args.judged) if args.judged else None
        judged_rows(judged)
    except Exception as err:  # noqa: BLE001  unreadable input is an error, not a pass
        results = [_error(c, err) for c in CHECK_IDS]
        print(json.dumps(report(results), indent=2))
        return 0
    print(
        json.dumps(
            report(
                run(
                    repo,
                    gate_table=table,
                    fleet=fleet,
                    exemptions=exempt,
                    gate_jobs=args.gate_job or None,
                ),
                judged,
            ),
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
