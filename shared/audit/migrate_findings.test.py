"""Self-tests for migrate_findings.py and findings.v2.schema.json.

Standard library only. The v1 sample (repo-audit's evals folder) and the v1
schema (repo-audit's page-findings.schema.json) are read only, so the round
trip is checked against the frozen v1 shape.

Run: python3 -B shared/audit/migrate_findings.test.py
"""

from __future__ import annotations

import contextlib
import copy
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO_AUDIT = HERE.parents[1] / "skills" / "engineering" / "repo-audit"
EVALS = REPO_AUDIT / "evals"
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(EVALS))
import findings_check as v1_check
import migrate_findings as mf

V1_SCHEMA = json.loads((REPO_AUDIT / "page-findings.schema.json").read_text())
SAMPLE = json.loads((EVALS / "sample-findings.json").read_text())
COMMIT = SAMPLE["profile"][0]["value"]


def v1_with(**changes) -> dict:
    doc = copy.deepcopy(SAMPLE)
    doc.update(changes)
    return doc


def finding(**changes) -> dict:
    f = copy.deepcopy(SAMPLE["findings"][0])
    f.update(changes)
    return f


class MigrateSampleTests(unittest.TestCase):
    def test_sample_is_valid_v1(self):
        self.assertEqual(v1_check.validate(SAMPLE, V1_SCHEMA), [])

    def test_migrated_sample_validates_as_v2(self):
        v2 = mf.migrate(SAMPLE)
        self.assertEqual(v2["schema_version"], 2)
        self.assertEqual(mf.validate(v2), [])

    def test_round_trip_recovers_the_v1_sample(self):
        back = mf.downgrade(mf.migrate(SAMPLE))
        self.assertEqual(back, SAMPLE)
        self.assertEqual(v1_check.validate(back, V1_SCHEMA), [])

    def test_round_trip_survives_json_serialisation(self):
        v2 = json.loads(json.dumps(mf.migrate(SAMPLE)))
        self.assertEqual(mf.validate(v2), [])
        self.assertEqual(mf.downgrade(v2), SAMPLE)

    def test_input_is_not_mutated(self):
        before = copy.deepcopy(SAMPLE)
        mf.migrate(SAMPLE)
        self.assertEqual(SAMPLE, before)

    def test_v1_keys_stay_the_diff_identity(self):
        v2 = mf.migrate(SAMPLE)
        self.assertEqual(
            [f["key"] for f in v2["findings"]], [f["key"] for f in SAMPLE["findings"]]
        )
        for f, old in zip(v2["findings"], SAMPLE["findings"]):
            _area, check, _path = f["key"].split(":", 2)
            # domain is v1's `area`, not the key's prefix: a reused key may keep an old area id.
            self.assertEqual((f["domain"], f["check_id"]), (old["area"], check))


class PlannedMethodsTests(unittest.TestCase):
    """`planned_methods` on a coverage row is additive: v1 documents never have it."""

    def _with_planned(self) -> dict:
        v2 = mf.migrate(SAMPLE)
        v2["coverage"][0]["planned_methods"] = ["lint", "tests", "build"]
        v2["coverage"][0]["skipped_methods"] = [
            {"method": "build", "reason": "Needs X"}
        ]
        return v2

    def test_a_v2_document_with_planned_methods_validates(self):
        self.assertEqual(mf.validate(self._with_planned()), [])

    def test_planned_methods_must_be_a_list_of_strings(self):
        for bad in ("lint", [1], [["lint"]]):
            with self.subTest(bad=bad):
                v2 = self._with_planned()
                v2["coverage"][0]["planned_methods"] = bad
                self.assertNotEqual(mf.validate(v2), [])

    def test_primary_methods_must_be_a_list_of_strings(self):
        v2 = self._with_planned()
        v2["coverage"][0]["primary_methods"] = ["build"]
        self.assertEqual(mf.validate(v2), [])
        for bad in ("build", [1], [["build"]]):
            with self.subTest(bad=bad):
                v2["coverage"][0]["primary_methods"] = bad
                self.assertNotEqual(mf.validate(v2), [])

    def test_the_field_survives_downgrade_then_migrate(self):
        v2 = self._with_planned()
        v2["coverage"][0]["primary_methods"] = ["build"]
        back = mf.downgrade(v2)
        self.assertEqual(
            back["coverage"][0]["planned_methods"], ["lint", "tests", "build"]
        )
        self.assertEqual(back["coverage"][0]["primary_methods"], ["build"])
        again = mf.migrate(back)
        self.assertEqual(mf.validate(again), [])
        self.assertEqual(again["coverage"], v2["coverage"])

    def test_a_migrated_v1_document_has_no_field_and_passes_the_lenient_gate(self):
        import status

        v2 = mf.migrate(SAMPLE)
        for row in v2["coverage"]:
            self.assertNotIn("planned_methods", row)
            self.assertNotIn("primary_methods", row)
        self.assertEqual(status.verdict_problems(v2), [])


class PlaceholderTests(unittest.TestCase):
    def test_subject_commit_comes_from_the_profile(self):
        for f in mf.migrate(SAMPLE)["findings"]:
            self.assertEqual(f["subject_commit"], COMMIT)

    def test_missing_subject_commit_is_unknown_and_stated(self):
        doc = v1_with(profile=[r for r in SAMPLE["profile"] if r["fact"] != "commit"])
        v2 = mf.migrate(doc)
        self.assertEqual(mf.validate(v2), [])
        for f in v2["findings"]:
            self.assertEqual(f["subject_commit"], "unknown")
            self.assertIn(
                "subject commit not found in the v1 profile", f["limitations"]
            )

    def test_fields_v1_lacks_are_unknown_and_each_is_in_limitations(self):
        f = mf.migrate(SAMPLE)["findings"][0]
        self.assertEqual(
            (f["kind"], f["confidence"], f["verification"], f["proof"]["type"]),
            ("unknown",) * 4,
        )
        text = " ".join(f["limitations"])
        for field in (
            "kind",
            "confidence",
            "proof",
            "verification",
            "run id",
            "skill commit",
        ):
            self.assertIn(field, text)

    def test_caller_supplied_run_id_and_skill_commit_are_kept(self):
        v2 = mf.migrate(SAMPLE, run_id="run-7", skill_commit="a" * 40)
        self.assertEqual(mf.validate(v2), [])
        f = v2["findings"][0]
        self.assertEqual((f["run_id"], f["skill_commit"]), ("run-7", "a" * 40))
        text = " ".join(f["limitations"])
        self.assertNotIn("run id", text)
        self.assertNotIn("skill commit", text)

    def test_rule_source_keeps_its_source_and_notes_the_missing_revision(self):
        v2 = mf.migrate(v1_with(findings=[finding(rule_source="CLAUDE.md:12")]))
        f = v2["findings"][0]
        self.assertEqual(f["rule_source"], {"source": "CLAUDE.md:12", "revision": None})
        self.assertIn("rule revision not recorded in v1", f["limitations"])
        self.assertEqual(mf.downgrade(v2)["findings"][0]["rule_source"], "CLAUDE.md:12")

    def test_lifecycle_comes_from_the_v1_diff_else_unknown(self):
        keys = [f["key"] for f in SAMPLE["findings"]]
        diff = {
            "previous_url": "https://example.invalid/prev",
            "new": keys[:1],
            "fixed": [],
            "still_open": keys[1:2],
            "not_rechecked": [],
            "not_reraised": [],
        }
        got = [f["lifecycle"] for f in mf.migrate(v1_with(diff=diff))["findings"]]
        self.assertEqual(got, ["new", "still_open", "unknown", "unknown"])
        self.assertEqual(
            {f["lifecycle"] for f in mf.migrate(SAMPLE)["findings"]}, {"unknown"}
        )


class EvidenceTests(unittest.TestCase):
    def test_string_evidence_is_one_entry_and_round_trips(self):
        f = finding(evidence="a.py:3 holds a token")
        v2 = mf.migrate(v1_with(findings=[f]))
        self.assertEqual(
            v2["findings"][0]["evidence"],
            [{"type": "text", "ref": "a.py:3 holds a token"}],
        )
        self.assertEqual(mf.downgrade(v2)["findings"], [f])

    def test_list_evidence_round_trips(self):
        f = finding(evidence=["a.py:3", "b.py:9"])
        v2 = mf.migrate(v1_with(findings=[f]))
        self.assertEqual(
            [e["ref"] for e in v2["findings"][0]["evidence"]], ["a.py:3", "b.py:9"]
        )
        self.assertEqual(mf.downgrade(v2)["findings"], [f])


class RejectTests(unittest.TestCase):
    def test_invalid_v2_documents_are_reported(self):
        def drop(key):
            return lambda f: f.pop(key)

        def setv(key, value):
            return lambda f: f.__setitem__(key, value)

        cases = {
            "missing run_id": drop("run_id"),
            "bad kind": setv("kind", "style"),
            "bad lifecycle": setv("lifecycle", "closed"),
            "bad confidence": setv("confidence", 0.9),
            "commit not hex": setv("subject_commit", "HEAD"),
            "evidence not a list": setv("evidence", "a.py:3"),
            "evidence type unknown": setv("evidence", [{"type": "hunch", "ref": "x"}]),
            "extra field": setv("title", "old name"),
            "malformed key": setv("key", "no-colons"),
        }
        for name, mutate in cases.items():
            with self.subTest(name):
                v2 = mf.migrate(SAMPLE)
                mutate(v2["findings"][0])
                self.assertNotEqual(mf.validate(v2), [])

    def test_wrong_schema_version_is_reported(self):
        for version in (1, 3, "2", True):
            with self.subTest(version=version):
                v2 = mf.migrate(SAMPLE)
                v2["schema_version"] = version
                self.assertNotEqual(mf.validate(v2), [])

    def test_a_v1_document_is_not_a_valid_v2_document(self):
        self.assertNotEqual(mf.validate(SAMPLE), [])

    def test_migrating_a_v2_document_is_refused(self):
        with self.assertRaises(ValueError):
            mf.migrate(mf.migrate(SAMPLE))

    def test_malformed_key_is_refused(self):
        with self.assertRaises(ValueError):
            mf.migrate(v1_with(findings=[finding(key="no-colons")]))


class CliTests(unittest.TestCase):
    def run_main(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = mf.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def test_writes_a_valid_v2_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            dst = Path(tmp) / "findings.json"
            code, _, _ = self.run_main(
                str(EVALS / "sample-findings.json"), "-o", str(dst), "--run-id", "r1"
            )
            self.assertEqual(code, 0)
            v2 = json.loads(dst.read_text())
            self.assertEqual(mf.validate(v2), [])
            self.assertEqual(v2["findings"][0]["run_id"], "r1")
            self.assertEqual(mf.downgrade(v2), SAMPLE)

    def test_unreadable_or_non_v1_input_exits_nonzero(self):
        with tempfile.TemporaryDirectory() as tmp:
            v2_path = Path(tmp) / "v2.json"
            v2_path.write_text(json.dumps(mf.migrate(SAMPLE)))
            for path in (str(v2_path), str(Path(tmp) / "missing.json")):
                with self.subTest(path=Path(path).name):
                    code, out, err = self.run_main(path)
                    self.assertEqual(code, 1)
                    self.assertEqual(out, "")
                    self.assertIn("cannot migrate", err)


if __name__ == "__main__":
    unittest.main()
