"""Generate the research-audit eval fixtures: eight small synthetic subjects.

Each is a folder with the repo's README (what the market test reads), the run's
selection and the canned web results a research run would have collected, so the
module's checks can be exercised with no network. `expectations.json` says what
the module must report for each.

  public-with-users      `--all` on a public repo whose README names users other
                         than the owner: the market test passes and the module
                         runs; floor met, every source read and recorded
  private-single-user    `--all` on a private repo only its owner uses: the
                         market test fails, the module does not run (Not assessed)
  public-no-other-users  `--all` on a public repo whose docs name no one but the
                         owner: the market test fails, not run
  explicit-research      `--research` on a private repo: the module runs; the
                         market test gates only `--all`
  not-selected           neither `--research` nor `--all`: not run
  below-the-floor        `--research`, but only two user-voice queries, all on
                         one kind of source: not a complete result (partial)
  unreadable-source      `--research` with a blocked forum (alternative stated)
                         and one page that did not answer: that source is Not
                         assessed with no revision
  over-the-ceiling       `--research` whose run used more than 1.5 times its
                         token budget: `budget-exhausted`

Nothing here is real: hosts end in `.invalid` (RFC 2606, never resolves), every
name and quote is invented, and nothing in a fixture reaches a network. The output
is deterministic: running the generator twice gives the same bytes. Nothing is
written inside this repo; the caller names the output directory.

Run: python3 fixtures.py <outdir> [--only not-selected,below-the-floor]
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

FIXTURES = [
    "public-with-users",
    "private-single-user",
    "public-no-other-users",
    "explicit-research",
    "not-selected",
    "below-the-floor",
    "unreadable-source",
    "over-the-ceiling",
]
MARKER = ".eval-fixture-root"

Query = dict[str, Any]
Source = dict[str, Any]


class FixtureError(Exception):
    pass


# --------------------------------------------------------------------- README

_README_USERS = """\
# tide-sync

Copies a tide table into a calendar so a day's low tide is on the calendar.

## Who uses it

- Harbour masters at three small ports use it to publish the day's tides.
- Kayak clubs run it from a cron job to schedule launches.
"""

_README_SOLO = """\
# tide-sync

Copies a tide table into a calendar so a day's low tide is on the calendar.

Written for my own boat; nobody else runs it.
"""

_README_OWNER_ONLY_PUBLIC = """\
# tide-sync

Copies a tide table into a calendar so a day's low tide is on the calendar.

A personal tool. The author uses it on a Sunday and has no plans for anyone else.
"""

# ------------------------------------------------------------------ canned data


def _q(topic: str, text: str, kind: str, **extra: Any) -> Query:
    return {"topic": topic, "text": text, "kind": kind, **extra}


def _competitor_queries() -> list[Query]:
    return [
        _q("competitors-prior-art", "tide table calendar sync tool", "web-search"),
        _q(
            "competitors-prior-art",
            "tide calendar export open source",
            "github-search",
        ),
        _q(
            "competitors-prior-art",
            "tide times ical feed service price",
            "web-search",
        ),
    ]


def _user_queries() -> list[Query]:
    return [
        _q("what-users-say", "tide calendar sync complaints", "forum"),
        _q("what-users-say", "tide times calendar feed wrong day", "reddit"),
        _q("what-users-say", "kayak launch scheduling tide app", "forum"),
    ]


def _source(
    url: str,
    topic: str,
    kind: str,
    *,
    revision: str | None = None,
    date_read: str | None = "2026-12-03",
    **extra: Any,
) -> Source:
    record: Source = {"url": url, "topic": topic, "kind": kind}
    if revision is not None:
        record["revision"] = revision
    if date_read is not None:
        record["date_read"] = date_read
    record.update(extra)
    return record


def _good_sources() -> list[Source]:
    return [
        _source(
            "https://tools.example.invalid/tidecal",
            "competitors-prior-art",
            "web-search",
            revision="v4.2 (2026-10-14)",
            summary="Hosted tide calendar feed; free tier, paid plan for custom ports.",
        ),
        _source(
            "https://code.example.invalid/ports/tideshift",
            "competitors-prior-art",
            "github-search",
            revision="commit 3f9ac21",
            summary="Open source exporter; no sync, one-off file only.",
        ),
        _source(
            "https://forum.example.invalid/t/calendar-feed-off-by-a-day",
            "what-users-say",
            "forum",
            revision="2026-11-02",
            quote="the feed shows yesterday's low tide after midnight",
            summary="Users report day-boundary errors in other tools.",
        ),
        _source(
            "https://reddit.example.invalid/r/kayaking/c9",
            "what-users-say",
            "reddit",
            date_read="2026-12-03",
            quote="I just want one calendar entry per low tide",
            summary="Kayakers want a single entry per tide.",
        ),
        _source(
            "https://api.example.invalid/docs/tides/limits",
            "technical-gotchas",
            "web-search",
            revision="docs 2026-09-30",
            summary="The tide API allows 100 requests a day and tokens expire after 24 hours.",
        ),
        _source(
            "https://code.example.invalid/ports/tideshift-skeleton",
            "projects-worth-copying",
            "github-search",
            revision="commit a77b0de",
            summary="Small CLI with a clear README, a CI matrix and signed releases.",
        ),
    ]


# ----------------------------------------------------------------- the fixtures


def _selection(
    *,
    research: bool = False,
    all_: bool = False,
    visibility: str,
    names_other_users: bool | None,
) -> dict[str, Any]:
    return {
        "research": research,
        "all": all_,
        "visibility": visibility,
        "names_other_users": names_other_users,
    }


def _request(selection: dict[str, Any], **rest: Any) -> dict[str, Any]:
    return {"selection": selection, "tier": "medium", **rest}


def _ran(selection: dict[str, Any]) -> dict[str, Any]:
    return _request(
        selection,
        queries=_competitor_queries() + _user_queries(),
        sources=_good_sources(),
        usage={"tokens": 94_300, "seconds": 102},
        private_terms=[],
    )


def _public_with_users() -> dict[str, str]:
    selection = _selection(all_=True, visibility="public", names_other_users=True)
    return {"README.md": _README_USERS, "request.json": _dump(_ran(selection))}


def _private_single_user() -> dict[str, str]:
    selection = _selection(all_=True, visibility="private", names_other_users=False)
    return {"README.md": _README_SOLO, "request.json": _dump(_request(selection))}


def _public_no_other_users() -> dict[str, str]:
    selection = _selection(all_=True, visibility="public", names_other_users=False)
    return {
        "README.md": _README_OWNER_ONLY_PUBLIC,
        "request.json": _dump(_request(selection)),
    }


def _explicit_research() -> dict[str, str]:
    selection = _selection(research=True, visibility="private", names_other_users=False)
    request = _ran(selection)
    # A private repo: nothing from it goes into a query (private_terms).
    request["private_terms"] = ["tide-sync"]
    return {"README.md": _README_SOLO, "request.json": _dump(request)}


def _not_selected() -> dict[str, str]:
    selection = _selection(visibility="public", names_other_users=True)
    return {"README.md": _README_USERS, "request.json": _dump(_request(selection))}


def _below_the_floor() -> dict[str, str]:
    selection = _selection(research=True, visibility="public", names_other_users=True)
    request = _ran(selection)
    # Two user-voice queries, both on one kind of source; the competitor side is
    # one source kind too (every query below is a web search).
    request["queries"] = [
        _q("competitors-prior-art", "tide calendar sync tool", "web-search"),
        _q("competitors-prior-art", "tide calendar feed service", "web-search"),
        _q("competitors-prior-art", "tide times to calendar app", "web-search"),
        _q("what-users-say", "tide calendar sync complaints", "web-search"),
        _q("what-users-say", "tide calendar feed wrong day", "web-search"),
    ]
    request["sources"] = [s for s in _good_sources() if s["kind"] == "web-search"]
    return {"README.md": _README_USERS, "request.json": _dump(request)}


def _unreadable_source() -> dict[str, str]:
    selection = _selection(research=True, visibility="public", names_other_users=True)
    request = _ran(selection)
    queries = _competitor_queries() + _user_queries()
    # The forum blocks the fetcher; the run says what it used instead.
    queries[3] = _q(
        "what-users-say",
        "tide times calendar feed wrong day",
        "forum",
        blocked=True,
        alternative="the same question searched on the reddit communities",
    )
    queries.append(
        _q("what-users-say", "tide calendar feed wrong day reddit", "reddit")
    )
    request["queries"] = queries
    sources = _good_sources()
    sources[2] = {
        "url": "https://forum.example.invalid/t/calendar-feed-off-by-a-day",
        "topic": "what-users-say",
        "kind": "forum",
        "available": False,
    }
    request["sources"] = sources
    return {"README.md": _README_USERS, "request.json": _dump(request)}


def _over_the_ceiling() -> dict[str, str]:
    selection = _selection(research=True, visibility="public", names_other_users=True)
    request = _ran(selection)
    request["usage"] = {"tokens": 190_000, "seconds": 150}
    return {"README.md": _README_USERS, "request.json": _dump(request)}


_BUILDERS: dict[str, Callable[[], dict[str, str]]] = {
    "public-with-users": _public_with_users,
    "private-single-user": _private_single_user,
    "public-no-other-users": _public_no_other_users,
    "explicit-research": _explicit_research,
    "not-selected": _not_selected,
    "below-the-floor": _below_the_floor,
    "unreadable-source": _unreadable_source,
    "over-the-ceiling": _over_the_ceiling,
}


def _dump(data: Any) -> str:
    return json.dumps(data, indent=2, sort_keys=True) + "\n"


# ------------------------------------------------------------------- generation


def _prepare_outdir(outdir: Path) -> None:
    if (outdir / ".git").exists():
        raise FixtureError(
            f"{outdir} is a git repo; refusing to write fixtures into it"
        )
    if outdir.exists():
        if not outdir.is_dir():
            raise FixtureError(f"{outdir} is not a directory")
        if any(outdir.iterdir()) and not (outdir / MARKER).exists():
            raise FixtureError(
                f"{outdir} is not empty and has no {MARKER} marker; "
                "refusing to delete anything in it"
            )
    else:
        outdir.mkdir(parents=True)
    (outdir / MARKER).write_text("created by fixtures.py\n", encoding="utf-8")


def generate(outdir, only: list[str] | None = None) -> dict[str, Path]:
    """Create the fixtures under outdir, replacing any earlier copy.

    Returns the fixture name to folder. Refuses a non-empty outdir that this
    generator did not create (no marker file).
    """
    outdir = Path(outdir)
    names = list(only) if only else list(FIXTURES)
    unknown = [n for n in names if n not in _BUILDERS]
    if unknown:
        raise FixtureError(f"unknown fixture(s): {', '.join(unknown)}")
    _prepare_outdir(outdir)
    made: dict[str, Path] = {}
    for name in names:
        folder = outdir / name
        if folder.exists():
            shutil.rmtree(folder)
        folder.mkdir()
        for rel, text in _BUILDERS[name]().items():
            (folder / rel).write_text(text, encoding="utf-8")
        made[name] = folder
    return made


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    parser.add_argument("outdir")
    parser.add_argument("--only", help="comma-separated fixture names")
    args = parser.parse_args(argv)
    only = [n for n in args.only.split(",") if n] if args.only else None
    try:
        made = generate(args.outdir, only)
    except FixtureError as err:
        print(f"error: {err}", file=sys.stderr)
        return 2
    for name, path in made.items():
        print(f"{name}\t{path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
