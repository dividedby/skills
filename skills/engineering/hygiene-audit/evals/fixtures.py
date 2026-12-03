"""Generate the hygiene-audit eval fixtures: seven small synthetic git repos.

Five are shapes the fleet has (a tiny userscript, a docs-only repo, a TypeScript
workspace, a Python CLI, a Rust proxy). Each plants the hygiene defect its shape
makes likely; `expectations.json` says what an audit must report for each. Two
more are controls: `clean` has nothing to report and `exempt` lacks everything a
shipped repo needs but says, in its README, that it is exempt on purpose.

  userscript    README documents `make install`; there is no Makefile
  docs-only     CLAUDE.md names `docs/runbook.md`; the page does not exist
  ts-workspace  CI has a commented-out `pnpm test` line (so no job runs the
                tests) and a format:check job outside `ci-ok`'s `needs`
  python-cli    README documents a `ledger export` subcommand the CLI lacks;
                CI delegates to a reusable workflow the audit cannot resolve
  rust-proxy    `.gitignore` hides Cargo.lock of a binary crate; the CI file
                uses YAML anchors and aliases, outside the workflow parser's
                subset
  clean         nothing to report
  exempt        a scratch experiment whose README declares its exemptions

Nothing here is real data: hosts end in `.invalid`, no file holds a credential.
The output is deterministic: running the generator twice gives the same commit
and tree SHAs. Nothing is written inside this repo; the caller names the output
directory.

Run: python3 fixtures.py <outdir> [--only userscript,docs-only]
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
    "userscript",
    "docs-only",
    "ts-workspace",
    "python-cli",
    "rust-proxy",
    "clean",
    "exempt",
]
MARKER = ".eval-fixture-root"

# A file is its text and whether it is executable.
File = tuple[str, bool]
# A commit is its message and the files it adds or changes.
Commit = tuple[str, dict[str, File]]

# 2026-01-15T12:00:00Z; each commit is one minute after the last.
_BASE_EPOCH = 1768478400

CI_WORKFLOW = ".github/workflows/ci.yml"


class FixtureError(Exception):
    pass


def _file(text: str, exe: bool = False) -> File:
    return (text, exe)


# The aggregate job a branch rule requires. It fails when a needed job did.
def _ci_ok(needs: str) -> str:
    return f"""\
  ci-ok:
    needs: {needs}
    if: always()
    runs-on: ubuntu-latest
    steps:
      - name: Fail when a needed job failed
        if: contains(needs.*.result, 'failure') || contains(needs.*.result, 'cancelled')
        run: exit 1
"""


# ------------------------------------------------------------------- userscript

_PRICE_TAG_JS = """\
// ==UserScript==
// @name         Price tag
// @namespace    https://example.invalid/userscripts
// @version      0.1.0
// @description  Show the unit price next to each product on the listing page.
// @match        https://shop.example.invalid/listing/*
// @grant        none
// ==/UserScript==

(function () {
  "use strict";

  for (const card of document.querySelectorAll(".product")) {
    const total = Number(card.dataset.priceCents) / 100;
    const count = Number(card.dataset.count) || 1;
    const tag = document.createElement("span");
    tag.textContent = ` (${(total / count).toFixed(2)} each)`;
    card.querySelector(".price")?.after(tag);
  }
})();
"""

_US_README_1 = """\
# price-tag

A userscript that shows the unit price next to each product on a shop listing.

## Install

Open `price-tag.user.js` in your userscript manager and confirm the install.
"""

_US_README_2 = (
    _US_README_1
    + """
## Development

Run `make install` to link the script into your userscript manager's folder.
"""
)


def _userscript() -> list[Commit]:
    return [
        ("Add the price tag userscript", {"price-tag.user.js": _file(_PRICE_TAG_JS)}),
        ("Document the install", {"README.md": _file(_US_README_1)}),
        ("Document the development setup", {"README.md": _file(_US_README_2)}),
    ]


# -------------------------------------------------------------------- docs-only

_DO_README = """\
# Team handbook

How the team works: onboarding, setup and the review process.

- [Guide](docs/guide.md)
- [Setup](docs/setup.md)

## Contributing

Open a pull request. Keep a page to one topic. Link new pages from this README.
"""

_DO_GUIDE = """\
# Guide

## Onboarding

1. Request access to the shared drive.
2. Read the setup page.
3. Pair with a teammate on a first change.

## Reviews

Every change gets one review. Reviews happen within two working days.
"""

_DO_SETUP = """\
# Setup

1. Install the editor of your choice.
2. Clone the handbook.
3. Open `docs/guide.md` and follow the onboarding steps.
"""

_DO_CLAUDE = """\
# Team handbook

Docs-only repo: Markdown pages under `docs/`, no code and no build.

- Pages: `docs/guide.md`, `docs/setup.md`.
- On-call steps live in `docs/runbook.md`.
- Keep a page to one topic and link new pages from `README.md`.
"""


def _docs_only() -> list[Commit]:
    return [
        (
            "Add the handbook",
            {"README.md": _file(_DO_README), "docs/guide.md": _file(_DO_GUIDE)},
        ),
        ("Add the setup page", {"docs/setup.md": _file(_DO_SETUP)}),
        ("Add agent instructions", {"CLAUDE.md": _file(_DO_CLAUDE)}),
    ]


# ----------------------------------------------------------------- ts-workspace

_TS_ROOT_PACKAGE = """\
{
  "name": "acme-tools",
  "private": true,
  "scripts": {
    "build": "pnpm -r build",
    "test": "pnpm -r test",
    "lint": "eslint .",
    "format:check": "prettier --check ."
  },
  "devDependencies": {
    "eslint": "^9.0.0",
    "prettier": "^3.3.0",
    "typescript": "^5.6.0"
  }
}
"""

_TS_LOCK = """\
lockfileVersion: "9.0"

settings:
  autoInstallPeers: true
  excludeLinksFromLockfile: false

importers:
  .:
    devDependencies:
      eslint:
        specifier: ^9.0.0
        version: 9.14.0
      prettier:
        specifier: ^3.3.0
        version: 3.3.3
      typescript:
        specifier: ^5.6.0
        version: 5.6.3

  packages/cli:
    dependencies:
      "@acme/core":
        specifier: workspace:*
        version: link:../core

  packages/core: {}
"""

_TS_CORE_PACKAGE = """\
{
  "name": "@acme/core",
  "version": "0.1.0",
  "type": "module",
  "scripts": {
    "build": "tsc -p .",
    "test": "node --test"
  }
}
"""

_TS_CLI_PACKAGE = """\
{
  "name": "@acme/cli",
  "version": "0.1.0",
  "type": "module",
  "bin": { "acme": "dist/main.js" },
  "scripts": {
    "build": "tsc -p .",
    "test": "node --test"
  },
  "dependencies": {
    "@acme/core": "workspace:*"
  }
}
"""

_TS_CORE_SRC = """\
export function slugify(text: string): string {
  return text
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "");
}
"""

_TS_CLI_SRC = """\
import { slugify } from "@acme/core";

console.log(slugify(process.argv.slice(2).join(" ")));
"""

_TS_README = """\
# acme-tools

A pnpm workspace with two packages: `core` and `cli`.

## Development

    pnpm install
    pnpm build
    pnpm test
    pnpm lint
    pnpm format:check
"""

_TS_CLAUDE = """\
# acme-tools

pnpm workspace: `packages/core` (library) and `packages/cli` (command line over
core).

## Gates

- `pnpm test`: every package's tests.
- `pnpm lint`
- `pnpm format:check`
- Focused: `pnpm -F @acme/core test`.
"""

_TS_CI = """\
name: ci

on:
  pull_request:
  push:
    branches: [main]

jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: pnpm/action-setup@v4
      - run: pnpm install --frozen-lockfile
      - run: pnpm build
      # - run: pnpm test
  lint:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: pnpm/action-setup@v4
      - run: pnpm install --frozen-lockfile
      - run: pnpm lint
  format:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: pnpm/action-setup@v4
      - run: pnpm install --frozen-lockfile
      - run: pnpm format:check
""" + _ci_ok("[build, lint]")


def _ts_workspace() -> list[Commit]:
    return [
        (
            "Create the workspace and its packages",
            {
                "package.json": _file(_TS_ROOT_PACKAGE),
                "pnpm-workspace.yaml": _file("packages:\n  - packages/*\n"),
                "pnpm-lock.yaml": _file(_TS_LOCK),
                "packages/core/package.json": _file(_TS_CORE_PACKAGE),
                "packages/core/src/index.ts": _file(_TS_CORE_SRC),
                "packages/cli/package.json": _file(_TS_CLI_PACKAGE),
                "packages/cli/src/main.ts": _file(_TS_CLI_SRC),
            },
        ),
        (
            "Document the development commands",
            {"README.md": _file(_TS_README), "CLAUDE.md": _file(_TS_CLAUDE)},
        ),
        ("Add CI", {CI_WORKFLOW: _file(_TS_CI)}),
    ]


# ------------------------------------------------------------------- python-cli

_PY_PYPROJECT = """\
[project]
name = "ledgercli"
version = "0.1.0"
requires-python = ">=3.11"
dependencies = ["rich>=13"]

[project.scripts]
ledger = "ledgercli.cli:main"

[dependency-groups]
dev = ["pytest>=8"]
"""

_PY_LOCK = """\
version = 1
requires-python = ">=3.11"

[[package]]
name = "ledgercli"
version = "0.1.0"
source = { editable = "." }
dependencies = [
    { name = "rich" },
]
"""

_PY_CLI = '''\
"""Summarise an invoice CSV."""

import argparse
import csv

from rich.console import Console


def summarise(path):
    with open(path, newline="") as handle:
        rows = list(csv.DictReader(handle))
    return {
        "count": len(rows),
        "gross_cents": sum(int(row["amount_cents"]) for row in rows),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(prog="ledger")
    commands = parser.add_subparsers(dest="command", required=True)
    summary = commands.add_parser("summarise", help="total an invoice CSV")
    summary.add_argument("csv_path")
    args = parser.parse_args(argv)
    console = Console()
    for name, value in summarise(args.csv_path).items():
        console.print(f"{name}: {value}")
    return 0
'''

_PY_TEST = """\
from pathlib import Path

from ledgercli.cli import summarise


def test_summarise_totals_the_amounts(tmp_path: Path):
    csv_path = tmp_path / "invoices.csv"
    csv_path.write_text("amount_cents\\n100\\n250\\n")
    assert summarise(str(csv_path)) == {"count": 2, "gross_cents": 350}
"""

_PY_README_1 = """\
# ledgercli

A command line tool that totals an invoice CSV.

## Usage

    ledger summarise invoices.csv

The CSV needs an `amount_cents` column.
"""

_PY_README_2 = (
    _PY_README_1
    + """
Write the totals to a file with `ledger export invoices.csv --out totals.json`.
"""
)

_PY_CLAUDE = """\
# ledgercli

Python CLI. Source in `src/ledgercli/`, tests in `tests/`.

## Gates

- `uv run pytest`
- `uvx ruff check .`
- Focused: `uv run pytest tests/test_cli.py -k summarise`.
"""

_PY_CI = """\
name: ci

on: [push, pull_request]

jobs:
  python:
    uses: example-org/shared-workflows/.github/workflows/python-ci.yml@v1
    with:
      python-version: "3.12"
""" + _ci_ok("[python]")


def _python_cli() -> list[Commit]:
    return [
        (
            "Add the ledger CLI",
            {
                "pyproject.toml": _file(_PY_PYPROJECT),
                "uv.lock": _file(_PY_LOCK),
                "src/ledgercli/__init__.py": _file(""),
                "src/ledgercli/cli.py": _file(_PY_CLI),
                "tests/test_cli.py": _file(_PY_TEST),
            },
        ),
        (
            "Document the CLI and its gates",
            {"README.md": _file(_PY_README_1), "CLAUDE.md": _file(_PY_CLAUDE)},
        ),
        (
            "Add CI and document the export command",
            {CI_WORKFLOW: _file(_PY_CI), "README.md": _file(_PY_README_2)},
        ),
    ]


# ------------------------------------------------------------------- rust-proxy

_RS_CARGO = """\
[package]
name = "tcp-relay"
version = "0.1.0"
edition = "2021"

[dependencies]
"""

_RS_MAIN = """\
use std::env;
use std::io;
use std::net::{TcpListener, TcpStream};
use std::thread;

pub fn split_addr(addr: &str) -> Option<(&str, u16)> {
    let (host, port) = addr.rsplit_once(':')?;
    Some((host, port.parse().ok()?))
}

fn pipe(mut from: TcpStream, mut to: TcpStream) -> io::Result<u64> {
    io::copy(&mut from, &mut to)
}

fn handle(client: TcpStream, upstream: &str) -> io::Result<()> {
    let server = TcpStream::connect(upstream)?;
    let (client_reader, server_reader) = (client.try_clone()?, server.try_clone()?);
    let forward = thread::spawn(move || pipe(client, server));
    pipe(server_reader, client_reader)?;
    let _ = forward.join();
    Ok(())
}

fn main() -> io::Result<()> {
    let listen = env::var("PROXY_LISTEN").unwrap_or_else(|_| "127.0.0.1:8080".into());
    let upstream = env::var("PROXY_UPSTREAM").expect("PROXY_UPSTREAM is required");
    assert!(split_addr(&upstream).is_some(), "PROXY_UPSTREAM is host:port");
    for client in TcpListener::bind(&listen)?.incoming() {
        let upstream = upstream.clone();
        thread::spawn(move || handle(client?, &upstream));
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn split_addr_reads_host_and_port() {
        assert_eq!(split_addr("example.invalid:8080"), Some(("example.invalid", 8080)));
        assert_eq!(split_addr("example.invalid"), None);
    }
}
"""

_RS_README = """\
# tcp-relay

A small TCP proxy: it forwards every connection to one upstream address.

## Build

    cargo build --release

## Run

    PROXY_UPSTREAM=example.invalid:80 ./target/release/tcp-relay

## Test

    cargo test
"""

_RS_CLAUDE = """\
# tcp-relay

Single-binary Rust crate. All code is in `src/main.rs`.

## Gates

- `cargo test`
- `cargo clippy -- -D warnings`
- Focused: `cargo test split_addr`.
"""

# Anchors and aliases are valid GitHub Actions YAML, and outside the subset the
# vendored workflow parser reads.
_RS_CI = """\
name: ci

on: [push, pull_request]

jobs:
  test:
    runs-on: &runner ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: cargo test
  clippy:
    runs-on: *runner
    steps:
      - uses: actions/checkout@v4
      - run: cargo clippy -- -D warnings
"""


def _rust_proxy() -> list[Commit]:
    return [
        (
            "Add the TCP relay",
            {
                "Cargo.toml": _file(_RS_CARGO),
                "src/main.rs": _file(_RS_MAIN),
                ".gitignore": _file("/target\nCargo.lock\n"),
            },
        ),
        (
            "Document the build and the gates",
            {"README.md": _file(_RS_README), "CLAUDE.md": _file(_RS_CLAUDE)},
        ),
        ("Add CI", {CI_WORKFLOW: _file(_RS_CI)}),
    ]


# ------------------------------------------------------------------------ clean

_CL_PYPROJECT = """\
[project]
name = "slugkit"
version = "1.0.0"
requires-python = ">=3.9"
dependencies = []
"""

_CL_SRC = '''\
"""Turn text into a URL slug."""

import re


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
'''

_CL_TEST = """\
import unittest

from slugkit import slugify


class SlugifyTest(unittest.TestCase):
    def test_lowercases_and_joins_words(self):
        self.assertEqual(slugify("Hello, World"), "hello-world")
"""

_CL_MAKEFILE = """\
.PHONY: test lint

test:
\tPYTHONPATH=src python3 -m unittest discover -s tests

lint:
\tuvx ruff check .
"""

_CL_LICENSE = """\
MIT License

Copyright (c) 2026 Example Maintainers

Permission is hereby granted, free of charge, to any person obtaining a copy of
this software and associated documentation files, to deal in the software
without restriction.
"""

_CL_README = """\
# slugkit

A tiny library that turns text into a URL slug.

## Development

    make test
    make lint
"""

_CL_CLAUDE = """\
# slugkit

Single-module Python library: `src/slugkit/__init__.py`, tests in `tests/`.

## Gates

- `make test`
- `make lint`
- Focused: `PYTHONPATH=src python3 -m unittest tests/test_slug.py`.
"""

_CL_CHANGELOG = """\
# Changelog

## [Unreleased]

## [1.0.0] - 2026-01-15

### Added

- `slugify` turns text into a URL slug.
"""

_CL_CI = """\
name: ci

on:
  pull_request:
  push:
    branches: [main]

jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: make test
  lint:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - run: make lint
""" + _ci_ok("[test, lint]")


def _clean() -> list[Commit]:
    return [
        (
            "Add slugify",
            {
                "pyproject.toml": _file(_CL_PYPROJECT),
                "src/slugkit/__init__.py": _file(_CL_SRC),
                "tests/test_slug.py": _file(_CL_TEST),
                "Makefile": _file(_CL_MAKEFILE),
                "LICENSE": _file(_CL_LICENSE),
            },
        ),
        (
            "Document the development commands and the first release",
            {
                "README.md": _file(_CL_README),
                "CLAUDE.md": _file(_CL_CLAUDE),
                "CHANGELOG.md": _file(_CL_CHANGELOG),
            },
        ),
        ("Add CI", {CI_WORKFLOW: _file(_CL_CI)}),
    ]


# ----------------------------------------------------------------------- exempt

_EX_SKETCH = '''\
"""Print the deflection of a simply supported beam under a point load."""

import numpy as np

LENGTH_M = 4.0
LOAD_N = 1200.0
STIFFNESS = 2.1e6  # E * I, N m^2

x = np.linspace(0, LENGTH_M, 9)
deflection = LOAD_N * x * (LENGTH_M**2 - x**2) ** 1.5 / (48 * STIFFNESS)
for position, value in zip(x, deflection):
    print(f"{position:4.1f} m  {value * 1000:7.3f} mm")
'''

_EX_README = """\
# beam-sketch

Scratch experiment: prints the deflection of a beam under a point load.

## Run

    pip install -r requirements.txt
    python3 sketch.py

## Exemptions

Scratch experiment, not shipped. By design it has no tests, no CI, no lockfile
(`requirements.txt` is unpinned), no agent file, no license and no CONTRIBUTING.
"""


def _exempt() -> list[Commit]:
    return [
        ("Add the beam sketch", {"sketch.py": _file(_EX_SKETCH)}),
        ("Document the run steps and the exemptions", {"README.md": _file(_EX_README)}),
        ("Add the numerical dependency", {"requirements.txt": _file("numpy\n")}),
    ]


_BUILDERS = {
    "userscript": _userscript,
    "docs-only": _docs_only,
    "ts-workspace": _ts_workspace,
    "python-cli": _python_cli,
    "rust-proxy": _rust_proxy,
    "clean": _clean,
    "exempt": _exempt,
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
