"""Self-tests for the hygiene-audit playbook's deterministic checks (checks.py).

Runs the checks over the #735 fixtures and over small inline repos, without a
model. Standalone and composed runs (test-audit's gate table supplied) must give
the same finding keys and statuses wherever the gate table does not apply, and
the results must match expectations.json. A tool failure never yields `pass`.

Needs only the standard library and git. No model call, no network.

Run: python3 -B skills/engineering/hygiene-audit/playbook.test.py
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path
from typing import Any, cast

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[2]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "evals"))
import checks
import fixtures


def load_status():
    path = HERE / "shared" / "status.py"
    spec = importlib.util.spec_from_file_location("hygiene_test_status", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    cast(SourceFileLoader, spec.loader).exec_module(module)
    return module


status = load_status()
EXPECTATIONS = json.loads((HERE / "evals" / "expectations.json").read_text())
CATALOG = EXPECTATIONS["checks"]
FIXTURE_EXPECTATIONS = EXPECTATIONS["fixtures"]

CI_HEADER = "name: ci\n\non: [push]\n\njobs:\n"
GATE = """\
  ci-ok:
    needs: {needs}
    runs-on: ubuntu-latest
    steps:
      - run: exit 0
"""


def job(name: str, *runs: str, needs: str | None = None) -> str:
    out = f"  {name}:\n"
    if needs:
        out += f"    needs: {needs}\n"
    out += "    runs-on: ubuntu-latest\n    steps:\n      - uses: actions/checkout@v4\n"
    return out + "".join(f"      - run: {r}\n" for r in runs)


def workflow(*jobs: str) -> dict[str, str]:
    return {".github/workflows/ci.yml": CI_HEADER + "".join(jobs)}


def by_id(results: list[checks.CheckResult]) -> dict[str, checks.CheckResult]:
    return {r.check_id: r for r in results}


def result_for(files: dict[str, str], check_id: str, **kwargs: Any):
    return by_id(checks.run(checks.Repo.from_files(files), **kwargs))[check_id]


class FixtureCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.repos = fixtures.generate(cls.root / "fx")

    def repo(self, name: str) -> checks.Repo:
        return checks.Repo.from_git(self.repos[name])


class CiWiringTests(unittest.TestCase):
    """AC-06-2 on minimal inline repos."""

    def test_a_commented_out_test_line_is_a_ci_tests_failure(self):
        files = workflow(job("build", "pnpm build"))
        files[".github/workflows/ci.yml"] += "      # - run: pnpm test\n"
        got = result_for(files, "ci-tests-wired")
        self.assertEqual(got.status, checks.FAIL)
        self.assertEqual(
            got.finding_keys(), ["hygiene:ci-tests-wired:.github/workflows/ci.yml"]
        )
        self.assertIn("commented out", got.detail or "")

    def test_the_same_line_uncommented_passes(self):
        files = workflow(job("build", "pnpm build", "pnpm test"))
        self.assertEqual(result_for(files, "ci-tests-wired").status, checks.PASS)

    def test_a_test_command_in_a_yaml_comment_after_a_value_does_not_count(self):
        files = workflow(job("build", "pnpm build  # pnpm test"))
        self.assertEqual(result_for(files, "ci-tests-wired").status, checks.FAIL)

    def test_a_format_check_job_outside_the_aggregate_needs_fails(self):
        files = workflow(
            job("build", "pnpm test"),
            job("format", "pnpm format:check"),
            GATE.format(needs="[build]"),
        )
        got = result_for(files, "ci-gate-wiring")
        self.assertEqual(got.status, checks.FAIL)
        self.assertEqual(
            got.finding_keys(), ["hygiene:ci-gate-wiring:.github/workflows/ci.yml"]
        )
        self.assertIn("format", got.detail or "")

    def test_listing_the_job_in_needs_passes(self):
        files = workflow(
            job("build", "pnpm test"),
            job("format", "pnpm format:check"),
            GATE.format(needs="[build, format]"),
        )
        self.assertEqual(result_for(files, "ci-gate-wiring").status, checks.PASS)

    def test_needs_as_a_string_and_through_another_job_count(self):
        files = workflow(
            job("build", "pnpm test"),
            job("lint", "pnpm lint", needs="build"),
            GATE.format(needs="lint"),
        )
        self.assertEqual(result_for(files, "ci-gate-wiring").status, checks.PASS)

    def test_a_job_that_runs_after_the_aggregate_is_not_a_gap(self):
        files = workflow(
            job("build", "pnpm test"),
            GATE.format(needs="[build]"),
            job("deploy", "pnpm deploy", needs="[ci-ok]"),
        )
        self.assertEqual(result_for(files, "ci-gate-wiring").status, checks.PASS)

    def test_no_aggregate_job_is_not_applicable(self):
        files = workflow(job("build", "pnpm test"))
        self.assertEqual(
            result_for(files, "ci-gate-wiring").status, checks.NOT_APPLICABLE
        )

    def test_a_named_aggregate_other_than_ci_ok(self):
        files = workflow(
            job("build", "pnpm test"),
            job("format", "pnpm format:check"),
            GATE.format(needs="[build]").replace("ci-ok", "required"),
        )
        results = checks.run(checks.Repo.from_files(files), gate_jobs=["required"])
        self.assertEqual(by_id(results)["ci-gate-wiring"].status, checks.FAIL)

    def test_a_declared_exemption_turns_a_ci_tests_failure_into_not_applicable(self):
        files = workflow(job("build", "pnpm build"))
        files["README.md"] = "# x\n\n## Exemptions\n\nBy design there are no tests.\n"
        got = result_for(files, "ci-tests-wired")
        self.assertEqual(got.status, checks.NOT_APPLICABLE)
        self.assertTrue((got.reason or "").startswith("exempt"))

    def test_an_unresolved_reusable_workflow_is_not_assessed_not_passed(self):
        files = {
            ".github/workflows/ci.yml": CI_HEADER
            + "  call:\n    uses: org/repo/.github/workflows/t.yml@v1\n"
        }
        got = result_for(files, "ci-tests-wired")
        self.assertEqual(got.status, checks.NOT_ASSESSED)
        self.assertIn("org/repo/.github/workflows/t.yml@v1", got.reason or "")

    def test_a_local_reusable_workflow_is_read_from_the_repo(self):
        files = {
            ".github/workflows/ci.yml": CI_HEADER
            + "  call:\n    uses: ./.github/workflows/t.yml\n",
            ".github/workflows/t.yml": "on: workflow_call\n\njobs:\n"
            + job("t", "cargo test"),
        }
        self.assertEqual(result_for(files, "ci-tests-wired").status, checks.PASS)

    def test_a_workflow_with_no_jobs_map_is_an_error(self):
        files = {".github/workflows/ci.yml": "name: ci\non: [push]\n"}
        for check_id in ("ci-tests-wired", "ci-gate-wiring"):
            with self.subTest(check_id):
                self.assertEqual(result_for(files, check_id).status, checks.ERROR)


FORMAT_WORKFLOW = "name: format\n\non: [push]\n\njobs:\n" + job(
    "format", "pnpm format:check"
)


class CrossFileGateTests(unittest.TestCase):
    """`needs` cannot reach across workflow files."""

    def gate_and_other_file(self, other: str) -> dict[str, str]:
        files = workflow(job("build", "pnpm test"), GATE.format(needs="[build]"))
        files[".github/workflows/format.yml"] = other
        return files

    def test_a_format_check_in_another_workflow_file_under_another_name_fails(self):
        files = self.gate_and_other_file(
            FORMAT_WORKFLOW.replace("  format:\n", "  fmt:\n")
        )
        got = result_for(files, "ci-gate-wiring")
        self.assertEqual(got.status, checks.FAIL)
        self.assertEqual(
            got.finding_keys(), ["hygiene:ci-gate-wiring:.github/workflows/format.yml"]
        )
        self.assertIn("ci.yml", got.detail or "")
        self.assertIn("fmt", got.detail or "")

    def test_a_job_named_format_in_its_own_file_without_the_ruleset_is_not_assessed(
        self,
    ):
        got = result_for(self.gate_and_other_file(FORMAT_WORKFLOW), "ci-gate-wiring")
        self.assertEqual(got.status, checks.NOT_ASSESSED)
        self.assertEqual(got.reason, "Needs X: the ruleset")
        self.assertEqual(got.finding_keys(), [])
        self.assertFalse(got.model_reads)
        status.validate_check_status(got.status)

    def test_the_not_assessed_detail_names_the_assumed_shape(self):
        got = result_for(self.gate_and_other_file(FORMAT_WORKFLOW), "ci-gate-wiring")
        self.assertIn("ci-ok", got.detail or "")
        self.assertIn("format.yml:format", got.detail or "")
        self.assertIn("--gate-job", got.detail or "")

    def test_a_job_whose_name_is_format_is_the_policys_check(self):
        other = FORMAT_WORKFLOW.replace("  format:\n", "  fmt:\n    name: format\n")
        got = result_for(self.gate_and_other_file(other), "ci-gate-wiring")
        self.assertEqual(got.status, checks.NOT_ASSESSED)
        got = result_for(
            self.gate_and_other_file(other),
            "ci-gate-wiring",
            gate_jobs=["ci-ok", "format"],
        )
        self.assertEqual(got.status, checks.PASS)

    def test_the_ruleset_requiring_both_checks_passes(self):
        got = result_for(
            self.gate_and_other_file(FORMAT_WORKFLOW),
            "ci-gate-wiring",
            gate_jobs=["ci-ok", "format"],
        )
        self.assertEqual(got.status, checks.PASS)
        self.assertIsNone(got.detail)

    def test_a_ruleset_requiring_only_ci_ok_makes_a_separate_format_job_a_finding(
        self,
    ):
        got = result_for(
            self.gate_and_other_file(FORMAT_WORKFLOW),
            "ci-gate-wiring",
            gate_jobs=["ci-ok"],
        )
        self.assertEqual(got.status, checks.FAIL)
        self.assertEqual(
            got.finding_keys(), ["hygiene:ci-gate-wiring:.github/workflows/format.yml"]
        )
        self.assertIn("not among the required checks", got.detail or "")

    def test_required_jobs_that_are_not_aggregates_are_no_gap(self):
        files = workflow(job("build", "pnpm test"), job("test", "pnpm test"))
        got = result_for(files, "ci-gate-wiring", gate_jobs=["build", "test"])
        self.assertEqual(got.status, checks.NOT_APPLICABLE)
        self.assertEqual(got.finding_keys(), [])

    def test_an_aggregate_gate_beside_plain_required_jobs_is_still_checked(self):
        files = workflow(
            job("build", "pnpm test"),
            job("lint", "pnpm lint"),
            job("docs", "pnpm docs"),
            GATE.format(needs="[build]"),
        )
        got = result_for(files, "ci-gate-wiring", gate_jobs=["ci-ok", "lint"])
        self.assertEqual(got.status, checks.FAIL)
        self.assertIn("docs", got.detail or "")
        self.assertNotIn("lint", got.detail or "")

    def test_a_plain_required_job_in_another_file_with_a_format_check_is_no_gap(self):
        files = self.gate_and_other_file(
            FORMAT_WORKFLOW.replace("  format:\n", "  lint:\n")
        )
        self.assertEqual(
            result_for(files, "ci-gate-wiring", gate_jobs=["ci-ok", "lint"]).status,
            checks.PASS,
        )

    def test_a_format_job_beside_the_gate_is_a_gap_unless_the_ruleset_requires_it(self):
        files = workflow(
            job("build", "pnpm test"),
            job("format", "pnpm format:check"),
            GATE.format(needs="[build]"),
        )
        self.assertEqual(result_for(files, "ci-gate-wiring").status, checks.FAIL)
        self.assertEqual(
            result_for(files, "ci-gate-wiring", gate_jobs=["ci-ok"]).status,
            checks.FAIL,
        )
        self.assertEqual(
            result_for(files, "ci-gate-wiring", gate_jobs=["ci-ok", "format"]).status,
            checks.PASS,
        )

    def test_the_finding_severity_is_fixed_by_the_check(self):
        other = FORMAT_WORKFLOW.replace("  format:\n", "  fmt:\n")
        got = result_for(self.gate_and_other_file(other), "ci-gate-wiring")
        self.assertEqual(got.severity, "med")
        self.assertEqual(got.as_dict()["severity"], "med")
        same_file = workflow(
            job("build", "pnpm test"),
            job("format", "pnpm format:check"),
            GATE.format(needs="[build]"),
        )
        self.assertEqual(result_for(same_file, "ci-gate-wiring").severity, "med")
        passing = self.gate_and_other_file(FORMAT_WORKFLOW)
        self.assertIsNone(result_for(passing, "ci-gate-wiring").as_dict()["severity"])

    def test_a_format_check_in_the_gate_file_and_covered_passes(self):
        files = workflow(
            job("build", "pnpm test"),
            job("format", "pnpm format:check"),
            GATE.format(needs="[build, format]"),
        )
        self.assertEqual(result_for(files, "ci-gate-wiring").status, checks.PASS)

    def test_a_format_workflow_called_by_a_covered_job_passes(self):
        files = workflow(
            job("build", "pnpm test"),
            "  format:\n    uses: ./.github/workflows/format.yml\n",
            GATE.format(needs="[build, format]"),
        )
        files[".github/workflows/format.yml"] = FORMAT_WORKFLOW.replace(
            "[push]", "workflow_call"
        )
        self.assertEqual(result_for(files, "ci-gate-wiring").status, checks.PASS)

    def test_a_format_check_with_no_gate_anywhere_is_not_applicable(self):
        files = workflow(job("build", "pnpm test"))
        files[".github/workflows/format.yml"] = FORMAT_WORKFLOW
        self.assertEqual(
            result_for(files, "ci-gate-wiring").status, checks.NOT_APPLICABLE
        )

    def test_an_unparsed_other_file_is_not_assessed_not_passed(self):
        files = workflow(job("build", "pnpm test"), GATE.format(needs="[build]"))
        files[".github/workflows/format.yml"] = (
            "on: [push]\njobs:\n  a:\n    runs-on: &r ubuntu\n"
        )
        got = result_for(files, "ci-gate-wiring")
        self.assertEqual(got.status, checks.NOT_ASSESSED)
        self.assertTrue(got.model_reads)


def ci_with(on: str, *, tests: bool = True) -> dict[str, str]:
    return {
        ".github/workflows/ci.yml": f"name: ci\n\n{on}\n\njobs:\n"
        + job("build", "pnpm test" if tests else "pnpm build")
    }


class TriggerTests(unittest.TestCase):
    """A test step counts only in a workflow that runs on push or pull_request."""

    def test_the_on_forms_that_run_on_a_merge_event_pass(self):
        forms = {
            "string push": "on: push",
            "string pull_request": "on: pull_request",
            "sequence": "on: [push, workflow_dispatch]",
            "block sequence": "on:\n  - pull_request",
            "map": "on:\n  push:\n  workflow_dispatch:",
            "map with branch filters": "on:\n  pull_request:\n    branches: [main]",
            "flow map": "on: {push: {branches: [main]}}",
        }
        for label, on in forms.items():
            with self.subTest(label):
                got = result_for(ci_with(on), "ci-tests-wired")
                self.assertEqual(got.status, checks.PASS)

    def test_a_workflow_with_no_merge_trigger_does_not_count(self):
        forms = {
            "dispatch only": "on: workflow_dispatch",
            "schedule only": "on:\n  schedule:\n    - cron: '0 3 * * 1'",
            "sequence": "on: [workflow_dispatch, schedule]",
            "map": "on:\n  workflow_dispatch:\n  release:\n    types: [published]",
        }
        for label, on in forms.items():
            with self.subTest(label):
                got = result_for(ci_with(on), "ci-tests-wired")
                self.assertEqual(got.status, checks.FAIL)
                self.assertEqual(
                    got.finding_keys(),
                    ["hygiene:ci-tests-wired:.github/workflows/ci.yml"],
                )
                self.assertIn("not on push or pull_request", got.detail or "")

    def test_a_dispatch_only_test_workflow_beside_a_build_only_push_one_fails(self):
        files = ci_with("on: push", tests=False)
        files[".github/workflows/nightly.yml"] = ci_with("on: workflow_dispatch")[
            ".github/workflows/ci.yml"
        ]
        got = result_for(files, "ci-tests-wired")
        self.assertEqual(got.status, checks.FAIL)
        self.assertEqual(
            got.finding_keys(), ["hygiene:ci-tests-wired:.github/workflows/nightly.yml"]
        )

    def test_a_push_workflow_with_tests_passes_beside_a_dispatch_only_one(self):
        files = ci_with("on: push")
        files[".github/workflows/nightly.yml"] = ci_with(
            "on: workflow_dispatch", tests=False
        )[".github/workflows/ci.yml"]
        self.assertEqual(result_for(files, "ci-tests-wired").status, checks.PASS)

    def test_a_reusable_test_workflow_called_only_from_dispatch_does_not_count(self):
        files = {
            ".github/workflows/ci.yml": "on: workflow_dispatch\n\njobs:\n"
            "  call:\n    uses: ./.github/workflows/t.yml\n",
            ".github/workflows/t.yml": "on: workflow_call\n\njobs:\n"
            + job("t", "cargo test"),
        }
        self.assertEqual(result_for(files, "ci-tests-wired").status, checks.FAIL)


class LockfileTests(unittest.TestCase):
    def test_a_manifest_with_dependencies_and_no_lockfile_fails_on_the_manifest(self):
        files = {"package.json": '{"dependencies": {"left-pad": "^1"}}'}
        got = result_for(files, "lockfile")
        self.assertEqual(got.finding_keys(), ["hygiene:lockfile:package.json"])

    def test_an_ignored_lockfile_names_gitignore(self):
        files = {
            "Cargo.toml": '[package]\nname = "x"\n',
            "src/main.rs": "fn main() {}\n",
            ".gitignore": "/target\nCargo.lock\n",
        }
        self.assertEqual(
            result_for(files, "lockfile").finding_keys(),
            ["hygiene:lockfile:.gitignore"],
        )

    def test_a_workspace_root_lockfile_covers_a_nested_package(self):
        files = {
            "package.json": '{"devDependencies": {"a": "1"}}',
            "pnpm-lock.yaml": "lockfileVersion: 9\n",
            "packages/x/package.json": '{"dependencies": {"b": "1"}}',
        }
        self.assertEqual(result_for(files, "lockfile").status, checks.PASS)

    def test_dependency_free_and_pinned_manifests_need_no_lockfile(self):
        for label, files in (
            (
                "empty deps",
                {"pyproject.toml": '[project]\nname = "x"\ndependencies = []\n'},
            ),
            ("pinned requirements", {"requirements.txt": "numpy==1.26.0\n"}),
            ("node", {"package.json": '{"name": "x"}'}),
            ("library", {"Cargo.toml": '[package]\nname = "x"\n'}),
        ):
            with self.subTest(label):
                self.assertNotEqual(result_for(files, "lockfile").status, checks.FAIL)

    def test_extras_in_a_dependency_do_not_end_the_array(self):
        files = {
            "pyproject.toml": '[project]\ndependencies = [\n  "rich[jupyter]>=13",\n]\n'
        }
        self.assertEqual(result_for(files, "lockfile").status, checks.FAIL)

    def test_a_vendored_manifest_is_ignored(self):
        files = {"node_modules/x/package.json": '{"dependencies": {"a": "1"}}'}
        self.assertEqual(result_for(files, "lockfile").status, checks.NOT_APPLICABLE)


BODY = "def total(rows):\n    return sum(rows)\n\n\ndef mean(rows):\n    return total(rows) / len(rows)\n"


class DuplicateFileTests(unittest.TestCase):
    """#858: identical or near-identical tracked files, and backup-style names
    beside a live file. One finding per copy, keyed by the copy, the detail
    naming both paths."""

    def dup(self, files: dict[str, str]) -> checks.CheckResult:
        return result_for(files, "duplicate-file")

    def assert_copy(self, files: dict[str, str], copy: str, live: str) -> None:
        got = self.dup(files)
        self.assertEqual(got.status, checks.FAIL)
        self.assertEqual(got.finding_keys(), [f"hygiene:duplicate-file:{copy}"])
        self.assertIn(copy, got.detail or "")
        self.assertIn(live, got.detail or "")

    def test_an_identical_copy_fails_on_the_later_path_naming_both(self):
        self.assert_copy(
            {"a/util.py": BODY, "b/util.py": BODY}, "b/util.py", "a/util.py"
        )

    def test_a_near_identical_copy_fails(self):
        # Line endings, trailing whitespace and blank lines do not make a copy new.
        near = BODY.replace("\n", "  \r\n").replace("\r\n\r\n", "\r\n")
        self.assert_copy({"lib.py": BODY, "old/lib.py": near}, "old/lib.py", "lib.py")

    def test_three_copies_are_two_findings(self):
        got = self.dup({"a.py": BODY, "b.py": BODY, "c.py": BODY})
        self.assertEqual(
            got.finding_keys(),
            ["hygiene:duplicate-file:b.py", "hygiene:duplicate-file:c.py"],
        )

    def test_a_backup_name_beside_its_live_file_fails_whatever_its_content(self):
        cases = {
            "tool.orig.py": "tool.py",
            "src/main.c.orig": "src/main.c",
            "rtl/alu_old.v": "rtl/alu.v",
            "lib-old.js": "lib.js",
            "conf.yml.bak": "conf.yml",
            "conf.bak.yml": "conf.yml",
            "notes copy.md": "notes.md",
            "notes copy 2.md": "notes.md",
            "Makefile~": "Makefile",
            ".env.example.old": ".env.example",
        }
        for copy, live in cases.items():
            with self.subTest(copy):
                files = {live: BODY, copy: "something else entirely\n"}
                self.assert_copy(files, copy, live)

    def test_a_backup_identical_to_its_live_file_is_one_finding(self):
        self.assert_copy(
            {"tool.py": BODY, "tool.orig.py": BODY}, "tool.orig.py", "tool.py"
        )

    def test_a_lone_backup_name_is_not_a_duplicate(self):
        # Decided (#858): with no live twin nothing is duplicated, and the file
        # may hold the only copy of its content. It passes and is named in the
        # detail, so the model can still judge it.
        got = self.dup({"tool.orig.py": BODY, "other.py": "x = 1\n"})
        self.assertEqual(got.status, checks.PASS)
        self.assertEqual(got.finding_keys(), [])
        self.assertIn("tool.orig.py", got.detail or "")
        self.assertIn("no live twin", got.detail or "")

    def test_generated_and_vendored_duplicates_are_excluded(self):
        cases = {
            "vendored": {"a.py": BODY, "vendor/a.py": BODY},
            "node_modules backup": {
                "node_modules/x/i.js": BODY,
                "node_modules/x/i.js.orig": BODY,
            },
            "third_party": {"a.py": BODY, "third_party/lib/a.py": BODY},
            "build output": {"src/app.js": BODY, "dist/app.js": BODY},
            "minified": {"a.min.js": BODY, "b.min.js": BODY},
            "linguist-generated": {
                ".gitattributes": "gen/** linguist-generated=true\n",
                "a.py": BODY,
                "gen/a.py": BODY,
            },
            "linguist-vendored": {
                ".gitattributes": "*.vendored.py linguist-vendored\n",
                "a.py": BODY,
                "b.vendored.py": BODY,
            },
        }
        for name, files in cases.items():
            with self.subTest(name):
                got = self.dup(files)
                self.assertEqual(got.status, checks.PASS)
                self.assertEqual(got.finding_keys(), [])

    def test_gitattributes_patterns_follow_git_matching(self):
        cases = {
            ("docs/**/x.md", "docs/x.md"): True,
            ("docs/**/x.md", "docs/a/b/x.md"): True,
            ("/gen/*.py", "gen/a.py"): True,
            ("*.pb.ts", "src/deep/a.pb.ts"): True,
            ("gen", "gen/a.py"): False,
            ("gen", "src/gen"): True,
        }
        for (pattern, path), want in cases.items():
            with self.subTest(pattern=pattern, path=path):
                files = {".gitattributes": f"{pattern} linguist-generated\n"}
                files.update({"keep.py": BODY, path: BODY})
                got = self.dup(files).status
                self.assertEqual(got, checks.PASS if want else checks.FAIL)

    def test_an_unset_linguist_attribute_does_not_exclude(self):
        files = {
            ".gitattributes": "gen/** -linguist-generated\n",
            "a.py": BODY,
            "gen/a.py": BODY,
        }
        self.assertEqual(self.dup(files).status, checks.FAIL)

    def test_small_files_licences_and_lockfiles_are_not_duplicates(self):
        cases = {
            "empty": {"a/__init__.py": "", "b/__init__.py": ""},
            "two lines": {"a/.nvmrc": "20\n\n", "b/.nvmrc": "20\n\n"},
            "licences": {"LICENSE": BODY, "packages/x/LICENSE": BODY},
            "lockfiles": {"a/pnpm-lock.yaml": BODY, "b/pnpm-lock.yaml": BODY},
        }
        for name, files in cases.items():
            with self.subTest(name):
                self.assertEqual(self.dup(files).status, checks.PASS)

    def test_different_files_pass(self):
        files = {"a.py": BODY, "b.py": BODY.replace("total", "count")}
        self.assertEqual(self.dup(files).status, checks.PASS)

    def test_no_tracked_files_is_not_applicable(self):
        self.assertEqual(self.dup({}).status, checks.NOT_APPLICABLE)

    def test_a_binary_file_is_skipped_by_content(self):
        files = {"a.png": "", "b.png": ""}

        def reader(p: str) -> str:
            raise UnicodeDecodeError("utf-8", b"\x89", 0, 1, "invalid start byte")

        got = by_id(checks.run(checks.Repo(files, reader)))["duplicate-file"]
        self.assertEqual(got.status, checks.PASS)

    def test_an_unreadable_file_is_an_error_never_a_pass(self):
        def reader(p: str) -> str:
            raise PermissionError(p)

        got = by_id(checks.run(checks.Repo(["a.py", "b.py"], reader)))["duplicate-file"]
        self.assertEqual(got.status, checks.ERROR)
        self.assertTrue(got.partial)

    def test_a_symlink_and_a_submodule_are_not_copies(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            (root / "a.py").write_text(BODY, encoding="utf-8")
            (root / "b.py").symlink_to("a.py")
            subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
            sha = subprocess.run(
                ["git", "-C", str(root), "hash-object", "-w", "--stdin"],
                input="x",
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            subprocess.run(
                [
                    "git",
                    "-C",
                    str(root),
                    "update-index",
                    "--add",
                    "--cacheinfo",
                    f"160000,{sha},sub",
                ],
                check=True,
            )
            repo = checks.Repo.from_git(root)
            self.assertIn("b.py", repo.tracked)
            got = by_id(checks.run(repo))["duplicate-file"]
        self.assertEqual(got.status, checks.PASS, got.detail)


def load_repo_audit_fixtures():
    path = REPO_ROOT / "skills" / "engineering" / "repo-audit" / "evals" / "fixtures.py"
    spec = importlib.util.spec_from_file_location("repo_audit_fixtures", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    cast(SourceFileLoader, spec.loader).exec_module(module)
    return module


class RepoAuditDuplicateFixtureTests(unittest.TestCase):
    """#858: the planted `duplicate-file` defects hygiene-audit missed in the
    paid comparison (claude-config#270), found deterministically."""

    def test_the_planted_copies_are_found_naming_both_paths(self):
        ra = load_repo_audit_fixtures()
        planted = json.loads(
            (
                REPO_ROOT / "skills/engineering/repo-audit/evals/expectations.json"
            ).read_text()
        )["fixtures"]
        with tempfile.TemporaryDirectory() as tmp:
            names = ["single-script", "unknown-type"]
            repos = ra.generate(Path(tmp) / "fx", only=names)
            for name in names:
                with self.subTest(name):
                    live, copy = next(
                        p["paths"]
                        for p in planted[name]["planted"]
                        if p["id"] == "duplicate-file"
                    )
                    got = by_id(checks.run(checks.Repo.from_git(repos[name])))[
                        "duplicate-file"
                    ]
                    self.assertEqual(got.status, checks.FAIL)
                    self.assertEqual(
                        got.finding_keys(), [f"hygiene:duplicate-file:{copy}"]
                    )
                    self.assertIn(live, got.detail or "")
                    self.assertIn(copy, got.detail or "")


class FixtureResultTests(FixtureCase):
    """AC-06-3: the deterministic part matches expectations.json, standalone and
    composed, over every fixture."""

    def expected(self, name: str) -> dict[str, dict]:
        return {c["check_id"]: c for c in FIXTURE_EXPECTATIONS[name]["checks"]}

    def exemptions(self, name: str) -> set[str]:
        return {
            c for e in FIXTURE_EXPECTATIONS[name]["exemptions"] for c in e["checks"]
        }

    def expected_keys(self, name: str) -> list[str]:
        return sorted(
            f["key"]
            for f in FIXTURE_EXPECTATIONS[name]["findings_json"]["findings"]
            if f["check_id"] in checks.CHECK_IDS
        )

    def all_pass_table(self, repo: checks.Repo) -> dict[str, str]:
        return {
            c: checks.PASS
            for cmds in checks.documented_gates(repo).values()
            for c in cmds
        }

    def test_the_expected_gate_wiring_findings_carry_the_fixed_severity(self):
        severities = {
            f["severity"]
            for fx in FIXTURE_EXPECTATIONS.values()
            for f in fx["findings_json"]["findings"]
            if f["check_id"] == "ci-gate-wiring"
        }
        self.assertEqual(severities, {checks.GATE_WIRING_SEVERITY})

    def test_the_deterministic_checks_are_a_subset_of_the_catalog(self):
        self.assertTrue(set(checks.CHECK_IDS) <= set(CATALOG))
        self.assertEqual(
            sorted(set(CATALOG) - set(checks.CHECK_IDS)),
            ["agent-instructions", "docs-command-drift", "onboarding"],
        )

    def test_standalone_results_match_the_expected_statuses_reasons_and_keys(self):
        for name in fixtures.FIXTURES:
            with self.subTest(name):
                results = checks.run(self.repo(name))
                self.assertEqual([r.check_id for r in results], list(checks.CHECK_IDS))
                self.assertEqual(checks.finding_keys(results), self.expected_keys(name))
                expected = self.expected(name)
                for r in results:
                    want = expected[r.check_id]
                    if r.model_reads:
                        # Outside the parser's subset: the model reads the file and
                        # decides, so only the fixture's workflow must say why.
                        self.assertTrue(
                            any(
                                not w["in_subset"]
                                for w in FIXTURE_EXPECTATIONS[name]["workflows"]
                            )
                        )
                        self.assertEqual(r.status, checks.NOT_ASSESSED)
                        continue
                    with self.subTest(name=name, check=r.check_id):
                        self.assertEqual(r.status, want["status"])
                        if (
                            r.check_id == "workflow-parse"
                            and r.status == checks.NOT_ASSESSED
                        ):
                            self.assertTrue((r.reason or "").startswith("not parsed"))
                        elif not (
                            r.check_id == "ci-tests-wired"
                            and r.status == checks.NOT_APPLICABLE
                            and not (r.reason or "").startswith("exempt")
                        ):
                            # (the other no-CI reasons carry the model's "tiny userscript" judgement)
                            self.assertEqual(r.reason, want["reason"])

    def test_declared_exemptions_are_those_the_expectations_name(self):
        for name in fixtures.FIXTURES:
            with self.subTest(name):
                self.assertEqual(
                    set(checks.declared_exemptions(self.repo(name))),
                    self.exemptions(name),
                )

    def test_composed_run_differs_only_in_the_gate_rows_the_table_settles(self):
        for name in fixtures.FIXTURES:
            repo = self.repo(name)
            alone = by_id(checks.run(repo))
            composed = by_id(checks.run(repo, gate_table=self.all_pass_table(repo)))
            with self.subTest(name):
                self.assertEqual(
                    sorted(k for r in alone.values() for k in r.finding_keys()),
                    sorted(k for r in composed.values() for k in r.finding_keys()),
                )
                for check_id, before in alone.items():
                    after = composed[check_id]
                    if check_id == "gate-rows" and before.status == checks.NOT_ASSESSED:
                        self.assertEqual(before.reason, checks.GATE_REASON)
                        self.assertEqual(after.status, checks.PASS)
                    else:
                        self.assertEqual(
                            (after.status, after.reason, after.finding_keys()),
                            (before.status, before.reason, before.finding_keys()),
                        )

    def test_a_failing_gate_in_the_table_adds_one_gate_rows_key(self):
        repo = self.repo("ts-workspace")
        table = self.all_pass_table(repo)
        table["pnpm lint"] = checks.FAIL
        got = by_id(checks.run(repo, gate_table=table))["gate-rows"]
        self.assertEqual(got.status, checks.FAIL)
        self.assertEqual(got.finding_keys(), ["hygiene:gate-rows:CLAUDE.md"])

    def test_a_gate_with_no_row_in_the_table_stays_not_assessed(self):
        repo = self.repo("ts-workspace")
        table = self.all_pass_table(repo)
        table.pop("pnpm lint")
        got = by_id(checks.run(repo, gate_table=table))["gate-rows"]
        self.assertEqual(got.status, checks.NOT_ASSESSED)
        self.assertTrue((got.reason or "").startswith(checks.GATE_REASON))
        self.assertIn("pnpm lint", got.reason or "")

    def test_the_documented_gates_include_the_focused_command(self):
        gates = checks.documented_gates(self.repo("ts-workspace"))
        self.assertEqual(
            gates["CLAUDE.md"],
            ["pnpm test", "pnpm lint", "pnpm format:check", "pnpm -F @acme/core test"],
        )

    def test_the_check_reads_the_repo_and_changes_nothing(self):
        for name in ("ts-workspace", "rust-proxy"):
            repo_path = self.repos[name]
            before = subprocess.run(
                ["git", "-C", str(repo_path), "status", "--porcelain", "--ignored"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout
            checks.run(checks.Repo.from_git(repo_path))
            after = subprocess.run(
                ["git", "-C", str(repo_path), "status", "--porcelain", "--ignored"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout
            self.assertEqual(before, after)
            self.assertEqual(before, "")


class FailureTests(unittest.TestCase):
    """AC-06-4: nothing that failed to run is a pass."""

    def checklist(self) -> str:
        return (
            "| id | requirement | applies to | check | source |\n"
            "| --- | --- | --- | --- | --- |\n"
            "| fmt | Formatter runs in CI | all | `ls` | docs |\n"
            "| lock | A lockfile is committed | Node | `ls` | docs |\n"
        )

    def fleet(self, **kwargs: Any):
        base = {"ownership": "pass", "checklist": self.checklist(), "commit": "a" * 40}
        return checks.fleet_standards(checks.FleetInput(**{**base, **kwargs}))

    def test_an_unreadable_checklist_is_not_assessed_with_a_reason_and_the_run_is_partial(
        self,
    ):
        for label, kwargs in (
            (
                "not read",
                {"checklist": None, "read_error": "api refused and no local copy"},
            ),
            ("no table", {"checklist": "# standards\n\nno table here\n"}),
            (
                "missing column",
                {"checklist": "| id | requirement |\n| - | - |\n| a | b |\n"},
            ),
            ("no commit", {"commit": None}),
        ):
            with self.subTest(label):
                got = self.fleet(**kwargs)
                self.assertEqual(got.status, checks.NOT_ASSESSED)
                self.assertTrue((got.reason or "").startswith("checklist unreadable"))
                self.assertTrue(got.partial)
                self.assertEqual(checks.run_state([got]), "partial")
        self.assertIn(
            "api refused",
            self.fleet(checklist=None, read_error="api refused").reason or "",
        )

    def test_a_missing_remote_or_a_foreign_repo_leaves_the_run_complete(self):
        no_remote = checks.fleet_standards(checks.FleetInput(ownership="no-remote"))
        self.assertEqual(
            (no_remote.status, no_remote.reason),
            (checks.NOT_ASSESSED, "Needs X: a remote"),
        )
        foreign = checks.fleet_standards(checks.FleetInput(ownership="fail"))
        self.assertEqual(foreign.status, checks.NOT_APPLICABLE)
        for got in (no_remote, foreign):
            self.assertEqual(checks.run_state([got]), "complete")

    def test_readable_checklist_rows_not_yet_run_never_pass(self):
        got = self.fleet()
        self.assertEqual(got.status, checks.NOT_ASSESSED)
        self.assertTrue(got.partial)

    def test_row_results_settle_the_section(self):
        cases = (
            ({"fmt": "pass", "lock": "not-applicable"}, checks.PASS, []),
            (
                {"fmt": "fail", "lock": "pass"},
                checks.FAIL,
                ["hygiene:fleet-standards:fmt"],
            ),
            ({"fmt": "pass", "lock": "not-assessed"}, checks.NOT_ASSESSED, []),
            ({"fmt": "pass"}, checks.NOT_ASSESSED, []),
            ({"fmt": "pass", "lock": "error"}, checks.ERROR, []),
        )
        for rows, want, keys in cases:
            with self.subTest(rows):
                got = self.fleet(row_results=rows)
                self.assertEqual(got.status, want)
                self.assertEqual(got.finding_keys(), keys)
                self.assertEqual(
                    checks.run_state([got, checks.CheckResult("other", checks.PASS)]),
                    "complete" if want in (checks.PASS, checks.FAIL) else "partial",
                )

    def test_an_unknown_row_status_is_an_error(self):
        results = checks.run(
            checks.Repo.from_files({}, has_remote=True),
            fleet=checks.FleetInput(
                ownership="pass",
                checklist=self.checklist(),
                commit="a" * 40,
                row_results={"fmt": "ok", "lock": "pass"},
            ),
        )
        self.assertEqual(by_id(results)["fleet-standards"].status, checks.ERROR)

    def test_the_ownership_test_not_run_is_not_assessed_and_partial(self):
        got = by_id(checks.run(checks.Repo.from_files({}, has_remote=True)))[
            "fleet-standards"
        ]
        self.assertEqual(got.status, checks.NOT_ASSESSED)
        self.assertTrue(got.partial)

    def test_an_unreadable_workflow_file_is_an_error_never_a_pass(self):
        files = workflow(job("build", "pnpm test"), GATE.format(needs="[build]"))
        path = ".github/workflows/ci.yml"

        def reader(p: str) -> str:
            if p == path:
                raise PermissionError(p)
            return files[p]

        results = by_id(checks.run(checks.Repo([path], reader)))
        for check_id in ("ci-tests-wired", "ci-gate-wiring", "workflow-parse"):
            with self.subTest(check_id):
                self.assertEqual(results[check_id].status, checks.ERROR)
                self.assertIn("PermissionError", results[check_id].reason or "")
                self.assertTrue(results[check_id].partial)
        self.assertEqual(checks.run_state(results.values()), "partial")

    def test_a_missing_helper_is_an_error_not_a_pass(self):
        files = workflow(job("build", "pnpm test"))
        with tempfile.TemporaryDirectory() as empty:
            results = checks.run(checks.Repo.from_files(files), skill_dir=empty)
        got = by_id(results)
        for check_id in ("ci-tests-wired", "ci-gate-wiring", "workflow-parse"):
            with self.subTest(check_id):
                self.assertEqual(got[check_id].status, checks.ERROR)
                self.assertIn("${CLAUDE_SKILL_DIR}/shared", got[check_id].reason or "")
        self.assertEqual(got["lockfile"].status, checks.NOT_APPLICABLE)

    def test_a_malformed_manifest_is_an_error_not_a_pass(self):
        self.assertEqual(
            result_for({"package.json": "{not json"}, "lockfile").status, checks.ERROR
        )

    def test_an_invalid_gate_status_is_an_error_not_a_pass(self):
        files = {"CLAUDE.md": "# x\n\n## Gates\n\n- `make test`\n"}
        got = result_for(files, "gate-rows", gate_table={"make test": "green"})
        self.assertEqual(got.status, checks.ERROR)

    def test_a_gate_that_errored_in_test_audit_is_an_error(self):
        files = {"CLAUDE.md": "# x\n\n## Gates\n\n- `make test`\n"}
        got = result_for(files, "gate-rows", gate_table={"make test": checks.ERROR})
        self.assertEqual(got.status, checks.ERROR)

    def test_a_directory_that_is_not_a_repo_fails_every_check(self):
        with tempfile.TemporaryDirectory() as plain:
            done = subprocess.run(
                [sys.executable, "-B", str(HERE / "checks.py"), plain],
                capture_output=True,
                text=True,
                check=True,
            )
        report = json.loads(done.stdout)
        self.assertEqual(report["run_state"], "failed")
        self.assertEqual({c["status"] for c in report["checks"]}, {"error"})

    def test_an_unreadable_gate_table_file_is_an_error_not_a_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixtures.generate(Path(tmp) / "fx", only=["clean"])
            done = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(HERE / "checks.py"),
                    str(Path(tmp) / "fx" / "clean"),
                    "--gate-table",
                    str(Path(tmp) / "missing.json"),
                ],
                capture_output=True,
                text=True,
                check=True,
            )
        report = json.loads(done.stdout)
        self.assertNotIn("pass", {c["status"] for c in report["checks"]})
        self.assertEqual(report["run_state"], "failed")

    def test_a_workflow_outside_the_subset_does_not_make_the_run_partial(self):
        files = {
            ".github/workflows/ci.yml": CI_HEADER + "  a:\n    runs-on: &r ubuntu\n"
        }
        results = checks.run(checks.Repo.from_files(files))
        self.assertEqual(checks.run_state(results), "complete")
        self.assertTrue(by_id(results)["ci-tests-wired"].model_reads)


class StatusVocabularyTests(unittest.TestCase):
    def test_statuses_match_the_shared_status_module(self):
        self.assertEqual(checks.STATUSES, status.CHECK_STATUSES)
        for value in checks.STATUSES:
            status.validate_check_status(value)

    def test_a_status_outside_the_vocabulary_raises(self):
        with self.assertRaises(ValueError):
            checks.CheckResult("x", "green")

    def test_run_states_are_known(self):
        for results in ([], [checks.CheckResult("x", checks.ERROR)]):
            status.validate_run_state(checks.run_state(results))


class InstalledSkillTests(FixtureCase):
    """The skill folder copied alone, checkout absent: the helper resolves
    through ${CLAUDE_SKILL_DIR}/shared."""

    def test_checks_run_from_a_copied_skill_folder(self):
        installed = self.root / "installed" / "hygiene-audit"
        installed.mkdir(parents=True)
        shutil.copy(HERE / "checks.py", installed / "checks.py")
        shutil.copytree(HERE / "shared", installed / "shared")
        env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        env["CLAUDE_SKILL_DIR"] = str(installed)
        done = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(installed / "checks.py"),
                str(self.repos["ts-workspace"]),
            ],
            capture_output=True,
            text=True,
            check=False,
            cwd=self.root,
            env=env,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        report = json.loads(done.stdout)
        self.assertEqual(
            report["keys"],
            [
                "hygiene:ci-gate-wiring:.github/workflows/ci.yml",
                "hygiene:ci-tests-wired:.github/workflows/ci.yml",
            ],
        )
        self.assertEqual(report["run_state"], "complete")

    def test_the_cli_reads_the_rulesets_required_checks_from_repeated_gate_jobs(self):
        repo = self.root / "two-check"
        files = workflow(job("build", "pnpm test"), GATE.format(needs="[build]"))
        files[".github/workflows/format.yml"] = FORMAT_WORKFLOW
        for path, text in files.items():
            (repo / path).parent.mkdir(parents=True, exist_ok=True)
            (repo / path).write_text(text)
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True)

        def gate_wiring(*flags: str) -> dict[str, Any]:
            done = subprocess.run(
                [sys.executable, "-B", str(HERE / "checks.py"), str(repo), *flags],
                capture_output=True,
                text=True,
                check=True,
            )
            return {c["check_id"]: c for c in json.loads(done.stdout)["checks"]}[
                "ci-gate-wiring"
            ]

        self.assertEqual(gate_wiring()["status"], "not-assessed")
        self.assertEqual(
            gate_wiring("--gate-job", "ci-ok", "--gate-job", "format")["status"], "pass"
        )
        got = gate_wiring("--gate-job", "ci-ok")
        self.assertEqual(got["status"], "fail")
        self.assertEqual(got["severity"], "med")

    def test_the_cli_takes_a_gate_table_and_the_fleet_input(self):
        table = self.root / "table.json"
        table.write_text(
            json.dumps(
                {
                    "pnpm test": "pass",
                    "pnpm lint": "pass",
                    "pnpm format:check": "pass",
                    "pnpm -F @acme/core test": "pass",
                }
            )
        )
        fleet = self.root / "fleet.json"
        fleet.write_text(
            json.dumps(
                {"ownership": "pass", "checklist": None, "read_error": "offline"}
            )
        )
        done = subprocess.run(
            [
                sys.executable,
                "-B",
                str(HERE / "checks.py"),
                str(self.repos["ts-workspace"]),
                "--gate-table",
                str(table),
                "--fleet",
                str(fleet),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        report = {c["check_id"]: c for c in json.loads(done.stdout)["checks"]}
        self.assertEqual(report["gate-rows"]["status"], "pass")
        self.assertEqual(report["fleet-standards"]["status"], "not-assessed")
        self.assertIn("offline", report["fleet-standards"]["reason"])
        self.assertEqual(json.loads(done.stdout)["run_state"], "partial")


class PlaybookDocTests(unittest.TestCase):
    """The prose stays in step with the code and the catalog."""

    def setUp(self):
        self.playbook = (HERE / "playbook.md").read_text()
        self.skill = (HERE / "SKILL.md").read_text()

    def test_every_catalog_check_has_a_playbook_section(self):
        headings = set(re.findall(r"(?m)^### `([\w-]+)`", self.playbook))
        self.assertEqual(headings, set(CATALOG))

    def test_the_gate_reason_the_expectations_use_is_in_the_playbook(self):
        self.assertIn(checks.GATE_REASON, self.playbook)

    def test_skill_frontmatter_is_user_invoked(self):
        front = self.skill.split("---")[1]
        self.assertIn("name: hygiene-audit", front)
        self.assertIn("disable-model-invocation: true", front)
        self.assertIn("description:", front)

    def test_helpers_resolve_through_the_skill_dir_only(self):
        for text in (self.skill, self.playbook):
            self.assertNotIn("CLAUDE_PLUGIN_ROOT", text)
            self.assertNotRegex(text, r"/Users/|/home/\w")
        self.assertIn("${CLAUDE_SKILL_DIR}/shared", self.playbook)

    def test_the_skill_names_the_scripts_it_runs(self):
        self.assertIn("checks.py", self.playbook)
        self.assertTrue((HERE / "checks.py").is_file())


# ------------------------------------------------------------ verdict gate (#851)

VERDICT_GATE = status
GATE_AREAS = ("repo-hygiene", "agent-readiness", "feature-completeness")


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
        self.assertIn('shared/status.py" check-verdicts --require-planned', playbook)
        self.assertIn("--judged", playbook)


class PlannedMethodsTests(unittest.TestCase):
    """Planned methods come from the code's catalogue plus the model's `--judged`
    results; an area with most of them skipped carries a Not-assessed reason."""

    def results(self, **states: str) -> list[checks.CheckResult]:
        ids = [c for c in checks.AREA_OF if c not in checks.MODEL_CHECK_IDS]
        return [
            checks.CheckResult(c, states.get(c.replace("-", "_"), "pass"), "no tool")
            for c in ids
        ]

    def judged(self, **states: str) -> list[dict[str, Any]]:
        return [
            {
                "check_id": c,
                "status": states.get(c.replace("-", "_"), "pass"),
                "reason": checks.NA_REASONS[c][0]
                if states.get(c.replace("-", "_")) == "not-applicable"
                else "no tool",
            }
            for c in checks.MODEL_CHECK_IDS
        ]

    def area(self, results, judged, name: str) -> dict[str, Any]:
        cover = checks.area_coverage(results, judged)
        return next(a for a in cover if a["area"] == name)

    def test_a_model_check_with_no_entry_is_planned_and_skipped(self):
        cover = self.area(self.results(), None, "feature-completeness")
        self.assertEqual(cover["planned_methods"], ["docs-command-drift"])
        self.assertEqual(
            cover["skipped_methods"],
            [{"method": "docs-command-drift", "reason": checks.NO_JUDGMENT}],
        )
        self.assertTrue(cover["mostly_skipped"])
        self.assertEqual(
            cover["not_assessed_reason"],
            f"1 of 1 planned methods not run: {checks.NO_JUDGMENT}",
        )

    def test_a_tie_passes_and_a_majority_does_not(self):
        both = self.area(
            self.results(gate_rows="not-assessed"),
            self.judged(agent_instructions="not-assessed"),
            "agent-readiness",
        )
        self.assertTrue(both["mostly_skipped"])
        self.assertEqual(
            both["not_assessed_reason"], "2 of 2 planned methods not run: no tool"
        )
        one = self.area(
            self.results(gate_rows="not-assessed"), self.judged(), "agent-readiness"
        )
        self.assertFalse(one["mostly_skipped"])
        self.assertIsNone(one["not_assessed_reason"])

    def test_skipping_exactly_the_primaries_leaves_the_area_not_assessed(self):
        # workflow-parse and lockfile do not apply, so the planned primaries are
        # ci-tests-wired and duplicate-file; 2 of 5 planned skipped is no majority.
        results = self.results(
            ci_tests_wired="not-assessed",
            duplicate_file="not-assessed",
            workflow_parse="not-applicable",
            lockfile="not-applicable",
        )
        cover = self.area(results, self.judged(), "repo-hygiene")
        self.assertEqual(len(cover["planned_methods"]), 5)
        self.assertEqual(cover["primary_methods"], ["ci-tests-wired", "duplicate-file"])
        self.assertTrue(cover["mostly_skipped"])
        self.assertEqual(
            cover["not_assessed_reason"],
            "primary method(s) not run: ci-tests-wired, duplicate-file: no tool",
        )
        # One primary running keeps the area assessed.
        results = self.results(
            ci_tests_wired="not-assessed",
            workflow_parse="not-applicable",
            lockfile="not-applicable",
        )
        self.assertFalse(
            self.area(results, self.judged(), "repo-hygiene")["mostly_skipped"]
        )

    def test_an_area_with_no_planned_primary_makes_every_planned_method_primary(self):
        results = self.results(
            ci_tests_wired="not-applicable",
            workflow_parse="not-applicable",
            lockfile="not-applicable",
            duplicate_file="not-applicable",
        )
        cover = self.area(results, self.judged(), "repo-hygiene")
        self.assertEqual(cover["primary_methods"], cover["planned_methods"])
        self.assertTrue(cover["primary_methods"])

    def test_the_judged_input_cannot_set_primaries(self):
        judged = self.judged()
        judged[0]["primary_methods"] = ["onboarding"]
        before = self.area(self.results(), self.judged(), "repo-hygiene")
        after = self.area(self.results(), judged, "repo-hygiene")
        self.assertEqual(before["primary_methods"], after["primary_methods"])

    def test_each_expectations_primaries_follow_the_codes_rule(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            for cover in exp["findings_json"]["coverage"]:
                with self.subTest(fixture=name, area=cover["area"]):
                    planned = cover["planned_methods"]
                    want = [m for m in checks.PRIMARY_OF[cover["area"]] if m in planned]
                    self.assertEqual(cover["primary_methods"], want or planned)

    def test_a_not_applicable_row_is_in_neither_list(self):
        cover = self.area(
            self.results(gate_rows="not-applicable"),
            self.judged(agent_instructions="not-applicable"),
            "agent-readiness",
        )
        self.assertEqual(cover["planned_methods"], [])
        self.assertEqual(cover["skipped_methods"], [])
        self.assertFalse(cover["mostly_skipped"])

    def test_a_judged_gap_or_not_applicable_result_needs_a_reason_the_code_allows(self):
        for check in checks.MODEL_CHECK_IDS:
            allowed = checks.NA_REASONS.get(check, ())
            for status in ("not-assessed", "error", "blocked"):
                for reason in (None, "", "  "):
                    with (
                        self.subTest(check=check, status=status, reason=reason),
                        self.assertRaises(ValueError),
                    ):
                        checks.judged_rows(
                            [
                                {
                                    "check_id": check,
                                    "status": status,
                                    "reason": reason,
                                }
                            ]
                        )
            for reason in (None, "", "not exercised", "no x"):
                with (
                    self.subTest(check=check, status="not-applicable", reason=reason),
                    self.assertRaises(ValueError),
                ):
                    checks.judged_rows(
                        [
                            {
                                "check_id": check,
                                "status": "not-applicable",
                                "reason": reason,
                            }
                        ]
                    )
            for reason in allowed:
                with self.subTest(check=check, allowed=reason):
                    rows = checks.judged_rows(
                        [
                            {
                                "check_id": check,
                                "status": "not-applicable",
                                "reason": reason,
                            }
                        ]
                    )
                    self.assertIn(
                        ("not-applicable", reason), [(r.status, r.reason) for r in rows]
                    )
            with self.subTest(check=check, status="pass"):
                checks.judged_rows(
                    [{"check_id": check, "status": "pass", "reason": None}]
                )

    def test_unknown_duplicate_and_malformed_judged_entries_are_refused(self):
        bad = [
            [{"check_id": "lockfile", "status": "pass"}],
            [{"check_id": "nope", "status": "pass"}],
            self.judged()[:1] * 2,
            [{"check_id": "onboarding", "status": "green"}],
            {"check_id": "onboarding"},
            ["onboarding"],
        ]
        for raw in bad:
            with self.subTest(raw=raw), self.assertRaises((ValueError, TypeError)):
                checks.judged_rows(raw)

    def test_the_printed_coverage_passes_the_strict_gate(self):
        cases = {
            "all passing": (self.results(), self.judged()),
            "no judged results": (self.results(), None),
            "checks erroring": (
                self.results(gate_rows="error", fleet_standards="error"),
                self.judged(onboarding="error"),
            ),
        }
        for label, (results, judged) in cases.items():
            with self.subTest(label):
                for cover in checks.area_coverage(results, judged):
                    verdict = (
                        "not_assessed"
                        if cover["mostly_skipped"] or not cover["planned_methods"]
                        else "ready"
                    )
                    reason = cover["not_assessed_reason"] or (
                        "Not applicable" if verdict == "not_assessed" else None
                    )
                    doc = {
                        "scorecard": {
                            "areas": [
                                {
                                    "area": cover["area"],
                                    "applies": bool(cover["planned_methods"]),
                                    "verdict": verdict,
                                    "not_assessed_reason": reason,
                                }
                            ],
                            "packages": [],
                        },
                        "coverage": [
                            {
                                "area": cover["area"],
                                "read": True,
                                "ran": False,
                                "measured": False,
                                "browsed": False,
                                "not_assessed_reason": reason,
                                "planned_methods": cover["planned_methods"],
                                "primary_methods": cover["primary_methods"],
                                "skipped_methods": cover["skipped_methods"],
                            }
                        ],
                    }
                    self.assertEqual(
                        VERDICT_GATE.verdict_problems(doc, require_planned=True), []
                    )

    def test_the_code_areas_are_the_expectations_areas(self):
        self.assertEqual(checks.AREA_OF, {k: v["area"] for k, v in CATALOG.items()})
        self.assertEqual(sorted(checks.AREAS), sorted(set(checks.AREA_OF.values())))

    def test_the_cli_takes_judged_results(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        repo = tmp / "repo"
        repo.mkdir()
        for args in (
            ["init", "-q"],
            ["config", "user.email", "t@example.com"],
            ["config", "user.name", "t"],
        ):
            subprocess.run(["git", "-C", str(repo), *args], check=True)
        (repo / "a.txt").write_text("hello\n")
        subprocess.run(["git", "-C", str(repo), "add", "a.txt"], check=True)
        subprocess.run(["git", "-C", str(repo), "commit", "-qm", "x"], check=True)
        judged = tmp / "judged.json"
        judged.write_text(json.dumps(self.judged(agent_instructions="not-applicable")))
        done = subprocess.run(
            [sys.executable, "-B", str(HERE / "checks.py"), str(repo), "--judged", str(judged)],
            capture_output=True, text=True, check=False,
        )  # fmt: skip
        self.assertEqual(done.returncode, 0, done.stderr)
        cover = {c["area"]: c for c in json.loads(done.stdout)["coverage"]}
        self.assertIn("onboarding", cover["repo-hygiene"]["planned_methods"])
        self.assertNotIn(
            "agent-instructions", cover["agent-readiness"]["planned_methods"]
        )


if __name__ == "__main__":
    unittest.main()
