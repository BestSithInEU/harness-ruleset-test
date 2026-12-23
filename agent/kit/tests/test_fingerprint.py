import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import fingerprint
from util import HarnessError

REGISTRY = "version = 1\n"


# Helpers also used by the other test files of builder A.
def git(root, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
         "-c", "protocol.file.allow=always", *args],
        cwd=root, env=env, check=True, capture_output=True, encoding="utf-8",
    ).stdout.strip()


def write(root, name, text=""):
    path = Path(root) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))
    return path


def make_repo(test, registry_text=REGISTRY, commit=True, init=True):
    tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
    test.addCleanup(tmp.cleanup)
    root = Path(tmp.name).resolve() / "repo"
    root.mkdir()
    write(root, "agent/checks.toml", registry_text)
    write(root, ".gitignore", ".agent-state/\nignored/\n")
    write(root, "src/a.txt", "one\n")
    if init:
        git(root, "init", "-q", "-b", "main")
        if commit:
            git(root, "add", "-A")
            git(root, "commit", "-q", "-m", "first")
    return root


class TreeHashTests(unittest.TestCase):
    def setUp(self):
        self.root = make_repo(self)
        self.before = fingerprint.tree_hash(self.root)

    def changed(self):
        return fingerprint.tree_hash(self.root) != self.before

    def test_repeatable(self):
        self.assertRegex(self.before, r"\A[0-9a-f]{64}\Z")
        self.assertFalse(self.changed())

    def test_tracked_change_and_revert(self):
        write(self.root, "src/a.txt", "two\n")
        self.assertTrue(self.changed())
        write(self.root, "src/a.txt", "one\n")
        self.assertFalse(self.changed())

    def test_same_size_and_time_still_detected(self):
        path = self.root / "src/a.txt"
        info = path.stat()
        path.write_bytes(b"two\n")
        os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
        self.assertTrue(self.changed())

    def test_untracked_file(self):
        write(self.root, "new.txt")
        self.assertTrue(self.changed())

    def test_ignored_and_state_files(self):
        write(self.root, "ignored/x")
        write(self.root, ".agent-state/evidence/x")
        self.assertFalse(self.changed())

    def test_state_excluded_even_when_not_ignored(self):
        write(self.root, ".gitignore", "ignored/\n")
        self.before = fingerprint.tree_hash(self.root)
        write(self.root, ".agent-state/x")
        self.assertFalse(self.changed())
        git(self.root, "add", "-A")
        self.assertFalse(self.changed())

    def test_staging_and_committing_do_not_matter(self):
        write(self.root, "src/a.txt", "two\n")
        dirty = fingerprint.tree_hash(self.root)
        git(self.root, "commit", "-q", "-am", "second")
        self.assertEqual(fingerprint.tree_hash(self.root), dirty)

    def test_deleted_but_not_staged(self):
        (self.root / "src/a.txt").unlink()
        gone = fingerprint.tree_hash(self.root)
        self.assertNotEqual(gone, self.before)
        write(self.root, "src/a.txt", "DELETED")
        self.assertNotEqual(fingerprint.tree_hash(self.root), gone)

    def test_committing_a_deletion_does_not_matter(self):
        (self.root / "src/a.txt").unlink()
        gone = fingerprint.tree_hash(self.root)
        git(self.root, "commit", "-q", "-am", "delete")
        self.assertEqual(fingerprint.tree_hash(self.root), gone)

    def test_rename_detected(self):
        (self.root / "src/a.txt").rename(self.root / "src/b.txt")
        self.assertTrue(self.changed())

    def test_exclude_setting(self):
        write(self.root, "agent/checks.toml", '[settings]\nfingerprint_exclude = ["gen/**"]\n')
        self.before = fingerprint.tree_hash(self.root)
        write(self.root, "gen/deep/x")
        self.assertFalse(self.changed())
        write(self.root, "other/x")
        self.assertTrue(self.changed())

    def test_odd_names(self):
        write(self.root, "sub dir/n\u00e4me \u65e5.txt", "x")
        self.assertTrue(self.changed())
        self.assertIn("sub dir/n\u00e4me \u65e5.txt", fingerprint.changed_files(self.root, "main"))

    def test_nested_repository_content(self):
        write(self.root, "nested/f", "1")
        git(self.root / "nested", "init", "-q")
        before = fingerprint.tree_hash(self.root)
        write(self.root, "nested/f", "2")
        self.assertNotEqual(fingerprint.tree_hash(self.root), before)

    def test_other_worktrees_are_separate_work(self):
        git(self.root, "worktree", "add", "-q", ".claude/worktrees/w1", "-b", "w1")
        write(self.root, ".claude/worktrees/w1/src/a.txt", "changed")
        self.assertFalse(self.changed())
        self.assertEqual(fingerprint.changed_files(self.root, "main"), [])
        self.assertFalse(fingerprint.has_uncommitted_changes(self.root))
        inner = self.root / ".claude/worktrees/w1"
        self.assertEqual(fingerprint.changed_files(inner, "main"), ["src/a.txt"])

    def test_submodule_content(self):
        library = make_repo(self)
        git(self.root, "submodule", "add", "-q", str(library), "lib")
        git(self.root, "commit", "-q", "-m", "submodule")
        before = fingerprint.tree_hash(self.root)
        write(self.root, "lib/src/a.txt", "changed")
        self.assertNotEqual(fingerprint.tree_hash(self.root), before)
        self.assertIn("lib/src/a.txt", fingerprint.changed_files(self.root, "main"))

    @unittest.skipIf(os.name == "nt", "symbolic links need a privilege on Windows")
    def test_symlinks(self):
        link = self.root / "link"
        link.symlink_to("ignored/target")
        broken = fingerprint.tree_hash(self.root)
        write(self.root, "ignored/target", "1")
        first = fingerprint.tree_hash(self.root)
        write(self.root, "ignored/target", "2")
        self.assertEqual(len({self.before, broken, first, fingerprint.tree_hash(self.root)}), 4)

    @unittest.skipUnless(os.name == "posix", "POSIX execute bits")
    def test_execute_bits_of_files_and_link_targets(self):
        target = write(self.root, "ignored/target", "1")
        (self.root / "link").symlink_to(target)
        for path in (self.root / "src/a.txt", target):
            path.chmod(0o644)
            before = fingerprint.tree_hash(self.root)
            path.chmod(0o600)
            self.assertEqual(fingerprint.tree_hash(self.root), before)
            path.chmod(0o700)
            executable = fingerprint.tree_hash(self.root)
            self.assertNotEqual(executable, before)
            path.chmod(0o755)  # the same for git, after a checkout with another umask
            self.assertEqual(fingerprint.tree_hash(self.root), executable)

    @unittest.skipIf(os.name == "nt", "symbolic links need a privilege on Windows")
    def test_link_to_a_folder(self):
        outside = self.root.parent / "outside"
        write(outside, "deep/x", "1")
        (outside / "loop").symlink_to(outside)
        (outside / "more").symlink_to(self.root.parent / "more")
        write(self.root.parent, "more/y", "1")
        write(self.root, "ignored/z", "1")
        (self.root / "src/ext").symlink_to(outside)
        (self.root / "src/own").symlink_to("../ignored")
        hashes = {self.before, fingerprint.tree_hash(self.root)}
        for path in (outside / "deep/x", self.root.parent / "more/y", self.root / "ignored/z"):
            path.write_text("2")
            hashes.add(fingerprint.tree_hash(self.root))
        self.assertEqual(len(hashes), 5)
        self.assertEqual(fingerprint.unhashed_links(self.root), [])

    @unittest.skipIf(os.name == "nt", "symbolic links need a privilege on Windows")
    def test_link_to_the_repository_or_above_adds_nothing(self):
        for name, target in (("self", "."), ("up", ".."), ("state", ".agent-state"), ("git", ".git")):
            (self.root / name).symlink_to(target)
        write(self.root, ".agent-state/x", "1")
        self.before = fingerprint.tree_hash(self.root)
        write(self.root, ".agent-state/x", "2")
        write(self.root, "ignored/build", "2")
        write(self.root, ".git/description", "2")
        self.assertFalse(self.changed())
        self.assertEqual(fingerprint.changed_files(self.root, "HEAD"),
                         ["git", "git/", "self", "self/", "state", "state/", "up", "up/"])

    @unittest.skipIf(os.name == "nt", "symbolic links need a privilege on Windows")
    def test_link_to_a_huge_folder_is_named_not_hashed(self):
        outside = self.root.parent / "outside"
        for number in range(4):
            write(outside, f"f{number}", "12345")
        (self.root / "ext").symlink_to(outside)
        links = lambda: (fingerprint.links_by_date(self.root), fingerprint.unhashed_links(self.root))
        self.assertEqual(links(), ([], []))
        for limit in ("MAX_LINKED_FILES", "MAX_LINKED_BYTES"):
            with self.subTest(limit), mock.patch.object(fingerprint, limit, 3):
                self.assertEqual(links(), (["ext"], []))
                self.before = fingerprint.tree_hash(self.root)
                self.assertFalse(self.changed())
                path = outside / "f0"  # same size, and the time put back
                info = path.stat()
                time.sleep(0.02)
                path.write_bytes(b"54321")
                os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
                self.assertTrue(self.changed())
                with mock.patch.object(fingerprint, "MAX_DATED_FILES", 3):
                    self.assertEqual(links(), ([], ["ext"]))
                    self.before = fingerprint.tree_hash(self.root)
                    write(outside, "f0", "other text")
                    self.assertFalse(self.changed())
                    self.assertEqual(fingerprint.changed_files(self.root, "HEAD"), ["ext", "ext/"])

    @unittest.skipIf(os.name == "nt" or os.geteuid() == 0, "needs a file we may not read")
    def test_link_to_a_folder_with_an_unreadable_file(self):
        secret = write(self.root.parent, "outside/secret", "1")
        (self.root / "ext").symlink_to(secret.parent)
        secret.chmod(0)
        self.addCleanup(secret.chmod, 0o600)
        self.assertEqual(fingerprint.links_by_date(self.root), ["ext"])
        self.before = fingerprint.tree_hash(self.root)
        write(self.root.parent, "outside/more")
        self.assertTrue(self.changed())

    @unittest.skipIf(os.name == "nt", "symbolic links need a privilege on Windows")
    def test_link_to_a_folder_that_git_lists_in_part_is_named(self):
        write(self.root, ".gitignore", ".agent-state/\ndata/*\n!data/.gitkeep\n__pycache__/\n")
        for name in ("data/.gitkeep", "src/__pycache__/a.pyc"):
            write(self.root, name)
        other = make_repo(self)
        for name, target in (("fix", "data"), ("code", "src"), ("self", "."), ("other", other)):
            (self.root / name).symlink_to(target)
        self.assertEqual(fingerprint.partly_hashed_links(self.root), [])
        write(self.root, "data/x", "good")
        self.assertEqual(fingerprint.partly_hashed_links(self.root), ["fix"])
        write(other, "ignored/x")
        self.assertEqual(fingerprint.partly_hashed_links(self.root), ["fix", "other"])
        self.assertEqual(fingerprint.partly_hashed_links(make_repo(self, init=False)), [])

    def test_inherited_git_variables_are_ignored(self):
        other = make_repo(self)
        write(other, "src/extra.txt")
        with mock.patch.dict(os.environ, GIT_DIR=str(other / ".git"), GIT_WORK_TREE=str(other)):
            self.assertFalse(self.changed())

    def test_ignored_folder_inside_outer_repository(self):
        inner = self.root / "ignored" / "project"
        write(inner, "agent/checks.toml", REGISTRY)
        write(inner, "a", "1")
        before = fingerprint.tree_hash(inner)
        write(inner, "a", "2")
        self.assertNotEqual(fingerprint.tree_hash(inner), before)

    def test_git_failure_is_an_error_not_an_empty_tree(self):
        write(self.root, ".git/config", "[broken\n")
        with self.assertRaises(HarnessError):
            fingerprint.tree_hash(self.root)


class DigestCacheTests(unittest.TestCase):
    """A wrong answer from the cache would be a false pass."""

    def setUp(self):
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for name in ("CI", "HARNESS_NO_CACHE"):
            os.environ.pop(name, None)
        memory = mock.patch.object(fingerprint, "_in_memory", return_value=False)  # /tmp often is
        self.in_memory = memory.start()
        self.addCleanup(memory.stop)
        self.root = make_repo(self)
        self.path = self.root / "src/a.txt"
        self.cache = self.root / fingerprint.CACHE_FILE

    def fill(self):
        """Let the files grow old enough, without waiting a minute."""
        racy = mock.patch.object(fingerprint, "RACY_NS", 0)
        racy.start()
        self.addCleanup(racy.stop)
        time.sleep(0.05)
        self.before = fingerprint.tree_hash(self.root)
        self.assertIn(str(self.path), json.loads(self.cache.read_text())["files"])

    def hash(self):
        """(tree hash, number of files read), and the hash has to be the true one."""
        with mock.patch.object(fingerprint.hashlib, "file_digest", wraps=fingerprint.hashlib.file_digest) as reads:
            found = fingerprint.tree_hash(self.root)
        with mock.patch.dict(os.environ, HARNESS_NO_CACHE="1"):
            self.assertEqual(found, fingerprint.tree_hash(self.root))
        return found, reads.call_count

    @unittest.skipIf(os.name == "nt", "no cache on Windows")
    def test_only_changed_files_are_read(self):
        self.fill()
        self.assertEqual(self.hash(), (self.before, 0))
        write(self.root, "src/new", "x")
        found, reads = self.hash()
        self.assertEqual((found != self.before, reads), (True, 1))
        (self.root / "src/new").unlink()
        self.assertEqual(self.hash(), (self.before, 0))
        self.assertNotIn("src/new", self.cache.read_text())

    @unittest.skipIf(os.name == "nt", "no cache on Windows")
    def test_edits_that_look_like_none(self):
        def in_place(new, info):
            self.path.write_bytes(new)
            os.utime(self.path, ns=(info.st_atime_ns, info.st_mtime_ns))

        def renamed(new, info):
            other = self.path.with_name("other")
            other.write_bytes(new)
            os.utime(other, ns=(info.st_atime_ns, info.st_mtime_ns))
            os.replace(other, self.path)

        def through_a_hard_link(new, info):
            link = self.root.parent / "hard"
            os.link(self.path, link)
            link.write_bytes(new)
            os.utime(link, ns=(info.st_atime_ns, info.st_mtime_ns))
            link.unlink()

        for edit in (in_place, renamed, through_a_hard_link):
            with self.subTest(edit.__name__):
                self.path.write_bytes(b"one\n")
                self.fill()
                info = self.path.stat()
                time.sleep(0.02)
                edit(b"two\n", info)
                now = self.path.stat()
                self.assertEqual((now.st_size, now.st_mtime_ns), (info.st_size, info.st_mtime_ns))
                self.assertNotEqual(self.hash()[0], self.before)

    def test_edits_within_one_tick_of_the_clock(self):
        seen = set()
        for number in range(150):
            self.path.write_bytes(b"%04d" % number)
            seen.add(fingerprint.tree_hash(self.root))
        self.assertEqual(len(seen), 150)
        self.assertFalse(self.cache.exists())  # all files are too new to be stored

    @unittest.skipIf(os.name == "nt", "no cache on Windows")
    def test_damaged_cache_is_no_cache(self):
        self.fill()
        good = json.loads(self.cache.read_text())["files"][str(self.path)]
        for text in ("", "{", "[]", "null", '{"files": []}', "[" * 100_000, "\xff\x00",
                     *(json.dumps({"files": {str(self.path): entry}}) for entry in (
                         None, [], good[:-1], [*good[:-1], None], [*good[:-1], "x"], [*good[:-1], good[-1] + "\n"],
                         [0, *good[1:]], {"a": 1}, "text"))):
            with self.subTest(text[:80]):
                self.cache.write_text(text, encoding="latin-1")
                self.assertEqual(self.hash()[0], self.before)
        self.cache.unlink()
        self.cache.mkdir()
        self.assertEqual(self.hash()[0], self.before)

    @unittest.skipIf(os.name == "nt", "no cache on Windows")
    def test_forged_cache_deceives_this_machine_but_not_ci(self):
        self.fill()
        old = json.loads(self.cache.read_text())["files"][str(self.path)][-1]
        self.path.write_bytes(b"BAD\n")
        forged = {"files": {str(self.path): [*fingerprint._stamp(self.path.stat()), old]}}
        self.cache.write_text(json.dumps(forged))
        self.assertEqual(fingerprint.tree_hash(self.root), self.before)  # as setup.md says
        for name in ("CI", "HARNESS_NO_CACHE"):
            with mock.patch.dict(os.environ, {name: "true"}):
                self.cache.write_text(json.dumps(forged))
                self.assertNotEqual(fingerprint.tree_hash(self.root), self.before)
                self.assertEqual(json.loads(self.cache.read_text()), forged)

    def test_no_cache_where_the_ctime_proves_nothing(self):
        true_fstat = os.fstat

        def fstat(number, **changes):
            info = true_fstat(number)
            names = ("st_mode", "st_size", "st_mtime_ns", "st_ctime_ns", "st_ino", "st_dev")
            return mock.Mock(**{name: getattr(info, name) for name in names} | {
                name: change(info) for name, change in changes.items()})

        cases = {"ctime follows mtime": {"st_ctime_ns": lambda info: info.st_mtime_ns},
                 "coarse times": {"st_mtime_ns": lambda info: info.st_mtime_ns // 10**9 * 10**9}}
        time.sleep(0.05)
        with mock.patch.object(fingerprint, "RACY_NS", 0):
            for name, changes in cases.items():
                with self.subTest(name), mock.patch.object(
                        fingerprint.os, "fstat", side_effect=lambda number: fstat(number, **changes)):
                    fingerprint.tree_hash(self.root)
                    self.assertFalse(self.cache.exists())
            self.in_memory.return_value = True
            fingerprint.tree_hash(self.root)
            self.assertFalse(self.cache.exists())
            clock = property(lambda digests: (time.time_ns(), -1))  # files on another file system
            with mock.patch.object(fingerprint._Digests, "_clock", clock):
                fingerprint.tree_hash(self.root)
                self.assertFalse(self.cache.exists())

    @unittest.skipUnless(sys.platform == "linux" and os.path.isdir("/dev/shm"), "needs a tmpfs")
    def test_a_tmpfs_is_recognised(self):
        mock.patch.stopall()
        self.assertTrue(fingerprint._in_memory(os.stat("/dev/shm").st_dev))
        self.assertFalse(fingerprint._in_memory(os.stat("/proc").st_dev))

    @unittest.skipIf(os.name == "nt", "no cache on Windows")
    def test_waits_longer_where_written_pages_stay_in_memory(self):
        """A write through a memory map may get no new time until they are written out."""
        def kernel(expire, writeback):
            for name, value in (("expire", expire), ("writeback", writeback)):
                write(self.root.parent, f"vm/dirty_{name}_centisecs", f"{value}\n")

        time.sleep(0.05)
        with mock.patch.object(fingerprint, "RACY_NS", 10_000_000), \
                mock.patch.object(fingerprint, "DIRTY_PAGES", self.root.parent / "vm"):
            for never in ((6_000_000, 6_000_000), (3000, 0)):
                kernel(*never)
                fingerprint.tree_hash(self.root)
                self.assertFalse(self.cache.exists())
            kernel(3000, 500)  # the usual
            fingerprint.tree_hash(self.root)
            self.assertTrue(self.cache.exists())

    @unittest.skipIf(os.name == "nt" or os.geteuid() == 0, "needs a file we may not read")
    def test_known_file_that_became_unreadable_is_an_error(self):
        self.fill()
        self.path.chmod(0)
        with self.assertRaises(HarnessError):
            fingerprint.tree_hash(self.root)


class TouchedTests(unittest.TestCase):
    def setUp(self):
        self.root = make_repo(self, '[settings]\nfingerprint_exclude = ["gen/**"]\n')
        self.before = fingerprint.stat_state(self.root)
        time.sleep(0.02)

    def touched(self):
        return fingerprint.touched(self.before, fingerprint.stat_state(self.root))

    def test_what_is_no_edit(self):
        (self.root / "src/a.txt").read_text()
        write(self.root, "ignored/x")
        write(self.root, "gen/x")
        write(self.root, "src/temporary").unlink()
        fingerprint.tree_hash(self.root)
        git(self.root, "commit", "-q", "--allow-empty", "-am", "x")
        self.assertEqual(self.touched(), [])

    def test_edit_that_was_undone(self):
        tree = fingerprint.tree_hash(self.root)
        write(self.root, "src/a.txt", "two\n")
        write(self.root, "src/a.txt", "one\n")
        self.assertEqual((fingerprint.tree_hash(self.root), self.touched()), (tree, ["src/a.txt"]))

    @unittest.skipIf(os.name == "nt", "Windows has no ctime")
    def test_undone_with_the_time_put_back(self):
        path = self.root / "src/a.txt"
        info = path.stat()
        path.write_bytes(b"two\n")
        path.write_bytes(b"one\n")
        os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
        self.assertEqual(self.touched(), ["src/a.txt"])

    def test_added_and_removed(self):
        write(self.root, "new")
        (self.root / ".gitignore").unlink()
        self.assertEqual(self.touched()[:2], [".gitignore", "new"])

    @unittest.skipIf(os.name == "nt", "symbolic links need a privilege on Windows")
    def test_behind_links(self):
        outside = write(self.root.parent, "outside/deep/x", "1")
        (self.root / "folder").symlink_to(self.root.parent / "outside")
        (self.root / "file").symlink_to(outside)
        (self.root / "broken").symlink_to("nowhere")
        for limit in (10_000, 0):
            with self.subTest(limit=limit), mock.patch.object(fingerprint, "MAX_LINKED_FILES", limit):
                self.before = fingerprint.stat_state(self.root)
                self.assertEqual(self.touched(), [])
                time.sleep(0.02)
                outside.write_text("2")
                outside.write_text("1")
                self.assertEqual(self.touched(), ["file", "folder"])


class NoGitTests(unittest.TestCase):
    def test_walks_the_tree(self):
        root = make_repo(self, init=False)
        before = fingerprint.tree_hash(root)
        write(root, ".agent-state/x")
        write(root, ".git-like/x")
        with_file = fingerprint.tree_hash(root)
        self.assertNotEqual(with_file, before)
        write(root, ".agent-state/y")
        self.assertEqual(fingerprint.tree_hash(root), with_file)
        self.assertIsNone(fingerprint.head_commit(root))
        self.assertEqual(
            fingerprint.changed_files(root, "origin/main"),
            [".git-like/x", ".gitignore", "agent/checks.toml", "src/a.txt"],
        )

    def test_same_hash_as_with_git(self):
        root = make_repo(self, init=False)
        before = fingerprint.tree_hash(root)
        git(root, "init", "-q")
        self.assertEqual(fingerprint.tree_hash(root), before)


class ChangedFilesTests(unittest.TestCase):
    def test_no_commits(self):
        root = make_repo(self, commit=False)
        self.assertIsNone(fingerprint.head_commit(root))
        self.assertEqual(
            fingerprint.changed_files(root, "main"), [".gitignore", "agent/checks.toml", "src/a.txt"]
        )

    def test_missing_base_falls_back_to_head(self):
        root = make_repo(self)
        write(root, "committed.txt")
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", "second")
        write(root, "src/a.txt", "two\n")
        write(root, "new.txt")
        self.assertFalse(fingerprint.ref_exists(root, "origin/main"))
        self.assertEqual(fingerprint.changed_files(root, "origin/main"), ["new.txt", "src/a.txt"])

    def test_merge_base_not_tip(self):
        root = make_repo(self)
        git(root, "checkout", "-q", "-b", "feature")
        write(root, "feature.txt")
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", "feature")
        git(root, "checkout", "-q", "main")
        write(root, "main-only.txt")
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", "main")
        git(root, "checkout", "-q", "feature")
        self.assertEqual(fingerprint.changed_files(root, "main"), ["feature.txt"])
        self.assertEqual(fingerprint.head_commit(root), git(root, "rev-parse", "HEAD"))

    def test_unrelated_history_compares_with_ref(self):
        root = make_repo(self)
        git(root, "checkout", "-q", "--orphan", "island")
        write(root, "src/a.txt", "other\n")
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", "island")
        self.assertEqual(fingerprint.changed_files(root, "main"), ["src/a.txt"])

    def test_deleted_renamed_and_staged_only(self):
        root = make_repo(self)
        git(root, "mv", "src/a.txt", "src/b.txt")
        self.assertEqual(fingerprint.changed_files(root, "main"), ["src/a.txt", "src/b.txt"])
        git(root, "reset", "-q", "--hard")
        (root / "src/a.txt").unlink()
        self.assertEqual(fingerprint.changed_files(root, "main"), ["src/a.txt"])
        write(root, "src/a.txt", "staged\n")
        git(root, "add", "-A")
        write(root, "src/a.txt", "one\n")
        self.assertEqual(fingerprint.changed_files(root, "main"), ["src/a.txt"])

    def test_ignored_and_state_left_out(self):
        root = make_repo(self)
        write(root, ".gitignore", "ignored/\n")
        write(root, "ignored/x")
        write(root, ".agent-state/x")
        self.assertEqual(fingerprint.changed_files(root, "main"), [".gitignore"])

    def test_root_below_the_git_top_level(self):
        top = make_repo(self)
        root = top / "service"
        write(root, "agent/checks.toml", REGISTRY)
        git(top, "add", "-A")
        git(top, "commit", "-q", "-m", "service")
        before = fingerprint.tree_hash(root)
        write(top, "src/a.txt", "outside\n")
        self.assertEqual(fingerprint.tree_hash(root), before)
        write(root, "x.txt")
        self.assertEqual(fingerprint.changed_files(root, "main"), ["x.txt"])

    def test_hidden_files(self):
        root = make_repo(self)
        for name in ("b", "c", "d"):
            write(root, name)
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", "more")
        self.assertEqual(fingerprint.hidden_files(root), [])
        git(root, "update-index", "--skip-worktree", "b", "d")
        git(root, "update-index", "--assume-unchanged", "c")
        git(root, "config", "core.sparseCheckout", "true")
        (root / "d").unlink()  # as in a sparse checkout
        write(root, "b", "changed")
        # In a sparse checkout git takes the flag off a file that is there, and sees the edit.
        self.assertEqual(fingerprint.hidden_files(root), ["c"])
        self.assertEqual(fingerprint.sparse_files(root), ["d"])
        self.assertEqual(fingerprint.changed_files(root, "main"), ["b", "c"])
        (root / "c").unlink()  # git does not report this deletion either
        self.assertEqual(fingerprint.changed_files(root, "main"), ["b", "c"])
        git(root, "config", "core.sparseCheckout", "false")  # then someone deleted it
        self.assertEqual(fingerprint.hidden_files(root), ["b", "c", "d"])
        self.assertFalse(fingerprint.has_uncommitted_changes(root))
        self.assertEqual(fingerprint.changed_files(root, "main"), ["b", "c", "d"])
        self.assertEqual(fingerprint.sparse_files(root), [])
        self.assertEqual(fingerprint.hidden_files(make_repo(self, init=False)), [])

    def test_files_in_a_submodule_that_was_never_fetched(self):
        library, top = make_repo(self), make_repo(self)
        git(top, "submodule", "add", "-q", str(library), "lib")
        git(top, "commit", "-q", "-m", "submodule")
        root = top.parent / "clone"
        git(top, "clone", "-q", str(top), str(root))
        self.assertEqual(fingerprint.changed_files(root, "HEAD"), [])
        self.assertFalse(fingerprint.has_uncommitted_changes(root))
        empty = fingerprint.tree_hash(root)
        write(root, "lib/x.py", "good")
        good = fingerprint.tree_hash(root)
        write(root, "lib/x.py", "BAD")
        self.assertEqual(len({empty, good, fingerprint.tree_hash(root)}), 3)
        self.assertEqual(fingerprint.changed_files(root, "HEAD"), ["lib", "lib/x.py"])
        self.assertTrue(fingerprint.has_uncommitted_changes(root))

    def test_ignored_folder_in_place_of_a_deleted_file(self):
        root = make_repo(self)
        write(root, "build", "a file")
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", "build")
        (root / "build").unlink()
        write(root, ".gitignore", "build/\n")
        write(root, "build/x", "1")
        before = fingerprint.tree_hash(root)
        write(root, "build/x", "2")
        self.assertEqual(fingerprint.tree_hash(root), before)

    def test_hidden_files_in_a_submodule(self):
        library, root = make_repo(self), make_repo(self)
        git(root, "submodule", "add", "-q", str(library), "lib")
        git(root, "commit", "-q", "-m", "submodule")
        git(root / "lib", "update-index", "--skip-worktree", "src/a.txt")
        self.assertEqual(fingerprint.changed_files(root, "main"), ["lib/src/a.txt"])

    def test_removed_or_missing_submodule(self):
        library = make_repo(self)
        root = make_repo(self)
        git(root, "submodule", "add", "-q", str(library), "lib")
        git(root, "commit", "-q", "-m", "submodule")
        git(root, "checkout", "-q", "-b", "work")
        self.assertEqual(fingerprint.changed_files(root, "main"), [])
        write(library, "new", "1")
        git(library, "add", "-A")
        git(library, "commit", "-q", "-m", "new")
        git(root / "lib", "pull", "-q")
        git(root, "commit", "-q", "-am", "bump")
        git(root, "submodule", "deinit", "-q", "-f", "lib")
        self.assertEqual(fingerprint.changed_files(root, "main"), ["lib", "lib/"])
        git(root, "rm", "-q", "lib")
        self.assertEqual(fingerprint.changed_files(root, "main"), [".gitmodules", "lib", "lib/"])

    @unittest.skipIf(os.name == "nt", "symbolic links need a privilege on Windows")
    def test_links_to_changed_files(self):
        root = make_repo(self)
        write(root, "shared/deep/s", "1")
        write(root, "shared/other", "1")
        write(root, "links/keep")
        (root / "links/file").symlink_to("../shared/deep/s")
        (root / "links/folder").symlink_to("../shared")
        (root / "links/chain").symlink_to("file")
        (root / "links/other").symlink_to("../shared/other")
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", "links")
        self.assertEqual(fingerprint.changed_files(root, "main"), [])
        write(root, "shared/deep/s", "2")
        self.assertEqual(fingerprint.changed_files(root, "main"),
                         ["links/chain", "links/file", "links/folder", "links/folder/", "shared/deep/s"])
        git(root, "checkout", "-q", ".")
        (root / "links/file").unlink()
        (root / "links/file").symlink_to("../src/a.txt")
        self.assertEqual(fingerprint.changed_files(root, "main"), ["links/chain", "links/file"])

    @unittest.skipIf(os.name == "nt", "symbolic links need a privilege on Windows")
    def test_links_to_unknown_files_count_as_changed(self):
        root = make_repo(self)
        write(root.parent, "outside/x")
        (root / "folder").symlink_to(root.parent / "outside")
        (root / "file").symlink_to(root.parent / "outside/x")
        (root / "dangling").symlink_to("nowhere")
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", "links")
        self.assertEqual(fingerprint.changed_files(root, "main"), ["file", "folder", "folder/"])
        self.assertFalse(fingerprint.has_uncommitted_changes(root))
        (root / "folder").unlink()
        self.assertIn("folder/", fingerprint.changed_files(root, "main"))

    @unittest.skipIf(os.name == "nt", "symbolic links need a privilege on Windows")
    def test_link_loops(self):
        root = make_repo(self)
        write(root, "src/x")
        (root / "src/a2").symlink_to("b2")
        (root / "src/b2").symlink_to("a2")
        self.assertEqual(fingerprint.changed_files(root, "main"), ["src/a2", "src/b2", "src/x"])
        self.assertEqual(fingerprint.tree_hash(root), fingerprint.tree_hash(root))
        self.assertEqual(fingerprint.unhashed_links(root), [])

    @unittest.skipIf(os.name == "nt" or os.geteuid() == 0, "needs a folder we may not enter")
    def test_link_that_may_not_be_followed(self):
        root = make_repo(self)
        write(root.parent, "secret/y/x")
        (root / "sec").symlink_to(root.parent / "secret/y/x")
        os.chmod(root.parent / "secret", 0)
        self.addCleanup(os.chmod, root.parent / "secret", 0o700)
        self.assertEqual(fingerprint.changed_files(root, "main"), ["sec"])
        with self.assertRaisesRegex(HarnessError, "fingerprint_exclude"):
            fingerprint.tree_hash(root)
        write(root, "agent/checks.toml", REGISTRY + '[settings]\nfingerprint_exclude = ["sec"]\n')
        fingerprint.tree_hash(root)

    @unittest.skipIf(os.name == "nt", "symbolic links need a privilege on Windows")
    def test_link_to_a_listed_folder_costs_no_git_call(self):
        root = make_repo(self)
        write(root, "src/x")
        for number in range(20):
            (root / f"link{number}").symlink_to("src")
        with mock.patch.object(fingerprint, "_git", wraps=fingerprint._git) as calls:
            fingerprint.tree_hash(root)
        self.assertLess(calls.call_count, 10)

    def test_folder_that_an_outer_repository_ignores(self):
        root = make_repo(self) / "ignored" / "project"
        write(root, "agent/checks.toml", REGISTRY)
        write(root, "src/a")
        self.assertEqual(fingerprint.changed_files(root, "main"), ["agent/checks.toml", "src/a"])

    def test_is_local_base(self):
        root = make_repo(self)

        def answers(*refs):
            return [fingerprint.is_local_base(root, ref) for ref in refs]

        git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.assertEqual(answers("main", "refs/heads/main", "origin/main", "HEAD~0", "nope"),
                         [True, True, False, False, False])
        root = make_repo(self, commit=False)
        self.assertEqual(answers("main"), [False])
        root = make_repo(self, init=False)
        self.assertEqual(answers("main"), [False])

    def commit(self, root, name):
        write(root, name, name)
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", name)
        return git(root, "rev-parse", "HEAD")

    BOTH = ("fast", "full")

    def bases(self, root, tier="fast"):
        return fingerprint.comparison_bases(root, "main", tier)

    def test_a_local_base_that_moves_still_compares_with_the_last_pass(self):
        moves = (["branch", "-f", "main"], ["checkout", "-q", "-B", "main"], ["tag", "main"],
                 ["branch", "-M", "work", "main"], ["branch", "-D", "main"])
        for move in moves:
            with self.subTest(move):
                root = make_repo(self)
                first = git(root, "rev-parse", "HEAD")
                fingerprint.remember_base(root, "main")
                git(root, "checkout", "-q", "-b", "work")
                self.commit(root, "b")
                git(root, *move)
                self.assertIn(first, self.bases(root))
                self.assertEqual(fingerprint.changed_files(root, "main"), ["b"])

    def test_rewritten_base(self):
        for amend in (["commit", "-q", "--amend", "-m", "x"], ["reset", "-q", "--hard", "HEAD~1"]):
            with self.subTest(amend):
                root = make_repo(self)
                second = self.commit(root, "b")
                fingerprint.advance_base(root, "main", self.BOTH)
                git(root, "checkout", "-q", "-b", "older", "HEAD~1")
                git(root, "checkout", "-q", "main")
                git(root, *amend)
                head = git(root, "rev-parse", "HEAD")
                self.assertEqual(self.bases(root), [head, second])
                if "--amend" in amend:  # nor does a new branch hide it
                    git(root, "checkout", "-q", "-b", "next")
                    self.commit(root, "d")
                    self.assertEqual(self.bases(root), [head, second])
                git(root, "checkout", "-q", "older")  # never had it, so is not to blame
                self.commit(root, "c")
                self.assertNotIn(second, self.bases(root))
                git(root, "checkout", "-q", "main")
                fingerprint.advance_base(root, "main", self.BOTH)
                self.assertEqual(self.bases(root), [head])

    def test_only_a_pass_of_the_base_branch_itself_is_remembered(self):
        root = make_repo(self)
        first = git(root, "rev-parse", "HEAD")
        fingerprint.remember_base(root, "main")
        git(root, "branch", "side")
        second = self.commit(root, "bad")
        for branch in ("fix", "side"):  # ahead of main, and merged into it
            git(root, "checkout", "-q", "-B", branch, *(["main"] if branch == "fix" else ["side"]))
            self.commit(root, branch)
            if branch == "side":
                git(root, "checkout", "-q", "main")
                git(root, "merge", "-q", "--no-ff", "-m", "m", "side")
                git(root, "checkout", "-q", "side")
            fingerprint.advance_base(root, "main", self.BOTH)
            git(root, "checkout", "-q", "main")
            self.assertEqual(self.bases(root)[-1], first)
        self.assertNotEqual(self.bases(root), [second])

    def test_tiers_are_remembered_apart(self):
        root = make_repo(self)
        first = git(root, "rev-parse", "HEAD")
        fingerprint.remember_base(root, "main")
        second = self.commit(root, "b")
        fingerprint.advance_base(root, "main", ("fast",))
        self.assertEqual((self.bases(root), self.bases(root, "full")), ([second], [second, first]))

    def test_memory_that_starts_on_an_older_branch(self):
        root = make_repo(self)
        git(root, "branch", "old")
        tip = self.commit(root, "b")
        git(root, "checkout", "-q", "old")
        fingerprint.remember_base(root, "main")
        self.assertNotIn(tip, self.bases(root))
        git(root, "checkout", "-q", "main")
        self.assertEqual(self.bases(root), [tip])

    def test_files_that_keep_a_pass_from_being_remembered(self):
        root = make_repo(self, '[settings]\nfingerprint_exclude = ["gen.txt"]\n')
        fingerprint.remember_base(root, "main")
        second = self.commit(root, "b")
        write(root, "gen.txt")
        write(root, "other")
        self.assertEqual(fingerprint.advance_base(root, "main", ("fast",)), ["other"])
        self.assertEqual(len(self.bases(root)), 2)
        (root / "other").unlink()
        self.assertEqual(fingerprint.advance_base(root, "main", ("fast",)), [])
        self.assertEqual(self.bases(root), [second])

    def test_worktrees_share_what_passed(self):
        root = make_repo(self)
        first = git(root, "rev-parse", "HEAD")
        other = root.parent / "other"
        git(root, "worktree", "add", "-q", "-b", "work", str(other))
        fingerprint.remember_base(other, "main")
        self.assertTrue((root / fingerprint.BASE_FILE).exists())  # survives `git worktree remove`
        second = self.commit(root, "b")
        self.assertEqual(self.bases(root), [second, first])
        git(other, "merge", "-q", "main")
        self.assertIn(first, self.bases(other))
        fingerprint.advance_base(root, "main", ("fast",))
        self.assertEqual(self.bases(other), [second])

    def test_two_base_branches_keep_a_memory_each(self):
        root = make_repo(self)
        first = git(root, "rev-parse", "HEAD")
        git(root, "branch", "rel/1")
        git(root, "branch", "rel.1")
        fingerprint.remember_base(root, "main")
        self.commit(root, "b")
        for other in ("rel/1", "rel.1"):
            fingerprint.remember_base(root, other)
        for lost in ("nothing", "file"):
            with self.subTest(lost=lost):
                if lost == "file":
                    (root / fingerprint.BASE_FILE).unlink()
                self.assertIn(first, self.bases(root))
                self.assertEqual(fingerprint.comparison_bases(root, "rel/1"), [first])
        # What the version before this one wrote, and what it can still read.
        old = {"base_ref": "main", "fast": {"commit": first, "passed": True}, "full": {"commit": first, "passed": False}}
        write(root, fingerprint.BASE_FILE, json.dumps(old))
        fingerprint.remember_base(root, "rel/1")
        self.assertEqual(fingerprint._read_memory(root / fingerprint.BASE_FILE, "main"),
                         {"fast": (first, True), "full": (first, False)})
        fingerprint._write_memory(root / fingerprint.BASE_FILE, "main", {"full": (first, True)})
        data = json.loads((root / fingerprint.BASE_FILE).read_text())
        self.assertEqual((data["base_ref"], data["fast"], list(data["others"])), ("main", old["fast"], ["rel/1"]))

    def refs(self, root):
        return git(root, "for-each-ref", "--format=%(objectname)", fingerprint.BASE_REFS).split()

    def test_memory_survives_the_loss_of_either_copy(self):
        root = make_repo(self)
        first = git(root, "rev-parse", "HEAD")
        fingerprint.remember_base(root, "main")
        second = self.commit(root, "b")
        (root / fingerprint.BASE_FILE).unlink()
        self.assertEqual(self.bases(root), [second, first])
        fingerprint.remember_base(root, "main")
        for tier in self.BOTH:
            git(root, "update-ref", "-d", f"{fingerprint.BASE_REFS}/{tier}/main")
        self.assertEqual(self.bases(root), [second, first])
        fingerprint.remember_base(root, "main")
        self.assertEqual(self.refs(root), [first, first])
        # Moving the refs alone hides nothing, and the next pass corrects them. So does
        # one after a pass in a sandbox, which could not write them.
        for tier in self.BOTH:
            git(root, "update-ref", f"{fingerprint.BASE_REFS}/{tier}/main", "HEAD")
        self.assertEqual(self.bases(root), [second, first])
        fingerprint.advance_base(root, "main", self.BOTH)
        self.assertEqual((self.bases(root), self.refs(root)), ([second], [second, second]))
        for tier in self.BOTH:
            git(root, "update-ref", f"{fingerprint.BASE_REFS}/{tier}/main", first)
        fingerprint.advance_base(root, "main", self.BOTH)
        self.assertEqual(self.refs(root), [second, second])

    def test_memory_refs_stay_in_this_clone(self):
        root = make_repo(self)
        server = root.parent / "server"
        git(root, "init", "-q", "--bare", str(server))
        git(root, "remote", "add", "origin", str(server))
        fingerprint.remember_base(root, "main")
        for args in (["-u", "main"], ["--all"], ["--tags"]):
            git(root, "push", "-q", "origin", *args)
        self.assertEqual(git(server, "for-each-ref", "--format=%(refname)"), "refs/heads/main")
        self.assertEqual(git(root, "status", "--porcelain"), "")
        self.assertEqual(fingerprint.changed_files(root, "main"), [])

    @unittest.skipIf(os.name == "nt" or os.geteuid() == 0, "needs a folder we may not write to")
    def test_folders_that_a_sandbox_makes_read_only(self):
        for denied in ([".git", ".git/refs"], [".agent-state/evidence"], [".git", ".git/refs", ".agent-state/evidence"]):
            with self.subTest(denied):
                root = make_repo(self)
                first = git(root, "rev-parse", "HEAD")
                (root / ".agent-state/evidence").mkdir(parents=True)
                for name in denied:
                    (root / name).chmod(0o555)
                    self.addCleanup((root / name).chmod, 0o755)
                fingerprint.remember_base(root, "main")
                self.assertEqual(fingerprint.advance_base(root, "main", self.BOTH), [])
                fingerprint.tree_hash(root)
                self.assertEqual(self.bases(root), [first])
                for name in denied:
                    (root / name).chmod(0o755)
                if len(denied) < 3:
                    second = self.commit(root, "b")
                    self.assertEqual(self.bases(root), [second, first])

    def test_damaged_or_foreign_memory(self):
        root = make_repo(self)
        head = git(root, "rev-parse", "HEAD")
        for text in ("{", "[]", '{"base_ref": "main", "fast": {"commit": "--x"}}',
                     '{"base_ref": "other", "fast": {"commit": "%s"}}' % ("0" * 40)):
            write(root, fingerprint.BASE_FILE, text)
            self.assertEqual(self.bases(root), [head], text)
        write(root, fingerprint.BASE_FILE, '{"base_ref": "main", "fast": {"commit": "%s"}}' % ("0" * 40))
        with self.assertRaisesRegex(HarnessError, "no longer exists"):
            self.bases(root)

    def test_a_local_name_does_not_replace_a_remote_branch(self):
        root = make_repo(self)
        first = git(root, "rev-parse", "HEAD")
        git(root, "update-ref", "refs/remotes/origin/main", first)
        self.commit(root, "b")
        git(root, "branch", "origin/main")
        git(root, "tag", "origin/main")
        self.assertEqual(fingerprint.comparison_bases(root, "origin/main"), [first])
        fingerprint.remember_base(root, "origin/main")
        self.assertFalse((root / fingerprint.BASE_FILE).exists())

    def test_local_branch_that_follows_a_remote_one(self):
        root = make_repo(self)
        first = git(root, "rev-parse", "HEAD")
        git(root, "update-ref", "refs/remotes/origin/main", first)
        git(root, "config", "remote.origin.url", "nowhere")
        git(root, "config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*")
        git(root, "branch", "-q", "--set-upstream-to=origin/main", "main")
        fingerprint.remember_base(root, "main")
        second = self.commit(root, "b")
        self.assertEqual(self.bases(root), [first])
        self.assertFalse(fingerprint.is_local_base(root, "main"))
        git(root, "update-ref", "refs/remotes/origin/main", second)  # pushed: the server decides
        self.assertEqual(self.bases(root), [second])
        git(root, "commit", "-q", "--amend", "-m", "rebased before the push")
        git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
        write(root, fingerprint.BASE_FILE, '{"base_ref": "main", "fast": {"commit": "%s"}}' % second)
        self.assertEqual(self.bases(root), [git(root, "rev-parse", "HEAD")])
        git(root, "reset", "-q", "--hard", second)
        fingerprint._write_memory(root / fingerprint.BASE_FILE, "main", {"fast": (first, False)})
        git(root, "branch", "--unset-upstream", "main")
        self.assertEqual(self.bases(root), [second, first])

    def test_merge_base(self):
        root = make_repo(self)
        first = git(root, "rev-parse", "HEAD")
        git(root, "checkout", "-q", "-b", "work")
        git(root, "commit", "-q", "--allow-empty", "-m", "second")
        self.assertEqual(fingerprint.merge_base(root, "main"), first)
        self.assertIsNone(fingerprint.merge_base(root, "origin/main"))
        self.assertIsNone(fingerprint.merge_base(make_repo(self, init=False), "main"))

    def test_option_like_ref_is_refused(self):
        with self.assertRaises(HarnessError):
            fingerprint.changed_files(make_repo(self), "--output=x")


class DeviceTests(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "symbolic links need a privilege on Windows")
    def test_a_link_to_a_device_is_not_a_device(self):
        with tempfile.TemporaryDirectory() as folder:
            link = Path(folder) / "link"
            link.symlink_to(os.devnull)
            self.assertFalse(fingerprint._is_device(link))
            self.assertFalse(fingerprint._is_device(Path(folder) / "missing"))
        self.assertTrue(fingerprint._is_device(Path(os.devnull)))


if __name__ == "__main__":
    unittest.main()
