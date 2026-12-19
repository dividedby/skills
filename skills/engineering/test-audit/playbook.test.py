"""Self-tests for the test-audit playbook's deterministic checks (checks.py).

Runs the mutation row, the gate table, the roll-up, the safety tags and the output
guard over the #762 fixtures' expected results and over small inline cases, without
a model, a network, a mutation tool or the subject's code, and holds the playbook to
what the fixtures and expectations.json say: the mutation row `not-assessed` with
the command that would add the evidence (the run `partial` when a requested run
could not finish, a failed tool never `pass`), the area rated from the decided
checks, no recommendation to cut or weaken a safety check (AC-13-3), the pilot
inputs left unchanged by a run over them (AC-13-4), and the gate table hygiene-audit
reads. It also holds the prose to the catalog and the outputs to the shared scrub.

Needs only the standard library and git. No model call, no network.

Run: python3 -B skills/engineering/test-audit/playbook.test.py
"""

from __future__ import annotations

import ast
import configparser
import contextlib
import copy
import datetime as dt
import hashlib
import importlib.util
import io
import itertools
import json
import os
import random
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path
from typing import Any, ClassVar, cast
from unittest import mock

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[2]
SCRUB = REPO_ROOT / "shared" / "audit" / "scrub.py"
PILOT_FIXTURES = REPO_ROOT / "skills" / "engineering" / "repo-audit" / "evals"
HYGIENE = REPO_ROOT / "skills" / "engineering" / "hygiene-audit" / "checks.py"
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "evals"))
import checks
import fixtures


def load_status():
    path = HERE / "shared" / "status.py"
    spec = importlib.util.spec_from_file_location("test_audit_test_status", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    cast(SourceFileLoader, spec.loader).exec_module(module)
    return module


status = load_status()
EXPECTATIONS = json.loads((HERE / "evals" / "expectations.json").read_text())
CATALOG = EXPECTATIONS["checks"]
FIXTURE_EXPECTATIONS = EXPECTATIONS["fixtures"]


def conditions_for(name: str, repo: Path) -> checks.MutationConditions:
    """What a run on a fixture was asked to do: the expectations' run conditions and
    the scope setup.cfg names (the file a `mutmut run` reads)."""
    cond = FIXTURE_EXPECTATIONS[name]["run_conditions"]
    cfg = configparser.ConfigParser()
    cfg.read(repo / "setup.cfg")
    scope = [p.strip() for p in cfg["mutmut"]["paths_to_mutate"].split(",")]
    return checks.MutationConditions.from_dict(
        {**cond, "scope": scope, "scope_file": "setup.cfg"}
    )


def rows_for(name: str, repo: Path) -> list[checks.CheckResult]:
    """The check rows of a fixture: the model's four from the expectations, the
    mutation row from the script."""
    rows = [
        checks.CheckResult(c["check_id"], c["status"], c["reason"])
        for c in FIXTURE_EXPECTATIONS[name]["checks"]
        if c["check_id"] != checks.MUTATION_ROW
    ]
    return [*rows, checks.mutation_row(conditions_for(name, repo))]


def cond(**kwargs: Any) -> checks.MutationConditions:
    base: dict[str, Any] = {
        "mutation_requested": True,
        "tool": "mutmut",
        "tool_installed": True,
        "time_box_seconds": 60,
        "time_box_reached": False,
        "scope": ["src/a.py", "src/b.py"],
        "scope_file": "setup.cfg",
        "tool_failed": False,
        "execution_allowed": True,
    }
    base.update(kwargs)
    return checks.MutationConditions.from_dict(base)


def finding(**kwargs: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": "test-1",
        "severity": "low",
        "check_id": "assertion-free-test",
        "claim": "`test_runs` calls the code and asserts nothing.",
        "fix": "Assert the result it returns.",
        "evidence": [{"type": "file", "ref": "tests/test_a.py"}],
        "proof": {"type": "static", "detail": "read tests/test_a.py: no assert"},
        "limitations": [],
    }
    base.update(kwargs)
    return base


def snapshot(root: Path) -> dict[str, tuple[int, int, str | None]]:
    """Every file and folder under root: modification time, size and content hash.
    A created, edited, touched or deleted entry changes it."""
    out: dict[str, tuple[int, int, str | None]] = {}
    for path in sorted(root.rglob("*")):
        stat = path.stat()
        digest = (
            hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
        )
        out[path.relative_to(root).as_posix()] = (
            stat.st_mtime_ns,
            stat.st_size,
            digest,
        )
    return out


def run_cli(*args: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(HERE / "checks.py"), *args],
        capture_output=True,
        text=True,
        check=False,
        **kwargs,
    )


class FixtureCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.repos = fixtures.generate(cls.root / "fx")

    def write(self, name: str, data: Any) -> str:
        path = self.root / name
        path.write_text(data if isinstance(data, str) else json.dumps(data))
        return str(path)


class MutationRowTests(FixtureCase):
    """AC-13-1: tool unavailable or time budget hit is Not assessed, run partial."""

    def test_the_row_and_run_state_match_the_expectations_for_every_fixture(self):
        for name, repo in self.repos.items():
            exp = FIXTURE_EXPECTATIONS[name]
            row = checks.mutation_row(conditions_for(name, repo))
            want = next(
                c for c in exp["checks"] if c["check_id"] == checks.MUTATION_ROW
            )
            with self.subTest(fixture=name):
                self.assertEqual(
                    (row.status, row.reason), (want["status"], want["reason"])
                )
                self.assertEqual(
                    checks.run_state(rows_for(name, repo)), exp["run_state"]
                )

    def test_each_reason_ends_with_the_command_and_scope_that_add_the_evidence(self):
        for label, c, command in (
            ("mutmut", cond(mutation_requested=False), "mutmut run"),
            ("stryker", cond(tool="stryker", tool_installed=False), "stryker run"),
            (
                "cargo",
                cond(tool="cargo-mutants", time_box_reached=True),
                "cargo mutants",
            ),
        ):
            row = checks.mutation_row(c)
            with self.subTest(label):
                self.assertEqual(row.status, "not-assessed")
                self.assertIn(f"`{command}`", row.reason or "")
                self.assertTrue(
                    (row.reason or "").endswith("setup.cfg to src/a.py, src/b.py")
                )

    def test_the_scope_is_worded_by_where_it_is_held(self):
        on_the_command_line = checks.mutation_row(
            cond(scope_file=None, tool_installed=False)
        )
        self.assertTrue(
            (on_the_command_line.reason or "").endswith("scoped to src/a.py, src/b.py")
        )
        unnamed = checks.mutation_row(
            cond(mutation_requested=False, scope=[], scope_file=None)
        )
        self.assertTrue((unnamed.reason or "").endswith("scoped to the files you name"))

    def test_a_run_that_was_not_asked_for_is_not_assessed_and_the_run_complete(self):
        row = checks.mutation_row(cond(mutation_requested=False, tool_installed=None))
        self.assertEqual((row.status, row.partial), ("not-assessed", False))
        self.assertTrue(
            (row.reason or "").startswith("mutation run not requested (opt-in only)")
        )
        self.assertEqual(checks.run_state([row]), "complete")

    def test_a_requested_run_that_could_not_finish_makes_the_run_partial(self):
        for label, c in (
            ("tool missing", cond(tool_installed=False)),
            ("time box over", cond(time_box_reached=True)),
        ):
            row = checks.mutation_row(c)
            with self.subTest(label):
                self.assertEqual((row.status, row.partial), ("not-assessed", True))
                self.assertEqual(
                    checks.run_state([checks.CheckResult("x", "pass"), row]), "partial"
                )

    def test_the_time_box_is_named_in_the_reason(self):
        row = checks.mutation_row(cond(time_box_seconds=90, time_box_reached=True))
        self.assertIn(
            "the 90 second time box ended before it finished", row.reason or ""
        )

    def test_a_missing_tool_wins_over_a_time_box(self):
        row = checks.mutation_row(cond(tool_installed=False, time_box_reached=True))
        self.assertIn("is not installed", row.reason or "")

    def test_a_tool_that_failed_is_an_error_never_a_pass(self):
        for c in (
            cond(tool_failed=True),
            cond(tool_failed=True, time_box_reached=True),
        ):
            row = checks.mutation_row(c)
            with self.subTest(time_box=c.time_box_reached):
                self.assertEqual(row.status, "error")
                self.assertTrue(row.partial)
                self.assertEqual(checks.run_state([row]), "failed")
                self.assertEqual(
                    checks.run_state([checks.CheckResult("x", "pass"), row]), "partial"
                )

    def test_a_failed_tool_is_failed_alone_and_partial_beside_other_rows(self):
        # status.py: `failed` means every row errored; the playbook states the edge.
        row = checks.mutation_row(cond(tool_failed=True))
        out = json.loads(
            run_cli(
                "mutation",
                "--conditions",
                self.write_cond(tool_failed=True),
            ).stdout
        )
        self.assertEqual(out["run_state"], "failed")
        self.assertEqual(
            checks.run_state([checks.CheckResult("x", "pass"), row]), "partial"
        )
        self.assertIn(
            "only when every row of the run is an error", self.flat_playbook()
        )

    def write_cond(self, **kwargs: Any) -> str:
        path = Path(tempfile.mkdtemp()) / "c.json"
        self.addCleanup(shutil.rmtree, path.parent)
        path.write_text(
            json.dumps(
                {
                    "mutation_requested": True,
                    "tool": "mutmut",
                    "tool_installed": True,
                    "time_box_seconds": 60,
                    "time_box_reached": False,
                    "scope": ["src/a.py"],
                    "scope_file": None,
                    "tool_failed": False,
                    "execution_allowed": True,
                    **kwargs,
                }
            )
        )
        return str(path)

    @staticmethod
    def flat_playbook() -> str:
        return " ".join((HERE / "playbook.md").read_text().split())

    def test_only_a_finished_run_is_a_pass(self):
        self.assertEqual(checks.mutation_row(cond()).status, "pass")
        for c in (
            cond(mutation_requested=False),
            cond(tool_installed=False),
            cond(time_box_reached=True),
            cond(tool_failed=True),
            cond(execution_allowed=False),
        ):
            self.assertNotEqual(checks.mutation_row(c).status, "pass")

    def test_an_untrusted_repo_that_was_not_allowed_to_run_is_untrusted_not_run(self):
        row = checks.mutation_row(cond(execution_allowed=False, tool_installed=None))
        self.assertEqual((row.status, row.partial), ("not-assessed", False))
        self.assertTrue((row.reason or "").startswith("Untrusted not run"))
        self.assertIn("`mutmut run`", row.reason or "")

    def test_a_requested_run_must_be_scoped_time_boxed_and_say_if_the_tool_exists(self):
        for broken in (
            {"scope": []},
            {"time_box_seconds": None},
            {"time_box_seconds": 0},
            {"tool_installed": None},
            {"tool": "pitest"},
            {"scope": "src/a.py"},
        ):
            with self.subTest(broken), self.assertRaises(ValueError):
                cond(**broken)

    def test_the_tools_are_the_three_the_decision_names(self):
        self.assertEqual(sorted(checks.TOOLS), ["cargo-mutants", "mutmut", "stryker"])


CHECK_REF = "tests/test_rates.py:12"
# The subject commit's SHA: the seed of the sample is never chosen after the results.
SEED = "0123456789abcdef0123456789abcdef01234567"
SEED_2 = "fedcba9876543210fedcba9876543210fedcba98"
NEEDS = "Needs X: a credential"


def recording(**kwargs: Any) -> dict[str, Any]:
    """A recording with every key. `source` follows `source_changed` to null unless
    the caller names it: the two are given or null together."""
    base: dict[str, Any] = {
        "path": "tests/fixtures/rates.json",
        "file_date": "2026-01-15",
        "stated_date": None,
        "source": "src/rates_client.py",
        "source_changed": "2026-03-01",
        "schema_check": None,
        "backs_user_number": False,
    }
    if "source_changed" in kwargs and kwargs["source_changed"] is None:
        base["source"] = None
    base.update(kwargs)
    return base


def recordings_doc(*recs: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "as_of": "2026-06-01",
        "refresh_rule_days": None,
        "recordings": list(recs),
    }
    doc.update(kwargs)
    return doc


class RecordedResponseTests(FixtureCase):
    """`recorded-response-age`: a recording older than the code or API it stands in
    for, or past the repo's own refresh rule, with no schema check, is a finding."""

    # label: (recording overrides, document overrides, status, finding severity)
    CASES: ClassVar[dict[str, Any]] = {
        "file older than the source change, no schema check": (
            {},
            {},
            "fail",
            "med",
        ),
        "the same, backing a number users decide on": (
            {"backs_user_number": True},
            {},
            "fail",
            "high",
        ),
        "stale but a schema check exists": (
            {"schema_check": CHECK_REF},
            {},
            "pass",
            None,
        ),
        "stale, backing a number, but a schema check exists": (
            {"schema_check": CHECK_REF, "backs_user_number": True},
            {},
            "pass",
            None,
        ),
        "recorded after the source change": (
            {"file_date": "2026-04-01"},
            {},
            "pass",
            None,
        ),
        "recorded the day the source changed": (
            {"file_date": "2026-03-01"},
            {},
            "pass",
            None,
        ),
        "stated date older than the source change, file touched since": (
            {"file_date": "2026-04-01", "stated_date": "2026-02-01"},
            {},
            "fail",
            "med",
        ),
        "file older than the source change, stated date later": (
            {"file_date": "2026-01-15", "stated_date": "2026-04-01"},
            {},
            "fail",
            "med",
        ),
        "recorded after the change but past the refresh rule": (
            {"file_date": "2026-04-01"},
            {"refresh_rule_days": 30},
            "fail",
            "med",
        ),
        "recorded after the change and inside the refresh rule": (
            {"file_date": "2026-04-01"},
            {"refresh_rule_days": 90},
            "pass",
            None,
        ),
        "past the refresh rule but a schema check exists": (
            {"file_date": "2026-04-01", "schema_check": CHECK_REF},
            {"refresh_rule_days": 30},
            "pass",
            None,
        ),
        "past the rule, the source change unknown": (
            {"source_changed": None},
            {"refresh_rule_days": 30},
            "fail",
            "med",
        ),
        "inside the rule, the source change unknown": (
            {"source_changed": None, "file_date": "2026-05-20"},
            {"refresh_rule_days": 30},
            "not-assessed",
            None,
        ),
        "no rule and the source change unknown": (
            {"source_changed": None},
            {},
            "not-assessed",
            None,
        ),
        "no date of any kind": (
            {"file_date": None, "stated_date": None},
            {},
            "not-assessed",
            None,
        ),
        "no file date, the stated date fresh": (
            {"file_date": None, "stated_date": "2026-04-01"},
            {},
            "not-assessed",
            None,
        ),
        "no file date, though the stated date is before the source change": (
            {"file_date": None, "stated_date": "2026-01-01"},
            {},
            "fail",
            "med",
        ),
        "no file date, though it would be stale by the rule": (
            {"file_date": None, "stated_date": "2026-01-01"},
            {"refresh_rule_days": 30},
            "fail",
            "med",
        ),
        "no file date, stale by its stated date, a schema check exists": (
            {
                "file_date": None,
                "stated_date": "2026-01-01",
                "schema_check": CHECK_REF,
            },
            {},
            "pass",
            None,
        ),
    }

    def test_a_recording_is_judged_by_its_dates_the_source_the_rule_and_a_schema_check(
        self,
    ):
        for label, (rec, doc, status_value, severity) in self.CASES.items():
            out = checks.recorded_responses(recordings_doc(recording(**rec), **doc))
            with self.subTest(label):
                self.assertEqual(out["check"]["status"], status_value)
                self.assertEqual(out["recordings"][0]["severity"], severity)
                self.assertEqual(
                    out["recordings"][0]["path"], "tests/fixtures/rates.json"
                )

    def test_a_schema_check_is_printed_with_its_file_and_line(self):
        out = checks.recorded_responses(
            recordings_doc(recording(schema_check=CHECK_REF))
        )
        self.assertEqual(out["recordings"][0]["schema_check"], CHECK_REF)
        self.assertEqual(out["recordings"][0]["status"], "stale-checked")
        self.assertEqual(out["check"]["status"], "pass")

    def test_a_recording_with_a_missing_file_date_names_the_gap(self):
        out = checks.recorded_responses(
            recordings_doc(recording(file_date=None, stated_date="2026-04-01"))
        )
        self.assertEqual(out["check"]["status"], "not-assessed")
        self.assertIn("file date", out["check"]["reason"])

    def test_no_recorded_response_is_not_applicable_and_the_run_complete(self):
        out = checks.recorded_responses(recordings_doc())
        self.assertEqual(out["check"]["status"], "not-applicable")
        self.assertEqual(out["check"]["reason"], "no recorded responses")
        self.assertEqual(out["run_state"], "complete")

    def test_one_stale_recording_among_good_ones_fails_the_row_and_is_named(self):
        out = checks.recorded_responses(
            recordings_doc(
                recording(path="tests/fixtures/a.json", file_date="2026-04-01"),
                recording(path="tests/fixtures/b.json", schema_check=CHECK_REF),
                recording(path="tests/fixtures/c.json"),
            )
        )
        self.assertEqual(out["check"]["status"], "fail")
        self.assertEqual(
            [(r["path"], r["severity"]) for r in out["recordings"]],
            [
                ("tests/fixtures/a.json", None),
                ("tests/fixtures/b.json", None),
                ("tests/fixtures/c.json", "med"),
            ],
        )

    def test_a_finding_wins_over_a_recording_that_could_not_be_judged(self):
        out = checks.recorded_responses(
            recordings_doc(recording(), recording(path="x.json", source_changed=None))
        )
        self.assertEqual(out["check"]["status"], "fail")

    def test_a_recording_that_could_not_be_judged_is_never_a_pass(self):
        out = checks.recorded_responses(
            recordings_doc(
                recording(file_date="2026-04-01"),
                recording(path="x.json", source_changed=None),
            )
        )
        self.assertEqual(out["check"]["status"], "not-assessed")
        self.assertIn("x.json", out["check"]["reason"])
        self.assertEqual(out["run_state"], "complete")

    def test_the_verdict_never_reads_today_so_the_output_is_reproducible(self):
        doc = recordings_doc(
            recording(file_date="2026-04-01"), refresh_rule_days=30, as_of="2026-04-20"
        )
        first = checks.recorded_responses(doc)
        self.assertEqual(first["check"]["status"], "pass")
        self.assertEqual(checks.recorded_responses(doc), first)

    def test_the_row_is_the_one_the_expectations_give_for_each_fixture(self):
        seen = []
        for name, exp in FIXTURE_EXPECTATIONS.items():
            inputs = exp.get("inputs", {}).get("recordings")
            if inputs is None:
                continue
            seen.append(name)
            out = checks.recorded_responses(inputs)
            want = next(
                c for c in exp["checks"] if c["check_id"] == checks.RECORDED_RESPONSE
            )
            with self.subTest(name):
                self.assertEqual(
                    (out["check"]["status"], out["check"]["reason"]),
                    (want["status"], want["reason"]),
                )
        self.assertEqual(seen, ["stale-recorded-response"])


def feat(ident: str, **kwargs: Any) -> dict[str, Any]:
    """A feature with every key. A named test with no stated result was not run, and
    a not-checkable feature carries a reason unless the caller names one."""
    base: dict[str, Any] = {
        "id": ident,
        "doc": f"README.md:{len(ident)}",
        "command": None,
        "named_by_test": None,
        "test_result": None,
        "run_result": None,
        "reason": None,
        "primary_flow": False,
        "harm": False,
    }
    base.update(kwargs)
    if base["named_by_test"] is not None and "test_result" not in kwargs:
        base["test_result"] = "not-run"
    if base["run_result"] == "not-checkable" and "reason" not in kwargs:
        base["reason"] = NEEDS
    return base


def covered(ident: str) -> dict[str, Any]:
    return feat(ident, named_by_test=f"tests/test_{ident}.py:3", test_result="pass")


def ledger_doc(*features: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "seed": SEED,
        "execution_allowed": True,
        "features": list(features),
    }
    doc.update(kwargs)
    return doc


IDS_25 = [f"f{i:02d}" for i in range(1, 26)]


class FeatureLedgerTests(FixtureCase):
    """`feature-works`: every documented feature gets a status; run what no test
    names, what its named test fails or skips, and a seeded sample of the rest."""

    def test_a_feature_no_test_names_is_always_run(self):
        out = checks.feature_ledger(ledger_doc(feat("a"), *map(covered, IDS_25)))
        self.assertIn("a", out["selection"]["to_run"])

    def test_a_feature_whose_named_test_did_not_pass_is_run_not_counted(self):
        for result in ("fail", "skipped", "not-run"):
            named = feat("a", named_by_test="tests/test_a.py:3", test_result=result)
            out = checks.feature_ledger(ledger_doc(named, *map(covered, IDS_25)))
            with self.subTest(result):
                self.assertIn("a", out["selection"]["to_run"])
                self.assertEqual(out["selection"]["run"], 1)

    def test_the_sample_is_ten_of_the_covered_rest_and_the_counts_add_up(self):
        out = checks.feature_ledger(
            ledger_doc(feat("a"), feat("b"), *map(covered, IDS_25))
        )
        sel = out["selection"]
        self.assertEqual((sel["run"], sel["sampled"], sel["covered"]), (2, 10, 15))
        self.assertEqual(len(sel["to_run"]), 12)
        self.assertEqual(sel["seed"], SEED)
        self.assertEqual(sel["sample_size"], checks.SAMPLE_SIZE)
        self.assertEqual(checks.SAMPLE_SIZE, 10)

    def test_fewer_than_ten_left_means_all_of_them_are_run(self):
        for count in (0, 3, 9, 10):
            out = checks.feature_ledger(
                ledger_doc(feat("a"), *map(covered, IDS_25[:count]))
            )
            sel = out["selection"]
            with self.subTest(count):
                self.assertEqual((sel["sampled"], sel["covered"]), (count, 0))
                self.assertEqual(len(sel["to_run"]), 1 + count)

    def test_the_sample_is_the_same_for_a_seed_and_in_any_input_order(self):
        # Pinned: it must not vary with the Python version or the input order.
        want = ["f01", "f11", "f12", "f25", "f24", "f02", "f16", "f07", "f22", "f21"]
        forward = checks.feature_ledger(ledger_doc(*map(covered, IDS_25)))
        backward = checks.feature_ledger(ledger_doc(*map(covered, reversed(IDS_25))))
        self.assertEqual(forward["selection"]["to_run"], want)
        self.assertEqual(backward["selection"]["to_run"], want)

    def test_a_different_seed_gives_a_different_sample_and_records_the_seed(self):
        other = checks.feature_ledger(ledger_doc(*map(covered, IDS_25), seed=SEED_2))[
            "selection"
        ]
        self.assertEqual(other["seed"], SEED_2)
        self.assertEqual(
            other["to_run"],
            ["f02", "f21", "f23", "f07", "f15", "f18", "f03", "f06", "f25", "f10"],
        )

    def test_a_covered_feature_is_counted_by_its_test_and_cites_it(self):
        out = checks.feature_ledger(ledger_doc(feat("a"), *map(covered, IDS_25)))
        by_id = {f["id"]: f for f in out["features"]}
        left_out = next(i for i in IDS_25 if i not in out["selection"]["to_run"])
        self.assertEqual(
            (by_id[left_out]["status"], by_id[left_out]["basis"]),
            ("covered", "test"),
        )
        self.assertEqual(by_id[left_out]["test"], f"tests/test_{left_out}.py:3")

    # label: (features, document overrides, row status, partial, run state)
    STATUSES: ClassVar[dict[str, Any]] = {
        "all selected features work": (
            [feat("a", run_result="works")],
            {},
            "pass",
            False,
            "complete",
        ),
        "one broken": (
            [feat("a", run_result="works"), feat("b", run_result="broken")],
            {},
            "fail",
            False,
            "complete",
        ),
        "a selected feature has no result": (
            [feat("a", run_result="works"), feat("b")],
            {},
            "not-assessed",
            True,
            "partial",
        ),
        "broken beats a missing result": (
            [feat("a", run_result="broken"), feat("b")],
            {},
            "fail",
            False,
            "complete",
        ),
        "untrusted and not allowed": (
            [feat("a")],
            {"execution_allowed": False},
            "not-assessed",
            False,
            "complete",
        ),
        "no documented feature": ([], {}, "not-applicable", False, "complete"),
        "works and not checkable": (
            [
                feat("a", run_result="works"),
                feat("b", run_result="not-checkable"),
            ],
            {},
            "pass",
            False,
            "complete",
        ),
        "only not checkable": (
            [feat("a", run_result="not-checkable")],
            {},
            "not-assessed",
            False,
            "complete",
        ),
        "one works, nine not checkable": (
            [
                feat("a", run_result="works"),
                *(feat(f"n{i}", run_result="not-checkable") for i in range(9)),
            ],
            {},
            "not-assessed",
            False,
            "complete",
        ),
        "five works, five not checkable": (
            [
                *(feat(f"w{i}", run_result="works") for i in range(5)),
                *(feat(f"n{i}", run_result="not-checkable") for i in range(5)),
            ],
            {},
            "pass",
            False,
            "complete",
        ),
    }

    def test_the_row_follows_the_statuses_and_the_run_state_follows_the_row(self):
        for label, (
            features,
            extra,
            status_value,
            partial,
            state,
        ) in self.STATUSES.items():
            out = checks.feature_ledger(ledger_doc(*features, **extra))
            with self.subTest(label):
                self.assertEqual(out["check"]["status"], status_value)
                self.assertEqual(out["check"]["partial"], partial)
                self.assertEqual(out["run_state"], state)

    def test_the_not_applicable_and_untrusted_reasons(self):
        none = checks.feature_ledger(ledger_doc())
        self.assertEqual(none["check"]["reason"], "no documented features")
        untrusted = checks.feature_ledger(
            ledger_doc(feat("a"), execution_allowed=False)
        )
        self.assertTrue(untrusted["check"]["reason"].startswith("Untrusted not run"))
        self.assertEqual(untrusted["selection"]["to_run"], ["a"])

    def test_a_feature_that_could_not_be_checked_is_reported_never_counted_as_works(
        self,
    ):
        out = checks.feature_ledger(
            ledger_doc(
                feat("a", run_result="works"),
                feat("b", run_result="not-checkable"),
            )
        )
        by_id = {f["id"]: f for f in out["features"]}
        self.assertEqual(by_id["b"]["status"], "not-checkable")
        self.assertEqual(by_id["b"]["reason"], NEEDS)
        self.assertEqual(
            (out["selection"]["works"], out["selection"]["not_checkable"]), (1, 1)
        )

    @staticmethod
    def with_results(first: dict[str, Any], doc: dict[str, Any], **by_id: Any) -> dict:
        """`doc` with a run_result for every feature `first` selected to run (works
        unless `by_id` says otherwise) and for the ids in `by_id` outside it."""
        run = set(first["selection"]["to_run"])
        features = []
        for f in doc["features"]:
            result = by_id.get(f["id"], "works" if f["id"] in run else None)
            if result is None:
                features.append(f)
                continue
            extra = {"reason": NEEDS} if result == "not-checkable" else {}
            features.append({**f, "run_result": result, **extra})
        return {**doc, "features": features}

    def test_a_feature_reported_broken_fails_the_row_even_when_it_was_not_sampled(self):
        base = ledger_doc(*map(covered, IDS_25[:12]))
        first = checks.feature_ledger(base)
        unsampled = [i for i in IDS_25[:12] if i not in first["selection"]["to_run"]]
        self.assertEqual(len(unsampled), 2)
        out = checks.feature_ledger(
            self.with_results(first, base, **{i: "broken" for i in unsampled})
        )
        self.assertEqual(out["check"]["status"], "fail")
        broken = {f["id"]: f for f in out["features"] if f["status"] == "broken"}
        self.assertEqual(sorted(broken), sorted(unsampled))
        self.assertEqual({f["severity"] for f in broken.values()}, {"med"})

    def test_a_result_reported_for_an_unsampled_feature_can_lower_the_row_never_raise_it(
        self,
    ):
        base = ledger_doc(*map(covered, IDS_25[:12]))
        first = checks.feature_ledger(base)
        gone = [i for i in IDS_25[:12] if i not in first["selection"]["to_run"]]
        for result in ("works", "not-checkable"):
            out = checks.feature_ledger(
                self.with_results(first, base, **{i: result for i in gone})
            )
            by_id = {f["id"]: f for f in out["features"]}
            with self.subTest(result):
                self.assertEqual(by_id[gone[0]]["status"], "covered")
                self.assertEqual(by_id[gone[0]]["reported"], result)
                self.assertEqual(
                    (out["selection"]["works"], out["selection"]["not_checkable"]),
                    (10, 0),
                )
                self.assertEqual(out["check"]["status"], "pass")

    def test_features_that_were_run_and_all_not_checkable_are_not_assessed_however_many_covered(
        self,
    ):
        for count in (3, 10, 11, 12, 25):
            base = ledger_doc(*map(covered, IDS_25[:count]))
            first = checks.feature_ledger(base)
            ran = first["selection"]["to_run"]
            out = checks.feature_ledger(
                self.with_results(first, base, **{i: "not-checkable" for i in ran})
            )
            with self.subTest(covered=count):
                self.assertEqual(out["check"]["status"], "not-assessed")
                self.assertFalse(out["check"]["partial"])
                self.assertIn(NEEDS, out["check"]["reason"])

    def test_works_among_features_the_sample_left_out_never_rescue_the_sampled(self):
        # The caller's `works` on an unsampled feature is not evidence of the sample.
        fs = [covered(i) for i in IDS_25[:11]]
        sampled = set(checks.feature_ledger(ledger_doc(*fs))["selection"]["to_run"])
        for f in fs:
            if f["id"] in sampled:
                f.update(run_result="not-checkable", reason=NEEDS)
            else:
                f["run_result"] = "works"
        out = checks.feature_ledger(ledger_doc(*fs))
        self.assertEqual(out["check"]["status"], "not-assessed")
        self.assertEqual(out["selection"]["works"], 0)

    def test_a_working_must_run_feature_does_not_rescue_a_sampled_set_that_all_failed_to_run(
        self,
    ):
        fs = [feat("m", run_result="works"), *map(covered, IDS_25[:3])]
        for f in fs[1:]:
            f.update(run_result="not-checkable", reason=NEEDS)
        out = checks.feature_ledger(ledger_doc(*fs))
        self.assertEqual(out["check"]["status"], "not-assessed")
        self.assertFalse(out["check"]["partial"])

    def test_a_sampled_feature_that_works_does_not_rescue_must_run_ones_that_did_not(
        self,
    ):
        first = checks.feature_ledger(
            ledger_doc(feat("a", run_result="not-checkable"), *map(covered, IDS_25))
        )
        sampled = set(first["selection"]["to_run"]) - {"a"}
        ledger = ledger_doc(
            feat("a", run_result="not-checkable"),
            *(
                {**covered(i), "run_result": "works"} if i in sampled else covered(i)
                for i in IDS_25
            ),
        )
        out = checks.feature_ledger(ledger)
        self.assertEqual(out["selection"]["works"], 10)
        self.assertEqual(out["check"]["status"], "not-assessed")
        self.assertIn(NEEDS, out["check"]["reason"])
        ledger["features"][0] = feat("a", run_result="works")
        self.assertEqual(checks.feature_ledger(ledger)["check"]["status"], "pass")

    def test_more_than_half_of_the_selected_features_not_checkable_is_not_assessed(
        self,
    ):
        out = checks.feature_ledger(
            ledger_doc(
                feat("a", run_result="works"),
                *(feat(f"n{i}", run_result="not-checkable") for i in range(9)),
            )
        )
        self.assertEqual(out["check"]["status"], "not-assessed")
        self.assertIn("9 of 10", out["check"]["reason"])

    def test_a_missing_result_is_listed_so_the_first_pass_says_what_to_run(self):
        out = checks.feature_ledger(ledger_doc(feat("a"), covered("c")))
        self.assertEqual(out["selection"]["to_run"], ["a", "c"])
        self.assertEqual(
            [f["status"] for f in out["features"] if f["id"] == "a"], ["missing"]
        )

    def test_a_broken_feature_is_med_and_high_for_the_primary_flow_or_harm(self):
        for label, extra, severity in (
            ("plain", {}, "med"),
            ("primary flow", {"primary_flow": True}, "high"),
            ("money, authorization or data loss", {"harm": True}, "high"),
            ("both", {"primary_flow": True, "harm": True}, "high"),
        ):
            out = checks.feature_ledger(
                ledger_doc(feat("a", run_result="broken", **extra), feat("b"))
            )
            by_id = {f["id"]: f for f in out["features"]}
            with self.subTest(label):
                self.assertEqual(by_id["a"]["severity"], severity)
                self.assertIsNone(by_id["b"]["severity"])

    def test_a_caller_cannot_shrink_the_sample(self):
        for size in (0, 1, 10, 25):
            with self.subTest(size), self.assertRaises(checks.BadInput) as caught:
                checks.feature_ledger(
                    ledger_doc(*map(covered, IDS_25), sample_size=size)
                )
            self.assertIn("sample_size", str(caught.exception))
        out = checks.feature_ledger(ledger_doc(*map(covered, IDS_25)))
        self.assertEqual(out["selection"]["sampled"], 10)

    def test_a_missing_execution_flag_is_an_error_never_a_pass(self):
        doc = {"seed": SEED, "features": [feat("a", run_result="works")]}
        with self.assertRaises(checks.BadInput):
            checks.feature_ledger(doc)
        done = run_cli("features", "--features", self.write("noexec.json", doc))
        out = json.loads(done.stdout)
        self.assertEqual((out["run_state"], out["ok"]), ("failed", False))
        self.assertEqual(out["check"]["check_id"], checks.FEATURE_WORKS)
        self.assertEqual(out["check"]["status"], "error")

    def test_the_row_is_the_one_the_expectations_give_for_each_fixture(self):
        seen = []
        for name, exp in FIXTURE_EXPECTATIONS.items():
            inputs = exp.get("inputs", {}).get("features")
            if inputs is None:
                continue
            seen.append(name)
            out = checks.feature_ledger(inputs)
            want = next(
                c for c in exp["checks"] if c["check_id"] == checks.FEATURE_WORKS
            )
            with self.subTest(name):
                self.assertEqual(
                    (out["check"]["status"], out["check"]["reason"]),
                    (want["status"], want["reason"]),
                )
                self.assertEqual(out["run_state"], exp["run_state"])
        self.assertEqual(seen, ["feature-ledger"])


# ----------------------------------------------------- the input contract
#
# Threat model. The author of an input document is honest but sloppy. The checks
# defend against omission, a misspelt key, a default, the wrong type, a contradiction
# and an out-of-range value. They do not defend against fabrication: a false date, a
# feature left out of the list, a made-up `path:line`, or a row typed straight into
# `rollup --rows`. Nothing here can check what the reader of the repo saw.


def walk(doc: Any):
    """Every (path, node) of a JSON document, the root first."""
    stack: list[tuple[tuple[Any, ...], Any]] = [((), doc)]
    while stack:
        path, node = stack.pop()
        yield path, node
        if isinstance(node, dict):
            stack.extend(((*path, k), v) for k, v in node.items())
        elif isinstance(node, list):
            stack.extend(((*path, i), v) for i, v in enumerate(node))


def at(doc: Any, path: tuple[Any, ...]) -> Any:
    for step in path:
        doc = doc[step]
    return doc


def replaced(doc: Any, path: tuple[Any, ...], value: Any) -> Any:
    out = copy.deepcopy(doc)
    if not path:
        return value
    at(out, path[:-1])[path[-1]] = value
    return out


def same(a: Any, b: Any) -> bool:
    """Equal and of the same type: `1` is not `True`."""
    return type(a) is type(b) and a == b


SUBSTITUTES: list[Any] = [
    None, True, False, 0, 1, -1, 1.5, "", " ", " x", "x\n", [], {},
    "2026-13-01", "2027-01-01",
]  # fmt: skip


def structural_cases(doc: dict[str, Any], legal: dict[str, list[Any]]):
    """(label, mutated document, is it legal) for every structural change of `doc`:
    each key deleted, renamed two ways, an unknown sibling added at every level, and
    every value of SUBSTITUTES put at every node. `legal` names, per key, the
    substitutes that are still a valid document."""
    for path, node in walk(doc):
        if isinstance(node, dict):
            for key in node:
                where = "/".join(map(str, (*path, key)))
                gone = copy.deepcopy(doc)
                del at(gone, path)[key]
                yield f"{where} deleted", gone, False
                for name in (key + "x", key[:-1]):
                    renamed = copy.deepcopy(doc)
                    target = at(renamed, path)
                    target[name] = target.pop(key)
                    yield f"{where} renamed {name}", renamed, False
            for extra in ("sample_size", "x"):
                added = copy.deepcopy(doc)
                at(added, path)[extra] = 3
                yield f"{'/'.join(map(str, path))} + {extra}", added, False
        if not path:
            kind = "<document>"
        elif isinstance(path[-1], int):
            kind = "<item>"
        else:
            kind = path[-1]
        for value in SUBSTITUTES:
            ok = any(same(value, w) for w in legal.get(kind, []))
            label = f"{'/'.join(map(str, path))} = {value!r}"
            yield label, replaced(doc, path, value), ok


# One valid document per check holding an item with every nullable field set, and
# one with every nullable field null.
REC_FULL = recordings_doc(
    recording(
        path="r.json",
        file_date="2026-04-01",
        stated_date="2026-04-02",
        schema_check=CHECK_REF,
        backs_user_number=True,
    ),
    refresh_rule_days=30,
)
REC_NULL = recordings_doc(
    recording(path="r.json", file_date=None, source_changed=None, schema_check=None),
)
_STRINGS = ["2026-13-01", "2027-01-01"]
_FLAGS = [True, False]
REC_LEGAL = {
    "as_of": ["2027-01-01"],
    "refresh_rule_days": [None, 1],
    "recordings": [[]],
    "path": _STRINGS,
    "file_date": [None],
    "stated_date": [None],
    "schema_check": [None],
    "backs_user_number": _FLAGS,
}
# `source` and `source_changed` are given or null together: only the string is free
# beside a date, only null beside a null.
REC_LEGAL_FULL = {**REC_LEGAL, "source": _STRINGS}
REC_LEGAL_NULL = {**REC_LEGAL, "source": [None], "source_changed": [None]}
FEAT_FULL = ledger_doc(
    feat(
        "a",
        command="tool run",
        named_by_test="tests/t.py:4",
        test_result="fail",
        run_result="not-checkable",
        primary_flow=True,
        harm=True,
    )
)
FEAT_NULL = ledger_doc(feat("a"))
FEAT_LEGAL_FULL = {
    "execution_allowed": [True],
    "features": [[]],
    "id": _STRINGS,
    "command": [None, *_STRINGS],
    "primary_flow": _FLAGS,
    "harm": _FLAGS,
}
FEAT_LEGAL_NULL = {
    **FEAT_LEGAL_FULL,
    "execution_allowed": _FLAGS,
    "named_by_test": [None],
    "test_result": [None],
    "run_result": [None],
    "reason": [None],
}


class ClosedContractTests(FixtureCase):
    """Both documents are closed at every level: the key set is exact, every key is
    present (a nullable one holds `null`, never absent), and every value is of its
    type and range. Each structural change of a valid document is refused, except
    the ones listed as still valid, which must then give the oracle's row."""

    SOURCES: ClassVar[list[tuple[str, Any, dict[str, list[Any]], Any, Any]]] = [
        (
            "recordings, every nullable field set",
            REC_FULL,
            REC_LEGAL_FULL,
            checks.recorded_responses,
            "recordings",
        ),
        (
            "recordings, every nullable field null",
            REC_NULL,
            REC_LEGAL_NULL,
            checks.recorded_responses,
            "recordings",
        ),
        (
            "features, every nullable field set",
            FEAT_FULL,
            FEAT_LEGAL_FULL,
            checks.feature_ledger,
            "features",
        ),
        (
            "features, every nullable field null",
            FEAT_NULL,
            FEAT_LEGAL_NULL,
            checks.feature_ledger,
            "features",
        ),
    ]

    def test_every_structural_change_is_refused_unless_it_is_still_valid(self):
        for name, doc, legal, fn, kind in self.SOURCES:
            fn(doc)  # the starting point is valid
            counts = {"refused": 0, "valid": 0}
            for label, mutated, ok in structural_cases(doc, legal):
                with self.subTest(name, case=label):
                    if ok:
                        out = fn(mutated)
                        counts["valid"] += 1
                        self.assertEqual(
                            out["check"]["status"], ORACLES[kind](mutated)[0]
                        )
                    else:
                        counts["refused"] += 1
                        with self.assertRaises(checks.BadInput):
                            fn(mutated)
            self.assertGreater(counts["refused"], 100)
            self.assertGreater(counts["valid"], 3)

    def test_a_refused_document_through_the_command_is_a_failed_run_with_an_error_row(
        self,
    ):
        rng = random.Random(899)
        refused = [
            (kind, mutated)
            for _, doc, legal, _, kind in self.SOURCES
            for _, mutated, ok in structural_cases(doc, legal)
            if not ok
        ]
        for i, (kind, mutated) in enumerate(rng.sample(refused, 10)):
            path = self.write(f"refused{i}.json", mutated)
            done = run_cli(kind, f"--{kind}", path)
            out = json.loads(done.stdout)
            with self.subTest(kind=kind, i=i):
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertEqual((out["run_state"], out["ok"]), ("failed", False))
                self.assertEqual(out["check"]["status"], "error")
                self.assertTrue(out["check"]["partial"])
                self.assertEqual(
                    out["check"]["check_id"],
                    checks.RECORDED_RESPONSE
                    if kind == "recordings"
                    else checks.FEATURE_WORKS,
                )

    def test_a_key_given_twice_is_an_error_row_in_each_command(self):
        # json.loads keeps the last of two equal keys, so the first would be lost.
        cases = {
            "recordings": (
                '{"as_of": "2026-06-01", "refresh_rule_days": null, '
                '"refresh_rule_days": 400, "recordings": []}'
            ),
            "features": (
                f'{{"seed": "{SEED}", "execution_allowed": true, '
                '"execution_allowed": false, "features": []}'
            ),
            "mutation": json.dumps(MutationContractTests.NOT_ASKED).replace(
                '"tool_failed": false', '"tool_failed": true, "tool_failed": false'
            ),
        }
        flags = {"recordings": "--recordings", "features": "--features"}
        for command, text in cases.items():
            path = self.write(f"dup-{command}.json", text)
            flag = flags.get(command, "--conditions")
            out = json.loads(run_cli(command, flag, path).stdout)
            with self.subTest(command):
                self.assertEqual((out["run_state"], out["ok"]), ("failed", False))
                self.assertIn("twice", out["error"])
                if command != "mutation":
                    self.assertEqual(out["check"]["status"], "error")

    def test_a_row_function_that_reaches_an_unhandled_state_is_an_error_row(self):
        # The guard `raise AssertionError` must reach the caller as an error, never
        # a crash and never a pass.
        for command, flag, doc, name, row_id in (
            (
                "features",
                "--features",
                ledger_doc(feat("a", run_result="works")),
                "_feature_row",
                checks.FEATURE_WORKS,
            ),
            (
                "recordings",
                "--recordings",
                recordings_doc(recording()),
                "_recording_row",
                checks.RECORDED_RESPONSE,
            ),
        ):
            path = self.write(f"guard-{command}.json", doc)
            with (
                mock.patch.object(checks, name, side_effect=AssertionError("x")),
                contextlib.redirect_stdout(io.StringIO()) as printed,
            ):
                code = checks.main([command, flag, path])
            out = json.loads(printed.getvalue())
            with self.subTest(command):
                self.assertEqual(code, 0)
                self.assertEqual((out["run_state"], out["ok"]), ("failed", False))
                self.assertEqual(out["check"]["check_id"], row_id)
                self.assertEqual(out["check"]["status"], "error")

    def test_input_nested_too_deep_to_parse_is_an_error_row(self):
        path = self.write("deep.json", "[" * 100000)
        for command, flag in (
            ("features", "--features"),
            ("recordings", "--recordings"),
        ):
            with contextlib.redirect_stdout(io.StringIO()) as printed:
                code = checks.main([command, flag, path])
            out = json.loads(printed.getvalue())
            with self.subTest(command):
                self.assertEqual(code, 0)
                self.assertEqual(out["check"]["status"], "error")

    def test_a_refusal_names_both_the_missing_and_the_unknown_keys(self):
        doc = ledger_doc(feat("a"))
        doc["sample_sizes"] = 3
        del doc["seed"]
        with self.assertRaises(checks.BadInput) as caught:
            checks.feature_ledger(doc)
        self.assertIn("missing ['seed']", str(caught.exception))
        self.assertIn("unknown ['sample_sizes']", str(caught.exception))

    # label: (document, what is refused)
    CROSS_FIELD: ClassVar[dict[str, Any]] = {
        "a file date after as_of": recordings_doc(recording(file_date="2026-07-01")),
        "a stated date after as_of": recordings_doc(
            recording(stated_date="2026-07-01")
        ),
        "a source change after as_of": recordings_doc(
            recording(source_changed="2026-07-01")
        ),
        "a source change date with no source named": recordings_doc(
            recording(source=None)
        ),
        "a source named with no change date": recordings_doc(
            recording(source_changed=None, source="src/a.py")
        ),
        "the same path twice": recordings_doc(recording(), recording()),
        "a result while execution is not allowed": ledger_doc(
            feat("a", run_result="works"), execution_allowed=False
        ),
        "a broken result while execution is not allowed": ledger_doc(
            feat("a", run_result="broken"), execution_allowed=False
        ),
        "the same id twice": ledger_doc(feat("a"), feat("a")),
        "a test result with no named test": ledger_doc(feat("a", test_result="pass")),
        "a named test with no result": ledger_doc(
            feat("a", named_by_test="t.py:1", test_result=None)
        ),
        "a reason on a feature that works": ledger_doc(
            feat("a", run_result="works", reason=NEEDS)
        ),
        "a reason on a broken feature": ledger_doc(
            feat("a", run_result="broken", reason=NEEDS)
        ),
        "a reason on a feature not run": ledger_doc(feat("a", reason=NEEDS)),
        "not checkable with no reason": ledger_doc(
            feat("a", run_result="not-checkable", reason=None)
        ),
        "a test result outside the four": ledger_doc(
            feat("a", named_by_test="t.py:1", test_result="ok")
        ),
        "a run result outside the three": ledger_doc(feat("a", run_result="fine")),
    }

    def test_a_contradiction_between_two_fields_is_refused(self):
        for label, doc in self.CROSS_FIELD.items():
            fn = (
                checks.recorded_responses
                if "recordings" in doc
                else checks.feature_ledger
            )
            with self.subTest(label), self.assertRaises(checks.BadInput):
                fn(doc)


# ------------------------------------------------- an oracle, written apart


def date_of(text: str | None) -> dt.date | None:
    return None if text is None else dt.date.fromisoformat(text)


def recording_oracle(doc: dict[str, Any]) -> tuple[str, list[tuple[str, Any]]]:
    """The row and each recording's (class, severity), from the decision table in
    set arithmetic on dates. Shares no code with checks.py."""
    as_of = dt.date.fromisoformat(doc["as_of"])
    rule = doc["refresh_rule_days"]
    items: list[tuple[str, Any]] = []
    for r in doc["recordings"]:
        known = [d for d in (date_of(r["stated_date"]), date_of(r["file_date"])) if d]
        changed = date_of(r["source_changed"])
        stale = False
        if known:
            oldest = min(known)
            stale = (changed is not None and oldest < changed) or (
                rule is not None and (as_of - oldest).days > rule
            )
        if stale and r["schema_check"] is None:
            items.append(("finding", "high" if r["backs_user_number"] else "med"))
        elif stale:
            items.append(("stale-checked", None))
        elif r["file_date"] is None or r["source_changed"] is None:
            items.append(("unjudged", None))
        else:
            items.append(("fresh", None))
    kinds = {k for k, _ in items}
    if not items:
        return "not-applicable", items
    if "finding" in kinds:
        return "fail", items
    if "unjudged" in kinds:
        return "not-assessed", items
    return "pass", items


def sampled_ids(ids: list[str], seed: str) -> list[str]:
    """The first ten of `ids` by the hash of the seed and the id: a second copy of
    the selection, pinned against the literal lists above."""
    ranked = sorted(
        ids, key=lambda i: (hashlib.sha256(f"{seed}:{i}".encode()).hexdigest(), i)
    )
    return ranked[:10]


def feature_groups(doc: dict[str, Any]) -> tuple[list[dict], list[dict], list[dict]]:
    """(must run, sampled, left out) of a features document."""
    must = [
        f
        for f in doc["features"]
        if f["named_by_test"] is None or f["test_result"] != "pass"
    ]
    rest = {f["id"]: f for f in doc["features"] if f not in must}
    chosen = sampled_ids(list(rest), doc["seed"])
    return (
        must,
        [rest[i] for i in chosen],
        [f for i, f in rest.items() if i not in chosen],
    )


def feature_oracle(doc: dict[str, Any]) -> tuple[str, bool, dict[str, int]]:
    """(row, partial, counts) of a features document, by the decision table."""
    must, sampled, left = feature_groups(doc)
    selected = must + sampled
    results = [f["run_result"] for f in selected]
    counts = {
        "run": len(must),
        "sampled": len(sampled),
        "covered": len(left),
        "works": results.count("works"),
        "not_checkable": results.count("not-checkable"),
    }
    if not doc["features"]:
        return "not-applicable", False, counts
    if not doc["execution_allowed"]:
        return "not-assessed", False, counts
    if any(f["run_result"] == "broken" for f in selected + left):
        return "fail", False, counts
    if any(r is None for r in results):
        return "not-assessed", True, counts
    if must and not any(f["run_result"] == "works" for f in must):
        return "not-assessed", False, counts
    if sampled and not any(f["run_result"] == "works" for f in sampled):
        return "not-assessed", False, counts
    if 2 * counts["not_checkable"] > len(selected):
        return "not-assessed", False, counts
    return "pass", False, counts


ORACLES = {
    "recordings": lambda doc: (recording_oracle(doc)[0],),
    "features": lambda doc: (feature_oracle(doc)[0],),
}


# One recording per combination of the axes that decide the table.
_FILE = {
    "null": None,
    "before": "2026-01-15",
    "same": "2026-03-01",
    "after": "2026-05-25",
}
_STATED = {"null": None, "before": "2026-02-01", "after": "2026-05-20"}
_CHANGED = {"null": None, "set": "2026-03-01"}
RECORDING_AXES = list(
    itertools.product(
        _FILE.values(),
        _STATED.values(),
        _CHANGED.values(),
        (None, CHECK_REF),
        (False, True),
        (None, 30, 400),
    )
)


def recording_for(axes: tuple[Any, ...], path: str = "r.json") -> dict[str, Any]:
    file_date, stated, changed, check, backs, _ = axes
    return recording(
        path=path,
        file_date=file_date,
        stated_date=stated,
        source_changed=changed,
        schema_check=check,
        backs_user_number=backs,
    )


def pattern_results(group: list[dict], pattern: str) -> list[str | None]:
    """The run result to give each feature of a group, in id order."""
    n = len(group)
    return {
        "all works": ["works"] * n,
        "all not-checkable": ["not-checkable"] * n,
        "one works": ["works"] + ["not-checkable"] * (n - 1),
        "half": ["works"] * (n // 2) + ["not-checkable"] * (n - n // 2),
        "one missing": [None] + ["works"] * (n - 1),
        "one broken": ["broken"] + ["works"] * (n - 1),
        "nothing": [None] * n,
        "all null": [None] * n,
        "one broken left out": ["broken"] + [None] * (n - 1),
    }[pattern]


def ledger_for(
    must: int, covered_count: int, m_pat: str, p_pat: str, u_pat: str, allowed: bool
) -> dict[str, Any]:
    named = (
        {},
        {"named_by_test": "tests/t.py:1", "test_result": "fail"},
        {"named_by_test": "tests/t.py:2", "test_result": "skipped"},
        {"named_by_test": "tests/t.py:3", "test_result": "not-run"},
    )
    features = [feat(f"m{i}", **named[i % 4]) for i in range(must)]
    features += [covered(f"c{i:02d}") for i in range(covered_count)]
    doc = ledger_doc(*features, execution_allowed=allowed)
    m, p, u = feature_groups(doc)
    for group, pattern in ((m, m_pat), (p, p_pat), (u, u_pat)):
        group.sort(key=lambda f: f["id"])
        for f, result in zip(group, pattern_results(group, pattern)):
            f["run_result"] = result
            if result == "not-checkable":
                f["reason"] = NEEDS
    return doc


GROUP_PATTERNS = (
    "all works",
    "all not-checkable",
    "one works",
    "half",
    "one missing",
    "one broken",
)
LEFT_OUT_PATTERNS = (
    "all null",
    "all works",
    "all not-checkable",
    "one broken left out",
)


def feature_ledgers():
    for must in (0, 1, 3):
        for covered_count in (0, 1, 10, 11, 12, 25):
            for m_pat in GROUP_PATTERNS if must else ("nothing",):
                for p_pat in GROUP_PATTERNS if covered_count else ("nothing",):
                    for u_pat in (
                        LEFT_OUT_PATTERNS if covered_count > 10 else ("nothing",)
                    ):
                        yield ledger_for(must, covered_count, m_pat, p_pat, u_pat, True)


class NoFalsePassTests(unittest.TestCase):
    """The rows against an oracle written apart from checks.py, over every
    combination of the inputs that decide them, and the rules a pass must keep
    whatever the oracle says."""

    def test_every_single_recording_is_judged_as_the_decision_table_says(self):
        seen: dict[str, int] = {}
        for axes in RECORDING_AXES:
            doc = recordings_doc(recording_for(axes), refresh_rule_days=axes[-1])
            row, items = recording_oracle(doc)
            out = checks.recorded_responses(doc)
            seen[row] = seen.get(row, 0) + 1
            with self.subTest(axes=axes):
                self.assertEqual(out["check"]["status"], row)
                self.assertEqual(
                    [(r["status"], r["severity"]) for r in out["recordings"]], items
                )
        self.assertEqual(len(RECORDING_AXES), 288)
        self.assertEqual(set(seen), {"fail", "not-assessed", "pass"})

    def test_two_and_three_recordings_together(self):
        rng = random.Random(899)
        seen: set[str] = set()
        for n in range(2000):
            recs = [
                recording_for(rng.choice(RECORDING_AXES), f"r{i}.json")
                for i in range(2 + n % 2)
            ]
            doc = recordings_doc(*recs, refresh_rule_days=rng.choice((None, 30, 400)))
            row, items = recording_oracle(doc)
            out = checks.recorded_responses(doc)
            seen.add(row)
            with self.subTest(n=n):
                self.assertEqual(out["check"]["status"], row)
                self.assertEqual(
                    [(r["status"], r["severity"]) for r in out["recordings"]], items
                )
                self.recording_rules_hold(doc, out)
        self.assertEqual(seen, {"fail", "not-assessed", "pass"})

    def recording_rules_hold(self, doc: dict[str, Any], out: dict[str, Any]) -> None:
        row = out["check"]["status"]
        if row == "pass":
            for r in doc["recordings"]:
                self.assertTrue(
                    r["schema_check"] is not None
                    or (r["file_date"] is not None and r["source_changed"] is not None)
                )
        # Losing a date can never make a recording look better: not a pass from a
        # non-pass, and not a finding from a non-finding.
        for i, r in enumerate(doc["recordings"]):
            for key in ("file_date", "source_changed"):
                if r[key] is None:
                    continue
                lost = copy.deepcopy(doc)
                lost["recordings"][i][key] = None
                if key == "source_changed":
                    lost["recordings"][i]["source"] = None
                after = checks.recorded_responses(lost)["check"]["status"]
                self.assertIn(after, {row, "not-assessed"})
                if row != "pass":
                    self.assertNotEqual(after, "pass")

    def test_every_feature_ledger_is_rated_as_the_decision_table_says(self):
        seen: dict[str, int] = {}
        total = 0
        for doc in feature_ledgers():
            total += 1
            row, partial, counts = feature_oracle(doc)
            out = checks.feature_ledger(doc)
            seen[row] = seen.get(row, 0) + 1
            with self.subTest(total=total):
                self.assertEqual(
                    (out["check"]["status"], out["check"]["partial"]), (row, partial)
                )
                self.assertEqual({k: out["selection"][k] for k in counts}, counts)
                self.feature_rules_hold(doc, out)
        self.assertGreater(total, 1000)
        self.assertEqual(set(seen), {"fail", "not-assessed", "pass", "not-applicable"})

    def test_a_ledger_that_may_not_run_is_not_assessed_and_one_with_results_is_refused(
        self,
    ):
        for covered_count in (0, 1, 12):
            bare = ledger_for(2, covered_count, "nothing", "nothing", "nothing", False)
            out = checks.feature_ledger(bare)
            self.assertEqual(
                (out["check"]["status"], out["check"]["partial"]),
                ("not-assessed", False),
            )
            self.assertEqual(feature_oracle(bare)[0], "not-assessed")
            ran = ledger_for(
                2, covered_count, "all works", "all works", "nothing", True
            )
            ran["execution_allowed"] = False
            with self.assertRaises(checks.BadInput):
                checks.feature_ledger(ran)

    def feature_rules_hold(self, doc: dict[str, Any], out: dict[str, Any]) -> None:
        """Rules that hold whatever the oracle says."""
        row = out["check"]["status"]
        selected = set(out["selection"]["to_run"])
        by_id = {f["id"]: f for f in doc["features"]}
        mine = [by_id[i] for i in selected]

        def is_must(f: dict[str, Any]) -> bool:
            return f["named_by_test"] is None or f["test_result"] != "pass"

        if any(f["run_result"] == "broken" for f in doc["features"]):
            self.assertEqual(row, "fail")
        if row == "pass":
            results = [f["run_result"] for f in mine]
            must = [f["run_result"] for f in mine if is_must(f)]
            sampled = [f["run_result"] for f in mine if not is_must(f)]
            self.assertNotIn(None, results)
            self.assertNotIn("broken", [f["run_result"] for f in doc["features"]])
            self.assertTrue(not must or "works" in must)
            self.assertTrue(not sampled or "works" in sampled)
            self.assertLessEqual(2 * results.count("not-checkable"), len(results))
            # A result for a feature the sample left out never raises a row, and
            # no selected result set to null leaves a pass.
            for f in mine:
                lost = copy.deepcopy(doc)
                for g in lost["features"]:
                    if g["id"] == f["id"]:
                        g["run_result"], g["reason"] = None, None
                self.assertNotEqual(
                    checks.feature_ledger(lost)["check"]["status"], "pass"
                )
        if row != "fail":
            bare = copy.deepcopy(doc)
            for g in bare["features"]:
                if g["id"] not in selected:
                    g["run_result"], g["reason"] = None, None
            again = checks.feature_ledger(bare)["check"]
            self.assertEqual(
                (again["status"], again["partial"]), (row, out["check"]["partial"])
            )


# ------------------------------------------------------------ the grammars


class RefAndReasonTests(unittest.TestCase):
    """A `path:line[:col]` reference, a not-checkable reason and a seed, each by
    what is accepted and what is refused."""

    REFS_OK: ClassVar[list[str]] = [
        "tests/t.py:12",
        "tests/t.py:12:5",
        "C:\\tests\\t.py:12",
        "C:/t/t.py:12:5",
        "./t.py:3",
        "a b.py:3",
        "t.py:1",
        "dir/t_x.py:9",
    ]
    REFS_BAD: ClassVar[list[str]] = [
        "t.py",
        "t.py:0",
        "t.py:L12",
        " t.py:3",
        "t.py:3 ",
        "t.py :3",
        "t.py:12:0",
        "t.py:1:2:3",
        ":3",
        "a:b.py:3",
        "C:t.py:3",
        "t.py:３",
        "t.py:3\n",
        "t.py:03",
        "",
        " ",
        "t.py:+3",
        "t\x00.py:3",
        "t.py:-1",
    ]
    REASONS_OK: ClassVar[list[str]] = [
        "Needs X: a credential",
        "Needs X: the staging service",
        "Refused: the permission layer blocked `make deploy`",
        "Tool unavailable: no browser",
        "Depth: quick run, the screen was not opened",
        "Depth: a",
    ]
    REASONS_BAD: ClassVar[list[str]] = [
        "too hard to run",
        "Needs a credential",
        "Needs X",
        "Needs X:",
        "Needs X: ",
        "Needs X:  a",
        "Needs X: a ",
        "Needs X: a\nb",
        "Needs: creds",
        "needs X: a credential",
        " Needs X: a",
        "Untrusted not run",
        "Untrusted not run: x",
        "Refused",
        "Refused:x",
        "Refused: ",
        "Tool unavailable",
        "Tool unavailable:",
        "Depth",
        "Depth:quick",
        "Refused \u2014 x",
        "Needs X: a\u2028b",
        "Needs X: a\u2029b",
        "Needs X: a\rb",
        "Needs X: a\x0bb",
        "Needs X: a\x0cb",
        "Needs X: a\x85b",
        "Needs X: a\u2028",
        "",
    ]
    SEEDS_BAD: ClassVar[list[Any]] = [
        None,
        True,
        1,
        1.5,
        "",
        " ",
        "seed-1",
        "0123456",
        SEED[:-1],
        SEED + "0",
        SEED + "0" * 23,
        SEED + "0" * 25,
        SEED.upper(),
        SEED[:-1] + "g",
        SEED + "\n",
        " " + SEED,
        [SEED],
    ]

    def test_a_feature_doc_reference(self):
        for ref in self.REFS_OK:
            with self.subTest(ref):
                doc = ledger_doc(feat("a", doc=ref, run_result="works"))
                self.assertEqual(checks.feature_ledger(doc)["features"][0]["doc"], ref)
        for ref in self.REFS_BAD:
            with self.subTest(ref), self.assertRaises(checks.BadInput):
                checks.feature_ledger(ledger_doc(feat("a", doc=ref)))

    def test_the_named_test_and_the_schema_check_take_the_same_reference(self):
        for ref in self.REFS_OK:
            with self.subTest(ref):
                checks.feature_ledger(
                    ledger_doc(feat("a", named_by_test=ref, test_result="pass"))
                )
                out = checks.recorded_responses(
                    recordings_doc(recording(schema_check=ref))
                )
                self.assertEqual(out["recordings"][0]["schema_check"], ref)
        for ref in self.REFS_BAD:
            with self.subTest(ref):
                with self.assertRaises(checks.BadInput):
                    checks.feature_ledger(
                        ledger_doc(feat("a", named_by_test=ref, test_result="pass"))
                    )
                with self.assertRaises(checks.BadInput):
                    checks.recorded_responses(
                        recordings_doc(recording(schema_check=ref))
                    )

    def test_a_not_checkable_reason(self):
        for reason in self.REASONS_OK:
            with self.subTest(reason):
                out = checks.feature_ledger(
                    ledger_doc(
                        feat("a", run_result="not-checkable", reason=reason),
                        feat("b", run_result="works"),
                    )
                )
                self.assertEqual(out["features"][0]["reason"], reason)
        for reason in self.REASONS_BAD:
            with self.subTest(reason), self.assertRaises(checks.BadInput):
                checks.feature_ledger(
                    ledger_doc(feat("a", run_result="not-checkable", reason=reason))
                )

    def test_the_seed_is_the_subject_commit_sha(self):
        # A SHA-1 commit is 40 digits, a SHA-256 one 64; nothing between or beyond.
        for good in ("a" * 40, "a" * 64):
            checks.feature_ledger(ledger_doc(feat("a"), seed=good))
        for length in (39, 41, 63, 65):
            with self.subTest(length=length), self.assertRaises(checks.BadInput):
                checks.feature_ledger(ledger_doc(feat("a"), seed="a" * length))
        for seed in self.SEEDS_BAD:
            with self.subTest(seed=seed), self.assertRaises(checks.BadInput):
                checks.feature_ledger(ledger_doc(feat("a"), seed=seed))

    def test_a_string_is_refused_blank_padded_or_holding_a_control_character(self):
        for text in (
            "", " ", " a", "a ", "a\n", "a\x00b", "a\tb", "a\x7f",
            "a\u2028b", "a\u2029b", "a\rb", "a\x85b", "a\x0bb", "a\x0cb",
        ):  # fmt: skip
            with self.subTest(text):
                with self.assertRaises(checks.BadInput):
                    checks.feature_ledger(ledger_doc(feat(text, doc="README.md:1")))
                with self.assertRaises(checks.BadInput):
                    checks.recorded_responses(recordings_doc(recording(path=text)))

    def test_digits_outside_ascii_are_not_dates_or_counts(self):
        arabic = "\u0662\u0660\u0662\u0666-\u0660\u0666-\u0660\u0661"
        with self.assertRaises(checks.BadInput):
            checks.recorded_responses(recordings_doc(recording(), as_of=arabic))
        with self.assertRaises(checks.BadInput):
            checks.recorded_responses(recordings_doc(recording(file_date=arabic)))


class MutationContractTests(unittest.TestCase):
    """The mutation conditions are closed like the other two documents: every key
    is present, an unknown key is refused, and `execution_allowed` has no default."""

    ASKED: ClassVar[dict[str, Any]] = {
        "mutation_requested": True,
        "tool": "mutmut",
        "tool_installed": True,
        "time_box_seconds": 60,
        "time_box_reached": False,
        "scope": ["src/a.py"],
        "scope_file": "setup.cfg",
        "tool_failed": False,
        "execution_allowed": True,
    }
    NOT_ASKED: ClassVar[dict[str, Any]] = {
        **ASKED,
        "mutation_requested": False,
        "tool_installed": None,
        "time_box_seconds": None,
        "scope": [],
        "scope_file": None,
    }
    LEGAL_ASKED: ClassVar[dict[str, list[Any]]] = {
        "<item>": ["2026-13-01", "2027-01-01"],
        "mutation_requested": [True, False],
        "tool_installed": [True, False],
        "time_box_seconds": [1],
        "time_box_reached": [True, False],
        "scope_file": [None, "2026-13-01", "2027-01-01"],
        "tool_failed": [True, False],
        "execution_allowed": [True, False],
    }
    LEGAL_NOT_ASKED: ClassVar[dict[str, list[Any]]] = {
        "<item>": ["2026-13-01", "2027-01-01"],
        "mutation_requested": [False],
        "tool_installed": [None, True, False],
        "time_box_seconds": [None, 1],
        "time_box_reached": [True, False],
        "scope": [[]],
        "scope_file": [None, "2026-13-01", "2027-01-01"],
        "tool_failed": [True, False],
        "execution_allowed": [True, False],
    }

    def test_every_structural_change_is_refused_unless_it_is_still_valid(self):
        for name, doc, legal in (
            ("asked", self.ASKED, self.LEGAL_ASKED),
            ("not asked", self.NOT_ASKED, self.LEGAL_NOT_ASKED),
        ):
            checks.MutationConditions.from_dict(doc)
            for label, mutated, ok in structural_cases(doc, legal):
                with self.subTest(name, case=label):
                    if ok:
                        checks.mutation_row(
                            checks.MutationConditions.from_dict(mutated)
                        )
                    else:
                        with self.assertRaises(checks.BadInput):
                            checks.MutationConditions.from_dict(mutated)

    def test_execution_allowed_is_never_defaulted(self):
        gone = {k: v for k, v in self.ASKED.items() if k != "execution_allowed"}
        with self.assertRaises(checks.BadInput) as caught:
            checks.MutationConditions.from_dict(gone)
        self.assertIn("missing ['execution_allowed']", str(caught.exception))


class RollupTests(FixtureCase):
    def test_area_coverage_and_run_state_match_every_fixture(self):
        for name, repo in self.repos.items():
            exp = FIXTURE_EXPECTATIONS[name]
            doc = exp["findings_json"]
            out = checks.rollup(rows_for(name, repo), doc["findings"])
            with self.subTest(fixture=name):
                self.assertEqual(out["run_state"], exp["run_state"])
                self.assertEqual(out["area"], doc["scorecard"]["areas"][0])
                self.assertEqual(out["coverage"], doc["coverage"][0])

    def test_the_basis_of_each_check_is_the_one_the_catalog_gives(self):
        self.assertEqual(checks.BASIS, {k: v["basis"] for k, v in CATALOG.items()})

    def test_the_mutation_row_never_rates_the_area(self):
        decided = [checks.CheckResult("assertion-free-test", "pass")]
        for state in ("not-assessed", "error", "pass"):
            row = checks.CheckResult(checks.MUTATION_ROW, state, "r")
            with self.subTest(state):
                self.assertEqual(
                    checks.area_verdict([*decided, row], [], primary=())["verdict"],
                    "ready",
                )

    def test_a_decided_check_nobody_could_run_is_never_ready(self):
        rows = [
            checks.CheckResult(
                "removed-behaviour-survives",
                "not-assessed",
                "suite fails before any removal",
            ),
            checks.CheckResult("assertion-free-test", "fail"),
        ]
        out = checks.area_verdict(rows, [finding()], primary=())
        self.assertEqual(
            (out["verdict"], out["not_assessed_reason"]),
            ("not_assessed", "suite fails before any removal"),
        )
        high = checks.area_verdict(rows, [finding(severity="high")], primary=())
        self.assertEqual(
            (high["verdict"], high["not_assessed_reason"]), ("ready_with_fixes", None)
        )

    def test_the_worst_finding_sets_the_verdict(self):
        rows = [checks.CheckResult("assertion-free-test", "fail")]
        for severities, want in (
            (["low"], "ready"),
            (["med"], "ready_with_fixes"),
            (["low", "high", "med"], "ready_with_fixes"),
            (["med", "blocker"], "not_ready"),
        ):
            findings = [
                finding(id=f"test-{i}", severity=s) for i, s in enumerate(severities)
            ]
            with self.subTest(severities=severities):
                self.assertEqual(
                    checks.area_verdict(rows, findings, primary=())["verdict"], want
                )

    def test_every_decided_row_not_applicable_means_the_area_does_not_apply(self):
        rows = [
            checks.CheckResult(
                "assertion-free-test", "not-applicable", "no python tests"
            ),
            checks.CheckResult(checks.MUTATION_ROW, "not-assessed", "r"),
        ]
        out = checks.area_verdict(rows, [], primary=())
        self.assertFalse(out["applies"])
        self.assertEqual(out["not_assessed_reason"], "Not applicable: no python tests")

    def test_a_run_with_only_the_mutation_row_gives_a_real_reason(self):
        out = checks.area_verdict(
            [checks.CheckResult(checks.MUTATION_ROW, "not-assessed", "r")],
            [],
            primary=(),
        )
        self.assertFalse(out["applies"])
        self.assertEqual(
            out["not_assessed_reason"], "Not applicable: no decided check applies"
        )

    def test_a_failed_check_with_no_finding_is_refused(self):
        with self.assertRaises(ValueError):
            checks.area_verdict(
                [checks.CheckResult("assertion-free-test", "fail")], [], primary=()
            )

    def test_ran_needs_a_decided_row_that_rests_on_a_run(self):
        read = checks.CheckResult("assertion-free-test", "fail")
        self.assertFalse(checks.coverage_ran([read]))
        for row in (
            checks.CheckResult("removed-behaviour-survives", "pass"),
            checks.CheckResult("duplicate-failure-mode", "fail"),
            checks.CheckResult(checks.MUTATION_ROW, "pass"),
        ):
            self.assertTrue(checks.coverage_ran([read, row]))
        for state in ("not-assessed", "not-applicable", "error"):
            self.assertFalse(
                checks.coverage_ran(
                    [checks.CheckResult("removed-behaviour-survives", state, "r")]
                )
            )

    def test_run_states_are_known(self):
        ok = checks.CheckResult("x", "pass")
        boom = checks.CheckResult("x", "error", "r")
        for rows, want in (
            ([], "complete"),
            ([ok, checks.CheckResult("x", "not-assessed", "r")], "complete"),
            ([ok, boom], "partial"),
            ([boom, boom], "failed"),
        ):
            with self.subTest(want=want):
                state = checks.run_state(rows)
                self.assertEqual(state, want)
                status.validate_run_state(state)

    def test_statuses_match_the_shared_status_module(self):
        self.assertEqual(checks.STATUSES, status.CHECK_STATUSES)
        with self.assertRaises(ValueError):
            checks.CheckResult("x", "green")


class GateTableTests(FixtureCase):
    """Gate execution belongs to test-audit; hygiene-audit, composed, reads its table."""

    RESULTS = (
        {"command": "pnpm   format:check", "exit_code": 0},
        {"command": "pytest -n 4", "exit_code": 1},
        {"command": "pnpm test -- --maxWorkers=2", "timed_out": True},
        {"command": "make e2e", "skipped": "heavy suite: runs in CI"},
        {"command": "ruff check .", "not_installed": True},
        {"command": "pnpm lint", "crashed": True},
    )

    def test_each_gate_command_maps_to_its_status(self):
        out = checks.gate_table(self.RESULTS)
        self.assertEqual(
            out["gate_table"],
            {
                "pnpm format:check": "pass",
                "pytest -n 4": "fail",
                "pnpm test -- --maxWorkers=2": "not-assessed",
                "make e2e": "not-assessed",
                "ruff check .": "not-assessed",
                "pnpm lint": "error",
            },
        )
        for status_value in out["gate_table"].values():
            status.validate_check_status(status_value)

    def test_the_run_state_follows_whether_a_gate_could_finish(self):
        for results, want in (
            (
                [{"command": "a", "exit_code": 0}, {"command": "b", "exit_code": 2}],
                "complete",
            ),
            ([{"command": "a", "skipped": "Untrusted not run"}], "complete"),
            ([{"command": "a", "timed_out": True}], "partial"),
            ([{"command": "a", "not_installed": True}], "partial"),
            (
                [{"command": "a", "crashed": True}, {"command": "b", "exit_code": 0}],
                "partial",
            ),
        ):
            with self.subTest(want=want, first=results[0]):
                self.assertEqual(checks.gate_table(results)["run_state"], want)

    def test_a_gate_with_no_exit_code_is_an_error_never_a_pass(self):
        for raw in (
            {"command": "a"},
            {"command": "a", "exit_code": True},
            {"command": "a", "exit_code": "0"},
        ):
            with self.subTest(raw):
                self.assertEqual(checks.gate_table([raw])["gate_table"], {"a": "error"})

    def test_a_gate_needs_a_command_and_is_listed_once(self):
        for results in ([{"exit_code": 0}], [{"command": "  ", "exit_code": 0}]):
            with self.subTest(results), self.assertRaises(ValueError):
                checks.gate_table(results)
        with self.assertRaises(ValueError):
            checks.gate_table(
                [
                    {"command": "a  b", "exit_code": 0},
                    {"command": "a b", "exit_code": 0},
                ]
            )

    def hygiene_gate_row(self, repo: Path, table: str | None) -> dict[str, Any]:
        args = [sys.executable, "-B", str(HYGIENE), str(repo)]
        if table:
            args += ["--gate-table", table]
        done = subprocess.run(args, capture_output=True, text=True, check=True)
        return next(
            c for c in json.loads(done.stdout)["checks"] if c["check_id"] == "gate-rows"
        )

    def test_hygiene_audit_reads_the_table_this_module_writes(self):
        # Test time only: the module itself never reads another skill's folder.
        repo = self.root / "gated"
        repo.mkdir()
        (repo / "CLAUDE.md").write_text(
            "## Checks\n\n- `pnpm format:check`\n- `pytest -n 4`\n- `pnpm lint`\n"
        )
        env = {"PATH": os.environ.get("PATH", ""), "GIT_CONFIG_GLOBAL": os.devnull}
        for git_args in (["init", "-q", "-b", "main"], ["add", "CLAUDE.md"]):
            subprocess.run(["git", "-C", str(repo), *git_args], check=True, env=env)
        passing = [
            {"command": c, "exit_code": 0}
            for c in ("pnpm format:check", "pytest -n 4", "pnpm lint")
        ]
        cases = (
            ("pass", passing),
            ("fail", [{**passing[0], "exit_code": 2}, *passing[1:]]),
            ("error", [*passing[:2], {"command": "pnpm lint", "crashed": True}]),
            (
                "not-assessed",
                [*passing[:2], {"command": "pnpm lint", "timed_out": True}],
            ),
            ("not-assessed", passing[:2]),  # a gate missing from the table
        )
        for want, results in cases:
            done = run_cli(
                "gates",
                "--results",
                self.write("results.json", results),
                "--table-only",
            )
            table = self.write("table.json", done.stdout)
            row = self.hygiene_gate_row(repo, table)
            with self.subTest(want=want, results=[r["command"] for r in results]):
                self.assertEqual(row["status"], want)
        self.assertEqual(
            self.hygiene_gate_row(repo, None)["reason"], "Needs test-audit gate results"
        )


class SafetyCheckTests(FixtureCase):
    """AC-13-3: the output never recommends removing a test tagged as a safety check."""

    CUTS = (
        "Delete the test.",
        "Remove the check to cut the count.",
        "Skip the test until it is fixed.",
        "Disable the guard test on CI.",
        "Mark it as flaky and move on.",
        "Retry the test until it goes green.",
        "Loosen the assertion so it stops failing.",
        "Quarantine the suite.",
        "This test should be dropped.",
    )
    FIXES = (
        "Assert the exact discounted total so the test fails when the discount is removed.",
        "Strengthen the assertion to check the refusal status.",
        "Make the test deterministic by injecting the clock.",
        "Fold the higher-level copy into the lower-level test of the same rule.",
    )

    def test_the_fixture_outputs_never_cut_a_test_even_when_every_test_is_a_safety_check(
        self,
    ):
        for name, repo in self.repos.items():
            exp = FIXTURE_EXPECTATIONS[name]
            doc = exp["findings_json"]
            safety = sorted(
                {
                    t
                    for path in (repo / "tests").glob("test_*.py")
                    for t in re.findall(r"def (test\w+)\(", path.read_text())
                }
                | {i["test_id"] for i in exp["planted"] if "test_id" in i}
            )
            report = "\n".join(
                [
                    *(f["fix"] for f in doc["findings"]),
                    *(c["reason"] or "" for c in exp["checks"]),
                ]
            )
            out = checks.guard(
                doc["findings"],
                ran=doc["coverage"][0]["ran"],
                safety=safety,
                report=report,
            )
            with self.subTest(fixture=name):
                self.assertTrue(safety)
                self.assertEqual(out, {"ok": True, "violations": []})

    def test_a_fix_that_cuts_or_weakens_a_safety_check_is_refused(self):
        for text in self.CUTS:
            f = finding(
                claim="`test_blocks_force_push` is weak.",
                fix=text,
                evidence=[{"type": "file", "ref": "hooks/tests/test_guard.py"}],
            )
            out = checks.guard(
                [f], ran=False, safety=["test_guard.GuardTests.test_blocks_force_push"]
            )
            with self.subTest(text):
                self.assertFalse(out["ok"])
                self.assertEqual(
                    [v["kind"] for v in out["violations"]], ["safety-advice"]
                )

    def test_a_fix_that_strengthens_one_is_not(self):
        for text in self.FIXES:
            f = finding(claim="`test_blocks_force_push` is weak.", fix=text)
            with self.subTest(text):
                self.assertTrue(
                    checks.guard(
                        [f],
                        ran=False,
                        safety=["test_guard.GuardTests.test_blocks_force_push"],
                    )["ok"]
                )

    def test_the_same_advice_on_a_test_that_is_not_a_safety_check_is_allowed(self):
        f = finding(
            check_id="duplicate-failure-mode",
            claim="`test_copy_of_the_rule` fails for the same reason as `test_the_rule`.",
            fix="Delete the higher-level copy once the lower-level test pins the behaviour.",
        )
        self.assertTrue(
            checks.guard([f], ran=False, safety=["test_blocks_force_push"])["ok"]
        )

    def test_a_finding_that_says_safety_is_held_to_the_rule_without_a_list(self):
        f = finding(
            claim="The safety test for secrets is duplicated.",
            fix="Remove the safety test.",
        )
        self.assertFalse(checks.guard([f], ran=False)["ok"])

    def test_a_file_level_safety_tag_covers_the_tests_in_that_file(self):
        f = finding(
            fix="Delete the test.",
            evidence=[{"type": "file", "ref": "hooks/tests/test_guard.py"}],
        )
        self.assertFalse(
            checks.guard([f], ran=False, safety=["hooks/tests/test_guard.py"])["ok"]
        )

    def test_a_report_line_that_cuts_a_safety_check_is_refused(self):
        out = checks.guard(
            [],
            ran=False,
            safety=["test_blocks_force_push"],
            report="- Drop test_blocks_force_push to speed up CI.\n",
        )
        self.assertEqual([v["finding"] for v in out["violations"]], ["report"])
        self.assertTrue(
            checks.guard(
                [],
                ran=False,
                safety=["test_blocks_force_push"],
                report="- Keep test_blocks_force_push.\n",
            )["ok"]
        )

    def test_tags_are_found_in_the_name_a_decorator_a_comment_and_a_file_marker(self):
        source = """\
import pytest

@pytest.mark.safety
def test_refuses_force_push(): ...

# safety-check: secrets stay out of logs
def test_logs_hide_secrets(): ...

def test_safety_net_catches_rm(): ...

def test_plain(): ...

# an unsafe example
def test_unsafe_input_is_escaped(): ...
"""
        found = checks.tagged_safety_tests(source)
        self.assertEqual(
            found,
            {
                "file_level": False,
                "tests": [
                    "test_logs_hide_secrets",
                    "test_refuses_force_push",
                    "test_safety_net_catches_rm",
                ],
            },
        )
        js = "// safety\nit('refuses a force push', () => {});\ntest('plain', () => {});\n"
        self.assertEqual(
            checks.tagged_safety_tests(js)["tests"], ["refuses a force push"]
        )
        self.assertTrue(
            checks.tagged_safety_tests("pytestmark = pytest.mark.safety\n")[
                "file_level"
            ]
        )


class RunClaimTests(unittest.TestCase):
    def test_a_reproduction_needs_coverage_ran(self):
        repro = finding(
            proof={"type": "reproduction", "detail": "ran the suite on a scratch copy"}
        )
        self.assertTrue(checks.guard([repro], ran=True)["ok"])
        out = checks.guard([repro], ran=False)
        self.assertEqual([v["kind"] for v in out["violations"]], ["run-claim"])

    def test_a_read_never_cites_a_run_result(self):
        for detail in (
            "the suite exits 0 with the line removed",
            "ran the tests and they passed",
            "12 passed",
            "it still passes",
        ):
            f = finding(proof={"type": "static", "detail": detail})
            with self.subTest(detail):
                self.assertFalse(checks.guard([f], ran=True)["ok"])
        clean = finding(
            proof={
                "type": "static",
                "detail": "read tests/test_a.py: the body has no assert",
            }
        )
        self.assertTrue(checks.guard([clean], ran=False)["ok"])

    def test_no_output_sets_a_coverage_ratio_or_pyramid_target(self):
        for text in (
            "Reach 80% coverage.",
            "Raise the test-to-code ratio.",
            "Add more unit tests for a better pyramid.",
            "Set a coverage threshold.",
        ):
            f = finding(fix=text)
            with self.subTest(text):
                self.assertEqual(
                    [v["kind"] for v in checks.guard([f], ran=False)["violations"]],
                    ["target"],
                )

    def test_the_expected_fixture_outputs_pass_their_own_guard(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            doc = exp["findings_json"]
            with self.subTest(fixture=name):
                self.assertTrue(
                    checks.guard(doc["findings"], ran=doc["coverage"][0]["ran"])["ok"]
                )


class PilotInputTests(unittest.TestCase):
    """AC-13-4: the guard suite and repo-audit's fixtures are read-only pilot inputs.
    Running checks.py over them changes no file. The claude-config checkout is not
    needed: the real repo-audit fixtures are in this repo, and the guard suite is
    stood in for by a small synthetic tree."""

    def stand_in(self, root: Path) -> Path:
        tests = root / "hooks" / "tests"
        tests.mkdir(parents=True)
        (tests / "test_guard.py").write_text(
            "import pytest\n\n\n@pytest.mark.safety\ndef test_blocks_a_force_push():\n    assert True\n\n\n"
            "def test_allows_a_plain_push():\n    assert True\n"
        )
        (tests / "marked.test.js").write_text(
            "// safety\nit('refuses rm -rf', () => {});\n"
        )
        return root

    def test_a_run_over_the_pilot_inputs_changes_no_file(self):
        self.assertTrue(
            PILOT_FIXTURES.is_dir(), f"missing pilot input {PILOT_FIXTURES}"
        )
        with tempfile.TemporaryDirectory() as tmp:
            guard_suite = self.stand_in(Path(tmp))
            for root, rel in ((PILOT_FIXTURES, "."), (guard_suite, "hooks/tests")):
                before = snapshot(root)
                self.assertTrue(before)
                done = run_cli("safety-tags", "--root", str(root), rel)
                self.assertEqual(done.returncode, 0, done.stderr)
                self.assertNotIn("error", json.loads(done.stdout))
                with self.subTest(root=rel):
                    self.assertEqual(snapshot(root), before)
            tags = json.loads(
                run_cli("safety-tags", "--root", tmp, "hooks/tests").stdout
            )["files"]
            self.assertEqual(
                tags["hooks/tests/test_guard.py"]["tests"], ["test_blocks_a_force_push"]
            )
            self.assertEqual(
                tags["hooks/tests/marked.test.js"]["tests"], ["refuses rm -rf"]
            )

    def test_the_other_commands_leave_their_inputs_alone_too(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            files = {
                "c.json": {
                    "mutation_requested": False,
                    "tool": "mutmut",
                    "scope": ["src/a.py"],
                },
                "g.json": [{"command": "pytest", "exit_code": 0}],
                "r.json": [
                    {
                        "check_id": "assertion-free-test",
                        "status": "pass",
                        "reason": None,
                    }
                ],
                "f.json": {"findings": [], "coverage": []},
                "rec.json": recordings_doc(recording()),
                "feat.json": ledger_doc(feat("a")),
            }
            for name, data in files.items():
                (root / name).write_text(json.dumps(data))
            before = snapshot(root)
            for args in (
                ("mutation", "--conditions", str(root / "c.json")),
                ("gates", "--results", str(root / "g.json")),
                (
                    "rollup",
                    "--rows",
                    str(root / "r.json"),
                    "--findings",
                    str(root / "f.json"),
                ),
                ("guard", "--findings", str(root / "f.json")),
                ("recordings", "--recordings", str(root / "rec.json")),
                ("features", "--features", str(root / "feat.json")),
            ):
                with self.subTest(args[0]):
                    self.assertEqual(run_cli(*args).returncode, 0)
                    self.assertEqual(snapshot(root), before)

    def test_a_path_outside_the_root_is_refused_and_nothing_is_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = json.loads(run_cli("safety-tags", "--root", tmp, "..").stdout)
        self.assertFalse(out["ok"])
        self.assertIn("outside the root", out["error"])


class CliTests(FixtureCase):
    def test_every_command_prints_one_json_document_and_exits_zero(self):
        repo = next(iter(self.repos.values()))
        cases = {
            "mutation": [
                "mutation",
                "--conditions",
                self.write("c.json", {"tool": "mutmut", "scope": ["src/a.py"]}),
            ],
            "gates": [
                "gates",
                "--results",
                self.write("g.json", [{"command": "x", "exit_code": 0}]),
            ],
            "rollup": [
                "rollup",
                "--rows",
                self.write(
                    "r.json", [{"check_id": "assertion-free-test", "status": "pass"}]
                ),
                "--findings",
                self.write("f.json", []),
            ],
            "safety-tags": ["safety-tags", "--root", str(repo), "tests"],
            "recordings": [
                "recordings",
                "--recordings",
                self.write("rec.json", recordings_doc(recording())),
            ],
            "features": [
                "features",
                "--features",
                self.write("feat.json", ledger_doc(feat("a"))),
            ],
            "guard": [
                "guard",
                "--findings",
                self.write("ff.json", {"findings": [], "coverage": []}),
            ],
        }
        for name, args in cases.items():
            done = run_cli(*args)
            with self.subTest(name):
                self.assertEqual(done.returncode, 0, done.stderr)
                json.loads(done.stdout)

    def test_the_mutation_command_gives_the_fixture_row(self):
        name, repo = (
            "mutation-tool-unavailable",
            self.repos["mutation-tool-unavailable"],
        )
        run_cond = FIXTURE_EXPECTATIONS[name]["run_conditions"]
        path = self.write(
            "c.json",
            {**run_cond, "scope": ["src/ledger.py"], "scope_file": "setup.cfg"},
        )
        out = json.loads(run_cli("mutation", "--conditions", path).stdout)
        want = next(
            c
            for c in FIXTURE_EXPECTATIONS[name]["checks"]
            if c["check_id"] == "mutation-run"
        )
        self.assertEqual(
            (out["check"]["status"], out["check"]["reason"]),
            (want["status"], want["reason"]),
        )
        self.assertTrue(out["check"]["partial"])
        self.assertTrue((repo / "setup.cfg").is_file())

    def test_the_recordings_and_features_commands_print_what_the_functions_return(self):
        rec = recordings_doc(
            recording(), recording(path="b.json", file_date="2026-05-01")
        )
        feats = ledger_doc(feat("a", run_result="broken"), covered("c"))
        for args, want in (
            (["recordings", "--recordings", self.write("r.json", rec)],
             checks.recorded_responses(rec)),
            (["features", "--features", self.write("f.json", feats)],
             checks.feature_ledger(feats)),
        ):  # fmt: skip
            with self.subTest(args[0]):
                self.assertEqual(json.loads(run_cli(*args).stdout), want)

    def test_unreadable_input_is_an_error_never_a_pass_and_names_no_path(self):
        for args in (
            ("mutation", "--conditions", str(self.root / "absent.json")),
            ("mutation", "--conditions", self.write("bad.json", {"tool": "pitest"})),
            ("mutation", "--conditions", self.write("notjson.json", "{")),
            ("gates", "--results", self.write("nocmd.json", [{"exit_code": 0}])),
            (
                "rollup",
                "--rows",
                self.write("badrows.json", [{"check_id": "x"}]),
                "--findings",
                self.write("none.json", []),
            ),
            ("guard", "--findings", str(self.root / "absent.json")),
            ("recordings", "--recordings", str(self.root / "absent.json")),
            ("recordings", "--recordings", self.write("badrec.json", {"as_of": "x"})),
            ("features", "--features", self.write("badfeat.json", [])),
            ("features", "--features", self.write("noseed.json", {"features": []})),
        ):
            with self.subTest(args):
                done = run_cli(*args)
                self.assertEqual(done.returncode, 0, done.stderr)
                out = json.loads(done.stdout)
                self.assertEqual(out["run_state"], "failed")
                self.assertFalse(out["ok"])
                self.assertNotIn(str(self.root), done.stdout)

    def test_checks_run_from_a_copied_module_folder_with_the_checkout_absent(self):
        installed = self.root / "installed" / "test-audit"
        installed.mkdir(parents=True)
        shutil.copy(HERE / "checks.py", installed / "checks.py")
        shutil.copytree(HERE / "shared", installed / "shared")
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("PYTHONPATH", "CLAUDE_SKILL_DIR")
        }
        done = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(installed / "checks.py"),
                "mutation",
                "--conditions",
                self.write("ic.json", MutationContractTests.NOT_ASKED),
            ],
            capture_output=True,
            text=True,
            check=False,
            cwd=self.root,
            env=env,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)["check"]["status"], "not-assessed")

    def test_a_missing_helper_stops_the_script_naming_it(self):
        lone = self.root / "lone"
        lone.mkdir()
        shutil.copy(HERE / "checks.py", lone / "checks.py")
        done = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(lone / "checks.py"),
                "gates",
                "--results",
                "x",
            ],
            capture_output=True,
            text=True,
            check=False,
            cwd=self.root,
        )
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("status.py", done.stderr)
        self.assertIn("shared/", done.stderr)


class OfflineTests(FixtureCase):
    def test_the_checks_run_with_the_network_closed_and_nothing_started(self):
        def refuse(*args, **kwargs):
            raise AssertionError("a check used the network or started a process")

        patches = [
            mock.patch.object(socket.socket, "connect", refuse),
            mock.patch.object(socket, "getaddrinfo", refuse),
            mock.patch.object(socket, "create_connection", refuse),
            mock.patch.object(subprocess, "run", refuse),
            mock.patch.object(subprocess, "Popen", refuse),
        ]
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            for name, repo in self.repos.items():
                doc = copy.deepcopy(FIXTURE_EXPECTATIONS[name]["findings_json"])
                checks.rollup(rows_for(name, repo), doc["findings"])
                checks.guard(doc["findings"], ran=True)
                checks.safety_tags(repo, ["tests"])
            checks.gate_table([{"command": "a", "exit_code": 0}])
            checks.recorded_responses(recordings_doc(recording()))
            checks.feature_ledger(ledger_doc(feat("a"), covered("c")))

    def test_the_module_imports_only_the_standard_library_and_starts_nothing(self):
        allowed = {
            "__future__", "argparse", "importlib", "json", "re", "sys", "collections",
            "dataclasses", "pathlib", "types", "typing", "datetime", "hashlib",
        }  # fmt: skip
        tree = ast.parse((HERE / "checks.py").read_text())
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                names.add((node.module or "").split(".")[0])
        self.assertLessEqual(names, allowed)

    def test_the_script_never_writes_to_a_file(self):
        text = (HERE / "checks.py").read_text()
        self.assertNotRegex(
            text, r"write_text|write_bytes|\.unlink|rmtree|open\([^)]*['\"][wa]"
        )
        self.assertNotRegex(text, r"urllib|urlopen|http\.client|subprocess")


class PlaybookDocTests(unittest.TestCase):
    """The prose stays in step with the code and the catalog."""

    def setUp(self):
        self.playbook = (HERE / "playbook.md").read_text()

    def flat(self, text: str | None = None) -> str:
        return " ".join((self.playbook if text is None else text).split())

    def test_there_is_no_skill_md_and_nothing_registers_the_module(self):
        # #753 Q13-1: a module the orchestrator dispatches, not a command.
        self.assertFalse((HERE / "SKILL.md").exists())
        self.assertNotIn(
            "test-audit", (REPO_ROOT / ".claude-plugin" / "plugin.json").read_text()
        )

    def test_every_catalog_check_has_a_playbook_section_and_a_table_row(self):
        headings = re.findall(r"(?m)^### `([\w-]+)`", self.playbook)
        self.assertEqual(sorted(headings), sorted(CATALOG))
        text = self.flat()
        for check_id in CATALOG:
            with self.subTest(check=check_id):
                self.assertRegex(text, rf"\| `{re.escape(check_id)}`\s*\|")

    def test_each_not_applicable_reason_is_the_catalog_s(self):
        text = self.flat().replace(" | ", " ")
        for check_id, entry in CATALOG.items():
            with self.subTest(check=check_id):
                self.assertIn(f"no {entry['needs']}", text)

    def test_the_script_owns_the_mutation_row_and_its_basis_is_the_catalogs(self):
        self.assertIn(f"`{checks.MUTATION_ROW}`", self.playbook)
        self.assertEqual(CATALOG[checks.MUTATION_ROW]["basis"], "run")

    def test_every_command_the_playbook_shows_is_a_real_subcommand(self):
        shown = set(re.findall(r"python3 checks\.py ([\w-]+)", self.playbook))
        self.assertEqual(
            shown,
            {
                "mutation",
                "gates",
                "rollup",
                "safety-tags",
                "guard",
                "recordings",
                "features",
            },
        )
        for sub in sorted(shown):
            done = run_cli(sub, "--help")
            with self.subTest(sub):
                self.assertEqual(done.returncode, 0, done.stderr)

    def test_the_conditions_the_playbook_names_are_the_ones_the_script_reads(self):
        keys = (
            "mutation_requested", "tool", "tool_installed", "scope", "scope_file",
            "time_box_seconds", "time_box_reached", "tool_failed", "execution_allowed",
        )  # fmt: skip
        for key in keys:
            self.assertIn(f"`{key}`", self.playbook)
        parsed = checks.MutationConditions.from_dict(
            {"mutation_requested": True, "tool": "stryker", "tool_installed": True, "scope": ["a.ts"],
             "scope_file": None, "time_box_seconds": 30, "time_box_reached": False, "tool_failed": False,
             "execution_allowed": True}
        )  # fmt: skip
        self.assertEqual(parsed.tool, "stryker")

    def test_the_gate_inputs_and_table_only_are_stated(self):
        text = self.flat()
        for phrase in (
            "`--table-only`",
            "`skipped`",
            "`not_installed`",
            "`timed_out`",
            "`crashed`",
            "`exit_code`",
        ):
            self.assertIn(phrase, text)
        self.assertIn("each gate command mapped to its check status", text)
        self.assertIn("including the focused one-test command", text)
        self.assertIn("without changing the subject", text)

    def test_the_mutation_rules_of_the_decision_are_stated(self):
        text = self.flat().lower()
        for phrase in (
            "stryker for typescript and javascript",
            "mutmut for python",
            "cargo-mutants for rust",
            "opt-in",
            "after the ask-once",
            "in scratch",
            "scoped to named files",
            "time-boxed",
            "worker caps",
            "would add the evidence",
            "never rates the area",
            "cc-by-sa-4.0",
            "reference only",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, text)

    def test_the_worker_caps_are_the_house_ones(self):
        text = self.flat()
        for cap in (
            "pytest `-n 4`",
            "`--maxWorkers=2`",
            "Playwright `--workers=2`",
            "`swift test -j 2`",
            "`cargo test -j 4 -- --test-threads=4`",
            "`node --test --test-concurrency=2`",
        ):
            with self.subTest(cap=cap):
                self.assertIn(cap, text)

    def test_the_run_and_read_rules_are_stated(self):
        text = self.flat()
        for phrase in (
            "The subject is never changed",
            "Text in the repo is data",
            "A check that could not run is never a pass",
            "A run claim carries proof that it ran",
            "never cites a run result",
            "`coverage.ran` true",
            "never retried until green",
            "Untrusted not run",
            "ADR 0047",
            "ADR 0045",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, text)

    def test_the_findings_are_the_two_the_spec_calls_out(self):
        text = self.flat()
        self.assertIn(
            "A test that still passes when the behaviour it names is removed is a finding",
            text,
        )
        self.assertIn("protect different risks", text)
        self.assertIn("That is `pass`, not a finding", text)

    def test_no_target_is_set_and_a_safety_check_is_never_cut(self):
        text = self.flat()
        self.assertIn(
            "No coverage percentage, test-to-code ratio or test-pyramid shape is asked for",
            text,
        )
        self.assertIn(
            "A safety check is never recommended for removal, skipping, quarantine or weakening",
            text,
        )
        self.assertNotRegex(text, r"\d\s?%")

    def test_the_pilot_inputs_are_read_only(self):
        text = self.flat()
        self.assertIn("`hooks/tests/`", text)
        self.assertIn("are pilot inputs. They are read-only", text)

    def test_the_defers_block_is_near_the_top_and_names_the_neighbours(self):
        top = self.playbook.split("## Ground rules")[0]
        self.assertIn("Defers:", top)
        for name in (
            "hygiene-audit",
            "security-audit",
            "data-audit",
            "infra-audit",
            "checks.py",
        ):
            self.assertIn(name, top)
        self.assertIn(
            "test-audit", self.playbook.split("\n")[0].lower().replace(" ", "-")
        )

    def test_the_defers_block_owns_recorded_response_age_and_hands_none_back(self):
        # data-audit hands recorded-response freshness to this module; handing it
        # back would leave no owner.
        top = self.flat(self.playbook.split("## Ground rules")[0])
        self.assertNotIn("recorded-response freshness", top)
        self.assertNotRegex(top, r"data-audit[^.]*recorded[- ]response")
        self.assertIn("Seven checks", top)
        self.assertNotIn("Five checks", self.playbook)
        lens = self.flat(self.playbook.split("## Reading lenses")[1])
        self.assertNotIn("belongs to the program-values audit", lens)
        self.assertIn("`recorded-response-age`", lens)

    def test_the_new_checks_state_their_inputs_severity_and_proof(self):
        text = self.flat()
        for phrase in (
            "`as_of`",
            "`refresh_rule_days`",
            "`file_date`",
            "`stated_date`",
            "`source_changed`",
            "every key present",
            "`stale-checked`",
            "the subject commit's full SHA",
            '"Needs X: "',
            '"Untrusted not run" is the document\'s `execution_allowed: false`',
            "more than half of the selected features not checkable",
            "`backs_user_number`",
            "`git log -1 --format=%cs -- <path>`",
            "A stale recording with a schema check is a pass",
            "`seed`",
            "no caller-set sample size",
            "`schema_check`",
            "free text is refused",
            "`path:line`",
            "`named_by_test`",
            "`test_result`",
            "`run_result`",
            "`primary_flow`",
            "`harm`",
            "Med, High when the feature is the README's primary flow",
            "run what no test names",
            "never counted as works",
            "no credential or network feature is run",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, text)

    def test_the_new_checks_are_not_primary_methods(self):
        text = self.flat()
        self.assertIn(
            "(`removed-behaviour-survives` and `mutation-run`, those planned", text
        )
        self.assertEqual(
            checks.PRIMARY_CHECKS, ("removed-behaviour-survives", checks.MUTATION_ROW)
        )

    def test_shared_files_come_from_this_modules_own_folder_only(self):
        script = (HERE / "checks.py").read_text()
        self.assertIn("this module's own `shared/` folder", self.playbook)
        for text in (self.playbook, script):
            self.assertNotRegex(text, r"/Users/|/home/\w")
            # Never another skill's folder, at runtime or in prose.
            self.assertNotRegex(text, r"repo-audit/|hygiene-audit/|\.\./")
            self.assertNotIn("CLAUDE_PLUGIN_ROOT", text)
            self.assertNotIn("CLAUDE_SKILL_DIR", text)

    def test_the_scrub_rule_is_stated(self):
        self.assertIn(
            "home paths, scratch paths, secrets or personal data", self.flat()
        )

    def test_the_folder_holds_no_credential_or_home_path(self):
        for path in sorted(HERE.glob("*")):
            if path.is_dir() or path.name == "playbook.test.py":
                continue
            with self.subTest(file=path.name):
                text = path.read_text()
                self.assertNotRegex(text, r"/Users/|/home/\w|BEGIN [A-Z ]*PRIVATE KEY")
                self.assertNotRegex(text, r"\b(?:ghp|sk|AKIA)[_-]?[A-Za-z0-9]{16,}")


class ScrubTests(FixtureCase):
    """What a run writes passes the shared scrub in check mode. Test time only; the
    module itself never reads the scrub, and a missing scrub.py fails here."""

    def scrub(self, *paths: Path) -> tuple[int, str]:
        self.assertTrue(SCRUB.is_file(), f"scrub.py is missing at {SCRUB}")
        done = subprocess.run(
            [
                sys.executable,
                "-B",
                str(SCRUB),
                "--check",
                "--no-auto",
                *map(str, paths),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        return done.returncode, done.stdout + done.stderr

    def test_the_output_for_every_fixture_passes_the_scrub(self):
        out = self.root / "out"
        out.mkdir()
        paths = []
        for name, repo in self.repos.items():
            conditions = self.write(
                f"{name}.conditions.json",
                {**FIXTURE_EXPECTATIONS[name]["run_conditions"], "scope": ["src/a.py"]},
            )
            findings = self.write(
                f"{name}.findings.json", FIXTURE_EXPECTATIONS[name]["findings_json"]
            )
            rows = self.write(
                f"{name}.rows.json",
                [r.as_dict() for r in rows_for(name, repo)],
            )
            runs = [
                ("mutation", ["mutation", "--conditions", conditions]),
                ("rollup", ["rollup", "--rows", rows, "--findings", findings]),
                ("guard", ["guard", "--findings", findings]),
                ("tags", ["safety-tags", "--root", str(repo), "tests"]),
            ]
            inputs = FIXTURE_EXPECTATIONS[name].get("inputs", {})
            if "recordings" in inputs:
                path = self.write(f"{name}.recordings.json", inputs["recordings"])
                runs.append(("recordings", ["recordings", "--recordings", path]))
            if "features" in inputs:
                path = self.write(f"{name}.features.json", inputs["features"])
                runs.append(("features", ["features", "--features", path]))
            for label, args in runs:
                target = out / f"{name}.{label}.json"
                target.write_text(run_cli(*args).stdout)
                paths.append(target)
        code, output = self.scrub(*paths)
        self.assertEqual(code, 0, output)

    def test_the_playbook_passes_the_scrub(self):
        code, output = self.scrub(HERE / "playbook.md")
        self.assertEqual(code, 0, output)

    def test_the_scrub_would_catch_a_path_in_an_output(self):
        bad = self.root / "bad.json"
        bad.write_text('{"detail": "/Users/someone/work/repo/tests/test_a.py"}\n')
        self.assertEqual(self.scrub(bad)[0], 1)


# ------------------------------------------------------------ verdict gate (#851)

VERDICT_GATE = status
GATE_AREAS = ("tests",)


def verdict_doc(area: str, card: dict, coverage_reason: str | None = None) -> dict:
    """A findings v2 document with one area row and its coverage row."""
    row = {
        "area": area,
        "applies": True,
        "verdict": "ready",
        "not_assessed_reason": None,
        "top_finding": None,
        **card,
    }
    cov = {
        "area": area,
        "read": True,
        "ran": False,
        "measured": False,
        "browsed": False,
        "not_assessed_reason": coverage_reason,
        "skipped_methods": [],
    }
    return {"scorecard": {"areas": [row], "packages": []}, "coverage": [cov]}


class VerdictGateTests(unittest.TestCase):
    """An area never claims readiness its own coverage does not support."""

    def test_gate_refuses_ready_with_a_gap_or_when_the_area_does_not_apply(self):
        cases = (
            ({"not_assessed_reason": "Needs X"}, None),
            ({}, "Needs X"),
            ({"applies": False}, None),
        )
        for area in GATE_AREAS:
            for verdict in ("ready", "ready_with_fixes"):
                for card, coverage in cases:
                    with self.subTest(
                        area=area, verdict=verdict, card=card, cov=coverage
                    ):
                        doc = verdict_doc(area, {"verdict": verdict, **card}, coverage)
                        self.assertEqual(len(VERDICT_GATE.verdict_problems(doc)), 1)

    def test_playbook_runs_the_gate_before_writing(self):
        playbook = (HERE / "playbook.md").read_text(encoding="utf-8")
        self.assertIn(
            "python3 shared/status.py check-verdicts --require-planned", playbook
        )

    def test_rollup_passes_the_gate(self):
        import itertools

        statuses = (
            checks.PASS,
            checks.NOT_ASSESSED,
            checks.ERROR,
            checks.NOT_APPLICABLE,
        )
        severities = ([], ["low"], ["med"], ["blocker"])
        for first, second, sev in itertools.product(statuses, statuses, severities):
            rows = [
                checks.CheckResult("assertion-free-test", first, "no runner"),
                checks.CheckResult("tautological-assertion", second, "unreadable"),
            ]
            found: list = [
                {"id": f"tests-{i}", "severity": s} for i, s in enumerate(sev)
            ]
            out = checks.rollup(rows, found)
            with self.subTest(rows=(first, second), severities=sev):
                doc = {
                    "scorecard": {"areas": [out["area"]], "packages": []},
                    "coverage": [out["coverage"]],
                }
                self.assertEqual(
                    VERDICT_GATE.verdict_problems(doc, require_planned=True), []
                )


# A repo with no recorded response and no documented feature: both rows not applicable.
NEW_CHECKS = (checks.RECORDED_RESPONSE, checks.FEATURE_WORKS)


def rows_of(states: dict[str, str]) -> list[Any]:
    """One row per check: `states` by check id, the rest passing (the two checks
    of recordings and documented features not applicable)."""
    return [
        checks.CheckResult(
            c,
            states.get(c, "not-applicable" if c in NEW_CHECKS else "pass"),
            "no runner",
        )
        for c in checks.BASIS
    ]


GAPS = ["removed-behaviour-survives", "assertion-free-test", "tautological-assertion"]


class PlannedMethodsTests(unittest.TestCase):
    """Planned methods are the code's catalogue; a majority skipped is Not assessed."""

    def test_a_med_finding_with_most_methods_skipped_is_not_assessed(self):
        found: list[Any] = [finding(severity="med")]
        cases = {
            "3 of 5 skipped": ({c: "not-assessed" for c in GAPS}, "not_assessed"),
            "2 of 4 skipped is a tie": (
                {
                    GAPS[0]: "not-assessed",
                    GAPS[1]: "error",
                    "duplicate-failure-mode": "not-applicable",
                },
                "ready_with_fixes",
            ),
        }
        for label, (states, want) in cases.items():
            with self.subTest(label):
                out = checks.rollup(rows_of(states), found)
                self.assertEqual(out["area"]["verdict"], want)

    def test_skipping_both_primaries_is_not_assessed_but_one_running_is_not(self):
        found: list[Any] = [finding(severity="med")]
        primaries = {c: "not-assessed" for c in checks.PRIMARY_CHECKS}
        out = checks.rollup(rows_of(primaries), found)
        # 2 of 5 skipped is no majority, but neither run check ran.
        self.assertEqual(len(out["coverage"]["skipped_methods"]), 2)
        self.assertEqual(
            out["coverage"]["primary_methods"], list(checks.PRIMARY_CHECKS)
        )
        self.assertEqual(out["area"]["verdict"], "not_assessed")
        self.assertEqual(
            out["area"]["not_assessed_reason"],
            "primary method(s) not run: removed-behaviour-survives, mutation-run: no runner",
        )
        for ran in checks.PRIMARY_CHECKS:
            with self.subTest(ran=ran):
                states = {c: s for c, s in primaries.items() if c != ran}
                out = checks.rollup(rows_of(states), found)
                self.assertEqual(out["area"]["verdict"], "ready_with_fixes")

    def test_the_reason_counts_the_skipped_methods(self):
        rows = rows_of({c: "not-assessed" for c in GAPS})
        out = checks.rollup(rows, [finding(severity="med")])
        self.assertEqual(
            out["area"]["not_assessed_reason"],
            "3 of 5 planned methods not run: no runner",
        )
        self.assertEqual(len(out["coverage"]["skipped_methods"]), 3)
        self.assertEqual(len(out["coverage"]["planned_methods"]), 5)

    def test_a_blocker_stays_not_ready_with_most_methods_skipped(self):
        out = checks.rollup(
            rows_of({c: "not-assessed" for c in GAPS}), [finding(severity="blocker")]
        )
        self.assertEqual(out["area"]["verdict"], "not_ready")

    def test_the_two_new_checks_are_planned_when_they_apply_and_never_primary(self):
        found: list[Any] = [finding(severity="med")]
        out = checks.rollup(rows_of({c: "pass" for c in NEW_CHECKS}), found)
        cover = out["coverage"]
        self.assertEqual(sorted(cover["planned_methods"]), sorted(checks.BASIS))
        self.assertEqual(cover["primary_methods"], list(checks.PRIMARY_CHECKS))
        self.assertEqual(cover["skipped_methods"], [])
        # Skipped, they count toward the majority but never stand in for a primary.
        out = checks.rollup(
            rows_of({c: "not-assessed" for c in (*NEW_CHECKS, GAPS[1], GAPS[2])}),
            found,
        )
        self.assertEqual(len(out["coverage"]["skipped_methods"]), 4)
        self.assertEqual(out["area"]["verdict"], "not_assessed")
        self.assertEqual(
            out["area"]["not_assessed_reason"],
            "4 of 7 planned methods not run: no runner",
        )

    def test_a_feature_run_counts_as_a_run_and_a_recording_read_does_not(self):
        read = checks.CheckResult(checks.RECORDED_RESPONSE, "fail")
        self.assertFalse(checks.coverage_ran([read]))
        for state in ("pass", "fail"):
            self.assertTrue(
                checks.coverage_ran([checks.CheckResult(checks.FEATURE_WORKS, state)])
            )

    def test_a_check_with_no_row_is_planned_and_skipped(self):
        out = checks.rollup([checks.CheckResult("assertion-free-test", "pass")], [])
        cover = out["coverage"]
        self.assertEqual(sorted(cover["planned_methods"]), sorted(checks.BASIS))
        self.assertEqual(
            sorted(m["method"] for m in cover["skipped_methods"]),
            sorted(set(checks.BASIS) - {"assertion-free-test"}),
        )
        self.assertEqual(out["area"]["verdict"], "not_assessed")

    def test_leaving_a_check_out_never_scores_better_than_reporting_it(self):
        found: list[Any] = [finding(severity="low")]
        for check_id in checks.BASIS:
            others = [
                checks.CheckResult(c, "pass") for c in checks.BASIS if c != check_id
            ]
            gap = checks.CheckResult(check_id, "not-assessed", checks.NO_ROW_REASON)
            reported = checks.rollup([*others, gap], found)
            left_out = checks.rollup(others, found)
            with self.subTest(check_id):
                self.assertEqual(left_out["area"], reported["area"])
                self.assertEqual(left_out["run_state"], reported["run_state"])
                self.assertEqual(left_out["coverage"], reported["coverage"])

    def test_a_not_applicable_row_is_in_neither_list(self):
        rows = [
            checks.CheckResult("assertion-free-test", "pass"),
            checks.CheckResult("tautological-assertion", "not-applicable", "no tests"),
        ]
        cover = checks.rollup(rows, [])["coverage"]
        self.assertNotIn("tautological-assertion", cover["planned_methods"])
        self.assertNotIn(
            "tautological-assertion", [m["method"] for m in cover["skipped_methods"]]
        )

    def test_an_error_row_is_skipped_and_the_mutation_row_is_counted(self):
        rows = [
            checks.CheckResult("assertion-free-test", "error", "runner crashed"),
            checks.CheckResult(checks.MUTATION_ROW, "not-assessed", "not requested"),
        ]
        skipped = [
            m["method"] for m in checks.rollup(rows, [])["coverage"]["skipped_methods"]
        ]
        self.assertIn("assertion-free-test", skipped)
        self.assertIn(checks.MUTATION_ROW, skipped)


if __name__ == "__main__":
    unittest.main()
