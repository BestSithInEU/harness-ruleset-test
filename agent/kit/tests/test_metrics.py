import contextlib
import io
import json
import subprocess
import sys
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import metrics  # noqa: E402  # needs the path set above

NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)


def pr(number, title="Add thing", created="2026-10-01T00:00:00Z", merged: str | None = "2026-10-02T00:00:00Z",
       body="", login="alice", labels=()):
    return {
        "number": number, "title": title, "body": body, "createdAt": created, "mergedAt": merged,
        "url": f"https://github.com/o/r/pull/{number}", "author": {"login": login},
        "labels": [{"name": name} for name in labels],
    }


class ComputeTests(unittest.TestCase):
    def follow_ups(self, *prs, **kwargs):
        return metrics.compute(list(prs), NOW, **kwargs)["follow_up_prs"]

    def test_empty_list_gives_no_shares(self):
        result = metrics.compute([], NOW)
        self.assertEqual(result["merged"], 0)
        for key in ("median_hours_to_merge", "follow_up_share", "agent_share"):
            self.assertIsNone(result[key])
        self.assertIn("n/a", metrics.render(result, 90))

    def test_canned_json_end_to_end(self):
        canned = json.dumps([
            pr(1, "Add login"),
            pr(2, 'Revert "Add login"', "2026-10-03T00:00:00Z", "2026-10-03T06:00:00Z"),
            pr(3, "Add search", "2026-10-01T00:00:00Z", "2026-10-04T00:00:00Z", login="app/claude"),
            pr(4, "Update docs", "2026-11-28T00:00:00Z", "2026-11-28T12:00:00Z"),
        ])
        result = metrics.compute(metrics.parse_prs(canned), NOW)
        self.assertEqual(result["merged"], 4)
        self.assertEqual(result["median_hours_to_merge"], 18.0)  # 6, 12, 24, 72
        self.assertEqual(result["follow_up_eligible"], 3)  # number 4 is too recent
        self.assertEqual(result["follow_up_prs"], [1])
        self.assertAlmostEqual(result["follow_up_share"], 1 / 3)
        self.assertEqual(result["agent_share"], 0.25)
        text = metrics.render(result, 90)
        self.assertIn("18.0 hours", text)
        self.assertIn("33% (1 of 3 old enough to judge): #1", text)
        self.assertIn("25% (1 of 4)", text)

    def test_unmerged_prs_are_ignored(self):
        self.assertEqual(metrics.compute([pr(1, merged=None)], NOW)["merged"], 0)

    def test_fix_must_point_at_the_pr(self):
        later = {"created": "2026-10-03T00:00:00Z", "merged": "2026-10-05T00:00:00Z"}
        self.assertEqual(self.follow_ups(pr(1), pr(2, "fix: typo", **later)), [])
        self.assertEqual(self.follow_ups(pr(1), pr(2, "fix: typo", body="Broken by #1.", **later)), [1])
        self.assertEqual(self.follow_ups(pr(1), pr(2, "fix: typo", body="See #12", **later)), [])
        url = "https://github.com/o/r/pull/1"
        self.assertEqual(self.follow_ups(pr(1), pr(2, "fix: x", body=url, **later)), [1])
        self.assertEqual(self.follow_ups(pr(1), pr(2, "fix: x", body=url + "2", **later)), [])

    def test_reference_to_another_repository_does_not_count(self):
        later = {"merged": "2026-10-05T00:00:00Z"}
        other = "https://github.com/other/lib/pull/1"
        for body in ("upstream/lib#1", "lib#1", f"- fix crash [#1]({other})", other,
                     f'<a href="{other}">#1</a>', f"([#1]({other} \"title\"))", "https://x.y/5#1"):
            with self.subTest(body=body):
                self.assertEqual(self.follow_ups(pr(1), pr(2, "fix(deps): x", body=body, **later)), [])
        own = "https://github.com/o/r/pull/1"
        for body in ("Reverts o/r#1", "Reverts O/R#1", f"[#1]({own})", f"[this]({own}/files)", "(#1)",
                     f"[#7]({other}) and #1", "https://github.com/o/r/issues/1"):
            with self.subTest(body=body):
                self.assertEqual(self.follow_ups(pr(1), pr(2, "fix: x", body=body, **later)), [1])

    def test_a_revert_counts_for_one_of_several_with_the_same_title(self):
        first = pr(1, "Update dependencies")
        second = pr(2, "Update dependencies", merged="2026-10-05T00:00:00Z")
        for body, expected in (("", [2]), ("Reverts o/r#2", [2]), ("Reverts o/r#1\r\n\nSee #2.", [1]),
                               ("Unlike #1, this broke the build.", [1, 2]), ("Reverts other/lib#9", [2])):
            with self.subTest(body):
                later = pr(3, 'Revert "Update dependencies"', merged="2026-10-06T00:00:00Z", body=body)
                self.assertEqual(self.follow_ups(first, second, later), expected)

    def test_large_body_is_read_quickly(self):
        for text in ("[a](", "<a href='x'>", "[", "o/r"):
            begin = time.perf_counter()
            metrics.refers_to(pr(2, body=text * 20_000), pr(1))
            self.assertLess(time.perf_counter() - begin, 5, text)

    def test_reference_without_fix_title_or_label_does_not_count(self):
        later = {"merged": "2026-10-05T00:00:00Z", "body": "Builds on #1"}
        self.assertEqual(self.follow_ups(pr(1), pr(2, "Add page two", **later)), [])
        self.assertEqual(self.follow_ups(pr(1), pr(2, "Prefix routes", **later)), [])
        self.assertEqual(self.follow_ups(pr(1), pr(2, "Handle null", labels=["Bug"], **later)), [1])

    def test_window_edges(self):
        inside = pr(2, "fix: x", merged="2026-10-16T00:00:00Z", body="#1")
        outside = pr(2, "fix: x", merged="2026-10-16T00:00:01Z", body="#1")
        self.assertEqual(self.follow_ups(pr(1), inside), [1])
        self.assertEqual(self.follow_ups(pr(1), outside), [])
        self.assertEqual(self.follow_ups(pr(1), outside, window_days=15), [1])

    def test_earlier_fix_does_not_count(self):
        earlier = pr(2, "fix: x", merged="2026-10-01T12:00:00Z", body="#1")
        self.assertEqual(self.follow_ups(pr(1), earlier), [])

    def test_agent_identity(self):
        self.assertTrue(metrics.is_agent(pr(1, login="claude[bot]")))
        self.assertFalse(metrics.is_agent(pr(1, login="claude")))
        self.assertTrue(metrics.is_agent(pr(1, labels=["Agent"])))
        self.assertTrue(metrics.is_agent(pr(1, login="our-bot"), logins=["Our-Bot"]))
        self.assertFalse(metrics.is_agent({"number": 1, "author": None, "labels": None}))

    def test_long_durations_are_shown_in_days(self):
        result = metrics.compute([pr(1, merged="2026-10-04T00:00:00Z")], NOW)
        self.assertIn("3.0 days", metrics.render(result, 90))


class MainTests(unittest.TestCase):
    def run_main(self, argv, **run):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(metrics.subprocess, "run", **run) as called, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = metrics.main(argv)
        return code, out.getvalue(), err.getvalue(), called

    @staticmethod
    def done(code=0, stdout="[]", stderr=""):
        return subprocess.CompletedProcess(["gh"], code, stdout, stderr)

    def test_missing_gh(self):
        code, _, err, _ = self.run_main([], side_effect=FileNotFoundError())
        self.assertEqual(code, 3)
        self.assertIn("not installed", err)

    def test_unauthenticated_gh(self):
        code, _, err, _ = self.run_main([], return_value=self.done(4, "", "run: gh auth login"))
        self.assertEqual(code, 3)
        self.assertIn("not signed in", err)

    def test_other_failures(self):
        failures = [
            {"return_value": self.done(1, "", "no git remotes found")},
            {"return_value": self.done(0, "not json")},
            {"return_value": self.done(0, "{}")},
            {"side_effect": subprocess.TimeoutExpired("gh", 120)},
        ]
        for failure in failures:
            with self.subTest(failure=failure):
                code, _, err, _ = self.run_main([], **failure)
                self.assertEqual(code, 3)
                self.assertTrue(err.startswith("metrics: "))

    def test_json_output_and_limit_warning(self):
        canned = self.done(stdout=json.dumps([pr(1)]))
        code, out, err, called = self.run_main(["--json", "--limit", "1"], return_value=canned)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["merged"], 1)
        self.assertIn("reached --limit 1", err)
        command = called.call_args.args[0]
        self.assertEqual(command[:3], ["gh", "pr", "list"])
        self.assertIn("mergedAt", command[-1])

    def test_search_cap_warning(self):
        canned = self.done(stdout=json.dumps([pr(n) for n in range(1, 1001)]))
        self.assertIn("at most 1000", self.run_main(["--limit", "5000"], return_value=canned)[2])
        self.assertIn("reached --limit 1000", self.run_main([], return_value=canned)[2])
        few = self.done(stdout=json.dumps([pr(1)]))
        self.assertEqual(self.run_main(["--limit", "5000"], return_value=few)[2], "")

    def test_bad_usage_returns_3(self):
        code, _, _, called = self.run_main(["--days", "0"])
        self.assertEqual(code, 3)
        called.assert_not_called()


if __name__ == "__main__":
    unittest.main()
