"""Self-tests for contract.py.

Standard library only.

Run: python3 -B shared/audit/contract.test.py
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import sys
import tempfile
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path
from typing import Any, ClassVar, cast

HERE = Path(__file__).resolve().parent


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, HERE / filename)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    cast(SourceFileLoader, spec.loader).exec_module(module)
    return module


# By path, as every audit module loads it.
ct = _load("audit_contract_under_test", "contract.py")

SHA1 = "0123456789abcdef0123456789abcdef01234567"
SHA256 = SHA1 + "0123456789abcdef01234567"


class ClosedTests(unittest.TestCase):
    KEYS = frozenset({"a", "b"})

    def test_an_object_with_exactly_the_keys_is_returned(self):
        raw = {"a": 1, "b": None}
        self.assertIs(ct.closed(raw, "doc", self.KEYS), raw)

    def test_a_refusal_names_both_the_missing_and_the_unknown_keys(self):
        with self.assertRaises(ct.BadInput) as caught:
            ct.closed({"a": 1, "c": 2, "d": 3}, "the doc", self.KEYS)
        message = str(caught.exception)
        self.assertIn("the doc", message)
        self.assertIn("missing ['b']", message)
        self.assertIn("unknown ['c', 'd']", message)

    def test_a_key_left_out_is_refused_even_when_it_could_default(self):
        with self.assertRaises(ct.BadInput):
            ct.closed({"a": 1}, "doc", self.KEYS)

    def test_a_non_object_is_refused(self):
        for raw in (None, [], [{"a": 1, "b": 2}], "ab", 3, True):
            with self.subTest(raw=raw), self.assertRaises(ct.BadInput):
                ct.closed(raw, "doc", self.KEYS)

    def test_a_non_string_key_is_refused_not_crashed_on(self):
        with self.assertRaises(ct.BadInput):
            ct.closed({"a": 1, "b": 2, 3: 4, None: 5}, "doc", self.KEYS)

    def test_bad_input_is_a_value_error(self):
        self.assertTrue(issubclass(ct.BadInput, ValueError))


class OptionalTests(unittest.TestCase):
    def test_null_is_none_and_anything_else_is_parsed(self):
        self.assertIsNone(ct.optional(ct.text, None, "x"))
        self.assertEqual(ct.optional(ct.text, "a", "x"), "a")

    def test_a_present_bad_value_is_still_refused(self):
        for raw in ("", 0, False, []):
            with self.subTest(raw=raw), self.assertRaises(ct.BadInput):
                ct.optional(ct.text, raw, "x")

    def test_the_name_is_passed_to_the_parser(self):
        with self.assertRaises(ct.BadInput) as caught:
            ct.optional(ct.flag, "yes", "the field")
        self.assertIn("the field", str(caught.exception))


class TextTests(unittest.TestCase):
    def test_a_plain_one_line_string_is_returned(self):
        for raw in ("a", "a b", "tests/t.py", "a\u00e9", "a.b-c_d"):
            with self.subTest(raw=raw):
                self.assertEqual(ct.text(raw, "x"), raw)

    def test_blank_padded_or_holding_a_control_character_is_refused(self):
        for raw in (
            "", " ", " a", "a ", "a\n", "a\x00b", "a\tb", "a\x7f",
            "a\u2028b", "a\u2029b", "a\rb", "a\x85b", "a\x0bb", "a\x0cb",
        ):  # fmt: skip
            with self.subTest(raw=raw), self.assertRaises(ct.BadInput):
                ct.text(raw, "x")

    def test_a_non_string_is_refused(self):
        for raw in (None, 1, True, ["a"], {"a": 1}, b"a"):
            with self.subTest(raw=raw), self.assertRaises(ct.BadInput):
                ct.text(raw, "x")


class FlagTests(unittest.TestCase):
    def test_only_a_boolean_is_a_flag(self):
        self.assertIs(ct.flag(True, "x"), True)
        self.assertIs(ct.flag(False, "x"), False)
        for raw in (None, 0, 1, "true", "false", [], "yes"):
            with self.subTest(raw=raw), self.assertRaises(ct.BadInput):
                ct.flag(raw, "x")


class IsoDateTests(unittest.TestCase):
    def test_a_real_iso_date_is_returned_as_a_date(self):
        self.assertEqual(ct.iso_date("2026-06-01", "x"), dt.date(2026, 6, 1))
        self.assertEqual(ct.iso_date("2024-02-29", "x"), dt.date(2024, 2, 29))

    def test_a_malformed_date_is_refused(self):
        for raw in (
            "2026-6-1",
            "26-06-01",
            "2026/06/01",
            "2026-06-01T00:00:00",
            "2026-06-01 ",
            "20260601",
            "",
            None,
            20260601,
            True,
        ):
            with self.subTest(raw=raw), self.assertRaises(ct.BadInput):
                ct.iso_date(raw, "x")

    def test_a_day_that_does_not_exist_is_refused_naming_it(self):
        for raw in ("2026-02-30", "2025-02-29", "2026-13-01", "2026-00-10"):
            with self.subTest(raw=raw), self.assertRaises(ct.BadInput) as caught:
                ct.iso_date(raw, "as_of")
            self.assertIn(raw, str(caught.exception))

    def test_digits_outside_ascii_are_not_a_date(self):
        arabic = "\u0662\u0660\u0662\u0666-\u0660\u0666-\u0660\u0661"
        with self.assertRaises(ct.BadInput):
            ct.iso_date(arabic, "x")


class CountTests(unittest.TestCase):
    def test_an_integer_at_or_above_the_minimum_is_returned(self):
        self.assertEqual(ct.count(1, "x", minimum=1), 1)
        self.assertEqual(ct.count(400, "x", minimum=1), 400)
        self.assertEqual(ct.count(0, "x", minimum=0), 0)

    def test_below_the_minimum_a_bool_or_a_non_integer_is_refused(self):
        for raw, minimum in (
            (0, 1),
            (-1, 0),
            (True, 0),
            (False, 0),
            (1.0, 1),
            ("1", 1),
            (None, 0),
            ([1], 1),
        ):
            with (
                self.subTest(raw=raw, minimum=minimum),
                self.assertRaises(ct.BadInput),
            ):
                ct.count(raw, "x", minimum=minimum)

    def test_the_minimum_is_named_in_the_refusal(self):
        with self.assertRaises(ct.BadInput) as caught:
            ct.count(0, "time_box_seconds", minimum=5)
        self.assertIn("time_box_seconds", str(caught.exception))
        self.assertIn("at least 5", str(caught.exception))

    def test_digits_outside_ascii_are_not_a_count(self):
        with self.assertRaises(ct.BadInput):
            ct.count("\u0663", "x", minimum=0)


class RefTests(unittest.TestCase):
    """`path:line` or `path:line:column`, a drive prefix allowed on the path."""

    OK: ClassVar[list[str]] = [
        "tests/t.py:12",
        "tests/t.py:12:5",
        "C:\\tests\\t.py:12",
        "C:/t/t.py:12:5",
        "./t.py:3",
        "a b.py:3",
        "t.py:1",
        "dir/t_x.py:9",
    ]
    BAD: ClassVar[list[Any]] = [
        "t.py",
        "t.py:0",
        "t.py:L12",
        " t.py:3",
        "t.py:3 ",
        "t.py :3",
        "t.py:12:0",
        "t.py:1:2:3",
        ":3",
        "a:b.py:3",
        "C:t.py:3",
        "t.py:\uff13",
        "t.py:3\n",
        "t.py:03",
        "",
        " ",
        "t.py:+3",
        "t\x00.py:3",
        "t.py:-1",
        None,
        12,
        ["t.py:1"],
    ]

    def test_a_path_and_a_line_with_an_optional_column_is_returned_as_given(self):
        for raw in self.OK:
            with self.subTest(raw=raw):
                self.assertEqual(ct.ref(raw, "x"), raw)

    def test_anything_else_is_refused(self):
        for raw in self.BAD:
            with self.subTest(raw=raw), self.assertRaises(ct.BadInput):
                ct.ref(raw, "x")


class SeedTests(unittest.TestCase):
    """The subject commit's SHA: 40 (SHA-1) or 64 (SHA-256) lowercase hex."""

    BAD: ClassVar[list[Any]] = [
        None,
        True,
        1,
        1.5,
        "",
        " ",
        "seed-1",
        "0123456",
        SHA1[:-1],
        SHA1 + "0",
        SHA1 + "0" * 23,
        SHA256[:-1],
        SHA256 + "0",
        SHA1.upper(),
        SHA1[:-1] + "g",
        SHA1 + "\n",
        " " + SHA1,
        [SHA1],
    ]

    def test_a_full_sha_of_either_length_is_returned(self):
        for good in (SHA1, SHA256, "a" * 40, "f" * 64):
            with self.subTest(length=len(good)):
                self.assertEqual(ct.seed(good), good)

    def test_nothing_between_or_beyond_is_accepted(self):
        for length in (0, 1, 39, 41, 63, 65, 128):
            with self.subTest(length=length), self.assertRaises(ct.BadInput):
                ct.seed("a" * length)

    def test_anything_else_is_refused(self):
        for raw in self.BAD:
            with self.subTest(raw=raw), self.assertRaises(ct.BadInput):
                ct.seed(raw)


class ListedAndOnceTests(unittest.TestCase):
    def test_only_a_list_is_listed(self):
        items: list[Any] = [1, "a"]
        self.assertIs(ct.listed(items, "x"), items)
        self.assertEqual(ct.listed([], "x"), [])
        for raw in (None, (), {}, {"a": 1}, "ab", 1):
            with self.subTest(raw=raw), self.assertRaises(ct.BadInput):
                ct.listed(raw, "x")

    def test_a_name_twice_is_refused_and_distinct_names_pass(self):
        ct.once([], "a recording")
        ct.once(iter(["a", "b", "c"]), "a recording")
        with self.assertRaises(ct.BadInput) as caught:
            ct.once(iter(["a", "b", "a"]), "a recording")
        self.assertIn("a recording is listed twice", str(caught.exception))

    def test_names_that_differ_only_by_case_are_distinct(self):
        ct.once(["a", "A"], "x")


class LoadInputTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)

    def write(self, text: str) -> Path:
        path = self.tmp / "doc.json"
        path.write_text(text, encoding="utf-8")
        return path

    def test_a_document_is_read_as_json(self):
        doc = {"a": [1, {"b": None}], "c": "\u00e9"}
        self.assertEqual(ct.load_input(self.write(json.dumps(doc))), doc)
        self.assertEqual(ct.load_input(str(self.write("[]"))), [])

    def test_a_key_given_twice_is_refused_at_any_level(self):
        for text in (
            '{"a": 1, "a": 2}',
            '{"a": {"b": 1, "b": 1}}',
            '{"a": [{"b": 1, "b": 2}]}',
            '[{"x": null, "x": null}]',
        ):
            with self.subTest(text), self.assertRaises(ct.BadInput) as caught:
                ct.load_input(self.write(text))
            self.assertIn("twice", str(caught.exception))

    def test_the_refusal_names_each_repeated_key(self):
        with self.assertRaises(ct.BadInput) as caught:
            ct.load_input(self.write('{"b": 1, "a": 1, "b": 2, "a": 3, "c": 4}'))
        self.assertIn("['a', 'b']", str(caught.exception))

    def test_the_same_key_in_two_objects_is_not_a_repeat(self):
        text = '{"x": {"k": 1}, "y": {"k": 2}}'
        self.assertEqual(
            ct.load_input(self.write(text)), {"x": {"k": 1}, "y": {"k": 2}}
        )

    def test_bad_json_and_a_missing_file_are_input_errors_never_a_document(self):
        with self.assertRaises(ValueError):
            ct.load_input(self.write("{"))
        with self.assertRaises(OSError):
            ct.load_input(self.tmp / "absent.json")

    def test_input_nested_too_deep_to_parse_is_a_caught_input_error(self):
        # Whether the parser runs out of stack or of text depends on the platform.
        with self.assertRaises(ct.INPUT_ERRORS):
            ct.load_input(self.write("[" * 100000))


class InputErrorTests(unittest.TestCase):
    def test_every_way_a_document_fails_to_read_is_caught(self):
        for err in (
            ct.BadInput("x"),
            json.JSONDecodeError("x", "", 0),
            OSError(2, "No such file"),
            ValueError(),
            KeyError("k"),
            TypeError(),
            AttributeError(),
            AssertionError(),
            RecursionError(),
        ):
            with self.subTest(type(err).__name__):
                self.assertIsInstance(err, ct.INPUT_ERRORS)

    def test_a_programming_error_outside_the_list_is_not_swallowed(self):
        for err in (NameError(), ZeroDivisionError(), KeyboardInterrupt()):
            with self.subTest(type(err).__name__):
                self.assertNotIsInstance(err, ct.INPUT_ERRORS)

    def test_the_message_names_the_type_and_the_detail(self):
        self.assertEqual(
            ct.error_message(ct.BadInput("a is bad")), "BadInput: a is bad"
        )

    def test_an_os_error_message_carries_no_path(self):
        with self.assertRaises(OSError) as caught:
            ct.load_input(Path(tempfile.gettempdir()) / "no-such-dir" / "x.json")
        message = ct.error_message(caught.exception)
        self.assertEqual(message, "FileNotFoundError: No such file or directory")
        self.assertNotIn("no-such-dir", message)

    def test_an_os_error_with_no_text_falls_back_to_str(self):
        self.assertEqual(ct.error_message(OSError()), "OSError: ")


if __name__ == "__main__":
    unittest.main()
