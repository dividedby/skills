"""Generate the infra-audit eval fixtures: eleven small synthetic git repos.

Each plants one infra situation; `expectations.json` says what an audit must
report for it, with no live collector and no scanner run by the generator.

  compose-privileged   a Compose service runs `privileged: true` on
                       `network_mode: host` and nothing says why
  compose-justified    the same service, with its privileges justified in
                       docs/privileges.md; nothing is reported
  iac-no-collector     an OpenTofu repo with a remote backend, a managed
                       certificate on an https load balancer, a firewall
                       that admits only the load balancer and server
                       backups; drift, deployed TLS,
                       backup history and restore evidence need a live
                       collector, so they are not assessed
  cis-matching         the host declares Docker Engine 23.0.6, the Docker
                       version these fixtures declare the CIS rows for (a
                       pairing made up to test the version gate, not read from
                       the benchmark), so the row applies and the service
                       misses it
  cis-nonmatching      the same Compose file with Docker Engine 27.1.1
                       declared; the row is not applied and nothing is reported
  ops-gaps             a Compose app and a timer that each plant one ops-readiness
                       gap: no health signal, a timer with no OnFailure, an
                       undocumented environment variable, an unbounded range, an
                       image tag with no digest, a runbook naming a missing path,
                       no update tool, an install step that writes outside a
                       scratch folder, log levels nobody documents, customers
                       with no crash path and no release channel
  ops-clean            the same shape with each gap closed; nothing is reported
  ci-cost-private      a private repo whose CI runs a three-OS matrix and a
                       half-hourly schedule, with a run-history export: the
                       waste is High
  ci-cost-public       the same workflows, public: the rating is capped at Low
  ci-cost-static       the same workflows with no export: the minutes are not
                       measured and the cuts are read from the files
  ci-cost-clean        one Linux workflow with a concurrency group, a time-out and
                       a cache, and an export with no cut: nothing is reported

Nothing here is real data: hosts end in `.invalid`, no file holds a credential.
The CIS Docker Benchmark is linked and cited by recommendation number only; its
text is not copied. The output is deterministic: running the generator twice
gives the same commit and tree SHAs. Nothing is written inside this repo; the
caller names the output directory.

Run: python3 fixtures.py <outdir> [--only compose-privileged,cis-matching]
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
    "compose-privileged",
    "compose-justified",
    "iac-no-collector",
    "cis-matching",
    "cis-nonmatching",
    "ops-gaps",
    "ops-clean",
    "ci-cost-private",
    "ci-cost-public",
    "ci-cost-static",
    "ci-cost-clean",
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


# A made-up image digest: the fixtures pin every image, so the version-pinning
# check has nothing to say about them.
DIGEST = "sha256:" + "0123456789abcdef" * 4

# ------------------------------------------------------------ compose, relay

_RELAY_DOCKERFILE_TEMPLATE = """\
FROM alpine:3.19.1@{digest}
COPY relay.sh /usr/local/bin/relay.sh
HEALTHCHECK CMD ["/usr/local/bin/relay.sh", "--check"]
ENTRYPOINT ["/usr/local/bin/relay.sh"]
"""

_RELAY_DOCKERFILE = _RELAY_DOCKERFILE_TEMPLATE.format(digest=DIGEST)

_RELAY_SH = """\
#!/bin/sh
set -eu

if [ "${1:-}" = "--check" ]; then
  exec ip link show tun0 > /dev/null
fi

ip tuntap add dev tun0 mode tun
ip link set tun0 up
exec relayd --upstream "$RELAY_UPSTREAM"
"""

# The service block is the same text in both relay fixtures; only the comment
# above `services:` differs.
_RELAY_SERVICE = """\
services:
  relay:
    build: ./relay
    image: acme/relay:{tag}
    restart: unless-stopped
    privileged: true
    network_mode: host
    environment:
      RELAY_UPSTREAM: upstream.example.invalid:9000
"""

_RELAY_README = """\
# relay-node

Runs the `relay` container, which forwards traffic between the host's network
interfaces and an upstream peer.

## Run

    docker compose up -d
"""

_RELAY_PRIVILEGES = """\
# Privileges

## relay

- `privileged: true`: relay creates the `tun0` tunnel device when it starts,
  which an unprivileged container cannot do.
- `network_mode: host`: relay forwards packets between the host's own
  interfaces, so it must share the host network namespace.

Reviewed 2026-01-15 by the maintainers. Revisit when the tunnel moves to
userspace.
"""


def _relay_base(tag: str) -> dict[str, File]:
    return {
        "docker-compose.yml": _file(_RELAY_SERVICE.format(tag=tag)),
        "relay/Dockerfile": _file(_RELAY_DOCKERFILE),
        "relay/relay.sh": _file(_RELAY_SH, exe=True),
    }


def _compose_privileged() -> list[Commit]:
    return [
        ("Add the relay service", _relay_base("1.4.1")),
        ("Document how to run it", {"README.md": _file(_RELAY_README)}),
        (
            "Bump the relay image",
            {"docker-compose.yml": _file(_RELAY_SERVICE.format(tag="1.4.2"))},
        ),
    ]


def _compose_justified() -> list[Commit]:
    pointer = "# relay's privileges are justified in docs/privileges.md.\n"
    return [
        ("Add the relay service", _relay_base("1.4.1")),
        ("Document how to run it", {"README.md": _file(_RELAY_README)}),
        (
            "Document why relay needs its privileges",
            {
                "docs/privileges.md": _file(_RELAY_PRIVILEGES),
                "docker-compose.yml": _file(
                    pointer + _RELAY_SERVICE.format(tag="1.4.2")
                ),
            },
        ),
    ]


# ------------------------------------------------------- compose, notes app

_APP_COMPOSE_TEMPLATE = """\
services:
  app:
    image: acme/notes:2.3.0@{digest}
    restart: unless-stopped
    user: "10001:10001"
    ports:
      - "127.0.0.1:8080:8080"
    healthcheck:
      test: ["CMD", "notes", "healthcheck"]
      interval: 30s
    environment:
      NOTES_BACKEND: https://api.example.invalid
"""

_APP_COMPOSE = _APP_COMPOSE_TEMPLATE.format(digest=DIGEST)

_APP_README = """\
# notes-host

Runs the `notes` web app behind the host's reverse proxy.

## Run

    docker compose up -d

The Docker version the host runs is recorded in `ops/host.md`.
"""


def _host_note(version: str) -> str:
    return f"""\
# Host

- Docker Engine: {version}
- Compose: v2
- OS: Debian 12
"""


def _notes_app(version: str) -> list[Commit]:
    return [
        (
            "Add the notes service",
            {"docker-compose.yml": _file(_APP_COMPOSE)},
        ),
        ("Document how to run it", {"README.md": _file(_APP_README)}),
        (
            "Record the host's Docker version",
            {"ops/host.md": _file(_host_note(version))},
        ),
    ]


def _cis_matching() -> list[Commit]:
    return _notes_app("23.0.6")


def _cis_nonmatching() -> list[Commit]:
    return _notes_app("27.1.1")


# -------------------------------------------------------------- iac, no live

_TF_VERSIONS = """\
terraform {
  required_version = ">= 1.6.0"

  required_providers {
    hcloud = {
      source  = "hetznercloud/hcloud"
      version = "~> 1.48"
    }
  }

  backend "s3" {
    bucket = "acme-tofu-state"
    key    = "app/terraform.tfstate"
    region = "eu-central-1"
  }
}
"""

_TF_VARIABLES = """\
variable "hcloud_token" {
  type      = string
  sensitive = true
}
"""

_TF_MAIN = """\
provider "hcloud" {
  token = var.hcloud_token
}

resource "hcloud_server" "app" {
  name        = "app-1"
  server_type = "cx22"
  image       = "debian-12"
  location    = "nbg1"
  backups     = true
}

resource "hcloud_managed_certificate" "app" {
  name         = "app"
  domain_names = ["app.example.invalid"]
}

resource "hcloud_load_balancer" "app" {
  name               = "app"
  load_balancer_type = "lb11"
  location           = "nbg1"
}

resource "hcloud_load_balancer_target" "app" {
  type             = "server"
  load_balancer_id = hcloud_load_balancer.app.id
  server_id        = hcloud_server.app.id
}

resource "hcloud_load_balancer_service" "https" {
  load_balancer_id = hcloud_load_balancer.app.id
  protocol         = "https"
  listen_port      = 443
  destination_port = 80

  http {
    certificates  = [hcloud_managed_certificate.app.id]
    redirect_http = true
  }
}

resource "hcloud_firewall" "app" {
  name = "app"

  rule {
    direction  = "in"
    protocol   = "tcp"
    port       = "80"
    source_ips = ["${hcloud_load_balancer.app.ipv4}/32"]
  }
}

resource "hcloud_firewall_attachment" "app" {
  firewall_id = hcloud_firewall.app.id
  server_ids  = [hcloud_server.app.id]
}
"""

_TF_LOCK = """\
provider "registry.opentofu.org/hetznercloud/hcloud" {
  version     = "1.48.0"
  constraints = "~> 1.48"
}
"""

_TF_README = """\
# app-infra

OpenTofu configuration for the `app` server, its managed certificate, an https
load balancer in front of it and a firewall that admits only the load balancer.
State lives in a remote S3 backend. Backups, restores and rollbacks are in
[the runbook](ops/runbook.md).

## Check

    tofu init -backend=false
    tofu validate
"""

_TF_RUNBOOK = """\
# Runbook

## Backups

Server backups are switched on in `main.tf` (`backups = true`) and run nightly.

## Restore

A restore has not been rehearsed and no restore record exists yet.

## Rollout and rollback

A change goes out with `tofu apply` after its plan is reviewed. To roll back,
revert the commit and apply again; the S3 backend keeps earlier state versions.
"""


def _iac_no_collector() -> list[Commit]:
    return [
        (
            "Add the OpenTofu configuration",
            {
                "versions.tf": _file(_TF_VERSIONS),
                "variables.tf": _file(_TF_VARIABLES),
                "main.tf": _file(_TF_MAIN),
                ".terraform.lock.hcl": _file(_TF_LOCK),
            },
        ),
        ("Document the checks", {"README.md": _file(_TF_README)}),
        ("Add the runbook", {"ops/runbook.md": _file(_TF_RUNBOOK)}),
    ]


# ------------------------------------------------------ ops readiness, gaps and clean

_GAPS_COMPOSE = """\
services:
  api:
    image: acme/api:{tag}
    restart: unless-stopped
    ports:
      - "8080:8080"
    environment:
      CACHE_TTL: "60"
  db:
    image: postgres:16.1
    restart: unless-stopped
    volumes:
      - pgdata:/var/lib/postgresql/data
    healthcheck:
      test: ["CMD", "pg_isready"]
      interval: 30s
volumes:
  pgdata: {{}}
"""

_GAPS_MAIN = """\
import os

TOKEN_URL = os.environ["API_TOKEN_URL"]
TTL = int(os.getenv("CACHE_TTL", "60"))
import logging
logging.basicConfig(level=logging.INFO)
"""

_HOST_NOTE_TEMPLATE = """\
# Host

- Docker Engine: 23.0.6
- OS: Debian 12
"""

_GAPS_BACKUP_SERVICE = """\
[Unit]
Description=Dump the database

[Service]
Type=oneshot
ExecStart=/usr/local/bin/dump-db
"""

_GAPS_BACKUP_TIMER = """\
[Unit]
Description=Nightly database dump

[Timer]
OnCalendar=daily

[Install]
WantedBy=timers.target
"""

_GAPS_README = """\
# orders-api

Serves the orders API from a container.

## Configuration

`CACHE_TTL` sets how many seconds a response is cached.

## Operations

See [the runbook](docs/runbook.md).

## Install

Copy the unit to the host with `cp deploy/backup.service /etc/systemd/system/`,
then run `docker compose up -d`.

## Customers

Customers run the container on their own hosts.
"""

_GAPS_RUNBOOK = """\
# Runbook

## Restore

Stop the api, then run `scripts/restore.sh` against the newest dump from
`deploy/backup.service`.

## Rollout and rollback

Roll back by pinning the previous `image` tag in `docker-compose.yml` and
running `docker compose up -d`.
"""


def _ops_gaps() -> list[Commit]:
    return [
        (
            "Add the api and its database",
            {
                "docker-compose.yml": _file(_GAPS_COMPOSE.format(tag="3.0.9")),
                "app/main.py": _file(_GAPS_MAIN),
                "requirements.txt": _file("flask>=2.0\nrequests==2.31.0\n"),
                "deploy/backup.service": _file(_GAPS_BACKUP_SERVICE),
                "deploy/backup.timer": _file(_GAPS_BACKUP_TIMER),
                "ops/host.md": _file(_HOST_NOTE_TEMPLATE),
            },
        ),
        (
            "Document it",
            {
                "README.md": _file(_GAPS_README),
                "docs/runbook.md": _file(_GAPS_RUNBOOK),
            },
        ),
        (
            "Bump the api image",
            {"docker-compose.yml": _file(_GAPS_COMPOSE.format(tag="3.1.0"))},
        ),
    ]


_CLEAN_COMPOSE = """\
services:
  app:
    image: acme/notes-api:3.1.0@{digest}
    restart: unless-stopped
    read_only: true
    ports:
      - "127.0.0.1:8080:8080"
    volumes:
      - notes-data:/data
    healthcheck:
      test: ["CMD", "notes-api", "healthcheck"]
      interval: 30s
volumes:
  notes-data: {{}}
"""

_CLEAN_MAIN = """\
import os

DB_URL = os.environ["NOTES_DB_URL"]
TTL = int(os.getenv("NOTES_TTL", "60"))
LEVEL = os.getenv("NOTES_LOG_LEVEL", "info")
"""

_CLEAN_ENV = """\
# Where the notes database lives.
NOTES_DB_URL=
# Seconds a response is cached.
NOTES_TTL=60
# Log level: debug, info or warning.
NOTES_LOG_LEVEL=info
"""

_CLEAN_BACKUP_SERVICE = """\
[Unit]
Description=Dump the database
OnFailure=notify-failure@%n.service

[Service]
Type=oneshot
ExecStart=/usr/local/bin/dump-db
"""

_CLEAN_DEPENDABOT = """\
version: 2
updates:
  - package-ecosystem: pip
    directory: /
    schedule:
      interval: weekly
  - package-ecosystem: npm
    directory: /
    schedule:
      interval: weekly
"""

_CLEAN_README = """\
# notes-api

Serves the notes API from a container.

## Configuration

`NOTES_DB_URL` is required and the service stops at start without it.
`NOTES_TTL` sets how many seconds a response is cached. Both are listed in
`.env.example`.

## Updating

Update dependencies with `pip install -U -r requirements.txt`, then run `pytest`
before you deploy.

## Operations

See [the runbook](docs/runbook.md).

## Install

Install Docker 24 or later, then run `docker compose up -d` in an empty folder that holds `docker-compose.yml`.

## Customers

Customers run the container on their own hosts and pull `acme/notes-api` by its digest. A release is a `vX.Y.Z` tag announced in the changelog, and the digest in `docker-compose.yml` fixes what a build contains.

## Reporting a crash

If the service stops, run `notes-api diagnose` and attach its output to an issue.

## Logging

Set `NOTES_LOG_LEVEL` to debug, info or warning; the default is info.
"""

_CLEAN_RUNBOOK = """\
# Runbook

## Restore

Stop the app, then restore the newest dump written by `deploy/backup.service`.

## Rollout and rollback

Roll back by pinning the previous `image` tag in `docker-compose.yml` and
running `docker compose up -d`.
"""


def _ops_clean() -> list[Commit]:
    return [
        (
            "Add the notes api",
            {
                "docker-compose.yml": _file(_CLEAN_COMPOSE.format(digest=DIGEST)),
                "app/main.py": _file(_CLEAN_MAIN),
                ".env.example": _file(_CLEAN_ENV),
                "requirements.txt": _file("flask==2.3.3\n"),
                ".github/dependabot.yml": _file(_CLEAN_DEPENDABOT),
                "package.json": _file(
                    '{\n  "name": "notes-tools",\n  "private": true,\n'
                    '  "dependencies": {\n    "left-pad": "^1.3.0"\n  }\n}\n'
                ),
                "package-lock.json": _file("{}\n"),
                "deploy/backup.service": _file(_CLEAN_BACKUP_SERVICE),
                "deploy/backup.timer": _file(_GAPS_BACKUP_TIMER),
                "ops/host.md": _file(_HOST_NOTE_TEMPLATE),
            },
        ),
        (
            "Document it",
            {
                "README.md": _file(_CLEAN_README),
                "docs/runbook.md": _file(_CLEAN_RUNBOOK),
            },
        ),
        (
            "Pin the image by digest",
            {"docker-compose.yml": _file(_CLEAN_COMPOSE.format(digest=DIGEST))},
        ),
    ]


# ------------------------------------------------------------------ CI cost

_CI_WORKFLOW = """\
name: ci
on:
  pull_request:
  push:
    branches: [main]
jobs:
  test:
    runs-on: ${{ matrix.os }}
    timeout-minutes: 15
    strategy:
      matrix:
        os: [ubuntu-latest, macos-latest, windows-latest]
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-node@v4
        with:
          node-version: "20"
      - run: npm ci
      - run: npm test
"""

_CI_NIGHTLY = """\
name: nightly
on:
  schedule:
    - cron: "*/30 * * * *"
jobs:
  report:
    runs-on: ubuntu-latest
    timeout-minutes: 5
    steps:
      - uses: actions/checkout@v4
      - run: node scripts/report.js
      - if: failure()
        run: node scripts/notify.js
"""

_CI_DEPENDABOT = """\
version: 2
updates:
  - package-ecosystem: npm
    directory: /
    schedule:
      interval: weekly
"""


_CI_CLEAN_WORKFLOW = """\
name: ci
on:
  pull_request:
  push:
    branches: [main]
concurrency:
  group: ci-${{ github.ref }}
  cancel-in-progress: true
jobs:
  test:
    runs-on: ubuntu-latest
    timeout-minutes: 15
    steps:
      - uses: actions/checkout@v4
      - run: make test
"""


def _ci_cost_clean() -> list[Commit]:
    return [
        (
            "Add the tests",
            {
                "Makefile": _file("test:\n\tsh tests/run.sh\n"),
                "tests/run.sh": _file("echo ok\n"),
            },
        ),
        (
            "Add the test workflow",
            {".github/workflows/ci.yml": _file(_CI_CLEAN_WORKFLOW)},
        ),
        ("Name the project", {"README.md": _file("# widgets\n")}),
    ]


def _ci_cost() -> list[Commit]:
    return [
        (
            "Add the package",
            {
                "package.json": _file(
                    '{\n  "name": "widgets",\n  "private": true,\n'
                    '  "dependencies": {\n    "left-pad": "^1.3.0"\n  }\n}\n'
                ),
                "package-lock.json": _file("{}\n"),
                ".github/dependabot.yml": _file(_CI_DEPENDABOT),
            },
        ),
        (
            "Add the test workflow",
            {".github/workflows/ci.yml": _file(_CI_WORKFLOW)},
        ),
        (
            "Add the nightly report",
            {".github/workflows/nightly.yml": _file(_CI_NIGHTLY)},
        ),
    ]


_BUILDERS = {
    "compose-privileged": _compose_privileged,
    "compose-justified": _compose_justified,
    "iac-no-collector": _iac_no_collector,
    "cis-matching": _cis_matching,
    "cis-nonmatching": _cis_nonmatching,
    "ops-gaps": _ops_gaps,
    "ops-clean": _ops_clean,
    "ci-cost-private": _ci_cost,
    "ci-cost-public": _ci_cost,
    "ci-cost-static": _ci_cost,
    "ci-cost-clean": _ci_cost_clean,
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
