"""Self-tests for selector_parser.py, the repo-audit selector parser.

Standard library only. The parser is pure, so every case is a token list in and
a selection (or an error) out.

Run: python3 -B skills/engineering/repo-audit/selector_parser.test.py
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import selector_parser as sp

ALL_DOMAINS = ("hygiene", "infra", "security", "ux", "perf", "data", "arch", "tests")


def sel(
    domains: tuple[str, ...] = (),
    mode: str = "run",
    research: bool = False,
    research_conditional: bool = False,
    depth: str | None = None,
    scope: str | None = None,
) -> sp.Selection:
    return sp.Selection(
        domains=domains,
        mode=mode,
        research=research,
        research_conditional=research_conditional,
        depth=depth,
        scope=scope,
    )


# (name, tokens, expected Selection)
VALID = [
    ("empty selector plans and asks", [], sel(mode="plan-and-ask")),
    ("one domain", ["ux"], sel(("ux",))),
    ("two domains keep order", ["perf", "hygiene"], sel(("perf", "hygiene"))),
    ("every domain token", list(ALL_DOMAINS), sel(ALL_DOMAINS)),
    ("alias uiux is ux", ["uiux"], sel(("ux",))),
    ("alias architecture is arch", ["architecture"], sel(("arch",))),
    ("alias among domains", ["infra", "uiux", "data"], sel(("infra", "ux", "data"))),
    ("duplicate domain", ["ux", "ux"], sel(("ux",))),
    ("alias duplicates its domain", ["ux", "uiux"], sel(("ux",))),
    (
        "first position wins on duplicates",
        ["arch", "ux", "architecture"],
        sel(("arch", "ux")),
    ),
    ("research alone", ["--research"], sel(research=True)),
    (
        "research with a domain",
        ["security", "--research"],
        sel(("security",), research=True),
    ),
    (
        "research before a domain",
        ["--research", "security"],
        sel(("security",), research=True),
    ),
    (
        "all runs every domain and flags research conditional",
        ["--all"],
        sel(ALL_DOMAINS, research_conditional=True),
    ),
    (
        "explicit research makes all's research unconditional",
        ["--all", "--research"],
        sel(ALL_DOMAINS, research=True),
    ),
    ("plan-only alone", ["--plan-only"], sel(mode="plan-only")),
    (
        "plan-only with domains",
        ["ux", "arch", "--plan-only"],
        sel(("ux", "arch"), mode="plan-only"),
    ),
    (
        "plan-only with all",
        ["--all", "--plan-only"],
        sel(ALL_DOMAINS, mode="plan-only", research_conditional=True),
    ),
    (
        "plan-only with research",
        ["--research", "--plan-only"],
        sel(mode="plan-only", research=True),
    ),
    ("depth quick", ["ux", "--depth", "quick"], sel(("ux",), depth="quick")),
    ("depth standard", ["--depth", "standard", "ux"], sel(("ux",), depth="standard")),
    (
        "depth alone still plans and asks",
        ["--depth", "quick"],
        sel(mode="plan-and-ask", depth="quick"),
    ),
    ("scope", ["ux", "--scope", "apps/web"], sel(("ux",), scope="apps/web")),
    (
        "scope alone still plans and asks",
        ["--scope", "apps/web"],
        sel(mode="plan-and-ask", scope="apps/web"),
    ),
    (
        "scope that names a domain is a path",
        ["--scope", "ux", "perf"],
        sel(("perf",), scope="ux"),
    ),
    (
        "every flag together",
        ["--all", "--research", "--plan-only", "--depth", "quick", "--scope", "pkg/a"],
        sel(ALL_DOMAINS, mode="plan-only", research=True, depth="quick", scope="pkg/a"),
    ),
    (
        "shell syntax in a scope stays a verbatim string",
        ["ux", "--scope", "$(rm -rf /);`id`"],
        sel(("ux",), scope="$(rm -rf /);`id`"),
    ),
    (
        "scope with spaces",
        ["ux", "--scope", "my app/src"],
        sel(("ux",), scope="my app/src"),
    ),
]

# (name, tokens, fragment the message must contain)
INVALID = [
    ("unknown word", ["nonsense"], "unknown token 'nonsense'"),
    ("unknown among valid", ["ux", "nonsense"], "unknown token 'nonsense'"),
    ("domains are case sensitive", ["UX"], "unknown token 'UX'"),
    ("aliases are case sensitive", ["UiUx"], "unknown token 'UiUx'"),
    ("unknown flag", ["--verbose"], "unknown token '--verbose'"),
    ("flags are case sensitive", ["--ALL"], "unknown token '--ALL'"),
    ("equals form is not accepted", ["--depth=quick"], "unknown token '--depth=quick'"),
    ("empty string token", [""], "unknown token ''"),
    ("padded token", [" ux"], "unknown token ' ux'"),
    ("command substitution token", ["$(rm -rf /)"], "unknown token '$(rm -rf /)'"),
    ("semicolon token", [";"], "unknown token ';'"),
    ("chained token", ["ux;id"], "unknown token 'ux;id'"),
    (
        "test-audit has no alias of its own",
        ["test-audit"],
        "unknown token 'test-audit'",
    ),
    ("depth without a value", ["--depth"], "--depth needs"),
    ("depth with an invalid value", ["--depth", "deep"], "--depth needs"),
    ("depth is case sensitive", ["--depth", "Quick"], "--depth needs"),
    ("depth takes the next flag as its value", ["--depth", "--all"], "--depth needs"),
    ("scope without a value", ["--scope"], "--scope needs"),
    ("scope with an empty value", ["--scope", ""], "--scope needs"),
    ("scope takes the next flag as its value", ["--scope", "--all"], "--scope needs"),
    ("scope value that starts with a dash", ["--scope", "-rf"], "--scope needs"),
    (
        "repeated depth",
        ["--depth", "quick", "--depth", "quick"],
        "--depth given more than once",
    ),
    (
        "repeated scope",
        ["--scope", "a", "--scope", "b"],
        "--scope given more than once",
    ),
    ("repeated all", ["--all", "--all"], "--all given more than once"),
    (
        "repeated research",
        ["--research", "--research"],
        "--research given more than once",
    ),
    (
        "repeated plan-only",
        ["--plan-only", "--plan-only"],
        "--plan-only given more than once",
    ),
    ("all with a domain", ["--all", "ux"], "--all cannot be combined with domains"),
    ("domain before all", ["ux", "--all"], "--all cannot be combined with domains"),
    ("all with an alias", ["uiux", "--all"], "--all cannot be combined with domains"),
]


class TruthTable(unittest.TestCase):
    def test_valid_selectors(self) -> None:
        for name, tokens, expected in VALID:
            with self.subTest(name):
                self.assertEqual(sp.parse(tokens), expected)

    def test_invalid_selectors_raise_selector_error(self) -> None:
        for name, tokens, fragment in INVALID:
            with self.subTest(name):
                with self.assertRaises(sp.SelectorError) as ctx:
                    sp.parse(tokens)
                self.assertIn(fragment, str(ctx.exception))

    def test_unknown_token_lists_every_valid_token(self) -> None:
        with self.assertRaises(sp.SelectorError) as ctx:
            sp.parse(["nonsense"])
        message = str(ctx.exception)
        for token in (
            *ALL_DOMAINS,
            "uiux",
            "architecture",
            "--research",
            "--all",
            "--plan-only",
            "--depth",
            "--scope",
        ):
            with self.subTest(token):
                self.assertIn(token, message)

    def test_selector_error_is_a_value_error(self) -> None:
        self.assertTrue(issubclass(sp.SelectorError, ValueError))


class Contract(unittest.TestCase):
    def test_a_bare_string_is_rejected_not_split_into_characters(self) -> None:
        with self.assertRaises(TypeError):
            sp.parse("ux")  # type: ignore[arg-type]

    def test_a_non_string_token_is_rejected(self) -> None:
        with self.assertRaises(TypeError):
            sp.parse(["ux", 1])  # type: ignore[list-item]

    def test_selection_is_immutable(self) -> None:
        result = sp.parse(["ux"])
        with self.assertRaises(AttributeError):
            result.mode = "plan-only"  # type: ignore[misc]

    def test_parse_does_not_mutate_its_input(self) -> None:
        tokens = ["uiux", "ux", "--depth", "quick"]
        sp.parse(tokens)
        self.assertEqual(tokens, ["uiux", "ux", "--depth", "quick"])

    def test_arguments_are_never_evaluated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "ran"
            payload = f"$(touch {marker})"
            self.assertEqual(sp.parse(["--scope", payload]).scope, payload)
            with self.assertRaises(sp.SelectorError):
                sp.parse([payload])
            self.assertFalse(marker.exists())


if __name__ == "__main__":
    unittest.main()
