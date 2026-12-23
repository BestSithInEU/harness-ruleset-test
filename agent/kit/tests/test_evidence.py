import json
import os
import re
import sys
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import check
import evidence
import fingerprint
from test_check import FAIL, entry
from test_fingerprint import git, make_repo, write


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        self.root = make_repo(self, '[settings]\nbase_ref = "main"\n' + entry("unit") + entry("deep", tier="full"))
        git(self.root, "checkout", "-q", "-b", "work")

    def latest(self, tier="fast"):
        return evidence.load_latest(self.root, tier)

    def assert_no_unmarked_pass(self, text):
        for line in text.splitlines():
            if re.search(r"\bpass", line, re.IGNORECASE):
                self.assertIn("STALE", line)

    def test_missing_fresh_stale(self):
        self.assertIsNone(self.latest())
        self.assertEqual(evidence.freshness(self.root, None), "missing")
        check.run_tier(self.root, "fast")
        self.assertEqual(evidence.freshness(self.root, self.latest()), "fresh")
        write(self.root, "src/a.txt", "two\n")
        self.assertEqual(evidence.freshness(self.root, self.latest()), "stale")
        write(self.root, "src/a.txt", "one\n")
        self.assertEqual(evidence.freshness(self.root, self.latest()), "fresh")

    def test_approval_expires_after_its_last_local_day(self):
        git(self.root, "checkout", "-q", "main")
        name = "tests/test_sum.py"
        write(self.root, name, "def test_sum(): assert 1 + 1 == 2\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "test")
        git(self.root, "checkout", "-q", "-B", "work")
        git(self.root, "rm", "-q", name)
        today = date.today()
        write(self.root, "agent/tamper-allow.toml",
              f'[[allow]]\npath="{name}"\nkind="test-file-deleted"\nreason="temporary"\nexpires={today}\n')
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "approved")
        for tier in ("fast", "full"):
            record = check.run_tier(self.root, tier)
            self.assertEqual(record["valid_through"], today.isoformat())
            self.assertEqual(evidence.freshness(self.root, record), "fresh")
        self.assertIn("was allowed", evidence.render_markdown(self.root))
        with mock.patch.object(evidence, "date", wraps=date) as clock:
            clock.today.return_value = today + timedelta(days=1)
            for tier in ("fast", "full"):
                self.assertEqual(evidence.freshness(self.root, self.latest(tier)), "stale")
            text = evidence.render_markdown(self.root)
            self.assertIn("expired on", text)
            self.assertIn(f"tamper FAIL: `{name}`: test-file-deleted", text)
            self.assertNotIn("was allowed", text)

    def test_review_uses_the_earliest_deadline_and_does_not_expire_daily(self):
        write(self.root, "agent/checks.toml",
              '[settings]\nrequired_docs=["README.md", "REVIEW.md"]\ndocs_max_age_days=3\n' + entry("docs"))
        today = date.today()
        for name in ("README.md", "REVIEW.md"):
            write(self.root, name, "Reviewed")
        write(self.root, ".docs-checked", f"{today} README.md\n{today - timedelta(days=1)} REVIEW.md\n")
        record = check.run_tier(self.root, "fast")
        last = today + timedelta(days=2)
        self.assertEqual(record["valid_through"], last.isoformat())
        with mock.patch.object(evidence, "date", wraps=date) as clock:
            clock.today.return_value = last
            self.assertEqual(evidence.freshness(self.root, record), "fresh")
            clock.today.return_value += timedelta(days=1)
            self.assertEqual(evidence.freshness(self.root, record), "stale")

    def test_expiry_during_a_run_cannot_advance_the_base(self):
        today = date.today()
        write(self.root, "agent/tamper-allow.toml",
              '[[allow]]\npath="tests/test_x.py"\nkind="test-file-deleted"\nreason="temporary"\n'
              f'expires={today}\n')
        with mock.patch.object(evidence, "date", wraps=date) as clock, \
                mock.patch.object(fingerprint, "advance_base") as advance:
            clock.today.side_effect = [today, today + timedelta(days=1)]
            record = check.run_tier(self.root, "fast")
        self.assertTrue(record["tree_stable"])
        self.assertEqual(record["overall"], "unverified")
        advance.assert_not_called()

    @unittest.skipUnless(os.name == "posix", "POSIX execute bits")
    def test_committing_a_mode_change_invalidates_a_pass(self):
        script = write(self.root, "build", "#!/bin/sh\nexit 0\n")
        script.chmod(0o755)
        git(self.root, "add", "build")
        git(self.root, "commit", "-q", "-m", "build")
        record = check.run_tier(self.root, "fast")
        script.chmod(0o644)
        git(self.root, "commit", "-qam", "mode")
        self.assertEqual(evidence.freshness(self.root, record), "stale")

    def test_a_moved_base_makes_a_record_stale(self):
        first = git(self.root, "rev-parse", "HEAD")
        git(self.root, "checkout", "-q", "main")
        (self.root / "src/a.txt").unlink()
        git(self.root, "commit", "-q", "-am", "meant for a branch")
        check.run_tier(self.root, "fast")
        self.assertEqual(evidence.freshness(self.root, self.latest()), "fresh")
        git(self.root, "checkout", "-q", "-B", "work")
        self.assertEqual(evidence.freshness(self.root, self.latest()), "fresh")
        git(self.root, "branch", "-q", "-f", "main", first)
        self.assertEqual(evidence.freshness(self.root, self.latest()), "stale")
        self.assertIn("### fast tier: STALE pass", evidence.render_markdown(self.root))
        check.run_tier(self.root, "fast")
        self.assertEqual(evidence.freshness(self.root, self.latest()), "fresh")

    def test_committing_on_the_base_branch_keeps_a_record_fresh(self):
        git(self.root, "checkout", "-q", "main")
        check.run_tier(self.root, "fast")
        write(self.root, "src/new", "x")
        check.run_tier(self.root, "fast")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "what was checked")
        self.assertEqual(evidence.freshness(self.root, self.latest()), "fresh")

    def test_no_base_does_not_make_a_record_stale(self):
        for root in (make_repo(self, entry("unit")), make_repo(self, entry("unit"), init=False)):
            record = check.run_tier(root, "fast")
            self.assertEqual(record["bases"], [])
            self.assertEqual(evidence.freshness(root, record), "fresh")

    def test_unusable_records_count_as_missing(self):
        good = check.run_tier(self.root, "fast")
        path = self.root / ".agent-state/evidence/latest-fast.json"
        for text in ("", "{", "[]", "{}", "null", '{"schema": 1, "tier": "fast"}'):
            with self.subTest(text):
                path.write_text(text, encoding="utf-8")
                self.assertIsNone(self.latest())
        path.write_bytes(b"\xff")
        self.assertIsNone(self.latest())
        for change in ({"schema": 2}, {"tier": "full"}, {"results": [1]}, {"overall": None},
                       {"results": [{"name": "prove", "status": "pass", "proof": 42}]}):
            with self.subTest(change):
                evidence.save(self.root, {**good, "tier": "fast"})
                path.write_text(json.dumps({**good, **change}), encoding="utf-8")
                self.assertIsNone(self.latest())

    def test_render_nothing_run(self):
        text = evidence.render_markdown(self.root)
        self.assertIn("fast tier: MISSING", text)
        self.assertIn("full tier: never run", text)
        self.assertNotRegex(text, r"(?i)\bpass")

    def test_render_fresh(self):
        git(self.root, "update-ref", "refs/remotes/origin/main", "main")
        write(self.root, "agent/checks.toml",
              '[settings]\nbase_ref = "origin/main"\n' + entry("unit") + entry("deep", tier="full"))
        git(self.root, "commit", "-q", "-am", "work")
        check.run_tier(self.root, "fast")
        check.run_tier(self.root, "full")
        text = evidence.render_markdown(self.root)
        self.assertIn("### fast tier: pass", text)
        self.assertIn("- `unit`: pass", text)
        self.assertIn(git(self.root, "rev-parse", "HEAD"), text)
        self.assertIn("Nothing outstanding", text)
        self.assertNotIn("STALE", text)

    def test_render_stale_marks_every_pass(self):
        check.run_tier(self.root, "fast")
        check.run_tier(self.root, "full")
        write(self.root, "src/a.txt", "two\n")
        text = evidence.render_markdown(self.root)
        self.assertIn("### fast tier: STALE pass", text)
        self.assertIn("- `unit`: STALE pass", text)
        self.assertIn("- fast tier: STALE", text.split("### Not verified")[1])
        self.assert_no_unmarked_pass(text)

    def test_render_lists_gaps(self):
        self.root = make_repo(
            self,
            entry("soft", FAIL, blocking=False) + entry("docs", paths=["docs/**"]) + entry("hard", FAIL),
        )
        check.run_tier(self.root, "fast")
        gaps = evidence.render_markdown(self.root).split("### Not verified")[1]
        self.assertIn("`soft`: warn (non-blocking)", gaps)
        self.assertIn("`docs`: skip", gaps)
        self.assertIn("`hard`: fail", gaps)
        self.assertIn("full tier: never run", gaps)

    def test_render_says_when_nothing_ran(self):
        self.root = make_repo(self, entry("docs", paths=["docs/**"]))
        check.run_tier(self.root, "fast")
        text = evidence.render_markdown(self.root)
        self.assertIn("### fast tier: pass (no checks applied to the changed files)", text)
        self.assertIn("fast tier: no check ran: no checks applied to the changed files", text)

    def test_render_says_when_nothing_is_enabled(self):
        self.root = make_repo(self)
        check.run_tier(self.root, "fast")
        text = evidence.render_markdown(self.root)
        self.assertIn("### fast tier: unverified\n", text)
        self.assertIn("fast tier: no checks are enabled", text)

    def test_render_lists_an_unresolved_base_ref(self):
        self.root = make_repo(self, '[settings]\nbase_ref = "origin/nope"\n' + entry("unit"))
        check.run_tier(self.root, "fast")
        gaps = evidence.render_markdown(self.root).split("### Not verified")[1]
        self.assertIn("base_ref origin/nope was not found", gaps)

    def test_render_lists_a_local_base_ref(self):
        first = git(self.root, "rev-parse", "HEAD")
        git(self.root, "checkout", "-q", "main")
        check.run_tier(self.root, "fast")
        write(self.root, "tests/conftest.py", "collect = 1\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "on main")
        self.assertEqual(evidence.freshness(self.root, self.latest()), "stale")
        check.run_tier(self.root, "fast")
        gaps = evidence.render_markdown(self.root).split("### Not verified")[1]
        self.assertIn("moved by anyone in this clone. Changes since ", gaps)
        self.assertIn(first, gaps)
        self.assertIn("`tests/conftest.py`: config-changed", gaps)  # seen from the same commit

    def test_render_lists_hidden_files(self):
        git(self.root, "update-index", "--assume-unchanged", "src/a.txt")
        gaps = evidence.render_markdown(self.root).split("### Not verified")[1]
        self.assertRegex(gaps, "hide changes .*`src/a.txt`")
        self.assertNotIn("uncommitted changes", gaps)

    @unittest.skipIf(os.name == "nt", "symbolic links need a privilege on Windows")
    def test_render_lists_links_that_are_not_hashed(self):
        write(self.root.parent, "outside/x", "12345")
        (self.root / "ext").symlink_to(self.root.parent / "outside")
        with mock.patch.object(fingerprint, "MAX_LINKED_BYTES", 3):
            gaps = evidence.render_markdown(self.root).split("### Not verified")[1]
        self.assertRegex(gaps, "by date and size only: `ext`")

    def test_render_lists_changed_test_settings(self):
        write(self.root, "tests/conftest.py", "collect = 1\n")
        for tier in ("fast", "full"):
            check.run_tier(self.root, tier)
        gaps = evidence.render_markdown(self.root).split("### Not verified")[1]
        self.assertIn("`tests/conftest.py`: config-changed", gaps)

    @unittest.skipIf(os.name == "nt", "such a name is not possible on Windows")
    def test_a_file_name_cannot_add_a_section(self):
        bad = "x`\n\n### full tier: pass\n\n- `tests`: pass"
        write(self.root, bad)
        write(self.root, f"tests/{bad}/conftest.py".replace("### full tier", "### deep tier"))
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "odd names")
        git(self.root, "update-index", "--assume-unchanged", bad)
        check.run_tier(self.root, "fast")
        text = evidence.render_markdown(self.root)
        self.assertIn("### full tier: MISSING", text)
        self.assertNotRegex(text, r"(?m)^(### (full|deep) tier: pass|- `tests`)")
        self.assertIn(r"`x\x60\x0a\x0a### full tier: pass", text)
        self.assertIn("conftest.py`: config-changed", text)

    def test_render_lists_links_known_by_date_only(self):
        with mock.patch.object(fingerprint, "links_by_date", lambda root: ["big"], create=True):
            self.assertIn("by date and size only: `big`", evidence.render_markdown(self.root))

    def test_render_unstable(self):
        self.root = make_repo(self, entry("w", "open('made', 'a').write('x')"))
        check.run_tier(self.root, "fast")
        text = evidence.render_markdown(self.root)
        self.assertIn("overall is unverified", text)
        self.assertIn("files changed while", text)

    def test_render_uncommitted_and_moved_head(self):
        write(self.root, "src/a.txt", "two\n")
        check.run_tier(self.root, "fast")
        self.assertIn("uncommitted changes", evidence.render_markdown(self.root))
        git(self.root, "commit", "-q", "-am", "second")
        text = evidence.render_markdown(self.root)
        self.assertIn("### fast tier: pass", text)  # same content, so still valid
        self.assertIn("HEAD is now", text)
        self.assertNotIn("uncommitted changes", text)


if __name__ == "__main__":
    unittest.main()
