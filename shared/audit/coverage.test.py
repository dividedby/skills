"""Self-tests for coverage.py.

Standard library only.

Run: python3 -B shared/audit/coverage.test.py
"""

from __future__ import annotations

import importlib.util
import sys
import unittest
from dataclasses import dataclass
from importlib.machinery import SourceFileLoader
from pathlib import Path
from typing import ClassVar, cast

HERE = Path(__file__).resolve().parent


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, HERE / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    cast(SourceFileLoader, spec.loader).exec_module(module)
    return module


# By path, as every audit module loads it: a sibling `status` is not on sys.path.
cov = _load("audit_coverage_under_test", "coverage.py")
st = _load("audit_status_under_test", "status.py")

NA = {"exposure": ("no published service",)}


@dataclass
class Row:
    check_id: str
    status: str
    reason: str | None = None

    def __post_init__(self) -> None:
        st.validate_check_status(self.status)


def judged(check: str, status: str, reason=None):
    return cov.judged_result(check, {"status": status, "reason": reason}, Row, NA)


class JudgedResultTests(unittest.TestCase):
    def test_a_decided_status_needs_no_reason(self):
        for status in ("pass", "fail"):
            with self.subTest(status=status):
                self.assertEqual(
                    judged("exposure", status), Row("exposure", status, None)
                )

    def test_not_applicable_needs_a_reason_from_the_table(self):
        row = judged("exposure", "not-applicable", "  no published service ")
        self.assertEqual(row.status, "not-applicable")
        for reason in ("whatever", "", "   ", None):
            with (
                self.subTest(reason=reason),
                self.assertRaisesRegex(ValueError, "exposure: not-applicable"),
            ):
                judged("exposure", "not-applicable", reason)

    def test_not_applicable_for_a_check_with_no_table_entry_is_refused(self):
        with self.assertRaises(ValueError):
            judged("other", "not-applicable", "no published service")

    def test_a_gap_status_needs_its_reason(self):
        for status in ("not-assessed", "error", "blocked"):
            with self.subTest(status=status):
                self.assertEqual(
                    judged("exposure", status, "could not read").reason,
                    "could not read",
                )
                for reason in (None, "", "  "):
                    with (
                        self.subTest(reason=reason),
                        self.assertRaisesRegex(ValueError, "needs its reason"),
                    ):
                        judged("exposure", status, reason)

    def test_an_unknown_status_is_refused_by_the_result_class(self):
        with self.assertRaises(ValueError):
            judged("exposure", "passed")

    def test_the_reason_table_and_class_have_no_default(self):
        with self.assertRaises(TypeError):
            cov.judged_result("exposure", {"status": "pass"})  # type: ignore[call-arg]


class ParseJudgedTests(unittest.TestCase):
    def parse(self, raw, known=("exposure", "rollout")):
        return cov.parse_judged(
            raw,
            lambda c: c in known,
            "unknown judged check id {check!r}",
            lambda c, item: judged(c, str(item.get("status")), item.get("reason")),
        )

    def test_no_list_is_no_rows(self):
        self.assertEqual(self.parse(None), {})
        self.assertEqual(self.parse([]), {})

    def test_entries_are_keyed_by_check_id(self):
        got = self.parse(
            [
                {"check_id": "rollout", "status": "pass"},
                {"check_id": "exposure", "status": "fail"},
            ]
        )
        self.assertEqual(list(got), ["rollout", "exposure"])
        self.assertEqual(got["exposure"].status, "fail")

    def test_malformed_input_is_refused(self):
        cases = (
            ("a non-list", {"check_id": "exposure"}, TypeError, "JSON list"),
            ("a non-object item", ["x"], TypeError, "must be an object"),
            (
                "an unknown id",
                [{"check_id": "nope", "status": "pass"}],
                ValueError,
                "unknown judged check id 'nope'",
            ),
            (
                "a missing id",
                [{"status": "pass"}],
                ValueError,
                "unknown judged check id 'None'",
            ),
            (
                "an id twice",
                [
                    {"check_id": "exposure", "status": "pass"},
                    {"check_id": "exposure", "status": "fail"},
                ],
                ValueError,
                "listed twice",
            ),
            (
                "a bad entry",
                [{"check_id": "exposure", "status": "not-assessed"}],
                ValueError,
                "needs its reason",
            ),
        )
        for label, raw, error, text in cases:
            with self.subTest(label), self.assertRaisesRegex(error, text):
                self.parse(raw)

    def test_the_caller_words_the_unknown_id_error(self):
        with self.assertRaisesRegex(ValueError, r"'nope' is not judged"):
            cov.parse_judged(
                [{"check_id": "nope"}],
                lambda c: False,
                "{check!r} is not judged",
                lambda c, item: item,
            )


class CoverageRowTests(unittest.TestCase):
    def rows(self, *statuses):
        return [
            (f"m{i}", s, "why" if s != "pass" else None) for i, s in enumerate(statuses)
        ]

    def test_everything_run_is_not_mostly_skipped(self):
        got = cov.coverage_row("a", self.rows("pass", "fail"), ())
        self.assertEqual(got["planned_methods"], ["m0", "m1"])
        self.assertEqual(got["skipped_methods"], [])
        self.assertFalse(got["mostly_skipped"])
        self.assertIsNone(got["not_assessed_reason"])

    def test_a_tie_is_not_mostly_skipped_and_more_than_half_is(self):
        tie = cov.coverage_row("a", self.rows("pass", "not-assessed"), ())
        self.assertFalse(tie["mostly_skipped"])
        self.assertIsNone(tie["not_assessed_reason"])
        most = cov.coverage_row("a", self.rows("pass", "error", "blocked"), ())
        self.assertTrue(most["mostly_skipped"])
        self.assertEqual(
            most["not_assessed_reason"], "2 of 3 planned methods not run: why"
        )

    def test_a_not_applicable_row_is_in_neither_list(self):
        got = cov.coverage_row("a", self.rows("pass", "not-applicable"), ())
        self.assertEqual(got["planned_methods"], ["m0"])
        self.assertEqual(got["skipped_methods"], [])

    def test_a_skipped_method_carries_its_reason_or_a_placeholder(self):
        got = cov.coverage_row("a", [("m", "not-assessed", None)], ())
        self.assertEqual(
            got["skipped_methods"], [{"method": "m", "reason": "no reason given"}]
        )

    def test_an_unknown_status_is_refused(self):
        with self.assertRaises(ValueError):
            cov.coverage_row("a", [("m", "passed", None)], ())

    def test_nothing_planned_is_empty_and_not_mostly_skipped(self):
        got = cov.coverage_row("a", [], ())
        self.assertEqual((got["planned_methods"], got["mostly_skipped"]), ([], False))


class PrimaryMethodTests(unittest.TestCase):
    ROWS: ClassVar[list[tuple[str, str, str | None]]] = [
        ("a", "not-assessed", "no network"),
        ("b", "pass", None),
        ("c", "pass", None),
        ("d", "not-applicable", "n/a"),
    ]

    def test_the_row_carries_the_planned_catalogue_primaries_in_catalogue_order(self):
        got = cov.coverage_row("x", self.ROWS, ["c", "d", "a", "zz"])
        self.assertEqual(got["primary_methods"], ["c", "a"])

    def test_every_primary_skipped_is_mostly_skipped_with_its_own_reason(self):
        # 1 of 3 skipped: a tie-or-better for the majority rule.
        got = cov.coverage_row("x", self.ROWS, ["a", "d"])
        self.assertEqual(got["primary_methods"], ["a"])
        self.assertTrue(got["mostly_skipped"])
        self.assertEqual(
            got["not_assessed_reason"], "primary method(s) not run: a: no network"
        )

    def test_one_primary_running_keeps_the_area_assessed(self):
        got = cov.coverage_row("x", self.ROWS, ["a", "b"])
        self.assertFalse(got["mostly_skipped"])
        self.assertIsNone(got["not_assessed_reason"])

    def test_a_not_applicable_primary_is_not_planned_so_never_skipped(self):
        got = cov.coverage_row("x", self.ROWS, ["d", "b"])
        self.assertEqual(got["primary_methods"], ["b"])
        self.assertFalse(got["mostly_skipped"])

    def test_with_no_catalogue_primary_planned_every_planned_method_is_primary(self):
        got = cov.coverage_row("x", self.ROWS, ["d"])
        self.assertEqual(got["primary_methods"], ["a", "b", "c"])
        self.assertFalse(got["mostly_skipped"])

    def test_the_majority_reason_wins_when_both_apply(self):
        rows = [("a", "error", "boom"), ("b", "blocked", "stuck"), ("c", "pass", None)]
        got = cov.coverage_row("x", rows, ["a"])
        self.assertEqual(
            got["not_assessed_reason"], "2 of 3 planned methods not run: boom"
        )

    def test_primary_has_no_default(self):
        with self.assertRaises(TypeError):
            cov.coverage_row("x", self.ROWS)  # type: ignore[call-arg]

    def test_the_row_passes_the_gate_when_settled_and_not_when_hand_edited_to_pass(
        self,
    ):
        row = cov.coverage_row("repo-hygiene", self.ROWS, ["a"])

        def doc(verdict, reason):
            return {
                "scorecard": {
                    "areas": [
                        {
                            "area": "repo-hygiene",
                            "applies": True,
                            "verdict": verdict,
                            "not_assessed_reason": reason,
                        }
                    ]
                },
                "coverage": [{**row, "read": True, "not_assessed_reason": reason}],
            }

        self.assertEqual(
            st.verdict_problems(
                doc("not_assessed", row["not_assessed_reason"]), require_planned=True
            ),
            [],
        )
        for strict in (False, True):
            self.assertEqual(
                st.verdict_problems(doc("ready", None), require_planned=strict),
                ["repo-hygiene: ready with every primary method skipped"],
            )


class MissingIdsTests(unittest.TestCase):
    def test_the_missing_ids_keep_catalogue_order(self):
        self.assertEqual(
            cov.missing_ids(["c", "a", "b", "d"], ["b", "x"]), ["c", "a", "d"]
        )

    def test_nothing_missing_and_everything_missing(self):
        self.assertEqual(cov.missing_ids(["a"], {"a"}), [])
        self.assertEqual(cov.missing_ids(["a", "b"], []), ["a", "b"])


def kw(**kwargs):
    return kwargs


class AreaVerdictTests(unittest.TestCase):
    NOTHING = "nothing planned here"

    def verdict(
        self, severities=(), gaps=(), failures=0, planned=("a",), skipped=(), primary=()
    ):
        return cov.area_verdict(
            list(severities),
            list(gaps),
            failures,
            planned,
            skipped,
            self.NOTHING,
            primary,
        )

    def test_the_ordering_worst_first(self):
        cases = (
            ("blocker", kw(severities=["blocker"]), ("not_ready", None)),
            ("high", kw(severities=["high"]), ("ready_with_fixes", None)),
            ("med", kw(severities=["med"]), ("ready_with_fixes", None)),
            ("low", kw(severities=["low"]), ("ready", None)),
            ("none", kw(), ("ready", None)),
            ("a failed check", kw(failures=1), ("ready_with_fixes", None)),
            ("a gap", kw(gaps=["gap one", "two"]), ("not_assessed", "gap one")),
            (
                "a gap over a low finding",
                kw(severities=["low"], gaps=["gap one"]),
                ("not_assessed", "gap one"),
            ),
            (
                "a failure over a gap",
                kw(failures=1, gaps=["gap one"]),
                ("ready_with_fixes", None),
            ),
        )
        for label, kwargs, want in cases:
            with self.subTest(label):
                self.assertEqual(self.verdict(**kwargs), want)

    def test_nothing_planned_is_not_assessed_with_the_callers_reason(self):
        self.assertEqual(self.verdict(planned=[]), ("not_assessed", self.NOTHING))

    def test_planned_none_skips_the_nothing_planned_rule(self):
        self.assertEqual(self.verdict(planned=None), ("ready", None))

    def test_nothing_planned_never_downgrades_a_blocker(self):
        self.assertEqual(
            self.verdict(severities=["blocker"], planned=[]), ("not_ready", None)
        )

    def test_a_mostly_skipped_pass_becomes_not_assessed_but_a_tie_passes(self):
        skip = lambda n: [{"method": f"m{i}", "reason": "r"} for i in range(n)]
        self.assertEqual(
            self.verdict(planned=["a", "b"], skipped=skip(1)), ("ready", None)
        )
        self.assertEqual(
            self.verdict(planned=["a", "b", "c"], skipped=skip(2)),
            ("not_assessed", "2 of 3 planned methods not run: r"),
        )
        self.assertEqual(
            self.verdict(
                severities=["blocker"], planned=["a", "b", "c"], skipped=skip(3)
            ),
            ("not_ready", None),
        )

    def test_a_pass_whose_primaries_were_all_skipped_becomes_not_assessed(self):
        skipped = [{"method": "a", "reason": "no network"}]
        planned = ["a", "b"]  # a tie for the majority rule
        for severities in ([], ["low"], ["med"]):
            with self.subTest(severities=severities):
                self.assertEqual(
                    self.verdict(
                        severities=severities,
                        planned=planned,
                        skipped=skipped,
                        primary=["a"],
                    ),
                    ("not_assessed", "primary method(s) not run: a: no network"),
                )
        self.assertEqual(
            self.verdict(planned=planned, skipped=skipped, primary=["b"]),
            ("ready", None),
        )
        self.assertEqual(
            self.verdict(
                severities=["blocker"], planned=planned, skipped=skipped, primary=["a"]
            ),
            ("not_ready", None),
        )

    def test_an_unknown_severity_is_refused(self):
        with self.assertRaisesRegex(ValueError, "unknown severity 'critical'"):
            self.verdict(severities=["critical"])


if __name__ == "__main__":
    unittest.main()
