import base64
import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path, PurePosixPath
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))

import doctor
import initcmd
from test_check import entry
from test_fingerprint import git, make_repo, write

INSTALLED = [".claude/settings.json", ".github/workflows/ci.yml", "AGENTS.md", "docs/.keep/a.txt"]
SHIPPED = KIT.parent / "install"


def shipped(name):
    return (SHIPPED / name).read_text(encoding="utf-8")


def snapshot(root):
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in root.rglob("*") if p.is_file() and ".git" not in p.relative_to(root).parts
    }


class InitTests(unittest.TestCase):
    def setUp(self):
        self.root = make_repo(self, "# default\n")
        for name in ("dot-claude/settings.json", "dot-github/workflows/ci.yml", "AGENTS.md",
                     "docs/dot-keep/a.txt", "mise.toml"):
            write(self.root, f"agent/install/{name}", f"shipped {name}")
        write(self.root, "agent/install/__pycache__/x.pyc")
        write(self.root, "agent/presets/rust.toml", entry("rust"))
        write(self.root, "agent/presets/python.toml", entry("python"))
        write(self.root, "agent/presets/broken.toml", "nonsense = 1\n")
        self.addCleanup(setattr, initcmd, "SHIPPED_DEFAULT_SHA256", initcmd.SHIPPED_DEFAULT_SHA256)
        initcmd.SHIPPED_DEFAULT_SHA256 = initcmd.content_hash(self.root / "agent/checks.toml")

    def init(self, *args):
        out, err = io.StringIO(), io.StringIO()
        before = os.getcwd()
        os.chdir(self.root)
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = initcmd.main(list(args))
        finally:
            os.chdir(before)
        self.out, self.err = out.getvalue(), err.getvalue()
        return code

    def read(self, name):
        return (self.root / name).read_bytes().decode()

    def test_mapping(self):
        for source, target in (("dot-a/b", ".a/b"), ("a/dot-b/dot-c", "a/.b/.c"), ("a-dot-b", "a-dot-b"),
                               ("dot-", "dot-"), ("dotfile", "dotfile")):
            self.assertEqual(initcmd.target_path(PurePosixPath(source)), PurePosixPath(target))

    def test_fresh_install(self):
        self.assertEqual(self.init(), 0)
        for name in INSTALLED:
            self.assertTrue((self.root / name).is_file(), name)
            self.assertIn(f"created: {name}", self.out)
        self.assertFalse((self.root / "__pycache__").exists())
        self.assertFalse((self.root / "dot-claude").exists())
        self.assertFalse((self.root / "mise.toml").exists())
        self.assertNotIn("mise", self.out)
        self.assertEqual(self.read(".gitattributes"), "* text=auto eol=lf\n")
        self.assertEqual(self.read("agent/checks.toml"), "# default\n")
        self.assertIn("Next steps", self.out)

    def test_never_overwrites_without_force(self):
        write(self.root, "AGENTS.md", "mine")
        write(self.root, ".gitattributes", "mine")
        self.assertEqual(self.init(), 0)
        self.assertEqual((self.read("AGENTS.md"), self.read(".gitattributes")), ("mine", "mine"))
        self.assertIn("skipped (exists): AGENTS.md", self.out)

    def test_skipped_hook_file_that_lacks_the_harness(self):
        write(self.root, ".claude/settings.json", "{}")
        for args in (["--dry-run"], []):
            self.assertEqual(self.init(*args), 0)
            self.assertIn("NOT ACTIVE: .claude/settings.json", self.out)
            self.assertIn("agent/install/dot-claude/settings.json", self.out)
        write(self.root, ".claude/settings.json",
              '{"permissions": {"allow": ["Bash(python agent/kit/cli.py check:*)"]}}')
        self.init()
        self.assertIn("NOT ACTIVE: .claude/settings.json", self.out)
        write(self.root, ".claude/settings.json", shipped("dot-claude/settings.json"))
        self.init()
        self.assertNotIn("NOT ACTIVE: .claude/settings.json", self.out)

    def test_mise_only_on_request(self):
        self.assertEqual(self.init("--with-mise"), 0)
        self.assertEqual(self.read("mise.toml"), "shipped mise.toml")
        self.assertIn("mise trust", self.out)

    def test_skipped_workflow_and_instructions_are_reported(self):
        write(self.root, ".github/workflows/ci.yml", "jobs:\n  build:\n    steps: []\n")
        write(self.root, "CLAUDE.md", "# mine\n")
        write(self.root, "agent/install/CLAUDE.md", "@AGENTS.md\n")
        self.assertEqual(self.init(), 0)
        self.assertIn("NOT ACTIVE: CLAUDE.md: does not import AGENTS.md", self.out)
        self.assertIn("runs the harness check", self.out)
        self.assertIn("job named check-full", self.out)
        self.assertEqual(self.read("CLAUDE.md"), "# mine\n")

    def test_a_code_owners_file_elsewhere_is_not_shadowed(self):
        write(self.root, "agent/install/dot-github/CODEOWNERS", "* @your-org/devs\n")
        for place in ("CODEOWNERS", "docs/CODEOWNERS"):
            with self.subTest(place):
                write(self.root, place, "/billing/ @acme/billing\n")
                for args in (["--dry-run"], [], ["--force"]):
                    self.assertEqual(self.init(*args), 0)
                    self.assertFalse((self.root / ".github/CODEOWNERS").exists())
                    self.assertIn(f"into {place} by hand", self.out)
                (self.root / place).unlink()
        self.init()
        self.assertTrue((self.root / ".github/CODEOWNERS").exists())

    def test_a_name_in_other_letters_counts_as_there(self):
        write(self.root, "agent/install/dot-github/pull_request_template.md", "shipped")
        for place in (".github/PULL_REQUEST_TEMPLATE.md", "docs/pull_request_template.md", "Pull_Request_Template.md"):
            with self.subTest(place):
                write(self.root, place, "mine")
                for args in (["--dry-run"], [], ["--force"]):
                    self.assertEqual(self.init(*args), 0)
                    self.assertIn(f"skip{'' if args == ['--dry-run'] else 'ped'} ({place} exists): .github/pull_request_template.md", self.out)
                    self.assertIn(f"dot-github/pull_request_template.md into {place} by hand", self.out)
                self.assertEqual([p.name for p in (self.root / ".github").iterdir() if p.is_file()],
                                 [Path(place).name] if place.startswith(".github") else [])
                self.assertEqual(self.read(place), "mine")
                (self.root / place).unlink()
        (self.root / "AGENTS.md").unlink()
        write(self.root, "Agents.md", "mine")
        self.init("--force")
        self.assertNotIn("AGENTS.md", os.listdir(self.root))

    def optional(self, name="sandbox.json"):
        write(self.root, f"agent/install-optional/{name}", (KIT.parent / "install-optional" / name).read_text(encoding="utf-8"))

    def test_sandbox_is_added_to_what_the_person_set(self):
        self.optional()
        write(self.root, "agent/checks.toml", '[settings]\nprotected_paths = ["agent/", ".claude/", "*.lock", "gone.toml"]\n')
        for name in ("a.lock", "sub/b.lock", ".claude/skills/x/SKILL.md", ".claude/worktrees/w/agent/x"):
            write(self.root, name)
        local = ".claude/settings.local.json"
        mine = {"model": "x", "permissions": {"allow": ["Bash(ls)"]},
                "sandbox": {"enabled": False, "allowUnsandboxedCommands": True, "filesystem": {"denyWrite": ["~/secret"], "allowWrite": ["/tmp/b"]}}}
        write(self.root, local, json.dumps(mine))
        before = snapshot(self.root)
        self.assertEqual(self.init("--with-sandbox", "--dry-run"), 0)
        self.assertEqual(snapshot(self.root), before)
        self.assertEqual(self.init("--with-sandbox"), 0)
        got = json.loads(self.read(local))
        self.assertIs(got["sandbox"].pop("enabled"), True)
        paths = [".agent-state/evidence", ".agent-state/hook", "agent", ".claude/settings.json",
                 ".claude/settings.local.json", ".claude/skills", "a.lock"]
        self.assertEqual(got["sandbox"]["filesystem"].pop("denyWrite"), [
            "~/secret", *(f"./{path}" for path in paths), *(f"{self.root.as_posix()}/{path}" for path in paths)])
        del mine["sandbox"]["enabled"], mine["sandbox"]["filesystem"]["denyWrite"]
        self.assertEqual(got, mine)
        self.assertIn("kept your setting: sandbox.allowUnsandboxedCommands = true", self.out)
        self.assertTrue((self.root / ".agent-state/evidence").is_dir())
        self.assertIn(local, self.read(".gitignore").splitlines())
        text = self.read(local)
        self.assertEqual(self.init("--with-sandbox"), 0)
        self.assertEqual(self.read(local), text)
        for text in ("{", '{"sandbox": true}'):
            write(self.root, local, text)
            self.assertEqual(self.init("--with-sandbox"), 3)
            self.assertEqual(self.read(local), text)
        (self.root / local).unlink()
        self.assertEqual(self.init(), 0)
        self.assertFalse((self.root / local).exists())

    def test_sandbox_settings_belong_to_the_main_checkout(self):
        self.optional()
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "x")
        main, tree = self.root, self.root.parent / "tree"
        git(main, "worktree", "add", "-q", str(tree))
        self.root = tree
        self.assertEqual(self.init("--with-sandbox"), 3)
        self.assertIn(f"run init in {main}", self.out)
        self.root = main
        self.assertEqual(self.init("--with-sandbox"), 0)
        write(tree, ".claude/settings.json", "{}")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            doctor._check_sandbox(tree, None)
        self.assertNotIn("does not turn on", out.getvalue())

    @unittest.skipIf(os.name == "nt", "symbolic links need a privilege on Windows")
    def test_sandbox_does_not_write_through_a_link(self):
        self.optional()
        outside = write(self.root.parent, "outside.json", "{}")
        (self.root / ".claude").mkdir()
        (self.root / ".claude/settings.local.json").symlink_to(outside)
        self.assertEqual(self.init("--with-sandbox"), 3)
        self.assertEqual(outside.read_text(), "{}")

    def test_git_hook_respects_what_is_there(self):
        self.optional("pre-push")
        hook = self.root / ".git/hooks/pre-push"
        config = (self.root / ".git/config").read_bytes()
        self.assertEqual(self.init("--with-git-hooks", "--dry-run"), 0)
        self.assertFalse(hook.exists())
        for _ in range(2):
            self.assertEqual(self.init("--with-git-hooks"), 0)
            self.assertIn("install-optional/pre-push", hook.read_text())
            self.assertIn("ok    git: a push needs a pass", self.doctor_text())
        write(self.root, ".git/hooks/pre-push", "#!/bin/sh\n# not agent/install-optional/pre-push\ngit lfs pre-push\n")
        for args in ([], ["--force"]):
            self.assertEqual(self.init("--with-git-hooks", *args), 3)
            self.assertIn("you have a pre-push hook, which stays as it is", self.out)
            self.assertIn("git lfs", hook.read_text())
            self.assertIn("note  git: a push does not need", self.doctor_text())
        self.assertEqual((self.root / ".git/config").read_bytes(), config)
        for setting, place in ((".githooks", ".githooks/pre-push"), (".husky/_", ".husky/pre-push")):
            git(self.root, "config", "core.hooksPath", setting)
            self.assertEqual(self.init("--with-git-hooks"), 0, self.out)
            self.assertTrue((self.root / place).is_file())
        outside = self.root.parent / "everywhere"
        git(self.root, "config", "core.hooksPath", str(outside))
        self.assertEqual(self.init("--with-git-hooks"), 3)
        self.assertIn("leads outside this repository", self.out)
        self.assertFalse(outside.exists())

    def doctor_text(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            doctor._check_git_hook(self.root)
        return out.getvalue()

    @unittest.skipIf(os.name == "nt", "symbolic links need a privilege on Windows")
    def test_ignored_files_behind_a_link(self):
        write(self.root, "tools/claude/settings.json")
        (self.root / ".claude").symlink_to("tools/claude")
        names = [".claude/settings.json", "CLAUDE.md"]
        write(self.root, ".gitignore", "CLAUDE.md\n")
        self.assertEqual(doctor.ignored(self.root, names), ["CLAUDE.md"])
        for line in (".claude", "tools/"):
            write(self.root, ".gitignore", line + "\n")
            self.assertEqual(doctor.ignored(self.root, names), [".claude/settings.json"])

    def test_workflow_that_uses_the_mise_task(self):
        flow = "jobs:\n  check-full:\n    steps:\n      - run: %s\n"
        for run, problems in (("mise run check-full", 0), ("mise check", 0), ("mise run checkers", 1),
                              ("mise run check-links", 1)):
            write(self.root, ".github/workflows/ci.yml", flow % run)
            self.assertEqual(len(doctor.workflow_problems(self.root)), problems, run)

    def test_commit_template_leaves_only_what_was_written(self):
        text = shipped("dot-gitmessage")
        done = subprocess.run(["git", "stripspace", "--strip-comments"], input="fix: a" + text, cwd=self.root,
                              capture_output=True, encoding="utf-8")
        self.assertEqual(done.stdout, "fix: a\n")  # untouched it is empty, and git refuses the commit
        self.assertIn(".gitmessage", shipped("AGENTS.md"))

    def test_ignored_files_are_reported(self):
        write(self.root, ".gitignore", ".claude/\n")
        self.assertEqual(self.init(), 0)
        self.assertIn("warning: .claude/settings.json is gitignored", self.out)
        self.assertNotIn("warning: AGENTS.md", self.out)

    def test_force(self):
        write(self.root, "AGENTS.md", "mine")
        write(self.root, ".gitattributes", "mine")
        self.assertEqual(self.init("--force"), 0)
        self.assertEqual(self.read("AGENTS.md"), "shipped AGENTS.md")
        self.assertIn("overwritten: AGENTS.md", self.out)
        self.assertEqual(self.read(".gitattributes"), "mine")

    def test_dry_run_changes_nothing(self):
        write(self.root, "AGENTS.md", "mine")
        write(self.root, ".gitignore", "x\n")
        before = snapshot(self.root)
        folders = {p for p in self.root.rglob("*")}
        self.assertEqual(self.init("--dry-run", "--force", "--preset", "rust"), 0)
        self.assertEqual(snapshot(self.root), before)
        self.assertEqual({p for p in self.root.rglob("*")}, folders)
        for part in ("would create: .claude/settings.json", "would overwrite: AGENTS.md",
                     "would append .agent-state/: .gitignore", "would overwrite: agent/checks.toml"):
            self.assertIn(part, self.out)

    def test_gitignore(self):
        both = ".agent-state/\n.claude/worktrees/\n"
        for before, after in (
            (None, both), ("", both), ("x\n", "x\n" + both), ("x", "x\n" + both),
            ("x\r\ny", "x\r\ny\r\n" + both.replace("\n", "\r\n")),
            ("/.agent-state\n", "/.agent-state\n.claude/worktrees/\n"),
            ("/.agent-state\n.claude/worktrees\n", "/.agent-state\n.claude/worktrees\n"),
            ("# .agent-state/\n", "# .agent-state/\n" + both),
        ):
            with self.subTest(before):
                path = self.root / ".gitignore"
                path.unlink(missing_ok=True)
                if before is not None:
                    write(self.root, ".gitignore", before)
                for _ in range(2):
                    self.assertEqual(self.init(), 0)
                    self.assertEqual(self.read(".gitignore"), after)

    def test_preset_replaces_the_default_and_other_untouched_presets(self):
        self.assertEqual(self.init("--preset", "rust"), 0)
        self.assertEqual(self.read("agent/checks.toml"), entry("rust"))
        self.assertEqual(self.init("--preset", "rust"), 0)
        self.assertIn("already the rust preset", self.out)
        self.assertEqual(self.init("--preset", "python"), 0)
        self.assertEqual(self.read("agent/checks.toml"), entry("python"))

    def test_preset_with_windows_line_endings_counts_as_untouched(self):
        write(self.root, "agent/checks.toml", "# default\r\n")
        self.assertEqual(self.init("--preset", "rust"), 0)

    def test_the_previous_default_counts_as_untouched(self):
        old = initcmd.content_hash(self.root / "agent/checks.toml")
        initcmd.SHIPPED_DEFAULT_SHA256 = "0" * 64
        with mock.patch.object(initcmd, "OLD_DEFAULT_SHA256", {old}):
            self.assertEqual(self.init("--preset", "rust"), 0)

    def test_edited_registry_is_kept(self):
        write(self.root, "agent/checks.toml", "# default\n# edited\n")
        before = snapshot(self.root)
        self.assertEqual(self.init("--preset", "rust"), 3)
        self.assertIn("--force", self.err)
        self.assertEqual(snapshot(self.root), before)  # nothing half-installed
        self.assertEqual(self.init("--preset", "rust", "--force"), 0)
        self.assertEqual(self.read("agent/checks.toml"), entry("rust"))

    def test_bad_presets(self):
        before = snapshot(self.root)
        for name in ("cobol", "broken", "../presets/rust"):
            with self.subTest(name):
                self.assertEqual(self.init("--preset", name, "--force"), 3)
                self.assertEqual(snapshot(self.root), before)
        self.init("--preset", "cobol")
        self.assertIn("python, rust", self.err)

    def test_blocked_targets_are_reported(self):
        write(self.root, ".claude", "a file")
        (self.root / "AGENTS.md").mkdir()
        self.assertEqual(self.init("--force"), 3)
        self.assertIn("failed (a parent folder is a file): .claude/settings.json", self.out)
        self.assertIn("failed (a folder with this name exists): AGENTS.md", self.out)
        self.assertTrue((self.root / ".github/workflows/ci.yml").exists())

    @unittest.skipIf(os.name == "nt", "symbolic links need a privilege on Windows")
    def test_links_are_not_followed_out_of_the_repository(self):
        outside = self.root.parent / "outside"
        write(outside, "notes.md", "private")
        (self.root / ".claude").symlink_to(outside)
        (self.root / "AGENTS.md").symlink_to(outside / "notes.md")
        self.assertEqual(self.init("--force"), 3)
        self.assertEqual([p.name for p in outside.iterdir()], ["notes.md"])
        self.assertEqual((outside / "notes.md").read_text(encoding="utf-8"), "private")
        self.assertEqual(self.read("AGENTS.md"), "shipped AGENTS.md")

    @unittest.skipIf(os.name == "nt", "symbolic links need a privilege on Windows")
    def test_gitignore_and_registry_links_are_not_written_through(self):
        outside = self.root.parent / "outside"
        write(outside, "ignore", "my-rule\n")
        write(outside, "checks.toml", "# default\n")
        for name, target in ((".gitignore", "ignore"), ("agent/checks.toml", "checks.toml")):
            (self.root / name).unlink()
            (self.root / name).symlink_to(outside / target)
        self.assertEqual(self.init("--preset", "rust"), 3)
        self.assertIn("it is a link, which git ignores", self.out)
        self.assertEqual((outside / "ignore").read_text(encoding="utf-8"), "my-rule\n")
        self.assertEqual((outside / "checks.toml").read_text(encoding="utf-8"), "# default\n")
        self.assertFalse((self.root / "agent/checks.toml").is_symlink())
        self.assertEqual(self.read("agent/checks.toml"), entry("rust"))

    @unittest.skipIf(os.name == "nt", "symbolic links need a privilege on Windows")
    def test_preset_is_refused_when_agent_is_a_link_to_a_shared_folder(self):
        shared = self.root.parent / "shared"
        (self.root / "agent").rename(shared)
        (self.root / "agent").symlink_to(shared)
        self.assertEqual(self.init("--preset", "rust"), 3)
        self.assertEqual((shared / "checks.toml").read_text(encoding="utf-8"), "# default\n")

    def test_no_install_folder(self):
        self.root = make_repo(self)
        self.assertEqual(self.init(), 0)
        self.assertIn("does not exist", self.out)


class DoctorTests(unittest.TestCase):
    """What doctor says about the installed files."""

    def setUp(self):
        self.root = make_repo(self, '[settings]\napprovers = ["ann", "bo"]\n' + entry("ok"))
        write(self.root, ".claude/settings.json", shipped("dot-claude/settings.json"))
        write(self.root, ".codex/hooks.json", shipped("dot-codex/hooks.json"))
        write(self.root, ".github/workflows/ci.yml", shipped("dot-github/workflows/ci.yml"))
        write(self.root, doctor.GUARD, shipped("dot-github/workflows/harness-guard.yml"))
        write(self.root, "agent/kit/approval.py")
        write(self.root, "AGENTS.md", shipped("AGENTS.md"))
        write(self.root, "CLAUDE.md", shipped("CLAUDE.md"))
        write(self.root, ".gitignore", ".agent-state/\n.claude/worktrees/\n")
        write(self.root, "CODEOWNERS", "* @acme/devs\n/agent/ @acme/leads  # people\n/.github/ @acme/leads\n")
        # The commands need a real kit and uv; test_starting_the_hook covers them.
        patcher = mock.patch.object(doctor, "_try_hook")
        self.try_hook = patcher.start()
        self.addCleanup(patcher.stop)

    def doctor(self, *args):
        out = io.StringIO()
        before = os.getcwd()
        os.chdir(self.root)
        try:
            with contextlib.redirect_stdout(out):
                doctor.main(list(args))
        finally:
            os.chdir(before)
        return out.getvalue()

    def edit(self, change, name=".claude/settings.json"):
        """Apply `change` to the shipped config and store it."""
        config = json.loads(shipped(name.replace(".", "dot-", 1)))
        change(config)
        write(self.root, name, json.dumps(config))

    def test_shipped_files_raise_no_warning(self):
        warnings = [line for line in self.doctor().splitlines()
                    if line.startswith("warn") and "base_ref" not in line]
        self.assertEqual(warnings, [])

    def test_hooks_that_guard_nothing(self):
        def matcher(value):
            return lambda config: config["hooks"]["PreToolUse"][0].update(matcher=value)

        for change, expected in (
            (lambda c: c.pop("hooks"), "does not call the harness"),
            (lambda c: (c.pop("hooks"), c["permissions"].update(allow=["Bash(python agent/kit/cli.py hook stop)"])),
             "does not call the harness"),
            (lambda c: c["hooks"].pop("Stop"), "has no Stop hook"),
            (lambda c: c["hooks"]["Stop"][0]["hooks"][0].update({"async": True}), "has no Stop hook"),
            (lambda c: c["hooks"].pop("PreToolUse"), "for Edit, Write, NotebookEdit"),
            (matcher("Edit|Write"), "for NotebookEdit"),
            (matcher("Bash"), "for Edit, Write, NotebookEdit"),
            (lambda c: c.update(disableAllHooks=True), "disableAllHooks is true in .claude/settings.json"),
        ):
            with self.subTest(expected):
                self.edit(change)
                out = self.doctor()
                self.assertIn(expected, out)
                self.assertNotIn("ok    hooks: .claude/settings.json", out)
        for value in ("*", "", "Edit, Write, NotebookEdit", "^(Edit|Write|NotebookEdit)$", "Edit.*|Write.*"):
            with self.subTest(value):
                self.edit(matcher(value))
                self.assertIn("ok    hooks: .claude/settings.json", self.doctor())

    def test_codex_matcher_covers_the_one_edit_tool(self):
        for value, level in (("^Write$", "ok"), ("^Bash$", "warn")):
            self.edit(lambda c: c["hooks"]["PreToolUse"][0].update(matcher=value), ".codex/hooks.json")
            self.assertIn(f"{level:<5} hooks: .codex/hooks.json", self.doctor())
        self.assertIn("trust them with /hooks", self.doctor())

    def test_exec_form_counts_but_is_warned_about(self):
        def old_form(config):
            for event in ("Stop", "PreToolUse"):
                hook = config["hooks"][event][0]["hooks"][0]
                words = hook["command"].removesuffix(" || exit 1").replace('"', "").split()
                hook.update(command=words[0], args=words[1:])

        self.edit(old_form)
        out = self.doctor()
        self.assertIn("ok    hooks: .claude/settings.json calls the harness", out)
        self.assertIn("without '|| exit 1'", out)

    def test_hooks_that_the_new_version_adds(self):
        self.assertNotIn("lacks what this version", self.doctor())
        new = json.loads(shipped("dot-claude/settings.json"))
        run = {"type": "command", "command": 'sh "${CLAUDE_PROJECT_DIR}/agent/kit/hook.sh" %s claude'}

        def group(name, matcher=None):
            return {"matcher": matcher, "hooks": [{**run, "command": run["command"] % name}]}

        new["hooks"] = {"Stop": [group("stop")], "PostToolUse": [group("shell-after", "Bash")],
                        "PreToolUse": [group("pretool", "Edit|Write|NotebookEdit|mcp__.*"), group("shell-before", "Bash")]}
        write(self.root, "agent/install/dot-claude/settings.json", json.dumps(new))
        write(self.root, "agent/kit/hook.sh")
        first = {"type": "command", "command": "uv run agent/kit/cli.py hook %s --agent claude || exit 1"}
        write(self.root, ".claude/settings.json", json.dumps({"hooks": {
            "Stop": [{"hooks": [{**first, "command": first["command"] % "stop"}]}],
            "PreToolUse": [{"matcher": "Edit|Write|NotebookEdit", "hooks": [{**first, "command": first["command"] % "pretool"}]}]}}))
        out = self.doctor()
        self.assertIn("lacks what this version adds (PostToolUse: shell-after; PreToolUse: pretool for MCP tools; "
                      "PreToolUse: shell-before)", out)
        self.assertIn("these commands let everything through", out)
        for event in new["hooks"].values():  # both ways in one command
            for each in event:
                each["hooks"][0]["command"] += " || uv run agent/kit/cli.py hook stop --agent claude || exit 1"
        write(self.root, ".claude/settings.json", json.dumps(new))
        out = self.doctor()
        self.assertIn("ok    hooks: .claude/settings.json calls the harness", out)
        self.assertNotIn("warn  hooks: .claude", out)
        self.assertNotIn("lacks what", out)

    def test_unreadable_settings(self):
        write(self.root, ".claude/settings.json", '{"command": "agent/kit/cli.py hook stop",}')
        write(self.root, ".codex/hooks.json", "[]")
        out = self.doctor()
        self.assertIn("warn  hooks: .claude/settings.json exists but is not valid JSON", out)
        self.assertIn("warn  hooks: .codex/hooks.json exists but is not a JSON object", out)

    def test_local_settings_win(self):
        local = ".claude/settings.local.json"
        write(self.root, local, '{"disableAllHooks": true}')
        self.assertIn(f"disableAllHooks is true in {local}", self.doctor())
        write(self.root, local, "{")
        self.assertIn(f"{local} is not valid JSON", self.doctor())
        self.edit(lambda c: c.update(disableAllHooks=True))
        write(self.root, local, '{"disableAllHooks": false}')
        self.assertIn("ok    hooks: .claude/settings.json", self.doctor())

    def test_time_budget_close_to_the_hook_timeout(self):
        for budget, warned in ((270, False), (271, True), (900, True)):
            write(self.root, "agent/checks.toml", f"[settings]\nfast_timeout_seconds = {budget}\n" + entry("ok"))
            with self.subTest(budget):
                self.assertEqual(self.doctor().count("too close to fast_timeout_seconds"), 2 * warned)

    @unittest.skipIf(os.name == "nt", "the commands are for a POSIX shell")
    def test_starting_the_hook(self):
        mock.patch.stopall()
        for run, expected in (("true", "the edit guard starts"),
                              ("test -d \"${CLAUDE_PROJECT_DIR}/agent\"", "the edit guard starts"),
                              ("{ echo no uv; exit 1; }", "does not start: no uv"),
                              ("""echo '{"hookSpecificOutput": {"permissionDecision": "deny"}}'""", "does not start: ")):
            out = io.StringIO()
            with self.subTest(run), contextlib.redirect_stdout(out), mock.patch.dict(os.environ):
                doctor._try_hook(self.root, ".claude/settings.json", {"command": run})
                self.assertIn(expected, out.getvalue())

    def test_workflows(self):
        ci = ".github/workflows/ci.yml"
        good = "    steps:\n      - run: uv run agent/kit/cli.py check --tier full\n"
        for text, runs, named in (
            ("jobs:\n  check-full:\n" + good, True, True),
            ("jobs:\n  gate:\n    name: check-full  # required\n" + good, True, True),
            ("jobs:\n  check-full:\n    name: Other\n" + good, True, False),
            ("jobs:\n  build:\n    steps:\n      - uses: x\n        name: check-full\n", False, False),
            ("jobs:\n  check-full:\n    # agent/kit/cli.py check\n    steps: []\n", False, True),
            ("on: push\n", False, False),
        ):
            with self.subTest(text):
                write(self.root, ci, text)
                out = self.doctor()
                self.assertEqual("runs the harness check, so CI does not" not in out, runs)
                self.assertEqual("no workflow has a job named check-full" not in out, named)

    def test_instructions(self):
        for text, ok in (("@AGENTS.md", True), ("See @./AGENTS.md.", True), ("`@AGENTS.md`", False),
                         ("```\n@AGENTS.md\n```", False), ("Read AGENTS.md", False), ("me@AGENTS.md", False)):
            with self.subTest(text):
                write(self.root, "CLAUDE.md", text)
                self.assertEqual("CLAUDE.md does not import AGENTS.md" not in self.doctor(), ok)
        write(self.root, "AGENTS.md", "# ours\n")
        self.assertIn("AGENTS.md does not tell agents to run the harness check", self.doctor())
        (self.root / "CLAUDE.md").unlink()
        self.assertIn("CLAUDE.md is missing", self.doctor())

    def test_import_is_read_from_the_folder_of_the_file(self):
        (self.root / "CLAUDE.md").unlink()
        place = ".claude/CLAUDE.md"
        for text, ok in (("@AGENTS.md", False), ("@./AGENTS.md", False), ("@../AGENTS.md", True), ("@../docs/AGENTS.md", False)):
            with self.subTest(text):
                write(self.root, place, text)
                out = self.doctor()
                self.assertEqual(f"ok    {place} carries" in out, ok)
                self.assertEqual("add a line with @../AGENTS.md" in out, not ok)
        (self.root / place).unlink()
        write(self.root, "CLAUDE.md", "@../AGENTS.md")
        self.assertIn("add a line with @AGENTS.md", self.doctor())
        (self.root / "AGENTS.md").rename(self.root / ".claude/AGENTS.md")
        self.assertIn("AGENTS.md is missing", self.doctor())
        if os.name != "nt":
            write(self.root, "AGENTS.md", shipped("AGENTS.md"))
            write(self.root, "CLAUDE.md", "@AGENTS.md")
            (self.root / place).symlink_to("../CLAUDE.md")
            self.assertEqual(doctor.instruction_problems(self.root, place), [])

    def test_code_owners(self):
        for text, expected in ((shipped("dot-github/CODEOWNERS"), "still names @your-org"), ("", "gives no owner to agent/checks.toml"),
                               ("# * @me\n", "gives no owner"), ("docs/ @me\n", "gives no owner"), ("* @me\nagent/\n", "to agent/checks.toml, agent/kit/cli.py, so"),
                               ("agent/* @me\n/.github/ @me\n", "to agent/kit/cli.py, so"),
                               ("agent @me\n.github @me\n", None), ("* me@example.org\n", None), ("/agent/** @me\n*.yml @me\n", None)):
            with self.subTest(text[:40]):
                write(self.root, "CODEOWNERS", text)
                out = self.doctor()
                self.assertEqual("ok    CODEOWNERS" in out, expected is None, out)
                self.assertIn(expected or "", out)

    def test_ci_that_enforces_nothing(self):
        run = "    steps:\n      - run: uv run agent/kit/cli.py check --tier full"
        for text, expected in (
            (f"on: workflow_dispatch\njobs:\n  check-full:\n{run}\n", "warn  CI: the workflow with the job check-full does not run on `pull_request`"),
            (f"on: pull_request_target\njobs:\n  check-full:\n{run}\n", "warn  CI: the workflow with the job check-full does not run"),
            (f"on: push\njobs:\n  check-full:\n    if: ${{{{ false }}}}\n{run}\n", "warn  CI: the job check-full has `if: false`"),
            (f"on: push\njobs:\n  check-full:\n{run} || true\n", "is followed by `|| true`"),
            (f"on: push\njobs:\n  check-full:\n    if: github.actor != 'x'\n{run}\n", "note  CI: the job check-full runs only if github.actor != 'x'"),
            (f"on: push\njobs:\n  check-full:\n    continue-on-error: true\n{run}\n", "note  CI: the job check-full has `continue-on-error"),
            ("jobs:\n  check-full:\n    steps:\n      - run: python agent/kit/cli.py check --tier fast\n", "note  CI: the harness check runs without `--tier full`"),
        ):
            with self.subTest(expected):
                write(self.root, ".github/workflows/ci.yml", text)
                self.assertIn(expected, self.doctor())
        # A job that only collects the result of others is a usual form.
        write(self.root, ".github/workflows/ci.yml", "'on':\n  # note\n  pull_request:\n    branches: [main]\n  push:\njobs:\n  slow:\n"
              f"{run}\n  check-full:\n    needs: slow\n    if: always()\n    steps:\n      - run: test ok\n")
        out = self.doctor()
        self.assertIn("ok    CI: ", out)
        self.assertNotIn("note  CI: ", out)

    def test_harness_below_the_top_folder(self):
        self.assertNotIn("top folder", self.doctor())
        (self.root / ".git").rename(self.root.parent / ".git")
        out = self.doctor()
        self.assertIn("warn  CI: the harness is not in the top folder", out)
        self.assertIn("In short, local only", out)

    def test_guard_of_the_rules(self):
        self.assertIn("ok    rules: the local harness-guard calls approval.py with approvers ann or bo", self.doctor())
        (self.root / doctor.GUARD).unlink()
        self.assertIn(f"warn  rules: {doctor.GUARD} is missing", self.doctor())
        good = shipped("dot-github/workflows/harness-guard.yml")
        command = "python3 agent/kit/approval.py"
        for text, expected in (
                (good.replace("_target", ""), "does not run on `pull_request_target`"),
                (good.replace("harness-guard", "x"), "no job named harness-guard"),
                (good.replace("github.event.repository.default_branch", "github.event.pull_request.head.sha"),
                 "checks out the pull request's own code"),
                (good.replace("    steps:", "    if: ${{ false }}\n    steps:"), "job has `if: false`"),
                (good.replace("        run:", "        if: false\n        run:"), "approval step has `if: false`"),
                (good.replace("        run:", "        continue-on-error: true\n        run:"), "has continue-on-error"),
                (good.replace("    types:", "    paths: [docs/**]\n    types:"), "filters branches or paths"),
                (good.replace("synchronize,", ""), "omits a pull request event"),
                (good.replace(command, "echo " + command), "cannot verify"),
                (good.replace(command, command + " || true"), "cannot verify"),
                (good.replace(command, "echo ok") + "  other:\n    steps:\n      - run: " + command, "cannot verify")):
            with self.subTest(expected):
                write(self.root, doctor.GUARD, text)
                out = self.doctor()
                self.assertIn(expected, out)
                self.assertNotIn("ok    rules:", out)
        write(self.root, doctor.GUARD, good)
        write(self.root, "agent/checks.toml", entry("ok"))
        self.assertIn("settings.approvers in agent/checks.toml is empty", self.doctor())
        (self.root / "agent/kit/approval.py").unlink()
        self.assertIn("agent/kit/approval.py is missing", self.doctor())

    def test_sandbox_state(self):
        self.assertIn("note  sandbox: this project does not turn on", self.doctor())
        local = {"sandbox": {"enabled": True, "filesystem": {"denyWrite": ["./.agent-state/evidence", ".agent-state/hook/"]}}}
        # A person's own list of ignored files may name the local settings: Claude adds them there.
        git(self.root, "config", "core.excludesFile", os.devnull)
        with mock.patch.object(doctor.shutil, "which", return_value="/bin/x"):
            write(self.root, ".claude/settings.local.json", json.dumps(local))
            out = self.doctor()
            # The deny rules for Claude's edit tools count too; one with a wildcard inside does not.
            self.assertIn("warn  sandbox: does not protect .claude/settings.json, .claude/settings.local.json; run", out)
            self.assertIn("allowUnsandboxedCommands = false prevents that", out)
            self.assertIn("settings.local.json is not gitignored", out)
            local["sandbox"]["filesystem"]["denyWrite"] += ["./.claude/settings.json", "./.claude/settings.local.json"]
            write(self.root, ".claude/settings.local.json", json.dumps(local))
            self.assertIn("ok    sandbox: on", self.doctor())
        with mock.patch.object(doctor.shutil, "which", return_value=None), mock.patch.object(doctor.sys, "platform", "linux"):
            self.assertIn("sandbox: cannot start without bwrap and socat", self.doctor())

    def test_what_github_enforces(self):
        rules = json.loads(shipped("dot-github/ruleset.json"))["rules"]
        for rule in rules:
            rule["ruleset_id"] = 7
        errors, may = [], "never"
        host, app, state = "github.com", 15368, "active"
        remote = good = shipped("dot-github/workflows/harness-guard.yml")

        def answer(root, *args):
            if args[0] == "repo":
                return {"nameWithOwner": "o/r", "defaultBranchRef": {"name": "main"},
                        "url": f"https://{host}/o/r", "visibility": "PUBLIC"}
            self.assertEqual(args[-2:], ("--hostname", host))
            return {"rules/branches/main": rules, "branches/main": {"protected": bool(rules)}, "codeowners/errors": {"errors": errors},
                    "apps/github-actions": {"id": app}, "actions/workflows/harness-guard.yml": {"state": state},
                    f"contents/{doctor.GUARD}": {"encoding": "base64", "content": base64.b64encode(remote.encode())},
                    "actions/workflows/harness-guard.yml/runs?event=pull_request_target&per_page=1":
                        {"workflow_runs": [{"conclusion": "success"}]},
                    "rulesets/7": {"current_user_can_bypass": may}}[args[1].removeprefix("repos/o/r/")]

        with mock.patch.object(doctor, "_gh", answer):
            out = self.doctor("--github")
            self.assertIn("In short, enforced", out)
            self.assertIn("confirm the Actions event policy", out)
            state = "disabled_manually"
            out = self.doctor("--github")
            self.assertIn("harness-guard is not active", out)
            self.assertIn("In short, partly enforced", out)
            state = "active"
            with mock.patch.object(doctor, "_guard_run_problem", return_value="guard status unavailable"):
                self.assertIn("In short, partly enforced", self.doctor("--github"))
            checks = doctor._required_checks(rules)
            for check in checks:
                check["integration_id"] = 9876543
                out = self.doctor("--github")
                self.assertIn(f"{check['context']} must require GitHub Actions", out)
                self.assertIn("In short, partly enforced", out)
                check["integration_id"] = 15368
            host, app = "git.acme.test", 77
            self.assertIn("integration_id 77", self.doctor("--github"))
            for check in checks:
                check["integration_id"] = app
            self.assertIn("In short, enforced", self.doctor("--github"))
            for remote in (good.replace("    steps:", "    if: false\n    steps:"), good.replace("approval.py", "other.py")):
                self.assertIn("on the default branch differs", self.doctor("--github"))
                write(self.root, doctor.GUARD, remote)
                self.assertIn("In short, partly enforced", self.doctor("--github"))
                write(self.root, doctor.GUARD, good)
            remote = good
            errors, may = [{"line": 5}], "pull_requests_only"
            out = self.doctor("--github")
            self.assertIn("lines that GitHub ignores: 5", out)
            self.assertIn("may bypass the rules in a pull request", out)
            self.assertIn("In short, partly enforced", out)
            errors = []
            (self.root / doctor.GUARD).unlink()
            self.assertIn("In short, partly enforced", self.doctor("--github"))
            rules[1]["parameters"]["required_status_checks"].pop()
            out = self.doctor("--github")
            self.assertIn("the check harness-guard is not required", out)
            self.assertIn("In short, partly enforced", out)
            full = rules
            rules = [rule for rule in full if rule["type"] != "required_status_checks"]
            self.assertIn("In short, CI only", self.doctor("--github"))
            rules = []
            self.assertIn("In short, CI only", self.doctor("--github"))
        self.assertIn("is not known here", self.doctor())
        (self.root / ".github/workflows/ci.yml").unlink()
        self.assertIn("In short, local only", self.doctor())

    def test_shadowed_code_owners(self):
        write(self.root, ".github/CODEOWNERS")
        self.assertIn("uses only .github/CODEOWNERS and ignores CODEOWNERS", self.doctor())

    def test_gitignore(self):
        write(self.root, ".gitignore", ".agent-state/\n.claude/\n")
        self.assertIn("warn  .claude/settings.json is gitignored", self.doctor())
        write(self.root, ".gitignore", ".agent-state/\n")
        self.assertIn("warn  .claude/worktrees/ is not gitignored", self.doctor())

    def test_github_problems(self):
        ruleset = json.loads(shipped("dot-github/ruleset.json"))["rules"]
        self.assertEqual(doctor.github_problems(ruleset, False), [])
        self.assertIn("not protected", doctor.github_problems([], False)[0])
        ours = [rule for rule in ruleset if rule["type"] != "required_status_checks"] + [
            {"type": "required_status_checks", "parameters": {"required_status_checks": [
                {"context": "check-full", "integration_id": 15368}]}}]
        self.assertEqual(doctor.github_problems(ours, False), ["the check harness-guard is not required"])
        self.assertIn("classic", doctor.github_problems([], True)[0])
        for index, text in ((0, "pull request"), (2, "force pushes")):
            found = doctor.github_problems([*ruleset[:index], *ruleset[index + 1:]], False)
            self.assertEqual([text in item for item in found], [True], found)
        self.assertEqual(doctor.github_problems([ruleset[0], *ruleset[2:]], False),
                         ["the check check-full is not required", "the check harness-guard is not required"])
        weak = json.loads(json.dumps(ruleset))
        weak[0]["parameters"]["require_code_owner_review"] = False
        del weak[1]["parameters"]["required_status_checks"][0]["integration_id"]
        self.assertEqual(len(doctor.github_problems(weak, False)), 2)
        loose = {"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": "check-full"}]}}
        self.assertEqual(doctor.github_problems([*ruleset, loose], False), [])  # GitHub applies both rulesets

    def test_guard_that_github_does_not_start(self):
        for runs, policies, public, expected in (
                (["startup_failure"], 1, True, "startup_failure"), (["success"], 0, True, None), (["failure"], 0, True, None),
                (["skipped"], 1, True, "skipped"), ([], 0, True, ".github/actions-policy.json"),
                ([], 1, True, "no pull_request_target run"), ([], 0, False, "no pull_request_target run")):
            def answer(root, *args, runs=runs, policies=policies):
                if "/contents/" in args[1]:
                    return {"encoding": "base64", "content": base64.b64encode((root / doctor.GUARD).read_bytes())}
                if args[1].endswith("harness-guard.yml"):
                    return {"state": "active"}
                if args[1].endswith("/policies"):
                    return {"total_count": policies}
                return {"workflow_runs": [{"conclusion": one} for one in runs]}
            with mock.patch.object(doctor, "_gh", side_effect=answer):
                problem = doctor._guard_run_problem(self.root, "o/r", public, "github.com")
                if expected is None:
                    self.assertIsNone(problem)
                else:
                    self.assertIn(expected, problem or "")
        with mock.patch.object(doctor, "_gh", side_effect=doctor.HarnessError("404")):
            self.assertIn("could not verify", doctor._guard_run_problem(self.root, "o/r", True, "github.com") or "")

    def test_policy_allows_the_events_of_the_guard(self):
        policy = json.loads(shipped("dot-github/actions-policy.json"))
        self.assertEqual(policy["conditions"]["workflow_path"]["include"], [doctor.GUARD])
        flow = shipped("dot-github/workflows/harness-guard.yml").split("\non:\n")[1].split("\npermissions:")[0]
        events = re.findall(r"(?m)^  (\w+):", flow)
        self.assertEqual(policy["rules"][0]["parameters"]["allowed_events"], events)

    def test_github_is_asked_only_on_request(self):
        with mock.patch.object(doctor, "_gh", side_effect=doctor.HarnessError("not signed in")) as ask:
            self.assertIn("GitHub: not asked", self.doctor())
            ask.assert_not_called()

    def test_base_ref_that_is_a_local_branch(self):
        write(self.root, "agent/checks.toml", '[settings]\nbase_ref = "main"\n' + entry("ok"))
        self.assertIn("can be moved by anyone in this clone", self.doctor())
        write(self.root, "agent/checks.toml", '[settings]\nbase_ref = "origin/main"\n' + entry("ok"))
        git(self.root, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.assertNotIn("can be moved by anyone in this clone", self.doctor())


@unittest.skipIf(os.name == "nt", "the hook was not tried on Windows")
class PrePushTests(unittest.TestCase):
    """Real pushes to a repository next door, with a copy of the kit."""

    def setUp(self):
        self.root = make_repo(self, '[settings]\nbase_ref = "main"\n' + entry("ok", "raise SystemExit(open('src/a.txt').read() != 'one\\n')"))
        shutil.copytree(KIT, self.root / "agent/kit", ignore=shutil.ignore_patterns("tests", "__pycache__"))
        shutil.copytree(KIT.parent / "install-optional", self.root / "agent/install-optional")
        git(self.root, "init", "-q", "--bare", str(self.root.parent / "server"))
        git(self.root, "remote", "add", "origin", str(self.root.parent / "server"))
        self.commit()
        with contextlib.redirect_stdout(io.StringIO()):
            initcmd.Installer(self.root, False, False).git_hook()
        # Without uv, so that this needs no network, and to try the other way to start.
        self.path = self.root.parent / "bin"
        self.path.mkdir()
        for name in ("git", "sh", "cat", "dirname", "env", "python3"):
            executable = sys.executable if name == "python3" else shutil.which(name)
            if executable is None:
                self.fail(f"required command missing from PATH: {name}")
            (self.path / name).symlink_to(executable)

    def commit(self, name="x", text="1"):
        write(self.root, name, text)
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "--allow-empty", "-m", "x")

    def push(self, *args, cwd=None):
        env = {**os.environ, "PATH": str(self.path), "GIT_CONFIG_GLOBAL": os.devnull}
        done = subprocess.run(["git", "push", "-q", *args], cwd=cwd or self.root, env=env, capture_output=True, encoding="utf-8")
        self.err = done.stderr
        return done.returncode == 0

    def test_only_a_fresh_pass_is_pushed(self):
        self.assertTrue(self.push("origin", "main"), self.err)
        self.assertIn("the fast checks run now", self.err)
        self.assertNotIn("uncommitted", self.err)
        self.assertTrue(self.push("origin", "main:again"), self.err)
        self.assertNotIn("the fast checks run now", self.err)
        self.commit("src/a.txt", "two\n")
        self.assertFalse(self.push("origin", "main"))
        self.assertIn("push refused. The fast checks did not pass", self.err)
        self.assertIn("--no-verify", self.err)
        self.assertTrue(self.push("origin", ":again"), self.err)  # a deletion needs no checks
        write(self.root, "src/a.txt", "one\n")
        self.assertTrue(self.push("origin", "main"), self.err)
        self.assertIn("include your uncommitted changes", self.err)
        git(self.root, "checkout", "-q", ".")
        write(self.root, "src/a.txt", "one\n")
        self.commit()
        write(self.root, "untracked")
        self.assertTrue(self.push("origin", "main"), self.err)
        self.assertIn("include your uncommitted changes", self.err)

    def test_other_commits_than_the_one_here(self):
        self.assertTrue(self.push("origin", "main"), self.err)
        git(self.root, "tag", "-a", "-m", "x", "v1")
        git(self.root, "switch", "-q", "-c", "other")
        self.commit("y")
        self.assertTrue(self.push("origin", "v1"), self.err)  # that commit is on the server already
        self.assertNotIn("the fast checks run now", self.err)
        git(self.root, "switch", "-q", "main")
        self.assertFalse(self.push("origin", "other"))
        self.assertIn("these are other commits: refs/heads/other.", self.err)
        self.assertTrue(self.push("--no-verify", "origin", "other"), self.err)

    def test_worktrees_and_missing_programs(self):
        tree = self.root.parent / "tree"
        git(self.root, "worktree", "add", "-q", "-b", "side", str(tree))
        write(tree, "src/a.txt", "bad")
        self.assertFalse(self.push("origin", "side", cwd=tree))
        self.assertTrue((tree / ".agent-state/evidence").is_dir())
        self.assertFalse((self.root / ".agent-state/evidence/latest-fast.json").exists())
        write(self.root, "agent/checks.toml", "nonsense = 1")
        self.assertFalse(self.push("origin", "main"))
        self.assertIn("push refused. The fast checks could not run", self.err)
        (self.path / "python3").unlink()
        self.assertFalse(self.push("origin", "main"))
        self.assertIn("Neither uv nor Python 3.11 starts", self.err)
        shutil.rmtree(tree / "agent")  # a branch from before the harness
        self.assertTrue(self.push("origin", "side", cwd=tree), self.err)

    def test_harness_in_a_folder_below_the_top(self):
        for name in ("agent", "src", ".gitignore"):
            (self.root / "it's here").mkdir(exist_ok=True)
            (self.root / name).rename(self.root / "it's here" / name)
        self.commit()
        (self.root / ".git/hooks/pre-push").unlink()
        with contextlib.redirect_stdout(io.StringIO()):
            initcmd.Installer(self.root / "it's here", False, False).git_hook()
        self.assertTrue(self.push("origin", "main"), self.err)
        self.assertIn("the fast checks run now", self.err)


BUILD_ROOT = KIT.parents[1]
IS_BUILD_REPO = all(
    (BUILD_ROOT / name).is_file() for name in ("SPEC.md", "RESEARCH.md", "agent/checks.toml")
)


class ShippedDefaultTests(unittest.TestCase):
    # Only meaningful where the harness itself is developed; a team that uses
    # it is expected to edit agent/checks.toml.
    @unittest.skipUnless(IS_BUILD_REPO, "not the harness build repository")
    def test_recorded_hash_is_current(self):
        actual = initcmd.content_hash(BUILD_ROOT / "agent/checks.toml")
        self.assertEqual(initcmd.SHIPPED_DEFAULT_SHA256, actual, "update SHIPPED_DEFAULT_SHA256 in initcmd.py")


if __name__ == "__main__":
    unittest.main()
