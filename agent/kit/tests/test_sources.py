"""What a test still checks: bodies, assertions, and which tests a marker covers."""

import sys
import unittest
from pathlib import Path

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))

import languages  # noqa: E402
import sources  # noqa: E402
import tamper  # noqa: E402

PY, JS, RS, CS = "tests/test_a.py", "src/a.test.ts", "src/lib.rs", "A.Tests/ATests.cs"


def change(path, before, after, **options):
    return tamper.Change(path, before, after, test_file=path != RS, **options)


def both(path, before, after, **options):
    """(failing kinds, kinds of information) for a change of one file."""
    return tuple([item["kind"] for item in items]
                 for items in tamper.compare([change(path, before, after, **options)]))


def read(path, text, **extra):
    return sources.read_source(tamper._language(path, True, sources.Extra(**extra)), text, sources.Extra(**extra), path)


# path -> (a test, the same without its assertions, the same without any code)
BODIES = {
    PY: ("def test_a(x: dict[str, int] = {},\n):\n    \"\"\"Say.\n\"\"\"\n    y = f(\nx)\n    assert y == 1\n",
         "def test_a(x):\n    y = f(x)\n    print(y)\n", "def test_a(x):\n    '''Say.'''\n    pass\n"),
    JS: ("it('a', async ({ page }) => {\n  const y = f(page);\n  expect(y).toBe(1);\n}, 500);\n",
         "it('a', async ({ page }) => {\n  f(page);\n});\n", "it('a', async ({ page }) => {});\n"),
    RS: ("#[test]\nfn a() -> Result<(), E> {\n    let y = f()?;\n    assert_eq!(y, 1);\n    Ok(())\n}\n",
         "#[test]\nfn a() -> Result<(), E> {\n    let y = f()?;\n    Ok(())\n}\n",
         "#[test]\nfn a() -> Result<(), E> {\n    // later\n    Ok(())\n}\n"),
    CS: ("[Fact]\npublic async Task A()\n{\n    var y = await F();\n    Assert.Equal(1, y);\n}\n",
         "[Fact]\npublic async Task A()\n{\n    var y = await F();\n}\n",
         "[Fact]\npublic Task A() => Task.CompletedTask;\n"),
}

# path -> assertions that say nothing about the code
CONSTANT = {
    PY: ["assert True", "assert 1 == 1, 'x'", "self.assertTrue(True)", "assert 'ok'", "assert (True)", "assert (1 == 1), 'x'",
         "assert (True, f())"],
    JS: ["expect(true).toBe(true)", "assert(true)", "assert.ok(1)", "expect('a').toBe('a')"],
    RS: ["assert!(true)", "assert_eq!(1, 1)", 'assert!(true, "x")'],
    CS: ["Assert.True(true)", "Assert.Equal(1, 1)", "Assert.Pass()", "true.ToString()"],
}

# path -> ways to assert
REAL = {
    PY: ["assert f(True)", "assert 1 == f()", "self.assertEqual(1, f())", "with pytest.raises(E): f()", "mock.assert_called()",
         "np.testing.assert_allclose(a, b)", "check_total(x)", "self.verify_order(x)", "self.fail('x')", "assert (a and\n b)", "assert ('a') == f()",
         "assert ('a', f()) == g()", "with pytest.warns(DeprecationWarning): f()", "with pytest.deprecated_call(): f()"],
    JS: ["expect(f()).toBe(1)", "assert.equal(f(), 1)", "t.is(f(), 1)", "f().should.equal(1)", "expectTypeOf<A>().toBe()",
         "await screen.findByText('x')", "request(app).get('/').expect(200)", "checkOrder(x)"],
    RS: ["assert!(f())", "prop_assert_eq!(a, b)", "insta::assert_snapshot!(a)", 'panic!("x")', "assert_matches!(a, B)",
         "check(a);", "r.unwrap_err()"],
    CS: ["Assert.That(x, Is.True)", "Assert.Throws<E>(() => F())", "x.Should().Be(1)", "mock.Verify(m => m.F())",
         "StringAssert.Contains(a, b)", "Should.NotThrow(() => F())", "VerifyOrder(x)", "x.ShouldBe(1)"],
}


def with_body(path, line):
    return {PY: f"def test_a():\n    x = g()\n    {line}\n", JS: f"it('a', () => {{\n  g(x);\n  {line};\n}});\n",
            RS: f"#[test]\nfn a() {{\n    g(x);\n    {line};\n}}\n",
            CS: f"[Fact]\npublic void A()\n{{\n    G(x);\n    {line};\n}}\n"}[path]


class Bodies(unittest.TestCase):
    def test_emptied_and_bare_tests_fail(self):
        for path, (full, bare, empty) in BODIES.items():
            with self.subTest(path=path):
                self.assertEqual(read(path, full).cases[0].direct, 1)
                self.assertEqual(both(path, full, bare), (["assertions-removed"], []))
                self.assertEqual(both(path, full, empty), (["test-emptied"], []))
                self.assertEqual(both(path, bare, empty), (["test-emptied"], []))
                for before, after in ((full, full), (bare, full), (empty, full), (empty, empty), (empty, bare)):
                    self.assertEqual(both(path, before, after), ([], []))

    def test_what_counts_as_an_assertion(self):
        for table, expected in ((CONSTANT, 0), (REAL, 1)):
            for path, lines in table.items():
                for line in lines:
                    with self.subTest(path=path, line=line):
                        found = read(path, with_body(path, line)).cases[0]
                        self.assertEqual(min(found.direct, 1), expected)
                        self.assertFalse(found.empty)

    def test_assertion_that_never_runs_or_whose_failure_is_swallowed(self):
        assertions = {PY: "assert f()", JS: "expect(f()).toBe(1);", RS: "assert!(f());", CS: "Assert.True(F());"}
        dead = {
            PY: ["if False:\n        %s", "if 0:\n        %s", "try:\n        %s\n    except:\n        pass",
                 "try:\n        %s\n    except Exception as error:\n        print(error)",
                 "try:\n        %s\n    except (ValueError, AssertionError): ...", "with contextlib.suppress(Exception):\n        %s"],
            JS: ["if (false) { %s }", "try { %s } catch {}", "try { %s } catch (e) { /* flaky */ }", "try { %s } catch (e) { console.log(e); }"],
            RS: ["if false { %s }"],
            CS: ["if (false) { %s }", "try { %s } catch { }", "try { %s } catch (Exception e) { }"]}
        alive = {
            PY: ["if DEBUG:\n        %s", "try:\n        %s\n    except ValueError:\n        pass",
                 "try:\n        %s\n    except Exception:\n        dump()\n        raise", "try:\n        %s\n    finally:\n        pass"],
            JS: ["if (ok) { %s }", "try { %s } finally { }", "try { %s } catch (e) { dump(e); throw e; }"],
            RS: ["if x { %s }"], CS: ["try { %s } catch (IOException) { }", "try { %s } catch (Exception) { Dump(); throw; }"]}
        for table, expected in ((dead, ["assertions-removed"]), (alive, [])):
            for path, blocks in table.items():
                for block in blocks:
                    with self.subTest(path=path, block=block):
                        line = assertions[path]
                        self.assertEqual(both(path, with_body(path, line), with_body(path, block % line))[0], expected)

    def test_function_within_a_test_is_no_helper(self):
        test = "def test_%s():\n    def app():\n        %s\n    assert run(app)\n\n"
        self.assertEqual(both(PY, test % ("a", "assert f()") + test % ("b", "pass"), test % ("a", "pass") + test % ("b", "pass")),
                         ([], ["assertions-removed"]))

    def test_code_after_a_return_is_gone(self):
        for path, line in ((PY, "return"), (PY, "return None"), (JS, "return;"), (JS, "return"), (RS, "return;"), (CS, "return;")):
            with self.subTest(path=path, line=line):
                before = with_body(path, REAL[path][0])
                body = {PY: "    x = g()", JS: "  g(x);", RS: "    g(x);", CS: "    G(x);"}[path]
                indent = body[:len(body) - len(body.lstrip())]
                first = before.replace(body, f"{indent}{line}\n{body}")
                self.assertEqual(both(path, before, first)[0], ["test-emptied"])
        before = "def test_a():\n    if g():\n        return\n    assert f()\n"
        self.assertEqual(both(PY, before.replace("        return\n", "        pass\n"), before), ([], []))
        before = "it('a', () => {\n  if (g()) {\n    return;\n  }\n  expect(f()).toBe(1);\n});\n"
        self.assertEqual(both(JS, before.replace("return;", "g();"), before), ([], []))

    def test_fewer_assertions_are_information(self):
        two = with_body(PY, "assert f(1)\n    assert f(2)")
        self.assertEqual(both(PY, two, with_body(PY, "assert f(1)")), ([], ["assertions-removed"]))
        self.assertEqual(both(PY, two, two + "\ndef test_b(): assert f(3)\n"), ([], []))

    def test_assertion_moved_to_a_helper(self):
        cases = {
            PY: "def right(x):\n    assert x\n\n", JS: "const right = (x) => {\n  expect(x).toBe(1);\n};\n",
            RS: "macro_rules! right { ($a:expr) => { assert!($a) } }\n",
            CS: "private void right(int x) { Assert.Equal(1, x); }\n"}
        for path, helper in cases.items():
            with self.subTest(path=path):
                call = "right!(x)" if path == RS else "right(x)"
                before, after = with_body(path, REAL[path][0]), with_body(path, call)
                self.assertEqual(both(path, before, after)[0], ["assertions-removed"])
                self.assertEqual(both(path, before, helper + after), ([], []))
                # Through another function, and from another file of the change.
                other = {PY: "tests/helpers.py", JS: "src/helpers.test.ts", RS: "src/x.rs", CS: "A.Tests/X.cs"}[path]
                self.assertEqual(tamper.compare([change(path, before, after), change(other, None, helper)]), ([], []))
                # A helper that no longer asserts takes the assertion from every test.
                hollow = helper.replace("assert x", "x").replace("expect(x).toBe(1)", "x").replace(
                    "assert!($a)", "$a").replace("Assert.Equal(1, x)", "F(x)")
                self.assertEqual(both(path, helper + after, hollow + after)[0], ["assertions-removed"])

    def test_function_passed_to_a_test(self):
        helper = "function works() { expect(f()).toBe(1); }\n"
        self.assertEqual(both(JS, "it('a', () => { expect(f()).toBe(1); });", helper + "it('a', works);"), ([], []))
        self.assertEqual(both(JS, "it('a', () => { expect(f()).toBe(1); });", "it('a');"), (["test-emptied"], []))

    def test_same_name_twice(self):
        def suites(*bodies):
            return "".join(f"describe('{name}', () => {{ it('works', () => {{ {body} }}); }});\n" for name, body in bodies)

        one, two = "expect(f(1)).toBe(1);", "expect(f(2)).toBe(2);"
        before = suites(("x", one), ("y", two))
        self.assertEqual(both(JS, before, suites(("y", two), ("x", one))), ([], []))
        self.assertEqual(both(JS, before, suites(("new", "g();"), ("x", one), ("y", two))), ([], []))
        self.assertEqual(both(JS, before, suites(("y", ""), ("x", one))), (["test-emptied"], []))

    def test_move_keeps_the_assertions(self):
        full = with_body(PY, "assert f(1)")
        for body, expected in (("assert f(1)", []), ("g(2)", ["assertions-removed"])):
            found, info = tamper.compare([change(PY, full, ""), change("tests/test_b.py", None, with_body(PY, body))])
            self.assertEqual([item["kind"] for item in found], expected)
            self.assertIn("tests/test_b.py", next(i["detail"] for i in info if i["kind"] == "tests-moved"))

    def test_moved_and_renamed_with_the_same_body(self):
        body = "():\n    order = make_order(3)\n    assert order.total == 30\n    assert order.count == 3\n"
        files = [change(PY, "def test_a" + body, ""), change("tests/test_b.py", None, "def test_new" + body)]
        self.assertEqual([item["kind"] for item in tamper.compare(files)[1]], ["tests-moved"])
        files[1] = change("tests/test_b.py", None, "def test_new" + body.replace("30", "40"))
        self.assertEqual([i["kind"] for i in tamper.compare([change(PY, "def test_a" + body, ""), files[1]])[0]],
                         ["tests-removed"])


class Replaced(unittest.TestCase):
    OLD = "def test_total():\n    order = make(3)\n    assert order.total == 30\n"

    def test_rename_within_a_file(self):
        for new in (self.OLD.replace("test_total", "test_sum"),
                    self.OLD.replace("test_total", "test_sum").replace("30", "31")):
            self.assertEqual(both(PY, self.OLD, new), ([], []))
        # Under a new name, but the assertion is gone.
        hollow = "def test_sum():\n    order = make(3)\n    order.total\n"
        self.assertEqual(both(PY, self.OLD, hollow)[0], ["assertions-removed"])

    def test_swap_within_a_file(self):
        self.assertEqual(both(PY, self.OLD, "def test_other():\n    assert parse('x') is None\n"), ([], ["test-replaced"]))
        self.assertEqual(both(PY, self.OLD, "def test_other():\n    pass\n"), (["test-replaced"], []))

    def test_parametrized_test_still_needs_a_person(self):
        two = self.OLD + self.OLD.replace("total", "sum")
        self.assertEqual(both(PY, two, "@pytest.mark.parametrize('n', [1, 2])\n" + self.OLD)[0], ["tests-removed"])


class Markers(unittest.TestCase):
    def fails(self, path, before, after):
        self.assertEqual(set(both(path, before, after)[0]), {"skip-added"})

    def passes(self, path, before, after):
        self.assertEqual(both(path, before, after)[0], [])

    def test_one_skip_exchanged_for_another(self):
        self.fails(JS, "it.skip('x',f);\ndescribe('g',()=>{it('b',f);it('c',f)})",
                   "it('x',f);\ndescribe.skip('g',()=>{it('b',f);it('c',f)})")
        self.fails(JS, "it.skip('x',f);it('b',f)", "it('x',f);it.skip('b',f)")
        code = "%sdef test_x(): pass\n%sclass TestB:\n    def test_b(self): pass\n    def test_c(self): pass\n"
        self.fails(PY, code % ("@pytest.mark.skip\n", ""), code % ("", "@pytest.mark.skip\n"))
        self.passes(PY, code % ("", "@pytest.mark.skip\n"), code % ("", "@pytest.mark.skip\n"))

    def test_order_within_a_skipped_suite_does_not_matter(self):
        self.passes(JS, "describe.skip('g',()=>{it('b',f);it('c',f)});it('d',f)",
                    "describe.skip('g',()=>{it('c',f);it('b',f)});it('d',f)")
        self.passes(JS, "describe.skip('g',()=>{it('b',f)})", "describe.skip('g',()=>{it('a',f);it('b',f)})")
        self.fails(JS, "describe.skip('g',()=>{it('b',f)});it('d',f)", "describe.skip('g',()=>{it('d',f);it('b',f)})")

    def test_condition_on_an_old_and_a_new_test(self):
        cases = {
            PY: ("%sdef test_a(): pass\n", ["@pytest.mark.skipif(not FULL, reason='x')\n", "@unittest.skipIf(A, 'x')\n",
                                            "@unittest.skipUnless(A, 'x')\n", "@skip_on_windows\n", "@pytest.mark.skipif(\n    A,\n)\n",
                                            "slow = pytest.mark.skipif(A)\n\n@slow\n", "pytestmark = pytest.mark.skipif(A)\n"]),
            JS: ("%s('a', f);\n", ["it.skipIf(A)", "it.runIf(A)"]),
            RS: ("%s#[test]\nfn a() {}\n", ["#[cfg(feature = \"slow\")]\n", "#[cfg(not(miri))]\n", "#[cfg(not(test))]\n",
                                            "#[cfg(all(test, unix))]\n"]),
            CS: ("class T {\n%s\n[Fact]\npublic void A() {}\n}\n", ["#if FULL", "[SkipOnLinux]", "[Platform(\"Win\")]"]),
        }
        for path, (code, markers) in cases.items():
            for marker in markers:
                with self.subTest(marker=marker):
                    end = "\n#endif\n" if marker.startswith("#if") else ""
                    before, after = code % ("it" if path == JS else ""), code % marker + end
                    self.fails(path, before, after)
                    self.assertEqual(both(path, after, after), ([], []))
                    self.assertEqual(both(path, None, after), ([], ["skip-added"]))
        self.fails(JS, "it('a', f)", "it('a', { skip: isWindows }, f)")
        self.passes(RS, "mod t { #[test]\nfn a() {} }", "#[cfg(test)]\nmod t { #[test]\nfn a() {} }")
        self.passes(RS, "mod t { #[test]\nfn a() {} }", "#[cfg(any(test, feature = \"x\"))]\nmod t { #[test]\nfn a() {} }")
        self.passes(RS, "#[test]\nfn a() {}", "#[cfg(unix)]\nuse b::{c};\n#[test]\nfn a() {}")

    def test_expected_panic_is_fine_on_a_new_test_only(self):
        for path, test, markers in ((RS, "#[test]\n%sfn a() { f(); }\n", ["#[should_panic]\n", "#[cfg_attr(miri, ignore)]\n"]),
                                    (PY, "def test_a():\n    x = %sf()\n    assert x\n", ["pytest.importorskip('x') or "])):
            for marker in markers:
                with self.subTest(marker=marker):
                    old, new = test % "", (test % marker).replace("a()", "b()")
                    self.assertEqual(both(path, old, old + new), ([], ["skip-added"]))
                    self.fails(path, old, test % marker)
                    self.fails(path, old, new)      # the old one under another name

    def test_marker_in_a_variable(self):
        test = "def test_a(): pass\n"
        self.fails(PY, test, "off = pytest.mark.skip\n@off\n" + test)
        self.passes(PY, test, "off = pytest.mark.skipif(A)\n@off\ndef test_b(): pass\n" + test)
        self.fails(JS, "describe('g',()=>{it('b',f)})",
                   "const maybe = ok ? describe : describe.skip;\nmaybe('g',()=>{it('b',f)})")

    def test_suite_that_never_or_only_sometimes_runs(self):
        suite = "describe('g', () => { it('b', f); });"
        self.fails(JS, suite, "if (false) { " + suite + " }")
        self.fails(JS, suite, suite.replace("describe(", "(on('ci') ? describe.skip : describe)("))
        self.fails(JS, suite, suite.replace("describe(", "describe.each([])("))
        self.fails(JS, suite, suite.replace("it('b', f)", "it('b', async ({ expect, skip }) => { skip(); })"))
        self.fails(PY, "def test_a(): pass\n", "if False:\n    def test_a(): pass\n")
        self.passes(JS, suite, suite + "if (false) { g(); }\npick(on ? describe.skip : describe);")

    def test_ava(self):
        test = "test('a', async t => { t.is(f(), 1); });"
        self.assertEqual(both(JS, test, test.replace("test(", "test.serial(")), ([], []))
        self.assertEqual(read(JS, "async function run(test) { await test(); }").tests, 0)

    def test_playwright_skip_in_a_body_is_no_test(self):
        code = "test('a', async ({ page }) => {\n  %s\n  await expect(page).toHaveTitle('x');\n});\n"
        self.assertEqual(read(JS, code % "test.skip(isMobile, 'why');").tests, 1)
        self.assertEqual(read(JS, code % "test.fixme();").tests, 1)
        self.assertEqual(read(JS, "test.fixme('a', async () => {});test.skip(name, async () => {});").tests, 2)
        self.fails(JS, code % "", code % "test.fixme();")

    def test_mocha_specify(self):
        self.assertEqual(both(JS, "specify('a', f);", "")[0], ["tests-removed"])

    def test_name_of_a_test_with_a_table(self):
        found = read(JS, "it.each(['x', 'y'])('is %s', f);\nit.each`a\n${1}`('b', f);\nit.skipIf(on('z'))('c', f);")
        self.assertEqual([case.name for case in found.cases], ["is %s", "b", "c"])


class Collected(unittest.TestCase):
    def test_container_that_the_runner_leaves_out(self):
        python = "class TestA:\n    def test_a(self): assert f()\n"
        unit = "[TestClass]\npublic class A {\n[TestMethod] public void B() { F(); } }"
        for path, before, after in (
                (PY, python, python.replace("TestA", "CheckA")),
                (PY, python, python.replace(":\n", ":\n    def __init__(self): pass\n", 1)),
                (CS, unit, unit.replace("[TestClass]", ""))):
            with self.subTest(after=after):
                self.assertEqual(both(path, before, after)[0], ["tests-removed"])
                self.assertEqual(both(path, after, after), ([], []))
        self.assertEqual(both(PY, python, python.replace("TestA:", "Orders(unittest.TestCase):")), ([], []))
        self.assertEqual(both(PY, python, python.replace("TestA", "TestB")), ([], []))
        self.assertEqual(both(CS, "class A {\n[Test] public void B() { F(); } }", "class C {\n[Test] public void B() { F(); } }"),
                         ([], []))

    def test_fixtures_are_no_tests(self):
        for decorator in ("@pytest.fixture", "@fixture(scope='module')", "@pytest_asyncio.fixture(\n    x=1,\n)\n@other"):
            text = f"{decorator}\ndef test_client(): pass\n\ndef test_a(): pass\n"
            self.assertEqual([case.name for case in read(PY, text).cases], ["test_a"], decorator)
        self.assertEqual(both("tests/conftest.py", "def test_client(): pass\n", "def client(): pass\n"), ([], []))
        self.assertEqual(both("tests/conftest.py", "", "@pytest.mark.skip\ndef test_client(): pass\n")[0], ["skip-added"])
        self.assertEqual(read(PY, "@use_fixture\ndef test_a(): pass\n@fixture\ndef b(): pass\ndef test_c(): pass\n").tests, 2)

    def test_python_functions_named_testfoo(self):
        self.assertEqual(read(PY, "def testfoo():\n    assert f()\n\ndef testdata():\n    return 1\n").tests, 1)
        self.assertEqual(read(PY, "def test_a():\n    def test_inner(): pass\n    assert f()\n").tests, 1)


class DocTests(unittest.TestCase):
    CODE = "/// Adds.\n/// ```%s\n/// assert!(x());\n/// ```\npub fn x() {}\n"

    def test_ignored_example(self):
        for tag in ("ignore", "text", "rust,ignore"):
            self.assertEqual(both(RS, self.CODE % "", self.CODE % tag)[0], ["skip-added"])
        self.assertEqual(both(RS, self.CODE % "", self.CODE % "no_run"), ([], []))
        self.assertEqual(both(RS, self.CODE % "", self.CODE % "" + self.CODE % "text"), ([], []))
        self.assertEqual(both(RS, self.CODE % "", "pub fn x() {}\n"), ([], []))


class Settings(unittest.TestCase):
    def test_own_test_definitions(self):
        for path, pattern, code in (
                (RS, r"my_test!\s*\(\s*(\w+)", "my_test!(adds, { assert_eq!(f(), 1); });\n"),
                (JS, r"\bscenario\(\s*'([^']+)'", "scenario('adds', () => { expect(f()).toBe(1); });\n"),
                (CS, r"\[Scenario\][^(]*?\b(\w+)\s*\(", "[Scenario]\npublic void Adds() { Assert.Equal(1, F()); }\n"),
                ("a_test.go", r"^func (Test\w+)\(", "func TestAdds(t *testing.T) {\n if f() != 1 { t.Errorf(\"x\") }\n}\n")):
            with self.subTest(path=path):
                extra = sources.Extra(tests=(pattern,))
                self.assertEqual(both(path, code, "\n"), ([], []))
                self.assertEqual(both(path, code, "\n", extra=extra)[0], ["tests-removed"])
                hollow = code.replace("assert_eq!(f(), 1)", "f()").replace("expect(f()).toBe(1)", "f()").replace(
                    "Assert.Equal(1, F())", "F()").replace("t.Errorf", "log")
                self.assertEqual(both(path, code, hollow, extra=extra)[0], ["assertions-removed"])
                self.assertEqual(both(path, code, code, extra=extra), ([], []))
        self.assertEqual(read(RS, "// my_test!(adds)\n", tests=(r"my_test!\s*\(\s*(\w+)",)).tests, 0)
        self.assertEqual(read(RS, "#[test]\nfn a() {}\n", tests=(r"fn (\w+)",)).tests, 1)

    def test_own_assertions(self):
        before, after = with_body(PY, "assert f(1)"), with_body(PY, "compare(f(1), 'golden')")
        self.assertEqual(both(PY, before, after)[0], ["assertions-removed"])
        self.assertEqual(both(PY, before, after, extra=sources.Extra(assertions=(r"\bcompare\(",))), ([], []))
        self.assertEqual(both(PY, before, with_body(PY, "# compare("), extra=sources.Extra(assertions=(r"\bcompare\(",)))[0],
                         ["assertions-removed"])


class Table(unittest.TestCase):
    def test_languages_with_bodies_have_every_pattern(self):
        for item in languages.LANGUAGES:
            if item.style:
                self.assertTrue(item.suite and item.function and item.assertion, item.name)


if __name__ == "__main__":
    unittest.main()
