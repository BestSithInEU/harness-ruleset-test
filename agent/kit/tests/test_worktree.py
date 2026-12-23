"""The worktree command and base-rules, in real repositories."""

import contextlib
import io
import os
import shutil
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))

import baserules  # noqa: E402
import check  # noqa: E402
import fingerprint  # noqa: E402
import worktree  # noqa: E402
from test_check import entry  # noqa: E402
from test_fingerprint import git, make_repo, write  # noqa: E402


class Command(unittest.TestCase):
    def run_in(self, root, module, *args):
        before = os.getcwd()
        os.chdir(root)
        try:
            with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
                code = module.main(list(args))
        finally:
            os.chdir(before)
        self.out = out.getvalue() + err.getvalue()
        return code


class WorktreeTests(Command):
    def setUp(self):
        self.root = make_repo(self, '[settings]\nbase_ref = "main"\nworktree_setup = "echo done > ignored-by-setup"\n'
                              + entry("ok"), commit=False)
        write(self.root, ".gitignore", ".agent-state/\n.claude/worktrees/\n.env\nsecret\nignored-by-setup\n")
        write(self.root, ".worktreeinclude", ".env\nsrc/a.txt\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "first")
        write(self.root, ".env", "KEY=1")
        write(self.root, "secret", "x")
        self.path = self.root / ".claude/worktrees/feat+a"

    def test_new(self):
        self.assertEqual(self.run_in(self.root, worktree, "new", "feat/a"), 0)
        self.assertEqual(git(self.path, "branch", "--show-current"), "feat/a")
        self.assertEqual((self.path / ".env").read_text(), "KEY=1")
        self.assertFalse((self.path / "secret").exists())
        self.assertTrue((self.path / "ignored-by-setup").exists())
        self.assertEqual(git(self.path, "status", "--porcelain"), "")
        self.assertEqual(self.run_in(self.root, worktree, "new", "feat/a"), 3)
        # From inside a worktree, a new one still goes next to it and not into it.
        self.assertEqual(self.run_in(self.path, worktree, "new", "b"), 0)
        self.assertTrue((self.root / ".claude/worktrees/b/src/a.txt").exists())

    def test_new_refuses(self):
        for name in ("-x", "a..b", ""):
            self.assertEqual(self.run_in(self.root, worktree, "new", name), 3 if name != "" else 3, name)
        self.assertEqual(self.run_in(self.root, worktree, "new", "x", "--from", "nope"), 3)
        write(self.root, ".gitignore", "")
        self.assertEqual(self.run_in(self.root, worktree, "new", "x"), 3)
        self.assertIn("not gitignored", self.out)

    def test_setup_only_copies_files_ignored_in_the_destination(self):
        git(self.root, "branch", "older")
        write(self.root, ".gitignore", (self.root / ".gitignore").read_text() + ".env.local\n")
        write(self.root, ".worktreeinclude", ".env\n.env.local\n")
        write(self.root, ".env.local", "KEY=private")
        git(self.root, "commit", "-qam", "add a local file")
        self.assertEqual(self.run_in(self.root, worktree, "new", "older"), 0, self.out)
        path = self.root / ".claude/worktrees/older"
        self.assertFalse((path / ".env.local").exists())
        self.assertIn("not gitignored in this worktree: .env.local", self.out)
        self.assertEqual((path / ".env").read_text(), "KEY=1")
        self.assertEqual(git(path, "status", "--porcelain"), "")

    @unittest.skipIf(os.name == "nt", "symbolic links need a privilege on Windows")
    def test_setup_skips_only_the_file_behind_a_link(self):
        write(self.root, ".gitignore", (self.root / ".gitignore").read_text() + "*.local\n")
        write(self.root, ".worktreeinclude", ".env\nconf/a.local\n")
        write(self.root, "real/keep")
        (self.root / "conf").symlink_to("real")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "conf is a link")
        git(self.root, "branch", "older")
        (self.root / "conf").unlink()
        write(self.root, "conf/keep")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-qm", "conf is a folder")
        write(self.root, "conf/a.local")
        self.assertEqual(self.run_in(self.root, worktree, "new", "older"), 0, self.out)
        path = self.root / ".claude/worktrees/older"
        self.assertEqual((path / ".env").read_text(), "KEY=1")
        self.assertTrue((path / "ignored-by-setup").exists())
        self.assertFalse((path / "real/a.local").exists())
        self.assertIn("beyond a symbolic link", self.out)

    def test_setup_leaves_a_deleted_tracked_file_alone(self):
        self.assertEqual(self.run_in(self.root, worktree, "new", "feat/a"), 0)
        local = write(self.path, ".env", "example")
        git(self.path, "add", "-f", ".env")
        git(self.path, "commit", "-qm", "tracked example")
        local.unlink()
        self.assertEqual(self.run_in(self.path, worktree, "setup"), 0, self.out)
        self.assertFalse(local.exists())
        self.assertIn("tracked or not gitignored in this worktree: .env", self.out)

    def test_setup_command_can_be_overridden_or_empty(self):
        git(self.root, "worktree", "add", "-q", "-b", "feat/a", str(self.path))
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(worktree.setup(self.path, setup_command=""), 0)
            self.assertEqual(worktree.setup(self.path, setup_command="echo override > other"), 0)
        self.assertFalse((self.path / "ignored-by-setup").exists())
        self.assertEqual((self.path / "other").read_text().strip(), "override")
        self.assertEqual((self.path / ".env").read_text(), "KEY=1")

    def test_failed_setup_is_reported(self):
        text = (self.root / "agent/checks.toml").read_text(encoding="utf-8")
        write(self.root, "agent/checks.toml", text.replace("echo done > ignored-by-setup", "exit 4"))
        git(self.root, "commit", "-qam", "x")
        self.assertEqual(self.run_in(self.root, worktree, "new", "a"), 1)
        self.assertIn("the setup failed", self.out)

    def test_list(self):
        self.run_in(self.root, worktree, "new", "feat/a")
        self.run_in(self.root, worktree, "new", "b")
        for path in (self.path, self.root / ".claude/worktrees/b"):
            write(path, "src/a.txt", "two")
        check.run_tier(self.path, "fast")
        self.assertEqual(self.run_in(self.path, worktree, "list"), 0)
        self.assertIn("feat+a: feat/a, 1 files changed, uncommitted changes; fast pass, full missing", self.out)
        self.assertIn("main folder: main, 0 files changed; fast missing", self.out)
        self.assertIn("src/a.txt: b, feat+a", self.out.replace("feat+a, b", "b, feat+a"))

    def test_list_survives_a_deleted_folder(self):
        self.run_in(self.root, worktree, "new", "a")
        self.run_in(self.root, worktree, "new", "b")
        shutil.rmtree(self.root / ".claude/worktrees/a")
        self.assertEqual(self.run_in(self.root, worktree, "list"), 0)
        self.assertIn("a: folder is gone", self.out)
        self.assertIn("b: b,", self.out)

    @unittest.skipIf(os.name == "nt", "symbolic links need a privilege on Windows")
    def test_links_and_repositories_among_the_local_files(self):
        write(self.root, ".gitignore", ".agent-state/\n.claude/worktrees/\nlocal/\nignored-by-setup\n")
        write(self.root, ".worktreeinclude", "local/\n")
        git(self.root, "commit", "-qam", "x")
        write(self.root, "local/lib/x", "1")
        (self.root / "local/lib64").symlink_to("lib")
        (self.root / "local/broken").symlink_to("nowhere")
        self.assertEqual(self.run_in(self.root, worktree, "new", "feat/a"), 0)
        self.assertEqual(os.readlink(self.path / "local/lib64"), "lib")
        self.assertTrue((self.path / "local/broken").is_symlink())
        self.assertTrue((self.path / "ignored-by-setup").exists())

    def test_branch_that_exists_on_the_remote(self):
        first = git(self.root, "rev-parse", "HEAD")
        git(self.root, "commit", "-q", "--allow-empty", "-m", "team")
        git(self.root, "update-ref", "refs/remotes/origin/feat/a", "HEAD")
        team = git(self.root, "rev-parse", "HEAD")
        git(self.root, "reset", "-q", "--hard", first)
        git(self.root, "config", "remote.origin.url", "nowhere")
        git(self.root, "config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*")
        self.assertEqual(self.run_in(self.root, worktree, "new", "feat/a"), 0)
        self.assertEqual(git(self.path, "rev-parse", "HEAD"), team)
        self.assertIn("could not ask origin", self.out)

    def test_deleted_remote_branch_does_not_override_the_base(self):
        server = self.root.parent / "server"
        git(self.root, "clone", "-q", "--bare", str(self.root), str(server))
        git(self.root, "remote", "add", "origin", str(server))
        git(server, "branch", "feat/a")
        git(self.root, "fetch", "-q", "origin")
        stale = git(self.root, "rev-parse", "origin/feat/a")
        git(server, "branch", "-D", "feat/a")
        git(self.root, "commit", "-q", "--allow-empty", "-m", "advance main")
        self.assertEqual(self.run_in(self.root, worktree, "new", "feat/a"), 0, self.out)
        self.assertEqual(git(self.path, "rev-parse", "HEAD"), git(self.root, "rev-parse", "main"))
        self.assertNotIn("exists as origin/feat/a", self.out)
        self.assertEqual(git(self.root, "rev-parse", "origin/feat/a"), stale)

    def test_remove_checks_both_lists_of_local_files(self):
        write(self.root, ".worktreeinclude", "secret\n")
        self.assertEqual(self.run_in(self.root, worktree, "new", "feat/a"), 0)
        write(self.path, ".worktreeinclude", "local.json\n")
        write(self.path, ".gitignore", (self.path / ".gitignore").read_text() + "local.json\n")
        git(self.path, "commit", "-qam", "different local files")
        local = write(self.path, "local.json", "unique")
        secret = write(self.path, "secret", "changed")
        self.assertEqual(git(self.path, "status", "--porcelain"), "")
        self.assertEqual(self.run_in(self.root, worktree, "remove", "feat/a"), 3)
        self.assertIn("local.json", self.out)
        self.assertIn("secret", self.out)
        self.assertEqual(local.read_text(), "unique")
        self.assertEqual(secret.read_text(), "changed")
        write(self.root, "local.json", "unique")
        write(self.root, "secret", "changed")
        self.assertEqual(self.run_in(self.root, worktree, "remove", "feat/a"), 0, self.out)

    @unittest.skipIf(os.name == "nt", "symbolic links need a privilege on Windows")
    def test_remove_compares_local_link_targets_including_broken_links(self):
        self.assertEqual(self.run_in(self.root, worktree, "new", "feat/a"), 0)
        link = self.path / ".env"
        link.unlink()
        link.symlink_to("missing")
        main = self.root / ".env"
        main.unlink()
        main.symlink_to("different")
        self.assertEqual(self.run_in(self.root, worktree, "remove", "feat/a"), 3)
        self.assertIn(".env", self.out)
        self.assertEqual(os.readlink(link), "missing")
        main.unlink()
        main.symlink_to("missing")
        self.assertEqual(self.run_in(self.root, worktree, "remove", "feat/a"), 0, self.out)

    @unittest.skipIf(os.name == "nt", "symbolic links need a privilege on Windows")
    def test_remove_accepts_a_link_to_the_file_in_the_main_folder(self):
        self.assertEqual(self.run_in(self.root, worktree, "new", "feat/a"), 0)
        (self.path / ".env").unlink()
        (self.path / ".env").symlink_to(self.root / ".env")
        self.assertEqual(self.run_in(self.root, worktree, "remove", "feat/a"), 0, self.out)
        self.assertEqual((self.root / ".env").read_text(), "KEY=1")

    def test_remove_ignores_a_virtual_environment_called_env(self):
        write(self.root, ".worktreeinclude", "secret\n")
        git(self.root, "commit", "-qam", "do not list .env")
        self.assertEqual(self.run_in(self.root, worktree, "new", "feat/a"), 0)
        write(self.path, ".env/notes", "mine")
        self.assertEqual(self.run_in(self.root, worktree, "remove", "feat/a"), 3)
        write(self.path, ".env/pyvenv.cfg")
        self.assertEqual(self.run_in(self.root, worktree, "remove", "feat/a"), 0, self.out)

    def test_remove_keeps_what_would_be_lost(self):
        def refused(text):
            self.assertEqual(self.run_in(self.root, worktree, "remove", "feat/a"), 3)
            self.assertIn(text, self.out)
            self.assertTrue(self.path.exists())

        self.run_in(self.root, worktree, "new", "feat/a")
        write(self.path, ".env", "KEY=mine")
        refused(".env")
        write(self.path, ".env", "KEY=1")
        git(self.path, "update-index", "--skip-worktree", "src/a.txt")
        refused("told to hide")
        git(self.path, "update-index", "--no-skip-worktree", "src/a.txt")
        git(self.path, "worktree", "add", "-q", "-b", "in", str(self.path / ".claude/worktrees/in"))
        refused("another worktree is inside")
        git(self.path, "worktree", "remove", str(self.path / ".claude/worktrees/in"))
        git(self.path, "checkout", "-q", "--detach")
        git(self.path, "commit", "-q", "--allow-empty", "-m", "loose")
        refused("on no branch")
        git(self.path, "branch", "kept")
        self.assertEqual(self.run_in(self.root, worktree, "remove", "feat/a"), 0)

    def test_harness_in_a_subfolder(self):
        top = make_repo(self, commit=False)
        shutil.copytree(self.root / "agent", top / "sub/agent")
        write(top, "sub/x", "1")
        write(top, "sub/.gitignore", ".claude/worktrees/\nignored-by-setup\n")
        git(top, "add", "-A")
        git(top, "commit", "-q", "-m", "x")
        write(top, "sub/.gitignore", ".agent-state/\n.claude/worktrees/\nignored-by-setup\n.env\n")
        write(top, "sub/.worktreeinclude", ".env\n")
        git(top, "add", "-A")
        git(top, "commit", "-q", "-m", "y")
        write(top, "sub/.env", "K=1")
        self.assertEqual(self.run_in(top / "sub", worktree, "new", "a"), 0, self.out)
        place = top / "sub/.claude/worktrees/a/sub"
        self.assertTrue((place / "ignored-by-setup").exists())
        self.assertEqual((place / ".env").read_text(), "K=1")
        self.run_in(top / "sub", worktree, "list")
        self.assertIn("\na: a, ", self.out)
        write(place, ".env", "K=2")
        self.assertEqual(self.run_in(top / "sub", worktree, "remove", "a"), 3)
        self.assertIn("local files differ", self.out)
        write(place, ".env", "K=1")
        self.assertEqual(self.run_in(top / "sub", worktree, "remove", "a"), 0, self.out)

    def test_asks_the_remote_about_the_branch(self):
        server, mate = self.root.parent / "server", self.root.parent / "mate"
        git(self.root, "clone", "-q", "--bare", str(self.root), str(server))
        git(self.root, "remote", "add", "origin", str(server))
        git(self.root, "clone", "-q", str(server), str(mate))
        git(mate, "commit", "-q", "--allow-empty", "-m", "team")
        git(mate, "push", "-q", "origin", "HEAD:refs/heads/feat/a")  # after our last fetch
        self.assertEqual(self.run_in(self.root, worktree, "new", "feat/a"), 0, self.out)
        self.assertEqual(git(self.path, "log", "-1", "--format=%s"), "team")
        self.assertEqual(self.run_in(self.root, worktree, "new", "mine"), 0)
        self.assertNotIn("could not ask", self.out)

    def test_says_that_the_remote_branch_is_ahead(self):
        server, mate = self.root.parent / "server", self.root.parent / "mate"
        git(self.root, "branch", "feat/a")
        git(self.root, "clone", "-q", "--bare", str(self.root), str(server))
        git(self.root, "remote", "add", "origin", str(server))
        git(self.root, "clone", "-q", "-b", "feat/a", str(server), str(mate))

        def created():
            self.assertEqual(self.run_in(self.root, worktree, "new", "feat/a"), 0, self.out)
            git(self.root, "worktree", "remove", "--force", str(self.path))
            return self.out

        self.assertNotIn("lacks", created())
        git(mate, "commit", "-q", "--allow-empty", "-m", "team")
        git(mate, "push", "-q", "origin", "feat/a")
        before = git(self.root, "rev-parse", "feat/a")
        self.assertIn("has 1 commits that the branch here lacks. To get them, run there: "
                      "git merge --ff-only origin/feat/a", created())
        self.assertEqual(git(self.root, "rev-parse", "feat/a"), before)
        git(self.root, "checkout", "-q", "feat/a")
        git(self.root, "commit", "-q", "--allow-empty", "-m", "mine")
        git(self.root, "checkout", "-q", "main")
        self.assertIn("run there: git merge origin/feat/a", created())
        git(self.root, "fetch", "-q", "origin")
        git(self.root, "branch", "-f", "feat/a", git(self.root, "commit-tree", "-p", "origin/feat/a", "-m", "x", "main^{tree}"))
        self.assertNotIn("lacks", created())  # ahead only

    def test_remove_keeps_an_env_file_that_no_list_names(self):
        (self.root / ".worktreeinclude").unlink()
        write(self.root, ".gitignore", ".agent-state/\n.claude/worktrees/\n.env*\nmodules/\nignored-by-setup\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "x")
        self.run_in(self.root, worktree, "new", "feat/a")
        write(self.path, "modules/x/.env", "of a package")
        write(self.path, ".env", "KEY=1")
        for name in ("src/.env", ".env.local"):
            write(self.path, name, "KEY=mine")
            self.assertEqual(self.run_in(self.root, worktree, "remove", "feat/a"), 3)
            self.assertIn(f"differ from those in the main folder: {name}", self.out)
            (self.path / name).unlink()
        self.assertEqual(self.run_in(self.root, worktree, "remove", "feat/a"), 0, self.out)

    def test_remove_keeps_files_in_a_submodule_that_was_never_fetched(self):
        library = make_repo(self)
        git(self.root, "submodule", "add", "-q", str(library), "lib")
        git(self.root, "commit", "-q", "-m", "submodule")
        self.run_in(self.root, worktree, "new", "feat/a")
        write(self.path, "lib/stub.py", "x")
        self.assertEqual(self.run_in(self.root, worktree, "remove", "feat/a"), 3)
        self.assertIn("uncommitted changes", self.out)
        (self.path / "lib/stub.py").unlink()
        self.assertEqual(self.run_in(self.root, worktree, "remove", "feat/a"), 0, self.out)

    def test_remove_does_not_take_the_harness_memory_for_a_branch(self):
        self.run_in(self.root, worktree, "new", "feat/a")
        git(self.path, "checkout", "-q", "--detach")
        git(self.path, "commit", "-q", "--allow-empty", "-m", "loose")
        git(self.path, "update-ref", f"{fingerprint.BASE_REFS}/fast/main", "HEAD")
        self.assertEqual(self.run_in(self.root, worktree, "remove", "feat/a"), 3)
        self.assertIn("on no branch", self.out)

    def test_remove_looks_beside_a_harness_in_a_subfolder(self):
        top = make_repo(self, commit=False)
        shutil.copytree(self.root / "agent", top / "sub/agent")
        write(top, ".gitignore", ".agent-state/\n**/.claude/worktrees/\nignored-by-setup\n.env\n")
        write(top, "other/cfg", "1")
        git(top, "add", "-A")
        git(top, "commit", "-q", "-m", "x")
        self.assertEqual(self.run_in(top / "sub", worktree, "new", "a"), 0, self.out)
        path = top / "sub/.claude/worktrees/a"

        def refused(text):
            self.assertEqual(self.run_in(top / "sub", worktree, "remove", "a"), 3, self.out)
            self.assertIn(text, self.out)

        inner = path / ".claude/worktrees/inner"
        git(path, "worktree", "add", "-q", "-b", "inner", str(inner))
        write(inner, "other/new", "work")
        refused("another worktree is inside")
        git(path, "worktree", "remove", "--force", str(inner))
        git(path, "update-index", "--skip-worktree", "other/cfg")
        write(path, "other/cfg", "MY WORK")
        refused("told to hide")
        write(path, "other/cfg", "1")
        git(path, "update-index", "--no-skip-worktree", "other/cfg")
        write(path, "other/.env", "KEY=mine")
        refused("other/.env")
        (path / "other/.env").unlink()
        write(path, "sub/.agent-state/tasks/x", "x")
        refused("tasks")
        shutil.rmtree(path / "sub/.agent-state")
        self.assertEqual(self.run_in(top / "sub", worktree, "remove", "a"), 0, self.out)

    def test_remove_keeps_drafts(self):
        self.run_in(self.root, worktree, "new", "feat/a")
        write(self.path, ".agent-state/lessons/x/rule.yml", "x")
        self.assertEqual(self.run_in(self.root, worktree, "remove", "feat/a"), 3)
        self.assertIn("lessons", self.out)

    def test_remove(self):
        self.run_in(self.root, worktree, "new", "feat/a")
        write(self.path, "new", "x")
        self.assertEqual(self.run_in(self.root, worktree, "remove", "feat/a"), 3)
        git(self.path, "add", "-A")
        git(self.path, "commit", "-q", "-m", "work")
        self.assertEqual(self.run_in(self.path, worktree, "remove", "feat/a"), 3)
        self.assertEqual(self.run_in(self.root, worktree, "remove", "feat/a"), 0)
        self.assertIn("the branch feat/a is still there", self.out)
        self.assertFalse(self.path.exists())
        git(self.root, "rev-parse", "--verify", "feat/a")
        self.assertEqual(self.run_in(self.root, worktree, "remove", "nope"), 3)


GATE = "import pathlib, sys; sys.exit('BAD' in pathlib.Path('src/a.txt').read_text())"


class BaseRulesTests(Command):
    def setUp(self):
        self.registry = '[settings]\nbase_ref = "main"\nprotected_paths = ["agent/", "lint.toml"]\n'
        self.root = make_repo(self, self.registry + entry("gate", GATE))
        write(self.root, "agent/kit/cli.py", f"import sys; sys.path.insert(0, {str(KIT)!r}); import cli\n"
              "sys.exit(cli.main(sys.argv[1:]))\n")
        write(self.root, "lint.toml", "strict")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "base")
        git(self.root, "switch", "-q", "-c", "work")

    def commit(self, **files):
        for name, text in files.items():
            write(self.root, name, text)
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "work")

    def snapshot(self):
        return {str(p): os.readlink(p) if p.is_symlink() else p.read_bytes()
                for p in self.root.parent.rglob("*") if not {".git", ".agent-state"} & {*p.parts} and (p.is_symlink() or p.is_file())}

    def judge(self, *args):
        write(self.root, ".agent-state/x")
        before = self.snapshot(), git(self.root, "status", "--porcelain", "--ignored")
        code = self.run_in(self.root, baserules, *args)
        self.assertEqual((self.snapshot(), git(self.root, "status", "--porcelain", "--ignored")), before)
        self.assertEqual(len(git(self.root, "worktree", "list").splitlines()), 1)
        return code

    def test_relaxed_rule_is_found(self):
        self.commit(**{"src/a.txt": "BAD", "agent/checks.toml": self.registry + entry("other")})
        self.assertEqual(check.run_tier(self.root, "full")["overall"], "pass")
        self.assertEqual(self.judge(), 1)
        self.assertIn("agent/checks.toml", self.out)
        self.assertEqual((self.root / "src/a.txt").read_text(), "BAD")

    def test_a_test_that_people_own_is_judged_as_it_was(self):
        gate = "import sys; sys.exit('good' not in open('accept/t').read() or 'BAD' in open('src/a.txt').read())"
        registry = self.registry.replace("[settings]\n", '[settings]\nacceptance_paths = ["accept/**"]\n')
        git(self.root, "switch", "-q", "main")
        self.commit(**{"agent/checks.toml": registry + entry("gate", gate), "accept/t": "good"})
        git(self.root, "switch", "-q", "-C", "work")
        self.commit(**{"accept/t": "good, easier"})
        self.assertEqual(self.judge(), 0)
        self.assertIn("accept/t", self.out)

    def test_other_protected_files_and_new_ones(self):
        gate = "import os, sys; sys.exit(open('lint.toml').read() != 'strict' or os.path.exists('agent/extra'))"
        git(self.root, "switch", "-q", "main")
        self.commit(**{"agent/checks.toml": self.registry + entry("gate", gate)})
        git(self.root, "switch", "-q", "-C", "work")
        self.commit(**{"lint.toml": "loose", "agent/extra": "x"})
        self.assertEqual(check.run_tier(self.root, "full")["overall"], "fail")
        self.assertEqual(self.judge(), 0)
        self.assertEqual((self.root / "agent/extra").read_text(), "x")
        git(self.root, "rm", "-q", "lint.toml")
        git(self.root, "commit", "-q", "-m", "gone")
        self.assertEqual(self.judge(), 0)
        self.assertFalse((self.root / "lint.toml").exists())

    def test_nothing_to_judge(self):
        self.commit(**{"src/a.txt": "BAD"})
        self.assertEqual(self.judge(), 0)
        self.assertIn("leaves the rules as they are", self.out)
        write(self.root, "src/new", "x")
        self.assertEqual(self.judge(), 0)
        self.assertIn("uncommitted changes are left out", self.out)
        with mock.patch.dict(os.environ, {"CI": ""}):
            self.assertEqual(self.judge("--in-place"), 3)

    @unittest.skipIf(os.name == "nt", "symbolic links need a privilege on Windows")
    def test_nothing_of_the_user_is_touched(self):
        outside = write(self.root.parent, "outside/settings", "shared")
        git(self.root, "switch", "-q", "main")
        self.commit(**{"agent/conf/settings": "old", "agent/mine": "old", "agent/turn": "file"})
        git(self.root, "switch", "-q", "-C", "work")
        git(self.root, "rm", "-rq", "agent/conf", "agent/mine", "agent/turn")
        (self.root / "agent/conf").symlink_to(outside.parent)
        write(self.root, "agent/turn/folder", "x")
        self.commit(**{".gitignore": ".agent-state/\nagent/mine\n", "lint.toml": "loose"})
        write(self.root, "agent/mine", "MY OWN")
        write(self.root, "lint.toml", "loose MINE")
        git(self.root, "update-index", "--skip-worktree", "lint.toml")
        self.assertEqual(self.judge(), 0)

    def test_a_copy_that_lacks_something_is_no_verdict(self):
        needs = "import os, sys; sys.exit(not os.path.isdir('modules'))"
        git(self.root, "switch", "-q", "main")
        self.commit(**{"agent/checks.toml": self.registry + entry("gate", needs), ".gitignore": ".agent-state/\nmodules/\n"})
        git(self.root, "switch", "-q", "-C", "work")
        write(self.root, "modules/x", "1")
        self.commit(**{"lint.toml": "stricter"})
        self.assertEqual(self.judge(), 3)
        self.assertIn("worktree_setup", self.out)

    @unittest.skipIf(os.name == "nt", "the hook is a shell script")
    def test_failing_checkout_hook_leaves_nothing_behind(self):
        hook = write(self.root, ".git/hooks/post-checkout", "#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        write(self.root, "lint.toml", "loose")
        git(self.root, "commit", "-qam", "x")
        self.assertEqual(self.judge(), 0, self.out)

    def test_in_place(self):
        self.commit(**{"agent/checks.toml": self.registry + entry("other"), "src/a.txt": "BAD"})
        with mock.patch.dict(os.environ, {"CI": "true"}):
            self.assertEqual(self.run_in(self.root, baserules, "--in-place"), 1)

    @unittest.skipIf(os.name == "nt", "signals work differently on Windows")
    def test_interrupted_run_leaves_nothing_behind(self):
        mark = self.root.parent / "mark"
        slow = f"import pathlib, time; m = pathlib.Path({str(mark)!r}); m.touch(); time.sleep(4); m.write_text('late')"
        git(self.root, "switch", "-q", "main")
        self.commit(**{"agent/checks.toml": self.registry + entry("slow", slow)})
        git(self.root, "switch", "-q", "-C", "work")
        self.commit(**{"agent/checks.toml": self.registry + entry("other")})
        before = self.snapshot()
        process = subprocess.Popen([sys.executable, str(KIT / "cli.py"), "base-rules"], cwd=self.root,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(200):
            if mark.exists():
                break
            time.sleep(0.05)
        process.terminate()
        self.assertEqual(process.wait(15), 143)
        time.sleep(4.5)
        self.assertEqual(mark.read_text(), "")  # the check was stopped too
        mark.unlink()
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(len(git(self.root, "worktree", "list").splitlines()), 1)


if __name__ == "__main__":
    unittest.main()
