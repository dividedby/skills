"""Self-tests for migration-matrix.md.

Checks that the matrix covers every rubric area id, that every row names a
destination the matrix allows, and that the functions that are not areas each
have a row. Standard library only.

Run: python3 -B shared/audit/migration_matrix.test.py
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUBRIC = HERE.parents[1] / "skills" / "engineering" / "repo-audit" / "rubric.md"
MATRIX = HERE / "migration-matrix.md"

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


if __name__ == "__main__":
    unittest.main()
