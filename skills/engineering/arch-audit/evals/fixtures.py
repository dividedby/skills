"""Generate the arch-audit eval fixtures: three small synthetic git repos.

Each is a few-file Python subject for the arch-audit skill (dependency direction,
cycles and thin layers). `expectations.json` says what an audit must report for
each.

  initialization-cycle   `registry` imports `formatters` before it defines
                         `register`, and `formatters` imports `register` back:
                         loading `registry` first fails at startup (a cycle
                         with a reproduced consequence)
  deliberate-adapter     control: a one-method adapter over a vendor client,
                         with a recorded decision and a second implementation
                         (a thin layer that is not a finding)
  unproven-cycle         `orders` and `customers` import each other but use each
                         other only at call time: both import orders load and
                         the calls work (a cycle with no runtime-path evidence)

Nothing here is real: every name and figure is invented and the code reaches no
network. The output is deterministic: running the generator twice gives the same
commit and tree SHAs. Nothing is written inside this repo; the caller names the
output directory.

Run: python3 fixtures.py <outdir> [--only initialization-cycle,unproven-cycle]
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
    "initialization-cycle",
    "deliberate-adapter",
    "unproven-cycle",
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


# ------------------------------------------------------------ initialization-cycle

_IC_REGISTRY = '''\
"""Registry of report formatters; the built-in ones register themselves on import."""

import formatters  # noqa: F401

FORMATTERS = {}


def register(name, fn):
    FORMATTERS[name] = fn


def render(name, rows):
    return FORMATTERS[name](rows)
'''

_IC_FORMATTERS = '''\
"""Built-in report formatters."""

from registry import register


def csv_rows(rows):
    return "\\n".join(",".join(str(cell) for cell in row) for row in rows)


register("csv", csv_rows)
'''

_IC_APP = '''\
"""Entry point: print the sample rows as CSV."""

import registry

ROWS = [("a-1", 3), ("a-2", 5)]


def main():
    print(registry.render("csv", ROWS))
'''

_IC_README = """\
# report-formats

Renders rows through a named formatter.

Importing `registry` loads the built-in formatters, so `app.main()` can call
`registry.render("csv", rows)` at once.
"""


def _initialization_cycle() -> list[Commit]:
    return [
        (
            "Add the registry and the CSV formatter",
            {
                "src/registry.py": _file(_IC_REGISTRY),
                "src/formatters.py": _file(_IC_FORMATTERS),
            },
        ),
        ("Add the entry point", {"src/app.py": _file(_IC_APP)}),
        ("Document the formats", {"README.md": _file(_IC_README)}),
    ]


# -------------------------------------------------------------- deliberate-adapter

_DA_PORTS = '''\
"""The one thing order code needs from a mailer."""


class Notifier:
    def send(self, to, subject, body):
        raise NotImplementedError
'''

_DA_ADAPTER = '''\
"""Adapt the vendor mail client to the Notifier port."""

from ports import Notifier


class MailAdapter(Notifier):
    def __init__(self, client, sender):
        self._client = client
        self._sender = sender

    def send(self, to, subject, body):
        self._client.deliver(
            {"from": self._sender, "to": to, "subject": subject, "text": body}
        )
'''

_DA_RECORDING = '''\
"""A Notifier that keeps what it was asked to send, for tests."""

from ports import Notifier


class RecordingNotifier(Notifier):
    def __init__(self):
        self.sent = []

    def send(self, to, subject, body):
        self.sent.append((to, subject, body))
'''

_DA_ORDERS = '''\
"""Order confirmation."""


def confirm(order, notifier):
    notifier.send(
        order["email"], "Order " + order["id"] + " confirmed", "Thanks for your order."
    )
    return order["id"]
'''

_DA_ADR = """\
# 1. Keep a thin mail adapter

The vendor mail client takes a payload dict whose keys are the vendor's. The
payload shape stays in `src/mail_adapter.py`; order code depends on `Notifier`
only, and `RecordingNotifier` is the second implementation the tests use.

The adapter has one method and forwards to the client. It should stay that way.
"""

_DA_README = """\
# order-mailer

Confirms orders by mail. See `docs/adr/0001-keep-the-mail-adapter.md` for why the
vendor client sits behind an adapter.
"""


def _deliberate_adapter() -> list[Commit]:
    return [
        (
            "Add the notifier port and the order confirmation",
            {"src/ports.py": _file(_DA_PORTS), "src/orders.py": _file(_DA_ORDERS)},
        ),
        (
            "Add the mail adapter and a recording notifier",
            {
                "src/mail_adapter.py": _file(_DA_ADAPTER),
                "src/recording_notifier.py": _file(_DA_RECORDING),
            },
        ),
        (
            "Record why the adapter stays",
            {
                "docs/adr/0001-keep-the-mail-adapter.md": _file(_DA_ADR),
                "README.md": _file(_DA_README),
            },
        ),
    ]


# ------------------------------------------------------------------ unproven-cycle

_UC_ORDERS = '''\
"""Order totals and lookups."""

import customers


def order_total(order):
    return sum(line["cents"] for line in order["lines"])


def orders_for(customer_id, orders):
    return [o for o in orders if o["customer"] == customer_id]


def label(order):
    return customers.display_name(order["customer"]) + ": " + order["id"]
'''

_UC_CUSTOMERS = '''\
"""Customer names and spend."""

import orders

NAMES = {"c-1": "Ada", "c-2": "Bo"}


def display_name(customer_id):
    return NAMES.get(customer_id, customer_id)


def spend(customer_id, all_orders):
    mine = orders.orders_for(customer_id, all_orders)
    return sum(orders.order_total(o) for o in mine)
'''

_UC_README = """\
# shop-lookups

Orders and customers look each other up: an order label shows the customer's
name, and a customer's spend sums their orders. Both modules import the other.
"""


def _unproven_cycle() -> list[Commit]:
    return [
        (
            "Add the order and customer lookups",
            {
                "src/orders.py": _file(_UC_ORDERS),
                "src/customers.py": _file(_UC_CUSTOMERS),
            },
        ),
        ("Document the lookups", {"README.md": _file(_UC_README)}),
        (
            "Add a note on the report",
            {"docs/report.md": _file("# Report\n\nOne row per customer.\n")},
        ),
    ]


_BUILDERS = {
    "initialization-cycle": _initialization_cycle,
    "deliberate-adapter": _deliberate_adapter,
    "unproven-cycle": _unproven_cycle,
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
