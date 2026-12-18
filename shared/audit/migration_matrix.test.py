"""Self-tests for migration-matrix.md.

Checks that the matrix covers every rubric area id, that every row names a
destination the matrix allows, and that the functions that are not areas each
have a row. Also checks the retirement accounting table (#779): each row has
exactly one destination of a valid form, resolved against the module code, the
orchestrator files or the allowed gap and kept forms. Standard library only.

Run: python3 -B shared/audit/migration_matrix.test.py
"""

from __future__ import annotations

import ast
import re
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUBRIC = HERE.parents[1] / "skills" / "engineering" / "repo-audit" / "rubric.md"
MATRIX = HERE / "migration-matrix.md"
ENGINEERING = HERE.parents[1] / "skills" / "engineering"

DOMAINS = {"hygiene", "infra", "security", "ux", "perf", "data", "arch", "tests"}
# Orchestrator-kept functions name the orchestrator; `research` is the opt-in
# research module, a non-domain destination that owns no area; retired and
# deferred are the explicit non-destinations the matrix allows.
DESTINATIONS = DOMAINS | {"orchestrator", "research", "retired", "deferred"}
FUNCTION_IDS = {
    "market",
    "fleet-standards",
    "rules-conformance",
    "go-public",
    "ui-probe",
    "scrub",
    "read-only-proof",
}

ROW = re.compile(r"^\|\s*`([a-z][a-z-]*)`\s*\|(.*)\|\s*$")


def section(text: str, heading: str) -> str:
    """Body of the `## heading` section, up to the next `## ` heading."""
    m = re.search(
        rf"^## {re.escape(heading)}\s*$(.*?)(?=^## |\Z)", text, re.MULTILINE | re.DOTALL
    )
    assert m, f"no '## {heading}' section"
    return m.group(1)


def row_list(body: str) -> list[tuple[str, list[str]]]:
    """Each table row as (backticked first-cell id, other cells), in order."""
    out = []
    for line in body.splitlines():
        m = ROW.match(line)
        if m:
            out.append((m.group(1), [c.strip() for c in m.group(2).split("|")]))
    return out


def destination(cells: list[str]) -> str:
    return cells[0].strip("`")


RUBRIC_TEXT = RUBRIC.read_text()
MATRIX_TEXT = MATRIX.read_text()
# The rubric area table has the id in its second column; row_list() keys on the first.
RUBRIC_IDS = {
    m.group(1)
    for m in re.finditer(
        r"^\|[^|`]+\|\s*`([a-z][a-z-]*)`\s*\|",
        section(RUBRIC_TEXT, "Areas"),
        re.MULTILINE,
    )
}
AREA_LIST = row_list(section(MATRIX_TEXT, "Areas"))
FUNCTION_LIST = row_list(section(MATRIX_TEXT, "Functions that are not areas"))
AREA_ROWS = dict(AREA_LIST)
FUNCTION_ROWS = dict(FUNCTION_LIST)


ACCOUNTING = "Retirement accounting (#779)"
OPEN_GAPS = "### Open gaps"
# The gap issues a row may point at, and the domains whose old text is kept as
# the parity reference. A new gap issue is added here when it is filed.
GAP_ISSUES = {"889", "890", "891", "892"}
KEPT_DOMAINS = {"perf", "arch", "tests"}
ORCHESTRATOR = "repo-audit"
BOLD_LEAD = re.compile(r"^\s*(?:[-*]\s+|\d+\.\s+)?\*\*([^*\n]+?)\*\*")
CHECK_TABLE_HEADER = re.compile(r"^\|\s*Check(?: id)?\s*\|")
STAGE_TITLE = re.compile(r"Stage \d")
# The text #779 deletes: a row never cites it as the place a method lives.
REFUSED_ORCHESTRATOR_FILES = {"briefs.md"}
CHECK_SLUG = re.compile(r"[a-z][a-z0-9-]*")
CHECK_COLLECTION = re.compile(r"(?:CHECK_IDS|CHECKS)$")
# Playbook sections that hold many rules or the whole flow, so none of them
# pins one method: a row names the check, adapter or method section instead.
GENERIC_SECTIONS = {
    "Ground rules",
    "Procedure",
    "Report",
    "Checks",
    "Adapters",
    "Modes",
    "Composed runs",
    "Verdict and coverage",
}
ACCOUNT_ROW = re.compile(r"^\|\s*`([a-z][a-z0-9-]*)`\s*\|(.*)\|\s*$")
CODE_SPAN = re.compile(r"^`([^`]+)`$")
MODULE_DEST = re.compile(
    r"^(?P<module>[a-z]+-audit)(?::(?P<check>[a-z][a-z0-9-]*)|#(?P<heading>[^#].*))$"
)


def account_rows(body: str) -> list[tuple[str, list[str]]]:
    """Each table row of `body` as (id, cells after the id)."""
    out = []
    for line in body.splitlines():
        m = ACCOUNT_ROW.match(line)
        if m:
            out.append((m.group(1), [c.strip() for c in m.group(2).split("|")]))
    return out


def destination_error(dest: str, engineering: Path = ENGINEERING) -> str | None:
    """Why `dest` is not one valid destination, or None when it is.

    Valid forms: `<module>:<check id>` (see module_check_ids),
    `<module>#<heading>` (a heading of its playbook.md that names one method or
    adapter; the generic containers in GENERIC_SECTIONS are refused),
    `repo-audit:<path>#<heading>` (a heading or bold lead of an orchestrator
    file, never the whole file, a stage's own title or briefs.md),
    `#<issue>` (one of GAP_ISSUES) and `kept: <domain>`.
    """
    dest = dest.strip()
    if m := re.fullmatch(r"#(\d+)", dest):
        return (
            None
            if m.group(1) in GAP_ISSUES
            else f"issue #{m.group(1)} is not a gap issue"
        )
    if m := re.fullmatch(r"kept: ([a-z]+)", dest):
        return (
            None
            if m.group(1) in KEPT_DOMAINS
            else f"kept domain {m.group(1)!r} is not allowed"
        )
    if dest.startswith(f"{ORCHESTRATOR}:"):
        rel, sep, heading = dest[len(ORCHESTRATOR) + 1 :].partition("#")
        root = (engineering / ORCHESTRATOR).resolve()
        target = (root / rel).resolve()
        if rel in REFUSED_ORCHESTRATOR_FILES:
            return f"{rel!r} is the text #779 retires"
        if not rel or root not in target.parents or not target.is_file():
            return f"no orchestrator file {rel!r}"
        wanted = normalise(heading)
        if not sep or not wanted:
            return f"{rel!r} needs a #<heading>, not the whole file"
        if wanted in GENERIC_SECTIONS or STAGE_TITLE.match(wanted):
            return f"{wanted!r} is a generic section, not one method"
        if wanted in section_names(target.read_text(), bold_leads=True):
            return None
        return f"no heading or bold lead {wanted!r} in {rel}"
    m = MODULE_DEST.match(dest)
    if not m:
        return f"{dest!r} is not a destination form"
    module = engineering / m.group("module")
    playbook = module / "playbook.md"
    if not playbook.is_file():
        return f"no module {m.group('module')!r} with a playbook.md"
    if m.group("check"):
        check = m.group("check")
        if check in module_check_ids(module):
            return None
        return f"{check!r} is not a check id of {m.group('module')}"
    wanted = m.group("heading").strip()
    if wanted in GENERIC_SECTIONS:
        return f"{wanted!r} is a generic section, not one method"
    if normalise(wanted) in section_names(playbook.read_text()):
        return None
    return f"no heading {wanted!r} in {m.group('module')}/playbook.md"


def normalise(name: str) -> str:
    """A section name without backticks or a trailing full stop or colon."""
    return name.replace("`", "").strip().rstrip(".:").strip()


def section_names(text: str, bold_leads: bool = False) -> set[str]:
    """The names a row may cite in a Markdown file.

    Every heading below the title, and with `bold_leads` also the bold run that
    opens a paragraph or a list item (`**Execution boundary.**`), outside code
    fences. Orchestrator files keep many of their sections as bold leads.
    """
    names: set[str] = set()
    fenced = False
    for line in text.splitlines():
        if line.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
        if fenced:
            continue
        m = re.match(r"^#{2,6}\s+(.*?)\s*$", line)
        if not m and bold_leads:
            m = BOLD_LEAD.match(line)
        if m:
            names.add(normalise(m.group(1)))
    return names


def module_check_ids(module: Path) -> set[str]:
    """The check ids a module declares, from three places only.

    A heading of its playbook.md that is one backticked id, a row of a check
    table in it (a table whose header starts with `Check` or `Check id`) whose
    first cell is one backticked id, and a string in a module-level
    collection of its checks.py named `*CHECK_IDS` or `*CHECKS` (the elements
    of a tuple, list or set; the keys and string values of a dict). A word that
    merely appears in backticks or quotes, such as a status, an area, a tool or
    an evidence kind, is not a check id.
    """
    ids: set[str] = set()
    playbook = module / "playbook.md"
    if playbook.is_file():
        in_check_table = False
        for line in playbook.read_text().splitlines():
            if m := re.fullmatch(r"#{2,6}\s+`([^`]+)`\s*", line):
                ids.add(m.group(1))
            if CHECK_TABLE_HEADER.match(line):
                in_check_table = True
            elif not line.startswith("|"):
                in_check_table = False
            elif in_check_table and (m := re.match(r"\|\s*`([^`]+)`\s*\|", line)):
                ids.add(m.group(1))
    checks = module / "checks.py"
    if checks.is_file():
        for node in ast.parse(checks.read_text()).body:
            if isinstance(node, ast.Assign) and len(node.targets) == 1:
                target, value = node.targets[0], node.value
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                target, value = node.target, node.value
            else:
                continue
            if not (
                isinstance(target, ast.Name) and CHECK_COLLECTION.search(target.id)
            ):
                continue
            if isinstance(value, (ast.Tuple, ast.List, ast.Set)):
                members = value.elts
            elif isinstance(value, ast.Dict):
                members = [k for k in value.keys if k is not None] + value.values
            else:
                continue
            ids.update(
                n.value
                for n in members
                if isinstance(n, ast.Constant) and isinstance(n.value, str)
            )
    return {i for i in ids if CHECK_SLUG.fullmatch(i)}


def destination_cell_error(cell: str, engineering: Path = ENGINEERING) -> str | None:
    """A destination cell holds exactly one code span, and it must be valid."""
    m = CODE_SPAN.match(cell.strip())
    if not m:
        return f"{cell!r} is not exactly one code span"
    return destination_error(m.group(1), engineering)


ACCOUNT_TEXT = section(MATRIX_TEXT, ACCOUNTING)
ACCOUNT_MAIN, _, ACCOUNT_GAPS = ACCOUNT_TEXT.partition(OPEN_GAPS)
ACCOUNT_LIST = account_rows(ACCOUNT_MAIN)
GAP_LIST = account_rows(ACCOUNT_GAPS)


class AreaCoverageTests(unittest.TestCase):
    def test_rubric_table_parses_some_ids(self):
        # Guards the parser: an empty set would make the equality below pass
        # vacuously.
        self.assertTrue(RUBRIC_IDS)

    def test_matrix_covers_exactly_the_rubric_ids(self):
        self.assertEqual(
            set(AREA_ROWS),
            RUBRIC_IDS,
            "matrix and rubric area ids differ; update migration-matrix.md",
        )


class UniqueRowTests(unittest.TestCase):
    def test_no_row_id_repeats_within_a_table(self):
        # dict() would silently keep the last of two rows with the same id.
        for label, table in (("area", AREA_LIST), ("function", FUNCTION_LIST)):
            ids = [row_id for row_id, _ in table]
            with self.subTest(kind=label):
                self.assertEqual(len(ids), len(set(ids)))


class DestinationTests(unittest.TestCase):
    def test_every_row_has_an_allowed_destination(self):
        for label, table in (("area", AREA_ROWS), ("function", FUNCTION_ROWS)):
            for row_id, cells in table.items():
                with self.subTest(kind=label, id=row_id):
                    self.assertIn(destination(cells), DESTINATIONS)

    def test_every_area_row_names_a_domain_or_explicit_non_destination(self):
        # Areas are never orchestrator-kept; they go to a domain, or are
        # explicitly retired or deferred.
        for row_id, cells in AREA_ROWS.items():
            with self.subTest(id=row_id):
                self.assertIn(destination(cells), DOMAINS | {"retired", "deferred"})


class FunctionCoverageTests(unittest.TestCase):
    def test_each_non_area_function_has_a_row(self):
        for fn in sorted(FUNCTION_IDS):
            with self.subTest(function=fn):
                self.assertIn(fn, FUNCTION_ROWS)

    def test_no_function_row_collides_with_an_area_id(self):
        self.assertFalse(set(FUNCTION_ROWS) & set(AREA_ROWS))


class CountLineTests(unittest.TestCase):
    def test_count_line_matches_the_area_table(self):
        text = " ".join(section(MATRIX_TEXT, "Areas").split())
        m = re.search(r"Counts \(areas\): (.+?)\.", text)
        self.assertIsNotNone(m, "no 'Counts (areas):' line")
        assert m
        stated = {k: int(v) for k, v in re.findall(r"([a-z]+) (\d+)", m.group(1))}
        actual: dict[str, int] = {}
        for cells in AREA_ROWS.values():
            dest = destination(cells)
            actual[dest] = actual.get(dest, 0) + 1
        for key in DOMAINS | {"retired", "deferred"}:
            with self.subTest(destination=key):
                self.assertEqual(stated.get(key, 0), actual.get(key, 0))


class AccountingTableTests(unittest.TestCase):
    def test_table_and_open_gaps_parse_some_rows(self):
        # Guards the parser: an empty list would make the checks below vacuous.
        self.assertTrue(ACCOUNT_LIST)
        self.assertIn(OPEN_GAPS, ACCOUNT_TEXT)

    def test_no_row_id_repeats_across_the_accounting_tables(self):
        ids = [row_id for row_id, _ in ACCOUNT_LIST + GAP_LIST]
        self.assertEqual(len(ids), len(set(ids)))

    def test_every_row_has_exactly_one_valid_destination(self):
        for row_id, cells in ACCOUNT_LIST:
            with self.subTest(id=row_id):
                # Source, method, destination, evidence.
                self.assertEqual(len(cells), 4, "row does not have four more cells")
                self.assertIsNone(destination_cell_error(cells[2]))

    def test_every_row_names_its_source_method_and_evidence(self):
        for row_id, cells in ACCOUNT_LIST:
            with self.subTest(id=row_id):
                for cell in (cells[0], cells[1], cells[3]):
                    self.assertTrue(cell.strip())

    def test_open_gap_rows_name_a_module_source_method_and_reason(self):
        # A gap row has no destination column: it is not accounted for. It says
        # which module should carry it.
        for row_id, cells in GAP_LIST:
            with self.subTest(id=row_id):
                self.assertEqual(len(cells), 4, "gap row does not have four more cells")
                self.assertTrue(all(c.strip() for c in cells))
                module = ENGINEERING / cells[0]
                self.assertTrue(
                    cells[0].endswith("-audit")
                    and cells[0] != ORCHESTRATOR
                    and (module / "playbook.md").is_file(),
                    f"{cells[0]!r} is not a module with a playbook.md",
                )


class DestinationFormTests(unittest.TestCase):
    """The validator itself, over a throwaway engineering folder."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._tmp.name)
        mod = cls.root / "demo-audit"
        mod.mkdir()
        (mod / "checks.py").write_text(
            "CHECK_IDS = ('collection-check',)\n"
            "MODEL_CHECK_IDS = ['listed-model-check']\n"
            "ACCESSIBILITY_CHECKS = {'dict-key-check': 1}\n"
            "SCANNER_CHECK_IDS = {'scan tool': 'scanner-check'}\n"
            "STATUSES = ('pass', 'fail')\n"
            "AREAS = ('ops-release',)\n"
            "AUTOMATED = ('axe', 'probe')\n"
            "NOTE = 'mentioned-check'\n"
        )
        (mod / "playbook.md").write_text(
            "# Demo\n\n## Ground rules\n\n### `heading-check`\n\n"
            "Uses `prose-check`, `pass`, `axe` and `ops-release`.\n\n"
            "## Adapters\n\n### Privacy adapter\n\n## Prohibited commands\n\n"
            "| Check | Kind |\n| --- | --- |\n| `table-check` | static |\n\n"
            "| Status | Meaning |\n| --- | --- |\n| `other-table-word` | not a check |\n"
        )
        orch = cls.root / ORCHESTRATOR
        (orch / "stages").mkdir(parents=True)
        (orch / "stages" / "1-scope.md").write_text(
            "# Title\n\n## Stage 1 — Scope\n\n"
            "**Private literals.** A private string.\n\n"
            "- **Untrusted: ask once.** Ask.\n\n"
            "```\n**In a fence.**\n```\n\n### Ground rules\n"
        )
        (orch / "briefs.md").write_text("## Security\n")
        (cls.root / "outside.md").write_text("not an orchestrator file\n")

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def error(self, dest: str) -> str | None:
        return destination_error(dest, self.root)

    def test_valid_forms_pass(self):
        for dest in (
            "demo-audit:collection-check",
            "demo-audit:listed-model-check",
            "demo-audit:dict-key-check",
            "demo-audit:scanner-check",
            "demo-audit:heading-check",
            "demo-audit:table-check",
            "demo-audit#Privacy adapter",
            "demo-audit#Prohibited commands",
            "demo-audit#heading-check",
            f"{ORCHESTRATOR}:stages/1-scope.md#Private literals",
            f"{ORCHESTRATOR}:stages/1-scope.md#Untrusted: ask once",
            "#889",
            "#892",
            "kept: perf",
            "kept: arch",
            "kept: tests",
        ):
            with self.subTest(dest=dest):
                self.assertIsNone(self.error(dest))

    def test_invalid_forms_fail(self):
        for dest in (
            "demo-audit:no-such-check",
            "demo-audit#No such heading",
            "demo-audit",
            "other-audit:collection-check",
            f"{ORCHESTRATOR}:stages/9-nope.md#Private literals",
            f"{ORCHESTRATOR}:../outside.md#Private literals",
            f"{ORCHESTRATOR}:briefs.md",
            f"{ORCHESTRATOR}:briefs.md#Security",
            f"{ORCHESTRATOR}:stages/1-scope.md",
            f"{ORCHESTRATOR}:stages/1-scope.md#",
            f"{ORCHESTRATOR}:stages/1-scope.md#No such heading",
            f"{ORCHESTRATOR}:stages/1-scope.md#Stage 1 — Scope",
            f"{ORCHESTRATOR}:stages/1-scope.md#Ground rules",
            f"{ORCHESTRATOR}:stages/1-scope.md#In a fence",
            f"{ORCHESTRATOR}:stages/1-scope.md#Title",
            f"{ORCHESTRATOR}:",
            "#1",
            "#8890",
            "kept: ux",
            "kept:perf",
            "",
            "new gap",
        ):
            with self.subTest(dest=dest):
                self.assertIsNotNone(self.error(dest))

    def test_a_word_that_is_not_a_check_id_is_refused(self):
        # Quoted in checks.py, backticked in the playbook or named by a
        # collection that is not a check collection: still no check.
        for dest in (
            "demo-audit:mentioned-check",
            "demo-audit:prose-check",
            "demo-audit:pass",
            "demo-audit:fail",
            "demo-audit:ops-release",
            "demo-audit:axe",
            "demo-audit:scan tool",
            "demo-audit:other-table-word",
        ):
            with self.subTest(dest=dest):
                self.assertIsNotNone(self.error(dest))

    def test_a_generic_section_is_refused_but_a_method_section_is_not(self):
        for name in sorted(GENERIC_SECTIONS):
            with self.subTest(section=name):
                self.assertIsNotNone(self.error(f"demo-audit#{name}"))
        self.assertIsNone(self.error("demo-audit#Prohibited commands"))

    def test_a_check_id_is_not_matched_inside_another_word(self):
        self.assertIsNotNone(self.error("demo-audit:collection"))

    def test_a_cell_must_be_exactly_one_code_span(self):
        for cell in (
            "`#889`, `#890`",
            "`#889` and `kept: arch`",
            "#889",
            "",
            "`#889` `#890`",
        ):
            with self.subTest(cell=cell):
                self.assertIsNotNone(destination_cell_error(cell, self.root))
        self.assertIsNone(destination_cell_error("`#889`", self.root))


if __name__ == "__main__":
    unittest.main()
