"""Deterministic checks of the arch-audit playbook.

Standard library only. Reads JSON, Markdown and source files the model hands it;
never runs the audited repo's code and writes nothing but its own standard output.
What a boundary, a layer or a failure path means is judged in playbook.md; the
rules that must not drift between runs are here:

- `parse_imports`, `find_cycles`: the Python import graph (nodes are files, edges
  are imports) and its cycles. A file that cannot be parsed, a language with no
  parser and an import that names more than one file are reported, never guessed.
- `render_svg`, `diagram_problems`: the diagram as inline SVG, generated from that
  graph and checked against it (extra and missing nodes and edges, wrong labels),
  with a safety check of the markup (an allow-list of tags, attributes and colour
  variables, no URL of any kind).
- `parse_log`, `change_coupling`: the co-change rule of #751 Q12-1 over `git log`
  output (window, thresholds, exclusions, the Not assessed floor, squash merges).
- `wrapper_layer_row`: a pass-through layer is a finding only when nothing
  justifies it.
- `decide`, `evaluate`: each check's status and reason, the run state, the area
  verdict and the coverage. An unknown check id or key is an error, never a default.
- `validate_finding`: the arch finding rules on top of the v2 schema. An import
  cycle or a co-change pair is a lead (Low) until a consequence is shown; a commit
  counts as one only as a full hash or one that resolves in the audited repo.
- `read_only_problems`, `report_problems`: the allow-list of commands the playbook
  may run (read-only on the audited repo, writes only to the scratch folder) and the
  string test for a report (no URL, no active HTML, the co-change statement).

Check status and run state use the audit vocabulary (shared/status.py, the
bundled shared/audit/status.py, loaded by `load_helper` from
${CLAUDE_SKILL_DIR}/shared, this folder's `shared/` when the variable is unset).
A missing helper stops the script naming it.

Run: python3 checks.py graph DIR LIST        # source files named in LIST -> graph
     python3 checks.py diagram GRAPH [--only PATH]... [--mermaid]  # graph -> SVG or Mermaid
     python3 checks.py diagram-check FULL SVG      # diagram vs the parsed graph
     python3 checks.py cochange LOG [--tracked LIST] [--generated GLOB]...
     python3 checks.py layers FILE          # wrapper layers JSON -> a check row
     python3 checks.py evaluate FILE        # check rows -> statuses, run state
     python3 checks.py findings FILE [--repo DIR]  # findings.json -> problems
     python3 checks.py report FILE          # Markdown report -> problems
     python3 checks.py commands FILE        # Markdown -> commands not allowed
`graph` and `cochange` print one JSON document with a `row` that `evaluate` takes
as it is; so does `layers`, from a JSON list of {"path", "forwards_only",
"recorded_decision", "implementations"}. `evaluate` reads {"checks": [{"check_id", "evidence", "defect",
"applicable"?, "missing"?, "short_history"?, "error"?}], "findings"?}. The last
five exit 1 when they list a problem.
"""

from __future__ import annotations

import argparse
import ast
import fnmatch
import html
import importlib.util
import json
import os
import re
import shlex
import subprocess
import sys
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from html.parser import HTMLParser
from importlib.machinery import SourceFileLoader
from pathlib import Path, PurePosixPath
from types import ModuleType
from typing import Any, NamedTuple, cast

DOMAIN = "arch"
AREA = "architecture"

# Every check id a run may report, with what a repo must have for it to apply
# ("no <needs>" is the not-applicable reason). The first three are the ones the
# fixtures exercise; the rest are judged in the playbook.
NEEDS = {
    "import-cycle": "python imports",
    "pass-through-layer": "wrapper layer",
    "change-coupling": "git history",
    "dependency-direction": "layers or boundaries",
    "boundary-crossing": "trust, data or runtime boundary",
    "state-ownership": "shared mutable state",
    "failure-isolation": "external call or background job",
    "test-seam": "test suite",
}
# The check whose skip stops the area holding a pass verdict. Set here, never by a
# report's rows; when `import-cycle` does not apply, every planned method is primary.
PRIMARY_CHECKS = ("import-cycle",)
# Checks that are leads until a consequence is shown (#751 Q12-1, spec 12).
LEAD_CHECKS = ("import-cycle", "change-coupling")
EVIDENCE = ("parsed-imports", "history", "static", "reproduction")
LAYER_KEYS = frozenset(
    ["path", "forwards_only", "recorded_decision", "implementations"]
)
ROW_KEYS = frozenset(
    [
        "check_id",
        "evidence",
        "defect",
        "applicable",
        "missing",
        "short_history",
        "error",
    ]
)

SEVERITIES = ("blocker", "high", "med", "low")
_GAP_STATUSES = ("not-assessed", "error")

# ------------------------------------------------------------------ co-change

WINDOW_DAYS = 365  # one year, as repo-audit's churn window
MIN_WINDOW_COMMITS = 50  # a window holding fewer commits widens to the whole history
MIN_TOTAL_COMMITS = 30  # a history shorter than this is Not assessed
MAX_FILES_PER_COMMIT = 20  # a commit touching more files is a sweep, not a change
MIN_CO_CHANGES = 3
MIN_SHARE_PERCENT = 30  # of the less-changed file's commits in the range
WINDOW_LABEL = "1 year"
WHOLE_HISTORY_LABEL = "whole history"
LOG_FORMAT = "%x01%H%x09%ct%x09%P%x09%s"
LOCKFILE_NAMES = frozenset(
    re.findall(
        r"[\w.-]+",
        """
Cargo.lock Gemfile.lock Pipfile.lock Package.resolved bun.lock bun.lockb
composer.lock go.sum package-lock.json pnpm-lock.yaml poetry.lock uv.lock
yarn.lock
""",
    )
)
CHANGELOG_NAMES = frozenset(["CHANGELOG.md"])
# Generated files by path pattern; a repo's own list (.gitattributes
# `linguist-generated`) is passed in as `generated`.
GENERATED_PATTERNS = (
    "*.min.js",
    "*.min.css",
    "*.map",
    "*.pb.go",
    "*_pb2.py",
    "*.generated.*",
    "*/generated/*",
    "generated/*",
    "*/__generated__/*",
    "dist/*",
    "*/dist/*",
    "node_modules/*",
    "*/node_modules/*",
)
SQUASH_SHARE_PERCENT = 50  # of commits whose subject ends "(#<number>)"
# A commit named in a finding's proof: the full 40-hex form, or a 7 to 39 hex
# abbreviation that must resolve to a commit in the audited repo (a run of digits
# is not a commit just because it is long enough).
_FULL_SHA = re.compile(r"\b[0-9a-f]{40}\b")
_SHORT_SHA = re.compile(r"\b[0-9a-f]{7,39}\b")
MAX_SHA_CANDIDATES = 10  # abbreviations looked up per finding
GIT_TIMEOUT_SECONDS = 10
_PR_SUFFIX = re.compile(r"\(#\d+\)\s*$")
_STATEMENT = re.compile(
    r"^Co-change: (?:Not assessed, .+\.|"
    r"(?:1 year|whole history); \d+ commits in the last year; "
    r"\d+ of \d+ commits in range counted \(\d+ excluded: over \d+ files\); "
    r"\d+ in total; squash-merge (?:yes|no|unknown); \d+ pairs\.)$"
)

# ------------------------------------------------------------------- imports

# Source suffixes the audit reads imports from. Only Python has a parser here; a
# file in any other language is reported unparsed, never skipped or guessed.
SOURCE_SUFFIXES = frozenset(
    re.findall(
        r"[\w.-]+",
        """
.py .js .mjs .cjs .jsx .ts .tsx .go .rs .swift .java .kt .rb .php .cs .c .h
.cc .cpp
""",
    )
)
PARSED_SUFFIXES = frozenset([".py"])
MAX_DIAGRAM_NODES = 60

# ------------------------------------------------------------------- diagram

# Tags, attributes and colour variables the diagram uses: a subset of what
# repo-audit's render.py lets through, and every colour a CSS variable of its page.
SVG_TAGS = frozenset(["svg", "g", "rect", "line", "polygon", "text"])
SVG_ATTRS = frozenset(
    re.findall(
        r"[\w.-]+",
        """
viewbox width height x y x1 y1 x2 y2 rx points fill stroke stroke-width
font-size text-anchor focusable role
""",
    )
)
CSS_VARS = frozenset(["ink", "ink-3", "surface", "rule", "blocker"])
_COLOUR_ATTRS = ("fill", "stroke")
_COLOUR = re.compile(r"^(?:none|var\(--([a-z0-9-]+)\))$")
# Any URL: a scheme, or a protocol-relative `//host`.
_URL = re.compile(r"\b[a-z][a-z0-9+.-]*://|(?<![\w:])//[\w.-]", re.IGNORECASE)
_ACTIVE_HTML = re.compile(
    r"<\s*(?:script|link|img|iframe|object|embed|style|base|meta|form)\b",
    re.IGNORECASE,
)

NODE_H = 28
CHAR_W = 7
PAD_X = 10
GAP_X = 24
GAP_Y = 56
MARGIN = 16
ARROW = 8


class HelperNotFound(Exception):
    """A bundled helper is missing from ${CLAUDE_SKILL_DIR}/shared."""


def load_helper(name: str, skill_dir: str | None = None) -> ModuleType:
    """Load shared/<name> from ${CLAUDE_SKILL_DIR}/shared, by path.

    Never ${CLAUDE_PLUGIN_ROOT} and never the checkout's shared/audit: a per-skill
    install carries only its own folder.
    """
    base = (
        skill_dir
        or os.environ.get("CLAUDE_SKILL_DIR")
        or str(Path(__file__).resolve().parent)
    )
    path = Path(base) / "shared" / name
    if not path.is_file():
        raise HelperNotFound(
            f"helper {name} not found in ${{CLAUDE_SKILL_DIR}}/shared ({path.parent}); "
            "run scripts/build-audit-bundles.py"
        )
    spec = importlib.util.spec_from_file_location(f"arch_audit_{path.stem}", path)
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


_status = load_helper("status.py")
_coverage = load_helper("coverage.py")
NO_ROW_REASON: str = _coverage.NO_ROW_REASON
PASS = _status.PASS
FAIL = _status.FAIL
NOT_APPLICABLE = _status.NOT_APPLICABLE
NOT_ASSESSED = _status.NOT_ASSESSED
ERROR = _status.ERROR


# ------------------------------------------------------------- import graph


def source_files(paths: Iterable[str]) -> list[str]:
    """The paths that are source code (by suffix), sorted and without repeats."""
    return sorted({p for p in paths if PurePosixPath(p).suffix in SOURCE_SUFFIXES})


def _key(path: str) -> tuple[str, ...]:
    """Dotted-module key of a Python file: `a/b.py` is (a, b); `a/__init__.py` is (a,)."""
    parts = list(PurePosixPath(path).with_suffix("").parts)
    return tuple(parts[:-1] if parts[-1] == "__init__" else parts)


def _closest(importer: str, candidates: list[str]) -> str | None:
    """The one candidate nearest the importer by shared directory, or None on a tie
    (or when there is none)."""
    if not candidates:
        return None
    here = PurePosixPath(importer).parent.parts

    def shared(path: str) -> int:
        n = 0
        for a, b in zip(here, PurePosixPath(path).parent.parts):
            if a != b:
                break
            n += 1
        return n

    best = max(shared(c) for c in candidates)
    top = [c for c in candidates if shared(c) == best]
    return top[0] if len(top) == 1 else None


def parse_imports(files: Mapping[str, str]) -> dict[str, Any]:
    """The import graph of {repo path: source text}.

    Returns {"nodes", "edges", "unparsed", "ambiguous"}. Nodes are the `.py`
    files, edges [importer, imported] pairs between them. An absolute import is
    matched to the file whose dotted path ends with the imported name (so `src/`
    layouts and script-style sibling imports resolve); a relative import is
    resolved from the importer's folder. An import of a name no file matches is
    external and ignored. `unparsed` lists each file that could not be read as
    Python (a syntax error, or a language with no parser here) with its reason;
    `ambiguous` lists each import that names several equally near files, with
    no edge added. Dynamic imports (`importlib`, `__import__`) are not seen.
    """
    unparsed: list[dict[str, str]] = []
    py = sorted(p for p in files if PurePosixPath(p).suffix in PARSED_SUFFIXES)
    for path in sorted(files):
        suffix = PurePosixPath(path).suffix
        if suffix not in PARSED_SUFFIXES:
            unparsed.append(
                {
                    "path": path,
                    "reason": f"no import parser for {suffix or 'this'} files",
                }
            )
    exact: dict[tuple[str, ...], str] = {}
    by_last: dict[str, list[tuple[tuple[str, ...], str]]] = defaultdict(list)
    for path in py:
        key = _key(path)
        if key in exact:
            raise ValueError(f"{path} and {exact[key]} are the same module")
        exact[key] = path
        by_last[key[-1] if key else ""].append((key, path))

    def absolute(name: tuple[str, ...], importer: str) -> list[str]:
        return [
            path
            for key, path in by_last.get(name[-1], [])
            if key[-len(name) :] == name and path != importer
        ]

    edges: set[tuple[str, str]] = set()
    ambiguous: list[dict[str, Any]] = []
    parsed: list[str] = []
    for importer in py:
        try:
            tree = ast.parse(files[importer], filename=importer)
        except SyntaxError as err:
            unparsed.append(
                {"path": importer, "reason": f"syntax error at line {err.lineno}"}
            )
            continue
        parsed.append(importer)
        here = PurePosixPath(importer).parent.parts
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level:
                up = node.level - 1
                if up > len(here):
                    continue
                base = here[: len(here) - up] + tuple(
                    node.module.split(".") if node.module else ()
                )
                for alias in node.names:
                    for key in (base + (alias.name,), base):
                        if key in exact:
                            if exact[key] != importer:
                                edges.add((importer, exact[key]))
                            break
                continue
            if isinstance(node, ast.Import):
                wanted = [tuple(a.name.split(".")) for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                base = tuple((node.module or "").split("."))
                wanted = [
                    base if a.name == "*" else base + (a.name,) for a in node.names
                ]
            else:
                continue
            for name in wanted:
                # The longest name a file has: `import a.b.c` is a/b/c.py, else
                # a/b.py, else a; `from a import b` is a/b.py, else a.
                found: list[str] = []
                for size in range(len(name), 0, -1):
                    found = absolute(name[:size], importer)
                    if found:
                        break
                chosen = found[0] if len(found) == 1 else _closest(importer, found)
                if chosen:
                    edges.add((importer, chosen))
                elif found:
                    ambiguous.append(
                        {
                            "path": importer,
                            "import": ".".join(name),
                            "candidates": sorted(found),
                        }
                    )
    return {
        "nodes": parsed,
        "edges": sorted([a, b] for a, b in edges),
        "unparsed": sorted(unparsed, key=lambda u: u["path"]),
        "ambiguous": ambiguous,
    }


def _components(
    nodes: Iterable[str], edges: Iterable[Sequence[str]]
) -> list[list[str]]:
    """Strongly connected components (Tarjan), each sorted. A component is listed
    after every component it imports, so the reverse is importers first."""
    adj: dict[str, list[str]] = {n: [] for n in nodes}
    for a, b in edges:
        adj[a].append(b)
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    out: list[list[str]] = []
    for root in sorted(adj):
        if root in index:
            continue
        index[root] = low[root] = len(index)
        stack.append(root)
        on_stack.add(root)
        work = [(root, iter(sorted(adj[root])))]
        while work:
            node, neighbours = work[-1]
            for nxt in neighbours:
                if nxt not in index:
                    index[nxt] = low[nxt] = len(index)
                    stack.append(nxt)
                    on_stack.add(nxt)
                    work.append((nxt, iter(sorted(adj[nxt]))))
                    break
                if nxt in on_stack:
                    low[node] = min(low[node], index[nxt])
            else:
                work.pop()
                if work:
                    parent = work[-1][0]
                    low[parent] = min(low[parent], low[node])
                if low[node] == index[node]:
                    comp: list[str] = []
                    while True:
                        member = stack.pop()
                        on_stack.discard(member)
                        comp.append(member)
                        if member == node:
                            break
                    out.append(sorted(comp))
    return out


def find_cycles(edges: Iterable[Sequence[str]]) -> list[list[str]]:
    """Each import cycle as its sorted member files: the strongly connected groups
    of two or more files. A file importing itself is not counted."""
    pairs = [(a, b) for a, b in edges if a != b]
    nodes = {n for pair in pairs for n in pair}
    return sorted(c for c in _components(nodes, pairs) if len(c) > 1)


def subgraph(graph: Mapping[str, Any], nodes: Iterable[str]) -> dict[str, Any]:
    """The part of a graph among `nodes`: those nodes and every edge between them."""
    keep = set(nodes)
    unknown = keep - set(graph["nodes"])
    if unknown:
        raise ValueError(f"not in the graph: {', '.join(sorted(unknown))}")
    return {
        "nodes": sorted(keep),
        "edges": [e for e in graph["edges"] if e[0] in keep and e[1] in keep],
    }


def import_cycle_row(graph: Mapping[str, Any]) -> dict[str, Any]:
    """The `evaluate` row for the import-cycle check from a parsed graph.

    A cycle is a defect whatever else could not be read. With none: files this
    parser cannot read, or imports that name several files, leave the row Not
    assessed (a pass would claim more than was read); no source file at all is
    not-applicable; otherwise a pass.
    """
    row: dict[str, Any] = {
        "check_id": "import-cycle",
        "evidence": ["parsed-imports"],
        "defect": bool(find_cycles(graph["edges"])),
    }
    unparsed, ambiguous = graph.get("unparsed", []), graph.get("ambiguous", [])
    if row["defect"]:
        return row
    if not graph["nodes"] and not unparsed:
        return {**row, "evidence": [], "applicable": False}
    if unparsed:
        kinds = sorted({u["reason"] for u in unparsed})
        row["missing"] = f"Needs X: an import parser ({'; '.join(kinds)})"
    elif ambiguous:
        row["missing"] = f"{len(ambiguous)} imports name more than one file"
    return row


# -------------------------------------------------------------------- diagram


def _esc(value: Any) -> str:
    """Escape data for SVG text or an attribute; a double brace is written as
    character references so a name can never read as a template token."""
    return html.escape(str(value), quote=True).replace("{{", "&#123;&#123;")


def _layers(nodes: Sequence[str], edges: Sequence[Sequence[str]]):
    comps = _components(nodes, edges)
    comp_of = {n: i for i, comp in enumerate(comps) for n in comp}
    preds: dict[int, set[int]] = defaultdict(set)
    for a, b in edges:
        if comp_of[a] != comp_of[b]:
            preds[comp_of[b]].add(comp_of[a])
    layer = [0] * len(comps)
    for i in reversed(range(len(comps))):
        layer[i] = max((layer[p] + 1 for p in preds[i]), default=0)
    return comps, comp_of, layer


def _clip(centre: tuple[float, float], other: tuple[float, float], width: float):
    """Where the line from a node's centre towards `other` leaves its rectangle."""
    dx, dy = other[0] - centre[0], other[1] - centre[1]
    scale = min(
        (width / 2) / abs(dx) if dx else float("inf"),
        (NODE_H / 2) / abs(dy) if dy else float("inf"),
    )
    return centre[0] + dx * scale, centre[1] + dy * scale


def render_svg(graph: Mapping[str, Any]) -> str:
    """The graph as inline SVG with exactly its nodes and edges.

    Each node is a `<g data-node="PATH">` holding a rectangle and its label; each
    edge a `<g data-from="A" data-to="B">` holding a line and an arrowhead. Layers
    run importers first; an edge inside a cycle is drawn with `--blocker`. No
    `xmlns`, script, style or URL: the markup is meant for an HTML page and uses
    only the tags, attributes and CSS variables in `SVG_TAGS`, `SVG_ATTRS` and
    `CSS_VARS`. Raises ValueError on an edge to a node not listed, an empty graph
    or more than `MAX_DIAGRAM_NODES` nodes (draw a `subgraph` instead).
    """
    nodes = sorted(set(graph["nodes"]))
    edges = sorted({(a, b) for a, b in graph["edges"] if a != b})
    if not nodes:
        raise ValueError("nothing to draw: the graph has no nodes")
    if len(nodes) > MAX_DIAGRAM_NODES:
        raise ValueError(
            f"{len(nodes)} nodes is over {MAX_DIAGRAM_NODES}: draw a subgraph"
        )
    missing = sorted({n for e in edges for n in e} - set(nodes))
    if missing:
        raise ValueError(f"edges name nodes not in the graph: {', '.join(missing)}")
    comps, comp_of, layer = _layers(nodes, edges)
    rows: dict[int, list[str]] = defaultdict(list)
    for n in nodes:
        rows[layer[comp_of[n]]].append(n)
    width_of = {n: CHAR_W * len(n) + 2 * PAD_X for n in nodes}
    row_width = {
        k: sum(width_of[n] for n in v) + GAP_X * (len(v) - 1) for k, v in rows.items()
    }
    canvas_w = max(row_width.values()) + 2 * MARGIN
    canvas_h = (max(rows) + 1) * (NODE_H + GAP_Y) - GAP_Y + 2 * MARGIN
    centre: dict[str, tuple[float, float]] = {}
    left: dict[str, float] = {}
    for k, members in rows.items():
        x = (canvas_w - row_width[k]) / 2
        y = MARGIN + k * (NODE_H + GAP_Y)
        for n in members:
            left[n] = x
            centre[n] = (x + width_of[n] / 2, y + NODE_H / 2)
            x += width_of[n] + GAP_X
    label = f"Import graph: {len(nodes)} files, {len(edges)} imports"
    out = [
        (
            f'<svg viewBox="0 0 {canvas_w:.0f} {canvas_h:.0f}" '
            f'width="{canvas_w:.0f}" height="{canvas_h:.0f}" role="img" '
            f'aria-label="{_esc(label)}" focusable="false">'
        )
    ]
    for a, b in edges:
        start = _clip(centre[a], centre[b], width_of[a])
        tip = _clip(centre[b], centre[a], width_of[b])
        dx, dy = tip[0] - start[0], tip[1] - start[1]
        length = (dx * dx + dy * dy) ** 0.5 or 1.0
        ux, uy = dx / length, dy / length
        base = (tip[0] - ARROW * ux, tip[1] - ARROW * uy)
        points = (
            f"{tip[0]:.1f},{tip[1]:.1f} "
            f"{base[0] - ARROW / 2 * uy:.1f},{base[1] + ARROW / 2 * ux:.1f} "
            f"{base[0] + ARROW / 2 * uy:.1f},{base[1] - ARROW / 2 * ux:.1f}"
        )
        colour = "var(--blocker)" if comp_of[a] == comp_of[b] else "var(--ink-3)"
        out.append(
            f'<g data-from="{_esc(a)}" data-to="{_esc(b)}">'
            f'<line x1="{start[0]:.1f}" y1="{start[1]:.1f}" x2="{base[0]:.1f}" '
            f'y2="{base[1]:.1f}" stroke="{colour}" stroke-width="1.5"/>'
            f'<polygon points="{points}" fill="{colour}" stroke="none"/></g>'
        )
    cyclic = {n for comp in comps if len(comp) > 1 for n in comp}
    for n in nodes:
        outline = "var(--blocker)" if n in cyclic else "var(--rule)"
        out.append(
            f'<g data-node="{_esc(n)}">'
            f'<rect x="{left[n]:.1f}" y="{centre[n][1] - NODE_H / 2:.1f}" '
            f'width="{width_of[n]}" height="{NODE_H}" rx="4" '
            f'fill="var(--surface)" stroke="{outline}" stroke-width="1.5"/>'
            f'<text x="{centre[n][0]:.1f}" y="{centre[n][1] + 4:.1f}" '
            f'text-anchor="middle" font-size="12" fill="var(--ink)">{_esc(n)}</text>'
            "</g>"
        )
    out.append("</svg>")
    return "\n".join(out)


def mermaid_source(graph: Mapping[str, Any]) -> str:
    """The same graph as Mermaid source, for a report that wants a fenced block.
    Optional and never required; nothing here loads or renders Mermaid."""
    nodes = sorted(set(graph["nodes"]))
    ident = {n: f"n{i}" for i, n in enumerate(nodes)}
    lines = ["graph TD"]
    for n in nodes:
        lines.append(f'    {ident[n]}["{n.replace(chr(34), "#quot;")}"]')
    for a, b in sorted({(a, b) for a, b in graph["edges"] if a != b}):
        lines.append(f"    {ident[a]} --> {ident[b]}")
    return "\n".join(lines)


class _Diagram(HTMLParser):
    """Collect a diagram's tags, attributes, nodes, edges and labels."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.problems: list[str] = []
        self.nodes: list[str] = []
        self.labels: dict[str, str] = {}
        self.edges: list[tuple[str, str]] = []
        self._node: str | None = None

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        values = {k: v or "" for k, v in attrs}
        if tag not in SVG_TAGS:
            self.problems.append(f"<{tag[:20]}> is not an allowed SVG tag")
            return
        for name, value in values.items():
            if name.startswith(("data-", "aria-")):
                continue
            if name not in SVG_ATTRS:
                self.problems.append(f"the {name[:20]} attribute is not allowed")
            elif name in _COLOUR_ATTRS:
                found = _COLOUR.match(value)
                if not found or (found[1] and found[1] not in CSS_VARS):
                    self.problems.append(
                        f"{name}={value[:30]!r} is not none or a page colour variable"
                    )
        if tag == "g" and "data-node" in values:
            node = str(values["data-node"])
            self._node = node
            self.nodes.append(node)
        elif tag == "g" and ("data-from" in values or "data-to" in values):
            self.edges.append((values.get("data-from", ""), values.get("data-to", "")))

    def handle_endtag(self, tag: str) -> None:
        if tag == "g":
            self._node = None

    def handle_data(self, data: str) -> None:
        if self._node is not None and data.strip():
            self.labels[self._node] = self.labels.get(self._node, "") + data


def external_urls(text: str) -> list[str]:
    """Every URL in `text`: a scheme URL (`https://...`) or a `//host` reference."""
    return [m.group(0) for m in _URL.finditer(text)]


def svg_problems(svg: str) -> list[str]:
    """Why a diagram's markup is not safe to put in the page; empty when it is."""
    parser = _Diagram()
    parser.feed(svg)
    parser.close()
    problems = list(dict.fromkeys(parser.problems))
    problems += [f"a URL in the SVG: {u}" for u in external_urls(svg)]
    if not svg.lstrip().startswith("<svg"):
        problems.append("the markup does not start with <svg")
    return problems


def diagram_problems(svg: str, graph: Mapping[str, Any]) -> list[str]:
    """Where a diagram disagrees with the parsed import graph.

    A diagram may show part of the graph, so it is held to the part it shows: every
    node it draws must be a node of the graph, every edge of the graph between two
    drawn nodes must be drawn, and no drawn edge may be absent from the graph. A
    node's label must be its path, and every file of a cycle the graph lists must
    be drawn. Also the markup rules of `svg_problems`.
    """
    parser = _Diagram()
    parser.feed(svg)
    parser.close()
    problems = svg_problems(svg)
    drawn_nodes = set(parser.nodes)
    drawn_edges = set(parser.edges)
    if len(parser.nodes) != len(drawn_nodes):
        problems.append("a node is drawn more than once")
    known = set(graph["nodes"])
    real_edges = {(a, b) for a, b in graph["edges"] if a != b}
    for node in sorted(drawn_nodes - known):
        problems.append(f"extra node, not in the parsed imports: {node}")
    for cycle in graph.get("cycles", []):
        for node in cycle:
            if node not in drawn_nodes:
                problems.append(f"missing node of a reported cycle: {node}")
    shown = drawn_nodes & known
    expected = {(a, b) for a, b in real_edges if a in shown and b in shown}
    for a, b in sorted(drawn_edges - real_edges):
        problems.append(f"extra edge, not in the parsed imports: {a} -> {b}")
    for a, b in sorted(expected - drawn_edges):
        problems.append(f"missing edge, in the parsed imports: {a} -> {b}")
    for edge in sorted(drawn_edges):
        for end in edge:
            if end not in drawn_nodes:
                problems.append(f"an edge ends at {end}, which is not drawn")
    for node, label in sorted(parser.labels.items()):
        if label != node:
            problems.append(f"node {node} is labelled {label!r}")
    return problems


# ------------------------------------------------------------------ co-change


class Commit(NamedTuple):
    sha: str
    time: int
    parents: int
    subject: str
    files: tuple[str, ...]


def parse_log(text: str) -> list[Commit]:
    """Commits from `git log --name-only --no-renames --format=LOG_FORMAT`.

    Raises ValueError on output in another shape (a missing `--format`, a header
    that is not four fields) rather than reading it as an empty history.
    """
    if not text.strip():
        return []
    if "\x01" not in text:
        raise ValueError(
            f"no commit header found: run git log with --format={LOG_FORMAT}"
        )
    commits = []
    for chunk in text.split("\x01")[1:]:
        lines = chunk.split("\n")
        head = lines[0].split("\t", 3)
        if len(head) != 4 or not head[1].isdigit():
            raise ValueError(f"malformed commit header: {lines[0][:60]!r}")
        files = tuple(line for line in lines[1:] if line.strip())
        commits.append(
            Commit(head[0], int(head[1]), len(head[2].split()), head[3], files)
        )
    return commits


def is_excluded_file(path: str, generated: Sequence[str] = ()) -> bool:
    """A lockfile, a changelog or a generated file: never counted as co-change."""
    name = PurePosixPath(path).name
    return (
        name in LOCKFILE_NAMES
        or name in CHANGELOG_NAMES
        or any(fnmatch.fnmatch(path, p) for p in (*GENERATED_PATTERNS, *generated))
    )


def squash_merged(commits: Sequence[Commit]) -> str:
    """`no` when the history has a merge commit, `yes` when it has none and at least
    SQUASH_SHARE_PERCENT of subjects end in a pull request number, else `unknown`
    (a linear history with no such marker: rebased, pushed directly or squashed
    without a number)."""
    if any(c.parents > 1 for c in commits):
        return "no"
    marked = sum(1 for c in commits if _PR_SUFFIX.search(c.subject))
    if commits and marked * 100 >= SQUASH_SHARE_PERCENT * len(commits):
        return "yes"
    return "unknown"


def change_coupling(
    commits: Sequence[Commit],
    tracked: Iterable[str] | None = None,
    generated: Sequence[str] = (),
) -> dict[str, Any]:
    """The co-change result of #751 Q12-1 for a history.

    Under MIN_TOTAL_COMMITS commits in total the result is not assessed. Otherwise
    the range is the last WINDOW_DAYS before the newest commit, or the whole history
    when that window holds fewer than MIN_WINDOW_COMMITS commits. In the range, a
    commit touching more than MAX_FILES_PER_COMMIT files is dropped (counted on all
    its files), then lockfiles, changelogs and generated files are dropped from the
    rest. A pair of files counts at MIN_CO_CHANGES or more commits together and at
    least MIN_SHARE_PERCENT percent of the less-changed file's commits in the
    range. `tracked`, when given, keeps only files still in the repo. Every pair is
    a lead; `statement` is the line the report carries.
    """
    total = len(commits)
    squash = squash_merged(commits)
    if total < MIN_TOTAL_COMMITS:
        reason = (
            f"{total} commits in total, under the {MIN_TOTAL_COMMITS} needed "
            "to assess co-change (#751 Q12-1)"
        )
        return {
            "assessed": False,
            "reason": reason,
            "commits_total": total,
            "squash_merged": squash,
            "pairs": [],
            "statement": f"Co-change: Not assessed, {reason}.",
            "row": {
                "check_id": "change-coupling",
                "evidence": [],
                "defect": False,
                "missing": reason,
                "short_history": True,
            },
        }
    cutoff = max(c.time for c in commits) - WINDOW_DAYS * 86400
    in_window = [c for c in commits if c.time >= cutoff]
    whole = len(in_window) < MIN_WINDOW_COMMITS
    in_range = list(commits) if whole else in_window
    keep = None if tracked is None else set(tracked)
    counted = [c for c in in_range if len(c.files) <= MAX_FILES_PER_COMMIT]
    touched: dict[str, int] = defaultdict(int)
    together: dict[tuple[str, str], list[str]] = defaultdict(list)
    for commit in counted:
        files = sorted(
            {
                f
                for f in commit.files
                if not is_excluded_file(f, generated) and (keep is None or f in keep)
            }
        )
        for f in files:
            touched[f] += 1
        for i, a in enumerate(files):
            for b in files[i + 1 :]:
                together[(a, b)].append(commit.sha)
    pairs = []
    for (a, b), shas in sorted(together.items()):
        n = len(shas)
        less = min(touched[a], touched[b])
        if n >= MIN_CO_CHANGES and n * 100 >= MIN_SHARE_PERCENT * less:
            pairs.append(
                {
                    "files": [a, b],
                    "co_changes": n,
                    "share_percent": round(n * 100 / less),
                    "commits": shas[:5],
                }
            )
    pairs.sort(key=lambda p: (-p["co_changes"], p["files"]))
    label = WHOLE_HISTORY_LABEL if whole else WINDOW_LABEL
    statement = (
        f"Co-change: {label}; {len(in_window)} commits in the last year; "
        f"{len(counted)} of {len(in_range)} commits in range counted "
        f"({len(in_range) - len(counted)} excluded: over {MAX_FILES_PER_COMMIT} files); "
        f"{total} in total; squash-merge {squash}; {len(pairs)} pairs."
    )
    return {
        "assessed": True,
        "reason": None,
        "window": label,
        "commits_total": total,
        "commits_in_window": len(in_window),
        "commits_in_range": len(in_range),
        "commits_counted": len(counted),
        "squash_merged": squash,
        "pairs": pairs,
        "statement": statement,
        "row": {
            "check_id": "change-coupling",
            "evidence": ["history"],
            "defect": bool(pairs),
        },
    }


# -------------------------------------------------------- wrapper layers


def wrapper_layer_row(layers: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """The `evaluate` row for the pass-through-layer check.

    A layer is {"path", "forwards_only", "recorded_decision", "implementations"}.
    Only a layer that does nothing but forward calls is a wrapper. A wrapper
    justified by a recorded decision (an ADR or a comment naming why) or by a
    second implementation of what it adapts is deliberate and not a finding; any
    other wrapper is.
    """
    for layer in layers:
        bad = sorted(set(layer) ^ LAYER_KEYS)
        if bad:
            raise ValueError(f"a layer has exactly {sorted(LAYER_KEYS)}; got {bad}")
    wrappers = [layer for layer in layers if layer["forwards_only"]]
    if not wrappers:
        return {
            "check_id": "pass-through-layer",
            "evidence": [],
            "defect": False,
            "applicable": False,
        }
    unjustified = [
        w
        for w in wrappers
        if not w["recorded_decision"] and int(w["implementations"]) < 2
    ]
    return {
        "check_id": "pass-through-layer",
        "evidence": ["static"],
        "defect": bool(unjustified),
    }


# ----------------------------------------------------------------- statuses


def decide(
    check_id: str,
    evidence: Iterable[str],
    defect: bool,
    applicable: bool = True,
    missing: str | None = None,
    error: str | None = None,
) -> tuple[str, str | None]:
    """One check's (status, reason) from its evidence.

    - Not applicable: "no <what the repo lacks>"; a defect there is a contradiction.
    - A defect with evidence is `fail`, whatever else could not be read.
    - `error` (a tool that ran and failed, with its message) is `error`.
    - `missing` (input absent, tool never ran, too little history) is
      `not-assessed` with that reason.
    - No evidence at all is `not-assessed`, never a pass.
    - Otherwise `pass`.
    """
    if check_id not in NEEDS:
        raise ValueError(f"unknown arch check id {check_id!r}")
    kinds = list(evidence)
    unknown = [k for k in kinds if k not in EVIDENCE]
    if unknown:
        raise ValueError(f"unknown evidence kind(s): {', '.join(unknown)}")
    if error is not None and not str(error).strip():
        raise ValueError(f"{check_id}: an error row needs the tool's message")
    if missing is not None and not str(missing).strip():
        raise ValueError(f"{check_id}: a missing row needs its reason")
    if not applicable:
        if defect:
            raise ValueError(f"{check_id}: a defect on a check that does not apply")
        return NOT_APPLICABLE, f"no {NEEDS[check_id]}"
    if defect:
        if not kinds:
            raise ValueError(f"{check_id}: a defect with no evidence behind it")
        return FAIL, None
    if error is not None:
        return ERROR, str(error)
    if missing is not None:
        return NOT_ASSESSED, str(missing)
    if not kinds:
        return NOT_ASSESSED, "Needs evidence: nothing was read for this check"
    return PASS, None


def run_state(rows: Iterable[Mapping[str, Any]]) -> str:
    """`partial` when a check could not be decided, else `complete`.

    A change-coupling row skipped for a short history (#751 Q12-1) is the rule
    working, listed under skipped methods, and does not make the run partial. Any
    other `not-assessed` or `error` row does.
    """
    for row in rows:
        status = _status.validate_check_status(row["status"])
        if status in _GAP_STATUSES and not row.get("short_history"):
            return "partial"
    return "complete"


def area_verdict(
    severities: Sequence[str],
    gap_reasons: Sequence[str],
    failures: int,
    decided: int,
    planned: Sequence[str] = (),
    skipped: Sequence[Mapping[str, str]] = (),
    *,
    primary: Sequence[str],
) -> tuple[str, str | None]:
    """The architecture area's (verdict, not_assessed_reason).

    Worst first: a blocker is `not_ready`; a high or med finding, or a failed
    check with no finding (`failures` beyond the findings), is
    `ready_with_fixes`. An area where no check was decided (`decided` is 0) is
    `not_assessed`, with the first gap's reason. Otherwise the verdict comes from
    the checks that were decided, and an open gap (`gap_reasons`: a check nobody
    could decide) keeps it from `ready`: `ready_with_fixes`, the gap listed under
    the coverage's skipped methods. A change-coupling skip for short history is not
    a gap here, so it leaves the rating to the checks that were decided.

    Then a `ready` or `ready_with_fixes` verdict with more than half of the
    `planned` methods in `skipped` becomes `not_assessed` with the count in its
    reason (`status.settle_verdict`), and so does one with every `primary` method
    in `skipped`; a `not_ready` verdict is never downgraded.
    """
    for severity in severities:
        if severity not in SEVERITIES:
            raise ValueError(f"unknown severity {severity!r}")
    if "blocker" in severities:
        return "not_ready", None
    if "high" in severities or "med" in severities or failures:
        verdict, why = "ready_with_fixes", None
    elif not decided:
        return "not_assessed", gap_reasons[0] if gap_reasons else "no check was decided"
    elif gap_reasons:
        verdict, why = "ready_with_fixes", None
    else:
        verdict, why = "ready", None
    return _status.settle_verdict(verdict, why, planned, skipped, primary)


def evaluate(doc: Mapping[str, Any]) -> dict[str, Any]:
    """Statuses, run state, area verdict and coverage for a run's check rows.

    Unknown keys (in the document or a row) and unknown check ids are errors. A
    check in `NEEDS` with no row is added as a `not-assessed` row (a gap, so the
    run is `partial`, exactly as if the row had been reported so), and coverage
    carries `planned_methods` beside `skipped_methods`, both counted by
    `status.method_coverage`, and `primary_methods` (`import-cycle` when it applies,
    else every planned method).
    """
    unknown = sorted(set(doc) - {"checks", "findings"})
    if unknown:
        raise ValueError(f"unknown key(s) in the document: {', '.join(unknown)}")
    rows: list[dict[str, Any]] = []
    for raw in doc.get("checks", []):
        bad = sorted(set(raw) - ROW_KEYS)
        if bad:
            raise ValueError(
                f"{raw.get('check_id', '?')}: unknown row key(s): {', '.join(bad)}"
            )
        if raw.get("short_history") and raw.get("check_id") != "change-coupling":
            raise ValueError("short_history applies to change-coupling only")
        status, reason = decide(
            raw["check_id"],
            raw.get("evidence", []),
            bool(raw.get("defect")),
            raw.get("applicable", True),
            raw.get("missing"),
            raw.get("error"),
        )
        if raw.get("short_history") and status != NOT_ASSESSED:
            raise ValueError("short_history is for a row that is not assessed")
        rows.append(
            {
                "check_id": raw["check_id"],
                "area": AREA,
                "status": status,
                "reason": reason,
                "short_history": bool(raw.get("short_history")),
            }
        )
    # A catalogue check the run reported no row for is a `not-assessed` row, the
    # same as one reported that way: planned and skipped, a gap in the verdict and
    # a `partial` run. Leaving a row out never scores better than reporting it.
    for check_id in _coverage.missing_ids(NEEDS, (r["check_id"] for r in rows)):
        rows.append(
            {
                "check_id": check_id,
                "area": AREA,
                "status": NOT_ASSESSED,
                "reason": NO_ROW_REASON,
                "short_history": False,
            }
        )
    findings = doc.get("findings", [])
    found = {f["check_id"] for f in findings}
    failed = [r["check_id"] for r in rows if r["status"] == FAIL]
    unmatched = [c for c in failed if c not in found]
    gaps = [r for r in rows if r["status"] in _GAP_STATUSES and not r["short_history"]]
    decided = sum(1 for r in rows if r["status"] in (PASS, FAIL))
    state = run_state(rows)
    planned, skipped = _status.method_coverage(
        (r["check_id"], r["status"], r["reason"]) for r in rows
    )
    primary = _coverage.primary_methods(PRIMARY_CHECKS, planned)
    verdict, why = area_verdict(
        [f["severity"] for f in findings],
        [r["reason"] for r in gaps],
        len(unmatched),
        decided,
        planned,
        skipped,
        primary=primary,
    )
    ranked = sorted(
        findings, key=lambda f: (SEVERITIES.index(f["severity"]), str(f["id"]))
    )
    return {
        "run_state": state,
        "checks": rows,
        "area": {
            "area": AREA,
            "verdict": verdict,
            "not_assessed_reason": why,
            "top_finding": ranked[0]["id"] if ranked else None,
            "unmatched_failures": unmatched,
        },
        "coverage": {
            "read": True,
            "ran": any(
                (f.get("proof") or {}).get("type") == "reproduction" for f in findings
            ),
            "planned_methods": planned,
            "primary_methods": primary,
            "skipped_methods": skipped,
        },
    }


# ------------------------------------------------------------------- findings


def resolves_to_commit(ref: str, repo: str) -> bool:
    """Whether `ref` (hex only) names a commit in the git repo at `repo`.

    Read-only: `git -C <repo> rev-parse --verify --quiet <ref>^{commit}`. A
    missing repo, a missing git, a timeout or an ambiguous abbreviation is False.
    """
    if not re.fullmatch(r"[0-9a-f]{4,40}", ref):
        return False
    try:
        done = subprocess.run(
            [
                "git",
                "-C",
                repo,
                "rev-parse",
                "--verify",
                "--quiet",
                f"{ref}^{{commit}}",
            ],
            capture_output=True,
            timeout=GIT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def names_a_commit(text: str, repo: str | None = None) -> bool:
    """Whether `text` names a commit: a full 40-hex hash, or, when `repo` is
    given, an abbreviation (7 to 39 hex) that resolves to a commit there."""
    if _FULL_SHA.search(text):
        return True
    if repo is None:
        return False
    candidates = list(dict.fromkeys(_SHORT_SHA.findall(text)))[:MAX_SHA_CANDIDATES]
    return any(resolves_to_commit(c, repo) for c in candidates)


def validate_finding(finding: Mapping[str, Any], repo: str | None = None) -> list[str]:
    """Problems with one arch finding beyond the v2 schema; empty when sound.

    `repo` is the audited repo; with it, an abbreviated commit hash in a proof
    counts when it resolves to a commit there. Without it, only a full 40-hex
    hash does.

    A cycle or a co-change pair is a lead until a consequence is shown: Low
    severity, low confidence, static proof, unverified, with a limitation saying
    so. Anything above a lead needs one of two consequences, verified and with
    confidence high: a reproduced effect (reproduction proof stating what was run,
    which sets `coverage.ran`), or a commit that had to touch both files (static
    proof whose detail names the commit, with the `git` command that shows it as
    command evidence; nothing was run, so `ran` stays false).
    """
    problems: list[str] = []
    fid = finding.get("id", "?")
    check_id = str(finding.get("check_id", ""))
    if finding.get("domain") != DOMAIN:
        problems.append(f"{fid}: domain is not {DOMAIN!r}")
    evidence = finding.get("evidence") or []
    if (
        evidence
        and finding.get("key") != f"{DOMAIN}:{check_id}:{evidence[0].get('ref')}"
    ):
        problems.append(f"{fid}: key is not arch:<check_id>:<first evidence ref>")
    if check_id not in NEEDS:
        return problems + [f"{fid}: unknown arch check id {check_id!r}"]
    if check_id not in LEAD_CHECKS:
        return problems
    proof = finding.get("proof") or {}
    detail = str(proof.get("detail") or "")
    claims_more = (
        finding.get("severity") != "low"
        or finding.get("confidence") != "low"
        or finding.get("verification") != "unverified"
    )
    if proof.get("type") == "reproduction":
        run, commit = True, False
    else:
        run = False
        commit = (
            proof.get("type") == "static"
            and names_a_commit(detail, repo)
            and any(
                e.get("type") == "command" and str(e.get("ref", "")).startswith("git ")
                for e in evidence
            )
        )
    if run or (commit and claims_more):
        if (
            finding.get("verification") != "verified"
            or finding.get("confidence") != "high"
            or not detail.strip()
        ):
            problems.append(
                f"{fid}: a shown consequence is verified, confidence high, "
                "and states what was run or which commit"
            )
    elif claims_more:
        problems.append(
            f"{fid}: no consequence is shown, so {check_id} is a lead (low "
            "severity, low confidence, unverified); show a reproduced effect or "
            "cite a commit that had to touch both, with its git command as evidence"
        )
    else:
        if proof.get("type") != "static":
            problems.append(f"{fid}: a lead has static proof")
        if not finding.get("limitations"):
            problems.append(f"{fid}: a lead states in its limitations that it is one")
    return problems


# ----------------------------------------------------------------------- report


def report_problems(text: str) -> list[str]:
    """Problems with a Markdown report: a URL anywhere (nothing here loads from a
    CDN), active HTML, an inline SVG that is unsafe, and the co-change line.

    The report carries exactly one line from `change_coupling`'s `statement`:
    either Not assessed with its reason, or the window, the counts and whether
    the repo squash-merges.
    """
    problems = [f"a URL in the report: {u}" for u in external_urls(text)]
    problems += [
        f"active HTML in the report: {m.group(0)}" for m in _ACTIVE_HTML.finditer(text)
    ]
    for svg in re.findall(r"<svg\b.*?</svg>", text, re.DOTALL | re.IGNORECASE):
        problems += [p for p in svg_problems(svg) if not p.startswith("a URL")]
    lines = [ln for ln in text.splitlines() if ln.startswith("Co-change:")]
    if len(lines) != 1:
        problems.append(f"the report has {len(lines)} Co-change lines, not one")
    elif not _STATEMENT.match(lines[0]):
        problems.append(
            f"the Co-change line is not a statement of this skill: {lines[0]}"
        )
    return problems


# --------------------------------------------------------------- read-only rule

CLI_COMMANDS = (
    "graph",
    "diagram",
    "diagram-check",
    "cochange",
    "layers",
    "evaluate",
    "findings",
    "report",
    "commands",
)
# Read-only on the audited repo (and fine on scratch).
GIT_READ = frozenset(
    [
        "log",
        "show",
        "rev-list",
        "rev-parse",
        "ls-files",
        "ls-tree",
        "cat-file",
        "diff-tree",
        "shortlog",
        "grep",
    ]
)
GIT_SCRATCH_ONLY = frozenset(["checkout"])
GIT_CLONE_FLAGS = frozenset(["--no-hardlinks", "--quiet", "-q", "--no-checkout", "-n"])
GIT_GLOBAL_FLAGS = frozenset(["--no-pager"])
# Long flags that write a file or run a program from inside a read command. git
# accepts an unambiguous prefix of a long flag, so a prefix of one counts too.
WRITE_LONG_FLAGS = (
    "--output",
    "--output-directory",
    "--remote",
    "--open-files-in-pager",
)
# Short git flags that write a file or open a program: `-o`, `-O` (the pager).
WRITE_SHORT_FLAGS = frozenset("oO")
# Short flags that take a value, per git subcommand: (letters whose rest of the
# word is the value, as `-Sfoo`; letters that take a number, as `-n5`, after which
# a letter is a flag again). The same letter means different things in different
# subcommands (`-L` takes a range in log and is a plain flag in grep), so a
# subcommand with no entry has no value letters: every letter is checked.
SHORT_VALUE_FLAGS = {
    "log": ("SGL", "nUMCBl"),
    "show": ("SGL", "nUMCBl"),
    "diff-tree": ("SGL", "nUMCBl"),
    "rev-list": ("SGL", "n"),
    "grep": ("ef", "ABCm"),
}
MIN_FLAG_PREFIX = 4  # `--ou`: shorter prefixes are ambiguous and git refuses them
READ_TOOLS = frozenset(["cat", "head", "tail", "wc", "ls", "sort", "grep", "cut"])
PYTHON_FLAGS = frozenset(["-B", "-I"])
_OPERATORS = frozenset(["|", "&&", "||", ";"])
_PLACEHOLDER = re.compile(r"<([a-z][a-z-]*)>")
REPO_TOKEN = "@@repo@@"
SCRATCH_TOKEN = "@@scratch@@"
_REDIRECT = re.compile(r"^\d*[<>&]+\|?$")


def _tokens(command: str) -> list[str]:
    """Shell words of a command line, with `<repo>`-style placeholders kept whole."""
    text = _PLACEHOLDER.sub(lambda m: f"@@{m[1]}@@", command)
    lexer = shlex.shlex(text, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    return list(lexer)


def _is_scratch(token: str) -> bool:
    """Under <scratch>, and not climbing out of it with `..`."""
    return token.startswith(SCRATCH_TOKEN) and ".." not in token.split("/")


def _writes_with(tool: str, arg: str, sub: str = "") -> bool:
    """Whether a flag of a read tool (of git subcommand `sub`) writes a file or
    opens a program."""
    if tool == "sort":
        return arg.startswith("--o") or re.match(r"^-[A-Za-z]*o", arg) is not None
    if tool == "git":
        flag = arg.split("=", 1)[0]
        if flag.startswith("--"):
            return len(flag) >= MIN_FLAG_PREFIX and any(
                long.startswith(flag) for long in WRITE_LONG_FLAGS
            )
        return any(f in WRITE_SHORT_FLAGS for f in _short_flags(arg, sub))
    return False


def _short_flags(arg: str, sub: str = "") -> list[str]:
    """The letters of a combined short git flag (`-nO` is `n`, `O`), up to a
    letter that takes a value in git subcommand `sub`: what follows it is that
    value, not more flags. A numeric option (`-n5`, `-U3`) takes only digits, so
    a letter after the digits, or in place of them, is read as a flag."""
    if not arg.startswith("-") or arg.startswith("--"):
        return []
    values, numeric = SHORT_VALUE_FLAGS.get(sub, ("", ""))
    letters: list[str] = []
    body = arg[1:]
    for i, char in enumerate(body):
        if char in values:
            break
        letters.append(char)
        if char in numeric:
            rest = body[i + 1 :].lstrip("0123456789")
            return letters + (_short_flags("-" + rest, sub) if rest else [])
    return letters


def _segment_problems(words: list[str], in_scratch: bool) -> tuple[list[str], bool]:
    """Problems with one command (no operators or redirections) and whether the
    working folder is the scratch folder afterwards."""
    if not words:
        return [], in_scratch
    name, args = words[0], words[1:]
    repo_args = [a for a in args if REPO_TOKEN in a]
    if name == "cd":
        if len(args) == 1 and _is_scratch(args[0]):
            return [], True
        return [f"cd goes only into <scratch>: {' '.join(words)}"], in_scratch
    if name in READ_TOOLS:
        return [
            f"{name} writes with {a}" for a in args if _writes_with(name, a)
        ], in_scratch
    if name == "git":
        return _git_problems(args, in_scratch), in_scratch
    if name in ("python3", "python"):
        return _python_problems(args, repo_args, in_scratch), in_scratch
    return [f"{name} is not an allowed command"], in_scratch


def _git_problems(args: list[str], in_scratch: bool) -> list[str]:
    target: str | None = None
    i = 0
    while i < len(args) and args[i].startswith("-"):
        if args[i] == "-C" and i + 1 < len(args):
            target = args[i + 1]
            i += 2
        elif args[i] in GIT_GLOBAL_FLAGS:
            i += 1
        else:
            return [f"git option {args[i]} is not allowed before the subcommand"]
    if i >= len(args):
        return ["git with no subcommand"]
    sub, rest = args[i], args[i + 1 :]
    if sub == "clone":
        positional = [a for a in rest if not a.startswith("-")]
        flags = [a for a in rest if a.startswith("-")]
        if (
            target is not None
            or set(flags) - GIT_CLONE_FLAGS
            or len(positional) != 2
            or positional[0] != REPO_TOKEN
            or not _is_scratch(positional[1])
        ):
            return [
                "git clone is allowed only as: clone [--no-hardlinks] <repo> <scratch>/..."
            ]
        return []
    if target is None:
        if not in_scratch:
            return [f"git {sub} must name its folder with -C <repo> or -C <scratch>"]
    elif target != REPO_TOKEN and not _is_scratch(target):
        return [f"git -C {target} is neither <repo> nor <scratch>"]
    on_scratch = target is None or _is_scratch(target)
    if sub in GIT_SCRATCH_ONLY:
        if not on_scratch or any(REPO_TOKEN in a for a in rest):
            return [f"git {sub} changes files and is allowed only in <scratch>"]
        return []
    if sub == "remote":
        return [] if rest == ["-v"] else ["git remote is allowed only as `remote -v`"]
    if sub not in GIT_READ:
        return [f"git {sub} is not an allowed command"]
    return [f"git {sub} writes with {a}" for a in rest if _writes_with("git", a, sub)]


def _python_problems(
    args: list[str], repo_args: list[str], in_scratch: bool
) -> list[str]:
    i = 0
    while i < len(args) and args[i] in PYTHON_FLAGS:
        i += 1
    if i >= len(args):
        return ["python3 with no script"]
    first = args[i]
    if first != "-c" and PurePosixPath(first).name == "checks.py":
        sub = args[i + 1] if i + 1 < len(args) else ""
        if sub not in CLI_COMMANDS:
            return [f"checks.py has no subcommand {sub!r}"]
        return []
    # Anything else runs a script or the repo's own code: only inside <scratch>.
    if not in_scratch:
        return ["python3 runs code only after `cd <scratch>/...` on the same line"]
    if repo_args:
        return ["python3 code in <scratch> must not name <repo>"]
    return []


def read_only_problems(command: str) -> list[str]:
    """Why a command line is not one the playbook may run; empty when it is.

    The allow-list: read commands on the audited repo (`git` log, show, rev-list,
    rev-parse, ls-files, ls-tree, cat-file, diff-tree, shortlog, grep, `remote -v`;
    cat, head, tail, wc, ls, sort, grep, cut); `git clone` of the repo into
    <scratch> and `git checkout` there; this skill's `checks.py`; and Python
    inside <scratch> after a `cd`. Everything else is refused, as is any
    redirection whose target is not under <scratch> (or /dev/null), a write flag
    (`-o`, `--output`), command substitution, background jobs and subshells. The
    repo is `<repo>` and the scratch folder `<scratch>`.
    """
    if "`" in command or "$(" in command:
        return ["command substitution cannot be checked"]
    try:
        tokens = _tokens(command)
    except ValueError as err:
        return [f"cannot read the command: {err}"]
    problems: list[str] = []
    words: list[str] = []
    in_scratch = False
    i = 0

    def flush() -> None:
        nonlocal words, in_scratch
        found, in_scratch = _segment_problems(words, in_scratch)
        problems.extend(found)
        words = []

    while i < len(tokens):
        token = tokens[i]
        if token in _OPERATORS:
            flush()
        elif token in ("&", "(", ")"):
            problems.append(
                f"{token!r}: background jobs and subshells cannot be checked"
            )
        elif _REDIRECT.match(token):
            target = tokens[i + 1] if i + 1 < len(tokens) else ""
            if "<<" in token:
                problems.append("a here-document cannot be checked")
            elif ">" in token and not (
                _is_scratch(target)
                or target == "/dev/null"
                or (token.endswith("&") and target in ("1", "2"))
            ):
                problems.append(
                    f"redirection writes to {target or 'nothing'}, outside <scratch>"
                )
            i += 1
        elif (
            re.fullmatch(r"\d", token)
            and i + 1 < len(tokens)
            and _REDIRECT.match(tokens[i + 1])
        ):
            pass  # the fd number of `2>`
        else:
            words.append(token)
        i += 1
    flush()
    return problems


_FENCE = re.compile(r"^\s*(`{3,}|~{3,})\s*([\w-]*)")
COMMAND_FENCES = frozenset(["sh", "bash", "shell", "console"])


def commands_of(markdown: str) -> list[str]:
    """The commands a document asks a worker to run: each line of a fenced `sh`
    block (a trailing backslash joins the next line; `#` lines are comments) and
    each inline code span that starts with `$ `. A command written any other way
    is not seen, so the playbook writes every one of them in one of these forms."""
    commands: list[str] = []
    fence: str | None = None
    pending = ""
    for line in markdown.splitlines():
        opened = _FENCE.match(line)
        if opened:
            if fence is None:
                fence = opened.group(2)
            else:
                fence = None
                if pending:
                    commands.append(pending.strip())
                    pending = ""
        elif fence in COMMAND_FENCES:
            if line.strip().startswith("#") or not line.strip():
                continue
            if line.rstrip().endswith("\\"):
                pending += line.strip()[:-1].strip() + " "
            else:
                commands.append((pending + line.strip()).strip())
                pending = ""
        elif fence is None:
            commands += re.findall(r"`\$ ([^`\n]+)`", line)
    return commands


def command_problems(markdown: str) -> list[str]:
    """Every command in a document that is not allowed, with the reason."""
    return [
        f"{problem}: {command}"
        for command in commands_of(markdown)
        for problem in read_only_problems(command)
    ]


# ------------------------------------------------------------------------ CLI


def _load(path: str) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _graph(directory: str, listing: str) -> dict[str, Any]:
    base = Path(directory)
    names = source_files(Path(listing).read_text(encoding="utf-8").splitlines())
    files: dict[str, str] = {}
    unread: list[dict[str, str]] = []
    for name in names:
        try:
            files[name] = (base / name).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as err:
            unread.append({"path": name, "reason": f"cannot be read: {err}"})
    graph = parse_imports(files)
    graph["unparsed"] = sorted(graph["unparsed"] + unread, key=lambda u: u["path"])
    graph["cycles"] = find_cycles(graph["edges"])
    graph["row"] = import_cycle_row(graph)
    return graph


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    graph_cmd = sub.add_parser("graph")
    graph_cmd.add_argument("directory")
    graph_cmd.add_argument("listing")
    diagram_cmd = sub.add_parser("diagram")
    diagram_cmd.add_argument("file")
    diagram_cmd.add_argument("--mermaid", action="store_true")
    diagram_cmd.add_argument("--only", action="append", default=[])
    check_cmd = sub.add_parser("diagram-check")
    check_cmd.add_argument("graph")
    check_cmd.add_argument("svg")
    co_cmd = sub.add_parser("cochange")
    co_cmd.add_argument("file")
    co_cmd.add_argument("--tracked")
    co_cmd.add_argument("--generated", action="append", default=[])
    for name in ("layers", "evaluate", "findings", "report", "commands"):
        cmd = sub.add_parser(name)
        cmd.add_argument("file")
        if name == "findings":
            cmd.add_argument("--repo")
    args = parser.parse_args(argv)
    if args.command == "graph":
        print(json.dumps(_graph(args.directory, args.listing), indent=2))
        return 0
    if args.command == "diagram":
        graph = _load(args.file)
        if args.only:
            graph = subgraph(graph, args.only)
        print(mermaid_source(graph) if args.mermaid else render_svg(graph))
        return 0
    if args.command == "cochange":
        log = Path(args.file).read_text(encoding="utf-8")
        tracked = (
            Path(args.tracked).read_text(encoding="utf-8").splitlines()
            if args.tracked
            else None
        )
        print(
            json.dumps(
                change_coupling(parse_log(log), tracked, args.generated), indent=2
            )
        )
        return 0
    if args.command == "layers":
        print(json.dumps(wrapper_layer_row(_load(args.file)), indent=2))
        return 0
    if args.command == "evaluate":
        print(json.dumps(evaluate(_load(args.file)), indent=2))
        return 0
    if args.command == "diagram-check":
        problems = diagram_problems(
            Path(args.svg).read_text(encoding="utf-8"), _load(args.graph)
        )
    elif args.command == "findings":
        problems = [
            p
            for f in _load(args.file).get("findings", [])
            for p in validate_finding(f, args.repo)
        ]
    elif args.command == "report":
        problems = report_problems(Path(args.file).read_text(encoding="utf-8"))
    else:
        problems = command_problems(Path(args.file).read_text(encoding="utf-8"))
    print(json.dumps({"problems": problems}, indent=2))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
