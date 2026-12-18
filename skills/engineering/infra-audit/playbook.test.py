"""Self-tests for the infra-audit playbook's deterministic checks (checks.py).

Runs the checks over the #756 fixtures and over small inline repos, without a
model, a scanner or the network, and holds the playbook to what the fixtures and
expectations.json say: the statuses and finding keys for every check checks.py
owns, the CIS version gate, the live rows staying `not-assessed` with the
collector reason, and a scanner that failed or is absent never mapping to `pass`.
It also holds the skill folder to the prohibitions (no apply, import, refresh,
plan, state access, restart, live restore, Docker socket mount or host-level
Docker Bench in a command the skill runs) and the outputs to the shared scrub.

Needs only the standard library and git. No model call, no network, no scanner.

Run: python3 -B skills/engineering/infra-audit/playbook.test.py
"""

from __future__ import annotations

import ast
import contextlib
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
from typing import Any, ClassVar, cast
from unittest import mock

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[2]
SCRUB = REPO_ROOT / "shared" / "audit" / "scrub.py"
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "evals"))
import checks
import fixtures


def load_status():
    path = HERE / "shared" / "status.py"
    spec = importlib.util.spec_from_file_location("infra_test_status", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    cast(SourceFileLoader, spec.loader).exec_module(module)
    return module


status = load_status()


def load_validator():
    path = HERE / "shared" / "migrate_findings.py"
    spec = importlib.util.spec_from_file_location("infra_test_migrate", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    cast(SourceFileLoader, spec.loader).exec_module(module)
    return module


migrate_findings = load_validator()
EXPECTATIONS = json.loads((HERE / "evals" / "expectations.json").read_text())
CATALOG = EXPECTATIONS["checks"]
FIXTURE_EXPECTATIONS = EXPECTATIONS["fixtures"]
COLLECTOR_REASON = EXPECTATIONS["collector_reason"]
BENCHMARK = ("1.6.0", EXPECTATIONS["cis"]["benchmarks"]["1.6.0"]["docker_major"])
CIS_ROWS = {"5.13": "read_only"}
DOCS = ("SKILL.md", "playbook.md")

VALID_TOFU = checks.map_tofu_validate(0, 0, '{"valid": true, "error_count": 0}')

COMPOSE_RELAY = """\
services:
  relay:
    image: acme/relay:1
    privileged: true
    network_mode: host
"""


def by_id(results: list[checks.CheckResult]) -> dict[str, checks.CheckResult]:
    return {r.check_id: r for r in results}


def result_for(files: dict[str, str], check_id: str, **kwargs: Any):
    return by_id(checks.run(checks.Repo.from_files(files), **kwargs))[check_id]


def git_status(repo: Path) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain", "--ignored"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout


class FixtureCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.repos = fixtures.generate(cls.root / "fx")

    def repo(self, name: str) -> checks.Repo:
        return checks.Repo.from_git(self.repos[name])

    def expected(self, name: str) -> dict[str, dict]:
        return {c["check_id"]: c for c in FIXTURE_EXPECTATIONS[name]["checks"]}

    def run_checks(self, name: str, **kwargs: Any) -> list[checks.CheckResult]:
        return checks.run(
            self.repo(name), benchmark=BENCHMARK, cis_rows=CIS_ROWS, **kwargs
        )


class FixtureResultTests(FixtureCase):
    """AC-07-2 and AC-07-3 over the fixtures: every check checks.py owns matches
    expectations.json."""

    def test_the_checks_are_the_catalog(self):
        self.assertEqual(
            sorted([*checks.CHECK_IDS, *checks.MODEL_CHECK_IDS]), sorted(CATALOG)
        )
        self.assertEqual({v["area"] for v in CATALOG.values()}, {checks.AREA})
        self.assertEqual(
            sorted(checks.COLLECTOR_CHECKS),
            sorted(c for c, v in CATALOG.items() if v.get("needs_collector")),
        )
        self.assertEqual(checks.COLLECTOR_REASON, COLLECTOR_REASON)

    def test_static_results_match_the_expected_statuses_reasons_and_keys(self):
        for name in fixtures.FIXTURES:
            results = self.run_checks(name)
            self.assertEqual([r.check_id for r in results], list(checks.CHECK_IDS))
            expected_keys = sorted(
                f["key"]
                for f in FIXTURE_EXPECTATIONS[name]["findings_json"]["findings"]
            )
            self.assertEqual(checks.finding_keys(results), expected_keys, name)
            for r in results:
                want = self.expected(name)[r.check_id]
                with self.subTest(fixture=name, check=r.check_id):
                    if r.check_id == "iac-validate" and want["status"] == "pass":
                        # A static run does not run `tofu`: the pass is the
                        # sandboxed result (next test), never a static default.
                        self.assertEqual(r.status, checks.NOT_ASSESSED)
                        self.assertEqual(r.reason, checks.SANDBOX_REASON)
                        continue
                    self.assertEqual(r.status, want["status"])
                    self.assertEqual(r.reason, want["reason"])

    def test_a_sandboxed_validate_pass_is_the_expected_pass_and_drift_stays_open(self):
        results = by_id(
            self.run_checks("iac-no-collector", mode="sandboxed", tofu=VALID_TOFU)
        )
        want = self.expected("iac-no-collector")
        self.assertEqual(results["iac-validate"].status, want["iac-validate"]["status"])
        self.assertEqual(results["iac-validate"].mode, "sandboxed")
        # Two separate results: validate passing says nothing about drift.
        self.assertEqual(results["iac-drift"].status, checks.NOT_ASSESSED)
        self.assertEqual(results["iac-drift"].reason, COLLECTOR_REASON)

    def test_every_check_states_its_mode(self):
        for name in fixtures.FIXTURES:
            for r in self.run_checks(name):
                with self.subTest(fixture=name, check=r.check_id):
                    if r.check_id in (
                        "service-privilege",
                        "cis-docker",
                    ) and r.status in (
                        checks.PASS,
                        checks.FAIL,
                    ):
                        self.assertEqual(r.mode, "static")
                    elif r.status == checks.NOT_ASSESSED:
                        self.assertIsNone(r.mode)

    def test_the_collector_rows_are_never_pass_or_fail(self):
        seen = set()
        for name in fixtures.FIXTURES:
            for mode in checks.MODES:
                for r in self.run_checks(name, mode=mode):
                    if r.check_id in checks.COLLECTOR_CHECKS:
                        seen.add(r.status)
                        self.assertIn(
                            r.status, (checks.NOT_ASSESSED, checks.NOT_APPLICABLE)
                        )
                        if r.status == checks.NOT_ASSESSED:
                            self.assertEqual(r.reason, COLLECTOR_REASON)
        self.assertEqual(seen, {checks.NOT_ASSESSED, checks.NOT_APPLICABLE})

    def test_cis_rows_and_their_version_gate_match_the_expectations(self):
        for name in fixtures.FIXTURES:
            exp = FIXTURE_EXPECTATIONS[name]
            row = by_id(self.run_checks(name))["cis-docker"]
            with self.subTest(name):
                self.assertEqual(row.rows, exp["cis_rows"] if row.rows else [])
                declared = checks.declared_docker_versions(self.repo(name))
                self.assertEqual(
                    declared, [exp["declared_docker"]] if exp["declared_docker"] else []
                )
                if any(c["applied"] for c in exp["cis_rows"]):
                    self.assertEqual(row.rows, exp["cis_rows"])
                    self.assertIn("1.6.0", row.detail or "")
                    self.assertIn(exp["declared_docker"], row.detail or "")

    def test_the_scanner_inputs_are_those_the_expectations_declare(self):
        for name in fixtures.FIXTURES:
            self.assertEqual(
                checks.scanner_inputs(self.repo(name)),
                FIXTURE_EXPECTATIONS[name]["scanner_inputs"],
                name,
            )

    def test_the_check_reads_the_repo_and_changes_nothing(self):
        for name in ("compose-privileged", "iac-no-collector"):
            before = git_status(self.repos[name])
            checks.run(self.repo(name), mode="sandboxed", tofu=VALID_TOFU)
            self.assertEqual(git_status(self.repos[name]), before)
            self.assertEqual(before, "")

    def test_the_cli_output_matches_and_leaks_no_path(self):
        done = subprocess.run(
            [
                sys.executable,
                "-B",
                str(HERE / "checks.py"),
                str(self.repos["cis-matching"]),
                "--cis-benchmark",
                "1.6.0:23",
                "--cis-row",
                "5.13=read_only",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        report = json.loads(done.stdout)
        self.assertEqual(report["keys"], ["infra:cis-docker:docker-compose.yml"])
        # The trivy row has no result: the run was due to complete it.
        self.assertEqual(report["run_state"], "partial")
        self.assertNotIn(str(self.root), done.stdout)
        self.assertEqual([s["tool"] for s in report["scanners"]], ["trivy config"])
        # No scanner result was supplied, so the row is not a pass.
        self.assertEqual(report["scanners"][0]["status"], checks.NOT_ASSESSED)


class OfflineTests(FixtureCase):
    """AC-07-1: static mode runs with no network and starts nothing but `git
    ls-files`; the module needs only the standard library."""

    def test_the_checks_run_with_the_network_closed_and_only_git_started(self):
        started: list[list[str]] = []
        real_run = subprocess.run

        def only_git(cmd, *args, **kwargs):
            started.append(list(cmd))
            self.assertEqual(cmd[0], "git")
            self.assertIn("ls-files", cmd)
            return real_run(cmd, *args, **kwargs)

        def no_network(*args, **kwargs):
            raise AssertionError("a static check used the network")

        patches = [
            mock.patch.object(socket.socket, "connect", no_network),
            mock.patch.object(socket, "getaddrinfo", no_network),
            mock.patch.object(socket, "create_connection", no_network),
            mock.patch.object(subprocess, "run", only_git),
        ]
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            for name in fixtures.FIXTURES:
                results = self.run_checks(name)
                expected = self.expected(name)
                for r in results:
                    if (
                        r.check_id == "iac-validate"
                        and expected["iac-validate"]["status"] == "pass"
                    ):
                        continue
                    self.assertEqual(
                        r.status, expected[r.check_id]["status"], (name, r.check_id)
                    )
        self.assertEqual(len(started), len(fixtures.FIXTURES))

    def test_the_module_imports_only_the_standard_library(self):
        allowed = {
            "__future__", "argparse", "fnmatch", "importlib", "json", "os", "re",
            "subprocess", "sys", "collections", "dataclasses", "pathlib", "types",
            "typing",
        }  # fmt: skip
        tree = ast.parse((HERE / "checks.py").read_text())
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                names.add((node.module or "").split(".")[0])
        self.assertLessEqual(names, allowed)
        self.assertNotIn("socket", names)


class ServicePrivilegeTests(unittest.TestCase):
    """AC-07-2 on minimal inline repos."""

    def test_an_undocumented_privileged_host_network_service_fails_on_its_file(self):
        got = result_for({"docker-compose.yml": COMPOSE_RELAY}, "service-privilege")
        self.assertEqual(got.status, checks.FAIL)
        self.assertEqual(
            got.finding_keys(), ["infra:service-privilege:docker-compose.yml"]
        )
        self.assertIn("privileged: true", got.detail or "")

    def test_a_doc_naming_the_service_and_every_setting_justifies_it(self):
        files = {
            "docker-compose.yml": COMPOSE_RELAY,
            "docs/privileges.md": "## relay\n- `privileged: true`: tun device\n- `network_mode: host`: host nics\n",
        }
        got = result_for(files, "service-privilege")
        self.assertEqual(got.status, checks.PASS)
        self.assertIn("docs/privileges.md", got.detail or "")

    def test_a_doc_that_leaves_a_setting_out_does_not_justify_it(self):
        files = {
            "docker-compose.yml": COMPOSE_RELAY,
            "README.md": "# x\n\nrelay needs `privileged: true`.\n",
        }
        self.assertEqual(result_for(files, "service-privilege").status, checks.FAIL)

    def test_a_doc_for_another_service_does_not_justify_this_one(self):
        files = {
            "docker-compose.yml": COMPOSE_RELAY,
            "docs/p.md": "## relayd\n`privileged: true` `network_mode: host`\n",
        }
        self.assertEqual(result_for(files, "service-privilege").status, checks.FAIL)

    def test_added_capabilities_need_a_justification_too(self):
        compose = "services:\n  vpn:\n    image: x\n    cap_add:\n      - NET_ADMIN\n"
        self.assertEqual(
            result_for({"compose.yml": compose}, "service-privilege").status,
            checks.FAIL,
        )
        docs = {
            "compose.yml": compose,
            "docs/vpn.md": "vpn gets NET_ADMIN to create a tunnel.\n",
        }
        self.assertEqual(result_for(docs, "service-privilege").status, checks.PASS)

    def test_ordinary_services_and_false_values_pass(self):
        compose = "services:\n  web:\n    image: x\n    privileged: false\n    network_mode: bridge\n"
        self.assertEqual(
            result_for({"docker-compose.yml": compose}, "service-privilege").status,
            checks.PASS,
        )

    def test_a_compose_file_outside_the_subset_is_not_assessed_for_the_model(self):
        compose = "x-base: &base\n  image: x\nservices:\n  a:\n    <<: *base\n    privileged: true\n"
        got = result_for({"docker-compose.yml": compose}, "service-privilege")
        self.assertEqual(got.status, checks.NOT_ASSESSED)
        self.assertTrue(got.model_reads)
        self.assertTrue((got.reason or "").startswith("not parsed"))
        self.assertFalse(got.partial)

    def test_no_compose_file_is_not_applicable(self):
        self.assertEqual(
            result_for({"main.tf": "# x\n"}, "service-privilege").status,
            checks.NOT_APPLICABLE,
        )


class CisGateTests(unittest.TestCase):
    """AC-07-3 on minimal inline repos."""

    COMPOSE = "services:\n  app:\n    image: x\n"

    def cis(self, files: dict[str, str], **kwargs: Any) -> checks.CheckResult:
        kwargs.setdefault("benchmark", BENCHMARK)
        kwargs.setdefault("cis_rows", CIS_ROWS)
        return result_for(files, "cis-docker", **kwargs)

    def files(self, version: str | None) -> dict[str, str]:
        files = {"docker-compose.yml": self.COMPOSE}
        if version:
            files["ops/host.md"] = f"- Docker Engine: {version}\n"
        return files

    def test_a_matching_major_applies_the_row_and_a_miss_fails(self):
        got = self.cis(self.files("23.0.6"))
        self.assertEqual(got.status, checks.FAIL)
        self.assertEqual(
            got.rows,
            [{"recommendation": "5.13", "benchmark_version": "1.6.0", "applied": True}],
        )

    def test_a_service_that_meets_the_row_passes(self):
        files = self.files("23.0.6")
        files["docker-compose.yml"] += "    read_only: true\n"
        self.assertEqual(self.cis(files).status, checks.PASS)

    def test_a_different_major_applies_nothing(self):
        got = self.cis(self.files("27.1.1"))
        self.assertEqual(got.status, checks.NOT_APPLICABLE)
        self.assertEqual(got.rows, [])
        self.assertEqual(got.finding_keys(), [])

    def test_no_declared_version_is_not_assessed_and_no_row_runs(self):
        got = self.cis(self.files(None))
        self.assertEqual(got.status, checks.NOT_ASSESSED)
        self.assertEqual(got.reason, checks.DOCKER_VERSION_REASON)

    def test_the_cli_override_declares_a_version(self):
        got = self.cis(self.files(None), docker_version="23.0.1")
        self.assertEqual(got.status, checks.FAIL)

    def test_two_declared_versions_are_not_guessed_between(self):
        files = self.files("23.0.6")
        files["docs/old.md"] = "Docker: 20.10.0\n"
        got = self.cis(files)
        self.assertEqual(got.status, checks.NOT_ASSESSED)
        self.assertIn("20.10.0", got.reason or "")

    def test_without_the_benchmarks_docker_version_nothing_is_applied(self):
        got = self.cis(self.files("23.0.6"), benchmark=None)
        self.assertEqual(got.status, checks.NOT_ASSESSED)
        self.assertEqual(got.reason, checks.BENCHMARK_REASON)

    def test_a_match_with_no_rows_is_not_a_pass(self):
        got = self.cis(self.files("23.0.6"), cis_rows={})
        self.assertEqual(got.status, checks.NOT_ASSESSED)

    def test_an_unknown_predicate_is_an_error_not_a_pass(self):
        got = self.cis(self.files("23.0.6"), cis_rows={"5.13": "made-up"})
        self.assertEqual(got.status, checks.ERROR)

    def test_no_docker_in_scope_is_not_applicable(self):
        self.assertEqual(self.cis({"main.tf": "x"}).status, checks.NOT_APPLICABLE)


class LiveRowTests(unittest.TestCase):
    """Q07-2: wherever there is something to assess, the row is not assessed."""

    TF: ClassVar[dict[str, str]] = {
        "main.tf": 'resource "hcloud_server" "a" {\n  backups = true\n}\n'
    }

    def test_each_row_has_something_to_assess_in_its_own_input(self):
        cases = {
            "iac-drift": self.TF,
            "deployed-tls": {"main.tf": 'resource "acme_certificate" "c" {}\n'},
            "backup-history": self.TF,
            "restore-evidence": self.TF,
        }
        for check_id, files in cases.items():
            with self.subTest(check_id):
                got = result_for(files, check_id)
                self.assertEqual(got.status, checks.NOT_ASSESSED)
                self.assertEqual(got.reason, COLLECTOR_REASON)

    def test_durable_state_in_compose_counts_and_a_socket_or_read_only_mount_does_not(
        self,
    ):
        def compose(volume: str) -> dict[str, str]:
            return {
                "docker-compose.yml": f"services:\n  a:\n    image: x\n    volumes:\n      - {volume}\n"
            }

        for volume, expected in {
            "data:/var/lib/data": checks.NOT_ASSESSED,
            "./data:/var/lib/data": checks.NOT_ASSESSED,
            "/var/run/docker.sock:/var/run/docker.sock": checks.NOT_APPLICABLE,
            "./conf:/etc/conf:ro": checks.NOT_APPLICABLE,
        }.items():
            with self.subTest(volume):
                self.assertEqual(
                    result_for(compose(volume), "backup-history").status, expected
                )

    def test_a_top_level_named_volume_counts(self):
        compose = "services:\n  a:\n    image: x\nvolumes:\n  pgdata: {}\n"
        self.assertEqual(
            result_for({"docker-compose.yml": compose}, "restore-evidence").status,
            checks.NOT_ASSESSED,
        )

    def test_an_outbound_https_url_is_not_a_tls_endpoint(self):
        compose = "services:\n  a:\n    image: x\n    environment:\n      API: https://api.example.invalid\n"
        self.assertEqual(
            result_for({"docker-compose.yml": compose}, "deployed-tls").status,
            checks.NOT_APPLICABLE,
        )

    def test_an_edge_config_that_serves_tls_is_an_endpoint(self):
        files = {"Caddyfile": "example.invalid {\n  tls internal\n  listen 443\n}\n"}
        self.assertEqual(result_for(files, "deployed-tls").status, checks.NOT_ASSESSED)

    def test_nothing_to_assess_is_not_applicable(self):
        for check_id in checks.COLLECTOR_CHECKS:
            with self.subTest(check_id):
                self.assertEqual(
                    result_for({"README.md": "# x\n"}, check_id).status,
                    checks.NOT_APPLICABLE,
                )


class IacValidateTests(unittest.TestCase):
    TF: ClassVar[dict[str, str]] = {"main.tf": 'provider "x" {}\n'}

    def test_static_mode_does_not_run_tofu_even_when_given_a_result(self):
        got = result_for(self.TF, "iac-validate", tofu=VALID_TOFU)
        self.assertEqual(got.status, checks.NOT_ASSESSED)
        self.assertEqual(got.reason, checks.SANDBOX_REASON)

    def test_sandboxed_without_a_result_is_not_assessed(self):
        got = result_for(self.TF, "iac-validate", mode="sandboxed")
        self.assertEqual(got.status, checks.NOT_ASSESSED)

    def test_the_sources_to_review_before_init_are_listed(self):
        files = {
            "versions.tf": 'terraform {\n  required_providers {\n    h = {\n      source = "hetznercloud/hcloud"\n    }\n  }\n}\n'
        }
        got = result_for(files, "iac-validate")
        self.assertIn("hetznercloud/hcloud", got.detail or "")

    def test_a_state_encryption_block_needs_a_key(self):
        files = {"main.tf": "terraform {\n  encryption {\n  }\n}\n"}
        got = result_for(files, "iac-validate", mode="sandboxed", tofu=VALID_TOFU)
        self.assertEqual(got.status, checks.NOT_ASSESSED)
        self.assertIn("state encryption key", got.reason or "")

    def test_a_failed_tool_makes_the_check_not_a_pass_and_the_run_partial(self):
        cases = {
            "invalid": checks.map_tofu_validate(
                0, 1, '{"valid": false, "error_count": 2}'
            ),
            "init failed": checks.map_tofu_validate(1, None, None),
            "garbage": checks.map_tofu_validate(0, 0, "not json"),
            "absent": checks.map_tofu_validate(None, None, None, available=False),
        }
        want = {
            "invalid": checks.FAIL,
            "init failed": checks.ERROR,
            "garbage": checks.ERROR,
            "absent": checks.NOT_ASSESSED,
        }
        for name, tofu in cases.items():
            with self.subTest(name):
                repo = checks.Repo.from_files(self.TF)
                results = checks.run(repo, mode="sandboxed", tofu=tofu)
                got = by_id(results)["iac-validate"]
                self.assertEqual(got.status, want[name])
                self.assertNotEqual(got.status, checks.PASS)
                if want[name] != checks.FAIL:
                    self.assertEqual(checks.run_state(results), "partial")


class ScannerMappingTests(unittest.TestCase):
    """Q07-1: a scanner that failed or is absent is `error` or `not-assessed`,
    never `pass`."""

    HADOLINT_FINDING = '[{"code": "DL3006", "level": "warning", "file": "Dockerfile"}]'
    TRIVY_CLEAN = '{"SchemaVersion": 2}'
    TRIVY_FINDING = '{"SchemaVersion": 2, "Results": [{"Target": "x", "Misconfigurations": [{"ID": "DS002"}]}]}'

    def test_hadolint(self):
        for args, kwargs, want in [
            ((0, "[]"), {}, checks.PASS),
            ((1, self.HADOLINT_FINDING), {}, checks.FAIL),
            ((0, self.HADOLINT_FINDING), {}, checks.FAIL),
            ((1, "[]"), {}, checks.ERROR),
            ((2, "[]"), {}, checks.ERROR),
            ((0, "not json"), {}, checks.ERROR),
            ((0, ""), {}, checks.ERROR),
            ((0, '{"a": 1}'), {}, checks.ERROR),
            ((None, None), {"raised": True}, checks.ERROR),
            ((0, "[]"), {"timed_out": True}, checks.ERROR),
            ((None, None), {"available": False}, checks.NOT_ASSESSED),
        ]:
            with self.subTest(args=args, kwargs=kwargs):
                self.assertEqual(checks.map_hadolint(*args, **kwargs)[0], want)

    def test_trivy_config(self):
        for args, kwargs, want in [
            ((0, self.TRIVY_CLEAN), {}, checks.PASS),
            ((0, self.TRIVY_FINDING), {}, checks.FAIL),
            ((1, self.TRIVY_FINDING), {}, checks.ERROR),
            ((0, "{}"), {}, checks.ERROR),
            ((0, ""), {}, checks.ERROR),
            ((0, '{"SchemaVersion": 2, "Results": "x"}'), {}, checks.ERROR),
            ((None, None), {"timed_out": True}, checks.ERROR),
            ((None, None), {"available": False}, checks.NOT_ASSESSED),
        ]:
            with self.subTest(args=args, kwargs=kwargs):
                self.assertEqual(checks.map_trivy_config(*args, **kwargs)[0], want)

    def test_an_absent_tool_names_what_it_needs(self):
        self.assertEqual(
            checks.map_hadolint(None, None, available=False),
            (checks.NOT_ASSESSED, "Needs hadolint: not installed"),
        )

    def test_scanner_rows_are_declared_by_input_and_default_to_not_assessed(self):
        repo = checks.Repo.from_files(
            {"relay/Dockerfile": "FROM x\n", "docker-compose.yml": "services: {}\n"}
        )
        rows = checks.scanner_rows(repo, None)
        self.assertEqual([r["tool"] for r in rows], ["hadolint", "trivy config"])
        self.assertEqual({r["status"] for r in rows}, {checks.NOT_ASSESSED})
        rows = checks.scanner_rows(
            repo,
            {
                "hadolint": {"exit_code": 0, "stdout": "[]"},
                "trivy config": {"available": False},
            },
        )
        self.assertEqual(
            [r["status"] for r in rows], [checks.PASS, checks.NOT_ASSESSED]
        )
        self.assertEqual(checks.report([], rows)["run_state"], "partial")

    def test_a_repo_with_no_input_for_a_scanner_has_no_row_for_it(self):
        repo = checks.Repo.from_files({"main.tf": "x"})
        self.assertEqual(
            [r["tool"] for r in checks.scanner_rows(repo, None)], ["trivy config"]
        )


HADOLINT_REPORT = json.dumps(
    [
        {
            "code": "DL3006",
            "level": "warning",
            "message": "Always tag the version of an image explicitly",
            "file": "/scratch/clone/relay/Dockerfile",
            "line": 1,
            "column": 1,
        },
        {
            "code": "DL3006",
            "level": "warning",
            "message": "Always tag the version of an image explicitly",
            "file": "/scratch/clone/relay/Dockerfile",
            "line": 9,
            "column": 1,
        },
        {
            "code": "DL4006",
            "level": "error",
            "message": "Set the SHELL option -o pipefail",
            "file": "/scratch/clone/relay/Dockerfile",
            "line": 4,
            "column": 1,
        },
    ]
)
TRIVY_REPORT = json.dumps(
    {
        "SchemaVersion": 2,
        "Results": [
            {
                "Target": "docker-compose.yml",
                "Misconfigurations": [
                    {
                        "ID": "DS002",
                        "AVDID": "AVD-DS-0002",
                        "Severity": "CRITICAL",
                        "Message": "Specify at least 1 USER command",
                        "Resolution": "Add a USER command.",
                        "Status": "FAIL",
                        "CauseMetadata": {"StartLine": 3, "EndLine": 5},
                    },
                    {"ID": "DS026", "Severity": "LOW", "Status": "PASS"},
                ],
            }
        ],
    }
)
TRACKED = ["relay/Dockerfile", "docker-compose.yml"]


class ScannerFindingTests(unittest.TestCase):
    """Q07-1: a scanner hit is a v2 finding under the scanner's own check id."""

    def hadolint(self, **kwargs: Any) -> list[dict[str, Any]]:
        return checks.scanner_findings(
            "hadolint", HADOLINT_REPORT, tracked=TRACKED, version="2.12.0", **kwargs
        )

    def test_hits_group_by_file_and_rule_with_file_line_evidence(self):
        found = {f["key"]: f for f in self.hadolint()}
        self.assertEqual(
            sorted(found),
            [
                "infra:hadolint:relay/Dockerfile:DL3006",
                "infra:hadolint:relay/Dockerfile:DL4006",
            ],
        )
        refs = [
            e["ref"]
            for e in found["infra:hadolint:relay/Dockerfile:DL3006"]["evidence"]
        ]
        self.assertEqual(refs, ["relay/Dockerfile:1", "relay/Dockerfile:9"])

    def test_severity_is_mapped_from_the_scanner_level(self):
        found = {f["key"].rsplit(":", 1)[1]: f["severity"] for f in self.hadolint()}
        self.assertEqual(found, {"DL3006": "med", "DL4006": "high"})
        for level, want in checks.HADOLINT_SEVERITY.items():
            self.assertIn(want, ("high", "med", "low"), level)
        self.assertNotIn("blocker", checks.TRIVY_SEVERITY.values())
        self.assertNotIn("blocker", checks.HADOLINT_SEVERITY.values())

    def test_the_tool_version_and_rule_source_are_recorded(self):
        for f in self.hadolint():
            self.assertEqual(f["check_id"], "hadolint")
            self.assertEqual(f["rule_source"]["revision"], "2.12.0")
            self.assertIn("2.12.0", f["proof"]["detail"])
            self.assertEqual(f["limitations"], [])
        no_version = checks.scanner_findings(
            "hadolint", HADOLINT_REPORT, tracked=TRACKED
        )
        self.assertIsNone(no_version[0]["rule_source"]["revision"])
        self.assertEqual(no_version[0]["limitations"], ["tool version not recorded"])

    def test_no_absolute_path_reaches_a_finding(self):
        text = json.dumps(self.hadolint())
        self.assertNotIn("/scratch", text)
        stray = checks.scanner_findings(
            "hadolint",
            HADOLINT_REPORT.replace("/scratch/clone/relay/", "/scratch/elsewhere/"),
            tracked=TRACKED,
        )
        self.assertNotIn("/scratch", json.dumps(stray))

    def test_trivy_failures_become_findings_and_passes_do_not(self):
        found = checks.scanner_findings(
            "trivy config", TRIVY_REPORT, tracked=TRACKED, version="0.58.1"
        )
        self.assertEqual(len(found), 1)
        f = found[0]
        self.assertEqual(f["key"], "infra:trivy-config:docker-compose.yml:AVD-DS-0002")
        self.assertEqual(f["check_id"], "trivy-config")
        self.assertEqual(f["severity"], "high")
        self.assertEqual(
            f["evidence"], [{"type": "file", "ref": "docker-compose.yml:3"}]
        )
        self.assertEqual(f["fix"], "Add a USER command.")
        self.assertEqual(f["rule_source"]["revision"], "0.58.1")

    def test_a_finding_with_the_models_fields_added_is_valid_v2(self):
        doc = json.loads(
            json.dumps(FIXTURE_EXPECTATIONS["compose-privileged"]["findings_json"])
        )
        findings = []
        for n, f in enumerate(
            self.hadolint()
            + checks.scanner_findings(
                "trivy config", TRIVY_REPORT, tracked=TRACKED, version="0.58.1"
            ),
            1,
        ):
            findings.append(
                {
                    **f,
                    "id": f"infra-{n}",
                    "run_id": "expected",
                    "skill_commit": "unknown",
                    "subject_commit": "unknown",
                    "package": None,
                }
            )
        doc["findings"] = findings
        self.assertEqual(migrate_findings.validate(doc), [])

    def test_scanner_check_ids_are_their_own_and_outside_the_catalog(self):
        self.assertEqual(
            sorted(checks.SCANNER_CHECK_IDS.values()), ["hadolint", "trivy-config"]
        )
        self.assertFalse(set(checks.SCANNER_CHECK_IDS.values()) & set(CATALOG))

    def test_output_that_is_not_a_report_yields_no_finding_and_an_error_row(self):
        for tool in ("hadolint", "trivy config"):
            self.assertEqual(checks.scanner_findings(tool, "not json"), [])
        repo = checks.Repo.from_files({"relay/Dockerfile": "FROM x\n"})
        rows = checks.scanner_rows(
            repo, {"hadolint": {"exit_code": 2, "stdout": "boom"}}
        )
        self.assertEqual(rows[0]["status"], checks.ERROR)
        self.assertEqual(rows[0]["findings"], [])

    def test_a_failing_row_carries_its_findings_into_the_report_keys(self):
        repo = checks.Repo.from_files(
            {"relay/Dockerfile": "FROM x\n", "docker-compose.yml": "services: {}\n"}
        )
        rows = checks.scanner_rows(
            repo,
            {
                "hadolint": {
                    "exit_code": 1,
                    "stdout": HADOLINT_REPORT,
                    "version": "2.12.0",
                },
                "trivy config": {
                    "exit_code": 0,
                    "stdout": TRIVY_REPORT,
                    "version": "0.58.1",
                },
            },
        )
        self.assertEqual([r["status"] for r in rows], [checks.FAIL, checks.FAIL])
        self.assertEqual([r["version"] for r in rows], ["2.12.0", "0.58.1"])
        keys = checks.report([], rows)["keys"]
        self.assertEqual(len(keys), 3)
        self.assertIn("infra:trivy-config:docker-compose.yml:AVD-DS-0002", keys)


class ScannerRunStateTests(unittest.TestCase):
    """A scanner row that did not run to a result makes the run partial."""

    REPO = checks.Repo.from_files(
        {"relay/Dockerfile": "FROM x\n", "docker-compose.yml": "services: {}\n"}
    )
    CLEAN: ClassVar[dict[str, Any]] = {
        "hadolint": {"exit_code": 0, "stdout": "[]"},
        "trivy config": {"exit_code": 0, "stdout": '{"SchemaVersion": 2}'},
    }

    def state(self, results: dict[str, Any] | None) -> str:
        rows = checks.scanner_rows(self.REPO, results)
        return checks.report([], rows)["run_state"]

    def test_clean_scanners_leave_the_run_complete(self):
        self.assertEqual(self.state(self.CLEAN), "complete")

    def test_a_failed_scanner_run_is_an_error_row_and_the_run_is_partial(self):
        broken = {**self.CLEAN, "hadolint": {"exit_code": 2, "stdout": "not json"}}
        rows = checks.scanner_rows(self.REPO, broken)
        self.assertEqual(rows[0]["status"], checks.ERROR)
        self.assertEqual(self.state(broken), "partial")

    def test_a_scanner_that_timed_out_or_raised_makes_it_partial(self):
        for flag in ("timed_out", "raised"):
            broken = {**self.CLEAN, "trivy config": {flag: True}}
            self.assertEqual(self.state(broken), "partial", flag)

    def test_no_result_supplied_makes_the_run_partial(self):
        self.assertEqual(self.state(None), "partial")
        self.assertEqual(self.state({"hadolint": self.CLEAN["hadolint"]}), "partial")

    def test_a_missing_tool_makes_the_run_partial(self):
        absent = {**self.CLEAN, "hadolint": {"available": False}}
        self.assertEqual(self.state(absent), "partial")

    def test_findings_alone_do_not_make_the_run_partial(self):
        found = {**self.CLEAN, "hadolint": {"exit_code": 1, "stdout": HADOLINT_REPORT}}
        self.assertEqual(self.state(found), "complete")

    def test_the_cli_reports_partial_for_an_errored_scanner(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixtures.generate(Path(tmp) / "fx", only=["compose-privileged"])
            results = Path(tmp) / "results.json"
            results.write_text(
                json.dumps(
                    {
                        **self.CLEAN,
                        "hadolint": {"exit_code": 2, "stdout": "not json"},
                    }
                )
            )
            done = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(HERE / "checks.py"),
                    str(Path(tmp) / "fx" / "compose-privileged"),
                    "--scanner-results",
                    str(results),
                ],
                capture_output=True,
                text=True,
                check=True,
            )
        report = json.loads(done.stdout)
        self.assertEqual(report["run_state"], "partial")
        self.assertEqual(report["scanners"][0]["status"], "error")


class FailureTests(unittest.TestCase):
    """Nothing that failed to run is a pass."""

    def test_a_missing_helper_is_an_error_not_a_pass(self):
        files = {"docker-compose.yml": COMPOSE_RELAY}
        with tempfile.TemporaryDirectory() as empty:
            results = checks.run(checks.Repo.from_files(files), skill_dir=empty)
        got = by_id(results)
        for check_id in ("service-privilege", "cis-docker"):
            with self.subTest(check_id):
                self.assertEqual(got[check_id].status, checks.ERROR)
                self.assertIn("${CLAUDE_SKILL_DIR}/shared", got[check_id].reason or "")
                self.assertTrue(got[check_id].partial)
        self.assertEqual(got["iac-validate"].status, checks.NOT_APPLICABLE)
        self.assertEqual(checks.run_state(results), "partial")

    def test_an_unreadable_compose_file_is_an_error_never_a_pass(self):
        path = "docker-compose.yml"

        def reader(p: str) -> str:
            raise PermissionError(p)

        got = by_id(checks.run(checks.Repo([path], reader)))
        self.assertEqual(got["service-privilege"].status, checks.ERROR)
        self.assertIn("PermissionError", got["service-privilege"].reason or "")

    def test_an_unknown_mode_is_refused(self):
        with self.assertRaises(ValueError):
            checks.run(checks.Repo.from_files({}), mode="live")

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

    def test_an_unreadable_scanner_results_file_is_an_error_not_a_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixtures.generate(Path(tmp) / "fx", only=["compose-privileged"])
            done = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(HERE / "checks.py"),
                    str(Path(tmp) / "fx" / "compose-privileged"),
                    "--scanner-results",
                    str(Path(tmp) / "missing.json"),
                ],
                capture_output=True,
                text=True,
                check=True,
            )
        report = json.loads(done.stdout)
        self.assertNotIn("pass", {c["status"] for c in report["checks"]})
        self.assertEqual(report["run_state"], "failed")


class StatusVocabularyTests(unittest.TestCase):
    def test_statuses_match_the_shared_status_module(self):
        self.assertEqual(checks.STATUSES, status.CHECK_STATUSES)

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
        installed = self.root / "installed" / "infra-audit"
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
                str(self.repos["compose-privileged"]),
            ],
            capture_output=True,
            text=True,
            check=False,
            cwd=self.root,
            env=env,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        report = json.loads(done.stdout)
        self.assertEqual(report["keys"], ["infra:service-privilege:docker-compose.yml"])
        # The scanner rows have no result supplied, so the run is partial.
        self.assertEqual(report["run_state"], "partial")

    def test_the_cli_maps_captured_scanner_results(self):
        results = self.root / "results.json"
        results.write_text(
            json.dumps(
                {
                    "hadolint": {"exit_code": 1, "stdout": '[{"code": "DL3006"}]'},
                    "trivy config": {"exit_code": 0, "stdout": '{"SchemaVersion": 2}'},
                    "tofu": {
                        "init_exit": 0,
                        "validate_exit": 0,
                        "validate_stdout": '{"valid": true, "error_count": 0}',
                    },
                }
            )
        )
        done = subprocess.run(
            [
                sys.executable,
                "-B",
                str(HERE / "checks.py"),
                str(self.repos["iac-no-collector"]),
                "--mode",
                "sandboxed",
                "--scanner-results",
                str(results),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        report = json.loads(done.stdout)
        checks_by_id = {c["check_id"]: c for c in report["checks"]}
        self.assertEqual(checks_by_id["iac-validate"]["status"], "pass")
        self.assertEqual(checks_by_id["iac-validate"]["mode"], "sandboxed")
        self.assertEqual(checks_by_id["iac-drift"]["status"], "not-assessed")
        self.assertEqual([s["status"] for s in report["scanners"]], ["pass"])


def markdown_outside(text: str, headings: set[str]) -> list[tuple[int, str]]:
    """Lines of a Markdown file outside the named sections, as (number, text)."""
    inside = False
    out = []
    for number, line in enumerate(text.splitlines(), 1):
        match = re.match(r"#+\s+(.*?)\s*$", line)
        if match:
            inside = match.group(1) in headings
            continue
        if not inside:
            out.append((number, line))
    return out


class ProhibitionTests(unittest.TestCase):
    """AC-07-4: no command the skill runs is one of the prohibited ones, outside
    an explicit prohibition."""

    PROHIBITED = r"\b(?:apply|import|refresh)\b"
    SECTIONS: ClassVar[set[str]] = {"The read-only rule", "Prohibited commands"}

    def read(self, name: str) -> str:
        return (HERE / name).read_text()

    def test_the_words_appear_only_in_a_prohibition(self):
        for name in DOCS:
            for number, line in markdown_outside(self.read(name), self.SECTIONS):
                with self.subTest(file=name, line=number):
                    self.assertNotRegex(line, "(?i)" + self.PROHIBITED, line)

    def test_each_doc_states_the_prohibitions(self):
        for name in DOCS:
            text = " ".join(self.read(name).lower().split())
            for phrase in (
                "apply",
                "import",
                "refresh",
                "plan",
                "state",
                "restart",
                "live restore",
                "docker socket",
                "docker bench",
                "production credential",
            ):
                with self.subTest(file=name, phrase=phrase):
                    self.assertIn(phrase, text)

    def test_no_command_the_skill_runs_is_a_prohibited_one(self):
        commands = []
        for name in DOCS:
            prose = "\n".join(
                line for _, line in markdown_outside(self.read(name), self.SECTIONS)
            )
            for block in re.findall(r"```(?:sh|bash)?\n(.*?)```", prose, re.DOTALL):
                commands += [
                    line.strip() for line in block.replace("\\\n", " ").splitlines()
                ]
            commands += re.findall(
                r"`((?:tofu|terraform|hadolint|trivy|docker)\s[^`]*)`", prose
            )
        tofu = [c for c in commands if re.match(r"(?:tofu|terraform)\b", c)]
        self.assertTrue(tofu)
        for command in tofu:
            with self.subTest(command):
                self.assertRegex(command, r"^(?:tofu|terraform) (?:init|validate|fmt)")
                if " init" in command:
                    self.assertIn("-backend=false", command)
        for command in commands:
            with self.subTest(command=command):
                self.assertNotRegex(
                    command,
                    r"(?i)docker(?:-compose)?\s+(?:run|exec|restart|stop|up|compose)",
                )
                self.assertNotIn("docker.sock", command)

    def test_the_script_names_no_prohibited_command(self):
        tree = ast.parse((HERE / "checks.py").read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                with self.subTest(text=node.value[:40]):
                    self.assertNotRegex(
                        node.value,
                        r"(?i)\b(?:tofu|terraform)\s+(?:apply|import|refresh|plan|state|destroy)\b",
                    )

    def test_a_scan_of_the_skill_folder_finds_no_credential_or_home_path(self):
        for path in sorted(HERE.glob("*")):
            if path.is_dir() or path.name == "playbook.test.py":
                continue
            with self.subTest(file=path.name):
                text = path.read_text()
                self.assertNotRegex(text, r"/Users/|/home/\w|BEGIN [A-Z ]*PRIVATE KEY")
                self.assertNotRegex(text, r"\b(?:ghp|sk|AKIA)[_-]?[A-Za-z0-9]{16,}")


class PlaybookDocTests(unittest.TestCase):
    """The prose stays in step with the code and the catalog."""

    def setUp(self):
        self.playbook = (HERE / "playbook.md").read_text()
        self.skill = (HERE / "SKILL.md").read_text()

    def test_every_catalog_check_has_a_playbook_section(self):
        headings = set(re.findall(r"(?m)^### `([\w-]+)`", self.playbook))
        self.assertEqual(headings, set(CATALOG))

    def test_the_collector_reason_the_expectations_use_is_in_the_playbook(self):
        self.assertIn(f'"{COLLECTOR_REASON}"', self.playbook)
        self.assertIn(checks.SANDBOX_REASON, self.playbook)

    def test_skill_frontmatter_is_user_invoked(self):
        front = self.skill.split("---")[1]
        self.assertIn("name: infra-audit", front)
        self.assertIn("disable-model-invocation: true", front)
        self.assertIn("description:", front)

    def test_the_usage_line_offers_static_and_sandboxed_only(self):
        self.assertIn(
            "/infra-audit [--scope <path>] [--depth quick|standard] [--mode static|sandboxed]",
            self.skill,
        )
        self.assertIn("Live mode is not offered", self.skill)
        self.assertIn("Defers:", self.skill.split("## When to use")[0])

    def test_helpers_resolve_through_the_skill_dir_only(self):
        script = (HERE / "checks.py").read_text()
        for text in (self.skill, self.playbook, script):
            self.assertNotRegex(text, r"/Users/|/home/\w")
            # Never another skill's folder, at runtime or in prose.
            self.assertNotRegex(text, r"repo-audit/|\.\./")
        for text in (self.skill, self.playbook):
            self.assertNotIn("CLAUDE_PLUGIN_ROOT", text)
        self.assertIn("${CLAUDE_SKILL_DIR}/shared", self.playbook)

    def test_the_playbook_names_the_script_and_the_scanners_it_runs(self):
        self.assertIn("checks.py", self.playbook)
        self.assertTrue((HERE / "checks.py").is_file())
        for tool in ("hadolint", "trivy config", "tofu init -backend=false"):
            self.assertIn(tool, self.playbook)
        self.assertNotIn("checkov", self.playbook.lower())

    def test_static_scanning_is_offline_after_setup(self):
        text = " ".join(self.playbook.split())
        trivy = re.findall(r"`(trivy config [^`]*)`", text)
        self.assertEqual(len(trivy), 1)
        # The run never fetches the check bundle; setup primes the cache.
        self.assertIn("--skip-check-update", trivy[0])
        self.assertIn("--cache-dir <scratch>", trivy[0])
        self.assertIn("A static run never omits it", text)
        self.assertIn("prime trivy's check bundle", text)
        self.assertIn("offline after trusted setup", text)

    def test_scanner_findings_are_defined_in_the_playbook(self):
        text = " ".join(self.playbook.split())
        self.assertRegex(self.playbook, r"(?m)^### Scanner findings")
        for phrase in (
            "`hadolint` and `trivy-config`",
            "infra:<check id>:<repo-relative file>:<rule id>",
            "`file:line`",
            "ops-release",
            "tool version",
        ):
            self.assertIn(phrase, text)

    def test_the_cis_text_is_linked_and_not_copied(self):
        self.assertIn("recommendation number", self.playbook)
        self.assertIn("edition", self.playbook)

    def test_the_restore_candidate_is_never_worded_as_a_failed_restore(self):
        self.assertIn("backup configured; restore not evidenced", self.playbook)
        self.assertIn('never worded "restore fails"', self.playbook)

    def test_the_scrub_rule_is_stated(self):
        for text in (self.skill, self.playbook):
            self.assertIn(
                "home paths, scratch paths, secrets or personal data",
                " ".join(text.split()),
            )


class ScrubTests(FixtureCase):
    """AC-07-5: what a run writes passes the shared scrub in check mode. Test
    time only; the skill itself never reads the scrub."""

    def scrub(self, *paths: Path) -> tuple[int, str]:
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

    def test_the_check_output_for_every_fixture_passes_the_scrub(self):
        out = self.root / "out"
        out.mkdir()
        paths = []
        for name, repo in self.repos.items():
            done = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(HERE / "checks.py"),
                    str(repo),
                    "--mode",
                    "sandboxed",
                    "--cis-benchmark",
                    "1.6.0:23",
                    "--cis-row",
                    "5.13=read_only",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            target = out / f"{name}.json"
            target.write_text(done.stdout)
            paths.append(target)
        code, output = self.scrub(*paths)
        self.assertEqual(code, 0, output)

    def test_the_skill_prose_passes_the_scrub(self):
        code, output = self.scrub(HERE / "SKILL.md", HERE / "playbook.md")
        self.assertEqual(code, 0, output)

    def test_the_scrub_would_catch_a_path_in_an_output(self):
        bad = self.root / "bad.json"
        bad.write_text('{"detail": "/Users/someone/work/repo/main.tf"}\n')
        self.assertEqual(self.scrub(bad)[0], 1)


# ------------------------------------------------------------ verdict gate (#851)

VERDICT_GATE = status
GATE_AREAS = ("ops-release",)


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


class PlannedMethodsTests(FixtureCase):
    """Planned methods come from the code's catalogue, the scanner rows and the
    model's `--judged` results; an area with most skipped carries a reason."""

    def results(self, **states: str) -> list[checks.CheckResult]:
        return [
            checks.CheckResult(c, states.get(c.replace("-", "_"), "pass"), "no tool")
            for c in checks.CHECK_IDS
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

    def test_a_model_check_with_no_entry_is_planned_and_skipped(self):
        cover = checks.coverage(self.results())
        self.assertEqual(
            cover["planned_methods"], [*checks.CHECK_IDS, *checks.MODEL_CHECK_IDS]
        )
        self.assertEqual(
            cover["skipped_methods"],
            [
                {"method": c, "reason": checks.NO_JUDGMENT}
                for c in checks.MODEL_CHECK_IDS
            ],
        )
        self.assertFalse(cover["mostly_skipped"])

    def test_the_live_collector_rows_count_as_planned(self):
        results = self.results(
            **{c.replace("-", "_"): "not-assessed" for c in checks.COLLECTOR_CHECKS}
        )
        cover = checks.coverage(results, None, self.judged())
        self.assertEqual(len(cover["planned_methods"]), 9)
        self.assertEqual(
            [m["method"] for m in cover["skipped_methods"]],
            list(checks.COLLECTOR_CHECKS),
        )
        self.assertFalse(cover["mostly_skipped"])

    def test_a_scanner_with_input_files_is_planned_and_a_missing_result_skipped(self):
        scanners = [
            {"check_id": "hadolint", "status": "not-assessed", "reason": "no result"},
            {"check_id": "trivy-config", "status": "pass", "reason": None},
        ]
        cover = checks.coverage(self.results(), scanners, self.judged())
        self.assertIn("hadolint", cover["planned_methods"])
        self.assertEqual(
            cover["skipped_methods"], [{"method": "hadolint", "reason": "no result"}]
        )

    def test_a_majority_skipped_gives_the_reason_and_a_tie_does_not(self):
        cases = {
            "5 of 9": (4, True),
            "4 of 9": (3, False),
        }
        ids = list(checks.COLLECTOR_CHECKS)
        for label, (count, most) in cases.items():
            with self.subTest(label):
                gaps = {c.replace("-", "_"): "not-assessed" for c in ids[:count]}
                cover = checks.coverage(
                    self.results(**gaps), None, self.judged(exposure="not-assessed")
                )
                self.assertEqual(cover["mostly_skipped"], most)
                self.assertEqual(
                    cover["not_assessed_reason"],
                    f"{count + 1} of 9 planned methods not run: no tool"
                    if most
                    else None,
                )

    def test_skipping_every_primary_leaves_the_area_not_assessed_without_a_majority(
        self,
    ):
        # Six passing scanner rows and the two judged checks ran: 7 of 15 planned
        # skipped is no majority, but no primary check ran.
        gaps = {c.replace("-", "_"): "not-assessed" for c in checks.CHECK_IDS}
        scanners = [
            {"check_id": f"s{i}", "status": "pass", "reason": None} for i in range(6)
        ]
        cover = checks.coverage(self.results(**gaps), scanners, self.judged())
        self.assertEqual(len(cover["planned_methods"]), 15)
        self.assertEqual(cover["primary_methods"], list(checks.CHECK_IDS))
        self.assertTrue(cover["mostly_skipped"])
        self.assertEqual(
            cover["not_assessed_reason"],
            "primary method(s) not run: " + ", ".join(checks.CHECK_IDS) + ": no tool",
        )

    def test_one_primary_running_keeps_the_area_assessed(self):
        scanners = [
            {"check_id": f"s{i}", "status": "pass", "reason": None} for i in range(6)
        ]
        gaps = {
            c.replace("-", "_"): "not-assessed"
            for c in checks.CHECK_IDS
            if c != "iac-validate"
        }
        cover = checks.coverage(self.results(**gaps), scanners, self.judged())
        self.assertFalse(cover["mostly_skipped"])

    def test_the_judged_input_cannot_set_primaries(self):
        judged = self.judged()
        judged[0]["primary_methods"] = ["exposure"]
        cover = checks.coverage(self.results(), None, judged)
        self.assertEqual(cover["primary_methods"], list(checks.CHECK_IDS))

    def test_each_expectations_primaries_follow_the_codes_rule(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            for cover in exp["findings_json"]["coverage"]:
                with self.subTest(fixture=name):
                    planned = cover["planned_methods"]
                    want = [m for m in checks.PRIMARY_CHECKS if m in planned]
                    self.assertEqual(cover["primary_methods"], want or planned)

    def test_a_not_applicable_row_is_in_neither_list(self):
        results = self.results(iac_drift="not-applicable")
        cover = checks.coverage(results, None, self.judged(exposure="not-applicable"))
        for method in ("iac-drift", "exposure"):
            self.assertNotIn(method, cover["planned_methods"])
        self.assertEqual(cover["skipped_methods"], [])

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
            [{"check_id": "iac-drift", "status": "pass"}],
            [{"check_id": "nope", "status": "pass"}],
            self.judged()[:1] * 2,
            [{"check_id": "exposure", "status": "green"}],
            {"check_id": "exposure"},
            ["exposure"],
        ]
        for raw in bad:
            with self.subTest(raw=raw), self.assertRaises((ValueError, TypeError)):
                checks.judged_rows(raw)

    def test_the_printed_coverage_passes_the_strict_gate(self):
        collectors = {
            c.replace("-", "_"): "not-assessed" for c in checks.COLLECTOR_CHECKS
        }
        cases = {
            "all passing": (self.results(), self.judged()),
            "no judged results": (self.results(), None),
            "collector rows open": (self.results(**collectors), self.judged()),
            "most skipped": (self.results(**collectors), None),
        }
        for label, (results, judged) in cases.items():
            cover = checks.coverage(results, None, judged)
            verdict = "not_assessed" if cover["mostly_skipped"] else "ready"
            with self.subTest(label):
                doc = {
                    "scorecard": {
                        "areas": [
                            {
                                "area": checks.AREA,
                                "applies": True,
                                "verdict": verdict,
                                "not_assessed_reason": cover["not_assessed_reason"],
                            }
                        ],
                        "packages": [],
                    },
                    "coverage": [
                        {
                            "area": checks.AREA,
                            "read": True,
                            "ran": False,
                            "measured": False,
                            "browsed": False,
                            "not_assessed_reason": cover["not_assessed_reason"],
                            "planned_methods": cover["planned_methods"],
                            "primary_methods": cover["primary_methods"],
                            "skipped_methods": cover["skipped_methods"],
                        }
                    ],
                }
                self.assertEqual(
                    VERDICT_GATE.verdict_problems(doc, require_planned=True), []
                )

    def test_a_fixture_run_with_the_collector_rows_open_is_mostly_skipped(self):
        results = self.run_checks("iac-no-collector", mode="sandboxed", tofu=VALID_TOFU)
        judged = [
            {"check_id": c, "status": "pass", "reason": None}
            for c in checks.MODEL_CHECK_IDS
        ]
        cover = checks.coverage(results, None, judged)
        want = FIXTURE_EXPECTATIONS["iac-no-collector"]["findings_json"]["coverage"][0]
        self.assertEqual(cover["planned_methods"], want["planned_methods"])
        self.assertEqual(cover["skipped_methods"], want["skipped_methods"])
        self.assertEqual(cover["not_assessed_reason"], want["not_assessed_reason"])

    def test_the_cli_prints_coverage_and_takes_judged(self):
        repo = self.repos["compose-justified"]
        judged = self.root / "judged.json"
        judged.write_text(json.dumps(self.judged()))
        done = subprocess.run(
            [sys.executable, "-B", str(HERE / "checks.py"), str(repo), "--judged", str(judged)],
            capture_output=True, text=True, check=False,
        )  # fmt: skip
        self.assertEqual(done.returncode, 0, done.stderr)
        cover = json.loads(done.stdout)["coverage"]
        self.assertIn("exposure", cover["planned_methods"])
        self.assertNotIn("exposure", [m["method"] for m in cover["skipped_methods"]])


if __name__ == "__main__":
    unittest.main()
