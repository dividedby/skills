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
import hashlib
import importlib.util
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path
from typing import Any, cast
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
                    "scope": ["src/a.py"],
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
                | {i["test_id"] for i in exp["planted"]}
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
                self.write("ic.json", {"tool": "mutmut"}),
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

    def test_the_module_imports_only_the_standard_library_and_starts_nothing(self):
        allowed = {
            "__future__", "argparse", "importlib", "json", "re", "sys", "collections",
            "dataclasses", "pathlib", "types", "typing",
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
        self.assertEqual(shown, {"mutation", "gates", "rollup", "safety-tags", "guard"})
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
            for label, args in (
                ("mutation", ["mutation", "--conditions", conditions]),
                ("rollup", ["rollup", "--rows", rows, "--findings", findings]),
                ("guard", ["guard", "--findings", findings]),
                ("tags", ["safety-tags", "--root", str(repo), "tests"]),
            ):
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


def rows_of(states: dict[str, str]) -> list[Any]:
    """One row per check: `states` by check id, the rest passing."""
    return [
        checks.CheckResult(c, states.get(c, "pass"), "no runner") for c in checks.BASIS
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
