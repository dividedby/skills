"""Self-tests for the research-audit playbook's deterministic checks (checks.py).

Runs the run gate, the query floor, the source kinds, the source records, the
budget, the evidence routing and the output guard over the fixtures' canned results
and over small inline cases, without a model or a network, and holds the playbook to
what the fixtures and expectations.json say: the module runs for `--research`, or
for `--all` on a public repo that passes the market test, and otherwise is Not
assessed with the reason (#825 AC 5); the query floor, source kinds and budget are
the market lens's, unchanged (ADR 0049); each source carries its URL and the
revision or date read, an unreadable one `not-assessed` with no revision (ADR 0045);
the module owns no area and rates nothing, and its evidence feeds `external-facts`
and `tech-stack`; and the playbook says it is the only module that uses the network.
It also holds the outputs to the shared scrub.

Needs only the standard library. No model call, no network.

Run: python3 -B skills/engineering/research-audit/playbook.test.py
"""

from __future__ import annotations

import ast
import contextlib
import copy
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[2]
SCRUB = REPO_ROOT / "shared" / "audit" / "scrub.py"
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "evals"))
import checks
import fixtures

EXPECTATIONS = json.loads((HERE / "evals" / "expectations.json").read_text())
CATALOG = EXPECTATIONS["checks"]
FIXTURE_EXPECTATIONS = EXPECTATIONS["fixtures"]


def query(
    topic: str, kind: str, text: str = "a search", **extra: Any
) -> dict[str, Any]:
    return {"topic": topic, "text": text, "kind": kind, **extra}


def floor_queries() -> list[dict[str, Any]]:
    """Exactly the floor: three queries on each topic, across two kinds."""
    return [query(checks.COMPETITORS, "web-search", f"c{i}") for i in range(3)] + [
        query(checks.USERS, "forum", f"u{i}") for i in range(3)
    ]


def source(**kwargs: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "url": "https://docs.example.invalid/page",
        "topic": checks.GOTCHAS,
        "kind": "vendor-docs",
        "revision": "v1",
    }
    base.update(kwargs)
    return base


def request(**kwargs: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "selection": {"research": True, "visibility": "public"},
        "tier": "medium",
        "queries": floor_queries(),
        "sources": [source()],
        "usage": {"tokens": 1000, "seconds": 10},
    }
    base.update(kwargs)
    return base


def why(row: checks.CheckResult) -> str:
    assert row.reason is not None
    return row.reason


def statuses(result: dict[str, Any]) -> dict[str, str]:
    return {c["check_id"]: c["status"] for c in result["checks"]}


def run_cli(*args: str, **kwargs: Any) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(HERE / "checks.py"), *args],
        capture_output=True,
        text=True,
        check=False,
        **kwargs,
    )


class FixtureCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.root = Path(tmp.name)
        cls.fixtures = fixtures.generate(cls.root / "fx")

    def request_of(self, name: str) -> dict[str, Any]:
        return json.loads((self.fixtures[name] / "request.json").read_text())

    def write(self, name: str, data: Any) -> str:
        path = self.root / name
        path.write_text(data if isinstance(data, str) else json.dumps(data))
        return str(path)


class RunGateTests(unittest.TestCase):
    CASES = (
        # (research, all, visibility, names_other_users, runs)
        (True, False, "public", True, True),
        (True, False, "public", False, True),
        (True, False, "private", False, True),
        (True, False, "unknown", None, True),
        (True, True, "private", False, True),
        (False, True, "public", True, True),
        (False, True, "public", False, False),
        (False, True, "public", None, False),
        (False, True, "private", True, False),
        (False, True, "unknown", True, False),
        (False, False, "public", True, False),
        (False, False, "private", False, False),
    )

    def gate(self, research, all_, visibility, others):
        return checks.gate_row(
            checks.Selection.from_dict(
                {
                    "research": research,
                    "all": all_,
                    "visibility": visibility,
                    "names_other_users": others,
                }
            )
        )

    def test_it_runs_for_research_or_for_all_on_a_public_repo_that_passes_the_market_test(
        self,
    ):
        for research, all_, visibility, others, runs in self.CASES:
            with self.subTest(
                research=research, all=all_, visibility=visibility, others=others
            ):
                row = self.gate(research, all_, visibility, others)
                self.assertEqual(row.status, "pass" if runs else "not-assessed")
                self.assertEqual(row.reason is None, runs)

    def test_each_way_of_not_running_gives_its_own_reason(self):
        reasons = {
            "neither": why(self.gate(False, False, "public", True)),
            "private": why(self.gate(False, True, "private", True)),
            "unknown": why(self.gate(False, True, "unknown", True)),
            "no users": why(self.gate(False, True, "public", False)),
            "not read": why(self.gate(False, True, "public", None)),
        }
        self.assertTrue(reasons["neither"].startswith("Not selected"))
        for key in ("private", "unknown", "no users", "not read"):
            self.assertTrue(reasons[key].startswith("Market test failed"), key)
        self.assertIn("private", reasons["private"])
        self.assertIn("counts as not public", reasons["unknown"])
        self.assertIn("no users other than the owner", reasons["no users"])
        self.assertIn("was not read", reasons["not read"])
        self.assertEqual(len(set(reasons.values())), 5)

    def test_every_reason_names_the_command_that_adds_the_evidence(self):
        for research, all_, visibility, others, runs in self.CASES:
            if not runs:
                row = self.gate(research, all_, visibility, others)
                with self.subTest(all=all_, visibility=visibility, others=others):
                    self.assertIn("run with `--research`", why(row))

    def test_a_module_that_did_not_run_decides_nothing_else_and_the_run_is_complete(
        self,
    ):
        for selection in (
            {"all": True, "visibility": "private", "names_other_users": True},
            {"visibility": "public", "names_other_users": True},
        ):
            with self.subTest(selection=selection):
                result = checks.run(request(selection=selection))
                self.assertFalse(result["ran"])
                self.assertEqual(result["run_state"], "complete")
                self.assertEqual(
                    [c["check_id"] for c in result["checks"]], ["run-gate"]
                )
                self.assertEqual(result["queries"], [])
                self.assertEqual(result["sources"], [])
                self.assertEqual(result["lens_coverage"], [])
                self.assertEqual(result["not_assessed"]["module"], "research")
                self.assertEqual(
                    result["not_assessed"]["reason"], result["checks"][0]["reason"]
                )

    def test_an_input_it_cannot_decide_is_refused_never_a_pass(self):
        with self.assertRaises(ValueError):
            checks.Selection.from_dict({"all": True, "visibility": "internal"})
        with self.assertRaises(ValueError):
            checks.Selection.from_dict(
                {"all": True, "visibility": "public", "names_other_users": "yes"}
            )

    def test_the_market_test_is_stated_in_the_matrix_row_and_the_adr(self):
        adr = (
            REPO_ROOT
            / "docs"
            / "adr"
            / "0049-repo-audit-lens-roster-depth-levels-and-budgets.md"
        ).read_text()
        text = " ".join(adr.split())
        self.assertIn(
            '(a GitHub remote that says so; "unknown" counts as not public)', text
        )
        self.assertIn("name users other than the owner", text)
        matrix = (REPO_ROOT / "shared" / "audit" / "migration-matrix.md").read_text()
        row = next(
            line for line in matrix.splitlines() if line.startswith("| `market`")
        )
        self.assertIn("passes the market test", row)
        self.assertIn("`--all` runs it only on a public repo", row)


class QueryFloorTests(unittest.TestCase):
    def rows(self, raws):
        queries = [checks.Query.from_dict(q) for q in raws]
        return checks.floor_row(queries), checks.kinds_row(queries)

    def test_the_floor_is_three_queries_for_each_of_two_topics_and_two_kinds(self):
        self.assertEqual(checks.QUERY_FLOOR_PER_TOPIC, 3)
        self.assertEqual(
            checks.FLOOR_TOPICS, ("competitors-prior-art", "what-users-say")
        )
        self.assertEqual(checks.MIN_SOURCE_KINDS, 2)

    def test_the_numbers_are_the_market_lens_s_in_the_brief_it_replaces(self):
        brief = (
            REPO_ROOT / "skills" / "engineering" / "repo-audit" / "briefs.md"
        ).read_text()
        text = " ".join(brief.split())
        self.assertIn(
            "at least three search queries for each of **Competitors and prior art** "
            "and **What users say**, across at least two kinds of source",
            text,
        )
        self.assertIn("with the queries listed in the report", text)
        self.assertIn("a blocked source gets a stated alternative", text)
        self.assertIn("One short quote per source (under 15 words) with its URL", text)

    def test_exactly_the_floor_passes_both_rows(self):
        floor, kinds = self.rows(floor_queries())
        self.assertEqual((floor.status, kinds.status), ("pass", "pass"))

    def test_below_the_floor_on_either_topic_is_not_a_complete_result(self):
        for drop in (checks.COMPETITORS, checks.USERS):
            queries = floor_queries()
            index = next(i for i, q in enumerate(queries) if q["topic"] == drop)
            del queries[index]
            with self.subTest(short=drop):
                floor, _ = self.rows(queries)
                self.assertEqual(floor.status, "not-assessed")
                self.assertTrue(floor.partial)
                self.assertIn(f"{drop} has 2 of 3 queries", why(floor))
                self.assertIn("not complete", why(floor))

    def test_other_topics_do_not_count_toward_the_floor(self):
        queries = floor_queries()[:-1] + [query(checks.GOTCHAS, "forum")]
        floor, _ = self.rows(queries)
        self.assertEqual(floor.status, "not-assessed")

    def test_a_blocked_query_is_listed_and_does_not_count(self):
        queries = floor_queries()
        queries[0] = {
            **queries[0],
            "blocked": True,
            "alternative": "searched the same terms on the project's tracker",
        }
        floor, _ = self.rows(queries)
        self.assertEqual(floor.status, "not-assessed")
        self.assertIn("competitors-prior-art has 2 of 3", why(floor))
        # The stated alternative is a query that counts.
        queries.append(query(checks.COMPETITORS, "github-search", "alt"))
        floor, _ = self.rows(queries)
        self.assertEqual(floor.status, "pass")

    def test_a_blocked_source_with_no_alternative_is_not_a_pass(self):
        queries = floor_queries() + [
            query(checks.USERS, "reddit", "blocked one", blocked=True)
        ]
        floor, _ = self.rows(queries)
        self.assertEqual(floor.status, "not-assessed")
        self.assertTrue(floor.partial)
        self.assertIn("no stated alternative: reddit (what-users-say)", why(floor))
        queries[-1]["alternative"] = "the same question on a forum"
        self.assertEqual(self.rows(queries)[0].status, "pass")

    def test_one_kind_of_source_is_below_the_floor_for_the_whole_run(self):
        queries = [{**q, "kind": "web-search"} for q in floor_queries()]
        floor, kinds = self.rows(queries)
        self.assertEqual(floor.status, "pass")
        self.assertEqual(kinds.status, "not-assessed")
        self.assertTrue(kinds.partial)
        self.assertIn("web-search", why(kinds))

    def test_the_two_kinds_may_fall_on_different_topics(self):
        queries = [
            {
                **q,
                "kind": "github-search"
                if q["topic"] == checks.COMPETITORS
                else "forum",
            }
            for q in floor_queries()
        ]
        self.assertEqual(self.rows(queries)[1].status, "pass")

    def test_a_blocked_kind_is_not_a_kind_the_run_covered(self):
        queries = [{**q, "kind": "forum"} for q in floor_queries()]
        queries[0] = query(
            checks.COMPETITORS,
            "github-search",
            "blocked",
            blocked=True,
            alternative="a web search",
        )
        _, kinds = self.rows(queries)
        self.assertEqual(kinds.status, "not-assessed")

    def test_an_unknown_topic_or_kind_is_refused(self):
        with self.assertRaises(ValueError):
            checks.Query.from_dict(query("pricing", "forum"))
        with self.assertRaises(ValueError):
            checks.Query.from_dict(query(checks.USERS, "telegram"))
        with self.assertRaises(ValueError):
            checks.Query.from_dict(query(checks.USERS, "forum", text="  "))

    def test_the_run_lists_every_query_including_the_blocked_one(self):
        queries = floor_queries() + [
            query(checks.USERS, "reddit", "x", blocked=True, alternative="y")
        ]
        result = checks.run(request(queries=queries))
        self.assertEqual(len(result["queries"]), 7)
        self.assertTrue(any(q["blocked"] for q in result["queries"]))


class SourceRecordTests(unittest.TestCase):
    def test_a_page_read_carries_its_url_and_the_revision_or_the_date_read(self):
        by_revision = checks.source_record(source(revision="commit 3f9ac21"))
        self.assertEqual(
            (by_revision["status"], by_revision["revision_read"]),
            ("pass", "commit 3f9ac21"),
        )
        by_date = checks.source_record(source(revision=None, date_read="2026-12-03"))
        self.assertEqual(
            (by_date["status"], by_date["date_read"], by_date["revision_read"]),
            ("pass", "2026-12-03", None),
        )
        self.assertEqual(by_revision["url"], "https://docs.example.invalid/page")

    def test_a_page_read_with_neither_is_an_error_never_a_pass(self):
        rec = checks.source_record(source(revision=None))
        self.assertEqual(rec["status"], "error")
        self.assertIn("neither a revision nor the date read", rec["reason"])
        blank = checks.source_record(source(revision="  "))
        self.assertEqual(blank["status"], "error")

    def test_an_unreadable_source_is_not_assessed_with_no_revision(self):
        rec = checks.source_record(
            source(
                available=False,
                revision="stale",
                date_read="2026-12-03",
                quote="a quote",
                summary="a summary",
            )
        )
        self.assertEqual(rec["status"], "not-assessed")
        self.assertIn("docs.example.invalid did not answer", rec["reason"])
        for field in ("revision_read", "date_read", "quote", "summary"):
            self.assertIsNone(rec[field], field)
        self.assertEqual(rec["feeds"], [])

    def test_a_malformed_record_is_an_error(self):
        cases = {
            "no url": source(url=None),
            "not http": source(url="ftp://docs.example.invalid/x"),
            "no host": source(url="https:///x"),
            "unknown topic": source(topic="pricing"),
            "unknown kind": source(kind="telegram"),
            "bad date": source(revision=None, date_read="12/03/2026"),
            "impossible date": source(revision=None, date_read="2026-13-40"),
            "feeds outside the two": source(feeds=["privacy"]),
            "quote not a string": source(quote=["a", "b"]),
        }
        for label, raw in cases.items():
            with self.subTest(label):
                self.assertEqual(checks.source_record(raw)["status"], "error")

    def test_a_quote_is_under_fifteen_words(self):
        self.assertEqual(checks.QUOTE_WORDS_BELOW, 15)
        fourteen = " ".join(["word"] * 14)
        fifteen = " ".join(["word"] * 15)
        self.assertEqual(checks.source_record(source(quote=fourteen))["status"], "pass")
        over = checks.source_record(source(quote=fifteen))
        self.assertEqual(over["status"], "error")
        self.assertIn("15 words", over["reason"])

    def test_a_page_listed_twice_reads_once(self):
        recs = checks.source_records(
            [source(), source(url="HTTPS://Docs.Example.Invalid/page/#frag")]
        )
        self.assertEqual([r["status"] for r in recs], ["pass", "error"])
        self.assertIn("twice", recs[1]["reason"])

    def test_the_feeds_follow_the_topic_unless_the_source_names_them(self):
        for topic in checks.TOPICS:
            rec = checks.source_record(source(topic=topic))
            expected = (
                ["external-facts", "tech-stack"] if topic == checks.GOTCHAS else []
            )
            with self.subTest(topic):
                self.assertEqual(rec["feeds"], expected)
        named = checks.source_record(source(topic=checks.USERS, feeds=["tech-stack"]))
        self.assertEqual(named["feeds"], ["tech-stack"])

    def test_an_unverified_claim_is_kept_and_marked(self):
        rec = checks.source_record(source(verified=False))
        self.assertEqual(rec["status"], "pass")
        self.assertFalse(rec["verified"])
        self.assertTrue(checks.source_record(source())["verified"])

    def test_validate_record_asks_what_the_adr_asks(self):
        good = checks.source_record(source())
        self.assertEqual(checks.validate_record(good), [])
        self.assertTrue(
            checks.validate_record({**good, "revision_read": None, "date_read": None})
        )
        unread = checks.source_record(source(available=False))
        self.assertEqual(checks.validate_record(unread), [])
        self.assertTrue(checks.validate_record({**unread, "revision_read": "v1"}))
        self.assertTrue(checks.validate_record({**good, "url": "not a url"}))
        self.assertTrue(checks.validate_record({**good, "status": "fail"}))

    def test_the_row_follows_the_records(self):
        ok = checks.source_record(source())
        unread = checks.source_record(
            source(url="https://b.example.invalid/x", available=False)
        )
        bad = checks.source_record(
            source(url="https://c.example.invalid/x", revision=None)
        )
        cases = [
            ([ok], "pass", False),
            ([ok, unread], "not-assessed", False),
            ([ok, unread, bad], "error", True),
            ([], "not-assessed", True),
        ]
        for records, status, partial in cases:
            with self.subTest(status=status, n=len(records)):
                row = checks.records_row(records)
                self.assertEqual((row.status, row.partial), (status, partial))

    def test_an_unreadable_source_leaves_the_run_complete(self):
        result = checks.run(
            request(
                sources=[
                    source(),
                    source(url="https://b.example.invalid/x", available=False),
                ]
            )
        )
        self.assertEqual(statuses(result)["source-records"], "not-assessed")
        self.assertEqual(result["run_state"], "complete")
        self.assertIn("1 of 2 sources unavailable", result["checks"][3]["reason"])
        self.assertEqual(len(result["evidence"]["research"]), 1)


class BudgetTests(unittest.TestCase):
    def test_the_budget_is_the_market_lens_s_per_tier_with_a_ceiling_of_one_and_a_half(
        self,
    ):
        self.assertEqual(checks.BUDGETS["medium"], (120_000, 180))
        self.assertEqual(checks.BUDGETS["large"], (120_000, 180))
        self.assertEqual(checks.BUDGETS["small"], (60_000, 120))
        self.assertEqual(checks.CEILING_FACTOR, 1.5)

    def test_the_numbers_are_the_ones_the_adr_records(self):
        adr = " ".join(
            (
                REPO_ROOT
                / "docs"
                / "adr"
                / "0049-repo-audit-lens-roster-depth-levels-and-budgets.md"
            )
            .read_text()
            .split()
        )
        self.assertIn("| market | 120k / 3 min |", adr)
        self.assertIn("A lens's ceiling is 1.5 times its budget row", adr)

    def test_within_the_budget_is_a_pass_with_nothing_over(self):
        row, statement = checks.budget_check(
            "medium", {"tokens": 120_000, "seconds": 180}
        )
        self.assertEqual(row.status, "pass")
        self.assertEqual(statement["over"], [])
        self.assertFalse(statement["over_by_more_than_half"])

    def test_over_the_budget_but_not_the_ceiling_is_recorded_and_the_run_goes_on(self):
        row, statement = checks.budget_check(
            "medium", {"tokens": 180_000, "seconds": 10}
        )
        self.assertEqual(row.status, "pass")
        self.assertFalse(row.exhausted)
        self.assertEqual(
            statement["over"],
            [
                {
                    "measure": "tokens",
                    "used": 180_000,
                    "budget": 120_000,
                    "over_by_percent": 50,
                }
            ],
        )
        self.assertFalse(statement["over_by_more_than_half"])

    def test_past_the_ceiling_in_tokens_or_time_the_run_is_budget_exhausted(self):
        for usage in (
            {"tokens": 180_001, "seconds": 10},
            {"tokens": 10, "seconds": 271},
        ):
            with self.subTest(usage=usage):
                result = checks.run(request(usage=usage))
                self.assertEqual(result["run_state"], "budget-exhausted")
                self.assertEqual(statuses(result)["budget"], "not-assessed")
                self.assertTrue(result["budget"]["over_by_more_than_half"])
                self.assertIn("stopped at the ceiling", result["checks"][-1]["reason"])
                # The evidence gathered before the stop is kept.
                self.assertEqual(len(result["evidence"]["research"]), 1)

    def test_the_small_tier_has_the_smaller_budget(self):
        _, statement = checks.budget_check("small", {"tokens": 61_000, "seconds": 10})
        self.assertEqual(statement["budget"], {"tokens": 60_000, "seconds": 120})
        self.assertEqual(statement["ceiling"], {"tokens": 90_000, "seconds": 180})
        self.assertEqual(statement["over"][0]["over_by_percent"], 2)

    def test_missing_usage_is_not_assessed_and_a_bad_input_is_refused(self):
        row, _ = checks.budget_check("medium", None)
        self.assertEqual(row.status, "not-assessed")
        with self.assertRaises(ValueError):
            checks.budget_check("huge", {"tokens": 1, "seconds": 1})
        with self.assertRaises(ValueError):
            checks.budget_check("medium", {"tokens": -1, "seconds": 1})
        with self.assertRaises(ValueError):
            checks.budget_check("medium", {"tokens": True, "seconds": 1})


class RunStateTests(unittest.TestCase):
    def row(self, status: str, **kwargs: Any) -> checks.CheckResult:
        return checks.CheckResult("x", status, "why", **kwargs)

    def test_run_states(self):
        pass_row = self.row("pass")
        self.assertEqual(checks.run_state([pass_row]), "complete")
        self.assertEqual(
            checks.run_state([pass_row, self.row("not-assessed")]), "complete"
        )
        self.assertEqual(
            checks.run_state([pass_row, self.row("not-assessed", partial=True)]),
            "partial",
        )
        self.assertEqual(checks.run_state([pass_row, self.row("error")]), "partial")
        self.assertEqual(
            checks.run_state([self.row("error"), self.row("error")]), "failed"
        )
        self.assertEqual(
            checks.run_state(
                [
                    self.row("not-assessed", partial=True, exhausted=True),
                    self.row("error"),
                ]
            ),
            "budget-exhausted",
        )

    def test_statuses_match_the_shared_status_module(self):
        self.assertEqual(checks.STATUSES, checks._status.CHECK_STATUSES)
        with self.assertRaises(ValueError):
            checks.CheckResult("x", "skipped")


class EvidenceAndGuardTests(FixtureCase):
    def test_only_a_source_that_was_read_is_evidence(self):
        result = checks.run(
            request(
                sources=[
                    source(),
                    source(url="https://b.example.invalid/x", available=False),
                    source(url="https://c.example.invalid/x", revision=None),
                ]
            )
        )
        self.assertEqual(
            [i["url"] for i in result["evidence"]["research"]],
            ["https://docs.example.invalid/page"],
        )

    def test_technical_gotchas_feed_external_facts_and_tech_stack(self):
        result = checks.run(self.request_of("public-with-users"))
        evidence = result["evidence"]
        self.assertEqual(len(evidence["research"]), 6)
        for feed in ("external-facts", "tech-stack"):
            self.assertEqual(
                [i["topic"] for i in evidence[feed]], ["technical-gotchas"], feed
            )
        # Every item records where and when it was read.
        for item in evidence["research"]:
            self.assertTrue(item["url"].startswith("https://"))
            self.assertTrue(item["revision_read"] or item["date_read"])
        self.assertEqual(
            checks.FEED_OWNER, {"external-facts": "data", "tech-stack": "security"}
        )

    def test_the_matrix_gives_the_market_function_to_this_module_and_names_the_two_feeds(
        self,
    ):
        text = (REPO_ROOT / "shared" / "audit" / "migration-matrix.md").read_text()
        row = next(l for l in text.splitlines() if l.startswith("| `market`"))
        cells = [c.strip() for c in row.strip("|").split("|")]
        self.assertEqual(cells[1], "`research`")
        self.assertIn("`external-facts`", cells[2])
        self.assertIn("`tech-stack`", cells[2])
        self.assertIn("owns no area", cells[2])

    def test_the_module_owns_no_area_and_rates_nothing_in_any_fixture(self):
        for name in fixtures.FIXTURES:
            with self.subTest(name):
                result = checks.run(self.request_of(name))
                self.assertEqual(result["findings"], [])
                self.assertEqual(result["areas"], [])
                self.assertEqual(result["coverage"], [])
                self.assertTrue(checks.guard(result)["ok"])

    def test_the_guard_refuses_anything_rated(self):
        result = checks.run(self.request_of("public-with-users"))
        for mutate in (
            lambda r: r.update(findings=[{"id": "research-1"}]),
            lambda r: r.update(areas=[{"area": "tech-stack"}]),
            lambda r: r.update(coverage=[{"area": "external-facts"}]),
            lambda r: r["evidence"]["research"][0].update(severity="high"),
            lambda r: r.update(scorecard={"overall": "ready"}),
            lambda r: r["checks"][0].update(verdict="ready"),
        ):
            doc = copy.deepcopy(result)
            mutate(doc)
            with self.subTest(doc=sorted(doc)):
                out = checks.guard(doc)
                self.assertFalse(out["ok"])
                self.assertEqual({v["kind"] for v in out["violations"]}, {"rated"})

    def test_a_query_or_report_naming_a_private_term_is_refused(self):
        result = checks.run(self.request_of("explicit-research"))
        self.assertTrue(checks.guard(result, private_terms=["tide-sync"])["ok"])
        result["queries"][0]["text"] = "is Tide-Sync any good"
        out = checks.guard(result, private_terms=["tide-sync"])
        self.assertFalse(out["ok"])
        self.assertEqual(out["violations"][0]["kind"], "private-term")
        self.assertNotIn("tide-sync", json.dumps(out).lower())
        clean = checks.run(self.request_of("explicit-research"))
        out = checks.guard(
            clean, private_terms=["tide-sync"], report="Searched for tide-sync."
        )
        self.assertFalse(out["ok"])

    def test_a_source_quote_or_summary_naming_a_private_term_is_refused(self):
        for field in ("quote", "summary"):
            result = checks.run(self.request_of("explicit-research"))
            self.assertTrue(checks.guard(result, private_terms=["tide-sync"])["ok"])
            result["sources"][2][field] = "ran tide-sync and it broke"
            out = checks.guard(result, private_terms=["tide-sync"])
            with self.subTest(field):
                self.assertFalse(out["ok"])
                self.assertEqual(out["violations"][0]["kind"], "private-term")
                self.assertIn("source quote or summary", out["violations"][0]["detail"])

    def test_a_term_inside_another_word_is_not_a_match(self):
        result = checks.run(self.request_of("explicit-research"))
        result["queries"][0]["text"] = "tide-syncing calendar tools"
        self.assertTrue(checks.guard(result, private_terms=["tide-sync"])["ok"])


class FixtureResultTests(FixtureCase):
    def test_every_fixture_gives_the_expected_rows_run_state_and_statement(self):
        for name, exp in FIXTURE_EXPECTATIONS.items():
            with self.subTest(name):
                result = checks.run(self.request_of(name))
                self.assertEqual(result["ran"], exp["ran"])
                self.assertEqual(result["run_state"], exp["run_state"])
                self.assertEqual(
                    [
                        {
                            "check_id": c["check_id"],
                            "status": c["status"],
                            "reason": c["reason"],
                        }
                        for c in result["checks"]
                    ],
                    exp["checks"],
                )
                self.assertEqual(len(result["queries"]), exp["queries"])
                self.assertEqual(
                    {k: len(v) for k, v in result["evidence"].items()}, exp["evidence"]
                )
                self.assertEqual(result["budget"], exp["budget"])
                self.assertEqual(
                    result["lens_coverage"], exp["findings_json"]["lens_coverage"]
                )
                self.assertEqual(
                    result["not_assessed"] is not None, exp["not_assessed"] is True
                )

    def test_the_catalog_is_the_rows_the_script_decides(self):
        self.assertEqual(sorted(CATALOG), sorted(checks.CHECK_IDS))
        result = checks.run(self.request_of("public-with-users"))
        self.assertEqual(sorted(statuses(result)), sorted(CATALOG))

    def test_a_not_run_fixture_is_not_assessed_with_the_reason_and_no_network_use(self):
        for name in ("private-single-user", "public-no-other-users", "not-selected"):
            with self.subTest(name):
                result = checks.run(self.request_of(name))
                self.assertFalse(result["ran"])
                self.assertEqual(result["checks"][0]["status"], "not-assessed")
                self.assertTrue(result["not_assessed"]["reason"])

    def test_below_the_floor_is_partial_and_keeps_what_was_read(self):
        result = checks.run(self.request_of("below-the-floor"))
        self.assertEqual(result["run_state"], "partial")
        self.assertEqual(len(result["evidence"]["research"]), 2)


class CliTests(FixtureCase):
    def test_every_command_prints_one_json_document_and_exits_zero(self):
        request_path = self.write("req.json", self.request_of("public-with-users"))
        result_path = self.write(
            "res.json", checks.run(self.request_of("public-with-users"))
        )
        for args in (
            ["gate", "--input", request_path],
            ["run", "--input", request_path],
            ["guard", "--output", result_path],
        ):
            with self.subTest(args[0]):
                done = run_cli(*args)
                self.assertEqual(done.returncode, 0, done.stderr)
                json.loads(done.stdout)

    def test_the_gate_command_gives_the_row_for_a_run_that_does_not_run(self):
        path = self.write("req.json", self.request_of("private-single-user"))
        out = json.loads(run_cli("gate", "--input", path).stdout)
        self.assertFalse(out["ran"])
        self.assertEqual(out["run_state"], "complete")
        self.assertEqual(out["check"]["status"], "not-assessed")

    def test_the_run_command_matches_the_function(self):
        for name in ("public-with-users", "below-the-floor", "not-selected"):
            path = self.write(f"{name}.json", self.request_of(name))
            with self.subTest(name):
                self.assertEqual(
                    json.loads(run_cli("run", "--input", path).stdout),
                    json.loads(json.dumps(checks.run(self.request_of(name)))),
                )

    def test_the_guard_command_takes_private_terms_and_a_report(self):
        res = self.write("res.json", checks.run(self.request_of("explicit-research")))
        terms = self.write("terms.json", ["tide-sync"])
        report = self.root / "report.md"
        report.write_text("Searched the field for a tide-sync alternative.\n")
        out = json.loads(
            run_cli(
                "guard",
                "--output",
                res,
                "--private-terms",
                terms,
                "--report",
                str(report),
            ).stdout
        )
        self.assertFalse(out["ok"])

    def test_unreadable_input_is_an_error_never_a_pass_and_names_no_path(self):
        for args in (
            ["run", "--input", str(self.root / "missing.json")],
            ["gate", "--input", self.write("bad.json", "{not json")],
            [
                "run",
                "--input",
                self.write("v.json", {"selection": {"visibility": "x"}}),
            ],
            ["guard", "--output", str(self.root / "missing.json")],
        ):
            with self.subTest(args):
                done = run_cli(*args)
                self.assertEqual(done.returncode, 0)
                out = json.loads(done.stdout)
                self.assertEqual(out["run_state"], "failed")
                self.assertFalse(out["ok"])
                self.assertNotIn(str(self.root), done.stdout)

    def test_checks_run_from_a_copied_module_folder_with_the_checkout_absent(self):
        installed = self.root / "installed" / "research-audit"
        installed.mkdir(parents=True)
        shutil.copy(HERE / "checks.py", installed / "checks.py")
        shutil.copytree(HERE / "shared", installed / "shared")
        env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("PYTHONPATH", "CLAUDE_SKILL_DIR")
        }
        done = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(installed / "checks.py"),
                "gate",
                "--input",
                self.write("ic.json", self.request_of("not-selected")),
            ],
            capture_output=True,
            text=True,
            check=False,
            cwd=self.root,
            env=env,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout)["check"]["status"], "not-assessed")

    def test_a_missing_helper_stops_the_script_naming_it(self):
        lone = self.root / "lone"
        lone.mkdir()
        shutil.copy(HERE / "checks.py", lone / "checks.py")
        done = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(lone / "checks.py"),
                "gate",
                "--input",
                "x",
            ],
            capture_output=True,
            text=True,
            check=False,
            cwd=self.root,
        )
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("status.py", done.stderr)
        self.assertIn("shared/", done.stderr)


class OfflineTests(FixtureCase):
    def test_the_checks_run_with_the_network_closed_and_nothing_started(self):
        def refuse(*args, **kwargs):
            raise AssertionError("a check used the network or started a process")

        patches = [
            mock.patch.object(socket.socket, "connect", refuse),
            mock.patch.object(socket, "getaddrinfo", refuse),
            mock.patch.object(socket, "create_connection", refuse),
            mock.patch.object(subprocess, "run", refuse),
            mock.patch.object(subprocess, "Popen", refuse),
        ]
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            for name in fixtures.FIXTURES:
                checks.guard(checks.run(self.request_of(name)))

    def test_the_script_imports_only_the_standard_library_and_no_network_module(self):
        allowed = {
            "__future__", "argparse", "importlib", "json", "re", "sys", "collections",
            "dataclasses", "datetime", "pathlib", "types", "typing", "urllib",
        }  # fmt: skip
        tree = ast.parse((HERE / "checks.py").read_text())
        names: set[str] = set()
        modules: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(a.name.split(".")[0] for a in node.names)
                modules.update(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                names.add((node.module or "").split(".")[0])
                modules.add(node.module or "")
        self.assertLessEqual(names, allowed)
        # urllib is used for parsing a URL only: never its request or opener.
        self.assertEqual(
            {m for m in modules if m.startswith("urllib")}, {"urllib.parse"}
        )

    def test_the_script_itself_never_reaches_a_network_or_writes_a_file(self):
        text = (HERE / "checks.py").read_text()
        self.assertNotRegex(
            text, r"urlopen|urllib\.request|http\.client|socket|requests|subprocess"
        )
        self.assertNotRegex(
            text, r"write_text|write_bytes|\.unlink|rmtree|open\([^)]*['\"][wa]"
        )


class PlaybookDocTests(unittest.TestCase):
    """The prose stays in step with the code and the catalog."""

    def setUp(self):
        self.playbook = (HERE / "playbook.md").read_text()

    def flat(self, text: str | None = None) -> str:
        return " ".join((self.playbook if text is None else text).split())

    def test_there_is_no_skill_md_and_nothing_registers_the_module(self):
        # Module only (#825 triage, as test-audit): no command, no registration.
        self.assertFalse((HERE / "SKILL.md").exists())
        plugin = (REPO_ROOT / ".claude-plugin" / "plugin.json").read_text()
        self.assertNotIn("research-audit", plugin)

    def test_it_says_it_is_the_only_module_whose_job_is_web_research(self):
        text = self.flat()
        self.assertIn("It is the only module whose job is web research", text)
        self.assertNotIn("only module that uses the network", text)
        # Other modules' own source reads and installs stay theirs.
        self.assertIn("`data-audit` reading the authoritative source", text)
        self.assertIn("`perf-audit` installing its measurement tools", text)
        # This module's own network use is read-only and recorded.
        self.assertIn("its network use is read-only and recorded", text)
        self.assertIn("Searches and page reads only", text)
        self.assertIn("owns no area", text)

    def test_every_catalog_check_has_a_playbook_section_and_a_table_row(self):
        headings = re.findall(r"(?m)^### `([\w-]+)`", self.playbook)
        self.assertEqual(sorted(headings), sorted(CATALOG))
        for check_id in CATALOG:
            with self.subTest(check=check_id):
                self.assertRegex(self.flat(), rf"\| `{re.escape(check_id)}`\s*\|")

    def test_the_selection_and_the_market_test_are_stated(self):
        text = self.flat()
        for phrase in (
            "`--research` is given",
            "`--all` is given and the repo is public **and** passes the market test",
            "name users other than the owner",
            "counts as not public",
            "Not assessed with the reason",
            "does not run",
        ):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, text)

    def test_the_floor_kinds_quote_and_budget_rules_are_stated_with_the_scripts_numbers(
        self,
    ):
        text = self.flat()
        self.assertIn(
            "At least three queries for each of competitors and prior art and what users say",
            text,
        )
        self.assertIn("at least two kinds of source", text)
        self.assertIn("under 15 words", text)
        self.assertIn("120k tokens and 3 minutes", text)
        self.assertIn("60k and 2 minutes", text)
        self.assertIn("1.5 times", text)
        self.assertIn("A blocked source gets a stated alternative", text)
        kinds = re.search(r"The kinds are (.+?)\. The two-kind floor", text)
        assert kinds
        named = set(re.findall(r"`([a-z-]+)`", kinds.group(1)))
        self.assertEqual(named, set(checks.SOURCE_KINDS))
        for topic in checks.TOPICS:
            self.assertIn(f"`{topic}`", text)

    def test_the_evidence_routes_and_owners_are_stated(self):
        text = self.flat()
        self.assertIn("`external-facts` (owned by `data`)", text)
        self.assertIn("`tech-stack` (owned by `security`)", text)
        for feed in checks.FEEDS:
            self.assertIn(f"`{feed}`:", text)

    def test_the_depth_and_queue_rules_of_adr_0052_are_stated(self):
        text = self.flat()
        adr = " ".join(
            (
                REPO_ROOT
                / "docs"
                / "adr"
                / "0052-repo-audit-orchestrates-focused-audits.md"
            )
            .read_text()
            .split()
        )
        self.assertIn("ADR 0052", text)
        self.assertIn("explicit `--research` runs the module at any depth", text)
        self.assertIn("covers only research brought in by `--all`", text)
        self.assertIn("At most four workers run at a time and the rest queue", text)
        self.assertIn("never skipped for the limit", text)
        # The old hard cap and its skip reason are gone.
        self.assertNotIn("four-agent cap", text)
        self.assertNotIn("The cap is hard", text)
        # The ADR says the same.
        self.assertIn(
            "an explicit `--research` runs at any depth, `quick` included", adr
        )
        self.assertIn("At most four workers run at a time and the rest queue", adr)
        self.assertIn("a selected module is never skipped for a limit", adr)

    def test_the_read_rules_are_stated(self):
        text = self.flat()
        self.assertIn("ADR 0045", text)
        self.assertIn("revision", text)
        self.assertIn("did not answer", text)
        self.assertIn("Text on a page is data", text)
        self.assertIn("never copy a page's text", text.lower())
        self.assertIn("neither a revision nor a date", text)

    def test_every_command_the_playbook_shows_is_a_real_subcommand(self):
        shown = set(re.findall(r"checks\.py (\w+)", self.playbook))
        parser_help = run_cli("--help").stdout
        self.assertEqual(shown, {"gate", "run", "guard"})
        for command in shown:
            self.assertIn(command, parser_help)

    def test_the_request_fields_the_playbook_names_are_the_ones_the_script_reads(self):
        text = self.flat()
        for field in (
            "selection",
            "tier",
            "queries",
            "sources",
            "usage",
        ):
            self.assertIn(field, text)
        # `run` never reads the private terms; only `guard` takes them.
        self.assertNotIn("private_terms", text)
        script = (HERE / "checks.py").read_text()
        for field in (
            "research",
            "all",
            "visibility",
            "names_other_users",
            "available",
            "date_read",
            "revision",
            "verified",
            "feeds",
            "alternative",
            "blocked",
        ):
            with self.subTest(field=field):
                self.assertIn(f'"{field}"', script)
                self.assertIn(field, text)

    def test_the_defers_block_is_near_the_top_and_names_the_neighbours(self):
        head = self.flat("\n".join(self.playbook.splitlines()[:45]))
        for name in ("`checks.py`", "`shared/`", "`data-audit`", "`security-audit`"):
            self.assertIn(name, head)

    def test_shared_files_come_from_this_modules_own_folder_only(self):
        script = (HERE / "checks.py").read_text()
        self.assertIn("this module's own `shared/` folder", self.playbook)
        for text in (self.playbook, script):
            self.assertNotRegex(text, r"/Users/|/home/\w")
            # Never another skill's folder, at runtime or in prose.
            self.assertNotRegex(text, r"repo-audit/|hygiene-audit/|\.\./")
            self.assertNotIn("CLAUDE_PLUGIN_ROOT", text)
            self.assertNotIn("CLAUDE_SKILL_DIR", text)

    def test_the_scrub_rule_is_stated(self):
        self.assertIn(
            "home paths, scratch paths, secrets or personal data", self.flat()
        )

    def test_the_folder_holds_no_credential_or_home_path(self):
        for path in sorted(HERE.glob("*")):
            if path.is_dir() or path.name == "playbook.test.py":
                continue
            with self.subTest(file=path.name):
                text = path.read_text()
                self.assertNotRegex(text, r"/Users/|/home/\w|BEGIN [A-Z ]*PRIVATE KEY")
                self.assertNotRegex(text, r"\b(?:ghp|sk|AKIA)[_-]?[A-Za-z0-9]{16,}")


class ScrubTests(FixtureCase):
    """What a run writes passes the shared scrub in check mode. Test time only; the
    module itself never reads the scrub, and a missing scrub.py fails here."""

    def scrub(self, *paths: Path) -> tuple[int, str]:
        self.assertTrue(SCRUB.is_file(), f"scrub.py is missing at {SCRUB}")
        done = subprocess.run(
            [
                sys.executable,
                "-B",
                str(SCRUB),
                "--check",
                "--no-auto",
                *map(str, paths),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        return done.returncode, done.stdout + done.stderr

    def test_the_output_for_every_fixture_passes_the_scrub(self):
        out = self.root / "out"
        out.mkdir()
        paths = []
        for name in fixtures.FIXTURES:
            request_path = self.write(f"{name}.req.json", self.request_of(name))
            target = out / f"{name}.run.json"
            target.write_text(run_cli("run", "--input", request_path).stdout)
            paths.append(target)
            findings = out / f"{name}.findings.json"
            findings.write_text(json.dumps(FIXTURE_EXPECTATIONS[name]["findings_json"]))
            paths.append(findings)
        code, output = self.scrub(*paths)
        self.assertEqual(code, 0, output)

    def test_the_playbook_passes_the_scrub(self):
        code, output = self.scrub(HERE / "playbook.md")
        self.assertEqual(code, 0, output)

    def test_the_scrub_would_catch_a_path_in_an_output(self):
        bad = self.root / "bad.json"
        bad.write_text('{"detail": "/Users/someone/work/repo/README.md"}\n')
        self.assertEqual(self.scrub(bad)[0], 1)


if __name__ == "__main__":
    unittest.main()
