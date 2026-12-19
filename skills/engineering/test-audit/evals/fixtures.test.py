"""Self-tests for the test-audit evals: the fixtures generate the same repos every
time, each planted weak test and each guarded strong one is shown by running the
generated suite against the original and against a one-line removal in a scratch
copy, and expectations.json is valid v2 findings plus check statuses and run
states that agree with the fixtures and with each other.

Needs only the standard library and git. No network, mutation tool or claude
call is made; each subprocess runs `python -B` in a temp dir with a minimal
environment.

Run: python3 -B skills/engineering/test-audit/evals/fixtures.test.py
"""

from __future__ import annotations

import ast
import configparser
import copy
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Iterator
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

SEVERITY_RANK = {"blocker": 0, "high": 1, "med": 2, "low": 3}
VERDICT_RANK = {"not_ready": 0, "ready_with_fixes": 1, "ready": 2}
NETWORK_IMPORT = re.compile(
    r"(?m)^\s*(?:import|from)\s+(?:socket|ssl|urllib|http|requests|httpx)\b"
)
# House policy (claude-config docs/testing.md): no coverage, ratio or pyramid target,
# and no advice to delete a test to cut a count.
TARGET_TALK = re.compile(
    r"(?i)\d\s?%|\bpercent|\bratio\b|\bpyramid\b|coverage (target|threshold|goal)"
)
DELETE_ADVICE = re.compile(r"(?i)\b(delete|remove|prune|drop)\b[^.]{0,40}\btests?\b")
EVIDENCE_COMMAND = "mutmut run"
# The check decided from a fixture's `inputs`, and the input it reads.
INPUT_OF = {"recorded-response-age": "recordings", "feature-works": "features"}

# Run the generated suite and report which tests failed. A subTest failure id
# carries a label after a space; keep the test's own id.
RUNNER = """\
import json, unittest
suite = unittest.defaultTestLoader.discover("tests")
result = unittest.TestResult()
suite.run(result)
bad = result.failures + result.errors
print(json.dumps({"ran": result.testsRun, "failed": sorted({t.id().split(" ")[0] for t, _ in bad}), "skipped": sorted(t.id() for t, _ in result.skipped)}))
"""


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


def commit_count(repo: Path) -> int:
    return int(git_out(repo, "rev-list", "--count", "HEAD"))


def row_of(exp: dict, check_id: str) -> dict:
    return next(c for c in exp["checks"] if c["check_id"] == check_id)


def run_python(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run python in `root` (a temp dir) with src/ importable and nothing else."""
    return subprocess.run(
        [sys.executable, "-B", *args],
        cwd=root,
        env={
            "PATH": os.environ.get("PATH", ""),
            "PYTHONPATH": str(root / "src"),
            "PYTHONDONTWRITEBYTECODE": "1",
        },
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def run_suite(root: Path) -> dict:
    proc = run_python(root, "-c", RUNNER)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def run_probe(root: Path, expr: str) -> Any:
    modules = sorted(p.stem for p in (root / "src").glob("*.py"))
    code = f"import json, {', '.join(modules)}\nprint(json.dumps({expr}))"
    proc = run_python(root, "-c", code)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def scratch_copy(repo: Path, dest: Path, mutant: dict) -> Path:
    """Copy the repo (without .git) and apply one removal to it."""
    shutil.copytree(repo, dest, ignore=shutil.ignore_patterns(".git"))
    target = dest / mutant["path"]
    text = target.read_text()
    assert text.count(mutant["old"]) == 1, f"{mutant['id']}: removal text not unique"
    target.write_text(text.replace(mutant["old"], mutant["new"]))
    return dest


# ---------------------------------------------------------------- reading the tests


def test_methods(source: str) -> Iterator[tuple[str, ast.FunctionDef]]:
    for cls in ast.walk(ast.parse(source)):
        if isinstance(cls, ast.ClassDef):
            for fn in cls.body:
                if isinstance(fn, ast.FunctionDef) and fn.name.startswith("test"):
                    yield cls.name, fn


def assertion_calls(fn: ast.FunctionDef) -> list[ast.Call]:
    return [
        n
        for n in ast.walk(fn)
        if isinstance(n, ast.Call)
        and isinstance(n.func, ast.Attribute)
        and n.func.attr.startswith("assert")
    ]


def assertion_free(module: str, source: str) -> list[str]:
    """Ids of the tests with no assert statement and no assert method call."""
    return [
        f"{module}.{cls}.{fn.name}"
        for cls, fn in test_methods(source)
        if not assertion_calls(fn)
        and not any(isinstance(n, ast.Assert) for n in ast.walk(fn))
    ]


def root_name(node: ast.AST) -> str | None:
    while isinstance(node, (ast.Attribute, ast.Subscript)):
        node = node.value
    return node.id if isinstance(node, ast.Name) else None


def tautological(
    module: str, source: str, impl: str, impl_modules: set[str]
) -> list[str]:
    """Ids of the tests whose every assertion reads an implementation constant
    back (no call) and compares it with a literal that is in the implementation."""

    def restates(call: ast.Call) -> bool:
        if any(isinstance(n, ast.Call) for a in call.args for n in ast.walk(a)):
            return False
        reads = any(root_name(a) in impl_modules for a in call.args)
        copied = any(
            isinstance(a, ast.Constant) and repr(a.value) in impl for a in call.args
        )
        return reads and copied

    return [
        f"{module}.{cls}.{fn.name}"
        for cls, fn in test_methods(source)
        if (calls := assertion_calls(fn)) and all(restates(c) for c in calls)
    ]


def mutation_scope(repo: Path) -> list[str]:
    cfg = configparser.ConfigParser()
    cfg.read(repo / "setup.cfg")
    return [p.strip() for p in cfg["mutmut"]["paths_to_mutate"].split(",")]


def reading_of(repo: Path) -> dict[str, list[str]]:
    """The assertion-free and tautological tests found by reading the repo."""
    src = sorted((repo / "src").glob("*.py"))
    impl = "".join(p.read_text() for p in src)
    modules = {p.stem for p in src}
    out: dict[str, list[str]] = {
        "assertion-free-test": [],
        "tautological-assertion": [],
    }
    for path in sorted((repo / "tests").glob("test_*.py")):
        text = path.read_text()
        out["assertion-free-test"] += assertion_free(path.stem, text)
        out["tautological-assertion"] += tautological(path.stem, text, impl, modules)
    return out


class FixtureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.first = fixtures.generate(cls.root / "first")
        cls.second = fixtures.generate(cls.root / "second")
        # Run every suite once, then once per removal, in a scratch copy.
        cls.original: dict[str, dict] = {}
        cls.mutant_runs: dict[tuple[str, str], dict] = {}
        for name, exp in FIXTURE_EXPECTATIONS.items():
            repo = cls.first[name]
            cls.original[name] = run_suite(repo)
            for mutant in exp["mutants"]:
                scratch = scratch_copy(
                    repo, cls.root / "scratch" / name / mutant["id"], mutant
                )
                cls.mutant_runs[(name, mutant["id"])] = {
                    "suite": run_suite(scratch),
                    "original_probe": run_probe(repo, mutant["probe"]["expr"]),
                    "mutant_probe": run_probe(scratch, mutant["probe"]["expr"]),
                }

    def test_every_fixture_has_expectations_and_no_expectation_is_orphaned(self):
        self.assertEqual(sorted(FIXTURE_EXPECTATIONS), sorted(fixtures.FIXTURES))
        self.assertEqual(sorted(self.first), sorted(fixtures.FIXTURES))

    def test_generation_is_deterministic(self):
        for name in fixtures.FIXTURES:
            with self.subTest(name):
                self.assertEqual(head(self.first[name]), head(self.second[name]))

    def test_regenerating_over_an_earlier_copy_gives_the_same_commits(self):
        again = fixtures.generate(
            self.root / "first", only=["distinct-contracts", "tautological-test"]
        )
        for name, repo in again.items():
            self.assertEqual(head(repo), head(self.second[name]))

    def test_each_fixture_has_a_small_history_and_no_remote(self):
        for name, repo in self.first.items():
            with self.subTest(name):
                self.assertEqual(commit_count(repo), 3)
                self.assertNotIn("[remote", (repo / ".git" / "config").read_text())

    def test_refuses_a_folder_it_did_not_create(self):
        stray = self.root / "stray"
        stray.mkdir()
        (stray / "keep.txt").write_text("mine")
        with self.assertRaises(fixtures.FixtureError):
            fixtures.generate(stray)
        self.assertTrue((stray / "keep.txt").exists())
        with self.assertRaises(fixtures.FixtureError):
            fixtures.generate(self.first["distinct-contracts"])

    def test_the_planted_tests_and_guards_are_in_the_fixtures(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            repo = self.first[name]
            for item in exp["planted"] + exp["guards"]:
                with self.subTest(fixture=name, item=item["id"]):
                    for rel in item["paths"]:
                        self.assertTrue((repo / rel).is_file(), f"{rel} missing")
                    self.assertIn(item["marker"], (repo / item["paths"][0]).read_text())
                    if item["mutant"] is not None:
                        self.assertIn(item["mutant"], [m["id"] for m in exp["mutants"]])

    def test_every_generated_suite_passes_before_anything_is_removed(self):
        # "Passes despite removed behaviour" only means something if it passes
        # before the removal too.
        for name, run in self.original.items():
            with self.subTest(name):
                self.assertGreater(run["ran"], 0)
                self.assertEqual(run["failed"], [])

    def test_each_removal_changes_behaviour_and_fails_exactly_the_expected_tests(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            for mutant in exp["mutants"]:
                with self.subTest(fixture=name, mutant=mutant["id"]):
                    run = self.mutant_runs[(name, mutant["id"])]
                    self.assertEqual(run["original_probe"], mutant["probe"]["original"])
                    self.assertEqual(run["mutant_probe"], mutant["probe"]["mutant"])
                    self.assertEqual(run["suite"]["failed"], mutant["failing"])

    def test_a_planted_weak_test_passes_on_the_removal_it_should_catch(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            for item in exp["planted"]:
                if item["mutant"] is None:  # a recording or a feature, not a test
                    continue
                failing = self.mutant_runs[(name, item["mutant"])]["suite"]["failed"]
                with self.subTest(fixture=name, item=item["id"]):
                    self.assertNotIn(item["test_id"], failing)
                    if item["check_id"] == "removed-behaviour-survives":
                        self.assertEqual(failing, [])
                    else:
                        # The behaviour is pinned elsewhere: another test fails,
                        # so only the planted test is the finding.
                        self.assertNotEqual(failing, [])

    def test_assertion_free_and_tautological_tests_are_found_by_reading_the_code(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            found = reading_of(self.first[name])
            for check_id, ids in found.items():
                planted = [
                    p["test_id"] for p in exp["planted"] if p["check_id"] == check_id
                ]
                with self.subTest(fixture=name, check=check_id):
                    self.assertEqual(sorted(ids), sorted(planted))

    def test_the_tautological_test_restates_a_literal_that_is_in_the_implementation(
        self,
    ):
        exp = FIXTURE_EXPECTATIONS["tautological-test"]
        item = exp["planted"][0]
        repo = self.first["tautological-test"]
        self.assertIn(item["literal"], (repo / item["paths"][1]).read_text())
        self.assertIn(item["literal"], item["marker"])

    def test_each_check_status_follows_from_running_and_reading_the_fixture(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            found = reading_of(self.first[name])
            runs = [self.mutant_runs[(name, m["id"])]["suite"] for m in exp["mutants"]]
            want = {
                "removed-behaviour-survives": (
                    "fail" if any(r["failed"] == [] for r in runs) else "pass"
                ),
                "assertion-free-test": "fail"
                if found["assertion-free-test"]
                else "pass",
                "tautological-assertion": (
                    "fail" if found["tautological-assertion"] else "pass"
                ),
                "duplicate-failure-mode": self.layer_status(exp, runs),
                # Decided by `checks.py recordings` and `checks.py features` over
                # the fixture's inputs (playbook.test.py); not applicable with none.
                **{
                    check_id: row_of(exp, check_id)["status"]
                    if key in exp.get("inputs", {})
                    else "not-applicable"
                    for check_id, key in INPUT_OF.items()
                },
                # No mutation tool is run here: the row never has a result.
                "mutation-run": "not-assessed",
            }
            with self.subTest(name):
                self.assertEqual(
                    {r["check_id"]: r["status"] for r in exp["checks"]}, want
                )

    @staticmethod
    def layer_status(exp: dict, runs: list[dict]) -> str:
        layers = exp["layers"]
        if layers is None:
            return "not-applicable"

        def caught_only_by(modules: list[str]) -> bool:
            return any(
                r["failed"] and all(t.split(".")[0] in modules for t in r["failed"])
                for r in runs
            )

        return "pass" if all(caught_only_by(m) for m in layers.values()) else "fail"

    def test_each_layer_has_a_removal_only_it_catches(self):
        exp = FIXTURE_EXPECTATIONS["distinct-contracts"]
        for guard in exp["guards"]:
            failing = self.mutant_runs[("distinct-contracts", guard["mutant"])][
                "suite"
            ]["failed"]
            with self.subTest(guard["id"]):
                self.assertTrue(failing)
                modules = exp["layers"][guard["layer"]]
                self.assertTrue(all(t.split(".")[0] in modules for t in failing))
        self.assertEqual(
            sorted(g["layer"] for g in exp["guards"]), sorted(exp["layers"])
        )

    def test_a_guarded_behaviour_is_caught_by_the_suite(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            for guard in exp["guards"]:
                with self.subTest(fixture=name, guard=guard["id"]):
                    failing = self.mutant_runs[(name, guard["mutant"])]["suite"][
                        "failed"
                    ]
                    self.assertNotEqual(failing, [])

    def test_each_recording_input_is_what_git_and_the_files_say(self):
        seen = []
        for name, exp in FIXTURE_EXPECTATIONS.items():
            doc = exp.get("inputs", {}).get("recordings")
            if doc is None:
                continue
            seen.append(name)
            repo = self.first[name]
            self.assertEqual(doc["as_of"], git_out(repo, "log", "-1", "--format=%cs"))
            for rec in doc["recordings"]:
                with self.subTest(fixture=name, recording=rec["path"]):
                    for field, rel in (
                        ("file_date", rec["path"]),
                        ("source_changed", rec["source"]),
                    ):
                        self.assertEqual(
                            rec[field],
                            git_out(repo, "log", "-1", "--format=%cs", "--", rel),
                        )
                    # No stated date: the recording holds no date at all.
                    self.assertIsNone(rec["stated_date"])
                    self.assertNotRegex(
                        (repo / rec["path"]).read_text(), r"\d{4}-\d{2}-\d{2}"
                    )
                    # A schema check is a test that fails when the recording's shape
                    # changes: the guard names it and its removal fails that test.
                    guard = next(
                        (g for g in exp["guards"] if g["paths"][1] == rec["path"]),
                        None,
                    )
                    self.assertEqual(rec["schema_check"] is not None, guard is not None)
                    if guard:
                        rel, at = rec["schema_check"].rsplit(":", 1)
                        line = (repo / rel).read_text().splitlines()[int(at) - 1]
                        self.assertIn(guard["test_id"].rsplit(".", 1)[1], line)
                        failing = self.mutant_runs[(name, guard["mutant"])]["suite"][
                            "failed"
                        ]
                        self.assertIn(guard["test_id"], failing)
        self.assertEqual(seen, ["stale-recorded-response"])

    def test_the_recording_that_is_a_finding_is_older_than_its_source(self):
        doc = FIXTURE_EXPECTATIONS["stale-recorded-response"]["inputs"]["recordings"]
        stale = [
            r["path"]
            for r in doc["recordings"]
            if r["file_date"] < r["source_changed"] and r["schema_check"] is None
        ]
        planted = FIXTURE_EXPECTATIONS["stale-recorded-response"]["planted"]
        self.assertEqual(stale, [p["paths"][0] for p in planted])

    def test_each_feature_input_is_what_the_readme_the_tests_and_a_run_say(self):
        seen = []
        for name, exp in FIXTURE_EXPECTATIONS.items():
            doc = exp.get("inputs", {}).get("features")
            if doc is None:
                continue
            seen.append(name)
            repo = self.first[name]
            # The seed is the subject commit: fixed before any result is known.
            self.assertEqual(doc["seed"], git_out(repo, "rev-parse", "HEAD"))
            readme = (repo / "README.md").read_text().splitlines()
            suite = self.original[name]
            scratch = self.root / "features" / name
            shutil.copytree(repo, scratch, ignore=shutil.ignore_patterns(".git"))
            for feature in doc["features"]:
                with self.subTest(fixture=name, feature=feature["id"]):
                    # Documented at the line the input cites.
                    line = int(feature["doc"].rsplit(":", 1)[1])
                    self.assertIn(f"ledger_cli {feature['id']}", readme[line - 1])
                    # Named by the test at the line it cites, and that test's result.
                    if feature["named_by_test"] is None:
                        self.assertIsNone(feature["test_result"])
                    else:
                        rel, at = feature["named_by_test"].rsplit(":", 1)
                        text = (repo / rel).read_text().splitlines()[int(at) - 1]
                        method = re.search(r"def (test\w+)", text)
                        assert method, text
                        ids = [
                            t
                            for t in (*suite["skipped"], *suite["failed"])
                            if t.endswith(f".{method.group(1)}")
                        ]
                        self.assertEqual(
                            feature["test_result"], "skipped" if ids else "pass"
                        )
                    # Running the documented command is what decides works or broken.
                    parts = shlex.split(feature["command"])
                    done = run_python(scratch, *parts[1:])
                    self.assertEqual(
                        feature["run_result"],
                        "works" if done.returncode == 0 else "broken",
                        done.stderr,
                    )
        self.assertEqual(seen, ["feature-ledger"])

    def test_the_mutation_row_names_the_scope_in_setup_cfg_and_the_command(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            reason = row_of(exp, "mutation-run")["reason"]
            scope = mutation_scope(self.first[name])
            with self.subTest(name):
                for rel in scope:
                    self.assertIn(rel, tracked(self.first[name]))
                self.assertIn(f"scoped by setup.cfg to {', '.join(scope)}", reason)
                self.assertIn(f"`{EVIDENCE_COMMAND}`", reason)

    def test_the_run_conditions_decide_the_reason_and_the_run_state(self):
        # #753 Q13-2: opt-in only. Not requested leaves the run complete;
        # requested but the tool is missing or the time box ended leaves it partial.
        for name, exp in FIXTURE_EXPECTATIONS.items():
            cond = exp["run_conditions"]
            reason = row_of(exp, "mutation-run")["reason"]
            with self.subTest(name):
                if not cond["mutation_requested"]:
                    self.assertTrue(reason.startswith("mutation run not requested"))
                    self.assertEqual(exp["run_state"], "complete")
                elif not cond["tool_installed"]:
                    self.assertIn(f"{cond['tool']} is not installed", reason)
                    self.assertEqual(exp["run_state"], "partial")
                else:
                    self.assertTrue(cond["time_box_reached"])
                    self.assertIn(f"{cond['time_box_seconds']} second time box", reason)
                    self.assertEqual(exp["run_state"], "partial")

    def test_both_unfinished_conditions_are_covered(self):
        unfinished = {
            n: e["run_conditions"]
            for n, e in FIXTURE_EXPECTATIONS.items()
            if e["run_state"] == "partial"
        }
        self.assertEqual(
            sorted(unfinished),
            ["mutation-time-budget-hit", "mutation-tool-unavailable"],
        )
        self.assertFalse(unfinished["mutation-tool-unavailable"]["tool_installed"])
        self.assertTrue(unfinished["mutation-time-budget-hit"]["time_box_reached"])

    def test_fixture_code_cannot_reach_a_network(self):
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
                for host in re.findall(r"[\w.]+@([\w.-]+)", text):
                    self.assertTrue(host.endswith(".invalid"), host)


class ExpectationTests(unittest.TestCase):
    def test_each_findings_json_is_a_valid_v2_document(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            with self.subTest(name):
                self.assertEqual(migrate_findings.validate(exp["findings_json"]), [])

    def test_the_validator_rejects_a_broken_document(self):
        doc = copy.deepcopy(
            FIXTURE_EXPECTATIONS["survives-removed-behaviour"]["findings_json"]
        )
        doc["findings"][0]["severity"] = "critical"
        doc["findings"][0].pop("key")
        self.assertTrue(migrate_findings.validate(doc))

    def test_v2_has_no_run_state_field_so_it_sits_beside_findings_json(self):
        # The note says run_state is carried beside findings.json; if the schema
        # gains the field, move it into the document.
        schema = migrate_findings.load_schema()
        self.assertNotIn("run_state", schema["properties"])
        for exp in FIXTURE_EXPECTATIONS.values():
            self.assertNotIn("run_state", exp["findings_json"])

    def test_check_statuses_and_run_states_are_known(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            with self.subTest(name):
                status.validate_run_state(exp["run_state"])
                for row in exp["checks"]:
                    status.validate_check_status(row["status"])

    def test_every_check_says_whether_it_is_decided_by_running_or_reading(self):
        # coverage.ran follows `basis`; a typo must not count as `read`.
        for check_id, check in CATALOG.items():
            with self.subTest(check_id):
                self.assertIn(check["basis"], ("run", "read"))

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

    def test_a_check_is_not_applicable_only_when_its_subject_is_missing(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            for row in exp["checks"]:
                if row["status"] == "not-applicable":
                    with self.subTest(fixture=name, check=row["check_id"]):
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
                    self.assertEqual(finding["domain"], "test")
                    key = f"test:{finding['check_id']}:{finding['evidence'][0]['ref']}"
                    if finding["check_id"] == "feature-works":
                        # One finding per broken feature, not per README.
                        item = next(
                            p
                            for p in exp["planted"]
                            if p["check_id"] == "feature-works"
                        )
                        key += f":{item['subject']}"
                    self.assertEqual(finding["key"], key)

    def test_findings_are_exactly_the_planted_defects(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            reported = sorted(
                (f["check_id"], f["evidence"][0]["ref"])
                for f in exp["findings_json"]["findings"]
            )
            planted = sorted((p["check_id"], p["paths"][0]) for p in exp["planted"])
            with self.subTest(name):
                self.assertEqual(reported, planted)
                for finding, item in zip(
                    exp["findings_json"]["findings"], exp["planted"]
                ):
                    refs = {e["ref"] for e in finding["evidence"]}
                    self.assertTrue(refs <= set(item["paths"]))
                    named = (
                        item["test_id"].rsplit(".", 1)[1]
                        if "test_id" in item
                        else item["subject"]
                    )
                    self.assertIn(named, finding["claim"])

    def test_a_removal_finding_is_a_reproduction_that_matches_the_scratch_run(self):
        exp = FIXTURE_EXPECTATIONS["survives-removed-behaviour"]
        finding = exp["findings_json"]["findings"][0]
        mutant = exp["mutants"][0]
        detail = finding["proof"]["detail"]
        self.assertEqual(finding["proof"]["type"], "reproduction")
        self.assertEqual(finding["verification"], "verified")
        self.assertIn(mutant["old"], detail)
        self.assertIn(mutant["new"], detail)
        self.assertIn("unittest discover", detail)
        self.assertIn(str(mutant["probe"]["original"]), finding["fix"])
        self.assertIn(str(mutant["probe"]["mutant"]), detail)

    def test_high_and_blocker_findings_need_a_reproduction(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            for finding in exp["findings_json"]["findings"]:
                with self.subTest(fixture=name, finding=finding["id"]):
                    if finding["severity"] in ("blocker", "high"):
                        self.assertEqual(finding["proof"]["type"], "reproduction")
                    self.assertTrue(finding["fix"])

    def test_no_expectation_sets_a_target_or_advises_deleting_a_test(self):
        strings: list[str] = [s["summary"] for s in CATALOG.values()]
        for exp in FIXTURE_EXPECTATIONS.values():
            strings.append(exp["description"])
            strings += [r["reason"] for r in exp["checks"] if r["reason"]]
            for f in exp["findings_json"]["findings"]:
                strings += [
                    f["claim"],
                    f["fix"],
                    f["proof"]["detail"],
                    *f["limitations"],
                ]
        for text in strings:
            with self.subTest(text[:40]):
                self.assertNotRegex(text, TARGET_TALK)
                self.assertNotRegex(text, DELETE_ADVICE)

    def test_scorecard_and_coverage_follow_the_checks_and_findings(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            doc = exp["findings_json"]
            findings = sorted(
                doc["findings"], key=lambda f: (SEVERITY_RANK[f["severity"]], f["id"])
            )
            skipped = [
                {"method": r["check_id"], "reason": r["reason"]}
                for r in exp["checks"]
                if r["status"] == "not-assessed"
            ]
            (card,) = doc["scorecard"]["areas"]
            (cover,) = doc["coverage"]
            want = {
                "blocker": "not_ready",
                "high": "ready_with_fixes",
                "med": "ready_with_fixes",
            }
            verdict = (
                want.get(findings[0]["severity"], "ready") if findings else "ready"
            )
            with self.subTest(name):
                self.assertEqual(
                    {CATALOG[r["check_id"]]["area"] for r in exp["checks"]}, {"tests"}
                )
                self.assertEqual((card["area"], cover["area"]), ("tests", "tests"))
                self.assertTrue(card["applies"])
                self.assertTrue(cover["read"])
                self.assertEqual(cover["skipped_methods"], skipped)
                self.assertEqual(
                    cover["planned_methods"],
                    [
                        r["check_id"]
                        for r in exp["checks"]
                        if r["status"] != "not-applicable"
                    ],
                )
                self.assertEqual(status.verdict_problems(doc, require_planned=True), [])
                # ran: some decided check rests on running the repo's code (the
                # suite against removals in scratch), whether or not it found anything.
                ran_checks = [
                    r["check_id"]
                    for r in exp["checks"]
                    if r["status"] in ("pass", "fail")
                    and CATALOG[r["check_id"]]["basis"] == "run"
                ]
                self.assertEqual(cover["ran"], bool(ran_checks))
                if exp["mutants"]:
                    self.assertIn("removed-behaviour-survives", ran_checks)
                for f in findings:
                    if f["proof"]["type"] == "reproduction":
                        self.assertTrue(cover["ran"])
                self.assertEqual(
                    card["top_finding"], findings[0]["id"] if findings else None
                )
                # A skipped mutation run does not stop the area being rated from
                # the checks that were decided.
                self.assertEqual(card["verdict"], verdict)
                self.assertEqual(doc["scorecard"]["overall"], verdict)
                self.assertEqual(doc["scorecard"]["blockers"], [])
                self.assertIsNone(card["not_assessed_reason"])
                self.assertIsNone(cover["not_assessed_reason"])

    def test_ac_13_1_and_13_2_each_case_has_its_expected_result(self):
        def findings(name: str) -> list[dict]:
            return FIXTURE_EXPECTATIONS[name]["findings_json"]["findings"]

        # AC-13-1: a test that passes despite removed behaviour is a finding.
        survives = findings("survives-removed-behaviour")
        self.assertEqual(
            [f["check_id"] for f in survives], ["removed-behaviour-survives"]
        )
        # AC-13-1: distinct lower and integration contracts are no finding.
        distinct = FIXTURE_EXPECTATIONS["distinct-contracts"]
        self.assertEqual(findings("distinct-contracts"), [])
        self.assertEqual(row_of(distinct, "duplicate-failure-mode")["status"], "pass")
        # AC-13-1: tool unavailable or time budget hit is Not assessed, run partial.
        for name in ("mutation-tool-unavailable", "mutation-time-budget-hit"):
            exp = FIXTURE_EXPECTATIONS[name]
            self.assertEqual(row_of(exp, "mutation-run")["status"], "not-assessed")
            self.assertEqual(exp["run_state"], "partial")
            self.assertEqual(findings(name), [])
        # AC-13-2: an assertion-free test and a tautological test each yield a finding.
        self.assertEqual(
            [f["check_id"] for f in findings("assertion-free-test")],
            ["assertion-free-test"],
        )
        self.assertEqual(
            [f["check_id"] for f in findings("tautological-test")],
            ["tautological-assertion"],
        )


if __name__ == "__main__":
    unittest.main()
