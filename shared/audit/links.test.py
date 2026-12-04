"""Check that the bundled Markdown in shared/audit/ links only inside its bundle.

A skill installed on its own carries just its folder, with shared/audit/ copied
to <skill>/shared/. A relative link that leaves that folder (to a repo ADR, to
another skill) resolves in the checkout and nowhere else, and the committed
bundles sit at a different depth from shared/audit/, so it breaks there too.
This builds a bundle exactly as scripts/build-audit-bundles.py places it, copies
the skill folder alone with the checkout deleted, and fails for each bundled
Markdown link that does not resolve to a file inside <skill>/shared/, or whose
#anchor names no heading. Forms checked: inline `[x](path)`, reference
definitions `[x]: path`, angle-bracket targets and HTML `href`. Absolute URLs
are not checked (no network).

Standard library only.

Run: python3 -B shared/audit/links.test.py
"""

from __future__ import annotations

import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
SCRIPT = REPO / "scripts" / "build-audit-bundles.py"
SKILL_REL = Path("skills") / "engineering" / "example-audit"

FENCE = re.compile(r"^\s*(```|~~~)")
HEADING = re.compile(r"^#{1,6}\s+(.*?)\s*#*\s*$")
CODE_SPAN = re.compile(r"`[^`\n]*`")
MD_LINK_TEXT = re.compile(r"\[([^\]]*)\]\([^)]*\)")
SCHEME = re.compile(r"[a-z][a-z0-9+.-]*:", re.IGNORECASE)
TARGETS = (
    re.compile(r"\]\(\s*<?([^)\s>]+)"),  # inline, with or without <>
    re.compile(r"^\s{0,3}\[[^\]]+\]:\s*<?([^\s>]+)"),  # reference definition
    re.compile(r"""\bhref\s*=\s*["']([^"']+)["']""", re.IGNORECASE),  # HTML
)


def outside_fences(text: str) -> list[str]:
    kept: list[str] = []
    fence = ""
    for line in text.split("\n"):
        m = FENCE.match(line)
        if m:
            if not fence:
                fence = m.group(1)
            elif m.group(1) == fence:
                fence = ""
            continue
        if not fence:
            kept.append(line)
    return kept


def slug(heading: str) -> str:
    """GitHub's heading anchor: lowercase, drop punctuation, spaces to hyphens."""
    text = MD_LINK_TEXT.sub(r"\1", heading).replace("`", "")
    text = re.sub(r"[*_]", "", text).strip().lower()
    text = re.sub(r"[^\w\- ]", "", text)
    return text.replace(" ", "-")


def anchors(path: Path) -> set[str]:
    """Every heading anchor in a Markdown file, with GitHub's -1, -2 suffixes."""
    seen: dict[str, int] = {}
    found: set[str] = set()
    for line in outside_fences(path.read_text(encoding="utf-8")):
        m = HEADING.match(line)
        if not m:
            continue
        base = slug(m.group(1))
        n = seen.get(base, 0)
        seen[base] = n + 1
        found.add(base if n == 0 else f"{base}-{n}")
    return found


def check_bundle(bundle: Path) -> list[str]:
    """One message per relative link in `bundle` that leaves it or is broken."""
    bundle = bundle.resolve()
    errors: list[str] = []
    cache: dict[Path, set[str]] = {}
    for md in sorted(bundle.rglob("*.md")):
        lines = outside_fences(md.read_text(encoding="utf-8"))
        for lineno, line in enumerate(lines, 1):
            line = CODE_SPAN.sub("", line)
            for pattern in TARGETS:
                for target in pattern.findall(line):
                    if SCHEME.match(target):
                        continue  # https:, mailto:, ...
                    where = f"{md.relative_to(bundle)}: {target}"
                    path_part, _, anchor = target.partition("#")
                    if path_part.startswith("/"):
                        errors.append(f"{where}: absolute path, not a bundle file")
                        continue
                    dest = md if not path_part else (md.parent / path_part).resolve()
                    if not dest.is_relative_to(bundle):
                        errors.append(f"{where}: leaves the bundle")
                    elif not dest.is_file():
                        errors.append(f"{where}: no such file")
                    elif anchor and dest.suffix == ".md":
                        if dest not in cache:
                            cache[dest] = anchors(dest)
                        if anchor not in cache[dest]:
                            errors.append(f"{where}: no heading with that anchor")
    return errors


def install_bundle(tmp: Path, extra: dict[str, str] | None = None) -> Path:
    """Build a bundle as the script does, copy the skill folder alone, drop the repo.

    `extra` adds Markdown files to the source shared/audit/ first. Returns the
    installed <skill>/shared/ folder.
    """
    repo = tmp / "checkout"
    audit = repo / "shared" / "audit"
    shutil.copytree(
        HERE,
        audit,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.test.py"),
    )
    for name, text in (extra or {}).items():
        (audit / name).write_text(text, encoding="utf-8")
    (repo / SKILL_REL).mkdir(parents=True)
    (repo / SKILL_REL / "SKILL.md").write_text("---\nname: x\n---\n", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-B", str(SCRIPT), "--root", str(repo)],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise AssertionError(result.stderr)
    installed = tmp / "installed" / "example-audit"
    shutil.copytree(repo / SKILL_REL, installed)
    shutil.rmtree(repo)
    return installed / "shared"


class BundledLinkTests(unittest.TestCase):
    def test_every_relative_link_in_the_installed_bundle_resolves_inside_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            bundle = install_bundle(Path(tmp))
            self.assertTrue(list(bundle.glob("*.md")), "no bundled Markdown found")
            self.assertEqual(check_bundle(bundle), [])

    def test_a_link_that_leaves_the_bundle_fails_in_every_link_form(self):
        planted = (
            "# Planted\n\n"
            "[inline](../../docs/adr/0024-x.md) "
            "[angle](<../../skills/engineering/repo-audit/rubric.md>) "
            "[up](../SKILL.md) [root](/docs/x.md)\n\n"
            "[ref]: ../../docs/adr/0024-x.md\n\n"
            '<a href="../../README.md">html</a>\n'
        )
        with tempfile.TemporaryDirectory() as tmp:
            errors = check_bundle(install_bundle(Path(tmp), {"planted.md": planted}))
        self.assertEqual(
            sorted(errors),
            sorted(
                [
                    "planted.md: ../../docs/adr/0024-x.md: leaves the bundle",
                    (
                        "planted.md: ../../skills/engineering/repo-audit/rubric.md: "
                        "leaves the bundle"
                    ),
                    "planted.md: ../SKILL.md: leaves the bundle",
                    "planted.md: /docs/x.md: absolute path, not a bundle file",
                    "planted.md: ../../docs/adr/0024-x.md: leaves the bundle",
                    "planted.md: ../../README.md: leaves the bundle",
                ]
            ),
        )

    def test_links_that_stay_inside_or_point_off_site_pass(self):
        ok = (
            "# Top\n\n## Two words\n\n"
            "[a](status.py) [b](#top) [c](#two-words) [d](planted-ok.md#top) "
            "[e](https://github.com/dividedby/skills/blob/main/README.md) "
            "[f](mailto:a@example.com) <https://example.com/x> "
            "`[code](../../skipped.md)` <placeholder>\n\n"
            "```text\n[fenced](../../skipped.md)\n```\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            errors = check_bundle(install_bundle(Path(tmp), {"planted-ok.md": ok}))
        self.assertEqual(errors, [])

    def test_a_missing_file_or_anchor_fails(self):
        bad = "# Top\n\n[gone](nope.md) [miss](#absent) [other](fleet-standards.md#nope)\n"
        with tempfile.TemporaryDirectory() as tmp:
            errors = check_bundle(install_bundle(Path(tmp), {"planted-bad.md": bad}))
        self.assertEqual(
            errors,
            [
                "planted-bad.md: nope.md: no such file",
                "planted-bad.md: #absent: no heading with that anchor",
                "planted-bad.md: fleet-standards.md#nope: no heading with that anchor",
            ],
        )


if __name__ == "__main__":
    unittest.main()
