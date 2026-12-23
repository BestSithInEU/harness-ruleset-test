"""Which changes to the settings of a test runner can keep existing tests from running."""

import sys
import tempfile
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))

import runnersettings  # noqa: E402

FILES = ["tests/test_a.py", "tests/unit/test_b.py", "tests/slow/test_c.py", "src/a.test.ts", "src/deep/b.spec.tsx", "e2e/c.spec.ts"]


def judge(versions, files=FILES, root=Path("nowhere"), moves=()):
    return runnersettings.deselecting(versions, files, root, moves)


def pytest_ini(options):
    return "[pytest]\n" + options + "\n"


def vitest(options):
    return ("import { defineConfig } from 'vitest/config';\nexport default defineConfig({\n  plugins: [a()],\n"
            "  optimizeDeps: { include: ['x'], exclude: ['src/**'] },\n  test: { globals: true, " + options + " },\n});\n")


def jest(options):
    return "module.exports = { preset: 'x', " + options + " };\n"


# file -> (settings before, changes that can leave tests out, changes that cannot)
CASES = {
    "pytest.ini": (pytest_ini("addopts = -q\ntestpaths = tests"), [
        pytest_ini("addopts = -q -k fast\ntestpaths = tests"), pytest_ini("addopts = -q -m 'not slow'\ntestpaths = tests"),
        pytest_ini("addopts = -q --deselect=tests/test_a.py::test_x"), pytest_ini("addopts = --ignore tests/slow"),
        pytest_ini("addopts = -q --lf"), pytest_ini("testpaths = tests/unit"), pytest_ini("python_files = check_*.py"),
        pytest_ini("norecursedirs = slow"), pytest_ini("python_classes = Check"), pytest_ini("python_functions = check_*"),
    ], [pytest_ini("addopts = -v --strict-markers\ntestpaths = tests docs"), pytest_ini("testpaths = ./tests/"), "", None,
        pytest_ini("python_files = test_*.py check_*.py"), pytest_ini("python_classes = Test* Check"),
        pytest_ini("python_functions = test_* should_*"), "not an ini file"]),
    "pyproject.toml": ('[tool.pytest.ini_options]\naddopts = "-q"\n', [
        '[tool.pytest.ini_options]\naddopts = ["-q", "-k", "fast"]\n', '[tool.pytest]\ntestpaths = ["tests/unit"]\n',
    ], ['[tool.pytest.ini_options]\naddopts = "-q -ra"\n', "", "not toml ["]),
    "setup.cfg": ("[metadata]\nname = a\n", ["[tool:pytest]\naddopts = -k fast\n"], ["[metadata]\nname = b\n[x]\naddopts = -k y\n"]),
    "tests/conftest.py": ("import pytest\n", [
        "def pytest_collection_modifyitems(items):\n    items[:] = items[:1]\n", "def pytest_ignore_collect(path): return True\n",
        "def pytest_sessionfinish(session):\n    session.exitstatus = 0\n", "def pytest_pyfunc_call(f): return True\n",
    ], ["def pytest_collection_modifyitems(items):\n    items.sort()\n", "# items[:] = []\n",
        "def pytest_sessionfinish(session, exitstatus):\n    assert exitstatus == 0\n"]),
    "vitest.config.ts": (vitest("exclude: ['dist']"), [
        vitest("exclude: ['dist', 'src/deep/**']"), vitest("exclude: [...configDefaults.exclude, '**/a.test.ts']"),
        vitest("include: ['src/*.test.ts']"), vitest("testNamePattern: 'fast'"), vitest("exclude: ['**/*.{spec,x}.?(c|m)[jt]s?(x)']"),
        vitest("dir: 'src'"),
    ], [vitest("exclude: ['dist', 'build/**']"), vitest("coverage: { exclude: ['src/**'] }"), vitest("retry: 2"),
        vitest("include: ['**/*.{test,spec}.?(c|m)[jt]s?(x)']"), vitest("include: patterns"), "export default {}\n",
        "export default defineConfig({ exclude: ['src/**'] })\n"]),
    "jest.config.js": (jest("testPathIgnorePatterns: ['/node_modules/']"), [
        jest("testPathIgnorePatterns: ['/node_modules/', '<rootDir>/e2e']"), jest("testRegex: '\\\\.test\\\\.ts$'"),
        jest("roots: ['<rootDir>/src']"), jest("testMatch: ['**/*.spec.ts']"),
        jest("projects: [{ testPathIgnorePatterns: ['src'] }]"),
    ], [jest("testRegex: '\\\\.(test|spec)\\\\.tsx?$'"), jest("roots: ['<rootDir>']"),
        jest("coveragePathIgnorePatterns: ['src']"), jest("testPathIgnorePatterns: ['<rootDir>/dist']")]),
    "playwright.config.ts": ("export default defineConfig({ testDir: './e2e' });\n", [
        "export default defineConfig({ testDir: './e2e', grep: /@smoke/ });\n",
        "export default defineConfig({ testDir: './e2e', testIgnore: '**/c.spec.ts' });\n",
        "export default defineConfig({ testDir: './other' });\n",
        "export default defineConfig({ projects: [{ testDir: './e2e', grepInvert: /slow/ }] });\n",
    ], ["export default defineConfig({ testDir: 'e2e', retries: 2 });\n",
        "export default defineConfig({ projects: [{ testDir: './e2e', use: { headless: true } }] });\n"]),
    ".mocharc.yml": ("spec: '**/*.ts'\n", ["spec: '**/*.ts'\ngrep: fast\n", "spec: 'src/**/*.ts'\n",
                                          "spec: '**/*.ts'\nignore:\n  - src/a.test.ts\n"], ["spec: '**/*.ts*'\ntimeout: 5\n"]),
    "package.json": ('{"scripts": {"test": "vitest run", "lint": "x"}}', [
        '{"scripts": {"test": "vitest run -t fast"}}', '{"scripts": {"test": "vitest run --exclude src"}}',
        '{"scripts": {"test": "vitest run || true"}}', '{"scripts": {"test": "echo ok"}}',
        '{"scripts": {"test": "vitest run"}, "jest": {"testPathIgnorePatterns": ["src"]}}',
    ], ['{"scripts": {"test": "vitest run --coverage"}}', '{"scripts": {"test": "vitest run", "test:slow": "vitest -t slow"}}',
        '{"scripts": {"test": "vitest run", "lint": "x || true"}}', '{"scripts": {"test": "nyc --exclude src -x a vitest run"}}',
        '{"scripts": {}}', "not json",
        '{"scripts": {"test": "vitest run"}, "jest": {"testPathIgnorePatterns": ["dist"]}}']),
    ".config/nextest.toml": ("[profile.default]\nretries = 1\n", ["[profile.default]\ndefault-filter = 'not test(slow)'\n"],
                             ["[profile.default]\nretries = 2\n"]),
    "ci.runsettings": ("<RunSettings></RunSettings>", [
        "<RunSettings><TestCaseFilter>Name!=A</TestCaseFilter></RunSettings>",
    ], ["<RunSettings><MaxCpuCount>1</MaxCpuCount></RunSettings>", "<RunSettings><!-- <TestCaseFilter>A</TestCaseFilter> --></RunSettings>"]),
    "A.csproj": ("<Project></Project>", ["<Project><IsTestProject>false</IsTestProject></Project>",
                                         '<Project><EnableDefaultCompileItems Condition="x">False</EnableDefaultCompileItems></Project>'],
                 ["<Project><IsTestProject>true</IsTestProject></Project>", '<Project><Compile Remove="obj/**" /></Project>']),
}


class Judge(unittest.TestCase):
    def test_every_kind_of_file(self):
        for path, (before, bad, good) in CASES.items():
            for text in bad:
                with self.subTest(path=path, text=text):
                    self.assertTrue(runnersettings.changed(path, before, text))
                    self.assertIn(path, judge({path: (before, text)}))
                    self.assertEqual(judge({path: (text, text)}), {})
            for text in good:
                with self.subTest(path=path, text=text):
                    self.assertEqual(judge({path: (before, text)}), {})

    def test_settings_moved_to_another_file(self):
        old, new = pytest_ini("addopts = -k fast\npython_files = check_*.py"), (
            '[tool.pytest.ini_options]\naddopts = "-k fast"\npython_files = "check_*.py"\n')
        files = ["tests/check_a.py"]
        self.assertEqual(judge({"pytest.ini": (old, None), "pyproject.toml": ("", new)}, files), {})
        self.assertIn("pyproject.toml", judge({"pytest.ini": (None, None), "pyproject.toml": ("", new)}, files))
        options = vitest("exclude: ['src/deep/**']")
        self.assertEqual(judge({"vite.config.ts": (options, vitest("")), "vitest.config.ts": (None, options)}), {})

    def test_pytest_compares_collected_names_including_methods(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = "test_orders.py"
            (root / path).write_text("def testSales(): pass\ndef test_order(): pass\n"
                                     "class TestOrders:\n    async def testOrder(self): pass\n", encoding="utf-8")
            for options, dropped in (("python_functions = test_* testO*", "testSales"),
                                     ("python_functions = test_* testS*", "TestOrders::testOrder"),
                                     ("python_classes = Test_*", "TestOrders::testOrder")):
                with self.subTest(options=options):
                    result = judge({"pytest.ini": (None, pytest_ini(options))}, [path], root)
                    self.assertIn(f"{path}::{dropped}", result["pytest.ini"])
                    self.assertEqual(judge({"pytest.ini": (pytest_ini(options), None)}, [path], root), {})
            for patterns in ("test_* test[A-Z]*", "test* check_*", "test should_*"):
                after = pytest_ini(f"python_functions = {patterns}")
                self.assertEqual(judge({"pytest.ini": (None, after)}, [path], root), {})

    def test_pytest_ignores_new_names_and_names_it_did_not_collect(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = "test_orders.py"
            versions: runnersettings.Versions = {"pytest.ini": (None, pytest_ini("python_functions = test_*"))}
            old = (b"def test_order():\n    def testInner(): pass\n"
                   b"@pytest.fixture()\ndef testFixture(): pass\n"
                   b"class Helper:\n    def testHelper(self): pass\n"
                   b"class TestUnittest(unittest.TestCase):\n    def testCase(self): pass\n")
            (root / path).write_bytes(old)
            self.assertEqual(judge(versions, [path], root), {})
            (root / path).write_bytes(old + b"def testNew(): pass\n")
            self.assertEqual(runnersettings.deselecting(versions, [path], root, old_files={path: old}), {})
            self.assertIn("testNew", judge(versions, [path], root)["pytest.ini"])

    def test_a_move_compares_original_and_destination_in_the_config_folder(self):
        for config, old, new, before, excluded, included in (
            ("web/pytest.ini", "web/tests/test_a.py", "web/slow/test_a.py", pytest_ini("testpaths = tests"),
             pytest_ini("testpaths = tests unit"), pytest_ini("testpaths = slow")),
            ("web/vite.config.ts", "web/tests/a.test.ts", "web/slow/a.test.ts", vitest("include: ['tests/**']"),
             vitest("include: ['tests/**', 'unit/**']"), vitest("include: ['slow/**']")),
        ):
            with self.subTest(config=config):
                moves = [(old, new)]
                result = judge({config: (before, excluded)}, [], moves=moves)
                self.assertIn(new.removeprefix("web/"), result[config])
                self.assertEqual(judge({config: (before, included)}, [], moves=moves), {})
                # A test outside the original selection did not lose coverage.
                self.assertEqual(judge({config: (included, excluded)}, [], moves=moves), {})

    def test_unchanged_settings_only_apply_within_their_project(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "web").mkdir()
            config = "web/pytest.ini"
            (root / config).write_text(pytest_ini("testpaths = tests"), encoding="utf-8")
            moves = [("tests/test_a.py", "other/test_a.py"), ("web/old/test_b.py", "web/other/test_b.py"),
                     ("web/tests/test_c.py", "web/other/test_c.py"), ("web/tests/test_d.py", "web/tests/sub/test_d.py")]
            result = runnersettings.uncollected_moves(root, moves, {config}, {})
            self.assertEqual(list(result), ["web/other/test_c.py"])
            self.assertIn(config, result["web/other/test_c.py"])

    def test_negated_vitest_globs_apply_only_to_their_project(self):
        files = ["src/a.test.ts", "src/b.integration.test.ts"]
        config = "vite.config.mts"
        before = vitest("include: ['src/**/*.test.ts']")
        for patterns in ("'src/**/*.test.ts', '!src/**/*.integration.test.ts'",
                         "'!src/**/*.integration.test.ts', 'src/**/*.test.ts'"):
            after = vitest(f"include: [{patterns}]")
            self.assertIn(files[1], judge({config: (before, after)}, files)[config])
            self.assertEqual(judge({config: (after, before)}, files), {})
            projects = vitest("projects: [{ test: { include: [" + patterns + "] } }, "
                              "{ test: { include: ['src/**/*.integration.test.ts'] } }]")
            self.assertEqual(judge({config: (before, projects)}, files), {})
        for patterns in ("'src/**/*.test.ts', '!src/**/*.browser.test.ts'", "'!(dist)/**/*.test.ts'"):
            self.assertEqual(judge({config: (before, vitest(f"include: [{patterns}]"))}, files), {})

    def test_one_more_vitest_project(self):
        project = "{ test: { include: ['src/*.test.ts'] } }"
        self.assertEqual(judge({"vitest.config.ts": (vitest("projects: ['a']"), vitest(f"projects: ['a', {project}]"))}), {})
        self.assertTrue(judge({"vitest.config.ts": (vitest(""), vitest(f"projects: [{project}]"))}))
        workspace = "export default defineWorkspace([%s])\n"
        self.assertEqual(judge({"vitest.workspace.js": (workspace % "'./vite.config.ts'", workspace % (
            "{ test: { root: './a', include: ['test/**/*.ts'] } }"))}), {})

    def test_helpers_and_tests_of_another_runner_may_be_left_out(self):
        with tempfile.TemporaryDirectory() as temp:
            files = {"tests/setup.ts": "export const x = all.find((it) => it.name);\n", "src/a.test.ts": "it('a', f);\n",
                     "e2e/b.spec.ts": "import { test } from '@playwright/test';\ntest('b', f);\n"}
            for name, text in files.items():
                (Path(temp) / name).parent.mkdir(exist_ok=True)
                (Path(temp) / name).write_text(text, encoding="utf-8")
            for options, found in (("include: ['src/**/*.test.ts']", False), ("exclude: ['e2e/**', 'tests/**']", False),
                                   ("include: ['lib/**']", True), ("exclude: ['src/**']", True)):
                self.assertEqual(bool(judge({"vitest.config.ts": (None, vitest(options))}, list(files), Path(temp))), found, options)
            text = "export default defineConfig({ testDir: '%s' });\n"
            self.assertTrue(judge({"playwright.config.ts": (text % "e2e", text % "x")}, list(files), Path(temp)))

    def test_settings_of_a_subfolder(self):
        self.assertEqual(judge({"web/pytest.ini": ("", pytest_ini("testpaths = unit"))}), {})
        files = ["web/unit/test_a.py", "web/x/test_b.py", "test_c.py"]
        self.assertIn("x/test_b.py", judge({"web/pytest.ini": ("", pytest_ini("testpaths = unit"))}, files)["web/pytest.ini"])

    def test_removed_compile_items(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "A/Sub").mkdir(parents=True)
            (root / "A/Sub/OrderTests.cs").write_text("[Fact]\npublic void A() {}", encoding="utf-8")
            (root / "A/Old.cs").write_text("class Old {}", encoding="utf-8")
            for pattern, found in (("Sub\\OrderTests.cs", True), ("**\\OrderTests.cs", True), ("Sub\\**", True), ("Old.cs", False),
                                   ("$(X)\\**", False), ("..\\B\\*.cs", False)):
                with self.subTest(pattern=pattern):
                    text = f'<Project><Compile Remove="{pattern}" /></Project>'
                    self.assertEqual("A/A.csproj" in judge({"A/A.csproj": ("<Project/>", text)}, root=root), found)


if __name__ == "__main__":
    unittest.main()
