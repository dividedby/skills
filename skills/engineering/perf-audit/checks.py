"""Deterministic checks of the perf-audit playbook.

Standard library only. Reads JSON and Markdown the model hands it; never opens a
browser, runs a benchmark or reads the audited repo, and writes nothing. What a
slow page means is judged in playbook.md; the rules that must not drift between
runs are here:

- `FLOORS`, `meets_floor`: the run floor of each measurement class (micro,
  request, page load). Below a floor the row is Not assessed, never a verdict on
  the smaller sample.
- `median`, `iqr`, `percentile`, `summary`: the statistics, so the model does not
  compute them.
- `noise_band`, `classify`: the A/A noise band and the verdict on a delta
  (regression, improvement or inconclusive; a delta inside the band is
  inconclusive).
- `validate_measurement`: what every measurement record must carry.
- `decide_field`: a field row, from p75 field data or none. A lab metric (TBT)
  never fills a field row.
- `evaluate`: the rows, run state and area verdict for a run.
- `validate_finding`: the perf finding rules on top of the v2 schema.
- `is_loopback_host`, `local_only_problems`: the allow-list for what a command
  may target (loopback only, everywhere) and the deny-list of network-reaching
  commands, which only the playbook's Setup section is exempt from. Measurement
  runs against local instances only.

Check status and run state use the audit vocabulary (shared/status.py, the
bundled shared/audit/status.py, loaded by `load_helper` from
${CLAUDE_SKILL_DIR}/shared, this folder's `shared/` when the variable is unset).
A missing helper stops the script naming it.

Run: python3 checks.py evaluate FILE       # measurements -> rows, run state
     python3 checks.py measurements FILE   # records -> problems
     python3 checks.py findings FILE       # findings.json -> problems
     python3 checks.py hosts FILE          # Markdown -> non-local hosts
`measurements` reads {"klass", "measurements": [finished records]}.
Each prints one JSON document; the last three exit 1 when they list a problem.
`evaluate` reads {"budget": "ok"|"exhausted", "comparisons": [{"check_id",
"klass", "metric", "measurements": [{"id", "role", "tool", "tool_versions",
"build", "cache", "runs", "warmups"?, "target"?}], "missing"?: "tool" |
"dependencies" | "untrusted" | "no-baseline" (with "tool": its name), "error"?,
"static"?}], "field": {"lcp"|"inp"|"cls": p75 or null}, "findings"?}.
"""

from __future__ import annotations

import argparse
import importlib.util
import ipaddress
import json
import math
import os
import re
import shlex
import statistics
import sys
from collections.abc import Iterable, Mapping, Sequence
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import ModuleType
from typing import Any, cast
from urllib.parse import urlsplit

DOMAIN = "perf"
AREA = "performance"

# Core Web Vitals "good" thresholds at the 75th percentile (S13 in
# shared/audit/sources.md, re-read each run): LCP and INP in ms, CLS a score.
VITALS = {"lcp": 2500, "inp": 200, "cls": 0.1}
# Metrics a lab run reports that look like a vital and are not one.
LAB_ONLY = ("tbt",)

# Floors per measurement class (#747 Q10-1): warm-ups, then measured runs.
FLOORS = {
    "micro": {"warmups": 3, "runs": 10},
    "request": {"warmups": 1, "runs": 30},
    "page-load": {"warmups": 0, "runs": 5},
}
# p99 needs this many samples; below it only p50 and p95 are reported.
P99_MIN_SAMPLES = 1000
# What the class's measurement is called and the prefix of its check ids.
EVIDENCE = {
    "micro": "micro-benchmark",
    "request": "request-load",
    "page-load": "lighthouse-lab",
}
CHECK_PREFIX = {"micro": "micro-", "request": "request-", "page-load": "lab-"}
# The summary every class records beside its spread (p50 is the median).
SUMMARY_FIELDS = {
    "micro": ("median",),
    "request": ("median", "p95"),
    "page-load": ("median",),
}

# One baseline, the same build measured again (A/A) and the candidate.
ROLES = ("baseline", "baseline-repeat", "candidate")
CACHE_STATES = ("cold", "warm")
SPREAD_STATISTIC = "iqr"

BELOW_FLOOR_REASON = {
    "page-load": "Below the page-load floor of 5 lab runs",
    "micro": "Below the micro floor of 3 warm-ups and 10 measured runs",
    "request": "Below the request floor of 1 warm-up and 30 requests per scenario",
}
INCONCLUSIVE_REASON = "Inconclusive: delta within the A/A noise band"
NO_FIELD_REASON = "No field data"

# Every metric a comparison may measure: its unit, the measurement classes that
# take it and its good threshold (None where Web Vitals define none: TBT is a lab
# proxy, and micro and request timings have no threshold). A comparison naming
# any other metric is refused, so a mistyped key cannot lose its threshold.
METRICS = {
    "lcp_ms": {"unit": "ms", "klasses": ("page-load",), "threshold": VITALS["lcp"]},
    "cls": {"unit": "score", "klasses": ("page-load",), "threshold": VITALS["cls"]},
    "tbt_ms": {"unit": "ms", "klasses": ("page-load",), "threshold": None},
    "duration_ms": {"unit": "ms", "klasses": ("micro",), "threshold": None},
    "latency_ms": {"unit": "ms", "klasses": ("request",), "threshold": None},
}

# Severity of a regression beyond the noise band, the first rule that holds:
# `high` when the baseline median is at or under the metric's good threshold and
# the candidate's is over it; `med` when the candidate is over the threshold
# already or the delta is REL_MED of the baseline median or more; `low` else.
REL_MED = 0.2
# A field finding (a row over its good threshold at p75) has this severity.
FIELD_SEVERITY = "med"
# A comparison that could not run because something it needs is absent, by the
# kind a run names in `missing`: (outcome label, reason). All are Not assessed.
# The `tool` reason names the tool (`Needs X: <tool>`) when the run says which.
TOOL_MISSING_REASON = "Needs X: the lab tool"
DEPENDENCIES_REASON = "Needs dependencies installed"
UNTRUSTED_REASON = "Untrusted not run"
NO_BASELINE_REASON = "No baseline to compare against"

REGRESSION = "regression"
IMPROVEMENT = "improvement"
INCONCLUSIVE = "inconclusive"
BELOW_FLOOR = "below-floor"
NO_FIELD_DATA = "no-field-data"
TOOL_MISSING = "tool-missing"
DEPENDENCIES_MISSING = "dependencies-missing"
UNTRUSTED = "untrusted"
NO_BASELINE = "no-baseline"
TOOL_ERROR = "tool-error"
WITHIN_THRESHOLD = "within-threshold"
OVER_THRESHOLD = "over-threshold"

_GAP_STATUSES = ("not-assessed", "error", "blocked")
_SLUG = re.compile(r"^[a-z][a-z0-9]*(-[a-z0-9]+)*$")


class HelperNotFound(Exception):
    """A bundled helper is missing from ${CLAUDE_SKILL_DIR}/shared."""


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
    spec = importlib.util.spec_from_file_location(f"perf_audit_{path.stem}", path)
    if spec is None or spec.loader is None:
        raise HelperNotFound(f"helper {name} cannot be loaded from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        cast(SourceFileLoader, spec.loader).exec_module(module)
    except BaseException:
        sys.modules.pop(spec.name, None)
        raise
    return module


_status = load_helper("status.py")
PASS = _status.PASS
FAIL = _status.FAIL
NOT_ASSESSED = _status.NOT_ASSESSED
ERROR = _status.ERROR

# Each outcome label and the check status it gives. `inconclusive` is a label on
# the row, not a status: the audit measured a delta and found no regression it
# can stand behind, so the row is not a pass, not a fail and nothing broke.
STATUS_OF = {
    REGRESSION: FAIL,
    IMPROVEMENT: PASS,
    INCONCLUSIVE: NOT_ASSESSED,
    BELOW_FLOOR: NOT_ASSESSED,
    NO_FIELD_DATA: NOT_ASSESSED,
    TOOL_MISSING: NOT_ASSESSED,
    DEPENDENCIES_MISSING: NOT_ASSESSED,
    UNTRUSTED: NOT_ASSESSED,
    NO_BASELINE: NOT_ASSESSED,
    TOOL_ERROR: ERROR,
    WITHIN_THRESHOLD: PASS,
    OVER_THRESHOLD: FAIL,
}


# What `missing` may name, and the outcome and reason each gives.
MISSING = {
    "tool": (TOOL_MISSING, TOOL_MISSING_REASON),
    "dependencies": (DEPENDENCIES_MISSING, DEPENDENCIES_REASON),
    "untrusted": (UNTRUSTED, UNTRUSTED_REASON),
    "no-baseline": (NO_BASELINE, NO_BASELINE_REASON),
}


# ----------------------------------------------------------------- statistics


def _numbers(values: Iterable[Any], need: int = 1) -> list[float]:
    nums = list(values)
    for v in nums:
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise TypeError(f"not a number: {v!r}")
        if not math.isfinite(v):
            raise ValueError(f"not a finite number: {v!r}")
    if len(nums) < need:
        raise ValueError(f"need at least {need} value(s), got {len(nums)}")
    return nums


def median(values: Iterable[Any]) -> float:
    return statistics.median(_numbers(values))


def percentile(values: Iterable[Any], p: int) -> float:
    """The p-th percentile (1 to 99), inclusive method; needs two values."""
    if isinstance(p, bool) or not isinstance(p, int) or not 1 <= p <= 99:
        raise ValueError(f"percentile must be 1 to 99, got {p!r}")
    return statistics.quantiles(_numbers(values, 2), n=100, method="inclusive")[p - 1]


def iqr(values: Iterable[Any]) -> float:
    """Interquartile range, inclusive method; needs two values."""
    q = statistics.quantiles(_numbers(values, 2), n=4, method="inclusive")
    return q[2] - q[0]


def noise_band(baseline: Iterable[Any], repeat: Iterable[Any]) -> float:
    """The A/A noise band: the larger of the A/A median difference and the two
    baselines' spreads. Zero only when the two baselines are identical."""
    a, ap = list(baseline), list(repeat)
    return max(abs(median(a) - median(ap)), iqr(a), iqr(ap))


def classify(band: float, delta: float) -> str:
    """A delta (candidate median minus baseline median) against the noise band.

    Lower is better for every metric here. Beyond the band, above is a
    `regression` and below an `improvement`; a delta inside the band or exactly
    on its edge is `inconclusive`, so zero spread still needs a real change.
    """
    (band,) = _numbers([band])
    (delta,) = _numbers([delta])
    if band < 0:
        raise ValueError(f"a noise band cannot be negative, got {band!r}")
    if delta > band:
        return REGRESSION
    if delta < -band:
        return IMPROVEMENT
    return INCONCLUSIVE


def meets_floor(klass: str, run_count: int, warmups: int = 0) -> bool:
    """Whether a measurement of this class has enough runs (and warm-ups)."""
    if klass not in FLOORS:
        raise ValueError(f"unknown class {klass!r}: expected one of {list(FLOORS)}")
    floor = FLOORS[klass]
    return run_count >= floor["runs"] and warmups >= floor["warmups"]


def summary(runs: Sequence[Any], klass: str, metric: str) -> dict[str, Any]:
    """The run count, median and spread (and p95, p99 for requests) of one set."""
    values = _numbers(runs, 2)
    out: dict[str, Any] = {
        "run_count": len(values),
        "median": {metric: statistics.median(values)},
        "spread": {"statistic": SPREAD_STATISTIC, metric: iqr(values)},
    }
    if klass == "request":
        out["p95"] = {metric: percentile(values, 95)}
        if len(values) >= P99_MIN_SAMPLES:
            out["p99"] = {metric: percentile(values, 99)}
    return out


# ------------------------------------------------------- measurement records


def _is_count(value: Any, least: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= least


def _is_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _is_text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _metrics(value: Any) -> bool:
    """A non-empty {metric: number} mapping."""
    return (
        isinstance(value, Mapping)
        and bool(value)
        and all(_is_text(k) and _is_number(v) for k, v in value.items())
    )


def validate_measurement(
    record: Mapping[str, Any], klass: str = "page-load"
) -> list[str]:
    """Problems with one measurement record; empty when it is complete.

    A record names its tool and that tool's version, the build, the cache state,
    the run count, the summary and the spread, and its environment: the runtime
    the tool drove (Chromium for Lighthouse, the language runtime for a
    benchmark), recorded in `tool_versions` beside the tool. Micro and request
    records also carry `warmups`. p99 is only for 1000 or more samples. A
    `target`, when there is one, is a loopback address.
    """
    if klass not in FLOORS:
        raise ValueError(f"unknown class {klass!r}: expected one of {list(FLOORS)}")
    problems: list[str] = []
    rid = record.get("id", "?")

    def need(ok: bool, field: str, why: str) -> None:
        if not ok:
            problems.append(f"{rid}: {field} {why}")

    tool = record.get("tool")
    need(_is_text(tool), "tool", "is missing")
    need(record.get("role") in ROLES, "role", f"is not one of {list(ROLES)}")
    versions = record.get("tool_versions")
    versions_ok = isinstance(versions, Mapping) and all(
        _is_text(k) and _is_text(v) for k, v in versions.items()
    )
    need(versions_ok, "tool_versions", "is missing or has an empty version")
    if isinstance(versions, Mapping) and versions_ok and isinstance(tool, str):
        need(tool in versions, "tool_versions", f"has no version for {tool}")
        need(
            any(k != tool for k in versions),
            "environment",
            "is missing: tool_versions names only the tool, not the runtime it drove",
        )
    need(_is_text(record.get("build")), "build", "is missing")
    need(
        record.get("cache") in CACHE_STATES,
        "cache",
        f"is not one of {list(CACHE_STATES)}",
    )
    count = record.get("run_count")
    need(_is_count(count, 1), "run_count", "is not a positive count")
    if FLOORS[klass]["warmups"]:
        need(_is_count(record.get("warmups"), 0), "warmups", "is not a count")
    for field in SUMMARY_FIELDS[klass]:
        need(_metrics(record.get(field)), field, "is missing or not a metric value")
    spread = record.get("spread")
    spread_ok = isinstance(spread, Mapping)
    need(spread_ok, "spread", "is missing")
    if spread_ok:
        need(
            spread.get("statistic") == SPREAD_STATISTIC,
            "spread.statistic",
            f"is not {SPREAD_STATISTIC!r}",
        )
        values = {k: v for k, v in spread.items() if k != "statistic"}
        need(
            bool(values) and all(_is_number(v) and v >= 0 for v in values.values()),
            "spread",
            "has no non-negative value per metric",
        )
    if "p99" in record:
        need(
            _is_count(count, P99_MIN_SAMPLES),
            "p99",
            f"is reported below {P99_MIN_SAMPLES} samples",
        )
    target = record.get("target")
    if target is not None:
        need(
            is_loopback_host(url_host(str(target))),
            "target",
            f"{target!r} is not a loopback address",
        )
    return problems


# -------------------------------------------------------------- loopback only

# Anything that starts a process or reaches a host. An inline code span is a
# command when it starts with one of these or holds a scheme URL.
COMMAND_WORDS = frozenset(
    [
        "node",
        "pnpm",
        "npm",
        "yarn",
        "npx",
        "pnpx",
        "bun",
        "bunx",
        "pip",
        "pip3",
        "pipx",
        "uv",
        "uvx",
        "playwright",
        "podman",
        "docker-compose",
        "podman-compose",
        "poetry",
        "conda",
        "mamba",
        "micromamba",
        "brew",
        "apt",
        "apt-get",
        "cargo",
        "go",
        "gem",
        "bundle",
        "python",
        "python3",
        "curl",
        "wget",
        "git",
        "ssh",
        "scp",
        "gh",
        "docker",
        "sh",
        "bash",
        "env",
        "timeout",
        "lighthouse",
        "autocannon",
        "k6",
        "wrk",
        "hey",
    ]
)
# A bare name ending in one of these is a file, not a host.
FILE_SUFFIXES = frozenset(
    [
        "js",
        "mjs",
        "cjs",
        "ts",
        "json",
        "md",
        "py",
        "sh",
        "html",
        "css",
        "svg",
        "png",
        "jpg",
        "txt",
        "yml",
        "yaml",
        "toml",
        "lock",
        "log",
        "csv",
        "pdf",
    ]
)
# `pip`, `pip3`, `pip3.12`: any pip by version.
_PIP = re.compile(r"pip\d*(?:\.\d+)?")
_SPLIT = re.compile(r"[\s'\"`=,;()<>|]+")
_SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*://", re.IGNORECASE)
_SCP = re.compile(r"^[\w.-]+@([\w.-]+):")
_BARE = re.compile(
    r"^(?P<host>localhost|\[[0-9a-f:.]+\]|(?:\d{1,3}\.){3}\d{1,3}"
    r"|[a-z0-9-]+(?:\.[a-z0-9-]+)*\.(?P<tld>[a-z]{2,})"
    r"|[a-z][a-z0-9-]*(?=:\d))(?::\d+)?(?:/.*)?$",
    re.IGNORECASE,
)


def is_loopback_host(host: str | None) -> bool:
    """True for localhost, *.localhost, 127.0.0.0/8 and ::1; nothing else."""
    if not host:
        return False
    name = host.lower().rstrip(".")
    if name == "localhost" or name.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def url_host(url: str) -> str | None:
    """The host of a URL or `host[:port][/path]`, or None when there is none."""
    try:
        parts = urlsplit(url if "://" in url else f"//{url}")
        return parts.hostname
    except ValueError:
        return None


def command_hosts(command: str) -> list[str | None]:
    """Every host a command line names, in order; None where a URL has no host
    (a `<host>` placeholder cannot be shown to be local).

    Finds scheme URLs, `user@host:path` and bare `host[:port]` tokens. A bare
    name ending in a file suffix (`probe.js`) is a file. Commands pass a target
    as a full URL, so the bare form is a backstop.
    """
    hosts: list[str | None] = []
    for token in _SPLIT.split(command):
        if not token:
            continue
        if _SCHEME.match(token):
            if token.lower().startswith("file://"):
                continue
            hosts.append(url_host(token))
        elif scp := _SCP.match(token):
            hosts.append(scp.group(1))
        elif bare := _BARE.match(token):
            if bare.group("tld") and bare.group("tld").lower() in FILE_SUFFIXES:
                continue
            hosts.append(url_host(token))
    return hosts


def commands_of(markdown: str) -> list[str]:
    """The commands in a Markdown document: every line of a fenced code block,
    and each inline code span that starts with a command word or holds a scheme
    URL. Prose and Markdown links (sources, docs) are not commands."""
    commands: list[str] = []
    fenced = False
    for line in markdown.splitlines():
        if line.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
        elif fenced:
            commands.append(line)
        else:
            for span in re.findall(r"`([^`\n]+)`", line):
                first = span.lstrip("$ ").split(" ", 1)[0]
                if (
                    first in COMMAND_WORDS
                    or first in _LAUNCHERS
                    or _PIP.fullmatch(first)
                    or "://" in span
                ):
                    commands.append(span)
    return commands


# Commands that reach a network without naming a host, by subcommand: a registry
# lookup or install, a fetch, a clone, an image pull. `checks.py hosts` flags them
# with the hosts. Covers package managers (pnpm, npm, yarn, bun, pip, pipx, uv,
# cargo, go, gem, bundle, brew, apt), container runtimes (docker, podman), git, and
# the browser download of `playwright install`. A tool the playbook's Setup
# section does not use is listed anyway: it is the same kind of fetch.
_NODE_FETCH = ["view", "info", "add", "install", "i", "update", "audit", "publish"]
_IMAGE_FETCH = ["pull", "push", "build", "login", "search", "run", "create"]
_IMAGE_FETCH += ["image pull", "image push", "compose pull", "compose up"]
_IMAGE_FETCH += ["compose build", "compose run", "compose create"]
_IMAGE_FETCH += ["buildx build", "buildx bake"]
_COMPOSE_FETCH = ["pull", "push", "build", "up", "run", "create"]
NETWORK_SUBCOMMANDS = {
    "pnpm": frozenset(_NODE_FETCH + ["dlx", "create", "fetch", "up", "outdated"]),
    "npm": frozenset(_NODE_FETCH + ["show", "ci", "outdated", "exec", "x", "create"]),
    "yarn": frozenset(
        ["dlx", "add", "install", "up", "upgrade", "info", "create"]
        + ["global add", "global upgrade"]
    ),
    "bun": frozenset(["add", "install", "i", "update", "x", "create"]),
    "git": frozenset(
        ["fetch", "pull", "clone", "push", "ls-remote", "remote update"]
        + ["submodule update", "submodule add"]
    ),
    "pip": frozenset(["install", "download", "wheel", "index"]),
    "pipx": frozenset(
        ["install", "run", "upgrade", "upgrade-all", "inject", "install-all"]
    ),
    "uv": frozenset(
        ["pip install", "pip download", "pip sync", "tool install", "tool run"]
        + ["tool upgrade", "add", "sync", "lock", "run", "python install"]
    ),
    "docker": frozenset(_IMAGE_FETCH),
    "docker-compose": frozenset(_COMPOSE_FETCH),
    "podman-compose": frozenset(_COMPOSE_FETCH),
    "poetry": frozenset(["install", "add", "update", "lock", "self update"]),
    "conda": frozenset(["install", "create", "update", "upgrade", "env create"]),
    "mamba": frozenset(["install", "create", "update", "upgrade", "env create"]),
    "micromamba": frozenset(["install", "create", "update", "upgrade", "env create"]),
    "podman": frozenset(_IMAGE_FETCH),
    "brew": frozenset(["install", "reinstall", "upgrade", "update", "fetch", "tap"]),
    "apt": frozenset(["install", "update", "upgrade", "dist-upgrade", "download"]),
    "apt-get": frozenset(["install", "update", "upgrade", "dist-upgrade", "download"]),
    "cargo": frozenset(
        ["install", "add", "fetch", "update", "search", "publish", "build"]
    ),
    "go": frozenset(["install", "get", "build", "mod download"]),
    "gem": frozenset(["install", "update", "fetch"]),
    "bundle": frozenset(["install", "update", "add"]),
    "playwright": frozenset(["install", "install-deps"]),
}


def _words(text: str) -> frozenset[str]:
    return frozenset(text.split())


_PYTHON = re.compile(r"python\d*(?:\.\d+)?")
_ASSIGN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_NUMBER = re.compile(r"\d+(?:\.\d+)?[smhd]?")
_SEPARATOR = re.compile(r"[;&|()]+")
# Words that hand the rest of the line to another command, and shell keywords.
_WRAPPERS = _words(
    "env timeout time nice nohup command exec xargs stdbuf"
    " then do else elif if while until ! { }"
)
_SHELLS = frozenset(["sh", "bash", "zsh", "dash", "eval"])
# First words that make an inline code span a command: a wrapper or shell that
# runs the command after it (`time npx foo`).
_LAUNCHERS = _words("env timeout time nice nohup command exec xargs stdbuf") | _SHELLS
# Runners that fetch what is missing, and the flag that stops them doing so.
FETCH_RUNNERS = {"npx": "--no-install", "uvx": "--offline", "pnpx": None, "bunx": None}
_COMPOSE = {"docker": "docker-compose", "podman": "podman-compose"}
# Options before the subcommand, read past to find it. An option in neither table
# refuses the command in command position, so a missing entry is a refusal.
_VALUE_OPTIONS = {
    "pnpm": _words("-C --dir -F --filter --store-dir --reporter --loglevel"),
    "npm": _words("-w --workspace --prefix --registry --cache --loglevel --userconfig"),
    "yarn": _words("--cwd --cache-folder --modules-folder --registry"),
    "bun": _words("--cwd -c --config"),
    "git": _words("-C -c --git-dir --work-tree --namespace --exec-path --config-env"),
    "pip": _words(
        "--python --cache-dir --log --proxy --cert --trusted-host --retries --timeout"
    ),
    "uv": _words("--directory --project --config-file --cache-dir --color -p --python"),
    "docker": _words("--context -c --config -H --host -l --log-level"),
    "podman": _words(
        "--context -c --config -H --host --log-level --connection --url --root"
    ),
    "docker-compose": _words(
        "-f --file -p --project-name --profile --env-file --project-directory"
        " --ansi --progress"
    ),
    "poetry": _words("--directory -C --project -P"),
    "micromamba": _words("-r --root-prefix --rc-file --log-level"),
    "apt": _words("-o --option -c --config-file"),
    "apt-get": _words("-o --option -c --config-file"),
    "cargo": _words("--config -C --color -Z"),
}
_VALUE_OPTIONS["podman-compose"] = _VALUE_OPTIONS["docker-compose"]
_FLAGS = {
    "pnpm": _words("-r --recursive -w --workspace-root -s --silent"),
    "npm": _words("-g --global -s --silent -q --quiet -ws --workspaces"),
    "yarn": _words("-s --silent --verbose"),
    "git": _words("--no-pager -P -p --paginate --bare --no-optional-locks")
    | _words("--no-replace-objects"),
    "pip": _words("-v --verbose -q --quiet --isolated --no-cache-dir --no-input")
    | _words("--disable-pip-version-check"),
    "uv": _words("-q --quiet -v --verbose -n --no-cache --no-config --no-progress")
    | _words("--native-tls"),
    "docker": _words("-D --debug --tls --tlsverify"),
    "podman": _words("--remote -r"),
    "docker-compose": _words("--compatibility --dry-run"),
    "poetry": _words("-q --quiet -v -vv -vvv --verbose -n --no-interaction")
    | _words("--no-plugins --no-cache"),
    "brew": _words("-v --verbose -q --quiet --prefix --cellar --repository"),
    "apt": _words("-y --yes -q -qq --quiet"),
    "apt-get": _words("-y --yes -q -qq --quiet"),
    "cargo": _words("-q --quiet -v --verbose --locked"),
}
_FLAGS["podman-compose"] = _FLAGS["docker-compose"]
# A subcommand that takes its own subcommand, so the path has two words.
_GROUPS = {
    "uv": _words("pip tool python cache self"),
    "git": _words("remote submodule"),
    "docker": _words("image container buildx"),
    "podman": _words("image container buildx"),
    "yarn": _words("global"),
    "go": _words("mod"),
    "poetry": _words("self"),
    "conda": _words("env"),
    "mamba": _words("env"),
    "micromamba": _words("env"),
}
_COMPOSE_LOCAL = _words("ps logs stop start restart down kill rm config top port")
_COMPOSE_LOCAL |= _words("images ls version")
_IMAGE_LOCAL = _words("ps images inspect logs stop start restart kill rm rmi stats")
_IMAGE_LOCAL |= _words("top port version wait")
_IMAGE_LOCAL |= {"image ls", "image inspect", "image rm", "container ls"}
_IMAGE_LOCAL |= {"container inspect"}
_CONDA_LOCAL = frozenset(["list", "info", "env list"])
# What a tool may run outside Setup: the subcommands known to stay on the machine.
# Anything else in command position is refused. Keyed like NETWORK_SUBCOMMANDS.
LOCAL_SUBCOMMANDS = {
    "pnpm": _words("exec run start test init list ls why root bin"),
    "npm": _words("run run-script start test ls list root prefix"),
    "yarn": _words("run exec node bin list why"),
    "bun": _words("run test"),
    "git": _words("archive log status diff show rev-parse rev-list ls-files ls-tree")
    | _words("cat-file describe branch tag merge-base worktree checkout switch")
    | _words("config init add commit")
    | {"remote", "remote get-url", "submodule status"},
    "pip": _words("list show freeze check inspect config cache"),
    "pipx": _words("list environment"),
    "uv": frozenset(
        ["pip list", "pip show", "pip freeze", "pip check", "pip tree", "tree"]
        + ["version", "python list", "python find", "tool list", "tool dir"]
        + ["cache dir"]
    ),
    "docker": _IMAGE_LOCAL,
    "podman": _IMAGE_LOCAL,
    "docker-compose": _COMPOSE_LOCAL,
    "podman-compose": _COMPOSE_LOCAL,
    "poetry": _words("run show check version"),
    "conda": _CONDA_LOCAL,
    "mamba": _CONDA_LOCAL,
    "micromamba": _CONDA_LOCAL,
    "brew": _words("list"),
    "apt": _words("list"),
    "apt-get": frozenset(),
    "cargo": _words("version fmt clean"),
    "go": _words("version env fmt"),
    "gem": _words("list env contents"),
    "bundle": _words("exec list show"),
    "playwright": _words("test show-report show-trace"),
}
# A local subcommand whose remaining words are another command.
_DELEGATES = {
    "pnpm": _words("exec"),
    "yarn": _words("exec"),
    "bundle": _words("exec"),
    "poetry": _words("run"),
    "uv": _words("run"),
}
# The flag that keeps a tool's fetching subcommands off the network; it counts
# only straight after the tool or straight after the subcommand.
_OFFLINE = {"uv": ("--offline",), "cargo": ("--offline", "--frozen")}
# These pull a missing image unless `--pull never` comes straight after them.
_PULLS = {
    "docker": _words("run create"),
    "podman": _words("run create"),
    "docker-compose": _words("run up create"),
    "podman-compose": _words("run up create"),
}


def _segments(command: str) -> list[list[str]]:
    """The words of each simple command in a line, split at `; & | ( )` and
    backticks. A quoted string stays one word."""
    # A `<build>` placeholder is one word, so it is not read as two tokens.
    text = re.sub(r"<[^<>\s]*>", "X", command).rstrip().rstrip("\\")
    text = text.replace("`", " ; ")
    lexer = shlex.shlex(text, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        tokens = list(lexer)
    except ValueError:  # an open quote: one line of a longer command
        tokens = re.findall(r"[;&|()]+|[^\s;&|()'\"]+", text)
    segments: list[list[str]] = [[]]
    for token in tokens:
        if _SEPARATOR.fullmatch(token):
            segments.append([])
        else:
            segments[-1].append(token)
    return [segment for segment in segments if segment]


def _tool(word: str) -> str | None:
    """The tool a command word names, or None when it is not one we judge."""
    name = word.rsplit("/", 1)[-1]
    if _PIP.fullmatch(name):
        return "pip"
    known = name in NETWORK_SUBCOMMANDS or name in FETCH_RUNNERS
    return name if known or name in ("curl", "wget") else None


def _command_start(tokens: Sequence[str], start: int = 0) -> int | None:
    """Index of the word in command position: past assignments, wrapper words
    and their options and one value each."""
    after_option = False
    for i in range(start, len(tokens)):
        word = tokens[i]
        if _tool(word):
            return i
        if word in _WRAPPERS or _ASSIGN.match(word) or _NUMBER.fullmatch(word):
            after_option = False
        elif word.startswith("-"):
            after_option = True
        elif after_option:
            after_option = False
        else:
            return i
    return None


def _judge(
    tool: str, shown: str, args: list[str], strict: bool
) -> tuple[str | None, int, int | None]:
    """(what reaches the network or None, words read, index of a delegated command).

    `strict` is command position: an option or subcommand not known to be local
    is refused. Elsewhere only a known fetch is.
    """
    if tool in FETCH_RUNNERS:
        flag = FETCH_RUNNERS[tool]
        if flag and args[:1] == [flag]:
            return None, 1, 1
        return (f"{shown} without {flag}" if flag else shown), 0, None
    if args[:1] in (["--version"], ["--help"]):
        return None, 1, None
    values = _VALUE_OPTIONS.get(tool, frozenset())
    flags = _FLAGS.get(tool, frozenset())
    offline = False
    j = 0
    while j < len(args) and args[j].startswith("-"):
        option = args[j].split("=", 1)[0]
        if args[j] in _OFFLINE.get(tool, ()):
            offline = True
        elif option in values:
            j += 0 if "=" in args[j] else 1
        elif option not in flags and strict:
            return (
                f"{shown} {args[j]}",
                j + 1,
                None,
            )  # cannot tell where the subcommand is
        j += 1
    if j >= len(args):
        return ("yarn install" if tool == "yarn" and strict else None), j, None
    first = args[j]
    j += 1
    if first == "compose" and tool in _COMPOSE:
        label, used, delegate = _judge(
            _COMPOSE[tool], f"{shown} compose", args[j:], strict
        )
        return label, j + used, (None if delegate is None else j + delegate)
    path = first
    if first in _GROUPS.get(tool, ()) and j < len(args) and not args[j].startswith("-"):
        path = f"{first} {args[j]}"
        j += 1
    if args[j : j + 1] and args[j] in _OFFLINE.get(tool, ()):
        offline, j = True, j + 1
    if path in _PULLS.get(tool, ()):
        if args[j : j + 2] == ["--pull", "never"] or args[j : j + 1] == [
            "--pull=never"
        ]:
            return None, j, None
        return f"{shown} {path}", j, None
    delegate = j if path in _DELEGATES.get(tool, ()) else None
    if offline:
        return None, j, delegate
    if path in NETWORK_SUBCOMMANDS[tool] or first in NETWORK_SUBCOMMANDS[tool]:
        fetch = path if path in NETWORK_SUBCOMMANDS[tool] else first
        return f"{shown} {fetch}", j, None
    if path in LOCAL_SUBCOMMANDS[tool]:
        return None, j, delegate
    return (f"{shown} {path}" if strict else None), j, None


def _scan(command: str, strict: bool) -> list[str]:
    found: list[str] = []
    for tokens in _segments(command):
        position = _command_start(tokens) if strict else None
        i = 0
        while i < len(tokens):
            word = tokens[i]
            base = word.rsplit("/", 1)[-1]
            at_command = i == position
            tool = _tool(word)
            if any(
                c.isspace() for c in word
            ):  # a quoted string: read it as a command line
                found += _scan(word, strict=at_command or "$(" in word)
                i += 1
            elif at_command and base in _SHELLS:
                rest = tokens[i + 1 :]
                if base == "eval":
                    found += _scan(" ".join(rest), strict=True)
                else:
                    found += [
                        n
                        for r in rest
                        if any(c.isspace() for c in r)
                        for n in _scan(r, strict=True)
                    ]
                break
            elif tool in ("curl", "wget"):
                if not any(
                    is_loopback_host(h) for h in command_hosts(" ".join(tokens))
                ):
                    found.append(f"{tool} with no loopback URL")
                i += 1
            elif (
                at_command
                and _PYTHON.fullmatch(base)
                and tokens[i + 1 : i + 2] == ["-m"]
                and len(tokens) > i + 2
                and _tool(tokens[i + 2])
            ):
                position = i + 2
                i += 2
            elif tool:
                label, used, delegate = _judge(tool, base, tokens[i + 1 :], at_command)
                if label:
                    found.append(label)
                if delegate is not None and at_command:
                    position = _command_start(tokens, i + 1 + delegate)
                i += 1 + used
            else:
                i += 1
    return found


def network_commands(command: str) -> list[str]:
    """What in a command line reaches a network without naming a remote host.

    Each simple command is judged by itself. In command position a package,
    image or VCS tool fails closed: only its listed local subcommands pass
    (`LOCAL_SUBCOMMANDS`), so a missing option or subcommand entry is a refusal.
    Elsewhere (an argument, a quoted string) only the known fetches
    (`NETWORK_SUBCOMMANDS`) are found. `curl` and `wget` need a loopback URL in
    their own command; the fetch runners (`npx`, `uvx`, `pnpx`, `bunx`) need the
    flag that keeps them offline; `docker run` and its kin need `--pull never`.
    The offline flags count only straight after the tool or the subcommand.
    """
    return _scan(command, strict=True)


def split_setup(markdown: str) -> tuple[str, str]:
    """(the `## Setup` section, everything else) of a Markdown document.

    Setup is the one declared place a run may use the network, to install tools
    and dependencies. It ends at the next level-2 heading; a heading inside a
    fenced block does not count.
    """
    setup: list[str] = []
    rest: list[str] = []
    in_setup = fenced = False
    for line in markdown.splitlines():
        if line.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
        elif not fenced and line.startswith("## "):
            in_setup = line[3:].strip() == "Setup"
        (setup if in_setup else rest).append(line)
    return "\n".join(setup), "\n".join(rest)


def local_only_problems(markdown: str) -> list[str]:
    """Every command in a document that may leave the machine.

    A host that is not loopback is a problem anywhere, Setup included: no
    measurement target, and no setup, names a remote host. A known
    network-reaching command (a registry install, a fetch) is a problem outside
    the Setup section only.
    """
    problems = [f"{h!r} in: {c}" for c, h in non_local_hosts(markdown)]
    for command in commands_of(split_setup(markdown)[1]):
        problems += [f"{n} in: {command}" for n in network_commands(command)]
    return problems


def non_local_hosts(markdown: str) -> list[tuple[str, str | None]]:
    """(command, host) for every host in the document's commands that is not
    loopback. Empty when every command targets only the local machine."""
    return [
        (command, host)
        for command in commands_of(markdown)
        for host in command_hosts(command)
        if not is_loopback_host(host)
    ]


# ------------------------------------------------------------------- statuses


def check_kind(check_id: str) -> str:
    """`field` for field-<vital>, `lab-ab` for a prefixed comparison check.

    A malformed id, a field row for something that is not a vital (a lab TBT is
    not INP) or an unprefixed id raises ValueError.
    """
    if not _SLUG.match(check_id):
        raise ValueError(f"malformed perf check id {check_id!r}")
    if check_id.startswith("field-"):
        metric = check_id.removeprefix("field-")
        if metric not in VITALS:
            raise ValueError(f"{check_id}: field rows are for {list(VITALS)} only")
        return "field"
    if check_id.startswith(tuple(CHECK_PREFIX.values())):
        return "lab-ab"
    raise ValueError(
        f"unknown perf check id {check_id!r}: expected field-<vital> or one "
        f"starting {list(CHECK_PREFIX.values())}"
    )


def decide_field(metric: str, p75: float | None) -> tuple[str, str, str | None]:
    """One field row's (status, outcome, reason) from p75 field data or none.

    No data is Not assessed, never failed. `tbt` and any other lab-only metric is
    refused: lab TBT is not INP and never fills a field row.
    """
    if metric in LAB_ONLY:
        raise ValueError(f"{metric} is a lab metric: TBT is not INP")
    if metric not in VITALS:
        raise ValueError(f"unknown vital {metric!r}: expected one of {list(VITALS)}")
    if p75 is None:
        return NOT_ASSESSED, NO_FIELD_DATA, NO_FIELD_REASON
    (value,) = _numbers([p75])
    outcome = WITHIN_THRESHOLD if value <= VITALS[metric] else OVER_THRESHOLD
    return STATUS_OF[outcome], outcome, None


def metric_spec(metric: str, klass: str | None = None) -> dict[str, Any]:
    """The METRICS entry of a metric, optionally checked against a class.

    An unknown metric, or one of another class, raises ValueError.
    """
    spec = METRICS.get(metric)
    if spec is None:
        raise ValueError(f"unknown metric {metric!r}: expected one of {list(METRICS)}")
    if klass is not None and klass not in spec["klasses"]:
        raise ValueError(f"metric {metric} is not measured for {klass}")
    return spec


def regression_severity(metric: str, baseline: float, candidate: float) -> str:
    """`high`, `med` or `low` for a regression beyond the band (see REL_MED)."""
    (baseline,) = _numbers([baseline])
    (candidate,) = _numbers([candidate])
    if candidate <= baseline:
        raise ValueError("a regression has a candidate median above the baseline's")
    limit = metric_spec(metric)["threshold"]
    if limit is not None and baseline <= limit < candidate:
        return "high"
    if (
        limit is not None and candidate > limit
    ) or candidate - baseline >= REL_MED * baseline:
        return "med"
    return "low"


def compare(
    klass: str, metric: str, measurements: Sequence[Mapping[str, Any]]
) -> dict[str, Any]:
    """Baseline A, its A/A repeat and candidate B, as records and one outcome.

    Each measurement is a record's fields with `runs` (the metric per run) in
    place of the summary. A role not measured (the budget ran out first) counts
    as zero runs. Below the class floor (runs, and warm-ups for micro and
    request) the outcome is `below-floor`, no delta is drawn from the smaller
    sample, and the noise band is given only when both baselines meet the floor.
    """
    if klass not in FLOORS:
        raise ValueError(f"unknown class {klass!r}: expected one of {list(FLOORS)}")
    metric_spec(metric, klass)
    by_role: dict[str, Mapping[str, Any]] = {}
    for m in measurements:
        role = m.get("role")
        if role not in ROLES or role in by_role:
            raise ValueError(f"each of {list(ROLES)} at most once, got {role!r}")
        by_role[role] = m
    records: list[dict[str, Any]] = []
    below: list[str] = []
    problems: list[str] = []
    for role in ROLES:
        m = by_role.get(role)
        runs = list(m.get("runs", [])) if m else []
        warmups = m.get("warmups", 0) if m else 0
        if not meets_floor(klass, len(runs), warmups):
            below.append(role)
        if m and len(runs) >= 2:
            record = {k: v for k, v in m.items() if k != "runs"}
            record.update(summary(runs, klass, metric))
            problems += validate_measurement(record, klass)
            records.append(record)
    if problems:
        raise ValueError("; ".join(problems))
    base, repeat = by_role.get("baseline"), by_role.get("baseline-repeat")
    band = (
        noise_band(base["runs"], repeat["runs"])
        if base and repeat and not set(below) & {"baseline", "baseline-repeat"}
        else None
    )
    delta = None
    severity = None
    outcome = BELOW_FLOOR
    if not below:
        assert band is not None and base
        base_median = median(base["runs"])
        candidate_median = median(by_role["candidate"]["runs"])
        delta = candidate_median - base_median
        outcome = classify(band, delta)
        if outcome == REGRESSION:
            severity = regression_severity(metric, base_median, candidate_median)
    return {
        "records": records,
        "below_floor": below,
        "noise_band": band,
        "delta": delta,
        "outcome": outcome,
        "severity": severity,
    }


def _lab_row(c: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """One comparison's row and, when it was measured, its comparison."""
    check_id, klass = c["check_id"], c.get("klass", "page-load")
    if klass not in FLOORS:
        raise ValueError(f"unknown class {klass!r}: expected one of {list(FLOORS)}")
    if check_kind(check_id) != "lab-ab" or not check_id.startswith(CHECK_PREFIX[klass]):
        raise ValueError(f"{check_id} is not a {klass} comparison check")
    if c.get("missing") and c.get("error"):
        raise ValueError(f"{check_id}: a tool is missing or failed, not both")
    comparison = None
    evidence: list[str] = []
    if c.get("error") is not None:
        if not str(c["error"]).strip():
            raise ValueError(f"{check_id}: an error row needs the tool's message")
        outcome, reason = TOOL_ERROR, str(c["error"])
    elif c.get("missing") is not None:
        if c["missing"] not in MISSING:
            raise ValueError(
                f"{check_id}: missing is one of {list(MISSING)}, got {c['missing']!r}"
            )
        outcome, reason = MISSING[c["missing"]]
        if c["missing"] == "tool" and c.get("tool"):
            reason = f"Needs X: {c['tool']}"
    else:
        comparison = compare(klass, c["metric"], c.get("measurements", []))
        outcome = comparison["outcome"]
        evidence = [EVIDENCE[klass]]
        if outcome == REGRESSION and c.get("static"):
            evidence.append("static")
        reason = {
            BELOW_FLOOR: BELOW_FLOOR_REASON[klass],
            INCONCLUSIVE: INCONCLUSIVE_REASON,
        }.get(outcome)
    row = {
        "check_id": check_id,
        "area": AREA,
        "status": STATUS_OF[outcome],
        "outcome": outcome,
        "reason": reason,
        "evidence": evidence,
    }
    if comparison is not None:
        comparison = {"check_id": check_id, **comparison}
    return row, comparison


def run_state(statuses: Iterable[str], budget: str = "ok") -> str:
    """`budget-exhausted` when the run's own budget stopped it, else `partial`
    when any check could not be decided, else `complete`."""
    if budget not in ("ok", "exhausted"):
        raise ValueError(f"unknown budget {budget!r}: expected ok or exhausted")
    if budget == "exhausted":
        return "budget-exhausted"
    return (
        "partial"
        if any(_status.validate_check_status(s) in _GAP_STATUSES for s in statuses)
        else "complete"
    )


def area_verdict(
    severities: Sequence[str], gap_reasons: Sequence[str], failures: int = 0
) -> tuple[str, str | None]:
    """The area's (verdict, not_assessed_reason).

    Worst first: a blocker is `not_ready`; a high or med finding, or any failed
    check, is `ready_with_fixes`; a gap (a check nobody could decide) is
    `not_assessed` with the first gap's reason; only a low finding with no failed
    check, or nothing, gives `ready`. A regression's finding is low only when its
    check failed, so a low regression is `ready_with_fixes`. A gap is never rolled
    up into `ready`.
    """
    verdicts = {
        "blocker": "not_ready",
        "high": "ready_with_fixes",
        "med": "ready_with_fixes",
        "low": "ready",
    }
    for severity in severities:
        if severity not in verdicts:
            raise ValueError(f"unknown severity {severity!r}")
    verdict = (
        verdicts[min(severities, key=list(verdicts).index)] if severities else "ready"
    )
    if verdict == "ready" and failures:
        verdict = "ready_with_fixes"
    if verdict == "ready" and gap_reasons:
        return "not_assessed", gap_reasons[0]
    return verdict, None


def evaluate(doc: Mapping[str, Any]) -> dict[str, Any]:
    """Rows, comparisons, run state, area verdict and coverage for a run.

    The comparison rows come first, then field-lcp, field-inp and field-cls, which
    are Not assessed ("No field data") unless `field` carries a p75 value.
    """
    field = dict(doc.get("field") or {})
    unknown = [m for m in field if m not in VITALS]
    if unknown:
        raise ValueError(
            f"field data is for {list(VITALS)} only, got {unknown}: TBT is not INP"
        )
    rows: list[dict[str, Any]] = []
    comparisons: list[dict[str, Any]] = []
    for c in doc.get("comparisons", []):
        row, comparison = _lab_row(c)
        rows.append(row)
        if comparison:
            comparisons.append(comparison)
    for metric in VITALS:
        status, outcome, reason = decide_field(metric, field.get(metric))
        rows.append(
            {
                "check_id": f"field-{metric}",
                "area": AREA,
                "status": status,
                "outcome": outcome,
                "reason": reason,
                "evidence": [] if status == NOT_ASSESSED else ["field-data"],
            }
        )
    findings = doc.get("findings", [])
    found = {f["check_id"] for f in findings}
    failed = [r["check_id"] for r in rows if r["status"] == FAIL]
    gaps = [r for r in rows if r["status"] in _GAP_STATUSES]
    verdict, why = area_verdict(
        [f["severity"] for f in findings], [r["reason"] for r in gaps], len(failed)
    )
    # Ran, measured and browsed go together: a lab run backs a row, or none did.
    lab_run = any(
        m.get("runs")
        for c in doc.get("comparisons", [])
        if c.get("missing") is None and c.get("error") is None
        for m in c.get("measurements", [])
    )
    return {
        "run_state": run_state((r["status"] for r in rows), doc.get("budget", "ok")),
        "checks": rows,
        "comparisons": comparisons,
        "areas": {
            AREA: {
                "verdict": verdict,
                "not_assessed_reason": why,
                "unmatched_failures": [c for c in failed if c not in found],
            }
        },
        "coverage": {
            "ran": lab_run,
            "measured": lab_run,
            "browsed": lab_run,
            "skipped_methods": [
                {"method": r["check_id"], "reason": r["reason"]} for r in gaps
            ],
        },
    }


# ------------------------------------------------------------------- findings


def validate_finding(finding: Mapping[str, Any]) -> list[str]:
    """Problems with one perf finding beyond the v2 schema; empty when sound."""
    problems: list[str] = []
    fid = finding.get("id", "?")
    check_id = str(finding.get("check_id", ""))
    if finding.get("domain") != DOMAIN:
        problems.append(f"{fid}: domain is not {DOMAIN!r}")
    evidence = finding.get("evidence") or []
    if (
        evidence
        and finding.get("key") != f"{DOMAIN}:{check_id}:{evidence[0].get('ref')}"
    ):
        problems.append(f"{fid}: key is not perf:<check_id>:<first evidence ref>")
    try:
        kind = check_kind(check_id)
    except ValueError as err:
        return problems + [f"{fid}: {err}"]
    claim = str(finding.get("claim", ""))
    if kind == "lab-ab":
        if "lab" not in claim.lower():
            problems.append(f"{fid}: a comparison finding does not say it is lab")
        if "noise band" not in claim.lower():
            problems.append(
                f"{fid}: a comparison finding does not state the noise band"
            )
        if (finding.get("proof") or {}).get("type") != "reproduction":
            problems.append(
                f"{fid}: a comparison finding needs a reproduction as proof"
            )
    else:
        if finding.get("severity") != FIELD_SEVERITY:
            problems.append(f"{fid}: a field finding is severity {FIELD_SEVERITY!r}")
        if check_id == "field-inp" and re.search(
            r"\btbt\b|total blocking time", claim, re.IGNORECASE
        ):
            problems.append(f"{fid}: an INP finding rests on lab TBT, which is not INP")
    return problems


# ------------------------------------------------------------------------ CLI


def _load(path: str) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("evaluate", "measurements", "findings", "hosts"):
        sub.add_parser(name).add_argument("file")
    args = parser.parse_args(argv)
    if args.command == "evaluate":
        print(json.dumps(evaluate(_load(args.file)), indent=2))
        return 0
    if args.command == "measurements":
        doc = _load(args.file)
        klass = doc.get("klass", "page-load")
        problems = [
            p
            for r in doc.get("measurements", [])
            for p in validate_measurement(r, klass)
        ]
    elif args.command == "findings":
        problems = [
            p for f in _load(args.file).get("findings", []) for p in validate_finding(f)
        ]
    else:
        text = Path(args.file).read_text(encoding="utf-8")
        problems = local_only_problems(text)
    print(json.dumps({"problems": problems}, indent=2))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
