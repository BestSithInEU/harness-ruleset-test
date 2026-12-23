"""Upgrades between two small releases, then the manifest of this one."""

import contextlib
import io
import os
import shutil
import sys
import unittest
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))

import initcmd  # noqa: E402
import tamper  # noqa: E402
import upgrade  # noqa: E402
import util  # noqa: E402
from test_fingerprint import git, make_repo, write  # noqa: E402
from test_init import IS_BUILD_REPO  # noqa: E402

CHECKS = '[settings]\nbase_ref = "main"\n[[check]]\nname = "own"\ntier = "fast"\nrun = "true"\n'
TESTS = "def test_a(): pass\n"
V1 = {"kit/a.py": "1", "kit/gone.py": "1", "kit/changed_gone.py": "1", "rules/shipped.yml": "1", "rules/edited.yml": "1",
      "rules/unwanted.yml": "1", "rules/both.yml": "1", "presets/python.toml": "1", "kit/tests/test_a.py": TESTS * 2,
      "install/dot-codex/hooks.json": "1", "install/AGENTS.md": "1", "install/mise.toml": "1",
      "checks.toml": "version = 1\n", "lessons/0001-example.md": "1", "lessons/README.md": "1"}
V2 = {**{name: "2" for name in V1}, "kit/new.py": "2", "rules/edited.yml": "1", "kit/tests/test_a.py": TESTS,
      "install/new.md": "2", "checks.toml": "version = 1\n"}
del V2["kit/gone.py"], V2["kit/changed_gone.py"]


class UpgradeTests(unittest.TestCase):
    def setUp(self):
        self.root = make_repo(self, commit=False)
        self.new = self.root.parent / "new"
        for root, files, version in ((self.root, V1, "1.0.0"), (self.new, V2, "1.1.0")):
            for name, text in files.items():
                write(root, f"agent/{name}", text)
            upgrade.write_manifest(root, version)
        # What the project did with it.
        write(self.root, "agent/checks.toml", CHECKS)
        for name in ("rules/edited.yml", "rules/both.yml", "kit/changed_gone.py", "lessons/0001-example.md",
                     "rules/own.yml", "lessons/0002-own.md"):
            write(self.root, f"agent/{name}", "mine")
        (self.root / "agent/rules/unwanted.yml").unlink()
        write(self.root, ".codex/hooks.json", "1")
        write(self.root, "AGENTS.md", "mine")
        self.commit()
        patcher = mock.patch.object(upgrade, "SOURCE", self.new)
        patcher.start()
        self.addCleanup(patcher.stop)

    def commit(self):
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "--allow-empty", "-m", "x")

    def run_main(self, *args):
        before = os.getcwd()
        os.chdir(self.root)
        try:
            with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
                code = upgrade.main(list(args))
        finally:
            os.chdir(before)
        self.out = out.getvalue() + err.getvalue()
        return code

    def read(self, name):
        path = self.root / name
        return path.read_text(encoding="utf-8") if path.exists() else None

    def manifest(self, root):
        result = upgrade.read_manifest(root)
        if result is None:
            self.fail(f"missing release manifest in {root}")
        return result

    def test_replaces_its_own_files_and_keeps_the_others(self):
        self.assertEqual(self.run_main(), 1)  # something is left to merge
        expected = {
            "agent/kit/a.py": "2", "agent/kit/new.py": "2", "agent/kit/gone.py": None, "agent/rules/shipped.yml": "2",
            "agent/lessons/README.md": "2", ".codex/hooks.json": "2",
            "agent/rules/edited.yml": "mine", "agent/rules/both.yml": "mine", "agent/kit/changed_gone.py": "mine",
            "agent/rules/unwanted.yml": None, "agent/rules/own.yml": "mine", "agent/checks.toml": CHECKS,
            "agent/lessons/0001-example.md": "mine", "agent/lessons/0002-own.md": "mine", "AGENTS.md": "mine",
            "mise.toml": None, "new.md": None,
            ".agent-state/upgrade/1.1.0/agent/rules/both.yml": "2", ".agent-state/upgrade/1.1.0/AGENTS.md": "2",
            ".agent-state/upgrade/1.1.0/agent/rules/edited.yml": None, ".agent-state/upgrade/running": None,
        }
        self.assertEqual({name: self.read(name) for name in expected}, expected)
        for text in ("1.0.0 -> 1.1.0", "MERGE BY HAND: AGENTS.md", "MERGE BY HAND: agent/rules/both.yml",
                     "Codex", "agent/presets/python.toml", "`init` installs it: new.md", "changed_gone.py"):
            self.assertIn(text, self.out)

    def test_open_merges_are_not_forgotten(self):
        self.run_main()
        write(self.root, ".agent-state/upgrade/1.1.0/AGENTS.md", "half merged")
        self.commit()
        self.assertEqual(self.run_main(), 1)
        write(self.new, "agent/kit/a.py", "3")
        upgrade.write_manifest(self.new, "1.2.0")
        self.assertEqual(self.run_main(), 1)
        self.assertIn("MERGE BY HAND: AGENTS.md", self.out)
        self.assertEqual(self.read(".agent-state/upgrade/1.1.0/AGENTS.md"), "half merged")
        self.assertEqual(set(upgrade.still_pending(self.root)), {"AGENTS.md", "agent/rules/both.yml"})
        write(self.root, "AGENTS.md", "merged")
        write(self.root, "agent/rules/both.yml", "merged")
        self.commit()
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.read("agent/rules/both.yml"), "merged")
        self.assertFalse((self.root / upgrade.PENDING).exists())

    def test_interrupted_run_can_be_repeated(self):
        real = upgrade._copy

        def fail(source, target):
            if target.name == "new.py":
                raise OSError("disk full")
            real(source, target)

        with mock.patch.object(upgrade, "_copy", fail):
            self.assertEqual(self.run_main(), 3)
        self.assertIn("run the same command again", self.out)
        self.assertEqual(self.manifest(self.root).version, "1.0.0")
        self.assertEqual(self.run_main(), 1)
        self.assertEqual(self.manifest(self.root).version, "1.1.0")
        self.assertEqual(self.read("agent/kit/new.py"), "2")

    def test_interrupted_pending_write_preserves_previous_file_and_can_be_repeated(self):
        write(self.root, upgrade.PENDING, "{}\n")
        self.commit()
        real = Path.write_text

        def fail(path, text, **kwargs):
            if path.name == Path(upgrade.PENDING).name:
                count = real(path, text[:1], **kwargs)
                if error == "short write":
                    return count
                raise OSError("disk full")
            return real(path, text, **kwargs)

        for error in ("disk full", "short write"):
            with self.subTest(error), mock.patch.object(Path, "write_text", fail):
                self.assertEqual(self.run_main(), 3)
                self.assertIn(error, self.out)
                self.assertEqual(self.read(upgrade.PENDING), "{}\n")
                self.assertEqual(self.manifest(self.root).version, "1.0.0")
        self.assertEqual(self.run_main(), 1, self.out)
        self.assertEqual(set(upgrade.still_pending(self.root)), {"AGENTS.md", "agent/rules/both.yml"})
        self.assertEqual(self.manifest(self.root).version, "1.1.0")

    def test_sparse_init_preserves_custom_root_copy(self):
        write(self.root, ".codex/hooks.json", "mine")
        self.commit()
        git(self.root, "sparse-checkout", "set", "--cone", "agent", "src")
        self.assertIsNone(self.read(".codex/hooks.json"))
        with mock.patch.object(initcmd, "repo_root", return_value=self.root), \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(initcmd.main([]), 3)
        self.assertIn("sparse checkout", err.getvalue())
        self.assertEqual(git(self.root, "status", "--porcelain"), "")
        git(self.root, "sparse-checkout", "disable")
        self.assertEqual(self.read(".codex/hooks.json"), "mine")

    def test_missing_skipped_file_is_preserved_even_without_sparse_mode(self):
        name = ".codex/hooks.json"
        git(self.root, "update-index", "--skip-worktree", name)
        (self.root / name).unlink()
        self.assertEqual(self.run_main(), 3)
        self.assertIn("skip-worktree", self.out)
        self.assertFalse((self.root / name).exists())
        self.assertEqual(self.manifest(self.root).version, "1.0.0")

    def test_sparse_upgrade_cannot_advance_the_manifest(self):
        git(self.root, "sparse-checkout", "set", "--cone", "agent/kit", "src")
        self.assertIsNone(self.read("agent/rules/shipped.yml"))
        for args in ([], ["--force"], ["--dry-run"], ["--release", "1.2.0"]):
            self.assertEqual(self.run_main(*args), 3)
            self.assertIn("sparse checkout", self.out)
        self.assertEqual(git(self.root, "status", "--porcelain"), "")
        self.assertFalse((self.root / upgrade.ASIDE).exists())
        self.assertEqual(self.manifest(self.root).version, "1.0.0")
        git(self.root, "sparse-checkout", "disable")
        self.assertEqual(self.run_main(), 1, self.out)
        self.assertEqual(self.read("agent/rules/shipped.yml"), "2")

    def test_dry_run_changes_nothing(self):
        self.assertEqual(self.run_main("--dry-run"), 1)
        self.assertEqual(git(self.root, "status", "--porcelain"), "")
        self.assertIn("would update: agent/kit/a.py", self.out)
        self.assertFalse((self.root / ".agent-state/upgrade").exists())

    def test_force_does_not_reach_what_is_the_projects(self):
        self.run_main("--force")
        self.assertEqual(self.read("agent/rules/both.yml"), "2")
        self.assertEqual(self.read(".agent-state/upgrade/1.1.0/replaced/agent/rules/both.yml"), "mine")
        self.assertIn("YOUR VERSION of: agent/rules/both.yml", self.out)
        for name in ("agent/checks.toml", "AGENTS.md", "agent/rules/own.yml"):
            self.assertNotEqual(self.read(name), "2")

    def test_refuses(self):
        write(self.root, "agent/kit/a.py", "uncommitted")
        self.assertEqual(self.run_main(), 3)
        self.assertIn("uncommitted", self.out)
        git(self.root, "checkout", "-q", ".")
        upgrade.write_manifest(self.new, "0.9.0")
        self.assertEqual(self.run_main(), 3)
        self.assertIn("newer than", self.out)
        write(self.new, "agent/kit/a.py", "tampered")
        self.assertEqual(self.run_main("--force"), 3)
        self.assertIn("not an unchanged release", self.out)
        with mock.patch.object(upgrade, "SOURCE", self.root):
            self.assertEqual(self.run_main(), 3)
        self.assertEqual(self.run_main("--release", "2.0.0"), 3)  # not where the harness is developed
        self.assertEqual(self.read("agent/kit/a.py"), "1")

    def test_repository_without_a_manifest(self):
        (self.root / upgrade.MANIFEST).unlink()
        self.commit()
        self.assertEqual(self.run_main(), 1)
        self.assertEqual(self.read("agent/kit/a.py"), "1")  # cannot tell whether it was changed
        self.assertEqual(self.read("agent/kit/new.py"), "2")
        self.assertIn("MERGE BY HAND: agent/kit/a.py", self.out)
        self.assertIn("Compare it with the preset", self.out)
        self.commit()
        self.assertEqual(self.run_main("--force"), 1)
        self.assertEqual(self.read("agent/kit/a.py"), "2")
        self.assertIn("MERGE BY HAND: .codex/hooks.json", self.out)  # also on the second run

    def test_a_second_force_keeps_the_first_version_too(self):
        for text, folder in (("mine", "replaced"), ("second", "replaced-2"), ("second", "replaced-2"), ("mine", "replaced")):
            write(self.root, "agent/rules/both.yml", text)
            self.commit()
            self.run_main("--force")
            self.assertIn(f"agent/rules/both.yml (kept in .agent-state/upgrade/1.1.0/{folder}/)", self.out)
            self.assertEqual(self.read(f".agent-state/upgrade/1.1.0/{folder}/agent/rules/both.yml"), text)
        self.assertEqual(self.read(".agent-state/upgrade/1.1.0/replaced/agent/rules/both.yml"), "mine")
        self.assertFalse((self.root / ".agent-state/upgrade/1.1.0/replaced-3").exists())

    def test_root_copies_of_retired_files(self):
        write(self.root, "mise.toml", "1")
        for name in ("mise.toml", "AGENTS.md"):
            (self.new / "agent/install" / name).unlink()
        upgrade.write_manifest(self.new, "1.1.0")
        self.commit()
        self.run_main("--dry-run")
        self.assertIn("would delete: mise.toml", self.out)
        self.run_main()
        self.assertIsNone(self.read("mise.toml"))
        self.assertEqual(self.read("AGENTS.md"), "mine")
        self.assertIn("it stays: AGENTS.md", self.out)

    def test_optional_parts_are_upgraded(self):
        for name in ("pre-push", "sandbox.json"):
            write(self.new, f"agent/install-optional/{name}", "2")
        upgrade.write_manifest(self.new, "1.1.0")
        self.run_main()
        self.assertEqual(self.read("agent/install-optional/pre-push"), "2")
        self.assertIn("`init --with-sandbox` runs it again", self.out)
        self.assertIsNone(self.read("pre-push"))

    @unittest.skipIf(os.name == "nt", "symbolic links need a privilege on Windows")
    def test_shared_agent_folder_is_refused(self):
        shared = self.root.parent / "shared"
        (self.root / "agent").rename(shared)
        (self.root / "agent").symlink_to(shared)
        self.commit()
        before = {p: p.read_bytes() for p in shared.rglob("*") if p.is_file()}
        for args in (["--dry-run"], ["--force"]):
            self.assertEqual(self.run_main(*args), 3)
            self.assertIn("outside this repository", self.out)
        self.assertEqual({p: p.read_bytes() for p in shared.rglob("*") if p.is_file()}, before)

    @unittest.skipIf(os.name == "nt", "symbolic links need a privilege on Windows")
    def test_links_are_not_written_through(self):
        outside = write(self.root.parent, "outside/a.py", "1")
        (self.root / "agent/kit/a.py").unlink()
        (self.root / "agent/kit/a.py").symlink_to(outside)
        self.commit()
        self.run_main("--force")
        self.assertEqual(outside.read_text(), "1")
        self.assertEqual(self.read("agent/kit/a.py"), "2")
        saved = self.root / ".agent-state/upgrade/1.1.0/replaced/agent/kit/a.py"
        self.assertEqual(os.readlink(saved), str(outside))

    @unittest.skipIf(os.name == "nt", "symbolic links need a privilege on Windows")
    def test_force_preserves_each_dangling_link(self):
        path = self.root / "agent/kit/a.py"
        for target in ("../first", "../second"):
            path.unlink()
            path.symlink_to(target)
            self.commit()
            self.assertEqual(self.run_main("--force"), 1, self.out)
            self.assertEqual(self.read("agent/kit/a.py"), "2")
        aside = self.root / ".agent-state/upgrade/1.1.0"
        self.assertEqual(os.readlink(aside / "replaced/agent/kit/a.py"), "../first")
        self.assertEqual(os.readlink(aside / "replaced-2/agent/kit/a.py"), "../second")

    def test_force_stops_before_replacing_a_file_if_its_backup_is_wrong(self):
        def corrupt(source, target, **kwargs):
            target.write_bytes(b"incomplete")

        with mock.patch.object(shutil, "copy", corrupt):
            self.assertEqual(self.run_main("--force"), 3)
        self.assertIn("could not verify backup", self.out)
        self.assertEqual(self.read("agent/rules/both.yml"), "mine")
        self.assertEqual(self.read("agent/kit/a.py"), "1")
        self.assertEqual(self.manifest(self.root).version, "1.0.0")

    @unittest.skipIf(os.name == "nt", "symbolic links need a privilege on Windows")
    def test_folders_outside_the_repository_are_left_alone(self):
        (self.new / "agent/rules/shipped.yml").unlink()
        write(self.new, "agent/rules/unwanted.yml", "3")
        upgrade.write_manifest(self.new, "1.1.0")
        for name in ("agent/rules", ".codex"):
            shutil.move(self.root / name, self.root.parent / f"outside{name[-3:]}")
            (self.root / name).symlink_to(self.root.parent / f"outside{name[-3:]}")
        (self.root / "agent/kit/new.py").mkdir()
        write(self.root, "agent/kit/new.py/x")
        self.commit()
        before = {p: p.read_text() for p in self.root.parent.glob("outside*/*")}
        self.assertEqual(self.run_main("--force"), 1)
        self.assertEqual({p: p.read_text() for p in self.root.parent.glob("outside*/*")}, before)
        for name in (".codex/hooks.json", "agent/kit/new.py"):
            self.assertIn(f"MERGE BY HAND: {name}", self.out)
        self.assertEqual(self.read("agent/kit/a.py"), "2")

    def test_tamper_accepts_the_tests_of_a_release_only(self):
        settings = tamper.registry.load(self.root).settings
        first = git(self.root, "rev-parse", "HEAD")
        write(self.root, "agent/kit/tests/test_a.py", TESTS)
        self.assertEqual(len(tamper.scan(self.root, first, settings)[0]), 1)
        git(self.root, "checkout", "-q", ".")
        self.run_main()
        self.assertEqual(tamper.scan(self.root, first, settings)[0], [])
        write(self.root, "agent/kit/tests/test_ours.py", TESTS)
        self.commit()
        second = git(self.root, "rev-parse", "HEAD")
        (self.root / "agent/kit/tests/test_ours.py").unlink()
        self.assertEqual(len(tamper.scan(self.root, second, settings)[0]), 1)

    def test_damaged_manifest(self):
        for text in ("{", "[]", '{"version": "x", "files": {}}', '{"version": "1.0.0", "files": {"agent/../x": "1"}}'):
            write(self.root, upgrade.MANIFEST, text)
            with self.subTest(text), self.assertRaises(util.HarnessError):
                upgrade.read_manifest(self.root)

    @unittest.skipUnless(IS_BUILD_REPO, "not the harness build repository")
    def test_manifest_is_current(self):
        root = KIT.parents[1]
        self.assertEqual(self.manifest(root).files, upgrade.shipped_files(root),
                         "run: cli.py upgrade --release VERSION")


if __name__ == "__main__":
    unittest.main()
