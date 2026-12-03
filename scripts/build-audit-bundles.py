"""Bundle shared/audit/ into each audit skill folder.

A per-skill install copies only the skill folder, so repo-level files such as
shared/audit/ are absent there. Helpers are authored once in shared/audit/ and
copied byte for byte to <skill>/shared/; a skill reads them through
${CLAUDE_SKILL_DIR}/shared/<file>. The bundles are committed and the gate runs
`--check` to fail on drift.

Targets: every skills/*/*-audit/ folder except repo-audit (excluded until it
becomes the orchestrator). Bundled: every file under shared/audit/ except
*.test.py and caches (__pycache__, *.pyc).

Usage:
    python3 scripts/build-audit-bundles.py          write the bundles
    python3 scripts/build-audit-bundles.py --check  report drift, write nothing
    --root DIR                                      repo root (default: this repo)

Standard library only.
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
from collections.abc import Sequence
from pathlib import Path

DEFAULT_ROOT = Path(__file__).resolve().parent.parent
EXCLUDED_SKILLS = frozenset({"repo-audit"})
BUNDLE_DIR = "shared"


def _is_cache(rel: Path) -> bool:
    return "__pycache__" in rel.parts or rel.suffix == ".pyc"


def _files(base: Path) -> dict[str, Path]:
    """Relative posix path -> file, for every non-cache file under `base`."""
    if not base.is_dir():
        return {}
    return {
        p.relative_to(base).as_posix(): p
        for p in sorted(base.rglob("*"))
        if p.is_file() and not _is_cache(p.relative_to(base))
    }


def source_files(root: Path) -> tuple[dict[str, Path], list[str]]:
    """Bundled files of shared/audit/, plus errors when it cannot be trusted.

    A symlinked `shared` or `shared/audit`, or a missing one, yields no files
    and an error, so a build never treats it as "everything is stale".
    """
    for part in (root / "shared", root / "shared" / "audit"):
        shown = part.relative_to(root).as_posix()
        if part.is_symlink():
            return {}, [f"{shown}: symlink, not a source folder"]
        if not part.is_dir():
            return {}, [f"{shown}: not a folder"]
    files = {
        rel: p
        for rel, p in _files(root / "shared" / "audit").items()
        if not rel.endswith(".test.py")
    }
    return files, []


def discover(root: Path) -> tuple[list[Path], list[str]]:
    """Real skills/*/*-audit folders to bundle, plus symlinked ones as errors.

    A symlinked bucket or skill folder is never entered: writing through it
    could land outside the repo or in an excluded skill.
    """
    targets: list[Path] = []
    problems: list[str] = []
    skills = root / "skills"
    if skills.is_symlink():
        return targets, ["skills: symlink, not a skill folder"]
    if not skills.is_dir():
        return targets, problems
    for bucket in sorted(skills.iterdir()):
        if bucket.is_symlink():
            problems.append(f"skills/{bucket.name}: symlink, not a skill folder")
            continue
        if not bucket.is_dir():
            continue
        for d in sorted(bucket.iterdir()):
            if not d.name.endswith("-audit") or d.name in EXCLUDED_SKILLS:
                continue
            shown = d.relative_to(root).as_posix()
            if d.is_symlink():
                problems.append(f"{shown}: symlink, not a skill folder")
            elif d.is_dir():
                targets.append(d)
    return targets, problems


class Bundle:
    """What is in one <skill>/shared/ folder. Symlinks are never followed."""

    def __init__(self, path: Path):
        self.path = path
        self.files: dict[str, Path] = {}  # regular files
        self.dirs: set[str] = set()  # real folders, relative to the bundle
        # Entries that are not real copies: (relative path, entry, reason); ""
        # is the bundle folder itself.
        self.bad: list[tuple[str, Path, str]] = []
        if path.is_symlink():
            self.bad.append(("", path, "symlink, not a copy"))
        elif path.exists() and not path.is_dir():
            self.bad.append(("", path, "not a folder"))
        elif path.is_dir():
            self._walk()

    def _walk(self) -> None:
        for dirpath, dirnames, filenames in os.walk(self.path, followlinks=False):
            for name in sorted(dirnames + filenames):
                p = Path(dirpath) / name
                rel_path = p.relative_to(self.path)
                rel = rel_path.as_posix()
                if p.is_symlink():
                    self.bad.append((rel, p, "symlink, not a copy"))
                elif _is_cache(rel_path):
                    continue
                elif p.is_dir():
                    self.dirs.add(rel)
                elif p.is_file():
                    self.files[rel] = p

    @property
    def unusable(self) -> bool:
        return any(rel == "" for rel, _, _ in self.bad)


def _label(shown: str, rel: str) -> str:
    return f"{shown}/{BUNDLE_DIR}/{rel}" if rel else f"{shown}/{BUNDLE_DIR}"


def _source_dirs(source: dict[str, Path]) -> set[str]:
    return {
        parent.as_posix()
        for rel in source
        for parent in Path(rel).parents
        if parent.as_posix() != "."
    }


def _stale_dirs(bundle: Bundle, source: dict[str, Path]) -> list[str]:
    """Bundle folders that hold nothing from the source, deepest first."""
    wanted = _source_dirs(source)
    return sorted((d for d in bundle.dirs if d not in wanted), reverse=True)


def drift(root: Path, skills: list[Path], found: list[str]) -> list[str]:
    """One message per missing, different, stale or non-copy bundled path."""
    source, source_problems = source_files(root)
    problems = [*found, *source_problems]
    if source_problems:
        return problems
    for skill in skills:
        bundle = Bundle(skill / BUNDLE_DIR)
        shown = skill.relative_to(root).as_posix()
        for rel, _, reason in bundle.bad:
            problems.append(f"{_label(shown, rel)}: {reason}")
        if bundle.unusable:
            continue
        linked = {rel for rel, _, _ in bundle.bad}
        for rel, src in source.items():
            dest = bundle.files.get(rel)
            if dest is None:
                if rel not in linked:
                    problems.append(f"{_label(shown, rel)}: missing")
            elif dest.read_bytes() != src.read_bytes():
                problems.append(
                    f"{_label(shown, rel)}: differs from shared/audit/{rel}"
                )
        for rel in sorted(set(bundle.files) - set(source)):
            problems.append(f"{_label(shown, rel)}: stale (not in shared/audit/)")
        for rel in sorted(_stale_dirs(bundle, source)):
            problems.append(
                f"{_label(shown, rel)}: stale folder (not in shared/audit/)"
            )
    return problems


def build(
    root: Path, skills: list[Path], found: list[str]
) -> tuple[list[str], list[str]]:
    """Write every bundle and remove stale paths: (changes, errors).

    Only paths inside <skill>/shared/ are written or removed. A symlink, or a
    file where a folder belongs (and the reverse), is replaced: a link is
    unlinked, never its target. Symlinked skill folders are errors and are
    never entered. An untrustworthy source folder aborts before any write.
    """
    source, source_problems = source_files(root)
    errors = [*found, *source_problems]
    changed: list[str] = []
    if source_problems:
        return changed, errors
    for skill in skills:
        path = skill / BUNDLE_DIR
        bundle = Bundle(path)
        shown = skill.relative_to(root).as_posix()
        for rel, entry, reason in bundle.bad:
            entry.unlink()
            changed.append(f"{_label(shown, rel)}: replaced ({reason})")
        for rel in sorted(set(bundle.files) - set(source)):
            bundle.files[rel].unlink()
            changed.append(f"{_label(shown, rel)}: removed (stale)")
        for rel in _stale_dirs(bundle, source):
            if (path / rel).is_dir():
                shutil.rmtree(path / rel)
                changed.append(f"{_label(shown, rel)}: removed (stale folder)")
        for rel, src in source.items():
            data = src.read_bytes()
            dest = path / rel
            if rel in bundle.files and dest.read_bytes() == data:
                continue
            if dest.is_dir():
                shutil.rmtree(dest)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            changed.append(f"{_label(shown, rel)}: written")
    return changed, errors


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument(
        "--check", action="store_true", help="report drift, write nothing"
    )
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT, help="repo root")
    args = parser.parse_args(argv)
    root = args.root.resolve()

    skills, found = discover(root)
    if args.check:
        problems = drift(root, skills, found)
        if problems:
            print("audit bundles are out of date:", file=sys.stderr)
            for p in problems:
                print(f"  {p}", file=sys.stderr)
            print("run: python3 scripts/build-audit-bundles.py", file=sys.stderr)
            return 1
        print(f"audit bundles up to date ({len(skills)} skill folders)")
        return 0

    changed, errors = build(root, skills, found)
    for line in changed:
        print(line)
    print(f"{len(changed)} file changes across {len(skills)} skill folders")
    if errors:
        for e in errors:
            print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
