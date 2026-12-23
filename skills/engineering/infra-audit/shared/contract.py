"""Closed, strict input-document helpers the audit modules share.

Standard library only; no import of a sibling helper. The `checks.py` of the
modules that read such a document (`infra-audit` and `test-audit` today) loads this
with its own `load_helper("contract.py")`, by path from ${CLAUDE_SKILL_DIR}/shared,
never with `import`.

A module that reads a JSON document the model hands in (recordings, features,
conditions, run results) reads it as a closed contract:

- Every level has an exact key set (`closed`). A missing key and an unknown key are
  both refused and both named.
- Every key is present. "Optional" means the value is `null`, never that the key is
  left out (`optional`). After `closed`, read a key with `raw[k]`: a `.get` cannot
  tell absent from misspelt from null, which is how a typo became the benign case.
- A key given twice is refused (`load_input`): `json.loads` keeps the last of two
  equal keys and drops the first.
- Every value is of its type and range: `text`, `flag`, `iso_date`, `ref`, `count`,
  `seed`, `listed`, `once`. Each raises `BadInput`.

The author of a document is honest but sloppy. These helpers defend against an
omission, a typo, a default, the wrong type, a contradiction and an out-of-range
value. They do not defend against fabrication: a false date, an item left out of a
list, a made-up `path:line`.

A CLI turns a refused document into an error row, never a pass: `INPUT_ERRORS` is the
exceptions to catch around reading and checking one, and `error_message` words one
without a path in it.

A module keeps what is its own: its key sets, its cross-field rules, its reason
grammar and its result class.
"""

from __future__ import annotations

import datetime as dt
import json
import re
from collections.abc import Callable, Iterable, Mapping
from pathlib import Path
from typing import Any, TypeVar

T = TypeVar("T")


class BadInput(ValueError):
    """An input document of the wrong shape or with a bad value."""


# Control characters and the Unicode line and paragraph separators: no string is
# more than one line.
_CONTROL = re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029]")
# `[0-9]`, not `\d`: `\d` also matches digits of other scripts.
_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
# path ":" line [ ":" column ]; the path may start with a drive ("C:\", "C:/") and
# otherwise holds no ":", no control character and no space at either end.
_REF = re.compile(
    r"(?:[A-Za-z]:(?=[\\/]))?[^:\s\x00-\x1f](?:[^:\x00-\x1f]*[^:\s\x00-\x1f])?"
    r":[1-9][0-9]*(?::[1-9][0-9]*)?"
)
# A SHA-1 commit is 40 digits, a SHA-256 one 64.
_SEED = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")

# What a CLI catches around reading and checking an input document, so that
# unreadable input is an error row and never a crash or a pass.
INPUT_ERRORS: tuple[type[Exception], ...] = (
    OSError,
    ValueError,  # BadInput, bad JSON, a duplicate key
    KeyError,
    TypeError,
    AttributeError,
    AssertionError,  # a row function reached a state no rule handles
    RecursionError,  # input nested too deep to parse
)


def closed(raw: Any, what: str, keys: frozenset[str]) -> Mapping[str, Any]:
    """`raw` if it is an object with exactly `keys`; else BadInput naming both the
    missing and the unknown ones."""
    if not isinstance(raw, Mapping):
        raise BadInput(f"{what} is an object")
    missing = sorted(keys - set(raw))
    unknown = sorted((k for k in raw if k not in keys), key=str)
    if missing or unknown:
        raise BadInput(f"{what}: missing {missing}, unknown {unknown}")
    return raw


def optional(parse: Callable[[Any, str], T], raw: Any, what: str) -> T | None:
    """`parse(raw, what)`, or None for a `null`."""
    return None if raw is None else parse(raw, what)


def text(raw: Any, what: str) -> str:
    """A non-empty one-line string with no space at either end and no control
    character (a tab, a newline, U+2028 and U+2029 included)."""
    if (
        not isinstance(raw, str)
        or not raw
        or raw != raw.strip()
        or _CONTROL.search(raw)
    ):
        raise BadInput(
            f"{what} is a non-empty string with no space at either end and no "
            "control character"
        )
    return raw


def flag(raw: Any, what: str) -> bool:
    """A JSON `true` or `false`; a 0, 1 or string is refused."""
    if not isinstance(raw, bool):
        raise BadInput(f"{what} is true or false")
    return raw


def iso_date(raw: Any, what: str) -> dt.date:
    """An ISO `YYYY-MM-DD` date written in ASCII digits and a real calendar day."""
    if not isinstance(raw, str) or not _ISO_DATE.fullmatch(raw):
        raise BadInput(f"{what} is an ISO date (YYYY-MM-DD)")
    try:
        return dt.date.fromisoformat(raw)
    except ValueError:
        raise BadInput(f"{what} {raw!r} is not a date") from None


def ref(raw: Any, what: str) -> str:
    """A `path:line` or `path:line:column` reference such as tests/t.py:12.

    The path may start with a drive ("C:\\", "C:/") and otherwise holds no ":", no
    control character and no space at either end; line and column are positive
    integers with no sign or leading zero. The column is kept as given; nothing
    reads it."""
    value = text(raw, what)
    if not _REF.fullmatch(value):
        raise BadInput(f"{what} is a file:line reference such as tests/t.py:12")
    return value


def count(raw: Any, what: str, *, minimum: int) -> int:
    """An integer of at least `minimum`; a bool is not an integer here."""
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < minimum:
        raise BadInput(f"{what} is an integer of at least {minimum}")
    return raw


def seed(raw: Any) -> str:
    """A sampling seed that is the subject commit's full SHA: 40 (SHA-1) or 64
    (SHA-256) lowercase hexadecimal digits. The SHA is fixed before any result
    exists, so nobody picks a seed after seeing which items it selects."""
    if not isinstance(raw, str) or not _SEED.fullmatch(raw):
        raise BadInput(
            "seed is the subject commit's full SHA: 40 (SHA-1) or 64 (SHA-256) "
            "lowercase hexadecimal digits"
        )
    return raw


def listed(raw: Any, what: str) -> list[Any]:
    """`raw` if it is a list."""
    if not isinstance(raw, list):
        raise BadInput(f"{what} is a list")
    return raw


def once(names: Iterable[str], what: str) -> None:
    """Refuse a name that appears twice."""
    seen = list(names)
    if len(set(seen)) != len(seen):
        raise BadInput(f"{what} is listed twice")


def once_each(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """A `json.loads` `object_pairs_hook` that refuses a key given twice."""
    keys = [k for k, _ in pairs]
    if len(set(keys)) != len(keys):
        dup = sorted({k for k in keys if keys.count(k) > 1})
        raise BadInput(f"a key is given twice: {dup}")
    return dict(pairs)


def load_input(path: str | Path) -> Any:
    """An input document read as JSON, a key given twice at any level refused."""
    return json.loads(
        Path(path).read_text(encoding="utf-8"), object_pairs_hook=once_each
    )


def error_message(err: Exception) -> str:
    """`Type: detail` for an error row. No path in it: an OSError's filename is
    dropped."""
    detail = err.strerror if isinstance(err, OSError) and err.strerror else str(err)
    return f"{type(err).__name__}: {detail}"
