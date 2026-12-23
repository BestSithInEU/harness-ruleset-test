"""Adapter tests against payloads built from the field lists in RESEARCH.md."""

import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))

import adapters  # noqa: E402
import hook  # noqa: E402

CLAUDE_STOP = {
    "session_id": "6f1c2d3e-0000-4000-8000-000000000001",
    "transcript_path": "/home/dev/.claude/projects/x/t.jsonl",
    "cwd": "/home/dev/repo", "permission_mode": "default",
    "hook_event_name": "Stop", "stop_hook_active": True,
    "last_assistant_message": "Done.", "background_tasks": [], "session_crons": [],
}
CODEX_STOP = {
    "session_id": "019b-codex", "turn_id": "turn-1", "transcript_path": None,
    "cwd": "/home/dev/repo", "hook_event_name": "Stop", "model": "gpt",
    "permission_mode": "default", "stop_hook_active": False,
    "last_assistant_message": None,
}


def pretool(tool_name, tool_input, **extra):
    return json.dumps({
        "session_id": "s1", "cwd": "/home/dev/repo", "hook_event_name": "PreToolUse",
        "tool_name": tool_name, "tool_input": tool_input, "tool_use_id": "t1", **extra})


class ParseInput(unittest.TestCase):
    def test_claude_stop(self):
        got = adapters.parse_input("claude", json.dumps(CLAUDE_STOP))
        self.assertEqual(got.session_id, CLAUDE_STOP["session_id"])
        self.assertEqual(got.cwd, "/home/dev/repo")
        self.assertTrue(got.continuation)
        self.assertTrue(got.continuation_known)
        self.assertIsNone(got.tool_name)
        self.assertEqual(got.file_paths, [])

    def test_codex_stop(self):
        got = adapters.parse_input("codex", json.dumps(CODEX_STOP))
        self.assertEqual(got.session_id, "019b-codex")
        self.assertFalse(got.continuation)
        self.assertTrue(got.continuation_known)

    def test_bad_input_gives_defaults(self):
        for agent in adapters.AGENTS:
            for raw in ("", "   ", "{not json", "null", "[1, 2]", '"text"', "7", "[" * 100000):
                with self.subTest(agent=agent, raw=raw[:20]):
                    self.assertEqual(adapters.parse_input(agent, raw), adapters.HookInput())

    def test_wrong_field_types_are_ignored(self):
        raw = json.dumps({"session_id": 5, "cwd": ["x"], "stop_hook_active": "yes",
                          "tool_name": {}, "tool_input": "text"})
        self.assertEqual(adapters.parse_input("claude", raw), adapters.HookInput())

    def test_missing_continuation_flag_is_marked_unknown(self):
        got = adapters.parse_input("codex", '{"session_id": "s"}')
        self.assertFalse(got.continuation)
        self.assertFalse(got.continuation_known)

    def test_edit_and_write_paths(self):
        for tool in ("Edit", "Write"):
            got = adapters.parse_input("claude", pretool(tool, {"file_path": "/r/a.py"}))
            self.assertEqual((got.tool_name, got.file_paths), (tool, ["/r/a.py"]))

    def test_notebook_path(self):
        got = adapters.parse_input("claude", pretool("NotebookEdit", {"notebook_path": "/r/n.ipynb"}))
        self.assertEqual(got.file_paths, ["/r/n.ipynb"])

    def test_windows_path_is_kept_verbatim(self):
        path = "C:\\work\\repo\\agent\\kit\\hook.py"
        got = adapters.parse_input("claude", pretool("Edit", {"file_path": path}))
        self.assertEqual(got.file_paths, [path])

    def test_codex_patch(self):
        patch = "*** Begin Patch\n*** Update File: src/a.py\n@@\n-x\n+y\n*** End Patch\n"
        for command in (patch, ["apply_patch", patch]):
            got = adapters.parse_input("codex", pretool("apply_patch", {"command": command}))
            self.assertEqual(got.file_paths, ["src/a.py"])

    def test_command_of_another_tool_is_not_a_patch(self):
        got = adapters.parse_input("codex", pretool("Bash", {"command": "*** Add File: agent/x"}))
        self.assertEqual(got.file_paths, [])


class McpPaths(unittest.TestCase):
    def test_tools_that_write(self):
        for tool, given, expected in (
            ("mcp__filesystem__write_file", {"path": "agent/x", "content": "path"}, ["agent/x"]),
            ("mcp__filesystem__edit_file", {"path": "a", "edits": [{"oldText": "b", "newText": "c"}]}, ["a"]),
            ("mcp__filesystem__move_file", {"source": "a", "destination": "b"}, ["a", "b"]),
            ("mcp__fs__copy_file", {"source": "a", "destination": "b"}, ["b"]),
            ("mcp__x__replaceContent", {"relative_path": "a"}, ["a"]),
            ("mcp__x__createFile", {"filePath": "a", "text": "x"}, ["a"]),
            ("mcp__x__delete", {"uri": "file:///r/a%20b"}, ["/r/a b"]),
            ("mcp__x__save", {"uri": "file:///C:/r/a"}, ["C:/r/a"]),
            ("mcp__x__update_files", {"files": [{"path": "a"}, {"path": "b"}]}, ["a", "b"]),
            ("mcp__x__batch__apply_patch", {"paths": ["a", "b"], "args": {"target_file": "c"}}, ["a", "b", "c"]),
            ("mcp__x__write", {"file_path": 5, "path": "", "file": "two\nlines"}, []),
        ):
            with self.subTest(tool):
                self.assertEqual(adapters.parse_input("claude", pretool(tool, given)).file_paths, expected)

    def test_tools_that_do_not_write_here(self):
        for tool, given in (("mcp__filesystem__read_file", {"path": "agent/x"}), ("mcp__x__search", {"path": "agent"}),
                            ("mcp__editor__list_files", {"path": "agent"}), ("mcp__x__get_updates", {"since": "x"}),
                            ("mcp__github__create_or_update_file", {"owner": "o", "repo": "r", "path": "agent/x"}),
                            ("mcp__notes__create", {"title": "agent/x"}), ("mcp__web__save", {"uri": "https://x.invalid/a"})):
            with self.subTest(tool):
                self.assertEqual(adapters.parse_input("codex", pretool(tool, given)).file_paths, [])


class ShellInput(unittest.TestCase):
    def test_command_of_a_shell_tool(self):
        got = adapters.parse_input("claude", pretool("Bash", {"command": "ls", "run_in_background": True}))
        self.assertEqual((got.command, got.background, got.call_id), ("ls", True, "t1"))
        got = adapters.parse_input("codex", pretool("Bash", {"command": "ls"}))
        self.assertEqual((got.command, got.background), ("ls", False))
        self.assertTrue(adapters.parse_input("claude", pretool("Monitor", {"command": "ls"})).background)

    def test_no_command(self):
        for tool, given in (("Write", {"command": "ls"}), ("Bash", {"command": ["ls"]}), ("Bash", None), ("Bash", {})):
            self.assertIsNone(adapters.parse_input("claude", pretool(tool, given)).command)


class CodexPatchPaths(unittest.TestCase):
    def test_all_headers_and_crlf(self):
        patch = "\r\n".join([
            "*** Begin Patch", "*** Add File: new file.py", "+a",
            "*** Delete File: old.py", "*** Update File: from.py",
            "*** Move to: agent/to.py", "@@", "-x", "+y", "*** End Patch"])
        self.assertEqual(adapters.codex_patch_paths(patch),
                         ["new file.py", "old.py", "from.py", "agent/to.py"])

    def test_header_text_inside_file_content_is_not_a_path(self):
        patch = "\n".join([
            "*** Begin Patch", "*** Add File: doc.md", "+*** Add File: agent/a",
            "*** Update File: b.md", "@@", " *** Update File: agent/b",
            "-*** Delete File: agent/c", "*** End Patch"])
        self.assertEqual(adapters.codex_patch_paths(patch), ["doc.md", "b.md"])

    def test_indented_header_outside_an_update_hunk_counts(self):
        # Codex trims these lines, so ignoring them would be a way round the guard.
        patch = "*** Begin Patch\n  *** Delete File: agent/checks.toml\n*** End Patch"
        self.assertEqual(adapters.codex_patch_paths(patch), ["agent/checks.toml"])


class Emit(unittest.TestCase):
    def call(self, function, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = function(*args)
        self.assertEqual(code, 0)
        return out.getvalue(), err.getvalue()

    def test_shapes_for_both_agents(self):
        for agent in adapters.AGENTS:
            with self.subTest(agent=agent):
                self.assertEqual(self.call(adapters.emit_allow, agent), ("", ""))

                out, err = self.call(adapters.emit_allow, agent, "careful\nnow")
                self.assertEqual(json.loads(out), {"systemMessage": "careful\nnow"})
                self.assertEqual(err, "agent-harness: careful now\n")

                out, _ = self.call(adapters.emit_block, agent, "stop", "why \u00e9")
                self.assertTrue(out.isascii())
                self.assertEqual(json.loads(out), {"decision": "block", "reason": "why \u00e9"})

                out, _ = self.call(adapters.emit_block, agent, "pretool", "no")
                self.assertEqual(json.loads(out), {"hookSpecificOutput": {
                    "hookEventName": "PreToolUse", "permissionDecision": "deny",
                    "permissionDecisionReason": "no"}})

                out, _ = self.call(adapters.emit_context, agent, "note")
                self.assertEqual(json.loads(out), {"hookSpecificOutput": {
                    "hookEventName": "SessionStart", "additionalContext": "note"}})

    def test_warn_survives_a_missing_stderr(self):
        out = io.StringIO()
        with mock.patch.object(sys, "stderr", None), contextlib.redirect_stdout(out):
            adapters.warn("x")
        self.assertEqual(out.getvalue(), "")

    def test_stdin_is_decoded_as_utf8(self):
        fake = mock.Mock(buffer=io.BytesIO(b"\xef\xbb\xbf{\"cwd\": \"/r/\xc3\xa9\"} \xff"))
        with mock.patch.object(sys, "stdin", fake):
            self.assertEqual(adapters.read_stdin(), '{"cwd": "/r/\u00e9"} \ufffd')


class InstalledFiles(unittest.TestCase):
    INSTALL = KIT.parent / "install"

    EVENTS = {
        "dot-claude/settings.json": {
            ("Stop", None, "stop"), ("PreToolUse", "Edit|Write|NotebookEdit", "pretool"),
            ("PreToolUse", "mcp__.*", "pretool"), ("PreToolUse", "Bash|PowerShell|Monitor", "shell-before"),
            ("PostToolUse", "Bash|PowerShell|Monitor", "shell-after"),
            ("PostToolUseFailure", "Bash|PowerShell|Monitor", "shell-after"),
            ("SessionStart", "compact", "session-start")},
        "dot-codex/hooks.json": {
            ("Stop", None, "stop"), ("PreToolUse", "apply_patch|Edit|Write", "pretool"),
            ("PreToolUse", "^mcp__", "pretool"), ("PreToolUse", "^Bash$", "shell-before"),
            ("PostToolUse", "^Bash$", "shell-after")},
    }

    def handlers(self, name):
        """(event of the agent, matcher, our event, handler)"""
        def hook_event(command):
            match = re.search(r"cli\.py\W+hook (\S+)", command)
            if not match:
                self.fail(f"No hook event in {command!r}")
            return match[1]

        config = json.loads((self.INSTALL / name).read_text(encoding="utf-8"))
        return [(event, group.get("matcher"), hook_event(handler["command"]), handler)
                for event, groups in config["hooks"].items() for group in groups for handler in group["hooks"]]

    def test_events_and_commands(self):
        for name, agent in (("dot-claude/settings.json", "claude"), ("dot-codex/hooks.json", "codex")):
            handlers = self.handlers(name)
            self.assertEqual({handler[:3] for handler in handlers}, self.EVENTS[name])
            self.assertEqual(len(handlers), len(self.EVENTS[name]))
            for _, _, event, handler in handlers:
                with self.subTest(name=name, event=event):
                    # Shell form: with `args` there is no shell to run the `||` part.
                    self.assertNotIn("args", handler)
                    self.assertRegex(handler["command"], rf'^sh "\S.*/agent/kit/hook\.sh" {event} {agent} \|\| uv run ')
                    self.assertTrue(handler["command"].endswith(f"hook {event} --agent {agent} || exit 1"))
                    if agent == "codex":
                        self.assertTrue(handler["commandWindows"].endswith(f"hook {event} --agent codex || exit 1)"))

    def test_only_edits_need_the_hook(self):
        """A shell without a hook may be what the agent needs to repair it."""
        for name in self.EVENTS:
            for event, matcher, _, handler in self.handlers(name):
                edits = event == "PreToolUse" and "Write" in matcher
                self.assertEqual(handler.get("onFailure") == "block", edits, (name, event, matcher))

    def test_every_command_is_the_standard_one(self):
        for name in self.EVENTS:
            for *_, handler in self.handlers(name):
                for key in handler.keys() & {"command", "commandWindows"}:
                    self.assertIn(hook.CLI.removesuffix("agent/kit/cli.py"), handler[key])
        self.assertIn(f'run = "{hook.CLI} check --tier fast"',
                      (self.INSTALL / "mise.toml").read_text(encoding="utf-8"))

    def test_claude_deny_rules_leave_worktrees_open(self):
        settings = json.loads((self.INSTALL / "dot-claude/settings.json").read_text(encoding="utf-8"))
        rules = [re.fullmatch(r"Edit\(/(.*)\)", rule) for rule in settings["permissions"]["deny"]]
        patterns = [rule[1] for rule in rules if rule]

        def denied(path):
            import util
            # As in .gitignore: a pattern that covers a parent folder covers the file.
            parts = path.split("/")
            forms = ["/".join(parts[:n + 1]) for n in range(len(parts))]
            return any(util.glob_match(form, pattern) for form in forms for pattern in patterns)

        for path in ("src/a.py", "notes.md", "settings.json"):
            self.assertFalse(denied(f".claude/worktrees/w1/{path}"), path)
        for path in (".claude/settings.json", ".claude/settings.local.json", ".claude/CLAUDE.md",
                     ".claude/hooks/x.sh", ".claude/skills/a/SKILL.md", ".claude/agents/a.md",
                     "agent/checks.toml", ".codex/hooks.json"):
            self.assertTrue(denied(path), path)


@unittest.skipIf(os.name == "nt", "the commands are for a POSIX shell")
class Launcher(unittest.TestCase):
    """The installed commands, on machines where parts of what they need are missing."""

    # All that hook.sh and git may use, so that no real uv or Python is found.
    TOOLS = ("sh", "cat", "grep", "dirname", "git", "uname")

    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="with space ")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "repo"
        shutil.copytree(KIT, self.root / "agent/kit", ignore=shutil.ignore_patterns("tests", "__pycache__"))
        self.registry('version = 1\n[[check]]\nname = "no"\ntier = "fast"\nrun = ["false"]\n')
        self.bin = self.root.parent / "bin"
        self.bin.mkdir()
        for tool in self.TOOLS:
            found = shutil.which(tool)
            if found is None:
                self.fail(f"Required tool {tool} is missing")
            (self.bin / tool).symlink_to(found)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env |= {"PATH": str(self.bin), "CLAUDE_PROJECT_DIR": str(self.root)}
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True, env=self.env)

    def registry(self, text):
        (self.root / "agent/checks.toml").write_text(text, encoding="utf-8")

    def tool(self, name, script):
        path = self.bin / name
        path.write_text(f"#!/bin/sh\n{script}\n", encoding="utf-8")
        path.chmod(0o755)

    def python(self, name):
        self.tool(name, f'exec "{sys.executable}" "$@"')

    def run_hook(self, agent, event, shell="sh", /, **payload):
        name = {"claude": "dot-claude/settings.json", "codex": "dot-codex/hooks.json"}[agent]
        config = json.loads((KIT.parent / "install" / name).read_text(encoding="utf-8"))
        command = next(handler["command"] for groups in config["hooks"].values() for group in groups
                       for handler in group["hooks"] if f"hook {event} " in handler["command"])
        payload = {"session_id": "s", "cwd": str(self.root), "stop_hook_active": False, **payload}
        done = subprocess.run([shell, "-c", command], cwd=self.root, env=self.env, input=json.dumps(payload),
                              capture_output=True, encoding="utf-8", timeout=60)
        self.assertNotEqual(done.returncode, 2, done.stderr)  # both agents read it as "block"
        return done.returncode, json.loads(done.stdout) if done.stdout.strip() else {}, done.stderr

    EDIT = {"tool_name": "Write", "tool_input": {"file_path": "agent/checks.toml", "content": "x\\n\"stop_hook_active\": 1"}}

    def assertWorks(self, agent, shell="sh"):
        code, reply, _ = self.run_hook(agent, "pretool", shell, **self.EDIT)
        self.assertEqual(code, 0)
        self.assertIn("protected harness file", reply["hookSpecificOutput"]["permissionDecisionReason"])
        self.assertIn("Checks failed", self.run_hook(agent, "stop", shell)[1]["reason"])

    def test_any_python_will_do(self):
        for name, others in (("python3", {"uv": "echo broken uv.toml >&2; exit 2"}), ("python3", {}),
                             ("python", {"python3": "echo too old; exit 3", "uv": "exit 127"})):
            with self.subTest(name=name, others=others):
                for other, script in others.items():
                    self.tool(other, script)
                self.python(name)
                for agent in adapters.AGENTS:
                    self.assertWorks(agent)
                for tool in (name, *others):
                    (self.bin / tool).unlink()

    def test_uv_alone_will_do(self):
        # First without a download, as that may take longer than the agent waits.
        self.tool("uv", '''echo "$*" >> "$CLAUDE_PROJECT_DIR/../uv.log"
[ "$2" != --no-python-downloads ] || exit 2
while [ "${1##*cli.py}" = "$1" ]; do shift; done
exec "''' + sys.executable + '" "$@"')
        self.assertWorks("claude")
        self.assertIn("--no-python-downloads", (self.root.parent / "uv.log").read_text().splitlines()[0])

    def test_other_shells(self):
        # Codex starts hooks with the shell of the user.
        self.python("python3")
        for shell in ("bash", "zsh", "fish"):
            if found := shutil.which(shell):
                with self.subTest(shell):
                    self.assertWorks("codex", found)

    def test_nothing_starts(self):
        for tools in ({}, {"uv": "exit 2", "python3": "exit 1", "python": "exit 127"}):
            for name, script in tools.items():
                self.tool(name, script)
            for agent in adapters.AGENTS:
                with self.subTest(agent=agent, tools=tools):
                    code, reply, _ = self.run_hook(agent, "pretool", **self.EDIT)
                    self.assertEqual((code, reply["hookSpecificOutput"]["permissionDecision"]), (0, "deny"))
                    code, reply, _ = self.run_hook(agent, "stop")
                    self.assertEqual((code, reply["decision"]), (0, "block"))
                    for more in ({"stop_hook_active": True}, {"stop_hook_active": None},
                                 {"stop_hook_active": True, "last_assistant_message": '"stop_hook_active": false'}):
                        code, reply, _ = self.run_hook(agent, "stop", **more)
                        self.assertEqual((code, list(reply)), (0, ["systemMessage"]))
                        self.assertIn("UNVERIFIED", reply["systemMessage"])
                    for event in ("shell-before", "shell-after"):
                        code, reply, _ = self.run_hook(agent, event, tool_name="Bash", tool_input={"command": "ls"})
                        self.assertEqual((code, list(reply)), (0, ["systemMessage"]))

    def test_nothing_starts_and_mcp_tools(self):
        for tool, refused in (("mcp__fs__read_file", False), ("mcp__fs__write_file", True), ("mcp__x__searchDocs", False),
                              ("mcp__x__replaceText", True), ("mcp__editor__get", False)):
            reply = self.run_hook("claude", "pretool", tool_name=tool, tool_input={"path": "x"})[1]
            self.assertEqual("hookSpecificOutput" in reply, refused, tool)

    def test_nothing_starts_and_failures_are_allowed(self):
        self.registry("version = 1\n[settings]\n  hook_failure = 'allow'  # for now\n")
        for event, payload in (("pretool", self.EDIT), ("stop", {})):
            code, reply, _ = self.run_hook("claude", event, **payload)
            self.assertEqual((code, list(reply)), (0, ["systemMessage"]))

    def test_without_the_script(self):
        (self.root / "agent/kit/hook.sh").unlink()
        self.assertEqual(self.run_hook("claude", "stop")[0], 1)
        self.tool("uv", "echo no python >&2; exit 2")
        for agent in adapters.AGENTS:
            code, _, err = self.run_hook(agent, "stop")
            self.assertEqual(code, 1)
            self.assertIn("no python", err)  # people can see why
        self.tool("uv", 'while [ "${1##*cli.py}" = "$1" ]; do shift; done\nexec "' + sys.executable + '" "$@"')
        for agent in adapters.AGENTS:
            self.assertWorks(agent)


if __name__ == "__main__":
    unittest.main()
