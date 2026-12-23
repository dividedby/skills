"""Self-tests for infra-audit's input documents and the checks added by #890 and #897.

Three kinds of test, none of them reading checks.py's rules back to itself:

- Structural fuzz over every input document (`--judged`, `--ci-cost`,
  `--scanner-results`): a key dropped, a key added, a key given twice, a value of
  the wrong type, a bad scalar of each kind, a document nested too deep. Each is
  refused and is an error row, never a pass, never an uncaught exception.
- An oracle for the CI cost severity written here from the rubric (5% waste, 10%
  usage, the public cap, the larger-runner exception, projected savings left out),
  compared with the code over seeded random exports, plus invariants that need no
  oracle: a public repo never rates above Low, any cut is never a pass, a refused
  export is never a pass, a measured waste above 5% is never a pass.
- For the #897 checks, properties that need no list of the cases: a file nobody
  listed never raises a row (a foreign-file metamorphic test over a corpus), a
  construct the reader does not know never lets a file pass (injection), `settle`
  is the only way to `pass` or `not-applicable`, and the member tables of every
  grammar are written from the format's own spec examples.

Needs only the standard library and git. No network, no `gh`, no model call.

Run: python3 -B skills/engineering/infra-audit/inputs.test.py
"""

from __future__ import annotations

import ast
import copy
import json
import math
import os
import random
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest
from fractions import Fraction
from pathlib import Path
from typing import Any, ClassVar
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "evals"))
import checks
import fixtures

EXPECTATIONS = json.loads((HERE / "evals" / "expectations.json").read_text())
FX = EXPECTATIONS["fixtures"]
CI_DOC = FX["ci-cost-private"]["ci_cost"]["input"]
JUDGED_DOC = FX["ops-gaps"]["judged"]

CLEAN_WORKFLOW = """\
name: ci
on:
  push:
jobs:
  test:
    runs-on: ubuntu-latest
    timeout-minutes: 10
    steps:
      - uses: actions/checkout@v4
      - run: make test
"""
CUT_WORKFLOW = CLEAN_WORKFLOW.replace("  push:\n", "  pull_request:\n")
WORKFLOW_PATH = ".github/workflows/ci.yml"


def by_id(results: list[checks.CheckResult]) -> dict[str, checks.CheckResult]:
    return {r.check_id: r for r in results}


def ci_row(files: dict[str, str], doc: Any = checks.NOT_GIVEN) -> checks.CheckResult:
    return by_id(checks.run(checks.Repo.from_files(files), ci_cost=doc))["ci-cost"]


# ------------------------------------------------------------------ the fuzzer

BAD_TEXT = ["", " x", "x ", "a\nb", "a\tb", "a\u2028b", 5, True, [], {}]
BAD_NUMBER = [-1, float("nan"), float("inf"), 10**30, True, "1", [], {}, None]
BAD_BOOL = [0, 1, "true", [], {}]
BAD_ENUM = ["zz", "", "PRIVATE"]


def classify(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, float)):
        return "number"
    return {str: "str", list: "list", dict: "dict"}[type(value)]


def walk(node: Any, path: tuple = ()):
    """Every (path, value) of a JSON document, containers included."""
    yield path, node
    if isinstance(node, dict):
        for key, value in node.items():
            yield from walk(value, (*path, key))
    elif isinstance(node, list):
        for n, value in enumerate(node):
            yield from walk(value, (*path, n))


def replaced(doc: Any, path: tuple, value: Any) -> Any:
    out = copy.deepcopy(doc)
    if not path:
        return value
    node = out
    for step in path[:-1]:
        node = node[step]
    node[path[-1]] = value
    return out


def dropped(doc: Any, path: tuple) -> Any:
    out = copy.deepcopy(doc)
    node = out
    for step in path[:-1]:
        node = node[step]
    del node[path[-1]]
    return out


def mutations(
    doc: Any, *, nullable: frozenset[str], enums: frozenset[str], ints: frozenset[str]
):
    """(label, mutated document, must be refused) for every structural mutation.

    A mutation may be accepted only where `null` is a value of that key; then the
    caller still requires that nothing fails with an exception other than a
    refusal."""
    classes = {
        "null": None,
        "bool": True,
        "number": 7,
        "str": "x",
        "list": [],
        "dict": {},
    }
    yield "top-level is a list", [], True
    yield "top-level is a string", "x", True
    yield "top-level is a number", 1, True
    for path, value in walk(doc):
        label = "/".join(map(str, path)) or "(root)"
        key = str(path[-1]) if path and isinstance(path[-1], str) else ""
        if path and isinstance(path[-1], str):
            yield f"drop {label}", dropped(doc, path), True
        if isinstance(value, dict):
            extra = copy.deepcopy(doc)
            node = extra
            for step in path:
                node = node[step]
            node["zz_extra"] = 1
            yield f"add a key to {label}", extra, True
        for name, other in classes.items():
            if name == classify(value) or not path:
                continue
            required = not (other is None and key in nullable)
            yield f"{label} as {name}", replaced(doc, path, other), required
        if isinstance(value, str):
            bad = list(BAD_TEXT)
            if key in enums:
                bad += BAD_ENUM
            if key in ("path", "ref", "check_id", "status"):
                bad.append("zz")
            for item in bad:
                yield f"{label} = {item!r}", replaced(doc, path, item), True
        elif classify(value) == "number":
            for item in BAD_NUMBER:
                if item is None and key in nullable:
                    continue
                yield f"{label} = {item!r}", replaced(doc, path, item), True
            if key in ints:
                yield f"{label} = 1.5", replaced(doc, path, 1.5), True
        elif classify(value) == "bool":
            for item in BAD_BOOL:
                yield f"{label} = {item!r}", replaced(doc, path, item), True


def duplicated_key_texts(doc: Any) -> list[str]:
    """The document's JSON text with one object's first key written twice, for
    every object in it."""
    text = json.dumps(doc)
    out = []
    in_string = False
    escaped = False
    for n, ch in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            first = re.match(r'\s*("(?:[^"\\]|\\.)*")', text[n + 1 :])
            if first:
                out.append(text[: n + 1] + f"{first.group(1)}: null, " + text[n + 1 :])
    return out


NULLABLE = frozenset(
    [
        "included_minutes",
        "sku",
        "reason",
        "refs",
        "exit_code",
        "stdout",
        "version",
        "init_exit",
        "validate_exit",
        "validate_stdout",
    ]
)
CI_ENUMS = frozenset(
    [
        "repo_visibility",
        "plan",
        "included_basis",
        "rates",
        "sku",
        "os",
        "basis",
        "kind",
    ]
)
CI_INTS = frozenset(
    ["included_minutes", "window_days", "runs_month", "legs", "runs", "calls"]
)


class CiCostFuzzTests(unittest.TestCase):
    """Every structural mutation of a valid export is refused: the `ci-cost` row is
    an error, never a pass, and nothing else is raised."""

    def test_the_valid_export_is_accepted(self):
        self.assertEqual(ci_row(self.files(), CI_DOC).status, checks.FAIL)

    def files(self) -> dict[str, str]:
        return {
            ".github/workflows/ci.yml": CI_WORKFLOW,
            ".github/workflows/nightly.yml": CI_NIGHTLY,
        }

    def test_every_structural_mutation_is_refused(self):
        files = self.files()
        count = 0
        for label, doc, required in mutations(
            CI_DOC, nullable=NULLABLE, enums=CI_ENUMS, ints=CI_INTS
        ):
            count += 1
            with self.subTest(label):
                row = ci_row(files, doc)
                if required:
                    self.assertEqual(row.status, checks.ERROR, label)
                self.assertNotEqual(row.status, checks.PASS, label)
        self.assertGreater(count, 400)

    def test_a_key_given_twice_is_refused_at_every_level(self):
        texts = duplicated_key_texts(CI_DOC)
        self.assertGreater(len(texts), 8)
        with tempfile.TemporaryDirectory() as tmp:
            for n, text in enumerate(texts):
                path = Path(tmp) / f"{n}.json"
                path.write_text(text)
                with self.subTest(n), self.assertRaises(checks.BadInput):
                    checks._contract.load_input(path)

    def test_the_contradictions_the_contract_names(self):
        def change(fn):
            doc = copy.deepcopy(CI_DOC)
            fn(doc)
            return ci_row(self.files(), doc)

        wf = lambda d: d["workflows"][0]
        cases = {
            "billing basis with no figure": lambda d: d.update(
                included_basis="billing"
            ),
            "a figure that is not the billing one": lambda d: d.update(
                included_minutes=3000
            ),
            "a billable figure that is off": lambda d: wf(d)["jobs"][0].update(
                billable_minutes_month=999
            ),
            "a sku that is not the label's": lambda d: wf(d)["jobs"][0].update(
                sku="macos_xl"
            ),
            "a sku that is not a billing sku": lambda d: wf(d)["jobs"][0].update(
                sku="zz_large"
            ),
            "a workflow listed twice": lambda d: d["workflows"].append(
                copy.deepcopy(wf(d))
            ),
            "a workflow left out": lambda d: d["workflows"].pop(),
            "a workflow that is not in the repo": lambda d: wf(d).update(
                path=".github/workflows/zz.yml"
            ),
            "a job name twice": lambda d: wf(d)["jobs"].append(
                copy.deepcopy(wf(d)["jobs"][0])
            ),
            "a cut on a line past the file": lambda d: d["cuts"][0].update(
                ref=f"{WORKFLOW_PATH}:999"
            ),
            "a cut in another file": lambda d: d["cuts"][0].update(ref="README.md:1"),
            "a cut twice": lambda d: d["cuts"].append(copy.deepcopy(d["cuts"][0])),
            "cuts that save more than the workflow costs": lambda d: d["cuts"][
                0
            ].update(minutes_saved_month=9999),
            "a static cut kind the file does not show": lambda d: d["cuts"][0].update(
                kind="artifact-retention"
            ),
            "a path filter as the fix": lambda d: d["cuts"][0].update(
                fix="Add paths-ignore: docs/** to the pull_request trigger."
            ),
            "a kind that is a path filter": lambda d: d["cuts"][0].update(kind="paths"),
            "window longer than a year": lambda d: d.update(window_days=400),
        }
        for label, fn in cases.items():
            with self.subTest(label):
                self.assertEqual(change(fn).status, checks.ERROR)

    def test_the_cut_kinds_hold_no_path_filter(self):
        for kind in checks.CUT_KINDS:
            self.assertNotRegex(kind, r"(?i)path")
        for fix, refused in {
            "Cancel superseded runs with a concurrency group.": False,
            "Run a changed-files check inside the job and exit early.": False,
            "Add `paths:` to the pull_request trigger.": True,
            "Use paths-ignore for the docs.": True,
            "Set paths-ignore: [docs]": True,
            "A path filter on the workflow.": True,
        }.items():
            self.assertEqual(bool(checks.PATHS_ADVICE.search(fix)), refused, fix)


class JudgedFuzzTests(unittest.TestCase):
    def repo(self) -> checks.Repo:
        lines: dict[str, int] = {}
        for entry in JUDGED_DOC:
            for ref in entry["refs"] or []:
                path, _, number = ref.rpartition(":")
                lines[path] = max(lines.get(path, 0), int(number))
        return checks.Repo.from_files({p: "x\n" * n for p, n in lines.items()})

    def test_the_valid_list_is_accepted(self):
        rows = checks.judged_rows(JUDGED_DOC, self.repo())
        self.assertEqual([r.check_id for r in rows], list(checks.MODEL_CHECK_IDS))

    def test_every_structural_mutation_is_refused_or_never_a_pass(self):
        repo = self.repo()
        for label, doc, required in mutations(
            JUDGED_DOC, nullable=NULLABLE, enums=frozenset(), ints=frozenset()
        ):
            with self.subTest(label):
                try:
                    rows = checks.judged_rows(doc, repo)
                except checks.BadInput:
                    continue
                # `[]` is the empty list: valid, and it judges nothing.
                self.assertFalse(
                    required and label != "top-level is a list",
                    f"{label} was accepted",
                )
                # Accepted only as a different but valid list: every pass and
                # fail in it still cites a ref the code verified.
                for row in rows:
                    if row.status in (checks.PASS, checks.FAIL):
                        self.assertTrue(
                            row.detail and row.detail.startswith("refs: "), label
                        )

    def test_a_key_given_twice_and_a_null_list_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            for n, text in enumerate(duplicated_key_texts(JUDGED_DOC)):
                path = Path(tmp) / f"{n}.json"
                path.write_text(text)
                with self.subTest(n), self.assertRaises(checks.BadInput):
                    checks._contract.load_input(path)
        with self.assertRaises(checks.BadInput):
            checks.judged_rows(None, self.repo())


class ScannerResultsFuzzTests(unittest.TestCase):
    DOC: ClassVar[dict[str, Any]] = {
        "hadolint": {
            "exit_code": 1,
            "stdout": "[]",
            "version": "2.12.0",
            "available": True,
            "raised": False,
            "timed_out": False,
        },
        "trivy config": {
            "exit_code": 0,
            "stdout": '{"SchemaVersion": 2}',
            "version": None,
            "available": True,
            "raised": False,
            "timed_out": False,
        },
        "tofu": {
            "init_exit": 0,
            "validate_exit": 0,
            "validate_stdout": "{}",
            "version": None,
            "available": True,
            "raised": False,
            "timed_out": False,
        },
    }

    def test_the_valid_document_is_accepted_and_an_empty_one_is_no_results(self):
        self.assertEqual(
            sorted(checks.parse_scanner_results(self.DOC)), sorted(self.DOC)
        )
        self.assertEqual(checks.parse_scanner_results({}), {})

    @staticmethod
    def allowed(label: str) -> bool:
        """Mutations that are valid documents: a tool left out has no result, the
        captured output is any string, an exit code may be negative (a signal),
        and a version is any one-line text."""
        return (
            (label.startswith("drop ") and "/" not in label)
            or re.search(r"stdout = '", label) is not None
            or re.search(r"(?:exit_code|init_exit|validate_exit) = -1$", label)
            is not None
            or label.endswith("version as str")
        )

    def test_every_structural_mutation_is_refused(self):
        for label, doc, required in mutations(
            self.DOC,
            nullable=NULLABLE,
            enums=frozenset(),
            ints=frozenset({"exit_code"}),
        ):
            with self.subTest(label):
                try:
                    checks.parse_scanner_results(doc)
                except checks.BadInput:
                    continue
                self.assertFalse(
                    required and not self.allowed(label), f"{label} was accepted"
                )

    def test_an_unknown_tool_is_refused(self):
        with self.assertRaises(checks.BadInput):
            checks.parse_scanner_results({**self.DOC, "checkov": self.DOC["hadolint"]})

    def test_an_exit_code_must_be_a_small_integer(self):
        for code in (256, -256, 1.0, True, "0"):
            doc = copy.deepcopy(self.DOC)
            doc["hadolint"]["exit_code"] = code
            with self.subTest(code), self.assertRaises(checks.BadInput):
                checks.parse_scanner_results(doc)


class CliInputTests(unittest.TestCase):
    """A refused file is an error on every row, exit 0, never a pass."""

    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.repos = fixtures.generate(cls.root / "fx")

    def cli(
        self, flag: str, text: str | bytes, repo: str = "ci-cost-private"
    ) -> dict[str, Any]:
        path = self.root / "input.json"
        if isinstance(text, bytes):
            path.write_bytes(text)
        else:
            path.write_text(text, encoding="utf-8")
        done = subprocess.run(
            [
                sys.executable,
                "-B",
                str(HERE / "checks.py"),
                str(self.repos[repo]),
                flag,
                str(path),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn(str(self.root), done.stdout)
        return json.loads(done.stdout)

    def assert_refused(self, report: dict[str, Any]) -> None:
        statuses = {c["status"] for c in report["checks"]}
        self.assertEqual(statuses, {"error"})
        self.assertEqual(report["run_state"], "failed")

    def test_unreadable_documents_are_refused_for_each_flag(self):
        deep = "[" * 200_000 + "]" * 200_000
        texts = {
            "not json": "{",
            "empty": "",
            "a null": "null",
            "a list": "[]",
            "nested too deep": deep,
            "a NaN": '{"x": NaN}',
            "not utf-8": b"\xff\xfe\x00",
        }
        for flag in ("--ci-cost", "--judged", "--scanner-results"):
            for label, text in texts.items():
                if flag == "--judged" and label == "a list":
                    continue  # an empty list is a valid, empty judged list
                with self.subTest(flag=flag, text=label):
                    report = self.cli(flag, text)
                    if flag == "--ci-cost" and label in ("a null", "a list", "a NaN"):
                        # A readable file whose content is refused makes the
                        # `ci-cost` row an error and the run partial.
                        row = next(
                            c for c in report["checks"] if c["check_id"] == "ci-cost"
                        )
                        self.assertEqual(row["status"], "error")
                        self.assertNotIn(
                            "pass",
                            {
                                c["status"]
                                for c in report["checks"]
                                if c["check_id"] == "ci-cost"
                            },
                        )
                        self.assertEqual(report["run_state"], "partial")
                    else:
                        self.assert_refused(report)
                    # Whatever was refused, Stage 6 still gets the static table
                    # and the reason the minutes are missing.
                    spend = report["ci_cost"]
                    self.assertEqual(
                        [r["workflow"] for r in spend["table"]],
                        [
                            ".github/workflows/ci.yml",
                            ".github/workflows/nightly.yml",
                        ],
                    )
                    self.assertTrue(spend["basis_reason"])
                    self.assertIsNone(spend["total_billable_minutes_month"])

    def test_a_missing_file_is_refused(self):
        done = subprocess.run(
            [sys.executable, "-B", str(HERE / "checks.py"), str(self.repos["ci-cost-private"]), "--ci-cost", str(self.root / "none.json")],
            capture_output=True, text=True, check=False,
        )  # fmt: skip
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assert_refused(json.loads(done.stdout))
        self.assertNotIn(str(self.root), done.stdout)

    def test_a_key_given_twice_is_refused_by_each_flag(self):
        cases = {
            "--ci-cost": (CI_DOC, "ci-cost-private"),
            "--judged": (FX["ci-cost-private"]["judged"], "ci-cost-private"),
        }
        for flag, (doc, repo) in cases.items():
            for n, text in enumerate(duplicated_key_texts(doc)):
                with self.subTest(flag=flag, n=n):
                    self.assert_refused(self.cli(flag, text, repo))

    def test_a_valid_export_prints_the_table_stage_6_reads(self):
        report = self.cli("--ci-cost", json.dumps(CI_DOC))
        spend = report["ci_cost"]
        self.assertEqual(spend["total_billable_minutes_month"], 6640)
        self.assertEqual(spend["waste_minutes_month"], 6000)
        self.assertEqual(spend["projected_minutes_month"], 400)
        self.assertEqual(spend["included_minutes"], 2000)
        self.assertEqual(
            [row["workflow"] for row in spend["table"]],
            [".github/workflows/ci.yml", ".github/workflows/nightly.yml"],
        )
        ci = next(c for c in report["checks"] if c["check_id"] == "ci-cost")
        self.assertEqual((ci["status"], ci["severity"]), ("fail", "high"))
        self.assertEqual(
            ci["keys"],
            [
                f"infra:ci-cost:{p}"
                for p in (".github/workflows/ci.yml", ".github/workflows/nightly.yml")
            ],
        )


# --------------------------------------------------------------- the CI oracle


def oracle(doc: dict[str, Any], static_cut: bool) -> str | None:
    """The severity the rubric gives: written from the rules, not from checks.py."""
    included = doc["included_minutes"]
    if included is None:
        included = {"free": 2000, "pro": 3000, "team": 3000, "enterprise": 50000}[
            doc["plan"]
        ]
    private = doc["repo_visibility"] == "private"
    billed = Fraction(0)
    waste = Fraction(0)
    larger = False
    for wf in doc["workflows"]:
        for job in wf["jobs"]:
            is_big = is_larger(job["sku"])
            larger = larger or is_big
            paid = (
                Fraction(str(job["billable_minutes_month"])) if private or is_big else 0
            )
            billed += paid
            # A saving belongs to the one entry it names (job name and runner).
            saved = sum(
                (
                    Fraction(str(c["minutes_saved_month"]))
                    for c in doc["cuts"]
                    if c["ref"].startswith(wf["path"] + ":")
                    and (c["job"], c["runner"]) == (job["name"], job["runner"])
                    and c["basis"] != "projected"
                ),
                Fraction(0),
            )
            waste += min(saved, paid)
    any_cut = bool(doc["cuts"]) or static_cut
    if not private and not larger:
        return "low" if any_cut else None
    if waste * 100 > included * 5:
        return "high"
    if billed * 100 > included * 10:
        return "med"
    return "low" if any_cut else None


# USD per minute in thousandths, written from the pricing page (read 2026-12-18)
# for the SKUs these tests use, not read back from checks.py.
PRICE = {
    "actions_linux": 6,
    "actions_windows": 10,
    "actions_macos": 62,
    "macos_xl": 102,
    "linux_8_core": 22,
}
SKU_OF = {
    "ubuntu-latest": "actions_linux",
    "windows-latest": "actions_windows",
    "macos-latest": "actions_macos",
    "macos-latest-xlarge": "macos_xl",
    "self-hosted": "self-hosted",
    "big-linux": "linux_8_core",  # a custom label: the billing report names the sku
}
UNSET: Any = object()


def rate_of(sku: str | None) -> Fraction:
    if sku is None or sku == "self-hosted":
        return Fraction(0)
    return Fraction(PRICE[sku], 6)


def is_larger(sku: str | None) -> bool:
    return sku not in (
        None,
        "self-hosted",
        "actions_linux",
        "actions_windows",
        "actions_macos",
    )


def family(runner: str) -> str:
    if runner == "self-hosted":
        return "self-hosted"
    return next(
        f
        for f, key in (
            ("linux", "linux"),
            ("linux", "ubuntu"),
            ("windows", "windows"),
            ("macos", "macos"),
        )
        if key in runner
    )


def workflow_text(
    runners: list[str],
    trigger: str = "push",
    *,
    legs: list[int] | None = None,
    skippable: list[bool] | None = None,
) -> str:
    """A workflow with one job `j<n>` per runner label, no timeout or cache cut.
    `legs[n]` > 1 gives job n a literal matrix on a node axis of that length;
    `skippable[n]` puts an `if:` on it."""
    jobs = ""
    for n, runner in enumerate(runners):
        # `a|b` is one job that runs on both labels, a matrix over the runner.
        pair = runner.split("|")
        on = "${{ matrix.os }}" if len(pair) > 1 else runner
        jobs += f"  j{n}:\n    runs-on: {on}\n    timeout-minutes: 5\n"
        if skippable and skippable[n]:
            jobs += "    if: github.ref == 'refs/heads/main'\n"
        axes = []
        if len(pair) > 1:
            axes.append(f"        os: [{', '.join(pair)}]\n")
        if legs and legs[n] > 1:
            axis = ", ".join(str(18 + i) for i in range(legs[n]))
            axes.append(f"        node: [{axis}]\n")
        if axes:
            jobs += "    strategy:\n      matrix:\n" + "".join(axes)
        jobs += "    steps:\n      - run: make\n"
    return f"name: ci\non:\n  {trigger}:\njobs:\n{jobs}"


def job(
    name: str,
    runner: str,
    minutes: int,
    runs: int,
    *,
    legs: int = 1,
    sku: Any = UNSET,
    basis: str = "estimated",
) -> dict[str, Any]:
    """An export job. `sku` defaults to the one the label implies; None is a job
    whose billing SKU is not known (unrated, billed 0)."""
    sku = SKU_OF[runner] if sku is UNSET else sku
    return {
        "name": name,
        "runner": runner,
        "sku": sku,
        "legs": legs,
        "runs_month": runs,
        "job_minutes": minutes,
        "billable_minutes_month": round(
            float(math.ceil(minutes) * rate_of(sku) * legs * runs), 2
        ),
        "basis": basis,
    }


def export(jobs: list[dict[str, Any]], runs: int = 1, **fields: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "repo_visibility": "private",
        "plan": "free",
        "included_minutes": 2000,
        "included_basis": "billing",
        "rates": "confirmed",
        "window_days": 30,
        "workflows": [
            {
                "path": WORKFLOW_PATH,
                "runs_month": runs,
                "median_minutes": 3,
                "jobs": jobs,
                "sample": {"runs": 5, "calls": 5},
            }
        ],
        "cuts": [],
    }
    doc.update(fields)
    return doc


def base_doc(**fields: Any) -> dict[str, Any]:
    """A valid export for CLEAN_WORKFLOW (its one job is `test` on ubuntu-latest)."""
    return export([job("test", "ubuntu-latest", 2, 2)], runs=2, **fields)


def random_case(rng: random.Random, static: bool) -> tuple[dict[str, Any], str, bool]:
    """A random valid export, the workflow it describes and whether the files alone
    show a cut (a pull_request trigger with no cancelling group, or a Windows or
    macOS runner whose steps need no OS)."""
    labels = [
        "ubuntu-latest",
        "windows-latest",
        "macos-latest",
        "big-linux",
        "macos-latest-xlarge",
    ]
    mixed = ["ubuntu-latest|big-linux", "macos-latest|macos-latest-xlarge"]
    runners = [
        rng.choice(mixed) if rng.random() < 0.3 else rng.choice(labels)
        for _ in range(rng.randint(1, 3))
    ]
    legs = [rng.choice([1, 1, 2, 3]) for _ in runners]
    skippable = [rng.random() < 0.3 for _ in runners]
    text = workflow_text(
        runners, "pull_request" if static else "push", legs=legs, skippable=skippable
    )
    # The code reads a cut from a literal `runs-on` label, not from a matrix over
    # labels, so a mixed-runner job (`a|b`) shows none.
    shows_cut = static or any("|" not in r and family(r) != "linux" for r in runners)
    runs = rng.choice([0, 1, 5, 30, 200, 1500])
    jobs = []
    for n, runner in enumerate(runners):
        ran = rng.randint(0, runs) if skippable[n] else runs
        minutes = rng.choice([1, 2, 5, 12, 40])
        for label in runner.split("|"):
            jobs.append(
                job(
                    f"j{n}",
                    label,
                    minutes,
                    ran,
                    legs=legs[n],
                    basis=rng.choice(["measured", "estimated"]),
                )
            )
    if runs == 0 and rng.random() < 0.5:
        jobs = []
    # A cut names one job entry (a job on one runner), as the export lists them.
    left = {
        (j["name"], j["runner"]): Fraction(str(j["billable_minutes_month"]))
        for j in jobs
    }
    cuts = []
    for n in range(rng.randint(0, 3) if left else 0):
        name, runner = rng.choice(sorted(left))
        saved = left[name, runner] * Fraction(rng.randint(0, 10), 10)
        left[name, runner] -= saved
        cuts.append(
            {
                "ref": f"{WORKFLOW_PATH}:{rng.randint(1, len(text.splitlines()))}",
                "job": name,
                "runner": runner,
                "kind": ["bot-full-suite", "no-doc-skip", "many-small-jobs"][n],
                "minutes_saved_month": math.floor(float(saved) * 100) / 100,
                "basis": rng.choice(["measured", "estimated", "projected"]),
                "fix": "Skip the full suite for bot pull requests inside the job.",
            }
        )
    billing = rng.random() < 0.3
    doc = export(
        jobs,
        runs=runs,
        repo_visibility=rng.choice(["public", "private"]),
        plan=rng.choice(["free", "pro", "team", "enterprise"]),
        included_minutes=rng.choice([100, 2000, 3000, 50000]) if billing else None,
        included_basis="billing" if billing else rng.choice(["plan-table", "assumed"]),
        rates=rng.choice(["confirmed", "unconfirmed"]),
        cuts=cuts,
    )
    return doc, text, shows_cut


class CiCostOracleTests(unittest.TestCase):
    def test_the_code_agrees_with_the_oracle_over_random_exports(self):
        rng = random.Random(890)
        seen: set[tuple[str, str | None]] = set()
        for n in range(1500):
            doc, text, static = random_case(rng, rng.random() < 0.5)
            row = ci_row({WORKFLOW_PATH: text}, doc)
            if row.status == checks.ERROR:
                self.fail(f"a valid random export was refused: {row.reason} {doc}")
            runs = doc["workflows"][0]["runs_month"]
            want = oracle(doc, static)
            if runs == 0:
                # No run in the window: the minutes are not measured.
                want_status = (
                    checks.FAIL if (static or doc["cuts"]) else checks.NOT_ASSESSED
                )
                self.assertEqual(row.status, want_status, (n, doc))
                continue
            seen.add((doc["repo_visibility"], want))
            self.assertEqual(row.severity, want, (n, doc, static))
            self.assertEqual(
                row.status, checks.PASS if want is None else checks.FAIL, (n, doc)
            )
            if doc["repo_visibility"] == "public" and not any(
                is_larger(j["sku"]) for j in doc["workflows"][0]["jobs"]
            ):
                self.assertIn(row.severity, ("low", None), n)
            if static or doc["cuts"]:
                self.assertNotEqual(row.status, checks.PASS, n)
        self.assertTrue(
            {
                ("private", "high"),
                ("private", "med"),
                ("private", "low"),
                ("private", None),
                ("public", "low"),
                ("public", None),
            }
            <= seen,
            seen,
        )

    def test_the_band_edges_are_strict(self):
        def one(billed: int, saved: int, included: int, vis: str = "private"):
            doc = export(
                [job("test", "ubuntu-latest", billed, 1)],
                repo_visibility=vis,
                included_minutes=included,
            )
            if saved:
                doc["cuts"] = [
                    {
                        "ref": f"{WORKFLOW_PATH}:1",
                        "job": "test",
                        "runner": "ubuntu-latest",
                        "kind": "no-doc-skip",
                        "minutes_saved_month": saved,
                        "basis": "estimated",
                        "fix": "Skip inside the job.",
                    }
                ]
            return ci_row({WORKFLOW_PATH: CLEAN_WORKFLOW}, doc)

        # 2,000 included: 5% is 100 and 10% is 200.
        self.assertEqual(one(200, 100, 2000).severity, "low")
        self.assertEqual(one(500, 101, 2000).severity, "high")
        self.assertEqual(one(200, 0, 2000).severity, None)
        self.assertEqual(one(201, 0, 2000).severity, "med")
        self.assertEqual(one(201, 0, 2000, "public").severity, None)
        self.assertEqual(one(1, 0, 0).severity, "med")

    def test_a_projected_saving_is_listed_and_never_counted(self):
        doc = export([job("test", "ubuntu-latest", 50, 1)], included_minutes=100)
        doc["cuts"] = [
            {
                "ref": f"{WORKFLOW_PATH}:1",
                "job": "test",
                "runner": "ubuntu-latest",
                "kind": "no-doc-skip",
                "minutes_saved_month": 40,
                "basis": "projected",
                "fix": "Skip inside the job.",
            }
        ]
        row = ci_row({WORKFLOW_PATH: CLEAN_WORKFLOW}, doc)
        # 40 projected minutes would be 40% of 100: High if counted. Usage is 50%: Med.
        self.assertEqual(row.severity, "med")
        report = checks.report([row])["ci_cost"]
        self.assertEqual(
            (report["waste_minutes_month"], report["projected_minutes_month"]), (0, 40)
        )

    def test_a_larger_runner_on_a_public_repo_is_rated_as_a_private_one(self):
        text = workflow_text(["big-linux", "ubuntu-latest"])
        doc = export(
            [job("j0", "big-linux", 50, 1), job("j1", "ubuntu-latest", 500, 1)],
            repo_visibility="public",
            included_minutes=100,
        )
        row = ci_row({WORKFLOW_PATH: text}, doc)
        report = checks.report([row])["ci_cost"]
        # Only the larger runner is billed: 50 x 22/6 = 183.33 of 100 included.
        self.assertEqual(report["billed_minutes_month"], 183.33)
        self.assertEqual(row.severity, "med")

    def cut(
        self,
        job_name: str,
        saved: int,
        kind: str = "no-doc-skip",
        runner: str = "ubuntu-latest",
        **kw: Any,
    ):
        return {
            "ref": f"{WORKFLOW_PATH}:1",
            "job": job_name,
            "runner": runner,
            "kind": kind,
            "minutes_saved_month": saved,
            "basis": "estimated",
            "fix": "Skip inside the job.",
            **kw,
        }

    def public(self, cuts: list[dict[str, Any]]) -> checks.CheckResult:
        doc = export(
            [job("j0", "big-linux", 50, 1), job("j1", "ubuntu-latest", 500, 1)],
            repo_visibility="public",
            included_minutes=100,
        )
        doc["cuts"] = cuts
        return ci_row(
            {WORKFLOW_PATH: workflow_text(["big-linux", "ubuntu-latest"])}, doc
        )

    def test_in_a_public_repo_only_a_saving_on_a_billed_job_is_waste(self):
        # j0 is larger (billed 183.33 of 100 included), j1 is a free standard job.
        free = self.public([self.cut("j1", 400)])
        self.assertEqual(checks.report([free])["ci_cost"]["waste_minutes_month"], 0)
        self.assertEqual(free.severity, "med")  # usage, not waste
        billed = self.public([self.cut("j0", 100, runner="big-linux")])
        self.assertEqual(checks.report([billed])["ci_cost"]["waste_minutes_month"], 100)
        self.assertEqual(billed.severity, "high")  # 100 of 100 included

    def test_a_cut_names_a_job_of_its_workflow_and_saves_no_more_than_it_bills(self):
        refused = {
            "no job": lambda d: d["cuts"][0].pop("job"),
            "no runner": lambda d: d["cuts"][0].pop("runner"),
            "a runner the job does not use": lambda d: d["cuts"][0].update(
                runner="windows-latest"
            ),
            "a job that is not in the workflow": lambda d: d["cuts"][0].update(
                job="zz"
            ),
            "more than its job bills": lambda d: d["cuts"][0].update(
                minutes_saved_month=501
            ),
            "a projected-only kind that is estimated": lambda d: d["cuts"][0].update(
                kind="long-timeout"
            ),
            "a self-hosted runner cut that is measured": lambda d: d["cuts"][0].update(
                kind="self-hosted-runner", basis="measured"
            ),
        }
        for label, fn in refused.items():
            with self.subTest(label):
                doc = export(
                    [job("j0", "ubuntu-latest", 500, 1)], repo_visibility="private"
                )
                doc["cuts"] = [self.cut("j0", 500)]
                fn(doc)
                row = ci_row({WORKFLOW_PATH: workflow_text(["ubuntu-latest"])}, doc)
                self.assertEqual(row.status, checks.ERROR)

    def test_a_saving_on_a_free_leg_of_a_mixed_runner_job_is_no_waste(self):
        # One job on a free standard runner (200 minutes) and a billed larger one
        # (110): a 110-minute saving on the free leg saves nothing that is billed.
        text = workflow_text(["ubuntu-latest|big-linux"])
        doc = export(
            [
                job("j0", "ubuntu-latest", 20, 10),
                job("j0", "big-linux", 3, 10),
            ],
            repo_visibility="public",
            included_minutes=2000,
            runs=10,
        )
        doc["cuts"] = [self.cut("j0", 110)]
        row = ci_row({WORKFLOW_PATH: text}, doc)
        self.assertEqual(row.severity, "low")
        self.assertEqual(checks.report([row])["ci_cost"]["waste_minutes_month"], 0)
        doc["cuts"] = [self.cut("j0", 110, runner="big-linux")]
        row = ci_row({WORKFLOW_PATH: text}, doc)
        self.assertEqual(row.severity, "high")
        self.assertEqual(checks.report([row])["ci_cost"]["waste_minutes_month"], 110)
        # The same saving on both legs is two cuts, one per entry.
        doc["cuts"] = [
            self.cut("j0", 150),
            self.cut("j0", 50, runner="big-linux"),
        ]
        row = ci_row({WORKFLOW_PATH: text}, doc)
        self.assertEqual(checks.report([row])["ci_cost"]["waste_minutes_month"], 50)

    def test_the_minutes_that_stay_billed_once_public_are_the_larger_runner_ones(self):
        text = workflow_text(["ubuntu-latest|big-linux"])
        doc = export(
            [
                job("j0", "ubuntu-latest", 1, 100),
                job("j0", "big-linux", 6, 100),
            ],
            repo_visibility="private",
            runs=100,
        )
        report = checks.report([ci_row({WORKFLOW_PATH: text}, doc)])["ci_cost"]
        # 100 standard and 22/6 x 6 x 100 = 2200 larger: going public saves 100.
        self.assertEqual(report["total_billable_minutes_month"], 2300)
        self.assertEqual(report["larger_runner_minutes_month"], 2200)

    def test_the_judged_cut_kinds_are_accepted_and_two_jobs_may_share_a_line(self):
        doc = export(
            [job("j0", "ubuntu-latest", 500, 1), job("j1", "ubuntu-latest", 500, 1)],
            repo_visibility="private",
        )
        doc["cuts"] = [
            self.cut("j0", 100, "duplicate-version-legs"),
            self.cut("j1", 100, "duplicate-version-legs"),
            self.cut("j0", 50, "long-timeout", basis="projected"),
            self.cut("j1", 50, "self-hosted-runner", basis="projected"),
        ]
        text = workflow_text(["ubuntu-latest", "ubuntu-latest"])
        self.assertNotEqual(ci_row({WORKFLOW_PATH: text}, doc).status, checks.ERROR)
        doc["cuts"].append(self.cut("j0", 10, "duplicate-version-legs"))
        self.assertEqual(ci_row({WORKFLOW_PATH: text}, doc).status, checks.ERROR)

    def test_the_basis_reason_is_never_null_beside_null_minutes(self):
        unparsed = ci_row({WORKFLOW_PATH: "on: [push\n"}, checks.NOT_GIVEN)
        unclear = ci_row(
            {
                WORKFLOW_PATH: "on: push\njobs:\n  a:\n    runs-on: ${{ inputs.os }}\n    steps: []\n"
            },
            checks.NOT_GIVEN,
        )
        for row in (unparsed, unclear):
            data = checks.report([row])["ci_cost"]
            self.assertIsNone(data["total_billable_minutes_month"], row.reason)
            self.assertEqual(data["basis_reason"], row.reason)
        self.assertEqual(unparsed.status, checks.NOT_ASSESSED)
        self.assertEqual(unclear.status, checks.NOT_ASSESSED)

    def test_a_refused_export_is_never_a_pass(self):
        rng = random.Random(7)
        for n in range(200):
            doc, text, _ = random_case(rng, False)
            if not doc["workflows"][0]["jobs"]:
                continue
            doc["workflows"][0]["jobs"][0]["billable_minutes_month"] += 5
            self.assertEqual(ci_row({WORKFLOW_PATH: text}, doc).status, checks.ERROR, n)


class ReconcileTests(unittest.TestCase):
    """The rules quantify over the jobs the code parsed, never over the jobs the
    export reports (verifier round 1)."""

    def refused(self, text: str, doc: dict[str, Any]) -> bool:
        return ci_row({WORKFLOW_PATH: text}, doc).status == checks.ERROR

    def test_every_parsed_job_is_listed_once_and_no_other(self):
        two = workflow_text(["ubuntu-latest", "ubuntu-latest"])
        both = [job("j0", "ubuntu-latest", 2, 2), job("j1", "ubuntu-latest", 2, 2)]
        self.assertFalse(self.refused(two, export(both, runs=2)))
        cases = {
            "a job left out": (two, export(both[:1], runs=2)),
            "no jobs with runs": (CLEAN_WORKFLOW, export([], runs=2)),
            "a job that is not in the workflow": (
                CLEAN_WORKFLOW,
                export([job("nope", "ubuntu-latest", 2, 2)], runs=2),
            ),
            "an extra job": (
                CLEAN_WORKFLOW,
                export(
                    [
                        job("test", "ubuntu-latest", 2, 2),
                        job("j9", "ubuntu-latest", 2, 2),
                    ],
                    runs=2,
                ),
            ),
            "a job twice": (
                CLEAN_WORKFLOW,
                export([job("test", "ubuntu-latest", 2, 2)] * 2, runs=2),
            ),
            "a runner the workflow does not use": (
                CLEAN_WORKFLOW,
                export([job("test", "windows-latest", 2, 2)], runs=2),
            ),
        }
        for label, (text, doc) in cases.items():
            with self.subTest(label):
                self.assertTrue(self.refused(text, doc))

    def test_no_jobs_is_accepted_only_for_no_runs(self):
        self.assertFalse(self.refused(CLEAN_WORKFLOW, export([], runs=0)))

    def test_a_matrix_lists_each_runner_it_uses(self):
        text = (
            "name: ci\non:\n  push:\njobs:\n  t:\n    runs-on: ${{ matrix.os }}\n    timeout-minutes: 5\n"
            "    strategy:\n      matrix:\n        os: [ubuntu-latest, macos-latest]\n    steps:\n      - run: make\n"
        )
        legs = [job("t", "ubuntu-latest", 2, 2), job("t", "macos-latest", 2, 2)]
        self.assertFalse(self.refused(text, export(legs, runs=2)))
        self.assertTrue(self.refused(text, export(legs[:1], runs=2)))
        self.assertTrue(
            self.refused(
                text, export([*legs, job("t", "windows-latest", 2, 2)], runs=2)
            )
        )

    def test_the_os_comes_from_the_parsed_runner_not_from_the_export(self):
        mac = CLEAN_WORKFLOW.replace("ubuntu-latest", "macos-latest")
        # An `os` key is no longer part of the contract.
        stray = job("test", "macos-latest", 5, 100)
        self.assertFalse(self.refused(mac, export([stray], runs=100)))
        self.assertTrue(self.refused(mac, export([{**stray, "os": "linux"}], runs=100)))
        # A macOS runner billed at the Linux rate is refused: the rate is the macOS one.
        cheap = {**stray, "billable_minutes_month": 500}
        self.assertTrue(self.refused(mac, export([cheap], runs=100)))

    def test_the_sku_belongs_to_the_label(self):
        mac = CLEAN_WORKFLOW.replace("ubuntu-latest", "macos-latest")
        # A macOS label billed as a Linux one, or as a larger macOS one, is refused.
        for sku in ("actions_linux", "macos_xl", None, "self-hosted"):
            doc = export([job("test", "macos-latest", 5, 100, sku=sku)], runs=100)
            self.assertTrue(self.refused(mac, doc), sku)
        # A stated rate is no longer part of the export.
        stated = {**job("test", "macos-latest", 5, 100), "multiplier": 0.01}
        self.assertTrue(self.refused(mac, export([stated], runs=100)))
        self.assertTrue(
            self.refused(mac, export([{**stated, "larger_runner": True}], runs=100))
        )

    def test_exact_rates_from_the_billing_page_are_accepted(self):
        # $0.006, $0.010 and $0.062 a minute: Windows 5/3 and macOS 31/3 of Linux.
        win = CLEAN_WORKFLOW.replace("ubuntu-latest", "windows-latest")
        doc = export(
            [
                {
                    **job("test", "windows-latest", 5, 100),
                    "billable_minutes_month": 833.33,
                }
            ],
            runs=100,
        )
        # A Windows runner with no step that needs Windows is a candidate cut; the
        # figure is over 10% of the 2,000 included minutes.
        self.assertEqual(ci_row({WORKFLOW_PATH: win}, doc).severity, "med")
        mac = CLEAN_WORKFLOW.replace("ubuntu-latest", "macos-latest")
        doc = export(
            [
                {
                    **job("test", "macos-latest", 5, 100),
                    "billable_minutes_month": 5166.67,
                }
            ],
            runs=100,
            included_minutes=100000,
        )
        self.assertNotEqual(ci_row({WORKFLOW_PATH: mac}, doc).status, checks.ERROR)


class MatrixLegTests(unittest.TestCase):
    def legs(self, matrix_yaml: str) -> int | None:
        parser = checks.load_helper("yaml_subset.py")
        doc = parser.parse("matrix:\n" + textwrap.indent(matrix_yaml, "  ")).value
        legs = checks.matrix_legs(doc["matrix"])
        return None if legs is None else len(legs)

    def test_the_leg_count_table(self):
        table = {
            "os: [a, b]\nnode: [1, 2, 3]\n": 6,
            "os: [a, b]\nnode: [1, 2, 3]\nexclude:\n  - os: a\n    node: 1\n": 5,
            "os: [a, b]\nexclude:\n  - os: a\n": 1,
            "os: [a, b]\ninclude:\n  - os: c\n": 3,
            "os: [a, b]\ninclude:\n  - os: a\n    extra: x\n": 2,
            "os: [a, b]\ninclude:\n  - extra: x\n": 2,
            "include:\n  - os: a\n  - os: b\n": 2,
            "os: [a]\nnode: [1, 2, 3, 4]\n": 4,
        }
        for text, want in table.items():
            with self.subTest(text):
                self.assertEqual(self.legs(text), want)

    def test_a_matrix_that_is_not_literal_has_no_count(self):
        for text in (
            "os: ${{ fromJSON(inputs.os) }}\n",
            "os: [a, '${{ inputs.x }}']\n",
            "os: a\n",
            "os: []\n",
            "os: [a]\ninclude: ${{ fromJSON(x) }}\n",
            "os: [a]\nexclude:\n  - {}\n",
        ):
            with self.subTest(text):
                self.assertIsNone(self.legs(text))
        self.assertIsNone(checks.matrix_legs("${{ fromJSON(x) }}"))
        self.assertEqual(checks.matrix_legs(None), [{}])

    def test_the_export_legs_must_equal_the_matrix(self):
        text = CLEAN_WORKFLOW.replace(
            "    timeout",
            "    strategy:\n      matrix:\n        node: [18, 20, 22, 24]\n    timeout",
        )
        for legs, refused in ((1, True), (3, True), (4, False), (5, True)):
            doc = export([job("test", "ubuntu-latest", 5, 100, legs=legs)], 100)
            self.assertEqual(
                ci_row({WORKFLOW_PATH: text}, doc).status == checks.ERROR, refused, legs
            )

    def test_a_matrix_with_an_expression_is_not_assessed(self):
        text = CLEAN_WORKFLOW.replace(
            "    timeout",
            "    strategy:\n      matrix:\n        node: ${{ fromJSON(inputs.n) }}\n    timeout",
        )
        for doc in (
            checks.NOT_GIVEN,
            export([job("test", "ubuntu-latest", 5, 100)], 100),
        ):
            self.assertEqual(
                ci_row({WORKFLOW_PATH: text}, doc).status, checks.NOT_ASSESSED
            )

    def test_runner_axis_legs_are_counted_per_label(self):
        text = (
            "name: ci\non:\n  push:\njobs:\n  t:\n    runs-on: ${{ matrix.os }}\n    timeout-minutes: 5\n"
            "    strategy:\n      matrix:\n        os: [ubuntu-latest, macos-latest]\n"
            "        node: [18, 20, 22]\n    steps:\n      - run: make\n"
        )
        good = [
            job("t", "ubuntu-latest", 2, 2, legs=3),
            job("t", "macos-latest", 2, 2, legs=3),
        ]
        self.assertNotEqual(
            ci_row({WORKFLOW_PATH: text}, export(good, 2)).status, checks.ERROR
        )
        for bad in (
            [job("t", "ubuntu-latest", 2, 2), job("t", "macos-latest", 2, 2)],
            [job("t", "ubuntu-latest", 2, 2, legs=3)],
        ):
            self.assertEqual(
                ci_row({WORKFLOW_PATH: text}, export(bad, 2)).status, checks.ERROR
            )


class SkippableJobTests(unittest.TestCase):
    IF = CLEAN_WORKFLOW.replace(
        "    timeout", "    if: github.ref == 'refs/heads/main'\n    timeout"
    )

    def test_a_job_with_no_if_ran_as_often_as_its_workflow(self):
        for jruns, refused in ((100, False), (50, True), (101, True)):
            doc = export([job("test", "ubuntu-latest", 5, jruns)], 100)
            self.assertEqual(
                ci_row({WORKFLOW_PATH: CLEAN_WORKFLOW}, doc).status == checks.ERROR,
                refused,
                jruns,
            )

    def test_a_job_behind_an_if_ran_at_most_as_often(self):
        for jruns, refused in ((0, False), (40, False), (100, False), (101, True)):
            doc = export([job("test", "ubuntu-latest", 5, jruns)], 100)
            self.assertEqual(
                ci_row({WORKFLOW_PATH: self.IF}, doc).status == checks.ERROR,
                refused,
                jruns,
            )

    def test_a_job_that_needs_a_skippable_job_is_skippable_too(self):
        text = (
            "name: ci\non:\n  push:\njobs:\n  a:\n    if: github.ref == 'x'\n    runs-on: ubuntu-latest\n    timeout-minutes: 5\n"
            "    steps:\n      - run: make\n  b:\n    needs: a\n    runs-on: ubuntu-latest\n    timeout-minutes: 5\n    steps:\n      - run: make\n"
        )
        doc = export(
            [job("a", "ubuntu-latest", 5, 10), job("b", "ubuntu-latest", 5, 10)], 100
        )
        self.assertNotEqual(ci_row({WORKFLOW_PATH: text}, doc).status, checks.ERROR)

    def test_the_job_figure_uses_the_jobs_own_runs(self):
        doc = export([job("test", "ubuntu-latest", 5, 40)], 100)
        row = ci_row({WORKFLOW_PATH: self.IF}, doc)
        self.assertEqual(checks.report([row])["ci_cost"]["billed_minutes_month"], 200)
        wrong = export(
            [{**job("test", "ubuntu-latest", 5, 40), "billable_minutes_month": 500}],
            100,
        )
        self.assertEqual(ci_row({WORKFLOW_PATH: self.IF}, wrong).status, checks.ERROR)


class CiCostDecisionTests(unittest.TestCase):
    def doc(self, **fields: Any) -> dict[str, Any]:
        return base_doc(**fields)

    def test_the_decision_table_in_order(self):
        clean, cut = {WORKFLOW_PATH: CLEAN_WORKFLOW}, {WORKFLOW_PATH: CUT_WORKFLOW}
        rows = {
            "no workflow": (
                ci_row({"README.md": "x"}),
                checks.NOT_APPLICABLE,
                "no CI workflows",
            ),
            "no workflow, no export either": (
                ci_row({}),
                checks.NOT_APPLICABLE,
                None,
            ),
            "no export, no cut": (
                ci_row(clean),
                checks.NOT_ASSESSED,
                "Needs X: workflow runs",
            ),
            "no export, a cut": (ci_row(cut), checks.FAIL, None),
            "an export with no run": (
                ci_row(
                    clean,
                    self.doc(
                        workflows=[
                            {**self.doc()["workflows"][0], "runs_month": 0, "jobs": []}
                        ]
                    ),
                ),
                checks.NOT_ASSESSED,
                "Needs X: workflow runs (none in the last 30 days)",
            ),
            "measured, no cut": (ci_row(clean, self.doc()), checks.PASS, None),
            "measured, a static cut": (ci_row(cut, self.doc()), checks.FAIL, None),
            "a null export": (ci_row(clean, None), checks.ERROR, None),
        }
        for label, (row, status, reason) in rows.items():
            with self.subTest(label):
                self.assertEqual(row.status, status)
                if reason:
                    self.assertEqual(row.reason, reason)

    def test_an_unparsed_workflow_is_not_assessed_and_partial_never_a_pass(self):
        anchored = "x: &a 1\non:\n  push:\njobs: {}\n"
        for doc in (checks.NOT_GIVEN, self.doc()):
            row = ci_row({WORKFLOW_PATH: anchored}, doc)
            self.assertEqual(row.status, checks.NOT_ASSESSED)
            self.assertTrue(row.partial and row.model_reads)

    def test_an_export_that_skips_a_workflow_is_refused_even_when_unparsed(self):
        files = {
            WORKFLOW_PATH: CLEAN_WORKFLOW,
            ".github/workflows/b.yml": CLEAN_WORKFLOW,
        }
        self.assertEqual(ci_row(files, self.doc()).status, checks.ERROR)

    def test_the_basis_reasons_are_stated(self):
        row = ci_row(
            {WORKFLOW_PATH: CLEAN_WORKFLOW},
            self.doc(
                included_minutes=None, included_basis="assumed", rates="unconfirmed"
            ),
        )
        reason = checks.report([row])["ci_cost"]["basis_reason"]
        self.assertEqual(
            reason, f"{checks.PLAN_ASSUMED_REASON}; {checks.UNCONFIRMED_RATES_REASON}"
        )
        self.assertEqual(row.status, checks.PASS)

    def test_the_plan_table_supplies_the_included_minutes(self):
        for plan, included in {
            "free": 2000,
            "pro": 3000,
            "team": 3000,
            "enterprise": 50000,
        }.items():
            row = ci_row(
                {WORKFLOW_PATH: CLEAN_WORKFLOW},
                self.doc(plan=plan, included_minutes=None, included_basis="plan-table"),
            )
            self.assertEqual(
                checks.report([row])["ci_cost"]["included_minutes"], included
            )

    def test_a_workflow_in_the_repo_and_no_other_file_is_a_workflow(self):
        for path, workflow in {
            ".github/workflows/a.yaml": True,
            ".github/workflows/sub/a.yml": False,
            "workflows/a.yml": False,
            ".github/actions/a.yml": False,
        }.items():
            row = ci_row({path: CUT_WORKFLOW})
            self.assertEqual(row.status != checks.NOT_APPLICABLE, workflow, path)

    def test_a_fix_recommending_a_path_filter_is_refused_in_every_form(self):
        for fix, refused in {
            "Add on.pull_request.paths to skip docs.": True,
            "Set `paths-ignore` under pull_request.": True,
            "Filter by path on the pull_request trigger.": True,
            "Use `on.push.paths-ignore`.": True,
            "Cancel superseded runs.": False,
            "Add a changed-files check inside the job.": False,
        }.items():
            self.assertEqual(bool(checks.PATHS_ADVICE.search(fix)), refused, fix)


def one_check(files: dict[str, str], check: str, **kw: Any) -> checks.CheckResult:
    repo = checks.Repo.from_files(files)
    if check == "runbook-current":
        # Judged over the code's reading: the row with no model result given.
        return by_id(checks.judged_rows([], repo))[check]
    return by_id(checks.run(repo, **kw))[check]


def judged_na(files: dict[str, str]) -> checks.CheckResult:
    """`runbook-current` when the model judges "no durable state" (BadInput when the
    code found any evidence of state)."""
    entry = {
        "check_id": "runbook-current",
        "status": "not-applicable",
        "reason": "no durable state",
        "refs": None,
        "severity": None,
    }
    rows = checks.judged_rows([entry], checks.Repo.from_files(files))
    return by_id(rows)["runbook-current"]


def awaits_judgment(row: checks.CheckResult) -> bool:
    """The code found no state: not-assessed until the model judges, never NA."""
    return row.status == checks.NOT_ASSESSED and row.reason == checks.NO_STATE_JUDGMENT


GOOD = "a" * 64
PINNED_COMPOSE = (
    "services:\n  app:\n    image: ghcr.io/x/app@sha256:" + GOOD + "\n"
    '    ports:\n      - "8080:8080"\n    healthcheck:\n      test: [CMD, curl, -f, http://localhost/health]\n'
)


DOCKERFILE = "FROM scratch\n"


class ComposeIncludeTests(unittest.TestCase):
    TOP = "include:\n  - infra/db.yaml\nservices:\n  app:\n    build: .\n"

    def test_an_included_file_is_loaded_and_its_services_are_checked(self):
        files = {
            "compose.yaml": self.TOP,
            "Dockerfile": DOCKERFILE,
            "infra/db.yaml": "services:\n  db:\n    image: postgres:16\n",
        }
        got = one_check(files, "version-pinning")
        self.assertEqual(got.status, checks.FAIL)
        self.assertIn("infra/db.yaml", got.detail or "")
        files["infra/db.yaml"] = (
            "services:\n  db:\n    image: postgres@sha256:" + GOOD + "\n"
        )
        self.assertEqual(one_check(files, "version-pinning").status, checks.PASS)

    def test_an_include_that_cannot_be_read_makes_the_check_not_assessed(self):
        for label, files in {
            "missing": {"compose.yaml": self.TOP},
            "interpolated": {
                "compose.yaml": self.TOP.replace("infra/db.yaml", "${DIR}/db.yaml")
            },
            "outside the parser subset": {
                "compose.yaml": self.TOP,
                "infra/db.yaml": "x: !!str 1\nservices:\n  db:\n    image: postgres:16\n",
            },
        }.items():
            for check in ("version-pinning", "runbook-current", "backup-history"):
                with self.subTest(label=label, check=check):
                    self.assertNotIn(
                        one_check(files, check).status,
                        (checks.PASS, checks.NOT_APPLICABLE),
                    )

    def test_the_include_forms(self):
        db = "services:\n  db:\n    image: postgres@sha256:" + GOOD + "\n"
        for include in (
            "include: infra/db.yaml",
            "include:\n  - path: infra/db.yaml",
            "include:\n  - path: [infra/db.yaml]",
        ):
            files = {
                "compose.yaml": include + "\nservices:\n  app:\n    build: .\n",
                "Dockerfile": DOCKERFILE,
                "infra/db.yaml": db,
            }
            self.assertEqual(
                one_check(files, "version-pinning").status, checks.PASS, include
            )

    def test_a_cycle_ends(self):
        files = {
            "compose.yaml": "include:\n  - b.yaml\nservices:\n  a:\n    build: .\n",
            "b.yaml": "include:\n  - compose.yaml\nservices:\n  b:\n    build: .\n",
            "Dockerfile": DOCKERFILE,
        }
        self.assertIn(
            one_check(files, "version-pinning").status,
            (checks.PASS, checks.NOT_ASSESSED),
        )

    def test_extends_takes_the_base_and_its_file_is_read(self):
        base = (
            "services:\n  base:\n    image: ghcr.io/x/a@sha256:"
            + GOOD
            + "\n    healthcheck:\n      test: [CMD, true]\n"
        )
        files = {
            "compose.yaml": 'services:\n  web:\n    extends:\n      file: common.yaml\n      service: base\n    ports:\n      - "80:80"\n',
            "common.yaml": base,
        }
        # `extends` is not followed: the service is UNKNOWN, never a pass.
        got = one_check(files, "version-pinning")
        self.assertEqual(got.status, checks.NOT_ASSESSED)
        self.assertIn("extends", got.reason or "")
        for broken in (
            {"compose.yaml": files["compose.yaml"]},
            {**files, "common.yaml": "services:\n  other:\n    image: x\n"},
            {
                **files,
                "compose.yaml": files["compose.yaml"].replace("common.yaml", "${F}"),
            },
        ):
            self.assertNotIn(
                one_check(broken, "version-pinning").status,
                (checks.PASS, checks.NOT_APPLICABLE),
            )

    def test_a_same_file_extends_resolves(self):
        text = (
            "services:\n  base:\n    image: ghcr.io/x/a@sha256:"
            + GOOD
            + "\n    healthcheck:\n      test: [CMD, true]\n"
            '  web:\n    extends: base\n    ports:\n      - "80:80"\n'
        )
        self.assertEqual(
            one_check({"compose.yaml": text}, "version-pinning").status,
            checks.NOT_ASSESSED,
        )


class DockerfileArgTests(unittest.TestCase):
    def pin(self, dockerfile: str) -> checks.CheckResult:
        return one_check({"Dockerfile": dockerfile}, "version-pinning")

    def test_an_arg_default_is_substituted_before_it_is_judged(self):
        self.assertEqual(
            self.pin("ARG BASE=node:20\nFROM ${BASE}\n").status, checks.FAIL
        )
        self.assertEqual(
            self.pin(f"ARG BASE=node:20@sha256:{GOOD}\nFROM $BASE\n").status,
            checks.PASS,
        )
        self.assertEqual(self.pin("FROM ${BASE:-node:20}\n").status, checks.FAIL)

    def test_an_arg_with_no_literal_default_is_not_assessed(self):
        for text in (
            "ARG BASE\nFROM ${BASE}\n",
            "FROM ${BASE}\n",
            "ARG A=${B}\nFROM ${A}\n",
            "FROM --platform=$BUILDPLATFORM ${IMG} AS b\n",
        ):
            got = self.pin(text)
            self.assertEqual(got.status, checks.NOT_ASSESSED, text)
            self.assertTrue(got.model_reads)

    def test_a_compose_image_with_an_interpolation_is_not_assessed(self):
        text = "services:\n  a:\n    image: ${IMAGE}\n"
        self.assertEqual(
            one_check({"compose.yaml": text}, "version-pinning").status,
            checks.NOT_ASSESSED,
        )


class UnsupportedConstructTests(unittest.TestCase):
    """Property: a workflow, Compose file, Dockerfile or source file perturbed with
    a construct the checks do not understand is never a pass or not-applicable
    (verifier round 2: a guess is never evidence)."""

    GOOD_STATUS = (checks.PASS, checks.NOT_APPLICABLE)

    WORKFLOW_PERTURBATIONS = (
        lambda t: t.replace("runs-on: ubuntu-latest", "runs-on: ${{ inputs.runner }}"),
        lambda t: t.replace(
            "runs-on: ubuntu-latest", "runs-on:\n      group: big\n      labels: x"
        ),
        lambda t: t.replace(
            "runs-on: ubuntu-latest", "runs-on: [ubuntu-latest, macos-latest]"
        ),
        lambda t: t.replace("runs-on: ubuntu-latest", "runs-on: gpu-box"),
        lambda t: t.replace("runs-on: ubuntu-latest", "runs-on: ubuntu-18.04"),
        lambda t: t.replace(
            "    timeout", "    strategy: ${{ fromJSON(inputs.s) }}\n    timeout"
        ),
        lambda t: t.replace(
            "    timeout",
            "    strategy:\n      matrix: ${{ fromJSON(x) }}\n    timeout",
        ),
        lambda t: t.replace(
            "    timeout",
            "    strategy:\n      matrix:\n        n: ${{ fromJSON(x) }}\n    timeout",
        ),
        lambda t: t.replace(
            "    runs-on: ubuntu-latest\n",
            "    uses: org/r/.github/workflows/w.yml@v1\n",
        ),
        lambda t: (
            t + "  extra:\n    runs-on: ${{ vars.R }}\n    steps:\n      - run: x\n"
        ),
    )

    def test_a_workflow_with_an_unsupported_construct_is_never_a_pass(self):
        rng = random.Random(97)
        for n in range(150):
            text = CLEAN_WORKFLOW
            picks = rng.sample(self.WORKFLOW_PERTURBATIONS, rng.randint(1, 3))
            for p in picks:
                text = p(text)
            for doc in (
                checks.NOT_GIVEN,
                export([job("test", "ubuntu-latest", 5, 100)], 100),
            ):
                with self.subTest(n=n):
                    status = ci_row({WORKFLOW_PATH: text}, doc).status
                    self.assertNotIn(status, self.GOOD_STATUS)

    COMPOSE_PERTURBATIONS = (
        lambda t: "include:\n  - missing.yaml\n" + t,
        lambda t: "include:\n  - ${DIR}/x.yaml\n" + t,
        lambda t: t.replace(
            "    ports:",
            "    extends:\n      file: nowhere.yaml\n      service: s\n    ports:",
        ),
        lambda t: t.replace("    ports:", "    extends: ghost\n    ports:"),
        lambda t: t.replace("@sha256:" + GOOD, ":${TAG}"),
        lambda t: t.replace("    ports:", "    restart: !!str always\n    ports:"),
    )

    def test_a_compose_file_with_an_unsupported_construct_is_never_a_pass(self):
        rng = random.Random(98)
        perturbations = list(enumerate(self.COMPOSE_PERTURBATIONS))
        for n in range(80):
            picks = rng.sample(perturbations, rng.randint(1, 3))
            text = PINNED_COMPOSE
            for _, p in picks:
                text = p(text)
            files = {"compose.yaml": text, "README.md": "# x\n"}
            with self.subTest(n=n):
                got = one_check(files, "version-pinning")
                self.assertNotIn(got.status, self.GOOD_STATUS)

    DOCKERFILE_PERTURBATIONS = (
        lambda t: t.replace("FROM ", "ARG IMG\nFROM ${IMG}\nFROM "),
        lambda t: "FROM ${BASE}\n" + t,
        lambda t: t.replace(
            "FROM ", "FROM --platform=$BUILDPLATFORM ${IMG} AS b\nFROM "
        ),
    )

    def test_a_dockerfile_with_an_unsupported_construct_is_never_a_pass(self):
        rng = random.Random(99)
        for n in range(40):
            text = f"FROM node:20@sha256:{GOOD}\n"
            for p in rng.sample(self.DOCKERFILE_PERTURBATIONS, rng.randint(1, 3)):
                text = p(text)
            with self.subTest(n=n):
                got = one_check({"Dockerfile": text}, "version-pinning")
                self.assertNotIn(got.status, self.GOOD_STATUS)


class UnparsedFileTests(unittest.TestCase):
    """A file the parser could not read never yields `not-applicable`."""

    TAGGED = "x-a: !!str y\nservices:\n  s:\n    image: x\n"

    def row(self, check: str, files: dict[str, str]) -> checks.CheckResult:
        return one_check(files, check)

    def test_an_unparsed_compose_file_is_not_assessed_by_every_check_that_reads_it(
        self,
    ):
        files = {"docker-compose.yml": self.TAGGED}
        for check in (
            "version-pinning",
            "runbook-current",
            "backup-history",
            "restore-evidence",
        ):
            with self.subTest(check):
                got = self.row(check, files)
                self.assertEqual(got.status, checks.NOT_ASSESSED)
                self.assertTrue(got.model_reads)
                self.assertIn("not parsed", got.reason or "")

    def test_a_json_iac_file_is_not_assessed_where_state_is_read_from_text(self):
        files = {"main.tf.json": "{}"}
        for check in ("runbook-current", "backup-history", "restore-evidence"):
            with self.subTest(check):
                self.assertEqual(self.row(check, files).status, checks.NOT_ASSESSED)

    def test_what_was_parsed_still_decides(self):
        files = {
            "docker-compose.yml": "services:\n  s:\n    image: x\n",
            "a.tf": 'resource "x_volume" "v" {}\n',
        }
        self.assertEqual(self.row("backup-history", files).status, checks.NOT_ASSESSED)
        self.assertEqual(
            self.row("backup-history", files).reason, checks.COLLECTOR_REASON
        )
        self.assertEqual(
            self.row("backup-history", {"README.md": "x"}).status, checks.NOT_APPLICABLE
        )


class StaticCutTests(unittest.TestCase):
    def kinds(self, text: str) -> list[str]:
        wf = checks.load_workflows(checks.Repo.from_files({WORKFLOW_PATH: text}))[0]
        self.assertTrue(wf.parsed, wf.reason)
        return [c.kind for c in checks.static_cuts(wf)]

    def test_each_kind_is_found_with_a_line_and_no_path_filter_is_ever_suggested(self):
        cases = {
            "os-matrix": "on: push\njobs:\n  t:\n    runs-on: ${{ matrix.os }}\n    timeout-minutes: 5\n    strategy:\n      matrix:\n        os: [ubuntu-latest, macos-latest]\n    steps:\n      - run: make\n",
            "heavy-runner": "on: push\njobs:\n  t:\n    runs-on: macos-latest\n    timeout-minutes: 5\n    steps:\n      - run: make lint\n",
            "no-concurrency": CUT_WORKFLOW,
            "no-cache": "on: push\njobs:\n  t:\n    runs-on: ubuntu-latest\n    timeout-minutes: 5\n    steps:\n      - uses: actions/setup-node@v4\n      - run: npm ci\n",
            "frequent-schedule": "on:\n  schedule:\n    - cron: '*/15 * * * *'\njobs:\n  t:\n    runs-on: ubuntu-latest\n    timeout-minutes: 5\n    steps:\n      - run: make\n",
            "no-timeout": "on: push\njobs:\n  t:\n    runs-on: ubuntu-latest\n    steps:\n      - run: make\n",
            "artifact-retention": "on: push\njobs:\n  t:\n    runs-on: ubuntu-latest\n    timeout-minutes: 5\n    steps:\n      - uses: actions/upload-artifact@v4\n        with:\n          name: x\n",
        }
        for kind, text in cases.items():
            with self.subTest(kind):
                self.assertIn(kind, self.kinds(text))
                self.assertIn(kind, checks.STATIC_CUT_KINDS)
        self.assertEqual(self.kinds(CLEAN_WORKFLOW), [])

    def test_an_os_named_only_in_an_exclude_is_not_an_os_matrix(self):
        def text(extra: str) -> str:
            return (
                "on: push\njobs:\n  t:\n    runs-on: ${{ matrix.os }}\n"
                "    timeout-minutes: 5\n    strategy:\n      matrix:\n"
                "        os: [ubuntu-latest, ubuntu-22.04]\n"
                + extra
                + "    steps:\n      - run: make\n"
            )

        exclude = "        exclude:\n          - os: windows-latest\n"
        include = "        include:\n          - os: windows-latest\n"
        self.assertNotIn("os-matrix", self.kinds(text(exclude)))
        self.assertIn("os-matrix", self.kinds(text(include)))

    def test_a_cut_cites_the_line_of_its_own_job(self):
        # The job is a quoted key with a comment after it, and a key of the same
        # name stands earlier in the file.
        wf = (
            "name: x\n"  # 1
            "env:\n"  # 2
            "  build: yes\n"  # 3
            "on: push\n"  # 4
            "jobs:\n"  # 5
            "  other:\n"  # 6
            "    runs-on: ubuntu-latest\n"  # 7
            "    timeout-minutes: 5\n"  # 8
            "    steps:\n"  # 9
            "      - run: make\n"  # 10
            '  "build": # the heavy one\n'  # 11
            "    runs-on: macos-latest\n"  # 12
            "    timeout-minutes: 5\n"  # 13
            "    steps:\n"  # 14
            "      - run: make lint\n"  # 15
        )
        parsed = checks.load_workflows(checks.Repo.from_files({WORKFLOW_PATH: wf}))[0]
        self.assertTrue(parsed.parsed, parsed.reason)
        cuts = {c.kind: c.line for c in checks.static_cuts(parsed)}
        self.assertEqual(cuts["heavy-runner"], 12)

    def test_what_is_not_a_cut(self):
        quiet = {
            "one OS family": "on: push\njobs:\n  t:\n    runs-on: ${{ matrix.os }}\n    timeout-minutes: 5\n    strategy:\n      matrix:\n        os: [ubuntu-22.04, ubuntu-latest]\n    steps:\n      - run: make\n",
            "a macOS step that needs macOS": "on: push\njobs:\n  t:\n    runs-on: macos-latest\n    timeout-minutes: 5\n    steps:\n      - run: xcodebuild test\n",
            "a cancelling concurrency group": CUT_WORKFLOW.replace(
                "jobs:", "concurrency:\n  group: ci\n  cancel-in-progress: true\njobs:"
            ),
            "a cache": "on: push\njobs:\n  t:\n    runs-on: ubuntu-latest\n    timeout-minutes: 5\n    steps:\n      - uses: actions/setup-node@v4\n        with:\n          cache: npm\n",
            "a daily schedule": "on:\n  schedule:\n    - cron: '0 3 * * *'\njobs:\n  t:\n    runs-on: ubuntu-latest\n    timeout-minutes: 5\n    steps:\n      - run: make\n",
            "retention of 14 days": "on: push\njobs:\n  t:\n    runs-on: ubuntu-latest\n    timeout-minutes: 5\n    steps:\n      - uses: actions/upload-artifact@v4\n        with:\n          retention-days: 14\n",
        }
        for label, text in quiet.items():
            with self.subTest(label):
                self.assertEqual(self.kinds(text), [])

    def test_cron_runs_a_day(self):
        table = {
            "0 3 * * *": 1,
            "*/30 * * * *": 48,
            "0 * * * *": 24,
            "0 */6 * * *": 4,
            "15,45 9 * * 1-5": 2,
            "5/20 0 * * *": 3,
            "0 0-2 * * *": 3,
            "* * * * *": 1440,
            "0 3 * * 1": 1,
            "60 * * * *": None,
            "*/0 * * * *": None,
            "0 24 * * *": None,
            "0 3 * *": None,
            "a b c d e": None,
            "5-1 * * * *": None,
            "": None,
            "０ 3 * * *": None,
        }
        for expr, want in table.items():
            with self.subTest(expr):
                self.assertEqual(checks.cron_runs_per_day(expr), want)


class RunbookTests(unittest.TestCase):
    def run_one(self, check: str, files: dict[str, str]) -> checks.CheckResult:
        """The code's own reading, before the model has judged the runbook."""
        repo = checks.Repo.from_files(files)
        return checks.runbook_current(repo, checks.load_compose(repo))

    def test_runbooks(self):
        compose = {
            "docker-compose.yml": "services:\n  a:\n    image: x\n    volumes:\n      - data:/d\nvolumes:\n  data: {}\n"
        }
        readme = "# x\nSee [the runbook](docs/runbook.md).\n"
        cases = {
            "present, linked, paths exist": (
                {
                    **compose,
                    "README.md": readme,
                    "docs/runbook.md": "Restore `docker-compose.yml`.\n",
                },
                checks.PASS,
                None,
            ),
            "a link to the runbook through another doc": (
                {
                    **compose,
                    "README.md": "[ops](docs/ops.md)\n",
                    "docs/ops.md": "[r](runbook.md)\n",
                    "docs/runbook.md": "x\n",
                },
                checks.PASS,
                None,
            ),
            "no runbook": ({**compose, "README.md": "x\n"}, checks.FAIL, "med"),
            "a path that is not tracked": (
                {
                    **compose,
                    "README.md": readme,
                    "docs/runbook.md": "Run `scripts/restore.sh`.\n",
                },
                checks.FAIL,
                "med",
            ),
            "a path relative to the runbook": (
                {
                    **compose,
                    "README.md": readme,
                    "docs/runbook.md": "Run `restore.sh`.\n",
                    "docs/restore.sh": "x",
                },
                checks.PASS,
                None,
            ),
            "a directory that is tracked": (
                {
                    **compose,
                    "README.md": readme,
                    "docs/runbook.md": "See `ops/`.\n",
                    "ops/a.sh": "x",
                },
                checks.PASS,
                None,
            ),
            "not reachable from the README": (
                {**compose, "README.md": "x\n", "docs/runbook.md": "x\n"},
                checks.FAIL,
                "low",
            ),
            "reachable only through a link outside the repo": (
                {
                    **compose,
                    "README.md": "[r](https://example.invalid/docs/runbook.md)\n",
                    "docs/runbook.md": "x\n",
                },
                checks.FAIL,
                "low",
            ),
            "a missing path beats the link": (
                {**compose, "README.md": "x\n", "docs/runbook.md": "`gone/x.sh`\n"},
                checks.FAIL,
                "med",
            ),
            "a restore doc is a runbook": (
                {**compose, "README.md": "[r](RESTORE.md)\n", "RESTORE.md": "x\n"},
                checks.PASS,
                None,
            ),
            "no durable state": (
                {"docker-compose.yml": "services:\n  a:\n    image: x\n"},
                checks.NOT_ASSESSED,
                None,
            ),
        }
        for label, (files, status, severity) in cases.items():
            with self.subTest(label):
                got = self.run_one("runbook-current", files)
                self.assertEqual(got.status, status)
                if status == checks.FAIL:
                    self.assertEqual(got.severity, severity)

    def test_state_evidence_decides_between_awaiting_judgment_not_assessed_and_fail(
        self,
    ):
        self.assertTrue(awaits_judgment(one_check({"README.md": "x"}, R_)))
        self.assertEqual(judged_na({"README.md": "x"}).status, checks.NOT_APPLICABLE)
        got = one_check(
            {"docker-compose.yml": "services:\n  a:\n    image: postgres:16\n"}, R_
        )
        self.assertEqual(got.status, checks.NOT_ASSESSED)
        self.assertIn("state not confirmed: docker-compose.yml", got.reason or "")
        got = one_check(
            {
                "docker-compose.yml": "services:\n  a:\n    image: x\n    volumes:\n      - d:/d\nvolumes:\n  d: {}\n"
            },
            R_,
        )
        self.assertEqual((got.status, got.severity), (checks.FAIL, "med"))
        self.assertEqual(one_check({"x.tf.json": "{}"}, R_).status, checks.NOT_ASSESSED)


# ----------------------------------------------------- runner labels and rates (T6)

LABELS = {
    # The labels GitHub fixes, with the SKU each bills as (supported-runners and
    # larger-runners tables, read 2026-12-18), written here, not read from checks.py.
    "ubuntu-latest": "actions_linux", "ubuntu-26.04": "actions_linux",
    "ubuntu-24.04": "actions_linux", "ubuntu-22.04": "actions_linux",
    "ubuntu-26.04-arm": "actions_linux_arm", "ubuntu-24.04-arm": "actions_linux_arm",
    "ubuntu-22.04-arm": "actions_linux_arm", "ubuntu-slim": "actions_linux_slim",
    "windows-latest": "actions_windows", "windows-2025": "actions_windows",
    "windows-2025-vs2026": "actions_windows", "windows-2022": "actions_windows",
    "windows-11-arm": "actions_windows_arm", "windows-11-vs2026-arm": "actions_windows_arm",
    "macos-latest": "actions_macos", "macos-26": "actions_macos", "macos-15": "actions_macos",
    "macos-26-intel": "actions_macos", "macos-15-intel": "actions_macos",
    "macos-latest-large": "macos_l", "macos-26-large": "macos_l", "macos-15-large": "macos_l",
    "macos-latest-xlarge": "macos_xl", "macos-26-xlarge": "macos_xl",
    "macos-15-xlarge": "macos_xl",
    "xcode-27": "actions_macos", "xcode-27-xlarge": "macos_xl",
}  # fmt: skip


class RateTests(unittest.TestCase):
    """The pinned rate and label tables, and the export's `sku` (T6)."""

    def row(
        self,
        runner: str,
        sku: Any = UNSET,
        *,
        vis: str = "private",
        runs: int = 100,
        **fields: Any,
    ):
        text = CLEAN_WORKFLOW.replace("ubuntu-latest", runner)
        use = (LABELS.get(runner) or SKU_OF.get(runner)) if sku is UNSET else sku
        rate = Fraction(checks.RATES[use], 6) if use in checks.RATES else Fraction(0)
        one = {
            **job("test", "ubuntu-latest", 5, runs),
            "runner": runner,
            "sku": use,
            "billable_minutes_month": round(float(5 * rate * runs), 2),
        }
        return ci_row(
            {WORKFLOW_PATH: text}, export([one], runs, repo_visibility=vis, **fields)
        )

    def test_every_label_maps_to_a_priced_sku(self):
        self.assertEqual(checks.LABEL_SKU, LABELS)
        for sku in checks.LABEL_SKU.values():
            self.assertIn(sku, checks.RATES)
        self.assertTrue(checks.STANDARD_SKUS <= set(checks.RATES))
        self.assertEqual(
            checks.STANDARD_SKUS, {s for s in checks.RATES if s.startswith("actions_")}
        )

    def test_the_multipliers_are_the_rates_over_the_linux_rate(self):
        for sku, want in {
            "actions_linux": Fraction(1),
            "actions_windows": Fraction(5, 3),
            "actions_macos": Fraction(31, 3),
            "macos_l": Fraction(77, 6),
            "macos_xl": Fraction(17),
            "linux_2_core_arm": Fraction(5, 6),
            "windows_2_core_arm": Fraction(4, 3),
        }.items():
            self.assertEqual(Fraction(checks.RATES[sku], 6), want, sku)

    def test_a_label_is_matched_whole_and_case_insensitively(self):
        self.assertEqual(checks.resolve_label("MACOS-LATEST"), "actions_macos")
        self.assertEqual(checks.resolve_label("self-hosted"), "self-hosted")
        for label in (
            "macos-latest-xlarge-x",
            "my-ubuntu-latest",
            "ubuntu",
            "ubuntu-latest ",
            "macos-13",
            "macos-14",
            "ubuntu-20.04",
            "ubuntu-latest-16-cores",
        ):
            self.assertIsNone(checks.resolve_label(label), label)

    def test_an_unknown_label_with_no_sku_is_not_assessed_and_names_the_label(self):
        for label in ("macos-13", "my-runners", "ubuntu-20.04", "big-linux"):
            row = self.row(label, None)
            self.assertEqual(row.status, checks.NOT_ASSESSED, label)
            self.assertEqual(row.reason, f"{checks.SKU_REASON} {label}")
            self.assertTrue(
                (row.reason or "").startswith("Needs X: billing SKU for runner label")
            )
            data = row.data or {}
            self.assertIsNone(data["total_billable_minutes_month"])
            self.assertTrue(data["table"])
        # With no export an unknown label changes nothing.
        text = CLEAN_WORKFLOW.replace("ubuntu-latest", "macos-13")
        self.assertEqual(
            ci_row({WORKFLOW_PATH: text}).status, checks.FAIL
        )  # its static cut
        self.assertEqual(
            ci_row(
                {WORKFLOW_PATH: CLEAN_WORKFLOW.replace("ubuntu-latest", "my-runners")}
            ).status,
            checks.NOT_ASSESSED,
        )

    def test_an_unknown_label_takes_the_sku_the_billing_report_names(self):
        row = self.row("big-linux", "linux_8_core")
        self.assertEqual(row.status, checks.FAIL)  # 5 x 22/6 x 100 = 1,833.33: over 10%
        self.assertEqual(
            checks.report([row])["ci_cost"]["billed_minutes_month"], 1833.33
        )
        self.assertEqual(self.row("big-linux", "self-hosted").status, checks.PASS)

    def test_a_sku_outside_the_table_or_not_the_labels_is_refused(self):
        self.assertEqual(self.row("big-linux", "zz_32_core").status, checks.ERROR)
        self.assertEqual(self.row("macos-latest", "actions_linux").status, checks.ERROR)
        self.assertEqual(
            self.row("macos-latest-xlarge", "actions_macos").status, checks.ERROR
        )
        self.assertEqual(self.row("ubuntu-latest", "self-hosted").status, checks.ERROR)
        self.assertEqual(self.row("self-hosted", "actions_linux").status, checks.ERROR)

    def test_rates_states(self):
        self.assertEqual(self.row("ubuntu-latest", rates="bogus").status, checks.ERROR)
        self.assertEqual(self.row("ubuntu-latest", rates=None).status, checks.ERROR)
        changed = self.row("ubuntu-latest", rates="changed")
        self.assertEqual(
            (changed.status, changed.reason),
            (checks.NOT_ASSESSED, checks.RATES_CHANGED_REASON),
        )
        unconfirmed = self.row("ubuntu-latest", rates="unconfirmed", runs=2)
        self.assertEqual(unconfirmed.status, checks.PASS)
        self.assertEqual(
            checks.report([unconfirmed])["ci_cost"]["basis_reason"],
            checks.UNCONFIRMED_RATES_REASON,
        )

    def test_a_public_repo_is_capped_unless_a_larger_runner_is_used(self):
        # Standard runners only: free, capped at Low however many minutes.
        std = self.row("windows-latest", vis="public", runs=10000)
        self.assertEqual(std.severity, "low")
        self.assertEqual(checks.report([std])["ci_cost"]["billed_minutes_month"], 0)
        # A macOS xlarge runner is billed on a public repo at 17x: 5 x 17 x 100.
        big = self.row("macos-latest-xlarge", vis="public")
        report = checks.report([big])["ci_cost"]
        self.assertEqual(report["billed_minutes_month"], 8500)
        self.assertIn(big.severity, ("med", "high"))

    def test_self_hosted_is_billed_zero_only_when_named_so(self):
        text = CLEAN_WORKFLOW.replace("ubuntu-latest", "[self-hosted, linux, x64]")
        doc = export([job("test", "self-hosted", 5, 100)], 100)
        row = ci_row({WORKFLOW_PATH: text}, doc)
        self.assertEqual(row.status, checks.PASS)
        self.assertEqual(checks.report([row])["ci_cost"]["billed_minutes_month"], 0)
        claimed = {**job("test", "self-hosted", 5, 100), "billable_minutes_month": 500}
        self.assertEqual(
            ci_row({WORKFLOW_PATH: text}, export([claimed], 100)).status, checks.ERROR
        )

    def test_a_label_list_without_self_hosted_is_not_assessed(self):
        text = CLEAN_WORKFLOW.replace("ubuntu-latest", "[macos-latest, ubuntu-latest]")
        row = ci_row(
            {WORKFLOW_PATH: text}, export([job("test", "macos-latest", 5, 100)], 100)
        )
        self.assertEqual(row.status, checks.NOT_ASSESSED)

    def test_an_unrated_job_must_bill_nothing(self):
        text = CLEAN_WORKFLOW.replace("ubuntu-latest", "big-linux")
        bad = {
            **job("test", "big-linux", 5, 100, sku=None),
            "billable_minutes_month": 50,
        }
        self.assertEqual(
            ci_row({WORKFLOW_PATH: text}, export([bad], 100)).status, checks.ERROR
        )

    def test_an_expression_is_not_assessed(self):
        for expr in (
            "${{ github.event_name == 'push' && 'macos-latest' || 'ubuntu-latest' }}",
            "${{ inputs.runner }}",
            "${{ matrix.os }}",  # no matrix at all
        ):
            text = CLEAN_WORKFLOW.replace("ubuntu-latest", expr)
            for doc in (
                checks.NOT_GIVEN,
                export([job("test", "ubuntu-latest", 1, 100)], 100),
            ):
                row = ci_row({WORKFLOW_PATH: text}, doc)
                self.assertEqual(row.status, checks.NOT_ASSESSED, expr)
                self.assertTrue(row.model_reads and row.partial)

    def test_a_reusable_workflow_job_is_not_assessed(self):
        text = "name: ci\non:\n  push:\njobs:\n  call:\n    uses: org/repo/.github/workflows/build.yml@v1\n"
        for doc in (
            checks.NOT_GIVEN,
            export([job("call", "ubuntu-latest", 1, 100)], 100),
        ):
            self.assertEqual(
                ci_row({WORKFLOW_PATH: text}, doc).status, checks.NOT_ASSESSED
            )


# ----------------------------------------------------------- T3: member tables

G, B, U = checks.GOOD, checks.BAD, checks.UNKNOWN
SHA = "a" * 40
H64 = "b" * 64


class NpmTableTests(unittest.TestCase):
    TABLE: ClassVar[dict[Any, str]] = {
        # node-semver README, "Range Grammar" and "Advanced Range Syntax"
        "1.2.3": G, "^1.2.3": G, "~1.2.3": G, "~>1.2": G, "1.2.x": G, "1.x": G, "1": G,
        "1.2.3 - 2.3.4": G, ">=1.2.3 <2.0.0": G, ">=1.2.7 <1.3.0": G, "^0.4.1": G,
        "^1.2.3 || ^2": G, "1.2.7 || >=1.2.9 <2.0.0": G, "<2": G,
        "": B, "*": B, "x": B, "X": B, "latest": B, "next": B, "beta": B,
        ">=1.2.3": B, ">1": B, ">= 2": B, "^1 || >=3": B, "1.2.3 - *": B, "1.2.3 || *": B,
        # non-ranges
        "workspace:*": G, "file:../x": G, "link:./x": G, "./local": G, "../x": G,
        "npm:left-pad@^1": G, "npm:@s/p@1.2.3": G, "npm:left-pad@*": B, "npm:p@latest": B,
        f"github:u/r#{SHA}": G, f"u/r#{SHA}": G, f"git+https://x/y.git#{SHA}": G,
        "github:u/r#semver:^1": G, "github:u/r#semver:*": B,
        "github:u/r": B, "github:u/r#main": B, "git+https://x/y.git#v1.2.3": B,
        "git+ssh://git@x/y.git": B,
        "https://x/y.tgz": U, "http://x/y.tgz": U, "catalog:": U, "catalog:default": U,
        "npm:left-pad": U, "^": U, "<1 >2 foo!": U, "~/x": U,
    }  # fmt: skip

    def test_the_table(self):
        for spec, want in self.TABLE.items():
            with self.subTest(spec=spec):
                self.assertEqual(checks.npm_state(spec)[0], want)

    def test_a_value_that_is_not_a_string_is_unknown(self):
        for spec in (5, None, True, ["^1"], {"a": 1}):
            self.assertEqual(checks.npm_state(spec)[0], U, spec)


class PepTableTests(unittest.TestCase):
    def member(self, line: str) -> checks.Member:
        return checks.pep508_member("r.txt", line, line)

    def test_pep_508_lines(self):
        table = {
            "requests==2.31.0": G, "requests===2.31.0": G, "requests~=2.31": G,
            "requests<3": G, "requests<=2.9": G, "requests>=2,<3": G, "Flask==2.*": G,
            "requests (>=2,<3)": G, "requests[security]==2.31 ; python_version<'3.12'": G,
            f"name @ git+https://x/y.git@{SHA}": G,
            "requests": B, "requests>=2": B, "requests>2": B, "requests!=2.0": B,
            "requests>=2,!=2.5": B, "name @ git+https://x/y.git": B,
            "name @ git+https://x/y.git@main": B,
            "name @ https://x/y.whl": U, "name @ file:///x": U, "requests==": U,
            "not a requirement!": U, "requests ~ 2": U, "-x": U,
        }  # fmt: skip
        for line, want in table.items():
            with self.subTest(line=line):
                self.assertEqual(self.member(line).state, want)

    def test_exact_pins(self):
        for line, exact in {
            "a==1": True,
            "a===1": True,
            "a==1.*": False,
            "a~=1.0": False,
            "a<2": False,
        }.items():
            self.assertEqual(self.member(line).exact, exact, line)

    def read(self, text: str, **extra: str) -> list[str]:
        repo = checks.Repo.from_files({"requirements.txt": text, **extra})
        return [
            m.state for m in checks.read_requirements(repo, "requirements.txt", text)
        ]

    def test_the_requirements_file_format(self):
        # pip's requirements file format: comments, continuations, options.
        self.assertEqual(self.read("# c\n\nflask==2 # web\nrequests>=2\n"), [G, B])
        self.assertEqual(
            self.read("flask==2 \\\n   --hash=sha256:abc \\\n   --hash=sha256:def\n"),
            [G],
        )
        self.assertEqual(self.read("flask \\\n  >=2\n"), [B])
        for ignored in (
            "--index-url https://x.invalid/s", "-i https://x.invalid/s", "--extra-index-url=https://x.invalid/s",
            "-f https://x.invalid/w", "--find-links https://x.invalid/w", "--no-binary :all:",
            "--only-binary :all:", "--pre", "--prefer-binary", "--trusted-host x.invalid",
            "--require-hashes",
        ):  # fmt: skip
            self.assertEqual(self.read(ignored + "\nflask==2\n"), [G], ignored)
        for unread in (
            "--zz",
            "--use-feature=x",
            "--no-index",
            "-r",
            "-e",
            "-r other.txt",
            "-c c.txt",
            "zz-unknown ??",
        ):
            self.assertIn(U, self.read(unread + "\nflask==2\n"), unread)
        # `-r` to a tracked requirements file is that file's own member.
        self.assertEqual(
            self.read("-r base.txt\n", **{"base.txt": "flask==2\nrequests==2\n"}), [G]
        )
        self.assertEqual(self.read("-e .\n"), [G])  # the directory holds tracked files
        self.assertEqual(self.read("-e ./nothere\n"), [U])
        self.assertEqual(self.read("-e git+https://x/y.git#egg=y\n"), [B])
        self.assertEqual(self.read(f"-e git+https://x/y.git@{SHA}#egg=y\n"), [G])
        self.assertEqual(self.read("./libs/x\n", **{"libs/x/setup.py": ""}), [G])

    def test_a_requirement_marker_is_valid_or_unknown(self):
        cases = {
            'flask==2; python_version<"3.8"': checks.PASS,
            "flask==2; sys_platform == 'win32' and (os_name == 'nt' or extra == 'x')": checks.PASS,
            "flask==2; zz == '1'": checks.NOT_ASSESSED,
            "flask==2; python_version <": checks.NOT_ASSESSED,
            'flask==2; python_version<"3" and': checks.NOT_ASSESSED,
            "flask==2; (python_version<'3'": checks.NOT_ASSESSED,
        }
        for line, want in cases.items():
            with self.subTest(line=line):
                self.assertEqual(
                    direct({"requirements.txt": line + "\n"}, U_).status, want
                )


class CargoTableTests(unittest.TestCase):
    def test_cargo_requirements(self):
        # doc.rust-lang.org/cargo "Specifying dependencies"
        table = {
            "1.2.3": G, "^1.2.3": G, "~1.2.3": G, "1.*": G, "=1.2.3": G, ">=1.2, <1.5": G,
            "<2": G, "1": G, "0.2": G,
            "*": B, "": B, ">=1.2": B, ">1": B,
            "1.2 || 2": U, "latest": U, "^": U,
        }  # fmt: skip
        for spec, want in table.items():
            with self.subTest(spec):
                self.assertEqual(checks.cargo_state(spec)[0], want)
        self.assertEqual(checks.cargo_state("==1.2", poetry=True)[0], G)
        self.assertEqual(checks.cargo_state("~=1.2", poetry=True)[0], G)
        self.assertEqual(checks.cargo_state("==1.2")[0], U)

    def members(
        self, text: str, name: str = "Cargo.toml", files: dict[str, str] | None = None
    ):
        repo = checks.Repo.from_files({name: text, **(files or {})})
        return checks.read_manifest(repo, name)

    @unittest.skipIf(checks._tomllib is None, "needs Python 3.11 for tomllib")
    def test_tables_of_a_cargo_manifest(self):
        text = (
            '[package]\nname = "x"\nversion = "0.1.0"\n[dependencies]\n'
            'a = "1"\nb = { path = "../b" }\nc = { git = "https://x.invalid/c" }\n'
            'd = { git = "https://x.invalid/d", rev = "abc" }\ne = { version = "*" }\n'
            'f = { url = "https://x.invalid/f.crate" }\ng = { workspace = true }\n'
            '[dev-dependencies]\nh = ">=1"\n[target.\'cfg(unix)\'.dependencies]\ni = "2"\n'
            '[workspace.dependencies]\nj = "3"\n'
        )
        got = {m.label.split()[0]: m.state for m in self.members(text) or []}
        self.assertEqual(
            got,
            {
                "dependencies.a": G, "dependencies.b": G, "dependencies.c": B,
                "dependencies.d": G, "dependencies.e": B, "dependencies.f": U,
                "dependencies.g": G, "dev-dependencies.h": B,
                "target.cfg(unix).dependencies.i": G, "workspace.dependencies.j": G,
            },
        )  # fmt: skip
        # A workspace member is GOOD when a tracked Cargo.toml at an ancestor holds the workspace.
        root = '[workspace]\nmembers = ["m"]\n'
        member = '[package]\nname = "m"\n[dependencies]\na = { workspace = true }\n'
        repo = checks.Repo.from_files({"Cargo.toml": root, "m/Cargo.toml": member})
        self.assertEqual(
            [m.state for m in checks.read_manifest(repo, "m/Cargo.toml") or []], [G]
        )
        self.assertEqual(
            checks.read_manifest(repo, "Cargo.toml"), []
        )  # declares nothing
        # Any other key that names dependencies is a construct the reader has no rule for.
        odd = '[package]\nname = "x"\n[package.metadata.x.dependencies]\ny = "1"\n'
        self.assertEqual([m.state for m in self.members(odd) or []], [U])


class PyprojectTableTests(unittest.TestCase):
    def read(self, text: str) -> list[str]:
        repo = checks.Repo.from_files({"pyproject.toml": text})
        return [m.state for m in checks.read_manifest(repo, "pyproject.toml") or []]

    @unittest.skipIf(checks._tomllib is None, "needs Python 3.11 for tomllib")
    def test_the_tables(self):
        proj = '[project]\nname = "x"\n'
        self.assertEqual(
            self.read(proj + 'dependencies = ["a>=1,<2", "b>=1"]\n'), [G, B]
        )
        self.assertEqual(self.read(proj + 'dynamic = ["dependencies"]\n'), [U])
        self.assertEqual(self.read(proj + 'dynamic = ["version"]\n'), [])
        self.assertEqual(
            self.read(proj + '[project.optional-dependencies]\ndev = ["p==1"]\n'), [G]
        )
        self.assertEqual(
            self.read(
                '[dependency-groups]\nt = ["a<2", {include-group = "u"}]\nu = ["b"]\n'
            ),
            [G, B],
        )
        poetry = '[tool.poetry.dependencies]\npython = "^3.9"\nrich = "*"\nclick = {version = "^8"}\nlocal = {path = "../l"}\n'
        self.assertEqual(self.read(poetry), [B, G, G])
        self.assertEqual(
            self.read('[tool.poetry.group.dev.dependencies]\npytest = "^8"\n'), [G]
        )
        self.assertEqual(
            self.read('[tool.poetry.dev-dependencies]\npytest = "^8"\n'), [G]
        )
        self.assertEqual(
            self.read(
                '[tool.poetry.dependencies]\nx = {url = "https://x.invalid/x.whl"}\n'
            ),
            [U],
        )
        # hatch, pdm and uv tables, and setuptools' dynamic: not read, never a pass.
        for other in (
            '[tool.uv]\ndev-dependencies = ["a"]\n',
            '[tool.pdm.dev-dependencies]\nt = ["a"]\n',
            '[tool.hatch.envs.t]\ndependencies = ["a"]\n',
            '[tool.setuptools.dynamic]\ndependencies = {file = "r.txt"}\n',
        ):
            self.assertEqual(self.read(other), [U], other)
        self.assertEqual(
            self.read("[tool.black]\nline-length = 88\n"), []
        )  # tool config only
        self.assertEqual(self.read("not = toml = at all"), [U])

    def test_toml_needs_python_3_11(self):
        text = '[project]\nname = "x"\ndependencies = ["a<2"]\n'
        with mock.patch.object(checks, "_tomllib", None):
            for name in ("pyproject.toml", "Cargo.toml"):
                got = one_check({name: text}, "unbounded-dependency-range")
                self.assertEqual(got.status, checks.NOT_ASSESSED, name)
                self.assertIn(checks.NO_TOML, got.reason or "")
                self.assertTrue(got.model_reads)
            pin = one_check({"pyproject.toml": text}, "version-pinning")
            self.assertEqual(pin.status, checks.NOT_ASSESSED)
        if checks._tomllib is not None:
            got = one_check(
                {"pyproject.toml": text, "uv.lock": ""}, "unbounded-dependency-range"
            )
            self.assertEqual(got.status, checks.PASS)

    def test_build_system_requires_is_not_a_dependency(self):
        body = (
            '[build-system]\nrequires=["poetry-core"]\n'
            'build-backend="poetry.core.masonry.api"\n'
            '[project]\nname="x"\nversion="1"\ndependencies=["a==1"]\n'
        )
        got = direct({"pyproject.toml": body, "uv.lock": "x"}, U_)
        self.assertEqual(got.status, checks.PASS, (got.reason, got.detail))
        tool_only = (
            '[build-system]\nrequires=["setuptools"]\n[tool.ruff]\nline-length=1\n'
        )
        self.assertEqual(
            checks.manifest_inventory(
                checks.Repo.from_files({"pyproject.toml": tool_only})
            ),
            [],
        )

    @unittest.skipIf(checks._tomllib is None, "needs Python 3.11 for tomllib")
    def test_a_requirement_shaped_value_in_an_unknown_table_is_unknown(self):
        head = '[project]\nname = "x"\nversion = "1"\ndependencies = ["a==1"]\n'
        for text in (
            '[tool.conda.deps]\nnumpy = ">=1.20"\n',
            '[tool.conda]\npackages = ["numpy>=1.20"]\n',
            "[tool.zz]\nneeds = [\"numpy~=1.20; python_version<'3.9'\"]\n",
        ):
            with self.subTest(text=text):
                got = direct({"pyproject.toml": head + text, "uv.lock": ""}, U_)
                self.assertEqual(got.status, checks.NOT_ASSESSED)
        plain = '[tool.black]\nline-length = 88\ntarget-version = ["py39"]\n'
        self.assertEqual(
            direct({"pyproject.toml": head + plain, "uv.lock": ""}, U_).status,
            checks.PASS,
        )


class GoModTableTests(unittest.TestCase):
    def read(self, text: str) -> list[str]:
        return [m.state for m in checks.read_go_mod("go.mod", text)]

    def test_the_closed_directive_set(self):
        self.assertEqual(self.read("module x\ngo 1.21\nrequire a v1.2.3\n"), [G])
        self.assertEqual(self.read("module x\ngo 1.21\ntoolchain go1.22.1\n"), [])
        self.assertEqual(
            self.read(
                "module x\nrequire (\n\ta v1.0.0\n\tb v2.0.0 // indirect\n)\nreplace a => ../a\n"
            ),
            [G, G],
        )
        for directive in (
            "godebug x=1",
            "tool example.invalid/t",
            "ignore ./x",
            "exclude a v1.0.0",
            "retract v1.0.0",
        ):
            self.assertEqual(self.read(f"module x\n{directive}\n"), [], directive)
        for odd in (
            "zzz y",
            "require a latest",
            "require (\n a v1\n",
            'require "a" v1',
            "require a)",
            "require a v1.0.0)",
            "exclude (\n a v1.0.0\nrequire b v1.0.0\n)",
            "tool (\n a/b\nreplace c => ./c\n)",
            "exclude (\n a v1.0.0 )\nrequire (\n b v1.0.0\n)",
            "retract (\n v1.0.0 (\n)",
            "replace a => ./b)",
            "require",
        ):
            self.assertEqual(self.read(f"module x\n{odd}\n"), [U], odd)

    def test_valid_forms_are_read(self):
        for label, text in {
            "a quote in a comment": '// the "License"\nmodule x\nrequire a v1.0.0\n',
            "a backtick in a comment": "module x // was `y`\nrequire a v1.0.0\n",
            "a quote in a block's comment": 'module x\nrequire (\n\ta v1.0.0 // "b"\n)\n',
            "a tab after the directive": "module\tx\nrequire\ta v1.0.0\n",
            "no space before the block": "module x\nrequire(\n\ta v1.0.0\n)\n",
            "an empty block": "module x\nrequire ()\nrequire a v1.0.0\n",
        }.items():
            with self.subTest(label):
                self.assertEqual(self.read(text), [G])


class ImageTableTests(unittest.TestCase):
    def test_image_references(self):
        table = {
            f"alpine@sha256:{H64}": G, f"alpine:3.19@sha256:{H64}": G,
            f"ghcr.io/o/app:1@sha256:{H64}": G, f"localhost:5000/app@sha256:{H64}": G,
            "alpine:3.19": B, "alpine": B, "alpine:latest": B, "localhost:5000/app:1.2": B,
            "localhost:5000/app": B, "ghcr.io/o/app:v1": B, "library/alpine:3": B,
            f"alpine@sha512:{'c' * 128}": B,
            "${BASE}": U, "app:${TAG}": U, "alpine@sha256:abc": U, "Upper/Case:1": U,
            "alpine:": U, "a b": U, "": U,
        }  # fmt: skip
        for ref, want in table.items():
            with self.subTest(ref):
                self.assertEqual(checks.image_state(ref)[0], want)
        # An untagged or latest image is this check's own finding, not hadolint's.
        self.assertEqual(checks.image_state("alpine")[1], "untagged: no digest")
        self.assertEqual(checks.image_state("alpine:latest")[1], ":latest: no digest")

    def states(self, text: str) -> list[str]:
        repo = checks.Repo.from_files({"Dockerfile": text})
        return [m.state for m in checks.read_dockerfile(repo, "Dockerfile")]

    def test_the_dockerfile_reader(self):
        d = f"@sha256:{H64}"
        self.assertEqual(self.states("FROM scratch\n"), [G])
        self.assertEqual(self.states(f"FROM alpine{d}\nRUN echo\n"), [G])
        self.assertEqual(self.states("FROM alpine:3.19\n"), [B])
        self.assertEqual(
            self.states(f"FROM golang:1{d} AS Build\nFROM build\n"), [G, G]
        )
        self.assertEqual(
            self.states(
                f"FROM a{d} AS b\nCOPY --from=b x y\nCOPY --from=0 x y\nCOPY --from=nginx:1 /x /y\n"
            ),
            [G, G, G, B],
        )
        self.assertEqual(
            self.states(
                f"FROM a{d}\nRUN --mount=type=cache,from=nginx:1,target=/x ls\n"
            ),
            [G, B],
        )
        self.assertEqual(self.states(f"FROM a{d}\nCOPY --from=7 x y\n"), [G, U])
        self.assertEqual(
            self.states("# note\nFROM --platform=$BUILDPLATFORM alpine:3 AS b\n"), [B]
        )
        self.assertEqual(
            self.states(f"FROM alpine{d} \\\n  AS x\n# a comment\nrun echo\n"), [G]
        )
        self.assertEqual(self.states("ARG B=a:1\nFROM ${B}\n"), [B])
        self.assertEqual(self.states("ARG B\nFROM ${B}\n"), [U])
        self.assertEqual(self.states("FROM ${B:-a:1}\n"), [B])
        # Anything the reader has no rule for makes the whole file UNKNOWN.
        for odd in (
            "# escape=`\nFROM scratch\n", "FROM scratch\nZZZ y\n", "FROM scratch\nRUN <<EOF\nls\nEOF\n",
            "FROM\n", "FROM a b c d\n", "RUN echo\n", "", "FROM scratch\nONBUILD COPY --from=x a b\n",
        ):  # fmt: skip
            self.assertIn(U, self.states(odd), odd)


class TerraformTableTests(unittest.TestCase):
    def test_version_constraints(self):
        # developer.hashicorp.com/terraform/language/expressions/version-constraints
        table = {
            "~> 1.48": G, "= 1.2.3": G, "1.2.3": G, ">= 1.0, < 2.0": G, "< 2.0": G,
            "<= 2": G, "~> 1.0.4": G, ">= 1.0": B, "> 1": B, "!= 1.5": B,
            ">= 1.0, >= 1.2": B, "": U, "~> v1": U, "latest": U, "~>": U,
        }  # fmt: skip
        for text, want in table.items():
            with self.subTest(text):
                self.assertEqual(checks.terraform_constraint(text)[0], want)

    def members(self, files: dict[str, str], tracked: dict[str, str] | None = None):
        repo = checks.Repo.from_files({**files, **(tracked or {})})
        return checks.terraform_members(
            repo, sorted(p for p in files if p.endswith(".tf"))
        )

    def test_the_rules(self):
        req = lambda body: (
            f'terraform {{\n  required_providers {{\n    h = {{\n      source = "x/h"\n{body}    }}\n  }}\n}}\n'
        )
        lock = {".terraform.lock.hcl": ""}
        cases: dict[str, tuple[dict[str, str], dict[str, str], list[tuple[str, str | None]]]] = {
            "bounded version and lock": ({"main.tf": req('      version = "~> 1.0"\n')}, lock, [(G, None), (G, None)]),
            "no version": ({"main.tf": req("")}, lock, [(B, "med"), (G, None)]),
            "lower bound only": ({"main.tf": req('      version = ">= 1.0"\n')}, lock, [(B, "low"), (G, None)]),
            "version through a variable": ({"main.tf": req("      version = var.v\n")}, lock, [(U, None), (G, None)]),
            "shorthand string": ({"main.tf": 'terraform {\n  required_providers {\n    h = "~> 1.0"\n  }\n}\n'}, lock, [(G, None), (G, None)]),
            "no lock file": ({"main.tf": req('      version = "~> 1.0"\n')}, {}, [(G, None), (B, "low")]),
            "a used provider with no entry": ({"main.tf": 'resource "aws_s3_bucket" "b" {}\n'}, lock, [(B, "med"), (G, None)]),
            "terraform_data is exempt": ({"main.tf": 'resource "terraform_data" "b" {}\n'}, lock, [(G, None)]),
            "a provider block": ({"main.tf": 'provider "google" {}\n'}, lock, [(B, "med"), (G, None)]),
            "a heredoc": ({"main.tf": 'resource "x_y" "z" {\n  d = <<EOF\nhello\nEOF\n}\n'}, lock, [(U, None), (G, None)]),
            "an attribute outside a block": ({"main.tf": "zz-unknown = 1\n"}, lock, [(U, None), (G, None)]),
            "a brace in a comment and a string": ({"main.tf": '# }\nterraform {\n  # {\n  required_providers {\n    h = { source = "x/h", version = "~> 1.0" } // }\n  }\n}\nlocals { a = "}" }\n'}, lock, [(G, None), (G, None)]),
            "a registry module with no version": ({"main.tf": 'module "v" {\n  source = "terraform-aws-modules/vpc/aws"\n}\n'}, lock, [(B, "med"), (G, None)]),
            "a registry module with a version": ({"main.tf": 'module "v" {\n  source  = "terraform-aws-modules/vpc/aws"\n  version = "~> 5.0"\n}\n'}, lock, [(G, None), (G, None)]),
            "a git module with a ref": ({"main.tf": f'module "v" {{\n  source = "git::https://x.invalid/v.git?ref={SHA}"\n}}\n'}, lock, [(G, None), (G, None)]),
            "a git module with a tag": ({"main.tf": 'module "v" {\n  source = "git::https://x.invalid/v.git?ref=v1"\n}\n'}, lock, [(U, None), (G, None)]),
            "a non-literal source": ({"main.tf": 'module "v" {\n  source = var.src\n}\n'}, lock, [(U, None), (G, None)]),
            "a local module is not a root": (
                {"main.tf": 'module "v" {\n  source = "./mod"\n}\n', "mod/main.tf": "variable \"a\" {}\n"},
                lock,
                [(G, None), (G, None)],
            ),
        }  # fmt: skip
        for label, (files, extra, want) in cases.items():
            with self.subTest(label):
                got = sorted((m.state, m.severity) for m in self.members(files, extra))
                self.assertEqual(got, sorted(want))


class DockerfileInventoryTests(unittest.TestCase):
    def test_the_dockerfile_like_names(self):
        for name in (
            "Dockerfile",
            "dockerfile",
            "Dockerfile.dev",
            "app.Dockerfile",
            "Containerfile",
            "web/api-Dockerfile",
            "Dockerfile-prod",
            "build.containerfile",
        ):
            repo = checks.Repo.from_files({name: "FROM alpine:3\n"})
            self.assertIn(name, checks.census(repo).dockerfiles, name)
        for name in (".dockerignore", "dockerfiles.md", "docker-compose.yml"):
            repo = checks.Repo.from_files({name: "FROM alpine:3\n"})
            self.assertNotIn(name, checks.census(repo).dockerfiles, name)
        repo = checks.Repo.from_files({"build/app.df": "FROM alpine:3\nRUN echo\n"})
        self.assertIn("build/app.df", checks.census(repo).dockerfiles)


# -------------------------------------------------- settle and the acceptance greps


class SettleTests(unittest.TestCase):
    M = staticmethod(
        lambda state, sev=None, path="a": checks.Member(path, "m", state, "why", sev)
    )

    def test_first_match_order(self):
        s = checks.settle
        good, unk = self.M(G), self.M(U)
        bad = self.M(B, "med")
        cases = [
            ([], checks.NOT_APPLICABLE),
            ([good], checks.PASS),
            ([good, good], checks.PASS),
            ([good, unk], checks.NOT_ASSESSED),
            ([bad], checks.FAIL),
            ([bad, unk, good], checks.FAIL),
        ]
        for members, want in cases:
            self.assertEqual(s("x", members, "none").status, want, members)
        failed = s("x", [self.M(B, "low", "p"), self.M(B, "high", "q"), unk], "none")
        self.assertEqual(
            (failed.severity, failed.paths, failed.model_reads),
            ("high", ["p", "q"], True),
        )
        self.assertIn("not read:", failed.detail or "")
        self.assertEqual(s("x", [], "no manifest").reason, "no manifest")

    def test_not_assessed_names_three_paths_and_a_count(self):
        members = [self.M(U, path=f"f{n}") for n in (4, 1, 3, 2, 5)]
        got = checks.settle("x", members, "none")
        self.assertEqual(got.reason, "not read: f1 (why); f2 (why); f3 (why); +2 more")
        self.assertIsNone(got.mode)

    def test_a_bad_member_needs_a_severity_and_nothing_else_has_one(self):
        for state, sev in ((B, None), (G, "low"), (U, "low"), (B, "zz")):
            with self.assertRaises(AssertionError):
                checks.Member("a", "m", state, "", sev)

    def test_pass_and_not_applicable_are_only_settles(self):
        tree = ast.parse((HERE / "checks.py").read_text())
        funcs = {n.name: n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
        for name in (
            "unbounded_dependency_range", "version_pinning", "runbook_current",
            "bot_coverage_evidence", "ci_cost",
        ):  # fmt: skip
            names = {n.id for n in ast.walk(funcs[name]) if isinstance(n, ast.Name)}
            self.assertNotIn("NOT_APPLICABLE", names, name)
            self.assertNotIn("PASS", names, name)
        # The judged check's evidence reader hands back members and a floor and never
        # a status: only the model's `--judged` result, through the guards, can pass it.
        names = {
            n.id
            for n in ast.walk(funcs["bot_coverage_evidence"])
            if isinstance(n, ast.Name)
        }
        self.assertFalse({"settle", "CheckResult"} & names)
        # No evaluator ends in GOOD: its last statement is a verdict it reasoned to.
        for name in (
            "npm_state",
            "image_state",
            "terraform_constraint",
            "cargo_state",
            "pep508_member",
        ):
            last = funcs[name].body[-1]
            self.assertIsInstance(last, ast.Return, name)
            self.assertNotRegex(ast.dump(last), r"GOOD|good", name)
        self.assertIn("UNKNOWN", ast.dump(funcs["npm_state"].body[-1]))


# ------------------------------------------------------------ T1: foreign files

D_, V_, U_, R_, H_, F_, E_ = (
    "dependency-update-tool", "version-pinning", "unbounded-dependency-range",
    "runbook-current", "health-signal", "failure-notification", "undocumented-env-var",
)  # fmt: skip
TAGS = {"U": U_, "V": V_, "D": D_, "R": R_, "H": H_, "F": F_, "E": E_}
SHA256 = "sha256:" + "d" * 64

# Real-world files none of the checks lists, each tagged with the checks it bears on:
# U unbounded-dependency-range, V version-pinning, D dependency-update-tool,
# R runbook-current, H health-signal, F failure-notification, E undocumented-env-var.
FOREIGN: list[tuple[str, str, str]] = [
    ("deploy/deployment.yaml", "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: web\nspec:\n  template:\n    spec:\n      containers:\n        - name: web\n          image: nginx:1.25\n          env:\n            - name: A\n              value: b\n          readinessProbe:\n            httpGet: {path: /healthz, port: 80}\n", "VHE"),
    ("deploy/cronjob.yaml", "apiVersion: batch/v1\nkind: CronJob\nmetadata:\n  name: job\nspec:\n  schedule: '*/5 * * * *'\n  jobTemplate:\n    spec:\n      template:\n        spec:\n          containers:\n            - name: j\n              image: busybox:1.36\n", "VFH"),
    ("deploy/statefulset.yaml", "apiVersion: apps/v1\nkind: StatefulSet\nspec:\n  volumeClaimTemplates:\n    - metadata: {name: data}\n  template:\n    spec:\n      containers:\n        - name: db\n          image: postgres:16\n", "VHR"),
    ("deploy/pvc.yaml", "apiVersion: v1\nkind: PersistentVolumeClaim\nmetadata:\n  name: data\nspec:\n  accessModes: [ReadWriteOnce]\n", "RH"),
    ("chart/values.yaml", "image:\n  repository: nginx\n  tag: '1.25'\npersistence:\n  enabled: true\n", "VR"),
    ("chart/Chart.yaml", "apiVersion: v2\nname: web\nversion: 0.1.0\ndependencies:\n  - name: redis\n    version: 17.x.x\n    repository: https://charts.example.invalid\n", "UVD"),
    ("overlays/kustomization.yaml", "resources:\n  - ../base\nimages:\n  - name: web\n    newTag: '2'\n", "V"),
    ("Procfile", "web: gunicorn app:app\nworker: celery -A app worker\n", "H"),
    ("fly.toml", "app = 'x'\n[build]\n  image = 'flyio/hellofly:latest'\n[http_service]\n  internal_port = 8080\n", "VH"),
    ("render.yaml", "services:\n  - type: web\n    name: x\n    env: docker\n    image:\n      url: docker.io/library/nginx:1\n", "VHE"),
    ("app.yaml", "runtime: python312\nenv_variables:\n  A: b\n", "HE"),
    ("nomad/job.nomad", 'job "x" {\n  group "g" {\n    task "t" {\n      driver = "docker"\n      config {\n        image = "redis:7"\n      }\n    }\n  }\n}\n', "VH"),
    ("etc/supervisord.conf", "[program:web]\ncommand=/usr/bin/web\nautorestart=true\n", "H"),
    ("ecosystem.config.js", "module.exports = { apps: [{ name: 'web', script: 'a.js', cron_restart: '0 0 * * *', env: { NODE_ENV: 'production' } }] };\n", "HFE"),
    ("launchd/com.x.plist", '<?xml version="1.0"?>\n<plist version="1.0"><dict><key>Label</key><string>com.x</string><key>RunAtLoad</key><true/></dict></plist>\n', "H"),
    ("serverless.yml", "service: x\nprovider:\n  name: aws\n  environment:\n    A: b\nfunctions:\n  f:\n    handler: h.f\n    events:\n      - schedule: rate(5 minutes)\n", "HFE"),
    ("wrangler.toml", "name = 'x'\n[triggers]\ncrons = ['*/5 * * * *']\n", "HF"),
    ("vercel.json", '{"crons": [{"path": "/api/x", "schedule": "0 5 * * *"}]}\n', "F"),
    (".gitlab-ci.yml", "image: node:20\nbuild:\n  script: [npm ci]\n  only: [schedules]\n", "VF"),
    ("docker/app.Dockerfile", "FROM python:3.12\nRUN pip install flask\n", "V"),
    ("Containerfile", "FROM alpine:3.19\nCMD [\"sh\"]\n", "V"),
    (".devcontainer/devcontainer.json", '{"image": "mcr.microsoft.com/devcontainers/python:3"}\n', "V"),
    ("cron/Dockerfile", f"FROM node:20@{SHA256}\nRUN echo '0 3 * * * /x' > /etc/cron.d/job\n", "F"),
    ("compose.ofelia.yml", f"services:\n  w:\n    image: alpine@{SHA256}\n    labels:\n      ofelia.job-exec.x.schedule: '@every 5m'\n", "FH"),
    ("setup.py", "from setuptools import setup\nsetup(name='x', install_requires=['flask'])\n", "UVD"),
    ("setup.cfg", "[options]\ninstall_requires =\n    flask>=1\n", "UVD"),
    ("Package.swift", "// swift-tools-version:5.9\nimport PackageDescription\nlet package = Package(name: \"x\", dependencies: [.package(url: \"https://x.invalid/a\", from: \"1.0.0\")])\n", "UVD"),
    ("App/App.csproj", '<Project Sdk="Microsoft.NET.Sdk"><ItemGroup><PackageReference Include="X" Version="1.*" /></ItemGroup></Project>\n', "UVD"),
    ("environment.yml", "name: x\ndependencies:\n  - python=3.11\n  - numpy\n", "UVD"),
    ("Pipfile", "[packages]\nflask = \"*\"\n", "UVD"),
    ("Gemfile", "source 'https://rubygems.org'\ngem 'rails'\n", "UVD"),
    ("pom.xml", "<project><dependencies><dependency><groupId>a</groupId></dependency></dependencies></project>\n", "UVD"),
    ("build.gradle.kts", "dependencies {\n    implementation(\"x:y:1.+\")\n}\n", "UVD"),
    ("pubspec.yaml", "name: x\ndependencies:\n  flutter:\n    sdk: flutter\n", "UVD"),
    ("mix.exs", "defmodule X.MixProject do\n  defp deps, do: [{:plug, \"~> 1.0\"}]\nend\n", "UVD"),
    ("flake.nix", "{ inputs.nixpkgs.url = \"github:NixOS/nixpkgs\"; outputs = _: {}; }\n", "UVD"),
    ("Pulumi.yaml", "name: x\nruntime: nodejs\n", "V"),
    ("template.yaml", "AWSTemplateFormatVersion: '2010-09-09'\nResources:\n  B:\n    Type: AWS::S3::Bucket\n", "V"),
    ("infra/main.tf.json", '{"resource": {"aws_s3_bucket": {"b": {}}}}\n', "V"),
    ("Makefile", "up:\n\tdocker run --rm alpine:3 true\n", "V"),
    ("scripts/deploy.sh", "#!/bin/sh\ndocker pull nginx:1.25\necho \"${DB_HOST}\"\n", "VE"),
    ("Jenkinsfile", "pipeline {\n  agent { docker { image 'node:20' } }\n  triggers { cron('H 4 * * 1') }\n}\n", "VF"),
    ("docker-compose.prod.yml", "services:\n  db:\n    image: redis\n    volumes:\n      - data:/data\nvolumes:\n  data: {}\n", "VRH"),
    ("docker-compose.db.yml", "services:\n  db:\n    image: postgres:16\n", "VRH"),
    ("litestream.yml", "dbs:\n  - path: /data/x.db\n    replicas:\n      - url: s3://bucket/x\n", "R"),
    ("config/app.ini", "[app]\nenv = production\n", "E"),
    ("src/config.rs", "fn m() { let _ = std::env::var(\"A\"); }\n", "E"),
    ("Program.cs", "var a = Environment.GetEnvironmentVariable(\"A\");\n", "E"),
    ("lib/app.ex", "def a, do: System.get_env(\"A\")\n", "E"),
    ("app.swift", "let a = ProcessInfo.processInfo.environment[\"A\"]\n", "E"),
    ("deploy/backup.timer", "[Timer]\nOnCalendar=daily\n", "F"),
    ("deploy/web.service", "[Service]\nExecStart=/usr/bin/web\n", "H"),
    ("crontab", "0 3 * * * /usr/local/bin/backup\n", "F"),
    ("scripts/entrypoint.sh", "#!/bin/sh\nexec app --db \"${DB_URL}\"\n", "E"),
    (".github/workflows/nightly.yml", "on:\n  schedule:\n    - cron: '0 3 * * *'\njobs:\n  j:\n    runs-on: ubuntu-latest\n    steps:\n      - run: x\n", "F"),
]  # fmt: skip

BASES: dict[str, dict[str, str]] = {
    "bare": {"README.md": "# x\n"},
    "clean": {
        "README.md": "# x\n",
        "package.json": '{"dependencies": {"a": "^1.0.0"}}\n',
        "package-lock.json": "{}\n",
        ".github/dependabot.yml": "version: 2\nupdates:\n  - package-ecosystem: npm\n    directory: /\n    schedule:\n      interval: weekly\n",
        "Dockerfile": f"FROM node:20@{SHA256}\nCOPY . .\n",
    },
}
STATE_PASS = {
    "README.md": "# x\nSee [runbook](docs/runbook.md).\n",
    "docs/runbook.md": "Restore from the dump.\n",
    "docker-compose.yml": f"services:\n  a:\n    image: x@{SHA256}\n    volumes:\n      - d:/d\nvolumes:\n  d: {{}}\n",
}


def direct(files: dict[str, str], check: str) -> checks.CheckResult:
    """One check, without running the others. `dependency-update-tool` is judged:
    its reading is the evidence reader's members settled as the deterministic check
    did, which keeps the reading coverage; the model's verdict is `JudgedGuardTests`."""
    repo = checks.Repo.from_files(files)
    if check == U_:
        return checks.unbounded_dependency_range(repo)
    if check == D_:
        evidence = checks.bot_coverage_evidence(repo)
        return checks.settle(D_, evidence.members, "no dependency manifest")
    compose = checks.load_compose(repo)
    if check == R_:
        return checks.runbook_current(repo, compose)
    return checks.version_pinning(repo, compose, checks.load_workflows(repo))


def names_file(row: checks.CheckResult, path: str) -> bool:
    return path in " ".join([row.reason or "", row.detail or "", *row.paths])


class NovelFileTests(unittest.TestCase):
    """A file none of the checks lists never raises a row: it lands as not-assessed
    or fail, or (for the judged inventories) in `members` with not-applicable
    refused. The corpus is `FOREIGN`; a new real-world file is one more tuple."""

    def test_the_corpus_is_large_and_every_tag_is_used(self):
        self.assertGreaterEqual(len(FOREIGN), 40)
        self.assertEqual({t for _, _, tags in FOREIGN for t in tags}, set(TAGS))
        self.assertEqual(len({p for p, _, _ in FOREIGN}), len(FOREIGN))

    def test_a_deterministic_row_never_passes_or_is_not_applicable_over_a_foreign_file(
        self,
    ):
        count = 0
        for tag, check in TAGS.items():
            if check in (H_, F_, E_):
                continue
            bases = dict(BASES)
            if check == R_:
                bases = {"bare": BASES["bare"]}
            for bname, files in bases.items():
                row = direct(files, check)
                if row.status not in (checks.PASS, checks.NOT_APPLICABLE) and not (
                    awaits_judgment(row)
                ):
                    continue
                for path, text, tags in FOREIGN:
                    if tag not in tags or path in files:
                        continue
                    if check == D_ and bname == "clean":
                        continue  # a bot config settles it: the rule is existential
                    got = direct({**files, path: text}, check)
                    count += 1
                    with self.subTest(check=check, base=bname, file=path):
                        self.assertIn(got.status, (checks.NOT_ASSESSED, checks.FAIL))
                        self.assertTrue(
                            names_file(got, path), (got.reason, got.detail, got.paths)
                        )
        self.assertGreater(count, 100)

    def test_the_state_row_over_a_suspect_with_and_without_a_runbook(self):
        for path, text, tags in FOREIGN:
            if "R" not in tags:
                continue
            got = direct({**BASES["bare"], path: text}, R_)
            with self.subTest(path):
                self.assertIn(got.status, (checks.NOT_ASSESSED, checks.FAIL))
                self.assertTrue(names_file(got, path))
        # A confirmed state with a runbook that holds up is still a pass.
        self.assertEqual(direct(STATE_PASS, R_).status, checks.PASS)

    def test_a_judged_inventory_lists_the_file_and_refuses_not_applicable(self):
        count = 0
        for tag in "HFED":
            check = TAGS[tag]
            for path, text, tags in FOREIGN:
                if tag not in tags:
                    continue
                repo = checks.Repo.from_files({**BASES["bare"], path: text})
                context = checks.judged_context(repo)
                with self.subTest(check=check, file=path):
                    self.assertIn(path, context[check]["members"])
                    entry = {
                        "check_id": check, "status": "not-applicable",
                        "reason": checks.NA_REASONS[check][0], "refs": None, "severity": None,
                    }  # fmt: skip
                    with self.assertRaises(checks.BadInput):
                        checks.judged_rows([entry], repo)
                    entry.update(status="not-assessed", reason="Needs X: read it")
                    rows = checks.judged_rows([entry], repo)
                    self.assertEqual(
                        next(r for r in rows if r.check_id == check).status,
                        checks.NOT_ASSESSED,
                    )
                    count += 1
        self.assertGreater(count, 20)

    def test_a_bot_config_json5_or_rc_file_is_not_read(self):
        manifest = {
            "package.json": '{"dependencies": {"a": "^1"}}\n',
            "package-lock.json": "{}\n",
        }
        for path in (
            ".github/renovate.json5",
            "renovate.json5",
            ".renovaterc",
            ".gitlab/renovate.json5",
        ):
            got = direct({**manifest, path: "{}\n"}, D_)
            self.assertEqual(got.status, checks.NOT_ASSESSED, path)
            self.assertIn(path, got.reason or "")


# ------------------------------------------------------- T2: unknown constructs


class TotalConsumptionTests(unittest.TestCase):
    """Start from a passing file and put one valid-but-unlisted construct (and one
    invented one) at every position: it is never a pass."""

    NOT_PASS = (checks.PASS, checks.NOT_APPLICABLE)

    def inject(
        self,
        path: str,
        base: str,
        forms: list[str],
        check: str,
        extra: dict[str, str] | None = None,
    ):
        lines = base.splitlines()
        count = 0
        self.assertIn(
            direct({path: base, **(extra or {})}, check).status, (checks.PASS,), path
        )
        for form in forms:
            for at in range(len(lines) + 1):
                text = "\n".join([*lines[:at], form, *lines[at:]]) + "\n"
                got = direct({path: text, **(extra or {})}, check)
                count += 1
                with self.subTest(path=path, form=form, at=at):
                    self.assertNotIn(got.status, self.NOT_PASS)
        return count

    def test_requirements_lines(self):
        forms = [
            "-r x.txt",
            "-e git+https://x.invalid/y.git#egg=y",
            "pkg @ git+https://x.invalid/y.git",
            "--zz",
            "pkg @ https://x.invalid/p.whl",
            "-c ../c.txt",
            "zz-unknown ??",
        ]
        n = self.inject(
            "requirements.txt", "flask==2.3.3\nrequests==2.31.0\n", forms, U_
        )
        self.assertGreater(n, 15)
        self.inject("requirements.txt", "flask==2.3.3\n", forms, V_)

    def test_npm_specs_and_keys(self):
        base = {"dependencies": {"a": "^1.0.0"}}
        specs = [
            "github:u/r",
            "https://x.invalid/y.tgz",
            "npm:a@*",
            "catalog:",
            "zz-unknown",
            5,
            None,
            ["x"],
            "latest",
            ">=1",
        ]
        for spec in specs:
            doc = {"dependencies": {**base["dependencies"], "z": spec}}
            with self.subTest(spec=spec):
                got = direct(
                    {"package.json": json.dumps(doc), "package-lock.json": "{}"}, U_
                )
                self.assertNotIn(got.status, self.NOT_PASS)
        for key in ("zzDependencies", "dependencyGroups", "overridesDependencies"):
            doc = {**base, key: {"z": "^1"}}
            got = direct(
                {"package.json": json.dumps(doc), "package-lock.json": "{}"}, U_
            )
            self.assertNotIn(got.status, self.NOT_PASS, key)
        # The keys npm defines that carry no range are consumed.
        doc = {
            **base,
            "peerDependenciesMeta": {"a": {"optional": True}},
            "bundledDependencies": ["a"],
        }
        self.assertEqual(
            direct(
                {"package.json": json.dumps(doc), "package-lock.json": "{}"}, U_
            ).status,
            checks.PASS,
        )

    @unittest.skipIf(checks._tomllib is None, "needs Python 3.11 for tomllib")
    def test_toml_manifests(self):
        cargo = '[package]\nname = "x"\n[dependencies]\na = "1"\n'
        forms = [
            'z = { url = "https://x.invalid/z" }', 'z = [{ version = "1" }, "2"]', 'z = { git = "https://x.invalid/z" }',
            "z = { zz-unknown = 1 }", "z = 5", "z = { workspace = true }", "z = { version = 1 }",
        ]  # fmt: skip
        for form in forms:
            text = cargo + form + "\n"
            with self.subTest(form=form):
                self.assertNotIn(
                    direct({"Cargo.toml": text, "Cargo.lock": ""}, U_).status,
                    self.NOT_PASS,
                )
        for extra in (
            '[package.metadata.zz.dependencies]\ny = "1"\n',
            '[zz-dependencies]\ny = "1"\n',
            "[patch.crates-io]\nz = { path = 'p' }\n[dependencies-zz]\nq = 1\n",
        ):
            text = cargo + extra
            self.assertNotIn(
                direct({"Cargo.toml": text, "Cargo.lock": ""}, U_).status,
                self.NOT_PASS,
                extra,
            )
        proj = '[project]\nname = "x"\ndependencies = ["a<2"]\n'
        for extra in (
            'dynamic = ["dependencies"]\n',
            '[tool.uv]\ndev-dependencies = ["z"]\n',
            '[tool.poetry.dependencies]\nz = { url = "x" }\n',
            "[dependency-groups]\nt = [5]\n",
            '[tool.zz.dependencies]\nz = "1"\n',
        ):
            self.assertNotIn(
                direct({"pyproject.toml": proj + extra, "uv.lock": ""}, U_).status,
                self.NOT_PASS,
                extra,
            )
        self.assertEqual(
            direct({"pyproject.toml": proj, "uv.lock": ""}, U_).status, checks.PASS
        )

    def test_dockerfile_compose_and_workflow(self):
        d = f"@{SHA256}"
        base = f"FROM node:20{d} AS build\nCOPY . /app\nRUN make\nFROM scratch\nCOPY --from=build /app /app\n"
        forms = [
            "RUN <<EOF\nls\nEOF",
            "ZZUNKNOWN a b",
            "FROM $IMG",
            "COPY --from=${X} a b",
            "FROM a b c d",
            "ONBUILD COPY --from=z a b",
        ]
        n = self.inject("Dockerfile", base, forms, V_)
        self.assertGreater(n, 30)
        # A parser directive counts only at the top of the file.
        self.assertNotIn(
            direct({"Dockerfile": "# escape=`\n" + base}, V_).status, self.NOT_PASS
        )
        compose = f"services:\n  a:\n    image: x{d}\n  b:\n    build: .\n"
        for form in (
            "  c:\n    extends:\n      service: a", "  c:\n    image: ${IMG}", "  c:\n    ports: ['1:1']",
            "  c:\n    build:\n      context: .\n      dockerfile_inline: |\n        FROM x", "  c:\n    image: y:1",
            "  c:\n    image: x\n    additional_contexts: [a=docker-image://z]", "include:\n  - other.yml",
        ):  # fmt: skip
            files = {"compose.yaml": compose + form + "\n", "Dockerfile": base}
            with self.subTest(form=form):
                self.assertNotIn(direct(files, V_).status, self.NOT_PASS)
        wf = "on: push\njobs:\n  j:\n    runs-on: ubuntu-latest\n    timeout-minutes: 5\n    steps:\n      - run: x\n"
        for form in (
            "    container: ubuntu:22.04", "    container: {image: x:1}", "    container: ${{ matrix.c }}",
            "    services:\n      s:\n        image: redis", "    services: ${{ x }}", "      - uses: docker://alpine:3",
        ):  # fmt: skip
            text = (
                wf.replace("    steps:", form + "\n    steps:")
                if form.startswith("    ") and "uses" not in form
                else wf + form + "\n"
            )
            with self.subTest(form=form):
                got = direct({".github/workflows/ci.yml": text}, V_)
                self.assertNotIn(got.status, self.NOT_PASS)

    def test_terraform(self):
        base = 'terraform {\n  required_providers {\n    h = {\n      source = "x/h"\n      version = "~> 1.0"\n    }\n  }\n}\nresource "h_a" "b" {}\n'
        files = {"main.tf": base, ".terraform.lock.hcl": ""}
        self.assertEqual(direct(files, V_).status, checks.PASS)
        lines = base.splitlines()
        for form in (
            'resource "h_a" "c" {\n  d = <<EOF\nx\nEOF\n}', 'module "m" {\n  source = "git::https://x.invalid/m.git"\n}',
            'module "m" {\n  source = var.s\n}', "zz-unknown = 1", 'provider "zz" {\n  alias = x.y\n}',
            'resource "h_a" "c" {\n  provider = zz.alias\n}', 'terraform {\n  required_providers {\n    q = { source = "x/q", version = var.v }\n  }\n}',
        ):  # fmt: skip
            for at in (0, len(lines)):
                text = "\n".join([*lines[:at], form, *lines[at:]]) + "\n"
                with self.subTest(form=form[:30], at=at):
                    self.assertNotIn(
                        direct({**files, "main.tf": text}, V_).status, self.NOT_PASS
                    )
        # A format the module has no reader for sits beside it as one UNKNOWN member.
        for other in (
            "x.tf.json",
            "x.hcl",
            "x.bicep",
            "Pulumi.yaml",
            "cdk.json",
            "helmfile.yaml",
        ):
            self.assertNotIn(
                direct({**files, other: "{}\n"}, V_).status, self.NOT_PASS, other
            )


# ---------------------------------------------------------------- T4: invariants


def _fixer(path: str) -> bool:
    base = path.rsplit("/", 1)[-1]
    return (
        base.endswith((".lock", "-lock.json", "lock.hcl"))
        or base in ("dependabot.yml", "renovate.json", ".renovaterc.json")
        or path.startswith("docs/")
    )


POOL: list[tuple[str, str]] = [
    *((p, t) for p, t, _ in FOREIGN),
    ("package.json", '{"dependencies": {"a": "^1"}}\n'),
    ("requirements.txt", "flask>=2\n"),
    ("pkg/requirements.txt", "flask==2\n"),
    ("Dockerfile", f"FROM node:20@{SHA256}\n"),
    ("web/Dockerfile", "FROM node:20\n"),
    ("compose.yaml", f"services:\n  a:\n    image: x@{SHA256}\n"),
    (
        "main.tf",
        'terraform {\n  required_providers {\n    h = { source = "x/h", version = "~> 1" }\n  }\n}\n',
    ),
    ("go.mod", "module x\nrequire a v1.0.0\n"),
    ("Cargo.toml", '[dependencies]\na = "1"\n'),
    ("README.md", "# x\n"),
    ("src/app.py", "x = 1\n"),
]
POOL = [(p, t) for p, t in POOL if not _fixer(p)]


def inventory_empty(repo: checks.Repo, check: str) -> bool:
    c = checks.census(repo)
    if check in (U_, D_):
        return not checks.manifest_inventory(repo)
    if check == V_:
        files = checks.load_compose(repo)
        flows = checks.load_workflows(repo)
        compose_members, _ = checks._compose_image_members(repo, files)
        return not (
            c.dockerfiles
            or c.images
            or c.iac
            or checks.manifest_inventory(repo)
            or compose_members
            or checks._workflow_image_members(flows)
        )
    return not (c.state or checks.durable_state_files(repo, checks.load_compose(repo)))


class InvariantTests(unittest.TestCase):
    CHECKS = (U_, V_, D_, R_)

    def repo(self, rng: random.Random, size: int) -> dict[str, str]:
        return dict(rng.sample(POOL, size))

    def test_pass_and_not_applicable_are_earned_and_adding_a_file_never_helps(self):
        rng = random.Random(890)
        seen = set()
        for n in range(220):
            files = self.repo(rng, rng.randint(1, 5))
            repo = checks.Repo.from_files(files)
            before = {c: direct(files, c) for c in self.CHECKS}
            for check, got in before.items():
                seen.add((check, got.status))
                with self.subTest(n=n, check=check, status=got.status):
                    if got.status == checks.NOT_APPLICABLE or awaits_judgment(got):
                        self.assertTrue(inventory_empty(repo, check), sorted(files))
                    if got.status == checks.PASS and check in (U_, D_):
                        for p in checks.manifest_inventory(repo):
                            self.assertTrue(
                                checks._supported_manifest(p) or check == D_, p
                            )
            extra = rng.choice([x for x in POOL if x[0] not in files])
            more = {**files, extra[0]: extra[1]}
            for check, was in before.items():
                now = direct(more, check)
                with self.subTest(n=n, check=check, added=extra[0]):
                    if was.status in (checks.FAIL, checks.NOT_ASSESSED):
                        self.assertNotIn(
                            now.status,
                            (checks.PASS, checks.NOT_APPLICABLE),
                            (sorted(files), was.status, now.reason),
                        )
        self.assertGreaterEqual(len({s for _, s in seen}), 4)
        self.assertIn((U_, checks.PASS), seen)
        self.assertIn((V_, checks.NOT_ASSESSED), seen)

    def test_a_pass_has_no_unknown_member_and_every_inventoried_file_is_read(self):
        rng = random.Random(891)
        for n in range(150):
            files = self.repo(rng, rng.randint(1, 4))
            repo = checks.Repo.from_files(files)
            got = direct(files, U_)
            if got.status == checks.PASS:
                for p in checks.manifest_inventory(repo):
                    read = checks.read_manifest(repo, p)
                    self.assertIsNotNone(read, p)
                    self.assertTrue(all(m.state == G for m in read or []), (p, read))


# ------------------------------------------------------------ T5: judged guards


class JudgedGuardTests(unittest.TestCase):
    def entry(self, check: str, status: str, **kw: Any) -> dict[str, Any]:
        base = {
            "check_id": check,
            "status": status,
            "reason": None,
            "refs": None,
            "severity": None,
        }
        if status == "not-applicable":
            base["reason"] = checks.NA_REASONS[check][0]
        elif status != "pass":
            base["reason"] = "Needs X: read it"
        return {**base, **kw}

    def test_the_five_checks_are_judged_and_the_rest_deterministic(self):
        for c in (H_, F_, E_, D_, R_):
            self.assertIn(c, checks.MODEL_CHECK_IDS)
            self.assertNotIn(c, checks.CHECK_IDS)
        self.assertEqual(
            set(checks.PRIMARY_CHECKS) & set(checks.MODEL_CHECK_IDS), set()
        )

    def test_g1_not_applicable_is_refused_while_members_exist(self):
        repo = checks.Repo.from_files(
            {
                "docker-compose.yml": "services:\n  a:\n    image: x\n",
                "a.service": "[Service]\nExecStart=x\n",
                "b.timer": "[Timer]\n",
            }
        )
        with self.assertRaises(checks.BadInput) as err:
            checks.judged_rows([self.entry(H_, "not-applicable")], repo)
        self.assertIn("a.service", str(err.exception))
        self.assertIn("docker-compose.yml", str(err.exception))
        checks.judged_rows([self.entry(H_, "not-assessed")], repo)
        # An empty inventory accepts it.
        empty = checks.Repo.from_files({"README.md": "# x\n"})
        for c in (H_, F_, E_):
            rows = checks.judged_rows([self.entry(c, "not-applicable")], empty)
            self.assertEqual(
                next(r for r in rows if r.check_id == c).status, checks.NOT_APPLICABLE
            )

    def test_g2_pass_is_refused_while_the_floor_is_not_empty(self):
        files = {
            "app.py": 'import os\nA = os.environ["FOO_URL"]\n',
            "README.md": "# x\n",
        }
        repo = checks.Repo.from_files(files)
        self.assertEqual(
            checks.judged_context(repo)[E_]["floor"],
            ["app.py:2 FOO_URL is read and named in no doc"],
        )
        with self.assertRaises(checks.BadInput):
            checks.judged_rows([self.entry(E_, "pass", refs=["app.py:2"])], repo)
        fail = self.entry(E_, "fail", refs=["app.py:2"], severity="low")
        self.assertEqual(
            next(
                r for r in checks.judged_rows([fail], repo) if r.check_id == E_
            ).status,
            checks.FAIL,
        )
        documented = checks.Repo.from_files({**files, "README.md": "Set FOO_URL.\n"})
        self.assertEqual(checks.judged_context(documented)[E_]["floor"], [])
        ok = self.entry(E_, "pass", refs=["app.py:2"])
        self.assertEqual(
            next(
                r for r in checks.judged_rows([ok], documented) if r.check_id == E_
            ).status,
            checks.PASS,
        )

    def test_the_floor_is_only_strict_reads_outside_tests_and_comments(self):
        files = {
            "app.js": "// process.env.A\nconst {B, C: d} = process.env;\nprocess.env.PATH;\n",
            "tests/t.py": 'os.environ["T"]\n',
            "x.py": "e = os.environ\nx = os.environ[name]\n",
            "README.md": "B only\n",
        }
        floor = checks.judged_context(checks.Repo.from_files(files))[E_]["floor"]
        self.assertEqual(floor, ["app.js:2 C is read and named in no doc"])

    def test_the_context_is_printed_with_and_without_judged(self):
        with tempfile.TemporaryDirectory() as tmp:
            repos = fixtures.generate(Path(tmp) / "fx", only=["ops-gaps"])
            repo = repos["ops-gaps"]
            for extra in ([], ["--judged", str(Path(tmp) / "j.json")]):
                if extra:
                    Path(extra[1]).write_text("[]")
                done = subprocess.run(
                    [sys.executable, "-B", str(HERE / "checks.py"), str(repo), *extra],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                report = json.loads(done.stdout)
                ctx = report["judged_context"]
                self.assertEqual(sorted(ctx), sorted([H_, F_, E_, D_, R_]))
                self.assertIn("deploy/backup.timer", ctx[F_]["members"])
                self.assertEqual(
                    ctx[E_]["floor"],
                    ["app/main.py:3 API_TOKEN_URL is read and named in no doc"],
                )

    def test_a_bot_config_is_not_a_scheduled_job(self):
        bot_files = {
            ".github/dependabot.yml": "version: 2\nupdates:\n  - package-ecosystem: npm\n    directory: /\n    schedule:\n      interval: weekly\n",
            "renovate.json": '{"schedule": ["before 5am on monday"]}',
            ".github/renovate.json5": '{schedule: ["daily"]}',
            ".renovaterc.json": '{"schedule": ["daily"]}',
        }
        for path, text in bot_files.items():
            with self.subTest(path):
                ctx = checks.judged_context(checks.Repo.from_files({path: text}))
                self.assertEqual(ctx[F_]["members"], [])
        # A timer of the repo's own still is one.
        ctx = checks.judged_context(
            checks.Repo.from_files(
                {**bot_files, "deploy/x.timer": "OnCalendar=daily\n"}
            )
        )
        self.assertEqual(ctx[F_]["members"], ["deploy/x.timer"])

    def test_a_settings_library_puts_its_file_in_the_environment_inventory(self):
        for text in (
            "from pydantic_settings import BaseSettings\nclass S(BaseSettings):\n    key: str\n",
            "import dynaconf\n",
            "viper.AutomaticEnv()\n",
        ):
            ctx = checks.judged_context(checks.Repo.from_files({"app.py": text}))
            self.assertEqual(ctx["undocumented-env-var"]["members"], ["app.py"], text)
            with self.assertRaises(checks.BadInput):
                checks.judged_rows(
                    [
                        {
                            "check_id": "undocumented-env-var",
                            "status": "not-applicable",
                            "reason": "no environment variables read",
                            "refs": None,
                            "severity": None,
                        }
                    ],
                    checks.Repo.from_files({"app.py": text}),
                )


class DependencyUpdateToolJudgedTests(unittest.TestCase):
    """`dependency-update-tool` is judged over code's evidence: the model's verdict
    goes through the same guards as the other judged checks, with a floor from
    `bot_coverage_evidence`. Each repro is a repo where deterministic bot coverage
    once passed or missed what the bot does."""

    NPM: ClassVar[dict[str, str]] = {
        "package.json": '{"dependencies": {"a": "^1"}}\n',
        "package-lock.json": "{}\n",
    }
    PIP: ClassVar[dict[str, str]] = {"requirements.txt": "flask==2\n"}
    GO: ClassVar[dict[str, str]] = {
        "go.mod": "module x\n\ngo 1.21\n\nrequire example.invalid/a v1.0.0\n"
    }

    @staticmethod
    def dependabot(
        *updates: str, extra: str = "", interval: str = "weekly"
    ) -> dict[str, str]:
        body = "".join(
            f"  - package-ecosystem: {u}\n    directory: /\n"
            f"    schedule:\n      interval: {interval}\n"
            for u in updates
        )
        return {".github/dependabot.yml": "version: 2\nupdates:\n" + body + extra}

    def entry(self, status: str, **kw: Any) -> dict[str, Any]:
        base: dict[str, Any] = {
            "check_id": D_, "status": status, "reason": None, "refs": None,
            "severity": None,
        }  # fmt: skip
        if status == "not-applicable":
            base["reason"] = checks.NA_REASONS[D_][0]
        elif status != "pass":
            base["reason"] = "Needs X: read it"
        return {**base, **kw}

    def row(self, files: dict[str, str], status: str, **kw: Any) -> checks.CheckResult:
        repo = checks.Repo.from_files(files)
        rows = checks.judged_rows([self.entry(status, **kw)], repo)
        return next(r for r in rows if r.check_id == D_)

    def refused(self, files: dict[str, str], status: str, **kw: Any) -> str:
        with self.assertRaises(checks.BadInput) as err:
            self.row(files, status, **kw)
        return str(err.exception)

    def test_it_is_planned_and_not_primary(self):
        self.assertNotIn(D_, checks.PRIMARY_CHECKS)
        self.assertEqual(checks.NA_REASONS[D_], ("no dependency manifest",))
        repo = checks.Repo.from_files(self.NPM)
        self.assertNotIn(D_, {r.check_id for r in checks.run(repo)})
        # With no `--judged` it is planned and skipped, never a code pass.
        row = next(r for r in checks.judged_rows([], repo) if r.check_id == D_)
        self.assertEqual(
            (row.status, row.reason), (checks.NOT_ASSESSED, checks.NO_JUDGMENT)
        )

    def test_the_context_carries_the_evidence(self):
        files = {**self.NPM, **self.PIP, **self.dependabot("npm")}
        ctx = checks.judged_context(checks.Repo.from_files(files))[D_]
        self.assertEqual(ctx["members"], ["package.json", "requirements.txt"])
        self.assertEqual(
            ctx["manifests"], ["package.json (npm/bun)", "requirements.txt (pip)"]
        )
        self.assertEqual(ctx["bot_configs"], [".github/dependabot.yml"])
        self.assertEqual(ctx["reading"][0], "package.json: covered")
        self.assertTrue(ctx["reading"][1].startswith("requirements.txt: uncovered: "))
        self.assertEqual(len(ctx["floor"]), 1)
        self.assertIn("requirements.txt", ctx["floor"][0])

    def test_floor_a_not_applicable_is_refused_while_a_manifest_exists(self):
        for files in (
            self.NPM,
            {**self.NPM, **self.dependabot("npm")},
            {"setup.py": "x"},
            {"pyproject.toml": '[project]\nname = "x"\ndependencies = ["a"]\n'},
        ):
            with self.subTest(sorted(files)):
                self.assertIn("not-assessed", self.refused(files, "not-applicable"))
                self.assertEqual(
                    self.row(files, "not-assessed").status, checks.NOT_ASSESSED
                )
        # No manifest, or one a strict reader proves declares nothing, accepts it.
        for files in ({"README.md": "x"}, {"package.json": '{"name": "x"}'}):
            with self.subTest(sorted(files)):
                self.assertEqual(
                    self.row(files, "not-applicable").status, checks.NOT_APPLICABLE
                )

    def test_floor_b_pass_is_refused_when_code_proves_a_gap(self):
        off = "version: 2\nupdates:\n  - package-ecosystem: npm\n    directory: /\n"
        sched = "    schedule:\n      interval: weekly\n"
        web = self.dependabot("npm")[".github/dependabot.yml"].replace(
            "directory: /", "directory: /web"
        )
        cases = {
            "no bot config at all": ({}, "no bot config"),
            "prose is not a bot": (
                {"README.md": "Bump the dependencies every month.\n"},
                "no bot config",
            ),
            "no entry names the ecosystem": (
                self.dependabot("github-actions"),
                "no bot entry names",
            ),
            "one manifest of two uncovered": (
                {**self.PIP, **self.dependabot("npm")},
                "requirements.txt: no bot entry names",
            ),
            "renovate enabled false": (
                {"renovate.json": '{"enabled": false}'}, "switched off",
            ),
            "renovate :disableRenovate": (
                {"renovate.json": '{"extends": [":disableRenovate"]}'}, "switched off",
            ),
            # An unread note elsewhere in a Dependabot file does not make go.mod's
            # ecosystem a name the file might hold: every update item is read.
            "dependabot unknown top key": (
                {**self.GO, **self.dependabot("npm", extra="foo: bar\n")},
                "go.mod: no bot entry names",
            ),
            "dependabot unread interval": (
                {**self.GO, **self.dependabot("npm", interval="hourly")},
                "go.mod: no bot entry names",
            ),
            "renovate enabled false over an unread preset": (
                {"renovate.json": '{"extends": ["github>o/r"], "enabled": false}'},
                "switched off",
            ),
            "renovate enabled false beside an unread option": (
                {"renovate.json": '{"prCreation": "approval", "enabled": false}'},
                "switched off",
            ),
            "renovate disabled after an unread preset": (
                {"renovate.json": '{"extends": ["github>o/r", ":disableRenovate"]}'},
                "switched off",
            ),
            "renovate disabled after an enable the config undoes": (
                {
                    "renovate.json": '{"extends": [":disableRenovate", ":enableRenovate",'
                    ' ":disableRenovate"]}'
                },
                "switched off",
            ),
            "renovate rule disables every package": (
                {
                    "renovate.json": '{"packageRules": [{"matchPackageNames": ["*"],'
                    ' "enabled": false}]}'
                },
                "switched off",
            ),
            "a rule * off beside vulnerabilityAlerts enabled false": (
                {
                    "renovate.json": '{"vulnerabilityAlerts": {"enabled": false},'
                    ' "packageRules": [{"matchPackageNames": ["*"], "enabled": false}]}'
                },
                "switched off",
            ),
            "a rule * off beside osvVulnerabilityAlerts false": (
                {
                    "renovate.json": '{"osvVulnerabilityAlerts": false,'
                    ' "packageRules": [{"matchPackageNames": ["*"], "enabled": false}]}'
                },
                "switched off",
            ),
            "a rule * off after a rule that enables a package": (
                {
                    "renovate.json": '{"packageRules": [{"matchPackageNames": ["a"],'
                    ' "enabled": true}, {"matchPackageNames": ["*"], "enabled": false}]}'
                },
                "switched off",
            ),
            "an item whose folder does not reach the manifest": (
                {".github/dependabot.yml": web},
                "no live entry's folder reaches it",
            ),
            "an off item at the root and a live item whose folder does not reach it": (
                {
                    ".github/dependabot.yml": off
                    + sched
                    + "    open-pull-requests-limit: 0\n"
                    + web.split("updates:\n")[1]
                },
                "open-pull-requests-limit: 0",
            ),
            "the first renovate config is the effective one": (
                {
                    "renovate.json": '{"enabled": false}',
                    ".github/renovate.json": "{}",
                },
                "switched off",
            ),
            "dependabot limit 0": (
                {
                    ".github/dependabot.yml": off
                    + sched
                    + "    open-pull-requests-limit: 0\n"
                },
                "open-pull-requests-limit: 0",
            ),
            "dependabot ignores all": (
                {
                    ".github/dependabot.yml": off
                    + sched
                    + '    ignore:\n      - dependency-name: "*"\n'
                },
                "ignores every dependency",
            ),
        }  # fmt: skip
        for label, (bots, gap) in cases.items():
            files = {**self.NPM, **bots}
            with self.subTest(label):
                floor = checks.judged_context(checks.Repo.from_files(files))[D_][
                    "floor"
                ]
                self.assertTrue(any(gap in line for line in floor), floor)
                self.assertIn(gap, self.refused(files, "pass", refs=["package.json:1"]))
                # What code proves is a gap can still be judged a fail or not read.
                failed = self.row(
                    files, "fail", refs=["package.json:1"], severity="low"
                )
                self.assertEqual(failed.status, checks.FAIL)
                self.assertEqual(failed.paths, ["package.json"])
                self.assertEqual(
                    self.row(files, "not-assessed").status, checks.NOT_ASSESSED
                )

    def test_floor_b_does_not_stop_a_pass_it_cannot_disprove(self):
        files = {**self.NPM, **self.dependabot("npm")}
        self.assertEqual(
            checks.judged_context(checks.Repo.from_files(files))[D_]["floor"], []
        )
        ok = self.row(files, "pass", refs=[".github/dependabot.yml:1"])
        self.assertEqual((ok.status, ok.mode), (checks.PASS, "static"))
        # A config the code cannot read is the model's to judge, not a floor.
        unread = {**self.NPM, "renovate.json5": "{}\n"}
        self.assertEqual(
            checks.judged_context(checks.Repo.from_files(unread))[D_]["floor"], []
        )
        self.assertEqual(
            self.row(unread, "pass", refs=["renovate.json5:1"]).status, checks.PASS
        )

    def test_floor_b_is_not_set_where_a_config_may_name_the_ecosystem(self):
        """The floor is what code proves. An update item whose ecosystem is unread, a
        Dependabot file outside the subset or an unread Renovate config may be the
        one that covers go.mod, so a pass stays the model's to judge. A readable
        enable after `:disableRenovate`, or an own `enabled: true`, undoes it."""
        npm = self.dependabot("npm")[".github/dependabot.yml"]
        head = "version: 2\nupdates:\n"
        item = "    directory: /\n    schedule:\n      interval: weekly\n"
        cases = {
            "an update item that is not a mapping": {
                ".github/dependabot.yml": npm + "  - just-a-string\n"
            },
            "an update item with no ecosystem": {
                ".github/dependabot.yml": npm + "  - directory: /\n"
            },
            "an update item with a non-string ecosystem": {
                ".github/dependabot.yml": npm + "  - package-ecosystem: [go]\n" + item
            },
            "an item for the ecosystem with no readable directory": {
                ".github/dependabot.yml": npm
                + "  - package-ecosystem: gomod\n    schedule:\n"
                "      interval: weekly\n"
            },
            "updates that is not a list": {".github/dependabot.yml": head + "  x: 1\n"},
            "version 1": {".github/dependabot.yml": npm.replace("2", "1", 1)},
            "outside the YAML subset": {".github/dependabot.yml": "x: &a 1\n"},
            "an unread Renovate config beside Dependabot": {
                **self.dependabot("npm"),
                "renovate.json5": "{}\n",
            },
            "unreadable renovate.json": {"renovate.json": "{"},
            "preset read after :disableRenovate": {
                "renovate.json": '{"extends": [":disableRenovate", "github>o/r"]}'
            },
            ":enableRenovate after :disableRenovate": {
                "renovate.json": '{"extends": [":disableRenovate", ":enableRenovate"]}'
            },
            "own enabled true over :disableRenovate": {
                "renovate.json": '{"extends": [":disableRenovate"], "enabled": true}'
            },
            "ignorePresets may drop :disableRenovate": {
                "renovate.json": '{"extends": [":disableRenovate"], '
                '"ignorePresets": [":disableRenovate"]}'
            },
            "a later rule enables a package again": {
                "renovate.json": '{"packageRules": [{"matchPackageNames": ["*"],'
                ' "enabled": false}, {"matchPackageNames": ["a"], "enabled": true}]}'
            },
            "a rule * off beside a preset that may re-enable updates": {
                "renovate.json": '{"extends": ["security:only-security-updates"],'
                ' "packageRules": [{"matchPackageNames": ["*"], "enabled": false}]}'
            },
            "a rule * off beside a preset the code cannot read": {
                "renovate.json": '{"extends": ["github>o/r"],'
                ' "packageRules": [{"matchPackageNames": ["*"], "enabled": false}]}'
            },
            "a rule * off beside osvVulnerabilityAlerts true": {
                "renovate.json": '{"osvVulnerabilityAlerts": true,'
                ' "packageRules": [{"matchPackageNames": ["*"], "enabled": false}]}'
            },
            "a rule * off beside vulnerabilityAlerts": {
                "renovate.json": '{"vulnerabilityAlerts": {"labels": ["security"]},'
                ' "packageRules": [{"matchPackageNames": ["*"], "enabled": false}]}'
            },
            "a rule that disables a named package only": {
                "renovate.json": '{"packageRules": [{"matchPackageNames": ["zzz"],'
                ' "enabled": false}]}'
            },
            "a rule with a second matcher": {
                "renovate.json": '{"packageRules": [{"matchPackageNames": ["*"],'
                ' "matchUpdateTypes": ["major"], "enabled": false}]}'
            },
            "the other renovate file is not the effective one": {
                "renovate.json": "{}",
                ".github/renovate.json": '{"enabled": false}',
            },
        }
        for label, bots in cases.items():
            files = {**self.NPM, **self.GO, **bots}
            with self.subTest(label):
                floor = checks.judged_context(checks.Repo.from_files(files))[D_][
                    "floor"
                ]
                self.assertFalse(
                    [x for x in floor if "no bot entry names" in x or "switched" in x],
                    floor,
                )
                ref = next(p for p in bots if p != "README.md") + ":1"
                self.assertEqual(
                    self.row(files, "pass", refs=[ref]).status, checks.PASS
                )

    def test_floor_b_a_folder_above_the_manifest_may_reach_it(self):
        files = {"web/package.json": self.NPM["package.json"], **self.dependabot("npm")}
        ctx = checks.judged_context(checks.Repo.from_files(files))[D_]
        self.assertEqual(ctx["floor"], [])
        self.assertEqual(
            self.row(files, "pass", refs=[".github/dependabot.yml:1"]).status,
            checks.PASS,
        )

    def test_floor_b_a_glob_with_an_exclude_path_caveat_is_the_models_to_judge(self):
        """`directories: ['/apps/*']` reaches apps/a, and `exclude-paths` names that
        manifest: code cannot say the caveat applies (a glob may be matched
        differently), so the floor stays empty and a pass is accepted, while the
        context still carries the caveat for the model to weigh."""
        text = (
            "version: 2\nupdates:\n  - package-ecosystem: npm\n    directories:\n"
            "      - /apps/*\n    exclude-paths:\n      - apps/a/package.json\n"
            "    schedule:\n      interval: weekly\n"
        )
        files = {
            "apps/a/package.json": self.NPM["package.json"],
            "apps/a/package-lock.json": "{}\n",
            ".github/dependabot.yml": text,
        }
        ctx = checks.judged_context(checks.Repo.from_files(files))[D_]
        self.assertEqual(ctx["floor"], [])
        self.assertTrue(any("exclude" in line for line in ctx["reading"]), ctx)
        self.assertEqual(
            self.row(files, "pass", refs=[".github/dependabot.yml:1"]).status,
            checks.PASS,
        )

    def test_floor_b_switched_off_counts_only_where_no_other_entry_covers(self):
        """A switched-off config is a floor entry for a manifest only when no other
        readable entry covers that manifest, and its line says switched off."""
        off_item = "    open-pull-requests-limit: 0\n"

        def item(eco: str, where: str = "/") -> str:
            return (
                f"  - package-ecosystem: {eco}\n    directory: {where}\n"
                "    schedule:\n      interval: weekly\n" + off_item
            )

        cases = {
            "renovate off beside a Dependabot entry that covers it": {
                **self.dependabot("npm"),
                "renovate.json": '{"enabled": false}',
            },
            "an off item beside a live item for the same ecosystem": self.dependabot(
                "npm", "github-actions", extra=item("github-actions", "/sub")
            ),
            "an off item for the manifest's ecosystem beside a live one": self.dependabot(
                "npm", extra=item("npm", "/sub")
            ),
            "an off item for an ecosystem no manifest uses": self.dependabot(
                "npm", extra=item("docker")
            ),
        }
        for label, bots in cases.items():
            files = {**self.NPM, **bots}
            with self.subTest(label):
                floor = checks.judged_context(checks.Repo.from_files(files))[D_][
                    "floor"
                ]
                self.assertEqual(floor, [])
                self.assertEqual(
                    self.row(files, "pass", refs=["package.json:1"]).status, checks.PASS
                )
        # A manifest the live entry does not cover is still floored, as switched off.
        files = {
            **self.NPM,
            **self.GO,
            **self.dependabot("npm"),
            "renovate.json": '{"enabled": false}',
        }
        floor = checks.judged_context(checks.Repo.from_files(files))[D_]["floor"]
        self.assertEqual(len(floor), 1)
        self.assertTrue(
            floor[0].startswith("go.mod: switched off: renovate.json"), floor
        )
        for bots in (
            {"renovate.json": '{"enabled": false}'},
            {
                ".github/dependabot.yml": self.dependabot("npm")[
                    ".github/dependabot.yml"
                ]
                + off_item
            },
        ):
            floor = checks.judged_context(checks.Repo.from_files({**self.NPM, **bots}))[
                D_
            ]["floor"]
            self.assertEqual(len(floor), 1, floor)
            self.assertTrue(floor[0].startswith("package.json: switched off: "), floor)

    def test_floor_b_an_ecosystem_that_may_cover_is_not_a_floor(self):
        """The table lists `pip` for requirements files, but Dependabot's `uv`
        update may reach them too and that is unverified: may-cover, never a floor."""
        reqs = {"requirements.txt": "flask==2\nrequests==2\n"}
        for eco in ("uv", "pip"):
            files = {**reqs, **self.dependabot(eco)}
            with self.subTest(eco):
                ctx = checks.judged_context(checks.Repo.from_files(files))[D_]
                self.assertEqual(ctx["floor"], [])
                self.assertEqual(
                    self.row(files, "pass", refs=["requirements.txt:1"]).status,
                    checks.PASS,
                )
        # A uv item is not read as covering them, only as maybe.
        row = checks.bot_coverage_evidence(
            checks.Repo.from_files({**reqs, **self.dependabot("uv")})
        )
        self.assertEqual([m.state for m in row.members], [checks.UNKNOWN])
        # An ecosystem that cannot plausibly cover them is still a floor.
        files = {**reqs, **self.dependabot("npm")}
        floor = checks.judged_context(checks.Repo.from_files(files))[D_]["floor"]
        self.assertEqual(floor, ["requirements.txt: no bot entry names its ecosystem"])

    def test_floor_b_a_may_cover_ecosystem_must_still_reach_the_folder(self):
        """A `uv` item may cover a requirements file or Pipfile, but only from a
        folder that can reach it: one beside the manifest covers nothing."""
        bot = (
            "version: 2\nupdates:\n  - package-ecosystem: uv\n    directory: {d}\n"
            "    schedule:\n      interval: weekly\n"
        )
        for manifest, body in (
            ("requirements.txt", "flask==2\n"),
            ("Pipfile", '[packages]\nflask = "==2"\n'),
        ):
            for directory, floored in (("/sub", True), ("/", False)):
                files = {
                    manifest: body,
                    ".github/dependabot.yml": bot.format(d=directory),
                }
                with self.subTest(manifest=manifest, directory=directory):
                    ctx = checks.judged_context(checks.Repo.from_files(files))[D_]
                    self.assertEqual(bool(ctx["floor"]), floored, ctx["floor"])
                    if floored:
                        with self.assertRaises(checks.BadInput):
                            self.row(files, "pass", refs=[f"{manifest}:1"])
                    else:
                        got = self.row(files, "pass", refs=[f"{manifest}:1"])
                        self.assertEqual(got.status, checks.PASS)

    def test_a_routine_without_a_bot_config_cannot_pass(self):
        """Owner decision: `dependency-update-tool` passes only on a bot config. A
        scheduled workflow, a script or prose that bumps dependencies is context for a
        fail or not-assessed, never a pass."""
        workflow = (
            "on:\n  schedule:\n    - cron: '0 0 * * 1'\njobs:\n  bump:\n"
            "    runs-on: ubuntu-latest\n    steps:\n      - run: cargo update\n"
            "      - name: update dependencies and open a PR\n"
            "        uses: peter-evans/create-pull-request@v6\n"
        )
        files = {
            "Cargo.toml": "[package]\nname = 'x'\nversion = '0.1.0'\n"
            "[dependencies]\nserde = '1'\n",
            ".github/workflows/bump.yml": workflow,
            "Makefile": "bump:\n\techo update the dependencies\n",
            "README.md": "We bump the dependencies every month.\n",
        }
        ctx = checks.judged_context(checks.Repo.from_files(files))[D_]
        self.assertEqual(ctx["bot_configs"], [])
        self.assertIn("no bot config file is tracked", ctx["floor"])
        for ref in (".github/workflows/bump.yml:8", "Makefile:2", "README.md:1"):
            with self.subTest(ref):
                self.assertIn("no bot config", self.refused(files, "pass", refs=[ref]))
        failed = self.row(
            files, "fail", refs=[".github/workflows/bump.yml:8"], severity="low"
        )
        self.assertEqual(failed.status, checks.FAIL)

    def test_another_bot_config_is_unread_not_absent(self):
        """A self-hosted Renovate config or another bot's file is a bot config the
        code does not read: no "no bot config" floor, and the manifest reads unread."""
        renovate_js = (
            "module.exports = { platform: 'github', repositories: ['o/r'] };\n"
        )
        cases = {
            "renovate-config.js": {"renovate-config.js": renovate_js},
            "renovate.config.js": {"renovate.config.js": renovate_js},
            ".pyup.yml": {".pyup.yml": "update: all\n"},
            "a root config.js that names renovate": {
                "config.js": "// renovate self-hosted\n" + renovate_js
            },
        }
        for label, bots in cases.items():
            files = {**self.NPM, **bots}
            path = next(iter(bots))
            with self.subTest(label):
                ctx = checks.judged_context(checks.Repo.from_files(files))[D_]
                self.assertEqual(ctx["floor"], [])
                self.assertEqual(ctx["bot_configs"], [path])
                self.assertTrue(ctx["reading"][0].startswith("package.json: unread"))
                self.assertEqual(
                    self.row(files, "pass", refs=[path + ":1"]).status, checks.PASS
                )
        # A config.js that is not a bot's stays absent.
        plain = {**self.NPM, "config.js": "module.exports = { port: 80 };\n"}
        ctx = checks.judged_context(checks.Repo.from_files(plain))[D_]
        self.assertEqual(ctx["bot_configs"], [])
        self.assertIn("no bot config file is tracked", ctx["floor"])

    def test_floor_c_pass_and_fail_need_verified_refs_and_fail_a_severity(self):
        files = {**self.NPM, **self.dependabot("npm")}
        for refs in (None, [], ["nowhere.yml:1"], [".github/dependabot.yml:99"]):
            with self.subTest(refs=refs):
                self.refused(files, "pass", refs=refs)
                self.refused(files, "fail", refs=refs, severity="low")
        self.refused(files, "fail", refs=["package.json:1"])  # no severity
        self.refused(files, "fail", refs=["package.json:1"], severity="critical")
        self.refused(files, "not-assessed", refs=["package.json:1"])
        self.refused(files, "pass", refs=["package.json:1"], reason="fine")
        self.assertEqual(
            self.row(files, "fail", refs=["package.json:1"], severity="med").severity,
            "med",
        )

    def test_bot_behaviour_the_code_cannot_see_never_gives_a_code_pass(self):
        """Presets, regex package names, rule-scoped ignores and approval gates
        changed what a bot does where the old reader said covered or passed."""
        configs = {
            "only-security-updates preset": {"extends": ["security:only-security-updates"]},
            "regex matchPackageNames off": {
                "packageRules": [{"matchPackageNames": ["/.*/"], "enabled": False}]
            },
            "rule-scoped ignoreDeps": {
                "packageRules": [{"matchPackageNames": ["*"], "ignoreDeps": ["a"]}]
            },
            "approval preset": {"extends": [":dependencyDashboardApproval"]},
            "approveMajorUpdates preset": {"extends": [":approveMajorUpdates"]},
        }  # fmt: skip
        for label, config in configs.items():
            files = {**self.NPM, "renovate.json": json.dumps(config)}
            repo = checks.Repo.from_files(files)
            with self.subTest(label):
                self.assertNotIn(D_, {r.check_id for r in checks.run(repo)})
                row = next(r for r in checks.judged_rows([], repo) if r.check_id == D_)
                self.assertEqual(row.status, checks.NOT_ASSESSED)
                ctx = checks.judged_context(repo)[D_]
                self.assertEqual(ctx["bot_configs"], ["renovate.json"])
                self.assertEqual(len(ctx["reading"]), 1)
                # The model reads the config and decides; code only lowers.
                self.assertEqual(
                    self.row(
                        files, "fail", refs=["renovate.json:1"], severity="low"
                    ).status,
                    checks.FAIL,
                )


# ----------------------------------------------------------- the decision tests


class DependencyUpdateToolTests(unittest.TestCase):
    MANIFEST: ClassVar[dict[str, str]] = {
        "package.json": '{"dependencies": {"a": "^1"}}\n',
        "package-lock.json": "{}\n",
    }

    def test_a_bot_config_that_applies_passes(self):
        npm = (
            "version: 2\nupdates:\n  - package-ecosystem: npm\n    directory: /\n"
            "    schedule:\n      interval: weekly\n"
        )
        for files in (
            {".github/dependabot.yml": npm}, {".github/dependabot.yaml": npm},
            {"renovate.json": "{}"}, {".github/renovate.json": '{"extends": []}'},
            {".gitlab/renovate.json": "{}"}, {".renovaterc.json": '{"enabled": true}'},
            {"package.json": '{"renovate": {}, "dependencies": {"a": "^1"}}'},
        ):  # fmt: skip
            got = direct({**self.MANIFEST, **files}, D_)
            self.assertEqual(got.status, checks.PASS, files)

    def test_a_config_that_does_not_apply_or_is_not_read(self):
        actions = "version: 2\nupdates:\n  - package-ecosystem: github-actions\n    directory: /\n"
        cases = {
            "only github-actions": (
                {".github/dependabot.yml": actions},
                checks.NOT_ASSESSED,
            ),
            "no updates": (
                {".github/dependabot.yml": "version: 2\n"},
                checks.NOT_ASSESSED,
            ),
            "not parsed": (
                {".github/dependabot.yml": "x: &a 1\n"},
                checks.NOT_ASSESSED,
            ),
            "disabled": ({"renovate.json": '{"enabled": false}'}, checks.FAIL),
            "enabled is not a boolean": (
                {"renovate.json": '{"enabled": "no"}'},
                checks.NOT_ASSESSED,
            ),
            "not JSON": ({"renovate.json": "{"}, checks.NOT_ASSESSED),
            "a null renovate key": (
                {"package.json": '{"renovate": null, "dependencies": {"a": "^1"}}'},
                checks.FAIL,
            ),
            "nothing": ({}, checks.FAIL),
        }
        for label, (files, want) in cases.items():
            with self.subTest(label):
                self.assertEqual(direct({**self.MANIFEST, **files}, D_).status, want)

    def test_prose_never_passes_it(self):
        for path, text in {
            "README.md": "Bump the dependencies every month.\n",
            "docs/ops.md": "We use dependabot.\n",
            "Makefile": "up:\n\techo update the packages\n",
            ".github/workflows/x.yml": "# renovate runs elsewhere\non: push\njobs: {}\n",
        }.items():
            got = direct({**self.MANIFEST, path: text}, D_)
            self.assertEqual(got.status, checks.NOT_ASSESSED, path)
            self.assertIn(path, got.reason or "")
        got = direct(
            {**self.MANIFEST, "README.md": "Update the logo when it changes.\n"}, D_
        )
        self.assertEqual((got.status, got.paths), (checks.FAIL, ["package.json"]))

    def test_not_applicable_only_with_no_manifest(self):
        self.assertEqual(direct({"README.md": "x"}, D_).status, checks.NOT_APPLICABLE)
        # A strict reader that proves a manifest declares nothing drops it.
        self.assertEqual(
            direct({"package.json": '{"name": "x"}'}, D_).status,
            checks.NOT_APPLICABLE,
        )
        self.assertEqual(direct({"setup.py": "x"}, D_).status, checks.FAIL)


class UnboundedRangeTests(unittest.TestCase):
    def test_each_manifest_kind_is_read(self):
        cases = {
            "package.json": (
                '{"dependencies": {"a": "^1", "b": ">=2"}, "devDependencies": {"c": "*"}}',
                ["dependencies.b", "devDependencies.c"],
            ),
            "requirements.txt": (
                "# c\nflask>=2\nrequests==2.31\nnumpy\n",
                ["flask>=2", "numpy"],
            ),
            "requirements-dev.txt": ("pytest>=8,<9\nblack>=24\n", ["black>=24"]),
            "requirements/base.in": ("a>=1\n", ["a>=1"]),
        }
        for name, (text, flagged) in cases.items():
            got = one_check({name: text}, U_)
            self.assertEqual((got.status, got.severity), (checks.FAIL, "low"), name)
            for item in flagged:
                self.assertIn(item, got.detail or "", name)

    @unittest.skipIf(checks._tomllib is None, "needs Python 3.11 for tomllib")
    def test_toml_manifests_are_read(self):
        got = one_check(
            {
                "Cargo.toml": '[dependencies]\nrand = ">=0.8"\ntokio = { version = "*" }\nserde = "1.0"\n'
            },
            U_,
        )
        self.assertEqual(got.status, checks.FAIL)
        self.assertIn("rand", got.detail or "")
        self.assertIn("tokio", got.detail or "")
        self.assertNotIn("serde", got.detail or "")
        got = one_check(
            {
                "pyproject.toml": '[project]\nname = "x"\ndependencies = ["flask>=2", "attrs>=23,<25"]\n'
            },
            U_,
        )
        self.assertIn("flask", got.detail or "")
        self.assertNotIn("attrs", got.detail or "")

    def test_an_unbounded_range_beside_an_unread_manifest_is_a_fail_that_says_so(self):
        got = one_check(
            {
                "package.json": '{"dependencies": {"a": "*"}}',
                "Gemfile": "gem 'rails'\n",
            },
            U_,
        )
        self.assertEqual((got.status, got.model_reads), (checks.FAIL, True))
        self.assertIn("Gemfile", got.detail or "")

    def test_any_other_manifest_is_not_assessed_and_a_declaring_none_is_dropped(self):
        for name in ("pom.xml", "Gemfile", "setup.py", "composer.json"):
            got = one_check({name: "x"}, U_)
            self.assertEqual(got.status, checks.NOT_ASSESSED, name)
            self.assertTrue(got.model_reads)
        self.assertEqual(
            one_check({"package.json": "{"}, U_).status, checks.NOT_ASSESSED
        )
        self.assertEqual(
            one_check({"go.mod": "module x\n"}, U_).status, checks.NOT_APPLICABLE
        )
        self.assertEqual(
            one_check({"go.mod": "module x\nrequire a v1.0.0\n"}, U_).status,
            checks.PASS,
        )
        self.assertEqual(
            one_check({"README.md": "x"}, U_).status, checks.NOT_APPLICABLE
        )

    def test_a_manifest_is_inventoried_whatever_its_name_says_about_tests(self):
        for name in (
            "requirements_test.in",
            "tests/requirements.txt",
            "ci/test-requirements.txt",
            "requirements.test.txt",
        ):
            with self.subTest(name=name):
                self.assertEqual(direct({name: "flask\n"}, U_).status, checks.FAIL)
        self.assertEqual(
            direct({"vendor/x/requirements.txt": "flask\n"}, U_).status,
            checks.NOT_APPLICABLE,
        )

    def test_a_json_key_given_twice_is_not_read_by_guessing(self):
        row = direct({"package.json": '{"dependencies": {"a": "*", "a": "^1"}}'}, U_)
        self.assertEqual(row.status, checks.NOT_ASSESSED)


class VersionPinningTests(unittest.TestCase):
    def test_each_defect_and_each_pass(self):
        d = f"@sha256:{H64}"
        providers = lambda body: (
            f'terraform {{\n  required_providers {{\n    h = {{\n      source = "x/h"\n{body}    }}\n  }}\n}}\n'
        )
        lock = {".terraform.lock.hcl": ""}
        cases = {
            "a Dockerfile tag": (
                {"Dockerfile": "FROM alpine:3.19\n"},
                checks.FAIL,
                "low",
            ),
            "a Dockerfile with no tag": (
                {"Dockerfile": "FROM alpine\n"},
                checks.FAIL,
                "low",
            ),
            "a Dockerfile :latest": (
                {"Dockerfile": "FROM alpine:latest\n"},
                checks.FAIL,
                "low",
            ),
            "a Dockerfile digest": (
                {"Dockerfile": f"FROM alpine:3.19{d}\n"},
                checks.PASS,
                None,
            ),
            "a compose tag": (
                {"docker-compose.yml": "services:\n  a:\n    image: x:1\n"},
                checks.FAIL,
                "low",
            ),
            "a compose latest": (
                {"docker-compose.yml": "services:\n  a:\n    image: x:latest\n"},
                checks.FAIL,
                "low",
            ),
            "a built compose image": (
                {
                    "docker-compose.yml": "services:\n  a:\n    build: .\n    image: x:1\n",
                    "Dockerfile": "FROM scratch\n",
                },
                checks.PASS,
                None,
            ),
            "a provider with no version": (
                {"main.tf": providers(""), **lock},
                checks.FAIL,
                "med",
            ),
            "a provider with a lower bound only": (
                {"main.tf": providers('      version = ">= 1.0"\n'), **lock},
                checks.FAIL,
                "low",
            ),
            "a bounded provider": (
                {"main.tf": providers('      version = "~> 1.0"\n'), **lock},
                checks.PASS,
                None,
            ),
            "IaC with no lock file": (
                {"main.tf": providers('      version = "~> 1.0"\n')},
                checks.FAIL,
                "low",
            ),
            "a manifest with no lockfile": (
                {"package.json": '{"dependencies": {"a": "1"}}'},
                checks.FAIL,
                "low",
            ),
            "a manifest with its lockfile": (
                {
                    "package.json": '{"dependencies": {"a": "1"}}',
                    "package-lock.json": "{}",
                },
                checks.PASS,
                None,
            ),
            "a lockfile in an ancestor folder": (
                {
                    "web/package.json": '{"dependencies": {"a": "1"}}',
                    "package-lock.json": "{}",
                },
                checks.PASS,
                None,
            ),
            "pinned requirements": (
                {"requirements.txt": "a==1\nb===2\n"},
                checks.PASS,
                None,
            ),
            "unpinned requirements": (
                {"requirements.txt": "a>=1\n"},
                checks.FAIL,
                "low",
            ),
            "requirements compiled from an .in": (
                {"requirements.txt": "a>=1\n", "requirements.in": "a\n"},
                checks.PASS,
                None,
            ),
            "a go.mod and its sum": (
                {"go.mod": "module x\nrequire a v1.0.0\n", "go.sum": ""},
                checks.PASS,
                None,
            ),
            "a go.mod with no sum": (
                {"go.mod": "module x\nrequire a v1.0.0\n"},
                checks.FAIL,
                "low",
            ),
            "a Gemfile and its lock": (
                {"Gemfile": "gem 'a'\n", "Gemfile.lock": ""},
                checks.PASS,
                None,
            ),
            "a pom": ({"pom.xml": "<dependency/>"}, checks.NOT_ASSESSED, None),
            "a k8s image": (
                {"d.yaml": "kind: Deployment\nimage: nginx:1\n"},
                checks.NOT_ASSESSED,
                None,
            ),
            "nothing to pin": ({"README.md": "x"}, checks.NOT_APPLICABLE, None),
        }
        for label, (files, status, severity) in cases.items():
            with self.subTest(label):
                got = one_check(files, V_)
                self.assertEqual(got.status, status, (got.reason, got.detail))
                if status == checks.FAIL:
                    self.assertEqual(got.severity, severity)

    def test_a_workflow_image_is_read(self):
        wf = "on: push\njobs:\n  j:\n    runs-on: ubuntu-latest\n    container: node:20\n    steps:\n      - run: x\n"
        self.assertEqual(
            one_check({".github/workflows/a.yml": wf}, V_).status, checks.FAIL
        )
        pinned = wf.replace("node:20", f"node:20@sha256:{H64}")
        self.assertEqual(
            one_check({".github/workflows/a.yml": pinned}, V_).status, checks.PASS
        )

    def test_a_dockerfile_syntax_directive_is_an_image_to_pin(self):
        body = f"FROM nginx@sha256:{'a' * 64}\n"
        pinned = f"# syntax=docker/dockerfile:1@sha256:{'b' * 64}\n" + body
        cases = {
            "# syntax=docker/dockerfile:1\n" + body: checks.FAIL,
            pinned: checks.PASS,
            "# check=skip=all\n" + body: checks.PASS,
            "# zz=1\n" + body: checks.NOT_ASSESSED,
            "# syntax=${S}\n" + body: checks.NOT_ASSESSED,
            "# a comment\n# syntax=docker/dockerfile:1\n" + body: checks.PASS,
        }
        for text, want in cases.items():
            with self.subTest(text=text[:40]):
                got = direct({"Dockerfile": text}, V_)
                self.assertEqual(got.status, want, (got.reason, got.detail))

    def test_a_compose_top_level_key_outside_the_specification_is_unknown(self):
        svc = f"services:\n  a:\n    image: nginx@sha256:{'a' * 64}\n"
        self.assertEqual(direct({"compose.yaml": svc}, V_).status, checks.PASS)
        for extra in ("zz: 1\n", "models:\n  m:\n    model: ai/x\n"):
            with self.subTest(extra=extra):
                got = direct({"compose.yaml": svc + extra}, V_)
                self.assertEqual(got.status, checks.NOT_ASSESSED)
        self.assertEqual(
            direct({"compose.yaml": svc + "x-a: 1\nvolumes: {}\n"}, V_).status,
            checks.PASS,
        )


class FailedReadTests(unittest.TestCase):
    def test_a_file_that_cannot_be_read_is_an_error_row_never_a_pass(self):
        def reader(path: str) -> str:
            raise PermissionError(path)

        repo = checks.Repo(
            ["package.json", "app.py", "crontab", "docker-compose.yml"], reader
        )
        got = by_id(checks.run(repo))
        for check in (U_, V_):
            self.assertEqual(got[check].status, checks.ERROR, check)
        self.assertNotIn(D_, got)  # judged: its evidence reader raises, not passes
        self.assertNotIn(R_, got)  # judged too; the code's own reading is the row
        judged = by_id(checks.judged_rows([], repo, {}))
        self.assertEqual(judged[R_].status, checks.ERROR)
        with self.assertRaises(PermissionError):
            checks.bot_coverage_evidence(repo)
        self.assertEqual(
            checks.run_state(list(got.values())),
            "failed"
            if all(r.status == checks.ERROR for r in got.values())
            else "partial",
        )


class RunbookJudgedTests(unittest.TestCase):
    """`runbook-current` is judged over the code's reading: the code never says
    `not-applicable` itself, the model judges "no durable state", and the judgment
    is refused wherever the code found any state evidence."""

    ENTRY: ClassVar[dict[str, Any]] = {
        "check_id": "runbook-current",
        "status": "not-applicable",
        "reason": "no durable state",
        "refs": None,
        "severity": None,
    }
    STATE: ClassVar[dict[str, dict[str, str]]] = {
        "a tracked SQLite file": {"data/app.db": "SQLite format 3\x00"},
        "a Django migration": {"app/migrations/0001_initial.py": "x = 1\n"},
        "a Rails migration": {"db/migrate/2024_create_a.rb": "create_table :a\n"},
        "a database driver": {"requirements.txt": "psycopg2-binary==2.9.9\n"},
        "an example of a database tool's file": {"alembic.ini.example": "[alembic]\n"},
        "kysely.config.ts": {"kysely.config.ts": "export default {}\n"},
        "a volume": {
            "docker-compose.yml": "services:\n  a:\n    image: x\n    volumes:\n      - d:/d\nvolumes:\n  d: {}\n"
        },
        "a Compose file it cannot parse": {"docker-compose.yml": "x: !!str 1\n"},
    }

    def row(self, files: dict[str, str], *given: dict[str, Any]) -> checks.CheckResult:
        repo = checks.Repo.from_files({"README.md": "# x\n", **files})
        return by_id(checks.judged_rows(list(given), repo))["runbook-current"]

    def test_it_is_no_longer_a_deterministic_check(self):
        results = checks.run(checks.Repo.from_files({"README.md": "# x\n"}))
        self.assertNotIn(R_, [r.check_id for r in results])
        self.assertNotIn(R_, checks.PRIMARY_CHECKS)

    def test_with_no_evidence_it_awaits_the_model_and_is_never_not_applicable(self):
        got = self.row({})
        self.assertEqual(
            (got.status, got.reason), (checks.NOT_ASSESSED, checks.NO_STATE_JUDGMENT)
        )

    def test_with_no_evidence_the_model_may_judge_not_applicable(self):
        got = self.row({}, self.ENTRY)
        self.assertEqual(
            (got.status, got.reason), (checks.NOT_APPLICABLE, "no durable state")
        )
        other = {**self.ENTRY, "reason": "nothing runs"}
        with self.assertRaises(checks.BadInput):
            self.row({}, other)

    def test_with_no_evidence_any_other_status_the_check_allows_is_taken(self):
        entry = {
            **self.ENTRY,
            "status": "not-assessed",
            "reason": "Needs X: read the app",
        }
        self.assertEqual(self.row({}, entry).status, checks.NOT_ASSESSED)
        with self.assertRaises(checks.BadInput):  # a pass needs refs the code verified
            self.row({}, {**self.ENTRY, "status": "pass", "reason": None})

    def test_any_state_evidence_refuses_a_judged_not_applicable(self):
        for label, files in self.STATE.items():
            with self.subTest(label):
                with self.assertRaises(checks.BadInput):
                    self.row(files, self.ENTRY)
                self.assertNotEqual(self.row(files).status, checks.NOT_APPLICABLE)
                self.assertFalse(awaits_judgment(self.row(files)))

    CODE: ClassVar[dict[str, dict[str, str]]] = {
        "pass": {
            "docker-compose.yml": "services:\n  a:\n    image: x\n    volumes:\n      - d:/d\nvolumes:\n  d: {}\n",
            "README.md": "# x\n\nSee [the runbook](docs/runbook.md).\n",
            "docs/runbook.md": "# Runbook\n\nRestore from `docker-compose.yml`.\n",
        },
        "fail": {
            "docker-compose.yml": "services:\n  a:\n    image: x\n    volumes:\n      - d:/d\nvolumes:\n  d: {}\n",
            "README.md": "# x\n\nSee [the runbook](docs/runbook.md).\n",
            "docs/runbook.md": "# Runbook\n\nRun `scripts/restore.sh`.\n",
        },
        "not-assessed": {"requirements.txt": "psycopg2-binary==2.9.9\n"},
    }

    def model(self, status: str, refs: list[str] | None = None) -> dict[str, Any]:
        base = {**self.ENTRY, "status": status, "reason": None, "refs": None}
        if status == "pass":
            base["refs"] = refs or ["docs/runbook.md:1"]
        elif status == "fail":
            base.update(refs=refs or ["docs/runbook.md:1"], severity="med")
            base["reason"] = "the restore order is stale"
        elif status == "not-assessed":
            base["reason"] = "Needs X: read the code"
        else:
            base["reason"] = "no durable state"
        return base

    def test_a_pass_where_the_code_found_state_needs_the_model_too(self):
        # (the code's reading, the model's answer) -> the row; "refused" is BadInput.
        table = {
            ("pass", None): "not-assessed",
            ("pass", "pass"): "pass",
            ("pass", "fail"): "fail",
            ("pass", "not-assessed"): "not-assessed",
            ("pass", "not-applicable"): "refused",
            ("fail", None): "fail",
            ("fail", "pass"): "fail",
            ("fail", "fail"): "fail",
            ("fail", "not-assessed"): "fail",
            ("fail", "not-applicable"): "refused",
            ("not-assessed", None): "not-assessed",
            ("not-assessed", "pass"): "not-assessed",
            ("not-assessed", "fail"): "fail",
            ("not-assessed", "not-assessed"): "not-assessed",
            ("not-assessed", "not-applicable"): "refused",
        }
        for (code, answer), want in table.items():
            with self.subTest(code=code, model=answer):
                files = self.CODE[code]
                refs = (
                    ["docs/runbook.md:1"]
                    if "docs/runbook.md" in files
                    else ["requirements.txt:1"]
                )
                given = [self.model(answer, refs)] if answer else []
                if want == "refused":
                    with self.assertRaises(checks.BadInput):
                        self.row(files, *given)
                    continue
                got = self.row(files, *given)
                self.assertEqual(got.status, want)
                if code == "pass" and answer is None:
                    self.assertIn("read the runbook against the code", got.reason or "")
                if want == "fail":
                    self.assertTrue(got.severity)
                    self.assertTrue(got.paths)

    def test_the_code_reading_alone_is_what_the_code_says_before_the_model_answers(
        self,
    ):
        repo = checks.Repo.from_files({"README.md": "# x\n", **self.CODE["pass"]})
        det = checks.runbook_current(repo, checks.load_compose(repo))
        self.assertEqual(det.status, checks.PASS)

    def test_a_model_pass_must_cite_the_runbook(self):
        with self.assertRaises(checks.BadInput):
            self.row(self.CODE["pass"], self.model("pass", ["README.md:1"]))
        got = self.row(
            self.CODE["pass"], self.model("pass", ["README.md:1", "docs/runbook.md:3"])
        )
        self.assertEqual(got.status, checks.PASS)

    def test_a_model_fail_is_keyed_on_its_own_refs_and_severity(self):
        got = self.row(self.CODE["pass"], self.model("fail", ["docker-compose.yml:2"]))
        self.assertEqual((got.status, got.severity), (checks.FAIL, "med"))
        self.assertEqual(got.paths, ["docker-compose.yml"])

    def test_where_the_code_found_state_its_own_failure_stands(self):
        files = self.STATE["a volume"]
        entry = {**self.ENTRY, "status": "not-assessed", "reason": "Needs X: look"}
        got = self.row(files, entry)
        self.assertEqual((got.status, got.severity), (checks.FAIL, "med"))

    def test_the_report_counts_it_once_among_the_judged_checks(self):
        repo = checks.Repo.from_files({"README.md": "# x\n"})
        judged = checks.judged_rows([], repo)
        report = checks.report(
            checks.run(repo), [], judged, checks.judged_context(repo)
        )
        self.assertEqual(report["coverage"]["planned_methods"].count(R_), 1)
        self.assertIn(R_, [m["method"] for m in report["coverage"]["skipped_methods"]])
        self.assertIn(R_, [r["check_id"] for r in report["judged"]])
        self.assertEqual(report["judged_context"][R_]["members"], [])
        self.assertEqual(
            checks.judged_context(checks.Repo.from_files({"data/app.db": ""}))[R_][
                "members"
            ],
            ["data/app.db"],
        )


class ReaderSectionTests(unittest.TestCase):
    """Total consumption: for each reader, a section, table, block, key or file name
    it has no rule for is read or UNKNOWN, never a pass or not-applicable."""

    NOT_PASS = (checks.PASS, checks.NOT_APPLICABLE)
    D64 = "@sha256:" + "a" * 64

    def never_passes(self, files: dict[str, str], check: str, msg: str = ""):
        row = direct(files, check)
        self.assertNotIn(row.status, self.NOT_PASS, (msg, row.reason, row.detail))
        return row

    def test_a_compose_key_outside_the_specification_is_not_read(self):
        base = f"services:\n  a:\n    image: nginx{self.D64}\n"
        self.assertEqual(direct({"compose.yaml": base}, V_).status, checks.PASS)
        for extra in ("    zzz: 1\n", "    additional_contexts:\n      a: ./x\n"):
            row = self.never_passes({"compose.yaml": base + extra}, V_, extra)
            self.assertEqual(row.status, checks.NOT_ASSESSED)
        ok = direct({"compose.yaml": base + "    x-note: 1\n"}, V_)
        self.assertEqual(ok.status, checks.PASS)

    def test_a_compose_build_key_outside_the_specification_is_not_read(self):
        files = {"Dockerfile": f"FROM nginx{self.D64}\n"}
        build = "services:\n  a:\n    build:\n      context: .\n"
        self.assertEqual(
            direct({**files, "compose.yaml": build}, V_).status, checks.PASS
        )
        self.never_passes({**files, "compose.yaml": build + "      zzz: 1\n"}, V_)

    def test_additional_contexts_sit_under_build_and_their_images_are_pinned(self):
        files = {"Dockerfile": f"FROM nginx{self.D64}\n"}
        head = "services:\n  a:\n    build:\n      context: .\n      additional_contexts:\n"
        cases = {
            "        base: docker-image://nginx:1\n": checks.FAIL,
            "        base: docker-image://nginx\n": checks.FAIL,
            f"        base: docker-image://nginx{self.D64}\n": checks.PASS,
            "        base: ./vendor\n": checks.PASS,
            "        base: service:b\n": checks.PASS,
            "        base: https://example.invalid/r.git\n": checks.NOT_ASSESSED,
            "        base: docker-image://${IMG}\n": checks.NOT_ASSESSED,
        }
        for text, want in cases.items():
            with self.subTest(text=text):
                got = direct({**files, "compose.yaml": head + text}, V_)
                self.assertEqual(got.status, want, (got.reason, got.detail))
        listed = head.replace(
            "additional_contexts:\n",
            "additional_contexts:\n      - base=docker-image://nginx:1\n",
        )
        self.assertEqual(
            direct({**files, "compose.yaml": listed}, V_).status, checks.FAIL
        )

    def test_a_terraform_block_type_outside_the_language_is_not_read(self):
        required = 'terraform {\n  required_providers {\n    aws = { source = "hashicorp/aws", version = "~> 5.0" }\n  }\n}\n'
        lock = {".terraform.lock.hcl": "x"}
        self.assertEqual(direct({"main.tf": required, **lock}, V_).status, checks.PASS)
        for extra in ('zzz "a" {}\n', "zzz {}\n"):
            row = self.never_passes({"main.tf": required + extra, **lock}, V_, extra)
            self.assertEqual(row.status, checks.NOT_ASSESSED)
        inner = required.replace(
            "  required_providers", "  zzz {}\n  required_providers"
        )
        self.never_passes({"main.tf": inner, **lock}, V_)

    def test_a_data_source_inside_a_check_block_needs_its_provider(self):
        check = 'check "h" {\n  data "http" "x" {\n    url = "https://example.invalid"\n  }\n  assert {\n    condition = true\n    error_message = "x"\n  }\n}\n'
        row = direct({"main.tf": check, ".terraform.lock.hcl": "x"}, V_)
        self.assertEqual((row.status, row.severity), (checks.FAIL, "med"))
        self.assertIn("provider http", row.detail or "")
        self.never_passes(
            {"main.tf": check.replace("assert {", "zzz {"), ".terraform.lock.hcl": "x"},
            V_,
        )

    def test_every_requirements_file_name_is_inventoried(self):
        for name in (
            "requirements.txt", "dev-requirements.txt", "requirements-dev.txt",
            "requirements/base.txt", "requirements/dev.in", "base-constraints.txt",
            "constraints.txt", "docs/requirements.in", "my_requirements_v2.txt",
        ):  # fmt: skip
            with self.subTest(name=name):
                row = direct({name: "pytest\n"}, U_)
                self.assertEqual(row.status, checks.FAIL, (row.reason, row.detail))
                self.assertEqual(direct({name: "pytest\n"}, D_).status, checks.FAIL)

    @unittest.skipIf(checks._tomllib is None, "needs Python 3.11 for tomllib")
    def test_a_cargo_table_outside_the_dependency_tables_is_read_or_unknown(self):
        sha = "0" * 40
        git = f'foo = {{ git = "https://example.invalid/f", rev = "{sha}" }}\n'
        head = '[package]\nname = "x"\nversion = "1"\n[dependencies]\na = "1"\n'
        self.assertEqual(
            direct({"Cargo.toml": head, "Cargo.lock": ""}, U_).status, checks.PASS
        )
        cases = {
            '[patch.crates-io]\nfoo = { git = "https://example.invalid/f" }\n': checks.FAIL,
            f"[patch.crates-io]\n{git}": checks.PASS,
            '[patch."https://example.invalid/i"]\nfoo = { path = "../foo" }\n': checks.PASS,
            '[replace]\n"foo:1.0.0" = { git = "https://example.invalid/f" }\n': checks.FAIL,
            "[zzz]\na = 1\n": checks.NOT_ASSESSED,
            "zzz = 1\n": checks.NOT_ASSESSED,
            "[workspace.zzz]\na = 1\n": checks.NOT_ASSESSED,
            "[target.'cfg(unix)'.zzz]\na = 1\n": checks.NOT_ASSESSED,
            "[target.'cfg(unix)'.dependencies]\nb = \"*\"\n": checks.FAIL,
            "[package.metadata.docs]\nrustdoc-args = []\n": checks.PASS,
            "[features]\nf = []\n[profile.release]\nlto = true\n": checks.PASS,
            "[patch]\n": checks.PASS,
        }
        for text, want in cases.items():
            with self.subTest(text=text):
                got = direct({"Cargo.toml": head + text, "Cargo.lock": ""}, U_)
                self.assertEqual(got.status, want, (got.reason, got.detail))

    @unittest.skipIf(checks._tomllib is None, "needs Python 3.11 for tomllib")
    def test_a_dependency_table_the_manifest_readers_do_not_model_is_unknown(self):
        pins = {"uv.lock": ""}
        py_head = '[project]\nname = "x"\nversion = "1"\n'
        for text in (
            '[tool.uv.sources]\nfoo = { git = "https://example.invalid/f" }\n',
            '[tool.pdm.dev-dependencies]\ntest = ["pytest"]\n',
            '[tool.hatch.envs.t]\ndependencies = ["pytest"]\n',
            '[tool.uv]\nconstraint-dependencies = ["a"]\n',
            '[tool.uv]\noverride-dependencies = ["a"]\n',
        ):
            with self.subTest(text=text):
                self.never_passes({"pyproject.toml": py_head + text, **pins}, U_)
        for doc in (
            {"overrides": {"a": "*"}},
            {"resolutions": {"a": "*"}},
            {"pnpm": {"overrides": {"a": "*"}}},
            {"dependencies": {"a": "^1"}, "overrides": {"a": "*"}},
        ):
            with self.subTest(doc=doc):
                self.never_passes(
                    {
                        "package.json": json.dumps({"name": "x", **doc}),
                        "pnpm-lock.yaml": "",
                    },
                    U_,
                )

    def test_a_line_directive_or_instruction_the_text_readers_do_not_know_is_unknown(
        self,
    ):
        self.never_passes(
            {"go.mod": "module x\ngo 1.22\nzzz a b\nrequire a v1.0.0\n"}, U_
        )
        self.never_passes({"requirements.txt": "flask==2\n--zzz\n"}, U_)
        self.never_passes({"Dockerfile": f"FROM nginx{self.D64}\nZZZ a b\n"}, V_)

    def test_without_tomllib_no_pyproject_check_fails_or_passes(self):
        files = {"pyproject.toml": '[project]\nname = "x"\n'}
        with mock.patch.object(checks, "_tomllib", None):
            for check in (U_, V_, D_):
                row = direct(files, check)
                self.assertEqual(row.status, checks.NOT_ASSESSED, (check, row.reason))
            both = {**files, "package.json": '{"dependencies": {"a": "^1"}}'}
            self.assertEqual(direct(both, D_).status, checks.FAIL)

    def test_a_file_named_twice_for_one_reason_is_shown_once(self):
        members = [
            checks.unknown("a.hcl", "x", "format not read by this check"),
            checks.unknown("a.hcl", "y", "format not read by this check"),
        ]
        row = checks.settle(U_, members, "")
        self.assertEqual(row.reason, "not read: a.hcl (format not read by this check)")

    def test_a_doc_that_cannot_be_read_does_not_stop_the_floor(self):
        def reader(path: str) -> str:
            if path == "README.md":
                raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")
            return {"app.py": "import os\nos.environ['TOKEN']\n"}[path]

        repo = checks.Repo(["README.md", "app.py"], reader)
        floor = checks.env_floor(repo)
        self.assertEqual(len(floor), 1)
        self.assertIn("not read: README.md", floor[0])
        self.assertEqual(
            checks.judged_context(repo)["undocumented-env-var"]["floor"], floor
        )


class BotConfigCoverageTests(unittest.TestCase):
    """Dependabot and Renovate configs are read against their documented keys, per
    ecosystem and per folder; coverage that cannot be proved is not a fail.
    Renovate reads only its first config file and the root package.json; a
    Dependabot allow list or a folder above the manifest makes coverage not
    provable; a schedule anywhere is read."""

    NPM: ClassVar[dict[str, str]] = {
        "package.json": '{"dependencies": {"a": "^1"}}',
        "package-lock.json": "{}",
    }
    PIP: ClassVar[dict[str, str]] = {"requirements.txt": "flask==2.3.3\n"}
    HEAD = "version: 2\nupdates:\n"
    SCHED = "    schedule:\n      interval: weekly\n"
    DB = "version: 2\nupdates:\n  - package-ecosystem: npm\n    directory: {d}\n" + (
        "    schedule:\n      interval: weekly\n{extra}"
    )

    def update(self, eco: str, directory: str = "/", extra: str = "") -> str:
        return (
            f"  - package-ecosystem: {eco}\n    directory: {directory}\n"
            + self.SCHED
            + extra
        )

    def bot(self, text: str, files: dict[str, str]) -> checks.CheckResult:
        return direct({".github/dependabot.yml": text, **files}, D_)

    def test_every_ecosystem_needs_its_own_entry(self):
        both = {**self.NPM, **self.PIP}
        only_npm = self.HEAD + self.update("npm")
        got = self.bot(only_npm, both)
        self.assertEqual((got.status, got.severity), (checks.FAIL, "low"))
        self.assertEqual(got.paths, ["requirements.txt"])
        full = self.HEAD + self.update("npm") + self.update("pip")
        self.assertEqual(self.bot(full, both).status, checks.PASS)
        self.assertEqual(
            self.bot(self.HEAD + self.update("docker"), self.NPM).status, checks.FAIL
        )

    def test_a_directory_must_reach_the_manifest(self):
        nested = {
            "web/package.json": '{"dependencies": {"a": "^1"}}',
            "web/pnpm-lock.yaml": "",
        }
        cases = {
            "/": checks.NOT_ASSESSED,  # root may reach a workspace member: not provable
            "/web": checks.PASS,
            "/web/": checks.PASS,
            "/other": checks.FAIL,
            '"/*"': checks.PASS,
            '"/**/*"': checks.PASS,
        }
        for directory, want in cases.items():
            with self.subTest(directory=directory):
                got = self.bot(self.HEAD + self.update("npm", directory), nested)
                self.assertEqual(got.status, want, (got.reason, got.detail))
        listed = (
            self.HEAD
            + "  - package-ecosystem: npm\n    directories:\n      - /web\n"
            + self.SCHED
        )
        self.assertEqual(self.bot(listed, nested).status, checks.PASS)
        root_glob = self.bot(self.HEAD + self.update("npm", '"/*"'), self.NPM)
        self.assertNotEqual(root_glob.status, checks.PASS)  # a lenient glob match only
        excluded = self.HEAD + self.update(
            "npm", extra="    exclude-paths:\n      - web/**\n"
        )
        self.assertEqual(self.bot(excluded, self.NPM).status, checks.NOT_ASSESSED)

    def test_dependabot_is_read_against_its_keys_at_every_level(self):
        for label, extra in {
            "an update key": "    zz: 1\n",
            "a commit-message key": "    commit-message:\n      zz: 1\n",
            "an allow key": "    allow:\n      - zz: a\n",
            "an ignore key": "    ignore:\n      - zz: a\n",
            "a cooldown key": "    cooldown:\n      zz: 1\n",
            "a group key": "    groups:\n      g:\n        zz: 1\n",
            "a limit that is no number": "    open-pull-requests-limit: many\n",
            "an ignore by version": '    ignore:\n      - dependency-name: "*"\n        versions: [">=1"]\n',
        }.items():
            with self.subTest(label):
                got = self.bot(self.HEAD + self.update("npm", extra=extra), self.NPM)
                self.assertNotIn(got.status, (checks.PASS, checks.NOT_APPLICABLE))
        self.assertNotEqual(
            self.bot("zz: 1\n" + self.HEAD + self.update("npm"), self.NPM).status,
            checks.PASS,
        )
        no_schedule = self.HEAD + "  - package-ecosystem: npm\n    directory: /\n"
        self.assertNotEqual(self.bot(no_schedule, self.NPM).status, checks.PASS)
        ok = self.HEAD + self.update(
            "npm",
            extra="    open-pull-requests-limit: 5\n    ignore:\n      - dependency-name: foo\n",
        )
        self.assertEqual(self.bot(ok, self.NPM).status, checks.PASS)

    def test_a_dependabot_entry_that_updates_nothing_does_not_cover(self):
        off = {
            "limit 0": "    open-pull-requests-limit: 0\n",
            "ignore all": '    ignore:\n      - dependency-name: "*"\n',
            "ignore every type": '    ignore:\n      - dependency-name: "*"\n        update-types: ["version-update:semver-major", "version-update:semver-minor", "version-update:semver-patch"]\n',
        }
        for label, extra in off.items():
            with self.subTest(label):
                got = self.bot(self.HEAD + self.update("npm", extra=extra), self.NPM)
                self.assertEqual((got.status, got.severity), (checks.FAIL, "low"))
        major_only = '    ignore:\n      - dependency-name: "*"\n        update-types: ["version-update:semver-major"]\n'
        self.assertEqual(
            self.bot(self.HEAD + self.update("npm", extra=major_only), self.NPM).status,
            checks.PASS,
        )

    def test_renovate_covers_every_manager_unless_it_narrows_or_disables(self):
        def renovate(doc: str) -> str:
            return direct({"renovate.json": doc, **self.NPM, **self.PIP}, D_).status

        for doc in (
            "{}",
            '{"extends": ["config:recommended", ":dependencyDashboard"]}',
            '{"ignoreDeps": ["left-pad-not-here"]}',
            '{"packageRules": [{"matchPackageNames": ["left-pad-not-here"], "enabled": false}]}',
        ):
            with self.subTest(doc=doc):
                self.assertEqual(renovate(doc), checks.PASS)
        for doc in (
            '{"zz": 1}', '{"enabledManagers": ["docker"]}', '{"ignorePaths": ["**"]}',
            '{"npm": {"enabled": false}}', '{"packageRules": [{"matchManagers": ["npm"], "enabled": false}]}',
            '{"packageRules": [{"matchPackageNames": ["flask"], "enabled": false}]}',
            '{"extends": ["github>org/preset"]}', '{"extends": [":pauseRenovate"]}',
            '{"schedule": ["never"]}', '{"enabled": "no"}',
            '{"ignoreDeps": ["a"]}', '{"ignoreDeps": ["flask"]}',
            '{"ignoreDeps": ["@types/*"]}', '{"ignoreDeps": ["/^a/"]}',
            '{"ignoreDeps": "a"}', '{"ignoreDeps": [1]}',
        ):  # fmt: skip
            with self.subTest(doc=doc):
                self.assertEqual(renovate(doc), checks.NOT_ASSESSED)
        for doc in (
            '{"enabled": false}', '{"extends": [":disableRenovate"]}',
            '{"packageRules": [{"matchPackageNames": ["*"], "enabled": false}]}',
        ):  # fmt: skip
            with self.subTest(doc=doc):
                self.assertEqual(renovate(doc), checks.FAIL)

    def test_renovate_covers_only_what_a_default_manager_matches(self):
        # Renovate scans a file only when an enabled manager's default file pattern
        # matches its path (docs.renovatebot.com/modules/manager/); anything else is
        # not provable, never a pass and never a fail.
        body = {
            "environment.yml": "name: x\ndependencies:\n  - numpy\n",
            "requirements.in": "flask\n",
            "constraints.txt": "flask==2.3\n",
            "requirements/prod.txt": "flask==2.3\n",
            "flake.nix": "{ inputs = {}; }\n",
            "packages.config": '<packages><package id="a" version="1"/></packages>',
            "web/package.json": '{"dependencies": {"a": "^1"}}',
            "requirements-dev.txt": "flask==2.3\n",
            "dev-requirements.txt": "flask==2.3\n",
            "requirements.test.txt": "flask==2.3\n",
            "Gemfile": "gem 'a'\n",
            "x.gemspec": "Gem::Specification.new do |s|\n  s.add_dependency 'a'\nend\n",
            "Pipfile": '[packages]\na="*"\n',
            "go.mod": "module x\nrequire a.com/b v1.0.0\n",
            "Chart.yaml": "apiVersion: v2\nname: x\ndependencies:\n  - name: a\n",
            "x.csproj": '<Project><PackageReference Include="a" Version="1"/></Project>',
        }
        covered = {
            "web/package.json", "requirements-dev.txt", "dev-requirements.txt",
            "requirements.test.txt", "Gemfile", "x.gemspec", "Pipfile", "go.mod",
            "Chart.yaml", "x.csproj",
        }  # fmt: skip
        recommended = '{"extends": ["config:recommended"]}'
        for path, text in body.items():
            with self.subTest(path=path):
                got = direct({"renovate.json": recommended, path: text}, D_)
                if path in covered:
                    self.assertEqual(got.status, checks.PASS, (got.reason, got.detail))
                else:
                    self.assertEqual(got.status, checks.NOT_ASSESSED, got.detail)
                    self.assertIn(path, got.reason or "")
        # One matched and one unmatched manifest: the unmatched one holds the row.
        got = direct(
            {"renovate.json": recommended, **self.NPM, "requirements.in": "flask\n"}, D_
        )
        self.assertEqual(got.status, checks.NOT_ASSESSED)

    def test_renovate_ignored_paths_are_not_scanned(self):
        # ignorePaths: the base default (node_modules, bower_components) and what the
        # presets that extend :ignoreModulesAndTests add (docs.renovatebot.com, read
        # 2026-12-20). A manifest under one is UNKNOWN, not covered.
        pkg = '{"dependencies": {"a": "^1"}}'
        presets = (
            "config:recommended", "config:best-practices", "config:js-app",
            "config:js-lib", "config:base", ":ignoreModulesAndTests",
            "default:ignoreModulesAndTests",
        )  # fmt: skip
        ignored = {
            "examples/package.json": pkg,
            "a/examples/b/package.json": pkg,
            "tests/requirements.txt": "flask==2\n",
            "test/package.json": pkg,
            "__tests__/package.json": pkg,
            "__fixtures__/package.json": pkg,
            "x/tests/go.mod": "module x\nrequire a.com/b v1.0.0\n",
        }
        for preset in presets:
            doc = json.dumps({"extends": [preset]})
            for path, text in ignored.items():
                with self.subTest(preset=preset, path=path):
                    got = direct({"renovate.json": doc, path: text}, D_)
                    self.assertEqual(got.status, checks.NOT_ASSESSED, got.detail)
                    self.assertIn(path, got.reason or "")
            for path, text in {
                "package.json": pkg,
                "testing/package.json": pkg,
                "contests/requirements.txt": "flask==2\n",
                # nuget keeps test directories in its own ignorePaths exception
                "test/x.csproj": '<Project><PackageReference Include="a" Version="1"/></Project>',
            }.items():
                with self.subTest(preset=preset, kept=path):
                    got = direct({"renovate.json": doc, path: text}, D_)
                    self.assertEqual(got.status, checks.PASS, (got.reason, got.detail))
        got = direct(
            {
                "renovate.json": '{"extends": ["config:recommended"]}',
                "examples/x.csproj": '<Project><PackageReference Include="a" Version="1"/></Project>',
            },
            D_,
        )
        self.assertEqual(got.status, checks.NOT_ASSESSED)
        # Without a preset only the base default applies.
        self.assertEqual(
            direct(
                {"renovate.json": "{}", "tests/requirements.txt": "flask==2\n"}, D_
            ).status,
            checks.PASS,
        )
        self.assertEqual(
            direct(
                {"renovate.json": "{}", "bower_components/x/package.json": pkg}, D_
            ).status,
            checks.NOT_ASSESSED,
        )
        # A preset that clears or changes ignorePaths is not modelled.
        got = direct(
            {
                "renovate.json": '{"extends": ["config:recommended", ":includeNodeModules"]}',
                "package.json": pkg,
            },
            D_,
        )
        self.assertEqual(got.status, checks.NOT_ASSESSED, got.detail)

    def test_a_pr_creation_that_waits_for_approval_is_not_read(self):
        for doc in (
            '{"prCreation": "approval"}',
            '{"packageRules": [{"matchPackageNames": ["x"], "prCreation": "approval"}]}',
            '{"extends": [":dependencyDashboardApproval"]}',
        ):
            with self.subTest(doc=doc):
                got = direct({"renovate.json": doc, **self.NPM}, D_)
                self.assertEqual(got.status, checks.NOT_ASSESSED, got.detail)
        for doc in ('{"prCreation": "immediate"}', '{"prCreation": "not-pending"}'):
            with self.subTest(doc=doc):
                self.assertEqual(
                    direct({"renovate.json": doc, **self.NPM}, D_).status, checks.PASS
                )

    def test_ignored_names_compare_by_pep_503_normalisation(self):
        # Case and runs of - _ . do not tell two names apart (PEP 503), so a manifest
        # naming Flask is named by an ignore of flask.
        cases = (
            ("Flask==2\n", "flask"),
            ("flask==2\n", "Flask"),
            ("typing-extensions==4\n", "typing_extensions"),
            ("typing_extensions==4\n", "typing-extensions"),
            ("ruamel.yaml==0.18\n", "ruamel-yaml"),
        )
        for line, name in cases:
            with self.subTest(line=line, name=name):
                got = direct(
                    {
                        "renovate.json": json.dumps({"ignoreDeps": [name]}),
                        "requirements.txt": line,
                    },
                    D_,
                )
                self.assertEqual(got.status, checks.NOT_ASSESSED, got.detail)
                text = self.HEAD + (
                    "  - package-ecosystem: pip\n    directory: /\n"
                    + self.SCHED
                    + f"    ignore:\n      - dependency-name: {name}\n"
                )
                got = self.bot(text, {"requirements.txt": line})
                self.assertEqual(got.status, checks.NOT_ASSESSED, got.detail)
        got = direct(
            {
                "renovate.json": '{"ignoreDeps": ["requests"]}',
                "requirements.txt": "flask==2\n",
            },
            D_,
        )
        self.assertEqual(got.status, checks.PASS)

    def test_a_renovate_pattern_gap_is_not_a_fail(self):
        # The pattern table may be incomplete, so a manifest it does not match is
        # UNKNOWN even beside a Dependabot entry for another ecosystem.
        npm = (
            "version: 2\nupdates:\n  - package-ecosystem: npm\n    directory: /\n"
            "    schedule:\n      interval: weekly\n"
        )
        got = direct(
            {
                "renovate.json": "{}",
                ".github/dependabot.yml": npm,
                "environment.yml": "name: x\ndependencies:\n  - numpy\n",
            },
            D_,
        )
        self.assertEqual(got.status, checks.NOT_ASSESSED)

    def test_a_dependabot_ignore_by_name_is_held_to_the_manifest_text(self):
        # Same rule as a packageRules `enabled: false`: a name that is not a plain
        # name, or that appears in a manifest, may switch the dependency off.
        def ignoring(name: str, files: dict[str, str]) -> str:
            text = self.HEAD + self.update(
                "npm", extra=f"    ignore:\n      - dependency-name: {name}\n"
            )
            return self.bot(text, files).status

        sole = {
            "package.json": '{"dependencies": {"a": "^1"}}',
            "package-lock.json": "{}",
        }
        self.assertEqual(ignoring("a", sole), checks.NOT_ASSESSED)
        self.assertEqual(ignoring("left-pad-not-here", sole), checks.PASS)
        self.assertEqual(ignoring('"@types/*"', sole), checks.NOT_ASSESSED)
        self.assertEqual(ignoring('"a*"', sole), checks.NOT_ASSESSED)
        with_versions = self.HEAD + self.update(
            "npm",
            extra='    ignore:\n      - dependency-name: a\n        versions: ["2.x"]\n',
        )
        self.assertEqual(self.bot(with_versions, sole).status, checks.NOT_ASSESSED)

    def test_renovate_reads_only_the_root_package_json(self):
        files = {**self.NPM, "sub/package.json": '{"renovate": {}}'}
        self.assertEqual(direct(files, D_).status, checks.FAIL)

    def test_a_null_renovate_key_is_not_a_config(self):
        files = {
            "package.json": '{"renovate": null, "dependencies": {"a": "^1"}}',
            "package-lock.json": "{}",
        }
        got = direct(files, D_)
        self.assertEqual((got.status, got.paths), (checks.FAIL, ["package.json"]))

    def test_renovate_uses_the_first_config_it_finds(self):
        cases = {
            "an earlier file switched off": (
                {"renovate.json": '{"enabled": false}', ".github/renovate.json": "{}"},
                checks.FAIL,
            ),
            "an earlier file unread": (
                {"renovate.json5": "{}", ".github/renovate.json": "{}"},
                checks.NOT_ASSESSED,
            ),
            "a later package.json switched off": (
                {
                    ".github/renovate.json": "{}",
                    "package.json": '{"renovate": {"enabled": false}, "dependencies": {"a": "^1"}}',
                },
                checks.PASS,
            ),
        }
        for name, (bots, want) in cases.items():
            with self.subTest(name):
                got = direct({**self.NPM, **bots}, D_)
                self.assertEqual(got.status, want, (got.reason, got.detail))

    def test_a_schedule_anywhere_in_renovate_is_read(self):
        for doc in (
            '{"packageRules": [{"matchPackageNames": ["*"], "schedule": ["never"]}]}',
            '{"major": {"schedule": ["never"]}}',
        ):
            with self.subTest(doc):
                got = direct({**self.NPM, "renovate.json": doc}, D_)
                self.assertEqual(
                    got.status, checks.NOT_ASSESSED, (got.reason, got.detail)
                )

    def test_a_package_rule_option_outside_the_read_list_is_unread(self):
        doc = '{"packageRules": [{"matchPackageNames": ["*"], "dependencyDashboardApproval": true}]}'
        got = direct({**self.NPM, "renovate.json": doc}, D_)
        self.assertEqual(got.status, checks.NOT_ASSESSED)

    def test_an_allow_list_naming_only_some_dependencies_is_not_full_coverage(self):
        cases = {
            "    allow:\n      - dependency-name: zzz\n": checks.NOT_ASSESSED,
            "    allow:\n      - dependency-type: development\n": checks.NOT_ASSESSED,
            '    allow:\n      - dependency-name: "*"\n': checks.PASS,
            "    allow:\n      - dependency-type: all\n": checks.PASS,
        }
        for extra, want in cases.items():
            with self.subTest(extra=extra):
                text = self.DB.format(d="/", extra=extra)
                got = direct({**self.NPM, ".github/dependabot.yml": text}, D_)
                self.assertEqual(got.status, want, (got.reason, got.detail))

    def test_a_folder_name_prefix_does_not_reach_the_manifest(self):
        files = {
            "frontend/package.json": '{"dependencies": {"a": "^1"}}',
            "frontend/package-lock.json": "{}",
        }
        for directory, want in (("/front", checks.FAIL), ("/frontend", checks.PASS)):
            with self.subTest(directory=directory):
                text = self.DB.format(d=directory, extra="")
                got = direct({**files, ".github/dependabot.yml": text}, D_)
                self.assertEqual(got.status, want, (got.reason, got.detail))

    def test_a_folder_above_the_manifest_is_not_provable_one_beside_it_fails(self):
        member = {
            "packages/a/package.json": '{"dependencies": {"a": "^1"}}',
            "packages/a/package-lock.json": "{}",
        }
        for directory, want in (
            ("/", checks.NOT_ASSESSED),
            ("/packages", checks.NOT_ASSESSED),
            ("/other", checks.FAIL),
            ("/pack", checks.FAIL),  # a folder-name prefix is not an ancestor
        ):
            with self.subTest(directory=directory):
                text = self.DB.format(d=directory, extra="")
                got = direct({**member, ".github/dependabot.yml": text}, D_)
                self.assertEqual(got.status, want, (got.reason, got.detail))


# The workflow texts the CI fixtures hold, read back from the generated fixtures.
def _ci_texts() -> dict[str, str]:
    with tempfile.TemporaryDirectory() as tmp:
        repo = fixtures.generate(Path(tmp) / "fx", only=["ci-cost-private"])[
            "ci-cost-private"
        ]
        folder = repo / ".github" / "workflows"
        return {n: (folder / n).read_text() for n in ("ci.yml", "nightly.yml")}


class FleetRunTests(unittest.TestCase):
    """What the read-only run over the owner's repos found: a crash on a tracked
    path that is not a file, state and image inventories pulled in by a word, and
    a Cargo lock attributed to the wrong crate. Each case is the smallest file that
    reproduces it."""

    BARE: ClassVar[dict[str, str]] = {"README.md": "# x\n"}

    @staticmethod
    def git(root: Path, *args: str) -> None:
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)

    def test_a_submodule_and_a_symlink_to_a_directory_do_not_crash_the_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "outside.txt").write_text("not in the repo\n")
            root = base / "r"
            (root / "docs").mkdir(parents=True)
            (root / "Dockerfile").write_text("FROM scratch\n")
            (root / "docs" / "a.md").write_text("x\n")
            os.symlink("docs", root / "docs-link")  # a directory
            os.symlink("docs/a.md", root / "a-link.md")  # a file inside the repo
            os.symlink("../outside.txt", root / "out-link.txt")  # a file outside it
            os.symlink("nowhere", root / "broken-link")
            self.git(root, "init", "-q")
            self.git(root, "add", "-A")
            self.git(
                root, "update-index", "--add", "--cacheinfo",
                "160000," + "a" * 40 + ",vendor/sub",
            )  # fmt: skip
            repo = checks.Repo.from_git(root)
            self.assertEqual(repo.tracked, ["Dockerfile", "a-link.md", "docs/a.md"])
            self.assertEqual(repo.read("a-link.md"), "x\n")
            results = checks.run(repo)
            self.assertEqual(
                [r.check_id for r in results if r.status == checks.ERROR], []
            )

    NOT_STATE: ClassVar[dict[str, tuple[str, str]]] = {
        "an ignore file": (".gitignore", "*.db\nbackup/\nvolumes/\npostgres\n"),
        "a docker ignore file": (".dockerignore", "data/*.sqlite\nbackup\n"),
        "a CI workflow": (
            ".github/workflows/ci.yml",
            (
                "on: push\njobs:\n  t:\n    runs-on: ubuntu-latest\n    steps:\n"
                "      - uses: actions/checkout@v4\n        with:\n"
                "          persist-credentials: false\n      - run: make test\n"
            ),
        ),
        "Swift source": (
            "Sources/App/Store.swift",
            '// backup the sqlite volume\nlet url = URL(string: "redis://x")\n',
        ),
        "an HTML page": ("index.html", "<p>Takes a backup of your contacts</p>\n"),
        "a Dockerfile that only mentions a volume": (
            "Dockerfile",
            "FROM alpine:3\n# the volume is mounted by Compose\nRUN echo ok\n",
        ),
        "docs data that names datastores": (
            "docs/definition/inventory.yaml",
            "items:\n  - value: postgres 16, redis cache, mongo, backup to S3 volume\n",
        ),
        "eval data that names datastores": (
            "skills/x/evals/expectations.json",
            '{"note": "restore the database from a backup; redis, postgres, s3"}\n',
        ),
        "Python source that opens sqlite": (
            "settings.py",
            "DATABASES = {'default': {'ENGINE': 'sqlite3', 'NAME': 'db.sqlite3'}}\n",
        ),
        "Go source that opens sqlite": ("main.go", 'sql.Open("sqlite3", "app.db")\n'),
        "test fixture data": (
            "Tests/Fixtures/snapshot-fails.json",
            '{"note": "snapshot of the database backup"}\n',
        ),
        "an Android manifest": (
            "app/AndroidManifest.xml",
            '<manifest><application android:allowBackup="true"/></manifest>\n',
        ),
        "a timer unit": (
            "ops/job.timer",
            "[Timer]\nOnCalendar=daily\nPersistent=true\n",
        ),
        "a parsed Compose file with only read-only mounts": (
            "docker-compose.yml",
            (
                "services:\n  web:\n    image: caddy:2\n    volumes:\n      - ./site:/srv:ro\n"
                "    tmpfs:\n      - /data\n"
            ),
        ),
    }
    MAY_HOLD_STATE: ClassVar[dict[str, tuple[str, str]]] = {
        "a Cloudflare durable object": (
            "cloudflare/wrangler.toml",
            'name = "x"\n[[migrations]]\nnew_sqlite_classes = ["Store"]\n',
        ),
        "a claim": (
            "k8s/pvc.yaml",
            "apiVersion: v1\nkind: PersistentVolumeClaim\nmetadata:\n  name: d\n",
        ),
        "Helm persistence": ("chart/values.yaml", "persistence:\n  enabled: true\n"),
        "a Dockerfile volume": ("Dockerfile", 'FROM alpine:3\nVOLUME ["/data"]\n'),
        "a unit state directory": (
            "deploy/app.service",
            "[Service]\nExecStart=/usr/bin/app\nStateDirectory=app\n",
        ),
        "a dump script": ("ops/dump.sh", "#!/bin/sh\npg_dump app > /backups/app.sql\n"),
        "a database URL": (".env.example", "DATABASE_URL=postgres://db/app\n"),
        "a database file in config": ("config/app.ini", "[db]\npath = /var/lib/app/app.db\n"),
        "a database service": (
            "docker-compose.yml",
            "services:\n  db:\n    image: postgres:16\n",
        ),
        "a JDBC unit": ("src/persistence.xml", "<p><property value='jdbc:h2:file:x'/></p>\n"),
        "a Fly mount": ("fly.toml", "[mounts]\n  source = 'data'\n"),
        "a Rails database config": (
            "config/database.yml",
            "production:\n  adapter: postgresql\n  host: db\n",
        ),
        "a hostPath": (
            "k8s/dep.yaml",
            "kind: Deployment\nspec:\n  volumes:\n    - name: d\n      hostPath:\n        path: /srv\n",
        ),
        "docker run with a mount": (
            "deploy/run.sh",
            "#!/bin/sh\ndocker run -d --mount type=volume,src=d,dst=/data x\n",
        ),
        "docker run with -v in a unit": (
            "deploy/app.service",
            "[Service]\nExecStart=/usr/bin/docker run -v appdata:/data app\n",
        ),
        "a Nomad host volume": (
            "job.nomad",
            'job "x" { group "g" { volume "d" { type = "host" } } }\n',
        ),
        "a Quadlet Volume=": ("app.container", "[Container]\nImage=x\nVolume=d:/data\n"),
        "an Ansible volumes list": (
            "ansible/tasks/main.yml",
            "- docker_container:\n    name: db\n    volumes:\n      - pg:/var/lib/pg\n",
        ),
        "redis.conf": ("redis.conf", "appendonly yes\n"),
        "postgresql.conf": ("postgresql.conf", "listen_addresses = '*'\n"),
        "a supervisord program for a server": (
            "supervisord.conf",
            "[program:x]\ncommand=redis-server --dir /var/lib/redis\n",
        ),
        "a cron.d backup": ("deploy/cron.d/backup", "0 3 * * * root /usr/local/bin/backup\n"),
        "a backup script that copies": (
            "scripts/backup.sh",
            "#!/bin/sh\ncp -R /srv/site /mnt/backup/\n",
        ),
        "a scheduled workflow that dumps": (
            ".github/workflows/backup.yml",
            (
                "on:\n  schedule:\n    - cron: '0 3 * * *'\njobs:\n  b:\n    runs-on: ubuntu-latest\n"
                "    steps:\n      - run: pg_dump \"$DATABASE_URL\" > db.sql\n"
            ),
        ),
        "a GitLab job that dumps": (
            ".gitlab-ci.yml",
            "backup:\n  script:\n    - pg_dump $DATABASE_URL > x\n",
        ),
        "a SQL schema": ("migrations/001.sql", "CREATE TABLE users (id int);\n"),
        "a device backup script (the word backup)": (
            "device/backup.sh",
            "#!/bin/sh\nadb shell settings list global > backup/settings.txt\n",
        ),
        "Ansible postgresql_db": (
            "ansible/roles/db/tasks/main.yml",
            "- community.postgresql.postgresql_db:\n    name: app\n",
        ),
        "Ansible mysql_db": ("roles/db/tasks/main.yml", "- mysql_db:\n    name: app\n"),
        "Ansible docker_volume": (
            "site.yml",
            "- community.docker.docker_volume:\n    name: pgdata\n",
        ),
        "Ansible apt postgresql": ("site.yml", "- apt:\n    name: postgresql-16\n"),
        "a Helm chart dependency": (
            "charts/a/values.yaml",
            "postgresql:\n  enabled: true\n  auth:\n    database: app\n",
        ),
        "a borgmatic config": (
            "etc/borgmatic/config.yaml",
            "source_directories:\n  - /srv\nrepositories:\n  - path: ssh://b/./r\n",
        ),
        "a restic env": ("deploy/restic.env", "RESTIC_REPOSITORY=s3:x\n"),
        "a Secret with DATABASE_URL": (
            "k8s/secret.yaml",
            "kind: Secret\nstringData:\n  DATABASE_URL: postgres://x\n",
        ),
        "SQL in lower case": ("schema.sql", "create table u (id int);\n"),
        "SQL ALTER only": ("db/migrate/002.sql", "ALTER TABLE u ADD c int;\n"),
        "a Helm PVC template": (
            "charts/a/templates/pvc.yaml",
            "{{- if .Values.persistence.enabled }}\nkind: PersistentVolumeClaim\n{{- end }}\n",
        ),
        "a StatefulSet": (
            "k8s/ss.yaml",
            "kind: StatefulSet\nspec:\n  volumeClaimTemplates:\n  - metadata: {name: d}\n",
        ),
        "a database URL in .env": (".env", "DB=postgresql://u@h/db\n"),
        "litestream.yml": ("etc/litestream.yml", "dbs:\n  - path: /data/x\n"),
        "docker volume create": ("scripts/setup.sh", "#!/bin/sh\ndocker volume create data\n"),
        "a Makefile dump": ("Makefile", "bk:\n\tpg_dump x > y\n"),
        "a workflow with a database service": (
            ".github/workflows/ci.yml",
            (
                "on: push\njobs:\n  t:\n    runs-on: ubuntu-latest\n    services:\n"
                "      pg:\n        image: postgres:16\n    steps: [{run: x}]\n"
            ),
        ),
        "a Dockerfile under tests": ("tests/Dockerfile", "FROM postgres:16\nVOLUME /data\n"),
        "IaC naming a module rds": (
            "infra/main.tf",
            'module "db" { source = "./rds" }\n',
        ),
        "a Pulumi project (resources are in source)": (
            "Pulumi.yaml",
            "name: x\nruntime: nodejs\n",
        ),
        "a CDK app (resources are in source)": ("cdk.json", '{"app": "npx ts-node app.ts"}\n'),
        "a Tiltfile": ("Tiltfile", "k8s_yaml(helm('chart'))\n"),
        "a manifest script that dumps (package.json)": (
            "package.json",
            '{"name": "x", "scripts": {"backup": "pg_dump app > b.sql"}}\n',
        ),
        "a manifest script that mounts (package.json)": (
            "package.json",
            '{"name": "x", "scripts": {"db": "docker run -v pg:/var/lib/pg postgres:16"}}\n',
        ),
        "a poe task that dumps": (
            "pyproject.toml",
            '[project]\nname = "x"\n[tool.poe.tasks]\nbackup = "pg_dump app"\n',
        ),
        "a deploy file in a data folder": (
            "k8s/data/postgres.yaml",
            "kind: Deployment\nspec:\n  containers:\n  - image: postgres:16\n",
        ),
        "an Ansible role named data": (
            "ansible/roles/data/tasks/main.yml",
            "- apt:\n    name: postgresql-16\n",
        ),
        "package.json aws s3 sync": (
            "package.json",
            '{"name": "x", "scripts": {"backup": "aws s3 sync ./data s3://b"}}\n',
        ),
        "package.json rsync under a backup key": (
            "package.json",
            '{"name": "x", "scripts": {"backup": "rsync -a data/ host:/b"}}\n',
        ),
        "package.json husky pg_dump": (
            "package.json",
            '{"name": "x", "husky": {"hooks": {"pre-push": "pg_dump app > b.sql"}}}\n',
        ),
        "package.json config pg_dump": (
            "package.json",
            '{"name": "x", "config": {"b": "pg_dump app"}}\n',
        ),
        "package.json nx command": (
            "package.json",
            '{"name": "x", "nx": {"targets": {"b": {"command": "pg_dump app"}}}}\n',
        ),
        "deno.jsonc task": (
            "deno.jsonc",
            '// tasks\n{"tasks": {"backup": "pg_dump app > b.sql"}}\n',
        ),
        "tox.ini command": ("tox.ini", "[testenv:b]\ncommands = pg_dump app\n"),
        "a taskipy task": (
            "pyproject.toml",
            '[project]\nname = "x"\n[tool.taskipy.tasks]\nbackup = "restic backup /data"\n',
        ),
        "a justfile": ("justfile", "backup:\n    pg_dump app > b.sql\n"),
        "CloudFormation EFS": (
            "infra/stack.yaml",
            "Resources:\n  F:\n    Type: AWS::EFS::FileSystem\n",
        ),
        "CloudFormation ElastiCache": (
            "infra/stack.yaml",
            "Resources:\n  C:\n    Type: AWS::ElastiCache::CacheCluster\n",
        ),
        "CloudFormation JSON RDS": (
            "infra/stack.json",
            '{"Resources": {"D": {"Type": "AWS::RDS::DBInstance"}}}\n',
        ),
        "SAM SimpleTable": (
            "docs/sam/template.yaml",
            "Transform: AWS::Serverless-2016-10-31\nResources:\n  T:\n    Type: AWS::Serverless::SimpleTable\n",
        ),
        "docs Helm postgresql key": (
            "docs/chart/values.yaml",
            "postgresql:\n  enabled: true\n",
        ),
        "docs Deployment with a database image": (
            "docs/deploy/db.yaml",
            "kind: Deployment\nspec:\n  containers:\n  - image: postgres:16\n",
        ),
        "docs Ansible apt postgresql": (
            "docs/ansible/site.yml",
            "- apt:\n    name: postgresql\n",
        ),
        "docs Supabase config": (
            "docs/supabase/config.toml",
            "[db]\nport = 54322\n",
        ),
        "a script named version (package.json)": (
            "package.json",
            '{"name": "x", "scripts": {"version": "pg_dump app > b.sql"}}\n',
        ),
        "a poe task named version": (
            "pyproject.toml",
            '[project]\nname = "x"\n[tool.poe.tasks]\nversion = "pg_dump app"\n',
        ),
        "a dotenv with libpq variables": (".env.example", "PGHOST=localhost\nPGUSER=x\n"),
        "a dotenv with DB_ variables": (".env.example", "DB_HOST=localhost\nDB_PORT=5432\n"),
        "litefs.yml": ("litefs.yml", "fuse:\n  dir: /litefs\n"),
        "a script named dependencies (package.json)": (
            "package.json",
            '{"name": "x", "scripts": {"dependencies": "pg_dump app > b.sql"}}\n',
        ),
        "a poe task named dependencies": (
            "pyproject.toml",
            '[project]\nname = "x"\n[tool.poe.tasks]\ndependencies = "pg_dump app"\n',
        ),
        "a script named engines": (
            "package.json",
            '{"name": "x", "scripts": {"engines": "pg_dump app"}}\n',
        ),
        "Railway volumeMounts": (
            "railway.json",
            '{"deploy": {"volumeMounts": [{"mountPath": "/data"}]}}\n',
        ),
        "a quoted volumes key": ("deploy/app.json", '{"spec": {"volumes": []}}\n'),
        "a quoted persistence key": ("deploy/app.json", '{"persistence": {"enabled": true}}\n'),
        "a TOML volumeMounts list": (
            "railway.toml",
            '[deploy]\nvolumeMounts = [{mountPath = "/data"}]\n',
        ),
        "a TOML volumes list": ("deploy.toml", 'volumes = ["/data"]\n'),
        "a quoted TOML mounts key": ("deploy.toml", '"mounts" = [{ src = "a" }]\n'),
        "an inline mounts table": ("deploy.toml", 'x = { mounts = ["/a"] }\n'),
        "wireit running pg_dump under packages": (
            "package.json",
            (
                '{"name": "x", "wireit": {"packages": {"command": "pg_dump app > b.sql"}}}\n'
            ),
        ),
        "knexfile.js": (
            "knexfile.js",
            "module.exports = { client: 'x', connection: process.env.URL }\n",
        ),
        "knexfile.ts": ("knexfile.ts", "export default { client: 'x' }\n"),
        "drizzle.config.ts": ("drizzle.config.ts", "export default { out: './d' }\n"),
        "mikro-orm.config.ts": ("src/mikro-orm.config.ts", "export default {}\n"),
        "diesel.toml": ("diesel.toml", '[print_schema]\nfile = "src/schema.rs"\n'),
        "migrate-mongo-config.js": (
            "migrate-mongo-config.js",
            "module.exports = { changelogCollectionName: 'x' }\n",
        ),
        "a tracked SQLite file": ("data/app.db", "SQLite format 3\x00"),
        "an empty .db file": ("prod.db", ""),
        "a Redis dump": ("dump.rdb", "REDIS0009"),
        "a DuckDB file": ("warehouse.duckdb", ""),
        "a .sqlite3 file": ("db.sqlite3", ""),
        "an Access file": ("data/x.accdb", ""),
        "a Realm file": ("app/default.realm", ""),
        "an append-only file": ("data/appendonly.aof", ""),
        "a Django migration": (
            "app/migrations/0001_initial.py",
            "from django.db import migrations\n",
        ),
        "a Rails migration": ("db/migrate/2024_create_a.rb", "create_table :a\n"),
        "a Laravel migration": (
            "database/migrations/2024_create_users.php",
            "Schema::create('users');\n",
        ),
        "a seeds folder": ("db/seeds/users.rb", "User.create!\n"),
        "a schema folder": ("db/schema/users.ts", "export const users = {}\n"),
        "kysely.config.ts": ("kysely.config.ts", "export default {}\n"),
        "alembic.ini.example": ("alembic.ini.example", "[alembic]\n"),
        "knexfile.js.sample": ("knexfile.js.sample", "module.exports = {}\n"),
        "redis.conf.dist": ("redis.conf.dist", "port 6379\n"),
        "a Python driver": ("requirements.txt", "Django==5.0\npsycopg2-binary==2.9.9\n"),
        "an npm driver": (
            "package.json",
            '{"name": "x", "dependencies": {"redis": "4.6.0"}}\n',
        ),
        "a Cargo driver": ("Cargo.toml", '[package]\nname = "c"\n[dependencies]\nsqlx = "0.7"\n'),
        "a Go driver": ("go.mod", "module x\n\ngo 1.22\n\nrequire github.com/jackc/pgx/v5 v5.0.0\n"),
        "a Ruby driver": ("Gemfile", 'gem "pg"\n'),
        "alembic.ini": ("alembic.ini", "[alembic]\nscript_location = migrations\n"),
        "flyway.conf": ("flyway.conf", "flyway.locations=filesystem:sql\n"),
        "liquibase.properties": ("liquibase.properties", "changeLogFile=db.changelog.xml\n"),
        "a backup-named copy script": (
            "ops/backup.sh",
            "#!/bin/sh\nrsync -a /srv/data/ host:/backups/\n",
        ),
    }  # fmt: skip

    def test_a_file_that_cannot_declare_state_is_not_inventoried_for_it(self):
        for label, (path, text) in self.NOT_STATE.items():
            with self.subTest(label):
                files = {**self.BARE, path: text}
                got = one_check(files, R_)
                self.assertTrue(awaits_judgment(got), (got.status, got.reason))
                self.assertEqual(judged_na(files).status, checks.NOT_APPLICABLE)

    def test_a_file_that_may_declare_state_is_unknown_without_a_runbook(self):
        for label, (path, text) in self.MAY_HOLD_STATE.items():
            with self.subTest(label):
                files = {**self.BARE, path: text}
                got = one_check(files, R_)
                self.assertEqual(got.status, checks.NOT_ASSESSED, (got.reason,))
                self.assertIn(path, got.reason or "")
                self.assertFalse(awaits_judgment(got))
                with self.assertRaises(checks.BadInput, msg=path):
                    judged_na(files)

    NOT_IMAGE: ClassVar[dict[str, tuple[str, str]]] = {
        "docs YAML that quotes an image in prose": (
            "docs/definition/inventory.yaml",
            (
                'items:\n  - value: "container app-1, image arm64 only"\n'
                "    reference: null # pinned by image digest\n    containers: [a, b]\n"
            ),
        ),
        "eval JSON that quotes an image": (
            "evals/expectations.json",
            '{"note": "runs from a tag-pinned image: acme/relay:1, container: x"}\n',
        ),
        "an HTML page": (
            "page/index.html",
            '<div class="container">image: x, docker run</div>\n',
        ),
        "a dotenv example with the word only in a comment": (
            ".env.example",
            "# Set by the Docker image\nPORT=8080\n",
        ),
        "docs YAML that names containers and images": (
            "docs/guide/inventory.yaml",
            "note: the container uses an image from the registry\n",
        ),
        "a Cargo manifest with a bin named container": (
            "fuzz/Cargo.toml",
            '[package]\nname = "f"\n\n[[bin]]\nname = "container"\npath = "c.rs"\n',
        ),
        "a script that only comments on docker": (
            "scripts/x.sh",
            "#!/bin/sh\n# docker run alpine:3 is slow\necho hi\n",
        ),
        "a docker ignore file": (".dockerignore", "docker/\nimages/\n"),
        "a Dependabot config": (
            ".github/dependabot.yml",
            "version: 2\nupdates:\n  - package-ecosystem: docker\n    directory: /\n",
        ),
        "a nested ignore file": ("cloudflare/.gitignore", "container.log\nimages\n"),
        "test fixture data": (
            "Tests/Fixtures/golden.json",
            '{"note": "the docker image in a container registry"}\n',
        ),
        "Swift source": ("Sources/App.swift", "let image = container.image(for: id)\n"),
    }
    CARRIES_IMAGE: ClassVar[dict[str, tuple[str, str]]] = {
        "a k8s manifest": (
            "k8s/web.yaml",
            "apiVersion: apps/v1\nkind: Deployment\nspec:\n  containers:\n    - image: nginx:1\n",
        ),
        "Helm values": ("chart/values.yaml", "image:\n  repository: nginx\n  tag: '1'\n"),
        "a GitLab CI file": (".gitlab-ci.yml", "image: node:20\nbuild:\n  script: [x]\n"),
        "a Nomad job": (
            "job.nomad",
            ('job "x" {\n  group "g" {\n    task "t" {\n      config {\n        image = "redis:7"\n'
            "      }\n    }\n  }\n}\n"),
        ),
        "a Fly config": ("fly.toml", "[build]\n  image = 'flyio/hello:latest'\n"),
        "a dev container": (
            ".devcontainer/devcontainer.json",
            '{"image": "mcr.microsoft.com/devcontainers/python:3"}\n',
        ),
        "a Quadlet unit": ("deploy/app.container", "[Container]\nImage=docker.io/x/y:1\n"),
        "a script": ("scripts/run.sh", "#!/bin/sh\ndocker run --rm alpine:3 true\n"),
        "a systemd unit": (
            "deploy/app.service",
            "[Service]\nExecStart=/usr/bin/docker run --rm alpine:3 true\n",
        ),
        "a Makefile": ("Makefile", "up:\n\tdocker pull nginx:1.25\n"),
        "data YAML with an image key": ("data/products.yaml", "- name: hero\n  image: hero.png\n"),
        "Azure container": ("azure-pipelines.yml", "container: node:20\nsteps: [x]\n"),
        "an Ansible docker_container": (
            "ansible/roles/app/tasks/main.yml",
            "- docker_container:\n    name: d\n",
        ),
        "an included GitLab file": ("ci/build.gitlab-ci.yml", "build:\n  image: node:20\n"),
        "serverless.yml": ("serverless.yml", "functions:\n  f:\n    image: 123.dkr.ecr/x:1\n"),
        "a Swarm stack": (
            "deploy/stack.yml",
            "version: '3.8'\nservices:\n  a:\n    image: nginx:1\n",
        ),
        "a templated Compose file": (
            "deploy/compose.prod.yml.tmpl",
            "services:\n  a:\n    image: nginx\n",
        ),
        "a Taskfile": (
            "Taskfile.yml",
            "version: '3'\ntasks:\n  up:\n    cmds:\n      - docker run -d nginx:1.25\n",
        ),
        "a Procfile": ("Procfile", "web: docker run nginx\n"),
        "a Tiltfile": ("Tiltfile", "docker_build('app', '.')\n"),
        "a Vagrantfile": ("Vagrantfile", "config.vm.provider 'docker' do |d|\n  d.image = 'x'\nend\n"),
        "Packer JSON": ("packer.json", '{"builders":[{"type":"docker","image":"ubuntu:22.04"}]}\n'),
        "a script with no extension or shebang": ("bin/up", "docker run -d nginx:1.25\n"),
        "an Ansible docker_image": (
            "site.yml",
            "- community.docker.docker_image:\n    name: nginx:1.25\n    source: pull\n",
        ),
        "a dotenv with an image tag": (".env.example", "IMAGE_TAG=\n"),
        "a Helm image block without a tag": (
            "charts/a/values.yaml",
            "image:\n  registry: docker.io\n  repository: bitnami/x\n",
        ),
        "a Kustomize images list": ("k8s/kustomization.yaml", "images:\n- name: app\n"),
        "a dev container with a Compose file": (
            ".devcontainer/devcontainer.json",
            '{"dockerComposeFile": "c.yml", "service": "a"}\n',
        ),
        "a GitLab include": (
            ".gitlab-ci.yml",
            "include:\n  - template: Auto-DevOps.gitlab-ci.yml\n",
        ),
        "a CircleCI orb config": (
            ".circleci/config.yml",
            "version: 2.1\norbs:\n  node: circleci/node@5\n",
        ),
        "a Makefile docker compose": ("Makefile", "up:\n\tdocker compose up -d\n"),
        "a Bitbucket pipeline": ("bitbucket-pipelines.yml", "image: node:20\npipelines:\n  default: []\n"),
        "a Woodpecker step": (".woodpecker/test.yml", "steps:\n  t:\n    image: node:20\n"),
        "a Python fabfile": ("fabfile.py", "run('docker run -d nginx:1.25')\n"),
        "a Capistrano recipe": ("config/deploy.rb", "set :application, 'x'\n"),
        "a data folder that names containers": (
            "data/curated/collectibles.yaml",
            "- note: the container holds an image\n",
        ),
        "Ansible FQCN docker_container": (
            "roles/app/tasks/main.yml",
            "- community.docker.docker_container:\n    name: x\n",
        ),
        "a manifest script that runs docker (package.json)": (
            "package.json",
            '{"name": "x", "scripts": {"up": "docker run -d nginx:latest"}}\n',
        ),
        "a poe task that runs docker": (
            "pyproject.toml",
            '[project]\nname = "x"\n[tool.poe.tasks]\nup = "docker run nginx"\n',
        ),
        "a Nomad job in a data folder": (
            "data/app.nomad",
            'job "x" { task "t" { driver = "docker"\n config { image = "nginx" } } }\n',
        ),
        "package.json docker image pull": (
            "package.json",
            '{"name": "x", "scripts": {"up": "docker image pull nginx:latest"}}\n',
        ),
        "package.json docker --context": (
            "package.json",
            '{"name": "x", "scripts": {"up": "docker --context prod run nginx"}}\n',
        ),
        "package.json $(which docker)": (
            "package.json",
            '{"name": "x", "scripts": {"up": "$(which docker) run nginx"}}\n',
        ),
        "package.json engine variable": (
            "package.json",
            '{"name": "x", "scripts": {"up": "${ENGINE:-docker} run nginx"}}\n',
        ),
        "package.json buildx": (
            "package.json",
            '{"name": "x", "scripts": {"b": "docker buildx build -t a ."}}\n',
        ),
        "package.json kubectl run --image": (
            "package.json",
            '{"name": "x", "scripts": {"k": "kubectl run x --image=nginx"}}\n',
        ),
        "package.json kubectl set image": (
            "package.json",
            '{"name": "x", "scripts": {"k": "kubectl set image deploy/x x=nginx:1"}}\n',
        ),
        "package.json husky docker run": (
            "package.json",
            '{"name": "x", "husky": {"hooks": {"pre-push": "docker run nginx"}}}\n',
        ),
        "a poe task split over lines": (
            "pyproject.toml",
            '[project]\nname = "x"\n[tool.poe.tasks]\nup = """docker \\\n  run nginx"""\n',
        ),
        "a justfile with a split command": ("justfile", "up:\n    docker \\\n      run nginx\n"),
        "docs gcloud run --image": (
            "docs/deploy/deploy.sh",
            "#!/bin/sh\ngcloud run deploy x --image gcr.io/p/x:latest\n",
        ),
        "docs single-line Nomad image": (
            "docs/app.nomad",
            'job "x" { task "t" { config { image = "nginx" } } }\n',
        ),
        "docs ECS task definition": (
            "docs/ecs/task.json",
            '{"containerDefinitions": [{"Image": "nginx"}]}\n',
        ),
        "docs Ansible FQCN docker_image": (
            "docs/ansible/site.yml",
            "- community.docker.docker_image:\n    name: nginx:1.25\n",
        ),
        "a script named version (package.json)": (
            "package.json",
            '{"name": "x", "scripts": {"version": "docker build -t app ."}}\n',
        ),
        "a script named publish, main, bin or source": (
            "package.json",
            '{"name": "x", "scripts": {"publish": "docker push app", "bin": "docker run a"}}\n',
        ),
        "a poe task named publish": (
            "pyproject.toml",
            '[project]\nname = "x"\n[tool.poe.tasks]\npublish = "docker push x"\n',
        ),
        "a poe task named version": (
            "pyproject.toml",
            '[project]\nname = "x"\n[tool.poe.tasks]\nversion = "docker build ."\n',
        ),
        "a script named packages, engines or imports": (
            "package.json",
            '{"name": "x", "scripts": {"packages": "docker run --rm nginx:1", "imports": "docker run a"}}\n',
        ),
        "an Earthfile": ("Earthfile", "VERSION 0.8\nFROM node:20\n"),
        "a Jenkinsfile": ("Jenkinsfile", "pipeline { agent { docker { image 'node:20' } } }\n"),
    }  # fmt: skip

    def test_a_file_that_cannot_carry_an_image_is_not_in_the_image_inventory(self):
        for label, (path, text) in self.NOT_IMAGE.items():
            with self.subTest(label):
                got = one_check({**self.BARE, path: text}, V_)
                self.assertEqual(got.status, checks.NOT_APPLICABLE, (got.reason,))

    def test_a_file_a_build_or_deploy_pulls_an_image_from_is_unknown(self):
        for label, (path, text) in self.CARRIES_IMAGE.items():
            with self.subTest(label):
                got = one_check({**self.BARE, path: text}, V_)
                self.assertEqual(got.status, checks.NOT_ASSESSED, (got.reason,))
                self.assertIn(path, got.reason or "")

    CARGO: ClassVar[str] = (
        '[package]\nname = "c"\nversion = "0.0.0"\n\n[dependencies]\nserde = "1"\n'
    )

    def lock_row(self, files: dict[str, str]) -> checks.CheckResult:
        return one_check(files, V_)

    def test_a_cargo_crate_that_is_its_own_workspace_needs_its_own_lock(self):
        standalone = self.CARGO + "\n[workspace]\n"
        files = {
            "Cargo.toml": self.CARGO,
            "Cargo.lock": "",
            "fuzz/Cargo.toml": standalone,
        }
        got = self.lock_row(files)
        self.assertEqual((got.status, got.severity), (checks.FAIL, "low"))
        self.assertEqual(got.paths, ["fuzz/Cargo.toml"])
        self.assertNotIn("format not read", got.detail or "")
        self.assertEqual(
            self.lock_row({**files, "fuzz/Cargo.lock": ""}).status, checks.PASS
        )

    def test_a_workspace_member_is_covered_by_the_root_lock(self):
        root = (
            '[workspace]\nmembers = ["crates/*", "tools/x"]\nexclude = ["crates/old"]\n'
        )
        files = {
            "Cargo.toml": root,
            "Cargo.lock": "",
            "crates/a/Cargo.toml": self.CARGO,
            "tools/x/Cargo.toml": self.CARGO,
        }
        self.assertEqual(self.lock_row(files).status, checks.PASS)
        no_lock = {k: v for k, v in files.items() if k != "Cargo.lock"}
        self.assertEqual(self.lock_row(no_lock).status, checks.FAIL)
        # An excluded crate is its own root: the root lock does not cover it.
        old = {**files, "crates/old/Cargo.toml": self.CARGO}
        self.assertEqual(self.lock_row(old).status, checks.FAIL)
        self.assertEqual(
            self.lock_row({**old, "crates/old/Cargo.lock": ""}).status, checks.PASS
        )

    ANCHORED_COMPOSE: ClassVar[str] = (
        "x-service: &service\n  image: ghcr.io/x/app@sha256:" + GOOD + "\n"
        "  privileged: true\n  volumes:\n    - /var/lib/app:/data\n"
        "services:\n  app:\n    <<: *service\n    ports:\n      - '127.0.0.1:80:80'\n"
    )

    def test_a_compose_file_with_anchors_aliases_and_merge_keys_is_read(self):
        files = {"compose.yaml": self.ANCHORED_COMPOSE}
        got = one_check(files, "service-privilege")
        self.assertEqual(got.status, checks.FAIL, (got.reason, got.detail))
        self.assertIn("app", got.detail or "")  # the merged service's own setting
        self.assertEqual(one_check(files, V_).status, checks.PASS)
        # The merged bind mount is durable state: with no runbook that is a finding.
        self.assertEqual(one_check(files, R_).status, checks.FAIL)

    def test_only_a_compose_file_may_use_fragments(self):
        dependabot = {
            ".github/dependabot.yml": "x: &a 1\nversion: 2\nupdates: []\n",
            "package.json": '{"dependencies": {"a": "^1"}}\n',
            "package-lock.json": "{}\n",
        }
        row = direct(dependabot, D_)
        self.assertEqual(row.status, checks.NOT_ASSESSED, (row.reason, row.detail))

    def test_a_crate_a_workspace_may_have_taken_in_by_path_is_not_decided(self):
        files = {
            "Cargo.toml": '[workspace]\nmembers = ["crates/*"]\n',
            "Cargo.lock": "",
            "extra/Cargo.toml": self.CARGO,
        }
        got = self.lock_row(files)
        self.assertEqual(got.status, checks.NOT_ASSESSED)
        self.assertIn("extra/Cargo.toml", got.reason or "")
        globstar = {**files, "Cargo.toml": '[workspace]\nmembers = ["**"]\n'}
        self.assertEqual(self.lock_row(globstar).status, checks.NOT_ASSESSED)

    FOLDER_MARKERS: ClassVar[dict[str, tuple[str, str, str]]] = {
        # marker: (file name, text, check)
        "an image key": ("app.yaml", "kind: Deployment\nspec:\n  containers:\n  - image: nginx:1\n", V_),
        "a FROM line": ("base.tmpl", "FROM nginx:1\nRUN x\n", V_),
        "docker_image": ("site.yml", "- community.docker.docker_image:\n    name: x\n", V_),
        "postgresql_db": ("site.yml", "- community.postgresql.postgresql_db:\n    name: app\n", R_),
        "volumes": ("app.yaml", "services:\n  a:\n    volumes:\n      - d:/data\n", R_),
        "hostPath": ("pod.yaml", "volumes:\n  - hostPath:\n      path: /srv\n", R_),
    }  # fmt: skip

    def test_a_structural_marker_counts_in_docs_evals_tests_and_fixtures(self):
        for folder in ("docs/x", "evals/x", "tests/x", "fixtures/x", "Tests/Fixtures"):
            for label, (name, text, check) in self.FOLDER_MARKERS.items():
                with self.subTest(folder=folder, marker=label):
                    path = f"{folder}/{name}"
                    got = one_check({**self.BARE, path: text}, check)
                    self.assertIn(got.status, (checks.NOT_ASSESSED, checks.FAIL))
                    self.assertTrue(names_file(got, path), (got.reason, got.detail))

    def test_a_word_alone_does_not_count_in_those_folders(self):
        for folder in ("docs/x", "evals/x", "tests/x", "fixtures/x", "Tests/Fixtures"):
            with self.subTest(folder):
                files = {
                    **self.BARE,
                    f"{folder}/n.yaml": "note: postgres, a container image\n",
                }
                self.assertTrue(awaits_judgment(one_check(files, R_)))
                self.assertEqual(judged_na(files).status, checks.NOT_APPLICABLE)
                self.assertEqual(one_check(files, V_).status, checks.NOT_APPLICABLE)

    def test_a_manifest_script_that_runs_docker_is_an_image_even_with_a_lock(self):
        files = {
            "composer.json": '{"scripts": {"up": "docker run nginx"}}\n',
            "composer.lock": "{}\n",
        }
        got = one_check(files, V_)
        self.assertEqual(got.status, checks.NOT_ASSESSED, (got.reason, got.detail))
        self.assertIn("composer.json", got.reason or "")
        # A dependency name is not a command, so it is no image; a database driver
        # named as a dependency is state evidence all the same.
        files = {
            "package.json": '{"dependencies": {"sqlite3": "^5", "redis": "^4"}}\n',
            "package-lock.json": "{}\n",
        }
        self.assertEqual(one_check(files, V_).status, checks.PASS)
        self.assertEqual(one_check(files, R_).status, checks.NOT_ASSESSED)

    def test_metadata_keys_are_skipped_only_where_a_manifest_keeps_metadata(self):
        top = '{"name": "x", "description": "docker run nginx", "scripts": {"name": "docker run a"}}'
        text = checks._manifest_commands("package.json", top)
        self.assertNotIn("description", text)
        self.assertIn("name docker run a", text)
        toml = '[project]\nname = "docker"\n[tool.poe.tasks]\nname = "docker run x"\n'
        text = checks._manifest_commands("pyproject.toml", toml)
        self.assertNotIn("name docker\n", text + "\n")
        self.assertIn("name docker run x", text)

    def test_a_script_named_like_a_dependency_table_is_still_read(self):
        cases = {
            "dependencies": (
                "package.json",
                '{"name": "x", "scripts": {"dependencies": "docker build -t app ."}}\n',
            ),
            "overrides": (
                "package.json",
                '{"name": "x", "scripts": {"overrides": "podman pull redis"}}\n',
            ),
            "packages and imports": (
                "package.json",
                '{"name": "x", "scripts": {"packages": "docker run nginx:1", "imports": "docker run a"}}\n',
            ),
            "a poe task": (
                "pyproject.toml",
                '[project]\nname = "x"\n[tool.poe.tasks]\ndependencies = "docker compose pull"\n',
            ),
        }
        for label, (path, text) in cases.items():
            with self.subTest(label):
                got = one_check({path: text}, V_)
                self.assertIn(got.status, (checks.NOT_ASSESSED, checks.FAIL))
                self.assertTrue(names_file(got, path), (got.reason, got.detail))

    def test_a_dependency_key_is_skipped_only_for_a_table_or_list(self):
        doc = (
            '{"dependencies": {"redis": "^4"}, "overrides": ["x"],'
            ' "scripts": {"dependencies": "docker build .", "overrides": {"cmd": "pg_dump a"}}}'
        )
        text = checks._manifest_commands("package.json", doc)
        self.assertNotIn("redis", text)
        self.assertIn("dependencies docker build .", text)
        self.assertIn("cmd pg_dump a", text)

    def test_a_script_runner_table_is_read_wherever_it_names_a_dependency_key(self):
        wireit = (
            '{"name": "x", "scripts": {"build": "wireit"}, "wireit": {"dependencies":'
            ' {"command": "docker build -t app ."}}}\n'
        )
        got = one_check({"package.json": wireit, "package-lock.json": "{}"}, V_)
        self.assertIn(got.status, (checks.NOT_ASSESSED, checks.FAIL))
        self.assertTrue(names_file(got, "package.json"), (got.reason, got.detail))

    def test_a_dependency_key_is_skipped_only_at_a_dependency_home(self):
        project = (
            '[project]\ndependencies = ["redis"]\n[project.optional-dependencies]\n'
            'x = ["redis"]\n[dependency-groups]\ndev = ["redis"]\n'
        )
        cargo = (
            '[dependencies]\nredis = "1"\n[build-dependencies]\nredis = "1"\n'
            "[target.'cfg(unix)'.dependencies]\nredis = \"1\"\n"
            '[features]\nr = ["redis"]\n[workspace.dependencies]\nredis = "1"\n'
        )
        cases = {
            "top level": ('{"dependencies": {"redis": "^4"}}', "package.json"),
            "project": (project, "pyproject.toml"),
            "poetry group": (
                '[tool.poetry.group.dev.dependencies]\nredis = "1"\n',
                "pyproject.toml",
            ),
            "cargo": (cargo, "Cargo.toml"),
        }
        for label, (text, path) in cases.items():
            with self.subTest(label):
                self.assertNotIn("redis", checks._manifest_commands(path, text))
        read = checks._manifest_commands(
            "package.json", '{"x": {"packages": {"command": "redis-cli ping"}}}'
        )
        self.assertIn("command redis-cli ping", read)

    def test_a_jsonc_manifest_is_read_with_its_comments_removed(self):
        deno = {"deno.json": '{"tasks": {"publish": "docker push x"}}\n'}
        got = one_check(deno, V_)
        self.assertTrue(names_file(got, "deno.json"), (got.reason, got.detail))
        files = {"deno.jsonc": '// c\n{"tasks": {"up": "docker run nginx"}}\n'}
        got = one_check(files, V_)
        self.assertIn(got.status, (checks.NOT_ASSESSED, checks.FAIL))
        self.assertTrue(names_file(got, "deno.jsonc"), (got.reason, got.detail))
        self.assertEqual(
            checks._manifest_commands("deno.jsonc", files["deno.jsonc"]).split(),
            ["up", "docker", "run", "nginx"],
        )

    def test_a_dockerfile_under_tests_is_read_like_any_other(self):
        got = one_check({"tests/Dockerfile": "FROM nginx:1.25\nRUN x\n"}, V_)
        self.assertEqual((got.status, got.paths), (checks.FAIL, ["tests/Dockerfile"]))

    NO_DEPENDENCY: ClassVar[dict[str, tuple[str, str]]] = {
        "a script named check-dependencies": (
            "package.json",
            '{"name": "x", "scripts": {"check-dependencies": "echo"}}\n',
        ),
        "a config key named requires": (
            "package.json",
            '{"name": "x", "config": {"requires": "x"}}\n',
        ),
        "a poe task named deps": (
            "pyproject.toml",
            '[project]\nname = "x"\n[tool.poe.tasks]\ndeps = "echo"\n',
        ),
        "only workspace and file dependencies": (
            "package.json",
            '{"name": "x", "dependencies": {"a": "workspace:*", "b": "file:../b"}}\n',
        ),
    }  # fmt: skip

    def test_a_manifest_with_no_dependency_entry_is_never_a_missing_lock(self):
        for label, (path, text) in self.NO_DEPENDENCY.items():
            with self.subTest(label):
                got = self.lock_row({path: text})
                self.assertNotEqual(got.status, checks.FAIL, (got.reason, got.detail))

    HAS_DEPENDENCY: ClassVar[dict[str, tuple[str, str]]] = {
        "package.json": (
            "package.json",
            '{"name": "x", "dependencies": {"left-pad": "^1.0.0"}}\n',
        ),
        "pyproject.toml": (
            "pyproject.toml",
            '[project]\nname = "x"\ndependencies = ["requests>=2,<3"]\n',
        ),
        "Cargo.toml": ("Cargo.toml", '[package]\nname = "c"\n[dependencies]\nserde = "1"\n'),
    }  # fmt: skip

    def test_a_manifest_with_a_dependency_entry_and_no_lock_is_a_missing_lock(self):
        for label, (path, text) in self.HAS_DEPENDENCY.items():
            with self.subTest(label):
                got = self.lock_row({path: text})
                self.assertEqual(got.status, checks.FAIL, (got.reason, got.detail))
                self.assertEqual(got.paths, [path])

    UNPARSED: ClassVar[dict[str, tuple[str, str]]] = {
        "composer.json": ("composer.json", '{"require": {"a/b": "^1.0"}}\n'),
        "composer.json with only php": (
            "composer.json",
            '{"require": {"php": ">=8.1", "ext-json": "*"}}\n',
        ),
        "Gemfile": ("Gemfile", "source 'https://rubygems.org'\ngem 'rake'\n"),
        "Pipfile": ("Pipfile", '[packages]\nrequests = "*"\n'),
        "Package.swift": (
            "Package.swift",
            'let p = Package(name: "x", dependencies: [.package(url: "https://x/a", from: "1.0.0")])\n',
        ),
        "Package.swift with a commented package": (
            "Package.swift",
            'let p = Package(name: "x", dependencies: [\n// .package(url: "https://x", from: "1.0.0")\n])\n',
        ),
        "Package.swift with a path package": (
            "Package.swift",
            'let p = Package(name: "x", dependencies: [.package(path: "../a")])\n',
        ),
        "a csproj": (
            "a.csproj",
            '<Project><ItemGroup><PackageReference Include="x" Version="1.0.0" /></ItemGroup></Project>\n',
        ),
        "a csproj with a commented reference": (
            "a.csproj",
            '<Project><!-- <PackageReference Include="x" Version="1" /> --></Project>\n',
        ),
        "deno.json imports": ("deno.json", '{"imports": {"x": "jsr:@std/x@1.0.0"}}\n'),
        "deno.json path aliases": ("deno.json", '{"imports": {"@/": "./src/"}}\n'),
    }  # fmt: skip

    def test_a_format_the_code_does_not_parse_is_never_a_missing_lock(self):
        for label, (path, text) in self.UNPARSED.items():
            with self.subTest(label):
                got = self.lock_row({path: text})
                self.assertEqual(
                    got.status, checks.NOT_ASSESSED, (got.reason, got.detail)
                )
                self.assertTrue(names_file(got, path), (got.reason, got.detail))

    LOCAL_ONLY: ClassVar[dict[str, tuple[str, str]]] = {
        "npm portal": ("package.json", '{"name": "x", "dependencies": {"a": "portal:a"}}\n'),
        "npm local specs": (
            "package.json",
            ('{"name": "x", "dependencies": {"a": "link:../a", "b": "file:b", "c": "workspace:^"},'
            ' "devDependencies": {"d": "patch:d@npm:1.0.0#./d.patch"}}\n'),
        ),
        "npm a value that is not a string": (
            "package.json",
            '{"name": "x", "dependencies": {"a": 1}}\n',
        ),
        "go.mod replaced by a path": (
            "go.mod",
            "module x\n\ngo 1.22\n\nrequire example.com/b v0.0.0\nreplace example.com/b => ./b\n",
        ),
        "go.mod blocks replaced by paths": (
            "go.mod",
            ("module x\n\ngo 1.22\n\nrequire (\n\texample.com/b v0.0.0\n\texample.com/c v0.0.0\n)\n"
            "replace (\n\texample.com/b => ../b\n\texample.com/c v0.0.0 => ./c\n)\n"),
        ),
        "Cargo path": ("Cargo.toml", '[package]\nname = "c"\n[dependencies]\na = { path = "a" }\n'),
        "Cargo dev and target paths": (
            "Cargo.toml",
            ('[package]\nname = "c"\n[dev-dependencies]\na = { path = "a" }\n'
            "[target.'cfg(unix)'.dependencies]\nb = { path = \"b\" }\n"),
        ),
        "Poetry path": (
            "pyproject.toml",
            '[tool.poetry]\nname = "x"\n[tool.poetry.dependencies]\npython = "^3.11"\na = { path = "a" }\n',
        ),
        "Poetry python only": (
            "pyproject.toml",
            '[tool.poetry]\nname = "x"\n[tool.poetry.dependencies]\npython = "^3.11"\n',
        ),
        "uv workspace source": (
            "pyproject.toml",
            '[project]\nname = "x"\ndependencies = ["a"]\n[tool.uv.sources]\na = { workspace = true }\n',
        ),
        "uv path source": (
            "pyproject.toml",
            '[project]\nname = "x"\ndependencies = ["a"]\n[tool.uv.sources]\na = { path = "../a" }\n',
        ),
        "go.mod one replaced, one not": (
            "go.mod",
            ("module x\n\ngo 1.22\n\nrequire (\n\texample.com/b v0.0.0\n\tgithub.com/a/c v1.0.0\n)\n"
            "replace example.com/b => ./b\n"),
        ),
        "Poetry path and a version": (
            "pyproject.toml",
            '[tool.poetry]\nname = "x"\n[tool.poetry.dependencies]\na = { path = "a" }\nrequests = "^2"\n',
        ),
        "uv workspace source and a registry dependency": (
            "pyproject.toml",
            ('[project]\nname = "x"\ndependencies = ["a", "requests>=2,<3"]\n'
            "[tool.uv.sources]\na = { workspace = true }\n"),
        ),
        "npm a vendored tarball": (
            "package.json",
            '{"name": "x", "dependencies": {"a": "vendor/a-1.0.0.tgz"}}\n',
        ),
        "a direct file reference": (
            "pyproject.toml",
            '[project]\nname = "x"\ndependencies = ["a @ file:///srv/a"]\n',
        ),
    }  # fmt: skip

    REMOTE_TOO: ClassVar[dict[str, tuple[str, str]]] = {
        "npm local and a range": (
            "package.json",
            '{"name": "x", "dependencies": {"a": "portal:a", "b": "^1.0.0"}}\n',
        ),
        "Cargo path and a version": (
            "Cargo.toml",
            '[package]\nname = "c"\n[dependencies]\na = { path = "a" }\nserde = "1"\n',
        ),
        "Cargo git": (
            "Cargo.toml",
            '[package]\nname = "c"\n[dependencies]\na = { git = "https://example.invalid/a" }\n',
        ),
        "a direct URL reference": (
            "pyproject.toml",
            '[project]\nname = "x"\ndependencies = ["a @ https://example.invalid/a.whl"]\n',
        ),
    }  # fmt: skip

    def test_a_manifest_whose_dependencies_are_all_local_is_never_a_missing_lock(self):
        for label, (path, text) in self.LOCAL_ONLY.items():
            with self.subTest(label):
                got = self.lock_row({path: text})
                self.assertNotEqual(got.status, checks.FAIL, (got.reason, got.detail))

    def test_one_remote_dependency_among_local_ones_is_a_missing_lock(self):
        for label, (path, text) in self.REMOTE_TOO.items():
            with self.subTest(label):
                got = self.lock_row({path: text})
                self.assertEqual(got.status, checks.FAIL, (got.reason, got.detail))
                self.assertEqual(got.paths, [path])

    PYP: ClassVar[str] = '[project]\nname = "x"\nversion = "1"\n'
    CRG: ClassVar[str] = '[package]\nname = "x"\nversion = "0.1.0"\n'
    POE: ClassVar[str] = (
        '[tool.poetry]\nname = "x"\n[tool.poetry.dependencies]\npython = "^3.11"\n'
    )
    GOM: ClassVar[str] = "module x\n\ngo 1.22\n\n"

    def local_repos(self) -> dict[str, dict[str, str]]:
        pj = '{"name": "x", "dependencies": {"a": "%s"}}\n'
        out: dict[str, dict[str, str]] = {
            f"npm {spec}": {"package.json": pj % spec}
            for spec in ("..", ".", "~/a", "../a", "a-1.0.0.tgz", "FILE:a", "file:a")
        }
        out.update(
            {
                "npm workspace member": {
                    "package.json": '{"name": "x", "workspaces": ["a"], "dependencies": {"a": "*"}}',
                    "a/package.json": '{"name": "a", "version": "1.0.0"}',
                },
                "npm workspace member by range": {
                    "package.json": '{"name": "r", "workspaces": ["packages/*"]}',
                    "packages/a/package.json": '{"name": "a", "version": "1.0.0"}',
                    "packages/b/package.json": '{"name": "b", "dependencies": {"a": "^1.0.0"}}',
                },
                "go replace": {
                    "go.mod": self.GOM
                    + "require e.com/b v0.0.0\nreplace e.com/b => ./b\n"
                },
                "go replace block": {
                    "go.mod": self.GOM
                    + "require (\n\te.com/b v0.0.0\n)\nreplace (\n\te.com/b => ../b\n)\n"
                },
                "go replace with a version": {
                    "go.mod": self.GOM
                    + "require e.com/b v0.0.0\nreplace e.com/b v0.0.0 => ./b\n"
                },
                "go replace by a parent": {
                    "go.mod": self.GOM
                    + "require e.com/b v0.0.0\nreplace e.com/b => ..\n"
                },
                "go replace by an absolute path": {
                    "go.mod": self.GOM
                    + "require e.com/b v0.0.0\nreplace (\n\te.com/b v0.0.0 => /abs/b\n)\n"
                },
                "go replace quoted": {
                    "go.mod": self.GOM
                    + 'require e.com/b v0.0.0\nreplace e.com/b => "./b"\n'
                },
                "go replace with comments": {
                    "go.mod": self.GOM
                    + "require e.com/b v0.0.0 // indirect\nreplace e.com/b => ./b // dev\n"
                },
                "go module block": {
                    "go.mod": self.GOM + "require e.com/b v0.0.0\n",
                    "b/go.mod": "module (\n e.com/b\n)\n",
                },
                "go module block with no space": {
                    "go.mod": self.GOM + "require e.com/b v0.0.0\n",
                    "b/go.mod": "module(\n e.com/b\n)\n",
                },
                "go module after a tab": {
                    "go.mod": self.GOM + "require e.com/b v0.0.0\n",
                    "b/go.mod": "module\te.com/b\n",
                },
                "a python project named by its setup.cfg": {
                    "pyproject.toml": self.PYP + 'dependencies = ["a"]\n',
                    "a/setup.cfg": "[metadata]\nname = a\n",
                },
                "go replace in a go.work": {
                    "go.mod": self.GOM + "require e.com/b v0.0.0\n",
                    "go.work": "go 1.22\nuse .\nreplace e.com/b => ./b\n",
                },
                "go.work use": {
                    "go.mod": self.GOM + "require e.com/b v0.0.0\n",
                    "go.work": "go 1.22\nuse (\n\t.\n\t./b\n)\n",
                    "b/go.mod": "module e.com/b\ngo 1.22\n",
                },
                "go bare require": {"go.mod": self.GOM + "require\n"},
                "cargo path and a version": {
                    "Cargo.toml": self.CRG
                    + '[dependencies]\na = { path = "a", version = "1" }\n'
                },
                "cargo workspace path": {
                    "Cargo.toml": '[workspace]\nmembers = ["m"]\n[workspace.dependencies]\na = { path = "a" }\n'
                },
                "cargo patch": {
                    "Cargo.toml": self.CRG
                    + '[dependencies]\na = "1"\n[patch.crates-io]\na = { path = "a" }\n'
                },
                "cargo replace": {
                    "Cargo.toml": self.CRG
                    + '[dependencies]\na = "1"\n[replace]\n"a:1.0.0" = { path = "a" }\n'
                },
                "cargo sub-table path": {
                    "Cargo.toml": self.CRG + '[dependencies.a]\npath = "a"\n'
                },
                "cargo member of the workspace": {
                    "Cargo.toml": '[workspace]\nmembers = ["m"]\n',
                    "m/Cargo.toml": '[package]\nname = "m"\n[dependencies]\na = "1"\n',
                    "a/Cargo.toml": '[package]\nname = "a"\n',
                },
                "poetry list of paths": {
                    "pyproject.toml": self.POE
                    + 'a = [{path = "a", platform = "linux"}, {path = "b", platform = "darwin"}]\n'
                },
                "poetry path also in project dependencies": {
                    "pyproject.toml": '[project]\nname = "x"\ndependencies = ["a"]\n'
                    '[tool.poetry.dependencies]\na = { path = "a" }\n'
                },
                "uv path": {
                    "pyproject.toml": self.PYP
                    + 'dependencies = ["a"]\n[tool.uv.sources]\na = { path = "a" }\n'
                },
                "uv normalised name": {
                    "pyproject.toml": self.PYP
                    + "dependencies = [\"my-pkg[x]>=1; python_version>'3'\"]\n"
                    '[tool.uv.sources]\nMy_Pkg = { path = "a", editable = true }\n'
                },
                "uv list source": {
                    "pyproject.toml": self.PYP
                    + 'dependencies = ["a"]\n[tool.uv.sources]\n'
                    'a = [{path = "a", marker = "sys_platform == \'linux\'"}, {path = "b"}]\n'
                },
                "uv sources in the workspace root": {
                    "pyproject.toml": '[tool.uv.workspace]\nmembers = ["p/*"]\n[tool.uv.sources]\na = { workspace = true }\n',
                    "p/b/pyproject.toml": '[project]\nname = "b"\ndependencies = ["a"]\n',
                    "p/a/pyproject.toml": '[project]\nname = "a"\n',
                },
                "uv group": {
                    "pyproject.toml": self.PYP
                    + '[dependency-groups]\ndev = ["a"]\n[tool.uv.sources]\na = { workspace = true }\n'
                },
                "a hatch root reference": {
                    "pyproject.toml": self.PYP + 'dependencies = ["a @ {root:uri}/a"]\n'
                },
                "a direct file reference with no space": {
                    "pyproject.toml": self.PYP + 'dependencies = ["a@file:///x/a"]\n'
                },
                "go redirected to another module": {
                    "go.mod": self.GOM
                    + "require e.com/b v0.0.0\nreplace e.com/b => github.com/a/b v1.0.0\n"
                },
                "uv redirected to a git source": {
                    "pyproject.toml": self.PYP
                    + 'dependencies = ["a"]\n[tool.uv.sources]\na = { git = "https://example.invalid/a" }\n'
                },
                "go a replaced module and another": {
                    "go.mod": self.GOM
                    + "require (\n\te.com/b v0.0.0\n\tf.com/c v1.0.0\n)\nreplace e.com/b => ./b\n"
                },
                "go a go.work replace and another module": {
                    "go.mod": self.GOM
                    + "require (\n\te.com/b v0.0.0\n\tf.com/c v1.0.0\n)\n",
                    "go.work": "go 1.22\nuse .\nreplace e.com/b => ./b\n",
                },
                "cargo a patched crate and another": {
                    "Cargo.toml": self.CRG
                    + '[dependencies]\na = "1"\nb = "1"\n[patch.crates-io]\na = { path = "a" }\n'
                },
                "uv a sourced package and another": {
                    "pyproject.toml": self.PYP
                    + 'dependencies = ["a", "b"]\n[tool.uv.sources]\na = { workspace = true }\n'
                },
                "uv a root source and a member's other dependency": {
                    "pyproject.toml": '[tool.uv.workspace]\nmembers = ["p/*"]\n[tool.uv.sources]\na = { workspace = true }\n',
                    "p/b/pyproject.toml": '[project]\nname = "b"\ndependencies = ["a", "requests>=2,<3"]\n',
                    "p/a/pyproject.toml": '[project]\nname = "a"\n',
                },
                "poetry a path package and another": {
                    "pyproject.toml": self.POE + 'a = { path = "a" }\nb = "^1"\n'
                },
                "an extra of the project itself": {
                    "pyproject.toml": self.PYP
                    + '[project.optional-dependencies]\ncli = []\nall = ["x[cli]"]\n'
                },
            }
        )
        return out

    def remote_repos(self) -> dict[str, dict[str, str]]:
        return {
            "npm a workspace member and a registry package": {
                "package.json": '{"name": "x", "workspaces": ["a"], "dependencies": {"a": "*", "r": "^18"}}',
                "a/package.json": '{"name": "a", "version": "1.0.0"}',
            },
            "npm a dist-tag, a URL and a git shorthand": {
                "package.json": '{"name": "x", "dependencies": {"b": "latest"}}'
            },
            "cargo a path crate and a git one": {
                "Cargo.toml": self.CRG
                + '[dependencies]\na = { path = "a" }\nb = { git = "https://example.invalid/b" }\n'
            },
            "cargo a workspace member and a crate": {
                "Cargo.toml": '[workspace]\nmembers = ["m"]\n',
                "m/Cargo.toml": '[package]\nname = "m"\n[dependencies]\na = "1"\nserde = "1"\n',
                "a/Cargo.toml": '[package]\nname = "a"\n',
            },
            "go two modules and no replace": {
                "go.mod": self.GOM
                + "require (\n\te.com/b v1.0.0\n\tf.com/c v1.0.0\n)\n"
            },
            "go a licence header with quotes": {
                "go.mod": '// Apache License, Version 2.0 (the "License");\n'
                + self.GOM
                + "require e.com/b v1.0.0\n"
            },
            "go a require after a tab": {
                "go.mod": self.GOM + "require\te.com/b v1.0.0\n"
            },
            "go a require block with no space, beside an empty one": {
                "go.mod": self.GOM + "require ()\nrequire(\n\te.com/b v1.0.0\n)\n"
            },
            "npm a local path beside a range": {
                "package.json": '{"name": "x", "dependencies": {"a": "file:a", "b": "^1"}}'
            },
            "npm an unnamed member is a folder name, so another dependency fails": {
                "package.json": '{"name": "x", "workspaces": ["packages/*"], "dependencies": {"a": "*", "r": "^1"}}',
                "packages/a/package.json": '{"version": "1.0.0"}',
            },
            "python a ruff table next to a registry dependency": {
                "pyproject.toml": self.PYP
                + 'dependencies = ["b>=1"]\n[tool.ruff]\nline-length = 88\n'
            },
            "python a direct reference to a URL": {
                "pyproject.toml": self.PYP
                + 'dependencies = ["a @ https://example.invalid/a.whl"]\n'
            },
        }

    REGISTRY: ClassVar[dict[str, tuple[str, str]]] = {
        "package.json": ("package.json", '{"name": "x", "dependencies": {"b": "^1"}}'),
        "go.mod": ("go.mod", "module x\n\ngo 1.22\n\nrequire f.com/c v1.0.0\n"),
        "Cargo.toml": ("Cargo.toml", '[package]\nname = "x"\n[dependencies]\nb = "1"\n'),
        "pyproject.toml": ("pyproject.toml", '[project]\nname = "x"\ndependencies = ["b>=1"]\n'),
    }  # fmt: skip

    # A redirect mechanism anywhere in an ecosystem's files leaves every missing lock
    # of that ecosystem undecided: the files here sit beside a registry dependency
    # (`REGISTRY`) that alone would fail.
    REDIRECTS: ClassVar[dict[str, tuple[str, dict[str, str]]]] = {
        "go replace with a tab": ("go.mod", {"go.mod": "module x\n\nrequire f.com/c v1.0.0\nreplace\te.com/b => ./b\n"}),
        "go replace( with no space": ("go.mod", {"go.mod": "module x\n\nrequire f.com/c v1.0.0\nreplace(\n\te.com/b => ./b\n)\n"}),
        "go replace with a version": ("go.mod", {"go.mod": "module x\n\nrequire f.com/c v1.0.0\nreplace e.com/b v1.0.0 => ./b\n"}),
        "go.work alone": ("go.mod", {"go.mod": "module x\n\nrequire f.com/c v1.0.0\n", "go.work": "go 1.22\nuse .\n"}),
        "go replace in a go.work": ("go.mod", {"go.mod": "module x\n\nrequire f.com/c v1.0.0\n", "go.work": "go 1.22\nuse .\nreplace e.com/b => ./b\n"}),
        "npm overrides": ("package.json", {"package.json": '{"name": "x", "dependencies": {"b": "^1"}, "overrides": {"b": "file:b"}}'}),
        "npm pnpm.overrides": ("package.json", {"package.json": '{"name": "x", "dependencies": {"b": "^1"}, "pnpm": {"overrides": {"b": "link:b"}}}'}),
        "yarn resolutions": ("package.json", {"package.json": '{"name": "x", "dependencies": {"b": "^1"}, "resolutions": {"b": "portal:b"}}'}),
        "pnpm-workspace.yaml overrides": ("package.json", {"package.json": '{"name": "x", "dependencies": {"b": "^1"}}', "pnpm-workspace.yaml": "packages:\n  - a\noverrides:\n  b: link:./b\n"}),
        "pnpm catalog": ("package.json", {"package.json": '{"name": "x", "dependencies": {"b": "catalog:"}}', "pnpm-workspace.yaml": "catalog:\n  b: ^1\n"}),
        "patchedDependencies": ("package.json", {"package.json": '{"name": "x", "dependencies": {"b": "^1"}, "pnpm": {"patchedDependencies": {"b@1.0.0": "p.patch"}}}'}),
        "a .pnpmfile.cjs": ("package.json", {"package.json": '{"name": "x", "dependencies": {"b": "^1"}}', ".pnpmfile.cjs": "module.exports = {}\n"}),
        "uv sources": ("pyproject.toml", {"pyproject.toml": '[project]\nname = "x"\ndependencies = ["b>=1", "a"]\n[tool.uv.sources]\na = { workspace = true }\n'}),
        "uv override-dependencies": ("pyproject.toml", {"pyproject.toml": '[project]\nname = "x"\ndependencies = ["b>=1"]\n[tool.uv]\noverride-dependencies = ["b @ file:///x/b"]\n'}),
        "uv constraint-dependencies": ("pyproject.toml", {"pyproject.toml": '[project]\nname = "x"\ndependencies = ["b>=1"]\n[tool.uv]\nconstraint-dependencies = ["b<2"]\n'}),
        "uv.toml sources": ("pyproject.toml", {"pyproject.toml": '[project]\nname = "x"\ndependencies = ["b>=1"]\n', "uv.toml": '[sources]\nb = { path = "b" }\n'}),
        "pdm resolution overrides": ("pyproject.toml", {"pyproject.toml": '[project]\nname = "x"\ndependencies = ["b>=1"]\n[tool.pdm.resolution.overrides]\nb = "file:///x/b"\n'}),
        "poetry path": ("pyproject.toml", {"pyproject.toml": '[tool.poetry]\nname = "x"\n[tool.poetry.dependencies]\na = { path = "a" }\nb = "^1"\n'}),
        "cargo patch": ("Cargo.toml", {"Cargo.toml": '[package]\nname = "x"\n[dependencies]\nb = "1"\n[patch.crates-io]\nb = { path = "b" }\n'}),
        "cargo replace with a version in the key": ("Cargo.toml", {"Cargo.toml": '[package]\nname = "x"\n[dependencies]\nb = "1"\n[replace]\n"b@1.0.0" = { path = "b" }\n'}),
        "cargo patch in .cargo/config.toml": ("Cargo.toml", {"Cargo.toml": '[package]\nname = "x"\n[dependencies]\nb = "1"\n', ".cargo/config.toml": '[patch.crates-io]\nb = { path = "b" }\n'}),
        "cargo paths in .cargo/config": ("Cargo.toml", {"Cargo.toml": '[package]\nname = "x"\n[dependencies]\nb = "1"\n', ".cargo/config": 'paths = ["b"]\n'}),
    }  # fmt: skip

    def test_a_redirect_anywhere_in_an_ecosystem_leaves_its_missing_locks_undecided(
        self,
    ):
        for label, (manifest, files) in self.REDIRECTS.items():
            with self.subTest(label):
                got = self.lock_row(files)
                self.assertEqual(
                    got.status, checks.NOT_ASSESSED, (got.reason, got.detail)
                )
        for label, (path, text) in self.REGISTRY.items():
            with self.subTest(f"without it: {label}"):
                got = self.lock_row({path: text})
                self.assertEqual(got.status, checks.FAIL, (got.reason, got.detail))

    # Tables and keys that look like a redirect and send nothing anywhere: beside a
    # registry dependency and no lock, each is a missing lock.
    NOT_REDIRECTS: ClassVar[dict[str, tuple[str, str]]] = {
        "mypy overrides": ("pyproject.toml", '[[tool.mypy.overrides]]\nmodule = "yaml.*"\nignore_missing_imports = true\n'),
        "cibuildwheel overrides": ("pyproject.toml", '[[tool.cibuildwheel.overrides]]\nselect = "*"\n'),
        "hatch version path": ("pyproject.toml", '[tool.hatch.version]\npath = "src/x/__about__.py"\n'),
        "pdm version path": ("pyproject.toml", '[tool.pdm.version]\nsource = "file"\npath = "x/__init__.py"\n'),
        "hatch wheel sources": ("pyproject.toml", '[tool.hatch.build.targets.wheel]\nsources = ["src"]\n'),
        "pytest and coverage paths": ("pyproject.toml", '[tool.coverage.paths]\nsource = ["src"]\n[tool.pytest.ini_options]\npythonpath = ["src"]\n'),
        "a script named overrides": ("pyproject.toml", '[project.scripts]\noverrides = "x:m"\n'),
        "eslintConfig overrides": ("package.json", ',"eslintConfig": {"overrides": [{"files": ["*.ts"]}]}'),
        "prettier overrides": ("package.json", ',"prettier": {"overrides": []}'),
        "a script named overrides or catalog": ("package.json", ',"scripts": {"overrides": "x", "catalog": "y", "patch": "z"}'),
        "a dependency named catalog": ("package.json", ',"devDependencies": {"catalog": "^1"}'),
        "a poetry entry with a remote url": (
            "pyproject.toml",
            '[tool.poetry.dependencies]\nx = { url = "https://example.invalid/x.whl" }\n',
        ),
        "a URL that merely contains file:": (
            "pyproject.toml",
            '[project.optional-dependencies]\nx = ["a @ https://example.invalid/profile:1/a.whl"]\n',
        ),
        "a cargo dependency named patch": ("Cargo.toml", 'patch = "0.7"\n'),
        "a cargo bin path": ("Cargo.toml", '[lib]\npath = "src/l.rs"\n'),
        "cargo config without patches": (".cargo/config.toml", '[build]\nrustflags = ["-C"]\n[alias]\nxtask = "run"\n'),
    }  # fmt: skip

    # The exact key paths that do redirect.
    KEY_PATHS: ClassVar[dict[str, tuple[str, str]]] = {
        "tool.uv.sources": ("pyproject.toml", '[tool.uv.sources]\nx = { workspace = true }\n'),
        "tool.uv.override-dependencies": ("pyproject.toml", '[tool.uv]\noverride-dependencies = ["x>=1"]\n'),
        "tool.uv.constraint-dependencies": ("pyproject.toml", '[tool.uv]\nconstraint-dependencies = ["x<2"]\n'),
        "tool.pdm.resolution.overrides": ("pyproject.toml", '[tool.pdm.resolution.overrides]\nx = "1"\n'),
        "a poetry entry with a file key": ("pyproject.toml", '[tool.poetry.dependencies]\nx = { file = "x.whl" }\n'),
        "a poetry entry with a file: url": (
            "pyproject.toml",
            '[tool.poetry.group.dev.dependencies]\nx = { url = "file:///src/x.whl" }\n',
        ),
        "a pdm dev group with a file: reference": ("pyproject.toml", '[tool.pdm.dev-dependencies]\ntest = ["x @ file:///src/x"]\n'),
        "uv.toml sources": ("uv.toml", '[sources]\nx = { path = "x" }\n'),
        "uv.toml override-dependencies": ("uv.toml", 'override-dependencies = ["x>=1"]\n'),
        "npm overrides": ("package.json", ',"overrides": {"x": "1"}'),
        "npm resolutions": ("package.json", ',"resolutions": {"x": "1"}'),
        "npm patchedDependencies": ("package.json", ',"patchedDependencies": {"x@1": "p"}'),
        "npm catalog": ("package.json", ',"catalog": {"x": "^1"}'),
        "npm catalogs": ("package.json", ',"catalogs": {"a": {"x": "^1"}}'),
        "npm workspaces.catalog": ("package.json", ',"workspaces": {"packages": ["a"], "catalog": {"x": "^1"}}'),
        "npm pnpm.overrides": ("package.json", ',"pnpm": {"overrides": {"x": "1"}}'),
        "npm pnpm.patchedDependencies": ("package.json", ',"pnpm": {"patchedDependencies": {"x@1": "p"}}'),
        "pnpm-workspace.yaml overrides": ("pnpm-workspace.yaml", 'overrides:\n  x: 1\n'),
        "pnpm-workspace.yaml catalogs": ("pnpm-workspace.yaml", 'catalogs:\n  a:\n    x: ^1\n'),
        "cargo patch": ("Cargo.toml", '[patch.crates-io]\nx = { path = "x" }\n'),
        "cargo quoted patch": ("Cargo.toml", '["patch".crates-io]\nx = { path = "x" }\n'),
        "cargo replace": ("Cargo.toml", '[replace]\n"x:1.0.0" = { path = "x" }\n'),
        "cargo config patch": (".cargo/config.toml", '[patch.crates-io]\nx = { path = "x" }\n'),
        "cargo config source replacement": (
            ".cargo/config.toml",
            '[source.crates-io]\nreplace-with = "v"\n[source.v]\ndirectory = "vendor"\n',
        ),
        "cargo config paths": (".cargo/config", 'paths = ["x"]\n'),
    }  # fmt: skip

    def with_registry(self, manifest: str, extra: str) -> dict[str, str]:
        """The registry manifest of an ecosystem, with `extra` written into it."""
        if extra.startswith(","):  # a JSON fragment for package.json
            return {
                "package.json": '{"name": "x", "dependencies": {"b": "^1"}'
                + extra
                + "}"
            }
        base = {
            "pyproject.toml": '[project]\nname = "x"\ndependencies = ["b>=1"]\n',
            "Cargo.toml": '[package]\nname = "x"\n[dependencies]\nb = "1"\n',
        }
        return {manifest: base.get(manifest, "") + extra} if manifest in base else {}

    def registry_files(self, manifest: str, extra: str) -> dict[str, str]:
        if manifest in ("pyproject.toml", "Cargo.toml", "package.json"):
            return self.with_registry(manifest, extra)
        eco_manifest = {
            "uv.toml": (
                "pyproject.toml",
                '[project]\nname = "x"\ndependencies = ["b>=1"]\n',
            ),
            "pnpm-workspace.yaml": (
                "package.json",
                '{"name": "x", "dependencies": {"b": "^1"}}',
            ),
            ".cargo/config.toml": (
                "Cargo.toml",
                '[package]\nname = "x"\n[dependencies]\nb = "1"\n',
            ),
            ".cargo/config": (
                "Cargo.toml",
                '[package]\nname = "x"\n[dependencies]\nb = "1"\n',
            ),
        }[manifest]
        return {eco_manifest[0]: eco_manifest[1], manifest: extra}

    def test_a_table_that_redirects_nothing_leaves_a_missing_lock_a_fail(self):
        for label, (manifest, extra) in self.NOT_REDIRECTS.items():
            with self.subTest(label):
                got = self.lock_row(self.registry_files(manifest, extra))
                self.assertEqual(got.status, checks.FAIL, (got.reason, got.detail))

    def test_each_key_path_that_redirects_leaves_a_missing_lock_undecided(self):
        for label, (manifest, extra) in self.KEY_PATHS.items():
            with self.subTest(label):
                got = self.lock_row(self.registry_files(manifest, extra))
                self.assertEqual(
                    got.status, checks.NOT_ASSESSED, (got.reason, got.detail)
                )

    ASIDE: ClassVar[tuple[str, ...]] = (
        "tests", "test", "fixtures", "docs", "evals", "vendor", "node_modules/z",
        "third_party", "spec", "testdata",
    )  # fmt: skip

    BROKEN: ClassVar[dict[str, tuple[str, str, str]]] = {
        "go conflict markers": ("go.mod", "go.mod", "<<<<<<< HEAD\nmodule e.com/y\n=======\nmodule e.com/z\n>>>>>>> b\n"),
        "go garbage": ("go.mod", "go.mod", "{ nope"),
        "go unclosed require block": ("go.mod", "go.mod", "module e.com/y\n\nrequire (\n\te.com/b v1.0.0\n"),
        "npm garbage": ("package.json", "package.json", "{ nope"),
        "python garbage": ("pyproject.toml", "pyproject.toml", "[ nope"),
        "uv.toml garbage": ("pyproject.toml", "uv.toml", "[ nope"),
        "cargo garbage": ("Cargo.toml", "Cargo.toml", "[ nope"),
        "cargo config garbage": ("Cargo.toml", ".cargo/config.toml", "[ nope"),
        "pnpm-workspace.yaml unclosed": ("package.json", "pnpm-workspace.yaml", "packages: [\n"),
        "pnpm-workspace.yaml flow mapping": ("package.json", "pnpm-workspace.yaml", "{overrides: {b: 'link:../b'}}\n"),
        "pnpm-workspace.yaml indented root": ("package.json", "pnpm-workspace.yaml", "  packages:\n    - a\n"),
    }  # fmt: skip

    def test_a_file_that_cannot_be_read_leaves_its_ecosystem_undecided(self):
        for label, (manifest, broken, text) in self.BROKEN.items():
            registry = dict([self.REGISTRY[manifest]])
            with self.subTest(f"beside: {label}"):
                got = self.lock_row(
                    {**registry, f"a/{broken}": text}
                    if "/" not in broken
                    else {**registry, broken: text}
                )
                self.assertEqual(
                    got.status, checks.NOT_ASSESSED, (got.reason, got.detail)
                )
            with self.subTest(f"in tests, a manifest outside: {label}"):
                got = self.lock_row({**registry, f"tests/{broken}": text})
                self.assertEqual(got.status, checks.FAIL, (got.reason, got.detail))
            if broken in self.REGISTRY:
                with self.subTest(f"in tests, a manifest inside: {label}"):
                    inside = {
                        f"tests/x/{broken}": text,
                        f"tests/y/{manifest}": self.REGISTRY[manifest][1],
                    }
                    got = self.lock_row(inside)
                    self.assertEqual(
                        got.status, checks.NOT_ASSESSED, (got.reason, got.detail)
                    )

    def test_a_workspace_file_that_only_lists_packages_redirects_nothing(self):
        got = self.lock_row(
            {
                "package.json": '{"name": "x", "dependencies": {"b": "^1"}}',
                "pnpm-workspace.yaml": "packages:\n  - 'packages/*'\n",
            }
        )
        self.assertEqual(got.status, checks.FAIL, (got.reason, got.detail))

    def test_a_member_in_an_excluded_folder_is_still_a_name_the_repo_declares(self):
        for folder in self.ASIDE:
            cases = {
                "npm": {
                    "package.json": f'{{"name": "x", "workspaces": ["{folder}/*"], "devDependencies": {{"helpers": "*"}}}}',
                    f"{folder}/helpers/package.json": '{"name": "helpers", "version": "1.0.0"}',
                },
                "py": {
                    "pyproject.toml": '[project]\nname = "x"\ndependencies = ["helpers"]\n',
                    f"{folder}/helpers/pyproject.toml": '[project]\nname = "helpers"\n',
                },
                "cargo": {
                    "Cargo.toml": '[package]\nname = "x"\n[dependencies]\nhelpers = "1"\n',
                    f"{folder}/helpers/Cargo.toml": '[package]\nname = "helpers"\n',
                },
                "go": {
                    "go.mod": "module e.com/x\n\nrequire e.com/x/helpers v1.0.0\n",
                    f"{folder}/helpers/go.mod": "module e.com/x/helpers\n",
                },
            }
            for eco, files in cases.items():
                with self.subTest(f"{folder}: {eco}"):
                    got = self.lock_row(files)
                    self.assertNotEqual(
                        got.status, checks.FAIL, (got.reason, got.detail)
                    )

    def test_a_redirect_or_a_broken_file_in_an_excluded_folder_binds_the_manifests_in_it(
        self,
    ):
        for folder in ("tests", "fixtures", "node_modules/z"):
            cases = {
                "go": {
                    f"{folder}/go.mod": "module e.com/t\n\nrequire e.com/b v1.0.0\n\nreplace e.com/b => ../../b\n"
                },
                "py": {
                    f"{folder}/e/pyproject.toml": '[project]\nname = "e"\ndependencies = ["a"]\n[tool.uv.sources]\na = { path = "../../../a" }\n'
                },
                "npm": {
                    f"{folder}/e/package.json": '{"name": "e", "dependencies": {"a": "^1"}, "overrides": {"a": "file:../a"}}'
                },
                "cargo": {
                    f"{folder}/e/Cargo.toml": '[package]\nname = "e"\n[dependencies]\na = "1"\n[patch.crates-io]\na = { path = "a" }\n'
                },
            }
            for eco, files in cases.items():
                with self.subTest(f"{folder}: {eco}"):
                    got = self.lock_row(files)
                    self.assertNotEqual(
                        got.status, checks.FAIL, (got.reason, got.detail)
                    )

    def test_a_redirect_or_a_broken_file_in_tests_or_docs_does_not_silence_a_real_fail(
        self,
    ):
        for folder in ("tests", "fixtures", "evals", "docs", "test/data"):
            for label, (manifest, files) in self.REDIRECTS.items():
                if label == "go.work alone":
                    continue
                aside = {f"{folder}/{k}": v for k, v in files.items()}
                real = dict([self.REGISTRY[manifest]])
                with self.subTest(f"{folder}: {label}"):
                    got = self.lock_row({**real, **aside})
                    self.assertEqual(got.status, checks.FAIL, (got.reason, got.detail))
            for name, text in (
                ("package.json", "{not json"),
                ("pyproject.toml", "[broken"),
                ("Cargo.toml", "[broken"),
            ):
                with self.subTest(f"{folder}: broken {name}"):
                    got = self.lock_row(
                        {**dict([self.REGISTRY[name]]), f"{folder}/{name}": text}
                    )
                    self.assertEqual(got.status, checks.FAIL, (got.reason, got.detail))
        # A real manifest that cannot be parsed still leaves its ecosystem undecided.
        got = self.lock_row(
            {**dict([self.REGISTRY["pyproject.toml"]]), "sub/pyproject.toml": "[broken"}
        )
        self.assertEqual(got.status, checks.NOT_ASSESSED, (got.reason, got.detail))

    def test_a_dependency_counts_only_when_it_is_positively_remote(self):
        for label, files in self.local_repos().items():
            with self.subTest(label):
                got = self.lock_row(files)
                self.assertIn(
                    got.status,
                    (checks.NOT_ASSESSED, checks.NOT_APPLICABLE),
                    (got.reason, got.detail),
                )

    def test_one_dependency_that_is_remote_and_not_redirected_is_a_missing_lock(self):
        for label, files in self.remote_repos().items():
            with self.subTest(label):
                got = self.lock_row(files)
                self.assertEqual(got.status, checks.FAIL, (got.reason, got.detail))

    def test_a_cargo_exclude_is_a_path_prefix(self):
        files = {
            "Cargo.toml": '[workspace]\nmembers = ["examples/*"]\nexclude = ["examples"]\n',
            "Cargo.lock": "",
            "examples/a/Cargo.toml": self.CARGO,
        }
        got = self.lock_row(files)
        self.assertEqual(got.status, checks.FAIL)
        self.assertEqual(got.paths, ["examples/a/Cargo.toml"])
        self.assertEqual(
            self.lock_row({**files, "examples/a/Cargo.lock": ""}).status, checks.PASS
        )
        starred = {**files, "Cargo.toml": '[workspace]\nexclude = ["**"]\n'}
        self.assertEqual(self.lock_row(starred).status, checks.NOT_ASSESSED)

    def test_a_symlink_with_nothing_to_read_is_unknown_where_its_name_is_inventoried(
        self,
    ):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "outside.txt").write_text("FROM scratch\n")
            root = base / "r"
            root.mkdir()
            (root / "README.md").write_text("# x\n")
            os.symlink("../outside.txt", root / "Dockerfile")
            os.symlink("nowhere", root / "docker-compose.yml")
            os.symlink("../outside.txt", root / "package.json")
            os.symlink("../outside.txt", root / "notes.txt")
            self.git(root, "init", "-q")
            self.git(root, "add", "-A")
            repo = checks.Repo.from_git(root)
            self.assertEqual(repo.tracked, ["README.md"])
            self.assertEqual(
                repo.unreadable,
                ["Dockerfile", "docker-compose.yml", "notes.txt", "package.json"],
            )
            rows = by_id(checks.run(repo))
            for check in ("service-privilege", V_, U_):
                with self.subTest(check):
                    self.assertEqual(rows[check].status, checks.NOT_ASSESSED)
            self.assertIn("Dockerfile", rows[V_].reason or "")
            self.assertIn("package.json", rows[U_].reason or "")
            self.assertNotIn("notes.txt", rows[V_].reason or "")

    def test_a_crate_with_no_workspace_above_it_needs_the_lock_beside_it(self):
        files = {"Cargo.lock": "", "tools/Cargo.toml": self.CARGO}
        self.assertEqual(self.lock_row(files).status, checks.FAIL)
        self.assertEqual(
            self.lock_row({**files, "tools/Cargo.lock": ""}).status, checks.PASS
        )


CI_WORKFLOW = _ci_texts()["ci.yml"]
CI_NIGHTLY = _ci_texts()["nightly.yml"]

if __name__ == "__main__":
    unittest.main()
