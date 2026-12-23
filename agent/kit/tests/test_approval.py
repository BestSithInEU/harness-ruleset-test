"""approval: protected files need a review of exactly this commit. With a GitHub on localhost."""

import contextlib
import hashlib
import io
import json
import os
import sys
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))

import approval  # noqa: E402  # needs the path set above
from test_fingerprint import make_repo  # noqa: E402

TOKEN = "t0ken"
HEAD, OLD_HEAD = "a" * 40, "b" * 40
QUEUE_BASE, QUEUE_HEAD = "d" * 40, "e" * 40
FILES = {"agent/checks.toml": "rules", "src/a.py": "1", "src/deep/b.py": "2", "ruff.toml": "x"}


def sha(value):
    return hashlib.sha1(json.dumps(value, sort_keys=True).encode()).hexdigest()


class FakeGitHub:
    """Holds branches, commits and reviews, and answers as the REST API does."""

    def __init__(self):
        self.commits = {"main": FILES, HEAD: FILES, QUEUE_BASE: FILES, QUEUE_HEAD: FILES}  # branch or commit -> path -> content
        self.author = "agent-bot"
        self.reviews, self.failures = [], []
        self.recursive_limit = 1000
        self.asked, self.tokens = [], set()
        self.trees = {}

    def tree(self, files):
        nested = {}
        for path, content in files.items():
            folder, _, rest = path.partition("/")
            if rest:
                nested.setdefault(folder, {})[rest] = content
            else:
                nested[folder] = content
        entries = [{"path": name, "type": "tree", "mode": "040000", "sha": self.tree(value)} if isinstance(value, dict)
                   else {"path": name, "type": "blob", "mode": "100644", "sha": sha(value)}
                   for name, value in nested.items()]
        name = sha(entries)
        self.trees[name] = (entries, files)
        return name

    def answer(self, path, query):
        kind, _, rest = path.removeprefix("/repos/o/r/").partition("/")
        if kind == "compare":
            base, _, head = rest.partition("...")
            assert head in self.commits and base in self.commits
            return {"merge_base_commit": {"sha": "c" * 40, "commit": {"tree": {"sha": self.tree(self.commits[base])}}}}
        if path.startswith("/repos/o/r/git/commits/"):
            return {"tree": {"sha": self.tree(self.commits[path.rsplit("/", 1)[1]])}}
        if path.startswith("/repos/o/r/git/trees/"):
            entries, files = self.trees[path.rsplit("/", 1)[1]]
            if "recursive" not in query:
                return {"tree": entries, "truncated": False}
            flat = [{"path": name, "type": "blob", "mode": "100644", "sha": sha(value)} for name, value in files.items()]
            flat.append({"path": "src", "type": "tree", "mode": "040000", "sha": sha(files)})
            return {"tree": flat[:self.recursive_limit], "truncated": len(flat) > self.recursive_limit}
        if path == "/repos/o/r/pulls/7":
            return {"number": 7, "user": {"login": self.author}, "head": {"sha": HEAD}}
        if path == "/repos/o/r/pulls/7/reviews":
            size, page = int(query["per_page"]), int(query["page"])
            return self.reviews[size * (page - 1):size * page]
        return None


def review(login: str | None = "Boss", state="APPROVED", commit=HEAD):
    return {"user": login and {"login": login}, "state": state, "commit_id": commit}


class ApprovalTests(unittest.TestCase):
    def setUp(self):
        self.github = github = FakeGitHub()

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                url = urllib.parse.urlsplit(self.path)
                github.asked.append(url.path)
                github.tokens.add(self.headers.get("Authorization"))
                failure = github.failures.pop(0) if github.failures else None
                reply = github.answer(urllib.parse.unquote(url.path), dict(urllib.parse.parse_qsl(url.query)))
                status = failure if isinstance(failure, int) else 200 if reply is not None else 404
                self.send_response(status)
                if status == 302:
                    self.send_header("Location", f"http://localhost:{server.server_port}/elsewhere")
                self.end_headers()
                self.wfile.write(failure if isinstance(failure, bytes) else json.dumps(reply).encode())

            def log_message(self, format, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}"
        self.settings(approvers=["Boss", "Second"])

    def settings(self, **settings):
        text = "".join(f"{key} = {json.dumps(value)}\n" for key, value in settings.items())
        self.root = make_repo(self, "[settings]\n" + text, init=False)

    def change(self, files=None, gone=()):
        merged = {**FILES, **(files or {})}
        self.github.commits[HEAD] = {name: content for name, content in merged.items() if name not in gone}

    def run_main(self, event=None, base="main", env=()):
        event = event or {"repository": {"default_branch": "main"},
                          "pull_request": {"number": 7, "head": {"sha": HEAD}, "base": {"ref": base}}}
        path = self.root / "event.json"
        path.write_text(json.dumps(event), encoding="utf-8")
        variables = {"GITHUB_EVENT_PATH": str(path), "GITHUB_API_URL": self.url, "GITHUB_REPOSITORY": "o/r",
                     "GITHUB_TOKEN": TOKEN, "no_proxy": "*", **dict(env)}
        with mock.patch.dict(os.environ, variables), mock.patch.object(approval, "ROOT", self.root), \
                mock.patch.object(approval.time, "sleep"), \
                contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(out):
            code = approval.main([])
        self.out = out.getvalue()
        return code

    def test_ordinary_changes_need_no_approval(self):
        self.change({"src/a.py": "2", "src/new.py": "", ".github/ISSUE_TEMPLATE/agent-task.md": "x"})
        self.assertEqual(self.run_main(), 0)
        self.settings()  # nobody in approvers
        self.assertEqual(self.run_main(), 0)
        self.assertEqual(self.github.tokens, {f"Bearer {TOKEN}"})

    def test_a_protected_file_needs_an_approval_of_this_commit(self):
        self.change({"agent/checks.toml": "weaker"})
        for reviews, expected in (
                ([], 1), ([review()], 0), ([review("bOSS")], 0), ([review("stranger")], 1),
                ([review(None)], 1),                                                     # a deleted account
                ([review(commit=OLD_HEAD)], 1),                                          # a push came after it
                ([review(commit=OLD_HEAD), review()], 0),
                ([review(state="COMMENTED")], 1), ([review(), review(state="COMMENTED")], 0),
                ([review(state="DISMISSED")], 1),
                ([review(), review(state="CHANGES_REQUESTED")], 1),
                ([review(state="CHANGES_REQUESTED"), review()], 0),
                ([review(), review("Second", "CHANGES_REQUESTED")], 1),
                ([review(), review("stranger", "CHANGES_REQUESTED")], 0)):
            with self.subTest(reviews=reviews):
                self.github.reviews = reviews
                self.assertEqual(self.run_main(), expected, self.out)
        self.github.reviews = []
        self.run_main()
        for text in ("'agent/checks.toml'", "Boss, Second", HEAD[:12], "Re-run failed jobs"):
            self.assertIn(text, self.out)

    def test_nobody_approves_their_own_change(self):
        self.change({"agent/checks.toml": "weaker"})
        self.github.reviews = [review()]
        self.github.author = "boss"
        self.assertEqual(self.run_main(), 1)

    def test_no_approvers_explains_what_to_do(self):
        self.settings()
        self.change({"agent/checks.toml": "weaker"})
        self.github.reviews = [review()]
        self.assertEqual(self.run_main(), 1)
        self.assertIn('approvers = ["login"]', self.out)

    def test_which_files_count(self):
        self.github.reviews = []
        for files, gone in (({}, ["agent/checks.toml"]), ({"src/moved.toml": "rules"}, ["agent/checks.toml"]),
                            ({"agent/new.toml": "x"}, ["src/a.py"]), ({".github/workflows/x.yml": ""}, ()),
                            ({"CODEOWNERS": ""}, ()), ({".github/CODEOWNERS": ""}, ()), ({"Agent/x": ""}, ()),
                            ({".github/ruleset-solo.json": ""}, ())):
            with self.subTest(files=files, gone=gone):
                self.change(files, gone)
                self.assertEqual(self.run_main(), 1)
        self.settings(approvers=["Boss"], protected_paths=["**/ruff.toml"], acceptance_paths=["acceptance/"])
        for name in ("ruff.toml", "src/ruff.toml", "acceptance/a.py", "agent/checks.toml"):
            with self.subTest(name):
                self.change({name: "new"})
                self.assertEqual(self.run_main(), 1)

    def test_a_very_large_change_is_seen_whole(self):
        # GitHub lists 3,000 files of a pull request at most; the trees have no such limit.
        many = {f"src/gen/{number}.py": "" for number in range(4000)}
        self.change({**many, "agent/checks.toml": "weaker"})
        for limit in (10_000, 1000):  # the second: too many for one answer, so folder by folder
            self.github.recursive_limit = limit
            self.assertEqual(self.run_main(), 1)
            self.assertIn("'agent/checks.toml'", self.out)
        self.change(many)
        self.assertEqual(self.run_main(), 0)

    def test_walking_folders_finds_the_same_files(self):
        self.change({"src": "a file now", "ruff.toml/x": "a folder now", "new/a/b": "1"},
                    ["src/a.py", "src/deep/b.py", "ruff.toml"])
        github = approval.GitHub(self.url, "o/r", TOKEN)
        found = []
        for limit in (1000, 0):
            self.github.recursive_limit = limit
            found.append(approval.changed_files(github, "main", HEAD))
        self.assertEqual(found[0], found[1])
        self.assertEqual(found[0], {"src", "src/a.py", "src/deep/b.py", "ruff.toml", "ruff.toml/x", "new/a/b"})

    def test_reviews_on_later_pages_count(self):
        self.change({"agent/checks.toml": "weaker"})
        self.github.reviews = [review("stranger", "COMMENTED")] * 100 + [review()]
        self.assertEqual(self.run_main(), 0)
        self.github.reviews += [review("stranger", "COMMENTED")] * 150 + [review(state="CHANGES_REQUESTED")]
        self.assertEqual(self.run_main(), 1)

    def test_another_base_branch_does_not_hide_a_change(self):
        # The check belongs to the commit, so it must hold for the default branch as well.
        self.change({"agent/checks.toml": "weaker"})
        self.github.commits["feature/x"] = self.github.commits[HEAD]
        self.assertEqual(self.run_main(base="feature/x"), 1)
        self.assertIn("/repos/o/r/compare/feature/x..." + HEAD, self.github.asked)

    def test_a_link_in_the_place_of_a_protected_folder(self):
        self.settings(approvers=["Boss"], protected_paths=["**/.cargo/", ".config/nextest.toml"])
        for name in (".cargo", "crates/a/.cargo", ".config", ".Config"):
            with self.subTest(name):
                self.change({name: "elsewhere", "elsewhere/nextest.toml": "x"})
                self.assertEqual(self.run_main(), 1)
        self.change({".configs": "", "src/.config": "", "lib": "elsewhere"})
        self.assertEqual(self.run_main(), 0)

    def test_the_merge_queue_judges_what_will_be_merged(self):
        # A branch that is not up to date can have two merge-bases. Compared with the one that
        # GitHub shows, it changes nothing here, but its merge takes a rule back.
        self.github.commits.update({QUEUE_BASE: {**FILES, "agent/checks.toml": "stricter"}, QUEUE_HEAD: FILES})
        event = {"repository": {"default_branch": "main"}, "merge_group": {
            "head_ref": f"refs/heads/gh-readonly-queue/main/pr-7-{QUEUE_BASE}",
            "base_sha": QUEUE_BASE, "head_sha": QUEUE_HEAD}}
        self.assertEqual(self.run_main(event), 1)
        self.github.reviews = [review()]
        self.assertEqual(self.run_main(event), 0)

    def test_merge_queue(self):
        self.change({"agent/checks.toml": "weaker"})
        event = {"repository": {"default_branch": "main"}, "merge_group": {
            "head_ref": f"refs/heads/gh-readonly-queue/main/pr-7-{QUEUE_BASE}",
            "base_sha": QUEUE_BASE, "head_sha": QUEUE_HEAD}}
        self.assertEqual(self.run_main(event), 1)
        self.github.reviews = [review()]
        self.assertEqual(self.run_main(event), 0)
        event["merge_group"]["head_ref"] = "refs/heads/other"
        self.assertEqual(self.run_main(event), 3)

    def test_every_error_is_a_failure(self):
        self.change({"src/a.py": "2"})
        for failures in ([401], [403], [404], [302], [500, 502, 503], [b"no json"] * 3, [b"[]"], [b"{}"], [b"null"],
                         [200, b'{"tree": {"sha": "../../x"}}']):
            with self.subTest(failures=failures):
                self.github.failures = list(failures)
                self.assertEqual(self.run_main(), 3)
        self.assertNotIn("/elsewhere", self.github.asked)
        self.github.failures = [500, 502]  # a short outage is not one
        self.assertEqual(self.run_main(), 0)
        for env in ({"GITHUB_EVENT_PATH": ""}, {"GITHUB_REPOSITORY": ""}, {"GITHUB_API_URL": "http://127.0.0.1:1"}):
            with self.subTest(env=env):
                self.assertEqual(self.run_main(env=env), 3)
        self.assertEqual(self.run_main({"repository": {"default_branch": "main"}}), 3)
        (self.root / "agent/checks.toml").write_text("nonsense = 1\n", encoding="utf-8")
        self.assertEqual(self.run_main(), 3)

    def test_file_names_cannot_command_the_runner(self):
        self.change({"agent/x\n::add-mask::y": "", "agent/##[group]": ""})
        self.assertEqual(self.run_main(), 1)
        self.assertNotIn("\n::add-mask", self.out)
        self.assertNotIn("##[", self.out)


if __name__ == "__main__":
    unittest.main()
