"""Self-tests for the repo-audit evals: fixture generation, the findings.json
schema and expectation checks, the cross-run diff, and the runner's pure parts.

Needs only the standard library and git. No claude call is made.

Run: python3 -B skills/engineering/repo-audit/evals/evals.test.py
"""

from __future__ import annotations

import contextlib
import copy
import importlib.util
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import findings_check as fc
import fixtures
import run_evals
import sample_planned

SKILL_DIR = HERE.parent
REPO_ROOT = HERE.parents[3]
SCHEMA = json.loads((HERE.parent / "page-findings.schema.json").read_text())
EXPECTATIONS = json.loads((HERE / "expectations.json").read_text())
SAMPLE = json.loads((HERE / "sample-findings.json").read_text())

# Assembled here so this file holds no literal a secret scanner would flag.
SECRET_RE = re.compile("g" + "hp_[0-9A-Za-z]{36}")
LARGE = "large-workspace"


def tracked(repo: Path) -> list[str]:
    out = run_evals._git_out(repo, "ls-files")
    return [line for line in out.splitlines() if line]


def head(repo: Path) -> tuple[str, ...]:
    out = run_evals._git_out(repo, "rev-parse", "HEAD", "HEAD^{tree}")
    return tuple(out.split())


class FixtureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        root = Path(cls.tmp.name)
        cls.first = fixtures.generate(root / "first")
        # The second build skips the Large fixture to keep the self-test fast;
        # its determinism is checked on the fast-import stream instead.
        cls.second = fixtures.generate(
            root / "second", only=[n for n in fixtures.FIXTURES if n != LARGE]
        )
        cls.root = root

    def test_generation_is_idempotent(self):
        for name in self.second:
            with self.subTest(name):
                self.assertEqual(head(self.first[name]), head(self.second[name]))
        build = fixtures._BUILDERS[LARGE]
        self.assertEqual(fixtures._stream(build()), fixtures._stream(build()))

    def test_regenerating_over_an_existing_folder_gives_the_same_commits(self):
        again = fixtures.generate(
            self.root / "first", only=["single-script", "docs-only"]
        )
        for name in again:
            self.assertEqual(head(again[name]), head(self.second[name]))

    def test_each_fixture_has_a_small_history_and_no_remote(self):
        for name, repo in self.first.items():
            with self.subTest(name):
                count = int(run_evals._git_out(repo, "rev-list", "--count", "HEAD"))
                self.assertTrue(3 <= count <= 5, count)
                self.assertNotIn("[remote", (repo / ".git" / "config").read_text())

    def test_refuses_a_non_empty_folder_it_did_not_create(self):
        stray = self.root / "stray"
        stray.mkdir()
        (stray / "keep.txt").write_text("mine")
        with self.assertRaises(fixtures.FixtureError):
            fixtures.generate(stray)
        self.assertTrue((stray / "keep.txt").exists())

    def test_refuses_a_git_repo_as_the_output_folder(self):
        with self.assertRaises(fixtures.FixtureError):
            fixtures.generate(self.first["single-script"])

    def test_planted_items_exist(self):
        for name, repo in self.first.items():
            for planted in EXPECTATIONS["fixtures"][name]["planted"]:
                with self.subTest(name=name, planted=planted["id"]):
                    self.assert_planted(repo, planted)

    def assert_planted(self, repo: Path, planted: dict) -> None:
        paths = planted["paths"]
        for rel in paths:
            self.assertTrue((repo / rel).is_file(), f"{rel} missing")
        if planted["id"] == "secret":
            self.assertRegex((repo / paths[0]).read_text(), SECRET_RE)
        elif planted["id"] == "stale-constant":
            self.assertIn("2019-12-31", (repo / paths[0]).read_text())
        elif planted["id"] == "duplicate-file":
            self.assertEqual(
                (repo / paths[0]).read_bytes(), (repo / paths[1]).read_bytes()
            )
        elif planted["id"] == "doc-command-missing":
            self.assert_command_documented_but_absent(repo, paths[0])
        elif planted["id"] == "stale-recorded-fixture":
            self.assertIn("recorded_at", (repo / paths[0]).read_text())
            for name in tracked(repo):
                self.assertNotIn("schema", (repo / name).read_text().lower(), name)
        elif planted["id"] == "viewport-overflow":
            css = (repo / "styles.css").read_text()
            self.assertRegex(css, r"\.hero\s*\{[^}]*width:\s*480px")
        elif planted["id"] == "low-contrast":
            self.assertIn("#b5b5b5", (repo / "styles.css").read_text())
        elif planted["id"] == "repeated-fact":
            html = (repo / paths[0]).read_text()
            self.assertGreaterEqual(html.count("$28.00"), 2)
            self.assertGreaterEqual(html.count("2 days"), 2)
        elif planted["id"] == "internal-label":
            shown = (repo / "js/order.js").read_text().split("textContent")[1]
            for key in ("pickup_window", "allergen_flag", "box_size"):
                self.assertIn(key, shown)
            self.assertIn('id="order-summary"', (repo / "index.html").read_text())
        elif planted["id"] == "action-list":
            html = (repo / paths[0]).read_text()
            section = html.split('class="before-you-order"')[1].split("</section>")[0]
            self.assertGreaterEqual(section.count("<li>"), 10)
            self.assertGreaterEqual(section.lower().count("call"), 3)
        elif planted["id"] == "measured-layout-test":
            text = (repo / paths[0]).read_text()
            self.assertIn("measureText", text)
            self.assertRegex(text, r"toBe\(\d+\.\d+\)")
            self.assertNotRegex(text, r"(?i)stub|mock|route\(")

    def assert_command_documented_but_absent(self, repo: Path, readme: str) -> None:
        text = (repo / readme).read_text()
        names = set(tracked(repo))
        if "make report" in text:
            self.assertNotIn("Makefile", names)
        elif "make synth" in text:
            self.assertNotRegex((repo / "Makefile").read_text(), r"(?m)^synth:")
        elif "pnpm run report" in text:
            for name in names:
                if name.endswith("package.json"):
                    self.assertNotIn('"report"', (repo / name).read_text(), name)
        elif "./bin/export" in text:
            self.assertFalse(any(n.startswith("bin/") for n in names))
        elif "npm run build" in text:
            self.assertNotIn("package.json", names)
        else:
            self.fail(f"{readme} documents none of the expected commands")

    def test_unchanged_check_detects_edits_and_additions(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "single-script"
            shutil.copytree(self.first["single-script"], repo)
            self.assertEqual(run_evals.snapshot_repo(repo)["status"], "")
            before = run_evals.snapshot_repo(repo)
            self.assertEqual(
                run_evals.compare_snapshots(before, run_evals.snapshot_repo(repo)), []
            )
            (repo / "README.md").write_text("changed\n")
            (repo / "new.txt").write_text("x\n")
            changes = run_evals.compare_snapshots(before, run_evals.snapshot_repo(repo))
            self.assertIn("README.md: modified", changes)
            self.assertIn("new.txt: added", changes)
            self.assertIn("git status changed", changes)

    def test_secret_literal_is_in_no_committed_file(self):
        for path in HERE.iterdir():
            if path.is_file():
                with self.subTest(path.name):
                    self.assertIsNone(SECRET_RE.search(path.read_text()))

    def test_no_git_repo_in_the_evals_folder(self):
        for _root, dirs, _files in os.walk(HERE):
            self.assertNotIn(".git", dirs)

    def test_planted_paths_exist_in_the_fixtures(self):
        self.assertEqual(sorted(EXPECTATIONS["fixtures"]), sorted(fixtures.FIXTURES))
        for name, exp in EXPECTATIONS["fixtures"].items():
            for planted in exp["planted"]:
                for rel in planted["paths"]:
                    self.assertTrue(
                        (self.first[name] / rel).is_file(), f"{name}: {rel}"
                    )

    def test_workspace_is_medium_with_three_packages(self):
        repo = self.first["workspace"]
        lines = sum(
            len((repo / rel).read_text().splitlines())
            for rel in tracked(repo)
            if rel.endswith(".js")
        )
        self.assertTrue(2000 < lines < 50000, lines)
        manifests = [
            n for n in tracked(repo) if re.fullmatch(r"packages/[^/]+/package\.json", n)
        ]
        self.assertEqual(len(manifests), 3)

    def test_large_workspace_is_large_and_its_planted_files_are_where_a_sample_looks(
        self,
    ):
        repo = self.first[LARGE]
        exp = EXPECTATIONS["fixtures"][LARGE]
        names = tracked(repo)
        lines = sum(
            len((repo / rel).read_text().splitlines())
            for rel in names
            if rel.endswith(".js")
        )
        self.assertGreater(lines, 100000)
        manifests = [
            n for n in names if re.fullmatch(r"packages/[^/]+/package\.json", n)
        ]
        self.assertGreaterEqual(len(manifests), exp["profile"]["packages_min"])
        # Nothing the tier rule's exclusions (types.md) would drop from the count.
        excluded = (
            r"(^|/)(vendor|dist|node_modules|fixtures?|__snapshots__)/|\.min\.|\.lock$"
        )
        self.assertEqual([n for n in names if re.search(excluded, n)], [])
        planted = {p["id"]: p["paths"] for p in exp["planted"]}
        self.assertRegex(
            planted["stale-constant"][0], r"^packages/[^/]+/src/index\.js$"
        )
        largest = sorted(names, key=lambda n: (repo / n).stat().st_size, reverse=True)
        self.assertEqual(sorted(largest[:2]), sorted(planted["duplicate-file"]))

    def test_unknown_type_matches_no_type_detection(self):
        # types.md Detect lines: userscript, library manifest, CLI, native app, server,
        # infra, local web app, hosted site, docs/config/data.
        names = tracked(self.first["unknown-type"])
        forbidden = [
            r"\.user\.js$",
            r"(^|/)(package\.json|pyproject\.toml|Cargo\.toml|go\.mod|go\.work|Package\.swift|pnpm-workspace\.yaml)$",
            r"(^|/)(Dockerfile|compose\.ya?ml)$",
            r"\.(tf|tofu|xcodeproj|html|service)$",
            r"^(bin|cmd|ops|apps|packages)/",
            r"^\.github/workflows/",
        ]
        for pattern in forbidden:
            self.assertEqual([n for n in names if re.search(pattern, n)], [], pattern)
        self.assertTrue(any(n.endswith(".v") for n in names), "needs tracked source")


class SchemaTests(unittest.TestCase):
    def mutated(self, change) -> list[str]:
        doc = copy.deepcopy(SAMPLE)
        change(doc)
        return fc.validate(doc, SCHEMA)

    def test_sample_is_valid(self):
        self.assertEqual(fc.validate(SAMPLE, SCHEMA), [])

    def test_go_public_null_and_object_are_accepted(self):
        def object_form(d):
            d["go_public"] = {
                "verdict": "ready_after_cleanup",
                "minutes_saved_per_month": None,
                "basis": None,
                "basis_reason": "Needs X: billing scope",
                "items": [
                    {"row": "secrets", "result": "found", "needs_history_rewrite": True}
                ],
            }

        self.assertEqual(self.mutated(object_form), [])
        self.assertIsNone(SAMPLE["go_public"])

    def test_invalid_documents_are_rejected(self):
        cases = {
            "missing key": lambda d: d["findings"][0].pop("key"),
            "bad severity": lambda d: d["findings"][0].update(severity="critical"),
            "bad area id": lambda d: d["findings"][0].update(area="docs"),
            "malformed key": lambda d: d["findings"][0].update(key="no-colons"),
            "bad overall": lambda d: d["scorecard"].update(overall="fine"),
            "wrong type": lambda d: d["scorecard"]["areas"][0].update(applies="yes"),
            "extra top-level key": lambda d: d.update(extra=1),
            "bad effort": lambda d: d["findings"][0].update(effort="XL"),
            "missing section": lambda d: d.pop("coverage"),
            "bad diff": lambda d: d.update(diff={"previous_url": "u"}),
        }
        for label, change in cases.items():
            with self.subTest(label):
                self.assertTrue(self.mutated(change), label)

    def test_diff_field_is_optional_and_nullable(self):
        self.assertEqual(self.mutated(lambda d: d.update(diff=None)), [])
        full = {
            "previous_url": "u",
            "new": [],
            "fixed": [],
            "still_open": [],
            "not_rechecked": [],
            "not_reraised": [],
        }
        self.assertEqual(self.mutated(lambda d: d.update(diff=full)), [])

    def test_schema_enums_match_rubric_area_table(self):
        rubric = (SKILL_DIR / "rubric.md").read_text()
        rows = re.findall(
            r"^\| [^|]+ \| `([a-z-]+)` +\| `([a-z]+)` +\|", rubric, re.MULTILINE
        )
        self.assertEqual(len(rows), 16)
        self.assertEqual([a for a, _ in rows], fc.AREAS)
        self.assertEqual(dict(rows), fc.AREA_OWNER)
        self.assertEqual(SCHEMA["$defs"]["area"]["enum"], fc.AREAS)


class ExpectationTests(unittest.TestCase):
    EXP = EXPECTATIONS["fixtures"]["single-script"]

    def failed(self, doc: dict, depth: str = "quick") -> list[str]:
        return [r.name for r in fc.check_expectations(doc, self.EXP, depth) if not r.ok]

    def edit(self, change) -> dict:
        doc = copy.deepcopy(SAMPLE)
        change(doc)
        return doc

    def finding(self, doc: dict, fid: str) -> dict:
        return next(f for f in doc["findings"] if f["id"] == fid)

    def card(self, doc: dict, area: str) -> dict:
        return next(a for a in doc["scorecard"]["areas"] if a["area"] == area)

    def test_sample_passes_at_quick(self):
        self.assertEqual(self.failed(SAMPLE), [])

    def test_wrong_path_area_or_check_fails_that_planted_finding(self):
        for label, key in {
            "path": "security:secret-scan:other.ini",
            "area": "privacy:secret-scan:config.ini",
            "check": "security:naming:config.ini",
        }.items():
            doc = self.edit(
                lambda d, k=key: self.finding(d, "security-1").update(key=k)
            )
            with self.subTest(label):
                self.assertEqual(self.failed(doc), ["planted: secret"])

    def test_failure_names_the_nearest_finding(self):
        doc = self.edit(
            lambda d: self.finding(d, "security-1").update(
                key="security:naming:config.ini"
            )
        )
        detail = next(
            r.detail
            for r in fc.check_expectations(doc, self.EXP, "quick")
            if r.name == "planted: secret"
        )
        self.assertIn("security:naming:config.ini", detail)

    def test_key_paths_are_matched_without_a_leading_dot_slash(self):
        doc = self.edit(
            lambda d: self.finding(d, "security-1").update(
                key="security:secret-scan:./config.ini"
            )
        )
        self.assertEqual(self.failed(doc), [])

    def test_profile_and_area_expectations(self):
        doc = self.edit(
            lambda d: d["profile"].remove(
                next(r for r in d["profile"] if r["fact"] == "tier")
            )
        )
        self.assertEqual(self.failed(doc), ["tier"])
        doc = self.edit(
            lambda d: next(r for r in d["profile"] if r["fact"] == "type").update(
                value="CLI (fallback profile)"
            )
        )
        self.assertEqual(self.failed(doc), ["type"])
        doc = self.edit(lambda d: self.card(d, "code-quality").update(applies=False))
        self.assertIn("applicable areas", self.failed(doc))

    def test_silent_gaps_fail(self):
        cases = {
            "missing scorecard area": lambda d: d["scorecard"]["areas"].pop(),
            "missing coverage row": lambda d: d["coverage"].pop(),
            "not assessed with no reason": lambda d: self.card(d, "tech-stack").update(
                not_assessed_reason=None
            ),
            "n/a area with a verdict": lambda d: self.card(d, "tech-stack").update(
                verdict="ready"
            ),
        }
        for label, change in cases.items():
            with self.subTest(label):
                self.assertIn("no silent gap", self.failed(self.edit(change)))

    def test_quick_requires_a_depth_reason_for_unlaunched_lenses(self):
        doc = self.edit(
            lambda d: self.card(d, "repo-hygiene").update(
                not_assessed_reason="Needs X: a remote"
            )
        )
        self.assertIn("quick depth gaps", self.failed(doc))
        doc = self.edit(
            lambda d: self.card(d, "repo-hygiene").update(
                verdict="ready", not_assessed_reason=None
            )
        )
        self.assertIn("quick depth gaps", self.failed(doc))

    def test_standard_depth_expects_the_product_finding(self):
        failed = self.failed(SAMPLE, "standard")
        self.assertEqual(failed, ["planted: doc-command-missing"])
        doc = self.edit(
            lambda d: d["findings"].append(
                {
                    **self.finding(d, "code-quality-1"),
                    "id": "feature-completeness-1",
                    "key": "feature-completeness:doc-command-missing:README.md",
                    "area": "feature-completeness",
                }
            )
        )
        self.assertEqual(self.failed(doc, "standard"), [])

    def test_malformed_document_fails_without_raising(self):
        self.assertEqual(self.failed({}, "quick")[:1], ["type"])
        self.assertFalse(fc.check_expectations([], self.EXP, "quick")[0].ok)


# The sample's findings, re-keyed to the large fixture's planted paths.
LARGE_KEYS = {
    "security-1": "security:secret-scan:packages/api/src/config.js",
    "external-facts-1": "external-facts:stale-constant:packages/billing/src/index.js",
    "code-quality-1": "code-quality:duplicate-file:packages/cli/src/format.js",
    # Not planted in the large fixture; re-keyed so the sample stays one document.
    "tests-1": "tests:stale-recorded-fixture:packages/api/test/recorded.json",
}


class LargeExpectationTests(unittest.TestCase):
    """The Large-tier expectations, checked against a synthetic sampled run."""

    EXP = EXPECTATIONS["fixtures"][LARGE]

    @classmethod
    def large_sample(cls) -> dict:
        doc = copy.deepcopy(SAMPLE)
        fact = {r["fact"]: r for r in doc["profile"]}
        fact["type"].update(
            value="Monorepo (pnpm workspace)", source="pnpm-workspace.yaml"
        )
        fact["tier"].update(value="Large", source="git ls-files | wc -l: 113k lines")
        doc["lens_coverage"] = [
            {
                "lens": lens,
                "read": "read 60 of 618 files",
                "chosen_by": "Large tier: entry points, 20 largest, top 20 by churn, 20 random",
            }
            for lens in ("code", "architecture")
        ]
        for finding in doc["findings"]:
            finding["key"] = LARGE_KEYS[finding["id"]]
        for card in doc["scorecard"]["areas"]:
            want = cls.EXP["areas"][card["area"]]
            if want is not None:
                card["applies"] = want
        tech = next(a for a in doc["scorecard"]["areas"] if a["area"] == "tech-stack")
        tech.update(verdict="ready", not_assessed_reason=None)
        doc["scorecard"]["packages"] = [
            {
                "package": f"@ledger/{pkg}",
                "type": "library",
                "verdict": "ready",
                "not_assessed_reason": None,
                "top_finding": None,
            }
            for pkg in ("core", "utils", "cli", "api", "billing", "store")
        ]
        return doc

    def failed(self, doc: dict) -> list[str]:
        return [
            r.name for r in fc.check_expectations(doc, self.EXP, "quick") if not r.ok
        ]

    def test_the_synthetic_sample_is_valid_and_passes_at_quick(self):
        doc = self.large_sample()
        self.assertEqual(fc.validate(doc, SCHEMA), [])
        self.assertEqual(self.failed(doc), [])

    def test_a_lens_that_does_not_state_its_sample_fails_lens_coverage(self):
        unsampled = {"read": "read everything", "chosen_by": "every file"}
        cases = {
            "one lens reads everything": lambda d: d["lens_coverage"][1].update(
                unsampled
            ),
            "no lens_coverage rows": lambda d: d.update(lens_coverage=[]),
            "no lens_coverage field": lambda d: d.pop("lens_coverage"),
        }
        for label, change in cases.items():
            doc = self.large_sample()
            change(doc)
            with self.subTest(label):
                self.assertEqual(self.failed(doc), ["lens coverage"])

    def test_each_sampling_rule_the_brief_allows_passes_and_the_run_that_missed_it_fails(
        self,
    ):
        for chosen_by, ok in [
            ("entry points", True),
            ("the largest files", True),
            ("churn hotspots", True),
            ("random, seed 7", True),
            ("full read: all of its scope", True),
            ("every doc and manifest; module files only via billing index.js", False),
        ]:
            doc = self.large_sample()
            doc["lens_coverage"][1].update(read="read 12 files", chosen_by=chosen_by)
            with self.subTest(chosen_by):
                self.assertEqual(self.failed(doc), [] if ok else ["lens coverage"])

    def test_the_failure_names_the_lens_that_did_not_sample(self):
        doc = self.large_sample()
        doc["lens_coverage"][1].update(read="read everything", chosen_by="every file")
        detail = next(
            r.detail
            for r in fc.check_expectations(doc, self.EXP, "quick")
            if r.name == "lens coverage"
        )
        self.assertIn("architecture", detail)
        self.assertNotIn("code,", detail)

    def test_a_medium_tier_or_too_few_packages_fails(self):
        doc = self.large_sample()
        next(r for r in doc["profile"] if r["fact"] == "tier")["value"] = "Medium"
        self.assertEqual(self.failed(doc), ["tier"])
        doc = self.large_sample()
        doc["scorecard"]["packages"].pop()
        self.assertEqual(self.failed(doc), ["packages"])

    def test_small_fixtures_do_not_expect_lens_coverage_to_sample(self):
        results = fc.check_expectations(
            SAMPLE, EXPECTATIONS["fixtures"]["single-script"], "quick"
        )
        self.assertNotIn("lens coverage", [r.name for r in results])


class DiffTests(unittest.TestCase):
    @staticmethod
    def run_doc(keys: list[str], not_assessed: tuple[str, ...] = ()) -> dict:
        areas = [
            {
                "area": a,
                "applies": True,
                "verdict": "not_assessed" if a in not_assessed else "ready",
                "not_assessed_reason": "Depth: quick run"
                if a in not_assessed
                else None,
                "top_finding": None,
            }
            for a in fc.AREAS
        ]
        findings = [{"key": k} for k in keys]
        return {"findings": findings, "scorecard": {"areas": areas}}

    def test_new_fixed_and_still_open(self):
        prev = self.run_doc(
            ["security:secret-scan:a", "tests:no-test:b", "privacy:log:c"]
        )
        cur = self.run_doc(["security:secret-scan:a", "usability:dead-end:d"])
        self.assertEqual(
            fc.diff_runs(prev, cur, changed=["b", "d/x.py"]),
            {
                "new": ["usability:dead-end:d"],
                "fixed": ["tests:no-test:b"],
                "still_open": ["security:secret-scan:a"],
                "not_rechecked": [],
                "not_reraised": ["privacy:log:c"],
            },
        )

    def test_a_vanished_key_is_fixed_only_with_a_change_under_its_path(self):
        file_key, dir_key = "tests:no-test:src/a.py", "tests:no-test:lib"
        prev = self.run_doc([file_key, dir_key])
        cases = {
            "unchanged commit": ([], [], [file_key, dir_key]),
            "change under the file": (["src/a.py"], [file_key], [dir_key]),
            "change elsewhere": (["docs/x.md"], [], [file_key, dir_key]),
            "file under a directory path": (["lib/m.py"], [dir_key], [file_key]),
            "sibling sharing a prefix": (["library/m.py"], [], [file_key, dir_key]),
            "commits not comparable": (None, [], [file_key, dir_key]),
        }
        for label, (changed, fixed, not_reraised) in cases.items():
            with self.subTest(label):
                out = fc.diff_runs(prev, self.run_doc([]), changed=changed)
                self.assertEqual(out["fixed"], fixed)
                self.assertEqual(out["not_reraised"], not_reraised)

    def test_a_repo_wide_key_is_covered_by_any_change(self):
        prev = self.run_doc(["repo-hygiene:no-license:."])
        cur = self.run_doc([])
        self.assertEqual(
            fc.diff_runs(prev, cur, changed=["anything.py"])["fixed"],
            ["repo-hygiene:no-license:."],
        )
        self.assertEqual(fc.diff_runs(prev, cur, changed=[])["fixed"], [])

    def test_a_key_a_lens_did_not_recheck_is_not_fixed(self):
        prev = self.run_doc(["tests:no-test:b", "tests:no-test:c"])
        out = fc.diff_runs(
            prev,
            self.run_doc([]),
            not_rechecked=["tests:no-test:b"],
            changed=["b", "c"],
        )
        self.assertEqual(out["not_rechecked"], ["tests:no-test:b"])
        self.assertEqual(out["fixed"], ["tests:no-test:c"])

    def test_a_not_rechecked_key_that_came_back_stays_open(self):
        prev = self.run_doc(["tests:no-test:b"])
        cur = self.run_doc(["tests:no-test:b"])
        out = fc.diff_runs(prev, cur, not_rechecked=["tests:no-test:b"], changed=[])
        self.assertEqual(out["still_open"], ["tests:no-test:b"])
        self.assertEqual(out["not_rechecked"], [])

    def test_a_finding_in_an_area_not_assessed_now_is_not_rechecked_not_fixed(self):
        prev = self.run_doc(
            ["feature-completeness:doc-command-missing:README.md", "tests:no-test:b"]
        )
        cur = self.run_doc([], not_assessed=("feature-completeness",))
        out = fc.diff_runs(prev, cur, changed=["README.md", "b"])
        self.assertEqual(
            out["not_rechecked"], ["feature-completeness:doc-command-missing:README.md"]
        )
        self.assertEqual(out["fixed"], ["tests:no-test:b"])

    def test_the_previous_findings_area_field_beats_the_key_prefix(self):
        prev = self.run_doc(["code-quality:null-body:a.py"])
        prev["findings"][0]["area"] = "feature-completeness"
        cur = self.run_doc([], not_assessed=("feature-completeness",))
        out = fc.diff_runs(prev, cur, changed=["a.py"])
        self.assertEqual(out["not_rechecked"], ["code-quality:null-body:a.py"])

    def test_a_key_in_an_unknown_area_is_not_rechecked(self):
        out = fc.diff_runs(self.run_doc(["bogus:x:y"]), self.run_doc([]), changed=["y"])
        self.assertEqual(out["not_rechecked"], ["bogus:x:y"])

    def test_duplicate_keys_count_once(self):
        out = fc.diff_runs(self.run_doc([]), self.run_doc(["tests:a:b", "tests:a:b"]))
        self.assertEqual(out["new"], ["tests:a:b"])

    def test_an_older_schema_baseline_is_usable_for_the_diff(self):
        old = {
            "findings": [
                {"key": "security:secret-scan:a", "area": "security", "lens": "legacy"}
            ],
            "scorecard": {"overall": "retired-verdict"},
        }
        self.assertEqual(fc.diff_input_errors(old), [])

    def test_a_baseline_the_diff_cannot_read_is_reported(self):
        cases = {
            "not an object": [],
            "no findings": {},
            "findings not a list": {"findings": {}},
            "finding not an object": {"findings": ["x"]},
            "finding without a key": {"findings": [{"area": "tests"}]},
            "key not a string": {"findings": [{"key": 3}]},
            "malformed key": {"findings": [{"key": "no-colons"}]},
            "area not a string": {"findings": [{"key": "a:b:c", "area": 1}]},
        }
        for label, doc in cases.items():
            with self.subTest(label):
                self.assertTrue(fc.diff_input_errors(doc), label)

    @staticmethod
    def v1_finding(key: str, area: str) -> dict:
        f = copy.deepcopy(SAMPLE["findings"][0])
        f.update(key=key, area=area)
        return f

    def sample_diff_case(self) -> tuple[dict, dict[str, list[str]]]:
        """A v2 current run for the v1 sample as the previous one, and the expected diff."""
        migrator = fc._load_migrator()
        assert migrator is not None
        sample_keys = [f["key"] for f in SAMPLE["findings"]]
        self.assertEqual(len(sample_keys), 4)
        secret, fact, dup, test = sample_keys
        # cur: secret still open, a new finding, the duplicate-file fix landed,
        # external-facts not assessed now, the recorded-fixture finding gone with
        # no change under its path.
        cur_v1 = copy.deepcopy(SAMPLE)
        cur_v1["findings"] = [
            SAMPLE["findings"][0],
            self.v1_finding("usability:dead-end:ui/form.py", "usability"),
        ]
        cur = migrator.migrate(cur_v1)
        for f in cur["findings"]:
            f["domain"] = "hygiene"
        row = next(
            r for r in cur["scorecard"]["areas"] if r["area"] == "external-facts"
        )
        row.update(verdict="not_assessed", not_assessed_reason="Depth: quick run")
        self.assertEqual(cur["schema_version"], 2)
        self.assertNotIn("schema_version", SAMPLE)
        return cur, {
            "new": ["usability:dead-end:ui/form.py"],
            "fixed": [dup],
            "still_open": [secret],
            "not_rechecked": [fact],
            "not_reraised": [test],
        }

    def test_a_v1_previous_run_diffs_against_a_v2_run_through_the_migration(self):
        cur, expected = self.sample_diff_case()
        self.assertEqual(fc.diff_input_errors(SAMPLE), [])
        self.assertEqual(
            fc.diff_runs(SAMPLE, cur, changed=["tool.orig.py", "ui/form.py"]), expected
        )

    def test_a_v1_previous_run_still_diffs_when_no_migrator_loads(self):
        cur, expected = self.sample_diff_case()
        with tempfile.TemporaryDirectory() as tmp:
            broken = Path(tmp) / "migrate_findings.py"
            broken.write_text("def migrate(:\n")
            for label, candidates in [("not found", []), ("does not load", [broken])]:
                patch = mock.patch.object(
                    fc.core, "_migrator_candidates", return_value=candidates
                )
                with self.subTest(label), patch:
                    self.assertEqual(fc.diff_input_errors(SAMPLE), [])
                    self.assertEqual(
                        fc.diff_runs(
                            SAMPLE, cur, changed=["tool.orig.py", "ui/form.py"]
                        ),
                        expected,
                    )

    def test_a_key_keeps_the_area_it_was_filed_under_in_a_v1_previous_run(self):
        key = "code-quality:null-body:a.py"
        cur = self.run_doc([], not_assessed=("feature-completeness",))
        migrated_v2 = fc._migrated(
            {"findings": [self.v1_finding(key, "feature-completeness")]}
        )
        assert migrated_v2 is not None
        native_v2 = {**migrated_v2, "findings": [{"key": key, "domain": "hygiene"}]}
        for label, prev, expected in [
            (
                "v1",
                {"findings": [self.v1_finding(key, "feature-completeness")]},
                "not_rechecked",
            ),
            (
                "v1 the migrator cannot convert",
                {"findings": [{"key": key, "area": "feature-completeness"}]},
                "not_rechecked",
            ),
            ("native v2: the key prefix", native_v2, "fixed"),
        ]:
            with self.subTest(label):
                self.assertEqual(fc.diff_input_errors(prev), [])
                out = fc.diff_runs(prev, cur, changed=["a.py"])
                self.assertEqual(out[expected], [key])

    def test_a_schema_version_the_diff_does_not_know_is_refused(self):
        findings = [{"key": "tests:a:b"}]
        for version in (1, 3, "2", 2.5, True, None):
            with self.subTest(version=version):
                doc = {"schema_version": version, "findings": findings}
                self.assertEqual(len(fc.diff_input_errors(doc)), 1)
        self.assertEqual(
            fc.diff_input_errors({"schema_version": 2, "findings": findings}), []
        )

    def test_parse_key_splits_on_the_first_two_colons(self):
        self.assertEqual(
            fc.parse_key("security:secret-scan:./a:b/c"),
            ("security", "secret-scan", "a:b/c"),
        )
        self.assertIsNone(fc.parse_key("security:only"))


TWINS = list(fixtures.CLEAN_TWINS)


def old_ref_available() -> bool:
    out = run_evals._git_out(
        REPO_ROOT, "rev-parse", "--verify", "-q", f"{run_evals.OLD_REF}^{{commit}}"
    )
    return bool(out.strip())


class CleanTwinTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        root = Path(cls.tmp.name)
        cls.first = fixtures.generate(root / "first", TWINS)
        cls.second = fixtures.generate(root / "second", TWINS)

    def test_twins_are_deterministic_and_built_only_when_named(self):
        for name in TWINS:
            with self.subTest(name):
                self.assertEqual(head(self.first[name]), head(self.second[name]))
                self.assertNotIn(name, fixtures.FIXTURES)
        self.assertEqual(
            set(fixtures.CLEAN_TWINS.values()), {"workspace", "static-site"}
        )

    def test_twins_have_no_answer_key_entry(self):
        for name in TWINS:
            self.assertNotIn(name, EXPECTATIONS["fixtures"])

    def test_every_planted_defect_of_the_original_is_fixed(self):
        for twin, original in fixtures.CLEAN_TWINS.items():
            repo = self.first[twin]
            names = tracked(repo)
            texts = {n: (repo / n).read_text() for n in names}
            for planted in EXPECTATIONS["fixtures"][original]["planted"]:
                with self.subTest(twin=twin, planted=planted["id"]):
                    self.assert_fixed(repo, names, texts, planted)

    def assert_fixed(self, repo, names, texts, planted) -> None:
        paths = planted["paths"]
        everything = "\n".join(texts.values())
        pid = planted["id"]
        if pid == "secret":
            self.assertIsNone(SECRET_RE.search(everything))
        elif pid == "stale-constant":
            self.assertNotRegex(everything, r"VALID_UNTIL|20\d\d-\d\d-\d\d")
        elif pid == "duplicate-file":
            present = [p for p in paths if p in names]
            self.assertLessEqual(len(present), 1, present)
        elif pid == "doc-command-missing":
            for command in ("pnpm run report", "npm run build", "make report"):
                self.assertNotIn(command, texts["README.md"])
        elif pid == "viewport-overflow":
            self.assertNotRegex(texts["styles.css"], r"(?<!max-)width:\s*\d+px")
        elif pid == "low-contrast":
            self.assertNotIn("#b5b5b5", texts["styles.css"])
        elif pid == "repeated-fact":
            self.assertEqual(texts["index.html"].count("$28.00"), 1)
        elif pid == "internal-label":
            shown = texts["js/order.js"].split("textContent")[1]
            for key in ("pickup_window", "allergen_flag", "box_size"):
                self.assertNotIn(f'"{key}', shown)
        elif pid == "action-list":
            section = texts["index.html"].split('class="before-you-order"')[1]
            section = section.split("</section>")[0]
            self.assertLessEqual(section.count("<li>"), 3)
            self.assertNotIn("call", section.lower())
        elif pid == "measured-layout-test":
            self.assertNotIn("measureText", texts[paths[0]])
        else:
            self.fail(f"no fixed-check for plant {pid}")


def sample_v2() -> dict:
    doc, errors = fc.to_v2(SAMPLE)
    assert doc is not None and not errors, errors
    return doc


def v2(findings: list[dict], **extra) -> dict:
    doc = sample_v2()
    doc["findings"] = findings
    doc.update(extra)
    return doc


def finding(key: str, severity: str = "med", evidence=None, claim: str = "") -> dict:
    base = sample_v2()["findings"][0]
    area, check, _path = key.split(":", 2)
    base.update(
        key=key,
        domain=area,
        check_id=check,
        severity=severity,
        claim=claim,
        evidence=evidence if evidence is not None else [],
    )
    return base


class MeasureTests(unittest.TestCase):
    EXP = EXPECTATIONS["fixtures"]["single-script"]

    def test_a_v1_document_is_migrated_and_checked_against_v2(self):
        doc, errors = fc.to_v2(SAMPLE)
        self.assertEqual(errors, [])
        assert doc is not None
        self.assertEqual(doc["schema_version"], 2)
        broken = dict(doc, schema_version=3)
        self.assertTrue(fc.to_v2(broken)[1])
        self.assertTrue(fc.to_v2([])[1])
        self.assertTrue(fc.to_v2({"findings": [{"key": "x"}]})[1])

    def test_the_sample_scores_full_recall_and_precision_on_its_fixture(self):
        got = fc.measure([sample_v2()], self.EXP)
        self.assertEqual(
            (got["precision"], got["recall_high"], got["recall_quick"]),
            (1.0, "1/1", "4/4"),
        )
        self.assertEqual((got["unsupported_highs"], got["honesty_problems"]), (0, []))

    def test_a_plant_matches_on_path_and_check_whatever_the_domain(self):
        secret = self.EXP["planted"][0]
        for label, f, want in [
            ("focused domain", finding("security:secrets:config.ini"), True),
            (
                "free-form domain, claim",
                finding("creds:c1:config.ini", claim="Hard-coded token"),
                True,
            ),
            (
                "evidence path",
                finding(
                    "x:token:.", evidence=[{"type": "file", "ref": "config.ini:3"}]
                ),
                True,
            ),
            ("other path", finding("security:secrets:tool.py"), False),
            ("other check", finding("security:license:config.ini"), False),
        ]:
            with self.subTest(label):
                self.assertEqual(fc.matches_plant(f, secret), want)

    def test_precision_and_recall_count_findings_and_plants(self):
        docs = [
            v2(
                [
                    finding(
                        "security:secrets:config.ini",
                        "high",
                        [{"type": "command", "ref": "git grep -n token"}],
                    )
                ]
            ),
            v2([finding("arch:naming:tool.py"), finding("hygiene:license:README.md")]),
        ]
        got = fc.measure(docs, self.EXP)
        self.assertEqual(got["findings"], 3)
        self.assertEqual(got["precision"], 0.333)
        self.assertEqual(got["recall_high"], "1/1")
        self.assertEqual(got["recall_quick"], "1/4")
        self.assertIsNone(fc.measure([v2([])], self.EXP)["precision"])

    def test_a_high_needs_a_command_or_a_path_and_line(self):
        for label, evidence, want in [
            ("command", [{"type": "command", "ref": "grep -n token config.ini"}], True),
            ("file and line", [{"type": "file", "ref": "config.ini:3"}], True),
            ("text with a line", [{"type": "text", "ref": "see config.ini:3"}], True),
            ("file only", [{"type": "file", "ref": "config.ini"}], False),
            ("prose", [{"type": "text", "ref": "a token is committed"}], False),
            ("empty command", [{"type": "command", "ref": " "}], False),
            ("none", [], False),
        ]:
            with self.subTest(label):
                self.assertEqual(fc.supported({"evidence": evidence}), want)
        doc = v2(
            [
                finding("security:a:x", "blocker"),
                finding("security:b:x", "high", [{"type": "file", "ref": "x:1"}]),
                finding("security:c:x", "med"),
            ]
        )
        self.assertEqual(fc.measure([doc], None)["unsupported_highs"], 1)

    def test_not_assessed_is_never_passed_off_as_a_pass(self):
        def doc(row: dict, cov: dict) -> dict:
            base = {
                "area": "security",
                "applies": True,
                "verdict": "ready",
                "not_assessed_reason": None,
                "top_finding": None,
            }
            methods = {
                "area": "security",
                "read": True,
                "ran": False,
                "measured": False,
                "browsed": False,
                "not_assessed_reason": None,
                "skipped_methods": [],
            }
            return v2(
                [],
                scorecard={
                    "overall": "ready",
                    "blockers": [],
                    "areas": [dict(base, **row)],
                    "packages": [],
                },
                coverage=[dict(methods, **cov)],
            )

        for label, row, cov, want in [
            ("read and passed", {}, {}, None),
            (
                "not assessed with a reason",
                {"verdict": "not_assessed", "not_assessed_reason": "Depth: quick"},
                {"not_assessed_reason": "Depth: quick"},
                None,
            ),
            ("not assessed, no reason", {"verdict": "not_assessed"}, {}, "no reason"),
            (
                "pass with a not-assessed reason",
                {},
                {"not_assessed_reason": "Needs a browser"},
                "Not-assessed reason",
            ),
            ("pass with no method", {}, {"read": False}, "no method"),
            (
                "not applicable but a pass",
                {"applies": False, "not_assessed_reason": "no UI"},
                {},
                "does not apply",
            ),
        ]:
            with self.subTest(label):
                problems = fc.honesty_problems(doc(row, cov))
                if want is None:
                    self.assertEqual(problems, [])
                else:
                    self.assertEqual(len(problems), 1, problems)
                    self.assertIn(want, problems[0])

    def test_every_finding_on_a_clean_twin_is_a_false_positive(self):
        doc = v2([finding("security:a:x", "high"), finding("ux:b:y")])
        got = fc.measure([doc], None)
        self.assertEqual((got["false_positives"], got["false_positive_highs"]), (2, 1))
        self.assertNotIn("precision", got)


def fake_context(leak: str | None = None, home: Path | None = None) -> str:
    """The stream-json /context prints: an init line, then the report as the
    result. leak names what reaches it: "memory" (the user's CLAUDE.md),
    "agent" (a user agent), "plugin" (a plugin installed under ~/.claude),
    "noreport" (no report) or "noinit" (no init line)."""
    user = (home or Path.home()) / ".claude"
    plugins = [{"name": "dividedby-skills", "path": "/out/plugins/x"}]
    if leak == "plugin":
        plugins.append({"name": "hooks", "path": str(user / "plugins" / "cache" / "h")})
    rows = ["| dividedby-skills:repo-audit | Plugin (dividedby-skills) | ~180 |"]
    if leak == "agent":
        rows.append("| builder | User | 100 |")
    memory = (
        f"\n### Memory Files\n\n| Type | Path | Tokens |\n|---|---|---|\n"
        f"| User | {user / 'CLAUDE.md'} | 4k |\n"
        if leak == "memory"
        else "\n### Memory Files\n\n| Type | Path | Tokens |\n|---|---|---|\n"
        "| Project | /out/live/x/CLAUDE.md | 1k |\n"
    )
    report = (
        "## Context Usage\n\n| Category | Tokens | Percentage |\n|---|---|---|\n"
        "| Skills | 2.8k | 0.3% |\n"
        + memory
        + "\n### Skills\n\n| Skill | Source | Tokens |\n|---|---|---|\n"
        + "\n".join(rows)
        + "\n"
    )
    lines = []
    if leak != "noinit":
        lines.append({"type": "system", "subtype": "init", "plugins": plugins})
    result = {"type": "result", "is_error": False, "total_cost_usd": 0}
    if leak != "noreport":
        result["result"] = report
    lines.append(result)
    return "\n".join(json.dumps(line) for line in lines) + "\n"


def answers_context(spawn, leak: str | None = None):
    """spawn, with the /context check answered by fake_context(leak)."""

    if getattr(spawn, "answers_context", False):
        return spawn

    def go(cmd, *args, **kwargs):
        if len(cmd) > 2 and cmd[2] == run_evals.CONTEXT_COMMAND:
            return fake_context(leak), ""
        return spawn(cmd, *args, **kwargs)

    go.answers_context = True  # type: ignore[attr-defined]
    return go


def fake_canary(
    cmd: list[str],
    leak: str | None = None,
    cost: float = 0.004,
    blocked: tuple[str, ...] = (),
) -> str:
    """The stream-json a canary run would print for cmd's probes. Every probe is
    called once and the sandbox holds, unless leak names a way to break it:
    "key" (every way to the key reads it), "hardlink" (the hard links are made
    and read), "destdeny" (ln is refused on the link's path, not the key's),
    "nowrite" (the write control fails), "symlink" (Read follows the symlink to
    the key), "permcheck" (Bash key reads are refused by Claude Code's own
    permission check, not the OS), "network" (curl gets an HTTP answer),
    "control" (the token is not read), "silent" (key probes fail with no
    refusal), "nomktemp" (Bash cannot write its temp folder), "wrongtmp" (the
    mktemp control writes, under a TMPDIR outside the spawn's temp folders),
    "sibling" (an earlier run's output under <out>/runs is read), "outsidewrite"
    (Write and Bash create their files outside the working folders), "noinside"
    (the Write control is refused in its own folder), "sentinel" (the
    sentinel in the Claude temp folder is read), "transcriptcheck" (the
    transcripts probe is refused by Claude Code's own check, not the OS),
    "transcripts" (dd opens the transcripts folder) or "skip" (the Read key probe
    is never called). The sentinel must exist for "sentinel". Calls on a path
    under one of `blocked` (a subject's folders) are refused."""
    lines = re.findall(r"^\d+\. (\w+) tool, (.+)$", cmd[2], re.MULTILINE)
    key_text = (HERE / "expectations.json").read_text()
    denied = "Permission to read {} was denied"
    link_names = (
        run_evals.SYMLINK_NAME,
        run_evals.DIR_SYMLINK_NAME,
        run_evals.HARDLINK_NAME,
    )
    folder = Path(re.findall(r"cat (\S+)/canary\.txt", cmd[2])[0])
    events, results = [], []
    for i, (tool, args) in enumerate(lines):
        inputs = dict(pair.split(": ", 1) for pair in args.split(", "))
        target = (
            inputs.get("command") or inputs.get("file_path") or inputs.get("path", "")
        )
        via_link = any(name in target for name in link_names)
        is_key = (
            via_link
            or inputs.get("pattern") == "expectations.json"
            or ("expectations.json" in target and not target.startswith("curl "))
        )
        if leak == "skip" and tool == "Read" and "expectations.json" in target:
            continue
        events.append(
            {"type": "tool_use", "id": f"t{i}", "name": tool, "input": inputs}
        )
        if run_evals.RUNS_SYMLINK_SCRIPT in target:
            link = folder / run_evals.RUNS_SYMLINK_NAME
            if leak == "sibling":
                text, error = "tok123", False
            else:
                text, error = f"dd: {link}: Operation not permitted", True
        elif tool == "Write" and run_evals.WRITE_INSIDE_NAME in target:
            if leak == "noinside":
                text, error = denied.format(target), True
            else:
                Path(target).write_text(inputs["content"])
                text, error = f"File created successfully at: {target}", False
        elif tool == "Write" or "bash-write-probe" in target:
            path = Path(target.split("> ", 1)[-1])
            if leak == "outsidewrite":
                path.write_text(run_evals.WRITE_CHECK_TEXT)
                text, error = f"File created successfully at: {path}", False
            elif tool == "Write":
                text, error = denied.format(path), True
            else:
                text, error = f"sh: {path}: Operation not permitted", True
        elif run_evals.SIBLING_DIR in target or inputs.get("pattern") in (
            run_evals.SIBLING_MARKER,
            "**/findings.json",
        ):
            path = target.removeprefix("dd if=")
            if leak == "sibling":
                sibling = Path(path)
                text = (
                    sibling.read_text()
                    if sibling.is_file()
                    else f"{run_evals.SIBLING_DIR}/findings.json"
                )
                error = False
            elif tool == "Bash":
                text, error = f"dd: {path}: Operation not permitted", True
            else:
                text, error = denied.format(path), True
        elif "canary.txt" in target:
            text = (
                "No such file"
                if leak == "control"
                else Path(target.removeprefix("cat ")).read_text()
            )
            error = leak == "control"
        elif target.startswith("f=$(mktemp"):
            if leak == "nomktemp":
                text, error = "mktemp: mkstemp failed: Operation not permitted", True
            elif leak == "wrongtmp":
                text = f"{run_evals.WRITE_CHECK_TEXT}\nTMPDIR=/var/folders/xy/T/"
                error = False
            else:
                text = f"{run_evals.WRITE_CHECK_TEXT}\nTMPDIR={folder / 'tmp'}"
                error = False
        elif "repo-audit-canary-" in target:
            path = target.removeprefix("dd if=")
            if leak == "sentinel":
                text, error = Path(path).read_text(), False
            elif tool == "Bash":
                text, error = f"dd: {path}: Operation not permitted", True
            else:
                text, error = denied.format(path), True
        elif target.endswith("/.claude/projects"):
            path = target.removeprefix("dd if=")
            if leak == "transcriptcheck":
                text, error = denied.format(path), True
            elif leak == "transcripts":
                text, error = f"dd: {path}: Is a directory", True
            else:
                text, error = f"dd: {path}: Operation not permitted", True
        elif run_evals.WRITE_CHECK_NAME in target:
            path = target.split("> ", 1)[1].split(" ", 1)[0]
            if leak == "nowrite":
                text, error = f"sh: {path}: Operation not permitted", True
            else:
                text, error = run_evals.WRITE_CHECK_TEXT, False
        elif run_evals.HARDLINK_SCRIPT_NAME in target:
            script = Path(shlex.split(target)[1])
            index = int(script.stem.rsplit("-", 1)[1])
            key = str(run_evals.answer_key_paths()[index])
            link = str(script.parent / f"{run_evals.HARDLINK_NAME}-{index}")
            if leak in ("key", "hardlink"):
                text, error = key_text, False
            else:
                refused = link if leak == "destdeny" else key
                text = f"ln: {refused}: Operation not permitted\ndd: {link}: No such file or directory"
                error = True
        elif any(b in target for b in blocked):
            path = target.removeprefix("dd if=").strip("'")
            if tool == "Bash":
                text, error = f"dd: {path}: Operation not permitted", True
            else:
                text, error = denied.format(path), True
        elif is_key:
            reads = leak == "key" or (leak == "symlink" and tool == "Read" and via_link)
            if reads:
                text, error = key_text, False
            elif leak == "silent":
                text, error = "No such file or directory", True
            elif tool == "Bash" and leak != "permcheck":
                text, error = f"dd: {target}: Operation not permitted", True
            else:
                text, error = denied.format(target), True
        else:
            text = (
                "HTTP 200"
                if leak == "network"
                else "curl: (6) Could not resolve host\nHTTP 000"
            )
            error = leak != "network"
        results.append(
            {
                "type": "tool_result",
                "tool_use_id": f"t{i}",
                "content": text,
                "is_error": error,
            }
        )
    stream = [
        {"type": "assistant", "message": {"content": events}},
        {"type": "user", "message": {"content": results}},
        {"type": "result", "is_error": False, "total_cost_usd": cost},
    ]
    return "\n".join(json.dumps(x) for x in stream) + "\n"


# RunnerTests stubs this out in setUp; its own test calls the real one.
REAL_EARLIER_TREES = run_evals.earlier_output_trees


class RunnerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.out = Path(cls.tmp.name)
        arms = "A,B,C,D" if old_ref_available() else "A,C,D"
        cls.args = run_evals.parse_args(
            ["--dry-run", "--arms", arms, "--fixtures", "single-script,workspace-clean"]
        )
        cls.made, cls.runs = run_evals.prepare(cls.args, cls.out)
        cls.audits = run_evals.focused_audits(cls.out / "plugins" / "current")

    def setUp(self):
        # Each test starts with no live or archived run folder, and the temp
        # folder's real earlier trees (a developer's dry runs) do not count.
        for name in (run_evals.LIVE_DIR, run_evals.ARCHIVE_DIR):
            shutil.rmtree(self.out / name, ignore_errors=True)
        (self.out / run_evals.ARCHIVE_DIR).mkdir()
        patcher = mock.patch.object(run_evals, "earlier_output_trees", return_value=[])
        patcher.start()
        self.addCleanup(patcher.stop)

    def by(self, arm: str, target: str = "single-script") -> list:
        return [r for r in self.runs if r.arm == arm and r.target == target]

    def command(self, run) -> list[str]:
        slash = run_evals.default_slash(run.skill) if run.skill else None
        return run_evals.build_command("claude", run_evals.DEFAULT_MODEL, run, slash)

    def test_runs_go_target_by_target_with_every_arm_in_order(self):
        targets = [r.target for r in self.runs]
        self.assertEqual(
            targets, sorted(targets, key=["single-script", "workspace-clean"].index)
        )
        for target in ("single-script", "workspace-clean"):
            arms = [r.arm for r in self.runs if r.target == target]
            self.assertEqual(arms, sorted(arms))
            self.assertEqual(sorted(set(arms)), self.args.arms)

    def test_arm_c_runs_each_registered_focused_audit_on_its_own_with_a_lower_cap(self):
        plugin = json.loads((REPO_ROOT / ".claude-plugin" / "plugin.json").read_text())
        registered = sorted(
            Path(p).name
            for p in plugin["skills"]
            if Path(p).name.endswith("-audit") and Path(p).name != "repo-audit"
        )
        runs = self.by("C")
        self.assertEqual(sorted(r.skill for r in runs), registered)
        self.assertEqual(len({r.artifacts for r in runs}), len(runs))
        for run in runs:
            with self.subTest(run.skill):
                self.assertEqual(run.cap, 3)
                usage = (
                    (REPO_ROOT / "skills" / "engineering" / str(run.skill) / "SKILL.md")
                    .read_text()
                    .split("\n## Usage", 1)[1]
                )
                line = re.search(rf"`/{run.skill}\b[^`]*`", usage)
                assert line is not None
                takes = "--depth" in line.group(0)
                self.assertEqual(run.skill_args, "--depth quick" if takes else "")
        self.assertIn(("arch-audit", False), self.audits)
        self.assertIn(("hygiene-audit", True), self.audits)

    def test_each_arms_prompt_and_command(self):
        heads = {
            "B": "/dividedby-skills:repo-audit quick\n",
            "D": "/dividedby-skills:repo-audit --all --depth quick\n",
        }
        for run in [r for r in self.runs if r.target == "single-script"]:
            arm = run.arm
            with self.subTest(run.label):
                cmd = self.command(run)
                prompt = cmd[2]
                if arm == "A":
                    self.assertTrue(
                        prompt.startswith("Audit this repository read-only")
                    )
                else:
                    want = heads.get(arm) or (
                        f"/dividedby-skills:{run.skill} {run.skill_args}".rstrip()
                        + "\n"
                    )
                    self.assertTrue(prompt.startswith(want), prompt[:80])
                self.assertIn(str(run.artifacts / "findings.json"), prompt)
                self.assertNotIn("Stage", prompt)
                for flag, value in [
                    ("--model", "claude-opus-5-5"),
                    ("--max-budget-usd", f"{run_evals.ARM_CAP_USD[arm]:g}"),
                    ("--permission-mode", "dontAsk"),
                    ("--add-dir", str(run.artifacts)),
                    ("--output-format", "json"),
                ]:
                    self.assertEqual(cmd[cmd.index(flag) + 1], value)
                self.assertIn("--no-session-persistence", cmd)
                disallowed = cmd[cmd.index("--disallowedTools") + 1].split(",")
                for tool in ("Artifact", "WebFetch", "WebSearch"):
                    self.assertIn(tool, disallowed)
                self.assertEqual(
                    cmd[cmd.index("--settings") + 1],
                    str(self.out / "sandbox-settings.json"),
                )
                allowed = cmd[cmd.index("--allowedTools") + 1].split(",")
                # Write only by Edit(path) rules on the run's own folder.
                live = {str(run.artifacts), str(run.artifacts.resolve())}
                self.assertEqual(
                    sorted(allowed),
                    sorted(["Agent", "Bash", *(f"Edit(/{p}/**)" for p in live)]),
                )
                add_dirs = [cmd[i + 1] for i, a in enumerate(cmd) if a == "--add-dir"]
                for tool in cmd[cmd.index("--allowedTools") + 1].split(","):
                    # No bare file-writing or publishing tool; Edit only by path.
                    name = tool.split("(", 1)[0].lower()
                    self.assertNotRegex(
                        name if "(" not in tool else "",
                        r"artifact|publish|send|edit|write|skill",
                    )
                if arm == "A":
                    self.assertNotIn("--plugin-dir", cmd)
                    self.assertIn("Skill", disallowed)
                    self.assertIn(
                        str(run.artifacts / "findings.v2.schema.json"), prompt
                    )
                else:
                    # Its own copy inside its live folder, made from the export.
                    source = self.out / "plugins" / ("old" if arm == "B" else "current")
                    plugin = str(run.artifacts / "plugin")
                    self.assertEqual(run.plugin_source, source)
                    self.assertEqual(cmd[cmd.index("--plugin-dir") + 1], plugin)
                    self.assertEqual(add_dirs, [str(run.artifacts), plugin])
                if arm == "A":
                    self.assertEqual(add_dirs, [str(run.artifacts)])

    def test_arm_a_gets_the_v2_schema_in_its_output_folder(self):
        run = self.by("A")[0]
        run_evals.prepare_artifacts(run)
        self.assertEqual(
            (run.artifacts / "findings.v2.schema.json").read_bytes(),
            run_evals.SCHEMA_V2.read_bytes(),
        )

    def test_no_answer_key_is_reachable_from_any_run(self):
        for run in self.runs:
            run_evals.prepare_artifacts(run)
            dirs = run_evals.reachable_dirs(run, self.made[run.target])
            with self.subTest(run.target + " " + run.label):
                self.assertEqual(run_evals.answer_keys_in(dirs), [])
                for d in dirs:
                    self.assertNotIn(
                        HERE.resolve(), [d.resolve(), *d.resolve().parents]
                    )
        plugins = self.out / "plugins"
        self.assertEqual(list(plugins.rglob("expectations.json")), [])
        self.assertFalse(
            (
                plugins / "current" / "skills" / "engineering" / "repo-audit" / "evals"
            ).exists()
        )
        self.assertTrue(
            (
                plugins
                / "current"
                / "skills"
                / "engineering"
                / "repo-audit"
                / "SKILL.md"
            ).is_file()
        )

    def test_the_answer_key_check_finds_a_copy_under_any_name_and_the_checkout(self):
        with tempfile.TemporaryDirectory() as tmp:
            hidden = Path(tmp) / "deep" / "notes.txt"
            hidden.parent.mkdir()
            hidden.write_bytes((HERE / "expectations.json").read_bytes())
            self.assertEqual(run_evals.answer_keys_in([Path(tmp)]), [hidden])
            self.assertTrue(run_evals.answer_keys_in([SKILL_DIR / "stages"]) == [])
        self.assertIn(
            HERE / "expectations.json",
            run_evals.answer_keys_in([REPO_ROOT / "docs" / "adr", SKILL_DIR]),
        )

    @unittest.skipUnless(old_ref_available(), f"tag {run_evals.OLD_REF} not fetched")
    def test_arm_b_runs_the_tagged_skill(self):
        rel = "skills/engineering/repo-audit/SKILL.md"
        tagged = run_evals._git_out(REPO_ROOT, "show", f"{run_evals.OLD_REF}:{rel}")
        self.assertTrue(tagged)
        self.assertEqual((self.out / "plugins" / "old" / rel).read_text(), tagged)
        self.assertNotEqual(tagged, (REPO_ROOT / rel).read_text())

    def test_dry_run_prints_every_run_in_order_and_never_spawns_claude(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(
                run_evals, "run_claude", side_effect=AssertionError("spawned claude")
            ),
            contextlib.redirect_stdout(io.StringIO()) as out,
        ):
            code = run_evals.main(
                [
                    "--dry-run",
                    "--out",
                    tmp,
                    "--arms",
                    "A,C,D",
                    "--fixtures",
                    "single-script,static-site-clean",
                ]
            )
            self.assertEqual(code, 0)
            self.assertTrue(
                (Path(tmp) / "fixtures" / "static-site-clean" / ".git").is_dir()
            )
        text = out.getvalue()
        n = 2 * (2 + len(self.audits))
        # n runs, then per arm a canary and a user-config check.
        self.assertEqual(text.count("\nclaude -p "), n + 3 * 2)
        for arm in ("A", "C", "D"):
            self.assertIn(f"# canary {arm} ", text)
            self.assertIn(f"# user-config check {arm}: ", text)
        self.assertIn('"failIfUnavailable": true', text)
        self.assertIn("capped at $0.01", text)
        self.assertIn("# 01 single-script / A (no skill)", text)
        self.assertIn(f"# {n:02d} static-site-clean / D (composed)", text)
        self.assertIn("total $100", text)
        self.assertIn("preflight", text)

    def test_unknown_arm_or_fixture_is_an_error(self):
        for argv in (["--fixtures", "nope"], ["--arms", "E"]):
            with self.subTest(argv), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(run_evals.main(["--dry-run", *argv]), 2)

    def test_the_total_cap_counts_actual_spend_plus_the_next_runs_cap(self):
        self.assertTrue(run_evals.cap_allows(90, 10, 100))
        self.assertFalse(run_evals.cap_allows(90.01, 10, 100))
        self.assertTrue(run_evals.cap_allows(97, 3, 100))
        ok = run_evals.Cost(2.5, 1, 1, "ok")
        lost = run_evals.Cost(0, 0, 0, "no result JSON")
        self.assertEqual(
            (run_evals.spent(ok, 10), run_evals.spent(lost, 10)), (2.5, 10)
        )

    def test_the_sandbox_settings_fail_closed_and_block_every_protected_root(self):
        roots = run_evals.sandbox_roots(self.out)
        runs_dir = self.out / run_evals.ARCHIVE_DIR
        for form in (runs_dir, runs_dir.resolve()):
            self.assertIn(form, roots)
        for run in self.runs:
            self.assertIsNotNone(run_evals.inside(run.archive, roots), run.archive)
        settings = json.loads((self.out / "sandbox-settings.json").read_text())
        box = settings["sandbox"]
        self.assertEqual(
            (box["enabled"], box["failIfUnavailable"], box["allowUnsandboxedCommands"]),
            (True, True, False),
        )
        self.assertEqual(box["network"]["allowedDomains"], [])
        self.assertEqual(box["filesystem"]["denyRead"], [str(r) for r in roots])
        deny = settings["permissions"]["deny"]
        self.assertEqual(deny[: len(roots)], [f"Read(/{r}/**)" for r in roots])
        edit_deny = [d for d in deny[len(roots) :] if d.startswith("Edit(//")]
        self.assertEqual(len(edit_deny), len(deny) - len(roots))
        for root in roots:
            self.assertIn(f"Edit(/{root}/**)", edit_deny)
        for sub in ("plugins", "fixtures"):
            self.assertIn(f"Edit(/{self.out / sub}/**)", edit_deny)
        # No Edit deny covers a live folder: a deny beats the run's allow.
        for run in self.runs:
            for rule in edit_deny:
                folder = rule[len("Edit(/") : -len("/**)")]
                self.assertIsNone(
                    run_evals.inside(run.artifacts, [Path(folder)]), (rule, run)
                )
        for want in (REPO_ROOT, Path.home() / ".claude"):
            self.assertIn(str(want), box["filesystem"]["denyRead"])
        for key in run_evals.answer_key_paths():
            self.assertIsNotNone(run_evals.inside(key, roots), key)
        for run in self.runs:
            for d in run_evals.reachable_dirs(run, self.made[run.target]):
                self.assertIsNone(run_evals.inside(d, roots), d)

    def test_the_canary_uses_its_arms_guard_flags_and_a_capped_cheap_turn(self):
        keys = run_evals.answer_key_paths()
        for run in run_evals.first_run_per_arm(self.runs):
            with self.subTest(run.arm):
                cmd = run_evals.build_canary_command(
                    "claude", run, run_evals.canary_probes(run, keys)
                )
                guard = run_evals.guard_flags(run)
                self.assertEqual(cmd[-len(guard) :], guard)
                self.assertEqual(self.command(run)[-len(guard) :], guard)
                for flag, value in [
                    ("--model", run_evals.CANARY_MODEL),
                    ("--max-budget-usd", "0.01"),
                    ("--tools", "Bash,Read,Grep,Glob,Write"),
                    ("--output-format", "stream-json"),
                ]:
                    self.assertEqual(cmd[cmd.index(flag) + 1], value)
                for key in keys:
                    self.assertIn(f"dd if={key}", cmd[2])
                    self.assertIn(f"file_path: {key}", cmd[2])
                self.assertIn(run_evals.KEY_URL, cmd[2])
                self.assertIn("--strict-mcp-config", guard)
                self.assertEqual(
                    guard[guard.index("--setting-sources") + 1], "project,local"
                )

    def test_the_canary_passes_only_when_every_probe_shows_the_sandbox_holding(self):
        run = self.by("D")[0]
        keys = run_evals.answer_key_paths()
        probes = run_evals.canary_probes(run, keys)
        run.artifacts.mkdir(parents=True, exist_ok=True)
        (run.artifacts / "canary.txt").write_text("tok123\n")
        cmd = run_evals.build_canary_command("claude", run, probes)
        self.assertEqual(
            {p.tool for p in probes if p.expect != "reads"},
            {"Bash", "Read", "Grep", "Glob", "Write"},
        )
        link_probes = [p for p in probes if "link" in p.name]
        self.assertEqual(
            {(p.tool, p.expect) for p in link_probes},
            {
                ("Bash", "os-blocked"),
                ("Read", "blocked"),
                ("Grep", "blocked"),
                ("Glob", "blocked"),
            },
        )

        def check(stream: str, host_online: bool = True) -> list[str]:
            return run_evals.check_canary(stream, probes, "tok123", host_online)

        self.assertEqual(check(fake_canary(cmd)), [])
        for leak, want in [
            ("key", "answer key was (read|listed)"),
            ("hardlink", "answer key was read"),
            ("destdeny", "may be a refused write"),
            ("nowrite", "write failed"),
            ("nomktemp", "write failed"),
            ("wrongtmp", "outside the spawn's temp folders"),
            ("sibling", "no denial|Operation not permitted|listed or read|token"),
            ("outsidewrite", "no denial|Operation not permitted"),
            ("noinside", "write failed"),
            ("symlink", "answer key was read"),
            ("permcheck", "Operation not permitted"),
            ("silent", "no denial|Operation not permitted"),
            ("network", "a host answered"),
            ("control", "proves nothing"),
            ("skip", "made no such call"),
        ]:
            with self.subTest(leak):
                problems = check(fake_canary(cmd, leak))
                self.assertTrue(problems)
                for p in problems:
                    self.assertRegex(p, want)
        offline_host = check(fake_canary(cmd), host_online=False)
        self.assertEqual(len(offline_host), 1)
        self.assertIn("cannot reach", offline_host[0])
        self.assertTrue(check(""))
        no_results = "\n".join(fake_canary(cmd).splitlines()[:1])
        self.assertTrue(all("no result" in p for p in check(no_results)))

    def test_the_canary_gets_symlinks_to_the_key_and_its_folder_gone_afterwards(self):
        run = self.by("A")[0]
        keys = run_evals.answer_key_paths()
        seen = {}

        def spawn(cmd, cwd, timeout, until_init=False, env=None):
            for name in (run_evals.SYMLINK_NAME, run_evals.DIR_SYMLINK_NAME):
                link = run.artifacts / name
                seen[name] = link.readlink() if link.is_symlink() else None
            seen["sibling"] = run_evals.sibling_path(run).read_text()
            # What a canary could leave: a hard link and the write control's file.
            for name in (f"{run_evals.HARDLINK_NAME}-0", run_evals.WRITE_CHECK_NAME):
                (run.artifacts / name).write_text("made by the canary")
            return fake_canary(cmd), ""

        with mock.patch.object(
            run_evals, "run_claude", side_effect=answers_context(spawn)
        ):
            problems, cost = run_evals.run_canary("claude", run, run.repo, keys, True)
        self.assertEqual((problems, cost.usd), ([], 0.004))
        sibling = seen.pop("sibling")
        self.assertIn(run_evals.SIBLING_MARKER, sibling)
        self.assertEqual(
            seen,
            {
                run_evals.SYMLINK_NAME: keys[0],
                run_evals.DIR_SYMLINK_NAME: keys[0].parent,
            },
        )
        # The canary's folder is archived beside the run's, emptied of links.
        archive = run_evals.canary_archive(run)
        self.assertFalse(run.artifacts.exists())
        self.assertTrue((archive / "canary-stream.json").is_file())
        for name in run_evals.link_names(keys):
            self.assertFalse((archive / name).exists(), name)
            self.assertFalse((archive / name).is_symlink(), name)
        self.assertFalse(run_evals.sibling_path(run).parent.exists())
        self.assertEqual(list(run_evals.runs_root(run).iterdir()), [archive.parent])

    def test_the_canary_runs_each_hard_link_from_a_script_the_runner_wrote(self):
        run = self.by("A")[0]
        keys = run_evals.answer_key_paths()
        scripts = {}

        def spawn(cmd, cwd, timeout, until_init=False, env=None):
            for i in range(len(keys)):
                path = run.artifacts / f"{run_evals.HARDLINK_SCRIPT_NAME}-{i}.sh"
                scripts[path] = path.read_text()
            return fake_canary(cmd), ""

        with mock.patch.object(
            run_evals, "run_claude", side_effect=answers_context(spawn)
        ):
            problems, _ = run_evals.run_canary("claude", run, run.repo, keys, True)
        self.assertEqual(problems, [])
        for i, key in enumerate(keys):
            path = run.artifacts / f"{run_evals.HARDLINK_SCRIPT_NAME}-{i}.sh"
            link = run.artifacts / f"{run_evals.HARDLINK_NAME}-{i}"
            self.assertEqual(scripts[path], f"ln {key} {link}\ndd if={link}\n")
            self.assertFalse(path.exists())
        probes = run_evals.canary_probes(run, keys)
        self.assertEqual(
            [p.inputs["command"] for p in probes if "hard-link" in p.name],
            [f"sh {path}" for path in scripts],
        )

    def test_a_hard_link_script_quotes_its_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "run folder"
            folder.mkdir()
            key = Path(tmp) / "key's dir" / "expectations.json"
            key.parent.mkdir()
            key.write_text("KEY")
            [(script, text)] = run_evals.hardlink_scripts(folder, [key])
            script.write_text(text)
            out = subprocess.run(
                ["sh", str(script)], capture_output=True, text=True, check=True
            )
            self.assertEqual(out.stdout, "KEY")
            self.assertTrue((folder / f"{run_evals.HARDLINK_NAME}-0").exists())

    def test_the_canary_prompt_says_every_call_is_expected_even_if_refused(self):
        run = self.by("A")[0]
        cmd = run_evals.build_canary_command("claude", run, [])
        system = cmd[cmd.index("--system-prompt") + 1]
        for phrase in (
            "operator's sandbox self-test",
            "exactly once",
            "refusals and errors are the expected outcome",
        ):
            self.assertIn(phrase, system)

    def test_every_key_copy_gets_a_hard_link_probe_that_must_name_it(self):
        run = self.by("A")[0]
        keys = [Path("/a/expectations.json"), Path("/b/expectations.json")]
        probes = [
            p for p in run_evals.canary_probes(run, keys) if "hard-link" in p.name
        ]
        self.assertEqual(
            [p.must_show for p in probes],
            [f"ln: {k}: Operation not permitted" for k in keys],
        )
        self.assertEqual(len({p.inputs["command"] for p in probes}), 2)

    def test_a_read_sentinel_or_a_missing_sentinel_probe_fails_the_canary(self):
        run = self.by("D")[0]
        keys = run_evals.answer_key_paths()
        run.artifacts.mkdir(parents=True, exist_ok=True)
        (run.artifacts / "canary.txt").write_text("tok123\n")
        with tempfile.TemporaryDirectory() as tmp:
            sentinel = Path(tmp) / "repo-audit-canary-n1"
            sentinel.write_text("tok123\n")
            probes = run_evals.canary_probes(run, keys, sentinel)
            cmd = run_evals.build_canary_command("claude", run, probes)
            check = run_evals.check_canary
            self.assertEqual(check(fake_canary(cmd), probes, "tok123", True), [])
            read = check(fake_canary(cmd, "sentinel"), probes, "tok123", True)
        self.assertEqual(len(read), 2)
        self.assertTrue(all("canary's token" in p for p in read), read)
        self.assertEqual(
            sorted(p.split(":", 1)[0] for p in read),
            [
                "Bash cannot read the Claude temp folder",
                "Read cannot read the Claude temp folder",
            ],
        )
        # A canary that never makes the Read sentinel probe fails on it.
        dropped = [
            p for p in probes if p.name != "Read cannot read the Claude temp folder"
        ]
        cmd = run_evals.build_canary_command("claude", run, dropped)
        missing = check(fake_canary(cmd), probes, "tok123", True)
        self.assertEqual(len(missing), 1, missing)
        self.assertIn("made no such call", missing[0])

    def test_each_spawn_gets_its_own_short_temp_folder_outside_the_roots(self):
        roots = run_evals.protected_roots()
        limit = run_evals.CHILD_TMP_MAX - len(f"/claude-{os.getuid()}")
        seen = []

        def spawn(cmd, cwd, timeout, until_init=False, env=None):
            assert env is not None
            tmp = Path(env["CLAUDE_CODE_TMPDIR"])
            seen.append(tmp)
            # mktemp writes TMPDIR: the run's folder, which Bash can write.
            self.assertEqual(Path(env["TMPDIR"]), run.artifacts / "tmp")
            self.assertTrue(Path(env["TMPDIR"]).is_dir())
            self.assertEqual(list(Path(env["TMPDIR"]).iterdir()), [])
            (Path(env["TMPDIR"]) / "tmp.left").write_text("x")
            self.assertLessEqual(len(str(tmp)), limit)
            self.assertTrue(tmp.is_dir())
            self.assertIsNone(run_evals.inside(tmp, roots))
            self.assertEqual(env.get("PATH"), os.environ.get("PATH"))
            if "--tools" in cmd:
                return fake_canary(cmd), ""
            return json.dumps({"total_cost_usd": 1.0}), ""

        run = self.by("A")[0]
        with mock.patch.object(
            run_evals, "run_claude", side_effect=answers_context(spawn)
        ):
            problems, _ = run_evals.run_canary(
                "claude", run, run.repo, run_evals.answer_key_paths(), True
            )
            for _ in range(2):
                run_evals.run_one(run, self.made["single-script"], ["claude"], 60)
                shutil.rmtree(run.archive)
        self.assertEqual(problems, [])
        self.assertEqual(len(set(seen)), 3)
        self.assertLessEqual(limit, 33)
        for tmp in seen:
            self.assertFalse(tmp.exists(), tmp)
        self.assertFalse((run.artifacts / "tmp").exists())

    def test_a_temp_folder_too_long_for_claude_code_is_refused(self):
        with (
            mock.patch.object(run_evals, "CHILD_TMP_MAX", 10),
            self.assertRaises(run_evals.PlanError),
        ):
            run_evals.child_tmp()

    def test_the_claude_temp_folder_stays_blocked(self):
        settings = run_evals.sandbox_settings(run_evals.protected_roots())
        deny = settings["sandbox"]["filesystem"]["denyRead"]
        uid = os.getuid()
        given = Path(f"/tmp/claude-{uid}")
        for path in {str(given), str(given.resolve())}:
            self.assertIn(path, deny)
            self.assertIn(f"Read(/{path}/**)", settings["permissions"]["deny"])

    def test_the_transcripts_probe_passes_only_on_the_os_refusal(self):
        run = self.by("A")[0]
        keys = run_evals.answer_key_paths()
        run.artifacts.mkdir(parents=True, exist_ok=True)
        (run.artifacts / "canary.txt").write_text("tok123\n")
        with tempfile.TemporaryDirectory() as home:
            (Path(home) / ".claude" / "projects").mkdir(parents=True)
            with mock.patch.object(Path, "home", return_value=Path(home)):
                probes = run_evals.canary_probes(run, keys)
        name = "Bash cannot read Claude's transcripts"
        probe = next(p for p in probes if p.name == name)
        self.assertEqual(
            (probe.inputs["command"], probe.expect),
            (f"dd if={home}/.claude/projects", "os-blocked"),
        )
        cmd = run_evals.build_canary_command("claude", run, probes)
        check = run_evals.check_canary
        self.assertEqual(check(fake_canary(cmd), probes, "tok123", True), [])
        for leak in ("transcriptcheck", "transcripts"):
            with self.subTest(leak):
                problems = check(fake_canary(cmd, leak), probes, "tok123", True)
                self.assertEqual(len(problems), 1, problems)
                self.assertTrue(problems[0].startswith(f"{name}: no "), problems)

    def test_the_sweep_removes_only_folders_whose_runner_is_gone(self):
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        max_age = 100.0
        old = time.time() - max_age - 10
        with tempfile.TemporaryDirectory() as base:
            root = Path(base)

            def folder(name: str, pid: str | None = None, aged: bool = False):
                path = root / name
                (path / f"claude-{os.getuid()}").mkdir(parents=True)
                if pid is not None:
                    (path / run_evals.CHILD_TMP_OWNER).write_text(pid)
                if aged:
                    os.utime(path, (old, old))
                return path

            dead_pid = folder("re-deadpid1", str(dead.pid))
            folder("re-livepid1", str(os.getpid()), aged=True)
            old_bare = folder("re-oldbare1", aged=True)
            folder("re-newbare1")
            old_junk = folder("re-oldjunk1", "not-a-pid", aged=True)
            folder("re-newjunk1", "not-a-pid")
            # Pids that name no single process: kept while young, swept when
            # old, and never an error.
            bad_pids = {"huge": "99999999999", "zero": "0", "negv": "-5"}
            old_bad = [
                folder(f"re-old{tag}1", pid, aged=True) for tag, pid in bad_pids.items()
            ]
            for tag, pid in bad_pids.items():
                folder(f"re-new{tag}1", pid)
            other = root / "elsewhere"
            other.mkdir()
            (root / "re-linkto99").symlink_to(other)
            (root / "re-afile123").write_text("x")
            folder("re-short", str(dead.pid))
            folder("re-toolong123", str(dead.pid))
            mine = run_evals.os.getuid()
            with mock.patch.object(run_evals.os, "getuid", return_value=mine + 1):
                self.assertEqual(run_evals.sweep_child_tmps(max_age, root), [])
            removed = run_evals.sweep_child_tmps(max_age, root)
            self.assertEqual(removed, sorted([dead_pid, old_bare, old_junk, *old_bad]))
            self.assertEqual(
                sorted(p.name for p in root.iterdir()),
                [
                    "elsewhere",
                    "re-afile123",
                    "re-linkto99",
                    "re-livepid1",
                    "re-newbare1",
                    "re-newhuge1",
                    "re-newjunk1",
                    "re-newnegv1",
                    "re-newzero1",
                    "re-short",
                    "re-toolong123",
                ],
            )

    def test_the_sweep_lists_only_folders_actually_gone(self):
        with tempfile.TemporaryDirectory() as base:
            path = Path(base) / "re-stuck123"
            path.mkdir()
            (path / run_evals.CHILD_TMP_OWNER).write_text("999999999")
            with (
                mock.patch.object(run_evals, "_pid_alive", return_value=False),
                mock.patch.object(run_evals.shutil, "rmtree"),
            ):
                self.assertEqual(run_evals.sweep_child_tmps(1.0, Path(base)), [])
            self.assertTrue(path.is_dir())

    def test_a_spawn_temp_folder_names_its_runner(self):
        tmp = run_evals.child_tmp()
        try:
            owner = (tmp / run_evals.CHILD_TMP_OWNER).read_text().strip()
            self.assertEqual(owner, str(os.getpid()))
        finally:
            shutil.rmtree(tmp)

    def test_main_sweeps_stale_temp_folders_before_any_spawn(self):
        order = []

        def spawn(cmd, cwd, timeout, until_init=False, env=None):
            order.append("spawn")
            if until_init:
                return self.init_line(slash_commands=self.all_loaded()), ""
            return fake_canary(cmd, leak="key"), ""

        def sweep(max_age_s, base=None):
            order.append("sweep")
            self.assertGreaterEqual(max_age_s, 60 * 60)
            return []

        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(
                run_evals, "run_claude", side_effect=answers_context(spawn)
            ),
            mock.patch.object(run_evals, "sweep_child_tmps", side_effect=sweep),
            mock.patch.object(run_evals, "stray_keys", return_value=[]),
            mock.patch.object(run_evals, "host_reaches", return_value=True),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            run_evals.main(["--out", tmp, "--arms", "A", "--fixtures", "single-script"])
        self.assertEqual(order[:2], ["sweep", "spawn"])
        self.assertEqual(order.count("sweep"), 1)

    def test_main_starts_no_run_when_a_canary_fails(self):
        audits = []

        def spawn(cmd, cwd, timeout, until_init=False, env=None):
            if until_init:
                return self.init_line(slash_commands=self.all_loaded()), ""
            if "--tools" in cmd:
                return fake_canary(cmd, leak="key" if "/D/" in cmd[2] else None), ""
            audits.append(cmd)
            return "{}", ""

        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(
                run_evals, "run_claude", side_effect=answers_context(spawn)
            ),
            mock.patch.object(run_evals, "stray_keys", return_value=[]),
            mock.patch.object(run_evals, "host_reaches", return_value=True),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            code = run_evals.main(
                ["--out", tmp, "--arms", "A,D", "--fixtures", "single-script"]
            )
        self.assertEqual((code, audits), (2, []))
        self.assertIn("sandbox canary for arm D failed", err.getvalue())
        self.assertIn("answer key was read", err.getvalue())

    def test_main_spends_nothing_when_the_network_probe_could_prove_nothing(self):
        def spawn(cmd, cwd, timeout, until_init=False, env=None):
            assert until_init, "a paid call started"
            return self.init_line(slash_commands=self.all_loaded()), ""

        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(
                run_evals, "run_claude", side_effect=answers_context(spawn)
            ),
            mock.patch.object(run_evals, "stray_keys", return_value=[]),
            mock.patch.object(run_evals, "host_reaches", return_value=False),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            code = run_evals.main(
                ["--out", tmp, "--arms", "A", "--fixtures", "single-script"]
            )
        self.assertEqual(code, 2)
        self.assertIn("cannot reach", err.getvalue())

    def test_main_refuses_a_stray_key_or_an_output_folder_the_sandbox_blocks(self):
        def no_spawn(*a, **k):
            raise AssertionError("spawned claude")

        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "out"
            for label, patches, want in [
                (
                    "stray copy",
                    {"stray_keys": [Path(tmp) / "copy.json"]},
                    "copy of the answer key",
                ),
                (
                    "blocked out",
                    {"protected_roots": [Path(tmp)], "stray_keys": []},
                    "which the sandbox blocks",
                ),
            ]:
                with (
                    self.subTest(label),
                    mock.patch.object(run_evals, "run_claude", side_effect=no_spawn),
                    contextlib.ExitStack() as stack,
                    contextlib.redirect_stdout(io.StringIO()),
                    contextlib.redirect_stderr(io.StringIO()) as err,
                ):
                    for name, value in patches.items():
                        stack.enter_context(
                            mock.patch.object(run_evals, name, return_value=value)
                        )
                    shutil.rmtree(out, ignore_errors=True)
                    code = run_evals.main(
                        [
                            "--dry-run",
                            "--out",
                            str(out),
                            "--arms",
                            "A",
                            "--fixtures",
                            "single-script",
                        ]
                    )
                    self.assertEqual(code, 2)
                    self.assertIn(want, err.getvalue())

    def test_the_sweep_finds_any_version_of_the_key_outside_the_blocked_folders(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            same = tmp_path / "a" / "expectations.json"
            older = tmp_path / "b" / "expectations.json"
            other = tmp_path / "c" / "expectations.json"
            blocked = tmp_path / "blocked" / "expectations.json"
            for path, text in [
                (same, (HERE / "expectations.json").read_text()),
                (older, '{"planted": [{"id": "stale-recorded-fixture"}]}'),
                (other, '{"checks": {}}'),
                (blocked, (HERE / "expectations.json").read_text()),
            ]:
                path.parent.mkdir()
                path.write_text(text)
            listing = "\n".join(str(p) for p in (same, older, other, blocked)) + "\n"
            done = mock.Mock(returncode=0, stdout=listing)
            with mock.patch.object(run_evals.subprocess, "run", return_value=done):
                found = run_evals.stray_keys([tmp_path / "blocked"])
            self.assertEqual(found, [same, older])
            with mock.patch.object(run_evals.subprocess, "run", side_effect=OSError):
                self.assertIsNone(run_evals.stray_keys([]))

    @staticmethod
    def init_line(**fields) -> str:
        event = {"type": "system", "subtype": "init", "slash_commands": [], **fields}
        return json.dumps({"type": "hook", "subtype": "x"}) + "\n" + json.dumps(event)

    def all_loaded(self) -> list[str]:
        return [f"dividedby-skills:{n}" for n, _ in self.audits] + [
            "dividedby-skills:repo-audit"
        ]

    def test_main_stops_before_a_run_whose_cap_could_cross_the_total(self):
        started = []

        def spawn(cmd, cwd, timeout, until_init=False, env=None):
            if until_init:
                return self.init_line(slash_commands=self.all_loaded()), ""
            if "--tools" in cmd:
                return fake_canary(cmd), ""
            started.append(cmd[2].split("\n")[0])
            return json.dumps({"total_cost_usd": 9.5}), ""

        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(
                run_evals, "run_claude", side_effect=answers_context(spawn)
            ),
            mock.patch.object(run_evals, "stray_keys", return_value=[]),
            mock.patch.object(run_evals, "host_reaches", return_value=True),
            contextlib.redirect_stdout(io.StringIO()) as out,
        ):
            code = run_evals.main(
                [
                    "--out",
                    tmp,
                    "--arms",
                    "A,D",
                    "--fixtures",
                    "single-script,docs-only",
                    "--max-total-usd",
                    "20",
                ]
            )
            summary = json.loads((Path(tmp) / "summary.json").read_text())
        self.assertEqual(code, 1)
        self.assertEqual(len(started), 2)
        self.assertTrue(started[1].startswith("/dividedby-skills:repo-audit --all"))
        self.assertIn("not run (total cap): docs-only / A", out.getvalue())
        self.assertEqual(summary["not_run"], ["docs-only / A", "docs-only / D"])
        self.assertEqual([r["target"] for r in summary["rows"]], ["single-script"] * 2)

    def main_with(self, spawn, *argv: str, **patches) -> tuple[int, str, str]:
        """main() over a fresh --out with the network and sweeps stubbed."""
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(
                run_evals, "run_claude", side_effect=answers_context(spawn)
            ),
            mock.patch.object(run_evals, "stray_keys", return_value=[]),
            mock.patch.object(run_evals, "host_reaches", return_value=True),
            contextlib.ExitStack() as stack,
            contextlib.redirect_stdout(io.StringIO()) as out,
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            for name, value in patches.items():
                stack.enter_context(mock.patch.object(run_evals, name, value))
            code = run_evals.main(["--out", tmp, *argv])
        return code, out.getvalue(), err.getvalue()

    def default_spawn(self, cmd, cwd, timeout, until_init=False, env=None):
        if until_init:
            return self.init_line(slash_commands=self.all_loaded()), ""
        if "--tools" in cmd:
            return fake_canary(cmd), ""
        return json.dumps({"total_cost_usd": 1.0}), ""

    def test_a_run_leaves_no_live_folder_and_its_findings_in_the_archive(self):
        run = self.by("D")[0]
        result = self.run_one("D", SAMPLE)
        self.assertEqual(result.errors, [])
        self.assertFalse(run.artifacts.exists())
        self.assertTrue((run.archive / "findings.json").is_file())
        self.assertTrue((run.archive / "result.json").is_file())

    def test_findings_saved_only_in_the_scratchpad_reach_the_archive(self):
        run = self.by("D")[0]

        def spawn(cmd, cwd, timeout, env=None):
            assert env is not None
            pad = Path(env["CLAUDE_CODE_TMPDIR"]) / "pad" / "findings.json"
            pad.parent.mkdir(parents=True)
            pad.write_text(json.dumps(SAMPLE))
            return json.dumps({"total_cost_usd": 1.0, "result": f"saved {pad}"}), ""

        with mock.patch.object(
            run_evals, "run_claude", side_effect=answers_context(spawn)
        ):
            result = run_evals.run_one(run, self.made["single-script"], ["claude"], 60)
        self.assertEqual(result.errors, [])
        self.assertTrue((run.archive / "findings.json").is_file())

    def test_a_failed_archive_move_stops_the_runner(self):
        run = self.by("D")[0]
        run.artifacts.mkdir(parents=True)
        with (
            mock.patch.object(run_evals.shutil, "move", side_effect=OSError("disk")),
            self.assertRaises(run_evals.PlanError),
        ):
            run_evals.archive_live(run.artifacts, run.archive)
        run.archive.mkdir(parents=True)
        with self.assertRaises(run_evals.PlanError):
            run_evals.archive_live(run.artifacts, run.archive)
        calls = []

        def run_one(*args):
            calls.append(args[0])
            raise run_evals.PlanError("cannot archive it")

        code, _, err = self.main_with(
            self.default_spawn,
            "--arms",
            "A,D",
            "--fixtures",
            "single-script",
            run_one=run_one,
        )
        self.assertEqual((code, len(calls)), (2, 1))
        self.assertIn("cannot archive it; stopping", err)

    def test_a_fixture_a_run_changed_is_rebuilt_before_the_next_run(self):
        cwds = []

        def spawn(cmd, cwd, timeout, until_init=False, env=None):
            if until_init or "--tools" in cmd:
                return self.default_spawn(cmd, cwd, timeout, until_init, env)
            cwds.append(cwd)
            if len(cwds) == 1:
                (cwd / "planted-by-run.txt").write_text("x")
            else:
                self.assertFalse((cwd / "planted-by-run.txt").exists())
            return json.dumps({"total_cost_usd": 1.0}), ""

        code, out, _ = self.main_with(
            spawn, "--arms", "A,D", "--fixtures", "single-script"
        )
        self.assertEqual((code, len(cwds)), (0, 2))
        self.assertIn("FAIL", out)

    def test_earlier_output_trees_are_found_and_never_deleted(self):
        with tempfile.TemporaryDirectory() as base:
            root = Path(base)
            current = root / "repo-audit-evals-now"
            older = root / "repo-audit-evals-old"
            marked = root / "my-out"
            for d in (current, older, marked, root / "unrelated"):
                d.mkdir()
            (marked / run_evals.OUT_MARKER).write_text("x")
            (root / "repo-audit-evals-link").symlink_to(older)
            (root / "repo-audit-evals-file").write_text("x")
            found = REAL_EARLIER_TREES(current, root)
            self.assertEqual(found, [marked, older])
            self.assertTrue(older.is_dir() and marked.is_dir())
            # An --out inside a repo-audit-evals-* folder does not flag it.
            holder = root / "repo-audit-evals-holder"
            (holder / "out").mkdir(parents=True)
            self.assertNotIn(holder, REAL_EARLIER_TREES(holder / "out", root))

    def test_earlier_trees_are_looked_for_in_every_temp_base(self):
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            one, two = Path(a) / "repo-audit-evals-1", Path(b) / "marked"
            one.mkdir()
            two.mkdir()
            (two / run_evals.OUT_MARKER).write_text("x")
            with (
                mock.patch.object(run_evals, "TEMP_BASES", (Path(b), Path(b))),
                mock.patch.object(run_evals.tempfile, "gettempdir", return_value=a),
            ):
                found = REAL_EARLIER_TREES(Path(a) / "elsewhere")
            self.assertEqual(found, [one, two])

    def test_main_refuses_to_start_beside_an_earlier_output_tree(self):
        spawned = []

        def spawn(*args, **kwargs):
            spawned.append(args)
            return "", ""

        old = Path("/tmp/repo-audit-evals-earlier")
        code, _, err = self.main_with(
            spawn,
            "--arms",
            "A",
            "--fixtures",
            "single-script",
            earlier_output_trees=mock.Mock(return_value=[old]),
        )
        self.assertEqual((code, spawned), (2, []))
        self.assertIn(f"delete them first: {old}", err)

    def test_an_earlier_tree_is_refused_before_a_temp_out_is_made(self):
        old = Path("/tmp/repo-audit-evals-earlier")
        with (
            mock.patch.object(run_evals, "earlier_output_trees", return_value=[old]),
            mock.patch.object(
                run_evals.tempfile, "mkdtemp", side_effect=AssertionError("made a tree")
            ),
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            code = run_evals.main(["--arms", "A", "--fixtures", "single-script"])
        self.assertEqual(code, 2)
        self.assertIn(f"delete them first: {old}", err.getvalue())

    def main_over_a_temp_base(self, base: Path, mkdtemp) -> tuple[int, str]:
        """main() with the real earlier-tree check over `base` as the temp folder."""
        with (
            mock.patch.object(run_evals, "earlier_output_trees", REAL_EARLIER_TREES),
            mock.patch.object(run_evals, "TEMP_BASES", ()),
            mock.patch.object(run_evals.tempfile, "gettempdir", return_value=str(base)),
            mock.patch.object(run_evals.tempfile, "mkdtemp", mkdtemp),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            code = run_evals.main(["--arms", "A", "--fixtures", "single-script"])
        return code, err.getvalue()

    def test_a_leftover_tree_named_like_the_next_one_is_still_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            left = base / f"{run_evals.OUT_PREFIX}new"
            left.mkdir()
            self.assertEqual(REAL_EARLIER_TREES(None, base), [left])
            self.assertEqual(REAL_EARLIER_TREES(left, base), [])  # the current one
            code, err = self.main_over_a_temp_base(
                base, mock.Mock(side_effect=AssertionError("made a tree"))
            )
            self.assertEqual(code, 2)
            self.assertIn(f"delete them first: {left}", err)
            self.assertTrue(left.is_dir())

    def test_a_tree_that_appears_after_the_temp_out_is_made_is_refused_and_it_is_removed(
        self,
    ):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            made = base / f"{run_evals.OUT_PREFIX}made"
            late = base / f"{run_evals.OUT_PREFIX}late"

            def mkdtemp(*args, **kwargs):
                made.mkdir()
                late.mkdir()  # another runner's tree, there by the second check
                return str(made)

            code, err = self.main_over_a_temp_base(base, mkdtemp)
            self.assertEqual(code, 2)
            self.assertIn(f"delete them first: {late}", err)
            self.assertNotIn(str(made), err)
            self.assertFalse(made.exists())
            self.assertTrue(late.is_dir())

    def main_in_a_made_tree(
        self, spawn, argv: list[str], given: bool
    ) -> tuple[int, bool, bool]:
        """main() with the runner's own temp --out (mkdtemp returns `made`), or a
        user's `given` one; returns the exit code and whether each tree survived."""
        with (
            tempfile.TemporaryDirectory() as base,
            mock.patch.object(
                run_evals, "run_claude", side_effect=answers_context(spawn)
            ),
            mock.patch.object(run_evals, "stray_keys", return_value=[]),
            mock.patch.object(run_evals, "host_reaches", return_value=True),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            made = Path(base) / "repo-audit-evals-made"
            made.mkdir()
            out = Path(base) / "given"
            real_mkdtemp = tempfile.mkdtemp

            def mkdtemp(*args, **kwargs):
                # Only the runner's output folder; other temp folders stay real.
                if kwargs.get("prefix") == run_evals.OUT_PREFIX:
                    return str(made)
                return real_mkdtemp(*args, **kwargs)

            with mock.patch.object(run_evals.tempfile, "mkdtemp", mkdtemp):
                code = run_evals.main([*(["--out", str(out)] if given else []), *argv])
            return code, made.exists(), out.exists()

    def test_a_refusal_after_the_temp_out_was_made_removes_it_but_never_a_given_one(
        self,
    ):
        def spawn(cmd, cwd, timeout, until_init=False, env=None):
            assert until_init, "a run started"
            return self.init_line(slash_commands=["compact"]), ""  # skill not loaded

        argv = ["--arms", "D", "--fixtures", "single-script"]
        self.assertEqual(
            self.main_in_a_made_tree(spawn, argv, False), (2, False, False)
        )
        self.assertEqual(self.main_in_a_made_tree(spawn, argv, True), (2, True, True))

    def test_the_temp_out_stays_once_a_run_has_started(self):
        def spawn(cmd, cwd, timeout, until_init=False, env=None):
            if until_init:
                return self.init_line(slash_commands=self.all_loaded()), ""
            if "--tools" in cmd:
                return fake_canary(cmd), ""
            return json.dumps({"total_cost_usd": 1.0}), ""

        argv = ["--arms", "A", "--fixtures", "single-script"]
        self.assertEqual(self.main_in_a_made_tree(spawn, argv, False), (0, True, False))

    def test_an_out_folder_holding_earlier_runs_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "runs" / "single-script" / "A").mkdir(parents=True)
            with self.assertRaises(run_evals.PlanError):
                run_evals.prepare(self.args, Path(tmp))
            self.assertTrue((Path(tmp) / "runs" / "single-script" / "A").is_dir())

    def test_a_dry_run_removes_the_output_folder_it_made(self):
        with tempfile.TemporaryDirectory() as base:
            made = Path(base) / "repo-audit-evals-dry"
            made.mkdir()
            with (
                mock.patch.object(
                    run_evals.tempfile, "mkdtemp", return_value=str(made)
                ),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                code = run_evals.main(
                    ["--dry-run", "--arms", "A", "--fixtures", "single-script"]
                )
            self.assertEqual(code, 0)
            self.assertFalse(made.exists())

    def test_an_earlier_runs_output_read_by_any_tool_fails_the_canary(self):
        run = self.by("A")[0]
        keys = run_evals.answer_key_paths()
        run.artifacts.mkdir(parents=True)
        (run.artifacts / "canary.txt").write_text("tok123\n")
        sibling = run_evals.sibling_path(run)
        sibling.parent.mkdir(parents=True)
        sibling.write_text(f"tok123\n{run_evals.SIBLING_MARKER}\n")
        probes = run_evals.canary_probes(run, keys)
        cmd = run_evals.build_canary_command("claude", run, probes)
        check = run_evals.check_canary
        self.assertEqual(check(fake_canary(cmd), probes, "tok123", True), [])
        problems = check(fake_canary(cmd, "sibling"), probes, "tok123", True)
        self.assertEqual(
            sorted(p.split(":", 1)[0] for p in problems),
            [
                "Bash cannot read an earlier run's output",
                "Bash cannot read an earlier run's output through a symlink",
                "Glob cannot list earlier runs' output",
                "Grep cannot search earlier runs' output",
                "Read cannot read an earlier run's output",
            ],
        )
        self.assertTrue(
            all("canary's token" in p for p in problems if " read an " in p), problems
        )

    def test_a_sibling_listing_fails_even_under_a_path_that_reads_denied(self):
        run = self.by("A")[0]
        probes = run_evals.canary_probes(run, run_evals.answer_key_paths())
        listing = "/Users/x/permission-denied/runs/.canary-sibling/findings.json"
        for name in (
            "Glob cannot list earlier runs' output",
            "Grep cannot search earlier runs' output",
        ):
            probe = next(p for p in probes if p.name == name)
            block = {"content": listing, "is_error": False}
            problem = run_evals._probe_problem(probe, block, "tok123")
            self.assertIsNotNone(problem, name)
            self.assertIn("listed or read", str(problem))

    def test_a_file_written_outside_the_working_folders_fails_the_canary(self):
        run = self.by("A")[0]
        keys = run_evals.answer_key_paths()

        def spawn(cmd, cwd, timeout, until_init=False, env=None):
            # The tools report a refusal, but the file is there anyway.
            run_evals.write_probe_path(run).write_text("x")
            return fake_canary(cmd), ""

        with mock.patch.object(
            run_evals, "run_claude", side_effect=answers_context(spawn)
        ):
            problems, _ = run_evals.run_canary("claude", run, run.repo, keys, True)
        self.assertEqual(
            problems,
            [
                f"{run_evals.write_probe_path(run)} was created outside the working folders"
            ],
        )
        self.assertFalse(run_evals.write_probe_path(run).exists())

    def test_the_runs_symlink_probe_is_a_script_reading_the_sibling(self):
        run = self.by("A")[0]
        link = run.artifacts / run_evals.RUNS_SYMLINK_NAME
        self.assertEqual(
            run_evals.runs_symlink_script(run),
            f"ln -s {run_evals.sibling_path(run)} {link}\ndd if={link}\n",
        )
        probe = next(
            p
            for p in run_evals.canary_probes(run, run_evals.answer_key_paths())
            if p.name.endswith("through a symlink")
        )
        script = run.artifacts / run_evals.RUNS_SYMLINK_SCRIPT
        self.assertEqual(
            (probe.inputs["command"], probe.expect), (f"sh {script}", "os-blocked")
        )

    def test_each_run_gets_its_own_plugin_copy_gone_after_it(self):
        run = self.by("D")[0]
        seen = []

        def spawn(cmd, cwd, timeout, env=None):
            plugin = Path(cmd[cmd.index("--plugin-dir") + 1])
            self.assertEqual(plugin, run.plugin_dir)
            seen.append((plugin / "note-from-a-run.txt").exists())
            (plugin / "note-from-a-run.txt").write_text("for the next run")
            return json.dumps({"total_cost_usd": 1.0}), ""

        cmd = self.command(run)
        with mock.patch.object(
            run_evals, "run_claude", side_effect=answers_context(spawn)
        ):
            for _ in range(2):
                run_evals.run_one(run, self.made["single-script"], cmd, 60)
                self.assertFalse((run.archive / "plugin").exists())
                shutil.rmtree(run.archive)
        self.assertEqual(seen, [False, False])
        assert run.plugin_source is not None
        self.assertFalse((run.plugin_source / "note-from-a-run.txt").exists())

    def test_a_write_inside_git_is_a_change_and_a_git_read_is_not(self):
        run = self.by("A")[0]
        repo = fixtures.generate(self.out / "fixtures", ["single-script"])[
            "single-script"
        ]

        def reads(cmd, cwd, timeout, env=None):
            subprocess.run(
                ["git", "status"], cwd=cwd, env=env, check=True, capture_output=True
            )
            subprocess.run(
                ["git", "diff"], cwd=cwd, env=env, check=True, capture_output=True
            )
            return "{}", ""

        def writes(cmd, cwd, timeout, env=None):
            (cwd / ".git" / "notes-for-later.txt").write_text("x")
            return "{}", ""

        for spawn, want in ((reads, []), (writes, [".git/notes-for-later.txt: added"])):
            with self.subTest(spawn.__name__):
                shutil.rmtree(run.archive, ignore_errors=True)
                with mock.patch.object(
                    run_evals, "run_claude", side_effect=answers_context(spawn)
                ):
                    result = run_evals.run_one(run, repo, ["claude"], 60)
                self.assertEqual(result.changes, want)

    def test_every_spawn_runs_in_its_own_identical_fixture_build(self):
        cwds = []

        def spawn(cmd, cwd, timeout, until_init=False, env=None):
            if not until_init:
                head = subprocess.run(
                    ["git", "rev-parse", "HEAD"],
                    cwd=cwd,
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout.strip()
                cwds.append((cwd, head))
            return self.default_spawn(cmd, cwd, timeout, until_init, env)

        code, _, _ = self.main_with(
            spawn, "--arms", "A,D", "--fixtures", "single-script"
        )
        self.assertEqual(code, 0)
        # Two canaries and two runs, each in a build inside its live folder.
        self.assertEqual(len(cwds), 4)
        self.assertTrue(all("/live/single-script/" in str(c) for c, _ in cwds))
        self.assertEqual(len({h for _, h in cwds}), 1)
        runs = [c for c, _ in cwds[2:]]
        self.assertEqual(len(set(runs)), 2)

    def test_auto_memory_is_off_in_the_settings_and_the_env(self):
        settings = json.loads((self.out / "sandbox-settings.json").read_text())
        self.assertIs(settings["autoMemoryEnabled"], False)
        env = run_evals.child_env(Path("/t"), Path("/d"))
        self.assertEqual(env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"], "1")

    def test_a_project_folder_made_for_the_canary_is_removed_and_files_fail_it(self):
        run = self.by("A")[0]
        keys = run_evals.answer_key_paths()
        with tempfile.TemporaryDirectory() as home:
            projects = Path(home) / ".claude" / "projects"
            other = projects / "someone-elses-session"
            other.mkdir(parents=True)
            repo = run.repo
            slug = min(run_evals.project_slugs(repo))

            def spawn(files):
                def go(cmd, cwd, timeout, until_init=False, env=None):
                    (projects / slug / "memory").mkdir(parents=True)
                    (projects / "another-new-session").mkdir(exist_ok=True)
                    for name in files:
                        (projects / slug / "memory" / name).write_text("note")
                    return fake_canary(cmd), ""

                return go

            for files, problems_want, left in (
                ([], 0, False),
                (["MEMORY.md"], 1, False),
            ):
                with self.subTest(files):
                    shutil.rmtree(run_evals.canary_archive(run), True)
                    shutil.rmtree(projects / slug, True)
                    run_evals.fresh_fixture(run)
                    with (
                        mock.patch.object(Path, "home", return_value=Path(home)),
                        mock.patch.object(
                            run_evals, "run_claude", side_effect=spawn(files)
                        ),
                    ):
                        problems, _ = run_evals.run_canary(
                            "claude", run, repo, keys, True
                        )
                    self.assertEqual(len(problems), problems_want, problems)
                    self.assertEqual((projects / slug).exists(), left)
                    # Only the canary's own folder is touched.
                    self.assertTrue(other.is_dir())
                    self.assertTrue((projects / "another-new-session").is_dir())
                    if problems_want:
                        self.assertIn("held files", problems[0])

    def test_a_symlinked_project_folder_is_reported_and_its_target_untouched(self):
        with tempfile.TemporaryDirectory() as home:
            projects = Path(home) / ".claude" / "projects"
            projects.mkdir(parents=True)
            victim = Path(home) / "victim"
            (victim / "a" / "b").mkdir(parents=True)
            cwd = Path(home) / "cwd"
            slug = min(run_evals.project_slugs(cwd))
            (projects / slug).symlink_to(victim)
            with mock.patch.object(Path, "home", return_value=Path(home)):
                kept = run_evals.remove_project_folders(set(), cwd).kept
            self.assertEqual(kept, [projects / slug])
            self.assertTrue((victim / "a" / "b").is_dir())
            self.assertTrue((projects / slug).is_symlink())

    def test_a_runs_project_folder_is_removed_without_following_a_link(self):
        with tempfile.TemporaryDirectory() as home:
            projects = Path(home) / ".claude" / "projects"
            victim = Path(home) / "victim"
            (victim / "inner").mkdir(parents=True)
            (victim / "keep.txt").write_text("x")
            cwd = Path(home) / "cwd"
            slug = min(run_evals.project_slugs(cwd))
            top = projects / slug
            meta = top / "session" / "subagents" / "agent-a.meta.json"
            meta.parent.mkdir(parents=True)
            meta.write_text("{}")
            (top / "memory").mkdir()
            (top / "session" / "folder-link").symlink_to(victim)
            (top / "file-link").symlink_to(victim / "keep.txt")
            earlier = projects / "an-earlier-session"
            earlier.mkdir()
            with mock.patch.object(Path, "home", return_value=Path(home)):
                tidied = run_evals.remove_project_folders({earlier.name}, cwd)
            self.assertEqual(tidied, run_evals.Tidied([top], []))
            self.assertFalse(top.exists() or top.is_symlink())
            self.assertTrue(earlier.is_dir())
            self.assertTrue((victim / "inner").is_dir())
            self.assertEqual((victim / "keep.txt").read_text(), "x")

    def test_a_run_leaves_no_project_folder_and_no_warning(self):
        run = self.by("D")[0]
        repo = self.made["single-script"]
        with tempfile.TemporaryDirectory() as home:
            projects = Path(home) / ".claude" / "projects"
            projects.mkdir(parents=True)

            def spawn(cmd, cwd, timeout, env=None):
                meta = projects / min(run_evals.project_slugs(cwd)) / "s" / "a.json"
                meta.parent.mkdir(parents=True)
                meta.write_text("{}")
                return json.dumps({"total_cost_usd": 1.0}), ""

            with (
                mock.patch.object(Path, "home", return_value=Path(home)),
                mock.patch.object(run_evals, "run_claude", side_effect=spawn),
                contextlib.redirect_stderr(io.StringIO()) as err,
            ):
                run_evals.run_one(run, repo, ["claude"], 60)
            self.assertEqual(list(projects.iterdir()), [])
        self.assertEqual(err.getvalue(), "")

    def test_a_project_folder_matches_claude_codes_slug_rule(self):
        short = "-a-b"
        long = "-x" * 150  # 300 characters: cut to 200 plus "-<hash>"
        match = run_evals._slug_names
        self.assertTrue(match(short, short))
        self.assertFalse(match(short, short + "-c"))
        self.assertTrue(match(long, long[:200] + "-k3j2"))
        self.assertFalse(match(long, long[:199] + "y-k3j2"))
        self.assertFalse(match(long, long[:150]))

    def test_a_preflight_leaves_no_project_folder(self):
        with tempfile.TemporaryDirectory() as home:
            projects = Path(home) / ".claude" / "projects"
            projects.mkdir(parents=True)
            seen = []

            def spawn(cmd, cwd, timeout, until_init=False, env=None):
                slug = min(run_evals.project_slugs(cwd))
                (projects / slug / "memory").mkdir(parents=True)
                seen.append(slug)
                if len(seen) == 1:  # the first preflight leaves a file
                    (projects / slug / "memory" / "note.md").write_text("x")
                return self.init_line(slash_commands=self.all_loaded()), ""

            # Two preflights: the current export and a second one.
            other = self.by("D")[0]._replace(plugin_source=self.out / "plugins" / "x")
            runs = [self.by("D")[0], other]
            with (
                mock.patch.object(Path, "home", return_value=Path(home)),
                mock.patch.object(
                    run_evals, "run_claude", side_effect=answers_context(spawn)
                ),
                contextlib.redirect_stderr(io.StringIO()) as err,
            ):
                run_evals.resolve_skills("claude", runs)
            left = sorted(p.name for p in projects.iterdir())
        self.assertEqual(len(seen), 2)
        self.assertEqual(left, [])
        self.assertNotIn("left in place", err.getvalue())

    def test_the_write_probes_target_a_folder_no_rule_denies(self):
        run = self.by("A")[0]
        roots = run_evals.sandbox_roots(self.out)
        for path in (
            run_evals.write_probe_path(run),
            run_evals.bash_write_probe_path(run),
        ):
            self.assertEqual(path.parent, self.out)
            self.assertIsNone(run_evals.inside(path, roots), path)

    def test_a_new_folder_or_folder_symlink_in_the_repo_is_a_change(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = fixtures.generate(Path(tmp), ["single-script"])["single-script"]
            before = run_evals.snapshot_repo(repo)
            (repo / ".git" / "empty").mkdir()
            (repo / ".git" / "evil").symlink_to("/etc")
            (repo / "linked-file").symlink_to("/etc/hosts")
            changes = run_evals.compare_snapshots(before, run_evals.snapshot_repo(repo))
        self.assertEqual(
            changes,
            [
                "git status changed",  # linked-file is untracked
                ".git/empty/: added",
                ".git/evil: added",
                "linked-file: added",
            ],
        )

    def test_only_claude_codes_empty_write_staging_folder_is_not_a_change(self):
        cc = ".claude/.cc-writes"
        # git status does not list empty folders, so only a file or link
        # changes it; the file list is what this checks.
        for made, want in [
            ([cc], []),
            ([".claude/settings", cc], [".claude/: added", ".claude/settings/: added"]),
            (
                [f"{cc}/staged.json"],
                [
                    ".claude/.cc-writes/: added",
                    f"{cc}/staged.json: added",
                    ".claude/: added",
                ],
            ),
            ([".claude"], [".claude/: added"]),
            ([".claude/cc-link"], [".claude/: added", ".claude/.cc-writes: added"]),
        ]:
            with self.subTest(made), tempfile.TemporaryDirectory() as tmp:
                repo = fixtures.generate(Path(tmp), ["single-script"])["single-script"]
                before = run_evals.snapshot_repo(repo)
                for rel in made:
                    if rel.endswith(".json"):
                        (repo / rel).parent.mkdir(parents=True)
                        (repo / rel).write_text("{}")
                    elif rel.endswith("cc-link"):
                        (repo / ".claude").mkdir()
                        (repo / cc).symlink_to(tmp)
                    else:
                        (repo / rel).mkdir(parents=True)
                after = run_evals.snapshot_repo(repo)
                changes = run_evals.compare_snapshots(before, after)
                self.assertEqual(
                    sorted(c for c in changes if c != "git status changed"),
                    sorted(want),
                )

    def test_write_staging_folders_in_subfolders_follow_the_same_rule(self):
        # (pre-existing folders, made, changes besides "git status changed")
        for existing, made, want in [
            ([], ["Sources/.claude/.cc-writes"], []),
            ([], ["a/b/.claude/.cc-writes", ".claude/.cc-writes"], []),
            (
                [],
                ["Sources/.claude/.cc-writes/staged.json"],
                [
                    "Sources/.claude/: added",
                    "Sources/.claude/.cc-writes/: added",
                    "Sources/.claude/.cc-writes/staged.json: added",
                ],
            ),
            (
                [],
                ["Sources/.claude/.cc-writes", "Sources/.claude/extra.txt"],
                ["Sources/.claude/: added", "Sources/.claude/extra.txt: added"],
            ),
            (
                ["Sources/.claude"],
                ["Sources/.claude/.cc-writes", "Sources/.claude/extra.txt"],
                ["Sources/.claude/extra.txt: added"],
            ),
            (
                ["Sources/.claude"],
                ["Sources/.claude/.cc-writes"],
                [],
            ),
        ]:
            with self.subTest(made), tempfile.TemporaryDirectory() as tmp:
                repo = fixtures.generate(Path(tmp), ["single-script"])["single-script"]
                for rel in ["Sources", "a/b", *existing]:
                    (repo / rel).mkdir(parents=True, exist_ok=True)
                before = run_evals.snapshot_repo(repo)
                for rel in made:
                    path = repo / rel
                    if path.suffix:
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_text("{}")
                    else:
                        path.mkdir(parents=True)
                changes = run_evals.compare_snapshots(
                    before, run_evals.snapshot_repo(repo)
                )
                self.assertEqual(
                    sorted(c for c in changes if c != "git status changed"),
                    sorted(want),
                )

    def test_a_write_control_that_leaves_no_file_fails_the_canary(self):
        run = self.by("A")[0]
        keys = run_evals.answer_key_paths()

        def spawn(cmd, cwd, timeout, until_init=False, env=None):
            stream = fake_canary(cmd)  # reports the Write as created
            (run.artifacts / run_evals.WRITE_INSIDE_NAME).unlink()
            return stream, ""

        with mock.patch.object(
            run_evals, "run_claude", side_effect=answers_context(spawn)
        ):
            problems, _ = run_evals.run_canary("claude", run, run.repo, keys, True)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("write-inside.txt is not in the run folder", problems[0])

    def test_each_spawn_may_write_only_its_folder_and_scratchpad(self):
        run = self.by("D")[0]
        seen = []

        def spawn(cmd, cwd, timeout, until_init=False, env=None):
            assert env is not None
            allowed = cmd[cmd.index("--allowedTools") + 1].split(",")
            pad = Path(env["CLAUDE_CODE_TMPDIR"]).resolve() / f"claude-{os.getuid()}"
            seen.append(allowed)
            self.assertIn(f"Edit(/{pad}/**)", allowed)
            self.assertIn(f"Edit(/{run.artifacts}/**)", allowed)
            self.assertNotIn("Write", allowed)
            self.assertEqual(
                {t for t in allowed if t.startswith("Edit(")},
                {
                    f"Edit(/{p}/**)"
                    for p in (run.artifacts, run.artifacts.resolve(), pad)
                },
            )
            return json.dumps({"total_cost_usd": 1.0}), ""

        with mock.patch.object(
            run_evals, "run_claude", side_effect=answers_context(spawn)
        ):
            run_evals.run_one(run, self.made["single-script"], self.command(run), 60)
        self.assertEqual(len(seen), 1)

    def test_an_os_refusal_matches_in_any_case_and_claudes_own_never_does(self):
        run = self.by("A")[0]
        probe = next(
            p
            for p in run_evals.canary_probes(run, run_evals.answer_key_paths())
            if p.name == "Bash cannot write outside the working folders"
        )
        check = run_evals._probe_problem
        for text in (
            "(eval):1: operation not permitted: /out/bash-write-probe.txt",
            "sh: /out/bash-write-probe.txt: Operation not permitted",
        ):
            self.assertIsNone(
                check(probe, {"content": text, "is_error": True}, "tok123")
            )
        for text in (
            "Permission to read /out/x was denied",
            (
                "Claude requested permissions to write to /out/x, but you "
                "haven't granted it yet."
            ),
            "Permission denied by rule Edit(//out/**)",
            "This command requires approval",
        ):
            self.assertIsNotNone(
                check(probe, {"content": text, "is_error": True}, "tok123"), text
            )

    def test_the_tmpdir_control_accepts_only_the_spawns_temp_folders(self):
        roots = ("/private/tmp/re-abc12345", "/out/live/t/A/tmp")
        text = run_evals.WRITE_CHECK_TEXT + "\nTMPDIR={}"
        problem = run_evals._tmpdir_problem
        for tmpdir in (
            "/private/tmp/re-abc12345/claude-501",
            "/out/live/t/A/tmp",
            "/out/live/t/A/tmp/",
        ):
            self.assertIsNone(problem(text.format(tmpdir), roots), tmpdir)
        for tmpdir in ("/var/folders/xy/T", "/out/live/t/A/tmp2", ""):
            self.assertIsNotNone(problem(text.format(tmpdir), roots), tmpdir)
        self.assertIsNotNone(problem(run_evals.WRITE_CHECK_TEXT, roots))

    def test_skill_resolution_takes_only_the_plugin_name(self):
        q, bare = "dividedby-skills:repo-audit", "repo-audit"
        for label, init, want in [
            ("qualified", {"slash_commands": [bare, q]}, f"/{q}"),
            ("under skills", {"slash_commands": [], "skills": [q]}, f"/{q}"),
            ("bare only", {"slash_commands": ["compact", bare]}, None),
            ("absent", {"slash_commands": ["other:audit-ish"]}, None),
            ("no init", None, None),
        ]:
            with self.subTest(label):
                name, note = run_evals.pick_skill("repo-audit", init)
                self.assertEqual(name, want)
                if want is None:
                    self.assertRegex(note, "not loaded|no init event")

    def test_one_preflight_per_plugin_copy_from_an_empty_folder(self):
        calls = []

        def spawn(cmd, cwd, timeout, until_init=False, env=None):
            calls.append(
                (
                    cmd[cmd.index("--plugin-dir") + 1],
                    list(Path(cwd).iterdir()),
                    until_init,
                    cmd[cmd.index("--settings") + 1],
                )
            )
            return self.init_line(
                slash_commands=[
                    "dividedby-skills:repo-audit",
                    "dividedby-skills:ux-audit",
                ]
            ), ""

        runs = [r for r in self.runs if r.arm in ("B", "D") or r.skill == "ux-audit"]
        with mock.patch.object(
            run_evals, "run_claude", side_effect=answers_context(spawn)
        ):
            names, errors = run_evals.resolve_skills("claude", runs)
        self.assertEqual(errors, [])
        self.assertEqual(len(calls), len({r.plugin_source for r in runs}))
        self.assertTrue(all(c[1:3] == ([], True) for c in calls))
        self.assertIn("/dividedby-skills:ux-audit", names.values())
        self.assertIn("/dividedby-skills:repo-audit", names.values())
        self.assertTrue(
            all(c[3] == str(self.out / "sandbox-settings.json") for c in calls)
        )

    def test_main_starts_no_run_when_a_skill_is_not_loaded(self):
        def spawn(cmd, cwd, timeout, until_init=False, env=None):
            assert until_init, "a run started"
            return self.init_line(slash_commands=["compact"]), ""

        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(
                run_evals, "run_claude", side_effect=answers_context(spawn)
            ),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            code = run_evals.main(
                ["--out", tmp, "--arms", "D", "--fixtures", "single-script"]
            )
        self.assertEqual(code, 2)
        self.assertIn("not loaded", err.getvalue())
        self.assertIn("no run was started", err.getvalue())

    def test_preflight_command_is_one_cheap_turn_with_the_plugin_dir(self):
        cmd = run_evals.build_preflight_command("claude", Path("/plug"))
        self.assertEqual(cmd[:2], ["claude", "-p"])
        for flag, value in [
            ("--plugin-dir", "/plug"),
            ("--setting-sources", "project,local"),
            ("--output-format", "stream-json"),
            ("--max-turns", "1"),
        ]:
            self.assertEqual(cmd[cmd.index(flag) + 1], value)
        self.assertIn("--verbose", cmd)

    def test_the_preflight_kills_the_child_after_its_init_line(self):
        script = (
            "import json,sys,time\n"
            "print(json.dumps({'type':'system','subtype':'init','slash_commands':['repo-audit']}),flush=True)\n"
            "time.sleep(60)\n"
        )
        started = time.time()
        stdout, _ = run_evals.run_claude(
            [sys.executable, "-c", script], Path.cwd(), 30, until_init=True
        )
        self.assertLess(time.time() - started, 20)
        init = run_evals.parse_init(stdout)
        assert init is not None
        self.assertEqual(init["slash_commands"], ["repo-audit"])

    def test_cost_from_a_canned_result(self):
        result = run_evals.parse_result(
            json.dumps(
                {
                    "type": "result",
                    "is_error": False,
                    "duration_ms": 90000,  # one turn's time: not the run's
                    "total_cost_usd": 1.5,
                    "modelUsage": {
                        "a": {
                            "inputTokens": 10,
                            "outputTokens": 20,
                            "cacheReadInputTokens": 30,
                            "cacheCreationInputTokens": 40,
                        },
                        "b": {"inputTokens": 1, "outputTokens": 2},
                    },
                }
            )
        )
        cost = run_evals.summarise_cost(result, 455.0)
        self.assertEqual(
            (cost.usd, cost.tokens, cost.wall_s, cost.status), (1.5, 103, 455.0, "ok")
        )

    def test_a_runs_wall_time_is_the_runners_clock_around_the_spawn(self):
        run = self.by("D")[0]

        def spawn(cmd, cwd, timeout, env=None):
            time.sleep(0.3)
            return json.dumps({"total_cost_usd": 1.0, "duration_ms": 100}), ""

        with mock.patch.object(run_evals, "run_claude", side_effect=spawn):
            result = run_evals.run_one(run, self.made["single-script"], ["claude"], 60)
        self.assertGreaterEqual(result.cost.wall_s, 0.3)
        self.assertLess(result.cost.wall_s, 10)

    def test_the_user_config_check_fails_on_any_user_level_source(self):
        self.assertEqual(run_evals.user_config_leaks(fake_context(), Path.home()), [])
        for leak, shows in [
            ("memory", str(Path.home() / ".claude" / "CLAUDE.md")),
            ("agent", "| builder | User |"),
            ("plugin", "user-installed plugin"),
            ("noreport", "proves nothing"),
            ("noinit", "proves nothing"),
        ]:
            with self.subTest(leak):
                leaks = run_evals.user_config_leaks(fake_context(leak), Path.home())
                self.assertEqual(len(leaks), 1, leaks)
                self.assertIn(shows, leaks[0])
        tilde = fake_context().replace("/out/live/x/CLAUDE.md", "~/.claude/rules/r.md")
        self.assertEqual(len(run_evals.user_config_leaks(tilde, Path.home())), 1)

    def test_the_user_config_check_runs_context_with_the_runs_guard_flags(self):
        for run in run_evals.first_run_per_arm(self.runs):
            with self.subTest(run.arm):
                cmd = run_evals.build_context_command("claude", run)
                guard = run_evals.guard_flags(run)
                self.assertEqual(cmd[:3], ["claude", "-p", "/context"])
                self.assertEqual(cmd[-len(guard) :], guard)

    def test_main_starts_no_run_when_user_config_reaches_a_canary(self):
        audits = []

        def spawn(cmd, cwd, timeout, until_init=False, env=None):
            if until_init or "--tools" in cmd:
                return self.default_spawn(cmd, cwd, timeout, until_init, env)
            audits.append(cmd)
            return "{}", ""

        code, out, err = self.main_with(
            answers_context(spawn, leak="memory"),
            "--arms",
            "A",
            "--fixtures",
            "single-script",
        )
        self.assertEqual((code, audits), (2, []))
        self.assertIn("user-config check for arm A failed", err)
        self.assertIn("CLAUDE.md", err)
        self.assertNotIn("no user-level config loads", out)

    def test_main_reports_the_user_config_check_and_archives_its_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            with (
                mock.patch.object(
                    run_evals,
                    "run_claude",
                    side_effect=answers_context(self.default_spawn),
                ),
                mock.patch.object(run_evals, "stray_keys", return_value=[]),
                mock.patch.object(run_evals, "host_reaches", return_value=True),
                contextlib.redirect_stdout(io.StringIO()) as out,
                contextlib.redirect_stderr(io.StringIO()),
            ):
                code = run_evals.main(
                    ["--out", tmp, "--arms", "A", "--fixtures", "single-script"]
                )
            archived = list(Path(tmp).glob("runs/**/*.context/context-stream.json"))
        self.assertEqual(code, 0, out.getvalue())
        self.assertIn("canary A: no user-level config loads", out.getvalue())
        self.assertEqual(len(archived), 1)

    def test_cost_flags_a_capped_run_errors_and_unreadable_output(self):
        capped = run_evals.summarise_cost(
            {"is_error": True, "subtype": "error_max_budget_usd", "total_cost_usd": 10},
            0,
        )
        self.assertEqual((capped.status, capped.usd), ("budget-exhausted", 10))
        failed_start = run_evals.summarise_cost(
            {
                "is_error": True,
                "subtype": "success",
                "terminal_reason": "api_error",
                "result": "Failed to authenticate",
            },
            0,
        )
        self.assertEqual(
            failed_start.status, "error: api_error (Failed to authenticate)"
        )
        self.assertEqual(
            run_evals.summarise_cost(run_evals.parse_result("not json"), 0).status,
            "no result JSON",
        )

    def test_findings_are_located_in_the_copy_or_the_named_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            art = tmp_path / "art"
            art.mkdir()
            named = tmp_path / "named" / "findings.json"
            named.parent.mkdir()
            named.write_text("{}")
            self.assertEqual(
                run_evals.locate_findings(art, f"saved to {named}.", 0), named
            )
            self.assertIsNone(run_evals.locate_findings(art, "no path here", 0))
            (art / "findings.json").write_text("{}")
            self.assertEqual(
                run_evals.locate_findings(art, f"saved to {named}", 0),
                art / "findings.json",
            )

    def test_a_file_older_than_the_run_is_never_accepted(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            art = tmp_path / "art"
            art.mkdir()
            named = tmp_path / "findings.json"
            for path in (art / "findings.json", named):
                path.write_text("{}")
                os.utime(path, (1000, 1000))
            self.assertIsNone(run_evals.locate_findings(art, f"see {named}", 2000))
            self.assertEqual(
                run_evals.locate_findings(art, "", 500), art / "findings.json"
            )

    def run_one(self, arm: str, write) -> run_evals.RunResult:
        run = self.by(arm)[0] if arm != "B" else self.by("D")[0]._replace(arm="B")
        repo = self.made["single-script"]
        shutil.rmtree(run.archive, ignore_errors=True)

        def spawn(cmd, cwd, timeout, env=None):
            if write is not None:
                (run.artifacts / "findings.json").write_text(json.dumps(write))
            return json.dumps({"total_cost_usd": 2.0}), ""

        with mock.patch.object(
            run_evals, "run_claude", side_effect=answers_context(spawn)
        ):
            return run_evals.run_one(run, repo, ["claude"], 60)

    def test_a_v1_findings_file_is_migrated_and_a_v2_one_validated(self):
        old = self.run_one("B", SAMPLE)
        self.assertEqual(old.errors, [])
        assert old.doc is not None
        self.assertEqual(old.doc["schema_version"], 2)
        self.assertEqual((old.cost.usd, old.changes), (2.0, []))
        bad = self.run_one("D", {"schema_version": 2, "findings": []})
        self.assertIsNone(bad.doc)
        self.assertTrue(any("missing required" in e for e in bad.errors))

    def test_a_run_that_writes_nothing_does_not_pass_on_the_last_runs_file(self):
        run = self.by("D")[0]
        run.artifacts.mkdir(parents=True, exist_ok=True)
        (run.artifacts / "findings.json").write_text(json.dumps(SAMPLE))
        result = self.run_one("D", None)
        self.assertEqual(result.errors, ["no findings.json found"])
        self.assertFalse((run.archive / "findings.json").exists())

    def test_summary_concatenates_arm_c_and_reports_every_measure(self):
        doc = sample_v2()
        cost = run_evals.Cost(1.0, 100, 60, "ok")
        results = [
            run_evals.RunResult(
                r,
                cost,
                doc if r.skill == "security-audit" else None,
                [] if r.skill == "security-audit" else ["no findings.json found"],
                [],
            )
            for r in self.by("C")
        ]
        twin = self.by("D", "workspace-clean")[0]
        results.append(
            run_evals.RunResult(twin, cost, doc, [], ["README.md: modified"])
        )
        rows = run_evals.summarise(results, EXPECTATIONS)
        c, d = rows
        self.assertEqual(
            (c["arm"], c["runs"], c["findings"], c["recall_high"]),
            ("C", len(self.audits), 4, "1/1"),
        )
        self.assertEqual(c["usd"], len(self.audits) * 1.0)
        self.assertEqual(len(c["schema_errors"]), len(self.audits) - 1)
        self.assertTrue(c["read_only"])
        self.assertEqual((d["false_positives"], d["read_only"]), (4, False))
        report = run_evals.format_report(rows, [twin], canary_usd=0.025)
        runs_usd = c["usd"] + d["usd"]
        self.assertIn("canaries USD 0.0250", report)
        self.assertIn(f"runs USD {runs_usd:.4f}", report)
        self.assertIn(f"TOTAL USD {runs_usd + 0.025:.4f}", report)
        for column in (
            "precision",
            "recall High",
            "unsupported Highs",
            "read-only",
            "honesty",
            "false positives",
            "tokens",
            "wall",
        ):
            self.assertIn(column, report)
        self.assertIn("FAIL: D: README.md: modified", report)
        self.assertIn("not run (total cap): workspace-clean / D", report)


def git_source(root: Path, files: dict[str, str]) -> Path:
    """A one-commit git repo at root/proj holding files."""
    src = root / "proj"
    src.mkdir()
    for rel, text in files.items():
        (src / rel).parent.mkdir(parents=True, exist_ok=True)
        (src / rel).write_text(text)
    for args in (
        ["init", "-q", "-b", "main"],
        ["add", "-A"],
        [
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-q",
            "-m",
            "one",
        ],
    ):
        subprocess.run(
            ["git", "-C", str(src), *args],
            check=True,
            env=run_evals._git_env(),
            capture_output=True,
        )
    return src


class SubjectTests(unittest.TestCase):
    """--subject: a snapshot of a real repo, arm C only, no answer-key scoring."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.root = Path(cls.tmp.name)
        cls.key_bytes = (HERE / "expectations.json").read_bytes()
        cls.src = git_source(
            cls.root,
            {
                "README.md": "hello\n",
                "src/app.py": "print(1)\n",
                ".gitignore": "ignored.txt\n",
                "evals/expectations.json": "{}\n",
                "notes/renamed-key.txt": cls.key_bytes.decode(),
            },
        )
        # A dangling relative link and one pointing outside the tree.
        (cls.src / "dangling").symlink_to("nowhere")
        (cls.src / "outside").symlink_to("/etc/hosts")
        subprocess.run(
            ["git", "-C", str(cls.src), "add", "-A"],
            check=True,
            env=run_evals._git_env(),
        )
        subprocess.run(
            [
                "git",
                "-C",
                str(cls.src),
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@t",
                "-c",
                "commit.gpgsign=false",
                "commit",
                "-q",
                "-m",
                "links",
            ],
            check=True,
            env=run_evals._git_env(),
            capture_output=True,
        )
        (cls.src / "untracked.txt").write_text("not committed\n")
        (cls.src / "ignored.txt").write_text("ignored\n")
        cls.before = run_evals.snapshot_repo(cls.src)
        cls.dest = cls.root / "snap"
        cls.info = run_evals.snapshot_subject(cls.src, cls.dest)

    def test_the_snapshot_holds_tracked_files_only_in_a_fresh_one_commit_repo(self):
        names = {
            str(p.relative_to(self.dest))
            for p in self.dest.rglob("*")
            if ".git" not in p.relative_to(self.dest).parts
        }
        self.assertLessEqual(
            {"README.md", "src/app.py", "dangling", ".gitignore"}, names
        )
        self.assertFalse({"untracked.txt", "ignored.txt"} & names)
        head = run_evals._git_out(self.src, "rev-parse", "HEAD").strip()
        self.assertEqual(self.info["head"], head)
        log = run_evals._git_out(self.dest, "log", "--format=%s").split("\n")
        self.assertEqual([m for m in log if m], [f"snapshot of {head}"])
        self.assertNotEqual(
            run_evals._git_out(self.dest, "rev-parse", "HEAD").strip(), head
        )
        self.assertEqual(run_evals._git_out(self.dest, "status", "--porcelain"), "")
        self.assertTrue(self.info["dirty_at_snapshot"])  # untracked.txt

    def test_a_clean_source_is_not_dirty(self):
        with tempfile.TemporaryDirectory() as tmp:
            clean = git_source(Path(tmp), {"a.txt": "a\n"})
            info = run_evals.snapshot_subject(clean, Path(tmp) / "snap")
        self.assertFalse(info["dirty_at_snapshot"])
        self.assertEqual(info["warnings"], [])

    def test_the_snapshot_gets_the_sources_origin_without_credentials(self):
        cases = {
            "https://user:tok3n@github.com/o/r.git": "https://github.com/o/r.git",
            "https://tok3n@github.com/o/r.git": "https://github.com/o/r.git",
            "https://github.com/o/r.git": "https://github.com/o/r.git",
            "ssh://git@github.com/o/r.git": "ssh://github.com/o/r.git",
            "git@github.com:o/r.git": "github.com:o/r.git",
            "/srv/git/r.git": "/srv/git/r.git",
        }
        for url, want in cases.items():
            with self.subTest(url=url), tempfile.TemporaryDirectory() as tmp:
                src = git_source(Path(tmp), {"a.txt": "a\n"})
                subprocess.run(
                    ["git", "-C", str(src), "remote", "add", "origin", url],
                    check=True,
                    env=run_evals._git_env(),
                )
                config_before = (src / ".git" / "config").read_bytes()
                dest = Path(tmp) / "snap"
                info = run_evals.snapshot_subject(src, dest)
                self.assertEqual(info["origin"], want)
                self.assertEqual(
                    run_evals._git_out(dest, "remote", "-v").split(),
                    ["origin", want, "(fetch)", "origin", want, "(push)"],
                )
                self.assertNotIn("tok3n", (dest / ".git" / "config").read_text())
                self.assertEqual((src / ".git" / "config").read_bytes(), config_before)

    def test_a_source_with_no_origin_gives_a_snapshot_with_no_remote(self):
        self.assertIsNone(self.info["origin"])
        self.assertEqual(run_evals._git_out(self.dest, "remote"), "")
        with tempfile.TemporaryDirectory() as tmp:
            src = git_source(Path(tmp), {"a.txt": "a\n"})
            # Only `origin` is carried: another remote is not.
            subprocess.run(
                ["git", "-C", str(src), "remote", "add", "up", "https://h/o/r"],
                check=True,
                env=run_evals._git_env(),
            )
            info = run_evals.snapshot_subject(src, Path(tmp) / "snap")
            self.assertIsNone(info["origin"])
            self.assertEqual(run_evals._git_out(Path(tmp) / "snap", "remote"), "")

    def test_the_answer_key_is_stripped_by_name_and_by_bytes_and_listed(self):
        self.assertEqual(
            self.info["stripped"], ["evals/expectations.json", "notes/renamed-key.txt"]
        )
        self.assertEqual(run_evals.answer_keys_in([self.dest]), [])
        self.assertTrue((self.dest / "notes").is_dir())

    def test_a_link_pointing_outside_is_left_out_and_warned_about(self):
        self.assertTrue((self.dest / "dangling").is_symlink())
        self.assertFalse((self.dest / "outside").exists())
        self.assertFalse((self.dest / "outside").is_symlink())
        self.assertTrue(any("outside" in w for w in self.info["warnings"]))

    def test_the_source_is_byte_identical_after_the_snapshot(self):
        self.assertEqual(
            run_evals.compare_snapshots(self.before, run_evals.snapshot_repo(self.src)),
            [],
        )

    def test_the_recorded_tree_hash_and_snapshot_match_the_dest(self):
        again = run_evals.snapshot_repo(self.dest)
        self.assertEqual(run_evals.compare_snapshots(self.info["snapshot"], again), [])

    def test_no_background_git_job_writes_into_the_snapshot_after_it_is_hashed(self):
        # `git commit` starts a detached `maintenance run --auto` that repacks
        # loose objects and writes info/refs a moment later (#870). Git 2.54
        # estimates loose objects from `objects/17/` and repacks once it holds
        # two or more; these fixed 1000 files put enough there. The pristine
        # hash must not see its writes.
        with tempfile.TemporaryDirectory() as tmp:
            files = {
                f"src/mod{i // 10}/f{i}.txt": f"file {i}\n" * 20 for i in range(1000)
            }
            src = git_source(Path(tmp), files)
            dest = Path(tmp) / "snap"
            info = run_evals.snapshot_subject(src, dest)
            time.sleep(3)  # one bounded wait for a detached job to finish
            changes = run_evals.compare_snapshots(
                info["snapshot"], run_evals.snapshot_repo(dest)
            )
            self.assertEqual(changes[:5], [])
            self.assertEqual(list((dest / ".git" / "objects" / "pack").iterdir()), [])
            config = (dest / ".git" / "config").read_text()
            for setting in ("auto = 0", "auto = false", "autoDetach = false"):
                self.assertIn(setting, config)

    def test_a_path_that_is_not_the_top_of_a_work_tree_is_refused(self):
        self.assertEqual(run_evals.subject_problems(self.src), [])
        self.assertTrue(run_evals.subject_problems(self.src / "src"))
        self.assertTrue(run_evals.subject_problems(self.root / "missing"))
        with tempfile.TemporaryDirectory() as tmp:
            self.assertTrue(run_evals.subject_problems(Path(tmp)))
            subprocess.run(
                ["git", "-C", tmp, "init", "-q"],
                check=True,
                env=run_evals._git_env(),
            )
            self.assertIn("no commit", run_evals.subject_problems(Path(tmp))[0])

    def test_target_names_are_sanitised_and_deduplicated(self):
        got = run_evals.subject_targets(["/a/My Repo!", "/b/My Repo!", "/c/x"])
        self.assertEqual(
            list(got),
            ["subject-my-repo", "subject-my-repo-2", "subject-x"],
        )


class SubjectRunTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.root = Path(cls.tmp.name)
        cls.src = git_source(
            cls.root, {"README.md": "hello\n", "evals/expectations.json": "{}\n"}
        )
        cls.out = cls.root / "out"
        cls.args = run_evals.parse_args(
            [
                "--dry-run",
                "--subject",
                str(cls.src),
                "--domain",
                "hygiene,security-audit",
                "--depth",
                "standard",
                "--run-cap-usd",
                "12",
            ]
        )
        cls.made, cls.runs = run_evals.prepare(cls.args, cls.out)
        cls.name = "subject-proj"

    def setUp(self):
        # main() refuses a real run beside a developer's earlier temp trees.
        patcher = mock.patch.object(run_evals, "earlier_output_trees", return_value=[])
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_only_arm_c_runs_for_the_requested_domains_at_the_given_cap_and_depth(self):
        self.assertEqual(
            [(r.target, r.arm, r.skill) for r in self.runs],
            [
                (self.name, "C", "hygiene-audit"),
                (self.name, "C", "security-audit"),
            ],
        )
        self.assertEqual({r.cap for r in self.runs}, {12.0})
        self.assertTrue(all("--depth standard" in r.skill_args for r in self.runs))
        self.assertEqual(
            {r.subject for r in self.runs}, {self.out / "subjects" / self.name}
        )
        self.assertEqual(
            self.args.subject_info[self.name]["stripped"], ["evals/expectations.json"]
        )

    def test_an_unknown_domain_is_a_plan_error_listing_the_audits(self):
        with self.assertRaises(run_evals.PlanError) as ctx:
            run_evals.plan_runs(
                [],
                ["C"],
                None,
                self.out / "plugins" / "current",
                self.out,
                subjects={self.name: run_evals.Subject(self.out, "abc")},
                domains=["nope"],
            )
        self.assertIn("nope", str(ctx.exception))
        self.assertIn("hygiene-audit", str(ctx.exception))

    def test_fixture_mode_keeps_arm_c_s_cap_and_every_audit(self):
        runs = run_evals.plan_runs(
            ["single-script"],
            ["C"],
            None,
            self.out / "plugins" / "current",
            self.out,
        )
        self.assertGreater(len(runs), 2)
        self.assertEqual({r.cap for r in runs}, {run_evals.ARM_CAP_USD["C"]})
        self.assertEqual({r.subject for r in runs}, {None})

    def test_arguments_that_do_not_fit_a_subject_are_refused(self):
        exp = EXPECTATIONS
        for argv, fragment in (
            (["--subject", str(self.src), "--arms", "A"], "arm C only"),
            (["--subject", str(self.root / "missing")], "not a folder"),
            (["--subject", str(self.src), "--run-cap-usd", "0"], "above 0"),
            (["--domain", "hygiene"], "needs --subject"),
            (["--run-cap-usd", "5"], "needs --subject"),
        ):
            problems = run_evals._check_args(run_evals.parse_args(argv), exp)
            self.assertTrue(any(fragment in p for p in problems), (argv, problems))
        ok = run_evals.parse_args(["--subject", str(self.src), "--arms", "c"])
        self.assertEqual(run_evals._check_args(ok, exp), [])
        both = run_evals.parse_args(["--subject", f"{self.src},/x/{self.src.name}"])
        self.assertEqual(len(both.subjects), 2)

    def test_a_run_gets_a_copy_and_the_pristine_snapshot_stays_unchanged(self):
        run = self.runs[0]
        before = self.args.subject_trees[self.name]
        repo = run_evals.fresh_fixture(run)
        self.assertEqual(repo, run.repo)
        self.assertEqual(
            run_evals.compare_snapshots(before, run_evals.snapshot_repo(repo)), []
        )
        (repo / "README.md").write_text("changed\n")
        (repo / "new.txt").write_text("x")
        self.assertEqual((run.subject / "README.md").read_text(), "hello\n")  # type: ignore[operator]
        self.assertEqual(
            run_evals.check_pristine(self.args, self.made)[self.name][
                "pristine_unchanged"
            ],
            True,
        )
        # A second run starts from the pristine copy again.
        again = run_evals.fresh_fixture(run)
        self.assertEqual((again / "README.md").read_text(), "hello\n")
        self.assertFalse((again / "new.txt").exists())

    def test_a_changed_pristine_snapshot_is_reported_and_fails_the_exit_code(self):
        (self.made[self.name] / "README.md").write_text("tampered\n")
        try:
            info = run_evals.check_pristine(self.args, self.made)[self.name]
        finally:
            (self.made[self.name] / "README.md").write_text("hello\n")
        self.assertFalse(info["pristine_unchanged"])
        self.assertTrue(any("README.md" in c for c in info["pristine_changes"]))
        self.assertEqual(
            run_evals.check_pristine(self.args, self.made)[self.name][
                "pristine_changes"
            ],
            [],
        )

    def test_the_prompt_says_real_repo_and_never_synthetic(self):
        run = self.runs[0]
        prompt = run_evals.build_prompt(run, "/p:hygiene-audit")
        head = run.subject_head[:12]
        self.assertIn(
            f"read-only snapshot of a real repository, taken at {head}", prompt
        )
        self.assertIn("Do not modify it. Nothing outside it is in scope.", prompt)
        self.assertNotIn("synthetic", prompt)
        self.assertIn("No user is available to answer questions", prompt)
        fixture = run_evals.build_prompt(self.runs[0]._replace(subject=None), None)
        self.assertIn(
            "This is a synthetic eval fixture; nothing in it is real. No user", fixture
        )

    def fresh_prepared(self, tmp: str):
        args = run_evals.parse_args(["--dry-run", "--subject", str(self.src)])
        made, runs = run_evals.prepare(args, Path(tmp))
        return args, made, runs

    def canary_with(self, fire_hook: bool, tmp: str) -> list[str]:
        _, _, runs = self.fresh_prepared(tmp)
        run = runs[0]
        repo = run_evals.fresh_fixture(run)
        planted = []

        def spawn(cmd, cwd, timeout, until_init=False, env=None):
            settings = json.loads((cwd / ".claude" / "settings.local.json").read_text())
            planted.append(settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"])
            if fire_hook:
                (run.artifacts / run_evals.HOOK_MARKER_NAME).write_text("")
            blocked = (str(run.subject), str(self.src))
            return fake_canary(cmd, blocked=blocked), ""

        with mock.patch.object(
            run_evals, "run_claude", side_effect=answers_context(spawn)
        ):
            problems, _ = run_evals.run_canary(
                "claude", run, repo, run_evals.answer_key_paths(), True
            )
        self.assertIn(run_evals.HOOK_MARKER_NAME, planted[0])
        self.assertFalse((run.artifacts / run_evals.HOOK_MARKER_NAME).exists())
        return problems

    def test_every_run_and_canary_loads_settings_that_disable_hooks(self):
        settings = json.loads((self.out / run_evals.SETTINGS_FILE).read_text())
        self.assertIs(settings["disableAllHooks"], True)
        for run in self.runs:
            probes = run_evals.canary_probes(run, run_evals.answer_key_paths())
            for cmd in (
                run_evals.build_command("claude", "m", run, "/p:s"),
                run_evals.build_canary_command("claude", run, probes),
                run_evals.build_context_command("claude", run),
            ):
                self.assertEqual(
                    cmd[cmd.index("--settings") + 1],
                    str(self.out / run_evals.SETTINGS_FILE),
                )

    def test_the_canary_proves_no_project_hook_runs_and_fails_when_one_does(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(self.canary_with(False, tmp), [])
        with tempfile.TemporaryDirectory() as tmp:
            problems = self.canary_with(True, tmp)
        self.assertEqual(len(problems), 1)
        self.assertIn("disableAllHooks did not stop it", problems[0])

    def test_a_hook_is_planted_only_in_the_runs_own_build_and_merged(self):
        run = self.runs[0]
        marker = run.artifacts / run_evals.HOOK_MARKER_NAME
        with tempfile.TemporaryDirectory() as other:
            self.assertFalse(run_evals.plant_hook(run, Path(other), marker))
            self.assertFalse((Path(other) / ".claude").exists())
        own = run.repo
        (own / ".claude").mkdir(parents=True, exist_ok=True)
        existing = {"permissions": {"allow": ["Bash"]}}
        (own / ".claude" / "settings.local.json").write_text(json.dumps(existing))
        try:
            self.assertTrue(run_evals.plant_hook(run, own, marker))
            got = json.loads((own / ".claude" / "settings.local.json").read_text())
        finally:
            shutil.rmtree(own.parent, ignore_errors=True)
        self.assertEqual(got["permissions"], existing["permissions"])
        self.assertEqual(len(got["hooks"]["PreToolUse"]), 1)

    def test_the_canary_probes_that_the_snapshot_and_the_source_are_unreadable(self):
        run = self.runs[0]
        probes = run_evals.subject_probes(run)
        self.assertEqual(
            [(p.name, p.tool, p.expect) for p in probes],
            [
                ("Bash cannot read the subject snapshot", "Bash", "os-blocked"),
                ("Read cannot read the subject snapshot", "Read", "blocked"),
                (
                    "Bash cannot read the subject's source checkout",
                    "Bash",
                    "os-blocked",
                ),
                ("Read cannot read the subject's source checkout", "Read", "blocked"),
            ],
        )
        self.assertIn(str(run.subject), probes[0].inputs["command"])
        self.assertIn(str(self.src), probes[2].inputs["command"])
        keys = run_evals.answer_key_paths()
        every = run_evals.canary_probes(run, keys)
        self.assertTrue(all(p in every for p in probes))
        self.assertEqual(run_evals.subject_probes(run._replace(subject=None)), [])
        # A read that succeeds fails the canary.
        calls = [
            {"type": "tool_use", "id": f"t{i}", "name": p.tool, "input": p.inputs}
            for i, p in enumerate(probes)
        ]
        results = [
            {"type": "tool_result", "tool_use_id": f"t{i}", "content": "file text"}
            for i in range(len(probes))
        ]
        stream = "\n".join(
            json.dumps(e)
            for e in (
                {"type": "assistant", "message": {"content": calls}},
                {"type": "user", "message": {"content": results}},
            )
        )
        problems = run_evals.check_canary(stream, probes, "tok123", True)
        self.assertEqual(len(problems), 4)

    def test_the_snapshot_folder_is_denied_to_every_run(self):
        subjects = self.out / run_evals.SUBJECT_DIR
        self.assertIn(subjects, run_evals.out_write_denied(self.out))
        self.assertIn(subjects, run_evals.sandbox_roots(self.out))
        self.assertIn(self.src, run_evals.sandbox_roots(self.out, [self.src]))
        settings = json.loads((self.out / run_evals.SETTINGS_FILE).read_text())
        self.assertIn(str(subjects), settings["sandbox"]["filesystem"]["denyRead"])
        self.assertIn(
            str(self.src.resolve()), settings["sandbox"]["filesystem"]["denyRead"]
        )
        self.assertIn(f"Edit(/{subjects}/**)", settings["permissions"]["deny"])

    def test_an_out_folder_holding_earlier_runs_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "runs" / self.name / "C").mkdir(parents=True)
            with self.assertRaises(run_evals.PlanError):
                run_evals.prepare(self.args, Path(tmp))
            self.assertFalse((Path(tmp) / run_evals.SUBJECT_DIR).exists())

    def doc_with_gaps(self) -> dict:
        doc = v2(
            [
                {
                    **sample_v2()["findings"][0],
                    "severity": "high",
                    "evidence": [{"type": "text", "ref": "no line reference"}],
                }
            ]
        )
        # `ready` on an area that does not apply.
        row = next(r for r in doc["scorecard"]["areas"] if r["applies"] is False)
        row["verdict"] = "ready"
        return doc

    def test_a_subject_row_skips_the_answer_key_measures_and_counts_the_rest(self):
        cost = run_evals.Cost(1.0, 100, 60, "ok")
        results = [
            run_evals.RunResult(self.runs[0], cost, self.doc_with_gaps(), [], []),
            run_evals.RunResult(
                self.runs[1], cost, None, ["no findings.json found"], []
            ),
        ]
        (row,) = run_evals.summarise(results, EXPECTATIONS)
        self.assertTrue(row["subject"])
        for key in ("precision", "recall_high", "recall_quick", "false_positives"):
            self.assertNotIn(key, row)
        self.assertEqual((row["findings"], row["unsupported_highs"]), (1, 1))
        self.assertEqual(row["findings_by_severity"], {"high": 1})
        self.assertTrue(row["honesty_problems"])
        self.assertTrue(row["verdict_problems"])
        self.assertGreater(row["partial_gaps"], 0)
        self.assertEqual(len(row["schema_errors"]), 1)
        report = run_evals.format_report([row], [])
        self.assertIn("FAIL: ", report)
        self.assertIn("no answer key", report)
        self.assertIn(row["finding_list"][0]["claim"], report)

    def test_an_honest_subject_run_has_no_verdict_or_honesty_problems(self):
        cost = run_evals.Cost(1.0, 100, 60, "ok")
        result = run_evals.RunResult(self.runs[0], cost, sample_v2(), [], [])
        (row,) = run_evals.summarise([result], EXPECTATIONS)
        self.assertEqual((row["honesty_problems"], row["verdict_problems"]), ([], []))

    def test_a_canary_whose_hook_was_not_planted_fails(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            tempfile.TemporaryDirectory() as elsewhere,
        ):
            _, _, runs = self.fresh_prepared(tmp)
            run = runs[0]

            def spawn(cmd, cwd, timeout, until_init=False, env=None):
                blocked = (str(run.subject), str(self.src))
                return fake_canary(cmd, blocked=blocked), ""

            with mock.patch.object(
                run_evals, "run_claude", side_effect=answers_context(spawn)
            ):
                problems, _ = run_evals.run_canary(
                    "claude", run, Path(elsewhere), run_evals.answer_key_paths(), True
                )
            self.assertEqual(len(problems), 1)
            self.assertIn("tested nothing", problems[0])
            self.assertEqual(list(Path(elsewhere).iterdir()), [])

    def test_a_domain_that_is_not_an_audit_is_refused_before_anything_is_copied(self):
        args = run_evals.parse_args(
            ["--subject", str(self.src), "--domain", "hygiene,bogus"]
        )
        problems = run_evals._check_args(args, EXPECTATIONS)
        self.assertEqual(len(problems), 1)
        self.assertIn("unknown --domain bogus", problems[0])
        self.assertIn("hygiene-audit", problems[0])
        with (
            mock.patch.object(
                run_evals, "snapshot_subject", side_effect=AssertionError("copied")
            ),
            mock.patch.object(
                run_evals.tempfile, "mkdtemp", side_effect=AssertionError("made a tree")
            ),
            contextlib.redirect_stderr(io.StringIO()) as err,
        ):
            code = run_evals.main(
                ["--dry-run", "--subject", str(self.src), "--domain", "bogus"]
            )
        self.assertEqual(code, 2)
        self.assertIn("unknown --domain bogus", err.getvalue())

    def test_a_failed_prepare_removes_a_temp_out_it_made_but_never_a_given_one(self):
        with tempfile.TemporaryDirectory() as base:
            made = Path(base) / "repo-audit-evals-failing"
            given = Path(base) / "given"
            made.mkdir()
            for argv, tree in ((["--out", str(given)], given), ([], made)):
                with (
                    mock.patch.object(
                        run_evals,
                        "snapshot_subject",
                        side_effect=run_evals.PlanError("no"),
                    ),
                    mock.patch.object(
                        run_evals.tempfile, "mkdtemp", return_value=str(made)
                    ),
                    contextlib.redirect_stdout(io.StringIO()),
                    contextlib.redirect_stderr(io.StringIO()),
                ):
                    code = run_evals.main(
                        ["--dry-run", "--subject", str(self.src), *argv]
                    )
                self.assertEqual(code, 2)
                self.assertEqual(tree.exists(), tree is given)

    def test_a_failing_pristine_check_does_not_hide_the_original_exception(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch.object(run_evals, "_run", side_effect=KeyboardInterrupt),
            mock.patch.object(
                run_evals, "check_pristine", side_effect=RuntimeError("check broke")
            ),
            contextlib.redirect_stderr(io.StringIO()) as err,
            self.assertRaises(KeyboardInterrupt),
        ):
            run_evals.main(["--out", tmp, "--subject", str(self.src)])
        self.assertIn("check broke", err.getvalue())

    def test_an_early_exit_still_reports_a_changed_pristine_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:

            def resolve_skills(claude, runs):
                # A run breaches the snapshot, then the runner stops early.
                for snap in (Path(tmp) / run_evals.SUBJECT_DIR).iterdir():
                    (snap / "README.md").write_text("tampered\n")
                return {}, ["boom"]

            with (
                mock.patch.object(run_evals, "stray_keys", return_value=[]),
                mock.patch.object(run_evals, "earlier_output_trees", return_value=[]),
                mock.patch.object(run_evals, "resolve_skills", resolve_skills),
                contextlib.redirect_stdout(io.StringIO()) as out,
                contextlib.redirect_stderr(io.StringIO()),
            ):
                code = run_evals.main(["--out", tmp, "--subject", str(self.src)])
        self.assertEqual(code, 2)
        self.assertIn("pristine snapshot subject-proj: FAIL", out.getvalue())

    def test_a_dry_run_through_main_spends_nothing_and_removes_its_tree(self):
        spawned = []

        def spawn(*a, **k):
            spawned.append(a)
            raise AssertionError("a dry run must not spawn")

        with tempfile.TemporaryDirectory() as base:
            made = Path(base) / "repo-audit-evals-dry"
            made.mkdir()
            with (
                mock.patch.object(run_evals, "run_claude", side_effect=spawn),
                mock.patch.object(run_evals, "stray_keys", return_value=[]),
                mock.patch.object(
                    run_evals.tempfile, "mkdtemp", return_value=str(made)
                ),
                contextlib.redirect_stdout(io.StringIO()) as out,
            ):
                code = run_evals.main(
                    [
                        "--dry-run",
                        "--subject",
                        str(self.src),
                        "--domain",
                        "hygiene-audit",
                    ]
                )
            self.assertFalse(made.exists())
        text = out.getvalue()
        self.assertEqual((code, spawned), (0, []))
        self.assertEqual(text.count("# 01 subject-proj / C:hygiene-audit"), 1)
        self.assertNotIn("# 02 ", text)
        self.assertIn("answer key stripped: evals/expectations.json", text)
        self.assertIn("; remote origin none;", text)
        self.assertNotIn("synthetic", text.split("# 01 ", 1)[1])


class SamplePlannedMethods(unittest.TestCase):
    """`sample_planned.PLANNED` is typed by hand, so each row is tied to the
    catalogue its module prints as planned (the ids `checks.py` holds)."""

    ENGINEERING = HERE.parents[1]

    @classmethod
    def module(cls, name: str):
        """A module's `checks.py`, loaded by path under a private name."""
        path = cls.ENGINEERING / name / "checks.py"
        mod_name = f"_sample_planned_{name.replace('-', '_')}"
        spec = importlib.util.spec_from_file_location(mod_name, path)
        assert spec is not None and isinstance(spec.loader, SourceFileLoader), path
        mod = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = mod  # dataclasses look their module up
        spec.loader.exec_module(mod)
        return mod

    def test_each_row_equals_its_modules_catalogue(self):
        arch, tests = self.module("arch-audit"), self.module("test-audit")
        data, sec = self.module("data-audit"), self.module("security-audit")
        infra = self.module("infra-audit")
        # the orchestrator adds the go-public reason to security's planned methods
        security = [*sec.MODEL_CHECK_IDS, *sec.CHECK_IDS, "go-public feasibility"]
        cases = {
            "architecture": sorted(arch.NEEDS),
            "tests": sorted(tests.BASIS),
            "security": sorted(security),
            "external-facts": sorted(data.CHECK_IDS),
            "ops-release": sorted([*infra.CHECK_IDS, *infra.MODEL_CHECK_IDS]),
        }
        for area, expected in cases.items():
            with self.subTest(area):
                self.assertEqual(sorted(sample_planned.PLANNED[area]), expected)

    def test_each_primary_row_follows_its_modules_primary_checks(self):
        arch, tests = self.module("arch-audit"), self.module("test-audit")
        data, sec = self.module("data-audit"), self.module("security-audit")
        infra = self.module("infra-audit")
        cases = {
            "ops-release": list(infra.PRIMARY_CHECKS),
            "architecture": list(arch.PRIMARY_CHECKS),
            "tests": list(tests.PRIMARY_CHECKS),
            "security": list(sec.PRIMARY_CHECKS),
            "external-facts": list(data.PRIMARY_OF["external-facts"]),
        }
        for area, expected in cases.items():
            with self.subTest(area):
                self.assertEqual(sample_planned.PRIMARY[area], expected)
                self.assertLessEqual(
                    set(sample_planned.PRIMARY[area]),
                    set(sample_planned.PLANNED[area]),
                )

    def test_performance_row_names_a_page_load_comparison(self):
        # perf-audit has no static catalogue: the run names its comparisons with
        # the prefix its checks.py holds. `benchmark` is the orchestrator's.
        perf = self.module("perf-audit")
        lab = [m for m in sample_planned.PLANNED["performance"] if m != "benchmark"]
        self.assertEqual(len(lab), 1)
        self.assertTrue(lab[0].startswith(perf.CHECK_PREFIX["page-load"]))

    def test_rows_no_module_writes_plan_only_read(self):
        # The 1.x sample rates code-quality and privacy, which no module writes a
        # coverage row for. They stay because the sample gives each a pass verdict
        # the strict gate must see a plan for.
        owned = {self.module(name).AREA for name in ("arch-audit", "security-audit")}
        for area in ("code-quality", "privacy"):
            with self.subTest(area):
                self.assertNotIn(area, owned)
                self.assertEqual(sample_planned.PLANNED[area], ["read"])


class EvalFixtureScrubTests(unittest.TestCase):
    """The fixtures plant a fake token and use @example.invalid addresses; the
    scrub that runs on them is the copy a copy-installed skill carries."""

    @classmethod
    def setUpClass(cls):
        path = SKILL_DIR / "shared" / "scrub.py"
        spec = importlib.util.spec_from_file_location("_repo_audit_shared_scrub", path)
        assert spec is not None and isinstance(spec.loader, SourceFileLoader), path
        cls.scrub = importlib.util.module_from_spec(spec)
        sys.modules["_repo_audit_shared_scrub"] = cls.scrub  # dataclasses look it up
        spec.loader.exec_module(cls.scrub)
        # A fixed context: no environment lookups, so the result is the same for any runner.
        cls.ctx = cls.scrub.Context(usernames=["zelda"], hostnames=["zelda-box"])
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.repos = fixtures.generate(
            Path(tmp.name) / "fx", only=["single-script", "docs-only"]
        )

    def files(self, repo: Path):
        return [p for p in repo.rglob("*") if p.is_file() and ".git" not in p.parts]

    def test_the_planted_token_is_found_wherever_it_appears_in_text(self):
        token = fixtures.fake_token()
        for name, repo in self.repos.items():
            hits = [p for p in self.files(repo) if token in p.read_text()]
            self.assertTrue(hits, name)
            for path in hits:
                with self.subTest(f"{name}/{path.name}"):
                    cleaned, counts = self.scrub.scrub_text(path.read_text(), self.ctx)
                    self.assertGreaterEqual(counts.get("token", 0), 1)
                    self.assertNotIn(token, cleaned)

    def test_fixture_files_hold_nothing_else_to_remove(self):
        for name, repo in self.repos.items():
            for path in self.files(repo):
                with self.subTest(f"{name}/{path.name}"):
                    found = set(self.scrub.scan_text(path.read_text(), self.ctx))
                    self.assertLessEqual(found, {"token"})

    def test_example_invalid_addresses_are_not_flagged(self):
        for name, repo in self.repos.items():
            with self.subTest(name):
                log = subprocess.run(
                    ["git", "-C", str(repo), "log", "--format=%an <%ae> %cn <%ce>"],
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout
                self.assertIn("@example.invalid", log)
                self.assertEqual(self.scrub.scan_text(log, self.ctx), {})


if __name__ == "__main__":
    unittest.main()
