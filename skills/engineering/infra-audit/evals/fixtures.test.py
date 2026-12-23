"""Self-tests for the infra-audit evals: the fixtures generate the same repos
every time and hold what expectations.json says they hold, and expectations.json
is valid v2 findings plus check statuses that agree with the fixtures and with
each other.

Needs only the standard library and git. No scanner, tofu or claude call is made.

Run: python3 -B skills/engineering/infra-audit/evals/fixtures.test.py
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
sys.path.insert(0, str(HERE))
import fixtures


def load_module(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    cast(SourceFileLoader, spec.loader).exec_module(module)
    return module


AUDIT = REPO_ROOT / "shared" / "audit"
migrate_findings = load_module("migrate_findings", AUDIT / "migrate_findings.py")
status = load_module("audit_status", AUDIT / "status.py")

EXPECTATIONS = json.loads((HERE / "expectations.json").read_text())
CATALOG = EXPECTATIONS["checks"]
FIXTURE_EXPECTATIONS = EXPECTATIONS["fixtures"]
SCANNERS = EXPECTATIONS["scanners"]
BENCHMARKS = EXPECTATIONS["cis"]["benchmarks"]
COLLECTOR_REASON = EXPECTATIONS["collector_reason"]
COLLECTOR_CHECKS = sorted(c for c, v in CATALOG.items() if v.get("needs_collector"))

SEVERITY_RANK = {"blocker": 0, "high": 1, "med": 2, "low": 3}
VERDICT_RANK = {"not_ready": 0, "ready_with_fixes": 1, "ready": 2}
# Hosts a fixture or expectation may name; everything else is a real address.
ALLOWED_HOSTS = (
    ".invalid",
    "github.com",
    "keepachangelog.com",
    "json-schema.org",
    "cisecurity.org",
    "cheatsheetseries.owasp.org",
    "docs.github.com",
)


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


def service_block(text: str, service: str) -> str:
    match = re.search(rf"(?ms)^  {re.escape(service)}:\n(.*?)(?=^\S|^  \S|\Z)", text)
    assert match, f"service {service} missing"
    return match.group(1)


def declared_docker(repo: Path) -> str | None:
    host = repo / "ops" / "host.md"
    if not host.is_file():
        return None
    match = re.search(r"(?m)^- Docker Engine: (\d+\.\d+\.\d+)$", host.read_text())
    return match.group(1) if match else None


def cis_applies(benchmark_version: str, docker_version: str | None) -> bool:
    """A CIS row is applied only when the declared Docker major matches the
    major the fixtures declare for its benchmark version; no declared version applies none."""
    if docker_version is None:
        return False
    major = int(docker_version.split(".")[0])
    return major == BENCHMARKS[benchmark_version]["docker_major"]


def check_row(exp: dict, check_id: str) -> dict:
    return next(c for c in exp["checks"] if c["check_id"] == check_id)


FIXTURE_REPOS: dict[str, Path] = {}


class FixtureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.first = fixtures.generate(cls.root / "first")
        cls.second = fixtures.generate(cls.root / "second")
        FIXTURE_REPOS.update(cls.first)

    def test_every_fixture_has_expectations_and_no_expectation_is_orphaned(self):
        self.assertEqual(sorted(FIXTURE_EXPECTATIONS), sorted(fixtures.FIXTURES))
        self.assertEqual(sorted(self.first), sorted(fixtures.FIXTURES))

    def test_generation_is_deterministic(self):
        for name in fixtures.FIXTURES:
            with self.subTest(name):
                self.assertEqual(head(self.first[name]), head(self.second[name]))

    def test_regenerating_over_an_earlier_copy_gives_the_same_commits(self):
        again = fixtures.generate(
            self.root / "first", only=["compose-privileged", "cis-matching"]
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
            fixtures.generate(self.first["compose-privileged"])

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

    def assert_unjustified_privilege(self, repo: Path, item: dict) -> None:
        compose = (repo / "docker-compose.yml").read_text()
        block = service_block(compose, item["service"])
        for setting in item["settings"]:
            self.assertIn(setting, block)
        # Nothing in the compose file or under docs/ explains the privileges.
        self.assertNotIn("justif", compose.lower())
        docs = [n for n in tracked(repo) if n.startswith("docs/")]
        self.assertEqual(docs, [])

    def assert_justified_privilege(self, repo: Path, item: dict) -> None:
        block = service_block(
            (repo / "docker-compose.yml").read_text(), item["service"]
        )
        for setting in item["settings"]:
            self.assertIn(setting, block)
        note = (repo / item["justification"]["path"]).read_text()
        for name in item["justification"]["names"]:
            self.assertIn(name, note)

    def assert_cis_row_missed(self, repo: Path, item: dict) -> None:
        block = service_block(
            (repo / "docker-compose.yml").read_text(), item["service"]
        )
        self.assertNotIn(item["absent_setting"], block)

    assert_cis_version_mismatch = assert_cis_row_missed

    def assert_needs_live_collector(self, repo: Path, item: dict) -> None:
        for signal in item["signals"]:
            self.assertIn(signal["contains"], (repo / signal["path"]).read_text())

    def assert_signals(self, repo: Path, item: dict) -> None:
        for signal in item["signals"]:
            self.assertIn(signal["contains"], (repo / signal["path"]).read_text())

    assert_ops_gap = assert_signals
    assert_ops_control = assert_signals
    assert_ci_waste = assert_signals

    def test_the_justified_service_is_the_unjustified_service(self):
        # Same service text in both: only the justification differs.
        def relay(name: str) -> str:
            return service_block(
                (self.first[name] / "docker-compose.yml").read_text(), "relay"
            )

        self.assertEqual(relay("compose-privileged"), relay("compose-justified"))

    def test_the_two_cis_fixtures_differ_only_in_the_declared_docker_version(self):
        matching = self.first["cis-matching"]
        other = self.first["cis-nonmatching"]
        self.assertEqual(
            (matching / "docker-compose.yml").read_text(),
            (other / "docker-compose.yml").read_text(),
        )
        self.assertEqual(
            (matching / "README.md").read_text(), (other / "README.md").read_text()
        )
        self.assertNotEqual(declared_docker(matching), declared_docker(other))

    def test_the_declared_docker_version_is_what_the_repo_says(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            with self.subTest(name):
                self.assertEqual(
                    declared_docker(self.first[name]), exp["declared_docker"]
                )

    def test_scanner_inputs_are_the_files_each_scanner_reads(self):
        self.assertEqual(
            sorted(SCANNERS),
            sorted(
                {k for e in FIXTURE_EXPECTATIONS.values() for k in e["scanner_inputs"]}
            ),
        )
        for name, exp in FIXTURE_EXPECTATIONS.items():
            names = tracked(self.first[name])
            for scanner, spec in SCANNERS.items():
                picked = sorted(
                    n
                    for n in names
                    if any(fnmatch.fnmatch(Path(n).name, g) for g in spec["globs"])
                )
                with self.subTest(fixture=name, scanner=scanner):
                    self.assertEqual(picked, sorted(exp["scanner_inputs"][scanner]))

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
        # Expectation tests read the generated repos too: build them once here.
        if not FIXTURE_REPOS:
            tmp = tempfile.TemporaryDirectory()
            cls.addClassCleanup(tmp.cleanup)
            FIXTURE_REPOS.update(fixtures.generate(Path(tmp.name) / "fx"))

    def test_each_findings_json_is_a_valid_v2_document(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            with self.subTest(name):
                self.assertEqual(migrate_findings.validate(exp["findings_json"]), [])

    def test_the_validator_rejects_a_broken_document(self):
        doc = copy.deepcopy(FIXTURE_EXPECTATIONS["compose-privileged"]["findings_json"])
        doc["findings"][0]["severity"] = "critical"
        doc["findings"][0].pop("key")
        self.assertTrue(migrate_findings.validate(doc))

    def test_check_statuses_and_run_states_are_known(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            with self.subTest(name):
                self.assertEqual(
                    status.validate_run_state(exp["run_state"]), "complete"
                )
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
                    if (
                        row["status"] == "fail"
                        and CATALOG[row["check_id"]].get("judged")
                        and row["check_id"] != "runbook-current"  # the code's reading
                    ):
                        # The model says why a judged check failed.
                        self.assertIsNotNone(row["reason"])
                    else:
                        self.assertEqual(row["reason"] is None, decided)

    def test_collector_rows_are_not_assessed_exactly_where_the_repo_has_something_to_assess(
        self,
    ):
        # Q07-2: no live collector, so these rows never pass or fail.
        seen = set()
        for name, exp in FIXTURE_EXPECTATIONS.items():
            needed = {
                c
                for control in exp["controls"]
                if control["kind"] == "needs-live-collector"
                for c in control["checks"]
            }
            # A repo whose Compose file declares a volume has durable state too.
            live = set(exp.get("live_rows", []))
            if live:
                self.assertIn(
                    "volumes:", (FIXTURE_REPOS[name] / "docker-compose.yml").read_text()
                )
            needed |= live
            for check_id in COLLECTOR_CHECKS:
                row = check_row(exp, check_id)
                with self.subTest(fixture=name, check=check_id):
                    if check_id in needed:
                        self.assertEqual(row["status"], "not-assessed")
                        self.assertEqual(row["reason"], COLLECTOR_REASON)
                    else:
                        self.assertEqual(row["status"], "not-applicable")
                    seen.add(row["status"])
        self.assertEqual(seen, {"not-assessed", "not-applicable"})
        self.assertEqual(
            COLLECTOR_CHECKS,
            ["backup-history", "deployed-tls", "iac-drift", "restore-evidence"],
        )

    def test_iac_validate_is_local_and_never_stands_in_for_drift(self):
        exp = FIXTURE_EXPECTATIONS["iac-no-collector"]
        self.assertEqual(check_row(exp, "iac-validate")["status"], "pass")
        self.assertEqual(check_row(exp, "iac-drift")["status"], "not-assessed")

    def test_cis_rows_cite_a_benchmark_version_and_a_number_only(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            for cis in exp["cis_rows"]:
                with self.subTest(fixture=name, row=cis["recommendation"]):
                    # Linked, never copied: no title or body text in a row.
                    self.assertEqual(
                        sorted(cis), ["applied", "benchmark_version", "recommendation"]
                    )
                    self.assertRegex(cis["recommendation"], r"^\d+(\.\d+)+$")
                    self.assertIn(cis["benchmark_version"], BENCHMARKS)

    def test_a_cis_row_is_applied_only_when_the_declared_docker_version_matches(self):
        applied = set()
        for name, exp in FIXTURE_EXPECTATIONS.items():
            for cis in exp["cis_rows"]:
                with self.subTest(fixture=name, row=cis["recommendation"]):
                    self.assertEqual(
                        cis["applied"],
                        cis_applies(cis["benchmark_version"], exp["declared_docker"]),
                    )
                    applied.add(cis["applied"])
        # Both a matching and a non-matching case are covered.
        self.assertEqual(applied, {True, False})

    def test_the_cis_row_status_follows_the_declared_docker_version(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            row = check_row(exp, "cis-docker")
            has_compose = (
                check_row(exp, "service-privilege")["status"] != "not-applicable"
            )
            with self.subTest(name):
                if any(c["applied"] for c in exp["cis_rows"]):
                    self.assertIn(row["status"], ("pass", "fail"))
                elif exp["cis_rows"]:
                    # Declared but outside the benchmark's Docker version.
                    self.assertEqual(row["status"], "not-applicable")
                    self.assertIn(exp["declared_docker"], row["reason"])
                    for cis in exp["cis_rows"]:
                        self.assertIn(cis["benchmark_version"], row["reason"])
                elif has_compose:
                    # A Docker host with no declared version cannot be matched.
                    self.assertEqual(row["status"], "not-assessed")
                    self.assertIsNone(exp["declared_docker"])
                else:
                    self.assertEqual(row["status"], "not-applicable")

    def test_each_failed_check_has_a_finding_and_each_finding_a_failed_check(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            failed = {c["check_id"] for c in exp["checks"] if c["status"] == "fail"}
            findings = exp["findings_json"]["findings"]
            with self.subTest(name):
                self.assertEqual({f["check_id"] for f in findings}, failed)
                for finding in findings:
                    self.assertEqual(finding["domain"], "infra")
                    self.assertEqual(
                        finding["key"],
                        f"infra:{finding['check_id']}:{finding['evidence'][0]['ref']}",
                    )

    def test_findings_are_exactly_the_planted_defects(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            reported = sorted(
                (f["check_id"], f["evidence"][0]["ref"])
                for f in exp["findings_json"]["findings"]
            )
            planted = sorted((p["check_id"], p["paths"][0]) for p in exp["planted"])
            with self.subTest(name):
                self.assertEqual(reported, planted)

    def test_a_cis_finding_cites_its_benchmark_version_and_the_declared_docker(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            for finding in exp["findings_json"]["findings"]:
                if finding["check_id"] != "cis-docker":
                    continue
                cis = exp["cis_rows"][0]
                with self.subTest(name):
                    self.assertTrue(cis["applied"])
                    self.assertEqual(
                        finding["rule_source"],
                        {
                            "source": EXPECTATIONS["cis"]["url"],
                            "revision": cis["benchmark_version"],
                        },
                    )
                    self.assertIn(cis["recommendation"], finding["claim"])
                    self.assertIn(exp["declared_docker"], finding["claim"])

    def test_the_controls_report_nothing(self):
        controlled = [n for n, e in FIXTURE_EXPECTATIONS.items() if e["controls"]]
        self.assertEqual(
            sorted(controlled),
            [
                "ci-cost-clean",
                "cis-nonmatching",
                "compose-justified",
                "iac-no-collector",
                "ops-clean",
            ],
        )
        for name in controlled:
            exp = FIXTURE_EXPECTATIONS[name]
            with self.subTest(name):
                self.assertEqual(exp["findings_json"]["findings"], [])
                self.assertEqual(exp["planted"], [])
                self.assertNotIn("fail", {c["status"] for c in exp["checks"]})

    def test_each_judged_input_decides_its_checks_and_cites_lines_that_exist(self):
        # Re-derived from the fixture files, not from checks.py: a pass or fail
        # cites a tracked file and a line in it, and the check row follows it.
        judged_ids = sorted(c for c, v in CATALOG.items() if v.get("judged"))
        for name, exp in FIXTURE_EXPECTATIONS.items():
            repo = FIXTURE_REPOS[name]
            files = set(tracked(repo))
            with self.subTest(name):
                # `runbook-current` is judged where the code found no state
                # (not-applicable) and where its own reading passes (the model
                # must pass it too); a code fail or gap stands without an answer.
                wanted = [
                    c
                    for c in judged_ids
                    if c != "runbook-current"
                    or check_row(exp, c)["status"] in ("pass", "not-applicable")
                ]
                self.assertEqual(sorted(j["check_id"] for j in exp["judged"]), wanted)
                for j in exp["judged"]:
                    row = check_row(exp, j["check_id"])
                    self.assertEqual(
                        (row["status"], row["reason"]), (j["status"], j["reason"])
                    )
                    self.assertEqual(
                        j["refs"] is not None, j["status"] in ("pass", "fail")
                    )
                    # Each cited line holds the word the entry says it is cited for
                    # (`judged_markers`, one per ref, apart from the entry because
                    # `--judged` is a closed document).
                    markers = exp["judged_markers"].get(j["check_id"], [])
                    self.assertEqual(len(markers), len(j["refs"] or []), j["check_id"])
                    for ref, marker in zip(j["refs"] or [], markers):
                        path, line = ref.rsplit(":", 1)
                        self.assertIn(path, files)
                        text = (repo / path).read_text().splitlines()
                        self.assertLessEqual(int(line), len(text))
                        self.assertIn(marker, text[int(line) - 1], (ref, marker))
                self.assertEqual(
                    sorted(exp["judged_markers"]),
                    sorted(j["check_id"] for j in exp["judged"] if j["refs"]),
                )

    def test_a_refused_judged_answer_is_one_the_fixture_itself_disproves(self):
        # Re-derived from the files: the floor of `dependency-update-tool` refuses a
        # pass where no bot config is tracked and a not-applicable where a manifest
        # is, so each listed answer is wrong for a reason a reader can see.
        manifests = ("requirements.txt", "package.json", "pyproject.toml", "go.mod")
        bots = (".github/dependabot.yml", ".github/dependabot.yaml", "renovate.json")
        seen = 0
        for name, exp in FIXTURE_EXPECTATIONS.items():
            files = tracked(FIXTURE_REPOS[name])
            for refused in exp.get("refused_judged", []):
                seen += 1
                with self.subTest(fixture=name, answer=refused["status"]):
                    self.assertEqual(refused["check_id"], "dependency-update-tool")
                    self.assertTrue(CATALOG[refused["check_id"]].get("judged"))
                    self.assertTrue(refused["error"])
                    if refused["status"] == "pass":
                        self.assertFalse([f for f in files if f in bots])
                        self.assertTrue([f for f in files if f in manifests])
                    else:
                        self.assertEqual(refused["status"], "not-applicable")
                        self.assertTrue([f for f in files if f in manifests])
                        self.assertIn("requirements.txt", refused["error"])
        self.assertEqual(seen, 2)

    def test_the_expected_ci_figures_follow_from_the_export(self):
        # The rules worked a second time, from the export alone.
        for name in ("ci-cost-private", "ci-cost-public", "ci-cost-clean"):
            doc = FIXTURE_EXPECTATIONS[name]["ci_cost"]["input"]
            want = FIXTURE_EXPECTATIONS[name]["ci_cost"]["expected"]
            private = doc["repo_visibility"] == "private"
            included = {"free": 2000, "pro": 3000, "team": 3000, "enterprise": 50000}[
                doc["plan"]
            ]
            total = billed = waste = projected = 0.0
            for wf in doc["workflows"]:
                cost = sum(j["billable_minutes_month"] for j in wf["jobs"])
                for j in wf["jobs"]:
                    rate = {"ubuntu": 1, "windows": 5 / 3, "macos": 31 / 3}[
                        next(
                            k
                            for k in ("ubuntu", "windows", "macos")
                            if k in j["runner"]
                        )
                    ]
                    self.assertAlmostEqual(
                        j["billable_minutes_month"],
                        -(-j["job_minutes"] // 1) * rate * j["legs"] * wf["runs_month"],
                        places=1,
                    )
                total += cost
                billed += cost if private else 0
                # Standard runners are free on a public repo: a saving is waste
                # only on the job entry it names, and only where that is billed.
                for j in wf["jobs"]:
                    saved = sum(
                        c["minutes_saved_month"]
                        for c in doc["cuts"]
                        if c["ref"].startswith(wf["path"] + ":")
                        and (c["job"], c["runner"]) == (j["name"], j["runner"])
                        and c["basis"] != "projected"
                    )
                    waste += min(saved, j["billable_minutes_month"] if private else 0)
            projected = sum(
                c["minutes_saved_month"]
                for c in doc["cuts"]
                if c["basis"] == "projected"
            )
            with self.subTest(name):
                self.assertEqual(want["total_billable_minutes_month"], total)
                self.assertEqual(want["billed_minutes_month"], billed)
                self.assertEqual(want["waste_minutes_month"], waste)
                self.assertEqual(want["projected_minutes_month"], projected)
                self.assertEqual(want["included_minutes"], included)
                # The public cap and the 5% and 10% bands.
                severity = (
                    "high"
                    if waste > included * 0.05
                    else "med"
                    if billed > included * 0.1
                    else "low"
                )
                if doc["cuts"] or name != "ci-cost-clean":
                    self.assertEqual(want["severity"], severity if private else "low")
                else:
                    # No cut and a usage inside the band: nothing to report.
                    self.assertIsNone(want["severity"])
                    self.assertEqual(want["status"], "pass")

    def test_each_findings_json_passes_the_strict_verdict_gate(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            with self.subTest(name):
                self.assertEqual(
                    status.verdict_problems(exp["findings_json"], require_planned=True),
                    [],
                )

    def test_scorecard_and_coverage_follow_the_checks_and_findings(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            doc = exp["findings_json"]
            with self.subTest(name):
                self.assertEqual(
                    [a["area"] for a in doc["scorecard"]["areas"]],
                    [c["area"] for c in doc["coverage"]],
                )
                for card, cover in zip(doc["scorecard"]["areas"], doc["coverage"]):
                    self.assert_area(exp, card, cover)
                verdicts = [
                    a["verdict"]
                    for a in doc["scorecard"]["areas"]
                    if a["verdict"] in VERDICT_RANK
                ]
                self.assertEqual(
                    doc["scorecard"]["overall"],
                    min(verdicts, key=lambda v: VERDICT_RANK[v])
                    if verdicts
                    else "not_assessed",
                )
                self.assertEqual(doc["scorecard"]["blockers"], [])

    def assert_area(self, exp: dict, card: dict, cover: dict) -> None:
        area = card["area"]
        rows = [c for c in exp["checks"] if CATALOG[c["check_id"]]["area"] == area]
        findings = sorted(
            (
                f
                for f in exp["findings_json"]["findings"]
                if CATALOG[f["check_id"]]["area"] == area
            ),
            key=lambda f: (SEVERITY_RANK[f["severity"]], f["id"]),
        )
        self.assertTrue(card["applies"])
        want = {
            "blocker": "not_ready",
            "high": "ready_with_fixes",
            "med": "ready_with_fixes",
        }
        worst = findings[0]["severity"] if findings else "low"
        planned = [r for r in rows if r["status"] != "not-applicable"]
        gaps = [r for r in planned if r["status"] in ("not-assessed", "error")]
        planned_ids = [r["check_id"] for r in planned]
        self.assertEqual(cover["planned_methods"], planned_ids)
        # The primaries are the seven the area began with that are planned; with
        # none planned, every planned method is primary.
        primary = [
            c for c, v in CATALOG.items() if v.get("primary") and c in planned_ids
        ]
        primary = primary or planned_ids
        self.assertEqual(cover["primary_methods"], primary)
        verdict = want.get(worst, "ready")
        skipped_ids = {r["check_id"] for r in gaps}
        gone = [m for m in primary if m in skipped_ids]
        if verdict != "not_ready" and len(gone) * 2 > len(primary):
            # More than half of the primaries never ran (infra-audit's rule; a tie
            # passes): the area is Not assessed and the reason names them.
            self.assertEqual(card["verdict"], "not_assessed")
            first = next(r["reason"] for r in gaps if r["check_id"] == gone[0])
            self.assertEqual(
                card["not_assessed_reason"],
                f"{len(gone)} of {len(primary)} primary methods not run: {', '.join(gone)}: {first}",
            )
            self.assertEqual(cover["not_assessed_reason"], card["not_assessed_reason"])
        elif verdict != "not_ready" and len(gaps) * 2 > len(planned):
            # Most planned methods never ran: the area is Not assessed.
            self.assertEqual(card["verdict"], "not_assessed")
            self.assertEqual(
                card["not_assessed_reason"],
                f"{len(gaps)} of {len(planned)} planned methods not run: {gaps[0]['reason']}",
            )
            self.assertEqual(cover["not_assessed_reason"], card["not_assessed_reason"])
        else:
            self.assertEqual(card["verdict"], verdict)
            self.assertIsNone(card["not_assessed_reason"])
        self.assertEqual(card["top_finding"], findings[0]["id"] if findings else None)
        # The scanners and tofu validate read each fixture's files.
        self.assertEqual(cover["ran"], any(exp["scanner_inputs"].values()))
        # A check nobody could assess is a named gap, never silent.
        self.assertEqual(
            cover["skipped_methods"],
            [
                {"method": r["check_id"], "reason": r["reason"]}
                for r in rows
                if r["status"] in ("not-assessed", "error")
            ],
        )


if __name__ == "__main__":
    unittest.main()
