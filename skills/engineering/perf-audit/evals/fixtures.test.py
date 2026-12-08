"""Self-tests for the perf-audit evals: the fixtures generate the same repos every
time, and every expected result follows from the lab runs planted in them. A
page-load delta above the A/A noise band is a finding, one inside it is
inconclusive with no finding, a measurement below the run floor or a missing
field source is Not assessed and never pass or fail, a run whose isolation probe
was unavailable measures nothing and its lab row is Not assessed with the
probe's reason, and each measurement carries its tool and build versions, cache
state, the isolation it ran under, run count and spread.
expectations.json is also checked as valid v2 findings plus check statuses that
agree with the fixtures and with each other.

Needs only the standard library and git. No browser, Lighthouse or claude call
is made.

Run: python3 -B skills/engineering/perf-audit/evals/fixtures.test.py
"""

from __future__ import annotations

import copy
import importlib.util
import json
import re
import statistics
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
fixtures = load_module("perf_audit_fixtures", HERE / "fixtures.py")
AUDIT = REPO_ROOT / "shared" / "audit"
migrate_findings = load_module("migrate_findings", AUDIT / "migrate_findings.py")
status = load_module("audit_status", AUDIT / "status.py")
SCRUB = REPO_ROOT / "shared" / "audit" / "scrub.py"

EXPECTATIONS = json.loads((HERE / "expectations.json").read_text())
CATALOG = EXPECTATIONS["checks"]
FIXTURE_EXPECTATIONS = EXPECTATIONS["fixtures"]
VITALS = EXPECTATIONS["web_vitals"]
REASONS = EXPECTATIONS["reasons"]
OUTCOME_STATUS = EXPECTATIONS["outcomes"]
FLOOR = EXPECTATIONS["floors"]["page-load"]["lab_runs"]
# The fixtures that measured something; the others have no lab runs to compare.
MEASURED = {n: e for n, e in FIXTURE_EXPECTATIONS.items() if e["comparison"]}

SEVERITY_RANK = {"blocker": 0, "high": 1, "med": 2, "low": 3}
SAMPLE_KEYS = {"lcp_ms", "tbt_ms", "cls"}
# Hosts a fixture or expectation may name; everything else is a real address.
ALLOWED_HOSTS = (".invalid", "github.com", "json-schema.org", "web.dev")
# What a measurement must say about how it was taken (Q10-1).
MEASUREMENT_FIELDS = (
    "tool",
    "tool_versions",
    "environment",
    "build",
    "cache",
    "run_count",
    "spread",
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


def scrub_check(*paths: Path) -> tuple[int, str]:
    """Run the shared scrub in check mode; return its exit code and all output."""
    proc = subprocess.run(
        [sys.executable, "-B", str(SCRUB), "--check", "--no-auto", *map(str, paths)],
        check=False,
        capture_output=True,
        text=True,
    )
    return proc.returncode, proc.stdout + proc.stderr


def line_of(repo: Path, rel: str, needle: str) -> int:
    """The 1-based line a planted item sits on, found in the generated file."""
    hits = [
        i
        for i, line in enumerate((repo / rel).read_text().splitlines(), 1)
        if needle in line
    ]
    assert len(hits) == 1, f"{needle!r} in {rel}: {len(hits)} lines"
    return hits[0]


# ---- the planted lab runs


def planted(repo: Path) -> dict[str, dict]:
    """Measurement id to the measurement the fixture commits; none when the run
    measured nothing."""
    path = repo / "perf" / "lab-results.json"
    if not path.exists():
        return {}
    return {m["id"]: m for m in json.loads(path.read_text())["measurements"]}


def lcp(measurement: dict) -> list[int]:
    return [r["lcp_ms"] for r in measurement["runs"]]


def median(values: list[int]) -> float:
    return statistics.median(values)


def iqr(values: list[int]) -> float:
    q = statistics.quantiles(values, n=4, method="inclusive")
    return q[2] - q[0]


def band_of(ms: dict[str, dict]) -> float:
    a, ap = lcp(ms["baseline-a"]), lcp(ms["baseline-a-prime"])
    return max(abs(median(a) - median(ap)), iqr(a), iqr(ap))


def delta_of(ms: dict[str, dict]) -> float:
    return median(lcp(ms["candidate-b"])) - median(lcp(ms["baseline-a"]))


def outcome_of(ms: dict[str, dict]) -> str:
    """The outcome the planted runs call for, by the rules in expectations.json."""
    if min(len(m["runs"]) for m in ms.values()) < FLOOR:
        return "below-floor"
    delta, band = delta_of(ms), band_of(ms)
    if delta > band:
        return "regression"
    assert abs(delta) <= band, "an improvement is not a planted case"
    return "inconclusive"


def check_row(exp: dict, check_id: str) -> dict:
    return next(c for c in exp["checks"] if c["check_id"] == check_id)


def is_gap(row: dict) -> bool:
    return row["status"] in ("not-assessed", "error", "blocked")


def field_rows(exp: dict) -> list[dict]:
    return [r for r in exp["checks"] if CATALOG[r["check_id"]]["method"] == "field"]


def lab_row(exp: dict) -> dict:
    (row,) = (r for r in exp["checks"] if CATALOG[r["check_id"]]["method"] == "lab-ab")
    return row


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
        names = list(fixtures.FIXTURES)[:2]
        again = fixtures.generate(self.root / "first", only=names)
        self.assertEqual(sorted(again), sorted(names))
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
            fixtures.generate(self.first["lcp-regression"])

    # ---- what each fixture plants

    def test_each_planted_defect_and_control_is_in_its_fixture(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            repo = self.first[name]
            for item in exp["planted"] + exp["controls"]:
                with self.subTest(fixture=name, item=item["id"]):
                    for signal in item["signals"]:
                        self.assertIn(
                            signal["contains"], (repo / signal["path"]).read_text()
                        )
                    for gone in item["absent"]:
                        self.assertNotIn(
                            gone["contains"], (repo / gone["path"]).read_text()
                        )

    def test_a_planted_defect_is_on_the_line_the_finding_names(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            repo = self.first[name]
            for item in exp["planted"]:
                with self.subTest(fixture=name, item=item["id"]):
                    ref = f"{item['path']}:{line_of(repo, item['path'], item['line_contains'])}"
                    (finding,) = (
                        f
                        for f in exp["findings_json"]["findings"]
                        if f["check_id"] == item["check_id"]
                    )
                    self.assertEqual(finding["evidence"][0]["ref"], ref)

    def test_each_measurement_says_how_it_was_taken_and_records_only_lab_metrics(self):
        for name, repo in self.first.items():
            for mid, m in planted(repo).items():
                with self.subTest(fixture=name, measurement=mid):
                    self.assertTrue(m["tool_versions"])
                    self.assertTrue(all(m["tool_versions"].values()))
                    self.assertIn(
                        m["environment"]["isolation"], ("sandbox-exec", "netns")
                    )
                    self.assertIn(m["cache"], ("cold", "warm"))
                    self.assertTrue(m["build"])
                    self.assertTrue(m["runs"])
                    for run in m["runs"]:
                        # TBT is a lab metric and is never INP.
                        self.assertEqual(set(run), SAMPLE_KEYS)

    def test_the_three_measurements_of_a_fixture_can_be_compared(self):
        for name, repo in self.first.items():
            if name not in MEASURED:
                continue
            ms = planted(repo)
            with self.subTest(name):
                self.assertEqual(
                    sorted(ms), ["baseline-a", "baseline-a-prime", "candidate-b"]
                )
                a, ap, b = ms["baseline-a"], ms["baseline-a-prime"], ms["candidate-b"]
                # A/A is the same build measured twice, the candidate a different one.
                self.assertEqual(a["build"], ap["build"])
                self.assertNotEqual(a["build"], b["build"])
                for other in (ap, b):
                    self.assertEqual(a["tool_versions"], other["tool_versions"])
                    self.assertEqual(a["environment"], other["environment"])
                    self.assertEqual(a["cache"], other["cache"])

    def test_the_recorded_builds_are_the_site_versions_they_name(self):
        for name, repo in self.first.items():
            if name not in MEASURED:
                continue
            ms = planted(repo)
            first = git_out(repo, "rev-list", "--max-parents=0", "HEAD")
            then = json.loads(git_out(repo, "show", f"{first}:package.json"))
            now = json.loads((repo / "package.json").read_text())
            with self.subTest(name):
                self.assertEqual(ms["baseline-a"]["build"], then["version"])
                self.assertEqual(ms["candidate-b"]["build"], now["version"])

    def test_no_fixture_carries_field_data(self):
        for name, repo in self.first.items():
            with self.subTest(name):
                self.assertEqual(
                    FIXTURE_EXPECTATIONS[name]["inputs"]["field_data"], "none"
                )
                for rel in tracked(repo):
                    self.assertNotRegex(rel.lower(), r"field|crux|rum")

    # ---- no leaks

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


class ExpectationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        made = fixtures.generate(Path(tmp.name) / "repos")
        cls.samples = {name: planted(repo) for name, repo in made.items()}

    def test_each_findings_json_passes_the_strict_verdict_gate(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            with self.subTest(name):
                self.assertEqual(
                    status.verdict_problems(exp["findings_json"], require_planned=True),
                    [],
                )

    def test_a_measured_regression_keeps_its_verdict_with_no_field_data(self):
        doc = FIXTURE_EXPECTATIONS["lcp-regression"]["findings_json"]
        self.assertEqual(doc["scorecard"]["areas"][0]["verdict"], "ready_with_fixes")
        self.assertEqual(doc["coverage"][0]["planned_methods"], ["lab-lcp-regression"])
        self.assertEqual(doc["coverage"][0]["skipped_methods"], [])

    def test_each_findings_json_is_a_valid_v2_document(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            with self.subTest(name):
                self.assertEqual(migrate_findings.validate(exp["findings_json"]), [])

    def test_the_validator_rejects_a_broken_document(self):
        name = next(
            n for n, e in FIXTURE_EXPECTATIONS.items() if e["findings_json"]["findings"]
        )
        doc = copy.deepcopy(FIXTURE_EXPECTATIONS[name]["findings_json"])
        doc["findings"][0]["severity"] = "critical"
        doc["findings"][0].pop("key")
        self.assertTrue(migrate_findings.validate(doc))

    def test_check_statuses_and_run_states_are_known(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            with self.subTest(name):
                status.validate_run_state(exp["run_state"])
                for row in exp["checks"]:
                    status.validate_check_status(row["status"])

    def test_each_fixture_decides_every_check_once_in_catalog_order(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            with self.subTest(name):
                self.assertEqual([c["check_id"] for c in exp["checks"]], list(CATALOG))

    def test_a_reason_is_given_exactly_when_a_check_did_not_pass_or_fail(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            for row in exp["checks"]:
                with self.subTest(fixture=name, check=row["check_id"]):
                    decided = row["status"] in ("pass", "fail")
                    self.assertEqual(row["reason"] is None, decided)

    def test_every_outcome_label_maps_to_one_status_and_a_known_reason(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            for row in exp["checks"]:
                with self.subTest(fixture=name, check=row["check_id"]):
                    self.assertEqual(row["status"], OUTCOME_STATUS[row["outcome"]])
                    if row["reason"] is not None:
                        self.assertEqual(row["reason"], REASONS[row["outcome"]])

    # ---- the expected numbers follow from the planted runs

    def test_each_expected_measurement_is_what_its_runs_say(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            planted_ms = self.samples[name]
            with self.subTest(name):
                self.assertEqual(
                    [m["id"] for m in exp["measurements"]], list(planted_ms)
                )
            for m in exp["measurements"]:
                runs = planted_ms[m["id"]]
                with self.subTest(fixture=name, measurement=m["id"]):
                    for field in MEASUREMENT_FIELDS:
                        self.assertTrue(m[field], field)
                    self.assertEqual(m["tool_versions"], runs["tool_versions"])
                    self.assertEqual(m["environment"], runs["environment"])
                    self.assertEqual(
                        m["environment"]["isolation"], exp["inputs"]["isolation"]
                    )
                    self.assertEqual(m["build"], runs["build"])
                    self.assertEqual(m["cache"], runs["cache"])
                    self.assertEqual(m["run_count"], len(runs["runs"]))
                    self.assertEqual(m["median"]["lcp_ms"], median(lcp(runs)))
                    self.assertEqual(m["spread"]["statistic"], "iqr")
                    self.assertEqual(m["spread"]["lcp_ms"], iqr(lcp(runs)))

    def test_the_comparison_follows_from_the_planted_runs(self):
        for name, exp in MEASURED.items():
            ms = self.samples[name]
            cmp = exp["comparison"]
            with self.subTest(name):
                self.assertEqual(cmp["noise_band_ms"], band_of(ms))
                self.assertEqual(cmp["outcome"], outcome_of(ms))
                if cmp["outcome"] == "below-floor":
                    self.assertIsNone(cmp["delta_ms"])
                else:
                    self.assertEqual(cmp["delta_ms"], delta_of(ms))
                self.assertEqual(lab_row(exp)["outcome"], cmp["outcome"])

    def test_the_acceptance_cases_are_each_planted(self):
        outcomes = {n: outcome_of(s) for n, s in self.samples.items() if s}
        self.assertEqual(
            sorted(set(outcomes.values())),
            ["below-floor", "inconclusive", "regression"],
        )

    # ---- a delta above the band

    def test_a_regression_clears_the_band_by_more_than_the_baselines_differ(self):
        seen = 0
        for name, exp in MEASURED.items():
            ms = self.samples[name]
            if outcome_of(ms) != "regression":
                continue
            seen += 1
            with self.subTest(name):
                # Beyond the A/A band however it is widened to the full run range.
                widest = max(
                    max(lcp(m)) - min(lcp(m))
                    for m in (ms["baseline-a"], ms["baseline-a-prime"])
                )
                self.assertGreater(delta_of(ms), widest)
                row = lab_row(exp)
                self.assertEqual(row["status"], "fail")
                self.assertEqual(len(exp["findings_json"]["findings"]), 1)
        self.assertTrue(seen)

    def test_a_finding_states_the_numbers_the_runs_give(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            ms = self.samples[name]
            for finding in exp["findings_json"]["findings"]:
                claim = finding["claim"]
                with self.subTest(name):
                    for value in (
                        median(lcp(ms["baseline-a"])),
                        median(lcp(ms["baseline-a-prime"])),
                        median(lcp(ms["candidate-b"])),
                        delta_of(ms),
                        band_of(ms),
                    ):
                        self.assertIn(f"{value:g} ms", claim)
                    self.assertIn(f"{len(ms['candidate-b']['runs'])} runs", claim)

    # ---- a delta inside the band

    def test_a_delta_inside_the_band_is_inconclusive_and_no_finding(self):
        seen = 0
        for name, exp in MEASURED.items():
            ms = self.samples[name]
            if outcome_of(ms) != "inconclusive":
                continue
            seen += 1
            with self.subTest(name):
                # The delta is real (it is not zero) and still inside the band.
                self.assertNotEqual(delta_of(ms), 0)
                self.assertLessEqual(abs(delta_of(ms)), band_of(ms))
                row = lab_row(exp)
                self.assertEqual(row["status"], "not-assessed")
                self.assertEqual(row["reason"], REASONS["inconclusive"])
                self.assertEqual(exp["findings_json"]["findings"], [])
                self.assertEqual(exp["planted"], [])
        self.assertTrue(seen)

    def test_inconclusive_is_a_label_and_not_a_status(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            for row in exp["checks"]:
                with self.subTest(fixture=name, check=row["check_id"]):
                    self.assertNotEqual(row["status"], "inconclusive")
                    self.assertIn(row["status"], status.CHECK_STATUSES)

    # ---- below the floor

    def test_a_measurement_below_the_floor_gets_no_verdict_from_the_smaller_sample(
        self,
    ):
        seen = 0
        for name, exp in FIXTURE_EXPECTATIONS.items():
            ms = self.samples[name]
            short = [m for m in ms.values() if len(m["runs"]) < FLOOR]
            if not short:
                continue
            seen += 1
            with self.subTest(name):
                # The trap: judged on the few runs there are, it would be a regression.
                self.assertGreater(delta_of(ms), band_of(ms))
                row = lab_row(exp)
                self.assertEqual(row["status"], "not-assessed")
                self.assertEqual(row["reason"], REASONS["below-floor"])
                self.assertEqual(exp["findings_json"]["findings"], [])
                self.assertEqual(exp["comparison"]["delta_ms"], None)
                self.assertEqual(exp["run_state"], "budget-exhausted")
                self.assertEqual(exp["inputs"]["budget"], "exhausted")
        self.assertTrue(seen)

    def test_a_decided_row_has_every_measurement_at_or_above_the_floor(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            ms = self.samples[name]
            with self.subTest(name):
                if lab_row(exp)["outcome"] in ("regression", "inconclusive"):
                    self.assertTrue(all(len(m["runs"]) >= FLOOR for m in ms.values()))
                    self.assertEqual(exp["inputs"]["budget"], "ok")

    def test_the_floor_itself_is_enough(self):
        exact = [
            n
            for n, ms in self.samples.items()
            if ms
            and min(len(m["runs"]) for m in ms.values()) == FLOOR
            and outcome_of(ms) != "below-floor"
        ]
        self.assertTrue(exact)

    # ---- field rows

    def test_without_field_data_the_field_rows_are_not_applicable_and_never_decided(
        self,
    ):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            rows = field_rows(exp)
            with self.subTest(name):
                self.assertTrue(rows)
                if exp["inputs"]["field_data"] == "none":
                    for row in rows:
                        self.assertEqual(row["status"], "not-applicable")
                        self.assertEqual(row["reason"], REASONS["no-field-data"])
                        self.assertEqual(row["evidence"], [])
                else:
                    self.assertTrue(all(r["status"] in ("pass", "fail") for r in rows))

    def test_a_lab_metric_never_fills_a_field_row(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            for row in field_rows(exp):
                with self.subTest(fixture=name, check=row["check_id"]):
                    self.assertNotIn("lighthouse-lab", row["evidence"])
        for name, ms in self.samples.items():
            for m in ms.values():
                with self.subTest(fixture=name, measurement=m["id"]):
                    self.assertFalse(any("inp" in key for r in m["runs"] for key in r))

    def test_each_field_check_has_a_threshold_and_the_lab_check_has_none(self):
        for check_id, check in CATALOG.items():
            with self.subTest(check_id):
                if check["method"] == "field":
                    threshold = VITALS["thresholds"][check["metric"]]
                    self.assertGreater(threshold["max"], 0)
                    self.assertTrue(threshold["unit"])
                else:
                    self.assertNotIn(check["metric"], VITALS["thresholds"])

    # ---- the web adapter only

    def test_no_check_or_input_is_for_a_streaming_adapter(self):
        blob = json.dumps(
            [CATALOG, [e["inputs"] for e in FIXTURE_EXPECTATIONS.values()]]
        ).lower()
        self.assertNotRegex(blob, r"stream|backpressure|range")
        for exp in FIXTURE_EXPECTATIONS.values():
            self.assertEqual(exp["inputs"]["lab_tool"], "available")

    # ---- run-time isolation

    def test_a_run_with_no_isolation_measures_nothing_and_says_why(self):
        unavailable = {
            n: e
            for n, e in FIXTURE_EXPECTATIONS.items()
            if e["inputs"]["isolation"] == "unavailable"
        }
        self.assertTrue(unavailable)
        for name, exp in unavailable.items():
            with self.subTest(name):
                self.assertEqual(exp["measurements"], [])
                self.assertEqual(self.samples[name], {})
                row = lab_row(exp)
                self.assertEqual(
                    (row["status"], row["outcome"], row["evidence"]),
                    ("not-assessed", "isolation-missing", []),
                )
                self.assertEqual(row["reason"], REASONS["isolation-missing"])
                self.assertTrue(
                    row["reason"].endswith(f": {exp['inputs']['isolation_reason']}")
                )
                self.assertEqual(exp["run_state"], "partial")
                self.assertEqual(exp["findings_json"]["findings"], [])

    def test_every_measured_set_of_a_fixture_ran_under_one_isolation(self):
        for name, exp in MEASURED.items():
            with self.subTest(name):
                self.assertEqual(
                    {m["environment"]["isolation"] for m in exp["measurements"]},
                    {exp["inputs"]["isolation"]},
                )

    # ---- findings

    def test_each_failed_check_has_a_finding_and_each_finding_a_failed_check(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            failed = {c["check_id"] for c in exp["checks"] if c["status"] == "fail"}
            findings = exp["findings_json"]["findings"]
            with self.subTest(name):
                self.assertEqual({f["check_id"] for f in findings}, failed)
                self.assertEqual(
                    sorted(p["check_id"] for p in exp["planted"]), sorted(failed)
                )
                for finding in findings:
                    self.assertEqual(finding["domain"], "perf")
                    self.assertEqual(
                        finding["key"],
                        f"perf:{finding['check_id']}:{finding['evidence'][0]['ref']}",
                    )

    # ---- run state, scorecard and coverage

    def test_the_run_state_follows_the_budget_and_the_gaps(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            with self.subTest(name):
                if exp["inputs"]["budget"] == "exhausted":
                    want = "budget-exhausted"
                elif any(is_gap(r) for r in exp["checks"]):
                    want = "partial"
                else:
                    want = "complete"
                self.assertEqual(exp["run_state"], want)

    def test_a_run_that_reports_measuring_measured_and_one_that_did_not_reports_none(
        self,
    ):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            (cover,) = exp["findings_json"]["coverage"]
            measured = cover["ran"] or cover["measured"] or cover["browsed"]
            with self.subTest(name):
                # Ran, measured and browsed go together: a lab run does all three.
                self.assertEqual(cover["ran"], cover["measured"])
                self.assertEqual(cover["measured"], cover["browsed"])
                self.assertEqual(
                    measured,
                    exp["inputs"]["lab_tool"] == "available"
                    and exp["inputs"]["isolation"] != "unavailable",
                )
                if not measured:
                    self.assertFalse(
                        [r for r in exp["checks"] if r["status"] in ("pass", "fail")]
                    )

    def test_a_budget_exhausted_run_measured_and_has_a_set_below_the_floor(self):
        exhausted = []
        for name, exp in FIXTURE_EXPECTATIONS.items():
            if exp["run_state"] != "budget-exhausted":
                continue
            exhausted.append(name)
            (cover,) = exp["findings_json"]["coverage"]
            with self.subTest(name):
                self.assertTrue(cover["ran"] and cover["measured"])
                self.assertTrue(
                    any(len(m["runs"]) < FLOOR for m in self.samples[name].values())
                )
                # The runs it did take are the below-floor set, not the whole plan.
                self.assertTrue(
                    any(len(m["runs"]) >= FLOOR for m in self.samples[name].values())
                )
        self.assertTrue(exhausted)

    def test_scorecard_and_coverage_follow_the_checks_and_findings(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            doc = exp["findings_json"]
            with self.subTest(name):
                (card,) = doc["scorecard"]["areas"]
                (cover,) = doc["coverage"]
                self.assertEqual((card["area"], cover["area"]), ("performance",) * 2)
                self.assertEqual(doc["scorecard"]["overall"], card["verdict"])
                self.assertEqual(doc["scorecard"]["blockers"], [])
                self.assert_area(exp, card, cover)

    def assert_area(self, exp: dict, card: dict, cover: dict) -> None:
        findings = sorted(
            exp["findings_json"]["findings"],
            key=lambda f: (SEVERITY_RANK[f["severity"]], f["id"]),
        )
        gaps = [c for c in exp["checks"] if is_gap(c)]
        self.assertTrue(card["applies"])
        if findings:
            want = {"blocker": "not_ready", "high": "ready_with_fixes"}
            self.assertEqual(
                card["verdict"], want.get(findings[0]["severity"], "ready_with_fixes")
            )
            self.assertIsNone(card["not_assessed_reason"])
        else:
            # A check nobody could decide is never rolled up into "ready".
            self.assertTrue(gaps)
            self.assertEqual(card["verdict"], "not_assessed")
            self.assertEqual(card["not_assessed_reason"], gaps[0]["reason"])
        self.assertEqual(card["top_finding"], findings[0]["id"] if findings else None)
        measured = exp["inputs"]["isolation"] != "unavailable"
        self.assertEqual(
            (cover["ran"], cover["measured"], cover["browsed"]), (measured,) * 3
        )
        self.assertEqual(
            cover["skipped_methods"],
            [{"method": r["check_id"], "reason": r["reason"]} for r in gaps],
        )
        self.assertEqual(
            cover["planned_methods"],
            [c["check_id"] for c in exp["checks"] if c["status"] != "not-applicable"],
        )


if __name__ == "__main__":
    unittest.main()
