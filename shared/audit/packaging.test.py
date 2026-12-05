"""Packaging tests for the audit helper bundles.

Builds a throwaway repo tree, runs scripts/build-audit-bundles.py against it,
then copies only a skill folder to a separate directory with the source tree
deleted, as a per-skill install would, and checks that helpers resolve through
${CLAUDE_SKILL_DIR}/shared or fail with a clear message. No network, no paid
calls.

Standard library only.

Run: python3 -B shared/audit/packaging.test.py
"""

from __future__ import annotations

import json
import os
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
HELPERS = (
    "status.py",
    "migrate_findings.py",
    "yaml_subset.py",
    "findings.v2.schema.json",
    "fleet-standards.md",
)


class HelperNotFound(Exception):
    """A skill asked for a helper its install does not carry."""


def resolve_helper(name: str, env: dict[str, str]) -> Path:
    """Resolve a helper the way a skill does: only via CLAUDE_SKILL_DIR."""
    skill_dir = env.get("CLAUDE_SKILL_DIR")
    if not skill_dir:
        raise HelperNotFound(
            f"helper {name} not found: CLAUDE_SKILL_DIR is not set; "
            "run the skill through its installed folder"
        )
    path = Path(skill_dir) / "shared" / name
    if not path.is_file():
        raise HelperNotFound(
            f"helper {name} not found in ${{CLAUDE_SKILL_DIR}}/shared ({path.parent}); "
            "run scripts/build-audit-bundles.py"
        )
    return path


def run_script(*args: str, root: Path | None = None) -> subprocess.CompletedProcess:
    cmd = [sys.executable, "-B", str(SCRIPT)]
    if root is not None:
        cmd += ["--root", str(root)]
    return subprocess.run(cmd + list(args), capture_output=True, text=True, check=False)


def snapshot(root: Path) -> dict[str, bytes]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in root.rglob("*")
        if p.is_file()
    }


def clear(path: Path) -> None:
    """Remove a folder, file or symlink without following the link."""
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.exists():
        shutil.rmtree(path)


def make_repo(root: Path) -> None:
    """A repo with real helpers in shared/audit, one audit skill and repo-audit."""
    audit = root / "shared" / "audit"
    audit.mkdir(parents=True)
    for name in HELPERS:
        shutil.copyfile(HERE / name, audit / name)
    (audit / "status.test.py").write_text("raise SystemExit('tests are not bundled')\n")
    (audit / "__pycache__").mkdir()
    (audit / "__pycache__" / "status.cpython-39.pyc").write_bytes(b"\x00")
    for skill in (SKILL_REL, Path("skills") / "engineering" / "repo-audit"):
        (root / skill).mkdir(parents=True)
        (root / skill / "SKILL.md").write_text("---\nname: x\n---\n")


class TempCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)


class BuildTests(TempCase):
    def setUp(self):
        super().setUp()
        self.repo = self.tmp / "repo"
        make_repo(self.repo)
        self.bundle = self.repo / SKILL_REL / "shared"

    def build(self):
        result = run_script(root=self.repo)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_bundles_are_byte_for_byte_copies_without_tests_or_caches(self):
        self.build()
        for name in HELPERS:
            self.assertEqual(
                (self.bundle / name).read_bytes(),
                (self.repo / "shared" / "audit" / name).read_bytes(),
            )
        self.assertEqual(sorted(p.name for p in self.bundle.iterdir()), sorted(HELPERS))

    def test_repo_audit_is_bundled_like_any_audit_skill(self):
        self.build()
        bundle = self.repo / "skills" / "engineering" / "repo-audit" / "shared"
        for name in HELPERS:
            self.assertEqual(
                (bundle / name).read_bytes(),
                (self.repo / "shared" / "audit" / name).read_bytes(),
            )
        self.assertEqual(sorted(p.name for p in bundle.iterdir()), sorted(HELPERS))
        self.assertEqual(run_script("--check", root=self.repo).returncode, 0)

    def test_check_passes_after_build_and_is_stable_on_rebuild(self):
        self.build()
        self.assertEqual(run_script("--check", root=self.repo).returncode, 0)
        before = snapshot(self.repo)
        self.build()
        self.assertEqual(snapshot(self.repo), before)

    def test_build_removes_stale_files(self):
        self.build()
        (self.bundle / "old.py").write_text("x = 1\n")
        self.build()
        self.assertFalse((self.bundle / "old.py").exists())

    def test_build_removes_stale_empty_folders(self):
        self.build()
        (self.bundle / "emptydir").mkdir()
        self.build()
        self.assertFalse((self.bundle / "emptydir").exists())
        self.assertEqual(run_script("--check", root=self.repo).returncode, 0)

    def test_build_replaces_a_file_where_the_source_has_a_subfolder(self):
        sub = self.repo / "shared" / "audit" / "sub"
        sub.mkdir()
        (sub / "data.json").write_text("{}\n")
        self.build()
        clear(self.bundle / "sub")
        (self.bundle / "sub").write_text("a file, not a folder\n")
        self.build()
        self.assertEqual((self.bundle / "sub" / "data.json").read_text(), "{}\n")
        self.assertEqual(run_script("--check", root=self.repo).returncode, 0)

    def test_build_replaces_a_folder_where_the_source_has_a_file(self):
        self.build()
        clear(self.bundle / "status.py")
        (self.bundle / "status.py").mkdir()
        (self.bundle / "status.py" / "junk").write_text("x\n")
        self.build()
        self.assertTrue((self.bundle / "status.py").is_file())
        self.assertEqual(run_script("--check", root=self.repo).returncode, 0)

    def test_build_replaces_non_copies_and_never_touches_the_source(self):
        source = self.repo / "shared" / "audit"

        def link_folder():
            self.bundle.symlink_to(source)

        def link_file():
            self.build()
            (self.bundle / "status.py").unlink()
            (self.bundle / "status.py").symlink_to(source / "status.py")

        def plain_file():
            self.bundle.write_text("not a folder\n")

        for label, setup in (
            ("symlinked folder", link_folder),
            ("symlinked file", link_file),
            ("regular file", plain_file),
        ):
            with self.subTest(label):
                clear(self.bundle)
                setup()
                before = snapshot(source)
                self.build()
                self.assertEqual(snapshot(source), before)
                self.assertTrue((source / "status.test.py").exists())
                self.assertFalse(self.bundle.is_symlink())
                self.assertTrue(self.bundle.is_dir())
                for name in HELPERS:
                    self.assertFalse((self.bundle / name).is_symlink())
                    self.assertEqual(
                        (self.bundle / name).read_bytes(), (source / name).read_bytes()
                    )
                self.assertEqual(run_script("--check", root=self.repo).returncode, 0)


class SymlinkedSkillTests(TempCase):
    """A symlinked skill or bucket folder is an error and is never written through."""

    def setUp(self):
        super().setUp()
        self.repo = self.tmp / "repo"
        make_repo(self.repo)
        (self.repo / "skills" / "engineering" / "plain-skill").mkdir()
        self.outside = self.tmp / "outside"
        (self.outside / "real-audit").mkdir(parents=True)
        (self.outside / "marker.txt").write_text("untouched\n")
        self.bucket = self.repo / "skills" / "engineering"
        self.plain = self.bucket / "plain-skill"  # not an audit folder: never bundled

    def links(self):
        return (
            (
                "outside folder",
                self.bucket / "evil-audit",
                self.outside,
                "engineering/evil-audit",
            ),
            (
                "alias of a non-audit skill",
                self.bucket / "alias-audit",
                self.plain,
                "engineering/alias-audit",
            ),
            (
                "dangling",
                self.bucket / "dangling-audit",
                self.tmp / "nonexistent",
                "engineering/dangling-audit",
            ),
            (
                "symlinked bucket",
                self.repo / "skills" / "linked",
                self.outside,
                "linked",
            ),
        )

    def test_check_and_build_refuse_to_use_a_symlinked_skill_folder(self):
        for label, link, target, shown in self.links():
            with self.subTest(label):
                link.symlink_to(target)
                self.addCleanup(link.unlink, missing_ok=True)
                expected = f"skills/{shown}: symlink, not a skill folder"
                outside_before = snapshot(self.outside)
                plain_before = snapshot(self.plain)

                check = run_script("--check", root=self.repo)
                self.assertEqual(check.returncode, 1)
                self.assertIn(expected, check.stderr)

                build = run_script(root=self.repo)
                self.assertEqual(build.returncode, 1)
                self.assertIn(expected, build.stderr)

                self.assertEqual(snapshot(self.outside), outside_before)
                self.assertEqual(snapshot(self.plain), plain_before)
                self.assertFalse((self.plain / "shared").exists())
                self.assertFalse((self.outside / "shared").exists())
                self.assertFalse((self.outside / "real-audit" / "shared").exists())
                for name in HELPERS:  # the real skill is still bundled
                    self.assertTrue((self.repo / SKILL_REL / "shared" / name).is_file())
                link.unlink()
                clear(self.repo / SKILL_REL / "shared")


class SymlinkedRootTests(TempCase):
    """A symlinked skills root or source folder is refused before any write."""

    def test_symlinked_skills_root_is_an_error_and_never_written_through(self):
        repo = self.tmp / "repo"
        (repo / "shared").mkdir(parents=True)
        shutil.copytree(
            HERE,
            repo / "shared" / "audit",
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        real = self.tmp / "outside" / "real"
        (real / "eng" / "x-audit").mkdir(parents=True)
        (repo / "skills").symlink_to(real)
        before = snapshot(real)
        for args in (("--check",), ()):
            with self.subTest(args):
                result = run_script(*args, root=repo)
                self.assertEqual(result.returncode, 1)
                self.assertIn("skills: symlink, not a skill folder", result.stderr)
                self.assertEqual(snapshot(real), before)
                self.assertFalse((real / "eng" / "x-audit" / "shared").exists())

    def test_symlinked_or_missing_source_is_an_error_and_keeps_the_bundles(self):
        repo = self.tmp / "repo"
        make_repo(repo)
        self.assertEqual(run_script(root=repo).returncode, 0)
        bundle = repo / SKILL_REL / "shared"
        elsewhere = self.tmp / "elsewhere"
        shutil.move(str(repo / "shared" / "audit"), elsewhere)
        elsewhere_before = snapshot(elsewhere)
        for label, setup in (
            (
                "symlinked source",
                lambda: (repo / "shared" / "audit").symlink_to(elsewhere),
            ),
            ("missing source", lambda: None),
        ):
            with self.subTest(label):
                clear(repo / "shared" / "audit")
                setup()
                before = snapshot(bundle)
                for args in (("--check",), ()):
                    result = run_script(*args, root=repo)
                    self.assertEqual(result.returncode, 1)
                    self.assertIn("shared/audit: ", result.stderr)
                    self.assertEqual(snapshot(bundle), before)
                    self.assertEqual(snapshot(elsewhere), elsewhere_before)


class CheckTests(TempCase):
    def setUp(self):
        super().setUp()
        self.repo = self.tmp / "repo"
        make_repo(self.repo)
        self.assertEqual(run_script(root=self.repo).returncode, 0)
        self.bundle = self.repo / SKILL_REL / "shared"

    def test_check_reports_each_kind_of_drift_and_writes_nothing(self):
        def remove(b: Path):
            (b / "status.py").unlink()

        def modify(b: Path):
            with (b / "status.py").open("a") as f:
                f.write("# local edit\n")

        def add_stale(b: Path):
            (b / "old.py").write_text("x = 1\n")

        source = self.repo / "shared" / "audit"

        def link_folder(b: Path):
            clear(b)
            b.symlink_to(source)

        def link_file(b: Path):
            (b / "status.py").unlink()
            (b / "status.py").symlink_to(source / "status.py")

        def plain_file(b: Path):
            clear(b)
            b.write_text("not a folder\n")

        def empty_folder(b: Path):
            (b / "emptydir").mkdir()

        def link_cache_dir(b: Path):
            (b / "__pycache__").symlink_to(source)

        for label, mutate, name, kind in (
            ("missing", remove, "status.py", "missing"),
            ("modified", modify, "status.py", "differs"),
            ("stale", add_stale, "old.py", "stale"),
            ("symlinked folder", link_folder, "", "symlink, not a copy"),
            ("symlinked file", link_file, "status.py", "symlink, not a copy"),
            ("regular file", plain_file, "", "not a folder"),
            ("empty stale folder", empty_folder, "emptydir", "stale folder"),
            (
                "symlinked cache folder",
                link_cache_dir,
                "__pycache__",
                "symlink, not a copy",
            ),
        ):
            with self.subTest(label):
                clear(self.bundle)
                self.assertEqual(run_script(root=self.repo).returncode, 0)
                mutate(self.bundle)
                before = snapshot(self.repo)
                result = run_script("--check", root=self.repo)
                self.assertEqual(result.returncode, 1)
                where = f"{SKILL_REL.as_posix()}/shared" + (f"/{name}" if name else "")
                self.assertIn(f"{where}: {kind}", result.stderr)
                self.assertEqual(snapshot(self.repo), before)

    def test_check_reports_a_skill_with_no_bundle_yet(self):
        shutil.rmtree(self.bundle)
        result = run_script("--check", root=self.repo)
        self.assertEqual(result.returncode, 1)
        for name in HELPERS:
            self.assertIn(f"shared/{name}: missing", result.stderr)

    def test_committed_bundles_in_this_repo_are_current(self):
        result = run_script("--check")
        self.assertEqual(result.returncode, 0, result.stderr)


class InstalledSkillTests(TempCase):
    """A skill folder copied alone, with the source checkout gone."""

    def setUp(self):
        super().setUp()
        repo = self.tmp / "checkout"
        make_repo(repo)
        self.assertEqual(run_script(root=repo).returncode, 0)
        self.plugin = self.tmp / "plugin"
        shutil.copytree(
            repo / "skills", self.plugin / "skills"
        )  # plugin tree, no shared/
        self.installed = self.tmp / "installed" / "example-audit"
        shutil.copytree(repo / SKILL_REL, self.installed)
        shutil.rmtree(repo)
        self.env = {"CLAUDE_SKILL_DIR": str(self.installed)}

    def import_helper(self, skill_dir: Path) -> str:
        """Import status.py from the resolved path in a clean interpreter."""
        helper = resolve_helper("status.py", {"CLAUDE_SKILL_DIR": str(skill_dir)})
        code = (
            "import sys; sys.path.insert(0, sys.argv[1]); import status; "
            "print(status.__file__, status.validate_check_status('pass'))"
        )
        result = subprocess.run(
            [sys.executable, "-I", "-c", code, str(helper.parent)],
            capture_output=True,
            text=True,
            check=False,
            cwd=self.tmp,
            env={k: v for k, v in os.environ.items() if k != "PYTHONPATH"},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_installed_skill_finds_helper_and_data_files(self):
        self.assertEqual(
            resolve_helper("status.py", self.env).parent, self.installed / "shared"
        )
        schema = json.loads(
            resolve_helper("findings.v2.schema.json", self.env).read_text()
        )
        self.assertIsInstance(schema, dict)

    def test_bundled_helper_works_with_checkout_absent(self):
        out = self.import_helper(self.installed)
        self.assertTrue(out.startswith(str(self.installed / "shared")), out)
        self.assertTrue(out.endswith("pass\n"), out)

    def test_helper_works_from_a_plugin_tree_copy(self):
        skill = self.plugin / SKILL_REL
        self.assertTrue(self.import_helper(skill).startswith(str(skill / "shared")))

    def test_missing_helper_fails_with_a_clear_message(self):
        for label, name, env in (
            ("never bundled", "nope.py", self.env),
            ("tests are not bundled", "status.test.py", self.env),
            ("no skill dir", "status.py", {}),
        ):
            with self.subTest(label), self.assertRaises(HelperNotFound) as cm:
                resolve_helper(name, env)
            msg = str(cm.exception)
            self.assertIn(name, msg)
            if env:
                self.assertIn("${CLAUDE_SKILL_DIR}/shared", msg)
                self.assertIn("scripts/build-audit-bundles.py", msg)
            else:
                self.assertIn("CLAUDE_SKILL_DIR is not set", msg)


class RepoAuditInstallTests(TempCase):
    """The real repo-audit folder copied alone loads its own findings migrator."""

    def test_copied_repo_audit_loads_the_migrator_and_migrates_a_v1_document(self):
        installed = self.tmp / "installed" / "repo-audit"
        shutil.copytree(
            REPO / "skills" / "engineering" / "repo-audit",
            installed,
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        code = (
            "import importlib.util, json, sys\n"
            "from pathlib import Path\n"
            "root = Path(sys.argv[1])\n"
            "spec = importlib.util.spec_from_file_location(\n"
            "    'findings_check', root / 'evals' / 'findings_check.py')\n"
            "fc = importlib.util.module_from_spec(spec)\n"
            "sys.modules['findings_check'] = fc\n"
            "spec.loader.exec_module(fc)\n"
            "first = fc._migrator_candidates()[0]\n"
            "migrator = fc._load_migrator()\n"
            "v1 = json.loads((root / 'evals' / 'sample-findings.json').read_text())\n"
            "migrated = fc._migrated(v1)\n"
            "print(json.dumps({\n"
            "    'first': str(first),\n"
            "    'exists': first.is_file(),\n"
            "    'loaded_from': getattr(migrator, '__file__', None),\n"
            "    'v1_has_no_version': 'schema_version' not in v1,\n"
            "    'version': migrated and migrated.get('schema_version'),\n"
            "}))\n"
        )
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-c", code, str(installed)],
            capture_output=True,
            text=True,
            check=False,
            cwd=self.tmp,
            env={k: v for k, v in os.environ.items() if k != "PYTHONPATH"},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        out = json.loads(result.stdout)
        shown = installed.resolve() / "shared" / "migrate_findings.py"
        self.assertEqual(Path(out["first"]).resolve(), shown)
        self.assertTrue(out["exists"])
        self.assertEqual(Path(out["loaded_from"]).resolve(), shown)
        self.assertTrue(out["v1_has_no_version"])
        self.assertEqual(out["version"], 2)


class ModuleFolderTests(TempCase):
    """A module folder with no SKILL.md (test-audit, #794) is bundled like a skill."""

    def test_a_folder_with_no_skill_md_is_bundled_checked_and_reads_its_own_shared(
        self,
    ):
        repo = self.tmp / "checkout"
        make_repo(repo)
        module = Path("skills") / "engineering" / "example-module-audit"
        (repo / module).mkdir(parents=True)
        (repo / module / "playbook.md").write_text("# a module playbook\n")
        (repo / module / "probe.py").write_text(
            "import importlib.util, sys\n"
            "from pathlib import Path\n"
            "path = Path(__file__).resolve().parent / 'shared' / 'status.py'\n"
            "spec = importlib.util.spec_from_file_location('status', path)\n"
            "mod = importlib.util.module_from_spec(spec)\n"
            "sys.modules['status'] = mod\n"
            "spec.loader.exec_module(mod)\n"
            "print(path, mod.validate_check_status('pass'))\n"
        )
        self.assertFalse((repo / module / "SKILL.md").exists())
        self.assertEqual(run_script(root=repo).returncode, 0)
        for name in HELPERS:
            self.assertEqual(
                (repo / module / "shared" / name).read_bytes(),
                (repo / "shared" / "audit" / name).read_bytes(),
            )
        self.assertEqual(run_script("--check", root=repo).returncode, 0)
        installed = self.tmp / "installed" / "module"
        shutil.copytree(repo / module, installed)
        shutil.rmtree(repo)
        result = subprocess.run(
            [sys.executable, "-I", "-B", str(installed / "probe.py")],
            capture_output=True,
            text=True,
            check=False,
            cwd=self.tmp,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        shown = installed.resolve() / "shared" / "status.py"
        self.assertEqual(result.stdout, f"{shown} pass\n")


if __name__ == "__main__":
    unittest.main()
