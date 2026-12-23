import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))

import cli as cli_module
import doctor
import fingerprint
from test_check import FAIL, entry
from test_fingerprint import make_repo, write


def cli(cwd, *args, script=KIT / "cli.py", **env):
    return subprocess.run(
        [sys.executable, str(script), *args], cwd=cwd, env={**os.environ, **env},
        stdin=subprocess.DEVNULL, capture_output=True, encoding="utf-8",
    )


class CliTests(unittest.TestCase):
    def test_usage_errors_exit_3(self):
        root = make_repo(self, entry("ok"))
        for args in ([], ["nonsense"], ["check"], ["check", "--tier", "medium"], ["check", "--bad"],
                     ["evidence", "--format", "xml"], ["fingerprint", "extra"], ["doctor", "extra"]):
            with self.subTest(args):
                done = cli(root, *args)
                self.assertEqual(done.returncode, 3, done.stderr)
                self.assertIn("error", done.stderr)
                self.assertNotIn("Traceback", done.stderr)

    def test_help(self):
        root = make_repo(self)
        for args in (["--help"], ["check", "--help"]):
            done = cli(root, *args)
            self.assertEqual((done.returncode, "usage" in done.stdout), (0, True))

    def test_outside_a_harness_repository(self):
        with tempfile.TemporaryDirectory() as folder:
            for name in ("check --tier fast", "fingerprint", "evidence", "doctor", "init"):
                done = cli(folder, *name.split())
                self.assertEqual(done.returncode, 3)
                self.assertIn("agent/checks.toml", done.stderr)

    def test_module_missing_broken_or_crashing(self):
        root = make_repo(self)
        kit = root.parent / "kit"
        kit.mkdir()
        for name in ("cli.py", "util.py"):
            shutil.copy(KIT / name, kit)
        done = cli(root, "metrics", script=kit / "cli.py")
        self.assertEqual(done.returncode, 3)
        self.assertIn("command 'metrics' is not available", done.stderr)
        self.assertNotIn("Traceback", done.stderr)
        for text in ("def main(:\n", "import nothing_like_this\n", "x = 1\n"):
            write(kit, "metrics.py", text)
            done = cli(root, "metrics", script=kit / "cli.py")
            self.assertEqual((done.returncode, "not available" in done.stderr), (3, True))
        write(kit, "metrics.py", "def main(argv):\n    raise ValueError('boom')\n")
        done = cli(root, "metrics", script=kit / "cli.py")
        self.assertEqual(done.returncode, 3)
        self.assertIn("boom", done.stderr)
        write(kit, "metrics.py", "def main(argv):\n    print(argv)\n    return 1\n")
        done = cli(root, "metrics", "a", script=kit / "cli.py")
        self.assertEqual((done.returncode, done.stdout.strip()), (1, "['a']"))

    def test_fingerprint(self):
        root = make_repo(self)
        done = cli(root / "src", "fingerprint")
        self.assertEqual(done.stdout.strip(), fingerprint.tree_hash(root))

    def test_check_then_evidence(self):
        root = make_repo(self, entry("ok"))
        self.assertEqual(cli(root, "evidence").returncode, 1)
        done = cli(root, "check", "--tier", "fast")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("check fast: PASS", done.stdout)
        self.assertEqual(cli(root, "evidence").returncode, 0)
        data = json.loads(cli(root, "evidence", "--format", "json").stdout)
        self.assertEqual(data["fast"]["overall"], "pass")
        self.assertIsNone(data["full"])
        self.assertEqual(data["freshness"], {"fast": "fresh", "full": "missing"})
        write(root, "new.txt")
        done = cli(root, "evidence")
        self.assertEqual((done.returncode, "STALE" in done.stdout), (1, True))

    def test_failing_check(self):
        root = make_repo(self, entry("bad", FAIL))
        done = cli(root, "check", "--tier", "fast", "--json")
        self.assertEqual((done.returncode, json.loads(done.stdout)["overall"]), (1, "fail"))
        self.assertEqual(cli(root, "evidence").returncode, 1)

    @unittest.skipIf(os.name == "nt", "Windows ends a process without a signal")
    def test_a_signal_stops_the_running_check(self):
        child = "import time; time.sleep(2); open('ignored/late', 'w')"
        code = (f"import subprocess, sys; open('ignored/begun', 'w'); "
                f"subprocess.run([sys.executable, '-c', {child!r}])")
        for number in (signal.SIGTERM, signal.SIGHUP):
            with self.subTest(number):
                root = make_repo(self, entry("slow", code))
                (root / "ignored").mkdir()
                process = subprocess.Popen(
                    [sys.executable, str(KIT / "cli.py"), "check", "--tier", "fast"], cwd=root,
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                self.addCleanup(process.kill)
                deadline = time.monotonic() + 30
                while not (root / "ignored/begun").exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                process.send_signal(number)
                self.assertEqual(process.wait(timeout=30), 128 + number)
                time.sleep(2.5)
                self.assertFalse((root / "ignored/late").exists())

    @unittest.skipIf(os.name == "nt", "Windows has no SIGCHLD")
    def test_a_failure_counts_with_sigchld_ignored(self):
        root = make_repo(self, entry("bad", FAIL))
        code = ("import os, signal, sys; signal.signal(signal.SIGCHLD, signal.SIG_IGN); "
                "os.execv(sys.executable, [sys.executable, *sys.argv[1:]])")
        run = [sys.executable, "-c", code, str(KIT / "cli.py")]
        done = subprocess.run([*run, "check", "--tier", "fast"], cwd=root, capture_output=True, encoding="utf-8")
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        # git's exit codes were lost too, in commands that run no check.
        script = root / "ref.py"
        script.write_text(f"import sys; sys.path.insert(0, {str(KIT)!r})\n"
                          "import cli, fingerprint\nfrom pathlib import Path\n"
                          "fingerprint.main = lambda argv: print(fingerprint.ref_exists(Path.cwd(), 'nope')) or 0\n"
                          "cli.main(['fingerprint'])\n", encoding="utf-8")
        done = subprocess.run([*run[:-1], str(script)], cwd=root, capture_output=True, encoding="utf-8")
        self.assertEqual(done.stdout.strip(), "False", done.stderr)

    @unittest.skipIf(os.name == "nt" or getattr(os, "geteuid", int)() == 0, "needs folder permissions")
    def test_check_works_where_evidence_cannot_be_stored(self):
        for code, expected in (("pass", 0), (FAIL, 1)):
            root = make_repo(self, entry("one", code))
            (root / ".agent-state").mkdir()
            (root / ".agent-state").chmod(0o500)
            done = cli(root, "check", "--tier", "fast")
            (root / ".agent-state").chmod(0o700)
            self.assertEqual(done.returncode, expected, done.stderr)
            self.assertIn("NOT RECORDED", done.stdout)

    def test_signal_handlers_outside_the_main_thread(self):
        errors = []

        def run():
            try:
                cli_module._exit_on_signals()
            except BaseException as exc:
                errors.append(exc)

        thread = threading.Thread(target=run)
        thread.start()
        thread.join()
        self.assertEqual(errors, [])

    def test_no_enabled_checks_fails(self):
        done = cli(make_repo(self), "check", "--tier", "full")
        self.assertEqual(done.returncode, 1)
        self.assertIn("No checks are enabled", done.stdout)

    def test_output_survives_a_narrow_encoding(self):
        root = make_repo(self, entry("bad", "import sys; sys.stdout.buffer.write(b'\\xe6\\x97\\xa5'); sys.exit(1)"))
        done = cli(root, "check", "--tier", "fast", PYTHONIOENCODING="ascii")
        self.assertEqual(done.returncode, 1, done.stderr)
        self.assertIn("\u65e5", done.stdout)

    def test_running_the_kit_from_an_unignored_folder_keeps_the_tree_stable(self):
        root = make_repo(self, entry("import", "import sys; sys.path.insert(0, 'agent/kit'); import util"))
        kit = root / "agent" / "kit"
        kit.mkdir()
        for path in KIT.glob("*.py"):
            shutil.copy(path, kit)
        done = cli(root, "check", "--tier", "fast", script=kit / "cli.py")
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertFalse((kit / "__pycache__").exists())


class DoctorTests(unittest.TestCase):
    def test_healthy_with_warnings(self):
        root = make_repo(self, entry("ok", paths=["*.py"]) + entry("gone", run="no-such-program-xyz -v"))
        done = cli(root, "doctor")
        self.assertEqual(done.returncode, 0, done.stderr)
        for part in ("Python", "git: available", "2 checks", "no-such-program-xyz is not on PATH",
                     "run init", "is gitignored", "origin/main not found", "**/*.py"):
            self.assertIn(part, done.stdout)

    def test_hook_file_must_call_the_harness(self):
        root = make_repo(self, entry("ok"))
        write(root, ".claude/settings.json", '{"hooks": {}}')
        shipped = KIT.parent / "install" / "dot-codex" / "hooks.json"
        write(root, ".codex/hooks.json", shipped.read_text(encoding="utf-8"))
        out = cli(root, "doctor").stdout
        self.assertIn("warn  hooks: .claude/settings.json exists but does not call the harness; merge by hand", out)
        self.assertIn("agent/install/dot-claude/settings.json", out)
        self.assertIn("ok    hooks: .codex/hooks.json", out)

    def test_bad_registry(self):
        done = cli(make_repo(self, "nonsense = 1\n"), "doctor")
        self.assertEqual(done.returncode, 3)
        self.assertIn("nonsense", done.stdout)
        self.assertIn("hooks:", done.stdout)  # the remaining probes still run

    def test_without_git_repository(self):
        done = cli(make_repo(self, init=False), "doctor")
        self.assertEqual((done.returncode, done.stderr), (0, ""))

    def test_first_word(self):
        for run, expected in ((["a b", "c"], "a b"), ("cargo test", "cargo"), ("A=1 B=2 npx x", "npx"),
                              ("cd x && y", "cd"), ("echo 'open", None)):
            with self.subTest(run):
                self.assertEqual(doctor.first_word(run), expected)


if __name__ == "__main__":
    unittest.main()
