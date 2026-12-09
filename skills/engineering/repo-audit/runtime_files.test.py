"""The composed repo-audit runs without its evals/ folder (#856).

The eval runner's plugin copy drops evals/ to hide the answer key, so nothing a
run reads may live there. Two checks: no skill file outside evals/ names a path
in it, and the copy `run_evals.export_plugin` makes builds findings.json and the
page end to end.

Standard library and git only. Run:
python3 -B skills/engineering/repo-audit/runtime_files.test.py
"""

from __future__ import annotations

import copy
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[2]
SKILL_REL = HERE.relative_to(REPO)

# Any mention of the evals folder: a path, a link, a quoted or bare path part.
EVALS_REF = re.compile(r"\bevals\b")
# Not read by a run: the eval folder itself, the shared/ bundle (a copy of
# shared/audit/, checked there), caches and tests.
SKIPPED_DIRS = {"evals", "shared", "__pycache__"}


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None, path
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def runtime_files(root: Path) -> list[Path]:
    """Every file a run may read: all files under the skill folder except the
    skipped folders and the tests."""
    out = []
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if not path.is_file() or SKIPPED_DIRS & set(rel.parts[:-1]):
            continue
        if ".test." in path.name:
            continue
        out.append(path)
    return out


def evals_refs(root: Path) -> list[str]:
    hits = []
    for path in runtime_files(root):
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        for n, line in enumerate(text.splitlines(), 1):
            if EVALS_REF.search(line):
                hits.append(f"{path.relative_to(root)}:{n}: {line.strip()[:120]}")
    return hits


class NoEvalsReferences(unittest.TestCase):
    def test_runtime_files_name_no_evals_path(self):
        self.assertEqual(evals_refs(HERE), [])

    def test_check_catches_a_planted_reference(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "stages").mkdir()
            (root / "evals").mkdir()
            (root / "stages" / "x.md").write_text("see [a](../evals/a.py)\n")
            (root / "tool.py").write_text('P = HERE / "evals" / "a.json"\n')
            (root / "bare.py").write_text("P = HERE / evals\n")
            (root / "tool.test.py").write_text('P = HERE / "evals"\n')
            (root / "evals" / "a.py").write_text('P = "evals/"\n')
            self.assertEqual(
                [h.split(":")[0] for h in evals_refs(root)],
                ["bare.py", str(Path("stages") / "x.md"), "tool.py"],
            )


def _worktree_tree() -> str:
    """A git tree of the working copy (tracked and untracked, not ignored),
    written through a throwaway index so the repo's own index is untouched."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    with tempfile.TemporaryDirectory() as tmp:
        env["GIT_INDEX_FILE"] = str(Path(tmp) / "index")

        def git(*args: str) -> str:
            return subprocess.run(
                ["git", "-C", str(REPO), *args],
                env=env,
                check=True,
                capture_output=True,
                text=True,
            ).stdout.strip()

        git("read-tree", "HEAD")
        git("add", "-A")
        return git("write-tree")


class PluginCopyRuns(unittest.TestCase):
    """aggregate.py write, then render.py, from the plugin copy the eval runner
    hands arm D: evals/ removed, nothing from the checkout on the path."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)
        sys.path.insert(0, str(HERE / "evals"))  # run_evals imports findings_check
        try:
            run_evals = _load("_rt_run_evals", HERE / "evals" / "run_evals.py")
        finally:
            sys.path.remove(str(HERE / "evals"))
        plugin = run_evals.export_plugin(_worktree_tree(), cls.dir / "plugin")
        cls.skill = plugin / SKILL_REL
        mf = _load("_rt_migrate", REPO / "shared" / "audit" / "migrate_findings.py")
        planned = _load("_rt_planned", HERE / "evals" / "sample_planned.py")
        cls.v2 = planned.with_planned_methods(
            mf.migrate(
                json.loads((HERE / "evals" / "sample-findings.json").read_text())
            )
        )

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def run_script(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-I", "-B", *args],
            cwd=self.dir,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_copy_has_no_evals_folder(self):
        self.assertTrue((self.skill / "SKILL.md").is_file())
        self.assertFalse((self.skill / "evals").exists())

    def test_aggregate_write_then_render(self):
        sections = {
            k: v for k, v in self.v2.items() if k not in ("schema_version", "findings")
        }
        src = self.dir / "findings-input.json"
        src.write_text(
            json.dumps(
                {
                    "run_id": "abc1234-20261205T1600Z",
                    "skill_commit": "b823dac",
                    "subject_commit": "1234567",
                    "findings": copy.deepcopy(self.v2["findings"]),
                    "sections": sections,
                }
            )
        )
        findings = self.dir / "findings.json"
        proc = self.run_script(
            str(self.skill / "aggregate.py"), "write", str(src), "-o", str(findings)
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

        page = self.dir / "page.html"
        extra = self.skill / "sample-page-extra.json"
        proc = self.run_script(
            str(self.skill / "render.py"), "-o", str(page), str(findings), str(extra)
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("<title>", page.read_text(encoding="utf-8"))

    def test_stage_helpers_load_from_the_copy(self):
        core = _load("_rt_core", self.skill / "findings_core.py")
        self.assertEqual(core.AREA_OWNER["tests"], "code")
        diff = core.diff_runs(self.v2, self.v2, changed=[])
        self.assertEqual(diff["new"], [])
        self.assertIsNotNone(core._load_migrator())


if __name__ == "__main__":
    unittest.main()
