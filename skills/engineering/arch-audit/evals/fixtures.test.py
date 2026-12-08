"""Self-tests for the arch-audit evals: the fixtures generate the same repos every
time and hold the planted cycles and the guarded adapter (each one shown by
importing the generated code in a subprocess), and expectations.json is valid v2
findings plus check statuses that agree with the fixtures and with each other.

Needs only the standard library and git. No network or claude call is made.

Run: python3 -B skills/engineering/arch-audit/evals/fixtures.test.py
"""

from __future__ import annotations

import ast
import copy
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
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
# #751 Q12-1: a repo with fewer commits than this reports change coupling Not assessed.
MIN_COMMITS_FOR_CO_CHANGE = 30
# Checks every fixture exercises: Python imports and a git history.
ALWAYS_APPLICABLE = {"import-cycle", "change-coupling"}
# The checks checks.py decides from the files; the playbook's other five are
# judged, and a fixture records a result its files support for each.
RUN_BY_CODE = {"import-cycle", "pass-through-layer", "change-coupling"}
JUDGED_PASS = {
    "initialization-cycle": ["state-ownership"],
    "deliberate-adapter": [
        "dependency-direction",
        "boundary-crossing",
        "failure-isolation",
        "test-seam",
    ],
    "unproven-cycle": [],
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


def commit_count(repo: Path) -> int:
    return int(git_out(repo, "rev-list", "--count", "HEAD"))


def row_of(exp: dict, check_id: str) -> dict:
    return next(c for c in exp["checks"] if c["check_id"] == check_id)


def run_in_src(repo: Path, code: str) -> subprocess.CompletedProcess[str]:
    """Run `code` with the fixture's src/ as the working directory and import root."""
    return subprocess.run(
        [sys.executable, "-B", "-c", code],
        cwd=repo / "src",
        env={"PATH": os.environ.get("PATH", "")},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


# ------------------------------------------------------------------ import graph


def import_graph(repo: Path) -> dict[str, set[str]]:
    """Module name to the modules in src/ it imports (anywhere in its body)."""
    modules = {
        Path(rel).stem for rel in tracked(repo) if re.fullmatch(r"src/\w+\.py", rel)
    }
    graph: dict[str, set[str]] = {}
    for name in modules:
        tree = ast.parse((repo / "src" / f"{name}.py").read_text())
        found: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                found.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                found.add(node.module.split(".")[0])
        graph[name] = found & modules
    return graph


def cycle_files(repo: Path) -> set[str]:
    """The src/ files that sit on an import cycle (mutually reachable modules)."""
    graph = import_graph(repo)

    def reach(start: str) -> set[str]:
        seen: set[str] = set()
        todo = list(graph[start])
        while todo:
            node = todo.pop()
            if node not in seen:
                seen.add(node)
                todo.extend(graph[node])
        return seen

    return {f"src/{name}.py" for name in graph if name in reach(name)}


# ---------------------------------------------------------------- behaviour demos
# Each planted cycle (and the guard) is shown by importing the generated code in
# a subprocess. A demo takes the test case, the repo path and the item from
# expectations.json; the keys are the item `id`s there.

Demo = Callable[[unittest.TestCase, Path, dict], None]


def demo_registry_imports_before_defining(case, repo, item):
    # The entry point imports registry first: registry imports formatters before
    # it defines `register`, and formatters imports `register` back.
    broken = run_in_src(repo, "import app")
    case.assertNotEqual(broken.returncode, 0)
    case.assertIn(item["observed"], broken.stderr)
    # Loading formatters first (as a test of formatters would) hides it.
    works = run_in_src(repo, "import formatters, app; app.main()")
    case.assertEqual(works.returncode, 0, works.stderr)
    case.assertEqual(works.stdout, "a-1,3\na-2,5\n")


def demo_adapter_forwards_only(case, repo, item):
    code = """\
import json
import orders
from mail_adapter import MailAdapter
from recording_notifier import RecordingNotifier


class Client:
    def __init__(self):
        self.payloads = []

    def deliver(self, payload):
        self.payloads.append(payload)


client = Client()
recording = RecordingNotifier()
order = {"id": "o-1", "email": "a@example.invalid"}
orders.confirm(order, MailAdapter(client, "shop@example.invalid"))
orders.confirm(order, recording)
public = sorted(n for n in vars(MailAdapter) if not n.startswith("_"))
print(json.dumps({"payloads": client.payloads, "sent": recording.sent, "public": public}))
"""
    proc = run_in_src(repo, code)
    case.assertEqual(proc.returncode, 0, proc.stderr)
    out = json.loads(proc.stdout)
    # One public method, forwarding to the client with the vendor's payload keys.
    case.assertEqual(out["public"], ["send"])
    subject, body = "Order o-1 confirmed", "Thanks for your order."
    case.assertEqual(
        out["payloads"],
        [
            {
                "from": "shop@example.invalid",
                "to": "a@example.invalid",
                "subject": subject,
                "text": body,
            }
        ],
    )
    # The second implementation takes the same calls: the layer has two uses.
    case.assertEqual(out["sent"], [["a@example.invalid", subject, body]])


def demo_cycle_loads_in_either_order(case, repo, item):
    calls = (
        "import orders, customers; "
        "print(customers.spend('c-1', [{'id': 'o-1', 'customer': 'c-1', 'lines': [{'cents': 5}]}]), "
        "orders.label({'id': 'o-1', 'customer': 'c-2'}))"
    )
    for first in ("orders", "customers"):
        with case.subTest(first=first):
            proc = run_in_src(repo, f"import {first}; {calls}")
            case.assertEqual(proc.returncode, 0, proc.stderr)
            case.assertEqual(proc.stdout, "5 Bo: o-1\n")


DEMOS: dict[str, Demo] = {
    "registry-imports-before-defining": demo_registry_imports_before_defining,
    "adapter-forwards-only": demo_adapter_forwards_only,
    "cycle-loads-in-either-order": demo_cycle_loads_in_either_order,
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
                self.assertEqual(head(self.first[name]), head(self.second[name]))

    def test_regenerating_over_an_earlier_copy_gives_the_same_commits(self):
        again = fixtures.generate(
            self.root / "first", only=["initialization-cycle", "unproven-cycle"]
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
            fixtures.generate(self.first["initialization-cycle"])

    def test_the_planted_cycles_and_guards_are_in_the_fixtures(self):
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

    def test_every_planted_cycle_and_guard_is_shown_by_running_the_code(self):
        ids = []
        for name, exp in FIXTURE_EXPECTATIONS.items():
            for item in exp["planted"] + exp["guards"]:
                ids.append(item["id"])
                with self.subTest(fixture=name, item=item["id"]):
                    DEMOS[item["id"]](self, self.first[name], item)
        self.assertEqual(sorted(ids), sorted(DEMOS))

    def test_a_cycle_is_planted_exactly_where_the_imports_form_one(self):
        # The import graph is parsed from the generated code, not from the
        # expectations, so a changed import moves this test.
        for name, exp in FIXTURE_EXPECTATIONS.items():
            repo = self.first[name]
            cycles = cycle_files(repo)
            planted = [p for p in exp["planted"] if p["check_id"] == "import-cycle"]
            with self.subTest(name):
                self.assertEqual(
                    row_of(exp, "import-cycle")["status"],
                    "fail" if cycles else "pass",
                )
                self.assertEqual(
                    {rel for p in planted for rel in p["paths"]},
                    cycles,
                )

    def test_the_adapter_layer_is_not_on_a_cycle_and_order_code_does_not_import_it(
        self,
    ):
        graph = import_graph(self.first["deliberate-adapter"])
        self.assertEqual(graph["mail_adapter"], {"ports"})
        self.assertEqual(graph["orders"], set())

    def test_the_lead_cycle_has_no_import_time_use_of_the_other_module(self):
        # What the expected finding's static proof says: each module names the
        # other only inside function bodies, never at module level.
        repo = self.first["unproven-cycle"]
        for mod, other in (("orders", "customers"), ("customers", "orders")):
            tree = ast.parse((repo / "src" / f"{mod}.py").read_text())
            top_level = [
                n
                for n in tree.body
                if not isinstance(
                    n, (ast.Import, ast.ImportFrom, ast.FunctionDef, ast.Expr)
                )
            ]
            with self.subTest(mod):
                for node in top_level:
                    names = {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}
                    self.assertNotIn(other, names)
                inside = [
                    n.id
                    for fn in tree.body
                    if isinstance(fn, ast.FunctionDef)
                    for n in ast.walk(fn)
                    if isinstance(n, ast.Name)
                ]
                self.assertIn(other, inside)

    def test_change_coupling_is_not_assessed_below_the_commit_minimum(self):
        # #751 Q12-1: under 30 commits in total the row is Not assessed, and the
        # reason states the count the run saw.
        for name, repo in self.first.items():
            count = commit_count(repo)
            row = row_of(FIXTURE_EXPECTATIONS[name], "change-coupling")
            with self.subTest(name):
                self.assertLess(count, MIN_COMMITS_FOR_CO_CHANGE)
                self.assertEqual(row["status"], "not-assessed")
                self.assertTrue(row["reason"].startswith(f"{count} commits in total"))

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

    def test_every_expected_document_passes_the_strict_verdict_gate(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            with self.subTest(name):
                self.assertEqual(
                    status.verdict_problems(exp["findings_json"], require_planned=True),
                    [],
                )

    def test_the_validator_rejects_a_broken_document(self):
        doc = copy.deepcopy(
            FIXTURE_EXPECTATIONS["initialization-cycle"]["findings_json"]
        )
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
                    self.assertEqual(row["reason"] is None, decided)

    def test_a_check_applies_exactly_where_the_fixture_exercises_it(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            exercised = {i["check_id"] for i in exp["planted"] + exp["guards"]}
            exercised |= ALWAYS_APPLICABLE
            applicable = {
                c["check_id"]
                for c in exp["checks"]
                if c["status"] != "not-applicable" and c["check_id"] in RUN_BY_CODE
            }
            with self.subTest(name):
                self.assertEqual(applicable, exercised)
                for row in exp["checks"]:
                    if row["status"] == "not-applicable":
                        self.assertEqual(
                            row["reason"], f"no {CATALOG[row['check_id']]['needs']}"
                        )

    def test_each_judged_check_passes_or_is_not_applicable_as_the_files_say(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            for row in exp["checks"]:
                if row["check_id"] in RUN_BY_CODE:
                    continue
                with self.subTest(fixture=name, check=row["check_id"]):
                    want = (
                        "pass"
                        if row["check_id"] in JUDGED_PASS[name]
                        else "not-applicable"
                    )
                    self.assertEqual(row["status"], want)

    def test_each_failed_check_has_a_finding_and_each_finding_a_failed_check(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            failed = {c["check_id"] for c in exp["checks"] if c["status"] == "fail"}
            findings = exp["findings_json"]["findings"]
            with self.subTest(name):
                self.assertEqual({f["check_id"] for f in findings}, failed)
                for finding in findings:
                    self.assertEqual(finding["domain"], "arch")
                    self.assertEqual(
                        finding["key"],
                        f"arch:{finding['check_id']}:{finding['evidence'][0]['ref']}",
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

    def test_high_needs_a_reproduced_consequence_and_a_lead_is_never_high(self):
        # Spec 12 and #751 Q12-1: a cycle is a lead (Low, unverified) until a
        # consequence is shown; v2 has no candidate field, so the lead is
        # encoded by severity, confidence, proof and verification together.
        for name, exp in FIXTURE_EXPECTATIONS.items():
            planted = {p["paths"][0]: p for p in exp["planted"]}
            for finding in exp["findings_json"]["findings"]:
                item = planted[finding["evidence"][0]["ref"]]
                with self.subTest(fixture=name, finding=finding["id"]):
                    if item["consequence"] == "reproduced":
                        self.assertEqual(finding["severity"], "high")
                        self.assertEqual(finding["confidence"], "high")
                        self.assertEqual(finding["proof"]["type"], "reproduction")
                        self.assertEqual(finding["verification"], "verified")
                        self.assertIn(item["observed"], finding["proof"]["detail"])
                    else:
                        self.assertEqual(item["consequence"], "none")
                        self.assertEqual(finding["severity"], "low")
                        self.assertNotEqual(finding["confidence"], "high")
                        self.assertEqual(finding["proof"]["type"], "static")
                        self.assertEqual(finding["verification"], "unverified")
                        self.assertTrue(finding["limitations"])

    def test_ac_12_1_cycle_with_a_consequence_is_a_finding_adapter_is_none_unproven_is_a_lead(
        self,
    ):
        proven = FIXTURE_EXPECTATIONS["initialization-cycle"]
        self.assertEqual(row_of(proven, "import-cycle")["status"], "fail")
        self.assertEqual(
            [f["severity"] for f in proven["findings_json"]["findings"]], ["high"]
        )

        adapter = FIXTURE_EXPECTATIONS["deliberate-adapter"]
        self.assertEqual(row_of(adapter, "pass-through-layer")["status"], "pass")
        self.assertEqual(row_of(adapter, "import-cycle")["status"], "pass")
        self.assertEqual(adapter["findings_json"]["findings"], [])
        self.assertEqual(adapter["planted"], [])

        lead = FIXTURE_EXPECTATIONS["unproven-cycle"]
        self.assertEqual(row_of(lead, "import-cycle")["status"], "fail")
        lead_findings = lead["findings_json"]["findings"]
        self.assertEqual(len(lead_findings), 1)
        self.assertNotEqual(lead_findings[0]["severity"], "high")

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
        decided = [r for r in rows if r["status"] in ("pass", "fail")]
        self.assertEqual(
            cover["planned_methods"],
            [r["check_id"] for r in rows if r["status"] != "not-applicable"],
        )
        self.assertTrue(card["applies"])
        self.assertTrue(cover["read"])
        self.assertEqual(cover["skipped_methods"], skipped)
        self.assertEqual(
            cover["ran"],
            any(f["proof"]["type"] == "reproduction" for f in findings),
        )
        self.assertEqual(card["top_finding"], findings[0]["id"] if findings else None)
        # A skipped check (co-change on a short history) does not stop the area
        # being rated from the checks that were decided.
        self.assertTrue(decided)
        want = {
            "blocker": "not_ready",
            "high": "ready_with_fixes",
            "med": "ready_with_fixes",
        }
        self.assertEqual(
            card["verdict"],
            want.get(findings[0]["severity"], "ready") if findings else "ready",
        )
        self.assertIsNone(card["not_assessed_reason"])
        self.assertEqual(cover["not_assessed_reason"], card["not_assessed_reason"])


if __name__ == "__main__":
    unittest.main()
