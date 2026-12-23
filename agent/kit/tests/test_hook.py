"""Hook tests. Unit tests replace check/evidence; Integration uses the real ones."""

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path, PurePosixPath, PureWindowsPath
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))

import adapters  # noqa: E402
import hook  # noqa: E402
import util  # noqa: E402

PROTECTED = ["agent/", ".claude/", "mise.toml"]


def result(name, status="fail", tail="", fix="Fix it.", blocking=True):
    return {"name": name, "tier": "fast", "status": status, "blocking": blocking,
            "exit_code": 1, "duration_s": 0.1, "output_tail": tail, "fix": fix}


def record(overall, *results, tree="t1", stable=True):
    return {"schema": 1, "tier": "fast", "tree": tree, "tree_stable": stable,
            "head": None, "overall": overall, "results": list(results)}


def run_main(argv, payload):
    """Run hook.main in this process. Returns (exit code, stdout, stderr)."""
    raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    out, err = io.StringIO(), io.StringIO()
    with mock.patch.object(sys, "stdin", mock.Mock(buffer=io.BytesIO(raw))), \
            contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = hook.main(argv)
    return code, out.getvalue(), err.getvalue()


class TempRepo(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "repo"
        (self.root / "agent").mkdir(parents=True)
        (self.root / "agent" / "checks.toml").write_text("version = 1\n", encoding="utf-8")
        # Always: otherwise the hook would work on the repository that holds this
        # test, and run these tests again without end.
        patcher = mock.patch.object(hook, "ROOT", self.root)
        patcher.start()
        self.addCleanup(patcher.stop)

    def state(self, name):
        return self.root / ".agent-state" / "hook" / name


class FakeModules(TempRepo):
    """Stands in for Builder A's modules, following the SPEC interfaces."""

    def setUp(self):
        super().setUp()

        class HarnessError(Exception):
            pass

        def state_dir(root):
            folder = root / ".agent-state"
            folder.mkdir(exist_ok=True)
            return folder

        self.settings = types.SimpleNamespace(
            max_hook_rounds=3, fast_timeout_seconds=120, protected_paths=PROTECTED,
            base_ref="main")
        self.util = types.SimpleNamespace(
            HarnessError=HarnessError, state_dir=state_dir)
        self.registry = types.SimpleNamespace(
            Settings=mock.Mock(return_value=self.settings),
            load=mock.Mock(return_value=types.SimpleNamespace(settings=self.settings)))
        self.check = types.SimpleNamespace(run_tier=mock.Mock(return_value=record("pass")))
        self.evidence = types.SimpleNamespace(
            load_latest=mock.Mock(return_value=None),
            freshness=mock.Mock(return_value="missing", side_effect=self.freshness))
        self.fingerprint = types.SimpleNamespace(
            tree_hash=mock.Mock(return_value="t1"), advance_base=mock.Mock(return_value=[]),
            worktrees=mock.Mock(return_value=[]))
        self.base = None
        patcher = mock.patch.dict(sys.modules, {
            "util": self.util, "registry": self.registry, "fingerprint": self.fingerprint,
            "check": self.check, "evidence": self.evidence})
        patcher.start()
        self.addCleanup(patcher.stop)

    def freshness(self, _root, item):
        if "message" not in item:
            return mock.DEFAULT  # a check record: each test sets the answer
        current = (self.fingerprint.tree_hash(), self.base)
        return "fresh" if (item["tree"], item.get("bases")) == current else "stale"

    def stop(self, active: bool | None = False, session="s1", agent="claude", **extra):
        payload = {"session_id": session, "cwd": str(self.root),
                   "hook_event_name": "Stop", "stop_hook_active": active, **extra}
        payload = {key: value for key, value in payload.items() if value is not None}
        code, out, err = run_main(["stop", "--agent", agent], payload)
        self.assertEqual(code, 0)
        return (json.loads(out) if out else {}), err

    def pretool(self, *paths, cwd=None, agent="claude"):
        if agent == "codex":
            text = "\n".join(["*** Begin Patch", *paths, "*** End Patch"])
            tool, tool_input = "apply_patch", {"command": text}
        else:
            tool, tool_input = "Edit", {"file_path": paths[0]}
        code, out, err = run_main(["pretool", "--agent", agent], {
            "session_id": "s1", "cwd": str(cwd or self.root),
            "tool_name": tool, "tool_input": tool_input})
        self.assertEqual(code, 0)
        return (json.loads(out) if out else {}), err

    def assertDenied(self, reply):
        self.assertEqual(reply[0]["hookSpecificOutput"]["permissionDecision"], "deny")

    def assertSilent(self, reply):
        self.assertEqual(reply, ({}, ""))


class Stop(FakeModules):
    def test_pass_is_silent(self):
        self.assertSilent(self.stop())
        self.check.run_tier.assert_called_once_with(self.root, "fast", deadline_s=mock.ANY)
        self.assertAlmostEqual(self.check.run_tier.call_args.kwargs["deadline_s"], 120, delta=5)

    def test_fresh_pass_skips_the_checks(self):
        self.evidence.load_latest.return_value = record("pass")
        self.evidence.freshness.return_value = "fresh"
        self.assertSilent(self.stop())
        self.check.run_tier.assert_not_called()

    def test_stale_or_failed_evidence_runs_the_checks(self):
        for overall, freshness in (("pass", "stale"), ("fail", "fresh"), ("unverified", "fresh")):
            with self.subTest(overall=overall, freshness=freshness):
                self.check.run_tier.reset_mock()
                self.evidence.load_latest.return_value = record(overall)
                self.evidence.freshness.return_value = freshness
                self.stop()
                self.check.run_tier.assert_called_once()

    def test_failure_blocks_with_fix_and_tail(self):
        for agent in adapters.AGENTS:
            with self.subTest(agent=agent):
                self.check.run_tier.return_value = record(
                    "fail", result("lint", tail="a.py:1 bad", fix="Run ruff."),
                    result("ok", status="pass"), result("soft", status="warn", blocking=False))
                reply, _ = self.stop(agent=agent)
                self.assertEqual(reply["decision"], "block")
                self.assertIn("round 1 of 3", reply["reason"])
                self.assertIn("- lint: Run ruff.\n  a.py:1 bad\n", reply["reason"])
                self.assertIn("check --tier fast", reply["reason"])
                self.assertNotIn("soft", reply["reason"])

    def test_three_blocks_then_unverified_allow_then_new_turn(self):
        self.check.run_tier.return_value = record("fail", result("lint"))
        for number, active in ((1, False), (2, True), (3, True)):
            reply, _ = self.stop(active)
            self.assertIn(f"round {number} of 3", reply["reason"])
        saved = json.loads(self.state("s1.json").read_text(encoding="utf-8"))
        self.assertEqual(saved, {"blocks": 3, "last_tree": "t1"})
        self.assertFalse(self.state("UNVERIFIED-s1.txt").exists())

        reply, err = self.stop(True)
        self.assertNotIn("decision", reply)
        self.assertIn("UNVERIFIED", reply["systemMessage"])
        self.assertIn("UNVERIFIED", err)
        self.assertIn("lint", self.state("UNVERIFIED-s1.txt").read_text(encoding="utf-8"))

        # A new turn on the same files: no new rounds, in this session or another.
        self.check.run_tier.reset_mock()
        for session in ("s1", "s2"):
            reply, _ = self.stop(False, session=session)
            self.assertNotIn("decision", reply)
            self.assertIn("UNVERIFIED", reply["systemMessage"])
            self.assertTrue(self.state(f"UNVERIFIED-{session}.txt").exists())
        self.check.run_tier.assert_not_called()

        self.fingerprint.tree_hash.return_value = "t2"  # a file changed
        reply, _ = self.stop(False)
        self.assertIn("round 1 of 3", reply["reason"])

    def test_released_tree_is_checked_again_when_the_base_moves(self):
        self.settings.max_hook_rounds = 0
        self.base = ["b1"]
        self.check.run_tier.return_value = {**record("fail", result("lint")), "bases": ["b1"]}
        self.stop()
        self.assertIn("Nothing has changed", self.stop()[0]["systemMessage"])
        self.base = ["b2"]
        self.assertNotIn("Nothing has changed", self.stop()[0]["systemMessage"])

    def test_release_preserves_a_date_limit_on_the_checks(self):
        self.settings.max_hook_rounds = 0
        self.check.run_tier.return_value = {**record("fail", result("docs")), "valid_through": "2026-01-02"}
        self.stop()
        released = hook._read_released(self.root)
        assert released is not None
        self.assertEqual(released["valid_through"], "2026-01-02")

    def test_fresh_pass_wins_over_a_released_tree(self):
        self.settings.max_hook_rounds = 0
        self.check.run_tier.return_value = record("fail", result("lint"))
        self.assertIn("UNVERIFIED", self.stop()[0]["systemMessage"])
        self.evidence.load_latest.return_value = record("pass")
        self.evidence.freshness.return_value = "fresh"
        self.assertSilent(self.stop())

    def test_damaged_released_record_is_ignored(self):
        self.check.run_tier.return_value = record("fail", result("lint"))
        folder = self.root / ".agent-state" / "hook"
        folder.mkdir(parents=True)
        for damage in ("", "[]", "{}", '{"tree": 1, "message": "x"}'):
            with self.subTest(damage=damage):
                self.state("released.tree.json").write_text(damage, encoding="utf-8")
                self.assertIn("round 1 of 3", self.stop()[0]["reason"])

    def test_nothing_enabled_allows_with_a_message(self):
        self.check.run_tier.return_value = record("unverified")
        for active in (False, True):
            reply, _ = self.stop(active)
            self.assertNotIn("decision", reply)
            self.assertIn("no checks are enabled", reply["systemMessage"])
        self.assertFalse(self.state("s1.json").exists())

    def test_pass_resets_the_counter(self):
        self.check.run_tier.return_value = record("fail", result("lint"))
        self.stop(False)
        self.check.run_tier.return_value = record("pass")
        self.stop(True)
        self.assertFalse(self.state("s1.json").exists())

    def test_sessions_are_counted_apart(self):
        self.check.run_tier.return_value = record("fail", result("lint"))
        self.stop(True, session="a")
        self.assertIn("round 1 of 3", self.stop(True, session="b")[0]["reason"])

    def test_missing_continuation_flag_still_ends(self):
        self.check.run_tier.return_value = record("fail", result("lint"))
        replies = [self.stop(None)[0] for _ in range(5)]
        self.assertEqual(["decision" in reply for reply in replies],
                         [True, True, True, False, False])

    def test_zero_rounds_never_blocks(self):
        self.settings.max_hook_rounds = 0
        self.check.run_tier.return_value = record("fail", result("lint"))
        self.assertNotIn("decision", self.stop()[0])

    def test_unverified_result_explains_itself(self):
        skipped = result("slow", status="skip", tail="skipped: time budget exhausted")
        self.check.run_tier.return_value = record("unverified", skipped, stable=False)
        reason = self.stop()[0]["reason"]
        self.assertIn("time budget exhausted: slow", reason)
        self.assertIn("files changed while the checks ran", reason)
        self.check.run_tier.return_value = record("unverified", result("ok", status="pass"))
        self.assertIn("'unverified'", self.stop()[0]["reason"])

    def test_cwd_does_not_choose_the_repository(self):
        self.check.run_tier.return_value = record("fail", result("lint"))
        decoy = self.root / "sub"
        (decoy / "agent").mkdir(parents=True)
        (decoy / "agent" / "checks.toml").write_text("version = 1\n", encoding="utf-8")
        with tempfile.TemporaryDirectory() as other:
            for cwd in (other, str(decoy), "/no/such/folder", None):
                with self.subTest(cwd=cwd):
                    self.assertEqual(self.stop(cwd=cwd)[0]["decision"], "block")
                    self.assertEqual(self.check.run_tier.call_args.args[0], self.root)

    def test_hostile_session_id_stays_in_the_hook_folder(self):
        self.check.run_tier.return_value = record("fail", result("lint"))
        self.stop(session="../../evil:\\x")
        files = [p.relative_to(self.root).as_posix() for p in self.root.rglob("*evil*")]
        self.assertEqual(len(files), 1)
        self.assertRegex(files[0], r"^\.agent-state/hook/[\w-]+\.json$")

    def test_output_printed_by_a_check_does_not_reach_stdout(self):
        def noisy(*args, **kwargs):
            print("noise")
            return record("pass")
        self.check.run_tier.side_effect = noisy
        reply, err = self.stop()
        self.assertEqual(reply, {})
        self.assertIn("noise", err)


class StopFailsOnce(FakeModules):
    """A broken harness sends the agent back once in a turn, not for ever."""

    def assertSentBackOnce(self, text):
        reply, _ = self.stop(False)
        self.assertEqual(reply["decision"], "block")
        self.assertIn(text, reply["reason"])
        for active in (True, True, None):  # None: this agent does not say
            body, err = self.stop(active)
            self.assertNotIn("decision", body)
            self.assertIn("UNVERIFIED", body["systemMessage"])

    def test_exception_in_each_step(self):
        for target, name in ((self.check, "run_tier"), (self.evidence, "load_latest"), (self.registry, "load")):
            for error in (RuntimeError("boom"), SystemExit(2), self.util.HarnessError("bad")):
                with self.subTest(name=name, error=type(error).__name__), \
                        mock.patch.object(target, name, side_effect=error):
                    self.assertSentBackOnce(type(error).__name__)
                    self.assertTrue(self.state("UNVERIFIED-s1.txt").exists())

    def test_state_folder_cannot_be_made(self):
        (self.root / ".agent-state").write_text("a file", encoding="utf-8")
        self.assertSentBackOnce("FileExistsError")

    def test_counter_that_cannot_be_stored(self):
        self.check.run_tier.return_value = record("fail", result("lint"))
        with mock.patch.object(Path, "write_text", side_effect=PermissionError("ro")):
            self.assertSentBackOnce("PermissionError")


class StopFailsOpen(FakeModules):
    """With hook_failure = "allow"."""

    def setUp(self):
        super().setUp()
        (self.root / "agent/checks.toml").write_text(
            'version = 1\n[settings]\nhook_failure = "allow"\n', encoding="utf-8")

    def assertFailedOpen(self, reply, text, marker=True):
        body, err = reply
        self.assertNotIn("decision", body)
        self.assertIn(text, err)
        self.assertEqual(err.count("\n"), 1)
        self.assertEqual(self.state("UNVERIFIED-s1.txt").exists(), marker)

    def test_exception_in_each_step(self):
        for target, name in ((self.check, "run_tier"), (self.evidence, "load_latest"),
                             (self.registry, "load")):
            for error in (RuntimeError("bo\nom"), SystemExit(2), self.util.HarnessError("bad")):
                with self.subTest(name=name, error=type(error).__name__):
                    self.state("UNVERIFIED-s1.txt").unlink(missing_ok=True)
                    with mock.patch.object(target, name, side_effect=error):
                        self.assertFailedOpen(self.stop(), type(error).__name__)

    def test_exceptions_never_loop(self):
        self.check.run_tier.side_effect = RuntimeError("boom")
        for active in (False, True, True, True, True):
            self.assertNotIn("decision", self.stop(active)[0])

    def test_malformed_record(self):
        for bad in (None, {}, {"overall": "fail", "results": [{"status": "fail"}]}):
            with self.subTest(record=bad):
                self.check.run_tier.return_value = bad
                self.assertFailedOpen(self.stop(), "Error")

    def test_kit_module_that_does_not_import(self):
        with mock.patch.dict(sys.modules, {"check": None}):
            self.assertFailedOpen(self.stop(), "ModuleNotFoundError")

    def test_counter_that_cannot_be_stored_allows(self):
        # Blocking without a stored count would have no limit.
        self.check.run_tier.return_value = record("fail", result("lint"))
        with mock.patch.object(Path, "write_text", side_effect=PermissionError("ro")):
            self.assertFailedOpen(self.stop(), "PermissionError", marker=False)

    def test_state_folder_cannot_be_made(self):
        (self.root / ".agent-state").write_text("a file", encoding="utf-8")
        body, err = self.stop()
        self.assertNotIn("decision", body)
        self.assertIn("allowed", err)

    def test_damaged_counter_restarts_and_still_ends(self):
        self.check.run_tier.return_value = record("fail", result("lint"))
        for damage in ("", "{", "[]", '{"blocks": "x"}', '{"blocks": -9}', '{"blocks": true}'):
            with self.subTest(damage=damage):
                self.fingerprint.tree_hash.return_value = f"files {damage}"  # not released yet
                self.stop(False)
                self.state("s1.json").write_text(damage, encoding="utf-8")
                got = ["decision" in self.stop(True)[0] for _ in range(4)]
                self.assertEqual(got, [True, True, True, False])

    def test_stdout_failure_returns_zero(self):
        self.check.run_tier.return_value = record("fail", result("lint"))
        with mock.patch.object(adapters, "_print_json", side_effect=BrokenPipeError):
            code, out, _ = run_main(["stop", "--agent", "claude"], {"cwd": str(self.root)})
        self.assertEqual((code, out), (0, ""))

    def test_bad_arguments_allow(self):
        for argv in ([], ["stop"], ["stop", "--agent", "other"], ["nope", "--agent", "claude"]):
            with self.subTest(argv=argv):
                code, out, err = run_main(argv, b"")
                self.assertEqual((code, out), (0, ""))
                self.assertIn("usage", err)

    def test_empty_and_invalid_stdin(self):
        with tempfile.TemporaryDirectory() as other, contextlib.chdir(other):
            for event in hook.EVENTS:
                for raw in (b"", b"{nope", b"\xff\xfe", b"[]"):
                    with self.subTest(event=event, raw=raw):
                        code, out, err = run_main([event, "--agent", "codex"], raw)
                        self.assertEqual((code, err), (0, ""))
                        self.assertEqual(bool(out), event == "session-start")


class BlockReason(unittest.TestCase):
    def test_stays_within_the_limit(self):
        for count in (1, 2, 5, 12, 60):
            for tail in ("", "\n".join(f"line {i} " + "x" * 300 for i in range(40))):
                with self.subTest(count=count, tail=bool(tail)):
                    failures = [result(f"check-{i}", tail=tail, fix="f" * 400)
                                for i in range(count)]
                    reason = hook._block_reason(record("fail", *failures), 2, 3)
                    self.assertLessEqual(len(reason), hook.MAX_REASON_CHARS)
                    self.assertIn("- check-0: fff", reason)
                    self.assertTrue(reason.endswith("delete tests or checks."))
                    shown = reason.count("- check-")
                    if shown < count:
                        self.assertIn(f"- and {count - shown} more failing", reason)

    def test_tail_keeps_the_last_twelve_lines(self):
        tail = "\n".join(f"line{i:02}" for i in range(30))
        reason = hook._block_reason(record("fail", result("a", tail=tail)), 1, 3)
        self.assertEqual(reason.count("  line"), 12)
        self.assertIn("line29", reason)
        self.assertNotIn("line17", reason)

    def test_timeout_is_labelled(self):
        reason = hook._block_reason(record("fail", result("a", status="timeout")), 1, 3)
        self.assertIn("- a (timeout): Fix it.", reason)


class RelativePosix(unittest.TestCase):
    def test_windows_rules(self):
        root = PureWindowsPath("C:\\work\\repo")
        for raw, expected in (
            ("C:\\work\\repo\\agent\\kit\\hook.py", "agent/kit/hook.py"),
            ("c:\\WORK\\repo\\agent\\x", "agent/x"),
            ("C:/work/repo/src/a.py", "src/a.py"),
            ("\\\\?\\C:\\work\\repo\\agent\\x", "agent/x"),
            ("C:\\work\\repo\\src\\..\\agent\\x", "agent/x"),
            ("agent\\x", "agent/x"),
            ("C:\\work\\repo-two\\agent\\x", None),
            ("D:\\work\\repo\\agent\\x", None),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(hook.relative_posix(raw, root, root), expected)

    def test_posix_rules(self):
        root = PurePosixPath("/w/repo")
        for raw, base, expected in (
            ("/w/repo/agent/x", root, "agent/x"),
            ("agent\\x", root, "agent/x"),
            ("../agent/x", root / "src", "agent/x"),
            ("../x", root, None),
            ("/w/repo/../other/x", root, None),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(hook.relative_posix(raw, root, base), expected)

    def test_case_above_the_repository_on_a_mac(self):
        root = PurePosixPath("/Users/me/Repo")
        for raw in ("/Users/me/repo/agent/x", "/users/ME/Repo/agent/x", "../repo/agent/x"):
            self.assertEqual(hook.relative_posix(raw, root, root, ignore_case=True), "agent/x")
            self.assertIsNone(hook.relative_posix(raw, root, root, ignore_case=False))
        self.assertIsNone(hook.relative_posix("/Users/me/repo2/agent/x", root, root, ignore_case=True))
        one, other = PurePosixPath("/r/caf\u00e9"), "/r/cafe\u0301/agent/x"  # é in two spellings
        self.assertEqual(hook.relative_posix(other, one, one, ignore_case=True), "agent/x")
        with mock.patch.object(hook, "IGNORE_CASE", True):
            self.assertEqual(hook._worktree_of(Path("/NO/such/repo/x"), [Path("/no/such/Repo")]), Path("/no/such/Repo"))
        with mock.patch.object(hook, "IGNORE_CASE", False):
            self.assertIsNone(hook._worktree_of(Path("/NO/such/repo/x"), [Path("/no/such/Repo")]))

    def test_prefix_is_a_whole_component(self):
        for path, expected in (("agent/x", True), ("agent", True), ("agent-notes/x", False),
                               ("src/agent/x", False), ("mise.toml", True),
                               ("mise.toml.bak", False), ("Agent/x", False)):
            with self.subTest(path=path):
                self.assertEqual(hook.is_protected(path, PROTECTED, ignore_case=False), expected)
        self.assertTrue(hook.is_protected("Agent/x", PROTECTED, ignore_case=True))
        self.assertFalse(hook.is_protected("src/x", ["", "./"]))
        self.assertTrue(hook.is_protected("agent/x", ["./agent\\"]))
        for link in (".cargo", "crates/a/.cargo", "crates/a/.cargo/config.toml"):
            self.assertTrue(hook.is_protected(link, ["**/.cargo/"]), link)
        self.assertTrue(hook.is_protected("a/b.lock", ["**/*.lock"]))
        self.assertFalse(hook.is_protected("a/b.py", ["**/*.lock"]))


class Pretool(FakeModules):
    def test_protected_edit_is_denied(self):
        reply = self.pretool(str(self.root / "agent" / "checks.toml"))
        self.assertDenied(reply)
        self.assertIn("agent/checks.toml", reply[0]["hookSpecificOutput"]["permissionDecisionReason"])

    def test_other_edits_are_silent(self):
        for path in ("src/a.py", "agent-notes/x"):
            self.assertSilent(self.pretool(str(self.root / path)))

    def test_outside_the_repo_is_silent(self):
        self.assertSilent(self.pretool(str(self.root.parent / "agent" / "x")))

    def test_cwd_outside_the_repo_does_not_hide_a_protected_path(self):
        target = str(self.root / "agent" / "checks.toml")
        for cwd in (self.root.parent, "/no/such/folder"):
            self.assertDenied(self.pretool(target, cwd=cwd))

    def test_evidence_and_hook_state_are_always_protected(self):
        for name in ("evidence/latest-fast.json", "hook/released.tree.json"):
            self.assertDenied(self.pretool(str(self.root / ".agent-state" / name)))
        self.assertSilent(self.pretool(str(self.root / ".agent-state" / "tasks" / "plan.md")))

    def test_claude_worktree_is_judged_by_its_own_layout(self):
        tree = self.root / ".claude" / "worktrees" / "w1"
        self.assertSilent(self.pretool(str(tree / "src" / "a.py")))
        self.assertDenied(self.pretool(str(tree / "agent" / "checks.toml")))
        self.assertDenied(self.pretool(str(self.root / ".claude" / "settings.json")))

    def test_codex_patch_with_one_protected_file(self):
        self.assertDenied(self.pretool(
            "*** Update File: src/a.py", "@@", "-x", "+y",
            "*** Update File: agent/checks.toml", "@@", "-x", "+y", agent="codex"))

    def test_codex_patch_without_protected_files(self):
        self.assertSilent(self.pretool("*** Add File: src/a.py", "+x", agent="codex"))

    def test_relative_path_starts_at_cwd(self):
        (self.root / "src").mkdir()
        self.assertDenied(self.pretool("*** Delete File: ../agent/x",
                                       cwd=self.root / "src", agent="codex"))
        self.assertSilent(self.pretool("*** Add File: agent/x", "+x",
                                       cwd=self.root / "src", agent="codex"))

    def test_link_into_a_protected_folder(self):
        try:
            (self.root / "link").symlink_to(self.root / "agent", target_is_directory=True)
        except OSError as exc:  # native Windows without the privilege
            print(f"symlink case not exercised: {exc}", file=sys.stderr)
            return
        self.assertDenied(self.pretool(str(self.root / "link" / "x")))

    def test_internal_error_refuses_the_edit(self):
        self.registry.load.side_effect = RuntimeError("boom")
        reply = self.pretool(str(self.root / "src" / "x"))
        self.assertDenied(reply)
        self.assertIn("RuntimeError: boom", reply[0]["hookSpecificOutput"]["permissionDecisionReason"])

    def test_internal_error_allows_with_a_warning_if_chosen(self):
        (self.root / "agent/checks.toml").write_text("[settings]\nhook_failure = 'allow'\n", encoding="utf-8")
        self.registry.load.side_effect = RuntimeError("boom")
        body, err = self.pretool(str(self.root / "agent" / "x"))
        self.assertNotIn("hookSpecificOutput", body)
        self.assertIn("RuntimeError", err)

    def test_broken_registry_keeps_the_guard(self):
        self.registry.load.side_effect = self.util.HarnessError("unknown key: bad")
        self.assertDenied(self.pretool(str(self.root / ".agent-state/evidence/latest-fast.json")))
        reply = self.pretool(str(self.root / "agent" / "checks.toml"))
        self.assertDenied(reply)
        self.assertIn("unknown key", reply[0]["hookSpecificOutput"]["permissionDecisionReason"])
        body, _ = self.pretool(str(self.root / "src" / "a.py"))
        self.assertNotIn("hookSpecificOutput", body)
        self.assertIn("unknown key", body["systemMessage"])

    def test_built_in_paths_do_not_need_the_registry(self):
        self.registry.load.side_effect = RuntimeError("boom")
        self.assertDenied(self.pretool(str(self.root / ".agent-state/hook/s1.json")))

    def test_unusable_path_allows(self):
        self.assertSilent(self.pretool("bad\0path"))


class Worktrees(TempRepo):
    """The hook files stay in the folder where the session began."""

    def setUp(self):
        super().setUp()
        (self.root / "agent/checks.toml").write_text(
            'version = 1\n[settings]\nbase_ref = "main"\nmax_hook_rounds = 2\n[[check]]\nname = "no-bad"\ntier = "fast"\n'
            f'run = [{json.dumps(sys.executable)}, "-c", "import os, sys; sys.exit(os.path.exists(\'bad\'))"]\n',
            encoding="utf-8")
        (self.root / ".gitignore").write_text(".agent-state/\n.claude/worktrees/\n", encoding="utf-8")
        self.inner, self.sibling = self.root / ".claude/worktrees/a", self.root.parent / "b"
        for args in (["init", "-q", "-b", "main"], ["add", "-A"],
                     ["-c", "user.name=t", "-c", "user.email=t@x.invalid", "commit", "-qm", "c"],
                     ["worktree", "add", "-q", "-b", "a", str(self.inner)],
                     ["worktree", "add", "-q", "-b", "b", str(self.sibling)]):
            subprocess.run(["git", *args], cwd=self.root, check=True, env=util.git_env())

    def edit(self, path, cwd=None, **extra):
        return run_main(["pretool", "--agent", "claude"], {
            "session_id": "s", "cwd": str(cwd or self.root), "tool_name": "Write",
            "tool_input": {"file_path": str(path)}, **extra})[1]

    def stop(self, cwd=None, active=False):
        out = run_main(["stop", "--agent", "claude"],
                       {"session_id": "s", "cwd": str(cwd or self.root), "stop_hook_active": active})[1]
        return json.loads(out) if out else {}

    def test_checks_where_the_agent_is(self):
        for tree in (self.inner, self.sibling):
            with self.subTest(tree.name):
                (tree / "bad").touch()
                (tree / "src").mkdir()
                reason = self.stop(tree / "src")["reason"]
                self.assertIn(f"In the worktree {tree}:", reason)
                self.assertIn("Run there: ", reason)
                self.assertEqual(self.stop(self.root), {})
                (tree / "bad").unlink()
                self.assertEqual(self.stop(tree), {})

    def test_the_main_folder_is_named_to_an_agent_elsewhere(self):
        self.edit(self.root / "bad")
        (self.root / "bad").touch()
        self.assertNotIn(str(self.root), self.stop(self.root)["reason"])
        reason = self.stop(self.inner)["reason"]
        self.assertIn(f"In the folder where this session started {self.root}:", reason)
        self.assertIn("Run there: ", reason)
        self.stop(self.inner, active=True)
        self.assertIn(str(self.root), self.stop(self.inner, active=True)["systemMessage"])

    def test_edits_side_by_side_are_all_noted(self):
        # Without a lock or a file for each, one of the two would now and then be lost.
        read = hook._read_workplaces
        for tree in (self.inner, self.sibling):
            with mock.patch.object(hook, "_read_workplaces", side_effect=lambda session: []):  # both read first
                self.edit(tree / "x")
        self.assertEqual(sorted(read("s")), sorted([str(self.inner), str(self.sibling)]))

    def test_checks_that_had_no_time_run_at_the_next_stop(self):
        text = (self.root / "agent/checks.toml").read_text(encoding="utf-8")
        slow = text.replace("max_hook_rounds = 2", "max_hook_rounds = 1\nfast_timeout_seconds = 1").replace(
            "import os, sys;", "import os, sys, time; time.sleep(os.path.exists('slow') * 9);")
        (self.root / "agent/checks.toml").write_text(slow, encoding="utf-8")
        for tree in (self.root, self.sibling):
            self.edit(tree / "slow")
        (self.root / "slow").touch()
        self.assertIn("round 1 of 1", self.stop()["reason"])
        message = self.stop(active=True)["systemMessage"]
        self.assertIn("used up the time", message)
        self.assertIn("still not passing", message)  # that is about the main folder
        (self.root / "slow").unlink()
        self.assertEqual(self.stop(), {})

    def test_checks_that_had_all_the_time_stay_released(self):
        text = (self.root / "agent/checks.toml").read_text(encoding="utf-8")
        (self.root / "agent/checks.toml").write_text(text.replace("max_hook_rounds = 2", "max_hook_rounds = 0"), encoding="utf-8")
        skipped = {**record("unverified", result("slow", status="skip", tail="skipped: time budget exhausted")), "bases": None}
        import check
        with mock.patch.object(check, "run_tier", return_value=skipped):
            self.stop()
        self.assertTrue(self.state("released.tree.json").exists())

    def test_checks_where_the_agent_edited(self):
        for tree in (self.root, self.sibling, self.inner):
            with self.subTest(tree.name):
                elsewhere = self.inner if tree != self.inner else self.root
                self.assertEqual(self.edit(tree / "bad"), "")
                (tree / "bad").touch()
                self.assertEqual(self.stop(elsewhere)["decision"], "block")
                self.assertEqual(self.stop(elsewhere, active=True)["decision"], "block")
                self.assertIn("UNVERIFIED", self.stop(elsewhere, active=True)["systemMessage"])
                (tree / "bad").unlink()
                self.assertEqual(self.stop(elsewhere), {})
                (tree / "bad").touch()  # by someone else, after it passed
                self.assertEqual(self.stop(elsewhere), {})
                (tree / "bad").unlink()

    def test_a_subagents_worktree_is_left_to_its_parent(self):
        own = self.root / ".claude/worktrees/agent-1"
        subprocess.run(["git", "worktree", "add", "-q", "-b", "c", str(own)], cwd=self.root, check=True, env=util.git_env())
        self.edit(own / "bad", agent_id="x")
        (own / "bad").touch()
        self.assertEqual(self.stop(), {})
        self.edit(self.inner / "bad", agent_id="x")  # in the worktree of its parent
        (self.inner / "bad").touch()
        self.assertEqual(self.stop()["decision"], "block")
        (self.inner / "bad").unlink()
        self.edit(self.root / "bad", agent_id="x")
        (self.root / "bad").touch()
        self.assertEqual(self.stop(self.sibling)["decision"], "block")

    def test_a_removed_worktree_is_forgotten(self):
        self.edit(self.sibling / "bad")
        subprocess.run(["git", "worktree", "remove", "--force", str(self.sibling)], cwd=self.root, check=True)
        self.assertIn("was moved or removed", self.stop()["systemMessage"])  # once
        self.assertEqual(self.stop(), {})

    def test_a_deleted_worktree_is_named_once(self):
        self.edit(self.sibling / "bad")
        shutil.rmtree(self.sibling)  # git still lists it
        self.assertIn("was moved or removed", self.stop()["systemMessage"])
        self.assertEqual(self.stop(), {})

    def test_warning_about_a_moved_worktree_is_not_lost(self):
        self.edit(self.sibling / "bad")
        (self.root / "bad").touch()
        subprocess.run(["git", "worktree", "move", str(self.sibling), str(self.root.parent / "c")], cwd=self.root, check=True)
        run_main(["session-start", "--agent", "claude"], {"session_id": "s", "cwd": str(self.root)})
        self.assertEqual(self.stop()["decision"], "block")
        (self.root / "bad").unlink()
        self.assertIn("was moved or removed", self.stop(active=True)["systemMessage"])

    @unittest.skipIf(os.name == "nt" or os.geteuid() == 0, "needs a folder we may not write to")
    def test_state_that_cannot_be_written_does_not_hide_the_others(self):
        for tree in (self.inner, self.sibling):
            self.edit(tree / "bad")
            (tree / "bad").touch()
        shutil.rmtree(self.inner / ".agent-state", ignore_errors=True)
        (self.inner / ".agent-state").mkdir()
        (self.inner / ".agent-state").chmod(0o555)
        self.addCleanup((self.inner / ".agent-state").chmod, 0o755)
        self.assertIn(str(self.sibling), self.stop()["reason"])

    def test_rounds_are_for_all_worktrees_together(self):
        for tree in (self.root, self.inner, self.sibling):
            self.edit(tree / "bad")
            (tree / "bad").touch()
        for active in (False, True):
            reason = self.stop(active=active)["reason"]
            self.assertIn(f"Also not passing in {self.inner}: no-bad", reason)
            self.assertIn(f"Also not passing in {self.sibling}: no-bad", reason)
        self.assertEqual(self.stop(active=True)["systemMessage"].count("UNVERIFIED"), 3)
        for tree in (self.root, self.inner, self.sibling):
            self.assertTrue((tree / ".agent-state/hook/UNVERIFIED-s.txt").exists())
        # In the next turn, new work gets its rounds again, also after another one blocked first.
        (self.root / "new").touch()
        (self.sibling / "new").touch()
        self.assertIn("round 1 of 2", self.stop()["reason"])
        (self.root / "bad").unlink()
        self.assertIn("round 2 of 2", self.stop(active=True)["reason"])

    def test_one_worktree_that_cannot_be_judged_does_not_hide_the_others(self):
        for tree in (self.inner, self.sibling):
            self.edit(tree / "x")
        (self.inner / "agent/checks.toml").write_text("nonsense = 1\n", encoding="utf-8")
        (self.sibling / "bad").touch()
        self.assertIn(str(self.sibling), self.stop()["reason"])
        (self.sibling / "bad").unlink()
        self.assertIn("nonsense", self.stop()["systemMessage"])

    def test_worktree_without_the_harness_is_named(self):
        for args in (["rm", "-rq", "agent"], ["-c", "user.name=t", "-c", "user.email=t@x.invalid", "commit", "-qm", "x"]):
            subprocess.run(["git", *args], cwd=self.sibling, check=True, env=util.git_env())
        self.assertIn("has no agent/ folder", self.stop(self.sibling)["systemMessage"])
        (self.root / "bad").touch()  # unfinished work of someone else
        self.edit(self.sibling / "x", cwd=self.sibling)
        self.assertNotIn("decision", self.stop(self.sibling))
        self.assertIn(str(self.sibling), self.state("UNVERIFIED-s.txt").read_text(encoding="utf-8"))
        note = json.loads(run_main(["session-start", "--agent", "claude"],
                                   {"session_id": "s", "cwd": str(self.sibling)})[1])
        self.assertIn("Before finishing", note["hookSpecificOutput"]["additionalContext"])
        self.edit(self.root / "y")  # now this folder is the agent's too
        reason = self.stop(self.sibling)["reason"]
        self.assertIn(str(self.root), reason)
        self.assertIn("has no agent/ folder", reason)

    def test_a_deleted_subfolder_is_not_a_deleted_worktree(self):
        # The harness can be in a folder of the repository; other branches may lack it.
        for root in (self.root, self.sibling):
            (root / "part").mkdir()
        shutil.copytree(self.root / "agent", self.root / "part/agent")
        with mock.patch.object(hook, "ROOT", self.root / "part"):
            self.edit(self.sibling / "part/x")
            (self.sibling / "part").rmdir()
            self.assertIn("has no agent/ folder", self.stop(self.root / "part")["systemMessage"])

    def test_git_folder_elsewhere(self):
        root = self.root.parent / "sep"
        shutil.copytree(self.root / "agent", root / "agent")
        for args in (["init", "-q", "-b", "main", "--separate-git-dir", str(self.root.parent / "sep.git")], ["add", "-A"],
                     ["-c", "user.name=t", "-c", "user.email=t@x.invalid", "commit", "-qm", "c"],
                     ["worktree", "add", "-q", str(self.root.parent / "sep2")]):
            subprocess.run(["git", *args], cwd=root, check=True, env=util.git_env())
        with mock.patch.object(hook, "ROOT", root):
            self.edit(root / "bad")
            (root / "bad").touch()
            self.assertEqual(self.stop(self.root.parent / "sep2")["decision"], "block")

    def test_protected_files_in_every_worktree(self):
        for tree in (self.root, self.inner, self.sibling):
            for name in ("agent/checks.toml", ".agent-state/evidence/x", "src/../agent/x"):
                with self.subTest(tree=tree.name, name=name):
                    self.assertIn("deny", self.edit(tree / name))
                    self.assertIn("deny", self.edit(name, cwd=tree))
            self.assertEqual(self.edit(tree / "src/x"), "")
        self.assertEqual(self.edit(self.root.parent / "elsewhere/agent/x"), "")

    def test_edit_combines_starting_and_destination_rules_only_for_that_tree(self):
        (self.sibling / "agent/checks.toml").write_text(
            '[settings]\nprotected_paths = ["review/"]\nacceptance_paths = ["tests/acceptance/**"]\n',
            encoding="utf-8")
        for path in ("agent/rule", "review/new", "tests/acceptance/test_login.py"):
            self.assertIn("deny", self.edit(self.sibling / path))
            self.assertIn("deny", self.edit(path, cwd=self.sibling))
        self.assertEqual(self.edit("review/new"), "")
        self.assertEqual(self.edit(self.inner / "tests/acceptance/test_login.py"), "")

    def test_a_worktree_without_the_harness_keeps_only_the_starting_rules(self):
        (self.root / "agent/checks.toml").write_text('[settings]\nprotected_paths = ["agent/"]\n', encoding="utf-8")
        shutil.rmtree(self.sibling / "agent")
        for name in ("src/x", "mise.toml"):
            self.assertEqual(self.edit(self.sibling / name), "")
        self.assertIn("deny", self.edit(self.sibling / "agent/x"))


class PretoolRemembersTheBase(TempRepo):
    def edit(self):
        return run_main(["pretool", "--agent", "claude"],
                        {"session_id": "s", "tool_name": "Edit", "tool_input": {"file_path": "src/a"}})

    def test_before_the_first_check(self):
        import fingerprint

        (self.root / "agent/checks.toml").write_text('version = 1\n[settings]\nbase_ref = "main"\n', encoding="utf-8")
        self.assertEqual(self.edit(), (0, "", ""))  # no repository: nothing to note, nothing in the way
        for args in (["init", "-q", "-b", "main"], ["add", "-A"],
                     ["-c", "user.name=t", "-c", "user.email=t@x.invalid", "commit", "-qm", "c"]):
            subprocess.run(["git", *args], cwd=self.root, check=True, env=util.git_env())
        self.assertEqual(self.edit(), (0, "", ""))
        self.assertTrue((self.root / fingerprint.BASE_FILE).is_file())
        self.assertTrue(hook.is_protected(fingerprint.BASE_FILE, hook.BUILT_IN_PROTECTED))


class SessionStart(FakeModules):
    def context(self):
        code, out, err = run_main(["session-start", "--agent", "claude"],
                                  {"cwd": str(self.root), "source": "compact"})
        self.assertEqual((code, err), (0, ""))
        return json.loads(out)["hookSpecificOutput"]["additionalContext"]

    def test_note(self):
        note = self.context()
        self.assertIn("check --tier fast", note)
        self.assertIn("Do not weaken", note)
        self.assertNotIn("task file", note)

    def test_newest_task_and_length(self):
        tasks = self.root / ".agent-state" / "tasks"
        tasks.mkdir(parents=True)
        for age, name in ((100, "z-old.md"), (0, "a-new.md")):
            (tasks / name).write_text("x", encoding="utf-8")
            when = 1_700_000_000 - age
            os.utime(tasks / name, (when, when))
        self.assertIn(".agent-state/tasks/a-new.md", self.context())
        long = tasks / ("n" * 240)
        long.write_text("x", encoding="utf-8")
        self.assertLessEqual(len(self.context()), hook.MAX_CONTEXT_CHARS)


class Integration(TempRepo):
    """The real modules, run as an agent runs them: a process per hook call."""

    CHECKS = """version = 1
[settings]
max_hook_rounds = 3
[[check]]
name = "marker"
tier = "fast"
run = ["{python}", "check_marker.py"]
fix = "Create ok.txt."
"""
    # Counts its runs in the parent folder, outside the hashed tree.
    SCRIPT = """import pathlib, sys
with open("../runs.log", "a") as log:
    log.write("x")
if not pathlib.Path("ok.txt").exists():
    print("ok.txt is missing")
    sys.exit(1)
"""

    def setUp(self):
        super().setUp()
        python = Path(sys.executable).as_posix()
        self.write("agent/checks.toml", self.CHECKS.format(python=python))
        shutil.copytree(KIT, self.root / "agent" / "kit",
                        ignore=shutil.ignore_patterns("tests", "__pycache__"))
        self.write("check_marker.py", self.SCRIPT)
        self.write(".gitignore", ".agent-state/\n")
        for args in (["init", "-q"], ["add", "-A"],
                     ["-c", "user.name=t", "-c", "user.email=t@example.invalid",
                      "commit", "-qm", "start"]):
            subprocess.run(["git", *args], cwd=self.root, check=True, env=self.env())

    @staticmethod
    def env():
        return {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}

    def write(self, name, text):
        (self.root / name).write_text(text, encoding="utf-8")

    def runs(self):
        log = self.root.parent / "runs.log"
        return len(log.read_text(encoding="utf-8")) if log.exists() else 0

    def hook(self, event="stop", agent="claude", active=False, **extra):
        payload = {"session_id": "real", "cwd": str(self.root),
                   "stop_hook_active": active, **extra}
        done = subprocess.run(
            [sys.executable, str(self.root / "agent/kit/cli.py"), "hook", event, "--agent", agent],
            input=json.dumps(payload), capture_output=True, encoding="utf-8",
            cwd=self.root.parent, env=self.env(), timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        return (json.loads(done.stdout) if done.stdout else {}), done.stderr

    def test_passing_tier_allows_and_fresh_evidence_is_reused(self):
        self.write("ok.txt", "")
        self.assertEqual(self.hook(), ({}, ""))
        self.assertEqual(self.runs(), 1)
        self.assertEqual(self.hook(), ({}, ""))
        self.assertEqual(self.runs(), 1)
        self.write("new.txt", "changes the tree")
        self.assertEqual(self.hook(), ({}, ""))
        self.assertEqual(self.runs(), 2)

    def test_block_limit_marker_and_reset(self):
        for number, active in ((1, False), (2, True), (3, True)):
            reply, _ = self.hook(active=active, agent="codex")
            self.assertEqual(reply["decision"], "block")
            self.assertIn(f"round {number} of 3", reply["reason"])
            self.assertIn("- marker: Create ok.txt.\n  ok.txt is missing", reply["reason"])
        reply, err = self.hook(active=True, agent="codex")
        self.assertNotIn("decision", reply)
        self.assertIn("UNVERIFIED", err)
        self.assertIn("marker", self.state("UNVERIFIED-real.txt").read_text(encoding="utf-8"))
        runs = self.runs()
        reply, _ = self.hook(active=False)
        self.assertIn("Nothing has changed", reply["systemMessage"])
        self.assertEqual(self.runs(), runs)
        self.write("new.txt", "changes the tree")
        self.assertIn("round 1 of 3", self.hook(active=False)[0]["reason"])

    def test_cwd_elsewhere_or_in_a_decoy_still_blocks(self):
        (self.root / "sub" / "agent").mkdir(parents=True)
        self.write("sub/agent/checks.toml", "version = 1\n")
        for cwd in (str(self.root.parent), str(self.root / "sub")):
            with self.subTest(cwd=cwd):
                self.assertEqual(self.hook(cwd=cwd)[0]["decision"], "block")
                reply = self.hook("pretool", cwd=cwd, tool_name="Edit",
                                  tool_input={"file_path": str(self.root / "agent/checks.toml")})[0]
                self.assertIn("hookSpecificOutput", reply)

    def test_no_enabled_checks_allows_with_a_message(self):
        self.write("agent/checks.toml", "version = 1\n")
        reply, _ = self.hook()
        self.assertNotIn("decision", reply)
        self.assertIn("no checks are enabled", reply["systemMessage"])

    def test_broken_registry_sends_back_once(self):
        self.write("agent/checks.toml", "version = [")
        self.assertIn("not valid TOML", self.hook()[0]["reason"])
        reply, err = self.hook(active=True)
        self.assertNotIn("decision", reply)
        self.assertIn("internal error", err)
        self.assertTrue(self.state("UNVERIFIED-real.txt").exists())

    def test_an_answer_comes_before_the_agent_gives_up(self):
        self.write("check_marker.py", "import os, time\nopen('../pid', 'w').write(str(os.getpid()))\ntime.sleep(60)\n")
        (self.root / ".claude").mkdir()
        self.write(".claude/settings.json", json.dumps({"hooks": {"Stop": [{"hooks": [
            {"type": "command", "command": 'x "agent/kit/cli.py" hook stop --agent claude', "timeout": 5}]}]}}))
        begin = time.monotonic()
        reply, _ = self.hook()
        self.assertLess(time.monotonic() - begin, 12)
        self.assertEqual(reply["decision"], "block")
        self.assertIn("took too long", reply["reason"])
        pid = int((self.root.parent / "pid").read_text())
        if os.name != "nt":
            with self.assertRaises(ProcessLookupError):  # nothing is left running
                os.kill(pid, 0)
        reply, _ = self.hook(active=True)
        self.assertNotIn("decision", reply)
        self.assertIn("UNVERIFIED", reply["systemMessage"])

    def test_the_time_limit_follows_the_hook_file(self):
        with mock.patch.object(hook, "ROOT", self.root):
            self.assertEqual(hook._time_limit("claude", "stop"), 290)
            self.assertEqual(hook._time_limit("codex", "pretool"), 24)
            (self.root / ".codex").mkdir()
            for text, expected in (("[]", 290), ("nonsense", 290), ('{"hooks": {"Stop": [{"hooks": [{"command": '
                                   '"agent/kit/cli.py hook stop --agent codex", "timeout": 900}]}]}}', 890)):
                self.write(".codex/hooks.json", text)
                self.assertEqual(hook._time_limit("codex", "stop"), expected)

    def test_pretool_uses_the_default_protected_paths(self):
        def edit(name):
            return self.hook("pretool", tool_name="Write",
                             tool_input={"file_path": str(self.root / name)})[0]
        self.assertIn("hookSpecificOutput", edit("agent/kit/new.py"))
        self.assertEqual(edit("agent-notes/new.py"), {})


if __name__ == "__main__":
    unittest.main()
