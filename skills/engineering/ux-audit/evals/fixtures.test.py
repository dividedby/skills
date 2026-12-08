"""Self-tests for the ux-audit evals: the fixtures generate the same repos every
time and hold what expectations.json says they hold, and expectations.json is
valid v2 findings plus check statuses that agree with the fixtures and with each
other. Automation alone never passes a check, a Chromium result never stands in
for a real-device row, and a documented WCAG exception is no finding.

Needs only the standard library and git. No browser, axe, device or claude call
is made.

Run: python3 -B skills/engineering/ux-audit/evals/fixtures.test.py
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


def load_module(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    cast(SourceFileLoader, spec.loader).exec_module(module)
    return module


# By path, not `import fixtures`: repo-audit has a module of that name too.
fixtures = load_module("ux_audit_fixtures", HERE / "fixtures.py")
AUDIT = REPO_ROOT / "shared" / "audit"
migrate_findings = load_module("migrate_findings", AUDIT / "migrate_findings.py")
status = load_module("audit_status", AUDIT / "status.py")
SCRUB = REPO_ROOT / "shared" / "audit" / "scrub.py"

EXPECTATIONS = json.loads((HERE / "expectations.json").read_text())
CATALOG = EXPECTATIONS["checks"]
FIXTURE_EXPECTATIONS = EXPECTATIONS["fixtures"]
PLATFORMS = EXPECTATIONS["platforms"]
KINDS = EXPECTATIONS["evidence_kinds"]
REASONS = EXPECTATIONS["reasons"]

SEVERITY_RANK = {"blocker": 0, "high": 1, "med": 2, "low": 3}
WCAG_ID = re.compile(r"^\d\.\d\.\d+$")
# Hosts a fixture or expectation may name; everything else is a real address.
ALLOWED_HOSTS = (
    ".invalid",
    "github.com",
    "keepachangelog.com",
    "json-schema.org",
    "www.w3.org",
)

# The acceptance criteria, as the fixtures that carry each case.
FINDING_FIXTURES = ["hidden-focus", "keyboard-trap"]
EXCEPTION_FIXTURES = ["logotype-exception"]
NO_DEVICE_FIXTURES = ["hidden-focus", "no-safari"]
CONTRAST_MINIMUM = 4.5  # the ratio SC 1.4.3 sets for body text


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


def luminance(hex_colour: str) -> float:
    channels = [int(hex_colour[i : i + 2], 16) / 255 for i in (1, 3, 5)]
    lin = [
        c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels
    ]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def contrast(a: str, b: str) -> float:
    hi, lo = sorted((luminance(a), luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def css_var(css: str, name: str) -> str:
    match = re.search(rf"{re.escape(name)}:\s*(#[0-9a-fA-F]{{6}})\s*;", css)
    assert match, f"{name} missing"
    return match.group(1)


def check_row(exp: dict, check_id: str) -> dict:
    return next(c for c in exp["checks"] if c["check_id"] == check_id)


def is_gap(row: dict) -> bool:
    return row["status"] in ("not-assessed", "error", "blocked")


def automation_only(row: dict) -> bool:
    return bool(row["evidence"]) and set(row["evidence"]) <= set(KINDS["automated"])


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
            self.root / "first", only=["keyboard-trap", "no-safari"]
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
            fixtures.generate(self.first["keyboard-trap"])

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

    def test_the_exception_is_documented_and_needed(self):
        for name in EXCEPTION_FIXTURES:
            repo = self.first[name]
            (item,) = (
                c
                for c in FIXTURE_EXPECTATIONS[name]["controls"]
                if c.get("kind") == "documented-exception"
            )
            css = (repo / "styles.css").read_text()
            with self.subTest(name):
                doc = (repo / item["doc"]).read_text()
                for needle in item["doc_contains"]:
                    self.assertIn(needle, doc)
                # Without the exception the wordmark would fail; everything else passes.
                paper = css_var(css, "--paper")
                self.assertLess(
                    contrast(css_var(css, item["low_contrast_var"]), paper),
                    CONTRAST_MINIMUM,
                )
                for var in item["body_vars"]:
                    if var != "--paper":
                        self.assertGreaterEqual(
                            contrast(css_var(css, var), paper), CONTRAST_MINIMUM
                        )
                # The pale colour is used by the excepted element and nothing else.
                self.assertEqual(css.count(f"var({item['low_contrast_var']})"), 1, css)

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
        doc = copy.deepcopy(FIXTURE_EXPECTATIONS["keyboard-trap"]["findings_json"])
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

    def test_a_run_is_partial_exactly_when_a_check_is_not_decided(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            with self.subTest(name):
                self.assertEqual(
                    exp["run_state"],
                    "partial" if any(is_gap(r) for r in exp["checks"]) else "complete",
                )

    # ---- criteria and platforms

    def test_criteria_are_cited_by_number_and_match_the_web_table(self):
        web = PLATFORMS["web"]
        for check_id, check in CATALOG.items():
            with self.subTest(check_id):
                self.assertRegex(check["wcag"], WCAG_ID)
                # A real-device row repeats a manual-required web criterion.
                table = (
                    "manual-required"
                    if check["method"] == "real-device"
                    else check["method"]
                )
                self.assertIn(check["wcag"], web[table])
                self.assertNotIn(
                    check["wcag"],
                    web[
                        "automated" if table == "manual-required" else "manual-required"
                    ],
                )

    def test_a_native_surface_is_all_manual_and_a_userscript_needs_visible_ui(self):
        self.assertEqual(PLATFORMS["native"], {"all": "manual-required"})
        self.assertEqual(PLATFORMS["userscript"]["default"], "not-applicable")
        self.assertIn("visible UI", PLATFORMS["userscript"]["unless"])

    # ---- automation alone never passes

    def test_a_pass_always_has_a_manual_review_or_a_real_device_behind_it(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            for row in exp["checks"]:
                if row["status"] == "pass":
                    with self.subTest(fixture=name, check=row["check_id"]):
                        self.assertTrue(
                            set(row["evidence"]) & set(KINDS["pass_needs_one_of"]),
                            row,
                        )

    def test_a_criterion_seen_only_by_automation_is_never_a_pass(self):
        seen = []
        for name, exp in FIXTURE_EXPECTATIONS.items():
            for row in exp["checks"]:
                if automation_only(row):
                    seen.append((name, row["check_id"]))
                    with self.subTest(fixture=name, check=row["check_id"]):
                        self.assertEqual(row["status"], "not-assessed")
                        self.assertEqual(row["reason"], REASONS["manual-required"])
        # The case is exercised for automated and manual-required criteria alike.
        self.assertEqual(
            seen,
            [
                ("no-safari", c)
                for c in (
                    "contrast-minimum",
                    "no-keyboard-trap",
                    "focus-visible",
                    "reflow",
                )
            ],
        )

    def test_a_run_has_a_manual_reviewer_or_it_has_none(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            rows = exp["checks"]
            lacking = [r for r in rows if r["reason"] == REASONS["manual-required"]]
            reviewed = [r for r in rows if "manual-review" in r["evidence"]]
            with self.subTest(name):
                # One run cannot both lack a reviewer and cite a review.
                self.assertFalse(lacking and reviewed)
                if exp["inputs"].get("manual_review") == "unavailable":
                    self.assertFalse(reviewed)
                    self.assertEqual(
                        {r["check_id"] for r in lacking},
                        {c for c, v in CATALOG.items() if v["method"] != "real-device"},
                    )
                else:
                    self.assertFalse(lacking)

    def test_evidence_kinds_are_known(self):
        known = set(KINDS["automated"]) | set(KINDS["judged"])
        for name, exp in FIXTURE_EXPECTATIONS.items():
            for row in exp["checks"]:
                with self.subTest(fixture=name, check=row["check_id"]):
                    self.assertLessEqual(set(row["evidence"]), known)

    # ---- the real device

    def test_a_decided_real_device_row_rests_on_the_device_not_on_chromium(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            for row in exp["checks"]:
                if CATALOG[row["check_id"]]["method"] == "real-device":
                    with self.subTest(fixture=name, check=row["check_id"]):
                        if row["status"] in ("pass", "fail"):
                            self.assertIn("real-device", row["evidence"])
                        else:
                            self.assertEqual(row["evidence"], [])

    def test_without_a_real_device_its_rows_are_not_assessed_and_the_run_is_partial(
        self,
    ):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            rows = [
                r
                for r in exp["checks"]
                if CATALOG[r["check_id"]]["method"] == "real-device"
            ]
            with self.subTest(name):
                self.assertTrue(rows)
                if exp["inputs"]["real_device"] == "unavailable":
                    for row in rows:
                        self.assertEqual(row["status"], "not-assessed")
                        self.assertEqual(row["reason"], REASONS["real-device"])
                    self.assertEqual(exp["run_state"], "partial")
                    self.assertTrue(exp["later_steps"])
                else:
                    self.assertTrue(all(r["status"] in ("pass", "fail") for r in rows))
                    self.assertNotIn("later_steps", exp)

    def test_the_real_device_reason_is_the_decided_wording(self):
        self.assertEqual(REASONS["real-device"], "Needs real-device check")

    def test_the_simulator_is_not_a_later_step(self):
        for name in NO_DEVICE_FIXTURES:
            with self.subTest(name):
                steps = " ".join(FIXTURE_EXPECTATIONS[name]["later_steps"])
                self.assertNotIn("imulator", steps)
                self.assertIn("mobile-safari", steps)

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
                    wcag = CATALOG[finding["check_id"]]["wcag"]
                    self.assertEqual(finding["domain"], "ux")
                    self.assertEqual(
                        finding["key"],
                        f"ux:{finding['check_id']}:{finding['evidence'][0]['ref']}",
                    )
                    self.assertEqual(
                        finding["rule_source"],
                        {
                            "source": "https://www.w3.org/TR/WCAG22/",
                            "revision": f"WCAG 2.2 SC {wcag}",
                        },
                    )
                    self.assertIn(f"SC {wcag}", finding["claim"])

    def test_the_acceptance_cases_are_covered(self):
        with_findings = sorted(
            n for n, e in FIXTURE_EXPECTATIONS.items() if e["findings_json"]["findings"]
        )
        self.assertEqual(with_findings, FINDING_FIXTURES)
        trap = FIXTURE_EXPECTATIONS["keyboard-trap"]
        self.assertEqual(check_row(trap, "no-keyboard-trap")["status"], "fail")
        hidden = FIXTURE_EXPECTATIONS["hidden-focus"]
        self.assertEqual(check_row(hidden, "focus-visible")["status"], "fail")
        for name in EXCEPTION_FIXTURES:
            exp = FIXTURE_EXPECTATIONS[name]
            with self.subTest(name):
                self.assertEqual(exp["findings_json"]["findings"], [])
                self.assertEqual(exp["planted"], [])
                self.assertEqual(exp["run_state"], "complete")
                (item,) = (
                    c
                    for c in exp["controls"]
                    if c.get("kind") == "documented-exception"
                )
                row = check_row(exp, item["check_ids"][0])
                self.assertEqual(row["status"], "pass")
                self.assertIn(
                    item["exception"],
                    EXPECTATIONS["wcag"]["recognised_exceptions"][item["wcag"]],
                )
                self.assertEqual(CATALOG[row["check_id"]]["wcag"], item["wcag"])

    def test_a_clean_unattended_run_is_not_assessed_rather_than_ready(self):
        exp = FIXTURE_EXPECTATIONS["no-safari"]
        self.assertEqual(exp["findings_json"]["findings"], [])
        self.assertEqual(exp["run_state"], "partial")
        card = exp["findings_json"]["scorecard"]["areas"][0]
        self.assertEqual(card["verdict"], "not_assessed")
        self.assertEqual(card["not_assessed_reason"], REASONS["manual-required"])

    def test_no_output_claims_wcag_conformance(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            blob = json.dumps(exp["findings_json"]).lower()
            with self.subTest(name):
                self.assertNotRegex(blob, r"compliant|conform")

    # ---- scorecard and coverage

    def test_scorecard_and_coverage_follow_the_checks_and_findings(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            doc = exp["findings_json"]
            with self.subTest(name):
                (card,) = doc["scorecard"]["areas"]
                (cover,) = doc["coverage"]
                self.assertEqual((card["area"], cover["area"]), ("accessibility",) * 2)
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
        gaps = [c for c in exp["checks"] if is_gap(c)]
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
        # `ran`, `measured` and `browsed` hold when a probe or axe result is behind a row.
        probed = any(
            set(r["evidence"]) & set(KINDS["automated"]) for r in exp["checks"]
        )
        self.assertEqual(
            (cover["ran"], cover["measured"], cover["browsed"]), (probed,) * 3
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
