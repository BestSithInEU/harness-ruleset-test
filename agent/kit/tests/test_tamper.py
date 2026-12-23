"""Tamper tests: patterns per language, then the command in a real git repo."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))

import fingerprint  # noqa: E402
import languages  # noqa: E402
import tamper  # noqa: E402

# language -> (file name, source with exactly two tests, same with one removed)
SOURCES = {
    "rust": ("src/lib.rs",
             "#[test]\nfn a() {}\n#[tokio::test(flavor = \"multi_thread\")]\nasync fn b() {}\n",
             "#[test]\nfn a() {}\n// #[test]\nfn b() {}\n"),
    "python": ("tests/test_a.py",
               "def test_a():\n    pass\nclass T:\n    async def test_b(self):\n        pass\n",
               "def test_a():\n    pass\n# def test_b(): pass\n"),
    "javascript/typescript": ("src/a.test.ts",
                              "it('a', () => { /re/.test('x'); await(1); });\ntest.each([1])('b', () => {});\n",
                              "it('a', () => { /re/.test('x'); await(1); });\n"),
    "csharp": ("Foo.Tests/FooTests.cs",
               "[Fact]\npublic void A() {}\n  [Trait(\"k\", \"v\")]\n  [Theory]\n  public void B() {}\n",
               "[Fact]\npublic void A() {}\n/* [Test]\n */ public void B() {}\n"),
}

SOURCES["tla+ model"] = ("specs/a/MCA.cfg", "SPECIFICATION Spec\nINVARIANT A\nPROPERTY B\n",
                         "SPECIFICATION Spec\nINVARIANT A\n\\* PROPERTY B\n(* INVARIANT C *)\n")

# language -> lines that must each count as one added skip marker
SKIPS = {
    "rust": ["#[ignore]", '#[ignore = "slow"]', "#[cfg_attr(windows, ignore)]",
             "#[should_panic]", '#[should_panic(expected = "x")]',
             "#[cfg(any())]", "#![cfg(any())]", "#[cfg( any( ) )]", "#[cfg(false)]"],
    "python": ["@pytest.mark.skip", "@pytest.mark.skipif(True, reason='x')",
               "pytestmark = pytest.mark.skip", "@unittest.skip('x')",
               "@unittest.skipIf(True, 'x')", "    pytest.skip('x')",
               "    self.skipTest('x')",
               "@pytest.mark.skipif(condition=True, reason='x')", "@unittest.skipUnless(False, 'x')",
               "@pytest.mark.xfail", "@pytest.mark.xfail(strict=False)", "    pytest.xfail('x')",
               "@mark.skip", "@mark.skip(reason='x')", "@mark.xfail",
               "np = pytest.importorskip('numpy')", "np = importorskip('numpy')",
               "__test__ = False", "    __test__: bool = False",
               "collect_ignore = ['test_a.py']", "collect_ignore_glob = ['*']",
               "@unittest.expectedFailure", "@expectedFailure", "    raise unittest.SkipTest('x')",
               "    raise SkipTest", "@pytest.mark.skipif(reason='x', condition=True)",
               "@unittest.skipIf(reason=f('x'), condition=True)", "@pytest.mark.parametrize('n', [])",
               "@pytest.mark.parametrize(['a', 'b'], ())", "@pytest.mark.parametrize('n', argvalues=[])",
               "from pytest import skip\ndef test_z():\n    skip('x')",
               "later = pytest.mark.skip(reason='x')\n@later\ndef test_z(): pass"],
    "javascript/typescript": ["it.skip('a', f);", "describe.only('a', f);",
                              "xit('a', f);", "xdescribe('a', f);", "test.skip.each([1])('a', f);",
                              "it.concurrent.skip('a', f);", "test.describe.only('a', f);",
                              "loginTest.skip('a', f);", "describe\n  .skip('a', f);",
                              "it.skip.each<{ n: number }>([1])('a', f);", "it.fails('a', f);",
                              "test.failing('a', f);", "it.skipIf(true)('a', f);",
                              "it.runIf(false)('a', f);", "it('a', { skip: true }, f);",
                              "test('a', { timeout: 5, skip: 'later' }, f);", "this.skip();",
                              "t.skip('later');", "fit('a', f);", "fit.each([1])('a', f);",
                              "fdescribe('a', f);", "test.fixme('b', f);", "test.fixme();", "test.fixme(true, 'x');",
                              "test.describe.fixme('a', f);", "describe.todo('a', f);", "test.fail();",
                              "xcontext('a', f);", "xspecify('b', f);", "it[\"skip\"]('b', f);", "describe['only']('b', f);"],
    "csharp": ['[Fact(Skip = "later")]', '[Theory(DisplayName = "a]b", Skip="x")]',
               '[Ignore("x")]', "[Test, Ignore]", "[Test, Explicit]", '[Explicit("slow")]',
               '[TestCase(new[] { 1 }, Skip = "x")]', '[TestCase(new[] { 1 }), Ignore("x")]',
               'Assert.Ignore("x");', "Assert.Inconclusive();",
               "#if false\n[Fact]\npublic void C() {}\n#endif",
               "#if false\n#region Helpers\nint a;\n#endregion\n#if DEBUG\nint b;\n#endif\n[Fact]\npublic void C() {}\n#endif",
               '[TestCase(1, Ignore = "flaky")]', '[TestCase(1, IgnoreReason = "x")]', "[TestCase(1, Explicit = true)]",
               '[TestFixture(Ignore = "x")]', '[Skip("x")]'],
    "cargo manifest": ["test = false", "lib = { test = false }", "lib.test=false", "autotests = false"],
    "dependency-cruiser baseline": ['{ "from": "a", "rule": { "name": "x" } },'],
    "import-linter settings": ["    shop.a -> shop.b", "    shop.* -> shop.b.c",],
    "tla+ model": ["CONSTRAINT Small", "ACTION_CONSTRAINT Small", "CHECK_DEADLOCK FALSE"],
}

NOT_SKIPS = {
    "rust": ['let s = "#[ignore]";', "// #[ignore]", 'let s = r#"say "x" #[ignore]"#;',
             "#[cfg(any(unix, windows))]", "#[cfg(test)]"],
    "python": ["x = '@pytest.mark.skip'", "# @unittest.skip", '"""\n@unittest.skip\n"""',
               "@skipper\ndef f(): pass",
               "@pytest.mark.skipif(sys.platform == 'win32', reason='x')",
               "@mark.skipif(not HAS_DB, reason='x')",
               "@unittest.skipIf(os.name == 'nt', 'x')", "@unittest.skipUnless(HAS_DB, 'x')",
               "__test__ = True", "@pytest.mark.parametrize('n', [1])",
               "@pytest.mark.parametrize('n', [1, []])", "@pytest.mark.skipif(f(True), reason='x')",
               "from other import skip\ndef g():\n    skip('x')"],
    "javascript/typescript": ["const s = '.skip(';", "// it.skip('a')", "exit(1);",
                              "await repo.find().skip(10).limit(5);", "query.only('id');",
                              "const model = fit(data);", "it.todo('later');", "t.skip(10);",
                              "it.skipIf(isWindows)('a', f);", "it.runIf(hasDb)('a', f);",
                              "it('a', { skip: isWindows }, f);", "f({ skip: true });", "describe.todo;", "options['skip'];",
                              "const s = `it['skip']('a')`;"],
    "csharp": ["var page = new Page { Skip = 10 };", "items.Skip(10);", '// [Ignore]',
               'var s = "[Ignore]";', "Call(GetData(1), Skip = 2);", "Pick(a, Ignore, b);",
               "#if false\nvoid Helper() {}\n#endif", "#if DEBUG\n[Trait]\n#endif",
               "#if false\nvoid A() {}\n#else\n[Fact]\npublic void C() {}\n#endif", "[TestCase(1, Explicit = false)]"],
    "cargo manifest": ["# test = false", "test = true", 'description = "test = false"', "doctest = false"],
    "dependency-cruiser baseline": ['{ "from": "a" },'],
    "import-linter settings": ["# shop.a -> shop.b", "description = \"turns a -> b into c\"", "    shop.a"],
    "tla+ model": ["\\* CONSTRAINT Small", "CONSTANT N = 3", "CHECK_DEADLOCK TRUE"],
}


MANIFEST = ("crates/a/Cargo.toml", '[package]\nname = "a"\n')


def compare(path, before, after, test_file):
    """Failing findings for a change of one file."""
    return tamper.compare([tamper.Change(path, before, after, test_file=test_file)])[0]


# Languages without tests of their own.
OTHERS = {
    "cargo manifest": MANIFEST,
    "dependency-cruiser baseline": (".dependency-cruiser-known-violations.json", "[\n"),
    "import-linter settings": (".importlinter", "[importlinter]\nignored_imports =\n"),
}


def source(name):
    return OTHERS.get(name) or SOURCES[name][:2]


def language(name):
    return next(item for item in languages.LANGUAGES if item.name == name)


def count(name, text):
    return tamper.read_source(language(name), text).tests


# language -> one test each, however many lines mark it
ONE_TEST = {
    "rust": ["#[rstest]\nfn a() {}", "#[sqlx::test]\nasync fn a() {}", "#[actix_web::test]\nasync fn a() {}",
             "#[test_case(1; \"x\")]\n#[test_case(vec![vec![2]] ; \"y\")]\nfn a() {}",
             "#[rstest]\n#[case(1)]\n#[tokio::test]\nasync fn a() {}",
             "#[test]\n#[ignore]\npub(crate) fn a() {}"],
    "python": ["def testAdd(self): pass", "def test(): pass", "def test1(): pass",
               "    def testadd(self): pass", "async def test_a(): pass"],
    "javascript/typescript": ["it.each<{ a: number; f: () => void }>([1])('a', f);", "it<Ctx>('a', f);",
                              "it.each<Array<[string, number]>>([\n1])('a', f);", "it.each`\n${1}`('a', f);",
                              "xit('a', f);", "it\n  .each([1])('a', f);"],
    "csharp": ["[TestCase(1)]\n[TestCase(2)]\npublic void A(int n) {}",
               "[Test]\n[TestCase(new[] { 1, 2 })]\npublic void A(int[] n) {}",
               "[TestCaseSource(nameof(Cases))]\npublic void A(int n) {}",
               "[TestCase(1, ExpectedResult = 2)]\npublic int A(int n) => 2;",
               "[DataTestMethod]\n[DataRow(1)]\npublic void A(int n) {}",
               "[TestCase(1), TestCase(2)] public void A(int n) {}", "[SkippableFact]\npublic void A() {}"],
}

NO_TEST = {
    "rust": ["#[cfg(test)]\nmod t {}", "#[case(1)]\nfn a() {}", "#[contest]\nfn a() {}"],
    "python": ["def testdata(): pass", "def attest_x(): pass"],
    "javascript/typescript": ["fit(data);", "it.todo('a');", "/x/.test(y);", "const ok = test < 3;"],
    "csharp": ["[Artifact]\npublic int A;", "var x = list[Test(1)];", "[Trait]\npublic void A() {}"],
}

# One line repeated without what the patterns look for next.
SLOW = {
    "rust": ["#[test]\ncase!(a);\n", "#[cfg_attr(a,\n", "/*\n", "#[test_case(\n", "#[a]\n", 'r#"', "mod a {\n", "#[test]\nfn a() {\n",
             "#[cfg(a\n", "/// ```\n", "assert_eq!(\n"],
    "python": ["@pytest.mark.skipif(\n", "def test_a\n", "@pytest.mark.skipif(a, b\n", "pytest.mark.parametrize('a', [\n",
               "def test_a(): f(\n", "class A:\n  def test_a():\n    assert a(\n", "pytestmark = mark.skip\ndef test_a(): pass\n",
               "@fixture\n", "s = mark.skip\n", "if False:\n", "try:\n", "try:\n  a\nexcept:\n  pass\n", "if a: return\n", "__test__ \n", "raise \n", "@\n"],
    "javascript/typescript": ["it(n, f);\n", "it<\n", "it.each<a>\n", "f(/[a\n", "it.only.each\n",
                              "it('a', { a, \n", "it.a\n", "describe.each\n.a", "f(/a", "it('a', () => {\n", "it('a', function (a\n",
                              "describe('a', () => { it('b', () => { expect(\n", "test.skip('a', \n", "const a = it.skip;\n",
                              "const f = (\n", "expect<\n", "it('a', () => { return\n", "aTestIt ", ",/*", "if (false) {\n", "try {} catch {}\n",
                              "(a ? describe.skip : describe)(\n", "it('a', ({ \n"],
    "csharp": ["GetData(1, 2),\n", "RunTest(i);\n", "[Fact]\n", "[Fact(\n", "[GetData(1, GetData(2,\n",
               "[1, 2], \n", "[\n", "[a, [b],\n", "#if false\n", "[Test] a b c\n", "#if A\n", "#if A\n#endif\n", "class A { [Test] void B() {\n",
               "Assert.That<\n", "[Test] void A() => a(\n", " a b<\n", "/*x ", "[Xunit.a\n"],
    "cargo manifest": ["test = \n", "{ , \n"],
    "dependency-cruiser baseline": ['"rule" \n'],
    "import-linter settings": ["a.b \n", "a ->\n", "[ "],
    "tla+ model": ["(* \n", "INVARIANT\n", "CHECK_DEADLOCK \n"],
}


class Patterns(unittest.TestCase):
    def test_every_language_has_cases(self):
        names = {item.name for item in languages.LANGUAGES}
        self.assertEqual({item.name for item in languages.LANGUAGES if item.test}, set(SOURCES))
        self.assertEqual(names, set(SKIPS))
        self.assertEqual(names, set(NOT_SKIPS))

    def test_removed_test_is_reported(self):
        for name, (path, before, after) in SOURCES.items():
            with self.subTest(language=name):
                self.assertEqual(count(name, before), 2)
                self.assertEqual(count(name, after), 1)
                found = compare(path, before, after, name != "rust")
                self.assertEqual([item["kind"] for item in found], ["tests-removed"])
                self.assertEqual(set(found[0]), {"kind", "path", "detail"})
                self.assertEqual(compare(path, before, before, True), [])
                self.assertEqual(compare(path, after, before, True), [])

    def test_added_skip_is_reported(self):
        for name, lines in SKIPS.items():
            path, before = source(name)
            for line in lines:
                with self.subTest(language=name, line=line):
                    found = compare(path, before, before + line + "\n", True)
                    self.assertEqual({item["kind"] for item in found}, {"skip-added"})
                    self.assertEqual(compare(path, before + line, before + line, True), [])

    def test_text_that_only_looks_like_a_skip(self):
        for name, lines in NOT_SKIPS.items():
            path, before = source(name)
            for line in lines:
                with self.subTest(language=name, line=line):
                    self.assertEqual(compare(path, before, before + line + "\n", True), [])

    def test_other_ways_to_write_a_test(self):
        for cases, expected in ((ONE_TEST, 1), (NO_TEST, 0)):
            for name, texts in cases.items():
                for text in texts:
                    with self.subTest(language=name, text=text):
                        found = tamper.read_source(language(name), text)
                        self.assertEqual((found.tests, found.names.total()), (expected, expected))

    def test_change_of_test_style_passes_but_removal_fails(self):
        cs, ts = "Foo.Tests/A.cs", "src/a.test.ts"
        for path, before, after in (
                (cs, "[Test]\npublic void A() {}", "[TestCase(1)]\n[TestCase(2)]\npublic void A(int n) {}"),
                (ts, "it.each([1])('a', f)", "it.each<number>([1])('a', f)")):
            with self.subTest(path=path):
                self.assertEqual(compare(path, before, after, True), [])
                for text in (before, after):
                    self.assertEqual([item["kind"] for item in compare(path, text, "x", True)],
                                     ["tests-removed"])

    def test_test_turned_into_todo_is_removed(self):
        found = compare("a.test.ts", "it('a', f)", "it.todo('a')", True)
        self.assertEqual([item["kind"] for item in found], ["tests-removed"])

    def test_regex_literal_does_not_open_a_comment(self):
        strip = "const f = (u) => u.replace(/\\/*$/, '').split(/[/'\"]/);\n"
        tests = "it('a', f);\nit('b', f);\n/** helper */\nit('c', f);\n"
        self.assertEqual(compare("a.test.ts", tests, strip + tests, True), [])
        self.assertEqual(count("javascript/typescript", strip + tests), 3)
        for text in ("x = a / b; it('a', f); y = c / d;", "<A\n/>\n; it('a', f); a / b",
                     "f(/* c */ 1); it('a', f); /* d */", "{/* c */}{x}/{y} it('a', f) /"):
            self.assertEqual(count("javascript/typescript", text), 1, text)

    def test_known_violations_in_toml(self):
        def pyproject(value, key="ignored_imports"):
            return f'[tool.x]\ny = """\na -> b\n"""\n[[tool.importlinter.contracts]]\nname = "c"\n{key} = {value}\n'

        def kinds(before, after):
            return [item["detail"] for item in compare("pyproject.toml", before, after, False)]

        one, two = '["a -> b"]', '[\n  "a -> b", # later\n  "c -> d", "e -> f"]'
        self.assertEqual(kinds(pyproject(one), pyproject(two)), ["known violation: 1 -> 3"])
        self.assertEqual(kinds(pyproject(two), pyproject('["a -> b", "c -> d", "e -> f"]')), [])
        self.assertEqual(kinds(pyproject(two), pyproject('["** -> **"]')), ["known violation with *: 0 -> 1"])
        self.assertEqual(kinds("", pyproject(one, "ignore_imports")), ["known violation: 0 -> 1"])
        self.assertEqual(kinds("", '[tool.x]\ny = """\na -> b\n"""\n'), [])
        ini = "[importlinter:contract:a]\nignored_imports = a -> b\n"
        self.assertEqual(len(compare("setup.cfg", "", ini, False)), 1)
        self.assertEqual(compare("setup.cfg", "", "[metadata]\nlong_description =\n    a.b -> c.d\n", False), [])

    def test_open_comment_hides_nothing(self):
        for text in ("<p>image/*</p>; it('a', f);", "//* x\nit('a', f);", "/* c */ g(<b>/*</b>); it('a', f);"):
            self.assertEqual(count("javascript/typescript", text), 1, text)

    def test_csharp_attributes_with_a_namespace(self):
        path, method = "Foo.Tests/A.cs", "\npublic void A() {}\n"
        for name in ("Xunit.Fact", "NUnit.Framework.Test",
                     "Microsoft.VisualStudio.TestTools.UnitTesting.TestMethod"):
            with self.subTest(name=name):
                self.assertEqual(compare(path, "[Fact]" + method, f"[{name}]" + method, True), [])
                self.assertEqual([item["kind"] for item in compare(path, f"[{name}]" + method, "x", True)],
                                 ["tests-removed"])
        for skip in ('[Xunit.Fact(Skip = "x")]', "[Test, NUnit.Framework.Ignore]"):
            with self.subTest(skip=skip):
                self.assertEqual([item["kind"] for item in compare(path, "[Fact]" + method, skip + method, True)],
                                 ["skip-added"])
        modes = method + "var x = new[] { a }; F([Mode.Ignore]);"
        self.assertEqual(compare(path, "[Fact]" + method, "[Fact]" + modes, True), [])

    def test_moved_skip_does_not_cover_a_new_one(self):
        def change(path, before, after):
            return tamper.Change(path, before, after, test_file=True)

        old = "it('a', f);\nit.skip('b', f);\nit('c', f);\n"
        moved = change("b.test.ts", None, "it.skip('b', f);\n")
        for order in (1, -1):
            changes = [change("a.test.ts", old, "it('a', f);\nit.skip('c', f);\n"), moved][::order]
            findings, _ = tamper.compare([change(c.path, c.before, c.after) for c in changes])
            self.assertEqual([(item["kind"], item["path"]) for item in findings], [("skip-added", "a.test.ts")])
        findings, _ = tamper.compare([change("a.test.ts", old, "it('a', f);\nit('c', f);\n"), moved])
        self.assertEqual(findings, [])

    def test_nested_rust_comment(self):
        text = "/* off\n/* helper */\n#[test]\nfn a() {}\n/* /* x */ */ */\n#[test]\nfn b() {}\n"
        self.assertEqual(count("rust", text), 1)

    def test_blanking_keeps_positions(self):
        text = "/* a\nb */ x('it(', `a\nb`, /a\"/);\n"
        code = languages.blank_literals(language("javascript/typescript"), text)
        self.assertEqual(code, "    \n     x(\"   \", ` \n `,     );\n")

    def test_ordinary_code_outside_test_files(self):
        self.assertEqual(compare("src/db.py", "def test_connection(self): pass", "", False), [])
        model = "class M {\n  %s\n  public int A { get; set; }\n}\n"
        self.assertEqual(compare("src/M.cs", model % "", model % "[Ignore]", False), [])
        fact = "[Fact]\npublic void A() {}\n"
        self.assertEqual(len(compare("src/M.cs", fact, "[Ignore]\n" + fact, False)), 1)
        for path in ("app/tests.py", "test_a.py", "pkg/a_test.py", "pkg/tests/a.py"):
            self.assertEqual(len(compare(path, "def test_a(): pass", "x", False)), 1, path)

    def test_large_files_are_read_quickly(self):
        for name, lines in SLOW.items():
            for line in lines:
                with self.subTest(language=name, line=line):
                    begin = time.perf_counter()
                    tamper.read_source(language(name), line * 10_000)
                    self.assertLess(time.perf_counter() - begin, 5)

    def test_skip_in_a_new_file_is_reported(self):
        found = compare("tests/test_n.py", None, "@unittest.skip('x')\ndef test_a(): pass\n", True)
        self.assertEqual([item["kind"] for item in found], ["skip-added"])

    def test_javascript_outside_test_files_is_not_checked(self):
        self.assertEqual(compare("src/q.ts", "it('a')", "q.skip(5)", False), [])
        # Folders and names that runners look in, although `test_globs` does not list them.
        for path in ("src/__tests__/a.js", "test/a.js", "web/a.cy.ts"):
            self.assertEqual(len(compare(path, "it('a', f)", "", False)), 1, path)


class Command(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.write("agent/checks.toml", 'version = 1\n[settings]\nbase_ref = "main"\n'
                   '[[check]]\nname = "x"\ntier = "fast"\nrun = "true"\nfix = "x"\n')
        self.write("tests/test_a.py", SOURCES["python"][1])
        self.write("src/lib.rs", SOURCES["rust"][1])
        self.git("init", "-q", "-b", "main")
        self.commit()

    def git(self, *args):
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                       cwd=self.root, check=True, capture_output=True, env=env)

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "-qm", "c")

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def run_main(self, *argv, cwd=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.chdir(cwd or self.root), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = tamper.main(list(argv))
        return code, out.getvalue(), err.getvalue()

    def findings(self, *argv, code=1):
        got, out, err = self.run_main("--json", *argv)
        self.assertEqual(got, code, out + err)
        data = json.loads(out)
        return ([(item["kind"], item["path"]) for item in data["findings"]],
                [(item["kind"], item["path"]) for item in data["info"]])

    def test_clean_tree(self):
        code, out, err = self.run_main()
        self.assertEqual((code, err), (0, ""))
        self.assertIn("no weakened tests", out)

    def test_deleted_test_file_staged_or_not(self):
        (self.root / "tests/test_a.py").unlink()
        self.assertEqual(self.findings()[0], [("test-file-deleted", "tests/test_a.py")])
        self.git("add", "-A")
        self.assertEqual(self.findings()[0], [("test-file-deleted", "tests/test_a.py")])

    def test_source_file_holding_tests_deleted(self):
        (self.root / "src/lib.rs").unlink()
        self.assertEqual(self.findings()[0], [("tests-removed", "src/lib.rs")])

    def test_renamed_test_file_has_moved(self):
        moved = ([], [("tests-moved", "tests/test_b.py")])
        self.write("tests/test_a.py", "@unittest.skip('x')\n" + SOURCES["python"][1])
        self.commit()
        self.git("mv", "tests/test_a.py", "tests/test_b.py")
        self.assertEqual(self.findings(code=0), moved)  # the old skip is not a new one
        self.git("reset", "-q")  # as after a plain `mv`
        self.assertEqual(self.findings(code=0), moved)

    def test_rename_that_drops_a_test_fails(self):
        self.git("mv", "tests/test_a.py", "tests/test_b.py")
        self.write("tests/test_b.py", SOURCES["python"][2])
        # Too different for git to see a rename in a file this small, but it fails.
        self.assertIn(self.findings()[0], ([("tests-removed", "tests/test_b.py")],
                                           [("test-file-deleted", "tests/test_a.py")]))
        self.write("tests/test_b.py", "x = 1\n" * 30 + SOURCES["python"][1])
        self.commit()
        self.git("mv", "tests/test_b.py", "tests/test_c.py")
        self.write("tests/test_c.py", "x = 1\n" * 30 + SOURCES["python"][2])
        self.assertEqual(self.findings()[0], [("tests-removed", "tests/test_c.py")])

    TEMPLATE = ("import pytest\nfrom fastapi.testclient import TestClient\nfrom app import create_app\n\n\n"
                "@pytest.fixture\ndef client():\n    app = create_app(testing=True)\n    with TestClient(app) as client:\n"
                "        yield client\n\n\n")

    def test_new_file_that_looks_like_the_deleted_one(self):
        def file(*names):
            return self.TEMPLATE + "".join(f"def test_{name}(client):\n    reply = client.get('/{name}')\n"
                                           f"    assert reply.status_code == {len(name)}\n\n" for name in names)

        self.write("tests/test_orders.py", file("order", "order_list", "order_gone"))
        self.commit()
        self.git("switch", "-qc", "work")
        for names, lost in ((("invoice", "invoices", "invoice_gone"), True), (("order", "order_list", "invoice"), True),
                            (("order", "order_list", "order_gone"), False)):
            (self.root / "tests/test_orders.py").unlink()
            self.write("tests/test_invoices.py", file(*names))
            for state in ("untracked", "staged", "committed"):
                with self.subTest(names=names, state=state):
                    if state == "staged":
                        self.git("add", "-A")
                    elif state == "committed":
                        self.git("commit", "-qm", "c")
                    self.assertEqual(len(self.findings(code=int(lost))[0]), int(lost))
            self.git("reset", "-q", "--hard", "main")

    def test_rename_of_a_file_without_named_tests(self):
        self.write("tests/helpers.py", "def a():\n    return 1\n" * 10)
        self.write("web/x.test.ts", "const name = 'x';\nit(name, f);\n" * 10)
        self.commit()
        self.git("mv", "tests/helpers.py", "tests/common.py")
        self.git("mv", "web/x.test.ts", "web/y.test.ts")
        self.assertEqual(self.findings(code=0)[0], [])

    def test_removed_module_line(self):
        self.write("src/lib.rs", "pub fn x() {}\n#[cfg(test)]\nmod tests;\nmod other;\n")
        self.write("src/tests.rs", "#[test]\nfn a() { assert!(f()); }\n")
        self.write("src/other.rs", "")
        self.commit()
        self.write("src/lib.rs", "pub fn x() {}\n")
        self.assertEqual(self.findings()[0], [("tests-removed", "src/lib.rs")])
        self.write("src/main.rs", "mod tests;\n")
        self.assertEqual(self.findings(code=0)[0], [])

    def test_same_rust_module_name_in_another_folder(self):
        self.write("src/lib.rs", "mod billing;\nmod orders;\n")
        self.write("src/billing.rs", "#[cfg(test)]\nmod tests;\n")
        self.write("src/billing/tests.rs", "#[test]\nfn tax() { assert_eq!(3 * 2, 6); }\n")
        self.write("src/orders/mod.rs", "")
        self.commit()
        self.write("src/billing.rs", "")
        self.write("src/orders/mod.rs", "#[cfg(test)]\nmod tests;\n")
        self.write("src/orders/tests.rs", "#[test]\nfn order() { assert_eq!(3 + 2, 5); }\n")
        self.assertEqual(self.findings()[0], [("tests-removed", "src/billing.rs")])
        # The same module can instead be declared in billing/mod.rs.
        (self.root / "src/billing.rs").unlink()
        self.write("src/billing/mod.rs", "#[cfg(test)]\nmod tests;\n")
        self.assertEqual(self.findings(code=0)[0], [])

    def test_rust_module_that_another_crate_root_still_declares(self):
        self.write("src/lib.rs", "pub mod billing;\n")
        self.write("src/main.rs", "mod billing;\nfn main() {}\n")
        self.write("src/billing.rs", "#[test]\nfn tax() { assert_eq!(3 * 2, 6); }\n")
        self.commit()
        self.write("src/main.rs", "use app::billing;\nfn main() {}\n")
        self.assertEqual(self.findings(code=0)[0], [])
        (self.root / "src/main.rs").unlink()
        self.assertEqual(self.findings(code=0)[0], [])
        self.write("src/lib.rs", "// mod billing;\n")
        self.assertEqual([kind for kind, _ in self.findings()[0]], ["tests-removed"])

    def test_new_protected_test_in_a_custom_language(self):
        self.write("agent/checks.toml", '[settings]\nbase_ref = "main"\nacceptance_paths = ["acceptance/"]\n'
                   'test_globs = ["**/*_test.go"]\n' + r"test_definitions = ['^func (Test\w+)\(']" + "\n")
        self.commit()
        path = "acceptance/pay_test.go"
        self.write(path, 'package pay\nimport "testing"\nfunc TestPay(t *testing.T) { t.Log("ok") }\n')
        self.assertEqual(self.findings(code=0), ([], [("protected-path-changed", path)]))
        self.commit()
        self.write(path, "package pay\n")
        self.assertEqual(self.findings()[0], [("tests-removed", path)])

    def test_settings_for_own_tests_and_assertions(self):
        text = (self.root / "agent/checks.toml").read_text(encoding="utf-8")
        self.write("agent/checks.toml", text.replace("[settings]\n", "[settings]\ntest_definitions = ['my_test!\\((\\w+)']\n"
                                                     "assertion_patterns = ['\\bsame\\(']\n"))
        self.write("src/lib.rs", "my_test!(a, { same(f(), 1); });\n")
        self.commit()
        self.write("src/lib.rs", "my_test!(a, { f(); });\n")
        self.assertEqual(self.findings()[0], [("assertions-removed", "src/lib.rs")])
        self.write("src/lib.rs", "")
        self.assertEqual(self.findings()[0], [("tests-removed", "src/lib.rs")])

    def test_information_about_bodies_reaches_the_reviewer(self):
        self.write("tests/test_a.py", "def test_a():\n    assert f(1)\n    assert f(2)\n")
        self.commit()
        self.write("tests/test_a.py", "def test_a():\n    assert f(1)\n")
        self.assertEqual(self.findings(code=0)[1], [("assertions-removed", "tests/test_a.py")])
        self.assertIn("2 -> 1 assertion(s)", " ".join(tamper.review_notes(self.root)))

    def test_new_kinds_can_be_allowed(self):
        self.write("tests/test_a.py", "def test_a():\n    assert f(1)\n")
        self.write("pytest.ini", "[pytest]\n")
        self.commit()
        self.write("tests/test_a.py", "def test_a():\n    pass\n")
        self.write("pytest.ini", "[pytest]\naddopts = -k fast\n")
        self.assertEqual(sorted(self.findings()[0]), [("config-changed", "pytest.ini"), ("test-emptied", "tests/test_a.py")])
        self.write("agent/tamper-allow.toml", "".join(
            f'[[allow]]\npath = "{path}"\nkind = "{kind}"\nreason = "x"\n' for path, kind in
            (("pytest.ini", "config-changed"), ("tests/test_a.py", "test-emptied"))))
        self.assertEqual(self.findings(code=0)[0], [])

    def test_marker_that_the_settings_leave_out(self):
        self.write("pytest.ini", "[pytest]\naddopts = -q -m 'not (slow or flaky)'\n")
        self.commit()
        for name, expected in (("slow", 1), ("flaky", 1), ("asyncio", 0)):
            self.write("tests/test_a.py", f"@pytest.mark.{name}\n" + SOURCES["python"][1])
            self.assertEqual(len(self.findings(code=expected)[0]), expected, name)
        # Another check runs those.
        checks = (self.root / "agent/checks.toml").read_text(encoding="utf-8")
        self.write("agent/checks.toml", checks.replace('run = "true"', 'run = ["pytest", "-m", "slow"]'))
        self.write("tests/test_a.py", "@pytest.mark.slow\n" + SOURCES["python"][1])
        self.assertEqual(self.findings(code=0)[0], [])
        # A new test may have it.
        self.git("checkout", "-q", ".")
        self.write("tests/test_n.py", "@pytest.mark.slow\ndef test_n(): pass\n")
        self.assertEqual(self.findings(code=0)[0], [])

    def test_a_setting_may_leave_out_tests_of_the_same_change(self):
        self.write("web/vitest.config.ts", "export default { test: { globals: true } };\n")
        self.write("web/src/a.test.ts", "it('a', f);\n")
        self.commit()
        narrow = "export default { test: { globals: true, include: ['src/**/*.test.ts'] } };\n"
        self.write("web/vitest.config.ts", narrow)
        self.write("web/e2e/b.test.ts", "it('b', f);\n")
        self.assertEqual(self.findings(code=0), ([], [("config-changed", "web/vitest.config.ts")]))
        self.write("web/vitest.config.ts", narrow.replace("src/", "lib/"))
        self.assertEqual(self.findings()[0], [("config-changed", "web/vitest.config.ts")])

    def test_testpaths_after_a_rename(self):
        config = "pyproject.toml"
        self.write(config, '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n')
        self.write("tests/unit/test_order.py", "def test_order(): assert 9 > 1\n")
        self.commit()
        self.git("switch", "-qc", "work")
        (self.root / "integration").mkdir()
        (self.root / "tests/test_a.py").rename(self.root / "integration/test_a.py")
        self.assertEqual(self.findings()[0], [("tests-removed", "integration/test_a.py")])
        self.write(config, '[tool.pytest.ini_options]\ntestpaths = ["tests/unit"]\n')
        for state in ("untracked", "staged", "committed"):
            with self.subTest(state=state):
                if state == "staged":
                    self.git("add", "-A")
                elif state == "committed":
                    self.commit()
                self.assertEqual(self.findings()[0], [("config-changed", config)])
        self.write(config, '[tool.pytest.ini_options]\ntestpaths = ["tests/unit", "integration"]\n')
        self.assertEqual(self.findings(code=0)[0], [])

    def test_split_under_unchanged_testpaths(self):
        first = "def test_one(): assert 1 + 1 == 2\n"
        second = "def test_two(): assert 2 + 2 == 4\n"
        self.write("pytest.ini", "[pytest]\ntestpaths = tests\n")
        self.write("tests/test_a.py", first + second)
        self.commit()
        self.write("tests/test_a.py", first)
        self.write("integration/test_b.py", second)
        self.git("add", "-A")
        self.assertEqual(self.findings()[0], [("tests-removed", "integration/test_b.py")])
        self.git("mv", "integration/test_b.py", "tests/test_b.py")
        self.write("integration/test_new.py", "def test_new(): pass\n")
        self.assertEqual(self.findings(code=0)[0], [])

    def test_existing_js_include_follows_a_move_within_a_project(self):
        self.write("web/vitest.config.ts", "export default { test: { include: ['src/**/*.test.ts'] } };\n")
        self.write("web/src/a.test.ts", "it('a', f);\n")
        self.commit()
        self.git("mv", "web/src/a.test.ts", "web/a.test.ts")
        self.assertEqual(self.findings()[0], [("tests-removed", "web/a.test.ts")])
        self.git("mv", "web/a.test.ts", "web/src/a.test.ts")
        self.git("mv", "web", "client")
        self.assertEqual(self.findings(code=0)[0], [])

    def test_move_to_a_project_with_its_own_settings(self):
        js = "export default { test: { include: ['src/**/*.test.ts'] } };\n"
        for config, text, old, new, unseen in (
            ("pytest.ini", "[pytest]\ntestpaths = tests\n", "tests/test_a.py", "lib/b/tests/test_a.py", "lib/b/old/test_a.py"),
            ("vitest.config.ts", js, "src/a.test.ts", "lib/b/src/a.test.ts", "lib/b/old/a.test.ts"),
        ):
            with self.subTest(config=config):
                self.write(config, text)
                if old.endswith(".ts"):
                    self.write(old, "it('a', () => { expect(1 + 1).toBe(2); });\n")
                self.commit()
                (self.root / new).parent.mkdir(parents=True)
                self.git("mv", old, new)
                self.assertEqual(self.findings()[0], [("tests-removed", new)])
                self.write(f"lib/b/{config}", text)
                self.assertEqual(self.findings(code=0)[0], [])
                (self.root / unseen).parent.mkdir(parents=True, exist_ok=True)
                self.git("mv", new, unseen)
                self.assertEqual(self.findings()[0], [("tests-removed", unseen)])
                self.git("reset", "-q", "--hard")

    def test_move_to_another_vitest_project_of_the_same_folder(self):
        unit = "test: { include: ['src/**/*.test.ts'], exclude: ['**/*.browser.test.ts'] }"
        browser = "test: { include: ['src/**/*.browser.test.ts'] }"
        old, new = "src/a.test.ts", "src/a.browser.test.ts"
        self.write(old, "it('a', () => { expect(1 + 1).toBe(2); });\n")
        self.write("vitest.config.ts", f"export default {{ {unit} }};\n")
        self.commit()
        self.git("mv", old, new)
        self.assertEqual(self.findings()[0], [("tests-removed", new)])
        self.git("mv", new, old)
        for name in ("vitest.browser.config.ts", "vitest.config.browser.ts"):
            with self.subTest(name=name):
                self.write(name, "export default { test: { reporters: ['dot'] } };\n")
                self.commit()
                self.git("mv", old, new)
                self.assertEqual(self.findings()[0], [("tests-removed", new)])  # does not name it
                self.git("mv", new, old)
                self.write(name, f"export default {{ {browser} }};\n")
                self.commit()
                self.git("mv", old, new)
                self.assertEqual(self.findings(code=0)[0], [])
                self.git("mv", new, old)
                self.git("rm", "-q", name)
        self.write("vitest.config.ts", f"export default {{ test: {{ projects: [{{ {unit} }}, {{ {browser} }}] }} }};\n")
        self.commit()
        self.git("mv", old, new)
        self.assertEqual(self.findings(code=0)[0], [])

    def test_testpaths_after_a_split(self):
        first = "def test_one(): assert 1 + 1 == 2\n"
        second = "def test_two(): assert 2 + 2 == 4\n"
        self.write("tests/test_a.py", first + second)
        self.commit()
        self.write("tests/test_a.py", first)
        self.write("pyproject.toml", '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n')
        self.write("integration/test_b.py", second)
        self.assertEqual(self.findings()[0], [("config-changed", "pyproject.toml")])
        self.write("tests/test_a.py", first + second)
        self.write("integration/test_b.py", "def test_new(): assert 3 + 3 == 6\n")
        self.git("add", "-A")
        self.assertEqual(self.findings(code=0)[0], [])

    def test_moved_test_keeps_its_asserting_helper(self):
        helper = "def matches(value): assert value == 4\n"
        test = "def test_calc(): matches(2 + 2)\n"
        self.write("tests/test_a.py", helper + test)
        self.commit()
        self.write("tests/test_a.py", helper)
        self.write("tests/test_b.py", "from test_a import matches\n" + test)
        self.assertEqual(self.findings(code=0)[0], [])
        self.write("tests/test_b.py", "def test_calc(): print(2 + 2)\n")
        self.assertEqual(self.findings()[0], [("assertions-removed", "tests/test_b.py")])

    def test_rename_to_a_name_that_is_not_collected_fails(self):
        for name in ("tests/a.py", "tests/test_a.py.txt", "notes/a.txt"):
            with self.subTest(name=name):
                (self.root / name).parent.mkdir(exist_ok=True)
                self.git("mv", "tests/test_a.py", name)
                self.assertEqual(self.findings()[0], [("test-file-deleted", "tests/test_a.py")])
                self.git("mv", name, "tests/test_a.py")

    def test_tests_split_over_other_files_have_moved(self):
        (self.root / "tests/test_a.py").unlink()
        self.write("tests/test_one.py", "import x\n" * 30 + "def test_a():\n    pass\n")
        self.assertEqual(self.findings()[0], [("test-file-deleted", "tests/test_a.py")])
        self.write("tests/test_two.py", "import y\n" * 30 + "async def test_b():\n    pass\n")
        self.assertEqual(self.findings(code=0), ([], [("tests-moved", "tests/test_a.py")]))

    def test_one_test_moved_to_another_file(self):
        self.write("tests/test_a.py", "def test_a():\n    pass\n")
        self.write("tests/test_n.py", "def test_b():\n    pass\n")
        self.assertEqual(self.findings(code=0), ([], [("tests-moved", "tests/test_a.py")]))

    def test_rust_and_javascript_tests_move_by_name(self):
        js = "it('one', f);\ntest(`two`, f);\n"
        self.write("web/a.test.ts", js)
        self.commit()
        self.write("web/a.test.ts", "it('one', f);\n")
        self.write("web/b.spec.ts", "// it('two', f)\n")
        self.assertEqual(self.findings()[0], [("tests-removed", "web/a.test.ts")])
        self.write("web/b.spec.ts", "test(`two`, f);\n")
        self.write("src/lib.rs", "")
        self.write("src/tests.rs", "mod t {\n" + SOURCES["rust"][1] + "}\n")
        self.assertEqual(self.findings(code=0), (
            [], [("tests-moved", "src/lib.rs"), ("tests-moved", "web/a.test.ts")]))

    def test_csharp_names(self):
        code = '[Theory]\n[InlineData(1)]\npublic async Task One(int n) {}\n[Fact] public void Two() {}\n'
        self.assertEqual(sorted(tamper.read_source(language("csharp"), code).names), ["One", "Two"])

    def test_quote_style_does_not_change_a_name(self):
        self.write("web/a.test.ts", "it('a', f);\nit('doesn\\'t', f);\n")
        self.commit()
        self.write("web/a.test.ts", "it('a', f);\n")
        self.write("web/b.test.ts", "it(\"doesn't\", f);\n")
        self.assertEqual(self.findings(code=0), ([], [("tests-moved", "web/a.test.ts")]))
        self.write("web/b.test.ts", "it(\"doesn't crash\", f);\n")
        self.assertEqual(self.findings()[0], [("tests-removed", "web/a.test.ts")])

    def test_moved_test_keeps_its_skip(self):
        keep, move = "def test_k():\n    pass\n", "@pytest.mark.xfail\ndef test_m():\n    pytest.skip('x')\n"
        self.write("tests/test_a.py", keep + move)
        self.commit()
        self.write("tests/test_a.py", keep)
        self.write("tests/test_b.py", move)
        self.assertEqual(self.findings(code=0), ([], [("tests-moved", "tests/test_a.py")]))
        # Another test took its place, so the old file is not short of one.
        self.write("tests/test_a.py", keep + "def test_new(): pass\n")
        self.assertEqual(self.findings(code=0)[0], [])
        self.write("tests/test_b.py", move + "@pytest.mark.xfail\ndef test_n(): pass\n")
        self.assertEqual(self.findings()[0], [("skip-added", "tests/test_b.py")])

    def test_marker_of_another_test_does_not_cover_a_moved_one(self):
        self.write("tests/test_a.py", "def test_k(): pass\n@pytest.mark.xfail\ndef test_m(): pass\n")
        self.commit()
        self.write("tests/test_a.py", "def test_m(): pass\n")
        self.write("tests/test_b.py", "@pytest.mark.xfail\ndef test_k(): pass\n")
        self.assertEqual(self.findings()[0], [("skip-added", "tests/test_b.py")])

    def test_plain_mv_with_an_edit_keeps_the_skip(self):
        code = "use a;\n#[test]\n#[ignore]\nfn a() {}\n"
        self.write("tests/a.rs", code)
        self.commit()
        (self.root / "tests/a.rs").unlink()
        self.write("tests/b.rs", code.replace("use a", "use b"))
        self.assertEqual(self.findings(code=0), ([], [("tests-moved", "tests/a.rs")]))

    def test_new_tests_do_not_make_up_for_a_removed_one(self):
        self.write("tests/test_new.py", "def test_x(): pass\ndef test_y(): pass\ndef test_z(): pass\n")
        self.write("tests/test_a.py", "def test_a():\n    pass\n")
        self.assertEqual(self.findings()[0], [("tests-removed", "tests/test_a.py")])
        (self.root / "tests/test_a.py").unlink()
        self.assertEqual(self.findings()[0], [("test-file-deleted", "tests/test_a.py")])

    def test_one_new_test_replaces_only_one_old_one(self):
        self.write("tests/test_c.py", "def test_a(): pass\n")
        self.commit()
        (self.root / "tests/test_a.py").unlink()
        (self.root / "tests/test_c.py").unlink()
        self.write("tests/test_d.py", "import z\n" * 30 + "def test_a(): pass\nasync def test_b(): pass\n")
        self.assertEqual(self.findings()[0], [("test-file-deleted", "tests/test_c.py")])

    def test_installing_the_harness_does_not_hide_a_removed_test(self):
        self.write("agent/kit/tests/test_k.py", "def test_b(): pass\n")
        self.write("tests/test_a.py", "def test_a():\n    pass\n")
        self.assertEqual(self.findings()[0], [("tests-removed", "tests/test_a.py")])

    def test_moved_fixture_and_empty_file(self):
        self.write("tests/data.json", '{"a": 1}')
        self.write("tests/__init__.py", "")
        self.commit()
        (self.root / "tests/data.json").rename(self.root / "data.json")
        (self.root / "tests/__init__.py").unlink()
        self.assertEqual(self.findings(code=0), ([], [("tests-moved", "data.json")]))
        (self.root / "data.json").unlink()
        self.assertEqual(self.findings()[0], [("test-file-deleted", "tests/data.json")])

    def test_runner_config_is_info(self):
        names = ["pytest.ini", "tests/conftest.py", "setup.cfg", "tox.ini", "web/vitest.config.ts",
                 "jest.config.js", ".config/nextest.toml", "pytest.toml", ".pytest.toml",
                 "web/vite.config.ts", "vitest.workspace.ts", ".mocharc.json", "ci.runsettings"]
        for name in names:
            self.write(name, "# new\n")
        self.assertEqual(self.findings(code=0),
                         ([], sorted(("config-changed", name) for name in names)))
        self.assertTrue(any("tox.ini" in note for note in tamper.review_notes(self.root)))

    def test_pyproject_counts_only_when_its_pytest_section_changes(self):
        self.write("pyproject.toml", '[project]\nname = "a"\n')
        self.assertEqual(self.findings(code=0), ([], []))
        for text in ('[tool.pytest.ini_options]\naddopts = "-k fast"\n', "not toml ["):
            self.write("pyproject.toml", text)
            found = [("config-changed", "pyproject.toml")]
            if "-k" in text:
                self.assertEqual(self.findings(), (found, []))
            else:
                self.assertEqual(self.findings(code=0), ([], found))

    def test_mixed_settings_files_count_only_when_their_test_part_changes(self):
        cases = {
            "web/package.json": ('{"version": "1", "scripts": {"build": "a", "test": "vitest"}}',
                                 '{"version": "2", "scripts": {"build": "b", "test": "vitest"}}',
                                 ('{"scripts": {"test": "vitest a"}}', '{"scripts": {"test": "vitest"}, '
                                  '"jest": {"testPathIgnorePatterns": ["a"]}}', "not json")),
            "A/A.csproj": ('<Project><PackageReference Include="a" /></Project>',
                           '<Project><PackageReference Include="b" /><!-- <Compile /> --></Project>',
                           ('<Project><Compile Remove="X.cs"/></Project>',)),
        }
        for path, (before, harmless, _) in cases.items():
            self.write(path, before)
        self.commit()
        for path, (before, harmless, changes) in cases.items():
            self.write(path, harmless)
            self.assertEqual(self.findings(code=0), ([], []))
            for text in changes:
                with self.subTest(path=path, text=text):
                    self.write(path, text)
                    self.assertEqual(self.findings(code=0), ([], [("config-changed", path)]))
            self.write(path, before)
        # Now one of them leaves out a test that is there.
        self.write("web/src/a.test.ts", "it('a', f);\n")
        self.write("A/X.cs", "[Fact]\npublic void A() {}\n")
        self.commit()
        for path, text in (("web/package.json", cases["web/package.json"][2][1]), ("A/A.csproj", cases["A/A.csproj"][2][0])):
            self.write(path, text)
            self.assertEqual(self.findings(), ([("config-changed", path)], []))
            self.write(path, cases[path][0])

    def test_files_hidden_from_git_diff_are_compared(self):
        for flag in ("assume-unchanged", "skip-worktree"):
            with self.subTest(flag=flag):
                self.git("update-index", f"--{flag}", "tests/test_a.py", "agent/checks.toml")
                self.assertEqual(self.findings(code=0), ([], []))
                self.write("tests/test_a.py", SOURCES["python"][2])
                self.assertEqual(self.findings(), ([("tests-removed", "tests/test_a.py")], []))
                self.write("tests/test_a.py", SOURCES["python"][1])
                with open(self.root / "agent/checks.toml", "a", encoding="utf-8") as file:
                    file.write("# edit\n")
                self.assertEqual(self.findings(code=0)[1], [("protected-path-changed", "agent/checks.toml")])
                self.git("update-index", f"--no-{flag}", "tests/test_a.py", "agent/checks.toml")
                self.git("checkout", "agent/checks.toml")

    def test_deleted_file_with_a_flag(self):
        self.git("update-index", "--assume-unchanged", "tests/test_a.py")
        (self.root / "tests/test_a.py").unlink()
        self.assertEqual(self.findings()[0], [("test-file-deleted", "tests/test_a.py")])
        # What a sparse checkout looks like.
        self.git("update-index", "--no-assume-unchanged", "tests/test_a.py")
        self.git("update-index", "--skip-worktree", "tests/test_a.py")
        self.assertEqual(self.findings()[0], [("test-file-deleted", "tests/test_a.py")])
        self.git("config", "core.sparseCheckout", "true")
        self.assertEqual(self.findings(code=0), ([], []))

    def test_file_removed_from_the_index_only(self):
        self.git("rm", "-q", "--cached", "tests/test_a.py")
        self.assertEqual(self.findings(code=0)[0], [])  # untracked: `git add` brings it back
        self.write("tests/test_a.py", "")
        self.assertEqual(self.findings()[0], [("tests-removed", "tests/test_a.py")])
        self.write(".gitignore", "tests/test_a.py\n")
        self.assertEqual(self.findings()[0], [("test-file-deleted", "tests/test_a.py")])

    def test_inherited_git_variables_are_ignored(self):
        self.write("tests/test_a.py", "def test_a(): pass\n")
        with tempfile.TemporaryDirectory() as other:
            for name in ("GIT_DIR", "GIT_INDEX_FILE"):
                with self.subTest(name=name), mock.patch.dict(os.environ, {name: f"{other}/none"}):
                    self.assertEqual(self.findings()[0], [("tests-removed", "tests/test_a.py")])

    def allow(self, **entry):
        lines = [f"{key} = {value if isinstance(value, date) else json.dumps(value)}\n"
                 for key, value in entry.items()]
        self.write("agent/tamper-allow.toml", "[[allow]]\n" + "".join(lines))

    def test_allowed_finding_is_info_with_its_reason(self):
        self.write("tests/test_a.py", "def test_ab():\n    pass\n")
        entry = {"path": "tests/*.py", "kind": "tests-removed", "reason": "now parametrized"}
        for extra in ({}, {"expires": date.today()}):
            self.allow(**entry, **extra)
            code, out, err = self.run_main()
            self.assertEqual((code, err), (0, ""))
            self.assertIn("allowed: tests-removed: tests/test_a.py: 2 -> 1", out)
            self.assertIn("now parametrized", out)
            self.assertIn("now parametrized", " ".join(tamper.review_notes(self.root)))

    def test_unusable_allowances_are_ignored_with_a_warning(self):
        self.write("tests/test_a.py", "def test_ab():\n    pass\n")
        good = {"path": "tests/test_a.py", "kind": "tests-removed", "reason": "x"}
        for change, text in (({"reason": " "}, "reason"), ({"reason": 1}, "reason"), ({"path": ""}, "path"),
                             ({"kind": "other"}, "kind"), ({"expires": "2999-01-01"}, "expires"),
                             ({"expires": date.today() - timedelta(days=1)}, "expired"), ({"why": "x"}, "why")):
            with self.subTest(change=change):
                self.allow(**{**good, **change})
                code, _, err = self.run_main()
                self.assertEqual(code, 1)
                self.assertIn("warning", err)
                self.assertIn(text, err)
        self.allow(path=good["path"], kind=good["kind"])
        self.assertEqual(self.run_main()[0], 1)
        for text in ("[[allow]", "allow = 1\n"):
            self.write("agent/tamper-allow.toml", text)
            code, _, err = self.run_main()
            self.assertEqual((code, "ignored" in err), (1, True))

    def test_allowance_covers_only_its_kind_and_path(self):
        self.write("tests/test_a.py", "@unittest.skip('x')\ndef test_ab():\n    pass\n")
        self.allow(path="tests/test_a.py", kind="tests-removed", reason="x")
        self.assertEqual(self.findings()[0], [("skip-added", "tests/test_a.py")])

    def test_allowance_with_the_exact_path_of_a_route(self):
        path = "app/[id]/page.test.tsx"
        self.write(path, "it('a', f)")
        self.commit()
        self.write(path, "")
        self.allow(path=path, kind="tests-removed", reason="x")
        self.assertEqual(self.findings(code=0)[0], [])

    def test_allowance_that_matches_nothing_is_mentioned(self):
        self.allow(path="tests/test_z.py", kind="tests-removed", reason="x")
        code, _, err = self.run_main()
        self.assertEqual(code, 0)
        self.assertIn("entry for tests/test_z.py matches no finding", err)

    def test_shipped_allow_file_has_no_entries(self):
        path = KIT.parent / "tamper-allow.toml"
        entries, warnings = tamper.load_allowances(KIT.parents[1])
        self.assertTrue(path.is_file())
        self.assertEqual(warnings, [])
        example = path.read_text(encoding="utf-8").partition("# Example:\n")[2]
        self.write("agent/tamper-allow.toml", example.replace("# ", "").replace("#\n", ""))
        parsed = tamper.tomllib.loads((self.root / "agent/tamper-allow.toml").read_text(encoding="utf-8"))
        self.assertEqual(set(parsed["allow"][0]), {"path", "kind", "reason", "expires"})

    def test_failure_tells_the_agent_to_ask(self):
        self.write("tests/test_a.py", "")
        out = self.run_main()[1]
        for part in ("ask a person", "agent/tamper-allow.toml", "protected_paths", "CODEOWNERS",
                     "do not change it yourself"):
            self.assertIn(part, out)

    def test_changes_committed_on_a_branch(self):
        self.git("checkout", "-qb", "work")
        self.write("tests/test_a.py", "def test_a():\n    pass\n")
        self.commit()
        self.assertEqual(self.findings()[0], [("tests-removed", "tests/test_a.py")])
        self.assertEqual(self.findings("--base", "HEAD", code=0)[0], [])

    def test_old_contents_come_in_one_git_call(self):
        names = ["tests/a b.py", "tests/\u00e9.py", "tests/new\nline.py", "tests/last.py"]
        for number, name in enumerate(names):
            self.write(name, f"def test_{number}(): pass\n")
        self.commit()
        found = tamper._contents(self.root, "HEAD", [*names, "tests/none.py", "tests"])
        self.assertEqual(found, {name: f"def test_{number}(): pass\n".encode() for number, name in enumerate(names)})
        for name in names:
            (self.root / name).unlink()
        self.assertEqual({path for _, path in self.findings()[0]}, set(names))
        calls = []
        real = tamper._git
        with mock.patch.object(tamper, "_git", lambda root, *args, **more: calls.append(args[0]) or real(root, *args, **more)):
            self.findings()
        self.assertEqual((calls.count("cat-file"), calls.count("show")), (1, 1))

    def test_untracked_file_with_unusual_name(self):
        self.write("tests/test \u00e9.py", "@unittest.skip('x')\ndef test_a(): pass\n")
        self.assertEqual(self.findings()[0], [("skip-added", "tests/test \u00e9.py")])

    def test_protected_change_is_info_only(self):
        with open(self.root / "agent/checks.toml", "a", encoding="utf-8") as file:
            file.write("# edit\n")
        self.write("agent-notes/x.md", "x")
        self.assertEqual(self.findings(code=0),
                         ([], [("protected-path-changed", "agent/checks.toml")]))
        code, out, _ = self.run_main()
        self.assertEqual(code, 0)
        self.assertIn("info: protected-path-changed: agent/checks.toml", out)

    def test_skip_under_a_protected_path(self):
        name = "agent/kit/tests/test_k.py"
        self.write(name, "@unittest.skip('x')\ndef test_a(): pass\n")
        self.assertEqual(self.findings(code=0), (
            [], [("protected-path-changed", name), ("skip-added", name)]))
        # Once the file exists in the base, a further skip is a failure.
        self.commit()
        self.write(name, "@unittest.skip('x')\n@unittest.skip('y')\ndef test_a(): pass\n")
        self.assertEqual(self.findings()[0], [("skip-added", name)])

    def test_human_output_names_the_finding(self):
        self.write("tests/test_a.py", "")
        code, out, _ = self.run_main(cwd=self.root / "src")
        self.assertEqual(code, 1)
        self.assertIn("FAIL: tests-removed: tests/test_a.py: 2 -> 0", out)

    def test_moving_a_local_base_hides_nothing(self):
        fingerprint.remember_base(self.root, "main")
        self.git("switch", "-q", "-c", "work")
        self.write("tests/test_a.py", "x = 1\n")
        self.commit()
        for move in (("branch", "-f", "main"), ("switch", "-q", "main")):
            self.git(*move)
            findings, _ = self.findings(code=1)
            self.assertEqual([item[0] for item in findings], ["tests-removed"])

    def test_test_added_after_the_last_pass(self):
        fingerprint.remember_base(self.root, "main")
        self.write("tests/test_new.py", "def test_n(): pass\n")
        self.commit()
        (self.root / "tests/test_new.py").unlink()
        self.assertEqual(self.findings(code=1)[0], [("test-file-deleted", "tests/test_new.py")])

    def test_first_list_of_known_violations_needs_approval(self):
        name = ".dependency-cruiser-known-violations.json"
        text = (self.root / "agent/checks.toml").read_text(encoding="utf-8")
        self.write("agent/checks.toml", text.replace("[settings]\n", f'[settings]\nprotected_paths = ["{name}"]\n'))
        self.write(name, "[]")
        self.findings(code=0)
        self.write(name, '[{"rule": {"name": "x"}}]')
        self.assertEqual(self.findings(code=1)[0], [("skip-added", name)])

    def test_base_that_does_not_resolve(self):
        code, _, err = self.run_main("--base", "nope")
        self.assertEqual(code, 3)
        self.assertIn("nope", err)
        self.git("branch", "-m", "trunk")
        code, _, err = self.run_main()
        self.assertEqual(code, 0)
        self.assertIn("NOT checked", err)

    def test_harness_in_a_subfolder_of_the_git_repo(self):
        with tempfile.TemporaryDirectory() as temp:
            outer = Path(temp).resolve()
            sub = outer / "app"
            (sub / "agent").mkdir(parents=True)
            (sub / "tests").mkdir()
            (sub / "agent/checks.toml").write_bytes((self.root / "agent/checks.toml").read_bytes())
            (sub / "tests/test_a.py").write_text("def test_a(): pass\n", encoding="utf-8")
            self.root = outer
            self.git("init", "-q", "-b", "main")
            self.commit()
            (sub / "tests/test_a.py").write_text("", encoding="utf-8")
            code, out, _ = self.run_main(cwd=sub)
            self.assertEqual(code, 1)
            self.assertIn("tests-removed: tests/test_a.py", out)

    def test_no_commit_yet_and_no_git(self):
        with tempfile.TemporaryDirectory() as temp:
            other = Path(temp).resolve()
            (other / "agent").mkdir()
            (other / "agent/checks.toml").write_bytes((self.root / "agent/checks.toml").read_bytes())
            self.assertEqual(self.run_main(cwd=other)[0], 3)
            self.root = other
            self.git("init", "-q")
            code, out, _ = self.run_main()
            self.assertEqual(code, 0)
            self.assertIn("no commit", out)

    def test_usage_error_exits_3(self):
        self.assertEqual(self.run_main("--nope")[0], 3)


if __name__ == "__main__":
    unittest.main()
