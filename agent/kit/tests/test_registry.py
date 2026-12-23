import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import registry
from util import HarnessError, glob_match, matches_any

GOOD = '[[check]]\nname = "lint"\ntier = "fast"\nrun = "true"\n'


class ParseTests(unittest.TestCase):
    def rejects(self, text, *parts):
        with self.assertRaises(HarnessError) as caught:
            registry.parse(text)
        for part in parts:
            self.assertIn(part, str(caught.exception))

    def test_defaults(self):
        reg = registry.parse(GOOD)
        check = reg.checks[0]
        self.assertEqual((check.fix, check.blocking, check.enabled), ("", True, True))
        self.assertEqual((check.paths, check.timeout_seconds), ([], None))
        s = reg.settings
        self.assertEqual((s.max_hook_rounds, s.fast_timeout_seconds), (3, 120))
        self.assertEqual((s.check_timeout_seconds, s.base_ref), (600, "origin/main"))
        self.assertEqual(s.fingerprint_exclude, [])
        self.assertIn("agent/", s.protected_paths)
        self.assertIn("tests/**", s.test_globs)

    def test_all_fields(self):
        reg = registry.parse(
            'version = 1\n[settings]\nmax_hook_rounds = 5\nbase_ref = "main"\n'
            'fingerprint_exclude = ["gen/**"]\n'
            '[[check]]\nname = "a-1"\ntier = "full"\nrun = ["x", ""]\nfix = "f"\n'
            'blocking = false\nenabled = false\npaths = ["src/**"]\ntimeout_seconds = 1.5\n'
        )
        self.assertEqual(reg.settings.max_hook_rounds, 5)
        self.assertEqual(reg.settings.fingerprint_exclude, ["gen/**"])
        self.assertEqual(
            reg.checks[0],
            registry.Check("a-1", "full", ["x", ""], "f", False, False, ["src/**"], 1.5),
        )

    def test_unknown_keys(self):
        self.rejects(GOOD + "blockng = false\n", "lint", "blockng")
        self.rejects("[settings]\nmax_round = 1\n", "settings", "max_round")
        self.rejects("[[checks]]\n", "checks")

    def test_duplicate_name(self):
        self.rejects(GOOD + GOOD, "lint", "duplicate")

    def test_bad_tier(self):
        self.rejects(GOOD.replace("fast", "quick"), "lint", "tier", "quick")
        self.rejects(GOOD.replace('"fast"', '["fast"]'), "lint", "tier")

    def test_missing_fields(self):
        for key in ("name", "tier", "run"):
            text = "\n".join(line for line in GOOD.splitlines() if not line.startswith(key))
            with self.subTest(key):
                self.rejects(text, key, "missing")

    def test_wrong_types(self):
        for line in (
            'blocking = "false"', "enabled = 1", 'paths = "src/**"', "paths = [1]", "fix = 3",
            "timeout_seconds = true", "timeout_seconds = 0", "timeout_seconds = inf",
            'timeout_seconds = "9"',
        ):
            with self.subTest(line):
                self.rejects(GOOD + line + "\n", "lint", line.split()[0])
        for run in ('""', '"  "', "[]", '[""]', "[1]", "3"):
            with self.subTest(run):
                self.rejects(GOOD.replace('"true"', run), "lint", "run")
        for line in ("max_hook_rounds = true", "max_hook_rounds = -1", 'base_ref = ""',
                     'base_ref = "--output=x"', "fast_timeout_seconds = nan", 'test_globs = "x"'):
            with self.subTest(line):
                self.rejects("[settings]\n" + line + "\n", line.split()[0])
        self.rejects(GOOD.replace("lint", "Not Kebab"), "name")
        self.rejects("[check]\n", "[[check]]")

    def test_rewrites_are_globs(self):
        self.assertEqual(registry.parse(GOOD + 'rewrites = ["gen/**"]\n').checks[0].rewrites, ["gen/**"])
        self.rejects(GOOD + 'rewrites = ["./gen"]\n', "lint", "rewrites", "./gen")
        self.rejects(GOOD + 'rewrites = "gen/**"\n', "lint", "rewrites")

    def test_globs_that_could_never_match(self):
        for glob in ("'src\\**'", "'/src/**'", "'./src/**'", "''"):
            with self.subTest(glob):
                self.rejects(GOOD + f"paths = [{glob}]\n", "lint", "paths")

    def test_globs_that_match_nothing_or_too_little(self):
        for glob in (".", "../src", "src//**", "src/./**", "src/../src/**", " src/**", "src/** ", "src//"):
            with self.subTest(glob):
                self.rejects(GOOD + f"paths = ['{glob}']\n", "lint", "paths", repr(glob), "matches nothing")
        for glob in ("**.py", "src/**.py", "src**/a", "***"):
            with self.subTest(glob):
                self.rejects(GOOD + f"paths = ['{glob}']\n", "lint", "paths", glob, "'src/**/*.py'")
        self.rejects("[settings]\ndocs_follow = ['src/**.py -> a.md']\n", "docs_follow")
        good = ["**", "src/", "src/**", "**/*.py", "a/**/b", ".github/", "a..b", "my file.txt"]
        self.assertEqual(registry.parse(GOOD + f"paths = {good}\n").checks[0].paths, good)

    def test_glob_syntax_that_is_not_supported(self):
        for glob in ("src/*.{ts,tsx}", "!src/**", "a}"):
            with self.subTest(glob):
                self.rejects(GOOD + f"paths = ['{glob}']\n", "lint", "paths", glob, "not supported")
                for key in ("test_globs", "protected_paths", "fingerprint_exclude"):
                    self.rejects(f"[settings]\n{key} = ['{glob}']\n", key)

    def test_settings_for_people_and_own_tests(self):
        s = registry.parse("").settings
        self.assertEqual((s.hook_failure, s.test_definitions, s.assertion_patterns), ("block", [], []))
        self.assertEqual((s.test_command, s.acceptance_paths, s.approvers), ("", [], []))
        s = registry.parse(
            "[settings]\nhook_failure = 'allow'\ntest_definitions = ['my_test!\\((\\w+)']\n"
            "assertion_patterns = ['\\bverify\\(']\ntest_command = 'pytest {files}'\n"
            "acceptance_paths = ['acceptance/**']\napprovers = ['octo-cat', 'jo_acme']\n").settings
        self.assertEqual((s.hook_failure, s.test_command), ("allow", "pytest {files}"))
        self.assertEqual((s.acceptance_paths, s.approvers), (["acceptance/**"], ["octo-cat", "jo_acme"]))
        self.assertEqual((s.test_definitions, s.assertion_patterns), ([r"my_test!\((\w+)"], [r"\bverify\("]))
        for line, part in (
            ("hook_failure = 'open'", '"block" or "allow"'), ("hook_failure = true", '"block" or "allow"'),
            ("test_definitions = 'x'", "list"), ("test_definitions = ['a(']", "not a regular expression"),
            ("test_definitions = ['abc']", "exactly 1 group"), ("test_definitions = ['(a)(b)']", "exactly 1 group"),
            ("assertion_patterns = ['a*']", "matches empty text"), ("assertion_patterns = ['']", "non-empty"),
            ("test_command = ['pytest']", "as a string"), ("acceptance_paths = ['/x']", "forward slashes"),
            ("approvers = ['@me']", "without '@'"), ("approvers = 'me'", "without '@'"),
            ("approvers = ['org/team']", "without '@'"), ("approvers = ['']", "without '@'"),
        ):
            with self.subTest(line):
                self.rejects(f"[settings]\n{line}\n", line.split()[0], part)

    def test_version(self):
        self.rejects("version = 2\n", "version")
        self.rejects("version = true\n", "version")

    def test_for_tier_order(self):
        def check(name, tier, extra=""):
            return f'[[check]]\nname = "{name}"\ntier = "{tier}"\nrun = "x"\n{extra}'

        reg = registry.parse(
            check("z", "full") + check("b", "fast") + check("off", "fast", "enabled = false\n")
            + check("a", "fast") + check("c", "full")
        )
        self.assertEqual([c.name for c in reg.for_tier("fast")], ["b", "a"])
        self.assertEqual([c.name for c in reg.for_tier("full")], ["b", "a", "z", "c"])
        with self.assertRaises(HarnessError):
            reg.for_tier("medium")


class LoadTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "agent").mkdir()
        self.file = self.root / "agent" / "checks.toml"

    def test_byte_order_mark_and_crlf(self):
        self.file.write_bytes(b"\xef\xbb\xbf" + GOOD.replace("\n", "\r\n").encode())
        self.assertEqual(registry.load(self.root).checks[0].name, "lint")

    def test_acceptance_paths_are_protected(self):
        self.file.write_text("[settings]\nprotected_paths = ['agent/', 'acceptance/']\n"
                             "acceptance_paths = ['acceptance/', 'e2e/**']\n", encoding="utf-8")
        self.assertEqual(registry.load(self.root).settings.protected_paths, ["agent/", "acceptance/", "e2e/**"])

    def test_unreadable(self):
        for content in (None, b"not toml", b"\xff\xfe"):
            if content is not None:
                self.file.write_bytes(content)
            with self.subTest(content), self.assertRaises(HarnessError):
                registry.load(self.root)


class GlobTests(unittest.TestCase):
    def test_globs(self):
        cases = [
            ("tests/a/b.py", "tests/**", True), ("tests", "tests/**", False),
            ("mytests/a.py", "tests/**", False), ("test_a.py", "**/test_*.py", True),
            ("x/y/test_a.py", "**/test_*.py", True), ("x/a.py", "*.py", False),
            ("a.py", "*.py", True), ("a/x/y/b.rs", "a/**/b.rs", True), ("a/b.rs", "a/**/b.rs", True),
            ("agent/kit/x.py", "agent/", True), ("agentx", "agent/", False),
            ("aXrs", "a.rs", False), ("a1", "a[0-9]", True), ("ax", "a[!0-9]", True),
            ("a/", "a[!0-9]", False), ("a[1", "a[1", True), ("ab", "a?", True), ("a/b", "a?b", False),
            ("a]", "a[]]", True), ("Src/a", "src/**", False),
        ]
        for path, pattern, expected in cases:
            with self.subTest(path=path, pattern=pattern):
                self.assertEqual(glob_match(path, pattern), expected)
        self.assertTrue(matches_any("b", ["a", "b"]))
        self.assertFalse(matches_any("b", []))

    def test_bare_folder_name_covers_the_folder(self):
        for path, expected in (("src", True), ("src/a/b", True), ("srcs/a", False), ("x/src/a", False)):
            with self.subTest(path):
                self.assertEqual(matches_any(path, ["src"]), expected)
        self.assertFalse(matches_any("src/a/b", ["src/*"]))
        self.assertFalse(glob_match("src/a", "src"))  # only for patterns from the settings

    def test_unknown_files_below_a_folder(self):
        cases = [
            ("lib/", "lib/**", True), ("lib/", "lib/", True), ("lib/", "lib/*.py", True),
            ("lib/", "**/*.py", True), ("a/lib/", "a/*/x", True), ("lib/", "lib", False),
            ("lib/", "*.py", False), ("lib/", "libs/**", False), ("a/lib/", "a/*", False),
        ]
        for path, pattern, expected in cases:
            with self.subTest(path=path, pattern=pattern):
                self.assertEqual(glob_match(path, pattern), expected)


if __name__ == "__main__":
    unittest.main()
