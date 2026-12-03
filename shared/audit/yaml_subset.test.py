"""Self-tests for yaml_subset.py.

Fixtures are small synthetic workflow snippets. Standard library only.

Run: python3 -B shared/audit/yaml_subset.test.py
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import yaml_subset as ys


def value_of(text: str):
    result = ys.parse(text)
    assert isinstance(result, ys.Parsed), getattr(result, "reason", result)
    return result.value


def reason_of(text: str) -> str:
    result = ys.parse(text)
    assert isinstance(result, ys.NotParsed), f"parsed: {result!r}"
    return result.reason


class ResultTypeTests(unittest.TestCase):
    def test_parsed_and_not_parsed_cannot_be_confused(self):
        good, bad = ys.parse("a: 1\n"), ys.parse("a: &x 1\n")
        self.assertTrue(good.ok)
        self.assertFalse(bad.ok)
        self.assertFalse(hasattr(bad, "value"))
        self.assertFalse(hasattr(good, "reason"))

    def test_an_empty_document_is_a_success_with_no_value(self):
        for text in ("", "\n\n", "# only a comment\n", "---\n"):
            with self.subTest(text=text):
                result = ys.parse(text)
                self.assertTrue(result.ok)
                self.assertIsNone(result.value)  # type: ignore[union-attr]


class BlockStructureTests(unittest.TestCase):
    def test_workflow_shaped_document(self):
        text = (
            "name: CI\n"
            "on:\n"
            "  push:\n"
            "    branches: [main]\n"
            "  pull_request:\n"
            "jobs:\n"
            "  test:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            "      - uses: actions/checkout@v4\n"
            "      - name: Test\n"
            "        run: pnpm test\n"
            "        env:\n"
            "          CI: true\n"
        )
        self.assertEqual(
            value_of(text),
            {
                "name": "CI",
                "on": {"push": {"branches": ["main"]}, "pull_request": None},
                "jobs": {
                    "test": {
                        "runs-on": "ubuntu-latest",
                        "steps": [
                            {"uses": "actions/checkout@v4"},
                            {
                                "name": "Test",
                                "run": "pnpm test",
                                "env": {"CI": "true"},
                            },
                        ],
                    }
                },
            },
        )

    def test_sequence_at_the_same_indent_as_its_key(self):
        self.assertEqual(value_of("a:\n- x\n- y\nb: z\n"), {"a": ["x", "y"], "b": "z"})

    def test_nested_and_bare_sequence_items(self):
        for text, expected in (
            ("- - a\n  - b\n- c\n", [["a", "b"], "c"]),
            ("-\n  k: v\n- \n", [{"k": "v"}, None]),
            ("- a: 1\n  b: 2\n- c: 3\n", [{"a": "1", "b": "2"}, {"c": "3"}]),
        ):
            with self.subTest(text=text):
                self.assertEqual(value_of(text), expected)

    def test_values_containing_colons_and_hashes_stay_whole(self):
        text = (
            "image: node:20\n"
            "url: https://example.com/a#frag\n"
            "expr: ${{ github.ref == 'refs/heads/main' }}\n"
            "tag: v1.2:rc\n"
        )
        self.assertEqual(
            value_of(text),
            {
                "image": "node:20",
                "url": "https://example.com/a#frag",
                "expr": "${{ github.ref == 'refs/heads/main' }}",
                "tag": "v1.2:rc",
            },
        )

    def test_multi_line_plain_scalar_folds(self):
        self.assertEqual(
            value_of("run: echo a\n  b\n\n  c\nnext: x\n"),
            {"run": "echo a b\nc", "next": "x"},
        )

    def test_crlf_and_bom_are_accepted(self):
        self.assertEqual(
            value_of("\ufeffa: 1\r\nb:\r\n  - x\r\n"), {"a": "1", "b": ["x"]}
        )


class ScalarTests(unittest.TestCase):
    def test_scalars_are_never_coerced(self):
        text = (
            "on: push\na: yes\nb: no\nc: 20\nd: 1.0\ne: null\nf: true\ng: ~\nh: 0o17\n"
        )
        result = value_of(text)
        self.assertEqual(
            result,
            {
                "on": "push",
                "a": "yes",
                "b": "no",
                "c": "20",
                "d": "1.0",
                "e": "null",
                "f": "true",
                "g": "~",
                "h": "0o17",
            },
        )
        self.assertTrue(all(isinstance(v, str) for v in result.values()))

    def test_empty_value_is_none_and_empty_string_is_a_string(self):
        self.assertEqual(
            value_of("a:\nb: ''\nc: \"\"\nd: # comment\n"),
            {"a": None, "b": "", "c": "", "d": None},
        )

    def test_quoted_scalars(self):
        for text, expected in (
            ("k: 'it''s'\n", "it's"),
            ('k: "say \\"hi\\"\\tnow"\n', 'say "hi"\tnow'),
            ('k: "\\u00e9\\x41\\\\"\n', "\u00e9A\\"),
            ("k: 'a: b # not a comment'\n", "a: b # not a comment"),
            ('k: "x" # trailing comment\n', "x"),
            ("k: 'one\n  two\n\n  three'\n", "one two\nthree"),
        ):
            with self.subTest(text=text):
                self.assertEqual(value_of(text), {"k": expected})

    def test_quoted_keys(self):
        self.assertEqual(
            value_of("\"on\": a\n'x y': b\n"),
            {"on": "a", "x y": "b"},
        )


class CommentTests(unittest.TestCase):
    def test_commented_out_lines_are_absent(self):
        text = (
            "steps:\n"
            "  - run: pnpm lint\n"
            "  # - run: pnpm test\n"
            "  - run: pnpm build\n"
            "    # env:\n"
            "    #   X: 1\n"
        )
        self.assertEqual(
            value_of(text), {"steps": [{"run": "pnpm lint"}, {"run": "pnpm build"}]}
        )

    def test_trailing_comments_need_leading_whitespace(self):
        self.assertEqual(
            value_of("a: b # gone\nc: d#kept\ne: [x, y] # gone\nf: # gone\n  - z\n"),
            {"a": "b", "c": "d#kept", "e": ["x", "y"], "f": ["z"]},
        )

    def test_comment_lines_inside_a_block_scalar_are_content(self):
        text = "run: |\n  echo a\n  # not a comment\n  echo b # also content\n# real\nk: v\n"
        self.assertEqual(
            value_of(text),
            {"run": "echo a\n# not a comment\necho b # also content\n", "k": "v"},
        )

    def test_leading_document_marker(self):
        for text in ("---\na: 1\n", "# c\n---\na: 1\n", "--- # c\na: 1\n"):
            with self.subTest(text=text):
                self.assertEqual(value_of(text), {"a": "1"})


class BlockScalarTests(unittest.TestCase):
    def test_literal_chomping(self):
        body = "  a\n  b\n\n\nk: v\n"
        for header, expected in (
            ("|", "a\nb\n"),
            ("|-", "a\nb"),
            ("|+", "a\nb\n\n\n"),
        ):
            with self.subTest(header=header):
                self.assertEqual(
                    value_of(f"run: {header}\n{body}"), {"run": expected, "k": "v"}
                )

    def test_folded_scalars(self):
        for text, expected in (
            ("k: >\n  a\n  b\n", "a b\n"),
            ("k: >-\n  a\n  b\n\n  c\n", "a b\nc"),
            ("k: >+\n  a\n\n", "a\n\n"),
            ("k: >\n  a\n    more\n  b\n", "a\n  more\nb\n"),
        ):
            with self.subTest(text=text):
                self.assertEqual(value_of(text), {"k": expected})

    def test_literal_keeps_relative_indentation_and_blank_lines(self):
        text = "run: |\n  if x; then\n    echo a\n\n  fi\n"
        self.assertEqual(value_of(text), {"run": "if x; then\n  echo a\n\nfi\n"})

    def test_explicit_indentation_indicator(self):
        self.assertEqual(
            value_of("k: |2\n    deeper\n  base\n"), {"k": "  deeper\nbase\n"}
        )

    def test_block_scalar_as_a_sequence_item_and_in_compact_map(self):
        text = "- |\n  one\n- run: |-\n    two\n  name: n\n"
        self.assertEqual(value_of(text), ["one\n", {"run": "two", "name": "n"}])

    def test_empty_block_scalar(self):
        self.assertEqual(value_of("a: |\nb: x\n"), {"a": "", "b": "x"})

    def test_block_scalar_ending_the_file_without_a_final_newline(self):
        for text, expected in (
            ("run: |\n  echo a", "echo a"),
            ("run: |-\n  echo a", "echo a"),
            ("run: |+\n  echo a", "echo a"),
            ("run: |2\n  echo a", "echo a"),
            ("run: >\n  echo\n  a", "echo a"),
            ("run: |\n  echo a\n", "echo a\n"),
            ("run: |+\n  echo a\n\n", "echo a\n\n"),
        ):
            with self.subTest(text=text):
                self.assertEqual(value_of(text), {"run": expected})

    def test_keep_chomping_of_only_blank_lines(self):
        for text, expected in (
            ("end: |+\n\nk: v\n", "\n"),
            ("end: |+\n\n\nk: v\n", "\n\n"),
            ("end: >+\n\nk: v\n", "\n"),
            ("end: |\n\nk: v\n", ""),
            ("end: |-\n\nk: v\n", ""),
            ("end: |+\n\n", "\n"),
        ):
            with self.subTest(text=text):
                self.assertEqual(value_of(text)["end"], expected)

    def test_spaces_past_the_content_indent_are_content(self):
        for text, expected in (
            ("r: |-\n    a\n      \n", "a\n  "),
            ("r: |-\n    a\n      \n    b\n", "a\n  \nb"),
            ("r: |-\n    a\n    \n    b\n", "a\n\nb"),
        ):
            with self.subTest(text=text):
                self.assertEqual(value_of(text), {"r": expected})

    def test_leading_blank_line_longer_than_the_content_indent_is_not_parsed(self):
        for label, text in (
            ("literal", "run: |\n    \n  echo a\n"),
            ("folded", "run: >\n    \n  echo a\n"),
            ("strip", "run: |-\n    \n  echo a\n"),
            ("keep", "run: |+\n    \n  echo a\n"),
            ("sequence item", "- |\n    \n  echo a\n"),
            ("compact map", "- run: |\n      \n    echo a\n"),
        ):
            with self.subTest(label):
                self.assertIn("leading blank line", reason_of(text))

    def test_explicit_indicator_allows_a_deep_leading_blank_line(self):
        self.assertEqual(value_of("run: |2\n    \n  echo a\n"), {"run": "  \necho a\n"})

    def test_block_scalar_header_comment(self):
        self.assertEqual(value_of("a: | # why\n  x\n"), {"a": "x\n"})


class FlowTests(unittest.TestCase):
    def test_flow_sequences_and_maps_of_scalars(self):
        for text, expected in (
            ("k: []\n", []),
            ("k: {}\n", {}),
            ("k: [a, b, c]\n", ["a", "b", "c"]),
            (
                "k: [ubuntu-latest, 'macos 14', \"win,dows\"]\n",
                ["ubuntu-latest", "macos 14", "win,dows"],
            ),
            ("k: {a: 1, b: two}\n", {"a": "1", "b": "two"}),
            ("k: {a: 'x, y', b: }\n", {"a": "x, y", "b": None}),
            ("k: [a, b,]\n", ["a", "b"]),
            ("k: [a:b, http://x.y/z]\n", ["a:b", "http://x.y/z"]),
            ("k: [[a, b], {c: d}]\n", [["a", "b"], {"c": "d"}]),
        ):
            with self.subTest(text=text):
                self.assertEqual(value_of(text), {"k": expected})

    def test_multi_line_flow_with_comments(self):
        text = "k: [\n  a, # first\n  'b'\n]\nnext: x\n"
        self.assertEqual(value_of(text), {"k": ["a", "b"], "next": "x"})

    def test_value_on_the_line_after_the_key(self):
        for text, expected in (
            ("needs:\n  [\n    a,\n    b,\n  ]\nnext: x\n", ["a", "b"]),
            ("needs:\n  {a: 1}\nnext: x\n", {"a": "1"}),
            ("needs:\n  plain text\nnext: x\n", "plain text"),
            ('needs:\n  "quoted: text"\nnext: x\n', "quoted: text"),
        ):
            with self.subTest(text=text):
                self.assertEqual(value_of(text), {"needs": expected, "next": "x"})
        self.assertEqual(value_of("-\n  [a]\n- b\n"), [["a"], "b"])

    def test_flow_in_a_sequence_item(self):
        self.assertEqual(value_of("- [a, b]\n- {c: d}\n"), [["a", "b"], {"c": "d"}])


class NotParsedTests(unittest.TestCase):
    def test_constructs_outside_the_subset_are_reported_with_a_reason(self):
        cases = (
            ("anchor", "base: &b\n  a: 1\n", "anchor"),
            ("alias", "x: *b\n", "alias"),
            ("merge alias", "x:\n  <<: *b\n", "alias"),
            ("tag", "x: !!str 1\n", "tag"),
            ("anchor in sequence", "- &a x\n", "anchor"),
            ("anchor in flow", "x: [&a b]\n", "anchor"),
            ("second document", "a: 1\n---\nb: 2\n", "multiple documents"),
            ("document end", "a: 1\n...\n", "document end"),
            ("content after marker", "--- a\n", "content after"),
            ("directive", "%YAML 1.2\n---\na: 1\n", "directive"),
            ("complex key", "? a\n: b\n", "complex key"),
            ("tab indentation", "a:\n\tb: 1\n", "tab"),
            ("duplicate key", "a: 1\na: 2\n", "duplicate key"),
            ("colon-space in plain", "a: b: c\n", "plain scalar"),
            ("trailing colon in plain", "run: echo x:\n", "plain scalar"),
            ("scalar document", "just text\n", "key"),
            ("flow root", "[a, b]\n", "key"),
            ("flow single pair", "x: [a: b]\n", "single-pair"),
            ("expression in flow", "x: [${{ a }}, b]\n", "quote"),
            ("flow as key", "x: {[a]: b}\n", "flow map key"),
            ("flow bad separator", "x: [a b c} \n", "flow"),
            ("flow empty item", "x: [a,,b]\n", "flow"),
            ("flow unclosed", "x: [a, b\n", "unterminated"),
            ("unterminated quote", "x: 'abc\n", "unterminated"),
            ("text after quote", "x: 'a' b\n", "after the value"),
            ("text after flow", "x: [a] b\n", "after the value"),
            ("bad escape", 'x: "\\q"\n', "escape"),
            ("bad hex escape", 'x: "\\uZZZZ"\n', "escape"),
            ("out of range escape", 'x: "\\UFFFFFFFF"\n', "escape"),
            ("bad block header", "x: | junk\n  a\n", "block scalar header"),
            ("seq in value", "x: - a\n", "block indicator"),
            ("reserved indicator", "x: @a\n", "reserved"),
            ("inconsistent indent", "a:\n    b: 1\n  c: 2\n", "line 3"),
            ("deeper than first", "  a: 1\nb: 2\n", "line 2"),
            ("seq item in map", "a: 1\n- b\n", "sequence item"),
            ("indented key after scalar", "a: 1\n  b: 2\n", "plain scalar"),
        )
        for label, text, fragment in cases:
            with self.subTest(label):
                self.assertIn(fragment, reason_of(text))

    def test_reason_names_the_line(self):
        self.assertTrue(reason_of("a: 1\nb: 2\nc: &x 3\n").startswith("line 3:"))

    def test_never_raises_and_never_returns_a_partial_tree(self):
        garbage = (
            "a: [",
            "a: {",
            'a: "',
            "- ",
            "- - - -",
            ":",
            ": x",
            "a: |9\n",
            "a:\n  - b\n c: d",
            "\x00\x01",
            "a: " + "[" * 5000,
            "a:\n" + "".join(" " * i + "k:\n" for i in range(1, 400)),
        )
        for text in garbage:
            with self.subTest(text=text[:30]):
                result = ys.parse(text)
                self.assertIsInstance(result, (ys.Parsed, ys.NotParsed))

    def test_non_text_input_is_not_parsed(self):
        for bad in (None, b"a: 1", 3):
            with self.subTest(bad=bad):
                self.assertFalse(ys.parse(bad).ok)  # type: ignore[arg-type]


if __name__ == "__main__":
    unittest.main()
