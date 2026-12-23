import json
import os
import shutil
import signal
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import check
import evidence
import fingerprint
import util
from test_fingerprint import git, make_repo, write
from util import HarnessError, one_line, repo_root, run_command, shell_command, tail


def entry(name, code="pass", tier="fast", **extra):
    """A [[check]] table that runs `code` with this Python."""
    fields = {"name": name, "tier": tier, "run": [sys.executable, "-c", code], "fix": f"fix {name}", **extra}
    return "[[check]]\n" + "".join(f"{k} = {json.dumps(v)}\n" for k, v in fields.items())


FAIL = "print('went wrong'); raise SystemExit(7)"
SLEEP = "import time; print('begun', flush=True); time.sleep(60)"


class RunTierTests(unittest.TestCase):
    def run_checks(self, *entries, tier="fast", settings="", **options):
        self.root = make_repo(self, settings + "".join(entries))
        self.record = check.run_tier(self.root, tier, **options)
        return self.record

    def statuses(self):
        return {r["name"]: r["status"] for r in self.record["results"]}

    def test_pass_and_record_shape(self):
        record = self.run_checks(entry("ok", "print('noise')"))
        self.assertEqual(
            set(record),
            {"schema", "tier", "tree", "tree_stable", "touched_files", "head", "bases", "base_ref",
             "base_ref_resolved", "base_ref_local", "base_held_by", "started", "duration_s", "overall", "results"},
        )
        self.assertEqual((record["schema"], record["tier"], record["overall"]), (1, "fast", "pass"))
        self.assertIs(record["tree_stable"], True)
        self.assertEqual(record["tree"], fingerprint.tree_hash(self.root))
        self.assertEqual(record["head"], git(self.root, "rev-parse", "HEAD"))
        result = dict(record["results"][0])
        self.assertGreaterEqual(result.pop("duration_s"), 0)
        self.assertEqual(result, {
            "name": "ok", "tier": "fast", "status": "pass", "blocking": True,
            "exit_code": 0, "output_tail": "", "fix": "fix ok",
        })
        self.assertEqual(evidence.load_latest(self.root, "fast"), record)

    def test_proof_verdict_survives_a_successful_check(self):
        for verdict in ("weak proof: could not load", "nothing to prove: no tests", "proved: failed on base"):
            with self.subTest(verdict):
                record = self.run_checks(entry("prove", f"print('runner noise'); print({verdict!r})"))
                self.assertEqual(record["results"][0]["proof"], verdict)
                self.assertIn(verdict, check.summary(record))
                report = evidence.render_markdown(self.root)
                self.assertIn(verdict, report)
                self.assertNotIn("runner noise", report)
                self.assertEqual(verdict in report.split("### Not verified")[1], not verdict.startswith("proved:"))

    def test_inconclusive_proof_is_an_error(self):
        record = self.run_checks(entry("prove", "print('no tests ran'); raise SystemExit(3)"))
        self.assertEqual(record["overall"], "fail")
        self.assertEqual(self.statuses(), {"prove": "error"})
        self.assertIn("no tests ran", check.summary(record))

    @unittest.skipIf(os.name == "nt", "symbolic links need a privilege on Windows")
    def test_linked_directory_selects_its_descendant_checks(self):
        root = make_repo(self, entry("linked", FAIL, paths=["packages/shared/**/*.py"]))
        write(root, "lib/mod.py", "x = 1")
        (root / "packages").mkdir()
        (root / "packages/shared").symlink_to("../lib")
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", "link")
        self.assertEqual(check.run_tier(root, "fast")["results"][0]["status"], "skip")
        write(root, "lib/mod.py", "x = 2")
        self.assertEqual(check.run_tier(root, "fast")["results"][0]["status"], "fail")

    def test_failure_does_not_stop_later_checks(self):
        record = self.run_checks(entry("bad", FAIL), entry("ok"))
        self.assertEqual(self.statuses(), {"bad": "fail", "ok": "pass"})
        self.assertEqual(record["overall"], "fail")
        self.assertEqual(record["results"][0]["exit_code"], 7)
        self.assertIn("went wrong", record["results"][0]["output_tail"])

    def test_non_blocking_failure_warns(self):
        record = self.run_checks(entry("bad", FAIL, blocking=False))
        self.assertEqual((self.statuses()["bad"], record["overall"]), ("warn", "pass"))

    def test_timeout(self):
        begin = time.monotonic()
        record = self.run_checks(entry("slow", SLEEP, timeout_seconds=1))
        self.assertLess(time.monotonic() - begin, 30)
        self.assertEqual((self.statuses()["slow"], record["overall"]), ("timeout", "fail"))
        self.assertIn("begun", record["results"][0]["output_tail"])
        self.assertIsNone(record["results"][0]["exit_code"])

    def test_default_timeout_comes_from_settings(self):
        self.run_checks(entry("slow", SLEEP), settings="[settings]\ncheck_timeout_seconds = 1\n")
        self.assertEqual(self.statuses()["slow"], "timeout")

    def test_non_blocking_timeout_and_error_do_not_fail(self):
        record = self.run_checks(
            entry("slow", SLEEP, timeout_seconds=1, blocking=False),
            entry("gone", run=["no-such-program-xyz"], blocking=False),
        )
        self.assertEqual(self.statuses(), {"slow": "timeout", "gone": "error"})
        self.assertEqual(record["overall"], "pass")

    def test_cannot_start(self):
        record = self.run_checks(entry("gone", run=["no-such-program-xyz"]))
        self.assertEqual((self.statuses()["gone"], record["overall"]), ("error", "fail"))
        self.assertIsNone(record["results"][0]["exit_code"])

    def test_shell_cannot_find_command(self):
        record = self.run_checks(entry("gone", run="no-such-program-xyz"))
        # cmd.exe may return 1, which cannot be told from an ordinary failure.
        self.assertIn(self.statuses()["gone"], ("error", "fail") if os.name == "nt" else ("error",))
        self.assertEqual(record["overall"], "fail")

    def test_string_uses_the_shell(self):
        self.run_checks(entry("ok", run="git --version && git --version"))
        self.assertEqual(self.statuses()["ok"], "pass")

    @unittest.skipUnless(shutil.which("bash"), "needs bash")
    def test_a_failure_in_the_middle_of_a_command_counts(self):
        cases = {"exit 3 | cat": "fail", "exit 3 | cat; true": "fail", "echo a | cat": "pass",
                 "echo lint; false\necho types; true": "fail", "\necho one\n": "pass",
                 "echo a &&\necho b": "pass", "no-such-program-xyz | cat": "error"}
        self.run_checks(*(entry(f"c{i}", run=run) for i, run in enumerate(cases)))
        self.assertEqual(list(self.statuses().values()), list(cases.values()))

    @unittest.skipIf(os.name == "nt" or not shutil.which("bash"), "needs bash and SIGPIPE")
    def test_a_pipe_that_closes_early_is_explained(self):
        record = self.run_checks(entry("head", run="yes | head -1"))
        self.assertEqual((record["overall"], record["results"][0]["exit_code"]), ("fail", 141))
        self.assertIn("stopped reading", record["results"][0]["output_tail"])

    def test_a_pipe_without_bash_is_an_error_that_says_what_to_do(self):
        with mock.patch.object(util, "_bash", lambda: None):
            record = self.run_checks(entry("piped", run="git --version | git hash-object --stdin"))
        self.assertEqual((self.statuses()["piped"], record["overall"]), ("error", "fail"))
        self.assertIn("Install bash, use a list, or call a script file", check.summary(record))

    def test_endless_output_is_stopped(self):
        code = "import sys\nwhile True: sys.stdout.write('x' * 99 + '\\n')"
        with mock.patch.object(util, "MAX_OUTPUT_BYTES", 1_000_000):
            record = self.run_checks(entry("loop", code), entry("soft", code, blocking=False))
        self.assertEqual((self.statuses(), record["overall"]), ({"loop": "fail", "soft": "warn"}, "fail"))
        self.assertIsNone(record["results"][0]["exit_code"])
        self.assertIn("MB of output", record["results"][0]["output_tail"])

    def test_a_hung_python_check_shows_how_far_it_came(self):
        self.run_checks(entry("slow", "import time; print('test_foo'); time.sleep(60)", timeout_seconds=1))
        self.assertIn("test_foo", self.record["results"][0]["output_tail"])

    def test_runs_in_the_root(self):
        self.run_checks(entry("here", "open('agent/checks.toml')"))
        self.assertEqual(self.statuses()["here"], "pass")

    def test_unstable_tree(self):
        record = self.run_checks(entry("writer", "open('made.txt', 'w')"))
        self.assertIs(record["tree_stable"], False)
        self.assertEqual((self.statuses()["writer"], record["overall"]), ("pass", "unverified"))

    def test_an_edit_that_was_undone_is_not_a_pass(self):
        # A stand-in for what fingerprint.py does.
        def state(root):
            return {"src/a.txt": (root / "src/a.txt").stat().st_mtime_ns}

        def touched(before, after):
            return [name for name in before if before[name] != after[name]]

        code = ("import os; f = 'src/a.txt'; old = open(f).read(); open(f, 'w').write('x'); "
                "open(f, 'w').write(old); os.utime(f, ns=(1, 1))")
        with mock.patch.object(fingerprint, "stat_state", state, create=True), \
                mock.patch.object(fingerprint, "touched", touched, create=True):
            record = self.run_checks(entry("undone", code))
            self.assertEqual((record["tree"], record["tree_stable"]), (fingerprint.tree_hash(self.root), False))
            self.assertEqual((record["overall"], record["touched_files"]), ("unverified", ["src/a.txt"]))
            self.assertIn("(src/a.txt)", check.summary(record))
            self.assertIn("changed while the checks ran: `src/a.txt`", evidence.render_markdown(self.root))
            self.assertEqual(self.run_checks(entry("ok"))["overall"], "pass")

    def test_an_edit_that_was_undone_is_seen_by_the_real_thing(self):
        code = "f = 'src/a.txt'; old = open(f).read(); open(f, 'w').write('x'); open(f, 'w').write(old)"
        record = self.run_checks(entry("undone", code))
        self.assertEqual((record["overall"], record["touched_files"]), ("unverified", ["src/a.txt"]))

    def test_generated_code_may_be_written_again(self):
        """As in `make generate && git diff --exit-code`."""
        code = "f = 'src/a.txt'; old = open(f).read(); open(f, 'w').write(old)"
        record = self.run_checks(entry("generate", code))
        self.assertIn("`rewrites`", check.summary(record))
        record = self.run_checks(entry("generate", code, rewrites=["src/*.txt"]))
        self.assertEqual((record["overall"], record["touched_files"]), ("pass", []))
        # Other files, other content and a check that did not run get no exemption.
        for entries in ((entry("generate", code, rewrites=["src/b.txt"]),),
                        (entry("generate", code + "; open(f, 'w').write('new')", rewrites=["src/*.txt"]),),
                        (entry("writer", code), entry("generate", rewrites=["src/*.txt"], paths=["nothing/**"]))):
            self.assertEqual(self.run_checks(*entries)["overall"], "unverified")

    @unittest.skipIf(os.name == "nt" or getattr(os, "geteuid", int)() == 0, "needs folder permissions")
    def test_a_record_that_cannot_be_written(self):
        self.run_checks(entry("ok"), settings='[settings]\nbase_ref = "main"\n')
        folder = self.root / ".agent-state/evidence"
        old = evidence.load_latest(self.root, "fast")
        folder.chmod(0o500)
        self.addCleanup(folder.chmod, 0o700)
        with self.assertRaises(HarnessError):  # the stop hook needs a record
            check.run_tier(self.root, "fast")
        record = check.run_tier(self.root, "fast", must_record=False)
        self.assertEqual(record["overall"], "pass")
        self.assertIn(str(folder), record["not_recorded"])
        self.assertIn("NOT RECORDED", check.summary(record))
        self.assertEqual(evidence.load_latest(self.root, "fast"), old)
        folder.chmod(0o700)
        self.assertNotIn("not_recorded", check.run_tier(self.root, "fast", must_record=False))

    @unittest.skipIf(os.name == "nt", "symbolic links need a privilege on Windows")
    def test_writing_behind_a_link_says_what_to_do(self):
        code = ("import os, time; os.makedirs('ignored', exist_ok=True); "
                "open('ignored/x', 'w').write(str(time.time_ns()))")
        for settings, overall in (("", "unverified"), ('[settings]\nfingerprint_exclude = ["out"]\n', "pass")):
            root = make_repo(self, settings + entry("w", code))
            (root / "ignored").mkdir()
            (root / "out").symlink_to("ignored")
            record = check.run_tier(root, "fast")
            self.assertEqual(record["overall"], overall)
            self.assertEqual("settings.fingerprint_exclude" in check.summary(record), overall != "pass")

    def test_failure_outranks_unstable_tree(self):
        record = self.run_checks(entry("writer", "open('made.txt', 'w')"), entry("bad", FAIL))
        self.assertIs(record["tree_stable"], False)
        self.assertEqual(record["overall"], "fail")

    def test_ignored_output_keeps_the_tree_stable(self):
        record = self.run_checks(entry("w", "import os; os.mkdir('ignored'); open('ignored/x', 'w')"))
        self.assertEqual(record["overall"], "pass")

    def test_paths(self):
        checks = (entry("docs", FAIL, paths=["docs/**"]), entry("src", paths=["src/**"]))
        self.run_checks(*checks)
        self.assertEqual(self.statuses(), {"docs": "skip", "src": "skip"})
        self.assertEqual(self.record["overall"], "pass")
        self.assertIn("WARNING: no check ran", check.summary(self.record))
        write(self.root, "src/new.txt")
        self.record = check.run_tier(self.root, "fast")
        self.assertEqual(self.statuses(), {"docs": "skip", "src": "pass"})
        self.record = check.run_tier(self.root, "fast", all_checks=True)
        self.assertEqual(self.statuses(), {"docs": "fail", "src": "pass"})

        # A pass, but labelled so that nobody reads it as "checked".
        self.assertIn("PASS - no checks applied to the changed files", check.summary(check.run_tier(
            make_repo(self, "".join(checks)), "fast")))

    def test_paths_with_a_bare_folder_name(self):
        self.root = make_repo(self, entry("src", paths=["src"]) + entry("one", paths=["src/a.txt"]))
        write(self.root, "src/a.txt", "two\n")
        self.record = check.run_tier(self.root, "fast")
        self.assertEqual(self.statuses(), {"src": "pass", "one": "pass"})

    def test_edit_while_the_tier_starts_is_not_a_pass(self):
        self.root = make_repo(self, entry("src", FAIL, paths=["src/**"]) + entry("ok"))
        for name in ("changed_files", "tree_hash"):
            original, edits = getattr(fingerprint, name), []

            def edit_after(*args):
                result = original(*args)
                if not edits:
                    edits.append(write(self.root, "src/a.txt", f"edited after {name}"))
                return result

            with self.subTest(name), mock.patch.object(fingerprint, name, edit_after):
                self.assertNotEqual(check.run_tier(self.root, "fast")["overall"], "pass")
                git(self.root, "checkout", "-q", ".")

    def test_edit_to_a_hidden_file_runs_its_check(self):
        self.root = make_repo(self, entry("src", FAIL, paths=["src/**"]))
        git(self.root, "update-index", "--skip-worktree", "src/a.txt")
        write(self.root, "src/a.txt", "BROKEN")
        self.assertEqual(check.run_tier(self.root, "fast")["overall"], "fail")

    def test_removed_submodule_runs_its_check(self):
        self.root = make_repo(self, '[settings]\nbase_ref = "main"\n' + entry("lib", FAIL, paths=["lib/**"]))
        git(self.root, "submodule", "add", "-q", str(make_repo(self)), "lib")
        git(self.root, "commit", "-q", "-m", "submodule")
        git(self.root, "checkout", "-q", "-b", "work")
        git(self.root, "rm", "-q", "lib")
        self.assertEqual(check.run_tier(self.root, "fast")["overall"], "fail")

    def test_a_committed_change_stays_in_view_until_a_pass(self):
        gate = "import pathlib, sys; sys.exit(pathlib.Path('src/b').read_text() == 'BAD')"
        self.root = make_repo(self, '[settings]\nbase_ref = "main"\n' + entry("src", gate, paths=["src/b"]))
        first = git(self.root, "rev-parse", "HEAD")
        write(self.root, "src/b", "BAD")
        self.assertEqual(check.run_tier(self.root, "fast")["overall"], "fail")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "straight to main")
        for _ in range(2):
            record = check.run_tier(self.root, "fast")
            self.assertEqual((record["overall"], record["bases"][-1]), ("fail", first))
        write(self.root, "src/b", "good")
        git(self.root, "commit", "-q", "-am", "repair")
        record = check.run_tier(self.root, "fast")
        head = git(self.root, "rev-parse", "HEAD")
        self.assertEqual((record["overall"], record["bases"]), ("pass", [head, first]))
        self.assertEqual(fingerprint.comparison_bases(self.root, "main"), [head])
        self.assertEqual(evidence.freshness(self.root, record), "fresh")

    def test_a_fast_pass_leaves_full_tier_checks_in_view(self):
        self.root = make_repo(self, '[settings]\nbase_ref = "main"\n' + entry("quick")
                              + entry("slow", FAIL, tier="full", paths=["src/**"]))
        fingerprint.remember_base(self.root, "main")
        write(self.root, "src/b", "x")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "on main")
        for tier, expected in (("full", "fail"), ("fast", "pass"), ("full", "fail")):
            self.assertEqual(check.run_tier(self.root, tier)["overall"], expected)

    def test_a_full_pass_keeps_the_fast_record_fresh(self):
        self.root = make_repo(self, '[settings]\nbase_ref = "main"\n' + entry("quick") + entry("slow", tier="full"))
        fingerprint.remember_base(self.root, "main")
        write(self.root, "src/b", "x")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "on main")
        check.run_tier(self.root, "fast")
        check.run_tier(self.root, "full")
        for tier in ("fast", "full"):
            self.assertEqual(evidence.freshness(self.root, evidence.load_latest(self.root, tier)), "fresh")
        git(self.root, "commit", "-q", "--allow-empty", "-m", "next")
        write(self.root, "untracked")
        self.assertIn("files differ from it (untracked)", check.summary(check.run_tier(self.root, "fast")))

    def test_nothing_enabled_is_unverified(self):
        for checks in ((), (entry("off", enabled=False),)):
            record = self.run_checks(*checks)
            self.assertEqual((record["overall"], record["results"]), ("unverified", []))
            self.assertIn("No checks are enabled for the fast tier", check.summary(record))

    def test_base_ref_resolved(self):
        self.assertIs(self.run_checks(entry("a"))["base_ref_resolved"], False)
        self.assertIn("base_ref origin/main was not found", check.summary(self.record))
        self.assertEqual(self.record["bases"], [])
        record = self.run_checks(entry("a"), settings='[settings]\nbase_ref = "main"\n')
        self.assertIs(record["base_ref_resolved"], True)
        self.assertNotIn("not found", check.summary(record))
        git(self.root, "checkout", "-q", "--orphan", "other")  # nothing in common with main
        git(self.root, "commit", "-q", "-m", "other")
        self.assertIs(check.run_tier(self.root, "fast")["base_ref_resolved"], False)

    def test_full_runs_fast_first(self):
        self.run_checks(entry("later", tier="full"), entry("sooner"), tier="full")
        self.assertEqual(list(self.statuses()), ["sooner", "later"])
        self.assertIsNone(evidence.load_latest(self.root, "fast"))

    def test_deadline_already_over(self):
        record = self.run_checks(entry("a"), entry("b"), deadline_s=0)
        self.assertEqual(self.statuses(), {"a": "skip", "b": "skip"})
        self.assertEqual(record["results"][0]["output_tail"], "skipped: time budget exhausted")
        self.assertEqual(record["overall"], "unverified")

    def test_deadline_stops_the_running_check_and_skips_the_rest(self):
        begin = time.monotonic()
        record = self.run_checks(entry("slow", SLEEP), entry("b"), deadline_s=2)
        self.assertLess(time.monotonic() - begin, 30)
        self.assertEqual(self.statuses(), {"slow": "timeout", "b": "skip"})
        self.assertIn("budget", record["results"][0]["output_tail"])
        self.assertEqual(record["overall"], "fail")

    def test_deadline_after_non_blocking_check_is_unverified(self):
        record = self.run_checks(entry("slow", SLEEP, blocking=False), entry("b"), deadline_s=2)
        self.assertEqual(self.statuses(), {"slow": "timeout", "b": "skip"})
        self.assertEqual(record["overall"], "unverified")

    def test_generous_deadline(self):
        self.assertEqual(self.run_checks(entry("a"), deadline_s=100)["overall"], "pass")

    def test_interrupted_run_leaves_no_old_pass(self):
        self.run_checks(entry("a"))
        original, check.run_command = check.run_command, None  # calling None raises TypeError
        try:
            with self.assertRaises(TypeError):
                check.run_tier(self.root, "fast")
        finally:
            check.run_command = original
        self.assertIsNone(evidence.load_latest(self.root, "fast"))

    def test_unknown_tier(self):
        with self.assertRaises(HarnessError):
            self.run_checks(entry("a"), tier="medium")

    def test_works_without_git(self):
        root = make_repo(self, entry("a", paths=["src/**"]), init=False)
        record = check.run_tier(root, "fast")
        self.assertEqual((record["overall"], record["head"]), ("pass", None))
        self.assertIsNone(record["base_ref_resolved"])
        self.assertEqual(record["results"][0]["status"], "pass")

    def test_summary_is_short_and_actionable(self):
        self.run_checks(entry("bad", FAIL), entry("ok", "print('noise')"))
        text = check.summary(self.record)
        for part in ("FAIL", "went wrong", "fix: fix bad"):
            self.assertIn(part, text)
        self.assertNotIn("noise", text)
        self.assertNotIn("fix ok", text)


class UtilTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name).resolve()

    def test_output_is_interleaved_and_decoded(self):
        code = ("import sys; sys.stdout.buffer.write(b'a\\r\\n\\xff'); sys.stdout.flush(); "
                "sys.stderr.write('b')")
        result = run_command([sys.executable, "-c", code], self.dir, 30)
        self.assertEqual(result.output, "a\n\ufffdb")

    def test_no_standard_input(self):
        code = "import sys; print(repr(sys.stdin.read()))"
        self.assertEqual(run_command([sys.executable, "-c", code], self.dir, 30).output.strip(), "''")

    def test_timeout_stops_grandchildren(self):
        child = "import time; time.sleep(3); open('alive', 'w')"
        parent = f"import subprocess, sys; subprocess.run([sys.executable, '-c', {child!r}])"
        result = run_command([sys.executable, "-c", parent], self.dir, 1)
        self.assertTrue(result.timed_out)
        time.sleep(3.5)
        self.assertFalse((self.dir / "alive").exists())

    @unittest.skipIf(os.name == "nt", "Windows has no SIGTERM")
    def test_a_stopped_command_may_clean_up(self):
        (self.dir / "lock").touch()
        script = "trap 'echo cleaned; rm lock; exit 0' TERM; sleep 60 & wait"
        result = run_command(["sh", "-c", script], self.dir, 1)
        self.assertEqual((result.timed_out, result.output), (True, "cleaned\n"))
        self.assertFalse((self.dir / "lock").exists())

    @unittest.skipIf(os.name == "nt", "Windows has no SIGTERM")
    def test_children_that_ignore_the_request_are_killed(self):
        child = "trap '' TERM; sleep 4; touch alive"
        with mock.patch.object(util, "GRACE_SECONDS", 0.3):
            result = run_command(["sh", "-c", f"sh -c \"{child}\" & wait"], self.dir, 0.5)
        self.assertTrue(result.timed_out)
        time.sleep(4.5)
        self.assertFalse((self.dir / "alive").exists())

    def test_only_the_end_of_the_output_is_kept(self):
        code = "import sys; sys.stdout.write('\u20ac' * 200_000 + 'end')"
        output = run_command([sys.executable, "-X", "utf8", "-c", code], self.dir, 30).output
        self.assertLessEqual(len(output.encode()), util.KEPT_OUTPUT_BYTES + 10)
        self.assertTrue(output.endswith("\u20acend"))

    def test_git_variables_do_not_reach_the_command(self):
        code = "import os; print([k for k in os.environ if k.startswith('GIT_') and k != 'GIT_AUTHOR_NAME'])"
        given = {name: str(self.dir) for name in util._GIT_ENV}
        clean = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        with mock.patch.dict(os.environ, {**clean, **given, "GIT_AUTHOR_NAME": "me"}, clear=True):
            self.assertEqual(run_command([sys.executable, "-c", code], self.dir, 30).output.strip(), "[]")

    @unittest.skipIf(os.name == "nt", "Windows has no SIGCHLD")
    def test_exit_codes_with_sigchld_ignored(self):
        self.addCleanup(signal.signal, signal.SIGCHLD, signal.signal(signal.SIGCHLD, signal.SIG_IGN))
        fail = [sys.executable, "-c", "raise SystemExit(7)"]
        results = []
        thread = threading.Thread(target=lambda: results.append(run_command(fail, self.dir, 30)))
        thread.start()
        thread.join()
        self.assertFalse(results[0].started)  # cannot be put right there, so not a pass
        self.assertEqual(run_command(fail, self.dir, 30).exit_code, 7)

    def test_shell_command(self):
        plain = ("a && b", "a || b", "grep 'a|b' x", 'grep "a|b" x', r"grep a\|b x", "a >| b", "\n a\n",
                 'x "$HOME" "it\'s"')
        strict = ("a | b", "a|b", "a |& b", "a\nb", 'x "$(a | b)"', "x `a | b`", "a | b # don't",
                  '"don\'t $(a | b) isn\'t"', "a || b | c")
        with mock.patch.object(util, "_bash", lambda: "bash"):
            for script in plain:
                with self.subTest(script):
                    self.assertEqual(shell_command(script), script.strip())
            for script in strict:
                with self.subTest(script):
                    self.assertEqual(shell_command(script), ["bash", "-e", "-o", "pipefail", "-c", script])
        with mock.patch.object(util, "_bash", lambda: None):
            if os.name != "nt":
                self.assertEqual(shell_command("a\nb"), ["/bin/sh", "-e", "-c", "a\nb"])
            for script in ("a | b", "a\nb | c"):
                with self.subTest(script), self.assertRaisesRegex(HarnessError, "needs bash"):
                    shell_command(script)

    def test_one_line(self):
        self.assertEqual(one_line("a\n\u2028\x1b`\u00e9\u65e5 b"), "a\\x0a\\u2028\\x1b`\u00e9\u65e5 b")
        self.assertEqual(one_line("`", code=True), "\\x60")

    def test_background_process_does_not_hold_us_up(self):
        parent = ("import subprocess, sys; "
                  "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(8)'])")
        result = run_command([sys.executable, "-c", parent], self.dir, 60)
        self.assertFalse(result.timed_out)
        self.assertLess(result.duration_s, 6)

    def test_tail(self):
        self.assertEqual(tail("a\nb\nc\n\n", 2), "b\nc")
        self.assertEqual(tail("abcdef", max_chars=3), "def")
        self.assertEqual(tail("a\nb", 0), "")
        self.assertEqual(tail("\x1b[31mred\x1b[0m"), "red")
        self.assertEqual(tail(""), "")

    def test_repo_root(self):
        with self.assertRaises(HarnessError):
            repo_root(self.dir)
        write(self.dir, "agent/checks.toml")
        write(self.dir, "x/y/z")
        self.assertEqual(repo_root(self.dir / "x" / "y"), self.dir)

    def test_repo_root_does_not_leave_a_worktree(self):
        main = make_repo(self, entry("ok"))
        git(main, "checkout", "-q", "-b", "old")
        git(main, "rm", "-q", "-r", "agent")
        git(main, "commit", "-q", "-m", "before the harness")
        git(main, "checkout", "-q", "main")
        git(main, "worktree", "add", "-q", "ignored/w1", "old")
        git(main, "worktree", "add", "-q", "ignored/w2", "-b", "new")
        with self.assertRaisesRegex(HarnessError, "w1 is a worktree of a branch without agent/checks.toml"):
            repo_root(main / "ignored/w1/src")
        self.assertEqual(repo_root(main / "ignored/w2/src"), main / "ignored/w2")
        # Other repositories inside this one may use its harness.
        other = make_repo(self)
        git(main, "submodule", "add", "-q", str(other), "lib")
        shutil.rmtree(main / "lib/agent")
        self.assertEqual(repo_root(main / "lib"), main)
        git(other, "rm", "-q", "-r", "agent")
        git(other, "commit", "-q", "-m", "none")
        git(other, "worktree", "add", "-q", str(main / "ignored/w3"), "-b", "w3")
        self.assertEqual(repo_root(main / "ignored/w3"), main)


if __name__ == "__main__":
    unittest.main()
