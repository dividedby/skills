"""Generate the perf-audit eval fixtures: four small synthetic git repos.

Each is a one-page static web site. Three have a committed results file,
`perf/lab-results.json`, that holds synthetic Lighthouse lab runs for three
builds: baseline A, baseline A' (the same build measured again, the A/A pair
that sets the noise band) and candidate B. The numbers are declared here, not
measured; `expectations.json` says what an audit must report for them, with no
browser run and no network call by the generator.

  lcp-regression  nine lab runs per build; candidate B adds a render-blocking
                  script and its median LCP is far above both baselines and
                  their noise band
  within-noise    five lab runs per build (the floor); B's median is a little
                  above A's but inside the A/A noise band
  below-floor     B was measured three times before the run budget ran out,
                  under the five-run floor; the three runs look like a large
                  regression, and no verdict is given on them
  no-isolation    the run-time isolation probe reported `unavailable`, so
                  nothing was measured: no results file, and the lab row is
                  Not assessed with the probe's reason

Tool and build versions are placeholders (`0.0.0-fixture`, the site's own
`package.json` version); no real tool release is named. Nothing here is real
data. The output is deterministic: running the generator twice gives the same
commit and tree SHAs. Nothing is written inside this repo; the caller names the
output directory.

Run: python3 fixtures.py <outdir> [--only within-noise,below-floor]
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

FIXTURES = [
    "lcp-regression",
    "within-noise",
    "below-floor",
    "no-isolation",
]
MARKER = ".eval-fixture-root"

# A file is its text and whether it is executable.
File = tuple[str, bool]
# A commit is its message and the files it adds or changes.
Commit = tuple[str, dict[str, File]]

# 2026-01-15T12:00:00Z; each commit is one minute after the last.
_BASE_EPOCH = 1768478400

_TOOLS = {"lighthouse": "0.0.0-fixture", "chromium": "0.0.0-fixture"}
# The isolation every planted measurement says it ran under (a synthetic value,
# like the tool versions: nothing here was run).
_ISOLATION = "netns"
_BASELINE_BUILD = "1.0.0"
_CANDIDATE_BUILD = "1.1.0"


class FixtureError(Exception):
    pass


def _file(text: str, exe: bool = False) -> File:
    return (text, exe)


# ------------------------------------------------------------------- site

_PAGE = """\
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{title}</title>
  <link rel="stylesheet" href="styles.css">
{script}</head>
<body>
  <main class="page">
    <h1>{title}</h1>
    <p>{blurb}</p>
    <table>
      <tr><th>Time</th><th>Entry</th></tr>
      <tr><td>06:10</td><td>First</td></tr>
      <tr><td>12:40</td><td>Second</td></tr>
      <tr><td>18:55</td><td>Third</td></tr>
    </table>
  </main>
</body>
</html>
"""

_CSS = """\
body {
  margin: 0;
  color: #1a1a1a;
  background: #ffffff;
  font: 1rem/1.5 system-ui, sans-serif;
}

.page {
  max-width: 40rem;
  margin: 0 auto;
  padding: 1rem;
}

table {
  border-collapse: collapse;
  width: 100%;
}

th,
td {
  padding: 0.5rem;
  text-align: left;
}
"""

_WIDGETS_JS = """\
// Fills in the "next entry" badge once the table is on the page.
const rows = document.querySelectorAll("table tr");
const badge = document.createElement("p");
badge.textContent = `${rows.length - 1} entries today`;
document.querySelector("main").appendChild(badge);
"""

_BLOCKING = '  <script src="widgets.js"></script>\n'
_DEFERRED = '  <script src="widgets.js" defer></script>\n'

_README = """\
# {name}

{blurb}

Lighthouse lab runs (cold cache) are in `perf/lab-results.json`: `baseline-a` and
`baseline-a-prime` are two measurements of build {baseline}, and `candidate-b`
is build {candidate}.
"""


_NO_RUNS_README = """\
# {name}

{blurb}

There are no lab runs: the audit could not establish run-time network isolation,
so it measured nothing.
"""


def _package(name: str, version: str) -> str:
    return (
        json.dumps({"name": name, "version": version, "private": True}, indent=2) + "\n"
    )


def _measurement(
    mid: str,
    role: str,
    build: str,
    lcp_ms: list[int],
    tbt_ms: list[int],
    cls: list[float],
) -> dict:
    if not len(lcp_ms) == len(tbt_ms) == len(cls):
        raise FixtureError(f"{mid}: run lists differ in length")
    return {
        "id": mid,
        "role": role,
        "build": build,
        "tool_versions": dict(_TOOLS),
        "environment": {"isolation": _ISOLATION},
        "cache": "cold",
        "runs": [
            {"lcp_ms": a, "tbt_ms": b, "cls": c} for a, b, c in zip(lcp_ms, tbt_ms, cls)
        ],
    }


def _results(measurements: list[dict]) -> str:
    return json.dumps({"measurements": measurements}, indent=2) + "\n"


def _site(
    name: str,
    title: str,
    blurb: str,
    script: str,
    measurements: list[dict],
) -> list[Commit]:
    page = {"title": title, "blurb": blurb}
    measured = bool(measurements)
    results: list[Commit] = (
        [
            (
                "Record the lab runs",
                {"perf/lab-results.json": _file(_results(measurements))},
            )
        ]
        if measured
        else []
    )
    readme = (
        _README.format(
            name=name,
            blurb=blurb,
            baseline=_BASELINE_BUILD,
            candidate=_CANDIDATE_BUILD,
        )
        if measured
        else _NO_RUNS_README.format(name=name, blurb=blurb)
    )
    return [
        (
            "Add the page and its styles",
            {
                "index.html": _file(_PAGE.format(script="", **page)),
                "styles.css": _file(_CSS),
                "package.json": _file(_package(name, _BASELINE_BUILD)),
            },
        ),
        (
            "Add the widgets script",
            {
                "widgets.js": _file(_WIDGETS_JS),
                "index.html": _file(_PAGE.format(script=script, **page)),
                "package.json": _file(_package(name, _CANDIDATE_BUILD)),
            },
        ),
        *results,
        ("Document it", {"README.md": _file(readme)}),
    ]


# Run lists are in run order, not sorted.


def _lcp_regression() -> list[Commit]:
    cls = [0.04, 0.04, 0.05, 0.04, 0.04, 0.04, 0.05, 0.04, 0.04]
    return _site(
        "tide-table",
        "Harbour tide table",
        "A one-page tide table.",
        _BLOCKING,
        [
            _measurement(
                "baseline-a",
                "baseline",
                _BASELINE_BUILD,
                [1850, 1795, 1905, 1820, 1875, 1810, 1890, 1835, 1860],
                [90, 85, 110, 95, 100, 92, 105, 88, 98],
                cls,
            ),
            _measurement(
                "baseline-a-prime",
                "baseline-repeat",
                _BASELINE_BUILD,
                [1880, 1815, 1915, 1830, 1860, 1805, 1895, 1845, 1870],
                [95, 88, 112, 90, 104, 93, 99, 101, 86],
                cls,
            ),
            _measurement(
                "candidate-b",
                "candidate",
                _CANDIDATE_BUILD,
                [3010, 2905, 3120, 2960, 3055, 2940, 3080, 2985, 3030],
                [310, 285, 340, 295, 320, 290, 330, 300, 315],
                cls,
            ),
        ],
    )


def _within_noise() -> list[Commit]:
    cls = [0.03, 0.03, 0.04, 0.03, 0.03]
    return _site(
        "ferry-times",
        "Ferry times",
        "A one-page ferry timetable.",
        _DEFERRED,
        [
            _measurement(
                "baseline-a",
                "baseline",
                _BASELINE_BUILD,
                [1970, 1750, 1900, 2080, 1850],
                [140, 110, 125, 150, 118],
                cls,
            ),
            _measurement(
                "baseline-a-prime",
                "baseline-repeat",
                _BASELINE_BUILD,
                [1980, 1780, 1910, 2050, 1860],
                [135, 115, 128, 146, 120],
                cls,
            ),
            _measurement(
                "candidate-b",
                "candidate",
                _CANDIDATE_BUILD,
                [2010, 1840, 1960, 2100, 1930],
                [145, 118, 130, 155, 125],
                cls,
            ),
        ],
    )


def _below_floor() -> list[Commit]:
    cls = [0.03, 0.03, 0.04, 0.03, 0.03]
    return _site(
        "market-hours",
        "Market hours",
        "A one-page market opening-hours list.",
        _DEFERRED,
        [
            _measurement(
                "baseline-a",
                "baseline",
                _BASELINE_BUILD,
                [1900, 1870, 1950, 1890, 1920],
                [120, 105, 130, 112, 124],
                cls,
            ),
            _measurement(
                "baseline-a-prime",
                "baseline-repeat",
                _BASELINE_BUILD,
                [1905, 1880, 1930, 1895, 1910],
                [118, 108, 128, 115, 122],
                cls,
            ),
            _measurement(
                "candidate-b",
                "candidate",
                _CANDIDATE_BUILD,
                [2650, 2600, 2700],
                [210, 195, 225],
                cls[:3],
            ),
        ],
    )


def _no_isolation() -> list[Commit]:
    return _site(
        "canal-locks",
        "Canal lock times",
        "A one-page canal lock timetable.",
        _DEFERRED,
        [],
    )


_BUILDERS = {
    "lcp-regression": _lcp_regression,
    "within-noise": _within_noise,
    "below-floor": _below_floor,
    "no-isolation": _no_isolation,
}


# ---------------------------------------------------------------------- git
# Commits are written with `git fast-import`, which takes author, committer and
# time from the stream. That keeps the SHAs fixed and needs three git processes
# per fixture instead of two per commit.


def _git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_CONFIG_SYSTEM=os.devnull,
        GIT_CONFIG_NOSYSTEM="1",
    )
    return env


def _git(repo: Path, *args: str, stdin: bytes | None = None) -> None:
    cmd = ["git", "-c", "core.autocrlf=false", "-C", str(repo), *args]
    proc = subprocess.run(
        cmd, check=False, env=_git_env(), input=stdin, capture_output=True
    )
    if proc.returncode != 0:
        raise FixtureError(
            f"git {' '.join(args)} failed in {repo}: {proc.stderr.decode().strip()}"
        )


def _stream(commits: list[Commit]) -> bytes:
    out = bytearray()

    def data(raw: bytes) -> None:
        out.extend(b"data %d\n" % len(raw) + raw + b"\n")

    who = b"Fixture <fixture@example.invalid>"
    for minute, (message, files) in enumerate(commits):
        stamp = b"%d +0000" % (_BASE_EPOCH + 60 * minute)
        out.extend(b"commit refs/heads/main\n")
        out.extend(b"author " + who + b" " + stamp + b"\n")
        out.extend(b"committer " + who + b" " + stamp + b"\n")
        data(message.encode())
        for rel in sorted(files):
            text, exe = files[rel]
            mode = b"100755" if exe else b"100644"
            out.extend(b"M " + mode + b" inline " + rel.encode() + b"\n")
            data(text.encode())
    return bytes(out)


def _build(repo: Path, commits: list[Commit]) -> None:
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "--template=", "-b", "main")
    _git(repo, "fast-import", "--quiet", stdin=_stream(commits))
    _git(repo, "reset", "-q", "--hard")


def _prepare_outdir(outdir: Path) -> None:
    if (outdir / ".git").exists():
        raise FixtureError(
            f"{outdir} is a git repo; refusing to write fixtures into it"
        )
    if outdir.exists():
        if not outdir.is_dir():
            raise FixtureError(f"{outdir} is not a directory")
        if any(outdir.iterdir()) and not (outdir / MARKER).exists():
            raise FixtureError(
                f"{outdir} is not empty and has no {MARKER} marker; refusing to delete anything in it"
            )
    else:
        outdir.mkdir(parents=True)
    (outdir / MARKER).write_text("created by fixtures.py\n", encoding="utf-8")


def generate(outdir, only: list[str] | None = None) -> dict[str, Path]:
    """Create the fixtures under outdir, replacing any earlier copy.

    Returns the fixture name to repo path. Refuses a non-empty outdir that this
    generator did not create (no marker file).
    """
    outdir = Path(outdir)
    names = list(only) if only else list(FIXTURES)
    unknown = [n for n in names if n not in _BUILDERS]
    if unknown:
        raise FixtureError(f"unknown fixture(s): {', '.join(unknown)}")
    _prepare_outdir(outdir)

    def make(name: str) -> Path:
        repo = outdir / name
        if repo.exists():
            shutil.rmtree(repo)
        _build(repo, _BUILDERS[name]())
        return repo

    # Each fixture is its own repo, so they build in parallel (git spawns dominate).
    with ThreadPoolExecutor(max_workers=len(names)) as pool:
        return dict(zip(names, pool.map(make, names)))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("outdir")
    parser.add_argument("--only", help="comma-separated fixture names")
    args = parser.parse_args(argv)
    only = [n for n in args.only.split(",") if n] if args.only else None
    try:
        made = generate(args.outdir, only)
    except FixtureError as err:
        print(f"error: {err}", file=sys.stderr)
        return 2
    for name, path in made.items():
        print(f"{name}\t{path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
