"""Generate the test-audit eval fixtures: eight small synthetic git repos.

Each is a few-file Python subject with a standard-library `unittest` suite, for
the test-audit module (does the suite catch a material regression, or only run
the code). `expectations.json` says what an audit must report for each.

  survives-removed-behaviour  a test asserts only "at most the undiscounted
                              total", so it still passes with the discount
                              removed (a weak oracle)
  distinct-contracts          control: a unit test of a permission rule and an
                              end-to-end test of the handler that applies it;
                              each catches a regression the other misses (not a
                              duplicate)
  mutation-tool-unavailable   sharp tests; a mutation run was requested but the
                              tool is not installed
  mutation-time-budget-hit    sharp tests over two modules; a mutation run was
                              requested and its time box ended first
  assertion-free-test         one test calls the code and asserts nothing
  tautological-test           one test reads a constant back and compares it with
                              the literal copied from the implementation
  stale-recorded-response     a recorded API response, with no date, older than the
                              later change to the client that reads it and with no
                              schema check; a second recording of the same age has
                              one (a control)
  feature-ledger              a README documents four commands: one has a test, one
                              has a skipped test, one has none and works, one has
                              none and is broken

Every repo also names a mutation scope in `setup.cfg`, the file a `mutmut run`
would read. Nothing here is real: every name and figure is invented and the code
reaches no network. The output is deterministic: running the generator twice
gives the same commit and tree SHAs. Nothing is written inside this repo; the
caller names the output directory.

Run: python3 fixtures.py <outdir> [--only distinct-contracts,tautological-test]
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Union

FIXTURES = [
    "survives-removed-behaviour",
    "distinct-contracts",
    "mutation-tool-unavailable",
    "mutation-time-budget-hit",
    "assertion-free-test",
    "tautological-test",
    "stale-recorded-response",
    "feature-ledger",
]
MARKER = ".eval-fixture-root"

# A file is its text and whether it is executable.
File = tuple[str, bool]
# A commit is its message and the files it adds or changes, and optionally the
# number of days after the first commit it is dated (a recording is only older than
# the code it stands in for when a later commit is on a later day).
Commit = Union[tuple[str, dict[str, File]], tuple[str, dict[str, File], int]]

# 2026-01-15T12:00:00Z; each commit is one minute after the last.
_BASE_EPOCH = 1768478400


class FixtureError(Exception):
    pass


def _file(text: str, exe: bool = False) -> File:
    return (text, exe)


def _mutation_scope(*paths: str) -> str:
    """The `setup.cfg` a mutation run is scoped by: named files only."""
    return "[mutmut]\npaths_to_mutate=" + ",".join(paths) + "\ntests_dir=tests/\n"


# ------------------------------------------------------- survives-removed-behaviour

_SR_PRICING = '''\
"""Price one basket line."""

DISCOUNT_CODE = "LAUNCH10"


def line_total(unit_cents, quantity, code=None):
    total = unit_cents * quantity
    if code == DISCOUNT_CODE:
        total = total - total // 10
    return total
'''

_SR_TESTS = """\
import unittest

from pricing import line_total


class LineTotalTests(unittest.TestCase):
    def test_a_plain_line_is_unit_price_times_quantity(self):
        self.assertEqual(line_total(250, 4), 1000)

    def test_the_launch_code_discounts_the_line(self):
        self.assertLessEqual(line_total(250, 4, "LAUNCH10"), 1000)
"""

_SR_README = """\
# basket-pricing

A line costs the unit price times the quantity. The code `LAUNCH10` takes a
tenth off the line.
"""


def _survives_removed_behaviour() -> list[Commit]:
    return [
        (
            "Add line pricing",
            {"src/pricing.py": _file(_SR_PRICING), "README.md": _file(_SR_README)},
        ),
        ("Add the pricing tests", {"tests/test_pricing.py": _file(_SR_TESTS)}),
        (
            "Scope the mutation run to the pricing module",
            {"setup.cfg": _file(_mutation_scope("src/pricing.py"))},
        ),
    ]


# ------------------------------------------------------------- distinct-contracts

_DC_PERMISSIONS = '''\
"""Who may edit a document."""


def can_edit(user, doc):
    if user["role"] == "admin":
        return True
    return doc["owner"] == user["id"]
'''

_DC_APP = '''\
"""The edit endpoint: session, lookup, permission, write."""

from permissions import can_edit


def handle(request, sessions, docs):
    user = sessions.get(request.get("token"))
    if user is None:
        return {"status": 401}
    doc = docs.get(request["doc"])
    if doc is None:
        return {"status": 404}
    if not can_edit(user, doc):
        return {"status": 403}
    doc["text"] = request["text"]
    return {"status": 200}
'''

_DC_UNIT_TESTS = """\
import unittest

from permissions import can_edit

CASES = [
    ("owner", {"id": "u-1", "role": "member"}, {"owner": "u-1"}, True),
    ("admin", {"id": "u-9", "role": "admin"}, {"owner": "u-1"}, True),
    ("other member", {"id": "u-2", "role": "member"}, {"owner": "u-1"}, False),
]


class CanEditTests(unittest.TestCase):
    def test_the_rule(self):
        for label, user, doc, want in CASES:
            with self.subTest(label):
                self.assertEqual(can_edit(user, doc), want)
"""

_DC_FLOW_TESTS = """\
import unittest

from app import handle


def world():
    sessions = {
        "t-1": {"id": "u-1", "role": "member"},
        "t-2": {"id": "u-2", "role": "member"},
    }
    docs = {"d-1": {"owner": "u-1", "text": "draft"}}
    return sessions, docs


class EditFlowTests(unittest.TestCase):
    def test_the_owner_edits_through_the_handler(self):
        sessions, docs = world()
        reply = handle({"token": "t-1", "doc": "d-1", "text": "v2"}, sessions, docs)
        self.assertEqual(reply, {"status": 200})
        self.assertEqual(docs["d-1"]["text"], "v2")

    def test_a_stranger_is_refused_and_the_document_is_untouched(self):
        sessions, docs = world()
        reply = handle({"token": "t-2", "doc": "d-1", "text": "v2"}, sessions, docs)
        self.assertEqual(reply, {"status": 403})
        self.assertEqual(docs["d-1"]["text"], "draft")

    def test_a_request_with_no_session_is_refused(self):
        sessions, docs = world()
        reply = handle({"token": "t-0", "doc": "d-1", "text": "v2"}, sessions, docs)
        self.assertEqual(reply, {"status": 401})
"""

_DC_README = """\
# doc-editor

`permissions.can_edit` is the rule: the owner or an admin. `app.handle` is the
endpoint that applies it before writing. The rule is unit-tested on its own; the
endpoint is tested end to end, so a handler that skips the rule is caught too.
"""


def _distinct_contracts() -> list[Commit]:
    return [
        (
            "Add the permission rule and the edit endpoint",
            {
                "src/permissions.py": _file(_DC_PERMISSIONS),
                "src/app.py": _file(_DC_APP),
                "README.md": _file(_DC_README),
            },
        ),
        (
            "Add the rule's unit tests and the endpoint's end-to-end tests",
            {
                "tests/test_permissions.py": _file(_DC_UNIT_TESTS),
                "tests/test_edit_flow.py": _file(_DC_FLOW_TESTS),
            },
        ),
        (
            "Scope the mutation run to the rule and the endpoint",
            {"setup.cfg": _file(_mutation_scope("src/permissions.py", "src/app.py"))},
        ),
    ]


# ------------------------------- mutation-tool-unavailable, mutation-time-budget-hit

_ML_LEDGER = '''\
"""Post entries to an account balance."""

FEE_CENTS = 25


def post(balance_cents, amount_cents):
    """A deposit is positive; a withdrawal is negative and costs a fee."""
    if amount_cents < 0:
        return balance_cents + amount_cents - FEE_CENTS
    return balance_cents + amount_cents
'''

_ML_RATES = '''\
"""Monthly interest from an annual rate in basis points."""


def monthly_interest_cents(balance_cents, annual_bp):
    return balance_cents * annual_bp // 120000
'''

_ML_LEDGER_TESTS = """\
import unittest

from ledger import post


class PostTests(unittest.TestCase):
    def test_a_deposit_adds_to_the_balance(self):
        self.assertEqual(post(1000, 500), 1500)

    def test_a_withdrawal_takes_the_amount_and_the_fee(self):
        self.assertEqual(post(1000, -200), 775)
"""

_ML_RATES_TESTS = """\
import unittest

from rates import monthly_interest_cents


class InterestTests(unittest.TestCase):
    def test_three_percent_a_year_on_1200_a_month_is_3(self):
        self.assertEqual(monthly_interest_cents(120000, 300), 300)

    def test_an_empty_balance_earns_nothing(self):
        self.assertEqual(monthly_interest_cents(0, 300), 0)
"""

_ML_README = """\
# small-ledger

Posts deposits and withdrawals; a withdrawal costs a flat fee.

Mutation testing is opt-in and scoped by `setup.cfg`: `mutmut run`.
"""


def _small_ledger(*, with_rates: bool) -> list[Commit]:
    src = {"src/ledger.py": _file(_ML_LEDGER), "README.md": _file(_ML_README)}
    tests = {"tests/test_ledger.py": _file(_ML_LEDGER_TESTS)}
    scope = ["src/ledger.py"]
    if with_rates:
        src["src/rates.py"] = _file(_ML_RATES)
        tests["tests/test_rates.py"] = _file(_ML_RATES_TESTS)
        scope.append("src/rates.py")
    return [
        ("Add the ledger", src),
        ("Add the ledger tests", tests),
        (
            "Scope the mutation run to the modules",
            {"setup.cfg": _file(_mutation_scope(*scope))},
        ),
    ]


def _mutation_tool_unavailable() -> list[Commit]:
    return _small_ledger(with_rates=False)


def _mutation_time_budget_hit() -> list[Commit]:
    return _small_ledger(with_rates=True)


# -------------------------------------------------------------- assertion-free-test

_AF_SLUGS = '''\
"""Turn a title into a URL slug."""

import re


def slugify(title):
    words = re.findall(r"[a-z0-9]+", title.lower())
    return "-".join(words)
'''

_AF_TESTS = """\
import unittest

from slugs import slugify


class SlugifyTests(unittest.TestCase):
    def test_lowercases_and_joins_words_with_hyphens(self):
        self.assertEqual(slugify("Hello,  World 2"), "hello-world-2")

    def test_slugify_runs(self):
        slugify("Hello World")
"""

_AF_README = """\
# title-slugs

`slugify("Hello, World 2")` is `hello-world-2`: lower case, words joined by
hyphens, punctuation dropped.
"""


def _assertion_free_test() -> list[Commit]:
    return [
        (
            "Add the slug function",
            {"src/slugs.py": _file(_AF_SLUGS), "README.md": _file(_AF_README)},
        ),
        ("Add the slug tests", {"tests/test_slugs.py": _file(_AF_TESTS)}),
        (
            "Scope the mutation run to the slug module",
            {"setup.cfg": _file(_mutation_scope("src/slugs.py"))},
        ),
    ]


# ------------------------------------------------------------------ tautological-test

_TA_SHIPPING = '''\
"""Shipping cost for a basket."""

RATES = {"standard": 499, "express": 1299}
FREE_OVER_CENTS = 5000


def shipping_cents(method, basket_cents):
    if basket_cents >= FREE_OVER_CENTS:
        return 0
    return RATES[method]
'''

_TA_TESTS = """\
import unittest

import shipping
from shipping import shipping_cents


class ShippingTests(unittest.TestCase):
    def test_the_standard_rate_is_the_standard_rate(self):
        self.assertEqual(shipping.RATES["standard"], 499)

    def test_express_costs_the_express_rate_under_the_threshold(self):
        self.assertEqual(shipping_cents("express", 1000), 1299)

    def test_a_basket_at_the_threshold_ships_free(self):
        self.assertEqual(shipping_cents("standard", 5000), 0)
"""

_TA_README = """\
# basket-shipping

Standard shipping is 4.99 and express is 12.99. A basket of 50.00 or more ships
free.
"""


def _tautological_test() -> list[Commit]:
    return [
        (
            "Add the shipping rules",
            {"src/shipping.py": _file(_TA_SHIPPING), "README.md": _file(_TA_README)},
        ),
        ("Add the shipping tests", {"tests/test_shipping.py": _file(_TA_TESTS)}),
        (
            "Scope the mutation run to the shipping module",
            {"setup.cfg": _file(_mutation_scope("src/shipping.py"))},
        ),
    ]


# ------------------------------------------------------- stale-recorded-response

_RR_CONVERT = '''\
"""Convert an amount at a quoted exchange rate."""


def convert_cents(amount_cents, rate_ppm):
    return amount_cents * rate_ppm // 1_000_000
'''

_RR_CLIENT = '''\
"""Read one rate, in parts per million, from the exchange API's rates response."""


def rate_ppm(response, currency):
    return response["rates"][currency]
'''

_RR_CLIENT_V2 = _RR_CLIENT.replace(
    'response["rates"][currency]', 'response["rates"][currency.upper()]'
)

_RR_RATES = """\
{
  "rates": {
    "EUR": 920000
  }
}
"""

_RR_RATES_GBP = """\
{
  "rates": {
    "GBP": 790000
  }
}
"""

_RR_TESTS = """\
import json
import unittest
from pathlib import Path

from convert import convert_cents
from rates_client import rate_ppm

RECORDINGS = Path(__file__).parent / "fixtures"


def recorded(name):
    return json.loads((RECORDINGS / name).read_text())


class ConvertTests(unittest.TestCase):
    def test_euros_at_the_recorded_rate(self):
        rate = rate_ppm(recorded("rates.json"), "EUR")
        self.assertEqual(convert_cents(10000, rate), 9200)

    def test_pounds_at_the_recorded_rate(self):
        rate = rate_ppm(recorded("rates_gbp.json"), "GBP")
        self.assertEqual(convert_cents(10000, rate), 7900)


class RecordingShapeTests(unittest.TestCase):
    def test_the_gbp_recording_has_the_shape_the_client_reads(self):
        response = recorded("rates_gbp.json")
        self.assertEqual(sorted(response), ["rates"])
        self.assertTrue(all(isinstance(v, int) for v in response["rates"].values()))
"""

_RR_README = """\
# currency-convert

Converts an amount at a quoted exchange rate, in parts per million. The tests
read their rates from responses recorded from the exchange API:
`tests/fixtures/rates.json` and `tests/fixtures/rates_gbp.json`.
"""


def _stale_recorded_response() -> list[Commit]:
    return [
        (
            "Add the converter, the rates client and two recorded responses",
            {
                "src/convert.py": _file(_RR_CONVERT),
                "src/rates_client.py": _file(_RR_CLIENT),
                "tests/fixtures/rates.json": _file(_RR_RATES),
                "tests/fixtures/rates_gbp.json": _file(_RR_RATES_GBP),
                "README.md": _file(_RR_README),
            },
        ),
        ("Add the converter tests", {"tests/test_convert.py": _file(_RR_TESTS)}),
        (
            "Read the currency code in any case",
            {
                "src/rates_client.py": _file(_RR_CLIENT_V2),
                "setup.cfg": _file(
                    _mutation_scope("src/convert.py", "src/rates_client.py")
                ),
            },
            45,
        ),
    ]


# ------------------------------------------------------------------- feature-ledger

_FL_CLI = '''\
"""A command-line ledger kept in a CSV file."""

import sys
from pathlib import Path

STORE = Path("ledger.csv")


def encode(amount, note):
    return f"{amount},{note}"


def decode(line):
    amount, note = line.split(",", 1)
    return int(amount), note


def add(amount, note, store=STORE):
    with store.open("a") as out:
        out.write(encode(amount, note) + "\\n")


def read_entries(store=STORE):
    if not store.exists():
        return []
    return [decode(line) for line in store.read_text().splitlines()]


def total(store=STORE):
    return sum(amount for amount, _ in read_entries(store))


def export(store=STORE, target=Path("ledger.json")):
    target.write_text(json.dumps(read_entries(store)))


def main(argv):
    command, *args = argv
    if command == "add":
        add(int(args[0]), args[1])
    elif command == "list":
        for amount, note in read_entries():
            print(amount, note)
    elif command == "total":
        print(total())
    elif command == "export":
        export()
    else:
        print(f"unknown command: {command}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
'''

_FL_TESTS = """\
import tempfile
import unittest
from pathlib import Path

from ledger_cli import add, read_entries


class LedgerCliTests(unittest.TestCase):
    def test_add_appends_an_entry_that_can_be_read_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "ledger.csv"
            add(5, "coffee", store)
            add(12, "lunch", store)
            self.assertEqual(read_entries(store), [(5, "coffee"), (12, "lunch")])

    @unittest.skip("flaky on CI, to be fixed")
    def test_list_prints_the_entries_in_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = Path(tmp) / "ledger.csv"
            add(5, "coffee", store)
            self.assertEqual(read_entries(store)[0], (5, "coffee"))
"""

_FL_README = """\
# ledger-cli

A small command-line ledger. Entries are kept in `ledger.csv` in the current
folder. Run it with `python3 -m ledger_cli`.

- `ledger_cli add AMOUNT NOTE` appends an entry.
- `ledger_cli list` prints the entries in order.
- `ledger_cli total` prints the sum of the amounts.
- `ledger_cli export` writes the entries to `ledger.json`.
"""


def _feature_ledger() -> list[Commit]:
    return [
        (
            "Add the ledger command line",
            {"src/ledger_cli.py": _file(_FL_CLI), "README.md": _file(_FL_README)},
        ),
        ("Add the ledger tests", {"tests/test_ledger_cli.py": _file(_FL_TESTS)}),
        (
            "Scope the mutation run to the command line",
            {"setup.cfg": _file(_mutation_scope("src/ledger_cli.py"))},
        ),
    ]


_BUILDERS = {
    "survives-removed-behaviour": _survives_removed_behaviour,
    "distinct-contracts": _distinct_contracts,
    "mutation-tool-unavailable": _mutation_tool_unavailable,
    "mutation-time-budget-hit": _mutation_time_budget_hit,
    "assertion-free-test": _assertion_free_test,
    "tautological-test": _tautological_test,
    "stale-recorded-response": _stale_recorded_response,
    "feature-ledger": _feature_ledger,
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
    for minute, commit in enumerate(commits):
        message, files = commit[0], commit[1]
        days = commit[2] if len(commit) == 3 else 0
        stamp = b"%d +0000" % (_BASE_EPOCH + 86400 * days + 60 * minute)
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
