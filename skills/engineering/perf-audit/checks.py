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
                if first in COMMAND_WORDS or "://" in span:
                    commands.append(span)
    return commands


# Commands that reach a network without naming a host, by subcommand: a registry
# lookup or install, a fetch, a clone. `checks.py hosts` flags them with the hosts.
NETWORK_SUBCOMMANDS = {
    "pnpm": frozenset(
        ["view", "info", "add", "install", "i", "dlx", "fetch", "update", "up"]
        + ["outdated", "audit", "publish"]
    ),
    "npm": frozenset(
        ["view", "info", "show", "install", "i", "ci", "update", "outdated"]
        + ["audit", "publish", "exec", "x"]
    ),
    "yarn": frozenset(["dlx", "add", "install", "up", "upgrade", "info"]),
    "git": frozenset(["fetch", "pull", "clone", "push", "ls-remote", "remote update"]),
}
# Options of these tools that take a value, skipped when finding the subcommand.
_VALUE_OPTIONS = frozenset(
    ["-C", "-c", "-F", "--dir", "--filter", "--store-dir", "--prefix", "--git-dir"]
)


def _subcommands(tokens: Sequence[str], start: int) -> list[str]:
    """The first two words after the tool that are not options or their values."""
    words: list[str] = []
    i = start
    while i < len(tokens) and len(words) < 2:
        if tokens[i] in _VALUE_OPTIONS:
            i += 2
        elif tokens[i].startswith("-"):
            i += 1
        else:
            words.append(tokens[i])
            i += 1
    return words


def network_commands(command: str) -> list[str]:
    """What in a command line reaches a network without naming a remote host.

    The known registry and fetch subcommands (`pnpm view`, `npm info`, `git
    fetch`, `git pull`, `git clone` and the like), `curl` or `wget` with no
    loopback URL, and `npx` without `--no-install` (it downloads what is missing).
    """
    # A `<build>` placeholder is one word, so it is not read as two tokens.
    tokens = [t for t in _SPLIT.split(re.sub(r"<[^<>\s]*>", "X", command)) if t]
    found: list[str] = []
    for i, token in enumerate(tokens):
        if token in NETWORK_SUBCOMMANDS:
            words = _subcommands(tokens, i + 1)
            for sub in (" ".join(words), words[0] if words else ""):
                if sub in NETWORK_SUBCOMMANDS[token]:
                    found.append(f"{token} {sub}")
                    break
        elif token in ("curl", "wget"):
            if not any(is_loopback_host(h) for h in command_hosts(command)):
                found.append(f"{token} with no loopback URL")
        elif token == "npx" and "--no-install" not in tokens:
            found.append("npx without --no-install")
    return found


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
