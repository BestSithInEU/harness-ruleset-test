"""What tests, skip markers and assertions look like in each language.

To support another language, add one `Language` to LANGUAGES. `sources.py` reads files
with it; `tamper.py` compares what it found.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# --- patterns ---------------------------------------------------------------
# Matched after comments and the contents of string literals are replaced by
# spaces, so text that only mentions a marker does not count. Gaps are bounded or
# possessive (`*+`): a large generated file must not make matching quadratic.

_C_COMMENTS = r"//[^\n]*|/\*.*?\*/"
_DOUBLE = r'"(?:\\.|[^"\\\n])*"'
_SINGLE = r"'(?:\\.|[^'\\\n])*'"
_CHAR = r"'(?:\\[^\n][^'\n]{0,8}|[^'\\\n])'"      # not a Rust lifetime
# [...] with up to two levels of brackets inside, as in `[Case(new[] { 1 })]`.
_BRACKETS = r"\[(?:[^\[\]]|\[(?:[^\[\]]|\[[^\[\]]*+\])*+\])*+\]"


def _nested_comment(depth: int) -> str:
    """A Rust block comment, which may hold others. An open one runs to the end."""
    inner = _nested_comment(depth - 1) if depth else r"/\*.*?(?:\*/|\Z)"
    return rf"/\*(?:[^*/]++|\*(?!/)|/(?!\*)|{inner})*+(?:\*/|\Z)"


_CS_NAMESPACE = r"(?:(?:NUnit|Xunit|Microsoft|TUnit)(?:\s*\.\s*\w+)*?\s*\.\s*)?"
# One attribute that marks a test, with the attributes that follow it, so that
# several `#[test_case]` or `[TestCase]` lines on one function count once.
_RS_TEST = (r"#(?=\[\s*(?:\w+\s*::\s*)*+(?:test|rstest|test_case|quickcheck|wasm_bindgen_test)\s*[\](])"
            rf"{_BRACKETS}(?:\s*#{_BRACKETS})*+")
_CS_TEST = (r"(?:^|\])[ \t]*(?=\[(?:[^\[\]\n]*,)?\s*" + _CS_NAMESPACE + r"(?:\w*(?:Fact|Theory|TestMethod)|Test|TestCase"
            rf"|TestCaseSource)(?:Attribute)?\s*[\](,]){_BRACKETS}(?:\s*{_BRACKETS})*+")
_CS_ATTRIBUTE = r"(?<!\w)\[(?:(?:[^\[\]]|\[[^\[\]]*+\]){0,1000}?,)?\s*" + _CS_NAMESPACE

# test_a, testAdd, test1 and test(), and any method such as testadd(self), but not
# a helper such as testdata().
_PY_TEST = (r"^[ \t]*(?:async[ \t]+)?def[ \t]+"
            r"(?=test(?:[_A-Z0-9]|[ \t]*\(|\w*[ \t]*\([ \t]*self\b))(?P<name>test\w*)")
# The condition comes first, or later with its name.
_PY_CONDITION = r"(?:(?:[^()]|\([^()]*+\)){0,500}?\bcondition\s*=)?\s*"
_PY_ALWAYS = _PY_CONDITION + r"(?:True|1|not\s+(?:False|0))\s*[,)]"
_PY_NEVER = _PY_CONDITION + r"(?:False|0|not\s+(?:True|1))\s*[,)]"
_PY_TUPLE = r"(?:\[[^\[\]]{0,500}+\]|\([^()]{0,500}+\))"
_PY_NO_CASES = (rf"\bmark\.parametrize\s*\(\s*(?:argnames\s*=\s*)?(?:\"[^\"]*\"|{_PY_TUPLE})\s*,"
                r"\s*(?:argvalues\s*=\s*)?(?:\[\s*\]|\(\s*\))\s*[,)]")

# `assert True`, `assert (1 == 1)`, `assert ("a", x)`: always true.
_PY_LITERAL = r"(?:True|\d+|\"[^\"]*\")"
_PY_CONSTANT = rf"{_PY_LITERAL}(?:\s*==\s*{_PY_LITERAL})?"
_PY_NOTHING = rf"\s*(?:{_PY_CONSTANT}|\(\s*{_PY_CONSTANT}\s*(?:,(?:[^()]|\([^()]*+\))*+)?\))\s*(?:,|$)"

# A regular expression, only where a value can start. Elsewhere `/` divides.
_JS_REGEX = (r"(?:(?<=[(,=:\[!&|?{;])|(?<==>)|^(?![ \t]*/>)|\breturn\b)[ \t]*"
             r"/(?![*/])(?:\\[^\n]|\[(?:\\[^\n]|[^\]\\\n])*+\]|[^/\\\[\n]){1,1000}+/")
# `todo` is left out: it runs nothing, so a test turned into one is a removed test.
_JS_TEST = (r"(?<![\w.$])(?:x?it|x?test|x?specify|fit(?=\s*\(\s*[\"`]))"
            r"(?:\s*\.\s*(?:only|skip|fixme|fail|each|concurrent|sequential|serial|failing|fails|skipIf|runIf|for)\b)*+"
            r"(?:\s*<.{0,1000}?>(?=\s*[(`]))?")
_JS_SUITE = r"(?<![\w.$])(?:[xf]?(?:describe|context|suite)|\w*[tT]est\s*\.\s*describe|\w+Describe)"
# What a marker hangs on, so `query.skip(10)` is not one: `it.concurrent`,
# `test.describe` or something like `const loginTest = test.extend(...)`.
_JS_CHAIN = (r"(?<![\w.$])(?:it|test|describe|suite|context|specify|\w*(?:Test|It|Describe))"
             r"(?:\s*\.\s*\w+)*?\s*\.\s*")
# `it["skip"]` is `it.skip`.
_JS_KEY = re.compile(r"(?<=[\w)])\[([\"'`])(skip|only|fixme|fails|failing|fail|todo)\1\]")
_JS_STRING = r'(?:"[^"]*"|`[^`]*`)'


# An assertion about nothing but constants holds always.
_LITERAL = r"(?:[Tt]rue|\d+|\"[^\"]*\")"
_REAL_ARGS = rf"\((?!\s*{_LITERAL}\s*(?:,\s*{_LITERAL}\s*)*\))"
# A helper that says it checks something: `check_total(x)`, `self.verifyOrder(x)`.
_CHECKER = (r"(?:(?<=\bself\.)|(?<=\bthis\.)|(?<![\w.$]))(?:\w*_)?"
            r"(?:[cC]heck|[vV]erify|[eE]nsure|[vV]alidate|[eE]xpect|[sS]hould)(?:_\w+|[A-Z]\w*)?\s*!?" + _REAL_ARGS)


@dataclass(frozen=True)
class Language:
    name: str
    suffixes: tuple[str, ...]
    # Comments (group "blank", removed whole) and string literals.
    literals: str
    # One match = one test definition, or "" for none. Group "name" is set where the
    # name is known, and finds tests that moved to another file.
    test: str
    skips: tuple[tuple[str, str], ...]     # (label shown to people, pattern)
    # The same, where a condition decides. New on an old test, it is reported too.
    maybe: tuple[tuple[str, str], ...] = ()
    # How the body of a definition is found: "indent" (Python), "braces", or "call", where
    # it is an argument. "" for a language without bodies. The patterns below need one.
    style: str = ""
    suite: str = ""        # what holds tests: a class, a module, a `describe`
    function: str = ""     # any function, to find helpers that hold assertions
    assertion: str = ""    # one that can fail: `assert True` is none
    # True where the patterns are ordinary code outside tests: `it(` or
    # `def test_connection`. Such languages are only read in files that match
    # test_globs or `test_files`.
    test_files_only: bool = False
    test_files: str = ""
    # True where only the skips are ordinary code outside tests, such as [Ignore].
    # They then count in test files and in files that hold a test.
    skips_need_tests: bool = False
    # Files the runner collects by default, or "" if any file will do. A test
    # moved out of such a file no longer runs.
    collected: str = ""


LANGUAGES = (
    Language(
        name="rust",
        suffixes=(".rs",),
        literals=rf'(?P<blank>//[^\n]*|{_nested_comment(4)})'
                 rf'|\bb?r(?P<h>#*)".*?(?:"(?P=h)|\Z)|"(?:\\.|[^"\\])*"|{_CHAR}',
        test=rf"{_RS_TEST}(?:[^;{{}}#]{{0,300}}?\bfn\s+(?P<name>\w+))?",
        style="braces",
        suite=r"\bmod\s+(?P<name>\w+)",
        function=r"\bfn\s+(?P<name>\w+)|\bmacro_rules!\s*(?P<name2>\w+)",
        assertion=(r"\b\w*assert\w*\s*!\s*" + _REAL_ARGS + r"|\b(?:\w*assert\w*|expect_err|unwrap_err)\s*\("
                   r"|\b(?:panic|unreachable)\s*!|" + _CHECKER),
        skips=(("#[ignore]", r"#\[\s*ignore\b"),
               ("#[cfg_attr(..., ignore)]", r"#\[\s*cfg_attr\s*\([^\]]{0,1000}?,\s*ignore\b"),
               ("#[should_panic]", r"#\[\s*should_panic\b"),
               # Never compiled. Covers the inner form #![cfg(any())] too.
               ("#[cfg(any())]", r"#!?\[\s*cfg\s*\(\s*(?:any\s*\(\s*\)|false)\s*\)")),
        maybe=(("#[cfg(...)]", r"#!?\[\s*cfg\s*\((?!\s*(?:test\s*\)|any\s*\([^\]]{0,1000}\btest\b))"),),
    ),
    Language(
        name="python",
        suffixes=(".py",),
        literals=rf'(?P<blank>#[^\n]*)|""".*?"""|\'\'\'.*?\'\'\'|{_DOUBLE}|{_SINGLE}',
        test=_PY_TEST,
        style="indent",
        suite=r"^[ \t]*class[ \t]+(?P<name>\w+)",
        function=r"^[ \t]*(?:async[ \t]+)?def[ \t]+(?P<name>\w+)",
        assertion=(r"\bassert\b(?!" + _PY_NOTHING + ")"
                   r"|\b(?:\w*assert\w+|\w+assert|raises|warns|deprecated_call(?=\s*\())\s*" + _REAL_ARGS +
                   r"|\bfail\s*\(|" + _CHECKER),
        # One with a real condition is under `maybe`.
        # `mark.skip` also covers `from pytest import mark`.
        skips=(("pytest.mark.skip", r"\bmark\.skip\b"),
               ("pytest.mark.skipif(True)", rf"\bmark\.skipif\s*\({_PY_ALWAYS}"),
               ("pytest.mark.xfail", r"\bmark\.xfail\b"),
               ("@unittest.skip", r"@\s*(?:unittest\.)?skip\b"),
               ("@unittest.skipIf(True)", rf"@\s*(?:unittest\.)?skipIf\s*\({_PY_ALWAYS}"),
               ("@unittest.skipUnless(False)", rf"@\s*(?:unittest\.)?skipUnless\s*\({_PY_NEVER}"),
               ("@unittest.expectedFailure", r"@\s*(?:unittest\.)?expectedFailure\b"),
               ("pytest.skip()", r"\bpytest\.skip\s*\("),
               ("pytest.xfail()", r"\bpytest\.xfail\s*\("),
               ("importorskip()", r"\bimportorskip\s*\("),
               ("skipTest()", r"\.skipTest\s*\("),
               ("raise SkipTest", r"\braise\s+(?:unittest\.)?(?:case\.)?SkipTest\b"),
               ("parametrize without cases", _PY_NO_CASES),
               ("__test__ = False", r"\b__test__\s*(?::\s*bool\s*)?=\s*False\b"),
               ("collect_ignore", r"\bcollect_ignore(?:_glob)?\b")),
        maybe=(("skipif", r"\bmark\.skipif\s*\("),
               ("skipIf", r"@\s*(?:unittest\.)?skip(?:If|Unless)\s*\("),
               # A decorator of the project's own.
               ("own skip decorator", r"@\s*(?:\w+\.)*(?!(?:skip|skipif|skipIf|skipUnless|xfail)\b)(?:\w+_)?"
                                      r"(?:skip|xfail)(?:if|If|_\w+)?\b")),
        test_files_only=True,
        test_files=r"(?:^|/)(?:tests?(?:[_A-Z0-9][^/]*)?|[^/]*_tests?|conftest)\.py$|(?:^|/)tests?/",
        collected=r"(?:^|/)(?:test_[^/]*|[^/]*_test)\.py$",
    ),
    Language(
        name="javascript/typescript",
        suffixes=(".js", ".jsx", ".mjs", ".cjs", ".ts", ".tsx", ".mts", ".cts"),
        literals=rf"(?P<blank>{_C_COMMENTS}|{_JS_REGEX})|{_DOUBLE}|{_SINGLE}|`(?:\\.|[^`\\])*`",
        # Up to the arguments. `sources.py` finds the name in them.
        test=rf"{_JS_TEST}\s*(?=[(`])(?P<name>)",
        style="call",
        suite=rf"{_JS_SUITE}(?:\s*\.\s*\w+)*+\s*(?=[(`])(?P<name>)",
        function=(r"\bfunction\s*\*?\s*(?P<name>\w+)\s*(?=\()|\b(?:const|let|var)\s+(?P<name2>\w+)\s*=\s*"
                  r"(?:async\b\s*)?(?=function\b|\(|\w+\s*=>)"),
        assertion=(r"(?<![\w$])(?:assert|expect|should)\w*(?:\s*\.\s*\w+)*\s*(?:<[^()\n]{0,300}>\s*)?"
                   + _REAL_ARGS + r"|\bExpect\s*<|\.\s*expect\s*\(" + r"|\.\s*should\b"
                   r"|(?<![\w.$])t\.(?!(?:skip|todo|test|context|plan|log|comment|end|pass|teardown|after|before)\b)"
                   r"\w+\s*\(|\b(?:get|find)(?:All)?By[A-Z]\w*\s*\(|\bwaitFor\w*\s*\(|" + _CHECKER),
        skips=((".skip", rf"{_JS_CHAIN}skip\s*[(.`<]"),
               # Playwright's marker for a broken test, and Vitest's for a suite.
               (".fixme", rf"{_JS_CHAIN}fixme\s*[(.`<]"),
               ("describe.todo", rf"(?<![\w.$])(?:describe|suite|context)(?:\s*\.\s*\w+)*?\s*\.\s*todo\s*\("),
               (".fail()", rf"{_JS_CHAIN}fail\s*[(.`<]"),
               (".only", rf"{_JS_CHAIN}only\s*[(.`<]"),
               (".fails", rf"{_JS_CHAIN}(?:fails|failing)\s*[(.`<]"),
               (".skipIf(true)", rf"{_JS_CHAIN}skipIf\s*\(\s*(?:true|1|!0|!false)\s*\)"),
               (".runIf(false)", rf"{_JS_CHAIN}runIf\s*\(\s*(?:false|0|!1|!true)\s*\)"),
               ("{ skip: true }", rf"(?<![\w.$])(?:it|test|describe|suite)(?:\.\w+)*\s*\(\s*{_JS_STRING}"
                                  rf"\s*,\s*\{{[^{{}}]{{0,500}}?\b(?:skip|todo|only|fails)\s*:\s*(?:true\b|[\"`])"),
               ("this.skip()", r"(?<![\w.$])(?:this|t|ctx)\.skip\s*\(\s*[)\"`]"),
               ("skip()", rf"{_JS_TEST}\s*\(\s*{_JS_STRING}\s*,\s*(?:async\s*)?\(\s*\{{[^{{}}]{{0,500}}?\bskip\b"),
               ("each without cases", r"\.\s*(?:each|for)\s*\(\s*\[\s*\]\s*\)\s*\("),
               ("xit()", r"(?<![\w.$])xit\s*[(.]"),
               ("xtest()", r"(?<![\w.$])xtest\s*[(.]"),
               ("xspecify()", r"(?<![\w.$])xspecify\s*[(.]"),
               ("xcontext()", r"(?<![\w.$])xcontext\s*[(.]"),
               ("xdescribe()", r"(?<![\w.$])xdescribe\s*[(.]"),
               # `fit(data)` can be a function under test.
               ("fit()", r"(?<![\w.$])fit(?:\s*\(\s*[\"`]|\s*\.\s*each\b)"),
               ("fdescribe()", r"(?<![\w.$])fdescribe\s*[(.]")),
        maybe=((".skipIf(...)", rf"{_JS_CHAIN}(?:skipIf|runIf)\s*\("),
               ("{ skip: ... }", rf"(?<![\w.$])(?:it|test|describe|suite)(?:\.\w+)*\s*\(\s*{_JS_STRING}"
                                 rf"\s*,\s*\{{[^{{}}]{{0,500}}?\bskip\s*:\s*(?!false\b|undefined\b)")),
        test_files_only=True,
        test_files=r"(?:^|/)(?:__tests__|tests?|e2e)/|[._-](?:test|spec|cy)\.\w+$",
    ),
    Language(
        name="csharp",
        suffixes=(".cs",),
        literals=rf'(?P<blank>{_C_COMMENTS})|""".*?"""|\$?@\$?"(?:[^"]|"")*"|{_DOUBLE}|{_CHAR}',
        test=rf"{_CS_TEST}(?:[^;{{}}()=\[]{{0,500}}?\b(?P<name>\w+)\s*(?:<[^<>\n]{{0,200}}>\s*)?\()?",
        style="braces",
        suite=r"\b(?:class|struct|record)\s+(?P<name>\w+)",
        function=(r"(?<=[\w>\]?])[ \t]+(?<!\bnew )(?<!\breturn )(?<!\bawait )(?P<name>(?!(?:if|for|foreach|while|switch"
                  r"|catch|using|lock|when|return)\b)\w+)\s*(?:<[^<>\n]{0,200}>\s*)?(?=\()"),
        assertion=(r"\b\w*(?:Assert|Should)\w*(?:\s*\.\s*(?!Pass\b|Ignore\b|Inconclusive\b|Skip)\w+)*\s*(?:<[^()\n]{0,200}>\s*)?"
                   + _REAL_ARGS + r"|\.\s*(?:Should|Verify|Received|DidNotReceive|MustHaveHappened|Throws)\w*"
                   r"|" + _CHECKER),
        # Inside an attribute only: `Skip = 10` is also ordinary paging code.
        skips=(("Skip =", rf"{_CS_ATTRIBUTE}\w*(?:Fact|Theory|Test|Data)\w*\s*\("
                          r"(?:[^\[\]]|\[[^\[\]]*+\]){0,1000}?"
                          r"\b(?:Skip|Ignore|IgnoreReason)\s*=(?!=)"),
               ("Explicit =", rf"{_CS_ATTRIBUTE}\w*(?:Fact|Theory|Test|Data)\w*\s*\("
                              r"(?:[^\[\]]|\[[^\[\]]*+\]){0,1000}?\bExplicit\s*=\s*true\b"),
               # TUnit.
               ("[Skip]", rf"{_CS_ATTRIBUTE}Skip(?:Attribute)?\s*\(\s*\""),
               ("[Ignore]", rf"{_CS_ATTRIBUTE}Ignore(?:Attribute)?\s*[\](,]"),
               ("[Explicit]", rf"{_CS_ATTRIBUTE}Explicit(?:Attribute)?\s*[\](,]"),
               ("Assert.Ignore()", r"\bAssert\.(?:Ignore|Inconclusive|Skip)\s*\(")),
        maybe=(("Assert.SkipWhen()", r"\b(?:Assert\.Skip(?:When|Unless)|Skip\.(?:If|IfNot|When|Unless|Test))\s*\("),
               ("[SkipIf]", rf"{_CS_ATTRIBUTE}(?:\w*Skip(?:If|When|Unless|On)\w*"
                             r"|Platform|OSCondition|Conditional(?:Fact|Theory))\s*[\](,]")),
        skips_need_tests=True,
    ),
    Language(
        name="cargo manifest",
        suffixes=("cargo.toml",),
        literals=rf"(?P<blank>#[^\n]*)|{_DOUBLE}|{_SINGLE}",
        test="",
        skips=(("test = false", r"(?:^|[{,.])[ \t]*(?:auto)?tests?\s*=\s*false\b"),),
    ),
    # Boundary violations that were there when the rule came. The list may only shrink.
    Language(
        name="dependency-cruiser baseline",
        suffixes=(".dependency-cruiser-known-violations.json",),
        literals=r"(?P<blank>(?!))",
        test="",
        skips=(("known violation", r'"rule"\s*:'),),
    ),
    Language(
        name="import-linter settings",
        suffixes=(".importlinter", "importlinter.toml", "pyproject.toml", "setup.cfg"),
        literals=r"(?P<blank>(?!))",
        test="",
        # Read from what `_ignored_imports` returns.
        skips=(("known violation", r"->"), ("known violation with *", r"^[^\n]*\*")),
    ),
    # A model of the `tla` pack. Each property it checks is a test.
    Language(
        name="tla+ model",
        suffixes=(".cfg",),
        literals=rf'(?P<blank>\\\*[^\n]*|\(\*.*?(?:\*\)|\Z))|{_DOUBLE}',
        test=r"^[ \t]*(?P<name>(?:INVARIANT|PROPERTY)[ \t]+\w+)",
        skips=(("CONSTRAINT", r"^[ \t]*(?:ACTION_)?CONSTRAINTS?\b"),
               ("CHECK_DEADLOCK FALSE", r"\bCHECK_DEADLOCK\s+FALSE\b")),
        test_files_only=True,
        test_files=r"(?:^|/)MC[^/]*\.cfg$",
    ),
)

# A test file in none of these languages, read only for the project's `test_definitions`.
OTHER = Language(
    name="other",
    suffixes=(),
    literals=r"(?P<blank>(?!))",
    test="",
    skips=(),
    style="braces",
    assertion=r"(?i:\w*(?:assert|expect|should|require|verify|check|fail|error)\w*)\s*\(",
    test_files_only=True,
)

FLAGS = re.MULTILINE | re.DOTALL


def blank_literals(language: Language, text: str, strings: bool = True) -> str:
    """Replace comments and, with `strings`, the contents of strings by spaces. Line
    breaks and the position of everything else stay the same."""
    def replace(match: re.Match[str]) -> str:
        found = match.group()
        blank = "\n".join(" " * len(line) for line in found.split("\n"))
        if match["blank"] is not None:
            return blank
        if not strings:
            return found
        if language.style == "indent" and "\n" in found:
            return '""' + blank[2:]  # a closing quote says nothing about indentation
        quote = "`" if found[0] == "`" else '"'
        return quote + blank[1:-1] + quote

    if strings and language.style == "call":
        text = _JS_KEY.sub(lambda found: f".{found[2]}   ", text)
    if _C_COMMENTS in language.literals:
        # No `/*` after the last `*/` can open a comment. Without this, each one is
        # searched to the end of the file. (`//*` is a line comment.)
        end = text.rfind("*/") + 1
        text = text[:end] + re.sub(r"(?<!/)/\*", " *", text[end:])
    return re.sub(language.literals, replace, text, flags=FLAGS)
