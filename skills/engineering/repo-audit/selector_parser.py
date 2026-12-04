"""Selector parser for repo-audit: argv-style tokens in, an immutable Selection out.

Pure and standard library only. It never runs a shell, never evaluates a token
and reads no files or environment; a token is a string to match or, for the
value of --scope, a string to keep verbatim. Applicability (is the repo public,
does it pass the market test) belongs to the orchestrator, not to this parser.

Grammar
- Domain tokens: hygiene, infra, security, ux, perf, data, arch, tests. Aliases:
  uiux -> ux, architecture -> arch.
- Flags: --research, --all, --plan-only, --depth quick|standard, --scope <path>.

Rules
- Tokens are case sensitive and matched exactly: no trimming, no `--flag=value`
  form. Anything else is an unknown token and raises SelectorError listing the
  valid tokens, so `$(...)`, `;` and the like are rejected, never run.
- Domains are deduplicated, keeping the first position; an alias counts as its
  domain.
- No domain, no --all and no --research is the empty selector: mode
  "plan-and-ask" (profile, show the applicable domains with a cost class, ask
  which to run). --depth and --scope alone do not select anything, so they keep
  that mode. --plan-only gives mode "plan-only" (plan, then stop without
  asking), with or without domains. Otherwise the mode is "run".
- --all selects every domain, in the order above, and sets research_conditional:
  the research module runs only on a public repo that passes the market test.
  An explicit --research alongside it sets research and clears the condition.
  --all with any domain token is rejected as redundant, not guessed at.
- A repeated flag is rejected, including with the same value. A repeated domain
  is not (see above).
- --depth needs the next token to be quick or standard; --scope needs the next
  token to be a non-empty string that does not start with "-". A missing or
  malformed value is rejected; a flag is never consumed as a value.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

DOMAINS: tuple[str, ...] = (
    "hygiene",
    "infra",
    "security",
    "ux",
    "perf",
    "data",
    "arch",
    "tests",
)
ALIASES = {"uiux": "ux", "architecture": "arch"}
DEPTHS: tuple[str, ...] = ("quick", "standard")
FLAGS: tuple[str, ...] = ("--research", "--all", "--plan-only", "--depth", "--scope")

PLAN_AND_ASK = "plan-and-ask"
PLAN_ONLY = "plan-only"
RUN = "run"

_BOOLEAN_FLAGS = ("--research", "--all", "--plan-only")


class SelectorError(ValueError):
    """The tokens are not a valid selector."""


@dataclass(frozen=True)
class Selection:
    domains: tuple[str, ...]
    mode: str
    research: bool
    research_conditional: bool
    depth: str | None
    scope: str | None


def _valid_list() -> str:
    return (
        f"domains: {', '.join(DOMAINS)}; "
        f"aliases: {', '.join(f'{a} -> {d}' for a, d in ALIASES.items())}; "
        f"flags: {', '.join(FLAGS)}"
    )


def parse(tokens: Iterable[str]) -> Selection:
    if isinstance(tokens, (str, bytes)):
        raise TypeError("tokens must be a list of strings, not a single string")
    args = list(tokens)
    for token in args:
        if not isinstance(token, str):
            raise TypeError(f"tokens must be strings, got {type(token).__name__}")

    domains: list[str] = []
    seen_flags: set[str] = set()
    depth: str | None = None
    scope: str | None = None

    def claim(flag: str) -> None:
        if flag in seen_flags:
            raise SelectorError(f"{flag} given more than once")
        seen_flags.add(flag)

    i = 0
    while i < len(args):
        token = args[i]
        i += 1
        if token in _BOOLEAN_FLAGS:
            claim(token)
        elif token == "--depth":
            claim(token)
            if i >= len(args) or args[i] not in DEPTHS:
                raise SelectorError(f"--depth needs one of: {', '.join(DEPTHS)}")
            depth = args[i]
            i += 1
        elif token == "--scope":
            claim(token)
            if i >= len(args) or not args[i] or args[i].startswith("-"):
                raise SelectorError(
                    "--scope needs a path (non-empty, not starting with '-')"
                )
            scope = args[i]
            i += 1
        elif token in DOMAINS or token in ALIASES:
            domain = ALIASES.get(token, token)
            if domain not in domains:
                domains.append(domain)
        else:
            raise SelectorError(f"unknown token {token!r}; valid {_valid_list()}")

    select_all = "--all" in seen_flags
    research = "--research" in seen_flags
    if select_all and domains:
        raise SelectorError("--all cannot be combined with domains")

    if select_all:
        domains = list(DOMAINS)
    if "--plan-only" in seen_flags:
        mode = PLAN_ONLY
    elif domains or research:
        mode = RUN
    else:
        mode = PLAN_AND_ASK

    return Selection(
        domains=tuple(domains),
        mode=mode,
        research=research,
        research_conditional=select_all and not research,
        depth=depth,
        scope=scope,
    )
