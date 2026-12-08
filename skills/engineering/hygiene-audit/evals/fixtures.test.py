"""Self-tests for the hygiene-audit evals: the fixtures generate the same repos
every time and hold the planted defects, and expectations.json is valid v2
findings plus check statuses that agree with the fixtures and with each other.

Needs only the standard library and git. No claude call is made.

Run: python3 -B skills/engineering/hygiene-audit/evals/fixtures.test.py
"""

from __future__ import annotations

import copy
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

GATE_REASON = "Needs test-audit gate results"
SEVERITY_RANK = {"blocker": 0, "high": 1, "med": 2, "low": 3}
VERDICT_RANK = {"not_ready": 0, "ready_with_fixes": 1, "ready": 2}

# The workflow parser's subset leaves out these (#732 Q06-2).
SUBSET_BREAKERS = {
    "anchor": re.compile(r"(?m)(?::|-)[ \t]+&[\w-]+"),
    "alias": re.compile(r"(?m)(?::|-)[ \t]+\*[\w-]+"),
    "tag": re.compile(r"(?m)(?::|-)[ \t]+![\w!]+"),
}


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


def yaml_features(text: str) -> set[str]:
    found = {name for name, pattern in SUBSET_BREAKERS.items() if pattern.search(text)}
    documents = len(re.findall(r"(?m)^---[ \t]*$", text))
    if documents > 1 or (documents == 1 and not text.startswith("---")):
        found.add("multi-document")
    return found


def job_block(text: str, job: str) -> str | None:
    match = re.search(rf"(?ms)^  {re.escape(job)}:\n(.*?)(?=^  \S|\Z)", text)
    return match.group(1) if match else None


def needs_of(text: str, job: str) -> list[str]:
    block = job_block(text, job) or ""
    match = re.search(r"(?m)^\s+needs:\s*\[([^\]]*)\]", block)
    return [n.strip() for n in match.group(1).split(",")] if match else []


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
        again = fixtures.generate(self.root / "first", only=["userscript", "clean"])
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
            fixtures.generate(self.first["userscript"])

    def test_the_planted_defects_are_in_the_fixtures(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            repo = self.first[name]
            for planted in exp["planted"]:
                with self.subTest(fixture=name, planted=planted["id"]):
                    for rel in planted["paths"]:
                        self.assertTrue((repo / rel).is_file(), f"{rel} missing")
                    self.assert_planted(repo, planted)

    def assert_planted(self, repo: Path, planted: dict) -> None:
        names = tracked(repo)
        source = (repo / planted["paths"][0]).read_text()
        if "mentions" in planted:
            # Documented, but the thing it names is not there.
            self.assertIn(planted["mentions"], source)
            for gone in planted["absent"]:
                if "lacks" in gone:
                    self.assertNotIn(gone["lacks"], (repo / gone["path"]).read_text())
                else:
                    self.assertNotIn(gone["path"], names)
        elif "commented" in planted:
            # The command appears only in a comment, so no step runs it.
            lines = [line.strip() for line in source.splitlines()]
            self.assertTrue(
                any(l.startswith("#") and planted["commented"] in l for l in lines)
            )
            self.assertFalse(
                any(not l.startswith("#") and planted["commented"] in l for l in lines)
            )
        elif "excluded_job" in planted:
            # A real job runs the gate's command but is not in the gate's needs.
            block = job_block(source, planted["excluded_job"])
            assert block is not None, "excluded job missing"
            self.assertIn(planted["command"], block)
            needs = needs_of(source, planted["gate"])
            self.assertTrue(needs)
            self.assertNotIn(planted["excluded_job"], needs)
        elif "ignored" in planted:
            # A binary crate's lockfile is ignored and so never committed.
            self.assertIn(planted["ignored"], source.splitlines())
            self.assertNotIn(planted["ignored"], names)
            self.assertIn(planted["manifest"], names)
            self.assertIn("src/main.rs", names)
        else:
            self.fail(f"no assertion for planted {planted['id']}")

    def test_workflow_files_are_inside_or_outside_the_parser_subset_as_expected(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            for workflow in exp["workflows"]:
                with self.subTest(fixture=name, path=workflow["path"]):
                    text = (self.first[name] / workflow["path"]).read_text()
                    wanted = set(workflow.get("features", []))
                    self.assertEqual(yaml_features(text), wanted)
                    self.assertEqual(workflow["in_subset"], not wanted)
                    if "reusable" in workflow:
                        self.assertIn(f"uses: {workflow['reusable']}", text)

    def test_every_workflow_file_is_listed_in_the_expectations(self):
        for name, repo in self.first.items():
            listed = {w["path"] for w in FIXTURE_EXPECTATIONS[name]["workflows"]}
            on_disk = {n for n in tracked(repo) if n.startswith(".github/workflows/")}
            with self.subTest(name):
                self.assertEqual(on_disk, listed)

    def test_an_exemption_is_declared_in_the_repo_and_the_exempt_things_are_absent(
        self,
    ):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            repo = self.first[name]
            for exemption in exp["exemptions"]:
                with self.subTest(fixture=name, path=exemption["path"]):
                    text = (repo / exemption["path"]).read_text()
                    self.assertIn(exemption["heading"], text)
                    names = tracked(repo)
                    self.assertFalse(any(n.startswith(".github/") for n in names))
                    self.assertFalse(any("test" in n for n in names))
                    self.assertFalse(any(n.endswith(".lock") for n in names))

    def test_gates_are_documented_exactly_where_gate_rows_are_not_applicable_otherwise(
        self,
    ):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            agent = self.first[name] / "CLAUDE.md"
            documented = agent.is_file() and bool(
                re.search(r"(?ms)^## Gates\n\n?- ", agent.read_text())
            )
            row = next(c for c in exp["checks"] if c["check_id"] == "gate-rows")
            with self.subTest(name):
                self.assertEqual(
                    row["status"], "not-assessed" if documented else "not-applicable"
                )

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
                    self.assertTrue(
                        host.endswith((".invalid", "github.com", "keepachangelog.com"))
                        or host in ("json-schema.org",),
                        host,
                    )


class ExpectationTests(unittest.TestCase):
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
        doc = copy.deepcopy(FIXTURE_EXPECTATIONS["ts-workspace"]["findings_json"])
        doc["findings"][0]["severity"] = "critical"
        doc["findings"][1].pop("key")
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
                    self.assertEqual(row["reason"] is None, decided)

    def test_gate_rows_alone_are_not_assessed_for_test_audit_results(self):
        # Q06-1: hygiene alone never runs a gate, so it never passes or fails one.
        for name, exp in FIXTURE_EXPECTATIONS.items():
            row = next(c for c in exp["checks"] if c["check_id"] == "gate-rows")
            with self.subTest(name):
                self.assertIn(row["status"], ("not-assessed", "not-applicable"))
                if row["status"] == "not-assessed":
                    self.assertEqual(row["reason"], GATE_REASON)
        statuses = {
            next(c for c in e["checks"] if c["check_id"] == "gate-rows")["status"]
            for e in FIXTURE_EXPECTATIONS.values()
        }
        self.assertEqual(statuses, {"not-assessed", "not-applicable"})

    def test_a_workflow_outside_the_parser_subset_is_not_parsed(self):
        # Q06-2: out-of-subset YAML is "not parsed", never a pass.
        seen = set()
        for name, exp in FIXTURE_EXPECTATIONS.items():
            row = next(c for c in exp["checks"] if c["check_id"] == "workflow-parse")
            out_of_subset = [w for w in exp["workflows"] if not w["in_subset"]]
            with self.subTest(name):
                if out_of_subset:
                    self.assertEqual(row["status"], "not-assessed")
                    self.assertTrue(row["reason"].startswith("not parsed"))
                elif exp["workflows"]:
                    self.assertEqual(row["status"], "pass")
                else:
                    self.assertEqual(row["status"], "not-applicable")
                seen.add(row["status"])
        self.assertEqual(seen, {"pass", "not-assessed", "not-applicable"})

    def test_a_reusable_workflow_is_not_assessed_not_passed(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            for workflow in exp["workflows"]:
                if "reusable" in workflow:
                    row = next(
                        c for c in exp["checks"] if c["check_id"] == "ci-tests-wired"
                    )
                    with self.subTest(name):
                        self.assertEqual(row["status"], "not-assessed")
                        self.assertIn(workflow["reusable"], row["reason"])

    def test_each_failed_check_has_a_finding_and_each_finding_a_failed_check(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            failed = {c["check_id"] for c in exp["checks"] if c["status"] == "fail"}
            findings = exp["findings_json"]["findings"]
            with self.subTest(name):
                self.assertEqual({f["check_id"] for f in findings}, failed)
                for finding in findings:
                    self.assertEqual(finding["domain"], "hygiene")
                    self.assertEqual(
                        finding["key"],
                        f"hygiene:{finding['check_id']}:{finding['evidence'][0]['ref']}",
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

    def test_the_controls_report_nothing(self):
        for name in ("clean", "exempt"):
            exp = FIXTURE_EXPECTATIONS[name]
            with self.subTest(name):
                self.assertEqual(exp["findings_json"]["findings"], [])
                self.assertEqual(exp["planted"], [])
                self.assertNotIn("fail", {c["status"] for c in exp["checks"]})
        exempt = FIXTURE_EXPECTATIONS["exempt"]
        exempted = {c for e in exempt["exemptions"] for c in e["checks"]}
        for row in exempt["checks"]:
            if row["check_id"] in exempted:
                self.assertEqual(row["status"], "not-applicable")
                self.assertIn("exempt", row["reason"])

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
                    min(verdicts, key=lambda v: VERDICT_RANK[v]),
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
        if all(r["status"] == "not-applicable" for r in rows):
            self.assertFalse(card["applies"])
            self.assertEqual(card["verdict"], "not_assessed")
            self.assertTrue(card["not_assessed_reason"].startswith("Not applicable"))
            self.assertFalse(cover["read"])
            self.assertEqual(cover["planned_methods"], [])
            return
        self.assertTrue(card["applies"])
        self.assertEqual(
            cover["planned_methods"],
            [r["check_id"] for r in rows if r["status"] != "not-applicable"],
        )
        self.assertIsNone(card["not_assessed_reason"])
        want = {
            "blocker": "not_ready",
            "high": "ready_with_fixes",
            "med": "ready_with_fixes",
        }
        worst = findings[0]["severity"] if findings else "low"
        self.assertEqual(card["verdict"], want.get(worst, "ready"))
        self.assertEqual(card["top_finding"], findings[0]["id"] if findings else None)
        # A check nobody could assess is a named gap, never silent.
        self.assertEqual(
            cover["skipped_methods"],
            [
                {"method": r["check_id"], "reason": r["reason"]}
                for r in rows
                if r["status"] == "not-assessed"
            ],
        )


if __name__ == "__main__":
    unittest.main()
