"""Self-tests for the research-audit evals: the fixtures generate the same files
every time, each planted condition (a failed market test, a floor not met, a blocked
source, an unreadable page, a budget past its ceiling) is in the fixture it is
claimed for, and expectations.json is valid v2 findings plus check statuses and run
states that agree with the fixtures and with each other.

Needs only the standard library. No network or claude call is made.

Run: python3 -B skills/engineering/research-audit/evals/fixtures.test.py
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
from typing import Any, cast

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
SCRUB = AUDIT / "scrub.py"
NETWORK_IMPORT = re.compile(
    r"(?m)^\s*(?:import|from)\s+(?:socket|ssl|urllib|http|requests|httpx)\b"
)
FLOOR_TOPICS = ("competitors-prior-art", "what-users-say")


def request_of(folder: Path) -> dict[str, Any]:
    return json.loads((folder / "request.json").read_text())


def files_of(folder: Path) -> dict[str, str]:
    return {
        p.relative_to(folder).as_posix(): p.read_text()
        for p in sorted(folder.rglob("*"))
        if p.is_file()
    }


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
                self.assertEqual(
                    files_of(self.first[name]), files_of(self.second[name])
                )

    def test_regenerating_over_an_earlier_copy_gives_the_same_files(self):
        again = fixtures.generate(self.root / "first", only=["not-selected"])
        self.assertEqual(
            files_of(again["not-selected"]), files_of(self.second["not-selected"])
        )

    def test_refuses_a_folder_it_did_not_create(self):
        stray = self.root / "stray"
        stray.mkdir()
        (stray / "keep.txt").write_text("mine")
        with self.assertRaises(fixtures.FixtureError):
            fixtures.generate(stray)
        self.assertTrue((stray / "keep.txt").exists())
        with self.assertRaises(fixtures.FixtureError):
            fixtures.generate(self.root / "first", only=["nope"])

    def test_each_selection_the_gate_decides_has_a_fixture(self):
        seen = set()
        for name in fixtures.FIXTURES:
            sel = request_of(self.first[name])["selection"]
            seen.add(
                (
                    sel["research"],
                    sel["all"],
                    sel["visibility"],
                    sel["names_other_users"],
                )
            )
        self.assertIn((True, False, "private", False), seen)  # --research, private
        self.assertIn((False, True, "public", True), seen)  # --all, passes the test
        self.assertIn((False, True, "private", False), seen)  # --all, private
        self.assertIn((False, True, "public", False), seen)  # --all, no other users
        self.assertIn((False, False, "public", True), seen)  # neither

    def test_the_readme_names_other_users_exactly_where_the_selection_says_so(self):
        for name, folder in self.first.items():
            sel = request_of(folder)["selection"]
            readme = (folder / "README.md").read_text()
            with self.subTest(name):
                self.assertEqual("## Who uses it" in readme, sel["names_other_users"])

    def test_the_selection_in_each_fixture_is_the_one_the_expectation_records(self):
        for name, folder in self.first.items():
            with self.subTest(name):
                self.assertEqual(
                    request_of(folder)["selection"],
                    FIXTURE_EXPECTATIONS[name]["selection"],
                )

    def test_below_the_floor_is_below_the_floor_in_the_fixture(self):
        request = request_of(self.first["below-the-floor"])
        users = [
            q
            for q in request["queries"]
            if q["topic"] == "what-users-say" and not q.get("blocked")
        ]
        self.assertEqual(len(users), 2)
        self.assertEqual({q["kind"] for q in request["queries"]}, {"web-search"})

    def test_every_other_running_fixture_meets_the_floor(self):
        for name in (
            "public-with-users",
            "explicit-research",
            "unreadable-source",
            "over-the-ceiling",
        ):
            request = request_of(self.first[name])
            answered = [q for q in request["queries"] if not q.get("blocked")]
            with self.subTest(name):
                for topic in FLOOR_TOPICS:
                    self.assertGreaterEqual(
                        sum(q["topic"] == topic for q in answered), 3
                    )
                self.assertGreaterEqual(len({q["kind"] for q in answered}), 2)

    def test_the_blocked_query_names_its_alternative_and_the_unreadable_page_has_no_revision(
        self,
    ):
        request = request_of(self.first["unreadable-source"])
        blocked = [q for q in request["queries"] if q.get("blocked")]
        self.assertEqual(len(blocked), 1)
        self.assertTrue(blocked[0]["alternative"])
        unread = [s for s in request["sources"] if s.get("available") is False]
        self.assertEqual(len(unread), 1)
        for field in ("revision", "date_read", "quote", "summary"):
            self.assertNotIn(field, unread[0])

    def test_every_read_page_has_a_revision_or_a_date_and_every_quote_is_short(self):
        for name, folder in self.first.items():
            for src in request_of(folder).get("sources", []):
                if src.get("available") is False:
                    continue
                with self.subTest(fixture=name, url=src["url"]):
                    self.assertTrue(src.get("revision") or src.get("date_read"))
                    self.assertLess(len(src.get("quote", "").split()), 15)

    def test_the_over_the_ceiling_fixture_is_past_one_and_a_half_times_the_budget(self):
        used = request_of(self.first["over-the-ceiling"])["usage"]["tokens"]
        self.assertGreater(used, 120_000 * 1.5)
        for name in ("public-with-users", "explicit-research"):
            self.assertLessEqual(
                request_of(self.first[name])["usage"]["tokens"], 120_000
            )

    def test_the_private_repo_s_name_is_in_no_query_of_its_fixture(self):
        request = request_of(self.first["explicit-research"])
        self.assertEqual(request["private_terms"], ["tide-sync"])
        for q in request["queries"]:
            self.assertNotIn("tide-sync", q["text"].lower())

    def test_nothing_in_the_fixtures_can_reach_a_network(self):
        self.assertNotRegex((HERE / "fixtures.py").read_text(), NETWORK_IMPORT)
        for name, folder in self.first.items():
            text = " ".join(files_of(folder).values())
            for url in re.findall(r"https?://[^\s\"']+", text):
                with self.subTest(fixture=name, url=url):
                    host = re.sub(r"^https?://", "", url).split("/")[0]
                    self.assertTrue(host.endswith(".invalid"), host)

    def test_the_fixtures_and_expectations_hold_no_private_path_or_real_address(self):
        blobs = {"expectations.json": (HERE / "expectations.json").read_text()}
        for name, folder in self.first.items():
            for rel, text in files_of(folder).items():
                blobs[f"{name}/{rel}"] = text
        for label, text in blobs.items():
            with self.subTest(label):
                self.assertNotRegex(text, r"/Users/|/home/\w|/private/tmp|/var/folders")
                self.assertNotRegex(text, r"\b\d{1,3}(?:\.\d{1,3}){3}\b")
                self.assertNotRegex(text, r"[\w.+-]+@[\w-]+\.[\w.]+")
                self.assertNotRegex(text, r"\b(?:ghp|sk|AKIA)[_-]?[A-Za-z0-9]{16,}")

    def test_the_fixtures_and_expectations_pass_the_publish_scrub(self):
        paths = [HERE / "expectations.json"]
        for folder in self.first.values():
            paths += sorted(p for p in folder.iterdir() if p.is_file())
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
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)


class ExpectationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.folders = fixtures.generate(Path(tmp.name) / "fx")

    def test_each_findings_json_is_a_valid_v2_document(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            with self.subTest(name):
                self.assertEqual(migrate_findings.validate(exp["findings_json"]), [])

    def test_the_validator_rejects_a_broken_document(self):
        doc = copy.deepcopy(FIXTURE_EXPECTATIONS["public-with-users"]["findings_json"])
        doc["lens_coverage"][0]["lens"] = "research"
        doc.pop("coverage")
        self.assertTrue(migrate_findings.validate(doc))

    def test_check_statuses_and_run_states_are_known(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            with self.subTest(name):
                status.validate_run_state(exp["run_state"])
                for row in exp["checks"]:
                    status.validate_check_status(row["status"])

    def test_a_fixture_that_ran_decides_every_check_and_one_that_did_not_only_the_gate(
        self,
    ):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            ids = [c["check_id"] for c in exp["checks"]]
            with self.subTest(name):
                self.assertEqual(
                    sorted(ids), sorted(CATALOG) if exp["ran"] else ["run-gate"]
                )

    def test_a_reason_is_given_exactly_when_a_check_did_not_pass(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            for row in exp["checks"]:
                with self.subTest(fixture=name, check=row["check_id"]):
                    self.assertEqual(row["reason"] is None, row["status"] == "pass")

    def test_the_module_owns_no_area_and_rates_nothing_in_any_expectation(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            doc = exp["findings_json"]
            with self.subTest(name):
                self.assertEqual(doc["findings"], [])
                self.assertEqual(doc["scorecard"]["areas"], [])
                self.assertEqual(doc["scorecard"]["blockers"], [])
                self.assertEqual(doc["scorecard"]["overall"], "not_assessed")
                self.assertEqual(doc["coverage"], [])
                self.assertIsNone(doc["go_public"])

    def test_the_lens_coverage_is_the_market_lens_and_only_when_the_module_ran(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            lenses = exp["findings_json"]["lens_coverage"]
            with self.subTest(name):
                if exp["ran"]:
                    self.assertEqual([entry["lens"] for entry in lenses], ["market"])
                else:
                    self.assertEqual(lenses, [])

    def test_a_module_that_did_not_run_is_not_assessed_with_the_gate_reason(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            if exp["ran"]:
                continue
            with self.subTest(name):
                (row,) = exp["checks"]
                self.assertEqual(row["status"], "not-assessed")
                self.assertTrue(row["reason"])
                self.assertEqual(exp["run_state"], "complete")
                self.assertTrue(exp["not_assessed"])
                self.assertIsNone(exp["budget"])
                self.assertEqual(exp["queries"], 0)
                self.assertEqual(sum(exp["evidence"].values()), 0)

    def test_the_gate_expectation_follows_the_market_test_in_the_selection(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            sel = exp["selection"]
            passes = sel["research"] or (
                sel["all"]
                and sel["visibility"] == "public"
                and sel["names_other_users"]
            )
            with self.subTest(name):
                self.assertEqual(exp["ran"], bool(passes))

    def test_the_run_state_follows_the_rows(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            by_id = {c["check_id"]: c for c in exp["checks"]}
            if "budget" in by_id and by_id["budget"]["status"] != "pass":
                expected = "budget-exhausted"
            elif any(
                by_id.get(c, {}).get("status") == "not-assessed"
                for c in ("query-floor", "source-kinds")
            ):
                expected = "partial"
            else:
                expected = "complete"
            with self.subTest(name):
                self.assertEqual(exp["run_state"], expected)

    def test_the_evidence_counts_are_the_pages_that_were_read(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            sources = request_of(self.folders[name]).get("sources", [])
            read = (
                [s for s in sources if s.get("available") is not False]
                if exp["ran"]
                else []
            )
            gotchas = [s for s in read if s["topic"] == "technical-gotchas"]
            if name == "below-the-floor":
                # Only the pages from the one kind of source the run queried.
                kinds = {q["kind"] for q in request_of(self.folders[name])["queries"]}
                read = [s for s in read if s["kind"] in kinds]
                gotchas = [s for s in read if s["topic"] == "technical-gotchas"]
            with self.subTest(name):
                self.assertEqual(exp["evidence"]["research"], len(read))
                self.assertEqual(exp["evidence"]["external-facts"], len(gotchas))
                self.assertEqual(exp["evidence"]["tech-stack"], len(gotchas))

    def test_an_unreadable_source_is_reported_not_assessed_and_is_not_evidence(self):
        exp = FIXTURE_EXPECTATIONS["unreadable-source"]
        by_id = {c["check_id"]: c for c in exp["checks"]}
        self.assertEqual(by_id["source-records"]["status"], "not-assessed")
        self.assertIn("did not answer", by_id["source-records"]["reason"])
        self.assertEqual(exp["evidence"]["research"], 5)
        self.assertEqual(exp["run_state"], "complete")


if __name__ == "__main__":
    unittest.main()
