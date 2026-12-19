"""Self-tests for the data-audit evals: the fixtures generate the same repos every
time and hold the planted defects (each one reproduced by running the fixture
code with an injected fetch), and expectations.json is valid v2 findings plus
check statuses that agree with the fixtures and with each other.

Needs only the standard library and git. No network or claude call is made.

Run: python3 -B skills/engineering/data-audit/evals/fixtures.test.py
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
from datetime import datetime, timedelta, timezone
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import ModuleType
from typing import Callable, cast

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

SEVERITY_RANK = {"blocker": 0, "high": 1, "med": 2, "low": 3}
VERDICT_RANK = {"not_ready": 0, "ready_with_fixes": 1, "ready": 2}
NETWORK_IMPORT = re.compile(
    r"(?m)^\s*(?:import|from)\s+(?:socket|ssl|urllib|http|requests|httpx)\b"
)

UPDATE_WORDS = re.compile(r"(?i)\b(update|refresh|expire\w*|verify|pins?)\b")

# AC-11-1: the six defect fixtures and the check each one plants a defect for.
AC_11_1 = {
    "stale-schema": "schema-drift",
    "duplicate-on-retry": "idempotent-ingest",
    "partial-page": "pagination-complete",
    "time-zone-boundary": "time-zone-boundary",
    "rounding-edge": "rounding-boundary",
    "source-unavailable": "source-unavailable-handling",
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


def row_of(exp: dict, check_id: str) -> dict:
    return next(c for c in exp["checks"] if c["check_id"] == check_id)


# ---------------------------------------------------------------- behaviour demos
# Each planted defect (and each guard) is shown by running the fixture's code
# with an injected fetch. A demo takes the test case, the subject module and the
# repo path; the keys are the `id`s in expectations.json.

Demo = Callable[[unittest.TestCase, ModuleType, Path], None]


def demo_silent_zero_amount(case, mod, repo):
    december = mod.load_orders(repo / "samples" / "orders-2025-12.csv")
    case.assertEqual(sum(o["amount"] for o in december), 52.5)
    january = mod.load_orders(repo / "samples" / "orders-2026-01.csv")
    case.assertEqual(len(january), 2)
    case.assertEqual([o["amount"] for o in january], [0.0, 0.0])


def demo_retry_duplicates_rows(case, mod, repo):
    rows: list[dict] = []
    calls: list[int] = []

    def notify(count):
        calls.append(count)
        if len(calls) == 1:
            raise TimeoutError

    batch = [{"reading_id": "r-1"}, {"reading_id": "r-2"}]
    mod.store_with_retry(batch, rows, notify)
    case.assertEqual([r["reading_id"] for r in rows], ["r-1", "r-2", "r-1", "r-2"])


def demo_first_page_only(case, mod, repo):
    pages = {
        1: {"items": [1, 2], "next_page": 2, "total": 5},
        2: {"items": [3, 4], "next_page": 3, "total": 5},
        3: {"items": [5], "next_page": None, "total": 5},
    }
    result = mod.pull_all(pages.__getitem__)
    case.assertEqual(result["items"], [1, 2])
    case.assertEqual(result["total"], 5)
    case.assertTrue(result["complete"])


def demo_utc_day_for_local_day(case, mod, repo):
    # 05:30 UTC on 1 March is 23:30 on 28 February in US Central (UTC-6 in winter).
    event = datetime(2026, 3, 1, 5, 30, tzinfo=timezone.utc)
    central = timezone(timedelta(hours=-6))
    case.assertEqual(event.astimezone(central).date().isoformat(), "2026-02-28")
    case.assertEqual(mod.day_of(event.timestamp()), "2026-03-01")
    case.assertEqual(
        mod.daily_totals([{"ts": event.timestamp(), "cents": 500}]),
        {"2026-03-01": 500},
    )


def demo_banker_rounding_half_cent(case, mod, repo):
    for amount in (250, 650):  # 2.5 and 6.5 cents
        half_up = (amount + 50) // 100
        case.assertEqual(mod.fee_cents(amount), half_up - 1)
    case.assertEqual(mod.fee_cents(249), (249 + 50) // 100)  # off the boundary


def demo_stale_stamped_fresh(case, mod, repo):
    def fetch():
        raise ConnectionError

    cache = {"rates": {"usd": 1.0}, "fetched_at": "2026-01-01"}
    out = mod.refresh(cache, fetch, "2026-02-01")
    case.assertEqual(out["rates"], {"usd": 1.0})  # still the old rates
    case.assertEqual(out["fetched_at"], "2026-02-01")  # stamped as just read


def _two_tasks() -> dict:
    return {"a": {"id": "a", "title": "one"}, "b": {"id": "b", "title": "two"}}


def demo_empty_list_wipes(case, mod, repo):
    case.assertEqual(mod.sync(_two_tasks(), list), {})


def demo_tombstone_only_deletes(case, mod, repo):
    case.assertEqual(mod.sync(_two_tasks(), list), _two_tasks())
    partial = mod.sync(_two_tasks(), lambda: [{"id": "a", "title": "uno"}])
    case.assertEqual(sorted(partial), ["a", "b"])
    case.assertEqual(partial["a"]["title"], "uno")
    removed = mod.sync(_two_tasks(), lambda: [{"id": "b", "deleted": True}])
    case.assertEqual(sorted(removed), ["a"])


def demo_corrupt_file_resets_to_empty(case, mod, repo):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "searches.json"
        path.write_text("{not json")
        case.assertEqual(mod.load(path), {"searches": []})  # no error, no name
        mod.save(path, mod.load(path))
        case.assertEqual(json.loads(path.read_text()), {"searches": []})  # erased


def demo_save_writes_in_place(case, mod, repo):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "searches.json"
        mod.save(path, {"searches": ["a"]})
        with case.assertRaises(TypeError):
            mod.save(path, {"searches": [object()]})  # fails after the first bytes
        with case.assertRaises(ValueError):
            json.loads(path.read_text())  # the old copy is gone, the new is cut off


def demo_atomic_versioned_store(case, mod, repo):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "searches.json"
        mod.save(path, {"searches": ["a"]})
        case.assertEqual(mod.load(path), {"version": 1, "searches": ["a"]})
        with case.assertRaises(TypeError):
            mod.save(path, {"searches": [object()]})
        case.assertEqual(mod.load(path)["searches"], ["a"])  # old copy intact
        path.write_text("{not json")
        with case.assertRaises(mod.StoreCorrupt) as caught:
            mod.load(path)
        case.assertIn(str(path), str(caught.exception))  # the file is named
        path.write_text('{"version": 2, "searches": []}')
        with case.assertRaises(mod.StoreCorrupt):
            mod.load(path)


def demo_no_update_path(case, mod, repo):
    import inspect

    # The figures apply whatever the year; the module has nothing that ages them.
    case.assertEqual(
        list(inspect.signature(mod.must_file).parameters), ["income_cents"]
    )
    case.assertTrue(mod.must_file(1_270_000))
    case.assertFalse(mod.must_file(1_269_999))
    names = [n.lower() for n in vars(mod) if not n.startswith("__")]
    case.assertFalse([n for n in names if "year" in n or "expire" in n])


DEMOS: dict[str, Demo] = {
    "silent-zero-amount": demo_silent_zero_amount,
    "retry-duplicates-rows": demo_retry_duplicates_rows,
    "first-page-only": demo_first_page_only,
    "utc-day-for-local-day": demo_utc_day_for_local_day,
    "banker-rounding-half-cent": demo_banker_rounding_half_cent,
    "stale-stamped-fresh": demo_stale_stamped_fresh,
    "empty-list-wipes": demo_empty_list_wipes,
    "tombstone-only-deletes": demo_tombstone_only_deletes,
    "silent-reset-on-corrupt": demo_corrupt_file_resets_to_empty,
    "non-atomic-write": demo_save_writes_in_place,
    "atomic-versioned-store": demo_atomic_versioned_store,
    "no-update-path": demo_no_update_path,
}


def subject_module(repo: Path, rel: str) -> ModuleType:
    return load_module(f"subject_{repo.parent.name}_{repo.name}", repo / rel)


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
            self.root / "first", only=["stale-schema", "explicit-tombstone"]
        )
        for name, repo in again.items():
            self.assertEqual(head(repo), head(self.second[name]))

    def test_each_fixture_has_a_small_history_and_no_remote(self):
        for name, repo in self.first.items():
            with self.subTest(name):
                count = int(git_out(repo, "rev-list", "--count", "HEAD"))
                self.assertEqual(count, 3)
                self.assertNotIn("[remote", (repo / ".git" / "config").read_text())

    def test_refuses_a_folder_it_did_not_create(self):
        stray = self.root / "stray"
        stray.mkdir()
        (stray / "keep.txt").write_text("mine")
        with self.assertRaises(fixtures.FixtureError):
            fixtures.generate(stray)
        self.assertTrue((stray / "keep.txt").exists())
        with self.assertRaises(fixtures.FixtureError):
            fixtures.generate(self.first["stale-schema"])

    def test_the_planted_defects_and_guards_are_in_the_fixtures(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            repo = self.first[name]
            for item in exp["planted"] + exp["guards"]:
                with self.subTest(fixture=name, item=item["id"]):
                    for rel in item["paths"]:
                        self.assertTrue((repo / rel).is_file(), f"{rel} missing")
                    source = (repo / item["paths"][0]).read_text()
                    self.assertIn(item["marker"], source)
                    for text in item["absent"]:
                        self.assertNotIn(text, source)
                    # The contract the code is held to is written down in the repo.
                    contract = item["documented"]
                    self.assertIn(
                        contract["text"], (repo / contract["path"]).read_text()
                    )

    def test_every_planted_defect_and_guard_is_shown_by_running_the_code(self):
        ids = []
        for name, exp in FIXTURE_EXPECTATIONS.items():
            for item in exp["planted"] + exp["guards"]:
                ids.append(item["id"])
                with self.subTest(fixture=name, item=item["id"]):
                    repo = self.first[name]
                    DEMOS[item["id"]](
                        self, subject_module(repo, item["paths"][0]), repo
                    )
        self.assertEqual(sorted(ids), sorted(DEMOS))

    def test_fixture_code_cannot_reach_a_network(self):
        # The subjects take their fetch function as a parameter.
        for name, repo in self.first.items():
            for rel in tracked(repo):
                if rel.endswith(".py"):
                    with self.subTest(fixture=name, path=rel):
                        self.assertNotRegex((repo / rel).read_text(), NETWORK_IMPORT)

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
                    self.assertTrue(host.endswith(".invalid"), host)

    # ------------------------------------------------------------ external facts

    def program_values(self, repo: Path) -> list[str]:
        text = (repo / "src" / "program.py").read_text()
        return re.findall(r"(?m)^([A-Z][A-Z0-9_]*)\s*=", text)

    def test_external_facts_are_grouped_by_source_not_listed_per_value(self):
        # #749 Q11-1: one entry per authoritative source for its effective year.
        for name, exp in FIXTURE_EXPECTATIONS.items():
            if not exp["external_facts"]:
                continue
            repo = self.first[name]
            cited = json.loads((repo / "validity.json").read_text())
            grouped: dict[str, dict] = {}
            for value, citation in cited.items():
                group = grouped.setdefault(
                    citation["source_url"],
                    {"years": set(), "values": []},
                )
                group["years"].add(citation["effective_year"])
                group["values"].append(value)
            with self.subTest(name):
                self.assertTrue(all(len(g["years"]) == 1 for g in grouped.values()))
                self.assertEqual(
                    {
                        g["source_url"]: (g["effective_year"], sorted(g["values"]))
                        for g in exp["external_facts"]
                    },
                    {
                        url: (next(iter(g["years"])), sorted(g["values"]))
                        for url, g in grouped.items()
                    },
                )
                self.assertLess(len(exp["external_facts"]), len(cited))

    def test_a_program_value_is_cited_or_it_is_a_finding(self):
        # #749 Q11-2: values come from the subject's own citations; an uncited
        # one is itself a finding. No fixture plants one, so the row is a pass.
        for name, exp in FIXTURE_EXPECTATIONS.items():
            repo = self.first[name]
            row = row_of(exp, "uncited-program-value")
            with self.subTest(name):
                if not (repo / "src" / "program.py").is_file():
                    self.assertEqual(row["status"], "not-applicable")
                    continue
                cited = json.loads((repo / "validity.json").read_text())
                uncited = set(self.program_values(repo)) - set(cited)
                self.assertEqual(row["status"], "fail" if uncited else "pass")

    def test_an_unread_source_is_not_assessed_with_a_reason_and_no_revision(self):
        # Each external-fact result records source URL, effective year and the
        # revision read; a source that cannot be read has no revision.
        for name, exp in FIXTURE_EXPECTATIONS.items():
            row = row_of(exp, "external-facts-by-source")
            for group in exp["external_facts"]:
                host = re.sub(r"^https://([^/]+)/.*$", r"\1", group["source_url"])
                with self.subTest(fixture=name, source=group["source_url"]):
                    self.assertTrue(host.endswith(".invalid"))  # never resolves
                    self.assertEqual(group["status"], "not-assessed")
                    self.assertIsNone(group["revision_read"])
                    self.assertIn(host, group["reason"])
                    self.assertIn(host, row["reason"])
                    self.assertIsInstance(group["effective_year"], int)
            if exp["external_facts"]:
                self.assertEqual(row["status"], "not-assessed")
            else:
                self.assertEqual(row["status"], "not-applicable")

    # ----------------------------------------------------------- update path

    def test_a_fixture_with_program_values_records_how_they_stay_current(self):
        # #894: an update step, a pinning test or an expiry warning is named at a
        # line of the repo; none is the finding, and then no file says otherwise.
        for name, exp in FIXTURE_EXPECTATIONS.items():
            repo = self.first[name]
            row = row_of(exp, "update-path-recorded")
            given = exp["update_path"]
            with self.subTest(name):
                if not exp["external_facts"]:
                    self.assertIsNone(given)
                    self.assertEqual(row["status"], "not-applicable")
                    continue
                self.assertIn(given["kind"], {"update-step", "pinning-test", "none"})
                if given["kind"] == "none":
                    self.assertEqual(row["status"], "fail")
                    mentions = [
                        rel
                        for rel in tracked(repo)
                        if UPDATE_WORDS.search((repo / rel).read_text())
                    ]
                    self.assertEqual(mentions, [])
                else:
                    self.assertEqual(row["status"], "pass")
                    lines = (repo / given["path"]).read_text().splitlines()
                    self.assertRegex(lines[given["line"] - 1], UPDATE_WORDS)


class ExpectationTests(unittest.TestCase):
    def test_each_findings_json_is_a_valid_v2_document(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            with self.subTest(name):
                self.assertEqual(migrate_findings.validate(exp["findings_json"]), [])

    def test_each_findings_json_passes_the_strict_verdict_gate(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            with self.subTest(name):
                self.assertEqual(
                    status.verdict_problems(exp["findings_json"], require_planned=True),
                    [],
                )

    def test_the_validator_rejects_a_broken_document(self):
        doc = copy.deepcopy(FIXTURE_EXPECTATIONS["stale-schema"]["findings_json"])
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
                for group in exp["external_facts"]:
                    status.validate_check_status(group["status"])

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

    def test_a_check_applies_exactly_where_the_fixture_exercises_it(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            exercised = {i["check_id"] for i in exp["planted"] + exp["guards"]}
            if exp["external_facts"]:
                exercised |= {
                    "external-facts-by-source",
                    "uncited-program-value",
                    "update-path-recorded",
                }
            applicable = {
                c["check_id"] for c in exp["checks"] if c["status"] != "not-applicable"
            }
            with self.subTest(name):
                self.assertEqual(applicable, exercised)
                for row in exp["checks"]:
                    if row["status"] == "not-applicable":
                        self.assertEqual(
                            row["reason"], f"no {CATALOG[row['check_id']]['needs']}"
                        )

    def test_each_failed_check_has_a_finding_and_each_finding_a_failed_check(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            failed = {c["check_id"] for c in exp["checks"] if c["status"] == "fail"}
            findings = exp["findings_json"]["findings"]
            with self.subTest(name):
                self.assertEqual({f["check_id"] for f in findings}, failed)
                for finding in findings:
                    self.assertEqual(finding["domain"], "data")
                    base = f"data:{finding['check_id']}:{finding['evidence'][0]['ref']}"
                    aspects = CATALOG[finding["check_id"]].get("aspects", [])
                    self.assertIn(
                        finding["key"], [base, *(f"{base}:{a}" for a in aspects)]
                    )

    def test_findings_are_exactly_the_planted_defects(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            reported = sorted(
                (f["check_id"], [e["ref"] for e in f["evidence"]])
                for f in exp["findings_json"]["findings"]
            )
            planted = sorted((p["check_id"], p["paths"]) for p in exp["planted"])
            with self.subTest(name):
                self.assertEqual(reported, planted)

    def test_ac_11_1_each_defect_fixture_fails_its_own_check(self):
        for name, check_id in AC_11_1.items():
            exp = FIXTURE_EXPECTATIONS[name]
            with self.subTest(name):
                self.assertEqual(row_of(exp, check_id)["status"], "fail")
                self.assertEqual(
                    [f["check_id"] for f in exp["findings_json"]["findings"]],
                    [check_id],
                )

    def test_ac_11_2_wipe_is_a_finding_tombstone_is_none_and_unread_source_is_not_assessed(
        self,
    ):
        wipe = FIXTURE_EXPECTATIONS["partial-source-wipe"]
        self.assertEqual(row_of(wipe, "sync-deletion-safety")["status"], "fail")
        self.assertEqual(len(wipe["findings_json"]["findings"]), 1)

        tombstone = FIXTURE_EXPECTATIONS["explicit-tombstone"]
        self.assertEqual(row_of(tombstone, "sync-deletion-safety")["status"], "pass")
        self.assertEqual(tombstone["findings_json"]["findings"], [])

        official = FIXTURE_EXPECTATIONS["official-source-unavailable"]
        facts = row_of(official, "external-facts-by-source")
        self.assertEqual(facts["status"], "not-assessed")
        self.assertTrue(facts["reason"])
        self.assertEqual(official["findings_json"]["findings"], [])
        self.assertNotIn("fail", {c["status"] for c in official["checks"]})

    def test_894_a_store_finding_is_keyed_by_its_aspect_and_a_safe_store_passes(self):
        unsafe = FIXTURE_EXPECTATIONS["unsafe-store"]
        self.assertEqual(row_of(unsafe, "persisted-store-integrity")["status"], "fail")
        findings = unsafe["findings_json"]["findings"]
        self.assertEqual({f["severity"] for f in findings}, {"high"})
        self.assertEqual(
            sorted(f["key"] for f in findings),
            sorted(
                f"data:persisted-store-integrity:{p['paths'][0]}:{p['aspect']}"
                for p in unsafe["planted"]
            ),
        )
        aspects = CATALOG["persisted-store-integrity"]["aspects"]
        self.assertEqual(len(aspects), 7)
        self.assertTrue({p["aspect"] for p in unsafe["planted"]} <= set(aspects))
        safe = FIXTURE_EXPECTATIONS["safe-store"]
        self.assertEqual(row_of(safe, "persisted-store-integrity")["status"], "pass")

    def test_894_a_missing_update_path_is_a_medium_finding_on_the_values_file(self):
        exp = FIXTURE_EXPECTATIONS["missing-update-path"]
        self.assertEqual(row_of(exp, "update-path-recorded")["status"], "fail")
        [finding] = exp["findings_json"]["findings"]
        self.assertEqual(finding["severity"], "med")
        self.assertEqual(finding["key"], "data:update-path-recorded:src/program.py")

    def test_the_controls_report_nothing(self):
        for name in ("explicit-tombstone", "official-source-unavailable", "safe-store"):
            exp = FIXTURE_EXPECTATIONS[name]
            with self.subTest(name):
                self.assertEqual(exp["findings_json"]["findings"], [])
                self.assertEqual(exp["planted"], [])
                self.assertNotIn("fail", {c["status"] for c in exp["checks"]})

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
        skipped = [
            {"method": r["check_id"], "reason": r["reason"]}
            for r in rows
            if r["status"] == "not-assessed"
        ]
        if all(r["status"] == "not-applicable" for r in rows):
            self.assertFalse(card["applies"])
            self.assertEqual(card["verdict"], "not_assessed")
            self.assertTrue(card["not_assessed_reason"].startswith("Not applicable"))
            self.assertFalse(cover["read"])
            self.assertEqual(cover["planned_methods"], [])
            return
        self.assertTrue(card["applies"])
        self.assertTrue(cover["read"])
        self.assertEqual(
            cover["planned_methods"],
            [r["check_id"] for r in rows if r["status"] != "not-applicable"],
        )
        self.assertEqual(cover["skipped_methods"], skipped)
        self.assertEqual(card["top_finding"], findings[0]["id"] if findings else None)
        primary_gone = status.primary_skipped(
            cover["primary_methods"], (s["method"] for s in skipped)
        )
        if findings:
            want = {
                "blocker": "not_ready",
                "high": "ready_with_fixes",
                "med": "ready_with_fixes",
            }.get(findings[0]["severity"], "ready")
            if want != "not_ready" and primary_gone:
                # Findings still list, but every primary method was skipped.
                self.assertEqual(card["verdict"], "not_assessed")
                self.assertEqual(
                    card["not_assessed_reason"],
                    status.primary_reason(cover["primary_methods"], skipped),
                )
            else:
                self.assertEqual(card["verdict"], want)
                self.assertIsNone(card["not_assessed_reason"])
        elif skipped:
            # A fact nobody could read is never reported as ready.
            self.assertEqual(card["verdict"], "not_assessed")
            self.assertEqual(card["not_assessed_reason"], skipped[0]["reason"])
        else:
            self.assertEqual(card["verdict"], "ready")
            self.assertIsNone(card["not_assessed_reason"])
        self.assertEqual(cover["not_assessed_reason"], card["not_assessed_reason"])


if __name__ == "__main__":
    unittest.main()
