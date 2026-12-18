"""Self-tests for the arch-audit playbook and its deterministic rules in checks.py.

Behaviour, not structure: the rules run over the arch-audit fixtures (the statuses,
verdicts and findings in evals/expectations.json) and over inline cases that pin
each threshold edge, each exclusion and each way a diagram or a command can go
wrong. The playbook's tables are parsed and compared with checks.py, and the
playbook's own commands are run against a fixture repo to show the repo is left
byte for byte as it was.

Needs only the standard library and git. No network or claude call is made. The
repo-audit render.py is loaded from the checkout here, to prove its sanitizer
accepts the generated SVG; checks.py never imports it.

Run: python3 -B skills/engineering/arch-audit/playbook.test.py
"""

from __future__ import annotations

import ast
import copy
import hashlib
import html
import importlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import ModuleType
from typing import Any, ClassVar, cast

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[2]
sys.path.insert(0, str(HERE / "evals"))
import fixtures


def load_module(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    cast(SourceFileLoader, spec.loader).exec_module(module)
    return module


checks = load_module("arch_checks", HERE / "checks.py")
migrate_findings = load_module(
    "migrate_findings", REPO_ROOT / "shared" / "audit" / "migrate_findings.py"
)
REPO_AUDIT = REPO_ROOT / "skills" / "engineering" / "repo-audit"
render = load_module("repo_audit_render", REPO_AUDIT / "render.py")

EXPECTATIONS = json.loads((HERE / "evals" / "expectations.json").read_text())
CATALOG = EXPECTATIONS["checks"]
FIXTURE_EXPECTATIONS = EXPECTATIONS["fixtures"]

DAY = 86400
BASE = 1_700_000_000


def git_out(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout


def source_texts(repo: Path) -> dict[str, str]:
    return {
        rel: (repo / rel).read_text()
        for rel in git_out(repo, "ls-files").split()
        if rel.endswith(".py")
    }


def history_of(repo: Path) -> list:
    return checks.parse_log(
        git_out(
            repo,
            "log",
            "--name-only",
            "--no-renames",
            f"--format={checks.LOG_FORMAT}",
            "HEAD",
        )
    )


def commit(n: int, files, day: int | None = None, parents: int = 1, subject="change"):
    when = BASE + (n if day is None else day) * DAY
    return checks.Commit(f"{n:040x}", when, parents, subject, tuple(files))


def pairs_of(result: dict) -> list[list[str]]:
    return [p["files"] for p in result["pairs"]]


def drawn(svg: str) -> tuple[set[str], set[tuple[str, str]]]:
    """The nodes and edges an SVG draws, read here without checks.py's parser."""
    nodes = {html.unescape(n) for n in re.findall(r'data-node="([^"]*)"', svg)}
    edges = {
        (html.unescape(a), html.unescape(b))
        for a, b in re.findall(r'data-from="([^"]*)" data-to="([^"]*)"', svg)
    }
    return nodes, edges


def snapshot(root: Path) -> dict[str, str]:
    """Every path under root with a hash of its bytes (.git included)."""
    out = {}
    for path in sorted(root.rglob("*")):
        key = str(path.relative_to(root))
        out[key] = (
            hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else "dir"
        )
    return out


# ------------------------------------------------------- the fixtures' results


# The checks the fixtures run; the playbook's other five are judged, and a fixture lists them not-applicable.
FIXTURE_RUN = ("import-cycle", "pass-through-layer", "change-coupling")
# The judged checks each fixture's files pass; the rest are not applicable.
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


class FixtureTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.repos = fixtures.generate(cls.root / "fx")

    @staticmethod
    def wrapper_layers(repo: Path) -> list[dict[str, Any]]:
        """The forwarding layers of a fixture, with the facts the rule needs."""
        texts = source_texts(repo)
        notifiers = sum(
            len(re.findall(r"^class \w+\(Notifier\)", t, re.MULTILINE))
            for t in texts.values()
        )
        adr = repo / "docs/adr/0001-keep-the-mail-adapter.md"
        if "src/mail_adapter.py" not in texts:
            return []
        return [
            {
                "path": "src/mail_adapter.py",
                "forwards_only": True,
                "recorded_decision": adr.is_file()
                and "src/mail_adapter.py" in adr.read_text(),
                "implementations": notifiers,
            }
        ]

    def rows_for(self, repo: Path) -> list[dict[str, Any]]:
        graph = checks.parse_imports(source_texts(repo))
        graph["cycles"] = checks.find_cycles(graph["edges"])
        return [
            checks.import_cycle_row(graph),
            checks.wrapper_layer_row(self.wrapper_layers(repo)),
            checks.change_coupling(history_of(repo))["row"],
            *(
                row(check_id)
                if check_id in JUDGED_PASS[repo.name]
                else row(check_id, applicable=False, evidence=[])
                for check_id in checks.NEEDS
                if check_id not in FIXTURE_RUN
            ),
        ]


class FixtureResultTests(FixtureTestCase):
    def test_every_fixture_gets_the_statuses_and_reasons_expected(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            rows = self.rows_for(self.repos[name])
            result = checks.evaluate({"checks": rows})
            with self.subTest(name):
                self.assertEqual(
                    [
                        (c["check_id"], c["status"], c["reason"])
                        for c in result["checks"]
                    ],
                    [(c["check_id"], c["status"], c["reason"]) for c in exp["checks"]],
                )

    def test_every_fixture_gets_its_run_state_verdict_and_coverage(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            doc = exp["findings_json"]
            card, cover = doc["scorecard"]["areas"][0], doc["coverage"][0]
            result = checks.evaluate(
                {"checks": self.rows_for(self.repos[name]), "findings": doc["findings"]}
            )
            with self.subTest(name):
                self.assertEqual(result["run_state"], exp["run_state"])
                self.assertEqual(result["area"]["verdict"], card["verdict"])
                self.assertEqual(
                    result["area"]["not_assessed_reason"], card["not_assessed_reason"]
                )
                self.assertEqual(result["area"]["top_finding"], card["top_finding"])
                self.assertEqual(result["area"]["unmatched_failures"], [])
                self.assertEqual(result["coverage"]["ran"], cover["ran"])
                self.assertEqual(
                    result["coverage"]["skipped_methods"], cover["skipped_methods"]
                )
                self.assertEqual(
                    result["coverage"]["primary_methods"], cover["primary_methods"]
                )

    def test_every_expected_finding_is_sound_and_a_valid_v2_document(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            doc = exp["findings_json"]
            with self.subTest(name):
                self.assertEqual(migrate_findings.validate(doc), [])
                for finding in doc["findings"]:
                    self.assertEqual(checks.validate_finding(finding), [])

    def test_the_planted_cycles_are_the_ones_the_parser_finds(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            planted = [p for p in exp["planted"] if p["check_id"] == "import-cycle"]
            graph = checks.parse_imports(source_texts(self.repos[name]))
            with self.subTest(name):
                self.assertEqual(
                    [sorted(p["paths"]) for p in planted],
                    checks.find_cycles(graph["edges"]),
                )

    def test_the_diagram_of_each_fixture_matches_its_parsed_imports(self):
        for name in FIXTURE_EXPECTATIONS:
            graph = checks.parse_imports(source_texts(self.repos[name]))
            graph["cycles"] = checks.find_cycles(graph["edges"])
            svg = checks.render_svg(graph)
            with self.subTest(name):
                self.assertEqual(checks.diagram_problems(svg, graph), [])
                self.assertEqual(render.markup_problems(svg), [])
                self.assertEqual(checks.external_urls(svg), [])

    def test_a_history_under_the_floor_reports_the_decided_reason(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            result = checks.change_coupling(history_of(self.repos[name]))
            want = next(c for c in exp["checks"] if c["check_id"] == "change-coupling")
            with self.subTest(name):
                self.assertFalse(result["assessed"])
                self.assertEqual(result["reason"], want["reason"])
                self.assertEqual(
                    result["statement"], f"Co-change: Not assessed, {want['reason']}."
                )


# ---------------------------------------------------------------- import graph


def parsed(files: dict[str, str]) -> dict:
    return checks.parse_imports(files)


class ImportGraphTests(unittest.TestCase):
    def test_imports_resolve_to_the_files_they_name(self):
        cases = {
            "absolute module": (
                {"src/a.py": "import b\n", "src/b.py": ""},
                [["src/a.py", "src/b.py"]],
            ),
            "from-import of a module": (
                {
                    "pkg/a.py": "from pkg import b\n",
                    "pkg/b.py": "",
                    "pkg/__init__.py": "",
                },
                [["pkg/a.py", "pkg/b.py"]],
            ),
            "from-import of a name in a module": (
                {"pkg/a.py": "from pkg.b import thing\n", "pkg/b.py": ""},
                [["pkg/a.py", "pkg/b.py"]],
            ),
            "dotted import takes the longest file": (
                {
                    "pkg/a.py": "import pkg.b.c\n",
                    "pkg/b/c.py": "",
                    "pkg/__init__.py": "",
                },
                [["pkg/a.py", "pkg/b/c.py"]],
            ),
            "a package is its __init__": (
                {"a.py": "import pkg\n", "pkg/__init__.py": ""},
                [["a.py", "pkg/__init__.py"]],
            ),
            "relative from the folder": (
                {"pkg/a.py": "from . import b\n", "pkg/b.py": ""},
                [["pkg/a.py", "pkg/b.py"]],
            ),
            "relative into a module": (
                {"pkg/a.py": "from .b import thing\n", "pkg/b.py": ""},
                [["pkg/a.py", "pkg/b.py"]],
            ),
            "relative one level up": (
                {"pkg/sub/a.py": "from .. import b\n", "pkg/b.py": ""},
                [["pkg/sub/a.py", "pkg/b.py"]],
            ),
            "relative to the package itself": (
                {"pkg/a.py": "from . import helper\n", "pkg/__init__.py": ""},
                [["pkg/a.py", "pkg/__init__.py"]],
            ),
            "an import inside a function counts": (
                {"a.py": "def f():\n    import b\n", "b.py": ""},
                [["a.py", "b.py"]],
            ),
            "a library is external": (
                {"a.py": "import os\nimport requests\nfrom json import loads\n"},
                [],
            ),
            "a file importing itself adds no edge": ({"a.py": "import a\n"}, []),
            "a star import takes the module": (
                {"a.py": "from b import *\n", "b.py": ""},
                [["a.py", "b.py"]],
            ),
        }
        for label, (files, edges) in cases.items():
            with self.subTest(label):
                self.assertEqual(parsed(files)["edges"], edges)

    def test_the_nearest_file_wins_and_a_tie_is_reported_not_guessed(self):
        near = parsed({"a/m.py": "import utils\n", "a/utils.py": "", "b/utils.py": ""})
        self.assertEqual(near["edges"], [["a/m.py", "a/utils.py"]])
        tie = parsed({"m.py": "import utils\n", "a/utils.py": "", "b/utils.py": ""})
        self.assertEqual(tie["edges"], [])
        self.assertEqual(
            tie["ambiguous"],
            [
                {
                    "path": "m.py",
                    "import": "utils",
                    "candidates": ["a/utils.py", "b/utils.py"],
                }
            ],
        )

    def test_a_file_the_parser_cannot_read_is_reported_with_its_reason(self):
        graph = parsed(
            {
                "ok.py": "import broken\n",
                "broken.py": "def (:\n",
                "web/app.ts": "import x from './x'\n",
                "lib.go": "package lib\n",
            }
        )
        self.assertEqual(graph["nodes"], ["ok.py"])
        reasons = {u["path"]: u["reason"] for u in graph["unparsed"]}
        self.assertEqual(
            reasons,
            {
                "broken.py": "syntax error at line 1",
                "lib.go": "no import parser for .go files",
                "web/app.ts": "no import parser for .ts files",
            },
        )

    def test_two_files_that_are_one_module_are_an_error(self):
        with self.assertRaises(ValueError):
            parsed({"a/__init__.py": "", "a.py": ""})

    def test_only_source_files_are_read(self):
        self.assertEqual(
            checks.source_files(
                ["b.py", "README.md", "a.ts", "x.json", "b.py", "Makefile"]
            ),
            ["a.ts", "b.py"],
        )

    def test_cycles_are_the_groups_of_files_that_reach_each_other(self):
        cases = {
            "none": ([["a", "b"], ["b", "c"]], []),
            "a self import": ([["a", "a"]], []),
            "two files": ([["a", "b"], ["b", "a"]], [["a", "b"]]),
            "three files": ([["a", "b"], ["b", "c"], ["c", "a"]], [["a", "b", "c"]]),
            "two apart": (
                [["a", "b"], ["b", "a"], ["x", "y"], ["y", "x"], ["a", "x"]],
                [["a", "b"], ["x", "y"]],
            ),
            "a tail off a cycle": ([["a", "b"], ["b", "a"], ["b", "t"]], [["a", "b"]]),
            "a diamond is not a cycle": (
                [["a", "b"], ["a", "c"], ["b", "d"], ["c", "d"]],
                [],
            ),
        }
        for label, (edges, want) in cases.items():
            with self.subTest(label):
                self.assertEqual(checks.find_cycles(edges), want)

    def test_a_long_chain_does_not_overflow_the_stack(self):
        edges = [[f"f{i}", f"f{i + 1}"] for i in range(5000)] + [["f5000", "f0"]]
        self.assertEqual(len(checks.find_cycles(edges)[0]), 5001)


class ImportCycleRowTests(unittest.TestCase):
    CYCLE: ClassVar[dict] = {"nodes": ["a", "b"], "edges": [["a", "b"], ["b", "a"]]}
    CLEAN: ClassVar[dict] = {"nodes": ["a", "b"], "edges": [["a", "b"]]}

    def status(self, graph: dict) -> tuple[str, str | None]:
        row = checks.import_cycle_row({"unparsed": [], "ambiguous": [], **graph})
        return checks.evaluate({"checks": [row]})["checks"][0]["status"], row.get(
            "missing"
        )

    def test_a_cycle_fails_even_when_other_files_were_unreadable(self):
        graph = {
            **self.CYCLE,
            "unparsed": [{"path": "x.go", "reason": "no import parser for .go files"}],
        }
        self.assertEqual(self.status(graph)[0], "fail")

    def test_a_clean_graph_passes(self):
        self.assertEqual(self.status(self.CLEAN), ("pass", None))

    def test_a_clean_graph_with_unreadable_files_is_not_a_pass(self):
        graph = {
            **self.CLEAN,
            "unparsed": [{"path": "x.go", "reason": "no import parser for .go files"}],
        }
        status, reason = self.status(graph)
        self.assertEqual(status, "not-assessed")
        self.assertEqual(
            reason, "Needs X: an import parser (no import parser for .go files)"
        )

    def test_a_clean_graph_with_ambiguous_imports_is_not_a_pass(self):
        graph = {
            **self.CLEAN,
            "ambiguous": [{"path": "a", "import": "u", "candidates": []}],
        }
        self.assertEqual(
            self.status(graph), ("not-assessed", "1 imports name more than one file")
        )

    def test_no_source_file_at_all_is_not_applicable(self):
        self.assertEqual(self.status({"nodes": [], "edges": []})[0], "not-applicable")


# -------------------------------------------------------------------- diagram

HOSTILE_NAMES = {
    "markup": "src/<script>alert(1)</script>.py",
    "quotes": "src/a\"b'c.py",
    "ampersand": "src/a&b.py",
    "template token": "src/{{x}}.py",
    "closing tag": "src/</text></g>.py",
}


def two_cycle_graph() -> dict:
    return {
        "nodes": ["a.py", "b.py", "c.py"],
        "edges": [["a.py", "b.py"], ["b.py", "a.py"], ["c.py", "a.py"]],
        "cycles": [["a.py", "b.py"]],
    }


class DiagramTests(unittest.TestCase):
    GRAPHS: ClassVar[dict] = {
        "a cycle with a tail": two_cycle_graph(),
        "a chain": {"nodes": ["a", "b", "c"], "edges": [["a", "b"], ["b", "c"]]},
        "one file": {"nodes": ["only.py"], "edges": []},
        "disconnected": {"nodes": ["a", "b", "c", "d"], "edges": [["a", "b"]]},
        "a diamond": {
            "nodes": ["a", "b", "c", "d"],
            "edges": [["a", "b"], ["a", "c"], ["b", "d"], ["c", "d"]],
        },
        "a deep chain": {
            "nodes": [f"m{i}.py" for i in range(12)],
            "edges": [[f"m{i}.py", f"m{i + 1}.py"] for i in range(11)],
        },
    }

    def test_the_diagram_draws_exactly_the_nodes_and_edges_of_the_graph(self):
        for label, graph in self.GRAPHS.items():
            with self.subTest(label):
                svg = checks.render_svg(graph)
                nodes, edges = drawn(svg)
                self.assertEqual(nodes, set(graph["nodes"]))
                self.assertEqual(edges, {tuple(e) for e in graph["edges"]})
                self.assertEqual(checks.diagram_problems(svg, graph), [])

    def test_the_output_is_deterministic(self):
        graph = two_cycle_graph()
        self.assertEqual(
            checks.render_svg(graph), checks.render_svg(copy.deepcopy(graph))
        )

    def test_the_markup_is_accepted_by_the_page_sanitizer_and_by_the_checker(self):
        for label, graph in self.GRAPHS.items():
            svg = checks.render_svg(graph)
            with self.subTest(label):
                self.assertEqual(render.markup_problems(svg), [])
                self.assertEqual(checks.svg_problems(svg), [])

    def test_names_are_escaped_and_survive_the_round_trip(self):
        for label, name in HOSTILE_NAMES.items():
            graph = {"nodes": [name, "ok.py"], "edges": [[name, "ok.py"]]}
            svg = checks.render_svg(graph)
            with self.subTest(label):
                self.assertEqual(render.markup_problems(svg), [])
                self.assertEqual(checks.diagram_problems(svg, graph), [])
                self.assertNotIn("<script", svg)

    def test_every_tag_attribute_and_colour_variable_is_one_the_page_allows(self):
        self.assertLessEqual(checks.SVG_TAGS, render._SVG_TAGS)
        self.assertLessEqual(checks.SVG_ATTRS, render._SVG_ATTRS | render._GLOBAL_ATTRS)
        template = (REPO_AUDIT / "template.html").read_text()
        defined = set(re.findall(r"--([a-z0-9-]+)\s*:", template))
        self.assertLessEqual(checks.CSS_VARS, defined)

    def test_an_extra_or_missing_node_or_edge_is_reported_in_both_directions(self):
        graph = two_cycle_graph()
        svg = checks.render_svg(graph)
        edge = '<g data-from="c.py" data-to="a.py">'
        node = '<g data-node="c.py">'
        extra_node = svg.replace(
            "</svg>", '<g data-node="ghost.py"><text>ghost.py</text></g></svg>'
        )
        extra_edge = svg.replace(
            "</svg>", '<g data-from="a.py" data-to="c.py"><line x1="0"/></g></svg>'
        )
        no_edge = re.sub(re.escape(edge) + r".*?</g>", "", svg, flags=re.DOTALL)
        no_node = re.sub(re.escape(node) + r".*?</g>", "", svg, flags=re.DOTALL)
        relabelled = svg.replace(">c.py</text>", ">d.py</text>")
        cases = {
            "extra node": (
                extra_node,
                "extra node, not in the parsed imports: ghost.py",
            ),
            "extra edge": (
                extra_edge,
                "extra edge, not in the parsed imports: a.py -> c.py",
            ),
            "missing edge": (
                no_edge,
                "missing edge, in the parsed imports: c.py -> a.py",
            ),
            "missing node": (no_node, "an edge ends at c.py, which is not drawn"),
            "wrong label": (relabelled, "node c.py is labelled 'd.py'"),
        }
        for label, (changed, message) in cases.items():
            with self.subTest(label):
                self.assertIn(message, checks.diagram_problems(changed, graph))

    def test_a_diagram_that_leaves_out_a_file_of_a_reported_cycle_is_refused(self):
        graph = two_cycle_graph()
        part = checks.render_svg(checks.subgraph(graph, ["a.py", "c.py"]))
        self.assertIn(
            "missing node of a reported cycle: b.py",
            checks.diagram_problems(part, graph),
        )

    def test_a_part_of_the_graph_is_checked_against_the_part_it_shows(self):
        graph = {
            "nodes": ["a", "b", "c"],
            "edges": [["a", "b"], ["b", "c"], ["a", "c"]],
        }
        part = checks.subgraph(graph, ["a", "b"])
        self.assertEqual(part, {"nodes": ["a", "b"], "edges": [["a", "b"]]})
        svg = checks.render_svg(part)
        self.assertEqual(checks.diagram_problems(svg, graph), [])
        # Dropping an edge between two drawn files is an omission.
        bare = checks.render_svg({"nodes": ["a", "b"], "edges": []})
        self.assertIn(
            "missing edge, in the parsed imports: a -> b",
            checks.diagram_problems(bare, graph),
        )
        with self.assertRaises(ValueError):
            checks.subgraph(graph, ["a", "nope"])

    def test_unsafe_markup_is_refused(self):
        base = checks.render_svg({"nodes": ["a"], "edges": []})
        cases = {
            "a script": base.replace("</svg>", "<script>1</script></svg>"),
            "an event handler": base.replace("<rect", '<rect onclick="x()"'),
            "a style attribute": base.replace("<rect", '<rect style="fill:red"'),
            "a hex colour": base.replace('fill="var(--surface)"', 'fill="#fff"'),
            "a named colour": base.replace('fill="var(--surface)"', 'fill="red"'),
            "an unknown variable": base.replace("var(--surface)", "var(--nope)"),
            "a link": base.replace("</svg>", '<a href="#x">x</a></svg>'),
            "an image": base.replace("</svg>", '<image width="1"/></svg>'),
            "a namespace URL": base.replace(
                "<svg ", '<svg xmlns="http://www.w3.org/2000/svg" ', 1
            ),
            "an href to a URL": base.replace(
                "</svg>", '<g href="https://cdn.invalid/x.svg"/></svg>'
            ),
        }
        for label, svg in cases.items():
            with self.subTest(label):
                self.assertTrue(checks.svg_problems(svg))

    def test_a_graph_that_cannot_be_drawn_is_an_error(self):
        cases = {
            "empty": {"nodes": [], "edges": []},
            "an edge to a node not listed": {"nodes": ["a"], "edges": [["a", "b"]]},
            "too many files": {
                "nodes": [f"f{i}" for i in range(checks.MAX_DIAGRAM_NODES + 1)],
                "edges": [],
            },
        }
        for label, graph in cases.items():
            with self.subTest(label), self.assertRaises(ValueError):
                checks.render_svg(graph)

    def test_mermaid_source_names_the_same_nodes_and_edges_and_no_url(self):
        graph = {"nodes": ['a"b.py', "c.py"], "edges": [['a"b.py', "c.py"]]}
        source = checks.mermaid_source(graph)
        self.assertEqual(source.splitlines()[0], "graph TD")
        self.assertIn('n0["a#quot;b.py"]', source)
        self.assertIn('n1["c.py"]', source)
        self.assertIn("n0 --> n1", source)
        self.assertEqual(checks.external_urls(source), [])

    def test_a_url_is_found_in_any_form_and_a_path_is_not_one(self):
        urls = [
            "https://cdn.invalid/x.js",
            "http://a.invalid",
            "ftp://a.invalid/x",
            '<script src="//cdn.invalid/m.js">',
        ]
        for text in urls:
            with self.subTest(text):
                self.assertTrue(checks.external_urls(text))
        for text in ["src/a.py", "a//b", "docs/x.md: see #3", "a:b"]:
            with self.subTest(text):
                self.assertEqual(checks.external_urls(text), [])


# ------------------------------------------------------------------ co-change


def recent(count: int, newest: int = 1000, kind: str = "z"):
    """`count` commits ending at day `newest`, each touching a file of its own."""
    return [
        commit(1000 + i, [f"{kind}{i}.py"], day=newest - count + 1 + i)
        for i in range(count)
    ]


class CoChangeTests(unittest.TestCase):
    def pair_history(self, together: int, a_only: int, b_only: int) -> list:
        # Every commit is within a year of the newest, so all are in the window.
        both = [commit(i, ["a.py", "b.py"], day=i) for i in range(together)]
        a = [commit(100 + i, ["a.py"], day=i) for i in range(a_only)]
        b = [commit(300 + i, ["b.py"], day=i) for i in range(b_only)]
        return both + a + b

    def test_under_30_commits_in_total_is_not_assessed_and_30_is(self):
        for count, assessed in ((29, False), (30, True)):
            history = [commit(i, ["a.py", "b.py"]) for i in range(count)]
            result = checks.change_coupling(history)
            with self.subTest(count):
                self.assertEqual(result["assessed"], assessed)
                if not assessed:
                    self.assertEqual(
                        result["reason"],
                        f"{count} commits in total, under the 30 needed to assess co-change (#751 Q12-1)",
                    )
                    self.assertEqual(pairs_of(result), [])
                    self.assertTrue(result["row"]["short_history"])
                else:
                    self.assertEqual(pairs_of(result), [["a.py", "b.py"]])
                    self.assertNotIn("short_history", result["row"])

    def test_a_pair_needs_three_co_changes(self):
        filler = recent(28)
        for together, counted in ((2, False), (3, True)):
            result = checks.change_coupling(self.pair_history(together, 0, 0) + filler)
            with self.subTest(together):
                self.assertEqual(pairs_of(result) == [["a.py", "b.py"]], counted)

    def test_a_pair_needs_30_percent_of_the_less_changed_files_commits(self):
        # a and b each change in 100 commits; they change together in `together`.
        for together, counted in ((29, False), (30, True)):
            history = self.pair_history(together, 100 - together, 100 - together)
            result = checks.change_coupling(history)
            with self.subTest(together):
                self.assertEqual(pairs_of(result) == [["a.py", "b.py"]], counted)
                if counted:
                    self.assertEqual(result["pairs"][0]["share_percent"], 30)

    def test_the_share_is_of_the_less_changed_file_not_the_busier_one(self):
        # b changes in 100 commits, a in 4; together 3: 75% of a's, 3% of b's.
        history = self.pair_history(3, 1, 97)
        self.assertEqual(pairs_of(checks.change_coupling(history)), [["a.py", "b.py"]])

    def test_a_commit_over_20_files_is_dropped_and_one_of_20_is_kept(self):
        def history(size: int) -> list:
            sweeps = [
                commit(
                    i, ["a.py", "b.py"] + [f"pad{k}_{i}.py" for k in range(size - 2)]
                )
                for i in range(3)
            ]
            return sweeps + recent(27)

        for size, counted in ((20, True), (21, False)):
            result = checks.change_coupling(history(size))
            with self.subTest(size):
                self.assertEqual(["a.py", "b.py"] in pairs_of(result), counted)
                self.assertEqual(result["commits_counted"], 30 if counted else 27)

    def test_lockfiles_changelogs_and_generated_files_are_never_a_pair(self):
        cases = {
            "pnpm lockfile": "pnpm-lock.yaml",
            "nested lockfile": "app/package-lock.json",
            "changelog": "CHANGELOG.md",
            "minified": "static/app.min.js",
            "dist": "dist/bundle.js",
            "generated folder": "src/generated/api.py",
            "protobuf": "api/svc.pb.go",
        }
        for label, name in cases.items():
            history = [commit(i, ["a.py", name]) for i in range(5)] + recent(26)
            result = checks.change_coupling(history)
            with self.subTest(label):
                self.assertEqual(pairs_of(result), [])

    def test_a_repo_can_name_its_own_generated_files(self):
        history = [commit(i, ["a.py", "gen/out.py"]) for i in range(5)] + recent(26)
        self.assertEqual(
            pairs_of(checks.change_coupling(history)), [["a.py", "gen/out.py"]]
        )
        self.assertEqual(
            pairs_of(checks.change_coupling(history, generated=["gen/*"])), []
        )

    def test_dropping_a_lockfile_keeps_the_rest_of_the_commit(self):
        history = [commit(i, ["a.py", "b.py", "uv.lock"]) for i in range(3)] + recent(
            27
        )
        self.assertEqual(pairs_of(checks.change_coupling(history)), [["a.py", "b.py"]])

    def test_only_files_still_in_the_repo_are_counted_when_tracked_is_given(self):
        history = [commit(i, ["a.py", "gone.py", "b.py"]) for i in range(3)] + recent(
            27
        )
        result = checks.change_coupling(history, tracked=["a.py", "b.py"])
        self.assertEqual(pairs_of(result), [["a.py", "b.py"]])

    def test_a_window_of_50_commits_is_used_and_one_of_49_widens_to_the_whole_history(
        self,
    ):
        old = [commit(i, ["x.py", "y.py"], day=i) for i in range(40)]
        for in_window, label in ((49, "whole history"), (50, "1 year")):
            result = checks.change_coupling(old + recent(in_window))
            with self.subTest(in_window):
                self.assertEqual(result["commits_in_window"], in_window)
                self.assertEqual(result["window"], label)
                self.assertEqual(
                    pairs_of(result) == [["x.py", "y.py"]], in_window == 49
                )

    def test_a_commit_exactly_a_year_before_the_newest_is_in_the_window(self):
        newest = commit(0, ["n.py"], day=1000)
        edge = checks.Commit("e" * 40, newest.time - 365 * DAY, 1, "x", ("e.py",))
        before = checks.Commit("f" * 40, newest.time - 365 * DAY - 1, 1, "x", ("f.py",))
        result = checks.change_coupling([newest, edge, before] + recent(27, newest=900))
        self.assertEqual(result["commits_in_window"], 1 + 1 + 27)

    def test_the_squash_merge_state_is_read_from_the_history(self):
        def subjects(texts, parents=1):
            return [
                commit(i, ["a.py"], subject=t, parents=parents)
                for i, t in enumerate(texts)
            ]

        cases = {
            "a merge commit": (
                subjects(["Merge pull request #4 from x", "Add y"], parents=2)
                + subjects(["Add z"]),
                "no",
            ),
            "pull request numbers on the subjects": (
                subjects(["Add a (#1)", "Fix b (#2)", "Tidy"]),
                "yes",
            ),
            "half the subjects numbered": (subjects(["Add a (#1)", "Fix b"]), "yes"),
            "under half numbered": (
                subjects(["Add a (#1)", "Fix b", "Tidy"]),
                "unknown",
            ),
            "a linear history with no numbers": (
                subjects(["Add a", "Fix b"]),
                "unknown",
            ),
        }
        for label, (history, want) in cases.items():
            with self.subTest(label):
                self.assertEqual(checks.squash_merged(history), want)

    def test_the_statement_states_the_window_the_counts_and_the_squash_state(self):
        old = [commit(i, ["x.py", "y.py"], day=i) for i in range(40)]
        result = checks.change_coupling(old + recent(49))
        self.assertEqual(
            result["statement"],
            "Co-change: whole history; 49 commits in the last year; 89 of 89 commits "
            "in range counted (0 excluded: over 20 files); 89 in total; "
            "squash-merge unknown; 1 pairs.",
        )
        self.assertEqual(checks.report_problems(result["statement"]), [])

    def test_parse_log_reads_git_output_and_refuses_another_shape(self):
        text = (
            "\x01"
            + "a" * 40
            + "\t1700000000\t"
            + "b" * 40
            + " "
            + "c" * 40
            + "\tMerge x\n\n"
            "src/a.py\nsrc/b.py\n"
            "\x01" + "d" * 40 + "\t1700000060\t\tRoot\n\nREADME.md\n"
        )
        first, second = checks.parse_log(text)
        self.assertEqual((first.parents, first.files), (2, ("src/a.py", "src/b.py")))
        self.assertEqual(
            (second.parents, second.subject, second.files), (0, "Root", ("README.md",))
        )
        self.assertEqual(checks.parse_log(""), [])
        for bad in ["abc123 a message\nsrc/a.py\n", "\x01abc\tnotatime\tp\ts\n"]:
            with self.subTest(bad), self.assertRaises(ValueError):
                checks.parse_log(bad)


class CoChangeNeverHighTests(unittest.TestCase):
    def test_a_pair_is_a_lead_until_a_consequence_is_shown(self):
        finding = lead("change-coupling")
        self.assertEqual(checks.validate_finding(finding), [])
        finding["severity"] = "high"
        self.assertTrue(checks.validate_finding(finding))


# ----------------------------------------------------------------- statuses


class DecideTests(unittest.TestCase):
    def test_each_outcome_has_its_status_and_reason(self):
        cases = {
            "a defect": ({"evidence": ["static"], "defect": True}, ("fail", None)),
            "no defect": ({"evidence": ["static"], "defect": False}, ("pass", None)),
            "not applicable": (
                {"evidence": [], "defect": False, "applicable": False},
                ("not-applicable", "no wrapper layer"),
            ),
            "missing input": (
                {"evidence": [], "defect": False, "missing": "Needs X: a parser"},
                ("not-assessed", "Needs X: a parser"),
            ),
            "a tool that failed": (
                {"evidence": ["parsed-imports"], "defect": False, "error": "boom"},
                ("error", "boom"),
            ),
            "nothing read": (
                {"evidence": [], "defect": False},
                ("not-assessed", "Needs evidence: nothing was read for this check"),
            ),
            "a defect found despite a failed tool": (
                {"evidence": ["static"], "defect": True, "error": "boom"},
                ("fail", None),
            ),
            "a defect found despite a gap": (
                {"evidence": ["static"], "defect": True, "missing": "x"},
                ("fail", None),
            ),
        }
        for label, (kwargs, want) in cases.items():
            with self.subTest(label):
                self.assertEqual(checks.decide("pass-through-layer", **kwargs), want)

    def test_a_gap_is_never_a_pass(self):
        for kwargs in (
            {"evidence": [], "defect": False},
            {"evidence": ["static"], "defect": False, "error": "crash"},
            {"evidence": ["static"], "defect": False, "missing": "no parser"},
        ):
            with self.subTest(kwargs):
                self.assertNotEqual(checks.decide("import-cycle", **kwargs)[0], "pass")

    def test_every_known_check_applies_or_says_what_it_needs(self):
        for check_id, needs in checks.NEEDS.items():
            with self.subTest(check_id):
                self.assertEqual(
                    checks.decide(check_id, [], False, applicable=False),
                    ("not-applicable", f"no {needs}"),
                )

    def test_nonsense_is_an_error_never_a_default(self):
        cases = {
            "an unknown check": ("nope", ["static"], False, {}),
            "an unknown evidence kind": ("import-cycle", ["guess"], False, {}),
            "a defect with no evidence": ("import-cycle", [], True, {}),
            "a defect that does not apply": (
                "import-cycle",
                ["static"],
                True,
                {"applicable": False},
            ),
            "an empty error message": (
                "import-cycle",
                ["static"],
                False,
                {"error": " "},
            ),
            "an empty reason": ("import-cycle", ["static"], False, {"missing": ""}),
        }
        for label, (check_id, evidence, defect, extra) in cases.items():
            with self.subTest(label), self.assertRaises(ValueError):
                checks.decide(check_id, evidence, defect, **extra)


def row(check_id: str, **fields: Any) -> dict[str, Any]:
    return {"check_id": check_id, "evidence": ["static"], "defect": False, **fields}


def full(*given: dict[str, Any]) -> list[dict[str, Any]]:
    """The rows given, and every other check as not applicable, so a test sees only its own rows."""
    have = {r["check_id"] for r in given}
    return [
        *given,
        *(row(c, applicable=False, evidence=[]) for c in checks.NEEDS if c not in have),
    ]


def finding(check_id: str = "state-ownership", severity: str = "med", **over: Any):
    return {
        "id": "arch-1",
        "domain": "arch",
        "check_id": check_id,
        "key": f"arch:{check_id}:src/a.py",
        "severity": severity,
        "confidence": "medium",
        "evidence": [{"type": "file", "ref": "src/a.py"}],
        "proof": {"type": "static", "detail": "read"},
        "verification": "unverified",
        "limitations": [],
        **over,
    }


def lead(check_id: str = "import-cycle", **over: Any) -> dict[str, Any]:
    fields = {
        "severity": "low",
        "confidence": "low",
        "limitations": ["Lead only: no consequence is shown."],
        **over,
    }
    return finding(check_id, **fields)


def reproduced(check_id: str = "import-cycle", **over: Any) -> dict[str, Any]:
    fields = {
        "severity": "high",
        "confidence": "high",
        "verification": "verified",
        "proof": {"type": "reproduction", "detail": "python3 -c 'import a' exits 1"},
        **over,
    }
    return finding(check_id, **fields)


FULL_SHA = "1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d7e8f9a0b"


def commit_shown(
    check_id: str = "import-cycle", sha: str = FULL_SHA, **over: Any
) -> dict[str, Any]:
    """High because a commit had to touch both files: static proof, nothing run."""
    fields = {
        "severity": "high",
        "confidence": "high",
        "verification": "verified",
        "proof": {
            "type": "static",
            "detail": f"commit {sha} changed a.py and b.py together to fix one bug",
        },
        "evidence": [
            {"type": "file", "ref": "src/a.py"},
            {"type": "command", "ref": f"git -C <repo> show {sha}"},
        ],
        **over,
    }
    return finding(check_id, **fields)


class EvaluateTests(unittest.TestCase):
    def test_the_area_verdict_orders_worst_first(self):
        cases = {
            "a blocker": (["blocker", "low"], [], 0, 3, "not_ready", None),
            "a high": (["high"], [], 0, 3, "ready_with_fixes", None),
            "a med": (["med"], [], 0, 3, "ready_with_fixes", None),
            "a failed row with no finding": ([], [], 1, 3, "ready_with_fixes", None),
            "a gap keeps a low finding from ready": (
                ["low"],
                ["no parser"],
                0,
                2,
                "ready_with_fixes",
                None,
            ),
            "a gap keeps a clean area from ready": (
                [],
                ["no parser"],
                0,
                2,
                "ready_with_fixes",
                None,
            ),
            "a fix outranks a gap": (
                ["high"],
                ["no parser"],
                0,
                2,
                "ready_with_fixes",
                None,
            ),
            "nothing decided, a gap": (
                [],
                ["no parser"],
                0,
                0,
                "not_assessed",
                "no parser",
            ),
            "nothing decided": ([], [], 0, 0, "not_assessed", "no check was decided"),
            "a low finding": (["low"], [], 0, 2, "ready", None),
            "nothing wrong": ([], [], 0, 2, "ready", None),
        }
        for label, (
            severities,
            gaps,
            failures,
            decided,
            verdict,
            reason,
        ) in cases.items():
            with self.subTest(label):
                self.assertEqual(
                    checks.area_verdict(
                        severities, gaps, failures, decided, primary=()
                    ),
                    (verdict, reason),
                )
        with self.assertRaises(ValueError):
            checks.area_verdict(["critical"], [], 0, 1, primary=())

    def test_a_failed_row_is_never_ready_and_a_gap_is_never_a_pass(self):
        failed = checks.evaluate({"checks": full(row("import-cycle", defect=True))})
        self.assertEqual(failed["area"]["verdict"], "ready_with_fixes")
        self.assertEqual(failed["area"]["unmatched_failures"], ["import-cycle"])
        broken = checks.evaluate({"checks": full(row("import-cycle", error="crash"))})
        self.assertEqual(broken["checks"][0]["status"], "error")
        self.assertEqual(broken["area"]["verdict"], "not_assessed")
        self.assertEqual(broken["run_state"], "partial")

    def test_only_the_short_history_skip_leaves_the_run_complete(self):
        skipped = row(
            "change-coupling",
            evidence=[],
            missing="3 commits in total",
            short_history=True,
        )
        ok = row("import-cycle")
        self.assertEqual(
            checks.evaluate({"checks": full(ok, skipped)})["run_state"], "complete"
        )
        other = row("change-coupling", evidence=[], missing="log unreadable")
        self.assertEqual(
            checks.evaluate({"checks": full(ok, other)})["run_state"], "partial"
        )
        failed = row("change-coupling", error="git failed")
        self.assertEqual(
            checks.evaluate({"checks": full(ok, failed)})["run_state"], "partial"
        )
        unreadable = row(
            "import-cycle", evidence=[], missing="Needs X: an import parser"
        )
        self.assertEqual(
            checks.evaluate({"checks": full(unreadable, skipped)})["run_state"],
            "partial",
        )

    def test_the_skip_flag_is_only_for_a_change_coupling_row_that_is_not_assessed(self):
        bad = [
            row("import-cycle", evidence=[], missing="x", short_history=True),
            row("change-coupling", short_history=True),
        ]
        for item in bad:
            with (
                self.subTest(item["check_id"]),
                self.assertRaises(ValueError),
            ):
                checks.evaluate({"checks": [item]})

    def test_unknown_keys_and_ids_are_errors(self):
        cases = {
            "a document key": {"checks": [], "verdicts": []},
            "a row key": {"checks": [row("import-cycle", verdict="pass")]},
            "a check id": {"checks": [row("coupling")]},
        }
        for label, doc in cases.items():
            with self.subTest(label), self.assertRaises(ValueError):
                checks.evaluate(doc)

    def test_the_coverage_lists_each_skipped_check_and_a_reproduction(self):
        result = checks.evaluate(
            {
                "checks": full(
                    row("import-cycle", defect=True),
                    row(
                        "change-coupling",
                        evidence=[],
                        missing="why",
                        short_history=True,
                    ),
                ),
                "findings": [reproduced()],
            }
        )
        self.assertTrue(result["coverage"]["ran"])
        self.assertEqual(
            result["coverage"]["skipped_methods"],
            [{"method": "change-coupling", "reason": "why"}],
        )
        self.assertEqual(
            result["coverage"]["planned_methods"], ["import-cycle", "change-coupling"]
        )
        self.assertEqual(result["area"]["top_finding"], "arch-1")


class MixedRunTests(unittest.TestCase):
    def test_a_python_repo_with_one_unparseable_file_is_rated_from_what_was_decided(
        self,
    ):
        graph = checks.parse_imports({"a.py": "import b\n", "b.py": "", "ui.js": "x"})
        graph["cycles"] = checks.find_cycles(graph["edges"])
        layers = checks.wrapper_layer_row([])
        result = checks.evaluate(
            {"checks": full(checks.import_cycle_row(graph), layers)}
        )
        by_id = {c["check_id"]: c for c in result["checks"]}
        self.assertEqual(by_id["import-cycle"]["status"], "not-assessed")
        self.assertEqual(by_id["pass-through-layer"]["status"], "not-applicable")
        # Nothing was decided: not assessed, with the gap's reason.
        self.assertEqual(result["area"]["verdict"], "not_assessed")
        with_pass = checks.evaluate(
            {"checks": full(checks.import_cycle_row(graph), row("test-seam"))}
        )
        # One decided check and the open gap is import-cycle, the primary check: the
        # area is not assessed, never ready.
        self.assertEqual(with_pass["area"]["verdict"], "not_assessed")
        self.assertTrue(
            with_pass["area"]["not_assessed_reason"].startswith(
                "primary method(s) not run: import-cycle: "
            )
        )
        self.assertEqual(with_pass["run_state"], "partial")
        self.assertEqual(
            [m["method"] for m in with_pass["coverage"]["skipped_methods"]],
            ["import-cycle"],
        )

    def test_a_tool_error_is_listed_as_a_gap_and_never_rolls_up_to_ready(self):
        result = checks.evaluate(
            {"checks": full(row("test-seam"), row("change-coupling", error="crash"))}
        )
        self.assertEqual(result["area"]["verdict"], "ready_with_fixes")
        self.assertEqual(
            result["coverage"]["skipped_methods"],
            [{"method": "change-coupling", "reason": "crash"}],
        )

    def test_an_import_cycle_tool_error_leaves_the_area_not_assessed(self):
        result = checks.evaluate(
            {"checks": full(row("test-seam"), row("import-cycle", error="crash"))}
        )
        self.assertEqual(result["area"]["verdict"], "not_assessed")
        self.assertEqual(
            result["area"]["not_assessed_reason"],
            "primary method(s) not run: import-cycle: crash",
        )

    def test_ran_is_true_only_when_a_finding_rests_on_a_run(self):
        rows = [row("import-cycle", defect=True)]
        cases = {
            "a reproduced effect": (reproduced(), True),
            "a commit that had to touch both": (commit_shown(), False),
            "a lead": (lead(), False),
        }
        for label, (found, ran) in cases.items():
            with self.subTest(label):
                result = checks.evaluate({"checks": rows, "findings": [found]})
                self.assertEqual(result["coverage"]["ran"], ran)
                self.assertEqual(checks.validate_finding(found), [])


class WrapperLayerTests(unittest.TestCase):
    def layer(self, **over: Any) -> dict[str, Any]:
        return {
            "path": "src/w.py",
            "forwards_only": True,
            "recorded_decision": False,
            "implementations": 1,
            **over,
        }

    def status(self, layers: list) -> str:
        return checks.evaluate({"checks": [checks.wrapper_layer_row(layers)]})[
            "checks"
        ][0]["status"]

    def test_a_wrapper_is_a_finding_only_when_nothing_justifies_it(self):
        cases = {
            "no layers": ([], "not-applicable"),
            "a layer that does real work": (
                [self.layer(forwards_only=False)],
                "not-applicable",
            ),
            "a bare wrapper": ([self.layer()], "fail"),
            "a recorded decision": ([self.layer(recorded_decision=True)], "pass"),
            "a second implementation": ([self.layer(implementations=2)], "pass"),
            "one justified and one bare": (
                [self.layer(recorded_decision=True), self.layer(path="src/x.py")],
                "fail",
            ),
        }
        for label, (layers, want) in cases.items():
            with self.subTest(label):
                self.assertEqual(self.status(layers), want)


# ------------------------------------------------------------------- findings


class FindingTests(unittest.TestCase):
    def test_a_lead_is_low_unverified_and_says_so(self):
        for check_id in checks.LEAD_CHECKS:
            with self.subTest(check_id):
                self.assertEqual(checks.validate_finding(lead(check_id)), [])

    def test_a_lead_that_claims_more_than_a_lead_is_refused(self):
        changes = {
            "high": {"severity": "high"},
            "med": {"severity": "med"},
            "blocker": {"severity": "blocker"},
            "medium confidence": {"confidence": "medium"},
            "verified": {"verification": "verified"},
            "no limitation": {"limitations": []},
            "unknown proof": {"proof": {"type": "unknown", "detail": None}},
        }
        for check_id in checks.LEAD_CHECKS:
            for label, change in changes.items():
                with self.subTest(check=check_id, change=label):
                    self.assertTrue(checks.validate_finding(lead(check_id, **change)))

    def test_high_needs_a_reproduced_consequence_with_its_detail(self):
        for check_id in checks.LEAD_CHECKS:
            with self.subTest(check_id):
                self.assertEqual(checks.validate_finding(reproduced(check_id)), [])
                for label, change in {
                    "unverified": {"verification": "unverified"},
                    "medium confidence": {"confidence": "medium"},
                    "no detail": {"proof": {"type": "reproduction", "detail": " "}},
                }.items():
                    with self.subTest(change=label):
                        self.assertTrue(
                            checks.validate_finding(reproduced(check_id, **change))
                        )
                static_high = reproduced(
                    check_id, proof={"type": "static", "detail": "read"}
                )
                self.assertTrue(checks.validate_finding(static_high))

    def test_high_can_rest_on_a_commit_that_had_to_touch_both(self):
        for check_id in checks.LEAD_CHECKS:
            with self.subTest(check_id):
                self.assertEqual(checks.validate_finding(commit_shown(check_id)), [])

    def test_a_commit_consequence_needs_the_commit_the_command_and_verification(self):
        no_sha = {"proof": {"type": "static", "detail": "they change together"}}
        no_command = {"evidence": [{"type": "file", "ref": "src/a.py"}]}
        text_only = {
            "evidence": [
                {"type": "file", "ref": "src/a.py"},
                {"type": "text", "ref": f"git show {FULL_SHA}"},
            ]
        }
        cases = {
            "no commit named": no_sha,
            "no git command as evidence": no_command,
            "a text note in place of the command": text_only,
            "unverified": {"verification": "unverified"},
            "medium confidence": {"confidence": "medium"},
        }
        for label, change in cases.items():
            with self.subTest(label):
                self.assertTrue(
                    checks.validate_finding(commit_shown("change-coupling", **change))
                )

    def test_an_abbreviated_hash_needs_a_repo_it_resolves_in(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            env = {
                "PATH": os.environ.get("PATH", ""),
                "HOME": tmp,
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_AUTHOR_NAME": "t",
                "GIT_AUTHOR_EMAIL": "t@example.invalid",
                "GIT_COMMITTER_NAME": "t",
                "GIT_COMMITTER_EMAIL": "t@example.invalid",
            }

            def git(*args: str) -> str:
                return subprocess.run(
                    ["git", "-C", tmp, *args],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout.strip()

            git("init", "-q")
            (repo / "a.py").write_text("x = 1\n")
            git("add", "a.py")
            git("commit", "-q", "-m", "one")
            real = git("rev-parse", "HEAD")
            blob = git("rev-parse", "HEAD:a.py")
            short = real[:9]
            # Not a commit in this repo, whatever its shape.
            digits = "1234567" if not real.startswith("1234567") else "7654321"
            cases = {
                "an abbreviation that resolves": (short, True),
                "the full hash": (real, True),
                "a full hash that is not in the repo": (FULL_SHA, True),
                "seven digits that are not a commit": (digits, False),
                "seven hex that are not a commit": ("deadbee", False),
                "an abbreviation of a blob, not a commit": (blob[:9], False),
            }
            for label, (sha, ok) in cases.items():
                with self.subTest(label):
                    found = commit_shown("change-coupling", sha=sha)
                    self.assertEqual(checks.validate_finding(found, repo=tmp) == [], ok)
            with self.subTest("an abbreviation with no repo to resolve it in"):
                found = commit_shown("change-coupling", sha=short)
                self.assertTrue(checks.validate_finding(found))
            with self.subTest("a repo that does not exist"):
                found = commit_shown("change-coupling", sha=short)
                self.assertTrue(checks.validate_finding(found, repo=tmp + "/gone"))

    def test_a_run_of_digits_is_not_a_commit_without_a_repo(self):
        for sha in ("1234567", "12345678901234567890", "1a2b3c4d5e6f"):
            with self.subTest(sha):
                found = commit_shown("change-coupling", sha=sha)
                self.assertTrue(checks.validate_finding(found))

    def test_the_key_domain_and_check_id_are_held(self):
        cases = {
            "domain": lead(domain="ux"),
            "key": lead(key="arch:import-cycle:other.py"),
            "check id": finding("coupling"),
        }
        for label, bad in cases.items():
            with self.subTest(label):
                self.assertTrue(checks.validate_finding(bad))

    def test_a_judged_check_is_rated_by_its_cost_not_the_lead_rule(self):
        for severity in ("blocker", "high", "med", "low"):
            with self.subTest(severity):
                self.assertEqual(
                    checks.validate_finding(finding("failure-isolation", severity)), []
                )


# ---------------------------------------------------------------- read-only rule

ALLOWED_COMMANDS = [
    "git -C <repo> rev-parse HEAD",
    "git -C <repo> remote -v",
    "git -C <repo> ls-tree -r --name-only <rev> > <scratch>/files.txt",
    "git -C <repo> log --name-only --no-renames --format=%x01%H%x09%ct%x09%P%x09%s <rev> > <scratch>/log.txt",
    "git -C <repo> show <rev>:README.md",
    "git -C <repo> cat-file -p <rev>:README.md",
    "git -C <repo> grep -n import <rev>",
    "git -C <repo> --no-pager log -1",
    "git clone --no-hardlinks <repo> <scratch>/subject",
    "git -C <scratch>/subject checkout --quiet --detach <rev>",
    'python3 "${CLAUDE_SKILL_DIR}/checks.py" graph <scratch>/subject <scratch>/files.txt > <scratch>/graph.json',
    'python3 -B "${CLAUDE_SKILL_DIR}/checks.py" diagram-check <scratch>/graph.json <scratch>/d.svg',
    'python3 "${CLAUDE_SKILL_DIR}/checks.py" cochange <scratch>/log.txt --tracked <scratch>/files.txt',
    'python3 "${CLAUDE_SKILL_DIR}/checks.py" layers <scratch>/layers.json',
    "cd <scratch>/subject/src && python3 -B -c 'import app'",
    "cat <repo>/README.md",
    "git -C <repo> ls-files | wc -l",
    "grep -rn TODO <repo>/src | head -20",
    "git -C <repo> log --format=%H > /dev/null",
    "git -C <repo> log 2>&1 | head -5",
]

REFUSED_COMMANDS = {
    "a commit": "git -C <repo> commit -m x",
    "a checkout in the repo": "git -C <repo> checkout main",
    "an add": "git -C <repo> add .",
    "a fetch": "git -C <repo> fetch",
    "a worktree": "git -C <repo> worktree add <scratch>/w",
    "a config write": "git -C <repo> config user.name x",
    "an option before the subcommand": "git -C <repo> -c core.pager=x log",
    "a clone into the repo": "git clone <repo> <repo>/copy",
    "a clone from elsewhere": "git clone other <scratch>/x",
    "a clone that is not a plain clone": "git clone --depth 1 <repo> <scratch>/x",
    "a checkout with no folder": "git checkout main",
    "git with no folder": "git log",
    "git in the wrong folder": "git -C /elsewhere log",
    "an output flag": "git -C <repo> log --output=<repo>/out.txt",
    "a short output flag": "git -C <repo> diff-tree -o <repo>/out.txt <rev>",
    "a pager that runs a program": "git -C <repo> grep --open-files-in-pager=sh x",
    "a remote add": "git -C <repo> remote add x y",
    "a redirect into the repo": "git -C <repo> log > <repo>/log.txt",
    "an append into the repo": "git -C <repo> log >> <repo>/log.txt",
    "a redirect to a path": "git -C <repo> log > /tmp/x",
    "a redirect with no target": "git -C <repo> log >",
    "a fd redirect into the repo": "git -C <repo> log 2> <repo>/err.txt",
    "a combined redirect into the repo": "git -C <repo> log &> <repo>/all.txt",
    "a here-document": "cat <<EOF",
    "a sort output file": "sort -o <repo>/x <scratch>/y",
    "a write": "touch <repo>/x",
    "a removal": "rm -rf <repo>/x",
    "a copy": "cp a <repo>/b",
    "a stream editor": "sed -i s/a/b/ <repo>/x",
    "a tee": "git -C <repo> log | tee <repo>/x",
    "an unknown tool": "make -C <repo>",
    "an install": "pnpm install",
    "a download": "curl -o <scratch>/x https://cdn.invalid/x.js",
    "python outside scratch": "python3 -c 'import app'",
    "python with the repo as the folder": "cd <repo> && python3 -c 'import app'",
    "python that names the repo": 'cd <scratch>/s && python3 -B -c \'open("<repo>/x", "w")\'',
    "python with no script": "python3",
    "an unknown checks.py command": 'python3 "${CLAUDE_SKILL_DIR}/checks.py" write <repo>',
    "command substitution": "cat $(git -C <repo> rev-parse HEAD)",
    "backticks": "cat `git -C <repo> rev-parse HEAD`",
    "a background job": "git -C <repo> log &",
    "a subshell": "(git -C <repo> log)",
    "an unbalanced quote": "git -C <repo> log 'x",
    "a cd out of scratch": "cd <repo>",
    "a clobbering redirect into the repo": "git -C <repo> log >| <repo>/log.txt",
    "a clobbering redirect to a path": "git -C <repo> log >| /tmp/x",
    "sort output glued to its path": "sort -o<repo>/x <scratch>/y",
    "sort output in a flag cluster": "sort -ro <repo>/x <scratch>/y",
    "sort long output abbreviated": "sort --out=<repo>/x <scratch>/y",
    "git grep pager": "git -C <repo> grep -O<repo>/x import",
    "git grep pager flag": "git -C <repo> grep -O import",
    "a pager flag in a bundle": "git -C <repo> grep -nO import",
    "a pager flag after other letters": "git -C <repo> grep -inO<repo>/x import",
    "a short output flag in a bundle": "git -C <repo> diff-tree -ro <repo>/out.txt <rev>",
    "a pager flag after a grep flag that takes no value": "git -C <repo> grep -LO foo",
    "a pager flag after a regex-type flag in grep": "git -C <repo> grep -GO foo",
    "a pager flag after two grep flags": "git -C <repo> grep -hLO foo",
    "a pager flag after a grep count flag": "git -C <repo> grep -cGO foo",
    "a pager flag in a subcommand with no value table": "git -C <repo> ls-files -xO foo",
    "a write flag after a numeric flag": "git -C <repo> log -n5o <repo>/out.txt",
    "a write flag after a number flag and digits": "git -C <repo> log -U3O x",
    "git grep pager abbreviated": "git -C <repo> grep --open-files=sh import",
    "git output abbreviated": "git -C <repo> log --outp=<repo>/x",
    "a redirect that climbs out of scratch": "git -C <repo> log > <scratch>/../repo/x",
    "an append that climbs out of scratch": "git -C <repo> log >> <scratch>/a/../../x",
    "a cd that climbs out of scratch": "cd <scratch>/..",
    "git -C that climbs out of scratch": "git -C <scratch>/../repo log",
    "a clone that climbs out of scratch": "git clone <repo> <scratch>/../x",
    "a second command that is not allowed": "git -C <repo> log && rm x",
}


class ReadOnlyTests(unittest.TestCase):
    def test_each_command_the_playbook_needs_is_allowed(self):
        for command in ALLOWED_COMMANDS:
            with self.subTest(command):
                self.assertEqual(checks.read_only_problems(command), [])

    def test_a_command_that_writes_to_the_repo_or_is_not_listed_is_refused(self):
        for label, command in REFUSED_COMMANDS.items():
            with self.subTest(label):
                self.assertTrue(checks.read_only_problems(command), command)

    def test_combined_short_flags_are_checked_flag_by_flag(self):
        for command in (
            "git -C <repo> log -n 5 --oneline",
            "git -C <repo> log -n5",
            "git -C <repo> log -U3",
            "git -C <repo> grep -ni import",
            "git -C <repo> grep -ne import",
            "git -C <repo> grep -nI -e xo import",
            "git -C <repo> log -Sfoo",
            "git -C <repo> log -SOo --oneline",
            "git -C <repo> log -G'o+' --oneline",
            "git -C <repo> log -L1,5:a.py",
            "git -C <repo> log -LO:a.py",
            "git -C <repo> show -SO",
            "git -C <repo> grep -A3 -e O import",
            "git -C <repo> grep -C2 import",
            "git -C <repo> grep -fO patterns.txt",
        ):
            with self.subTest(command):
                self.assertEqual(checks.read_only_problems(command), [])
        self.assertEqual(
            checks.read_only_problems("git -C <repo> grep -nO import"),
            ["git grep writes with -nO"],
        )

    def test_the_refusal_says_why(self):
        self.assertEqual(
            checks.read_only_problems("git -C <repo> commit -m x"),
            ["git commit is not an allowed command"],
        )
        self.assertEqual(
            checks.read_only_problems("git -C <repo> log > <repo>/log.txt"),
            ["redirection writes to @@repo@@/log.txt, outside <scratch>"],
        )

    def test_commands_are_found_in_fenced_sh_blocks_and_dollar_spans_only(self):
        doc = (
            "Run `$ git -C <repo> log` or see `rm x` in prose.\n\n"
            "```sh\n# comment\ngit -C <repo> rev-parse HEAD\n"
            "git -C <repo> log \\\n  --name-only\n```\n\n"
            '```json\n{"cmd": "rm -rf /"}\n```\n\n'
            "```text\nnot a command\n```\n"
        )
        self.assertEqual(
            checks.commands_of(doc),
            [
                "git -C <repo> log",
                "git -C <repo> rev-parse HEAD",
                "git -C <repo> log --name-only",
            ],
        )

    def test_a_document_with_a_bad_command_is_reported_with_the_command(self):
        doc = "```sh\ngit -C <repo> rev-parse HEAD\ngit -C <repo> push\n```\n"
        self.assertEqual(
            checks.command_problems(doc),
            ["git push is not an allowed command: git -C <repo> push"],
        )


class RepoIsLeftUntouchedTests(FixtureTestCase):
    def test_running_the_playbooks_commands_leaves_the_audited_repo_byte_for_byte_as_it_was(
        self,
    ):
        playbook = (HERE / "playbook.md").read_text()
        commands = checks.commands_of(playbook)
        self.assertTrue(commands)
        for name in ("initialization-cycle", "unproven-cycle"):
            repo = self.repos[name]
            scratch = self.root / f"scratch-{name}"
            scratch.mkdir()
            (scratch / "layers.json").write_text("[]")  # the worker writes it
            before = snapshot(repo)
            env = {
                "PATH": os.environ.get("PATH", ""),
                "CLAUDE_SKILL_DIR": str(HERE),
                "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_CONFIG_NOSYSTEM": "1",
                "HOME": str(scratch),
            }
            for command in commands:
                real = (
                    command.replace("<repo>", str(repo))
                    .replace("<scratch>", str(scratch))
                    .replace("<rev>", "HEAD")
                )
                # An unbuilt entry point may fail to import: that is a reproduction.
                proc = subprocess.run(
                    real,
                    shell=True,
                    cwd=scratch,
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                with self.subTest(fixture=name, command=command):
                    if "python3 -B -c" not in command:
                        self.assertEqual(proc.returncode, 0, proc.stderr)
            with self.subTest(fixture=name, what="the repo"):
                self.assertEqual(snapshot(repo), before)
            with self.subTest(fixture=name, what="the output"):
                for out in ("graph.json", "diagram.svg", "cochange.json"):
                    if (scratch / out).is_file():
                        self.assertEqual(
                            checks.external_urls((scratch / out).read_text()), []
                        )


# ---------------------------------------------------------------------- report

SOUND_REPORT = (
    '# Arch audit\n\nFindings.\n\n<svg viewBox="0 0 9 9"><g data-node="a"></g></svg>\n\n'
    "Co-change: Not assessed, 3 commits in total, under the 30 needed to assess "
    "co-change (#751 Q12-1).\n"
)


class ReportTests(unittest.TestCase):
    def test_a_sound_report_has_no_problem(self):
        self.assertEqual(checks.report_problems(SOUND_REPORT), [])

    def test_a_url_or_active_html_is_refused(self):
        cases = {
            "a CDN script": SOUND_REPORT
            + '\n<script src="https://cdn.invalid/m.js"></script>\n',
            "a stylesheet link": SOUND_REPORT
            + '\n<link rel="stylesheet" href="x.css">\n',
            "an image": SOUND_REPORT + "\n<img src=x>\n",
            "a Markdown link": SOUND_REPORT + "\n[docs](https://example.invalid/a)\n",
            "a bare URL": SOUND_REPORT + "\nSee http://example.invalid\n",
            "an unsafe svg": SOUND_REPORT.replace("<g ", '<g onclick="x" '),
        }
        for label, text in cases.items():
            with self.subTest(label):
                self.assertTrue(checks.report_problems(text))

    def test_the_report_carries_exactly_one_co_change_line_of_this_skills_shape(self):
        line = SOUND_REPORT.splitlines()[-1]
        cases = {
            "none": SOUND_REPORT.replace(line, ""),
            "two": SOUND_REPORT + line + "\n",
            "a made-up line": SOUND_REPORT.replace(line, "Co-change: looks fine."),
            "a verdict with no counts": SOUND_REPORT.replace(
                line, "Co-change: 1 year; 0 pairs."
            ),
        }
        for label, text in cases.items():
            with self.subTest(label):
                self.assertTrue(checks.report_problems(text))


# ------------------------------------------------------------------ command line


class CommandLineTests(FixtureTestCase):
    def run_cli(self, *args: str, skill: Path = HERE, stdin_free=True):
        return subprocess.run(
            [sys.executable, "-B", str(skill / "checks.py"), *args],
            capture_output=True,
            text=True,
            check=False,
            env={"PATH": "/usr/bin:/bin"},
        )

    def write(self, name: str, text: str) -> str:
        path = self.root / name
        path.write_text(text, encoding="utf-8")
        return str(path)

    def listing(self, repo: Path) -> str:
        return self.write(
            f"{repo.name}.txt", git_out(repo, "ls-tree", "-r", "--name-only", "HEAD")
        )

    def test_graph_prints_the_nodes_edges_cycles_and_the_row(self):
        repo = self.repos["initialization-cycle"]
        proc = self.run_cli("graph", str(repo), self.listing(repo))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertEqual(out["cycles"], [["src/formatters.py", "src/registry.py"]])
        self.assertTrue(out["row"]["defect"])
        self.assertEqual(out["unparsed"], [])

    def test_a_listed_file_that_cannot_be_read_is_reported_not_skipped(self):
        repo = self.repos["deliberate-adapter"]
        listing = self.write("gone.txt", "src/ports.py\nsrc/missing.py\n")
        out = json.loads(self.run_cli("graph", str(repo), listing).stdout)
        self.assertEqual([u["path"] for u in out["unparsed"]], ["src/missing.py"])
        self.assertIn("cannot be read", out["unparsed"][0]["reason"])
        self.assertIn("missing", out["row"])

    def test_diagram_then_diagram_check_exit_zero_and_one_after_a_change(self):
        repo = self.repos["initialization-cycle"]
        graph = self.write(
            "g.json",
            self.run_cli("graph", str(repo), self.listing(repo)).stdout,
        )
        drawn = self.run_cli("diagram", graph)
        self.assertEqual(drawn.returncode, 0, drawn.stderr)
        svg = self.write("d.svg", drawn.stdout)
        self.assertEqual(self.run_cli("diagram-check", graph, svg).returncode, 0)
        tampered = self.write(
            "d2.svg", drawn.stdout.replace("</svg>", '<g data-node="ghost"></g></svg>')
        )
        bad = self.run_cli("diagram-check", graph, tampered)
        self.assertEqual(bad.returncode, 1)
        self.assertIn("ghost", bad.stdout)

    def test_diagram_only_draws_the_named_files_and_mermaid_is_plain_text(self):
        repo = self.repos["initialization-cycle"]
        graph = self.write(
            "g2.json", self.run_cli("graph", str(repo), self.listing(repo)).stdout
        )
        part = self.run_cli(
            "diagram", graph, "--only", "src/app.py", "--only", "src/registry.py"
        )
        self.assertEqual(
            drawn(part.stdout),
            ({"src/app.py", "src/registry.py"}, {("src/app.py", "src/registry.py")}),
        )
        mermaid = self.run_cli("diagram", graph, "--mermaid")
        self.assertTrue(mermaid.stdout.startswith("graph TD"))

    def test_cochange_prints_the_statement_and_the_row(self):
        repo = self.repos["unproven-cycle"]
        log = self.write(
            "log.txt",
            git_out(
                repo,
                "log",
                "--name-only",
                "--no-renames",
                f"--format={checks.LOG_FORMAT}",
            ),
        )
        out = json.loads(self.run_cli("cochange", log).stdout)
        self.assertFalse(out["assessed"])
        self.assertTrue(out["row"]["short_history"])

    def test_evaluate_findings_report_and_commands_exit_codes(self):
        exp = FIXTURE_EXPECTATIONS["unproven-cycle"]
        good = {
            "checks": full(row("import-cycle", defect=True)),
            "findings": exp["findings_json"]["findings"],
        }
        evaluated = self.run_cli("evaluate", self.write("e.json", json.dumps(good)))
        self.assertEqual(evaluated.returncode, 0, evaluated.stderr)
        self.assertEqual(json.loads(evaluated.stdout)["area"]["verdict"], "ready")
        sound = exp["findings_json"]
        self.assertEqual(
            self.run_cli(
                "findings", self.write("f.json", json.dumps(sound))
            ).returncode,
            0,
        )
        broken = copy.deepcopy(sound)
        broken["findings"][0]["severity"] = "high"
        self.assertEqual(
            self.run_cli(
                "findings", self.write("f2.json", json.dumps(broken))
            ).returncode,
            1,
        )
        self.assertEqual(
            self.run_cli("report", self.write("r.md", SOUND_REPORT)).returncode, 0
        )
        self.assertEqual(
            self.run_cli(
                "report", self.write("r2.md", SOUND_REPORT + "https://x.invalid\n")
            ).returncode,
            1,
        )
        self.assertEqual(
            self.run_cli(
                "commands", self.write("c.md", "```sh\ngit -C <repo> log\n```\n")
            ).returncode,
            0,
        )
        self.assertEqual(
            self.run_cli(
                "commands", self.write("c2.md", "```sh\nrm <repo>/x\n```\n")
            ).returncode,
            1,
        )

    def test_layers_prints_the_wrapper_row_and_refuses_a_stray_key(self):
        layer = {
            "path": "src/w.py",
            "forwards_only": True,
            "recorded_decision": False,
            "implementations": 1,
        }
        out = self.run_cli("layers", self.write("l.json", json.dumps([layer])))
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertTrue(json.loads(out.stdout)["defect"])
        stray = self.run_cli(
            "layers", self.write("l2.json", json.dumps([{**layer, "why": "x"}]))
        )
        self.assertNotEqual(stray.returncode, 0)

    def test_evaluate_fails_loudly_on_an_unknown_check(self):
        proc = self.run_cli(
            "evaluate", self.write("bad.json", json.dumps({"checks": [row("nope")]}))
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("unknown arch check id", proc.stderr)

    def test_a_standalone_copy_runs_with_the_checkout_absent(self):
        skill = self.root / "installed" / "arch-audit"
        skill.mkdir(parents=True)
        shutil.copy(HERE / "checks.py", skill / "checks.py")
        shutil.copytree(HERE / "shared", skill / "shared")
        proc = self.run_cli("report", self.write("r3.md", SOUND_REPORT), skill=skill)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_a_missing_helper_stops_the_script_naming_it(self):
        skill = self.root / "no-shared" / "arch-audit"
        skill.mkdir(parents=True)
        shutil.copy(HERE / "checks.py", skill / "checks.py")
        proc = self.run_cli("report", self.write("r4.md", SOUND_REPORT), skill=skill)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("status.py", proc.stderr)
        with self.assertRaises(checks.HelperNotFound):
            checks.load_helper("status.py", str(skill))


# ------------------------------------------------------------------- playbook


class PlaybookTests(unittest.TestCase):
    PLAYBOOK = (HERE / "playbook.md").read_text(encoding="utf-8")
    SKILL = (HERE / "SKILL.md").read_text(encoding="utf-8")

    @classmethod
    def section(cls, heading: str) -> str:
        _, _, tail = cls.PLAYBOOK.partition(f"\n## {heading}\n")
        return tail.split("\n## ", 1)[0]

    @classmethod
    def tables(cls, heading: str) -> list[list[list[str]]]:
        """Each table of a section as its body rows (header and rule dropped)."""
        found: list[list[list[str]]] = []
        block: list[str] = []
        for line in cls.section(heading).splitlines() + [""]:
            if line.startswith("| "):
                block.append(line)
            elif block:
                found.append(
                    [
                        [c.strip() for c in ln.strip().strip("|").split("|")]
                        for ln in block[2:]
                    ]
                )
                block = []
        return found

    def test_the_checks_table_lists_every_check_with_its_area_and_needs(self):
        rows = self.tables("Checks")[0]
        self.assertEqual([r[0].strip("`") for r in rows], list(checks.NEEDS))
        for r in rows:
            with self.subTest(r[0]):
                self.assertEqual(r[1].strip("`"), checks.AREA)
                self.assertEqual(r[2], checks.NEEDS[r[0].strip("`")])

    def test_the_catalogue_is_the_code_checks(self):
        self.assertEqual(list(checks.NEEDS), list(CATALOG))
        for check_id, spec in CATALOG.items():
            self.assertEqual(checks.NEEDS[check_id], spec["needs"])
            self.assertEqual(spec["area"], checks.AREA)

    def test_the_status_table_is_what_decide_returns(self):
        status_of = {
            "A defect, with evidence behind it": checks.decide(
                "import-cycle", ["static"], True
            ),
            "Evidence read and no defect": checks.decide(
                "import-cycle", ["static"], False
            ),
            "The repo lacks what the check needs": checks.decide(
                "import-cycle", [], False, applicable=False
            ),
            "Input missing, tool never ran, or too little history": checks.decide(
                "import-cycle", [], False, missing="why"
            ),
            "A tool that ran and failed": checks.decide(
                "import-cycle", ["static"], False, error="why"
            ),
            "Nothing was read for the check": checks.decide("import-cycle", [], False),
        }
        rows = {r[0]: r for r in self.tables("Checks")[1]}
        self.assertEqual(set(rows), set(status_of))
        for outcome, (status, reason) in status_of.items():
            with self.subTest(outcome):
                self.assertEqual(rows[outcome][1].strip("`"), status)
        self.assertIn(
            f'"{status_of["Nothing was read for the check"][1]}"',
            rows["Nothing was read for the check"][2],
        )

    def test_the_co_change_table_is_the_decided_rule(self):
        rows = {r[0]: int(r[1]) for r in self.tables("Change coupling")[0]}
        self.assertEqual(
            rows,
            {
                "Window": checks.WINDOW_DAYS,
                "Widen to the whole history below": checks.MIN_WINDOW_COMMITS,
                "Not assessed below": checks.MIN_TOTAL_COMMITS,
                "A commit touching more than this is dropped": checks.MAX_FILES_PER_COMMIT,
                "A pair counts at": checks.MIN_CO_CHANGES,
                "and at": checks.MIN_SHARE_PERCENT,
            },
        )

    def test_the_other_numbers_and_reasons_the_playbook_states_are_checks_pys(self):
        text = " ".join(self.PLAYBOOK.split())
        found = re.search(r"graph of more than (\d+) files", text)
        assert found is not None
        self.assertEqual(int(found[1]), checks.MAX_DIAGRAM_NODES)
        found = re.search(
            r"at least half the subjects end in a pull request number", text
        )
        self.assertTrue(found)
        self.assertEqual(checks.SQUASH_SHARE_PERCENT, 50)
        quoted = re.search(r'reason "`<n>` commits in total, ([^"]*)"', text)
        assert quoted is not None
        reason = checks.change_coupling([commit(i, ["a.py"]) for i in range(7)])[
            "reason"
        ]
        self.assertEqual(reason, f"7 commits in total, {quoted[1]}")
        self.assertEqual(checks.MIN_TOTAL_COMMITS, 30)

    def test_the_playbooks_commands_are_all_on_the_allow_list_and_there_are_some(self):
        commands = checks.commands_of(self.PLAYBOOK)
        for wanted in ("git clone --no-hardlinks", "git -C <repo> log"):
            self.assertTrue(any(c.startswith(wanted) for c in commands), wanted)
        self.assertEqual(checks.command_problems(self.PLAYBOOK), [])
        self.assertEqual(checks.command_problems(self.SKILL), [])

    def test_the_docs_hold_no_url_script_or_stylesheet(self):
        for name, text in (("playbook.md", self.PLAYBOOK), ("SKILL.md", self.SKILL)):
            with self.subTest(name):
                self.assertEqual(checks.external_urls(text), [])
                self.assertNotRegex(text, r"(?i)<\s*(script|link|style|img)\b")

    def test_the_docs_hold_no_private_path(self):
        for text in (self.PLAYBOOK, self.SKILL, (HERE / "checks.py").read_text()):
            self.assertNotRegex(text, r"/Users/|/home/\w")

    def test_the_skill_never_reaches_a_sibling_skill_folder_by_path(self):
        for text in (self.PLAYBOOK, self.SKILL):
            self.assertNotRegex(text, r"\.\./|skills/engineering/")
        self.assertIn("${CLAUDE_SKILL_DIR}/shared", self.SKILL)

    def test_the_skill_is_user_invoked_and_named(self):
        head = self.SKILL.split("---")[1]
        self.assertRegex(head, r"(?m)^name: arch-audit$")
        self.assertRegex(head, r"(?m)^disable-model-invocation: true$")
        self.assertRegex(head, r"(?m)^description:")

    def test_checks_py_is_standard_library_only(self):
        tree = ast.parse((HERE / "checks.py").read_text())
        modules = {
            alias.name.split(".")[0]
            for node in ast.walk(tree)
            if isinstance(node, ast.Import)
            for alias in node.names
        } | {
            node.module.split(".")[0]
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module and not node.level
        }
        stdlib = Path(os.__file__).resolve().parent
        for name in sorted(modules):
            where = getattr(importlib.import_module(name), "__file__", None)
            with self.subTest(name):
                self.assertTrue(
                    where is None
                    or (
                        Path(where).resolve().is_relative_to(stdlib)
                        and "site-packages" not in Path(where).parts
                    )
                )
        self.assertNotIn("render", modules)


# ------------------------------------------------------------ verdict gate (#851)

VERDICT_GATE = load_module("arch_verdict_gate", HERE / "shared" / "status.py")
GATE_AREAS = ("architecture",)


def verdict_doc(area: str, card: dict, coverage_reason: str | None = None) -> dict:
    """A findings v2 document with one area row and its coverage row."""
    row = {
        "area": area,
        "applies": True,
        "verdict": "ready",
        "not_assessed_reason": None,
        "top_finding": None,
        **card,
    }
    cov = {
        "area": area,
        "read": True,
        "ran": False,
        "measured": False,
        "browsed": False,
        "not_assessed_reason": coverage_reason,
        "skipped_methods": [],
    }
    return {"scorecard": {"areas": [row], "packages": []}, "coverage": [cov]}


class VerdictGateTests(unittest.TestCase):
    """An area never claims readiness its own coverage does not support."""

    def test_gate_refuses_ready_with_a_gap_or_when_the_area_does_not_apply(self):
        cases = (
            ({"not_assessed_reason": "Needs X"}, None),
            ({}, "Needs X"),
            ({"applies": False}, None),
        )
        for area in GATE_AREAS:
            for verdict in ("ready", "ready_with_fixes"):
                for card, coverage in cases:
                    with self.subTest(
                        area=area, verdict=verdict, card=card, cov=coverage
                    ):
                        doc = verdict_doc(area, {"verdict": verdict, **card}, coverage)
                        self.assertEqual(len(VERDICT_GATE.verdict_problems(doc)), 1)

    def test_playbook_runs_the_gate_before_writing(self):
        playbook = (HERE / "playbook.md").read_text(encoding="utf-8")
        self.assertIn('shared/status.py" check-verdicts --require-planned', playbook)

    def test_area_verdict_passes_the_gate(self):
        import itertools

        grid = itertools.product(
            ([], ["low"], ["med"], ["blocker"]), ([], ["no tool"]), (0, 1), (0, 1)
        )
        for args in grid:
            verdict, why = checks.area_verdict(*args, primary=())
            with self.subTest(args=args, verdict=verdict):
                doc = verdict_doc(
                    "architecture",
                    {"verdict": verdict, "not_assessed_reason": why},
                    why,
                )
                self.assertEqual(VERDICT_GATE.verdict_problems(doc), [])


def with_skipped(skipped: int, *given: dict[str, Any]) -> list[dict[str, Any]]:
    """Rows for all eight checks: the given ones, `skipped` of them not assessed, the rest passing."""
    todo = [c for c in checks.NEEDS if c not in {r["check_id"] for r in given}]
    rest = [
        row(c, evidence=[], missing="no tool") if i < skipped else row(c)
        for i, c in enumerate(todo)
    ]
    return [*given, *rest]


class PlannedMethodsTests(unittest.TestCase):
    """The area's planned methods are the code's catalogue, and a majority skipped is Not assessed."""

    def verdict(self, skipped: int, *given: dict[str, Any], findings=()):
        doc = {"checks": with_skipped(skipped, *given), "findings": list(findings)}
        return checks.evaluate(doc)

    def test_a_med_finding_with_most_checks_skipped_is_not_assessed(self):
        found = finding("import-cycle", "med")
        cases = {
            "5 of 8 skipped": (5, "not_assessed"),
            "4 of 8 skipped is a tie": (4, "ready_with_fixes"),
        }
        for label, (skipped, want) in cases.items():
            with self.subTest(label):
                result = self.verdict(
                    skipped, row("import-cycle", defect=True), findings=[found]
                )
                self.assertEqual(result["area"]["verdict"], want)
                self.assertEqual(len(result["coverage"]["planned_methods"]), 8)
                self.assertEqual(len(result["coverage"]["skipped_methods"]), skipped)
        reason = self.verdict(5, row("import-cycle", defect=True), findings=[found])[
            "area"
        ]["not_assessed_reason"]
        self.assertTrue(reason.startswith("5 of 8 planned methods not run: "))

    def test_skipping_import_cycle_at_a_tie_is_not_assessed(self):
        # 4 of 8 skipped (import-cycle among them) is a tie; a finding on another
        # check would otherwise keep ready_with_fixes.
        found = finding("pass-through-layer", "med")
        given = row("pass-through-layer", defect=True)
        result = self.verdict(4, given, findings=[found])
        self.assertEqual(result["coverage"]["primary_methods"], ["import-cycle"])
        self.assertEqual(result["area"]["verdict"], "not_assessed")
        self.assertTrue(
            result["area"]["not_assessed_reason"].startswith(
                "primary method(s) not run: import-cycle: "
            )
        )
        # With import-cycle run instead, the same tie keeps the verdict.
        result = self.verdict(4, given, row("import-cycle"), findings=[found])
        self.assertEqual(result["area"]["verdict"], "ready_with_fixes")

    def test_without_import_cycle_every_planned_method_is_primary(self):
        result = checks.evaluate({"checks": full(row("change-coupling"))})
        self.assertEqual(result["coverage"]["planned_methods"], ["change-coupling"])
        self.assertEqual(result["coverage"]["primary_methods"], ["change-coupling"])

    def test_a_blocker_stays_not_ready_with_most_checks_skipped(self):
        result = self.verdict(
            6,
            row("import-cycle", defect=True),
            findings=[finding("import-cycle", "blocker")],
        )
        self.assertEqual(result["area"]["verdict"], "not_ready")

    def test_a_check_with_no_row_is_planned_and_skipped(self):
        result = checks.evaluate({"checks": [row("import-cycle")]})
        coverage = result["coverage"]
        self.assertEqual(coverage["planned_methods"], list(checks.NEEDS))
        self.assertEqual(
            [m["method"] for m in coverage["skipped_methods"]], list(checks.NEEDS)[1:]
        )
        self.assertEqual(result["area"]["verdict"], "not_assessed")
        self.assertEqual(result["run_state"], "partial")

    def test_leaving_a_check_out_never_scores_better_than_reporting_it(self):
        found = [finding("import-cycle", "low")]
        for check_id in checks.NEEDS:
            others = [row(c) for c in checks.NEEDS if c != check_id]
            reported = checks.evaluate(
                {
                    "checks": [
                        *others,
                        row(check_id, evidence=[], missing=checks.NO_ROW_REASON),
                    ],
                    "findings": found,
                }
            )
            left_out = checks.evaluate({"checks": others, "findings": found})
            with self.subTest(check_id):
                self.assertEqual(left_out["area"], reported["area"])
                self.assertEqual(left_out["run_state"], reported["run_state"])
                self.assertEqual(left_out["coverage"], reported["coverage"])
                self.assertEqual(left_out["run_state"], "partial")
                # import-cycle is the primary check: without it the area is not
                # assessed, whatever the other checks show.
                self.assertEqual(
                    left_out["area"]["verdict"],
                    "not_assessed"
                    if check_id == "import-cycle"
                    else "ready_with_fixes",
                )

    def test_a_not_applicable_row_is_in_neither_list(self):
        result = checks.evaluate({"checks": full(row("import-cycle"))})
        self.assertEqual(result["coverage"]["planned_methods"], ["import-cycle"])
        self.assertEqual(result["coverage"]["skipped_methods"], [])

    def test_the_short_history_skip_counts_as_planned_and_skipped(self):
        skipped = row(
            "change-coupling", evidence=[], missing="3 commits", short_history=True
        )
        result = checks.evaluate({"checks": full(row("import-cycle"), skipped)})
        self.assertEqual(
            result["coverage"]["planned_methods"], ["import-cycle", "change-coupling"]
        )
        self.assertEqual(
            result["coverage"]["skipped_methods"],
            [{"method": "change-coupling", "reason": "3 commits"}],
        )
        self.assertEqual(result["area"]["verdict"], "ready")

    def test_the_printed_coverage_passes_the_strict_gate(self):
        for skipped in range(8):
            with self.subTest(skipped=skipped):
                result = self.verdict(
                    skipped,
                    row("import-cycle"),
                    findings=[finding("import-cycle", "low")],
                )
                area, cover = result["area"], result["coverage"]
                doc = {
                    "scorecard": {
                        "areas": [
                            {
                                "area": checks.AREA,
                                "applies": True,
                                "verdict": area["verdict"],
                                "not_assessed_reason": area["not_assessed_reason"],
                            }
                        ],
                        "packages": [],
                    },
                    "coverage": [
                        {
                            "area": checks.AREA,
                            "read": True,
                            "ran": False,
                            "measured": False,
                            "browsed": False,
                            "not_assessed_reason": area["not_assessed_reason"],
                            "planned_methods": cover["planned_methods"],
                            "primary_methods": cover["primary_methods"],
                            "skipped_methods": cover["skipped_methods"],
                        }
                    ],
                    "findings": [],
                }
                self.assertEqual(
                    VERDICT_GATE.verdict_problems(doc, require_planned=True), []
                )


if __name__ == "__main__":
    unittest.main()
