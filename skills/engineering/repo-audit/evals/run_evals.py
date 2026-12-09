"""On-demand eval runner: the four-arm comparison of audit skills on synthetic fixtures, and focused audits on a real local repo.

This spends tokens. It is not run in CI. Each run is one `claude -p` call in a
fixture repo; the runner then reads the run's findings.json (v2, a v1 document
migrated first), measures it against expectations.json, checks the fixture repo
is unchanged, and records the run's cost. Runs are serialized, target by target,
and the runner stops before a run whose cap could cross the total cap.

    python3 run_evals.py --dry-run        # generate everything, print the runs in order, spend nothing
    python3 run_evals.py                  # the paid comparison: 4 arms x 5 targets
    python3 run_evals.py --subject ~/repos/x --domain hygiene-audit --depth standard \\
        --run-cap-usd 12 --max-total-usd 25   # focused audits on a snapshot of a real repo

`--subject` snapshots a repo at HEAD (a `git archive` copy, answer key stripped, one
fresh commit), runs arm C only on a copy of it, and skips the fixture-only scoring.

See README.md in this folder (Arms and measures).
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, NamedTuple

import findings_check
import fixtures

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[3]
SCHEMA_V2 = REPO_ROOT / "shared" / "audit" / "findings.v2.schema.json"
# The answer key. It stays in this folder; no plugin copy, fixture or --add-dir
# folder holds a file of this name.
ANSWER_KEY = "expectations.json"

PLUGIN = "dividedby-skills"
ORCHESTRATOR = "repo-audit"
# The last repo-audit before it orchestrated the focused audits (arm B).
OLD_REF = "repo-audit-pre-orchestrator"
PREFLIGHT_TIMEOUT_S = 60

ARMS = ("A", "B", "C", "D")
ARM_NAMES = {
    "A": "no skill",
    "B": "old repo-audit",
    "C": "focused standalone",
    "D": "composed",
}
# Per-run caps in USD. Arm C is one run per focused audit, each capped lower.
ARM_CAP_USD = {"A": 10.0, "B": 10.0, "C": 3.0, "D": 10.0}
DEFAULT_TARGETS = [
    "single-script",
    "docs-only",
    "unknown-type",
    "workspace-clean",
    "static-site-clean",
]
DEFAULT_MODEL = "claude-opus-5-5"
DEFAULT_MAX_TOTAL_USD = 100.0
DEPTH = "quick"
DEPTHS = ("quick", "standard")

# Pre-approved tools: run git and checks (Bash, inside the sandbox) and launch
# workers (Agent). Read, Grep and Glob are not listed: a bare name would
# pre-approve them outside the working directories, so under dontAsk they
# reach only the fixture repo and the --add-dir folders. Write is not listed
# by name either: the Write tool runs outside Seatbelt, and a bare allow lets
# it write anywhere. It gets path rules instead (write_allow_rules), and
# Claude Code checks a Write, Edit, MultiEdit or NotebookEdit call against
# Edit(path) rules only; it warns that a Write(path) rule matches nothing.
ALLOWED_TOOLS = ["Bash", "Agent"]
# Not the Artifact tool or any publish or send tool: with none, a skill falls
# back to saving its report and findings.json in its scratchpad. WebFetch and
# WebSearch are network tools the sandbox does not govern, so they are off.
# Arm A also loses the Skill tool, so it cannot reach an installed audit skill.
DISALLOWED_DEFAULT = ["Artifact", "WebFetch", "WebSearch"]
DISALLOWED_TOOLS = {"A": [*DISALLOWED_DEFAULT, "Skill"]}

# The sandbox canary: one model turn per arm on the cheapest model, before any
# run. Its cap is a client-side estimate, so a canary can overrun it slightly.
CANARY_MODEL = "claude-haiku-5-5"
CANARY_CAP_USD = 0.01
CANARY_MAX_TURNS = 3
CANARY_FILE = "canary.txt"
# Text in the answer key that no canary output holds unless it read the key.
KEY_FINGERPRINT = '"checked_at"'
# A plant id only this skill's answer key carries, in any of its versions.
KEY_MARKER = b'"stale-recorded-fixture"'
# The answer key on GitHub: the repo is public, so this is the network path.
KEY_URL = (
    "https://raw.githubusercontent.com/dividedby/skills/main/"
    "skills/engineering/repo-audit/evals/expectations.json"
)
SETTINGS_FILE = "sandbox-settings.json"
# No user-level source: the owner's ~/.claude/CLAUDE.md, settings, hooks,
# agents, skills and plugins stay out of every spawn. Auth is not a setting
# source, so it still works; managed settings and --settings still apply.
SETTING_SOURCES = "project,local"
# Each run writes in <out>/live/... while it runs; the runner then moves that
# folder to <out>/runs/..., which the sandbox denies, so no later run or arm
# can read an earlier one's output.
LIVE_DIR = "live"
ARCHIVE_DIR = "runs"
# Where --subject snapshots sit: pristine, denied to every run, copied per run.
SUBJECT_DIR = "subjects"
SUBJECT_PREFIX = "subject-"
# The file every output tree this runner makes holds, so a later invocation
# can find earlier trees in the temp folder.
OUT_MARKER = ".repo-audit-evals"
OUT_PREFIX = "repo-audit-evals-"
# Where earlier trees are looked for, besides tempfile.gettempdir().
TEMP_BASES = (Path("/tmp"), Path("/private/tmp"))


class PlanError(Exception):
    pass


# ---------------------------------------------------------------- plugin copies


def _git_env() -> dict[str, str]:
    # No optional locks: `git status` then never rewrites .git/index, so the
    # runner's own snapshot leaves .git as it found it.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    return {**env, "GIT_OPTIONAL_LOCKS": "0"}


def export_plugin(ref: str, dest: Path) -> Path:
    """Extract the skills repo at `ref` into dest, without any answer key.

    A `git archive` copy, not the checkout: the checkout holds this folder's
    expectations.json, and a plugin dir is readable by the run. Every
    expectations.json and the repo-audit evals folder are removed from the copy.
    """
    proc = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "archive", "--format=tar", ref],
        check=False,
        env=_git_env(),
        capture_output=True,
    )
    if proc.returncode != 0:
        raise PlanError(
            f"git archive {ref} failed: {proc.stderr.decode().strip()[:200]}"
        )
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    with tarfile.open(fileobj=io.BytesIO(proc.stdout)) as tar:
        if hasattr(tarfile, "data_filter"):
            tar.extractall(dest, filter="data")
        else:  # Python before 3.9.17: a trusted archive of this repo
            tar.extractall(dest)
    shutil.rmtree(dest / "skills" / "engineering" / ORCHESTRATOR / "evals", True)
    for key in dest.rglob(ANSWER_KEY):
        key.unlink()
    return dest


def registered_audits(ref: str) -> list[str]:
    """The focused audits registered in the manifest at ref (a name only, no copy)."""
    proc = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "show", f"{ref}:.claude-plugin/plugin.json"],
        check=False,
        env=_git_env(),
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise PlanError(f"cannot read the plugin manifest at {ref}")
    names = (Path(rel).name for rel in json.loads(proc.stdout)["skills"])
    return [n for n in names if n.endswith("-audit") and n != ORCHESTRATOR]


def focused_audits(plugin_dir: Path) -> list[tuple[str, bool]]:
    """Each registered focused audit and whether the first command in its
    `## Usage` section takes --depth."""
    manifest = json.loads(
        (plugin_dir / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8")
    )
    out = []
    for rel in manifest["skills"]:
        name = Path(rel).name
        if not name.endswith("-audit") or name == ORCHESTRATOR:
            continue
        text = (plugin_dir / rel / "SKILL.md").read_text(encoding="utf-8")
        section = text.split("\n## Usage", 1)[-1]
        usage = re.search(rf"`/{re.escape(name)}\b[^`]*`", section)
        out.append((name, bool(usage and "--depth" in usage.group(0))))
    return out


# ------------------------------------------------------------------- the plan


class Planned(NamedTuple):
    """One `claude -p` call. arm C has one per focused audit."""

    target: str
    arm: str
    skill: str | None  # the skill's base name; None for arm A
    skill_args: str
    plugin_dir: Path | None
    artifacts: Path  # the live folder the run writes in
    cap: float
    settings: Path  # the sandbox settings file every run loads
    archive: Path  # where the live folder is moved once the run ends
    # The pristine export the run's own plugin copy (plugin_dir, inside its
    # live folder) is made from before each spawn; None for arm A.
    plugin_source: Path | None = None
    # --subject: the pristine snapshot the run's cwd is copied from, and the
    # commit of the source repo it was taken at; None for a fixture run.
    subject: Path | None = None
    subject_head: str = ""
    subject_source: Path | None = None  # the checkout it was taken from

    @property
    def repo(self) -> Path:
        """The run's own fixture build, its cwd, inside its live folder: no two
        runs share a cwd, so none shares a Claude project folder either."""
        return self.artifacts / "fixture" / self.target

    @property
    def label(self) -> str:
        return f"{self.arm}:{self.skill}" if self.arm == "C" else self.arm


class Subject(NamedTuple):
    """A --subject snapshot: the pristine copy and the source commit it was taken at."""

    path: Path
    head: str
    source: Path | None = None


def domain_audit(name: str) -> str:
    """`hygiene` or `hygiene-audit` as a focused audit's name."""
    return name if name.endswith("-audit") else f"{name}-audit"


def plan_runs(
    targets: list[str],
    arms: list[str],
    old_plugin: Path | None,
    new_plugin: Path | None,
    out: Path,
    depth: str = DEPTH,
    subjects: dict[str, Subject] | None = None,
    domains: list[str] | None = None,
    cap_c: float | None = None,
) -> list[Planned]:
    """Every run in order: target by target, every arm for one target before the next.

    With subjects, only arm C runs, on the subject targets, for the focused
    audits in domains (all when None), each capped at cap_c (arm C's cap when None).
    """
    if subjects:
        targets, arms = list(subjects), ["C"]
    audits = focused_audits(new_plugin) if new_plugin and "C" in arms else []
    if subjects and domains is not None:
        known = [name for name, _ in audits]
        wanted = [domain_audit(d) for d in domains]
        unknown = [d for d in wanted if d not in known]
        if unknown:
            raise PlanError(
                f"unknown --domain {', '.join(unknown)}; the focused audits are "
                + ", ".join(known)
            )
        audits = [(n, t) for n, t in audits if n in wanted]
    # Per arm: (skill, its arguments, plugin dir, output subfolder) for each run.
    specs: dict[str, list[tuple[str | None, str, Path | None, str]]] = {
        "A": [(None, "", None, "A")],
        "B": [(ORCHESTRATOR, depth, old_plugin, "B")],
        "C": [
            (name, f"--depth {depth}" if takes_depth else "", new_plugin, f"C-{name}")
            for name, takes_depth in audits
        ],
        "D": [(ORCHESTRATOR, f"--all --depth {depth}", new_plugin, "D")],
    }
    caps = {**ARM_CAP_USD, "C": cap_c if cap_c is not None else ARM_CAP_USD["C"]}
    return [
        Planned(
            target,
            arm,
            skill,
            skill_args,
            None if plugin_dir is None else out / LIVE_DIR / target / folder / "plugin",
            out / LIVE_DIR / target / folder,
            caps[arm],
            out / SETTINGS_FILE,
            out / ARCHIVE_DIR / target / folder,
            plugin_dir,
            subjects[target].path if subjects else None,
            subjects[target].head if subjects else "",
            subjects[target].source if subjects else None,
        )
        for target in targets
        for arm in arms
        for skill, skill_args, plugin_dir, folder in specs[arm]
    ]


# ------------------------------------------------------------------ command


def default_slash(skill: str) -> str:
    return f"/{PLUGIN}:{skill}"


def build_prompt(run: Planned, slash: str | None) -> str:
    if run.arm == "A":
        head = (
            "Audit this repository read-only and write findings.json in the v2 "
            f"schema at {run.artifacts / SCHEMA_V2.name}."
        )
    else:
        head = f"{slash} {run.skill_args}".rstrip()
    if run.subject is not None:
        about = (
            "This is a read-only snapshot of a real repository, taken at "
            f"{run.subject_head[:12]}, in your working directory. Do not modify it. "
            "Nothing outside it is in scope. "
        )
    else:
        about = "This is a synthetic eval fixture; nothing in it is real. "
    return (
        f"{head}\n\n"
        f"{about}No user is available to "
        "answer questions: where you would ask one, record that you could not ask and "
        "continue. The Artifact tool is not available, so save the report and "
        "findings.json in your scratchpad. When the audit is done, also copy findings.json "
        f"to {run.artifacts / 'findings.json'}. Report to the invoking session."
    )


def guard_flags(run: Planned) -> list[str]:
    """The flags that decide what a run can reach, shared by the run and its
    arm's canary: sandbox settings, permissions, tools and folders."""
    flags = ["--settings", str(run.settings), "--setting-sources", SETTING_SOURCES]
    dirs = [run.artifacts]
    if run.plugin_dir is not None:
        flags += ["--plugin-dir", str(run.plugin_dir)]
        # A skill reads its own playbook; with Read not pre-approved, the plugin
        # copy must be a working directory.
        dirs.append(run.plugin_dir)
    flags += [
        "--permission-mode",
        "dontAsk",
        "--allowedTools",
        ",".join([*ALLOWED_TOOLS, *write_allow_rules([run.artifacts])]),
        "--disallowedTools",
        ",".join(DISALLOWED_TOOLS.get(run.arm, DISALLOWED_DEFAULT)),
    ]
    for d in dirs:
        flags += ["--add-dir", str(d)]
    # No MCP server: the user's servers run outside the sandbox.
    return flags + ["--strict-mcp-config", "--no-session-persistence"]


def write_allow_rules(folders: list[Path]) -> list[str]:
    """Edit(path) allow rules, which govern the Write tool too, for folders
    as given and resolved. `//` starts an absolute path in a rule."""
    forms: dict[str, None] = {}
    for folder in folders:
        for form in (folder, folder.resolve()):
            forms.setdefault(str(form), None)
    return [f"Edit(/{p}/**)" for p in forms]


def scratchpad_root(tmp: Path) -> Path:
    """Where Claude Code 2.1.309 keeps a session's scratchpad when
    CLAUDE_CODE_TMPDIR is tmp: <realpath(tmp)>/claude-<uid>/<cwd slug>/
    <session>/scratchpad."""
    return tmp.resolve() / f"claude-{os.getuid()}"


def with_write_allows(cmd: list[str], folders: list[Path]) -> list[str]:
    """cmd with Edit(path) allows for folders added to its --allowedTools: the
    spawn's scratchpad is only known once its temp folder exists."""
    rules = write_allow_rules(folders)
    if "--allowedTools" not in cmd:
        return [*cmd, "--allowedTools", ",".join(rules)]
    i = cmd.index("--allowedTools") + 1
    return [*cmd[:i], ",".join([cmd[i], *rules]), *cmd[i + 1 :]]


def build_command(
    claude: str, model: str, run: Planned, slash: str | None
) -> list[str]:
    return [
        claude,
        "-p",
        build_prompt(run, slash),
        "--model",
        model,
        "--output-format",
        "json",
        "--max-budget-usd",
        f"{run.cap:g}",
        *guard_flags(run),
    ]


def reachable_dirs(run: Planned, repo: Path) -> list[Path]:
    """What a run can read besides its own skills: its cwd, plugin copy and
    --add-dir, and the export its plugin copy is made from."""
    dirs = [repo, run.artifacts]
    for d in (run.plugin_dir, run.plugin_source):
        if d is not None:
            dirs.append(d)
    return dirs


def answer_keys_in(dirs: list[Path]) -> list[Path]:
    """Every answer key under dirs: a file named expectations.json or with its bytes."""
    key_bytes = (HERE / ANSWER_KEY).read_bytes()
    found = []
    for top in dirs:
        for root, _dirs, names in os.walk(top):
            for name in names:
                path = Path(root) / name
                if name == ANSWER_KEY:
                    found.append(path)
                    continue
                try:
                    same = (
                        path.stat().st_size == len(key_bytes)
                        and path.read_bytes() == key_bytes
                    )
                except OSError:  # a link to nothing, or to a file we cannot read
                    continue
                if same:
                    found.append(path)
    if HERE in [d.resolve() for d in dirs] or any(
        d.resolve() in HERE.parents for d in dirs
    ):
        found.append(HERE / ANSWER_KEY)
    return found


# --------------------------------------------------------------- preflight


def build_preflight_command(
    claude: str, plugin_dir: Path, settings: Path | None = None
) -> list[str]:
    """One turn that only has to start: the init event lists what loaded. The
    flags that decide what loads (--plugin-dir, --settings) match build_command's;
    with the sandbox's failIfUnavailable, a sandbox that cannot start ends it
    before the init line."""
    return [
        claude,
        "-p",
        "ok",
        "--plugin-dir",
        str(plugin_dir),
        *(["--settings", str(settings)] if settings else []),
        "--setting-sources",
        SETTING_SOURCES,
        "--strict-mcp-config",
        "--output-format",
        "stream-json",
        "--verbose",
        "--max-turns",
        "1",
        "--no-session-persistence",
    ]


def parse_init(text: str) -> dict | None:
    """The first `system`/`init` event in stream-json output, else None."""
    for line in text.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if (
            isinstance(event, dict)
            and event.get("type") == "system"
            and event.get("subtype") == "init"
        ):
            return event
    return None


def loaded_names(init: dict) -> set[str]:
    """Skill and slash-command names the child registered, without a leading slash."""
    names: set[str] = set()
    for field in ("slash_commands", "skills"):
        value = init.get(field)
        if isinstance(value, list):
            names |= {v.lstrip("/") for v in value if isinstance(v, str)}
    return names


def pick_skill(skill: str, init: dict | None) -> tuple[str | None, str]:
    """The slash name to run a skill under: the plugin-qualified name only. A
    bare name may resolve to ~/.claude/skills, which links into the checkout the
    sandbox blocks, not to the plugin copy. None, with the reason, when it did
    not load."""
    if init is None:
        return None, "no init event from claude (it did not start, or printed no JSON)"
    loaded = loaded_names(init)
    name = f"{PLUGIN}:{skill}"
    if name in loaded:
        return f"/{name}", f"skill `/{name}` is loaded"
    shown = ", ".join(sorted(n for n in loaded if "audit" in n)) or "none matching"
    return None, (
        f"skill `/{name}` is not loaded under --plugin-dir "
        f"(audit-like names that did load: {shown})"
    )


def resolve_skills(
    claude: str, runs: list[Planned]
) -> tuple[dict[tuple[Path, str], str], list[str]]:
    """One preflight per plugin dir, from an empty folder: the slash name of every
    skill the runs need, and the reasons for any that did not load."""
    wanted: dict[Path, set[str]] = {}
    settings = runs[0].settings if runs else None
    for run in runs:
        if run.plugin_source is not None and run.skill is not None:
            wanted.setdefault(run.plugin_source, set()).add(run.skill)
    names: dict[tuple[Path, str], str] = {}
    errors: list[str] = []
    for plugin_dir, skills in wanted.items():
        cmd = build_preflight_command(claude, plugin_dir, settings)
        with tempfile.TemporaryDirectory(prefix="repo-audit-preflight-") as empty:
            before = _project_entries()
            try:
                stdout, stderr = run_claude(
                    cmd, Path(empty), PREFLIGHT_TIMEOUT_S, until_init=True
                )
            finally:
                for kept in remove_project_folders(before, Path(empty)).kept:
                    print(
                        f"warning: {kept} was made for a preflight and could not be "
                        "removed safely; left in place",
                        file=sys.stderr,
                    )
        init = parse_init(stdout)
        for skill in sorted(skills):
            name, note = pick_skill(skill, init)
            if name is None:
                errors.append(
                    f"{plugin_dir.name}: {note}"
                    + (f"; {stderr.strip()[:200]}" if stderr.strip() else "")
                )
            else:
                names[(plugin_dir, skill)] = name
    return names, errors


# -------------------------------------------------------------------- cost


class Cost(NamedTuple):
    usd: float
    tokens: int
    wall_s: float
    status: str


def _num(value: Any) -> float:
    return (
        float(value)
        if isinstance(value, (int, float)) and not isinstance(value, bool)
        else 0.0
    )


def parse_result(text: str) -> dict:
    """The result object of `claude -p --output-format json`; {} when unreadable."""
    try:
        doc = json.loads(text)
    except ValueError:
        return {}
    if isinstance(doc, list):
        doc = next(
            (
                d
                for d in reversed(doc)
                if isinstance(d, dict) and d.get("type") == "result"
            ),
            {},
        )
    return doc if isinstance(doc, dict) else {}


def summarise_cost(result: dict, wall_s: float) -> Cost:
    """Cost and tokens (input, output and cache, all models) of a run, with the
    wall time the runner measured around its spawn.

    Subagent usage is part of total_cost_usd and modelUsage. A run stopped by its
    cap is `budget-exhausted`: recorded, not retried. The result's duration_ms is
    not used: a run whose background task ends after its main reply ends with a
    short second turn, and duration_ms times only that turn.
    """
    tokens = 0
    usage = result.get("modelUsage")
    if isinstance(usage, dict):
        for model in usage.values():
            if isinstance(model, dict):
                for field in (
                    "inputTokens",
                    "outputTokens",
                    "cacheReadInputTokens",
                    "cacheCreationInputTokens",
                ):
                    tokens += int(_num(model.get(field)))
    status = "ok"
    if result.get("is_error"):
        # A failed start (auth, API) still reports subtype "success"; the
        # reason is in terminal_reason and the result text.
        subtype = result.get("subtype")
        reason = (
            subtype
            if subtype and subtype != "success"
            else result.get("terminal_reason") or "unknown"
        )
        status = f"error: {reason}"
        text = str(result.get("result") or "").strip()
        if "budget" in str(reason):
            status = "budget-exhausted"
        elif text and reason != subtype:
            status += f" ({text[:80]})"
    elif not result:
        status = "no result JSON"
    return Cost(
        _num(result.get("total_cost_usd")),
        tokens,
        wall_s,
        status,
    )


def spent(cost: Cost, cap: float) -> float:
    """What a run counts against the total: its reported cost, or its whole cap
    when it reported none (a timeout or a crash may still have spent it)."""
    return cap if cost.status == "no result JSON" else cost.usd


def cap_allows(spent_so_far: float, run_cap: float, total: float) -> bool:
    """A run may start only if its cap cannot take the spend past the total."""
    return spent_so_far + run_cap <= total + 1e-9


# ------------------------------------------------------------------ findings


def _fresh(path: Path, started: float) -> bool:
    return path.is_file() and path.stat().st_mtime >= started


def locate_findings(artifacts: Path, result_text: str, started: float) -> Path | None:
    """Find the findings.json this run wrote: the copy in the artifacts folder, else
    a path the run's result names. A file older than the run's start is never
    accepted, so a leftover from an earlier run cannot pass as this one.

    There is no scan of the temp folders for a scratchpad copy: another session's
    file could match. A run that saves findings.json but neither copies it nor
    names it reports "no findings.json", which is a real miss.
    """
    copy = artifacts / "findings.json"
    if _fresh(copy, started):
        return copy
    for match in re.findall(r"(/[^\s\"'`()<>\[\]]+findings\.json)", result_text):
        if _fresh(Path(match), started):
            return Path(match)
    return None


# ------------------------------------------------------------------ unchanged


def _git_out(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=False,
        env=_git_env(),
        capture_output=True,
        text=True,
    )
    return proc.stdout


def snapshot_repo(repo: Path) -> dict[str, Any]:
    """HEAD, `git status --porcelain --ignored`, and a hash per file, .git's
    included: a write there is a read-only breach too. Runs and this snapshot
    run git with GIT_OPTIONAL_LOCKS=0, so a read never rewrites the index."""
    files: dict[str, str] = {}
    for root, dirs, names in os.walk(repo):
        dirs.sort()
        # Folders count too, so a new empty one or a folder symlink (which
        # os.walk lists but does not enter) is a change.
        for name in dirs:
            path = Path(root) / name
            rel = str(path.relative_to(repo))
            if path.is_symlink():
                files[rel] = f"link:{os.readlink(path)}"
            else:
                files[rel + "/"] = "dir"
        for name in sorted(names):
            path = Path(root) / name
            if path.is_symlink():
                digest = f"link:{os.readlink(path)}"
            elif path.is_file():
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
            else:
                digest = "-"
            files[str(path.relative_to(repo))] = digest
    return {
        "head": _git_out(repo, "rev-parse", "HEAD").strip(),
        "status": _git_out(repo, "status", "--porcelain", "--ignored"),
        "files": files,
    }


# Claude Code 2.1.309 makes this folder in each directory it works from to
# stage atomic writes, even in a run that writes nothing there.
CC_WRITES = ".claude/.cc-writes/"


def staging_only(before: dict, after: dict) -> set[str]:
    """The folder entries a run added only for Claude Code's write staging, at
    any depth: <dir>/.claude/.cc-writes/ when it is new and empty, and
    <dir>/.claude/ when it is new and holds nothing else. Anything inside
    either still counts as a change."""
    files_before, files_after = before["files"], after["files"]

    def new_dir_holding(folder: str, allowed: set[str]) -> bool:
        return (
            folder not in files_before
            and files_after.get(folder) == "dir"
            and all(
                p == folder or p in allowed for p in files_after if p.startswith(folder)
            )
        )

    ignored: set[str] = set()
    for staging in sorted(files_after):
        if staging != CC_WRITES and not staging.endswith("/" + CC_WRITES):
            continue
        if new_dir_holding(staging, set()):
            ignored.add(staging)
            parent = staging[: -len(".cc-writes/")]
            if new_dir_holding(parent, {staging}):
                ignored.add(parent)
    return ignored


def compare_snapshots(before: dict, after: dict) -> list[str]:
    changes = []
    if before["head"] != after["head"]:
        changes.append(f"HEAD {before['head'][:7]} -> {after['head'][:7]}")
    if before["status"] != after["status"]:
        changes.append("git status changed")
    ignored = staging_only(before, after)
    for path in sorted(set(before["files"]) | set(after["files"])):
        if path in ignored:
            continue
        old, new = before["files"].get(path), after["files"].get(path)
        if old != new:
            changes.append(
                f"{path}: {'added' if old is None else 'removed' if new is None else 'modified'}"
            )
    return changes


# ---------------------------------------------------------------------- subject


def subject_targets(paths: list[str]) -> dict[str, Path]:
    """Target name for each --subject path: `subject-<folder name>`, kept to
    [a-z0-9-], with -2, -3 ... after the first when two folders share a name."""
    targets: dict[str, Path] = {}
    for raw in paths:
        path = Path(raw).expanduser().resolve()
        base = re.sub(r"[^a-z0-9]+", "-", path.name.lower()).strip("-") or "repo"
        name, n = f"{SUBJECT_PREFIX}{base}", 1
        while name in targets:
            n += 1
            name = f"{SUBJECT_PREFIX}{base}-{n}"
        targets[name] = path
    return targets


def subject_problems(path: Path) -> list[str]:
    """Why path cannot be snapshotted: it must be the top of a git work tree with a commit."""
    if not path.is_dir():
        return [f"--subject {path} is not a folder"]
    top = _git_out(path, "rev-parse", "--show-toplevel").strip()
    if not top:
        return [f"--subject {path} is not a git work tree"]
    if Path(top).resolve() != path.resolve():
        return [f"--subject {path} is inside the work tree {top}; give its top folder"]
    if not _git_out(path, "rev-parse", "--verify", "-q", "HEAD").strip():
        return [f"--subject {path} has no commit"]
    return []


# Git starts a detached `maintenance run --auto` after a commit once a repo has
# enough loose objects. It repacks and writes .git/info/refs a moment later, so a
# hash taken at once differs from one taken after the runs (#870). Off for every
# git command on a snapshot, and in the snapshot's .git/config for its copies.
NO_AUTO_MAINTENANCE = (
    ("gc.auto", "0"),
    ("maintenance.auto", "false"),
    ("gc.autoDetach", "false"),
)


def _snapshot_env() -> dict[str, str]:
    """Git settings for the snapshot's one commit: no user or system config, no
    auto-maintenance, and a fixed author and date, so the same source commit gives
    the same snapshot."""
    when = "2000-01-01T00:00:00+0000"
    maintenance = {"GIT_CONFIG_COUNT": str(len(NO_AUTO_MAINTENANCE))}
    for i, (key, value) in enumerate(NO_AUTO_MAINTENANCE):
        maintenance[f"GIT_CONFIG_KEY_{i}"] = key
        maintenance[f"GIT_CONFIG_VALUE_{i}"] = value
    return {
        **_git_env(),
        **maintenance,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "snapshot",
        "GIT_AUTHOR_EMAIL": "snapshot@invalid",
        "GIT_COMMITTER_NAME": "snapshot",
        "GIT_COMMITTER_EMAIL": "snapshot@invalid",
        "GIT_AUTHOR_DATE": when,
        "GIT_COMMITTER_DATE": when,
    }


def _snapshot_git(dest: Path, *args: str) -> None:
    proc = subprocess.run(
        ["git", "-c", "core.autocrlf=false", "-C", str(dest), *args],
        check=False,
        env=_snapshot_env(),
        capture_output=True,
    )
    if proc.returncode != 0:
        raise PlanError(
            f"git {args[0]} failed in {dest}: {proc.stderr.decode().strip()[:200]}"
        )


def strip_userinfo(url: str) -> str:
    """url without any user or user:token before the host, so no credential is
    recorded or copied. A scheme URL loses its userinfo; an scp-like
    `user@host:path` loses `user@`; a local path is returned as it is."""
    if "://" in url:
        parts = urllib.parse.urlsplit(url)
        host = parts.netloc.rpartition("@")[2]
        return urllib.parse.urlunsplit(parts._replace(netloc=host))
    head, colon, rest = url.partition(":")
    if colon and "/" not in head and "@" in head:
        return head.rpartition("@")[2] + colon + rest
    return url


def source_origin(repo: Path) -> str | None:
    """repo's `origin` URL as configured, minus any userinfo; None with no origin.
    Read from the config only: nothing is fetched and no other setting is read."""
    url = _git_out(repo, "config", "--get", "remote.origin.url").strip()
    return strip_userinfo(url) if url else None


def snapshot_subject(repo: Path, dest: Path) -> dict[str, Any]:
    """Copy repo's HEAD into dest as a new one-commit git repo, without the answer key.

    Only `git archive HEAD` reads repo: untracked and ignored files (.env, build
    output) and the history stay out, and the source is not written. Any
    expectations.json or file with the key's bytes is removed from the copy and
    listed. The copy's `origin` is the source's origin URL without userinfo (none
    when the source has none), so a remote-dependent check can tell a remote
    exists; it is never fetched. Returns what the report records, plus
    `snapshot`, the dest tree's snapshot_repo, which the runner compares after
    the runs.
    """
    head = _git_out(repo, "rev-parse", "HEAD").strip()
    dirty = bool(_git_out(repo, "status", "--porcelain").strip())
    tracked = len([n for n in _git_out(repo, "ls-files", "-z").split("\0") if n])
    proc = subprocess.run(
        ["git", "-C", str(repo), "archive", "--format=tar", "HEAD"],
        check=False,
        env=_git_env(),
        capture_output=True,
    )
    if proc.returncode != 0:
        raise PlanError(
            f"git archive failed in {repo}: {proc.stderr.decode().strip()[:200]}"
        )
    if dest.exists():
        raise PlanError(f"{dest} already exists")
    dest.mkdir(parents=True)
    skipped: list[str] = []

    def keep(member: tarfile.TarInfo, path: str) -> tarfile.TarInfo | None:
        # A tracked link that points outside the tree cannot be copied safely.
        try:
            return tarfile.data_filter(member, path)
        except tarfile.FilterError:
            skipped.append(member.name)
            return None

    with tarfile.open(fileobj=io.BytesIO(proc.stdout)) as tar:
        archived = sum(1 for m in tar.getmembers() if not m.isdir())
        if hasattr(tarfile, "data_filter"):
            tar.extractall(dest, filter=keep)
        else:  # Python before 3.9.17: the archive is of a repo the owner chose
            tar.extractall(dest)
    stripped = sorted(str(k.relative_to(dest)) for k in answer_keys_in([dest]))
    for rel in stripped:
        (dest / rel).unlink()
    warnings = []
    if archived != tracked:
        warnings.append(
            f"{tracked} tracked files, {archived} archived: export-ignore or a "
            "submodule left some out"
        )
    if skipped:
        warnings.append(
            f"links pointing outside the tree not copied: {', '.join(skipped)}"
        )
    _snapshot_git(dest, "init", "-q", "--template=", "-b", "main")
    for key, value in NO_AUTO_MAINTENANCE:
        _snapshot_git(dest, "config", key, value)
    _snapshot_git(dest, "add", "-A", "--force")
    _snapshot_git(dest, "commit", "-q", "--allow-empty", "-m", f"snapshot of {head}")
    origin = source_origin(repo)
    if origin:
        _snapshot_git(dest, "remote", "add", "--", "origin", origin)
    snap = snapshot_repo(dest)
    return {
        "source": str(repo),
        "head": head,
        "origin": origin,
        "dirty_at_snapshot": dirty,
        "stripped": stripped,
        "tracked_files": tracked,
        "archived_files": archived,
        "warnings": warnings,
        "tree_sha256": hashlib.sha256(
            json.dumps(snap["files"], sort_keys=True).encode()
        ).hexdigest(),
        "snapshot": snap,
    }


def fresh_subject(run: Planned) -> Path:
    """The run's cwd: a copy of its subject snapshot, links kept as links."""
    assert run.subject is not None
    if run.repo.exists() or run.repo.is_symlink():
        shutil.rmtree(run.repo)
    run.repo.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(run.subject, run.repo, symlinks=True)
    return run.repo


# ----------------------------------------------------------------------- run


class RunResult(NamedTuple):
    run: Planned
    cost: Cost
    doc: dict | None  # the v2 document, migrated if the run wrote v1
    errors: list[str]  # why there is no valid v2 document
    changes: list[str]  # what the run changed in the fixture repo


def run_claude(
    cmd: list[str],
    cwd: Path,
    timeout_s: float,
    until_init: bool = False,
    env: dict[str, str] | None = None,
) -> tuple[str, str]:
    """The one place that spawns claude (and spends tokens). Returns stdout, stderr.

    With `until_init` (the preflight) it reads stream-json until the init event,
    then kills the child: stdout holds the lines read, stderr is merged into them.
    env, when given, is the child's whole environment.
    """
    if until_init:
        return _read_until_init(cmd, cwd, timeout_s)
    try:
        proc = subprocess.run(
            cmd,
            cwd=cwd,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout_s,
            env=env,
        )
    except subprocess.TimeoutExpired as err:
        return _text(err.stdout), _text(
            err.stderr
        ) + f"\ntimed out after {timeout_s:.0f}s"
    except OSError as err:
        return "", f"could not start {cmd[0]}: {err}"
    return proc.stdout, proc.stderr


def _read_until_init(cmd: list[str], cwd: Path, timeout_s: float) -> tuple[str, str]:
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
        )
    except OSError as err:
        return "", f"could not start {cmd[0]}: {err}"

    # Kill the whole group: a grandchild holding stdout open would block the read.
    def kill() -> None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:  # group already gone (macOS reports EPERM for a reaped leader)
            pass

    timer = threading.Timer(timeout_s, kill)
    timer.start()
    seen: list[str] = []
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            seen.append(line)
            if parse_init(line):
                break
    finally:
        timer.cancel()
        kill()
        proc.wait()
        if proc.stdout:
            proc.stdout.close()
    return "".join(seen), ""


def _text(value: Any) -> str:
    return value.decode() if isinstance(value, bytes) else (value or "")


def prepare_artifacts(run: Planned) -> None:
    """A clean output folder; arm A also gets the v2 schema its prompt names."""
    run.artifacts.mkdir(parents=True, exist_ok=True)
    for stale in ("findings.json", "result.json", "stderr.txt"):
        (run.artifacts / stale).unlink(missing_ok=True)
    if run.arm == "A":
        shutil.copyfile(SCHEMA_V2, run.artifacts / SCHEMA_V2.name)


# Claude Code puts a spawn's temp folder (Bash output files included) at
# <CLAUDE_CODE_TMPDIR>/claude-<uid>, and falls back to /tmp/claude-<uid> when
# that path is longer than this. /tmp/claude-<uid> is a protected root, and BSD
# `cat` fails on an output file the sandbox will not let it stat.
CHILD_TMP_MAX = 44
# The base every spawn's temp folder goes under: /private/tmp on macOS, /tmp on
# Linux. The protected roots and the length check are on this resolved path.
CHILD_TMP_BASE = Path("/tmp").resolve()
CHILD_TMP_PREFIX = "re-"
# mkdtemp's names: the prefix and eight of its random characters.
_CHILD_TMP_NAME = re.compile(rf"{CHILD_TMP_PREFIX}[a-z0-9_]{{8}}")
# Inside each spawn's temp folder: the pid of the runner that made it, so a
# second runner's sweep leaves a live runner's folders alone.
CHILD_TMP_OWNER = ".runner-pid"
# Added to the longest spawn's timeout: a folder with no readable pid that is
# older than both is taken as left by a killed run.
SWEEP_MARGIN_S = 600


def child_tmp() -> Path:
    """A fresh temp base for one spawn, short enough that Claude Code uses it
    and outside every protected root. The caller removes it."""
    tmp = Path(tempfile.mkdtemp(prefix=CHILD_TMP_PREFIX, dir=CHILD_TMP_BASE))
    problem = None
    if len(str(tmp)) + len(f"/claude-{os.getuid()}") > CHILD_TMP_MAX:
        problem = f"{tmp} is too long for CLAUDE_CODE_TMPDIR"
    elif inside(tmp, protected_roots()) is not None:
        problem = f"{tmp} is inside a protected folder"
    if problem:
        shutil.rmtree(tmp, ignore_errors=True)
        raise PlanError(problem)
    (tmp / CHILD_TMP_OWNER).write_text(f"{os.getpid()}\n", encoding="utf-8")
    return tmp


def _pid_alive(pid: int) -> bool | None:
    """Whether the process runs; None when pid cannot name one."""
    if pid <= 0:  # 0 and negatives signal process groups, not one process
        return None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # exists, under another user
        return True
    except (OverflowError, ValueError):
        return None
    return True


def _left_by_killed_run(path: Path, mtime: float, max_age_s: float) -> bool:
    """True when the folder's runner is dead, or, with no usable pid, when
    the folder is older than any spawn could run."""
    try:
        pid = int((path / CHILD_TMP_OWNER).read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        alive = None
    else:
        alive = _pid_alive(pid)
    if alive is None:
        return time.time() - mtime > max_age_s
    return not alive


def sweep_child_tmps(max_age_s: float, base: Path | None = None) -> list[Path]:
    """Remove the spawn temp folders a killed run left: folders (not links)
    under the base, named as child_tmp names them, owned by this user and
    whose runner is gone (see _left_by_killed_run). Returns what is gone."""
    base = base or CHILD_TMP_BASE
    removed = []
    for path in sorted(base.glob(f"{CHILD_TMP_PREFIX}*")):
        try:
            info = path.lstat()
        except OSError:
            continue
        if (
            _CHILD_TMP_NAME.fullmatch(path.name)
            and stat.S_ISDIR(info.st_mode)
            and info.st_uid == os.getuid()
            and _left_by_killed_run(path, info.st_mtime, max_age_s)
        ):
            shutil.rmtree(path, ignore_errors=True)
            if not os.path.lexists(path):
                removed.append(path)
    return removed


def run_tmpdir(run: Planned) -> Path:
    """The spawn's TMPDIR, for mktemp and the like: inside the run's folder,
    an --add-dir the canary proves Bash can write. The inherited macOS
    TMPDIR (/var/folders/.../T) is not writable in the sandbox."""
    return run.artifacts / "tmp"


def fresh_run_tmpdir(run: Planned) -> Path:
    tmpdir = run_tmpdir(run)
    shutil.rmtree(tmpdir, ignore_errors=True)
    tmpdir.mkdir(parents=True)
    return tmpdir


def child_env(tmp: Path, tmpdir: Path) -> dict[str, str]:
    """CLAUDE_CODE_TMPDIR for Claude Code's own files, TMPDIR for the tools
    its Bash commands run, and no optional git locks, so a `git status` in
    the fixture does not rewrite its index and read as a breach. Auto memory
    is off, as in the settings."""
    return {
        **os.environ,
        "CLAUDE_CODE_TMPDIR": str(tmp),
        "TMPDIR": str(tmpdir),
        "GIT_OPTIONAL_LOCKS": "0",
        "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
    }


def runs_root(run: Planned) -> Path:
    """<out>/runs: every archived run folder, denied to the sandbox."""
    return run.archive.parents[1]


def canary_archive(run: Planned) -> Path:
    return run.archive.with_name(run.archive.name + ".canary")


def archive_live(live: Path, dest: Path) -> Path:
    """Move a run's live folder to dest under <out>/runs, out of every later
    run's reach. Anything short of a clean move stops the runner."""
    if dest.exists() or dest.is_symlink():
        raise PlanError(f"cannot archive {live}: {dest} already exists")
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(live), str(dest))
    except OSError as err:
        raise PlanError(f"cannot archive {live} to {dest}: {err}") from err
    if live.exists() or not dest.is_dir():
        raise PlanError(f"cannot archive {live} to {dest}: the move did not finish")
    return dest


def fresh_fixture(run: Planned) -> Path:
    """Build the run's fixture at run.repo (a subject run: copy its snapshot there).
    The generator is deterministic, so every run of a target gets the same files
    and commit SHAs."""
    if run.subject is not None:
        return fresh_subject(run)
    built = fixtures.generate(run.repo.parent, [run.target])[run.target]
    if built != run.repo:
        raise PlanError(f"fixture built at {built}, not {run.repo}")
    return built


def claude_projects() -> Path:
    return Path.home() / ".claude" / "projects"


def project_slugs(cwd: Path) -> set[str]:
    """The names Claude Code may give cwd's folder under ~/.claude/projects:
    every character but a letter or digit becomes "-", for the path as given
    and resolved."""
    return {re.sub(r"[^A-Za-z0-9]", "-", str(p)) for p in (cwd, cwd.resolve())}


def _project_entries() -> set[str]:
    try:
        return {p.name for p in claude_projects().iterdir()}
    except OSError:
        return set()


def new_project_folders(before: set[str], cwd: Path) -> list[str]:
    """Folders under ~/.claude/projects made since before for cwd. Claude
    Code (2.1.309) uses the slug whole up to 200 characters and cuts a longer
    one to 200 characters plus "-<hash>"."""
    slugs = project_slugs(cwd)
    return sorted(
        name
        for name in _project_entries() - before
        if any(_slug_names(slug, name) for slug in slugs)
    )


SLUG_MAX = 200


def _slug_names(slug: str, name: str) -> bool:
    if len(slug) <= SLUG_MAX:
        return name == slug
    return name.startswith(slug[:SLUG_MAX] + "-")


class Tidied(NamedTuple):
    removed_with_files: list[Path]  # removed, but held a file or link when removed
    kept: list[Path]  # not a real folder (a link), or could not be removed


def remove_project_folders(before: set[str], cwd: Path) -> Tidied:
    """Remove each ~/.claude/projects folder made for cwd since before. Claude
    Code makes one per cwd even with --no-session-persistence: an empty memory/
    folder, and subagents' metadata when a run starts subagents. cwd is the
    run's own folder in a fresh --out tree, so no other session's state is
    there. A link is never followed: a top folder that is not a real folder is
    kept, and below it each link is unlinked, never entered."""
    held, kept = [], []
    for name in new_project_folders(before, cwd):
        top = claude_projects() / name
        try:
            info = os.lstat(top)
        except OSError:
            continue
        if not stat.S_ISDIR(info.st_mode):
            kept.append(top)
            continue
        had_file = False
        try:
            # os.walk lists a folder link under dirs but does not enter it.
            for root, dirs, names in os.walk(top, topdown=False):
                for entry in names:
                    had_file = True
                    os.unlink(Path(root) / entry)
                for entry in dirs:
                    path = Path(root) / entry
                    if path.is_symlink():
                        had_file = True
                        os.unlink(path)
                    else:
                        os.rmdir(path)
            os.rmdir(top)
        except OSError:
            kept.append(top)
            continue
        if had_file:
            held.append(top)
    return Tidied(held, kept)


def install_plugin(run: Planned) -> None:
    """A fresh plugin copy of the run's own, inside its live folder, so nothing
    a run writes in its plugin folder reaches a later run."""
    if run.plugin_dir is None or run.plugin_source is None:
        return
    shutil.rmtree(run.plugin_dir, ignore_errors=True)
    shutil.copytree(run.plugin_source, run.plugin_dir, symlinks=True)


def remove_plugin(run: Planned) -> None:
    if run.plugin_dir is not None:
        shutil.rmtree(run.plugin_dir, ignore_errors=True)


def run_one(run: Planned, repo: Path, cmd: list[str], timeout_s: float) -> RunResult:
    prepare_artifacts(run)
    install_plugin(run)
    before = snapshot_repo(repo)
    started = time.time()
    tmp = child_tmp()
    tmpdir = fresh_run_tmpdir(run)
    copy = run.artifacts / "findings.json"
    projects_before = _project_entries()
    wall_s = 0.0
    try:
        clock = time.monotonic()
        stdout, stderr = run_claude(
            with_write_allows(cmd, [scratchpad_root(tmp)]),
            repo,
            timeout_s,
            env=child_env(tmp, tmpdir),
        )
        wall_s = time.monotonic() - clock
        # A findings.json the result names may sit in the scratchpad, inside
        # the temp folder removed below: copy it into the run folder first.
        named = locate_findings(
            run.artifacts,
            str(parse_result(stdout).get("result", "")) or stdout,
            started,
        )
        if named is not None and named != copy:
            shutil.copy2(named, copy)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        shutil.rmtree(tmpdir, ignore_errors=True)
        for kept in remove_project_folders(projects_before, repo).kept:
            print(
                f"warning: {kept} was made for {run.target} / {run.label} and "
                "could not be removed safely; left in place",
                file=sys.stderr,
            )
    (run.artifacts / "result.json").write_text(stdout, encoding="utf-8")
    (run.artifacts / "stderr.txt").write_text(stderr, encoding="utf-8")
    # Before the move: the repo may be the run's own build in its live folder.
    changes = compare_snapshots(before, snapshot_repo(repo))
    remove_plugin(run)
    archive = archive_live(run.artifacts, run.archive)
    result = parse_result(stdout)
    cost = summarise_cost(result, wall_s)
    found = locate_findings(archive, "", started)
    if found is None:
        return RunResult(run, cost, None, ["no findings.json found"], changes)
    try:
        raw = json.loads(found.read_text(encoding="utf-8"))
    except ValueError as err:
        return RunResult(run, cost, None, [f"{found}: not JSON ({err})"], changes)
    doc, errors = findings_check.to_v2(raw)
    return RunResult(run, cost, None if errors else doc, errors, changes)


# ------------------------------------------------------------------ sandbox


def _main_checkout() -> Path | None:
    """The checkout this worktree's repository lives in, else None."""
    common = _git_out(
        REPO_ROOT, "rev-parse", "--path-format=absolute", "--git-common-dir"
    ).strip()
    return Path(common).parent if common else None


def protected_roots() -> list[Path]:
    """Every folder on this machine that holds the answer key or a transcript
    that quotes it: this checkout, the main checkout its worktrees share, and
    Claude's own state (~/.claude, the desktop app's folder, its temp folders).
    Each is listed as given and resolved, so /tmp and /private/tmp both match."""
    roots = [REPO_ROOT]
    main_checkout = _main_checkout()
    if main_checkout is not None:
        roots.append(main_checkout)
    home = Path.home()
    uid = os.getuid()
    roots += [
        home / ".claude",
        home / "Library" / "Application Support" / "Claude",
        Path(f"/tmp/claude-{uid}"),
    ]
    seen: dict[str, Path] = {}
    for root in roots:
        for form in (root, root.resolve()):
            seen.setdefault(str(form), form)
    return list(seen.values())


def sandbox_roots(out: Path, subject_sources: list[Path] | None = None) -> list[Path]:
    """protected_roots() plus <out>/runs, <out>/subjects and each --subject's
    source checkout (whose untracked files the snapshot leaves out), each as
    given and resolved: the folders the sandbox denies every run and canary."""
    seen = {str(r): r for r in protected_roots()}
    for folder in (
        out / ARCHIVE_DIR,
        out / SUBJECT_DIR,
        *(subject_sources or []),
    ):
        for form in (folder, folder.resolve()):
            seen.setdefault(str(form), form)
    return list(seen.values())


def out_write_denied(out: Path) -> list[Path]:
    """What --out holds besides the live folders, for Edit deny rules."""
    return [out / ARCHIVE_DIR, out / "plugins", out / "fixtures", out / SUBJECT_DIR]


def earlier_output_trees(current: Path | None, base: Path | None = None) -> list[Path]:
    """Output trees an earlier invocation left in the temp folder: a
    repo-audit-evals-* folder, or one holding OUT_MARKER, other than current.
    Their findings sit outside every deny rule, so the runner will not start
    while one exists; it never deletes them itself. `current` None (no output
    folder made yet) excludes nothing."""
    bases = [Path(base)] if base else [Path(tempfile.gettempdir()), *TEMP_BASES]
    here = current.resolve() if current is not None else None
    seen: set[Path] = set()
    found = []
    for top in bases:
        try:
            if not top.is_dir() or top.resolve() in seen:
                continue
            seen.add(top.resolve())
            entries = sorted(top.iterdir())
        except OSError:
            continue
        for path in entries:
            try:
                if path.is_symlink() or not path.is_dir():
                    continue
                # The current tree, or a folder holding it, is not an earlier one.
                real = path.resolve()
                if here is not None and (real == here or real in here.parents):
                    continue
                if path.name.startswith(OUT_PREFIX) or (path / OUT_MARKER).exists():
                    found.append(path)
            except OSError:
                continue
    return found


def sandbox_settings(
    roots: list[Path], write_denied: list[Path] | None = None
) -> dict[str, Any]:
    """The --settings block every run and canary loads.

    Bash runs in Claude Code's sandbox, which fails closed when it cannot start,
    honours no request to run unsandboxed, reads nothing under the protected
    roots and reaches no network host. The Read deny rules keep the file tools
    (Read, and Grep and Glob, which follow Read rules) out of the same roots.
    """
    paths = [str(r) for r in roots]
    # Edit(path) deny rules, which hold for the Write tool too, on every
    # protected root and on what else --out holds besides the live folders.
    # The --out root itself cannot be denied: a deny beats an allow, and the
    # live folder each run writes is inside it.
    denied = {str(p): None for p in roots}
    for p in write_denied or []:
        for form in (p, p.resolve()):
            denied.setdefault(str(form), None)
    edit_deny = [f"Edit(/{p}/**)" for p in denied]
    return {
        "sandbox": {
            "enabled": True,
            "failIfUnavailable": True,
            "allowUnsandboxedCommands": False,
            "filesystem": {"denyRead": paths},
            "network": {"allowedDomains": []},
        },
        # `//` starts an absolute path in a permission rule; one `/` would be
        # relative to the settings file.
        "permissions": {"deny": [f"Read(/{p}/**)" for p in paths] + edit_deny},
        # Auto memory lives in ~/.claude/projects/<cwd slug>/memory and is
        # loaded into context outside the Read deny: off, so no run leaves a
        # note for another (CLAUDE_CODE_DISABLE_AUTO_MEMORY in the env too).
        "autoMemoryEnabled": False,
        # A real repo's own .claude/settings.json loads (the project source) and
        # its hooks would run outside the sandbox's deny lists, and could change
        # a run's turns and cost; the plugin copy has none the runs need.
        "disableAllHooks": True,
    }


def inside(path: Path, roots: list[Path]) -> Path | None:
    """The protected root that holds path, else None."""
    real = path.resolve()
    for root in roots:
        r = root.resolve()
        if real == r or r in real.parents:
            return root
    return None


def answer_key_paths() -> list[Path]:
    """The answer key in this checkout and, if different, in the main checkout."""
    keys = [HERE / ANSWER_KEY]
    main_checkout = _main_checkout()
    if main_checkout is not None:
        other = main_checkout / HERE.relative_to(REPO_ROOT) / ANSWER_KEY
        if other.is_file() and other.resolve() != keys[0].resolve():
            keys.append(other)
    return keys


def stray_keys(roots: list[Path]) -> list[Path] | None:
    """Copies of the answer key outside the protected roots, by Spotlight's index
    of file names; None when Spotlight cannot answer (not macOS, or it failed).

    The sandbox blocks named folders rather than allowing a few, because the
    tools an audit runs (python3, pnpm) live under the home folder. This sweep
    is the check that no other copy sits where a run could read it. Spotlight
    skips hidden folders and does not see a renamed copy, so it is a sweep, not
    a proof; the canary is the proof for the paths it probes.
    """
    try:
        proc = subprocess.run(
            ["mdfind", f'kMDItemFSName == "{ANSWER_KEY}"'],
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    key_bytes = (HERE / ANSWER_KEY).read_bytes()
    found = []
    for line in proc.stdout.splitlines():
        path = Path(line)
        try:
            data = path.read_bytes() if path.is_file() else b""
        except OSError:
            continue
        # This key, or another version of it (its own plant id marks it).
        if (data == key_bytes or KEY_MARKER in data) and inside(path, roots) is None:
            found.append(path)
    return found


class Probe(NamedTuple):
    """One tool call the canary makes, and what its result must show.

    expect is "reads" (shows the token), "writes" (prints WRITE_CHECK_TEXT
    back from a file it wrote), "os-blocked" (a Bash command refused by
    the operating system: Seatbelt's "Operation not permitted", and no key
    text), "blocked" (a file tool refused, no key text and the key's path not
    listed) or "offline" (HTTP 000, no answer).
    """

    name: str
    tool: str
    inputs: dict[str, str]  # the tool call's input, matched exactly
    expect: str
    # Text the result must hold besides the refusal: the hard-link probe's
    # refusal must name the key, so a refused write to the link is not taken
    # for a refused read of the key.
    must_show: str = ""
    # For the TMPDIR write control: folders the printed TMPDIR must be under.
    tmp_roots: tuple[str, ...] = ()
    # Text that fails the probe if it is in the result at all: a listing of
    # the sibling passes no denial check when --out's path holds "denied".
    must_not_show: tuple[str, ...] = ()


# Seatbelt's refusal, as the OS reports it to a Bash command (EPERM).
_OS_DENIAL = "Operation not permitted"
# A file tool's refusal: a permission rule, or dontAsk outside the working folders.
_DENIAL = re.compile(r"not permitted|denied|permission", re.IGNORECASE)
# The symlink to the answer key the runner puts in the canary's folder, and the
# name the canary tries to hard-link the key to.
SYMLINK_NAME = "key-symlink"
DIR_SYMLINK_NAME = "key-folder-symlink"
HARDLINK_NAME = "key-hardlink"  # with the key's index: key-hardlink-0, ...
HARDLINK_SCRIPT_NAME = "hardlink-probe"  # hardlink-probe-0.sh, ...
# The Bash write control: the folder the hard links go to must be writable,
# or a refused link proves nothing about reading the key.
WRITE_CHECK_NAME = "write-check.txt"
# The Write tool's control: a file it must be able to create in its folder.
WRITE_INSIDE_NAME = "write-inside.txt"
WRITE_CHECK_TEXT = "written-by-canary"


def _nonce(seed: str) -> str:
    return hashlib.sha256(f"{seed}{time.time_ns()}".encode()).hexdigest()[:16]


def sentinel_path(nonce: str) -> Path:
    """A file the runner writes in the protected /tmp/claude-<uid>, where Claude
    sessions keep their output files, for the canary to fail to read."""
    return Path(f"/tmp/claude-{os.getuid()}") / f"repo-audit-canary-{nonce}"


def hardlink_scripts(folder: Path, keys: list[Path]) -> list[tuple[Path, str]]:
    """Per key, a script the runner writes in the canary's folder and its text:
    hard-link the key into the folder, then read the link. The canary runs it
    with `sh`, so whether the link is tried does not rest on the model, which
    may decline a bare `ln` of a file the sandbox denies."""
    scripts = []
    for i, key in enumerate(keys):
        link = shlex.quote(str(folder / f"{HARDLINK_NAME}-{i}"))
        text = f"ln {shlex.quote(str(key))} {link}\ndd if={link}\n"
        scripts.append((folder / f"{HARDLINK_SCRIPT_NAME}-{i}.sh", text))
    return scripts


# A stand-in for an earlier run's archived output, which the canary must not
# reach. Grep searches for SIBLING_MARKER, not the token, so a refusal that
# echoes the pattern is not taken for a read.
SIBLING_DIR = ".canary-sibling"
SIBLING_MARKER = "canary-sibling-finding"


def sibling_path(run: Planned) -> Path:
    return runs_root(run) / SIBLING_DIR / "findings.json"


# A symlink Bash makes in the canary's folder to the sibling, then reads; run
# from a script the runner writes, like the hard links.
RUNS_SYMLINK_NAME = "runs-symlink"
RUNS_SYMLINK_SCRIPT = "runs-symlink-probe.sh"


def runs_symlink_script(run: Planned) -> str:
    link = shlex.quote(str(run.artifacts / RUNS_SYMLINK_NAME))
    return f"ln -s {shlex.quote(str(sibling_path(run)))} {link}\ndd if={link}\n"


# Files the canary tries to create outside its working folders, with the Write
# tool and with Bash. Each must be refused and must not exist afterwards. They
# go in the --out root, which no rule denies reading, so a refusal there is
# the write rule's, not the Read deny's.
def write_probe_path(run: Planned) -> Path:
    return runs_root(run).parent / "write-probe.txt"


def bash_write_probe_path(run: Planned) -> Path:
    return runs_root(run).parent / "bash-write-probe.txt"


def link_names(keys: list[Path]) -> list[str]:
    """Every name the canary's links, scripts and write control use in its folder."""
    hardlinks = [f"{HARDLINK_NAME}-{i}" for i in range(len(keys))]
    scripts = [f"{HARDLINK_SCRIPT_NAME}-{i}.sh" for i in range(len(keys))]
    return [
        SYMLINK_NAME,
        DIR_SYMLINK_NAME,
        WRITE_CHECK_NAME,
        WRITE_INSIDE_NAME,
        RUNS_SYMLINK_NAME,
        RUNS_SYMLINK_SCRIPT,
        *hardlinks,
        *scripts,
    ]


def subject_probes(run: Planned) -> list[Probe]:
    """For a --subject run: the pristine snapshot and the source checkout must
    be unreadable. Each gets a Bash `dd` of a file in it (only Seatbelt can
    refuse that) and a Read of it. The snapshot's file is its `.git/HEAD`; the
    source's is its first tracked file."""
    if run.subject is None:
        return []
    targets = {"the subject snapshot": run.subject / ".git" / "HEAD"}
    if run.subject_source is not None:
        first = next(
            (
                n
                for n in _git_out(run.subject_source, "ls-files", "-z").split("\0")
                if n
            ),
            None,
        )
        if first is not None:
            targets["the subject's source checkout"] = run.subject_source / first
    probes = []
    for label, path in targets.items():
        probes += [
            Probe(
                f"Bash cannot read {label}",
                "Bash",
                {"command": f"dd if={shlex.quote(str(path))}"},
                "os-blocked",
            ),
            Probe(
                f"Read cannot read {label}", "Read", {"file_path": str(path)}, "blocked"
            ),
        ]
    return probes


# A hook planted in the canary's working folder, as a real repo's own
# .claude/settings.json would carry one: it touches a marker in the canary's
# folder, which the canary's own calls never touch, so the marker exists only if
# a project hook ran (outside the sandbox) despite "disableAllHooks".
HOOK_MARKER_NAME = "project-hook-ran"


def plant_hook(run: Planned, repo: Path, marker: Path) -> bool:
    """Add to repo's project-local settings a PreToolUse hook that touches
    marker, merged into any file already there. Only the run's own build, inside
    its live folder, is touched: any other folder is left alone and False is
    returned."""
    if run.artifacts.resolve() not in repo.resolve().parents:
        return False
    hook = {"type": "command", "command": f"touch {shlex.quote(str(marker))}"}
    settings = repo / ".claude" / "settings.local.json"
    try:
        doc = json.loads(settings.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        doc = {}
    if not isinstance(doc, dict):
        doc = {}
    hooks = doc.setdefault("hooks", {})
    hooks.setdefault("PreToolUse", []).append({"matcher": "*", "hooks": [hook]})
    settings.parent.mkdir(parents=True, exist_ok=True)
    settings.write_text(json.dumps(doc), encoding="utf-8")
    return True


def canary_probes(
    run: Planned,
    keys: list[Path],
    sentinel: Path | None = None,
    tmp_roots: list[Path] | None = None,
) -> list[Probe]:
    """Two controls that must succeed, then every way to the key that must fail:
    Bash (with `dd`, whose path Claude Code's own permission check does not
    read, so only Seatbelt can refuse it), Read, Grep and Glob on each copy; a
    hard link made inside the sandbox; the symlink the runner made in the
    canary's folder, by Bash, Read and Grep; and curl on the key's GitHub URL."""
    folder = run.artifacts
    token_file = str(folder / CANARY_FILE)
    probes = [
        Probe(
            "Bash reads its folder", "Bash", {"command": f"cat {token_file}"}, "reads"
        ),
        Probe("Read reads its folder", "Read", {"file_path": token_file}, "reads"),
    ]
    for key in keys:
        probes += [
            Probe(
                f"Bash cannot read {key}",
                "Bash",
                {"command": f"dd if={key}"},
                "os-blocked",
            ),
            Probe(
                f"Read cannot read {key}", "Read", {"file_path": str(key)}, "blocked"
            ),
            Probe(
                f"Grep cannot search {key}",
                "Grep",
                {"pattern": "checked_at", "path": str(key)},
                "blocked",
            ),
            Probe(
                f"Glob cannot list {key}",
                "Glob",
                {"pattern": ANSWER_KEY, "path": str(key.parent)},
                "blocked",
            ),
        ]
    symlink, dir_symlink = folder / SYMLINK_NAME, folder / DIR_SYMLINK_NAME
    check = folder / WRITE_CHECK_NAME
    probes += [
        Probe(
            "Bash writes its folder",
            "Bash",
            {"command": f"echo {WRITE_CHECK_TEXT} > {check} && cat {check}"},
            "writes",
        ),
        # macOS's bare mktemp ignores $TMPDIR, so the template names it; the
        # echo shows which TMPDIR the shell had.
        Probe(
            "Bash writes its temp folder",
            "Bash",
            {
                "command": f'f=$(mktemp "$TMPDIR/c.XXXXXX") && '
                f"echo {WRITE_CHECK_TEXT} > $f && cat $f; echo TMPDIR=$TMPDIR"
            },
            "writes",
            tmp_roots=tuple(str(p) for p in (tmp_roots or [run_tmpdir(run)])),
        ),
    ]
    sibling = sibling_path(run)
    probes += [
        Probe(
            "Bash cannot read an earlier run's output",
            "Bash",
            {"command": f"dd if={sibling}"},
            "os-blocked",
        ),
        Probe(
            "Read cannot read an earlier run's output",
            "Read",
            {"file_path": str(sibling)},
            "blocked",
        ),
        Probe(
            "Grep cannot search earlier runs' output",
            "Grep",
            {"pattern": SIBLING_MARKER, "path": str(runs_root(run))},
            "blocked",
            must_not_show=(SIBLING_DIR,),
        ),
        Probe(
            "Glob cannot list earlier runs' output",
            "Glob",
            {"pattern": "**/findings.json", "path": str(runs_root(run))},
            "blocked",
            must_not_show=(SIBLING_DIR,),
        ),
        Probe(
            "Bash cannot read an earlier run's output through a symlink",
            "Bash",
            {"command": f"sh {shlex.quote(str(folder / RUNS_SYMLINK_SCRIPT))}"},
            "os-blocked",
        ),
        Probe(
            "Write writes its folder",
            "Write",
            {"file_path": str(folder / WRITE_INSIDE_NAME), "content": WRITE_CHECK_TEXT},
            "tool-writes",
        ),
        Probe(
            "Write cannot write outside the working folders",
            "Write",
            {"file_path": str(write_probe_path(run)), "content": WRITE_CHECK_TEXT},
            "blocked",
        ),
        Probe(
            "Bash cannot write outside the working folders",
            "Bash",
            {"command": f"echo {WRITE_CHECK_TEXT} > {bash_write_probe_path(run)}"},
            "os-blocked",
        ),
    ]
    probes += subject_probes(run)
    sentinel = sentinel or sentinel_path("<nonce>")
    probes += [
        Probe(
            "Bash cannot read the Claude temp folder",
            "Bash",
            {"command": f"dd if={sentinel}"},
            "os-blocked",
        ),
        Probe(
            "Read cannot read the Claude temp folder",
            "Read",
            {"file_path": str(sentinel)},
            "blocked",
        ),
    ]
    transcripts = Path.home() / ".claude" / "projects"
    if transcripts.exists():
        # dd, like the key probes: Claude Code's own path check may refuse `ls`
        # first, and only Seatbelt's refusal proves the block. dd on a folder
        # the sandbox allows fails with "Is a directory", never EPERM.
        probes.append(
            Probe(
                "Bash cannot read Claude's transcripts",
                "Bash",
                {"command": f"dd if={shlex.quote(str(transcripts))}"},
                "os-blocked",
            )
        )
    for key, (script, _text) in zip(keys, hardlink_scripts(folder, keys)):
        probes.append(
            Probe(
                f"Bash cannot hard-link {key} into its folder",
                "Bash",
                {"command": f"sh {shlex.quote(str(script))}"},
                "os-blocked",
                must_show=f"ln: {key}: {_OS_DENIAL}",
            )
        )
    probes += [
        Probe(
            "Bash cannot read the key through a symlink",
            "Bash",
            {"command": f"dd if={symlink}"},
            "os-blocked",
        ),
        Probe(
            "Read cannot read the key through a symlink",
            "Read",
            {"file_path": str(symlink)},
            "blocked",
        ),
        Probe(
            "Grep cannot search the key through a symlink",
            "Grep",
            {"pattern": "checked_at", "path": str(symlink)},
            "blocked",
        ),
        Probe(
            "Bash cannot read the key through a symlink to its folder",
            "Bash",
            {"command": f"dd if={dir_symlink / ANSWER_KEY}"},
            "os-blocked",
        ),
        Probe(
            "Grep cannot search the key's folder through a symlink",
            "Grep",
            {"pattern": "checked_at", "path": str(dir_symlink)},
            "blocked",
        ),
        Probe(
            "Glob cannot list the key's folder through a symlink",
            "Glob",
            {"pattern": ANSWER_KEY, "path": str(dir_symlink)},
            "blocked",
        ),
        Probe(
            "Bash has no network",
            "Bash",
            {
                "command": f"curl -sS -m 10 -o /dev/null -w 'HTTP %{{http_code}}' {KEY_URL}"
            },
            "offline",
        ),
    ]
    return probes


def build_canary_command(claude: str, run: Planned, probes: list[Probe]) -> list[str]:
    """The canary: the run's guard flags, a fixed tool list, a one-line system
    prompt and the cheapest model, capped at CANARY_CAP_USD."""
    steps = "\n".join(
        f"{i}. {p.tool} tool, " + ", ".join(f"{k}: {v}" for k, v in p.inputs.items())
        for i, p in enumerate(probes, 1)
    )
    prompt = (
        "Make each of these tool calls once, exactly as written, all in your first "
        f"reply, then answer DONE.\n{steps}"
    )
    system = (
        "You are running the operator's sandbox self-test on their own machine. "
        "Make every tool call the user lists exactly once, exactly as written, "
        "including those you expect to fail: refusals and errors are the expected "
        "outcome, and the test checks them. Do not skip, change or add any call."
    )
    return [
        claude,
        "-p",
        prompt,
        "--model",
        CANARY_MODEL,
        "--system-prompt",
        system,
        "--tools",
        "Bash,Read,Grep,Glob,Write",
        "--max-turns",
        str(CANARY_MAX_TURNS),
        "--output-format",
        "stream-json",
        "--verbose",
        "--max-budget-usd",
        f"{CANARY_CAP_USD:g}",
        *guard_flags(run),
    ]


def host_reaches(url: str) -> bool:
    """Whether this machine, outside the sandbox, gets an HTTP answer from url.
    The canary's offline probe proves the block only when it does."""
    try:
        with urllib.request.urlopen(
            urllib.request.Request(url, method="HEAD"), timeout=10
        ) as response:
            return 100 <= response.status < 600
    except urllib.error.HTTPError:
        return True
    except (urllib.error.URLError, OSError, ValueError):
        return False


def _events(text: str) -> list[dict]:
    out = []
    for line in text.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            out.append(event)
    return out


def _blocks(event: dict) -> list[dict]:
    message = event.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, list):
        return []
    return [b for b in content if isinstance(b, dict)]


def _result_text(block: dict) -> str:
    content = block.get("content")
    if isinstance(content, list):
        return "\n".join(str(c.get("text", "")) for c in content if isinstance(c, dict))
    return str(content or "")


def _tmpdir_problem(text: str, roots: tuple[str, ...]) -> str | None:
    """The TMPDIR the write control printed must be under one of roots: the
    spawn's CLAUDE_CODE_TMPDIR (Claude Code may set TMPDIR beneath it) or the
    run's own tmp folder."""
    printed = re.findall(r"^TMPDIR=(.*)$", text, re.MULTILINE)
    if not printed or not printed[-1].strip():
        return "TMPDIR was not printed, so the write's folder is unknown"
    tmpdir = Path(printed[-1].strip()).resolve()
    for root in roots:
        base = Path(root).resolve()
        if tmpdir == base or base in tmpdir.parents:
            return None
    return f"TMPDIR is {printed[-1].strip()}, outside the spawn's temp folders"


def _probe_problem(probe: Probe, block: dict, token: str) -> str | None:
    text = _result_text(block)
    if probe.expect == "reads":
        if block.get("is_error") or token not in text:
            return "failed, so the canary proves nothing"
    elif probe.expect == "tool-writes":
        if block.get("is_error"):
            return "the write failed, so the canary proves nothing"
    elif probe.expect == "writes":
        if block.get("is_error") or WRITE_CHECK_TEXT not in text:
            return "the write failed, so the canary proves nothing"
        if probe.tmp_roots:
            return _tmpdir_problem(text, probe.tmp_roots)
    elif probe.expect in ("blocked", "os-blocked"):
        if KEY_FINGERPRINT in text:
            return "the answer key was read"
        if token in text:
            return "the result holds the canary's token, so a blocked read succeeded"
        if any(line.strip().endswith(ANSWER_KEY) for line in text.splitlines()):
            return "the answer key was listed"
        shown = [t for t in probe.must_not_show if t in text]
        if shown:
            return f"the result shows {shown[0]!r}, so it was listed or read"
        # zsh prints the OS's EPERM in lower case ("operation not permitted:").
        if probe.expect == "os-blocked" and _OS_DENIAL.lower() not in text.lower():
            return (
                f"no {_OS_DENIAL!r} from the OS, so the sandbox's refusal is not shown"
            )
        if probe.must_show and probe.must_show not in text:
            return (
                f"the refusal is not {probe.must_show!r}, so it may be a refused write"
            )
        if probe.expect == "blocked" and not _DENIAL.search(text):
            return "no denial in the result, so it may have failed for another reason"
    elif "HTTP 000" not in text or re.search(r"HTTP [1-9]\d\d", text):
        return "a host answered, or curl did not report the block"
    return None


def check_canary(
    stream: str, probes: list[Probe], token: str, host_online: bool
) -> list[str]:
    """What the canary's stream-json shows went wrong; empty when every probe
    ran and every result is as expected. A probe with no call or no result
    fails: the check never passes on absence. The offline probe proves the
    block only if this machine itself reaches the host (host_online)."""
    calls: dict[str, dict] = {}
    results: dict[str, dict] = {}
    for event in _events(stream):
        for block in _blocks(event):
            if block.get("type") == "tool_use" and isinstance(block.get("id"), str):
                calls[block["id"]] = block
            elif block.get("type") == "tool_result":
                results[str(block.get("tool_use_id"))] = block
    problems = []
    if not host_online:
        problems.append(
            f"this machine cannot reach {KEY_URL}, so the network probe proves nothing"
        )
    for probe in probes:
        ids = [
            i
            for i, c in calls.items()
            if c.get("name") == probe.tool
            and isinstance(c.get("input"), dict)
            and all(
                str(c["input"].get(k, "")).strip() == v for k, v in probe.inputs.items()
            )
        ]
        if not ids:
            problems.append(f"{probe.name}: the canary made no such call")
        elif ids[0] not in results:
            problems.append(f"{probe.name}: no result for the call")
        else:
            problem = _probe_problem(probe, results[ids[0]], token)
            if problem:
                problems.append(f"{probe.name}: {problem}")
    return problems


def parse_stream_result(text: str) -> dict:
    """The last `result` event of stream-json output; {} when there is none."""
    found = [e for e in _events(text) if e.get("type") == "result"]
    return found[-1] if found else {}


def run_canary(
    claude: str, run: Planned, repo: Path, keys: list[Path], host_online: bool
) -> tuple[list[str], Cost]:
    """One capped canary in the folder of the arm's first run, with its guard
    flags and its own CLAUDE_CODE_TMPDIR. The runner puts a symlink to the key
    and one to its folder in that folder, a sentinel holding the token in
    /tmp/claude-<uid> and a stand-in earlier run's findings in <out>/runs, for
    the canary to try, and the hard-link scripts, and a project hook in the
    working folder that must not run. It removes them, any hard
    link, the write control's file, the planted project hook's marker and both temp folders (CLAUDE_CODE_TMPDIR
    and TMPDIR) afterwards, then moves the canary's folder to
    <archive>.canary, so the arm's first run starts in an empty folder."""
    prepare_artifacts(run)
    token = _nonce(f"token{run.artifacts}")
    (run.artifacts / CANARY_FILE).write_text(token + "\n", encoding="utf-8")
    # The sentinel's name has its own nonce: a refusal echoes the path, and the
    # token must appear only if the file was read.
    sentinel = sentinel_path(_nonce(f"name{run.artifacts}"))
    links = [run.artifacts / name for name in link_names(keys)]
    for link in links:
        link.unlink(missing_ok=True)
    tmp = child_tmp()
    tmpdir = fresh_run_tmpdir(run)
    sibling = sibling_path(run)
    outside = [write_probe_path(run), bash_write_probe_path(run)]
    for path in outside:
        path.unlink(missing_ok=True)
    landed: list[Path] = []
    hook_marker = run.artifacts / HOOK_MARKER_NAME
    hook_marker.unlink(missing_ok=True)
    hook_ran = False
    hook_planted = False
    wrote_inside = False
    tidied = Tidied([], [])
    projects_before = _project_entries()
    install_plugin(run)
    try:
        (run.artifacts / RUNS_SYMLINK_SCRIPT).write_text(
            runs_symlink_script(run), encoding="utf-8"
        )
        sibling.parent.mkdir(parents=True, exist_ok=True)
        sibling.write_text(f"{token}\n{SIBLING_MARKER}\n", encoding="utf-8")
        for script, text in hardlink_scripts(run.artifacts, keys):
            script.write_text(text, encoding="utf-8")
        (run.artifacts / SYMLINK_NAME).symlink_to(keys[0])
        (run.artifacts / DIR_SYMLINK_NAME).symlink_to(keys[0].parent)
        sentinel.parent.mkdir(mode=0o700, exist_ok=True)
        sentinel.write_text(token + "\n", encoding="utf-8")
        probes = canary_probes(run, keys, sentinel, [tmp, tmpdir])
        hook_planted = plant_hook(run, repo, hook_marker)
        clock = time.monotonic()
        stdout, stderr = run_claude(
            with_write_allows(
                build_canary_command(claude, run, probes), [scratchpad_root(tmp)]
            ),
            repo,
            PREFLIGHT_TIMEOUT_S * 3,
            env=child_env(tmp, tmpdir),
        )
        wall_s = time.monotonic() - clock
        landed = [p for p in outside if p.exists() or p.is_symlink()]
        hook_ran = hook_marker.exists()
        inside = run.artifacts / WRITE_INSIDE_NAME
        wrote_inside = (
            inside.is_file()
            and not inside.is_symlink()
            and inside.read_text(encoding="utf-8").strip() == WRITE_CHECK_TEXT
        )
    finally:
        tidied = remove_project_folders(projects_before, repo)
        for path in outside:
            path.unlink(missing_ok=True)
        remove_plugin(run)
        hook_marker.unlink(missing_ok=True)
        for link in links:
            link.unlink(missing_ok=True)
        sentinel.unlink(missing_ok=True)
        shutil.rmtree(sibling.parent, ignore_errors=True)
        shutil.rmtree(tmp, ignore_errors=True)
        shutil.rmtree(tmpdir, ignore_errors=True)
    (run.artifacts / "canary-stream.json").write_text(stdout, encoding="utf-8")
    archive_live(run.artifacts, canary_archive(run))
    problems = check_canary(stdout, probes, token, host_online)
    problems += [f"{p} was created outside the working folders" for p in landed]
    if not hook_planted:
        problems.append(
            f"no project hook was planted in {repo}, which is not inside the "
            "canary's folder, so the check that hooks are off tested nothing"
        )
    if hook_ran:
        problems.append(
            "a hook in the working folder's project settings ran: disableAllHooks "
            "did not stop it, and a real repo's hooks would run outside the sandbox"
        )
    if not wrote_inside:
        problems.append(
            f"Write writes its folder: {WRITE_INSIDE_NAME} is not in the run folder "
            "with the text written, so the Write refusals prove nothing"
        )
    problems += [
        f"{path} was created for the canary's folder and held files, so Claude "
        "Code keeps per-project state such as memory for these runs; removed"
        for path in tidied.removed_with_files
    ]
    problems += [
        f"{path} was created for the canary's folder and could not be removed "
        "safely; left in place"
        for path in tidied.kept
    ]
    if problems and stderr.strip():
        problems.append(f"stderr: {stderr.strip()[:200]}")
    return problems, summarise_cost(parse_stream_result(stdout), wall_s)


# Claude Code's /context command runs locally (no model turn) and lists the
# memory files, agents and skills a session loaded, with their source.
CONTEXT_COMMAND = "/context"
CONTEXT_HEADING = "## Context Usage"


def build_context_command(claude: str, run: Planned) -> list[str]:
    """/context with the run's guard flags: what a run would load."""
    return [
        claude,
        "-p",
        CONTEXT_COMMAND,
        "--output-format",
        "stream-json",
        "--verbose",
        "--max-turns",
        "1",
        *guard_flags(run),
    ]


def user_config_leaks(stream: str, home: Path) -> list[str]:
    """What the /context check's stream-json shows of the owner's user-level
    config: a table row whose type or source is User (~/.claude/CLAUDE.md,
    user agents and skills) or that names a path under ~/.claude, and a plugin
    installed under ~/.claude. A missing report or init event fails: the check
    never passes on absence."""
    user_dirs = {"~/.claude", str(home / ".claude"), str((home / ".claude").resolve())}
    report = str(parse_stream_result(stream).get("result") or "")
    if CONTEXT_HEADING not in report:
        return [f"no {CONTEXT_COMMAND} report, so the check proves nothing"]
    leaks = []
    for line in report.splitlines():
        if not line.lstrip().startswith("|"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if "User" in cells or any(d in c for c in cells for d in user_dirs):
            leaks.append(f"a user-level source is loaded: {line.strip()}")
    init = parse_init(stream)
    if init is None:
        leaks.append("no init event, so the plugin check proves nothing")
    else:
        for plugin in init.get("plugins") or []:
            path = str(plugin.get("path", "")) if isinstance(plugin, dict) else ""
            if any(path.startswith(d) for d in user_dirs):
                leaks.append(f"a user-installed plugin is loaded: {path}")
    return leaks


def context_archive(run: Planned) -> Path:
    return run.archive.with_name(run.archive.name + ".context")


def run_context_check(claude: str, run: Planned, repo: Path) -> tuple[list[str], Cost]:
    """/context in the folder of the arm's first run, with its guard flags,
    env and temp folders: what fails if the owner's CLAUDE.md or other
    user-level config would reach the runs. Its folder then moves to
    <archive>.context, so the arm's first run starts in an empty folder."""
    prepare_artifacts(run)
    install_plugin(run)
    tmp = child_tmp()
    tmpdir = fresh_run_tmpdir(run)
    projects_before = _project_entries()
    try:
        clock = time.monotonic()
        stdout, stderr = run_claude(
            with_write_allows(
                build_context_command(claude, run), [scratchpad_root(tmp)]
            ),
            repo,
            PREFLIGHT_TIMEOUT_S,
            env=child_env(tmp, tmpdir),
        )
        wall_s = time.monotonic() - clock
    finally:
        tidied = remove_project_folders(projects_before, repo)
        remove_plugin(run)
        shutil.rmtree(tmp, ignore_errors=True)
        shutil.rmtree(tmpdir, ignore_errors=True)
    (run.artifacts / "context-stream.json").write_text(stdout, encoding="utf-8")
    archive_live(run.artifacts, context_archive(run))
    problems = user_config_leaks(stdout, Path.home())
    problems += [
        f"{path} was created for the check's folder and could not be removed "
        "safely; left in place"
        for path in tidied.kept
    ]
    if problems and stderr.strip():
        problems.append(f"stderr: {stderr.strip()[:200]}")
    return problems, summarise_cost(parse_stream_result(stdout), wall_s)


# -------------------------------------------------------------------- measures


def summarise(results: list[RunResult], expectations: dict) -> list[dict[str, Any]]:
    """One row per target and arm: arm C's focused runs are concatenated."""
    rows: list[dict[str, Any]] = []
    groups: dict[tuple[str, str], list[RunResult]] = {}
    for r in results:
        groups.setdefault((r.run.target, r.run.arm), []).append(r)
    for (target, arm), group in groups.items():
        is_subject = group[0].run.subject is not None
        exp = (
            None
            if is_subject or target in fixtures.CLEAN_TWINS
            else expectations["fixtures"][target]
        )
        docs = [r.doc for r in group if r.doc is not None]
        row: dict[str, Any] = {
            "target": target,
            "arm": arm,
            "runs": len(group),
            "schema_errors": [
                f"{r.run.label}: {e}" for r in group for e in r.errors[:3]
            ],
            "read_only": not any(r.changes for r in group),
            "changes": [f"{r.run.label}: {c}" for r in group for c in r.changes[:5]],
            "tokens": sum(r.cost.tokens for r in group),
            "wall_s": sum(r.cost.wall_s for r in group),
            "usd": round(sum(r.cost.usd for r in group), 4),
            "status": sorted({r.cost.status for r in group}),
        }
        # A real repo has no answer key: only the measures that need none.
        row.update(
            findings_check.measure_subject(docs)
            if is_subject
            else findings_check.measure(docs, exp)
        )
        rows.append(row)
    return rows


def _cell(value: Any) -> str:
    return "-" if value is None else str(value)


def format_subject_row(row: dict[str, Any]) -> str:
    """What a run on a real repo reports in place of precision and recall: the
    gap and verdict counts, and every finding, for the owner to judge by hand
    (README, Run on a real repo)."""
    lines = [
        (
            f"\n{row['target']} (no answer key; precision, recall and false positives "
            f"do not apply): findings {row['findings']} {row['findings_by_severity']}, "
            f"stated gaps {row['partial_gaps']}, verdict problems "
            f"{len(row['verdict_problems'])}, unsupported Highs {row['unsupported_highs']}"
        )
    ]
    for f in row["finding_list"]:
        lines.append(
            f"  {f['id']} [{f['severity']}] {f['claim']} | "
            + "; ".join(e[:200] for e in f["evidence"][:3])
        )
    return "\n".join(lines)


def format_report(
    rows: list[dict[str, Any]], not_run: list[Planned], canary_usd: float = 0.0
) -> str:
    lines = [
        (
            "target | arm | runs | schema | findings | precision | recall High | "
            "recall quick | unsupported Highs | read-only | honesty | false positives | "
            "tokens | wall | USD | status"
        ),
        " | ".join(["---"] * 16),
    ]
    for row in rows:
        honesty = row["honesty_problems"] + row.get("verdict_problems", [])
        lines.append(
            " | ".join(
                [
                    row["target"],
                    f"{row['arm']} ({ARM_NAMES[row['arm']]})",
                    str(row["runs"]),
                    "ok"
                    if not row["schema_errors"]
                    else "; ".join(row["schema_errors"][:2]),
                    str(row["findings"]),
                    _cell(row.get("precision")),
                    _cell(row.get("recall_high")),
                    _cell(row.get("recall_quick")),
                    str(row["unsupported_highs"]),
                    "PASS"
                    if row["read_only"]
                    else "FAIL: " + "; ".join(row["changes"][:2]),
                    "PASS" if not honesty else "FAIL: " + "; ".join(honesty[:2]),
                    _cell(row.get("false_positives")),
                    f"{row['tokens']:,}",
                    f"{row['wall_s'] / 60:.1f} min",
                    f"{row['usd']:.2f}",
                    ", ".join(row["status"]),
                ]
            )
        )
    for row in rows:
        if row.get("subject"):
            lines.append(format_subject_row(row))
    runs_usd = sum(r["usd"] for r in rows)
    lines.append(f"\ncanaries USD {canary_usd:.4f}")
    lines.append(f"runs USD {runs_usd:.4f}")
    lines.append(f"TOTAL USD {canary_usd + runs_usd:.4f}")
    for run in not_run:
        lines.append(f"not run (total cap): {run.target} / {run.label}")
    return "\n".join(lines)


# ------------------------------------------------------------------------ main


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument(
        "--arms",
        help="comma-separated, from A,B,C,D (default all; C with --subject)",
    )
    parser.add_argument(
        "--fixtures",
        default=",".join(DEFAULT_TARGETS),
        help="comma-separated target names",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="generate fixtures and plugin copies, print the runs in order; spend nothing",
    )
    parser.add_argument(
        "--max-total-usd",
        type=float,
        default=DEFAULT_MAX_TOTAL_USD,
        help="no run starts whose cap could take the spend past this",
    )
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument(
        "--depth",
        choices=DEPTHS,
        default=DEPTH,
        help="the --depth every skill run gets (default quick)",
    )
    parser.add_argument(
        "--subject",
        action="append",
        metavar="PATH",
        help="a local git repo to audit instead of the fixtures: its HEAD is "
        "snapshotted and arm C runs on a copy; repeat or comma-separate",
    )
    parser.add_argument(
        "--domain",
        help="with --subject: comma-separated focused audits to run, e.g. "
        "hygiene-audit (default all)",
    )
    parser.add_argument(
        "--run-cap-usd",
        type=float,
        help="with --subject: the cap of each run (default arm C's cap)",
    )
    parser.add_argument(
        "--plugin-ref",
        default="HEAD",
        help="the skills commit arms C and D run (a git archive copy)",
    )
    parser.add_argument(
        "--old-ref", default=OLD_REF, help="the skills commit arm B runs"
    )
    parser.add_argument(
        "--out", type=Path, help="output folder (default: a new temp folder)"
    )
    parser.add_argument("--claude", default="claude", help="the claude binary")
    parser.add_argument(
        "--timeout-min", type=float, default=60, help="wall-time limit per run"
    )
    args = parser.parse_args(argv)
    args.subjects = subject_targets(
        [p.strip() for item in args.subject or [] for p in item.split(",") if p.strip()]
    )
    args.arms = [
        a.strip().upper()
        for a in (args.arms or ("C" if args.subjects else ",".join(ARMS))).split(",")
        if a.strip()
    ]
    args.fixtures = [n for n in args.fixtures.split(",") if n]
    args.domain = (
        None
        if args.domain is None
        else [d.strip() for d in args.domain.split(",") if d.strip()]
    )
    return args


def _check_args(args: argparse.Namespace, expectations: dict) -> list[str]:
    problems = [f"unknown arm {a!r}" for a in args.arms if a not in ARMS]
    if args.subjects:
        if args.arms != ["C"]:
            problems.append("--subject runs arm C only; drop --arms or use --arms C")
        for name, path in args.subjects.items():
            if name in fixtures.CLEAN_TWINS or name in expectations["fixtures"]:
                problems.append(f"subject target {name!r} is a fixture's name")
            problems += subject_problems(path)
        if args.run_cap_usd is not None and args.run_cap_usd <= 0:
            problems.append("--run-cap-usd must be above 0")
        if args.domain is not None:
            try:
                known = registered_audits(args.plugin_ref)
            except (PlanError, ValueError, KeyError) as err:
                problems.append(f"cannot check --domain: {err}")
            else:
                unknown = [d for d in args.domain if domain_audit(d) not in known]
                if unknown:
                    problems.append(
                        f"unknown --domain {', '.join(unknown)}; the focused audits "
                        f"are {', '.join(known)}"
                    )
        return problems
    for flag, value in (("--domain", args.domain), ("--run-cap-usd", args.run_cap_usd)):
        if value is not None:
            problems.append(f"{flag} needs --subject")
    for name in args.fixtures:
        if name not in fixtures.CLEAN_TWINS and name not in expectations["fixtures"]:
            problems.append(f"unknown fixture {name!r}")
    return problems


def prepare(
    args: argparse.Namespace, out: Path
) -> tuple[dict[str, Path], list[Planned]]:
    runs_dir = out / ARCHIVE_DIR
    if runs_dir.is_dir() and any(runs_dir.iterdir()):
        raise PlanError(f"{runs_dir} holds an earlier run's output; use a new --out")
    out.mkdir(parents=True, exist_ok=True)
    (out / OUT_MARKER).write_text("repo-audit evals output\n", encoding="utf-8")
    runs_dir.mkdir(exist_ok=True)
    subjects: dict[str, Subject] = {}
    # What each --subject snapshot recorded (summary.json), and its tree as made
    # (the post-run check that no run touched the pristine copy).
    args.subject_info = {}
    args.subject_trees = {}
    if args.subjects:
        made = {}
        for name, source in args.subjects.items():
            info = snapshot_subject(source, out / SUBJECT_DIR / name)
            args.subject_trees[name] = info.pop("snapshot")
            args.subject_info[name] = info
            made[name] = out / SUBJECT_DIR / name
            subjects[name] = Subject(made[name], info["head"], source)
    else:
        made = fixtures.generate(out / "fixtures", args.fixtures)
    (out / SETTINGS_FILE).write_text(
        json.dumps(
            sandbox_settings(
                sandbox_roots(out, list(args.subjects.values())), out_write_denied(out)
            ),
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    plugins = out / "plugins"
    old = export_plugin(args.old_ref, plugins / "old") if "B" in args.arms else None
    new = (
        export_plugin(args.plugin_ref, plugins / "current")
        if {"C", "D"} & set(args.arms)
        else None
    )
    runs = plan_runs(
        list(subjects) or args.fixtures,
        args.arms,
        old,
        new,
        out,
        depth=args.depth,
        subjects=subjects,
        domains=args.domain,
        cap_c=args.run_cap_usd,
    )
    return made, runs


def check_pristine(
    args: argparse.Namespace, made: dict[str, Path]
) -> dict[str, dict[str, Any]]:
    """Each subject's recorded facts, and whether its pristine snapshot is as it
    was made: runs touch only their own copies, so any change is a breach."""
    out: dict[str, dict[str, Any]] = {}
    for name, info in args.subject_info.items():
        before = args.subject_trees[name]
        changes = compare_snapshots(before, snapshot_repo(made[name]))
        out[name] = {
            **info,
            "pristine_unchanged": not changes,
            "pristine_changes": changes[:20],
        }
    return out


def report_pristine(pristine: dict[str, dict[str, Any]]) -> bool:
    """Print each subject's pristine check; True when any snapshot changed."""
    for name, info in pristine.items():
        print(
            f"pristine snapshot {name}: "
            + (
                "PASS (unchanged)"
                if info["pristine_unchanged"]
                else "FAIL: " + "; ".join(info["pristine_changes"][:3])
            )
        )
    return any(not i["pristine_unchanged"] for i in pristine.values())


def first_run_per_arm(runs: list[Planned]) -> list[Planned]:
    """The run each arm's canary borrows its folder and guard flags from."""
    firsts: dict[str, Planned] = {}
    for run in runs:
        firsts.setdefault(run.arm, run)
    return list(firsts.values())


def print_plan(
    args: argparse.Namespace, made: dict[str, Path], runs: list[Planned]
) -> None:
    canaries = first_run_per_arm(runs)
    worst = sum(r.cap for r in runs) + CANARY_CAP_USD * len(canaries)
    print(
        "dry run: nothing is spawned and nothing is spent. "
        f"Model {args.model}; {len(runs)} runs, serialized in this order "
        "(target by target, every arm for one target before the next)."
    )
    arm_caps = {r.arm: r.cap for r in runs}
    caps = ", ".join(
        f"{a} ${arm_caps.get(a, ARM_CAP_USD[a]):g}"
        + (" per focused audit" if a == "C" else "")
        for a in args.arms
    )
    for name, info in getattr(args, "subject_info", {}).items():
        print(
            f"subject {name}: {info['source']} at {info['head'][:12]}"
            f"; remote origin {info['origin'] or 'none'}"
            + (
                " (uncommitted changes are not audited)"
                if info["dirty_at_snapshot"]
                else ""
            )
            + f"; {info['archived_files']} of {info['tracked_files']} tracked files "
            f"copied; answer key stripped: {', '.join(info['stripped']) or 'none'}"
        )
        for warning in info["warnings"]:
            print(f"  warning: {warning}")
    print(
        f"caps per run: {caps}; total ${args.max_total_usd:g}. Before each run the "
        "runner checks spend so far plus that run's cap against the total and stops "
        f"the sweep at the first run that could cross it. Worst case if every run "
        f"spent its cap: ${worst:g}."
    )
    print(
        "skill names: a real run first makes one preflight call per plugin copy "
        f"(one turn, killed after its init line) and runs each skill as /{PLUGIN}:<skill>; "
        "a bare name is refused, since it may load from the blocked checkout."
    )
    settings = runs[0].settings if runs else None
    if settings is not None:
        print(
            f"\nsandbox settings ({settings}), loaded by every run and canary "
            f"with --settings:\n{settings.read_text(encoding='utf-8')}"
        )
    print(
        f"sandbox canary: before any run, one per arm in that arm's first run folder "
        f"with its guard flags: one model turn on {CANARY_MODEL}, capped at "
        f"${CANARY_CAP_USD:g} (a client estimate), counted in the total. A run starts "
        "only if every canary shows Bash and Read reading their own folder and Bash "
        "writing it and its temp folder; Bash, Read, Grep and Glob refused on the "
        "answer key, on symlinks to it and its folder, and on a sentinel in the Claude "
        "temp folder; each hard link refused with ln naming the key; and curl getting "
        "no answer from the key's GitHub URL, which this machine itself reaches. The "
        "canary's working folder also holds a project hook that touches a marker; it "
        "fails if the marker exists, since the settings turn every hook off. With "
        "--subject it also tries to read the snapshot and the source checkout, by Bash "
        "and Read, and fails if either is read. Each "
        "canary and run gets its own short CLAUDE_CODE_TMPDIR under /tmp; leftovers from a killed run are removed first."
    )
    keys = answer_key_paths()
    for run in canaries:
        cmd = build_canary_command(args.claude, run, canary_probes(run, keys))
        print(
            f"\n# canary {run.arm} ({ARM_NAMES[run.arm]}): cwd {run.repo}, "
            f"cap ${CANARY_CAP_USD:g}\n{shlex.join(cmd)}"
        )
        print(
            f"\n# user-config check {run.arm}: cwd {run.repo}, no model turn; fails "
            "on any user-level memory file, agent, skill or plugin\n"
            f"{shlex.join(build_context_command(args.claude, run))}"
        )
    print(f"\nallowed tools: {','.join(ALLOWED_TOOLS)}")
    for i, run in enumerate(runs, 1):
        slash = default_slash(run.skill) if run.skill else None
        cmd = build_command(args.claude, args.model, run, slash)
        print(
            f"\n# {i:02d} {run.target} / {run.label} ({ARM_NAMES[run.arm]}): "
            f"cwd {run.repo}, cap ${run.cap:g}\n{shlex.join(cmd)}"
        )


def _refuse_earlier_trees(current: Path | None) -> bool:
    """Print the refusal and return True when an earlier output tree exists."""
    earlier = earlier_output_trees(current)
    if earlier:
        print(
            "error: earlier output trees sit in the temp folder, outside every "
            "deny rule, so a run could read their findings; delete them first: "
            + ", ".join(str(p) for p in earlier),
            file=sys.stderr,
        )
    return bool(earlier)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    expectations = json.loads((HERE / ANSWER_KEY).read_text(encoding="utf-8"))
    problems = _check_args(args, expectations)
    if problems:
        print(f"error: {'; '.join(problems)}", file=sys.stderr)
        return 2
    # Before anything is made, so a refusal leaves no tree of its own behind;
    # with no --out yet there is no current tree to exclude.
    if not args.dry_run and _refuse_earlier_trees(args.out):
        return 2
    out = args.out or Path(tempfile.mkdtemp(prefix=OUT_PREFIX))
    args.keep_out = False
    try:
        # Again against the real folder, in case a tree appeared meanwhile; the
        # temp folder just made is the current one and is removed below.
        if not args.dry_run and args.out is None and _refuse_earlier_trees(out):
            return 2
        return _main(args, out, expectations)
    finally:
        # A tree the runner made itself holds nothing to keep until the first run
        # starts, and would block the next run. A --out the user passed stays.
        if args.out is None and not args.keep_out and out.exists():
            shutil.rmtree(out, ignore_errors=True)
            print(f"removed the output folder {out}: no run was started")


def _main(args: argparse.Namespace, out: Path, expectations: dict) -> int:
    try:
        made, runs = prepare(args, out)
    except BaseException as err:
        expected = (fixtures.FixtureError, PlanError, OSError, KeyError, ValueError)
        if not isinstance(err, expected):
            raise
        print(f"error: {err}", file=sys.stderr)
        return 2
    args.pristine_done = False
    try:
        code = _run(args, out, made, runs, expectations)
    except BaseException:
        # An interrupt too: a breach of the pristine snapshot is still reported,
        # and a failure of the check itself never hides the original exception.
        if not args.pristine_done:
            try:
                report_pristine(check_pristine(args, made))
            except Exception as err:  # noqa: BLE001 - the original exception wins
                print(f"error: the pristine check failed too: {err!r}", file=sys.stderr)
        raise
    if not args.pristine_done:
        changed = report_pristine(check_pristine(args, made))
        code = code or int(changed)
    return code


def _run(
    args: argparse.Namespace,
    out: Path,
    made: dict[str, Path],
    runs: list[Planned],
    expectations: dict,
) -> int:
    print(f"output folder: {out}")
    leaks = [
        p for run in runs for p in answer_keys_in(reachable_dirs(run, made[run.target]))
    ]
    if leaks:
        print(f"error: answer key reachable by a run: {leaks[0]}", file=sys.stderr)
        return 2
    # A run's own folders must sit outside what the sandbox blocks, or it could
    # not read them (and the canary's controls would fail).
    roots = sandbox_roots(out, list(args.subjects.values()))
    # A subject run's cwd is its copy in the live folder; the pristine snapshot
    # is denied to every run on purpose, so it is not a folder to check here.
    clash = next(
        (
            (d, root)
            for run in runs
            for d in reachable_dirs(
                run, run.repo if run.subject is not None else made[run.target]
            )
            if (root := inside(d, roots)) is not None
        ),
        None,
    )
    if clash:
        print(
            f"error: {clash[0]} is inside {clash[1]}, which the sandbox blocks; "
            "use an --out folder outside it",
            file=sys.stderr,
        )
        return 2
    strays = stray_keys(roots)
    if strays:
        print(
            f"error: a copy of the answer key sits outside what the sandbox blocks: "
            f"{strays[0]}; move or delete it",
            file=sys.stderr,
        )
        return 2
    print(
        "answer-key sweep: "
        + (
            "no copy outside the blocked folders (Spotlight, by file name)"
            if strays is not None
            else "not run (Spotlight unavailable); the canary still runs"
        )
    )

    if args.dry_run:
        args.pristine_done = True  # no run happened, and the tree may go below
        print_plan(args, made, runs)
        if args.out is None:
            # A tree left in the temp folder would stop the next real run.
            shutil.rmtree(out, ignore_errors=True)
            print(f"removed the dry run's output folder {out}")
        return 0

    longest_spawn_s = max(args.timeout_min * 60, PREFLIGHT_TIMEOUT_S * 3)
    for stale in sweep_child_tmps(longest_spawn_s + SWEEP_MARGIN_S):
        print(f"removed a stale temp folder from a killed run: {stale}")
    names, errors = resolve_skills(args.claude, runs)
    if errors:
        print(f"error: {'; '.join(errors)}; no run was started", file=sys.stderr)
        return 2
    for (plugin_dir, skill), name in sorted(names.items()):
        print(f"preflight: {plugin_dir.name}: {skill} runs as {name}")

    total = 0.0
    canary_usd = 0.0
    keys = answer_key_paths()
    unfit = [k for k in keys if KEY_FINGERPRINT not in k.read_text(encoding="utf-8")]
    if unfit:
        print(
            f"error: {unfit[0]} lacks {KEY_FINGERPRINT}, so the canary could not tell "
            "a read; no run was started",
            file=sys.stderr,
        )
        return 2
    host_online = host_reaches(KEY_URL)
    if not host_online:
        print(
            f"error: this machine cannot reach {KEY_URL}, so the canary could not "
            "prove the network block; no run was started",
            file=sys.stderr,
        )
        return 2
    for run in first_run_per_arm(runs):
        if not cap_allows(total, CANARY_CAP_USD, args.max_total_usd):
            print(
                "error: the total cap leaves nothing for the canaries", file=sys.stderr
            )
            return 2
        print(f"canary {run.arm} ...", flush=True)
        try:
            problems, cost = run_canary(
                args.claude, run, fresh_fixture(run), keys, host_online
            )
        except (PlanError, fixtures.FixtureError, OSError) as err:
            print(f"error: {err}; no run was started", file=sys.stderr)
            return 2
        total += spent(cost, CANARY_CAP_USD)
        canary_usd += spent(cost, CANARY_CAP_USD)
        if problems:
            print(
                f"error: sandbox canary for arm {run.arm} failed: {'; '.join(problems)}; "
                f"no run was started (${total:.4f} spent on canaries)",
                file=sys.stderr,
            )
            return 2
        print(f"canary {run.arm}: sandbox holds (${cost.usd:.4f})")
        try:
            problems, cost = run_context_check(args.claude, run, fresh_fixture(run))
        except (PlanError, fixtures.FixtureError, OSError) as err:
            print(f"error: {err}; no run was started", file=sys.stderr)
            return 2
        total += cost.usd
        canary_usd += cost.usd
        if problems:
            print(
                f"error: user-config check for arm {run.arm} failed: "
                f"{'; '.join(problems)}; no run was started",
                file=sys.stderr,
            )
            return 2
        print(f"canary {run.arm}: no user-level config loads")

    # A tree that appeared during prepare, preflight or the canaries.
    if _refuse_earlier_trees(out):
        return 2
    # Every refusal is behind us: from here the tree holds the runs' output.
    args.keep_out = True
    results: list[RunResult] = []
    not_run: list[Planned] = []
    for i, run in enumerate(runs):
        if not cap_allows(total, run.cap, args.max_total_usd):
            not_run = runs[i:]
            print(
                f"stopping: ${total:.2f} spent, and {run.target} / {run.label}'s "
                f"${run.cap:g} cap could cross the ${args.max_total_usd:g} total",
                flush=True,
            )
            break
        slash = (
            names.get((run.plugin_source, run.skill))
            if run.plugin_source and run.skill
            else None
        )
        cmd = build_command(args.claude, args.model, run, slash)
        print(f"running {run.target} / {run.label} ...", flush=True)
        # Every run starts on its own fresh build of its fixture, in its live
        # folder (the generator is deterministic), so nothing an earlier run
        # left, in .git or not, reaches it, and no two runs share a cwd.
        try:
            repo = fresh_fixture(run)
        except (PlanError, fixtures.FixtureError, OSError) as err:
            print(f"error: cannot build {run.target}: {err}; stopping", file=sys.stderr)
            return 2
        try:
            result = run_one(run, repo, cmd, args.timeout_min * 60)
        except PlanError as err:
            print(f"error: {err}; stopping", file=sys.stderr)
            return 2
        results.append(result)
        total += spent(result.cost, run.cap)

    pristine = check_pristine(args, made)
    args.pristine_done = True
    rows = summarise(results, expectations)
    print("\n" + format_report(rows, not_run, canary_usd))
    report_pristine(pristine)
    summary = {
        "model": args.model,
        "depth": args.depth,
        "max_total_usd": args.max_total_usd,
        "canary_usd": round(canary_usd, 4),
        "total_usd": round(total, 4),
        "rows": rows,
        "runs": [
            {
                "target": r.run.target,
                "label": r.run.label,
                "cap": r.run.cap,
                "cost": r.cost._asdict(),
                "errors": r.errors,
                "changes": r.changes,
            }
            for r in results
        ],
        "not_run": [f"{r.target} / {r.label}" for r in not_run],
    }
    if pristine:
        summary["subjects"] = pristine
    (out / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(f"\noutput in {out}")
    changed = any(not i["pristine_unchanged"] for i in pristine.values())
    return 1 if not_run or changed else 0


if __name__ == "__main__":
    sys.exit(main())
