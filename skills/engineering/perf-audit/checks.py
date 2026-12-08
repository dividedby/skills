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
- `validate_measurement`: what every measurement record must carry, including the
  run-time isolation (`environment.isolation`) it was measured under; `compare`
  refuses sets that differ in it.
- `decide_field`: a field row, from p75 field data or none. With no field data
  the row is `not-applicable`: the repo has no field-data source, so the method
  is neither planned nor skipped. A lab metric (TBT) never fills a field row.
- `evaluate`: the rows, run state, area verdict and coverage for a run. Coverage
  lists every check that applies as a planned method and each planned check with
  no pass or fail as skipped (`status.method_coverage`); a pass verdict with more
  than half of them skipped is `not_assessed` with the count in its reason.
- `validate_finding`: the perf finding rules on top of the v2 schema.
- `is_loopback_host`, `local_only_problems`: every host a command names is
  loopback, everywhere; outside the playbook's Setup section a command runs only
  when it is on the measurement allowlist and under `isolate.py run`
  (`measurement_refusals`), which holds it to loopback-only network at run time
  whatever its config or environment says. Measurement runs against local
  instances only.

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
"build", "cache", "environment": {"isolation"}, "runs", "warmups"?, "target"?}], "missing"?: "tool" |
"dependencies" | "untrusted" | "no-baseline" | "isolation" (with "tool": its
name, or "why": the isolation probe's reason), "error"?, "static"?}], "field": {"lcp"|"inp"|"cls": p75 or null}, "findings"?}.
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
from typing import Any, NamedTuple, cast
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
NOTHING_PLANNED_REASON = (
    "No check applies: nothing was measured and there is no field data"
)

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
# The run-time isolation a measured command ran under (`isolate.py probe`): a
# lab row measured with neither is Not assessed, since "used the network anywhere
# but Setup" cannot be ruled out.
ISOLATION_MODES = ("sandbox-exec", "netns")
ISOLATION_REASON = "Needs run-time network isolation"
ISOLATION_ADVICE = (
    "not under isolate.py run; start a session and wrap it: "
    'python3 "${CLAUDE_SKILL_DIR}/isolate.py" run $B/net -- <command>'
)

REGRESSION = "regression"
IMPROVEMENT = "improvement"
INCONCLUSIVE = "inconclusive"
BELOW_FLOOR = "below-floor"
NO_FIELD_DATA = "no-field-data"
TOOL_MISSING = "tool-missing"
DEPENDENCIES_MISSING = "dependencies-missing"
UNTRUSTED = "untrusted"
NO_BASELINE = "no-baseline"
ISOLATION_MISSING = "isolation-missing"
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
NOT_APPLICABLE = _status.NOT_APPLICABLE
ERROR = _status.ERROR

# Each outcome label and the check status it gives. `inconclusive` is a label on
# the row, not a status: the audit measured a delta and found no regression it
# can stand behind, so the row is not a pass, not a fail and nothing broke.
STATUS_OF = {
    REGRESSION: FAIL,
    IMPROVEMENT: PASS,
    INCONCLUSIVE: NOT_ASSESSED,
    BELOW_FLOOR: NOT_ASSESSED,
    NO_FIELD_DATA: NOT_APPLICABLE,
    TOOL_MISSING: NOT_ASSESSED,
    DEPENDENCIES_MISSING: NOT_ASSESSED,
    UNTRUSTED: NOT_ASSESSED,
    NO_BASELINE: NOT_ASSESSED,
    ISOLATION_MISSING: NOT_ASSESSED,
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
    "isolation": (ISOLATION_MISSING, ISOLATION_REASON),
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
    benchmark), recorded in `tool_versions` beside the tool, and the run-time
    isolation it ran under, `environment.isolation`. Micro and request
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
    environment = record.get("environment")
    need(
        isinstance(environment, Mapping)
        and environment.get("isolation") in ISOLATION_MODES,
        "environment.isolation",
        f"is missing or not one of {list(ISOLATION_MODES)}: a lab record says "
        "which run-time isolation it was measured under",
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

# Names that make an inline code span a command when one of its words is one of
# them. This only decides whether a span in prose is read as a command; what a
# command may do outside Setup is decided by the allowlist below, never by this
# set. A fenced line is always a command.
TOOL_WORDS = frozenset(
    [
        "node",
        "deno",
        "bun",
        "bunx",
        "pnpm",
        "pnpx",
        "npm",
        "npx",
        "yarn",
        "corepack",
        "pip",
        "pip3",
        "pipx",
        "uv",
        "uvx",
        "poetry",
        "conda",
        "mamba",
        "micromamba",
        "python",
        "python3",
        "playwright",
        "lighthouse",
        "vitest",
        "autocannon",
        "k6",
        "wrk",
        "hey",
        "hyperfine",
        "curl",
        "wget",
        "git",
        "gh",
        "ssh",
        "scp",
        "sftp",
        "rsync",
        "nc",
        "docker",
        "docker-compose",
        "podman",
        "podman-compose",
        "brew",
        "apt",
        "apt-get",
        "cargo",
        "rustup",
        "go",
        "gem",
        "bundle",
        "make",
        "sh",
        "bash",
        "zsh",
        "dash",
        "eval",
    ]
)
# First words that hand the rest of the span to another command.
LAUNCHER_WORDS = frozenset(
    [
        "env",
        "time",
        "timeout",
        "nice",
        "nohup",
        "command",
        "exec",
        "xargs",
        "stdbuf",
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
_PIP = re.compile(r"pip\d*(?:\.\d+)?")
_PYTHON = re.compile(r"python\d*(?:\.\d+)?")
_SPLIT = re.compile(r"[\s'\"`=,;()<>|]+")
_SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*://", re.IGNORECASE)
_SCP = re.compile(r"^[\w.-]+@([\w.-]+):")
# A file suffix that is also a top-level domain: a bare `name.sh` is a file only
# straight after an interpreter that reads it as one, otherwise a host. A name
# written with a path (`./install.sh`) is always a file.
TLD_FILE_SUFFIXES = {"sh": ("bash", "sh", "zsh"), "py": ("python",), "md": ()}
_NUM = r"(?:0x[0-9a-f]+|\d+)"
# A bare host: a name with a dot, `localhost`, a bracketed IPv6 address, an IPv4
# address in any form a resolver reads (four parts in decimal, octal or hex; a
# hex number; a decimal or octal number of 8 to 12 digits; two or three numeric parts
# before a port or a path), or one label before a port.
_BARE = re.compile(
    rf"^(?P<host>localhost|\[[0-9a-f:.]+\]|{_NUM}(?:\.{_NUM}){{3}}"
    rf"|0x[0-9a-f]+(?:\.{_NUM}){{0,2}}|\d{{8,12}}|\d+(?:\.\d+){{1,2}}(?=[:/])"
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
    if "\\" in url:  # browsers read a backslash as a slash: no host can be shown
        return None
    try:
        parts = urlsplit(url if "://" in url else f"//{url}")
        return parts.hostname
    except ValueError:
        return None


# The value of `CHROME_PATH` is a file path (an app bundle's can hold spaces and
# `.app`); it is never read as a host. Outside Setup `ENV_VALUES` judges it.
_CHROME_PATH_VALUE = re.compile(r"""\bCHROME_PATH=(?:'[^']*'|"[^"]*"|\S*)""")


def _is_file(token: str, tld: str, before: str) -> bool:
    """Whether a bare `name.<tld>` is a file and not a host."""
    if tld in FILE_SUFFIXES:
        return True
    if token.lower().endswith(f".{tld}") and tld in TLD_FILE_SUFFIXES:
        reader = before.rsplit("/", 1)[-1]
        if _PYTHON.fullmatch(reader):
            reader = "python"
        return reader in TLD_FILE_SUFFIXES[tld]
    return False


def command_hosts(command: str) -> list[str | None]:
    """Every host a command line names, in order; None where a URL has no host
    (a `<host>` placeholder cannot be shown to be local).

    Finds scheme URLs, `user@host:path` and bare `host[:port]` tokens. A bare
    name ending in a file suffix (`probe.js`) is a file; one whose suffix is
    also a top-level domain (`TLD_FILE_SUFFIXES`) is a file only straight after
    its interpreter and with no port or path. Commands pass a target as a full
    URL, so the bare form is a backstop.
    """
    hosts: list[str | None] = []
    before = ""
    for token in _SPLIT.split(_CHROME_PATH_VALUE.sub("CHROME_PATH=", command)):
        if not token:
            continue
        if _SCHEME.match(token):
            if not token.lower().startswith("file://"):
                hosts.append(url_host(token))
        elif scp := _SCP.match(token):
            hosts.append(scp.group(1))
        elif bare := _BARE.match(token):
            tld = (bare.group("tld") or "").lower()
            if not (tld and _is_file(token, tld, before)):
                hosts.append(url_host(token))
        before = token
    return hosts


_ASSIGN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")


_FENCE = re.compile(r"\s*(`{3,}|~{3,})")
_QUOTE_PREFIX = re.compile(r"^(?:\s{0,3}>)+ ?")
# A code span: a run of backticks, the text, the same run again.
_CODE_SPAN = re.compile(r"(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)")


def _markdown_lines(markdown: str) -> list[tuple[str, str]]:
    """(kind, text) per line: `fence` for a fence marker, `code` inside a fenced
    block, `text` elsewhere. A blockquote prefix is dropped first. A fence closes
    only on a marker of the same character at least as long as the one that
    opened it; a fence left open runs to the end, so its lines stay commands.
    """
    lines: list[tuple[str, str]] = []
    opened = ""
    for raw in markdown.split("\n"):
        line = _QUOTE_PREFIX.sub("", raw)
        marker = _FENCE.match(line)
        if marker and not opened:
            opened = marker.group(1)
            lines.append(("fence", line))
        elif (
            marker
            and marker.group(1)[0] == opened[0]
            and len(marker.group(1)) >= len(opened)
            and not line[marker.end() :].strip()
        ):
            opened = ""
            lines.append(("fence", line))
        else:
            lines.append(("code" if opened else "text", line))
    return lines


def _span_is_command(span: str) -> bool:
    """Whether an inline code span is a command and not a name in prose.

    A span holding a scheme URL is one (its host is checked), and so is one
    written with a `$ ` prompt or holding a command substitution. Otherwise it
    needs two words or more, and either a word that names a tool (`TOOL_WORDS`,
    any `pip` or `python` by version; a path or an opening quote or bracket
    before the name is ignored), or a first word that is a launcher, a
    `NAME=value` assignment or a `./` path. A single word (`exec`, `yarn`,
    `probe.js`) names a thing and runs nothing.
    """
    if "://" in span or span.startswith("$ ") or "$(" in span or "`" in span:
        return True
    words = span.split()
    if len(words) < 2:
        return False
    first = words[0]
    if first in LAUNCHER_WORDS or _ASSIGN.match(first) or first.startswith("./"):
        return True
    for word in words:
        name = word.lstrip("'\"(").rsplit("/", 1)[-1]
        if name in TOOL_WORDS or _PIP.fullmatch(name) or _PYTHON.fullmatch(name):
            return True
    return False


def _continues(line: str) -> bool:
    """Whether a shell line ends in a line continuation: an unescaped backslash
    outside a comment and outside quotes. A backslash after an escaped one is an
    argument, and one in a comment is comment text, so the next line stands alone.
    A line that ends inside a quote is not joined; it cannot be read and is
    refused on its own.
    """
    quote = ""
    i = 0
    while i < len(line):
        char = line[i]
        if quote == "'":
            quote = "" if char == "'" else quote
        elif char == "\\":
            if i == len(line) - 1 and not quote:
                return True
            i += 1
        elif quote:
            quote = "" if char == quote else quote
        elif char in "'\"":
            quote = char
        elif char == "#" and (i == 0 or line[i - 1] in " \t;&|"):
            return False
        i += 1
    return False


def commands_of(markdown: str) -> list[str]:
    """The commands in a Markdown document.

    Every command of a fenced code block: a line ending in a line continuation
    (`_continues`) is joined to the next, and a blank line or a `#` comment line
    is dropped. And each
    inline code span that is a command (`_span_is_command`). Prose and Markdown
    links (sources, docs) are not commands.
    """
    commands: list[str] = []
    pending = ""
    for kind, line in _markdown_lines(markdown):
        if kind == "code":
            text = line.strip()
            if _continues(line):
                pending += text[:-1].rstrip() + " "
                continue
            text = (pending + text).strip()
            pending = ""
            if text and not text.startswith("#"):
                commands.append(text)
            continue
        if pending.strip():
            commands.append(pending.strip())
        pending = ""
        if kind == "text":
            for _, span in _CODE_SPAN.findall(line):
                if _span_is_command(span.strip()):
                    commands.append(span.strip())
    if pending.strip():
        commands.append(pending.strip())
    return commands


# ------------------------------------------------------ measurement allowlist
#
# Outside Setup a command runs only when it is one of the forms below. There is
# no list of forbidden commands: a tool, subcommand, option, wrapper,
# environment variable or shell construct that is not listed is refused.
#
# Arguments a tool reads itself are held to listed option shapes. Arguments
# handed on to the repo's own code (a script's, a benchmark binary's) are free:
# that code runs under the trust rule, and this check cannot see into it.

# Environment variables a measured command may set, in the shell's `NAME=value`
# prefix or after `env`, and what each may be set to (a full match). A name set
# twice in one command is refused. None of these can select a tool's config
# file, a binary to run or a module path from inside the repo. The ones that
# name a folder take only the tool folders the playbook builds under the run's
# scratch folder `$B`, never the repo's copy (`$B/perf/<build>`), where a file
# such as `.curlrc` could change a tool's behaviour: `HOME` is `$B/home`;
# `PROBE_MODULES` is `$B/perf-tools`, or a folder in it; `TMPDIR` is `$B/tmp`
# or a folder in it. `PATH` takes `$PATH` unchanged. `CHROME_PATH`, the one that
# names a binary, takes a quoted `<placeholder>`, or a path under `$B/perf-tools`,
# `/usr`, `/opt` or `/Applications` that ends in a Chrome or Chromium binary
# name. `HOST` takes a loopback address. Any other variable (for example
# `XDG_CONFIG_HOME`, `NPM_CONFIG_*`, `CARGO_HOME`, `GOPATH`, `GOENV`,
# `CURL_HOME`, `RUSTUP_TOOLCHAIN`, `NODE_OPTIONS`) is refused.
_NO_PARENT = r"(?!.*\.\.)"
_SUBPATH = r"(?:/[A-Za-z0-9_.-]+)*"
_PLAIN_VALUE = r"[A-Za-z0-9_.-]+"
# What the last part of `CHROME_PATH` may be: a Chrome or Chromium binary.
_CHROME_NAMES = (
    "chrome|chromium|chromium-browser|google-chrome|google-chrome-stable|Chromium"
    "|Google Chrome|Google Chrome for Testing"
)
ENV_VALUES = {
    "PATH": re.compile(r"\$PATH"),
    "HOME": re.compile(r"\$B/home"),
    "TMPDIR": re.compile(rf"\$B/tmp{_NO_PARENT}{_SUBPATH}"),
    "PROBE_MODULES": re.compile(rf"\$B/perf-tools{_NO_PARENT}{_SUBPATH}"),
    "CHROME_PATH": re.compile(
        rf"__PH_[0-9a-f]+__|(?:\$B/perf-tools|/usr|/opt|/Applications)/{_NO_PARENT}"
        rf"(?:[A-Za-z0-9_. -]+/)*(?:{_CHROME_NAMES})"
    ),
    "LANG": re.compile(_PLAIN_VALUE),
    "LC_ALL": re.compile(_PLAIN_VALUE),
    "TZ": re.compile(_PLAIN_VALUE),
    "CI": re.compile(_PLAIN_VALUE),
    "NODE_ENV": re.compile(_PLAIN_VALUE),
    "PORT": re.compile(r"\d+"),
    "HOST": re.compile(r"localhost|127\.0\.0\.1|::1"),
    "NO_COLOR": re.compile(_PLAIN_VALUE),
    "GOPROXY": re.compile(r"off"),
    "GOTOOLCHAIN": re.compile(r"local"),
    "GONOPROXY": re.compile(r"none"),
    "pnpm_config_pm_on_fail": re.compile(r"ignore"),
    "pnpm_config_verify_deps_before_run": re.compile(r"false"),
    "RUSTUP_AUTO_INSTALL": re.compile(r"0"),
    "GOMAXPROCS": re.compile(r"\d+"),
}
ENV_NAMES = frozenset(ENV_VALUES)
# Between commands; and redirections, whose target is a file.
_SEPARATORS = frozenset([";", "&&", "||", "|", "&"])
# `[1|2]> file`, `[1|2]>> file`, `&> file` and `[1|2]>&1`, `[1|2]>&2`. A number is a
# file descriptor only when it touches the operator (`2>x`); `2 > x` passes the
# argument `2`. `_mark_fds` records which it is before the words are split.
_REDIRECTS = frozenset([">", ">>", ">&", "&>"])
_FD = re.compile(r"__FD(\d+)__")
# A `<placeholder>` is held as one word: `__PH_<hex of its text>__`, or
# `__PHE_...__` when it is unquoted and starts or ends its word. Run as written,
# the shell reads such a placeholder as redirections that drop that word or the
# next one, so the words after it shift; where a tool reads its own arguments
# (`_check_args`, `pnpm -C`, an environment value) an edge placeholder is refused.
_HELD = re.compile(r"__PH(E?)_((?:[0-9a-f]{2})+)__")
_EDGE = re.compile(r"__PHE_[0-9a-f]+__")
_NOT_PLAIN_ASCII = re.compile(r"[^\x20-\x7e\t]")
_UNREADABLE = (
    ("$(", "command substitution"),
    ("`", "command substitution"),
    ("/dev/tcp/", "a network device"),
    ("/dev/udp/", "a network device"),
)
_REDIRECT_TARGET = re.compile(r"[A-Za-z0-9_.:=@%+,$-][A-Za-z0-9_./:=@%+,$-]*")
_PLACEHOLDER = re.compile(r"<[A-Za-z][A-Za-z0-9 _.-]*>")
_DURATION = re.compile(r"\d+(?:\.\d+)?[smhd]?")
_SCRIPT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9:_.-]*")
_SIGNAL_OR_JOB = re.compile(r"-[A-Z0-9]+|%\d+|\d+|\$[A-Za-z_][A-Za-z0-9_]*|\$!")
# The helper that holds a measured command to loopback-only network, as the shell
# hands it over once its quotes are gone, and the session folder it takes.
_ISOLATE = re.compile(r"\$(?:\{CLAUDE_SKILL_DIR\}|CLAUDE_SKILL_DIR)/isolate\.py")
ISOLATE_SESSION = "$B/net"
# What `isolate.py` does by itself, outside a session's commands.
ISOLATE_SESSION_COMMANDS = ("start", "probe", "stop")
# Commands that need no isolation outside Setup: they read no repo code and open
# no connection. (`isolate.py start|probe|stop` is the other one.)
UNISOLATED_TOOLS = frozenset(["cd", "sleep", "kill", "wait"])
_WORD = re.compile(r"[A-Za-z0-9_./$]\S*")
_COUNT = re.compile(r"\d+")
_NUMBER = re.compile(r"\d+(?:\.\d+)?")
_METHOD = re.compile(r"[A-Z]+")
_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.,@/-]*")
_PATH = re.compile(r"/dev/null|[A-Za-z0-9_.$][A-Za-z0-9_./$-]*")
_ANY = re.compile(r".*", re.DOTALL)
_OCTET = r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)"
# The one shape of a measurement target: http or https, then `localhost`,
# `127.x.x.x` in plain decimal or `[::1]`, an optional port (digits, or a
# placeholder followed by the path), then a path. No user info, no other
# spelling of the address, no backslash.
_LOOPBACK_URL = re.compile(
    rf"https?://(?:localhost|127\.{_OCTET}\.{_OCTET}\.{_OCTET}|\[::1\])"
    r"(?::(?:\d{1,5}(?![^/?#])|__PH_[0-9a-f]+__(?=[/?#])))?(?:[/?#][^\s\\]*)?"
)
_GO_PACKAGE = re.compile(r"\.{1,3}(?:/[\w.-]+)*")
_CHROME_FLAG = r"--headless(?:=new)?|--no-sandbox|--disable-gpu"
ELLIPSIS = "..."
# A measured command is refused unread past this length.
MAX_COMMAND = 10_000


class ArgForm(NamedTuple):
    """The arguments one allowlisted tool may be given.

    `flags`: a whole word that is an allowed option. `values`: options whose
    value is the next word, and what that value must look like. `urls`: `one`
    or `many` when every word that is not an option must be a loopback URL
    (`_LOOPBACK_URL`), else empty and such a word must match `positional`.
    `free_after`: a word after which the rest belongs to the program being
    run. `free_after_positional`: the same, after the first positional.
    """

    flags: re.Pattern[str]
    values: Mapping[str, re.Pattern[str]] = {}
    urls: str = ""
    positional: re.Pattern[str] = _WORD
    free_after: frozenset[str] = frozenset()
    free_after_positional: bool = False


def _vals(pattern: re.Pattern[str], options: str) -> dict[str, re.Pattern[str]]:
    return dict.fromkeys(options.split(), pattern)


def _opts(text: str) -> frozenset[str]:
    return frozenset(text.split())


_CARGO = ArgForm(
    flags=re.compile(
        r"--release|--all-features|--no-default-features|--workspace|--locked"
        r"|--no-run|-q|-v|--features=[\w,/-]+"
    ),
    values={
        **_vals(_NAME, "-p --package --bench --bin --test --example --profile"),
        **_vals(_NAME, "--features"),
        **_vals(_PATH, "--manifest-path"),
        **_vals(_COUNT, "-j"),
    },
    free_after=frozenset(["--"]),
)
_GO_FLAGS = (
    r"-(?:bench|benchtime|count|cpu|run|timeout|tags)=\S+|-benchmem|-v|-short|-race"
)
ARG_FORMS = {
    "lighthouse": ArgForm(
        flags=re.compile(
            r"--quiet|--(?:only-categories|only-audits|output|preset|form-factor"
            r"|throttling-method)=[\w,-]+|--output-path=(?:[A-Za-z0-9_.$][A-Za-z0-9_./$-]*)"
            rf"|--chrome-flags=(?:{_CHROME_FLAG})(?: (?:{_CHROME_FLAG}))*"
        ),
        urls="one",
    ),
    "autocannon": ArgForm(
        flags=re.compile(r"-j|--json|-l|--latency"),
        values={
            **_vals(
                _COUNT,
                "-c --connections -d --duration -p --pipelining -a --amount -w"
                " --workers",
            ),
            **_vals(_METHOD, "-m --method"),
        },
        urls="one",
    ),
    "curl": ArgForm(
        flags=re.compile(r"-[sSfiIv]+|--silent|--show-error|--fail|--include|--head"),
        values={
            **_vals(_PATH, "-o --output"),
            **_vals(_ANY, "-w --write-out -H --header -d --data"),
            **_vals(_METHOD, "-X --request"),
            **_vals(_NUMBER, "-m --max-time"),
        },
        urls="many",
    ),
    "vitest bench": ArgForm(
        flags=re.compile(
            r"--run|--(?:outputJson|compare)=[A-Za-z0-9_.$][A-Za-z0-9_./$-]*"
        )
    ),
    "python -m pytest": ArgForm(
        flags=re.compile(
            r"-q|-x|-v|--benchmark-only|--benchmark-autosave"
            r"|--benchmark-json=[A-Za-z0-9_.$][A-Za-z0-9_./$-]*"
        ),
        values=_vals(re.compile(r"[\w ()\[\].-]+"), "-k"),
    ),
    "cargo bench": _CARGO,
    "cargo test": _CARGO,
    "cargo run": _CARGO,
    "cargo build": _CARGO,
    "go test": ArgForm(
        flags=re.compile(_GO_FLAGS),
        positional=_GO_PACKAGE,
        free_after=frozenset(["-args"]),
    ),
    "go run": ArgForm(
        flags=re.compile(_GO_FLAGS),
        positional=_GO_PACKAGE,
        free_after_positional=True,
    ),
    "go build": ArgForm(
        flags=re.compile(_GO_FLAGS), values=_vals(_PATH, "-o"), positional=_GO_PACKAGE
    ),
}
CARGO_OFFLINE = frozenset(["--offline", "--frozen"])
# pnpm runs only with both of these (name -> the one value allowed).
PNPM_NO_FETCH = {
    "pnpm_config_pm_on_fail": "ignore",
    "pnpm_config_verify_deps_before_run": "false",
}
# Installed binaries `pnpm <name>` may run without `exec`. None is a pnpm command.
PNPM_BINS = frozenset(["lighthouse", "vitest", "autocannon"])
NODE_FLAGS = frozenset(["--expose-gc", "--cpu-prof", "--heap-prof"])
NODE_SCRIPT = (".js", ".mjs", ".cjs", ".ts")
HYPERFINE_FLAGS = frozenset(["-N", "--show-output"])
HYPERFINE_NUMBER_OPTIONS = _opts("-w --warmup -r --runs -m --min-runs -M --max-runs")
HYPERFINE_PATH_OPTIONS = frozenset(["--export-json", "--export-markdown"])
HYPERFINE_COMMAND_OPTIONS = _opts("-p --prepare -c --cleanup")

# The commands a measurement may run outside Setup and the form of each, for the
# reader; the rules are the `_check_*` functions and `ARG_FORMS`. `python` is any
# python by version. `<command> --version` is allowed for every entry, but `pnpm`
# and `cargo` still need their settings, and `go` has `version` instead.
MEASUREMENT_ALLOWLIST = {
    "node": "[--expose-gc|--cpu-prof|--heap-prof] <script.js|.mjs|.cjs|.ts> [its args]",
    "python": "<file.py> [its args] | -m pytest [listed options, paths]"
    ' | "${CLAUDE_SKILL_DIR}/isolate.py" start|probe|stop $B/net'
    ' | "${CLAUDE_SKILL_DIR}/isolate.py" run $B/net -- <any listed command>',
    "pnpm": "pnpm_config_pm_on_fail=ignore pnpm_config_verify_deps_before_run=false pnpm"
    " [-C <dir>] exec <allowlisted command> | [-C <dir>] run <script> [its args]"
    " | [-C <dir>] start | [-C <dir>] <lighthouse|vitest|autocannon> ...",
    "lighthouse": "<one loopback URL> [listed options]",
    "autocannon": "[listed options] <one loopback URL>",
    "vitest": "bench [--run, --outputJson=, --compare=, filters]",
    "curl": "[listed options] <loopback URL>...",
    "hyperfine": "[listed options] <allowlisted command line>...",
    "cargo": "RUSTUP_AUTO_INSTALL=0 cargo <bench|test|run|build> <--offline|--frozen> "
    "[listed options] [-- its args]",
    "go": "GOPROXY=off GONOPROXY=none go <test|run|build> [listed options, ./packages] | GOTOOLCHAIN=local"
    " go <test|run|build> -mod=vendor [the same] | version",
    "cd": "<dir>",
    "sleep": "<duration>",
    "kill": "[-SIGNAL] <pid|%job|$VAR>...",
    "wait": "[<pid|%job|$VAR>...]",
}
ALLOWLIST_ADVICE = (
    "not on the measurement allowlist; move it to Setup or add it to the allowlist"
)


# Shell parameters a measured command may name: the run's scratch folder, a
# process id, the caller's PATH, this skill's folder, and `$!`.
PARAMETERS = ("B", "PID", "PATH", "CLAUDE_SKILL_DIR")
_PARAMETER = re.compile(
    rf"\$(?:(?:{'|'.join(PARAMETERS)})(?![A-Za-z0-9_])"
    rf"|\{{(?:{'|'.join(PARAMETERS)})\}}|!)"
)
_BRACKET_HOST = re.compile(r"\[[0-9A-Fa-f:.]+\]")
_EXPANDS = "{}*?[]~\\`$"
_WORD_END = " \t\r\n;&|<>()"


class _Refused(Exception):
    """A command the allowlist does not hold; the message says what is missing."""


def _restore(text: str) -> str:
    """The text with each held placeholder written as it was."""
    return _HELD.sub(lambda m: bytes.fromhex(m.group(2)).decode("ascii"), text)


def _no_edge_placeholder(word: str) -> None:
    if _EDGE.search(word):
        raise _Refused(
            f"the placeholder in {word} starts or ends its word: quote the word, "
            "since the shell would read < and > there as redirections"
        )


def _plain_words(text: str) -> None:
    """Refuse a word the shell would expand before the command runs.

    Outside quotes: brace expansion, a glob (`*`, `?`, `[`), a leading `~`,
    `$` other than a listed parameter (`PARAMETERS`, `$!`) or one that ends a
    word (`-run=^$`), a backtick, a backslash escape and a `#` that starts a
    word (a comment). The `[::1]` of a URL is the one bracket allowed. Inside
    double quotes: `$` other than a listed parameter, a backtick and a backslash.
    Inside single quotes everything is literal. Names the word it refused.
    """
    quote = ""
    word = ""
    bad = ""
    i = 0
    while i <= len(text):
        char = text[i] if i < len(text) else " "
        if quote == "'":
            quote = "" if char == "'" else quote
        elif quote == '"' and char == '"':
            quote = ""
        elif char == "$" and (param := _PARAMETER.match(text, i)):
            word += param.group(0)
            i += len(param.group(0))
            continue
        elif char == "$" and text[i + 1 : i + 2] in ("", *_WORD_END, *quote):
            pass  # a `$` ending a word, or a quoted string, is a plain character
        elif quote == '"':
            if char in "$`\\":
                bad = bad or char
        elif char in "'\"":
            quote = char
        elif char in _WORD_END:
            if bad:
                raise _Refused(f"the word {word} uses shell expansion ({bad})")
            word, bad = "", ""
            i += 1
            continue
        elif (
            char == "[" and word.endswith("://") and (b := _BRACKET_HOST.match(text, i))
        ):
            word += b.group(0)
            i += len(b.group(0))
            continue
        elif char in _EXPANDS or (char == "#" and not word):
            bad = bad or char
        word += char
        i += 1
    if bad:  # the line ends inside a quote; the tokenizer would refuse it anyway
        raise _Refused(f"the word {word[:-1]} uses shell expansion ({bad})")


def _quoted_at(text: str) -> list[str]:
    """The quote character each position of a line is inside, or ``."""
    state: list[str] = []
    quote = ""
    for char in text:
        if quote:
            state.append(quote)
            quote = "" if char == quote else quote
        else:
            quote = char if char in "'\"" else ""
            state.append(quote)
    return state


def _hold_placeholders(text: str) -> str:
    """Each `<placeholder>` as one held word (`_HELD`), marked as an edge when
    it is outside quotes and starts or ends its word."""
    quoted = _quoted_at(text)

    def hold(match: re.Match[str]) -> str:
        start, end = match.span()
        edge = not quoted[start] and (
            start == 0
            or text[start - 1] in _WORD_END
            or end == len(text)
            or text[end] in _WORD_END
        )
        return f"__PH{'E' if edge else ''}_{match.group(0).encode('ascii').hex()}__"

    return _PLACEHOLDER.sub(hold, text)


def _mark_fds(text: str) -> str:
    """Write the file descriptor of a redirection as its own word, `__FD<n>__`.

    A run of digits is a file descriptor only when it is a whole unquoted word
    that touches the `>` after it (`2>x`, `2>&1`). With a space between
    (`-m 2 > x`) the number is an argument and stays one.
    """
    out: list[str] = []
    quote = ""
    digits = 0  # length of the current word when it is unquoted digits only, else 0
    in_word = False
    for char in text:
        if quote:
            quote = "" if char == quote else quote
            digits = 0
        elif char in "'\"":
            quote = char
            digits, in_word = 0, True
        elif char == ">" and digits:
            number = "".join(out[len(out) - digits :])
            del out[len(out) - digits :]
            out.append(f"__FD{number}__ ")
            digits, in_word = 0, False
        elif char in _WORD_END:
            digits, in_word = 0, False
        else:
            digits = digits + 1 if char.isdigit() and (digits or not in_word) else 0
            in_word = True
        out.append(char)
    return "".join(out)


def _tokens(command: str) -> list[str]:
    """The words and operators of a line.

    Refuses what cannot be read as plain words: command substitution, a
    backtick, an open quote, the bash network devices, a character that is not
    printable ASCII (the shell and this reader split words at different ones).
    """
    for mark, what in _UNREADABLE:
        if mark in command:
            raise _Refused(f"{what} cannot be read")
    if odd := _NOT_PLAIN_ASCII.search(command):
        raise _Refused(f"the character {odd.group(0)!r} is not plain ASCII")
    text = _hold_placeholders(command.strip().removeprefix("$ "))
    _plain_words(text)
    lexer = shlex.shlex(_mark_fds(text), posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        return list(lexer)
    except ValueError:
        raise _Refused("an open quote cannot be read") from None


def _is_operator(token: str) -> bool:
    return bool(token) and all(c in "();<>|&" for c in token)


def _check_redirect_target(target: str) -> None:
    """A redirection writes `/dev/null`, a file path under the working folder
    (relative) or one under `$B`, the scratch folder. Never another `/dev/`
    path (bash opens `/dev/tcp/<host>/<port>` as a socket, however it is
    spelled once the quotes are gone), another absolute path, or a name that
    is not plain."""
    if target == "/dev/null":
        return
    if "/dev/" in f"/{target}/" or not _REDIRECT_TARGET.fullmatch(target):
        raise _Refused(f"the redirect target {target} is not a plain file")


def _segments(tokens: Sequence[str]) -> list[list[str]]:
    """The words of each simple command, split at `; && || | &`.

    A redirection is dropped with its target and its file descriptor
    (`_mark_fds`): `[1|2]> file`, `[1|2]>> file`, `&> file`, and `[1|2]>&1` or
    `>&2`. Any other descriptor or operator (grouping, input redirection, a
    here-document, process substitution, `>&3`, `>& file`) is refused.
    """
    segments: list[list[str]] = [[]]
    redirected = [False]
    fd = ""
    i = 0
    while i < len(tokens):
        token = tokens[i]
        i += 1
        if marked := _FD.fullmatch(token):
            fd = marked.group(1)
            if fd not in ("1", "2") or tokens[i : i + 1] not in ([">"], [">>"], [">&"]):
                raise _Refused(f"the file descriptor {fd} is not allowed here")
        elif not _is_operator(token):
            segments[-1].append(token)
        elif token in _SEPARATORS:
            segments.append([])
            redirected.append(False)
        elif token in _REDIRECTS and i < len(tokens) and not _is_operator(tokens[i]):
            target = tokens[i]
            redirected[-1] = True
            i += 1
            if token == ">&":
                if target not in ("1", "2"):
                    raise _Refused(f"{fd}>&{target} is not allowed: only >&1 and >&2")
            else:
                _check_redirect_target(target)
            fd = ""
        else:
            raise _Refused(f"the shell operator {token} is not allowed")
    if any(wrote and not segment for segment, wrote in zip(segments, redirected)):
        raise _Refused("a redirection has no command")
    return [segment for segment in segments if segment]


def _isolate_run(words: Sequence[str], i: int) -> bool:
    """Whether the words from i are `python <isolate.py> run $B/net --` and
    something after it: the one shape of the isolation wrapper."""
    return (
        len(words) > i + 5
        and bool(_PYTHON.fullmatch(words[i]))
        and bool(_ISOLATE.fullmatch(words[i + 1]))
        and words[i + 2 : i + 5] == ["run", ISOLATE_SESSION, "--"]
    )


def _prefix(words: Sequence[str]) -> tuple[dict[str, str], int, bool]:
    """(the environment the command's own words set, index of the command word,
    whether it runs under `isolate.py run`).

    Reads `NAME=value` words and the wrappers `env [-i]`, `time [-p]`,
    `timeout <duration>`, `nice [-n <number>]` and `python <isolate.py> run
    $B/net --`. `env -i` drops what was set before it. Any other wrapper, or
    wrapper option, is refused.

    A `NAME=value` word counts only at the very start of the command (the
    shell's prefix assignments) or as an argument of `env`. After `timeout`,
    `time`, `nice` or `isolate.py run --`, which exec their arguments unchanged,
    it would be run as the program, so it is refused: use `env NAME=value`.
    """
    env: dict[str, str] = {}
    seen: set[str] = set()
    isolated = False
    in_env = False  # the words just read are `env` and its assignments
    started = False  # a word other than a prefix assignment has been read
    i = 0
    while i < len(words):
        word = words[i]
        if not _ASSIGN.match(word) and word != "env":
            in_env = False
        if _ASSIGN.match(word) and started and not in_env:
            raise _Refused(
                f"{word.split('=', 1)[0]}=... after a wrapper would be run as the "
                "program: set it with `env NAME=value <command>`"
            )
        if not _ASSIGN.match(word):
            started = True
        if _isolate_run(words, i):
            if isolated:
                raise _Refused("isolate.py run is nested")
            isolated = True
            i += 5
        elif _ASSIGN.match(word):
            name, value = word.split("=", 1)
            if name not in ENV_NAMES:
                raise _Refused(f"the environment variable {name} is not listed")
            if name in seen:
                raise _Refused(f"{name} is set twice")
            _no_edge_placeholder(value)
            if not ENV_VALUES[name].fullmatch(value):
                raise _Refused(f"{name}={value} is not a value allowed for {name}")
            seen.add(name)
            env[name] = value
            i += 1
        elif word == "env":
            in_env = True
            i += 1
            if words[i : i + 1] == ["-i"]:
                env.clear()
                i += 1
            if words[i : i + 1] and words[i].startswith("-"):
                raise _Refused(f"env takes only -i here, not {words[i]}")
        elif word == "time":
            i += 2 if words[i + 1 : i + 2] == ["-p"] else 1
        elif word == "timeout":
            if not (words[i + 1 : i + 2] and _DURATION.fullmatch(words[i + 1])):
                raise _Refused("timeout takes a duration and no option here")
            i += 2
        elif word == "nice":
            if words[i + 1 : i + 2] == ["-n"]:
                if not (words[i + 2 : i + 3] and words[i + 2].lstrip("-").isdigit()):
                    raise _Refused("nice -n takes a number")
                i += 3
            else:
                i += 1
        else:
            break
    return env, i, isolated


def _check_args(name: str, args: Sequence[str]) -> None:
    """Hold a tool's arguments to its `ARG_FORMS` entry."""
    form = ARG_FORMS[name]
    urls = 0
    i = 0
    while i < len(args):
        word = args[i]
        i += 1
        if word in form.free_after:
            break
        _no_edge_placeholder(word)
        if word in form.values:
            if i >= len(args) or not form.values[word].fullmatch(args[i]):
                raise _Refused(
                    f"{name} {word} needs a value of its kind, not "
                    f"{args[i] if i < len(args) else 'nothing'}"
                )
            _no_edge_placeholder(args[i])
            i += 1
        elif word.startswith("-"):
            if "://" in word or not form.flags.fullmatch(word):
                raise _Refused(f"the {name} option {word} is not listed")
        elif form.urls:
            if not _LOOPBACK_URL.fullmatch(word):
                raise _Refused(
                    f"{name} takes a loopback URL (http://localhost, 127.x.x.x or "
                    f"[::1]), not {word}"
                )
            urls += 1
        elif "://" in word or not form.positional.fullmatch(word):
            raise _Refused(f"{name} does not take {word}")
        elif form.free_after_positional:
            break
    if form.urls and not urls:
        raise _Refused(f"{name} needs a loopback URL")
    if form.urls == "one" and urls > 1:
        raise _Refused(f"{name} takes one URL")


def _check_script(tool: str, args: Sequence[str], flags: frozenset[str]) -> None:
    suffixes = (".py",) if tool == "python" else NODE_SCRIPT
    i = 0
    while i < len(args) and args[i] in flags:
        i += 1
    script = args[i] if i < len(args) else ""
    if not script.endswith(suffixes) or script.startswith("-") or "://" in script:
        raise _Refused(f"{tool} runs a script file ({', '.join(suffixes)})")


def _check_hyperfine(args: Sequence[str]) -> None:
    commands = 0
    i = 0
    while i < len(args):
        word = args[i]
        i += 1
        if word in HYPERFINE_FLAGS:
            continue
        if word.startswith("-"):
            if i >= len(args):
                raise _Refused(f"hyperfine {word} needs a value")
            value = args[i]
            i += 1
            if word in HYPERFINE_NUMBER_OPTIONS:
                if not value.isdigit():
                    raise _Refused(f"hyperfine {word} takes a number, not {value}")
                continue
            if word in HYPERFINE_PATH_OPTIONS:
                if not _PATH.fullmatch(value) or _EDGE.search(value):
                    raise _Refused(f"hyperfine {word} takes a file, not {value}")
                continue
            if word not in HYPERFINE_COMMAND_OPTIONS:
                raise _Refused(f"the hyperfine option {word} is not listed")
            word = value
        else:
            commands += 1
        inner = _refusals(_restore(word))
        if inner:
            raise _Refused(f"hyperfine would run {inner[0]}")
    if not commands:
        raise _Refused("hyperfine needs a command")


def _check_go(args: Sequence[str], env: Mapping[str, str]) -> None:
    if args == ["version"]:
        # A `toolchain` line in the repo's go.mod makes even `go version`
        # download that toolchain unless it is told not to.
        if env.get("GOTOOLCHAIN") != "local" and not (
            env.get("GOPROXY") == "off" and env.get("GONOPROXY") == "none"
        ):
            raise _Refused(
                "go version needs GOTOOLCHAIN=local, or GOPROXY=off and "
                "GONOPROXY=none, set in its own command, so that a toolchain "
                "line in the repo cannot download a toolchain"
            )
        return
    name = f"go {args[0]}" if args else "go"
    if name not in ARG_FORMS:
        raise _Refused("go runs only test, run, build and version")
    vendored = args[1:2] == ["-mod=vendor"]
    vendor_only = vendored and env.get("GOTOOLCHAIN") == "local"
    if env.get("GOPROXY") != "off" and not vendor_only:
        raise _Refused(
            "go needs GOPROXY=off and GONOPROXY=none, or GOTOOLCHAIN=local with "
            "-mod=vendor straight after the subcommand, set in its own command"
        )
    # GOPRIVATE or GONOPROXY (in the caller's environment, or from `go env -w`)
    # sends a module past the proxy setting; GONOPROXY=none takes that away.
    if (
        env.get("GOPROXY") == "off"
        and not vendor_only
        and env.get("GONOPROXY") != "none"
    ):
        raise _Refused(
            "go with GOPROXY=off also needs GONOPROXY=none, set in its own command, "
            "so that GOPRIVATE cannot fetch past the proxy setting"
        )
    _check_args(name, args[2 if vendored else 1 :])


def _check_pnpm(args: Sequence[str], env: Mapping[str, str]) -> None:
    # The repo's `packageManager` field makes pnpm download that version, and a
    # missing dependency makes it install; both settings turn that off.
    for name, value in PNPM_NO_FETCH.items():
        if env.get(name) != value:
            raise _Refused(
                f"pnpm needs {name}={value}, set in its own command, so that it "
                "cannot download itself or install dependencies"
            )
    if args == ["--version"]:
        return
    rest = list(args)
    if rest[:1] and rest[0] in ("-C", "--dir"):
        if len(rest) < 2 or rest[1].startswith("-"):
            raise _Refused("pnpm -C needs a folder")
        _no_edge_placeholder(rest[1])
        rest = rest[2:]
    if rest[:1] == ["exec"]:
        if rest[1:] != [ELLIPSIS]:
            _check_command(rest[1:], env)
    elif rest[:1] == ["run"]:
        if not (rest[1:2] and _SCRIPT_NAME.fullmatch(rest[1])) or _HELD.search(rest[1]):
            raise _Refused("pnpm run needs a script name straight after it")
    elif rest[:1] and rest[0] in PNPM_BINS:
        _check_command(rest, env)
    elif rest != ["start"]:
        raise _Refused(
            f"pnpm runs only exec, run, start or {sorted(PNPM_BINS)}, after -C <dir> "
            "at most"
        )


def _check_command(words: Sequence[str], env: Mapping[str, str]) -> None:
    """Raise `_Refused` unless the words are one allowlisted invocation."""
    if not words:
        raise _Refused("there is no command")
    tool, args = words[0], list(words[1:])
    if _PYTHON.fullmatch(tool):
        tool = "python"
    if tool not in MEASUREMENT_ALLOWLIST:
        raise _Refused(f"{words[0]} is not a listed command")
    # A tool that can fetch itself or a toolchain from the repo's own files is
    # checked even for --version: the settings it needs are judged by its branch.
    if args == ["--version"] and tool not in ("pnpm", "cargo", "go"):
        return
    if tool == "node":
        _check_script(tool, args, NODE_FLAGS)
    elif tool == "python":
        if args[:2] == ["-m", "pytest"]:
            _check_args("python -m pytest", args[2:])
        elif args[:1] and _ISOLATE.fullmatch(args[0]):
            # `run` is read by `_prefix`; reached here it is not wrapping anything.
            if args[1:] not in [[c, ISOLATE_SESSION] for c in ISOLATE_SESSION_COMMANDS]:
                raise _Refused(
                    "isolate.py takes start, probe or stop with "
                    f"{ISOLATE_SESSION}, or run {ISOLATE_SESSION} -- <command>"
                )
        else:
            _check_script(tool, args, frozenset())
    elif tool == "pnpm":
        _check_pnpm(args, env)
    elif tool in ("lighthouse", "autocannon", "curl"):
        _check_args(tool, args)
    elif tool == "vitest":
        if args[:1] != ["bench"]:
            raise _Refused("vitest runs only bench")
        _check_args("vitest bench", args[1:])
    elif tool == "hyperfine":
        _check_hyperfine(args)
    elif tool == "cargo":
        name = f"cargo {args[0]}" if args else "cargo"
        version = args == ["--version"]
        if not version and (
            name not in ARG_FORMS or not (args[1:2] and args[1] in CARGO_OFFLINE)
        ):
            raise _Refused(
                "cargo runs only bench, test, run and build, with --offline or "
                "--frozen straight after the subcommand"
            )
        # A rust-toolchain file in the repo copy makes rustup download a toolchain
        # before cargo starts, even for --version; --offline does not stop that.
        if env.get("RUSTUP_AUTO_INSTALL") != "0":
            raise _Refused(
                "cargo needs RUSTUP_AUTO_INSTALL=0, set in its own command, so that "
                "a rust-toolchain file in the repo cannot download a toolchain"
            )
        if not version:
            _check_args(name, args[2:])
    elif tool == "go":
        _check_go(args, env)
    elif tool == "cd":
        if len(args) != 1 or args[0].startswith("-"):
            raise _Refused("cd takes one folder")
    elif tool == "sleep":
        if not (len(args) == 1 and _DURATION.fullmatch(args[0])):
            raise _Refused("sleep takes a duration")
    elif not all(_SIGNAL_OR_JOB.fullmatch(a) for a in args):  # kill, wait
        raise _Refused(f"{tool} takes a signal, a job or a process id")


def _needs_no_isolation(words: Sequence[str]) -> bool:
    """`cd`, `sleep`, `kill`, `wait` and `isolate.py start|probe|stop`."""
    if words[0] in UNISOLATED_TOOLS:
        return True
    return (
        bool(_PYTHON.fullmatch(words[0]))
        and words[1:2] != []
        and bool(_ISOLATE.fullmatch(words[1]))
        and words[2:] in [[c, ISOLATE_SESSION] for c in ISOLATE_SESSION_COMMANDS]
    )


def _refusals(command: str, require_isolation: bool = False) -> list[str]:
    try:
        segments = _segments(_tokens(command))
    except _Refused as err:
        return [f"{command.strip()}: {ALLOWLIST_ADVICE} ({_restore(str(err))})"]
    refusals: list[str] = []
    for words in segments:
        if len(words) == 1 and _SCHEME.match(words[0]):
            continue
        try:
            env, start, isolated = _prefix(words)
            _check_command(words[start:], env)
            if isolated and words[start] in UNISOLATED_TOOLS:
                raise _Refused(
                    f"{words[start]} is run by the shell, not under isolate.py run"
                )
            if (
                require_isolation
                and not isolated
                and not _needs_no_isolation(words[start:])
            ):
                refusals.append(_restore(f"{' '.join(words)}: {ISOLATION_ADVICE}"))
        except _Refused as err:
            shown = _restore(f"{' '.join(words)}: {ALLOWLIST_ADVICE} ({err})")
            refusals.append(shown)
    return refusals


def measurement_refusals(command: str, require_isolation: bool = False) -> list[str]:
    """Why a command line may not run outside Setup; empty when it may.

    The line is split into simple commands at `; && || | &`, and each must be on
    the measurement allowlist by itself: optional `NAME=value` words and
    wrappers (`_prefix`), then one invocation in a listed form
    (`MEASUREMENT_ALLOWLIST`). Everything else is refused, and the reason names
    the command. A line that cannot be read (command substitution, grouping, an
    open quote) is refused whole. A lone URL names a page and runs nothing; its
    host is checked by `non_local_hosts`.

    With `require_isolation` (what `local_only_problems` asks for) each command
    must also run under `isolate.py run`, apart from `cd`, `sleep`, `kill`,
    `wait` and `isolate.py start|probe|stop`. A wrapped `hyperfine` is the one
    wrapped command: what it runs inside is not wrapped again.
    """
    if len(command) > MAX_COMMAND:
        return [
            (
                f"{command.strip()[:80]}...: {ALLOWLIST_ADVICE} (longer than "
                f"{MAX_COMMAND} characters)"
            )
        ]
    for mark in ("__PH", "__FD"):
        if mark in command:
            return [f"{command.strip()}: {ALLOWLIST_ADVICE} ({mark} cannot be read)"]
    return _refusals(command, require_isolation)


def split_setup(markdown: str) -> tuple[str, str]:
    """(the `## Setup` section, everything else) of a Markdown document.

    Setup is the one declared place a run may use the network, to install tools
    and dependencies. It ends at the next level-2 heading; a heading inside a
    fenced block does not count.
    """
    setup: list[str] = []
    rest: list[str] = []
    in_setup = False
    for kind, line in _markdown_lines(markdown):
        if kind == "text" and line.startswith("## "):
            in_setup = line[3:].strip() == "Setup"
        (setup if in_setup else rest).append(line)
    return "\n".join(setup), "\n".join(rest)


def local_only_problems(markdown: str) -> list[str]:
    """Every command in a document that may leave the machine.

    A host that is not loopback is a problem anywhere, Setup included: no
    measurement target, and no setup, names a remote host. Outside the Setup
    section a command that is not on the measurement allowlist is a problem,
    and so is one that does not run under `isolate.py run` (the allowlist and
    the settings it requires are the first layer; run-time isolation is the
    second).
    """
    problems = [f"{h!r} in: {c}" for c, h in non_local_hosts(markdown)]
    for command in commands_of(split_setup(markdown)[1]):
        problems += measurement_refusals(command, require_isolation=True)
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

    No data means no field-data source: `not-applicable`, never failed and never
    planned or skipped, so a measured lab regression keeps its verdict. `tbt` and
    any other lab-only metric is refused: lab TBT is not INP and never fills a
    field row.
    """
    if metric in LAB_ONLY:
        raise ValueError(f"{metric} is a lab metric: TBT is not INP")
    if metric not in VITALS:
        raise ValueError(f"unknown vital {metric!r}: expected one of {list(VITALS)}")
    if p75 is None:
        return NOT_APPLICABLE, NO_FIELD_DATA, NO_FIELD_REASON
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
    # Isolation changes what a command can do, so sets taken under different
    # isolation are not comparable.
    isolations = {r["environment"]["isolation"] for r in records}
    if len(isolations) > 1:
        raise ValueError(
            f"sets measured under different isolation {sorted(isolations)} cannot "
            "be compared: measure every set in one session"
        )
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
        elif c["missing"] == "isolation" and c.get("why"):
            reason = f"{ISOLATION_REASON}: {c['why']}"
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
    severities: Sequence[str],
    gap_reasons: Sequence[str],
    failures: int = 0,
    planned: Sequence[str] | None = None,
    skipped: Sequence[Mapping[str, str]] = (),
) -> tuple[str, str | None]:
    """The area's (verdict, not_assessed_reason).

    Worst first: a blocker is `not_ready`; a high or med finding, or any failed
    check, is `ready_with_fixes`; a gap (a check nobody could decide) is
    `not_assessed` with the first gap's reason; only a low finding with no failed
    check, or nothing, gives `ready`. A regression's finding is low only when its
    check failed, so a low regression is `ready_with_fixes`. A gap is never rolled
    up into `ready`.

    `planned` and `skipped` are the coverage lists. A `ready` or
    `ready_with_fixes` verdict with more than half of the planned methods skipped
    becomes `not_assessed` with the count in its reason (`status.settle_verdict`),
    and a `ready` verdict with nothing planned (every row not applicable) is
    `not_assessed` too; `not_ready` is never downgraded.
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
    if verdict == "ready" and planned is not None and not planned:
        return "not_assessed", NOTHING_PLANNED_REASON
    return _status.settle_verdict(verdict, None, planned or (), skipped)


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
                "evidence": ["field-data"] if status in (PASS, FAIL) else [],
            }
        )
    findings = doc.get("findings", [])
    found = {f["check_id"] for f in findings}
    failed = [r["check_id"] for r in rows if r["status"] == FAIL]
    gaps = [r for r in rows if r["status"] in _GAP_STATUSES]
    planned, skipped = _status.method_coverage(
        (r["check_id"], r["status"], r["reason"]) for r in rows
    )
    verdict, why = area_verdict(
        [f["severity"] for f in findings],
        [r["reason"] for r in gaps],
        len(failed),
        planned,
        skipped,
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
            "planned_methods": planned,
            "skipped_methods": skipped,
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
