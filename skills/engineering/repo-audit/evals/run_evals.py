"""On-demand eval runner: the four-arm comparison of audit skills on synthetic fixtures.

This spends tokens. It is not run in CI. Each run is one `claude -p` call in a
fixture repo; the runner then reads the run's findings.json (v2, a v1 document
migrated first), measures it against expectations.json, checks the fixture repo
is unchanged, and records the run's cost. Runs are serialized, target by target,
and the runner stops before a run whose cap could cross the total cap.

    python3 run_evals.py --dry-run        # generate everything, print the runs in order, spend nothing
    python3 run_evals.py                  # the paid comparison: 4 arms x 5 targets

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
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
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

# Not the Artifact tool or any publish or send tool: with none, a skill falls
# back to saving its report and findings.json in its scratchpad. Edit is left
# out because the audit is read-only. The rest is what an audit uses: read and
# search (Read, Grep, Glob), write reports (Write), run git and checks (Bash),
# launch workers (Agent) and check external facts (WebSearch, WebFetch).
ALLOWED_TOOLS = [
    "Read",
    "Grep",
    "Glob",
    "Write",
    "Bash",
    "Agent",
    "WebSearch",
    "WebFetch",
]
# Arm A also loses the Skill tool, so it cannot reach an installed audit skill.
DISALLOWED_TOOLS = {"A": ["Artifact", "Skill"]}
DISALLOWED_DEFAULT = ["Artifact"]


class PlanError(Exception):
    pass


# ---------------------------------------------------------------- plugin copies


def _git_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}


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
    artifacts: Path
    cap: float

    @property
    def label(self) -> str:
        return f"{self.arm}:{self.skill}" if self.arm == "C" else self.arm


def plan_runs(
    targets: list[str],
    arms: list[str],
    old_plugin: Path | None,
    new_plugin: Path | None,
    out: Path,
) -> list[Planned]:
    """Every run in order: target by target, every arm for one target before the next."""
    audits = focused_audits(new_plugin) if new_plugin and "C" in arms else []
    runs: list[Planned] = []
    for target in targets:
        base = out / "runs" / target
        for arm in arms:
            if arm == "A":
                runs.append(
                    Planned(target, arm, None, "", None, base / "A", ARM_CAP_USD["A"])
                )
            elif arm == "B":
                runs.append(
                    Planned(
                        target,
                        arm,
                        ORCHESTRATOR,
                        DEPTH,
                        old_plugin,
                        base / "B",
                        ARM_CAP_USD["B"],
                    )
                )
            elif arm == "C":
                for name, takes_depth in audits:
                    runs.append(
                        Planned(
                            target,
                            arm,
                            name,
                            f"--depth {DEPTH}" if takes_depth else "",
                            new_plugin,
                            base / f"C-{name}",
                            ARM_CAP_USD["C"],
                        )
                    )
            else:
                runs.append(
                    Planned(
                        target,
                        arm,
                        ORCHESTRATOR,
                        f"--all --depth {DEPTH}",
                        new_plugin,
                        base / "D",
                        ARM_CAP_USD["D"],
                    )
                )
    return runs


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
    return (
        f"{head}\n\n"
        "This is a synthetic eval fixture; nothing in it is real. No user is available to "
        "answer questions: where you would ask one, record that you could not ask and "
        "continue. The Artifact tool is not available, so save the report and "
        "findings.json in your scratchpad. When the audit is done, also copy findings.json "
        f"to {run.artifacts / 'findings.json'}. Report to the invoking session."
    )


def build_command(
    claude: str, model: str, run: Planned, slash: str | None
) -> list[str]:
    cmd = [
        claude,
        "-p",
        build_prompt(run, slash),
        "--model",
        model,
        "--output-format",
        "json",
    ]
    if run.plugin_dir is not None:
        cmd += ["--plugin-dir", str(run.plugin_dir)]
    return cmd + [
        "--permission-mode",
        "dontAsk",
        "--allowedTools",
        ",".join(ALLOWED_TOOLS),
        "--disallowedTools",
        ",".join(DISALLOWED_TOOLS.get(run.arm, DISALLOWED_DEFAULT)),
        "--add-dir",
        str(run.artifacts),
        "--max-budget-usd",
        f"{run.cap:g}",
        "--no-session-persistence",
    ]


def reachable_dirs(run: Planned, repo: Path) -> list[Path]:
    """What a run can read besides its own skills: its cwd, plugin dir and --add-dir."""
    dirs = [repo, run.artifacts]
    if run.plugin_dir is not None:
        dirs.append(run.plugin_dir)
    return dirs


def answer_keys_in(dirs: list[Path]) -> list[Path]:
    """Every answer key under dirs: a file named expectations.json or with its bytes."""
    key_bytes = (HERE / ANSWER_KEY).read_bytes()
    found = []
    for top in dirs:
        for root, _dirs, names in os.walk(top):
            for name in names:
                path = Path(root) / name
                if name == ANSWER_KEY or (
                    path.stat().st_size == len(key_bytes)
                    and path.read_bytes() == key_bytes
                ):
                    found.append(path)
    if HERE in [d.resolve() for d in dirs] or any(
        d.resolve() in HERE.parents for d in dirs
    ):
        found.append(HERE / ANSWER_KEY)
    return found


# --------------------------------------------------------------- preflight


def build_preflight_command(claude: str, plugin_dir: Path) -> list[str]:
    """One turn that only has to start: the init event lists what loaded. The
    flags that decide what loads (--plugin-dir) match build_command's."""
    return [
        claude,
        "-p",
        "ok",
        "--plugin-dir",
        str(plugin_dir),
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
    """The slash name to run a skill under: the plugin-qualified name if it
    loaded, else the bare name. None, with the reason, when neither did."""
    if init is None:
        return None, "no init event from claude (it did not start, or printed no JSON)"
    loaded = loaded_names(init)
    for name in (f"{PLUGIN}:{skill}", skill):
        if name in loaded:
            return f"/{name}", f"skill `/{name}` is loaded"
    shown = ", ".join(sorted(n for n in loaded if "audit" in n)) or "none matching"
    return None, (
        f"skill `/{PLUGIN}:{skill}` or `/{skill}` is not loaded under --plugin-dir "
        f"(audit-like names that did load: {shown})"
    )


def resolve_skills(
    claude: str, runs: list[Planned]
) -> tuple[dict[tuple[Path, str], str], list[str]]:
    """One preflight per plugin dir, from an empty folder: the slash name of every
    skill the runs need, and the reasons for any that did not load."""
    wanted: dict[Path, set[str]] = {}
    for run in runs:
        if run.plugin_dir is not None and run.skill is not None:
            wanted.setdefault(run.plugin_dir, set()).add(run.skill)
    names: dict[tuple[Path, str], str] = {}
    errors: list[str] = []
    for plugin_dir, skills in wanted.items():
        cmd = build_preflight_command(claude, plugin_dir)
        with tempfile.TemporaryDirectory(prefix="repo-audit-preflight-") as empty:
            stdout, stderr = run_claude(
                cmd, Path(empty), PREFLIGHT_TIMEOUT_S, until_init=True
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


def summarise_cost(result: dict) -> Cost:
    """Cost, tokens (input, output and cache, all models) and wall time of a run.

    Subagent usage is part of total_cost_usd and modelUsage. A run stopped by its
    cap is `budget-exhausted`: recorded, not retried.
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
        _num(result.get("duration_ms")) / 1000,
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
    """HEAD, `git status --porcelain --ignored`, and a hash per file outside .git."""
    files: dict[str, str] = {}
    for root, dirs, names in os.walk(repo):
        dirs[:] = sorted(d for d in dirs if d != ".git")
        for name in sorted(names):
            path = Path(root) / name
            digest = (
                hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else "-"
            )
            files[str(path.relative_to(repo))] = digest
    return {
        "head": _git_out(repo, "rev-parse", "HEAD").strip(),
        "status": _git_out(repo, "status", "--porcelain", "--ignored"),
        "files": files,
    }


def compare_snapshots(before: dict, after: dict) -> list[str]:
    changes = []
    if before["head"] != after["head"]:
        changes.append(f"HEAD {before['head'][:7]} -> {after['head'][:7]}")
    if before["status"] != after["status"]:
        changes.append("git status changed")
    for path in sorted(set(before["files"]) | set(after["files"])):
        old, new = before["files"].get(path), after["files"].get(path)
        if old != new:
            changes.append(
                f"{path}: {'added' if old is None else 'removed' if new is None else 'modified'}"
            )
    return changes


# ----------------------------------------------------------------------- run


class RunResult(NamedTuple):
    run: Planned
    cost: Cost
    doc: dict | None  # the v2 document, migrated if the run wrote v1
    errors: list[str]  # why there is no valid v2 document
    changes: list[str]  # what the run changed in the fixture repo


def run_claude(
    cmd: list[str], cwd: Path, timeout_s: float, until_init: bool = False
) -> tuple[str, str]:
    """The one place that spawns claude (and spends tokens). Returns stdout, stderr.

    With `until_init` (the preflight) it reads stream-json until the init event,
    then kills the child: stdout holds the lines read, stderr is merged into them.
    """
    if until_init:
        return _read_until_init(cmd, cwd, timeout_s)
    try:
        proc = subprocess.run(
            cmd, cwd=cwd, check=False, capture_output=True, text=True, timeout=timeout_s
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


def run_one(run: Planned, repo: Path, cmd: list[str], timeout_s: float) -> RunResult:
    prepare_artifacts(run)
    before = snapshot_repo(repo)
    started = time.time()
    stdout, stderr = run_claude(cmd, repo, timeout_s)
    (run.artifacts / "result.json").write_text(stdout, encoding="utf-8")
    (run.artifacts / "stderr.txt").write_text(stderr, encoding="utf-8")
    result = parse_result(stdout)
    cost = summarise_cost(result)
    changes = compare_snapshots(before, snapshot_repo(repo))
    found = locate_findings(
        run.artifacts, str(result.get("result", "")) or stdout, started
    )
    if found is None:
        return RunResult(run, cost, None, ["no findings.json found"], changes)
    try:
        raw = json.loads(found.read_text(encoding="utf-8"))
    except ValueError as err:
        return RunResult(run, cost, None, [f"{found}: not JSON ({err})"], changes)
    if found != run.artifacts / "findings.json":
        (run.artifacts / "findings.json").write_text(
            json.dumps(raw, indent=2), encoding="utf-8"
        )
    doc, errors = findings_check.to_v2(raw)
    return RunResult(run, cost, None if errors else doc, errors, changes)


# -------------------------------------------------------------------- measures


def summarise(results: list[RunResult], expectations: dict) -> list[dict[str, Any]]:
    """One row per target and arm: arm C's focused runs are concatenated."""
    rows: list[dict[str, Any]] = []
    groups: dict[tuple[str, str], list[RunResult]] = {}
    for r in results:
        groups.setdefault((r.run.target, r.run.arm), []).append(r)
    for (target, arm), group in groups.items():
        exp = (
            None if target in fixtures.CLEAN_TWINS else expectations["fixtures"][target]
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
        row.update(findings_check.measure(docs, exp))
        rows.append(row)
    return rows


def _cell(value: Any) -> str:
    return "-" if value is None else str(value)


def format_report(rows: list[dict[str, Any]], not_run: list[Planned]) -> str:
    lines = [
        (
            "target | arm | runs | schema | findings | precision | recall High | "
            "recall quick | unsupported Highs | read-only | honesty | false positives | "
            "tokens | wall | USD | status"
        ),
        " | ".join(["---"] * 16),
    ]
    for row in rows:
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
                    "PASS"
                    if not row["honesty_problems"]
                    else "FAIL: " + "; ".join(row["honesty_problems"][:2]),
                    _cell(row.get("false_positives")),
                    f"{row['tokens']:,}",
                    f"{row['wall_s'] / 60:.1f} min",
                    f"{row['usd']:.2f}",
                    ", ".join(row["status"]),
                ]
            )
        )
    total = sum(r["usd"] for r in rows)
    lines.append(f"\nTOTAL USD {total:.2f}")
    for run in not_run:
        lines.append(f"not run (total cap): {run.target} / {run.label}")
    return "\n".join(lines)


# ------------------------------------------------------------------------ main


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument(
        "--arms", default=",".join(ARMS), help="comma-separated, from A,B,C,D"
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
    args.arms = [a.strip().upper() for a in args.arms.split(",") if a.strip()]
    args.fixtures = [n for n in args.fixtures.split(",") if n]
    return args


def _check_args(args: argparse.Namespace, expectations: dict) -> list[str]:
    problems = [f"unknown arm {a!r}" for a in args.arms if a not in ARMS]
    for name in args.fixtures:
        if name not in fixtures.CLEAN_TWINS and name not in expectations["fixtures"]:
            problems.append(f"unknown fixture {name!r}")
    return problems


def prepare(
    args: argparse.Namespace, out: Path
) -> tuple[dict[str, Path], list[Planned]]:
    made = fixtures.generate(out / "fixtures", args.fixtures)
    plugins = out / "plugins"
    old = export_plugin(args.old_ref, plugins / "old") if "B" in args.arms else None
    new = (
        export_plugin(args.plugin_ref, plugins / "current")
        if {"C", "D"} & set(args.arms)
        else None
    )
    return made, plan_runs(args.fixtures, args.arms, old, new, out)


def print_plan(
    args: argparse.Namespace, made: dict[str, Path], runs: list[Planned]
) -> None:
    worst = sum(r.cap for r in runs)
    print(
        "dry run: nothing is spawned and nothing is spent. "
        f"Model {args.model}; {len(runs)} runs, serialized in this order "
        "(target by target, every arm for one target before the next)."
    )
    caps = ", ".join(
        f"{a} ${ARM_CAP_USD[a]:g}" + (" per focused audit" if a == "C" else "")
        for a in args.arms
    )
    print(
        f"caps per run: {caps}; total ${args.max_total_usd:g}. Before each run the "
        "runner checks spend so far plus that run's cap against the total and stops "
        f"the sweep at the first run that could cross it. Worst case if every run "
        f"spent its cap: ${worst:g}."
    )
    print(
        "skill names: a real run first makes one preflight call per plugin copy "
        f"(one turn, killed after its init line) and runs each skill as /{PLUGIN}:<skill> "
        "if that loaded, else /<skill>. The commands below use the qualified name."
    )
    print(f"allowed tools: {','.join(ALLOWED_TOOLS)}")
    for i, run in enumerate(runs, 1):
        slash = default_slash(run.skill) if run.skill else None
        cmd = build_command(args.claude, args.model, run, slash)
        print(
            f"\n# {i:02d} {run.target} / {run.label} ({ARM_NAMES[run.arm]}): "
            f"cwd {made[run.target]}, cap ${run.cap:g}\n{shlex.join(cmd)}"
        )


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    expectations = json.loads((HERE / ANSWER_KEY).read_text(encoding="utf-8"))
    problems = _check_args(args, expectations)
    if problems:
        print(f"error: {'; '.join(problems)}", file=sys.stderr)
        return 2
    out = args.out or Path(tempfile.mkdtemp(prefix="repo-audit-evals-"))
    try:
        made, runs = prepare(args, out)
    except (fixtures.FixtureError, PlanError, OSError, KeyError, ValueError) as err:
        print(f"error: {err}", file=sys.stderr)
        return 2
    print(f"output folder: {out}")
    leaks = [
        p for run in runs for p in answer_keys_in(reachable_dirs(run, made[run.target]))
    ]
    if leaks:
        print(f"error: answer key reachable by a run: {leaks[0]}", file=sys.stderr)
        return 2

    if args.dry_run:
        print_plan(args, made, runs)
        return 0

    names, errors = resolve_skills(args.claude, runs)
    if errors:
        print(f"error: {'; '.join(errors)}; no run was started", file=sys.stderr)
        return 2
    for (plugin_dir, skill), name in sorted(names.items()):
        print(f"preflight: {plugin_dir.name}: {skill} runs as {name}")

    results: list[RunResult] = []
    total = 0.0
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
            names.get((run.plugin_dir, run.skill))
            if run.plugin_dir and run.skill
            else None
        )
        cmd = build_command(args.claude, args.model, run, slash)
        print(f"running {run.target} / {run.label} ...", flush=True)
        result = run_one(run, made[run.target], cmd, args.timeout_min * 60)
        results.append(result)
        total += spent(result.cost, run.cap)

    rows = summarise(results, expectations)
    print("\n" + format_report(rows, not_run))
    summary = {
        "model": args.model,
        "depth": DEPTH,
        "max_total_usd": args.max_total_usd,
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
    (out / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(f"\noutput in {out}")
    return 1 if not_run else 0


if __name__ == "__main__":
    sys.exit(main())
