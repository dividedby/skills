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


def scanner_entry(code: int | None, stdout: str | None, **flags: Any) -> dict[str, Any]:
    """A closed `--scanner-results` entry for hadolint or `trivy config`."""
    return {
        "exit_code": code,
        "stdout": stdout,
        "version": None,
        "available": flags.get("available", True),
        "raised": flags.get("raised", False),
        "timed_out": flags.get("timed_out", False),
    }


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
        spend = FIXTURE_EXPECTATIONS[name].get("ci_cost")
        if spend and spend["input"] is not None:
            kwargs.setdefault("ci_cost", spend["input"])
        return checks.run(
            self.repo(name), benchmark=BENCHMARK, cis_rows=CIS_ROWS, **kwargs
        )

    def judged(self, name: str) -> list[checks.CheckResult]:
        """The judged rows of a fixture's `judged` input, refs verified."""
        return checks.judged_rows(FIXTURE_EXPECTATIONS[name]["judged"], self.repo(name))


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
            self.assertEqual(
                checks.finding_keys([*results, *self.judged(name)]), expected_keys, name
            )
            severities = {
                f["check_id"]: f["severity"]
                for f in FIXTURE_EXPECTATIONS[name]["findings_json"]["findings"]
            }
            for r in [*results, *self.judged(name)]:
                want = self.expected(name)[r.check_id]
                with self.subTest(fixture=name, check=r.check_id):
                    if r.status == checks.FAIL and r.check_id in checks.CHECK_IDS:
                        if r.check_id in ("service-privilege", "cis-docker"):
                            self.assertIsNone(r.severity)
                        else:
                            self.assertEqual(r.severity, severities[r.check_id])
                    if r.check_id == "iac-validate" and want["status"] == "pass":
                        # A static run does not run `tofu`: the pass is the
                        # sandboxed result (next test), never a static default.
                        self.assertEqual(r.status, checks.NOT_ASSESSED)
                        self.assertEqual(r.reason, checks.SANDBOX_REASON)
                        continue
                    self.assertEqual(r.status, want["status"])
                    self.assertEqual(r.reason, want["reason"])

    def test_a_judged_answer_the_floor_refuses_is_refused_with_its_reason(self):
        listed = 0
        for name, exp in FIXTURE_EXPECTATIONS.items():
            for refused in exp.get("refused_judged", []):
                listed += 1
                entry = {k: v for k, v in refused.items() if k != "error"}
                with self.subTest(fixture=name, answer=refused["status"]):
                    with self.assertRaises(checks.BadInput) as raised:
                        checks.judged_rows([entry], self.repo(name))
                    self.assertIn(refused["error"], str(raised.exception))
        self.assertEqual(listed, 2)

    def test_the_ci_cost_figures_are_the_expected_ones(self):
        for name in (
            "ci-cost-private",
            "ci-cost-public",
            "ci-cost-static",
            "ci-cost-clean",
        ):
            want = FIXTURE_EXPECTATIONS[name]["ci_cost"]["expected"]
            report = checks.report(self.run_checks(name))["ci_cost"]
            with self.subTest(name):
                for key in (
                    "total_billable_minutes_month",
                    "billed_minutes_month",
                    "waste_minutes_month",
                    "projected_minutes_month",
                    "included_minutes",
                    "basis_reason",
                ):
                    self.assertEqual(report[key], want[key], key)
                row = by_id(self.run_checks(name))["ci-cost"]
                self.assertEqual(
                    (row.status, row.severity), (want["status"], want["severity"])
                )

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
            "__future__", "argparse", "fnmatch", "importlib", "json", "math", "os",
            "posixpath", "re", "subprocess", "sys", "collections", "dataclasses",
            "fractions", "itertools", "pathlib", "types", "typing",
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

    def test_a_compose_file_with_fragments_is_read_through_the_merge(self):
        compose = "x-base: &base\n  image: x\n  privileged: true\nservices:\n  a:\n    <<: *base\n"
        got = result_for({"docker-compose.yml": compose}, "service-privilege")
        self.assertEqual(got.status, checks.FAIL)
        self.assertIn("privileged", got.detail or "")

    def test_a_compose_file_outside_the_subset_is_not_assessed_for_the_model(self):
        compose = (
            "x-base: !!str y\nservices:\n  a:\n    image: x\n    privileged: true\n"
        )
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

    @staticmethod
    def full(results: dict[str, Any]) -> dict[str, Any]:
        """The same results as a closed `--scanner-results` document."""
        return {
            tool: scanner_entry(
                r.get("exit_code"),
                r.get("stdout"),
                **{
                    k: v
                    for k, v in r.items()
                    if k in ("available", "raised", "timed_out")
                },
            )
            for tool, r in results.items()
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
                    self.full(
                        {
                            **self.CLEAN,
                            "hadolint": {"exit_code": 2, "stdout": "not json"},
                        }
                    )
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
                    "hadolint": scanner_entry(1, '[{"code": "DL3006"}]'),
                    "trivy config": scanner_entry(0, '{"SchemaVersion": 2}'),
                    "tofu": {
                        "init_exit": 0,
                        "validate_exit": 0,
                        "validate_stdout": '{"valid": true, "error_count": 0}',
                        "version": None,
                        "available": True,
                        "raised": False,
                        "timed_out": False,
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


class PortDocTests(unittest.TestCase):
    """What #890 and #897 added to the prose stays in step with the code."""

    def setUp(self):
        self.playbook = (HERE / "playbook.md").read_text()
        self.skill = (HERE / "SKILL.md").read_text()

    def test_read_not_run_is_a_section_of_its_own(self):
        self.assertRegex(self.playbook, r"(?m)^## Read, not run$")
        self.assertIn("read, not run", self.skill)
        body = self.playbook.split("## Read, not run", 1)[1].split("\n## ", 1)[0]
        for phrase in ("starts an instance", "sends a request", "install step"):
            self.assertIn(phrase, " ".join(body.split()))

    def test_gh_is_prohibited_and_no_command_calls_it(self):
        for name, text in (("playbook.md", self.playbook), ("SKILL.md", self.skill)):
            self.assertIn("`gh`", text, name)
            for number, line in markdown_outside(text, ProhibitionTests.SECTIONS):
                with self.subTest(file=name, line=number):
                    self.assertNotRegex(
                        line, r"(?:^|`|\s)gh\s+(?:api|pr|issue|run|auth|repo)\b"
                    )
        tree = ast.parse((HERE / "checks.py").read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                with self.subTest(text=node.value[:40]):
                    self.assertNotRegex(
                        node.value, r"\bgh\s+(?:api|pr|issue|run|auth|repo)\b"
                    )
                    self.assertNotIn('"gh"', node.value)

    def test_every_key_of_every_closed_document_is_in_the_playbook(self):
        keys = set().union(
            checks._CI_KEYS,
            checks._CI_WORKFLOW_KEYS,
            checks._CI_JOB_KEYS,
            checks._CI_SAMPLE_KEYS,
            checks._CI_CUT_KEYS,
            checks._JUDGED_KEYS,
            checks._SCANNER_KEYS,
            checks._TOFU_KEYS,
        )
        for key in sorted(keys):
            with self.subTest(key):
                self.assertRegex(self.playbook, rf"\b{key}\b")

    def test_the_cut_kinds_the_reasons_and_the_tables_are_the_codes(self):
        text = " ".join(self.playbook.split())
        for kind in checks.CUT_KINDS:
            self.assertIn(f"`{kind}`", text, kind)
        for reasons in checks.NA_REASONS.values():
            for reason in reasons:
                self.assertIn(f'"{reason}"', text, reason)
        for included in checks.PLAN_INCLUDED.values():
            self.assertIn(f"{included:,}", text)
        for sku, rate in checks.RATES.items():
            self.assertIn(f"`{sku}`", text, sku)
        for label in checks.LABEL_SKU:
            self.assertIn(f"`{label}`", text, label)
        for rate in ("5/3", "31/3", "17"):
            self.assertIn(rate, text)
        self.assertIn("5%", text)
        self.assertIn("10%", text)
        for reason in (
            checks.NO_RUNS_REASON,
            checks.UNCONFIRMED_RATES_REASON,
            checks.RATES_CHANGED_REASON,
            checks.SKU_REASON,
            checks.PLAN_ASSUMED_REASON,
        ):
            self.assertIn(reason, text)

    def test_the_fleet_rule_and_the_ci_ok_gate_are_stated(self):
        text = " ".join(self.playbook.split())
        for phrase in (
            "`ci-ok`",
            "`paths:`",
            "`paths-ignore:`",
            "changed-files check inside a job",
        ):
            self.assertIn(phrase, text)

    def test_the_billing_source_is_registered(self):
        registry = (HERE / "shared" / "sources.md").read_text()
        for url in (
            "docs.github.com/en/billing/reference/actions-runner-pricing",
            "docs.github.com/en/billing/concepts/product-billing/github-actions",
            "docs.github.com/en/actions/reference/runners/github-hosted-runners",
            "docs.github.com/en/actions/reference/runners/larger-runners",
        ):
            self.assertIn(url, registry)
        self.assertIn("S20", self.playbook)

    def test_the_input_contract_is_stated(self):
        text = " ".join(self.playbook.split())
        for phrase in ("closed document", "no key given twice", "refs", "never a pass"):
            self.assertIn(
                phrase, text.replace("none given twice", "no key given twice")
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

    def test_the_ci_cost_report_passes_the_scrub(self):
        export = self.root / "export.json"
        export.write_text(
            json.dumps(FIXTURE_EXPECTATIONS["ci-cost-private"]["ci_cost"]["input"])
        )
        out = self.root / "out" / "ci.json"
        out.parent.mkdir(exist_ok=True)
        done = subprocess.run(
            [sys.executable, "-B", str(HERE / "checks.py"), str(self.repos["ci-cost-private"]), "--ci-cost", str(export)],
            capture_output=True, text=True, check=True,
        )  # fmt: skip
        out.write_text(done.stdout)
        code, output = self.scrub(out)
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


REF_REPO = checks.Repo.from_files({"README.md": "one\ntwo\nthree\n"})


def judged_input(**states: str) -> list[dict[str, Any]]:
    """A closed `--judged` list for every judged check; a pass cites README.md:1."""
    out = []
    for c in checks.MODEL_CHECK_IDS:
        state = states.get(c.replace("-", "_"), "pass")
        out.append(
            {
                "check_id": c,
                "status": state,
                "reason": {"pass": None, "not-applicable": checks.NA_REASONS[c][0]}.get(
                    state, "no tool"
                ),
                "refs": ["README.md:1"] if state in ("pass", "fail") else None,
                "severity": "med" if state == "fail" else None,
            }
        )
    return out


def judged_rows(raw: Any) -> list[checks.CheckResult]:
    return checks.judged_rows(raw, REF_REPO)


class PlannedMethodsTests(FixtureCase):
    """Planned methods come from the code's catalogue, the scanner rows and the
    model's `--judged` results; an area with most skipped carries a reason."""

    def results(self, **states: str) -> list[checks.CheckResult]:
        return [
            checks.CheckResult(c, states.get(c.replace("-", "_"), "pass"), "no tool")
            for c in checks.CHECK_IDS
        ]

    def test_the_primaries_are_the_seven_the_area_began_with(self):
        self.assertEqual(
            checks.PRIMARY_CHECKS,
            (
                "service-privilege",
                "cis-docker",
                "iac-validate",
                "iac-drift",
                "deployed-tls",
                "backup-history",
                "restore-evidence",
            ),
        )
        # A check added to the catalogue is planned, not primary.
        self.assertEqual(len(set(checks.CHECK_IDS) - set(checks.PRIMARY_CHECKS)), 3)
        self.assertEqual(
            [c for c, v in CATALOG.items() if v.get("primary")],
            list(checks.PRIMARY_CHECKS),
        )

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
        # 13 judged checks skipped of 23 planned: more than half, so with no
        # `--judged` result at all the area is Not assessed even when the 10 checks
        # the code runs all passed.
        self.assertEqual(len(cover["planned_methods"]), 23)
        self.assertTrue(cover["mostly_skipped"])
        self.assertEqual(
            cover["not_assessed_reason"],
            f"13 of 23 planned methods not run: {checks.NO_JUDGMENT}",
        )
        # Two judged results in make it 11 of 23, short of a majority.
        two = [
            e
            for e in judged_input()
            if e["check_id"] in ("exposure", "rollout-rollback")
        ]
        cover = checks.coverage(self.results(), None, judged_rows(two))
        self.assertEqual(len(cover["skipped_methods"]), 11)
        self.assertFalse(cover["mostly_skipped"])

    def test_a_static_run_with_no_judged_results_is_not_assessed(self):
        """What `checks.py <repo>` prints with no `--judged`: the four live
        collectors are skipped (they are 4 of the 7 primaries) and, now that
        `dependency-update-tool` and `runbook-current` are judged, all 13 judged checks
        are too: 17 of the 23 planned methods, which is more than half."""
        results = self.results(
            **{c.replace("-", "_"): "not-assessed" for c in checks.COLLECTOR_CHECKS}
        )
        cover = checks.coverage(results, None, judged_rows([]))
        self.assertEqual(len(cover["planned_methods"]), 23)
        self.assertEqual(
            [m["method"] for m in cover["skipped_methods"]],
            [*checks.COLLECTOR_CHECKS, *checks.MODEL_CHECK_IDS],
        )
        self.assertEqual(len(cover["skipped_methods"]), 17)
        self.assertEqual(len(checks.MODEL_CHECK_IDS), 13)
        self.assertTrue(cover["mostly_skipped"])
        # The primary rule names the area's own primaries first.
        self.assertTrue(
            cover["not_assessed_reason"].startswith("4 of 7 primary methods not run")
        )
        # Judging all 13 leaves 4 of 23 skipped: no majority of the planned methods,
        # but the collectors are still 4 of the 7 primaries.
        done = checks.coverage(results, None, judged_rows(judged_input()))
        self.assertEqual(len(done["skipped_methods"]), 4)
        self.assertTrue(done["mostly_skipped"])

    def test_the_live_collector_rows_count_as_planned(self):
        results = self.results(
            **{c.replace("-", "_"): "not-assessed" for c in checks.COLLECTOR_CHECKS}
        )
        cover = checks.coverage(results, None, judged_rows(judged_input()))
        self.assertEqual(len(cover["planned_methods"]), 23)
        self.assertEqual(
            [m["method"] for m in cover["skipped_methods"]],
            list(checks.COLLECTOR_CHECKS),
        )
        # 4 of the 7 primaries skipped is more than half of them.
        self.assertTrue(cover["mostly_skipped"])
        self.assertTrue(
            cover["not_assessed_reason"].startswith("4 of 7 primary methods")
        )

    def test_a_scanner_with_input_files_is_planned_and_a_missing_result_skipped(self):
        scanners = [
            {"check_id": "hadolint", "status": "not-assessed", "reason": "no result"},
            {"check_id": "trivy-config", "status": "pass", "reason": None},
        ]
        cover = checks.coverage(self.results(), scanners, judged_rows(judged_input()))
        self.assertIn("hadolint", cover["planned_methods"])
        self.assertEqual(
            cover["skipped_methods"], [{"method": "hadolint", "reason": "no result"}]
        )

    def test_a_majority_skipped_gives_the_reason_and_a_tie_does_not(self):
        # 10 checks and the 13 judged ones: 23 planned. Twelve skipped is a majority.
        def results(gaps: int) -> list[checks.CheckResult]:
            return [
                checks.CheckResult(
                    f"c{i}", "not-assessed" if i < gaps else "pass", "no tool"
                )
                for i in range(10)
            ]

        cases = {
            "10 of 23": (10, judged_input(), False),
            "11 of 23": (10, judged_input(exposure="not-assessed"), False),
            "12 of 23": (
                10,
                judged_input(exposure="not-assessed", crash_reporting="not-assessed"),
                True,
            ),
            "10 of 23 (9 checks)": (9, judged_input(exposure="not-assessed"), False),
        }
        for label, (gaps, raw, most) in cases.items():
            with self.subTest(label):
                cover = checks.coverage(results(gaps), None, judged_rows(raw))
                self.assertEqual(cover["mostly_skipped"], most)
                self.assertEqual(
                    cover["not_assessed_reason"],
                    f"{label.split()[0]} of 23 planned methods not run: no tool"
                    if most
                    else None,
                )

    def test_skipping_every_primary_leaves_the_area_not_assessed_without_a_majority(
        self,
    ):
        # The seven primaries skipped, the three other checks and the thirteen judged
        # ones ran: 7 of 23 is no majority, but no primary check ran.
        gaps = {c.replace("-", "_"): "not-assessed" for c in checks.PRIMARY_CHECKS}
        cover = checks.coverage(self.results(**gaps), None, judged_rows(judged_input()))
        self.assertEqual(len(cover["planned_methods"]), 23)
        self.assertEqual(cover["primary_methods"], list(checks.PRIMARY_CHECKS))
        self.assertTrue(cover["mostly_skipped"])
        self.assertEqual(
            cover["not_assessed_reason"],
            "7 of 7 primary methods not run: "
            + ", ".join(checks.PRIMARY_CHECKS)
            + ": no tool",
        )

    def test_more_than_half_of_the_primaries_skipped_is_not_assessed(self):
        # The module's own rule on top of the shared one (ADR 0053 note): a tie
        # passes, one over half does not. Primaries planned: all seven.
        primaries = list(checks.PRIMARY_CHECKS)
        for gone, most in ((0, False), (3, False), (4, True), (6, True), (7, True)):
            states = {c.replace("-", "_"): "not-assessed" for c in primaries[:gone]}
            cover = checks.coverage(
                self.results(**states), None, judged_rows(judged_input())
            )
            with self.subTest(skipped=gone):
                self.assertEqual(cover["mostly_skipped"], most)
                if most:
                    self.assertEqual(
                        cover["not_assessed_reason"],
                        f"{gone} of 7 primary methods not run: "
                        + ", ".join(primaries[:gone])
                        + ": no tool",
                    )
                else:
                    self.assertIsNone(cover["not_assessed_reason"])

    def test_the_primary_tie_is_counted_over_the_primaries_that_apply(self):
        # Four primaries are not applicable: 1 of 3 planned primaries is no majority
        # and 2 of 3 is.
        base = {
            c.replace("-", "_"): "not-applicable"
            for c in ("service-privilege", "cis-docker", "iac-validate", "iac-drift")
        }
        for gone, most in ((1, False), (2, True)):
            states = {
                c.replace("-", "_"): "not-assessed"
                for c in ("deployed-tls", "backup-history", "restore-evidence")[:gone]
            }
            cover = checks.coverage(
                self.results(**base, **states), None, judged_rows(judged_input())
            )
            self.assertEqual(cover["mostly_skipped"], most, gone)

    def test_the_stricter_rule_still_passes_the_shared_strict_gate(self):
        gone = {c.replace("-", "_"): "not-assessed" for c in checks.PRIMARY_CHECKS[:4]}
        cover = checks.coverage(self.results(**gone), None, judged_rows(judged_input()))
        self.assertTrue(cover["mostly_skipped"])
        doc = {
            "scorecard": {"areas": [{"area": checks.AREA, "applies": True, "verdict": "not_assessed", "not_assessed_reason": cover["not_assessed_reason"]}], "packages": []},
            "coverage": [
                {"area": checks.AREA, "read": True, "ran": False, "measured": False, "browsed": False,
                 "not_assessed_reason": cover["not_assessed_reason"], "planned_methods": cover["planned_methods"],
                 "primary_methods": cover["primary_methods"], "skipped_methods": cover["skipped_methods"]}
            ],
        }  # fmt: skip
        self.assertEqual(VERDICT_GATE.verdict_problems(doc, require_planned=True), [])

    def test_most_primaries_running_keeps_the_area_assessed(self):
        gaps = {c.replace("-", "_"): "not-assessed" for c in checks.PRIMARY_CHECKS[:3]}
        cover = checks.coverage(self.results(**gaps), None, judged_rows(judged_input()))
        self.assertFalse(cover["mostly_skipped"])

    def test_a_check_added_by_this_port_skipped_never_counts_as_a_primary(self):
        gaps = {
            c.replace("-", "_"): "not-assessed"
            for c in checks.CHECK_IDS
            if c not in checks.PRIMARY_CHECKS
        }
        cover = checks.coverage(self.results(**gaps), None, judged_rows(judged_input()))
        self.assertEqual(cover["primary_methods"], list(checks.PRIMARY_CHECKS))
        self.assertFalse(cover["mostly_skipped"])

    def test_each_expectations_primaries_follow_the_codes_rule(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            for cover in exp["findings_json"]["coverage"]:
                with self.subTest(fixture=name):
                    planned = cover["planned_methods"]
                    want = [m for m in checks.PRIMARY_CHECKS if m in planned]
                    self.assertEqual(cover["primary_methods"], want or planned)

    def test_a_not_applicable_row_is_in_neither_list(self):
        results = self.results(iac_drift="not-applicable")
        cover = checks.coverage(
            results, None, judged_rows(judged_input(exposure="not-applicable"))
        )
        for method in ("iac-drift", "exposure"):
            self.assertNotIn(method, cover["planned_methods"])
        self.assertEqual(cover["skipped_methods"], [])

    def test_a_fixture_run_follows_its_expected_coverage(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            sandbox = name == "iac-no-collector"
            results = self.run_checks(
                name,
                mode="sandboxed" if sandbox else "static",
                tofu=VALID_TOFU if sandbox else None,
            )
            cover = checks.coverage(results, None, self.judged(name))
            want = exp["findings_json"]["coverage"][0]
            with self.subTest(name):
                self.assertEqual(cover["planned_methods"], want["planned_methods"])
                self.assertEqual(cover["primary_methods"], want["primary_methods"])
                self.assertEqual(cover["skipped_methods"], want["skipped_methods"])
                self.assertEqual(
                    cover["not_assessed_reason"], want["not_assessed_reason"]
                )

    def test_the_printed_coverage_passes_the_strict_gate(self):
        collectors = {
            c.replace("-", "_"): "not-assessed" for c in checks.COLLECTOR_CHECKS
        }
        gone = {c.replace("-", "_"): "not-assessed" for c in checks.PRIMARY_CHECKS}
        cases = {
            "all passing": (self.results(), judged_rows(judged_input())),
            "no judged results": (self.results(), None),
            "collector rows open": (
                self.results(**collectors),
                judged_rows(judged_input()),
            ),
            "every primary skipped": (
                self.results(**gone),
                judged_rows(judged_input()),
            ),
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

    def test_the_cli_prints_coverage_and_takes_judged(self):
        repo = self.repos["compose-justified"]
        judged = self.root / "judged.json"
        judged.write_text(
            json.dumps(FIXTURE_EXPECTATIONS["compose-justified"]["judged"])
        )
        done = subprocess.run(
            [sys.executable, "-B", str(HERE / "checks.py"), str(repo), "--judged", str(judged)],
            capture_output=True, text=True, check=False,
        )  # fmt: skip
        self.assertEqual(done.returncode, 0, done.stderr)
        report = json.loads(done.stdout)
        cover = report["coverage"]
        self.assertIn("rollout-rollback", cover["planned_methods"])
        self.assertNotIn(
            "rollout-rollback", [m["method"] for m in cover["skipped_methods"]]
        )
        self.assertIsNone(report["ci_cost"])


class JudgedContractTests(unittest.TestCase):
    """`--judged` is a closed list: every key, a verified ref for a pass or a fail,
    one of the allowed reasons for a not-applicable."""

    def one(self, **fields: Any) -> list[dict[str, Any]]:
        item = {
            "check_id": "exposure",
            "status": "pass",
            "reason": None,
            "refs": ["README.md:1"],
            "severity": None,
        }
        return [{**item, **fields}]

    def test_a_good_entry_of_each_status_is_accepted(self):
        for check in checks.MODEL_CHECK_IDS:
            good = [
                {
                    "check_id": check,
                    "status": "pass",
                    "reason": None,
                    "refs": ["README.md:3"],
                },
                {
                    "check_id": check,
                    "status": "fail",
                    "reason": "why",
                    "refs": ["README.md:1", "README.md:2"],
                },
                {
                    "check_id": check,
                    "status": "not-applicable",
                    "reason": checks.NA_REASONS[check][0],
                    "refs": None,
                },
                {
                    "check_id": check,
                    "status": "not-assessed",
                    "reason": "Needs X",
                    "refs": None,
                },
                {
                    "check_id": check,
                    "status": "error",
                    "reason": "tool failed",
                    "refs": None,
                },
                {
                    "check_id": check,
                    "status": "blocked",
                    "reason": "waiting",
                    "refs": None,
                },
            ]
            for item in good:
                item = {
                    "severity": "high" if item["status"] == "fail" else None,
                    **item,
                }
                with self.subTest(check=check, status=item["status"]):
                    rows = judged_rows([item])
                    got = next(r for r in rows if r.check_id == check)
                    self.assertEqual(got.status, item["status"])
                    if item["status"] == "fail":
                        self.assertEqual(got.severity, "high")
                        self.assertEqual(got.paths, ["README.md"])
                        self.assertEqual(
                            got.finding_keys(), [f"infra:{check}:README.md"]
                        )

    def test_an_entry_the_contract_refuses(self):
        refused = {
            "no list": ({"check_id": "exposure"}, None),
            "a bare id": (["exposure"], None),
            "an unknown id": (self.one(check_id="iac-drift"), None),
            "an id twice": (self.one() * 2, None),
            "a fail with no severity": (
                self.one(status="fail", reason="x", severity=None),
                None,
            ),
            "a fail with a severity outside the scale": (
                self.one(status="fail", reason="x", severity="critical"),
                None,
            ),
            "a severity that is not a string": (
                self.one(status="fail", reason="x", severity=2),
                None,
            ),
            "a pass with a severity": (self.one(severity="low"), None),
            "a gap with a severity": (
                self.one(status="not-assessed", reason="x", refs=None, severity="low"),
                None,
            ),
            "a missing key": (
                [{"check_id": "exposure", "status": "pass", "reason": None}],
                None,
            ),
            "an extra key": (self.one(primary_methods=["exposure"]), None),
            "a status outside the vocabulary": (self.one(status="green"), None),
            "a pass with no refs": (self.one(refs=None), None),
            "a pass with empty refs": (self.one(refs=[]), None),
            "a pass with a reason": (self.one(reason="fine"), None),
            "a fail with no reason": (self.one(status="fail", reason=None), None),
            "a fail with no refs": (
                self.one(status="fail", reason="x", refs=None),
                None,
            ),
            "a ref to an untracked file": (self.one(refs=["nope.md:1"]), None),
            "a ref past the end of the file": (self.one(refs=["README.md:4"]), None),
            "a ref to line zero": (self.one(refs=["README.md:0"]), None),
            "a ref with a leading zero": (self.one(refs=["README.md:01"]), None),
            "a ref with a space": (self.one(refs=[" README.md:1"]), None),
            "a ref with no line": (self.one(refs=["README.md"]), None),
            "a ref that is not a string": (self.one(refs=[1]), None),
            "a ref twice": (self.one(refs=["README.md:1", "README.md:1"]), None),
            "refs that are not a list": (self.one(refs="README.md:1"), None),
            "refs on a gap": (self.one(status="not-assessed", reason="x"), None),
            "a not-applicable with a made-up reason": (
                self.one(status="not-applicable", reason="meh", refs=None),
                None,
            ),
            "a not-applicable with no reason": (
                self.one(status="not-applicable", reason=None, refs=None),
                None,
            ),
            "a gap with no reason": (
                self.one(status="not-assessed", reason=None, refs=None),
                None,
            ),
            "a blank reason": (self.one(status="error", reason=" ", refs=None), None),
        }
        for label, (raw, _) in refused.items():
            with self.subTest(label), self.assertRaises(checks.BadInput):
                judged_rows(raw)

    def test_a_not_applicable_reason_belongs_to_its_own_check(self):
        for check in checks.MODEL_CHECK_IDS:
            for other in checks.MODEL_CHECK_IDS:
                if other == check:
                    continue
                with (
                    self.subTest(check=check, other=other),
                    self.assertRaises(checks.BadInput),
                ):
                    judged_rows(
                        [
                            {
                                "check_id": check,
                                "status": "not-applicable",
                                "reason": checks.NA_REASONS[other][0],
                                "refs": None,
                                "severity": None,
                            }
                        ]
                    )

    def test_a_check_with_no_entry_is_not_assessed_never_a_pass(self):
        rows = judged_rows([])
        self.assertEqual([r.check_id for r in rows], list(checks.MODEL_CHECK_IDS))
        self.assertEqual({r.status for r in rows}, {checks.NOT_ASSESSED})
        # `runbook-current` waits on the model for its own reason: the code found no state.
        self.assertEqual(
            {r.reason for r in rows} - {checks.NO_JUDGMENT},
            {checks.NO_STATE_JUDGMENT},
        )
        self.assertEqual(
            {r.check_id for r in rows if r.reason == checks.NO_STATE_JUDGMENT},
            {"runbook-current"},
        )

    def test_a_ref_is_checked_against_the_repo_not_the_text_of_the_document(self):
        empty = checks.Repo.from_files({"empty.md": ""})
        with self.assertRaises(checks.BadInput):
            checks.judged_rows(self.one(refs=["empty.md:1"]), empty)


if __name__ == "__main__":
    unittest.main()
