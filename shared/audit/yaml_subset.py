"""Minimal YAML-subset parser for GitHub Actions workflow files.

Standard library only. Parses the subset the fleet's workflow files use and
refuses everything else with a reason, so a caller never mistakes a guess for a
parse. `parse` never raises: it returns `Parsed` (with `.value`) or `NotParsed`
(with `.reason`, no `.value`), so treating a refusal as a success fails loudly
instead of reading an empty tree. On `NotParsed`, read the file yourself.

Supported: block maps and sequences (including a sequence at the same indent as
its parent key, and `- key: value` compact maps), plain, single- and
double-quoted scalars (multi-line ones are folded), block scalars (`|` and `>`
with `-`, `+` and an explicit indentation digit), flow sequences and flow maps
(nested, multi-line), comments, and one leading `---`.

Values:
- Every scalar is a string. There is no `on`/`yes`/`no`/number/`null`
  coercion: `on: push` has the key "on", and `x: null` is the string "null".
- An empty value (`key:` with nothing after it, a bare `-` item, a flow map key
  with no value) is None. A quoted `""` is the empty string "".
- Maps are dicts, sequences are lists. A duplicate key is "not parsed", since a
  dict would silently keep only one.

Anchors, aliases and `<<` merge keys are read only when the caller opts in with
`parse(text, anchors=True)` (the Compose Specification supports them: its
"fragments"; a consumer that does not, such as a Dependabot config, stays on the
default and gets "not parsed"). Opted in, they are read strictly: an anchor is a
`&name` before a whole value (a scalar, a block or a block scalar) and an alias a
`*name` that is the whole value, defined earlier and never inside itself; a flow
collection, a key, a second anchor on one value, a name defined twice, an undefined
alias and an alias expansion past 100,000 nodes are "not parsed". `<<` is a merge
key when unquoted: its value is an alias, a flow list of aliases, or a mapping or
a list of mappings; explicit keys win over merged ones and an earlier merged
mapping wins over a later one; a second `<<` in one mapping is a duplicate key.

Not parsed (with a reason): anchors, aliases and `<<` merge keys (unless the caller
passed `anchors=True`, above), tags, a second document or `...`,
directives, `? ` complex keys, indentation with a tab character (a line whose
first non-space character is a tab, block scalar content included), a plain
scalar containing `: ` (invalid YAML), a flow single-pair map (`[a: b]`), a flow
indicator inside a plain flow scalar (`[${{ x }}]`; quote it), a document that
is not a block map or sequence, and any malformed input.

Import: from yaml_subset import parse, Parsed, NotParsed
"""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass
from typing import Any, ClassVar, Union


@dataclass(frozen=True)
class Parsed:
    """The text is inside the subset; `value` is the whole tree."""

    value: Any
    ok: ClassVar[bool] = True


@dataclass(frozen=True)
class NotParsed:
    """The text is outside the subset or malformed. There is no `value`."""

    reason: str
    ok: ClassVar[bool] = False


ParseResult = Union[Parsed, NotParsed]


class _NotParsed(Exception):
    pass


class _Incomplete(Exception):
    """A quoted scalar or flow collection ran past the end of the text."""


_ESCAPES = {
    "0": "\0",
    "a": "\a",
    "b": "\b",
    "t": "\t",
    "\t": "\t",
    "n": "\n",
    "v": "\v",
    "f": "\f",
    "r": "\r",
    "e": "\x1b",
    " ": " ",
    '"': '"',
    "/": "/",
    "\\": "\\",
    "N": "\x85",
    "_": "\xa0",
    "L": " ",
    "P": " ",
}
_HEX_WIDTH = {"x": 2, "u": 4, "U": 8}
_FLOW_INDICATORS = ",[]{}"
_BLOCK_HEADER = re.compile(r"([|>])(?:([1-9])([+-])?|([+-])([1-9])?)?(?:\s+#.*|\s*)")
_TRAILER = re.compile(r"(\s+#.*)?\s*")
_NODE_PROPERTY = re.compile(r"([&*])([^\s,\[\]{}]+)(?=\s|$)")
_ALIAS_LIST = re.compile(
    r"\[\s*\*[^\s,\[\]{}]+(?:\s*,\s*\*[^\s,\[\]{}]+)*\s*\]\s*(?:#.*)?"
)
_ALIAS_BUDGET = 100_000


def _indent_of(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _is_blank(line: str) -> bool:
    return line.strip() == ""


def _is_seq_item(text: str) -> bool:
    return text == "-" or text.startswith("- ")


def _unsupported(text: str) -> str | None:
    """Reason for a leading character the subset does not support, else None."""
    c = text[0]
    if c == "&":
        return "anchor (&) is outside the supported subset"
    if c == "*":
        return "alias (*) is outside the supported subset"
    if c == "!":
        return "tag (!) is outside the supported subset"
    if c == "?" and (len(text) == 1 or text[1] == " "):
        return "complex key (?) is outside the supported subset"
    if c in "@`%":
        return f"reserved indicator {c!r} at the start of a value"
    return None


def _read_quoted(s: str, i: int) -> tuple[str, int]:
    """Read the quoted scalar opening at s[i]; return (value, index after it)."""
    q = s[i]
    i += 1
    n = len(s)
    out: list[str] = []
    keep = 0  # out[:keep] came from escapes and must not be trimmed at a fold
    while i < n:
        ch = s[i]
        if ch == q:
            if q == "'" and i + 1 < n and s[i + 1] == "'":
                out.append("'")
                i += 2
                continue
            return "".join(out), i + 1
        if ch == "\\" and q == '"':
            if i + 1 >= n:
                raise _Incomplete
            e = s[i + 1]
            if e == "\n":
                i += 2
                while i < n and s[i] in " \t":
                    i += 1
                continue
            if e in _ESCAPES:
                out.append(_ESCAPES[e])
                i += 2
            elif e in _HEX_WIDTH:
                width = _HEX_WIDTH[e]
                digits = s[i + 2 : i + 2 + width]
                if len(digits) < width or not re.fullmatch(r"[0-9a-fA-F]+", digits):
                    raise _NotParsed(f"invalid \\{e} escape in a quoted scalar")
                try:
                    out.append(chr(int(digits, 16)))
                except (ValueError, OverflowError):
                    raise _NotParsed(f"invalid \\{e} escape in a quoted scalar")
                i += 2 + width
            else:
                raise _NotParsed(f"unknown escape \\{e} in a quoted scalar")
            keep = len(out)
            continue
        if ch == "\n":
            while len(out) > keep and out[-1] in " \t":
                out.pop()
            newlines = 0
            while i < n and s[i] in " \t\n":
                if s[i] == "\n":
                    newlines += 1
                i += 1
            if i >= n:
                raise _Incomplete
            out.append(" " if newlines == 1 else "\n" * (newlines - 1))
            keep = len(out)
            continue
        out.append(ch)
        i += 1
    raise _Incomplete


def _flow_skip(s: str, i: int) -> int:
    """Skip whitespace, newlines and comments inside a flow collection."""
    n = len(s)
    while i < n:
        if s[i] in " \t\n":
            i += 1
        elif s[i] == "#" and i > 0 and s[i - 1] in " \t\n":
            while i < n and s[i] != "\n":
                i += 1
        else:
            break
    return i


def _flow_plain(s: str, i: int) -> tuple[str, int]:
    n = len(s)
    reason = _unsupported(s[i])
    if reason:
        raise _NotParsed(reason)
    if s[i] in "-?:" and (i + 1 >= n or s[i + 1] in " \t\n" + _FLOW_INDICATORS):
        raise _NotParsed(f"unexpected {s[i]!r} in a flow collection")
    j = i
    while j < n:
        ch = s[j]
        if ch in _FLOW_INDICATORS:
            if ch in "[{" and j > i:
                raise _NotParsed(
                    "flow indicator inside a plain scalar in a flow collection "
                    "(quote the scalar)"
                )
            break
        if ch == ":" and (j + 1 >= n or s[j + 1] in " \t\n" + _FLOW_INDICATORS):
            break
        if ch == "#" and j > i and s[j - 1] in " \t\n":
            break
        j += 1
    if j >= n:
        raise _Incomplete
    raw = s[i:j].strip()
    if not raw:
        raise _NotParsed(f"unexpected {s[j]!r} in a flow collection")
    return " ".join(part.strip() for part in raw.split("\n")), j


def _flow_node(s: str, i: int) -> tuple[Any, int]:
    c = s[i]
    if c == "[":
        return _flow_seq(s, i + 1)
    if c == "{":
        return _flow_map(s, i + 1)
    if c in "\"'":
        return _read_quoted(s, i)
    return _flow_plain(s, i)


def _flow_seq(s: str, i: int) -> tuple[list[Any], int]:
    items: list[Any] = []
    while True:
        i = _flow_skip(s, i)
        if i >= len(s):
            raise _Incomplete
        if s[i] == "]":
            return items, i + 1
        value, i = _flow_node(s, i)
        items.append(value)
        i = _flow_skip(s, i)
        if i >= len(s):
            raise _Incomplete
        if s[i] == ":":
            raise _NotParsed("single-pair map in a flow sequence")
        if s[i] == ",":
            i += 1
        elif s[i] != "]":
            raise _NotParsed(f"expected ',' or ']' in a flow sequence, got {s[i]!r}")


def _flow_map(s: str, i: int) -> tuple[dict[str, Any], int]:
    out: dict[str, Any] = {}
    while True:
        i = _flow_skip(s, i)
        if i >= len(s):
            raise _Incomplete
        if s[i] == "}":
            return out, i + 1
        if s[i] in "[{":
            raise _NotParsed("a flow collection used as a flow map key")
        key, i = _flow_node(s, i)
        i = _flow_skip(s, i)
        if i >= len(s):
            raise _Incomplete
        value: Any = None
        if s[i] == ":":
            i = _flow_skip(s, i + 1)
            if i >= len(s):
                raise _Incomplete
            if s[i] not in ",}":
                value, i = _flow_node(s, i)
                i = _flow_skip(s, i)
                if i >= len(s):
                    raise _Incomplete
        if key in out:
            raise _NotParsed(f"duplicate key {key!r} in a flow map")
        out[key] = value
        if s[i] == ",":
            i += 1
        elif s[i] != "}":
            raise _NotParsed(f"expected ',' or '}}' in a flow map, got {s[i]!r}")


def _split_key(text: str) -> tuple[str, str] | None:
    """Split `key: rest` into (key, rest); None when text is not a map entry."""
    c = text[0]
    if c in "\"'":
        try:
            key, end = _read_quoted(text, 0)
        except _Incomplete:
            return None
        end = len(text) - len(text[end:].lstrip(" "))
        if text[end : end + 1] == ":" and text[end + 1 : end + 2] in ("", " "):
            return key, text[end + 1 :]
        return None
    if c in "&*!|>[{@`%#" or _unsupported(text):
        return None
    for i, ch in enumerate(text):
        if ch == "#" and i > 0 and text[i - 1] in " \t":
            return None
        if ch == ":" and text[i + 1 : i + 2] in ("", " "):
            key = text[:i].rstrip()
            return (key, text[i + 1 :]) if key else None
    return None


def _size(node: Any) -> int:
    """Nodes in a tree (a scalar is one), without recursion."""
    count, todo = 0, [node]
    while todo:
        item = todo.pop()
        count += 1
        if isinstance(item, dict):
            todo.extend(item.values())
        elif isinstance(item, list):
            todo.extend(item)
    return count


class _Parser:
    def __init__(self, text: str, anchors: bool = False) -> None:
        self.anchors = anchors
        self.defined: dict[str, Any] = {}
        self.budget = _ALIAS_BUDGET
        self.raw = re.split(r"\r\n|\n|\r", text)
        self.final_newline = text.endswith(("\n", "\r"))
        if self.raw[-1] == "":  # the final newline ends a line, it does not add one
            self.raw.pop()
        self.pos = 0

    def fail(self, message: str, pos: int | None = None) -> _NotParsed:
        line = (self.pos if pos is None else pos) + 1
        return _NotParsed(f"line {line}: {message}")

    def document(self) -> Any:
        raw = self.raw
        for i, line in enumerate(raw):
            if re.match(r"\s*\t", line) and not _is_blank(line):
                raise self.fail("tab character in indentation", i)
            if line.startswith("%"):
                raise self.fail("directive (%) is outside the supported subset", i)
        first = next(
            (
                i
                for i, line in enumerate(raw)
                if not _is_blank(line) and not line.lstrip().startswith("#")
            ),
            None,
        )
        if first is None:
            return None
        if re.match(r"---(\s|$)", raw[first]):
            if not re.fullmatch(r"---(\s+#.*|\s*)", raw[first]):
                raise self.fail("content after the --- marker", first)
            raw[first] = ""
        for i, line in enumerate(raw):
            if re.match(r"(---|\.\.\.)(\s|$)", line):
                raise self.fail(
                    "multiple documents or a document end marker are outside "
                    "the supported subset",
                    i,
                )
        self.skip_insignificant()
        if self.pos >= len(raw):
            return None
        value = self.parse_block(_indent_of(raw[self.pos]))
        self.skip_insignificant()
        if self.pos < len(raw):
            raise self.fail("unexpected content (inconsistent indentation)")
        return value

    def skip_insignificant(self) -> None:
        raw = self.raw
        while self.pos < len(raw):
            line = raw[self.pos].lstrip(" ")
            if line == "" or line.startswith("#") or _is_blank(line):
                self.pos += 1
            else:
                break

    def parse_block(self, indent: int) -> Any:
        text = self.raw[self.pos][indent:]
        if _is_seq_item(text):
            return self.parse_seq(indent)
        return self.parse_map(indent)

    def parse_map(self, indent: int) -> dict[str, Any]:
        result: dict[str, Any] = {}
        merged: list[dict[str, Any]] = []
        self.map_entries(indent, result, merged, set())
        for source in merged:  # explicit keys win, then the earlier mapping
            for key, value in source.items():
                result.setdefault(key, value)
        return result

    def alias(self, name: str) -> Any:
        if name not in self.defined:
            raise self.fail(f"alias *{name} has no anchor before it")
        node = self.defined[name]
        self.budget -= _size(node)
        if self.budget < 0:
            raise self.fail("alias expansion is too large")
        return copy.deepcopy(node)

    def merge_value(self, indent: int, rest: str) -> list[dict[str, Any]]:
        """The mappings a `<<` entry merges: `rest` is what follows `<<:`."""
        stripped = rest.strip()
        if _ALIAS_LIST.fullmatch(stripped):
            value: Any = [
                self.alias(name) for name in re.findall(r"\*([^\s,\[\]{}]+)", stripped)
            ]
            self.pos += 1
        else:
            value = self.parse_value(indent, rest)
        items = value if isinstance(value, list) else [value]
        if not items or not all(isinstance(i, dict) for i in items):
            raise self.fail("merge key (<<) needs a mapping or a list of mappings")
        return items

    def node_property(self, parent_indent: int, rest: str, seq_item: bool) -> Any:
        """A value that starts with `&anchor` or is a `*alias`."""
        m = _NODE_PROPERTY.match(rest)
        if not m:
            raise self.fail("invalid anchor or alias name")
        kind, name = m.groups()
        tail = rest[m.end() :].strip()
        if kind == "*":
            if tail and not tail.startswith("#"):
                raise self.fail("unexpected text after an alias")
            value = self.alias(name)
            self.pos += 1
            return value
        if name in self.defined:
            raise self.fail(f"anchor &{name} is defined twice")
        if tail[:1] in ("&", "*"):
            raise self.fail("more than one anchor or an alias after an anchor")
        value = self.parse_value(parent_indent, tail, seq_item)
        self.defined[name] = value  # after the value, so it never contains itself
        return value

    def map_entries(
        self,
        indent: int,
        result: dict[str, Any],
        merged: list[dict[str, Any]],
        seen: set[str],
    ) -> dict[str, Any]:
        while True:
            self.skip_insignificant()
            if self.pos >= len(self.raw):
                return result
            line = self.raw[self.pos]
            ind = _indent_of(line)
            if ind < indent:
                return result
            if ind > indent:
                raise self.fail("unexpected indentation")
            text = line[indent:]
            if _is_seq_item(text):
                raise self.fail("sequence item where a map key was expected")
            reason = _unsupported(text)
            if reason:
                raise self.fail(reason)
            split = _split_key(text)
            if split is None:
                raise self.fail("expected a 'key: value' entry")
            key, rest = split
            if self.anchors and key == "<<" and text.startswith("<<"):
                if "<<" in seen:
                    raise self.fail("duplicate key '<<'")
                seen.add("<<")
                merged.extend(self.merge_value(indent, rest))
                continue
            if key in result:
                raise self.fail(f"duplicate key {key!r}")
            result[key] = self.parse_value(indent, rest)

    def parse_seq(self, indent: int) -> list[Any]:
        items: list[Any] = []
        while True:
            self.skip_insignificant()
            if self.pos >= len(self.raw):
                return items
            line = self.raw[self.pos]
            ind = _indent_of(line)
            if ind < indent:
                return items
            if ind > indent:
                raise self.fail("unexpected indentation")
            text = line[indent:]
            if not _is_seq_item(text):
                return items
            after = text[1:]
            inner = after.lstrip(" ")
            offset = indent + 1 + (len(after) - len(inner))
            if inner == "" or inner.startswith("#"):
                self.pos += 1
                items.append(self.parse_nested(indent, True))
            elif _is_seq_item(inner) or _split_key(inner) is not None:
                # `- key: value` / `- - x`: the item's own block starts mid-line
                self.raw[self.pos] = " " * offset + inner
                items.append(self.parse_block(offset))
            else:
                items.append(self.parse_value(indent, inner, True))

    def parse_nested(self, parent_indent: int, seq_item: bool) -> Any:
        """The value of an empty `key:` / `-`: a deeper block, or None."""
        self.skip_insignificant()
        if self.pos >= len(self.raw):
            return None
        line = self.raw[self.pos]
        ind = _indent_of(line)
        if ind > parent_indent:
            text = line[ind:]
            if (
                not _is_seq_item(text)
                and _unsupported(text) is None
                and _split_key(text) is None
            ):
                # a scalar or flow collection on the line after `key:`
                return self.parse_value(parent_indent, text, seq_item)
            return self.parse_block(ind)
        if ind == parent_indent and not seq_item and _is_seq_item(line[ind:]):
            return self.parse_seq(ind)
        return None

    def parse_value(self, parent_indent: int, rest: str, seq_item: bool = False) -> Any:
        rest = rest.strip()
        if rest == "" or rest.startswith("#"):
            self.pos += 1
            return self.parse_nested(parent_indent, seq_item)
        if self.anchors and rest[0] in "&*":
            return self.node_property(parent_indent, rest, seq_item)
        reason = _unsupported(rest)
        if reason:
            raise self.fail(reason)
        c = rest[0]
        if c in "|>":
            return self.parse_block_scalar(parent_indent, rest)
        if c in "\"'":
            return self.parse_quoted(rest)
        if c in "[{":
            return self.parse_flow(rest)
        if _is_seq_item(rest) or (c == ":" and rest[1:2] in ("", " ")):
            raise self.fail("block indicator inside a value")
        return self.parse_plain(parent_indent, rest)

    def parse_plain(self, parent_indent: int, rest: str) -> str:
        commented = re.search(r"\s#", rest)
        parts = [rest[: commented.start()].rstrip() if commented else rest]
        consumed = 1
        if not commented:
            blanks = 0
            j = self.pos + 1
            while j < len(self.raw):
                line = self.raw[j]
                if _is_blank(line):
                    blanks += 1
                    j += 1
                    continue
                if _indent_of(line) <= parent_indent or line.lstrip().startswith("#"):
                    break
                cont = line.strip()
                m = re.search(r"\s#", cont)
                parts.append(" " if blanks == 0 else "\n" * blanks)
                parts.append(cont[: m.start()].rstrip() if m else cont)
                consumed = j - self.pos + 1
                blanks = 0
                j += 1
                if m:
                    break
        value = "".join(parts)
        if re.search(r":(\s|$)", value):
            raise self.fail("': ' inside a plain scalar (invalid YAML; quote it)")
        self.pos += consumed
        return value

    def _read_across_lines(self, rest: str, read: Any) -> tuple[Any, str]:
        """Run `read(text)` on `rest`, appending following lines until it fits."""
        text = rest
        extra = 0
        while True:
            try:
                value, end = read(text)
            except _Incomplete:
                nxt = self.pos + 1 + extra
                if nxt >= len(self.raw):
                    raise self.fail("unterminated quoted scalar or flow collection")
                text += "\n" + self.raw[nxt]
                extra += 1
                continue
            except _NotParsed as e:
                raise self.fail(str(e))
            tail = text[end:]
            if "\n" in tail or not _TRAILER.fullmatch(tail):
                raise self.fail("unexpected text after the value")
            self.pos += 1 + extra
            return value, tail

    def parse_quoted(self, rest: str) -> str:
        return self._read_across_lines(rest, lambda t: _read_quoted(t, 0))[0]

    def parse_flow(self, rest: str) -> Any:
        return self._read_across_lines(rest, lambda t: _flow_node(t, 0))[0]

    def parse_block_scalar(self, parent_indent: int, header: str) -> str:
        m = _BLOCK_HEADER.fullmatch(header)
        if not m:
            raise self.fail("invalid block scalar header")
        folded = m.group(1) == ">"
        digit = m.group(2) or m.group(5)
        chomp = m.group(3) or m.group(4) or ""
        raw = self.raw
        start = self.pos + 1
        if digit:
            content = parent_indent + int(digit)
        else:
            content = next(
                (_indent_of(ln) for ln in raw[start:] if not _is_blank(ln)), 0
            )
            for k in range(start, len(raw)):
                if not _is_blank(raw[k]):
                    break
                if len(raw[k]) > content > parent_indent:
                    raise self.fail(
                        "leading blank line is indented more than the block "
                        "scalar's first content line",
                        k,
                    )
        indented = content > parent_indent
        lines: list[str] = []
        j = start
        while j < len(raw):
            ln = raw[j]
            if _is_blank(ln):
                # spaces past the content indent are content, not an empty line
                empty = not indented or len(ln) <= content
                lines.append("" if empty else ln[content:])
            elif indented and _indent_of(ln) >= content:
                lines.append(ln[content:])
            else:
                break
            j += 1
        self.pos = j
        trailing = 0
        while lines and lines[-1] == "":
            lines.pop()
            trailing += 1
        # line breaks after the last content line; the file's last line may have none
        unterminated = j >= len(raw) and not self.final_newline
        if not lines:
            breaks = max(trailing - unterminated, 0)
            return "\n" * breaks if chomp == "+" else ""
        breaks = trailing + (0 if unterminated else 1)
        body = _fold(lines) if folded else "\n".join(lines)
        if chomp == "-":
            return body
        if chomp == "+":
            return body + "\n" * breaks
        return body + "\n" if breaks else body


def _fold(lines: list[str]) -> str:
    """Fold a `>` scalar's lines: single breaks become spaces."""
    out = ""
    prev: str | None = None  # kind of the previous content line
    blanks = 0
    for line in lines:
        if line == "":
            blanks += 1
            continue
        kind = "more" if line[0] in " \t" else "text"
        if prev is None:
            out = "\n" * blanks + line
        elif prev == "text" and kind == "text":
            out += (" " if blanks == 0 else "\n" * blanks) + line
        else:
            out += "\n" * (blanks + 1) + line
        blanks = 0
        prev = kind
    return out


def parse(text: str, *, anchors: bool = False) -> ParseResult:
    """Parse workflow YAML text. Never raises; see the module docstring."""
    if not isinstance(text, str):
        return NotParsed("input is not text")
    text = text.removeprefix("\ufeff")
    try:
        return Parsed(_Parser(text, anchors).document())
    except _NotParsed as e:
        return NotParsed(str(e))
    except RecursionError:
        return NotParsed("nesting is too deep")
    except Exception as e:  # noqa: BLE001  a parser bug must read as "not parsed", never a crash
        return NotParsed(f"internal error: {type(e).__name__}: {e}")
