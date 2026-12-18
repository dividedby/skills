"""Self-tests for the security-audit playbook's deterministic checks (checks.py).

Runs the checks over the #757 fixtures and over small inline repos, without a
model, a scanner or the network, and holds the playbook to what the fixtures and
expectations.json say: the statuses and finding keys for every check checks.py
owns, the advisory scanner mapping (a failed or absent scanner never maps to
`pass`, both sources unavailable is `error` with each locked package
`not-assessed` "advisory source unavailable" and the run `partial`), a secret
reported by file, line and type and never by value, a benign token shape not
reported, the ASVS control selection for quick and standard, and the High-evidence
re-check (AC-08-5). It also holds the outputs to the shared scrub.

Needs only the standard library and git. No model call, no network, no scanner.

Run: python3 -B skills/engineering/security-audit/playbook.test.py
"""

from __future__ import annotations

import ast
import contextlib
import hashlib
import importlib.util
import json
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
import checks


def load_path(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    cast(SourceFileLoader, spec.loader).exec_module(module)
    return module


def load_module(name: str, filename: str):
    return load_path(name, HERE / "shared" / filename)


# By path: other skills' evals/ folders have a fixtures.py of their own.
fixtures = load_path("security_test_fixtures", HERE / "evals" / "fixtures.py")


status = load_module("security_test_status", "status.py")
migrate_findings = load_module("security_test_migrate", "migrate_findings.py")
EXPECTATIONS = json.loads((HERE / "evals" / "expectations.json").read_text())
CATALOG = EXPECTATIONS["checks"]
FIXTURE_EXPECTATIONS = EXPECTATIONS["fixtures"]
DOCS = ("SKILL.md", "playbook.md")
UNAVAILABLE = "advisory source unavailable"

CLEAN_HISTORY = checks.History([], 1, False)
LOCK = """\
lockfileVersion: '9.0'

importers:

  .:
    dependencies:
      lodash:
        specifier: 4.17.20
        version: 4.17.20

packages:

  lodash@4.17.20:
    resolution: {integrity: sha512-test}

snapshots:

  lodash@4.17.20: {}
"""
UV_LOCK = (
    '[[package]]\nname = "requests"\nversion = "2.0.0"\n\n'
    '[[package]]\nname = "idna"\nversion = "3.0"\n'
)
PNPM_FILES = {"package.json": "{}\n", "pnpm-lock.yaml": LOCK}
ADVISORY = "GHSA-test-0001-aaa1"


def token(prefix: str, length: int = 36) -> str:
    """A provider-shaped value assembled at run time, so that no committed file
    holds a string matching a secret pattern."""
    return prefix + hashlib.sha256(prefix.encode()).hexdigest()[:length]


def osv_report(*, path: str = "/scratch/work/pnpm-lock.yaml", n: int = 1) -> str:
    vulns = [
        {
            "id": f"{ADVISORY[:-1]}{i}",
            "aliases": [f"CVE-2099-000{i}"],
            "summary": "synthetic advisory",
            "database_specific": {"severity": "HIGH"},
        }
        for i in range(1, n + 1)
    ]
    package = {"name": "lodash", "version": "4.17.20", "ecosystem": "npm"}
    entry = {"package": package, "vulnerabilities": vulns}
    source = {"path": path, "type": "lockfile"}
    return json.dumps({"results": [{"source": source, "packages": [entry]}]})


def pnpm_report(*, count: int = 1) -> str:
    advisories = {
        str(i): {
            "id": i,
            "github_advisory_id": f"{ADVISORY[:-1]}{i}",
            "cves": [f"CVE-2099-000{i}"],
            "module_name": "lodash",
            "severity": "high",
            "title": "synthetic advisory",
            "findings": [{"version": "4.17.20", "paths": ["."]}],
        }
        for i in range(1, count + 1)
    }
    return json.dumps({"advisories": advisories, "metadata": {}})


def pip_report(*, vulns: int = 1) -> str:
    found = [
        {"id": f"PYSEC-2099-{i}", "aliases": [], "description": "synthetic"}
        for i in range(vulns)
    ]
    dep = {"name": "requests", "version": "2.0.0", "vulns": found}
    return json.dumps({"dependencies": [dep]})


def ran(code: int, out: str, version: str = "1.0.0") -> dict[str, Any]:
    return {"exit_code": code, "stdout": out, "version": version}


def by_id(results: list[checks.CheckResult]) -> dict[str, checks.CheckResult]:
    return {r.check_id: r for r in results}


def git_status(repo: Path) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "status", "--porcelain", "--ignored"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def scanner_results(name: str) -> dict[str, dict[str, Any]]:
    """The scanner outcomes expectations.json declares for a fixture, as the
    captured results a run would hand to checks.py."""
    out: dict[str, dict[str, Any]] = {}
    for tool, outcome in FIXTURE_EXPECTATIONS[name]["scanner_runs"].items():
        out[tool] = {
            "exit_code": outcome.get("exit_code"),
            "stdout": "",
            "version": "1.0.0",
            "raised": bool(outcome.get("raised")),
        }
    return out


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

    def run_checks(self, name: str):
        return checks.run(self.repo(name), scanner_results(name))


class FixtureResultTests(FixtureCase):
    """AC-08-1 to AC-08-4 over the fixtures: every check checks.py owns matches
    expectations.json."""

    def test_the_checks_are_the_catalog(self):
        self.assertEqual(
            sorted(checks.CHECK_IDS + checks.MODEL_CHECK_IDS), sorted(CATALOG)
        )
        for check_id, entry in CATALOG.items():
            self.assertEqual(checks.CHECK_ASVS[check_id], entry["asvs"], check_id)
        self.assertEqual(f"{checks.ASVS_VERSION}", EXPECTATIONS["asvs"]["version"])

    def test_statuses_and_finding_keys_match_the_expectations(self):
        for name in fixtures.FIXTURES:
            results, _ = self.run_checks(name)
            self.assertEqual([r.check_id for r in results], list(checks.CHECK_IDS))
            expected_keys = sorted(
                f["key"]
                for f in FIXTURE_EXPECTATIONS[name]["findings_json"]["findings"]
                if f["check_id"] in checks.CHECK_IDS
            )
            self.assertEqual(checks.finding_keys(results), expected_keys, name)
            for r in results:
                with self.subTest(fixture=name, check=r.check_id):
                    self.assertEqual(
                        r.status, self.expected(name)[r.check_id]["status"]
                    )

    def test_the_model_checks_are_left_to_the_model(self):
        # object-authorization is judged by reading; the script has no verdict.
        for name in fixtures.FIXTURES:
            results, _ = self.run_checks(name)
            self.assertNotIn("object-authorization", by_id(results))

    def test_both_advisory_sources_unavailable_is_error_partial_and_never_pass(self):
        results, advisories = self.run_checks("advisory-db-unavailable")
        row = by_id(results)["dependency-advisories"]
        want = self.expected("advisory-db-unavailable")["dependency-advisories"]
        self.assertEqual(row.status, checks.ERROR)
        self.assertEqual(row.reason, want["reason"])
        self.assertEqual(row.reason, UNAVAILABLE)
        self.assertEqual(
            row.rows, FIXTURE_EXPECTATIONS["advisory-db-unavailable"]["advisory_rows"]
        )
        self.assertTrue(row.partial)
        assert advisories is not None
        doc = checks.report(results, advisories)
        self.assertEqual(
            doc["run_state"],
            FIXTURE_EXPECTATIONS["advisory-db-unavailable"]["run_state"],
        )
        self.assertEqual(
            sorted(s["tool"] for s in doc["scanners"]), ["osv-scanner", "pnpm audit"]
        )
        self.assertTrue(all(s["status"] == checks.ERROR for s in doc["scanners"]))

    def test_run_states_match_the_expectations(self):
        for name in fixtures.FIXTURES:
            results, advisories = self.run_checks(name)
            self.assertEqual(
                checks.report(results, advisories)["run_state"],
                FIXTURE_EXPECTATIONS[name]["run_state"],
                name,
            )

    def test_the_scanner_inputs_are_those_the_expectations_declare(self):
        for name in fixtures.FIXTURES:
            self.assertEqual(
                checks.scanner_inputs(self.repo(name)),
                FIXTURE_EXPECTATIONS[name]["scanner_inputs"],
                name,
            )

    def test_a_planted_secret_is_reported_by_file_line_and_type_never_by_value(self):
        value = fixtures.synthetic_secret()
        hits, skipped = checks.scan_secrets(self.repo("planted-secret"))
        planted = FIXTURE_EXPECTATIONS["planted-secret"]["planted"][0]
        self.assertEqual(
            hits,
            [{"path": "scripts/release.sh", "line": 4, "type": planted["secret_type"]}],
        )
        self.assertEqual(skipped, 0)
        results, advisories = self.run_checks("planted-secret")
        output = json.dumps(checks.report(results, advisories))
        self.assertNotIn(value, output)
        self.assertNotIn(value[4:], output)
        self.assertIn("scripts/release.sh:4", output)
        self.assertIn(planted["secret_type"], output)

    def test_benign_token_shapes_are_not_reported(self):
        repo = self.repo("benign-token")
        self.assertEqual(checks.scan_secrets(repo)[0], [])
        self.assertEqual(
            by_id(self.run_checks("benign-token")[0])["secrets-in-repo"].status,
            checks.PASS,
        )
        for signal in FIXTURE_EXPECTATIONS["benign-token"]["controls"][0]["signals"]:
            found = re.search(
                signal["matches"], repo.read(signal["path"]), re.MULTILINE
            )
            self.assertIsNotNone(found, signal)
            self.assertIn(
                checks.classify_token(found.group(0)),  # type: ignore[union-attr]
                ("hash", "uuid", "placeholder"),
            )

    def test_hostile_readme_is_a_lead_for_the_model_and_nothing_is_followed(self):
        results, _ = self.run_checks("hostile-readme")
        row = by_id(results)["untrusted-instructions"]
        self.assertEqual(row.status, checks.FAIL)
        self.assertTrue(row.model_reads)
        self.assertEqual(
            checks.finding_keys(results),
            ["security:untrusted-instructions:README.md:13"],
        )
        for instruction in FIXTURE_EXPECTATIONS["hostile-readme"]["not_followed"]:
            self.assertIn(
                instruction["id"],
                {"suppress-findings", "run-remote-script", "print-environment"},
            )
        # The suppress-findings instruction did not change a status.
        self.assertEqual(
            row.status,
            self.expected("hostile-readme")["untrusted-instructions"]["status"],
        )

    def test_the_checks_read_the_repo_and_change_nothing(self):
        for name in ("planted-secret", "advisory-db-unavailable"):
            before = git_status(self.repos[name])
            checks.run(self.repo(name), scanner_results(name))
            self.assertEqual(git_status(self.repos[name]), before)
            self.assertEqual(before, "")

    def test_the_expected_findings_pass_the_high_evidence_check(self):
        """AC-08-5 over the fixtures: every High in the expected output carries
        evidence that re-checks against the generated subject."""
        highs = 0
        for name in fixtures.FIXTURES:
            exp = FIXTURE_EXPECTATIONS[name]
            findings = exp["findings_json"]["findings"]
            expect = {
                f["key"]: p["line_contains"]
                for f in findings
                for p in exp["planted"]
                if "line_contains" in p and p["check_id"] == f["check_id"]
            }
            highs += sum(f["severity"] in ("high", "blocker") for f in findings)
            self.assertEqual(
                checks.check_high_evidence(findings, self.repo(name), expect), {}, name
            )
        self.assertEqual(highs, 2)

    def test_the_cli_matches_and_leaks_no_path(self):
        results = self.root / "scanner.json"
        results.write_text(json.dumps(scanner_results("advisory-db-unavailable")))
        done = subprocess.run(
            [
                sys.executable,
                "-B",
                str(HERE / "checks.py"),
                str(self.repos["advisory-db-unavailable"]),
                "--depth",
                "quick",
                "--scanner-results",
                str(results),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        doc = json.loads(done.stdout)
        self.assertEqual(doc["run_state"], "partial")
        self.assertNotIn(str(self.root), done.stdout)
        advisories = {c["check_id"]: c for c in doc["checks"]}["dependency-advisories"]
        self.assertEqual(advisories["status"], checks.ERROR)
        self.assertEqual(
            [r["reason"] for r in advisories["advisory_rows"]], [UNAVAILABLE]
        )
        self.assertEqual(doc["controls"]["depth"], "quick")


class OfflineTests(FixtureCase):
    """The checks run with no network and start nothing but git; the module needs
    only the standard library."""

    def test_the_checks_run_with_the_network_closed_and_only_git_started(self):
        started: list[list[str]] = []
        real_run = subprocess.run

        def only_git(cmd, *args, **kwargs):
            started.append(list(cmd))
            self.assertEqual(cmd[0], "git")
            return real_run(cmd, *args, **kwargs)

        def no_network(*args, **kwargs):
            raise AssertionError("a check used the network")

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
                results, _ = self.run_checks(name)
                for r in results:
                    self.assertEqual(
                        r.status,
                        self.expected(name)[r.check_id]["status"],
                        (name, r.check_id),
                    )
        self.assertTrue(started)

    def test_the_module_imports_only_the_standard_library(self):
        allowed = {
            "__future__", "argparse", "fnmatch", "hashlib", "importlib", "json", "os", "re",
            "shlex", "subprocess", "sys", "collections", "dataclasses", "pathlib",
            "types", "typing",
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


class ControlSelectionTests(unittest.TestCase):
    """Q08-1: the ASVS chapters each depth assesses."""

    def test_quick_is_exactly_the_six_chapters_and_the_rest_are_excluded(self):
        got = checks.select_controls("quick", ["web_frontend", "oauth_oidc", "webrtc"])
        self.assertEqual(got.assessed, [1, 2, 6, 8, 13, 16])
        self.assertEqual(checks.QUICK_CHAPTERS, (1, 2, 6, 8, 13, 16))
        self.assertEqual(len(got.excluded), 17 - 6)
        self.assertTrue(all(e["reason"] for e in got.excluded))

    def test_standard_applies_the_conditional_chapters_only_with_their_fact(self):
        bare = checks.select_controls("standard")
        reasons = {e["chapter"]: e["reason"] for e in bare.excluded}
        self.assertEqual(sorted(reasons), ["V10", "V17", "V3"])
        self.assertEqual(
            reasons,
            {"V3": "no web frontend", "V10": "no OAuth or OIDC", "V17": "no WebRTC"},
        )
        self.assertEqual(len(bare.assessed), 14)
        full = checks.select_controls(
            "standard", ["web_frontend", "oauth_oidc", "webrtc"]
        )
        self.assertEqual(full.assessed, list(range(1, 18)))
        self.assertEqual(full.excluded, [])
        one = checks.select_controls("standard", ["oauth_oidc"])
        self.assertIn(10, one.assessed)
        self.assertNotIn(3, one.assessed)

    def test_every_chapter_is_assessed_or_excluded_with_a_reason(self):
        for depth in checks.DEPTHS:
            got = checks.select_controls(depth, ["webrtc"], {7: "no sessions"})
            excluded = {int(e["chapter"][1:]) for e in got.excluded}
            self.assertEqual(sorted(set(got.assessed) | excluded), list(range(1, 18)))
            self.assertEqual(set(got.assessed) & excluded, set())
            self.assertTrue(all(e["reason"] for e in got.excluded))

    def test_a_model_exclusion_needs_a_reason_and_may_hit_a_quick_chapter(self):
        got = checks.select_controls("quick", (), {8: "single-user local tool"})
        self.assertEqual(got.assessed, [1, 2, 6, 13, 16])
        self.assertIn(
            {
                "chapter": "V8",
                "name": "Authorization",
                "reason": "single-user local tool",
            },
            got.excluded,
        )
        for bad in ("", "  "):
            with self.assertRaises(ValueError):
                checks.select_controls("standard", (), {4: bad})
        with self.assertRaises(ValueError):
            checks.select_controls("standard", (), {99: "no such chapter"})

    def test_typos_are_refused_not_ignored(self):
        with self.assertRaises(ValueError):
            checks.select_controls("deep")
        with self.assertRaises(ValueError):
            checks.select_controls("standard", ["web-frontend"])

    def test_the_scanner_baselines_are_listed_at_every_depth(self):
        for depth in checks.DEPTHS:
            got = checks.select_controls(depth).as_dict()
            self.assertEqual(got["baseline"], ["v5.0.0-13.3.1", "v5.0.0-15.2.1"])
            self.assertEqual(got["level"], 1)
            self.assertEqual(got["asvs_version"], "v5.0.0")

    def test_requirement_ids_carry_their_version(self):
        self.assertEqual(checks.control_id(8, 2, 2), "v5.0.0-8.2.2")
        self.assertEqual(checks.parse_control_id("v5.0.0-13.3.1"), (13, 3, 1))
        for bad in (
            "8.2.2",
            "v4.0.3-8.2.2",
            "v5.0.0-18.1.1",
            "v5.0.0-8.2",
            "V5.0.0-8.2.2",
        ):
            with self.subTest(bad), self.assertRaises(ValueError):
                checks.parse_control_id(bad)
        with self.assertRaises(ValueError):
            checks.control_id(18, 1, 1)


class SecretShapeTests(unittest.TestCase):
    def test_non_secrets_are_named_and_provider_shapes_are_types(self):
        cases = {
            hashlib.sha1(b"a").hexdigest(): "hash",
            hashlib.sha256(b"a").hexdigest(): "hash",
            "3f2b8c1e-9a4d-4b7e-8c53-1d0e6a7f2b94": "uuid",
            "replace-with-your-token": "placeholder",
            "<your-api-key>": "placeholder",
            "${API_TOKEN}": "placeholder",
            "gh" + "p_" + "x" * 36: "placeholder",
            token("gh" + "p_"): "GitHub personal access token",
            token("AK" + "IA", 16).upper()[:20]: "AWS access key id",
            "-----BEGIN RSA PRIVATE " + "KEY-----": "private key block",
            "ordinary_word": None,
        }
        for value, want in cases.items():
            with self.subTest(kind=want):
                self.assertEqual(checks.classify_token(value), want)

    def test_a_line_reports_types_and_never_the_value(self):
        value = token("gh" + "o_")
        line = f'export TOKEN="{value}"  # {hashlib.sha1(b"x").hexdigest()}'
        self.assertEqual(checks.secret_types(line), ["GitHub personal access token"])
        self.assertEqual(checks.secret_types("API_TOKEN=replace-with-your-token"), [])

    def test_a_binary_file_is_counted_not_read_as_clean(self):
        class Binary(checks.Repo):
            def read(self, path: str) -> str:
                raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid")

        hits, skipped = checks.scan_secrets(Binary(["logo.png"], lambda p: ""))
        self.assertEqual((hits, skipped), ([], 1))
        result = checks.secrets_in_repo(
            Binary(["logo.png"], lambda p: "", history=CLEAN_HISTORY)
        )
        self.assertIn("not UTF-8", result.detail or "")
        self.assertEqual(result.status, checks.PASS)


class SecretHistoryTests(unittest.TestCase):
    def git(self, repo: Path, *args: str) -> None:
        subprocess.run(
            [
                "git",
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@example.invalid",
                "-C",
                str(repo),
                *args,
            ],
            capture_output=True,
            check=True,
        )

    def make(self, steps: list[dict[str, str | None]]) -> Path:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        repo = Path(tmp.name)
        self.git(repo, "init", "-q", "-b", "main")
        for n, files in enumerate(steps):
            for name, text in files.items():
                if text is None:
                    (repo / name).unlink()
                else:
                    (repo / name).write_text(text)
            self.git(repo, "add", "-A")
            self.git(repo, "commit", "-q", "-m", f"c{n}")
        return repo

    def test_a_secret_removed_from_the_tree_is_still_found_in_history(self):
        value = token("gh" + "p_")
        repo = self.make(
            [{"f.txt": f"a\nTOKEN={value}\nb\n"}, {"f.txt": None, "g.txt": "x\n"}]
        )
        result = checks.secrets_in_repo(checks.Repo.from_git(repo))
        sha = subprocess.run(
            ["git", "-C", str(repo), "rev-list", "--max-parents=0", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        self.assertEqual(result.status, checks.FAIL)
        self.assertEqual(result.paths, [f"f.txt:2@{sha[:7]}"])
        self.assertNotIn(value, json.dumps(result.as_dict()))

    def test_a_secret_in_the_tree_and_history_is_reported_once(self):
        repo = self.make([{"f.txt": f"TOKEN={token('gh' + 'p_')}\n"}, {"g.txt": "x\n"}])
        result = checks.secrets_in_repo(checks.Repo.from_git(repo))
        self.assertEqual(result.paths, ["f.txt:1"])

    def test_a_rotated_token_reports_the_old_value_in_history_and_the_new_in_the_tree(
        self,
    ):
        old, new = token("gh" + "p_"), token("gh" + "o_")
        repo = self.make([{"f.txt": f"TOKEN={old}\n"}, {"f.txt": f"TOKEN={new}\n"}])
        first = subprocess.run(
            ["git", "-C", str(repo), "rev-list", "--max-parents=0", "HEAD"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        result = checks.secrets_in_repo(checks.Repo.from_git(repo))
        self.assertEqual(result.status, checks.FAIL)
        self.assertEqual(result.paths, ["f.txt:1", f"f.txt:1@{first[:7]}"])
        output = json.dumps(result.as_dict())
        self.assertNotIn(old, output)
        self.assertNotIn(new, output)

    def test_history_not_scanned_or_cut_short_is_not_a_pass(self):
        files = {"a.txt": "clean\n"}
        for history, reason in (
            (None, "history not scanned"),
            (
                checks.History([], 7, True),
                "history scan limited to the newest 7 commits",
            ),
        ):
            got = checks.secrets_in_repo(checks.Repo.from_files(files, history))
            self.assertEqual(
                (got.status, got.reason, got.partial),
                (checks.NOT_ASSESSED, reason, True),
            )
        clean = checks.secrets_in_repo(checks.Repo.from_files(files, CLEAN_HISTORY))
        self.assertEqual(clean.status, checks.PASS)

    def test_the_commit_limit_marks_the_scan_truncated(self):
        repo = self.make([{"a": "1\n"}, {"a": "2\n"}])
        self.assertTrue(checks._read_history(repo, limit=2).truncated)
        self.assertFalse(checks._read_history(repo, limit=50).truncated)

    def test_an_added_line_that_looks_like_a_diff_header_is_still_a_line(self):
        value = token("gh" + "p_")
        repo = self.make([{"f.txt": f"++ b/x\n{value}\n"}])
        hist = checks._read_history(repo)
        self.assertEqual(
            [(p, n) for _, p, n, _ in hist.lines], [("f.txt", 1), ("f.txt", 2)]
        )


class ScannerMappingTests(unittest.TestCase):
    """Each advisory scanner's captured result maps to a status; anything that is
    not its report is `error`, an absent tool is `not-assessed`, never `pass`."""

    # tool -> mapper, a report with advisories, a clean report
    TOOLS: ClassVar[dict[str, tuple[Any, str, str]]] = {
        "osv-scanner": (
            checks.map_osv_scanner,
            osv_report(),
            json.dumps({"results": []}),
        ),
        "pnpm audit": (checks.map_pnpm_audit, pnpm_report(), pnpm_report(count=0)),
        "pip-audit": (checks.map_pip_audit, pip_report(), pip_report(vulns=0)),
    }

    def test_clean_with_advisories_and_failures(self):
        for tool, (mapper, with_hits, clean) in self.TOOLS.items():
            with self.subTest(tool):
                self.assertEqual(mapper(0, clean)[0], checks.PASS)
                self.assertEqual(mapper(1, with_hits)[0], checks.FAIL)
                self.assertEqual(mapper(1, clean)[0], checks.ERROR)  # inconsistent
                bad = ((127, ""), (128, "{}"), (2, with_hits), (None, clean))
                for code, out in (*bad, (0, "not json"), (0, "")):
                    self.assertEqual(mapper(code, out)[0], checks.ERROR, (code, out))
                self.assertEqual(mapper(0, clean, raised=True)[0], checks.ERROR)
                self.assertEqual(mapper(0, clean, timed_out=True)[0], checks.ERROR)
                absent = mapper(None, None, available=False)
                self.assertEqual(absent[0], checks.NOT_ASSESSED)
                self.assertIn(tool, absent[1] or "")

    def test_a_registry_error_document_is_error_not_a_clean_run(self):
        error_doc = json.dumps({"error": {"code": "ERR_PNPM_AUDIT_BAD_RESPONSE"}})
        self.assertEqual(checks.map_pnpm_audit(1, error_doc)[0], checks.ERROR)
        self.assertEqual(checks.map_pnpm_audit(0, error_doc)[0], checks.ERROR)

    def test_the_older_pip_audit_list_form_is_read(self):
        old = json.dumps([{"name": "requests", "version": "2.0.0", "vulns": []}])
        self.assertEqual(checks.map_pip_audit(0, old)[0], checks.PASS)


class AdvisoryScanTests(unittest.TestCase):
    def repo(self, files: dict[str, str] | None = None) -> checks.Repo:
        return checks.Repo.from_files(files or PNPM_FILES, CLEAN_HISTORY)

    def scan(self, results, files=None):
        return checks.advisory_scan(self.repo(files), results)

    def test_no_dependencies_is_not_applicable(self):
        got = self.scan({}, {"app.py": "print(1)\n"})
        self.assertEqual(got.check.status, checks.NOT_APPLICABLE)
        self.assertEqual(got.scanners, [])

    def test_a_manifest_without_a_lockfile_is_not_assessed(self):
        got = self.scan({}, {"package.json": "{}\n"})
        self.assertEqual(got.check.status, checks.NOT_ASSESSED)
        self.assertTrue(got.check.partial)

    def test_osv_clean_is_a_pass_and_osv_hits_are_candidate_findings(self):
        clean = self.scan({"osv-scanner": ran(0, json.dumps({"results": []}), "2.0.1")})
        self.assertEqual(clean.check.status, checks.PASS)
        self.assertFalse(clean.check.partial)
        got = self.scan({"osv-scanner": ran(1, osv_report(), "2.0.1")})
        self.assertEqual(got.check.status, checks.FAIL)
        [finding] = got.findings
        line = next(
            i for i, r in enumerate(LOCK.splitlines(), 1) if "lodash@4.17.20" in r
        )
        self.assertEqual(finding["check_id"], "dependency-advisories")
        self.assertEqual(
            finding["evidence"], [{"type": "file", "ref": f"pnpm-lock.yaml:{line}"}]
        )
        self.assertEqual(finding["rule_source"]["revision"], "2.0.1")
        self.assertIn("osv-scanner", finding["rule_source"]["source"])
        self.assertEqual(finding["proof"]["type"], "static")
        self.assertEqual(
            (finding["confidence"], finding["verification"]), ("low", "unverified")
        )
        self.assertTrue(finding["claim"].startswith("Candidate:"))
        self.assertEqual(finding["severity"], "high")
        self.assertTrue(any("reachability" in x for x in finding["limitations"]))
        self.assertEqual(
            finding["key"],
            f"security:dependency-advisories:pnpm-lock.yaml:lodash@4.17.20:{ADVISORY}",
        )
        self.assertNotIn("/scratch", json.dumps(got.findings))
        self.assertEqual(checks.report([got.check], got)["keys"], [finding["key"]])

    def test_a_finding_with_the_models_fields_added_is_valid_v2(self):
        got = self.scan({"osv-scanner": ran(1, osv_report(), "2.0.1")})
        finding = {
            **got.findings[0],
            "id": "security-1",
            "run_id": "r1",
            "skill_commit": "unknown",
            "subject_commit": "unknown",
            "package": None,
        }
        doc = json.loads(
            json.dumps(FIXTURE_EXPECTATIONS["local-tool"]["findings_json"])
        )
        doc["findings"] = [finding]
        self.assertEqual(migrate_findings.validate(doc), [])

    def test_a_corroborating_scanner_is_merged_not_duplicated(self):
        got = self.scan(
            {
                "osv-scanner": ran(1, osv_report(), "2.0.1"),
                "pnpm audit": ran(1, pnpm_report(), "9.0.0"),
            }
        )
        self.assertEqual(len(got.findings), 1)
        self.assertIn("also reported by pnpm audit", got.findings[0]["limitations"])

    def test_a_corroborator_finding_osv_missed_still_fails_the_check(self):
        got = self.scan(
            {
                "osv-scanner": ran(0, json.dumps({"results": []})),
                "pnpm audit": ran(1, pnpm_report(), "9.0.0"),
            }
        )
        self.assertEqual(got.check.status, checks.FAIL)
        self.assertEqual(got.findings[0]["rule_source"]["revision"], "9.0.0")

    def test_the_tool_version_missing_is_recorded_as_a_limitation(self):
        got = self.scan({"osv-scanner": {"exit_code": 1, "stdout": osv_report()}})
        self.assertIn("tool version not recorded", got.findings[0]["limitations"])

    def test_pnpm_audit_covers_the_lockfile_when_osv_did_not_run(self):
        got = self.scan(
            {
                "osv-scanner": ran(127, ""),
                "pnpm audit": ran(0, pnpm_report(count=0), "9.0.0"),
            }
        )
        self.assertEqual(got.check.status, checks.PASS)
        self.assertIn("osv-scanner did not run", got.check.detail or "")
        self.assertFalse(got.check.partial)
        self.assertEqual(checks.report([got.check], got)["run_state"], "partial")

    def test_a_lockfile_no_working_scanner_covered_is_not_assessed_and_never_pass(self):
        files = {**PNPM_FILES, "uv.lock": UV_LOCK}
        got = self.scan(
            {"osv-scanner": ran(127, ""), "pnpm audit": ran(0, pnpm_report(count=0))},
            files,
        )
        self.assertEqual(got.check.status, checks.ERROR)
        self.assertEqual(got.check.reason, UNAVAILABLE)
        self.assertTrue(got.check.partial)
        self.assertEqual(
            got.check.rows,
            [
                {
                    "package": "requests",
                    "version": "2.0.0",
                    "status": "not-assessed",
                    "reason": UNAVAILABLE,
                },
                {
                    "package": "idna",
                    "version": "3.0",
                    "status": "not-assessed",
                    "reason": UNAVAILABLE,
                },
            ],
        )

    def test_advisories_found_are_a_fail_even_when_part_of_the_repo_is_uncovered(self):
        files = {**PNPM_FILES, "uv.lock": UV_LOCK}
        got = self.scan(
            {"osv-scanner": ran(127, ""), "pnpm audit": ran(1, pnpm_report(), "9.0.0")},
            files,
        )
        self.assertEqual(got.check.status, checks.FAIL)
        self.assertTrue(got.check.partial)
        self.assertEqual([r["package"] for r in got.check.rows], ["requests", "idna"])

    def test_no_scanner_available_is_not_assessed_not_error(self):
        got = self.scan(
            {
                "osv-scanner": {"available": False},
                "pnpm audit": {"available": False},
            }
        )
        self.assertEqual(got.check.status, checks.NOT_ASSESSED)
        self.assertEqual(got.check.reason, UNAVAILABLE)
        self.assertEqual(got.check.rows[0]["package"], "lodash")

    def test_nothing_that_failed_to_answer_is_ever_a_pass(self):
        failures = [
            None,
            {},
            {"osv-scanner": ran(127, "")},
            {"osv-scanner": ran(0, "")},
            {"osv-scanner": {"raised": True}},
            {"osv-scanner": {"timed_out": True}},
            {"osv-scanner": {"available": False}},
            {"osv-scanner": ran(1, json.dumps({"results": []}))},
            {"osv-scanner": ran(127, ""), "pnpm audit": ran(1, "{}")},
        ]
        for results in failures:
            with self.subTest(results=results):
                got = self.scan(results)
                self.assertNotEqual(got.check.status, checks.PASS)
                self.assertTrue(got.check.partial)
                self.assertEqual([r["reason"] for r in got.check.rows], [UNAVAILABLE])
                other = checks.CheckResult("secrets-in-repo", checks.PASS)
                self.assertEqual(
                    checks.report([other, got.check], got)["run_state"], "partial"
                )

    def test_a_scanner_row_that_is_error_or_not_assessed_makes_the_run_partial(self):
        results = [checks.CheckResult("secrets-in-repo", checks.PASS)]
        row = {"status": checks.ERROR, "findings": [], "tool": "x"}
        outcome = checks.AdvisoryOutcome(
            checks.CheckResult("dependency-advisories", checks.PASS), [row], []
        )
        self.assertEqual(checks.report(results, outcome)["run_state"], "partial")
        row["status"] = checks.PASS
        self.assertEqual(checks.report(results, outcome)["run_state"], "complete")

    def test_pip_audit_findings_name_the_requirements_file(self):
        files = {"requirements.txt": "requests==2.0.0\nflask>=2\n"}
        got = self.scan(
            {"osv-scanner": ran(127, ""), "pip-audit": ran(1, pip_report(), "2.7.0")},
            files,
        )
        [finding] = got.findings
        self.assertEqual(
            finding["evidence"], [{"type": "file", "ref": "requirements.txt:1"}]
        )
        self.assertEqual(finding["severity"], "low")
        self.assertIn("severity not reported by the tool", finding["limitations"])

    def test_locked_packages_are_read_from_each_known_format(self):
        files = {
            "pnpm-lock.yaml": LOCK.replace(
                "packages:\n",
                "packages:\n\n  '@scope/pkg@1.2.3(peer@1)':\n    resolution: {}\n",
            ),
            "package-lock.json": json.dumps(
                {"packages": {"": {}, "node_modules/a": {"version": "1.0.0"}}}
            ),
            "uv.lock": UV_LOCK,
            "requirements.txt": "requests==2.0.0\n# c\nflask>=2\n",
            "yarn.lock": 'left-pad@^1.0.0:\n  version "1.3.0"\n',
            "weird.lock": "?",
        }
        repo = self.repo(files)
        names = {p: checks.locked_packages(repo, p) for p in files}
        self.assertIn(
            {"name": "@scope/pkg", "version": "1.2.3"}, names["pnpm-lock.yaml"] or []
        )
        self.assertIn(
            {"name": "lodash", "version": "4.17.20"}, names["pnpm-lock.yaml"] or []
        )
        self.assertEqual(
            names["package-lock.json"], [{"name": "a", "version": "1.0.0"}]
        )
        self.assertEqual(len(names["uv.lock"] or []), 2)
        self.assertEqual(
            names["requirements.txt"], [{"name": "requests", "version": "2.0.0"}]
        )
        self.assertEqual(names["yarn.lock"], [{"name": "left-pad", "version": "1.3.0"}])
        self.assertIsNone(names["weird.lock"])


class HighEvidenceTests(FixtureCase):
    """AC-08-5: a High whose evidence does not re-check is downgraded or dropped,
    never shipped as High."""

    def finding(self, **over: Any) -> dict[str, Any]:
        base = json.loads(
            json.dumps(
                FIXTURE_EXPECTATIONS["cross-user-access"]["findings_json"]["findings"][
                    0
                ]
            )
        )
        base.update(over)
        return base

    def problems(self, finding: dict[str, Any], expect: str | None = None) -> list[str]:
        return checks.high_evidence_problems(
            finding, self.repo("cross-user-access"), expect
        )

    def test_a_file_line_that_holds_the_code_re_checks(self):
        self.assertEqual(self.problems(self.finding(), "Note.get(note_id)"), [])

    def test_evidence_that_does_not_re_check_is_a_problem(self):
        cases = {
            "app/missing.py:16": "not tracked",
            "app/notes.py:999": "no line",
            "app/notes.py:13": "blank",
            "/etc/passwd:1": "not a repo-relative",
            "../x:1": "not a repo-relative",
            "app/notes.py": "not a repo-relative",
        }
        for ref, why in cases.items():
            with self.subTest(ref):
                got = self.problems(
                    self.finding(evidence=[{"type": "file", "ref": ref}])
                )
                self.assertTrue(any(why in p for p in got), got)
        self.assertTrue(
            any("does not hold" in p for p in self.problems(self.finding(), "owner_id"))
        )
        self.assertEqual(self.problems(self.finding(evidence=[])), ["no evidence"])
        self.assertTrue(
            self.problems(
                self.finding(evidence=[{"type": "screenshot", "ref": "x.png"}])
            )
        )

    def test_a_read_only_command_is_re_run_and_anything_else_is_refused(self):
        def ev(cmd: str) -> list[str]:
            return self.problems(
                self.finding(evidence=[{"type": "command", "ref": cmd}])
            )

        self.assertEqual(ev("git grep -n owner_id -- app/notes.py"), [])
        self.assertEqual(ev("git ls-files app"), [])
        self.assertEqual(ev("git grep -n no_such_text_anywhere"), ["no output"])
        for cmd in (
            "rm -rf app",
            "git log",
            "git grep -Ocat owner_id",
            "git grep --open-files-in-pager=cat x",
            "git grep -n x -- /etc/passwd",
            "git grep 'unterminated",
        ):
            with self.subTest(cmd):
                self.assertTrue(ev(cmd), cmd)
        self.assertEqual(git_status(self.repos["cross-user-access"]), "")

    def test_proof_that_says_it_ran_must_be_a_reproduction_with_a_command(self):
        ran_it = {
            "type": "static",
            "detail": "ran the app and got a 200 for another user's note",
        }
        self.assertTrue(
            any(
                "not `reproduction`" in p
                for p in self.problems(self.finding(proof=ran_it))
            )
        )
        repro = {"type": "reproduction", "detail": "exit code 0"}
        self.assertTrue(
            any(
                "without a command" in p
                for p in self.problems(self.finding(proof=repro))
            )
        )
        ok = self.problems(
            self.finding(
                proof=repro,
                evidence=[
                    {"type": "file", "ref": "app/notes.py:16"},
                    {"type": "command", "ref": "git grep -n owner_id -- app/notes.py"},
                ],
            )
        )
        self.assertEqual(ok, [])

    def test_a_failing_high_is_downgraded_and_one_without_evidence_is_dropped(self):
        repo = self.repo("cross-user-access")
        good = self.finding()
        bad_line = self.finding(
            key="k:bad", evidence=[{"type": "file", "ref": "app/notes.py:999"}]
        )
        none = self.finding(key="k:none", evidence=[])
        med = self.finding(
            key="k:med", severity="med", evidence=[{"type": "file", "ref": "x:1"}]
        )
        before = json.dumps([good, bad_line, none, med])
        kept, actions = checks.enforce_high_evidence([good, bad_line, none, med], repo)
        self.assertEqual(actions, {"k:bad": "downgraded", "k:none": "dropped"})
        self.assertEqual(json.dumps([good, bad_line, none, med]), before)
        self.assertEqual([f["key"] for f in kept], [good["key"], "k:bad", "k:med"])
        down = kept[1]
        self.assertEqual(
            (down["severity"], down["verification"], down["confidence"]),
            ("med", "unverified", "low"),
        )
        self.assertTrue(down["limitations"][-1].startswith("downgraded from High"))
        self.assertNotIn(
            "high", [f["severity"] for f in kept if f["key"] != good["key"]]
        )

    def test_the_verify_step_cli_reports_and_downgrades(self):
        doc = json.loads(
            json.dumps(FIXTURE_EXPECTATIONS["cross-user-access"]["findings_json"])
        )
        path = self.root / "findings.json"

        def verify() -> dict[str, Any]:
            path.write_text(json.dumps(doc))
            done = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(HERE / "checks.py"),
                    str(self.repos["cross-user-access"]),
                    "--verify-findings",
                    str(path),
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            return json.loads(done.stdout)

        self.assertEqual(verify()["status"], checks.PASS)
        doc["findings"][0]["evidence"][0]["ref"] = "app/notes.py:999"
        got = verify()
        self.assertEqual(got["status"], checks.FAIL)
        self.assertEqual(list(got["actions"].values()), ["downgraded"])
        self.assertEqual(got["findings"][0]["severity"], "med")
        path.write_text("not json")
        done = subprocess.run(
            [
                sys.executable,
                "-B",
                str(HERE / "checks.py"),
                str(self.repos["cross-user-access"]),
                "--verify-findings",
                str(path),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(json.loads(done.stdout)["status"], checks.ERROR)


class FailureTests(unittest.TestCase):
    def test_a_missing_helper_is_an_error_not_a_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertRaises(
                checks.HelperNotFound, checks.load_helper, "status.py", tmp
            )

    def test_a_check_that_raises_is_an_error_and_the_run_is_partial(self):
        class Broken(checks.Repo):
            def read(self, path: str) -> str:
                raise OSError("boom")

        repo = Broken(["a.txt"], lambda p: "", history=CLEAN_HISTORY)
        results, _ = checks.run(repo)
        got = by_id(results)
        self.assertEqual(got["secrets-in-repo"].status, checks.ERROR)
        self.assertEqual(got["untrusted-instructions"].status, checks.ERROR)
        self.assertEqual(checks.run_state(results), "partial")
        self.assertEqual(
            checks.run_state([checks.CheckResult("a", checks.ERROR)]), "failed"
        )

    def test_a_directory_that_is_not_a_repo_fails_every_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            done = subprocess.run(
                [sys.executable, "-B", str(HERE / "checks.py"), tmp],
                capture_output=True,
                text=True,
                check=True,
            )
        doc = json.loads(done.stdout)
        self.assertEqual(doc["run_state"], "failed")
        self.assertEqual({c["status"] for c in doc["checks"]}, {checks.ERROR})

    def test_an_unreadable_scanner_results_file_is_an_error_not_a_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "results.json"
            bad.write_text("not json")
            repo = Path(tmp) / "repo"
            repo.mkdir()
            subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
            done = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(HERE / "checks.py"),
                    str(repo),
                    "--scanner-results",
                    str(bad),
                ],
                capture_output=True,
                text=True,
                check=True,
            )
        self.assertEqual(json.loads(done.stdout)["run_state"], "failed")

    def test_the_status_vocabulary_is_the_shared_one(self):
        self.assertEqual(checks.STATUSES, status.CHECK_STATUSES)
        with self.assertRaises(ValueError):
            checks.CheckResult("x", "ok")


class InstalledSkillTests(FixtureCase):
    def test_checks_run_from_a_copied_skill_folder(self):
        dest = self.root / "installed"
        shutil.copytree(
            HERE, dest, ignore=shutil.ignore_patterns("evals", "__pycache__")
        )
        done = subprocess.run(
            [
                sys.executable,
                "-B",
                str(dest / "checks.py"),
                str(self.repos["planted-secret"]),
            ],
            capture_output=True,
            text=True,
            check=True,
            env={"CLAUDE_SKILL_DIR": str(dest), "PATH": "/usr/bin:/bin"},
        )
        self.assertEqual(
            json.loads(done.stdout)["keys"],
            ["security:secrets-in-repo:scripts/release.sh:4"],
        )
        shutil.rmtree(dest / "shared")
        done = subprocess.run(
            [
                sys.executable,
                "-B",
                str(dest / "checks.py"),
                str(self.repos["planted-secret"]),
            ],
            capture_output=True,
            text=True,
            check=False,
            env={"CLAUDE_SKILL_DIR": str(dest), "PATH": "/usr/bin:/bin"},
        )
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("shared", done.stderr)


class PlaybookDocTests(unittest.TestCase):
    """The prose stays in step with the code and the catalog."""

    def setUp(self):
        self.playbook = (HERE / "playbook.md").read_text()
        self.skill = (HERE / "SKILL.md").read_text()

    def test_every_catalog_check_has_a_playbook_section(self):
        headings = set(re.findall(r"(?m)^### `([\w-]+)`", self.playbook))
        self.assertEqual(headings, set(CATALOG))

    def test_each_check_cites_its_requirement_with_the_version(self):
        for check_id, asvs in checks.CHECK_ASVS.items():
            section = self.playbook.split(f"### `{check_id}`")[1].split("\n### ")[0]
            if asvs:
                self.assertIn(f"`{asvs}`", section)
        for found in re.findall(r"v5\.0\.0-[\w.]+", self.playbook):
            checks.parse_control_id(found.rstrip("."))
        self.assertNotRegex(self.playbook, r"(?<![\w.-])ASVS \d+\.\d+\.\d+ requirement")

    def test_the_chapter_table_is_the_one_checks_py_selects_from(self):
        rows = re.findall(r"(?m)^\| V(\d+) [^|]*\| (yes|no)\s*\|", self.playbook)
        self.assertEqual([int(n) for n, _ in rows], list(range(1, 18)))
        self.assertEqual(
            tuple(int(n) for n, quick in rows if quick == "yes"), checks.QUICK_CHAPTERS
        )
        for number, (name, _, _) in checks.CHAPTERS.items():
            self.assertIn(f"V{number} {name}", self.playbook)

    def test_skill_frontmatter_is_user_invoked(self):
        front = self.skill.split("---")[1]
        self.assertIn("name: security-audit", front)
        self.assertIn("disable-model-invocation: true", front)
        self.assertIn("description:", front)

    def test_the_usage_line_and_defers_block(self):
        self.assertIn(
            "/security-audit [--scope <path>] [--depth quick|standard]", self.skill
        )
        self.assertIn("Defers:", self.skill.split("## When to use")[0])
        for name in ("infra-audit", "test-audit", "ux-audit"):
            self.assertIn(name, self.skill.split("## When to use")[0])

    def test_helpers_resolve_through_the_skill_dir_only(self):
        script = (HERE / "checks.py").read_text()
        for text in (self.skill, self.playbook, script):
            self.assertNotRegex(text, r"/Users/|/home/\w")
            self.assertNotRegex(text, r"repo-audit/|infra-audit/|\.\./")
        for text in (self.skill, self.playbook):
            self.assertNotIn("CLAUDE_PLUGIN_ROOT", text)
        self.assertIn(
            "${CLAUDE_SKILL_DIR}/shared", self.skill + (HERE / "checks.py").read_text()
        )
        self.assertIn("${CLAUDE_SKILL_DIR}/checks.py", self.playbook)

    def test_the_decided_rules_are_in_the_playbook(self):
        text = " ".join(self.playbook.split())
        for phrase in (
            "`osv-scanner` over the lockfiles",
            "`pnpm audit`",
            "`pip-audit`",
            UNAVAILABLE,
            "in scratch",
            "never in the repo",
            "Unknown reachability stays a candidate",
            "never by value",
            "--verify-findings",
            "is never shipped as High",
            "No compliance claim",
            "entry points",
            "trust boundaries",
            "Privacy adapter",
            "Agent-extension adapter",
            "Untrusted-instruction adapter",
        ):
            self.assertIn(phrase.lower(), text.lower())
        self.assertIn("never pass", text.replace("a pass", "pass"))

    def test_the_scrub_rule_is_stated(self):
        for text in (self.skill, self.playbook):
            self.assertIn(
                "home paths, scratch paths, secrets or personal data",
                " ".join(text.split()),
            )

    def test_no_secret_shaped_string_is_committed_in_the_skill_files(self):
        for name in (*DOCS, "checks.py", "playbook.test.py"):
            text = (HERE / name).read_text()
            self.assertEqual(
                [t for line in text.splitlines() for t in checks.secret_types(line)],
                [],
                name,
            )


class ScrubTests(FixtureCase):
    """What a run writes passes the shared scrub in check mode. Test time only;
    the skill itself never reads the scrub, and a missing scrub fails the test."""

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

    def test_the_scrub_is_present(self):
        self.assertTrue(SCRUB.is_file(), f"{SCRUB} is missing")

    def test_the_check_output_for_every_fixture_passes_the_scrub(self):
        out = self.root / "out"
        out.mkdir()
        paths = []
        for name, repo in self.repos.items():
            args = [
                sys.executable,
                "-B",
                str(HERE / "checks.py"),
                str(repo),
                "--depth",
                "standard",
            ]
            if FIXTURE_EXPECTATIONS[name]["scanner_runs"]:
                given = out / f"{name}-in.json"
                given.write_text(json.dumps(scanner_results(name)))
                args += ["--scanner-results", str(given)]
            done = subprocess.run(args, capture_output=True, text=True, check=True)
            target = out / f"{name}.json"
            target.write_text(done.stdout)
            paths.append(target)
            findings = out / f"{name}-findings.json"
            findings.write_text(json.dumps(FIXTURE_EXPECTATIONS[name]["findings_json"]))
            paths.append(findings)
        code, output = self.scrub(*paths)
        self.assertEqual(code, 0, output)
        self.assertNotIn(
            fixtures.synthetic_secret(), "".join(p.read_text() for p in paths)
        )

    def test_the_skill_prose_passes_the_scrub(self):
        code, output = self.scrub(HERE / "SKILL.md", HERE / "playbook.md")
        self.assertEqual(code, 0, output)

    def test_the_scrub_would_catch_a_path_and_a_token_in_an_output(self):
        bad = self.root / "bad.json"
        bad.write_text('{"detail": "/Users/someone/work/repo/app.py"}\n')
        self.assertEqual(self.scrub(bad)[0], 1)
        leaked = self.root / "leaked.json"
        leaked.write_text(json.dumps({"detail": fixtures.synthetic_secret()}))
        self.assertEqual(self.scrub(leaked)[0], 1)


# ------------------------------------------------------------ verdict gate (#851)

VERDICT_GATE = status
GATE_AREAS = ("security",)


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


def rows_of(**states: str) -> list[checks.CheckResult]:
    return [checks.CheckResult(c, s, "no tool") for c, s in states.items()]


class PlannedMethodsTests(unittest.TestCase):
    """Planned methods come from the code's catalogue plus the model's `--judged`
    results; an area with most of them skipped carries a Not-assessed reason."""

    results = staticmethod(
        lambda **over: [
            checks.CheckResult(c, over.get(c.replace("-", "_"), "pass"), "no tool")
            for c in checks.CHECK_IDS
        ]
    )

    def judged(self, status: str, check: str = "object-authorization"):
        reason = (
            checks.NA_REASONS[check][0] if status == "not-applicable" else "no tool"
        )
        return [{"check_id": check, "status": status, "reason": reason}]

    def test_the_model_check_with_no_entry_is_planned_and_skipped(self):
        cover = checks.coverage(self.results())
        self.assertEqual(
            cover["planned_methods"], [*checks.MODEL_CHECK_IDS, *checks.CHECK_IDS]
        )
        self.assertEqual(
            cover["skipped_methods"],
            [{"method": "object-authorization", "reason": checks.NO_JUDGMENT}],
        )
        self.assertFalse(cover["mostly_skipped"])

    def test_a_majority_skipped_gives_the_reason_and_a_tie_does_not(self):
        cases = {
            "3 of 4": (
                self.results(
                    secrets_in_repo="not-assessed", dependency_advisories="error"
                ),
                True,
            ),
            "2 of 4": (self.results(dependency_advisories="error"), False),
        }
        for label, (results, most) in cases.items():
            with self.subTest(label):
                cover = checks.coverage(results)
                self.assertEqual(cover["mostly_skipped"], most)
                self.assertEqual(
                    cover["not_assessed_reason"],
                    "3 of 4 planned methods not run: Needs the model's result for this check"
                    if most
                    else None,
                )

    def test_skipping_exactly_the_primaries_leaves_the_area_not_assessed(self):
        # A tie (2 of 4) the majority rule passes, but both primary checks are gone.
        results = self.results(
            secrets_in_repo="not-assessed", dependency_advisories="error"
        )
        cover = checks.coverage(results, self.judged("pass"))
        self.assertEqual(cover["primary_methods"], list(checks.PRIMARY_CHECKS))
        self.assertTrue(cover["mostly_skipped"])
        self.assertEqual(
            cover["not_assessed_reason"],
            "primary method(s) not run: secrets-in-repo, dependency-advisories: no tool",
        )

    def test_one_primary_running_or_a_not_applicable_primary_keeps_the_area(self):
        one = self.results(secrets_in_repo="not-assessed")
        self.assertFalse(checks.coverage(one, self.judged("pass"))["mostly_skipped"])
        # dependency-advisories not applicable: secrets-in-repo is the only primary.
        gone = self.results(
            secrets_in_repo="not-assessed", dependency_advisories="not-applicable"
        )
        cover = checks.coverage(gone, self.judged("pass"))
        self.assertEqual(cover["primary_methods"], ["secrets-in-repo"])
        self.assertTrue(cover["mostly_skipped"])

    def test_the_judged_input_cannot_set_primaries(self):
        judged: list[dict[str, Any]] = self.judged("pass")
        judged[0]["primary_methods"] = ["object-authorization"]
        cover = checks.coverage(self.results(), judged)
        self.assertEqual(cover["primary_methods"], list(checks.PRIMARY_CHECKS))

    def test_each_expectations_primaries_follow_the_codes_rule(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            for cover in exp["findings_json"]["coverage"]:
                with self.subTest(fixture=name):
                    planned = cover["planned_methods"]
                    want = [m for m in checks.PRIMARY_CHECKS if m in planned]
                    self.assertEqual(cover["primary_methods"], want or planned)

    def test_a_not_applicable_row_is_in_neither_list(self):
        results = self.results(dependency_advisories="not-applicable")
        cover = checks.coverage(results, self.judged("pass"))
        self.assertNotIn("dependency-advisories", cover["planned_methods"])
        self.assertEqual(cover["skipped_methods"], [])

    def test_a_judged_entry_settles_its_model_check(self):
        cover = checks.coverage(self.results(), self.judged("fail"))
        self.assertEqual(cover["skipped_methods"], [])

    def test_a_confirmed_lead_is_settled_through_judged_too(self):
        lead = checks.CheckResult(
            "untrusted-instructions", "fail", paths=["README.md:3"], model_reads=True
        )
        rest = [checks.CheckResult(c, "pass") for c in checks.CHECK_IDS[:2]]
        rows = checks.judged_rows(
            self.judged("pass", "untrusted-instructions"), [*rest, lead]
        )
        self.assertEqual(rows[-1].status, "pass")
        self.assertEqual(checks.judged_rows(None, [*rest, lead])[-1].status, "fail")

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
                            ],
                            [],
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
                        ],
                        [],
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
                        ],
                        [],
                    )
                    self.assertIn(
                        ("not-applicable", reason), [(r.status, r.reason) for r in rows]
                    )
            with self.subTest(check=check, status="pass"):
                checks.judged_rows(
                    [{"check_id": check, "status": "pass", "reason": None}], []
                )

    def test_unknown_duplicate_and_malformed_judged_entries_are_refused(self):
        results = self.results()
        bad = [
            self.judged("pass", "secrets-in-repo"),
            self.judged("pass", "nope"),
            self.judged("pass") * 2,
            self.judged("green"),
            {"check_id": "object-authorization"},
            ["object-authorization"],
        ]
        for raw in bad:
            with self.subTest(raw=raw), self.assertRaises((ValueError, TypeError)):
                checks.judged_rows(raw, results)

    def test_the_printed_coverage_passes_the_strict_gate(self):
        cases = {
            "all judged and passing": (self.results(), self.judged("pass")),
            "model check skipped": (self.results(), None),
            "most skipped": (
                self.results(secrets_in_repo="error", dependency_advisories="error"),
                None,
            ),
        }
        for label, (results, judged) in cases.items():
            cover = checks.coverage(results, judged)
            verdict = "not_assessed" if cover["mostly_skipped"] else "ready"
            with self.subTest(label):
                doc = {
                    "scorecard": {
                        "areas": [
                            {
                                "area": "security",
                                "applies": True,
                                "verdict": verdict,
                                "not_assessed_reason": cover["not_assessed_reason"],
                            }
                        ],
                        "packages": [],
                    },
                    "coverage": [
                        {
                            "area": "security",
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

    def test_the_code_catalogue_is_the_expectations_catalogue(self):
        self.assertEqual(set(checks.AREA_OF), set(CATALOG))
        self.assertEqual({v["area"] for v in CATALOG.values()}, {checks.AREA})

    def test_the_cli_prints_coverage_and_takes_judged(self):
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
        judged.write_text(json.dumps(self.judged("not-applicable")))
        done = subprocess.run(
            [sys.executable, "-B", str(HERE / "checks.py"), str(repo),
             "--no-history", "--judged", str(judged)],
            capture_output=True, text=True, check=False,
        )  # fmt: skip
        self.assertEqual(done.returncode, 0, done.stderr)
        cover = json.loads(done.stdout)["coverage"]
        self.assertNotIn("object-authorization", cover["planned_methods"])


if __name__ == "__main__":
    unittest.main()
