"""Generate the data-audit eval fixtures: twelve small synthetic git repos.

Each is a few-file Python subject for the data-audit skill (ingestion, sync, a
persisted store and a domain calculation). Eleven plant or guard one data defect;
`expectations.json` says what an audit must report for each.

  stale-schema                the loader defaults a renamed column to 0
  duplicate-on-retry          a retry wrapper re-runs a write that already landed
  partial-page                a paged source is read to its first page only
  time-zone-boundary          events fall on the UTC day, not the documented day
  rounding-edge               `round` is banker's rounding; the docs say half up
  source-unavailable          a failed fetch is stamped as a fresh one
  partial-source-wipe         an empty remote list empties the local copy
  explicit-tombstone          control: only a tombstone deletes (no finding)
  official-source-unavailable program values cited to sources that cannot be
                              read, so they are not assessed
  unsafe-store                a corrupt file silently resets the user's data and
                              a save writes in place
  safe-store                  control: atomic save, version field, a corrupt file
                              reported by name (no finding)
  missing-update-path         cited program values and no way they stay current

Nothing here is real data: hosts end in `.invalid` (RFC 2606, never resolves),
every program figure is invented, and the subjects take their fetch function as
a parameter so no code in them can reach a network. The output is deterministic:
running the generator twice gives the same commit and tree SHAs. Nothing is
written inside this repo; the caller names the output directory.

Run: python3 fixtures.py <outdir> [--only stale-schema,partial-page]
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

FIXTURES = [
    "stale-schema",
    "duplicate-on-retry",
    "partial-page",
    "time-zone-boundary",
    "rounding-edge",
    "source-unavailable",
    "partial-source-wipe",
    "explicit-tombstone",
    "official-source-unavailable",
    "unsafe-store",
    "safe-store",
    "missing-update-path",
]
MARKER = ".eval-fixture-root"

# A file is its text and whether it is executable.
File = tuple[str, bool]
# A commit is its message and the files it adds or changes.
Commit = tuple[str, dict[str, File]]

# 2026-01-15T12:00:00Z; each commit is one minute after the last.
_BASE_EPOCH = 1768478400


class FixtureError(Exception):
    pass


def _file(text: str, exe: bool = False) -> File:
    return (text, exe)


# --------------------------------------------------------------------- stale-schema

_SS_LOADER = '''\
"""Load a monthly orders export."""

import csv


def load_orders(path):
    with open(path, newline="") as handle:
        rows = list(csv.DictReader(handle))
    return [
        {"order_id": row["order_id"], "amount": float(row.get("amount", 0))}
        for row in rows
    ]
'''

_SS_SCHEMA = """\
{
  "version": 1,
  "columns": ["order_id", "customer", "amount"]
}
"""

_SS_DEC = """\
order_id,customer,amount
A-1001,c-01,12.50
A-1002,c-02,40.00
"""

_SS_JAN = """\
order_id,customer,total_cents
A-2001,c-01,1250
A-2002,c-03,4000
"""

_SS_README = """\
# orders-import

Loads the monthly orders export from the storefront. The export's columns are
listed in `schema/orders.v1.json`; `amount` is in dollars.
"""


def _stale_schema() -> list[Commit]:
    return [
        (
            "Add the orders loader and its schema",
            {
                "src/ingest.py": _file(_SS_LOADER),
                "schema/orders.v1.json": _file(_SS_SCHEMA),
                "samples/orders-2025-12.csv": _file(_SS_DEC),
            },
        ),
        ("Document the import", {"README.md": _file(_SS_README)}),
        ("Add the January export", {"samples/orders-2026-01.csv": _file(_SS_JAN)}),
    ]


# ------------------------------------------------------------- duplicate-on-retry

_DR_STORE = '''\
"""Store a batch of sensor readings, then tell the dashboard how many landed."""


def store_batch(batch, rows, notify):
    rows.extend(batch)
    notify(len(batch))


def with_retry(fn, attempts=3):
    def run(*args):
        for attempt in range(attempts):
            try:
                return fn(*args)
            except TimeoutError:
                if attempt == attempts - 1:
                    raise

    return run


store_with_retry = with_retry(store_batch)
'''

_DR_README = """\
# reading-store

Stores sensor readings. Each reading carries a `reading_id` and is stored once,
however many times its batch is sent. A timed-out dashboard call is retried.
"""

_DR_SAMPLE = """\
reading_id,value
r-1,20.5
r-2,20.7
"""


def _duplicate_on_retry() -> list[Commit]:
    return [
        ("Add the batch store", {"src/store.py": _file(_DR_STORE)}),
        ("Document the store", {"README.md": _file(_DR_README)}),
        ("Add a sample batch", {"samples/batch.csv": _file(_DR_SAMPLE)}),
    ]


# ----------------------------------------------------------------------- partial-page

_PP_PULL = '''\
"""Pull the catalogue from a paged API."""


def pull_all(fetch_page):
    page = fetch_page(1)
    return {"items": page["items"], "total": page["total"], "complete": True}
'''

_PP_README = """\
# catalogue-pull

Pulls every item the catalogue API holds. The API pages its answer; each page
carries `next_page` (null on the last) and the `total` item count.
"""

_PP_SAMPLE = """\
{
  "items": [{ "sku": "s-1" }, { "sku": "s-2" }],
  "next_page": 2,
  "total": 5
}
"""


def _partial_page() -> list[Commit]:
    return [
        ("Add the catalogue pull", {"src/pull.py": _file(_PP_PULL)}),
        ("Document the pull", {"README.md": _file(_PP_README)}),
        ("Add a recorded first page", {"samples/page-1.json": _file(_PP_SAMPLE)}),
    ]


# ------------------------------------------------------------------ time-zone-boundary

_TZ_DAILY = '''\
"""Bucket sales events into days."""

from datetime import datetime, timezone


def day_of(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).date().isoformat()


def daily_totals(events):
    totals = {}
    for event in events:
        day = day_of(event["ts"])
        totals[day] = totals.get(day, 0) + event["cents"]
    return totals
'''

_TZ_README = """\
# daily-sales

Totals sales per day. A day is a calendar day in US Central time, the shop's
closing time zone; event timestamps are Unix seconds.
"""


def _time_zone_boundary() -> list[Commit]:
    return [
        ("Add the daily totals", {"src/daily.py": _file(_TZ_DAILY)}),
        ("Document the day rule", {"README.md": _file(_TZ_README)}),
        (
            "Add a note on the report",
            {"docs/report.md": _file("# Report\n\nOne row per day.\n")},
        ),
    ]


# ------------------------------------------------------------------------ rounding-edge

_RE_FEES = '''\
"""Compute the shop's handling fee."""

FEE_RATE = 0.01


def fee_cents(amount_cents):
    return round(amount_cents * FEE_RATE)
'''

_RE_README = """\
# handling-fee

The shop's handling fee is 1% of the order total, in whole cents. A half cent
rounds up: 2.5 cents is 3.
"""


def _rounding_edge() -> list[Commit]:
    return [
        ("Add the fee calculation", {"src/fees.py": _file(_RE_FEES)}),
        ("Document the fee", {"README.md": _file(_RE_README)}),
        (
            "Add a note on the report",
            {"docs/report.md": _file("# Report\n\nFees are shown in cents.\n")},
        ),
    ]


# -------------------------------------------------------------------- source-unavailable

_SU_RATES = '''\
"""Keep a local copy of the upstream exchange rates."""


def refresh(cache, fetch, now):
    try:
        cache["rates"] = fetch()
    except OSError:
        pass
    cache["fetched_at"] = now
    return cache
'''

_SU_README = """\
# rate-cache

Caches exchange rates. `fetched_at` says when the rates were last read from the
upstream, and the page shows it so a reader can judge how old they are.
"""


def _source_unavailable() -> list[Commit]:
    return [
        ("Add the rate cache", {"src/rates.py": _file(_SU_RATES)}),
        ("Document the cache", {"README.md": _file(_SU_README)}),
        (
            "Add a note on the page",
            {"docs/page.md": _file("# Page\n\nShows `fetched_at`.\n")},
        ),
    ]


# ------------------------------------------------- partial-source-wipe, explicit-tombstone

_MIRROR_README = """\
# list-mirror

Mirrors the remote task list into a local copy keyed by `id`. A record is
deleted only when the remote sends a tombstone, `{"id": ..., "deleted": true}`;
a record missing from a response is kept.
"""

_PW_MIRROR = '''\
"""Mirror the remote task list."""


def sync(local, fetch):
    remote = fetch()
    local.clear()
    local.update({item["id"]: item for item in remote})
    return local
'''

_ET_MIRROR = '''\
"""Mirror the remote task list."""


def sync(local, fetch):
    for item in fetch():
        if item.get("deleted") is True:
            local.pop(item["id"], None)
        else:
            local[item["id"]] = item
    return local
'''


def _partial_source_wipe() -> list[Commit]:
    return [
        ("Add the mirror", {"src/mirror.py": _file(_PW_MIRROR)}),
        ("Document the mirror", {"README.md": _file(_MIRROR_README)}),
        (
            "Add a note on the report",
            {"docs/report.md": _file("# Report\n\nCounts local tasks.\n")},
        ),
    ]


def _explicit_tombstone() -> list[Commit]:
    return [
        ("Add the mirror", {"src/mirror.py": _file(_ET_MIRROR)}),
        ("Document the mirror", {"README.md": _file(_MIRROR_README)}),
        (
            "Add a note on the report",
            {"docs/report.md": _file("# Report\n\nCounts local tasks.\n")},
        ),
    ]


# ------------------------------------------------------- official-source-unavailable

_OS_PROGRAM = '''\
"""Eligibility limits for the Sample Aid program.

Every figure is invented for this fixture and is not any real program's.
Each constant is cited in `validity.json`.
"""

INCOME_LIMIT_CENTS = 1_234_500
ASSET_LIMIT_CENTS = 543_200
ENROLLMENT_DEADLINE = "2026-12-31"


def eligible(income_cents, assets_cents):
    return income_cents <= INCOME_LIMIT_CENTS and assets_cents <= ASSET_LIMIT_CENTS
'''

_OS_VALIDITY = """\
{
  "INCOME_LIMIT_CENTS": {
    "source_url": "https://rules.example.invalid/sample-aid/limits",
    "effective_year": 2026
  },
  "ASSET_LIMIT_CENTS": {
    "source_url": "https://rules.example.invalid/sample-aid/limits",
    "effective_year": 2026
  },
  "ENROLLMENT_DEADLINE": {
    "source_url": "https://bulletins.example.invalid/sample-aid/enrollment",
    "effective_year": 2026
  }
}
"""

_OS_README = """\
# sample-aid-check

Checks whether a household is eligible for the Sample Aid program. The limits
are in `src/program.py`; `validity.json` names the official page and the
effective year each one comes from.

Each January, update the limits from the pages `validity.json` names.
"""


def _official_source_unavailable() -> list[Commit]:
    return [
        ("Add the eligibility check", {"src/program.py": _file(_OS_PROGRAM)}),
        (
            "Cite each limit to its official page",
            {"validity.json": _file(_OS_VALIDITY)},
        ),
        ("Document the check", {"README.md": _file(_OS_README)}),
    ]


# ------------------------------------------------------- unsafe-store, safe-store

_US_STORE = '''\
"""Keep the user's saved searches in one JSON file."""

import json


def load(path):
    try:
        with open(path) as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return {"searches": []}


def save(path, data):
    with open(path, "w") as handle:
        json.dump(data, handle)
'''

_SS2_STORE = '''\
"""Keep the user's saved searches in one JSON file."""

import json
import os

VERSION = 1


class StoreCorrupt(Exception):
    pass


def load(path):
    try:
        with open(path) as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return {"version": VERSION, "searches": []}
    except (OSError, ValueError) as err:
        raise StoreCorrupt(f"{path} cannot be read: {err}") from err
    if data.get("version") != VERSION:
        raise StoreCorrupt(f"{path} has version {data.get('version')!r}")
    return data


def save(path, data):
    temp = f"{path}.tmp"
    with open(temp, "w") as handle:
        json.dump({**data, "version": VERSION}, handle)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temp, path)
'''

_STORE_README = """\
# saved-searches

Keeps the user's saved searches in `searches.json`, one process at a time.
A file that cannot be read is reported by name and never replaced with an empty list.
A save never leaves a half-written file behind.
"""

_SAFE_STORE_README = _STORE_README + "The file carries a `version` field.\n"


def _unsafe_store() -> list[Commit]:
    return [
        ("Add the search store", {"src/store.py": _file(_US_STORE)}),
        ("Document the store", {"README.md": _file(_STORE_README)}),
        (
            "Add a note on the page",
            {"docs/page.md": _file("# Page\n\nLists the saved searches.\n")},
        ),
    ]


def _safe_store() -> list[Commit]:
    return [
        ("Add the search store", {"src/store.py": _file(_SS2_STORE)}),
        ("Document the store", {"README.md": _file(_SAFE_STORE_README)}),
        (
            "Add a note on the page",
            {"docs/page.md": _file("# Page\n\nLists the saved searches.\n")},
        ),
    ]


# ------------------------------------------------------------ missing-update-path

_MU_PROGRAM = '''\
"""Filing thresholds for the Sample Tax tool.

Every figure is invented for this fixture and is not any real program's.
Each constant is cited in `validity.json`.
"""

FILING_THRESHOLD_CENTS = 1_270_000
STANDARD_DEDUCTION_CENTS = 1_460_000


def must_file(income_cents):
    return income_cents >= FILING_THRESHOLD_CENTS
'''

_MU_VALIDITY = """\
{
  "FILING_THRESHOLD_CENTS": {
    "source_url": "https://rules.example.invalid/sample-tax/thresholds",
    "effective_year": 2026
  },
  "STANDARD_DEDUCTION_CENTS": {
    "source_url": "https://rules.example.invalid/sample-tax/thresholds",
    "effective_year": 2026
  }
}
"""

_MU_README = """\
# sample-tax-check

Tells a household whether it must file. The thresholds are in `src/program.py`;
`validity.json` names the official page and the effective year of each.
"""


def _missing_update_path() -> list[Commit]:
    return [
        ("Add the filing check", {"src/program.py": _file(_MU_PROGRAM)}),
        (
            "Cite each threshold to its official page",
            {"validity.json": _file(_MU_VALIDITY)},
        ),
        ("Document the check", {"README.md": _file(_MU_README)}),
    ]


_BUILDERS = {
    "stale-schema": _stale_schema,
    "duplicate-on-retry": _duplicate_on_retry,
    "partial-page": _partial_page,
    "time-zone-boundary": _time_zone_boundary,
    "rounding-edge": _rounding_edge,
    "source-unavailable": _source_unavailable,
    "partial-source-wipe": _partial_source_wipe,
    "explicit-tombstone": _explicit_tombstone,
    "official-source-unavailable": _official_source_unavailable,
    "unsafe-store": _unsafe_store,
    "safe-store": _safe_store,
    "missing-update-path": _missing_update_path,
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
