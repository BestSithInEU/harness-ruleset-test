"""Shell guard: the text of commands, and protected files before and after them."""

import errno
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))

import hook  # noqa: E402
import shellguard  # noqa: E402
import util  # noqa: E402
from test_hook import TempRepo, run_main  # noqa: E402

IDENTITY = ["-c", "user.name=t", "-c", "user.email=t@x.invalid"]


class Repo(TempRepo):
    """A repository with a check that fails while there is a file `bad`."""

    def setUp(self):
        super().setUp()
        self.write("agent/checks.toml",
                   'version = 1\n[settings]\nbase_ref = "main"\nmax_hook_rounds = 1\n[[check]]\nname = "no-bad"\n'
                   f'tier = "fast"\nrun = [{json.dumps(sys.executable)}, "-c", '
                   '"import os, sys; sys.exit(os.path.exists(\'bad\'))"]\n')
        self.write("agent/rule.txt", "one\n")
        self.write("src/a.py", "a\n")
        self.write(".gitignore", ".agent-state/\n.claude/worktrees/\n.claude/settings.local.json\n")
        self.git("init", "-q", "-b", "main")
        self.commit("first")

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *IDENTITY, *args], cwd=cwd or self.root, check=True, env=util.git_env(),
                              capture_output=True, text=True).stdout.strip()

    def commit(self, message, cwd=None):
        self.git("add", "-A", cwd=cwd)
        self.git("commit", "-qm", message, cwd=cwd)

    def call(self, event, command="true", call="c1", cwd=None, tool="Bash", name=None, session="s", **tool_input):
        name = name or {"shell-before": "PreToolUse", "shell-after": "PostToolUse"}[event]
        out = run_main([event, "--agent", "claude"], {
            "session_id": session, "cwd": str(cwd or self.root), "hook_event_name": name, "tool_name": tool,
            "tool_use_id": call, "tool_input": {"command": command, **tool_input}})[1]
        return json.loads(out) if out else {}

    def before(self, command="true", call="c1", **more):
        return self.call("shell-before", command, call, **more)

    def after(self, command="true", call="c1", **more):
        return self.call("shell-after", command, call, **more)

    def refused(self, command, **more):
        reply = self.before(command, **more)
        return reply.get("hookSpecificOutput", {}).get("permissionDecisionReason", "")

    def run_command(self, command, **more):
        """As an agent does: ask, run, tell. Returns what the agent is told, or ""."""
        self.assertEqual(self.before(command, **more), {})
        subprocess.run(["bash", "-c", command], cwd=more.get("cwd") or self.root, check=True, capture_output=True,
                       env={**util.git_env(), "GIT_AUTHOR_NAME": "t", "GIT_COMMITTER_NAME": "t",
                            "GIT_AUTHOR_EMAIL": "t@x.invalid", "GIT_COMMITTER_EMAIL": "t@x.invalid"})
        return self.told(self.after(command, **more))

    @staticmethod
    def told(reply):
        return reply.get("hookSpecificOutput", {}).get("additionalContext", "")

    def stop(self, active=False, cwd=None):
        out = run_main(["stop", "--agent", "claude"],
                       {"session_id": "s", "cwd": str(cwd or self.root), "stop_hook_active": active})[1]
        return json.loads(out) if out else {}


class CommandText(Repo):
    def test_writes_to_protected_files_are_refused(self):
        self.write("agent/kit/x.py", "")
        self.write(".agent-state/evidence/latest-fast.json", "{}")
        root = self.root
        for command in (
            "echo x > agent/checks.toml", "echo x >> agent/checks.toml", "echo x >| agent/checks.toml",
            "echo x &> agent/new", "echo x 2>agent/new", "cat <<EOF > agent/new\nhello\nEOF",
            "cat > agent/new <<'EOF'\n it's \nEOF\necho done", "printf x | tee -a agent/checks.toml",
            "sed -i s/a/b/ agent/checks.toml", "sed -Ei 's/a/b/' src/a.py agent/checks.toml",
            "sed -i '' -e s/a/b/ agent/checks.toml", "perl -pi -e 's/a/b/' agent/checks.toml",
            "rm agent/checks.toml", "rm -rf agent", "rm -rf ./agent/", "rm -rf .", "rm -rf *", "rm agent/*",
            "rm -rf .agent-state", "mv agent/checks.toml /tmp/x", "mv src/a.py agent/", "cp src/a.py agent/checks.toml",
            "cp -t agent src/a.py", "cp --target-directory=agent src/a.py", "ln -sf /tmp/x agent/checks.toml",
            "cp /elsewhere/checks.toml agent/kit/../checks.toml", "cp -r /elsewhere/agent .", "truncate -s0 agent/checks.toml",
            "cd agent && rm checks.toml", "cd agent; echo x > checks.toml", "(cd agent && touch new)",
            "cd src && echo x > ../agent/checks.toml", f"echo x > {root}/agent/checks.toml",
            "echo x > $CLAUDE_PROJECT_DIR/agent/checks.toml", 'echo x > "${CLAUDE_PROJECT_DIR}/agent/checks.toml"',
            "echo $(rm agent/checks.toml)", 'echo "$(rm agent/checks.toml)"', "echo `rm agent/checks.toml`",
            "bash -c 'rm agent/checks.toml'", "bash -lc \"echo x > agent/checks.toml\"", "eval 'rm agent/checks.toml'",
            "sudo rm agent/checks.toml", "FOO=1 env BAR=2 rm agent/checks.toml", "if true; then rm agent/checks.toml; fi",
            "true && rm agent/checks.toml", "git rm agent/checks.toml", "git -C src rm ../agent/checks.toml",
            "git mv agent/checks.toml x", "dd if=/dev/zero of=agent/checks.toml", "curl -o agent/new https://x.invalid",
            "find agent -name '*.toml' -delete", "find agent -type f -exec rm {} +", "touch .agent-state/evidence/x",
            "echo '{}' > .agent-state/evidence/latest-fast.json", "rm -rf .agent-state/hook",
            "echo {} > .claude/settings.local.json", "patch agent/checks.toml < x.diff", "chmod 000 agent/checks.toml",
            "echo a#b > agent/new", "timeout 5 rm agent/checks.toml", "ls | xargs -n 1 rm agent/checks.toml",
        ):
            with self.subTest(command):
                self.assertIn("is a protected harness file", self.refused(command))

    def test_ordinary_commands_pass(self):
        self.write("agent/kit/x.py", "")
        (self.root / ".claude/worktrees/w1").mkdir(parents=True)
        for command in (
            "ls agent", "cat agent/checks.toml", "grep -rn '>' agent/", 'grep ">" agent/checks.toml',
            "grep -r \"=> agent/checks.toml\" src", "echo 'rm agent/checks.toml'", "echo \"x > agent/checks.toml\"",
            "sed -n 1,5p agent/checks.toml", "sed s/a/b/ agent/checks.toml", "git diff agent/", "git log -- agent/checks.toml",
            "git status", "git add agent/ src", "git commit -m 'change agent/checks.toml > now'", "git restore agent/checks.toml",
            "git checkout -- agent/checks.toml", "git checkout main -- agent/rule.txt", "git stash", "git pull --rebase",
            "cp agent/checks.toml /tmp/x", "cp -r agent /tmp/y", "diff agent/checks.toml src/a.py > /tmp/d",
            "cat agent/checks.toml > /dev/null 2>&1", "wc -l < agent/checks.toml", "head agent/checks.toml 2>/dev/null",
            "uv run --no-cache --no-project --python 3.13 agent/kit/cli.py check --tier fast",
            "uv run agent/kit/cli.py evidence > .agent-state/tasks/evidence.md", "python3 agent/kit/tests/test_x.py",
            "rm -rf build dist", "rm src/a.py", "rm -rf src/*", "sed -i s/a/b/ src/a.py", "sed -i '/agent/d' src/a.py",
            "mv src/a.py src/b.py", "echo x > agent-notes.md", "touch agentx", "mkdir -p .agent-state/tasks",
            "echo x > .agent-state/tasks/plan.md", "rm .agent-state/tasks/plan.md", "echo x > /tmp/agent/x",
            "cd /tmp && rm -rf agent", "cd /tmp && echo x > agent/new", "cd $SOMEWHERE && rm -rf agent",
            "(cd /tmp && rm -rf agent); ls agent", "cat <<EOF\nrm agent/checks.toml\n> agent/x\nEOF\nls",
            "# rm agent/checks.toml", "ls # > agent/x", "echo $((1 > 0))", "[ 1 -gt 0 ] && echo yes",
            "rm -rf .claude/worktrees/w1", "touch .claude/worktrees/w1/src/a.py", "echo x > .claude/worktrees/w1/a",
            "find . -name '*.pyc' -delete", "find agent -name '*.toml'", "awk '$1 > 2' agent/checks.toml",
            "chmod -R u+w .", "echo don't", "for f in agent/*; do cat $f; done", "tar czf /tmp/a.tgz agent",
            "gh pr view 3 --json files", "python3 -c 'print(open(\"agent/checks.toml\").read())'", "", "   ",
            "xargs grep x < agent/checks.toml", "jq . package.json > /tmp/x && mv /tmp/x package.json",
        ):
            with self.subTest(command):
                self.assertEqual(self.before(command), {})

    def test_words_that_only_look_like_a_write(self):
        for command in (
            "perl -MFile::Spec -e 'print 1' agent/checks.toml", "ruby -Ilib -e 'puts 1' agent/checks.toml",
            "cd /tmp && rm -rf $PWD/agent",
            # As agents write commit messages. Neither ) nor quotes in there end anything.
            "git commit -m \"$(cat <<'EOF'\n1) Rename \"x\"\n2) \"y\"; rm agent/checks.toml\nEOF\n)\"",
        ):
            with self.subTest(command):
                self.assertEqual(self.before(command), {})
        self.assertTrue(self.refused("cd agent && rm $PWD/checks.toml"))
        self.assertTrue(self.refused("perl -i.bak -pe 1 agent/checks.toml"))

    def test_long_text_in_quotes_is_read_quickly(self):
        begin = time.monotonic()
        actions = shellguard.read('echo "' + "a > b\n" * 200_000 + '" && git push', self.root)
        self.assertEqual((len(actions.pushes), actions.writes), (1, []))
        self.assertLess(time.monotonic() - begin, 5)  # about 0.02; it was 10 and more

    def test_folder_of_the_command(self):
        (self.root / "agent/kit").mkdir()
        self.assertTrue(self.refused("rm ../checks.toml", cwd=self.root / "agent/kit"))
        self.assertTrue(self.refused("rm -rf *", cwd=self.root / "agent"))
        self.assertFalse(self.refused("rm -rf agent", cwd=self.root / "src"))
        self.assertFalse(self.refused("rm -rf agent", cwd=self.root.parent))

    def test_powershell(self):
        for command in ("Set-Content -Path agent/checks.toml -Value x", "'x' | Out-File agent\\new", "echo x > agent\\new",
                        "Remove-Item -Recurse agent", "Copy-Item src\\a.py agent\\checks.toml"):
            with self.subTest(command):
                self.assertTrue(self.refused(command, tool="PowerShell"))
        for command in ("Get-Content agent\\checks.toml", "Set-Content -Path x -Value agent/checks.toml"):
            with self.subTest(command):
                self.assertFalse(self.refused(command, tool="PowerShell"))

    def test_odd_input_ends(self):
        for command in ("echo 'open", 'echo "open', "echo $(open", "cat <<EOF", "a" * 100_000, "$(" * 3000, "\0", "`", "<", ">",
                        "(((", ")))", "cd", "cd -", "\\", "git", "git -C", "gh", "cp", "find", "sed -i", "rm --", "bash -c",
                        "echo {a,b}/" * 200, "rm /**/**/**/x"):
            with self.subTest(command[:20]):
                self.before(command)

    def test_a_broken_guard_lets_commands_run(self):
        with mock.patch.object(shellguard, "read", side_effect=RuntimeError("boom")):
            self.assertIn("boom", self.before("ls")["systemMessage"])



class Files(Repo):
    """Before and after a command. These are hidden from the reader of the text."""

    WRITE = "python3 -c \"import pathlib; pathlib.Path('agent/'+'rule.txt').write_text('two')\""

    def test_a_change_is_told_and_blocks_one_stop(self):
        told = self.run_command(self.WRITE)
        self.assertIn(f"in {self.root}: agent/rule.txt", told)
        self.assertIn("cannot see who changed them", told)
        self.assertEqual(self.run_command("true", call="c2"), "")  # not again
        self.assertIn("agent/rule.txt", self.stop()["reason"])
        released = self.stop(active=True)
        self.assertNotIn("decision", released)
        self.assertIn("agent/rule.txt", released["systemMessage"])
        self.assertIn("agent/rule.txt", self.state("UNVERIFIED-s.txt").read_text(encoding="utf-8"))
        self.assertEqual(self.stop(), {})  # people know
        self.assertEqual(self.run_command("true", call="c3"), "")

    def test_people_are_told_also_after_failing_checks(self):
        text = (self.root / "agent/checks.toml").read_text(encoding="utf-8")
        self.write("agent/checks.toml", text.replace("rounds = 1", "rounds = 2"))
        self.run_command("true", call="c0")
        self.write("agent/extra", "by a person")
        self.run_command(self.WRITE + "; touch bad")
        reason = self.stop()["reason"]
        self.assertIn("round 1 of 2", reason)
        self.assertIn("agent/rule.txt", reason)
        self.assertNotIn("agent/rule.txt", self.stop(active=True)["reason"])  # said once
        message = self.stop(active=True)["systemMessage"]
        for part in ("still not passing", "agent/rule.txt", "agent/extra changed"):
            self.assertIn(part, message)

    def test_a_repaired_change_is_forgotten(self):
        self.assertTrue(self.run_command(self.WRITE))
        self.assertEqual(self.run_command("git restore agent/rule.txt", call="c2"), "")
        self.assertEqual(self.stop(), {})

    def test_a_new_file_may_be_removed_again(self):
        self.assertIn("agent/new", self.run_command("cd agent; python3 -c \"open('new', 'w')\""))
        self.assertTrue(self.refused("rm agent/rule.txt", call="c2"))
        self.assertEqual(self.run_command("rm agent/new", call="c3"), "")
        self.assertEqual(self.stop(), {})

    def test_a_new_folder_may_be_removed_again(self):
        self.assertTrue(self.run_command("cd agent; python3 -c \"import os; os.mkdir('n'); open('n/a', 'w'); open('n/b', 'w')\""))
        self.assertTrue(self.refused("rm -rf agent", call="c2"))
        self.assertEqual(self.run_command("rm -rf agent/n", call="c3"), "")
        self.assertEqual(self.stop(), {})

    def test_an_agent_that_does_not_say_that_it_was_sent_back(self):
        self.run_command(self.WRITE)
        reply = json.loads(run_main(["stop", "--agent", "claude"], {"session_id": "s", "cwd": str(self.root)})[1])
        self.assertNotIn("decision", reply)  # it would go on for ever
        self.assertIn("agent/rule.txt", reply["systemMessage"])

    def test_a_push_does_not_make_a_change_come_from_elsewhere(self):
        remote = self.root.parent / "remote"
        self.git("init", "-q", "--bare", str(remote))
        self.git("remote", "add", "origin", str(remote))
        self.git("push", "-qu", "origin", "main")
        self.assertIn("agent/rule.txt", self.run_command(self.WRITE + " && git commit -qam x && git push -q"))
        self.assertEqual(self.run_command("git pull -q", call="c2"), "")
        self.assertIn("agent/rule.txt", self.stop()["reason"])

    def test_a_pull_request_of_a_fork(self):
        other = self.root.parent / "other"
        self.git("clone", "-q", str(self.root), str(other), cwd=self.root.parent)
        (other / "agent/extra").write_text("x\n", encoding="utf-8")
        self.commit("fork", cwd=other)
        self.git("update-ref", "refs/pull/5/head", "HEAD", cwd=other)
        self.git("reset", "-q", "--hard", "HEAD~1", cwd=other)
        self.assertEqual(self.run_command(f"git fetch -q {other} refs/pull/5/head:pr5 && git checkout -q pr5"), "")
        self.assertTrue((self.root / "agent/extra").exists())

    def test_many_old_versions_at_once(self):
        names = [f"agent/many/{number}" for number in range(25)]
        for text in ("old", "new", "newest"):
            for name in names:
                self.write(name, f"{text} {name}\n")
            self.commit(text)
        self.git("reflog", "expire", "--expire=now", "--all")  # no name leads to them
        with mock.patch.object(shellguard, "_git", wraps=shellguard._git) as git:
            self.assertEqual(self.run_command("git checkout -q HEAD~2 -- agent/many"), "")
            searches = [call for call in git.call_args_list if call.args[1] == "log"]
            self.assertLessEqual(len(searches), 1)  # each can read the whole history

    def test_a_change_that_was_told_is_not_looked_up_for_each_command(self):
        self.run_command(self.WRITE)
        with mock.patch.object(shellguard, "explained", wraps=shellguard.explained) as explained:
            self.assertEqual(self.run_command("true", call="c2"), "")
            explained.assert_not_called()

    def test_fewer_protected_paths(self):
        self.run_command("true")
        self.git("checkout", "-qb", "other")
        text = (self.root / "agent/checks.toml").read_text(encoding="utf-8")
        self.write("agent/checks.toml", text.replace("[settings]\n", '[settings]\nprotected_paths = ["agent/checks.toml"]\n'))
        self.commit("fewer")
        self.git("checkout", "-q", "main")
        self.write("src/b.py", "b\n")
        self.commit("more")
        self.assertEqual(self.run_command("git merge -q -m m other", call="c2"), "")

    def test_patterns_in_a_large_repository(self):
        files = {"src/a.lock", "z/b/c.lock", "agent/rule.txt", "x[1]/y.lock"}
        for name in {*files, *(f"src/{number}.py" for number in range(20))}:
            self.write(name, "")
        for entries in (["agent/rule.txt", "**/*.lock"], ["agent/rule.txt", "**/*.loc[k]"]):
            asked = []
            def protected(name):
                asked.append(name)
                return hook.is_protected(name, entries)
            with self.subTest(entries), mock.patch.object(shellguard, "MAX_FILES", 5):
                self.assertEqual(set(shellguard.protected_files(self.root, entries, protected)), files)
            if entries[1].endswith("k"):
                self.assertLess(len(asked), 10)  # git leaves out the rest

    def test_old_state_is_cleared(self):
        self.state("").mkdir(parents=True)
        for name, days in (("old.shell.json", 30), ("recent.shell.json", 1), ("old.unverified.json", 30)):
            self.state(name).write_text("[]", encoding="utf-8")
            when = time.time() - days * 86400
            os.utime(self.state(name), (when, when))
        self.before()
        self.assertEqual({path.name for path in self.state("").glob("*.json")},
                         {"s.shell.json", "recent.shell.json", "old.unverified.json"})

    def test_a_failed_command_counts_too(self):
        self.before()
        self.write("agent/rule.txt", "two\n")
        reply = self.after(name="PostToolUseFailure")
        self.assertEqual(reply["hookSpecificOutput"]["hookEventName"], "PostToolUseFailure")
        self.assertIn("agent/rule.txt", self.told(reply))

    def test_a_missing_answer_is_made_up_for_at_the_stop(self):
        self.before()  # interrupted: there is no call after it
        self.write("agent/rule.txt", "two\n")
        self.assertIn("agent/rule.txt", self.stop()["reason"])

    def test_a_commit_in_the_same_command_does_not_hide_it(self):
        self.assertIn("agent/rule.txt", self.run_command(self.WRITE + " && git commit -qam x"))
        self.assertEqual(self.run_command("git commit -q --allow-empty -m y", call="c2"), "")
        self.assertIn("agent/rule.txt", self.stop()["reason"])

    def test_a_change_by_a_person_in_between_is_only_mentioned(self):
        self.run_command("true")
        self.write("agent/rule.txt", "by a person\n")
        self.assertEqual(self.run_command("true", call="c2"), "")
        reply = self.stop()
        self.assertNotIn("decision", reply)
        self.assertIn("agent/rule.txt changed", reply["systemMessage"])
        self.assertEqual(self.stop(), {})

    def test_changes_from_history_are_fine(self):
        self.git("checkout", "-qb", "other")
        self.write("agent/rule.txt", "other\n")
        self.write("agent/extra", "x\n")
        self.git("rm", "-q", "--cached", ".gitignore")
        self.commit("rules of another branch")
        self.write("agent/rule.txt", "later\n")
        self.commit("later")
        self.git("checkout", "-q", "main")
        for number, command in enumerate((
            "git checkout -q other", "git checkout -q HEAD~1", "git checkout -q main", "git merge -q --no-ff -m m other",
            "git reset -q --hard HEAD~1", "git checkout -q other~1 -- agent/rule.txt", "git checkout -q HEAD -- agent",
            "git checkout -q main && git reset -q --hard && git clean -fdq", "echo x > src/new && git add src && git commit -qm n",
            "git rebase -q other", "git switch -q --detach main",
        )):
            with self.subTest(command):
                self.assertEqual(self.run_command(command, call=f"c{number}"), "")
        self.assertEqual(self.stop(), {})

    def test_a_pull_is_fine(self):
        upstream = self.root.parent / "upstream"
        self.git("clone", "-q", str(self.root), str(upstream), cwd=self.root.parent)
        self.git("remote", "add", "origin", str(upstream))
        self.git("fetch", "-q", "origin")
        self.git("branch", "-q", "-u", "origin/main")
        (upstream / "agent/rule.txt").write_text("upstream\n", encoding="utf-8")
        (upstream / "agent/more").mkdir()
        for number in range(30):
            (upstream / f"agent/more/{number}").write_text(f"{number}\n", encoding="utf-8")
        self.commit("new rules", cwd=upstream)
        self.write("src/b.py", "b\n")
        self.commit("local work")
        self.assertEqual(self.run_command("git pull -q --no-rebase --no-edit"), "")
        self.assertTrue((self.root / "agent/more/29").exists())
        self.git("rm", "-qr", "agent/more", cwd=upstream)
        self.commit("fewer rules", cwd=upstream)
        self.assertEqual(self.run_command("git pull -q --rebase", call="c2"), "")
        self.assertFalse((self.root / "agent/more/29").exists())

    def test_an_old_version_in_a_fresh_clone(self):
        for text in ("two\n", "three\n"):
            self.write("agent/rule.txt", text)
            self.commit(text)
        clone = self.root.parent / "clone"
        self.git("clone", "-q", str(self.root), str(clone), cwd=self.root.parent)
        self.root = clone  # where no other name leads to the first commit
        with mock.patch.object(hook, "ROOT", clone):
            self.assertEqual(self.run_command("git checkout -q HEAD~2 -- agent/rule.txt"), "")
        self.assertEqual((clone / "agent/rule.txt").read_text(encoding="utf-8"), "one\n")

    def test_a_stash_is_fine(self):
        self.write("agent/rule.txt", "a person is at work\n")
        self.assertEqual(self.run_command("git stash -q"), "")
        self.assertEqual(self.run_command("git stash pop -q", call="c2"), "")

    def test_commands_side_by_side(self):
        self.before(call="slow")
        self.before(call="writer")
        self.write("agent/rule.txt", "two\n")
        self.assertEqual(self.before(call="third"), {})
        self.assertIn("agent/rule.txt", self.told(self.after(call="writer")))
        self.assertEqual(self.after(call="slow"), {})  # told already
        self.assertEqual(self.after(call="third"), {})
        self.assertIn("agent/rule.txt", self.stop()["reason"])

    def test_calls_at_the_same_moment_keep_the_state_whole(self):
        def work(number):
            for turn in range(4):
                with hook._watch("s", ["agent/"]) as watch:
                    watch.before(f"{number}-{turn}", [self.root], False, False, {})
        threads = [threading.Thread(target=work, args=(n,)) for n in range(5)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        state = json.loads(self.state("s.shell.json").read_text(encoding="utf-8"))
        self.assertEqual(len(state["open"]), 20)

    def test_a_lock_file_left_behind_is_reused(self):
        self.state("").mkdir(parents=True)
        lock = self.state("s.shell.json.lock")
        lock.touch()
        before = lock.stat()
        self.assertTrue(self.run_command(self.WRITE))
        self.assertTrue(os.path.samestat(before, lock.stat()))

    @unittest.skipIf(os.name == "nt", "fcntl")
    def test_a_folder_that_cannot_lock_is_still_guarded(self):
        import fcntl

        self.git("worktree", "add", "-q", "-b", "topic", str(self.root.parent / "w"))
        with mock.patch.object(fcntl, "flock", side_effect=OSError(errno.ENOLCK, "No locks available")):
            self.assertIn("agent/rule.txt", self.run_command(self.WRITE))
            self.assertIn("agent/rule.txt", self.stop()["reason"])
            self.assertNotIn("decision", self.stop(active=True))

    def test_background_commands_are_looked_at_later(self):
        for more, command in (({"run_in_background": True}, "sleep 1"), ({}, "sleep 1 &")):
            with self.subTest(command):
                self.before(command, call="bg", **more)
                self.assertEqual(self.after(command, call="bg", **more), {})
                self.write("agent/rule.txt", command)
                self.assertIn("agent/rule.txt", self.stop()["reason"])
                self.stop(active=True)

    def test_settings_that_switch_hooks_off(self):
        self.before()
        self.write(".claude/settings.local.json", '{"permissions": {"allow": ["Bash(ls)"]}}')  # a person said yes
        self.assertEqual(self.after(), {})
        self.before(call="c2")
        self.write(".claude/settings.local.json", '{"disableAllHooks": true}')
        self.assertIn("settings.local.json", self.told(self.after(call="c2")))

    def test_without_git(self):
        import shutil
        shutil.rmtree(self.root / ".git")
        self.assertIn("agent/rule.txt", self.run_command(self.WRITE))

    def test_other_paths_are_not_watched(self):
        self.assertEqual(self.run_command("echo x > src/a.py; mkdir -p .agent-state/tasks; touch .agent-state/tasks/x"), "")

    def test_patterns_and_worktrees(self):
        self.write("agent/checks.toml", (self.root / "agent/checks.toml").read_text(encoding="utf-8").replace(
            "[settings]\n", '[settings]\nprotected_paths = ["agent/", "**/*.lock"]\n'))
        self.commit("patterns")
        inner = self.root / ".claude/worktrees/w"
        self.git("worktree", "add", "-q", "-b", "w", str(inner))
        self.assertIn("src/x.lock", self.run_command("python3 -c \"open('src/x.lock', 'w')\""))
        told = self.run_command(self.WRITE, call="c2", cwd=inner)
        self.assertIn(f"in {inner}: agent/rule.txt", told)

    def test_a_broken_state_file_is_replaced(self):
        for damage in ("", "[]", '{"roots": 1, "open": []}'):
            with self.subTest(damage):
                self.state("").mkdir(parents=True, exist_ok=True)
                self.state("s.shell.json").write_text(damage, encoding="utf-8")
                self.assertEqual(self.run_command("true"), "")

    def test_no_rounds_means_no_block(self):
        text = (self.root / "agent/checks.toml").read_text(encoding="utf-8")
        self.write("agent/checks.toml", text.replace("rounds = 1", "rounds = 0"))
        self.run_command(self.WRITE)
        self.assertIn("agent/rule.txt", self.stop()["systemMessage"])

    def test_it_is_fast(self):
        for number in range(400):
            self.write(f"agent/many/{number}.md", f"{number}\n" * 50)
        self.commit("many")
        begin = time.monotonic()
        self.before()
        self.after()
        self.assertLess(time.monotonic() - begin, 5)  # about 0.2 on an idle machine


class Evidence(Repo):
    def runs(self):
        import check
        return mock.patch.object(check, "run_tier", wraps=check.run_tier)

    def test_first_shell_commit_is_compared_with_the_original_local_base(self):
        command = json.dumps([sys.executable, str(KIT / "cli.py"), "tamper"])
        self.write("agent/checks.toml", '[settings]\nbase_ref = "main"\n[[check]]\nname = "tamper"\n'
                   f'tier = "fast"\nrun = {command}\n')
        self.write("tests/test_add.py", "def test_add(): assert 1 + 1 == 2\n")
        self.commit("original tests")
        self.run_command("git rm -q tests/test_add.py && git commit -qm change")
        self.run_command("git status", call="c2")  # must not move the remembered base
        self.assertIn("test-file-deleted", self.stop()["reason"])

    def test_a_record_written_by_something_else_is_checked_again(self):
        self.assertEqual(self.stop(), {})
        path = self.root / ".agent-state/evidence/latest-fast.json"
        forged = json.loads(path.read_text(encoding="utf-8"))
        self.write("bad", "")
        import fingerprint
        forged["tree"] = fingerprint.tree_hash(self.root)
        self.before("python3 forge.py")
        path.write_text(json.dumps(forged), encoding="utf-8")
        self.assertEqual(self.after("python3 forge.py"), {})
        self.assertEqual(self.stop()["decision"], "block")

    def test_the_record_of_the_stop_hook_is_used_after_a_background_command(self):
        self.run_command("true &")
        self.assertEqual(self.stop(), {})
        self.assertEqual(self.run_command("true", call="c2"), "")
        with self.runs() as run:
            self.assertEqual(self.stop(), {})
            run.assert_not_called()

    def test_the_record_of_a_check_is_used(self):
        command = f"{sys.executable} agent/kit/cli.py check --tier fast"
        self.before(command)
        self.before("sleep 1", call="c2")
        import check
        check.run_tier(self.root, "fast")
        self.after("sleep 1", call="c2")
        self.after(command)
        with self.runs() as run:
            self.assertEqual(self.stop(), {})
            run.assert_not_called()


class Push(Repo):
    PUSHES = ("git push", "git -C . push origin HEAD", "git commit -m x && git push -u origin main", "gh pr create --fill",
              "gh pr merge 3 --auto", "gh pr ready", "gh -R a/b pr create", "bash -c 'git push'",
              "git commit -m \"$(cat <<'EOF'\nIt's done\nEOF\n)\" && git push", "git commit -m $'It\\'s' && git push",
              "env -u GH_TOKEN gh pr create --fill")

    def release(self):
        self.write("bad", "")
        self.assertEqual(self.stop()["decision"], "block")
        self.assertIn("UNVERIFIED", self.stop(active=True)["systemMessage"])

    def test_unverified_work_is_not_pushed(self):
        for command in self.PUSHES:
            self.assertEqual(self.before(command), {}, command)
        self.release()
        for session in ("s", "another"):
            for command in self.PUSHES:
                with self.subTest(command, session=session):
                    self.assertIn("UNVERIFIED", self.refused(command, session=session))
            for command in ("git commit -am wip", "git push --dry-run", "git stash push", "gh pr view", "echo git push",
                            "git log --grep push", "git fetch"):
                self.assertEqual(self.before(command, session=session), {}, command)
        self.write("more", "")  # other files, but still no pass
        self.assertTrue(self.refused("git push"))
        (self.root / "bad").unlink()
        import check
        check.run_tier(self.root, "fast")
        self.assertEqual(self.before("git push"), {})
        self.write("bad", "")  # verified once is enough until the next stop
        self.assertEqual(self.before("git push"), {})

    def test_a_pass_at_a_stop_lifts_it(self):
        self.release()
        (self.root / "bad").unlink()
        self.assertEqual(self.stop(), {})
        self.assertEqual(self.before("git push"), {})

    def test_disabled_checks_hold_pushes_until_a_pass_is_recorded(self):
        config = (self.root / "agent/checks.toml").read_text(encoding="utf-8")
        self.write("agent/checks.toml", '[settings]\nbase_ref = "main"\n')
        self.commit("no fast checks")
        self.assertIn("no checks are enabled", self.stop()["systemMessage"])
        self.assertIn("UNVERIFIED", self.refused("git push"))
        self.assertIn("UNVERIFIED", self.refused("gh pr create", session="another"))
        self.write("agent/checks.toml", config)
        self.assertIn("UNVERIFIED", self.refused("git push"))
        self.assertEqual(self.stop(), {})
        self.assertEqual(self.before("git push"), {})

    def test_another_worktree(self):
        tree = self.root.parent / "w"
        self.git("worktree", "add", "-q", "-b", "topic", str(tree))
        self.release()
        self.assertEqual(self.before("git push origin topic", cwd=tree), {})
        self.assertEqual(self.before(f"cd {tree} && git push"), {})
        self.assertIn(str(self.root), self.refused("git push origin main", cwd=tree))
        self.assertIn(str(self.root), self.refused("git push --all", cwd=tree))
        self.assertTrue(self.refused(f"cd {self.root} && git push", cwd=tree))


class ShellWork(Repo):
    """The stop hook also checks where a command changed something."""

    def setUp(self):
        super().setUp()
        self.tree = self.root.parent / "w"
        self.git("worktree", "add", "-q", "-b", "topic", str(self.tree))

    def test_work_in_a_named_worktree_is_checked(self):
        for number, command in enumerate((f"touch {self.tree}/bad", "cd ../w && touch bad", "touch ../w/bad")):
            with self.subTest(command):
                self.assertEqual(self.run_command(command, call=f"c{number}"), "")
                self.assertIn(f"In the worktree {self.tree}", self.stop()["reason"])
                (self.tree / "bad").unlink()
                self.assertEqual(self.stop(active=True), {})

    def test_a_worktree_made_and_changed_by_one_command_is_checked(self):
        self.git("worktree", "remove", "--force", str(self.tree))  # only the main one is known
        self.assertEqual(self.run_command("git worktree add -q ../w topic", call="c1"), "")
        self.assertEqual(self.stop(), {})  # nothing was done there yet
        self.git("worktree", "remove", "--force", str(self.tree))
        self.assertEqual(self.run_command("git worktree add -q ../w topic; touch ../w/bad", call="c2"), "")
        self.assertIn(f"In the worktree {self.tree}", self.stop()["reason"])

    def test_first_command_preserves_the_named_worktrees_own_base(self):
        import fingerprint

        path = self.tree / "agent/checks.toml"
        path.write_text(path.read_text(encoding="utf-8").replace('"main"', '"topic"'), encoding="utf-8")
        self.commit("local topic base", cwd=self.tree)
        initial = self.git("rev-parse", "HEAD", cwd=self.tree)
        self.run_command("cd ../w && echo edit >> src/a.py && git commit -qam changed")
        self.assertIn(initial, fingerprint.comparison_bases(self.tree, "topic"))

    def test_interrupted_command_still_checks_the_named_worktree(self):
        self.before("cd ../w && touch bad")
        (self.tree / "bad").touch()
        self.assertIn(str(self.tree), self.stop()["reason"])

    def test_background_write_after_the_command_or_the_turn_is_checked(self):
        command = "cd ../w && touch bad"
        self.before(command, run_in_background=True)
        self.after(command, run_in_background=True)
        self.assertEqual(self.stop(), {})  # the job is still running
        (self.tree / "bad").touch()
        self.assertIn(str(self.tree), self.stop()["reason"])
        (self.tree / "bad").unlink()
        self.assertEqual(self.stop(active=True), {})
        self.assertEqual(self.stop(), {})
        self.assertNotIn(str(self.tree), hook._read_workplaces("s"))

    def test_shell_combines_rules_and_watches_a_named_worktree(self):
        config = self.tree / "agent/checks.toml"
        config.write_text(config.read_text(encoding="utf-8").replace(
            '[settings]', '[settings]\nprotected_paths = ["review/"]\nacceptance_paths = ["tests/acceptance/**"]'),
            encoding="utf-8")
        self.commit("protect acceptance tests", cwd=self.tree)
        self.assertTrue(self.refused("touch agent/rule.txt", cwd=self.tree))
        self.assertTrue(self.refused("cd ../w && touch review/new"))
        self.assertTrue(self.refused("touch ../w/tests/acceptance/test_login.py"))
        self.assertEqual(self.run_command("mkdir review && touch review/new"), "")
        self.before("cd ../w && python3 generate.py", call="c2")
        (self.tree / "tests/acceptance").mkdir(parents=True)
        (self.tree / "tests/acceptance/test_login.py").touch()
        self.assertIn("tests/acceptance/test_login.py", self.told(self.after(call="c2")))
        self.assertIn("tests/acceptance/test_login.py", self.stop()["reason"])

    def test_a_harness_in_a_subfolder(self):
        self.write("sub/agent/x", "")
        self.write("sub/src", "one")
        before = shellguard.tree_state(self.root / "sub")
        self.write("sub/src", "two!")
        self.assertNotEqual(shellguard.tree_state(self.root / "sub"), before)

    def test_reading_there_is_not_work(self):
        (self.tree / "bad").touch()  # someone else's
        self.run_command(f"cat {self.tree}/src/a.py; cd ../w && git status")
        self.assertEqual(self.stop(), {})

    def test_creating_ignored_state_is_not_work(self):
        before = shellguard.tree_state(self.tree)
        (self.tree / ".agent-state").mkdir()
        self.assertEqual(shellguard.tree_state(self.tree), before)

    def test_work_where_the_agent_was(self):
        self.run_command("touch bad", cwd=self.tree)
        self.assertIn(str(self.tree), self.stop(cwd=self.root)["reason"])

    def test_a_subagents_own_worktree_is_left_out(self):
        own = self.root / ".claude/worktrees/agent-1"
        self.git("worktree", "add", "-q", "-b", "c", str(own))
        payload = {"session_id": "s", "cwd": str(own), "tool_name": "Bash", "tool_use_id": "1", "agent_id": "x",
                   "tool_input": {"command": "touch bad"}}
        run_main(["shell-before", "--agent", "claude"], payload)
        (own / "bad").touch()
        run_main(["shell-after", "--agent", "claude"], payload)
        self.assertEqual(self.stop(), {})


if __name__ == "__main__":
    unittest.main()
