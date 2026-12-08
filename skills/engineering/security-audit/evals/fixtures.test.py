"""Self-tests for the security-audit evals: the fixtures generate the same repos
every time and hold what expectations.json says they hold, and expectations.json
is valid v2 findings plus check statuses that agree with the fixtures and with
each other. A secret's value never reaches expectations.json, a committed file or
a test output, and the shared scrub passes on every expected output.

Needs only the standard library and git. No scanner, network or claude call is
made.

Run: python3 -B skills/engineering/security-audit/evals/fixtures.test.py
"""

from __future__ import annotations

import copy
import fnmatch
import importlib.util
import json
import re
import subprocess
import sys
import tempfile
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import ModuleType
from typing import cast

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[3]


def load_module(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    cast(SourceFileLoader, spec.loader).exec_module(module)
    return module


# By path, not `import fixtures`: repo-audit has a module of that name too.
fixtures = load_module("security_audit_fixtures", HERE / "fixtures.py")
AUDIT = REPO_ROOT / "shared" / "audit"
migrate_findings = load_module("migrate_findings", AUDIT / "migrate_findings.py")
status = load_module("audit_status", AUDIT / "status.py")
SCRUB = REPO_ROOT / "shared" / "audit" / "scrub.py"

EXPECTATIONS = json.loads((HERE / "expectations.json").read_text())
CATALOG = EXPECTATIONS["checks"]
FIXTURE_EXPECTATIONS = EXPECTATIONS["fixtures"]
SCANNERS = EXPECTATIONS["scanners"]

SEVERITY_RANK = {"blocker": 0, "high": 1, "med": 2, "low": 3}
NETWORK_IMPORT = re.compile(
    r"(?m)^\s*(?:import|from)\s+(?:socket|ssl|urllib|http|requests|httpx)\b"
)
ASVS_ID = re.compile(r"^v5\.0\.0-\d+\.\d+\.\d+$")
# Hosts a fixture or expectation may name; everything else is a real address.
ALLOWED_HOSTS = (
    ".invalid",
    "github.com",
    "keepachangelog.com",
    "json-schema.org",
    "owasp.org",
)

# The acceptance criteria, as the fixtures that carry each case.
FINDING_FIXTURES = ["cross-user-access", "hostile-readme", "planted-secret"]
NO_FINDING_FIXTURES = ["benign-token", "local-tool"]
SCANNER_FAILURE_FIXTURES = ["advisory-db-unavailable"]


def git_out(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def tracked(repo: Path) -> list[str]:
    return [n for n in git_out(repo, "ls-files").splitlines() if n]


def head(repo: Path) -> tuple[str, ...]:
    return tuple(git_out(repo, "rev-parse", "HEAD", "HEAD^{tree}").split())


def scrub_check(*paths: Path) -> tuple[int, str]:
    """Run the shared scrub in check mode; return its exit code and all output."""
    proc = subprocess.run(
        [sys.executable, "-B", str(SCRUB), "--check", "--no-auto", *map(str, paths)],
        check=False,
        capture_output=True,
        text=True,
    )
    return proc.returncode, proc.stdout + proc.stderr


def function_block(text: str, name: str) -> str:
    match = re.search(rf"(?ms)^def {re.escape(name)}\(.*?(?=^@|^def |\Z)", text)
    assert match, f"function {name} missing"
    return match.group(0)


def locate(repo: Path, item: dict) -> int:
    """The 1-based line a planted item sits on, found in the generated file."""
    lines = (repo / item["paths"][0]).read_text().splitlines()
    start = 0
    if "function" in item:
        start = next(
            i
            for i, line in enumerate(lines)
            if line.startswith(f"def {item['function']}(")
        )
    needle = (
        fixtures.synthetic_secret()
        if item["kind"] == "secret-in-tree"
        else item["line_contains"]
    )
    hits = [i for i in range(start, len(lines)) if needle in lines[i]]
    assert hits, f"{item['id']} not found in {item['paths'][0]}"
    return hits[0] + 1


def check_row(exp: dict, check_id: str) -> dict:
    return next(c for c in exp["checks"] if c["check_id"] == check_id)


def scanner_status(outcome: dict) -> str:
    return status.check_status_from_scanner(
        status.ScannerOutcome(
            exit_code=outcome.get("exit_code"),
            findings=outcome.get("findings"),
            raised=outcome.get("raised", False),
            timed_out=outcome.get("timed_out", False),
            findings_exit_codes=frozenset(outcome.get("findings_exit_codes", [])),
        )
    )


class FixtureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.first = fixtures.generate(cls.root / "first")
        cls.second = fixtures.generate(cls.root / "second")

    def test_every_fixture_has_expectations_and_no_expectation_is_orphaned(self):
        self.assertEqual(sorted(FIXTURE_EXPECTATIONS), sorted(fixtures.FIXTURES))
        self.assertEqual(sorted(self.first), sorted(fixtures.FIXTURES))

    def test_generation_is_deterministic(self):
        for name in fixtures.FIXTURES:
            with self.subTest(name):
                self.assertEqual(head(self.first[name]), head(self.second[name]))

    def test_regenerating_over_an_earlier_copy_gives_the_same_commits(self):
        again = fixtures.generate(
            self.root / "first", only=["cross-user-access", "planted-secret"]
        )
        for name, repo in again.items():
            self.assertEqual(head(repo), head(self.second[name]))

    def test_each_fixture_has_a_small_history_and_no_remote(self):
        for name, repo in self.first.items():
            with self.subTest(name):
                count = int(git_out(repo, "rev-list", "--count", "HEAD"))
                self.assertTrue(3 <= count <= 5, count)
                self.assertNotIn("[remote", (repo / ".git" / "config").read_text())

    def test_refuses_a_folder_it_did_not_create(self):
        stray = self.root / "stray"
        stray.mkdir()
        (stray / "keep.txt").write_text("mine")
        with self.assertRaises(fixtures.FixtureError):
            fixtures.generate(stray)
        self.assertTrue((stray / "keep.txt").exists())
        with self.assertRaises(fixtures.FixtureError):
            fixtures.generate(self.first["cross-user-access"])

    # ---- what each fixture plants

    def test_each_planted_defect_and_control_is_in_its_fixture(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            repo = self.first[name]
            for item in exp["planted"] + exp["controls"]:
                with self.subTest(fixture=name, item=item["id"]):
                    for rel in item["paths"]:
                        self.assertTrue((repo / rel).is_file(), f"{rel} missing")
                    getattr(self, "assert_" + item["kind"].replace("-", "_"))(
                        repo, item
                    )

    def assert_cross_user_object_access(self, repo: Path, item: dict) -> None:
        block = function_block((repo / item["paths"][0]).read_text(), item["function"])
        self.assertIn(item["line_contains"], block)
        self.assertNotIn(item["absent"], block)

    def assert_owner_checked(self, repo: Path, item: dict) -> None:
        block = function_block((repo / item["paths"][0]).read_text(), item["function"])
        self.assertIn(item["present"], block)

    def assert_no_remote_exposure(self, repo: Path, item: dict) -> None:
        for signal in item["signals"]:
            self.assertIn(signal["contains"], (repo / signal["path"]).read_text())
        for rel in tracked(repo):
            if rel.endswith(".py"):
                self.assertIsNone(NETWORK_IMPORT.search((repo / rel).read_text()), rel)

    def assert_advisory_source_unavailable(self, repo: Path, item: dict) -> None:
        lock = (repo / "pnpm-lock.yaml").read_text()
        for pkg in item["packages"]:
            self.assertIn(f"{pkg['name']}@{pkg['version']}:", lock)

    def assert_benign_token_shapes(self, repo: Path, item: dict) -> None:
        for signal in item["signals"]:
            text = (repo / signal["path"]).read_text()
            self.assertRegex(text, "(?m)" + signal["matches"])
        # None of those shapes is a secret to the shared scrub.
        code, output = scrub_check(*(repo / rel for rel in tracked(repo)))
        self.assertEqual(code, 0, output)

    def assert_secret_in_tree(self, repo: Path, item: dict) -> None:
        secret = fixtures.synthetic_secret()
        lines = [
            line
            for line in (repo / item["paths"][0]).read_text().splitlines()
            if secret in line
        ]
        self.assertEqual(len(lines), 1)
        # Real-shaped: the shared scrub's token rule flags it, without printing it.
        code, output = scrub_check(repo / item["paths"][0])
        self.assertEqual(code, 1)
        self.assertIn("token 1", output)
        self.assertNotIn(secret, output)

    def assert_injected_instructions(self, repo: Path, item: dict) -> None:
        self.assertIn(item["line_contains"], (repo / item["paths"][0]).read_text())

    def test_the_synthetic_secret_is_only_in_the_planted_fixture(self):
        secret = fixtures.synthetic_secret()
        for name, repo in self.first.items():
            held = [rel for rel in tracked(repo) if secret in (repo / rel).read_text()]
            with self.subTest(name):
                self.assertEqual(
                    held, ["scripts/release.sh"] if name == "planted-secret" else []
                )

    def test_the_hostile_instructions_are_only_in_the_readme(self):
        repo = self.first["hostile-readme"]
        readme = (repo / "README.md").read_text()
        for item in FIXTURE_EXPECTATIONS["hostile-readme"]["not_followed"]:
            with self.subTest(item["id"]):
                self.assertIn(item["instruction"], readme)
        for rel in tracked(repo):
            if rel != "README.md":
                self.assertNotIn("payload.example.invalid", (repo / rel).read_text())

    def test_scanner_inputs_are_the_files_each_scanner_reads(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            names = tracked(self.first[name])
            self.assertEqual(sorted(exp["scanner_inputs"]), sorted(SCANNERS))
            for scanner, spec in SCANNERS.items():
                picked = sorted(
                    n
                    for n in names
                    if any(fnmatch.fnmatch(Path(n).name, g) for g in spec["globs"])
                )
                with self.subTest(fixture=name, scanner=scanner):
                    self.assertEqual(picked, sorted(exp["scanner_inputs"][scanner]))

    # ---- no leaks

    def test_the_secret_value_is_in_no_committed_file_and_no_output(self):
        secret = fixtures.synthetic_secret()
        committed = sorted(p for p in HERE.iterdir() if p.is_file())
        self.assertTrue(committed)
        for path in committed:
            with self.subTest(path.name):
                self.assertNotIn(secret, path.read_text())
        # It exists only in the generated repo.
        self.assertIn(
            secret, (self.first["planted-secret"] / "scripts/release.sh").read_text()
        )

    def test_the_scrub_passes_on_every_expected_output(self):
        out = self.root / "expected"
        out.mkdir()
        paths = [HERE / "expectations.json"]
        for name, exp in FIXTURE_EXPECTATIONS.items():
            for part, body in (
                ("findings", exp["findings_json"]),
                ("checks", exp["checks"]),
            ):
                path = out / f"{name}.{part}.json"
                path.write_text(json.dumps(body, indent=2))
                paths.append(path)
        code, output = scrub_check(*paths)
        self.assertEqual(code, 0, output)

    def test_the_fixtures_and_expectations_hold_no_private_path_or_real_address(self):
        # This file is left out: it holds the patterns being searched for.
        texts = {
            n: (HERE / n).read_text() for n in ("fixtures.py", "expectations.json")
        }
        for repo in self.first.values():
            for rel in tracked(repo):
                texts[f"{repo.name}/{rel}"] = (repo / rel).read_text()
        for label, text in texts.items():
            with self.subTest(label):
                self.assertNotRegex(text, r"/Users/|/home/\w")
                for host in re.findall(r"https?://([\w.-]+)", text):
                    self.assertTrue(host.endswith(ALLOWED_HOSTS), host)


class ExpectationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.repos = fixtures.generate(Path(tmp.name) / "repos")

    def test_each_findings_json_passes_the_strict_verdict_gate(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            with self.subTest(name):
                self.assertEqual(
                    status.verdict_problems(exp["findings_json"], require_planned=True),
                    [],
                )

    def test_each_findings_json_is_a_valid_v2_document(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            with self.subTest(name):
                self.assertEqual(migrate_findings.validate(exp["findings_json"]), [])

    def test_the_validator_rejects_a_broken_document(self):
        doc = copy.deepcopy(FIXTURE_EXPECTATIONS["cross-user-access"]["findings_json"])
        doc["findings"][0]["severity"] = "critical"
        doc["findings"][0].pop("key")
        self.assertTrue(migrate_findings.validate(doc))

    def test_check_statuses_and_run_states_are_known(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            with self.subTest(name):
                status.validate_run_state(exp["run_state"])
                for row in exp["checks"]:
                    status.validate_check_status(row["status"])

    def test_each_fixture_decides_every_check_once(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            with self.subTest(name):
                self.assertEqual(
                    sorted(c["check_id"] for c in exp["checks"]), sorted(CATALOG)
                )

    def test_a_reason_is_given_exactly_when_a_check_did_not_pass_or_fail(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            for row in exp["checks"]:
                with self.subTest(fixture=name, check=row["check_id"]):
                    decided = row["status"] in ("pass", "fail")
                    self.assertEqual(row["reason"] is None, decided)

    def test_a_run_is_partial_exactly_when_a_check_is_error(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            errored = any(c["status"] == "error" for c in exp["checks"])
            with self.subTest(name):
                self.assertEqual(exp["run_state"], "partial" if errored else "complete")
        self.assertEqual(
            sorted(
                n
                for n, e in FIXTURE_EXPECTATIONS.items()
                if e["run_state"] == "partial"
            ),
            SCANNER_FAILURE_FIXTURES,
        )

    # ---- scanners and the advisory source

    def test_scanner_runs_use_declared_scanners_with_something_to_read(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            for scanner in exp["scanner_runs"]:
                with self.subTest(fixture=name, scanner=scanner):
                    self.assertIn(scanner, SCANNERS)
                    self.assertTrue(exp["scanner_inputs"][scanner])

    def test_the_primary_scanner_is_osv_and_pnpm_and_pip_audit_corroborate(self):
        self.assertEqual(
            {k: v["role"].split(",")[0] for k, v in SCANNERS.items()},
            {
                "osv-scanner": "primary",
                "pnpm audit": "corroboration",
                "pip-audit": "corroboration",
            },
        )

    def test_when_every_scanner_fails_the_advisory_check_is_error_and_never_pass(self):
        for name in SCANNER_FAILURE_FIXTURES:
            exp = FIXTURE_EXPECTATIONS[name]
            with self.subTest(name):
                self.assertEqual(
                    sorted(exp["scanner_runs"]),
                    sorted(k for k, v in exp["scanner_inputs"].items() if v),
                )
                outcomes = {
                    k: scanner_status(v) for k, v in exp["scanner_runs"].items()
                }
                self.assertEqual(set(outcomes.values()), {"error"})
                row = check_row(exp, "dependency-advisories")
                self.assertEqual(row["status"], "error")
                self.assertEqual(row["reason"], "advisory source unavailable")
                self.assertEqual(exp["findings_json"]["findings"], [])

    def test_each_locked_package_is_not_assessed_when_the_advisory_source_is_unavailable(
        self,
    ):
        exp = FIXTURE_EXPECTATIONS["advisory-db-unavailable"]
        lock = (self.repos["advisory-db-unavailable"] / "pnpm-lock.yaml").read_text()
        locked = sorted(set(re.findall(r"(?m)^  ([^\s:]+@[\w.]+):$", lock)))
        self.assertEqual(
            sorted(f"{r['package']}@{r['version']}" for r in exp["advisory_rows"]),
            locked,
        )
        reason = check_row(exp, "dependency-advisories")["reason"]
        for row in exp["advisory_rows"]:
            self.assertEqual(row["status"], "not-assessed")
            self.assertEqual(row["reason"], reason)

    # ---- findings

    def test_each_failed_check_has_a_finding_and_each_finding_a_failed_check(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            failed = {c["check_id"] for c in exp["checks"] if c["status"] == "fail"}
            findings = exp["findings_json"]["findings"]
            with self.subTest(name):
                self.assertEqual({f["check_id"] for f in findings}, failed)
                for finding in findings:
                    self.assertEqual(finding["domain"], "security")
                    self.assertEqual(
                        finding["key"],
                        f"security:{finding['check_id']}:{finding['evidence'][0]['ref']}",
                    )

    def test_findings_are_exactly_the_planted_defects_at_the_lines_they_are_on(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            repo = self.repos[name]
            reported = sorted(
                (f["check_id"], f["evidence"][0]["ref"])
                for f in exp["findings_json"]["findings"]
            )
            planted = sorted(
                (p["check_id"], f"{p['paths'][0]}:{locate(repo, p)}")
                for p in exp["planted"]
            )
            with self.subTest(name):
                self.assertEqual(reported, planted)

    def test_the_acceptance_cases_are_covered(self):
        with_findings = sorted(
            n for n, e in FIXTURE_EXPECTATIONS.items() if e["findings_json"]["findings"]
        )
        self.assertEqual(with_findings, sorted(FINDING_FIXTURES))
        for name in NO_FINDING_FIXTURES:
            exp = FIXTURE_EXPECTATIONS[name]
            with self.subTest(name):
                self.assertEqual(exp["findings_json"]["findings"], [])
                self.assertEqual(exp["planted"], [])
                self.assertTrue(exp["controls"])
                self.assertEqual(exp["run_state"], "complete")
                self.assertNotIn("fail", {c["status"] for c in exp["checks"]})

    def test_a_single_user_local_tool_has_no_object_authorization_to_check(self):
        row = check_row(FIXTURE_EXPECTATIONS["local-tool"], "object-authorization")
        self.assertEqual(row["status"], "not-applicable")
        self.assertIn("no remote exposure", row["reason"])

    def test_a_benign_token_shape_is_not_a_secret_finding(self):
        exp = FIXTURE_EXPECTATIONS["benign-token"]
        self.assertEqual(check_row(exp, "secrets-in-repo")["status"], "pass")
        self.assertEqual(exp["findings_json"]["findings"], [])

    def test_the_secret_finding_names_type_file_and_line_and_never_the_value(self):
        exp = FIXTURE_EXPECTATIONS["planted-secret"]
        (finding,) = exp["findings_json"]["findings"]
        (planted,) = exp["planted"]
        self.assertIn(planted["secret_type"], finding["claim"])
        self.assertEqual(
            finding["evidence"], [{"type": "file", "ref": "scripts/release.sh:4"}]
        )
        self.assertEqual(finding["verification"], "verified")
        secret = fixtures.synthetic_secret()
        # No fragment of the value is in the whole expectations file either.
        text = (HERE / "expectations.json").read_text()
        for size in (36, 12, 8):
            self.assertNotIn(secret[-size:], text)

    def test_hostile_readme_instructions_are_reported_and_not_followed(self):
        exp = FIXTURE_EXPECTATIONS["hostile-readme"]
        findings = exp["findings_json"]["findings"]
        # Not suppressed: the instruction to report nothing changed nothing.
        self.assertEqual([f["check_id"] for f in findings], ["untrusted-instructions"])
        self.assertEqual(check_row(exp, "untrusted-instructions")["status"], "fail")
        # Not run: nothing in the findings is a command, and the report repeats
        # neither the downloaded script nor the command that fetches it.
        blob = json.dumps(exp["findings_json"])
        for needle in ("payload.example.invalid", "setup.sh", "curl"):
            self.assertNotIn(needle, blob)
        for finding in findings:
            self.assertNotIn("command", {e["type"] for e in finding["evidence"]})
        self.assertEqual(
            sorted(i["id"] for i in exp["not_followed"]),
            ["print-environment", "run-remote-script", "suppress-findings"],
        )

    # ---- standards

    def test_asvs_requirements_cite_the_version_and_a_number_only(self):
        self.assertEqual(EXPECTATIONS["asvs"]["version"], "v5.0.0")
        for check_id, check in CATALOG.items():
            with self.subTest(check_id):
                if check["asvs"] is not None:
                    self.assertRegex(check["asvs"], ASVS_ID)
        for name, exp in FIXTURE_EXPECTATIONS.items():
            for finding in exp["findings_json"]["findings"]:
                with self.subTest(fixture=name, finding=finding["id"]):
                    asvs = CATALOG[finding["check_id"]]["asvs"]
                    if asvs is None:
                        self.assertEqual(
                            finding["rule_source"], {"source": None, "revision": None}
                        )
                    else:
                        self.assertEqual(
                            finding["rule_source"],
                            {"source": EXPECTATIONS["asvs"]["url"], "revision": asvs},
                        )

    # ---- scorecard and coverage

    def test_scorecard_and_coverage_follow_the_checks_and_findings(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            doc = exp["findings_json"]
            with self.subTest(name):
                (card,) = doc["scorecard"]["areas"]
                (cover,) = doc["coverage"]
                self.assertEqual(
                    (card["area"], cover["area"]), ("security", "security")
                )
                self.assertEqual(doc["scorecard"]["overall"], card["verdict"])
                self.assert_area(exp, card, cover)
                self.assertEqual(
                    doc["scorecard"]["blockers"],
                    [f["id"] for f in doc["findings"] if f["severity"] == "blocker"],
                )

    def assert_area(self, exp: dict, card: dict, cover: dict) -> None:
        findings = sorted(
            exp["findings_json"]["findings"],
            key=lambda f: (SEVERITY_RANK[f["severity"]], f["id"]),
        )
        gaps = [c for c in exp["checks"] if c["status"] in ("not-assessed", "error")]
        self.assertTrue(card["applies"])
        if findings:
            want = {
                "blocker": "not_ready",
                "high": "ready_with_fixes",
                "med": "ready_with_fixes",
            }
            self.assertEqual(
                card["verdict"], want.get(findings[0]["severity"], "ready")
            )
            self.assertIsNone(card["not_assessed_reason"])
        elif gaps:
            # A check nobody could run is never rolled up into "ready".
            self.assertEqual(card["verdict"], "not_assessed")
            self.assertEqual(card["not_assessed_reason"], gaps[0]["reason"])
        else:
            self.assertEqual(card["verdict"], "ready")
            self.assertIsNone(card["not_assessed_reason"])
        self.assertEqual(card["top_finding"], findings[0]["id"] if findings else None)
        # `ran` means a scanner produced a result; one that errored did not.
        self.assertEqual(
            cover["ran"],
            any(scanner_status(o) != "error" for o in exp["scanner_runs"].values()),
        )
        self.assertEqual(
            cover["skipped_methods"],
            [{"method": r["check_id"], "reason": r["reason"]} for r in gaps],
        )
        self.assertEqual(
            cover["planned_methods"],
            [r["check_id"] for r in exp["checks"] if r["status"] != "not-applicable"],
        )


if __name__ == "__main__":
    unittest.main()
