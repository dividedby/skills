"""Deterministic checks of the research-audit playbook.

Standard library only; nothing here reaches a network, reads the audited repo or
writes a file. Searching and reading pages is the model's work (WebSearch and
WebFetch, read-only and recorded: this is the audit suite's web-research module);
this script holds the
bookkeeping around it, which the model hands in as JSON:

- the run gate (#825 AC 5): the module runs when `--research` is given, or with
  `--all` on a public repo whose docs, release notes or listing name users other
  than the owner (the market test, ADR 0049). Otherwise it does not run and the
  report shows it as Not assessed with the reason.
- the query floor and source kinds carried over unchanged from the market lens
  (ADR 0049): at least three searches for each of "competitors and prior art" and
  "what users say", across at least two kinds of source, every query listed, a
  blocked source given a stated alternative.
- the source records (ADR 0045): each page read carries its URL and the revision
  or date read; one that did not answer is `not-assessed` with no revision; a
  user quote is under 15 words with its URL.
- the budget (ADR 0049): 120k tokens and 3 minutes (60k and 2 minutes for a Small
  repo), a ceiling of 1.5 times either; past the ceiling the run is
  `budget-exhausted`.
- the routing of evidence to `external-facts` (owned by `data`) and `tech-stack`
  (owned by `security`). The module owns no area and rates nothing: it has no
  finding, no area verdict and no coverage entry of its own.
- the output guard: nothing rated, no term of a private repo in a query.

Statuses and run states are those of the bundled status.py, resolved from this
module's own `shared/` folder, next to this file.

Run: python3 checks.py gate --input FILE
     python3 checks.py run --input FILE
     python3 checks.py guard --output FILE [--report FILE]
Each prints one JSON document and exits 0; unreadable input is an `error`, never a
pass.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import ModuleType
from typing import Any, cast
from urllib.parse import urlsplit, urlunsplit

RUN_GATE = "run-gate"
QUERY_FLOOR = "query-floor"
SOURCE_KINDS_ROW = "source-kinds"
SOURCE_RECORDS = "source-records"
BUDGET = "budget"
CHECK_IDS = (RUN_GATE, QUERY_FLOOR, SOURCE_KINDS_ROW, SOURCE_RECORDS, BUDGET)

# The five topics of the market lens (briefs.md "Market and research").
COMPETITORS = "competitors-prior-art"
USERS = "what-users-say"
GOTCHAS = "technical-gotchas"
GAPS = "gaps-opportunities"
COPYING = "projects-worth-copying"
TOPICS = (COMPETITORS, USERS, GOTCHAS, GAPS, COPYING)
# The floor: at least three queries for each of these two (ADR 0049).
FLOOR_TOPICS = (COMPETITORS, USERS)
QUERY_FLOOR_PER_TOPIC = 3
MIN_SOURCE_KINDS = 2
# Kinds of source a query or a page can be: GitHub search and a forum are the
# examples the lens names.
SOURCE_KINDS = frozenset(
    {
        "github-search",
        "forum",
        "reddit",
        "web-search",
        "vendor-docs",
        "package-registry",
        "app-store",
    }
)
# One short quote per source, under 15 words.
QUOTE_WORDS_BELOW = 15

# Where the evidence goes. The module owns no area: `external-facts` is the
# `data` audit's and `tech-stack` the `security` audit's (migration matrix).
FEEDS = ("external-facts", "tech-stack")
FEED_OWNER = {"external-facts": "data", "tech-stack": "security"}
# "Technical gotchas" (quotas, expiry, format limits) are evidence for both; the
# repo's own values are checked against official sources by the owning audit.
TOPIC_FEEDS: dict[str, tuple[str, ...]] = {
    COMPETITORS: (),
    USERS: (),
    GOTCHAS: FEEDS,
    GAPS: (),
    COPYING: (),
}

# Budget per repo size tier: (tokens, wall seconds). Medium and Large share a row.
BUDGETS = {
    "small": (60_000, 120),
    "medium": (120_000, 180),
    "large": (120_000, 180),
}
CEILING_FACTOR = 1.5

VISIBILITIES = ("public", "private", "unknown")
RATING_KEYS = frozenset({"severity", "verdict", "scorecard", "area_verdict"})


class HelperNotFound(Exception):
    """A bundled helper is missing from this module's shared/ folder."""


def load_helper(name: str, base: Path | None = None) -> ModuleType:
    """Load shared/<name> from the folder this file is in, by path.

    Never another skill's folder and never the checkout's shared/audit: the module
    is read as a sibling folder and carries its own copy.
    """
    path = (base or Path(__file__).resolve().parent) / "shared" / name
    if not path.is_file():
        raise HelperNotFound(
            f"helper {name} not found in this module's shared/ folder ({path.parent}); "
            "run scripts/build-audit-bundles.py"
        )
    spec = importlib.util.spec_from_file_location(f"research_audit_{path.stem}", path)
    if spec is None or spec.loader is None:
        raise HelperNotFound(f"helper {name} cannot be loaded from {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        cast(SourceFileLoader, spec.loader).exec_module(module)
    except BaseException:
        sys.modules.pop(spec.name, None)
        raise
    return module


# The one status vocabulary: shared/audit/status.py, bundled as shared/status.py.
_status = load_helper("status.py")
PASS: str = _status.PASS
FAIL: str = _status.FAIL
NOT_APPLICABLE: str = _status.NOT_APPLICABLE
NOT_ASSESSED: str = _status.NOT_ASSESSED
ERROR: str = _status.ERROR
STATUSES: frozenset[str] = _status.CHECK_STATUSES


@dataclass
class CheckResult:
    """One row's outcome. `partial` marks a row the run was due to finish and could
    not; `exhausted` a row that stopped at the budget ceiling."""

    check_id: str
    status: str
    reason: str | None = None
    partial: bool = False
    exhausted: bool = False

    def __post_init__(self) -> None:
        _status.validate_check_status(self.status)

    def as_dict(self) -> dict[str, Any]:
        return {
            "check_id": self.check_id,
            "status": self.status,
            "reason": self.reason,
            "partial": self.partial,
        }


# ---------------------------------------------------------------------- the gate


@dataclass(frozen=True)
class Selection:
    """What was asked for and what the profile found.

    `visibility` is `public` only when the remote says so
    (`gh api repos/<owner>/<repo> --jq .private` is false); `unknown` (no GitHub
    remote, or the call failed) counts as not public. `names_other_users` is True
    when the docs, release notes or listing name users other than the owner, False
    when they do not, None when they were not read.
    """

    research: bool
    all: bool
    visibility: str
    names_other_users: bool | None

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> Selection:
        visibility = raw.get("visibility", "unknown")
        if visibility not in VISIBILITIES:
            raise ValueError(f"visibility {visibility!r} is not one of {VISIBILITIES}")
        others = raw.get("names_other_users")
        if others is not None and not isinstance(others, bool):
            raise ValueError("names_other_users is true, false or null")
        return cls(
            research=bool(raw.get("research", False)),
            all=bool(raw.get("all", False)),
            visibility=visibility,
            names_other_users=others,
        )


def gate_row(sel: Selection) -> CheckResult:
    """Whether the module runs (#825 AC 5, ADR 0049).

    `--research` selects it. With `--all` it runs only on a public repo that passes
    the market test. With neither, or a failed market test, it does not run: the
    row is `not-assessed` with the reason, and that is the answer, so the run is
    `complete`.
    """
    if sel.research:
        return CheckResult(RUN_GATE, PASS, None)
    if not sel.all:
        return CheckResult(
            RUN_GATE,
            NOT_ASSESSED,
            "Not selected: `--research` was not given and `--all` was not given; "
            "to add the evidence, run with `--research`",
        )
    if sel.visibility == "private":
        why = "the repo is private"
    elif sel.visibility == "unknown":
        why = (
            "the repo's visibility is unknown (no GitHub remote, or the remote did "
            "not say), which counts as not public"
        )
    elif sel.names_other_users is None:
        why = "whether the docs name users other than the owner was not read"
    elif not sel.names_other_users:
        why = "the docs, release notes and listing name no users other than the owner"
    else:
        return CheckResult(RUN_GATE, PASS, None)
    return CheckResult(
        RUN_GATE,
        NOT_ASSESSED,
        f"Market test failed: {why}; `--all` runs research only on a public repo "
        "whose docs name users other than the owner; to add the evidence, run "
        "with `--research`",
    )


# --------------------------------------------------------- queries and the floor


@dataclass(frozen=True)
class Query:
    """One search the run made. A `blocked` query got no answer from its source and
    needs a stated `alternative`; it does not count toward the floor."""

    topic: str
    text: str
    kind: str
    blocked: bool = False
    alternative: str | None = None

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> Query:
        topic, text, kind = raw.get("topic"), raw.get("text"), raw.get("kind")
        if topic not in TOPICS:
            raise ValueError(f"query topic {topic!r} is not one of {TOPICS}")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("a query has its text")
        if kind not in SOURCE_KINDS:
            raise ValueError(
                f"query kind {kind!r} is not one of {sorted(SOURCE_KINDS)}"
            )
        alternative = raw.get("alternative")
        if alternative is not None and not isinstance(alternative, str):
            raise ValueError("alternative is text")
        return cls(
            topic=topic,
            text=text.strip(),
            kind=kind,
            blocked=bool(raw.get("blocked", False)),
            alternative=alternative.strip() if alternative else None,
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "topic": self.topic,
            "text": self.text,
            "kind": self.kind,
            "blocked": self.blocked,
            "alternative": self.alternative,
        }


def counted(queries: Iterable[Query]) -> list[Query]:
    """The queries that answered: a blocked one is listed and not counted."""
    return [q for q in queries if not q.blocked]


def floor_row(queries: list[Query]) -> CheckResult:
    """`query-floor`: at least three answered queries for each floor topic, and a
    stated alternative for every blocked source. Short of the floor the result is
    not complete: `not-assessed`, run `partial`, the reason naming what to add."""
    answered = counted(queries)
    gaps = []
    for topic in FLOOR_TOPICS:
        have = sum(1 for q in answered if q.topic == topic)
        if have < QUERY_FLOOR_PER_TOPIC:
            gaps.append(f"{topic} has {have} of {QUERY_FLOOR_PER_TOPIC} queries")
    bare = [q for q in queries if q.blocked and not q.alternative]
    if bare:
        gaps.append(
            "a blocked source has no stated alternative: "
            + ", ".join(f"{q.kind} ({q.topic})" for q in bare)
        )
    if gaps:
        return CheckResult(
            QUERY_FLOOR,
            NOT_ASSESSED,
            "below the query floor, so the result is not complete: "
            + "; ".join(gaps)
            + f"; the floor is {QUERY_FLOOR_PER_TOPIC} queries for each of "
            + " and ".join(FLOOR_TOPICS)
            + " and an alternative for any blocked source",
            partial=True,
        )
    return CheckResult(QUERY_FLOOR, PASS)


def kinds_row(queries: list[Query]) -> CheckResult:
    """`source-kinds`: the answered queries span at least two kinds of source (for
    example GitHub search and a forum)."""
    kinds = sorted({q.kind for q in counted(queries)})
    if len(kinds) < MIN_SOURCE_KINDS:
        have = ", ".join(kinds) if kinds else "none"
        return CheckResult(
            SOURCE_KINDS_ROW,
            NOT_ASSESSED,
            f"queries cover {len(kinds)} kind of source ({have}); the floor is "
            f"{MIN_SOURCE_KINDS}: add a query on another kind, such as a forum "
            "or a GitHub search",
            partial=True,
        )
    return CheckResult(SOURCE_KINDS_ROW, PASS)


# ----------------------------------------------------------------- source records


def normalize_url(url: str) -> str:
    """The same page written two ways reads once: scheme and host lower-cased, the
    fragment and a trailing slash dropped, the query kept."""
    parts = urlsplit(url.strip())
    return urlunsplit(
        (
            parts.scheme.lower(),
            parts.netloc.lower(),
            parts.path.rstrip("/"),
            parts.query,
            "",
        )
    )


def _http_url(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    parts = urlsplit(value.strip())
    return parts.scheme in ("http", "https") and bool(parts.netloc)


def _iso_date(value: Any) -> bool:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def word_count(text: str) -> int:
    return len(text.split())


def _record(
    raw: Mapping[str, Any],
    status: str,
    reason: str | None,
    *,
    revision: str | None = None,
    date_read: str | None = None,
    feeds: tuple[str, ...] = (),
    quote: str | None = None,
    summary: str | None = None,
) -> dict[str, Any]:
    return {
        "url": raw.get("url") if isinstance(raw.get("url"), str) else None,
        "topic": raw.get("topic"),
        "kind": raw.get("kind"),
        "status": status,
        "reason": reason,
        "revision_read": revision,
        "date_read": date_read,
        "feeds": list(feeds),
        "quote": quote,
        "summary": summary,
        "verified": raw.get("verified", True) is not False,
    }


def source_record(raw: Mapping[str, Any]) -> dict[str, Any]:
    """One source's record: its URL and the revision or date read (ADR 0045).

    A page that did not answer (`available` false) is `not-assessed` with no
    revision, date, quote or summary: nothing was read. A page that was read needs
    an http(s) URL, a known topic and kind, and a revision or a date read (an ISO
    date); a quote is one string under 15 words. A malformed record is `error`,
    never a pass. `verified` false marks a claim the run could not confirm; it is
    carried to the report, never dropped.
    """
    url = raw.get("url")
    if not _http_url(url):
        return _record(raw, ERROR, "the source URL is not an http(s) URL")
    assert isinstance(url, str)
    if raw.get("topic") not in TOPICS:
        return _record(raw, ERROR, f"topic {raw.get('topic')!r} is not a known topic")
    if raw.get("kind") not in SOURCE_KINDS:
        return _record(raw, ERROR, f"kind {raw.get('kind')!r} is not a known kind")
    host = urlsplit(url.strip()).netloc.lower()
    if raw.get("available") is False:
        return _record(
            raw,
            NOT_ASSESSED,
            f"source unavailable: {host} did not answer, so nothing was read from it",
        )
    revision = raw.get("revision")
    read_on = raw.get("date_read")
    revision = revision.strip() if isinstance(revision, str) else None
    if not revision and read_on is None:
        return _record(
            raw,
            ERROR,
            "the page was read but neither a revision nor the date read was recorded",
        )
    if read_on is not None and not _iso_date(read_on):
        return _record(raw, ERROR, "date_read is not an ISO date (YYYY-MM-DD)")
    quote = raw.get("quote")
    if quote is not None:
        if not isinstance(quote, str):
            return _record(raw, ERROR, "a source has one quote, as one string")
        if word_count(quote) >= QUOTE_WORDS_BELOW:
            return _record(
                raw,
                ERROR,
                f"the quote is {word_count(quote)} words; it must be under "
                f"{QUOTE_WORDS_BELOW}",
            )
    feeds = raw.get("feeds")
    if feeds is None:
        routed = TOPIC_FEEDS[raw["topic"]]
    elif isinstance(feeds, list) and set(feeds) <= set(FEEDS):
        routed = tuple(f for f in FEEDS if f in feeds)
    else:
        return _record(raw, ERROR, f"feeds is a list drawn from {list(FEEDS)}")
    summary = raw.get("summary")
    return _record(
        raw,
        PASS,
        None,
        revision=revision or None,
        date_read=read_on,
        feeds=routed,
        quote=quote,
        summary=summary if isinstance(summary, str) else None,
    )


def source_records(raws: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """A record per source, in the order given. A page listed twice is an `error`
    on its second entry: one source is read once."""
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in raws:
        rec = source_record(raw)
        url = rec["url"]
        if url is not None:
            key = normalize_url(url)
            if key in seen:
                rec = _record(raw, ERROR, "the source is listed twice")
            seen.add(key)
        out.append(rec)
    return out


def validate_record(record: Mapping[str, Any]) -> list[str]:
    """Problems with a source record; none when it carries what ADR 0045 asks: the
    URL, and for a page that was read the revision or the date read; an unreadable
    source has a reason and no revision."""
    problems = []
    if not _http_url(record.get("url")):
        problems.append("url is not an http(s) URL")
    status = record.get("status")
    if status == PASS:
        if not (record.get("revision_read") or record.get("date_read")):
            problems.append("a read source needs the revision or the date read")
    elif status == NOT_ASSESSED:
        if not record.get("reason"):
            problems.append("a not-assessed source needs a reason")
        if record.get("revision_read") or record.get("date_read"):
            problems.append("an unreadable source has no revision or date read")
    elif status == ERROR:
        if not record.get("reason"):
            problems.append("an error source needs a reason")
    else:
        problems.append(f"status {status!r} is not pass, not-assessed or error")
    return problems


def _join(items: list[str]) -> str:
    if len(items) <= 2:
        return " and ".join(items)
    return ", ".join(items[:-1]) + " and " + items[-1]


def records_row(records: list[dict[str, Any]]) -> CheckResult:
    """`source-records`: every page read carries its URL and revision or date read.
    A malformed record is `error`; a source that did not answer leaves the row
    `not-assessed` with the reason (the answer, not a failure); no source at all is
    an incomplete run."""
    if not records:
        return CheckResult(
            SOURCE_RECORDS,
            NOT_ASSESSED,
            "no source was recorded: a research run reads pages and records each",
            partial=True,
        )
    bad = [r for r in records if r["status"] == ERROR]
    if bad:
        return CheckResult(SOURCE_RECORDS, ERROR, bad[0]["reason"], partial=True)
    unread = [r for r in records if r["status"] == NOT_ASSESSED]
    if unread:
        hosts = _join(sorted({urlsplit(r["url"]).netloc.lower() for r in unread}))
        one = len(unread) == 1
        return CheckResult(
            SOURCE_RECORDS,
            NOT_ASSESSED,
            f"{len(unread)} of {len(records)} sources unavailable: "
            f"{hosts} did not answer, so nothing read from "
            f"{'it' if one else 'them'} is evidence",
        )
    return CheckResult(SOURCE_RECORDS, PASS)


# ------------------------------------------------------------------------ budget


def budget_check(
    tier: str, usage: Mapping[str, Any] | None
) -> tuple[CheckResult, dict[str, Any]]:
    """The budget row and the budget statement (ADR 0049).

    Within budget or over it by no more than the ceiling (1.5 times, in tokens and
    in wall time): `pass`, with the overrun recorded. Past the ceiling the run
    stopped there: `not-assessed`, `exhausted`, and the run is `budget-exhausted`;
    the page states the measure and by how much. No usage recorded is
    `not-assessed`.
    """
    if tier not in BUDGETS:
        raise ValueError(f"tier {tier!r} is not one of {sorted(BUDGETS)}")
    tokens_budget, seconds_budget = BUDGETS[tier]
    statement: dict[str, Any] = {
        "tier": tier,
        "budget": {"tokens": tokens_budget, "seconds": seconds_budget},
        "ceiling": {
            "tokens": int(tokens_budget * CEILING_FACTOR),
            "seconds": int(seconds_budget * CEILING_FACTOR),
        },
        "used": None,
        "over": [],
        "over_by_more_than_half": False,
    }
    if not usage:
        return (
            CheckResult(BUDGET, NOT_ASSESSED, "usage was not recorded"),
            statement,
        )
    used: dict[str, int] = {}
    for key in ("tokens", "seconds"):
        value = usage.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
            raise ValueError(f"usage.{key} is a non-negative number")
        used[key] = int(value)
    statement["used"] = used
    limits = {"tokens": tokens_budget, "seconds": seconds_budget}
    for measure in ("tokens", "seconds"):
        if used[measure] > limits[measure]:
            statement["over"].append(
                {
                    "measure": measure,
                    "used": used[measure],
                    "budget": limits[measure],
                    "over_by_percent": round(
                        (used[measure] - limits[measure]) * 100 / limits[measure]
                    ),
                }
            )
    ceiling = statement["ceiling"]
    past = [m for m in ("tokens", "seconds") if used[m] > ceiling[m]]
    if past:
        statement["over_by_more_than_half"] = True
        say = _join(
            [
                f"{o['measure']} {o['used']} against {o['budget']} "
                f"(over by {o['over_by_percent']}%)"
                for o in statement["over"]
                if o["measure"] in past
            ]
        )
        return (
            CheckResult(
                BUDGET,
                NOT_ASSESSED,
                f"stopped at the ceiling (1.5 times the budget): {say}; the "
                "evidence gathered so far is kept",
                partial=True,
                exhausted=True,
            ),
            statement,
        )
    return CheckResult(BUDGET, PASS), statement


# ---------------------------------------------------------------- evidence routing


def evidence(records: Iterable[Mapping[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """What the run hands on. Only a source that was read is evidence. `research`
    is every such source, for the report's Research section; `external-facts` and
    `tech-stack` hold the ones routed there, for the owning audit to check the
    repo's own values against. The module rates nothing: a mismatch with the repo
    becomes a finding in the audit that owns the area."""
    out: dict[str, list[dict[str, Any]]] = {"research": [], **{f: [] for f in FEEDS}}
    for rec in records:
        if rec["status"] != PASS:
            continue
        item = {
            "topic": rec["topic"],
            "kind": rec["kind"],
            "url": rec["url"],
            "revision_read": rec["revision_read"],
            "date_read": rec["date_read"],
            "quote": rec["quote"],
            "summary": rec["summary"],
            "verified": rec["verified"],
        }
        out["research"].append(item)
        for feed in rec["feeds"]:
            out[feed].append(item)
    return out


# ------------------------------------------------------------------ run and output


def run_state(rows: Iterable[CheckResult]) -> str:
    """`failed` when every row errored, `budget-exhausted` when the run stopped at
    the ceiling, `partial` when a row could not finish, else `complete`. A module
    that did not run, and a source that did not answer, are `not-assessed` and leave
    the run complete: that is the answer, not a failure."""
    items = list(rows)
    if items and all(r.status == ERROR for r in items):
        return "failed"
    if any(r.exhausted for r in items):
        return "budget-exhausted"
    if any(r.partial or r.status == ERROR for r in items):
        return "partial"
    return "complete"


def run(request: Mapping[str, Any]) -> dict[str, Any]:
    """The module's whole result for one request: the gate, then, when it runs, the
    floor, the kinds, the source records, the budget and the routed evidence.

    The module owns no area and rates nothing, so `findings`, `areas` and
    `coverage` are always empty; its Not-assessed line, when it did not run, is
    `not_assessed`.
    """
    gate = gate_row(Selection.from_dict(request.get("selection") or {}))
    base: dict[str, Any] = {
        "findings": [],
        "areas": [],
        "coverage": [],
    }
    if gate.status != PASS:
        return {
            **base,
            "ran": False,
            "run_state": run_state([gate]),
            "checks": [gate.as_dict()],
            "not_assessed": {"module": "research", "reason": gate.reason},
            "lens_coverage": [],
            "queries": [],
            "sources": [],
            "evidence": evidence([]),
            "budget": None,
        }
    queries = [Query.from_dict(q) for q in request.get("queries") or []]
    records = source_records(request.get("sources") or [])
    budget_row, budget = budget_check(
        str(request.get("tier", "medium")), request.get("usage")
    )
    rows = [
        gate,
        floor_row(queries),
        kinds_row(queries),
        records_row(records),
        budget_row,
    ]
    kinds = sorted({q.kind for q in counted(queries)})
    read = sum(1 for r in records if r["status"] == PASS)
    selected = (
        "`--research`"
        if Selection.from_dict(request["selection"]).research
        else "`--all` (public repo, market test passed)"
    )
    return {
        **base,
        "ran": True,
        "run_state": run_state(rows),
        "checks": [r.as_dict() for r in rows],
        "not_assessed": None,
        "lens_coverage": [
            {
                "lens": "market",
                "read": f"queries answered: {len(counted(queries))}; kinds of "
                f"source: {len(kinds)}; pages read: {read}",
                "chosen_by": selected,
            }
        ],
        "queries": [q.as_dict() for q in queries],
        "sources": records,
        "evidence": evidence(records),
        "budget": budget,
    }


# ----------------------------------------------------------------- output guard


def _walk_keys(value: Any) -> Iterable[str]:
    if isinstance(value, Mapping):
        for key, inner in value.items():
            yield str(key)
            yield from _walk_keys(inner)
    elif isinstance(value, list):
        for inner in value:
            yield from _walk_keys(inner)


def _mentions(text: str, term: str) -> bool:
    return bool(
        re.search(rf"(?<![\w-]){re.escape(term)}(?![\w-])", text, re.IGNORECASE)
    )


def guard(
    output: Mapping[str, Any], *, private_terms: Iterable[str] = (), report: str = ""
) -> dict[str, Any]:
    """Check the output before it is written. A violation is a defect of the audit:
    rewrite and run the guard again.

    - `rated`: the module owns no area and rates nothing, so a finding, an area
      entry, a coverage entry or a severity or verdict anywhere in it is refused.
    - `private-term`: a query, a source quote or summary, or the report carries a term the caller names
      as private to the audited repo (its name or owner): the queries go to a
      public service.
    """
    violations: list[dict[str, str]] = []
    for field in ("findings", "areas", "coverage"):
        if output.get(field):
            violations.append(
                {
                    "kind": "rated",
                    "detail": f"the module owns no area; `{field}` is not empty",
                }
            )
    for key in sorted(set(_walk_keys(output)) & RATING_KEYS):
        violations.append({"kind": "rated", "detail": f"`{key}` rates something"})
    terms = [t for t in private_terms if isinstance(t, str) and t.strip()]
    sent = [str(q.get("text", "")) for q in output.get("queries") or []] + [
        str(q.get("alternative") or "") for q in output.get("queries") or []
    ]
    quoted = [
        str(s.get(field) or "")
        for s in output.get("sources") or []
        for field in ("quote", "summary")
    ]
    for term in terms:
        if any(_mentions(text, term) for text in sent):
            violations.append(
                {"kind": "private-term", "detail": "a query names a private term"}
            )
        if any(_mentions(text, term) for text in quoted):
            violations.append(
                {
                    "kind": "private-term",
                    "detail": "a source quote or summary names a private term",
                }
            )
        if report and _mentions(report, term):
            violations.append(
                {"kind": "private-term", "detail": "the report names a private term"}
            )
    return {"ok": not violations, "violations": violations}


# ------------------------------------------------------------------------ CLI


def _load_json(path: str) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _message(err: Exception) -> str:
    # No path in the output: an OSError's filename is dropped.
    detail = err.strerror if isinstance(err, OSError) and err.strerror else str(err)
    return f"{type(err).__name__}: {detail}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    gate = sub.add_parser("gate", help="whether the module runs")
    gate.add_argument("--input", required=True)
    full = sub.add_parser("run", help="every row, the sources and the evidence")
    full.add_argument("--input", required=True)
    chk = sub.add_parser("guard", help="the output guard")
    chk.add_argument("--output", required=True)
    chk.add_argument("--report")
    chk.add_argument("--private-terms", help="JSON list of terms private to the repo")
    args = parser.parse_args(argv)
    try:
        if args.command == "gate":
            request = _load_json(args.input)
            row = gate_row(Selection.from_dict(request.get("selection") or {}))
            out: dict[str, Any] = {
                "ran": row.status == PASS,
                "run_state": run_state([row]),
                "check": row.as_dict(),
            }
        elif args.command == "run":
            out = run(_load_json(args.input))
        else:
            out = guard(
                _load_json(args.output),
                private_terms=_load_json(args.private_terms)
                if args.private_terms
                else (),
                report=Path(args.report).read_text(encoding="utf-8")
                if args.report
                else "",
            )
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as err:
        # Unreadable input is an error, never a pass.
        out = {"run_state": "failed", "ok": False, "error": _message(err)}
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
