"""Read one version of a source file: its tests, what they assert and what skips them.

A test is followed by name, so `Case` holds what can be compared between two versions:
its text, the number of assertions and the markers that cover it. Everything here works
on text in which comments and strings are blanked, see `languages.py`.
"""

from __future__ import annotations

import re
import tomllib
from bisect import bisect_left, bisect_right
from collections import Counter
from configparser import ConfigParser
from configparser import Error as ConfigError
from dataclasses import dataclass, field
from functools import cached_property

from languages import FLAGS, Language, blank_literals

# Words that do nothing by themselves. A body of only these is empty.
_NOTHING = frozenset("pass return None undefined null void async await true false True False Ok Task "
                     "CompletedTask self".split())
_WORD = re.compile(r"\w+")
_CALL = re.compile(r"\b\w+(?=\s*!?\s*(?:(?:::\s*)?<[^()\n;]{0,200}>\s*)?\()|\b(?<=[(, ])\w+(?=\s*[,)])")
_TOKEN = re.compile(r"\w+|[^\w\s]")
# Blocks that never run, and those whose failure nobody hears of if a handler follows.
_NEVER = {"indent": r"^[ \t]*if[ \t]+(?:False|0)[ \t]*(?=:)", "braces": r"\bif\s*(?:\(\s*false\s*\)|false\b)\s*(?=\{)",
          "call": r"\bif\s*\(\s*(?:false|0)\s*\)\s*(?=\{)"}
_TRIES = {"indent": r"^[ \t]*(?:try[ \t]*|with[ \t]+(?:contextlib\.)?suppress\s*\(\s*(?:(?:Base)?Exception|AssertionError)\b[^:\n]*)(?=:)",
          "braces": r"\btry\s*(?=\{)", "call": r"\btry\s*(?=\{)"}
_LOG = r"\s*(?:(?:print|console\s*\.\s*\w+)\s*\([^\n]*)?\s*"
_SWALLOWS = {"indent": re.compile(r"[ \t]*except\b(?:[^:\n]*\b(?:Exception|BaseException|AssertionError)\b[^:\n]*|[ \t]*)(?=:)"),
             "braces": re.compile(r"\s*catch\s*(?:\(\s*(?:System\.)?Exception\b[^()]*\)\s*)?\{" + _LOG + r"\}"),
             "call": re.compile(r"\s*catch\s*(?:\([^()]*\)\s*)?\{" + _LOG + r"\}")}
# Bodies that are only this similar are the same test under a new name.
SIMILAR = 0.5


@dataclass(frozen=True)
class Case:
    """One named test."""

    name: str
    where: tuple[str, ...] = ()             # the classes or suites around it
    text: str = ""                          # its body, without comments and layout
    known: bool = False                     # whether there is a body to look at
    empty: bool = False
    direct: int = 0                         # assertions written in the body
    calls: frozenset[str] = frozenset()     # functions it calls or passes on
    skips: frozenset[str] = frozenset()     # labels of the markers that cover it
    maybe: frozenset[str] = frozenset()     # the same, where a condition decides
    collected: bool = True                  # False: its class is none the runner looks in

    @cached_property
    def tokens(self) -> Counter[str]:
        return Counter(_WORD.findall(self.text))

    def assertions(self, helpers: set[str]) -> int:
        """Those in the body, and calls of helpers that hold one."""
        return self.direct + len(self.calls & helpers)

    def similarity(self, other: Case) -> float:
        total = self.tokens.total() + other.tokens.total()
        return 2 * (self.tokens & other.tokens).total() / total if total else 0.0


@dataclass
class Source:
    """What one version of a file holds."""

    tests: int = 0
    cases: list[Case] = field(default_factory=list)      # the named ones, in order
    # (label, the tests it covers) of each marker
    markers: list[tuple[str, range]] = field(default_factory=list)
    # Other functions: whether the body holds an assertion, and what it calls.
    helpers: dict[str, tuple[bool, frozenset[str]]] = field(default_factory=dict)

    # Rust examples in `///` comments: those that are run or compiled, and other blocks.
    doc_tests: int = 0
    other_blocks: int = 0

    @property
    def names(self) -> Counter[str]:
        return Counter(case.name for case in self.cases)


@dataclass
class _Item:
    """A definition in the text."""

    kind: str                       # "test", "suite" or "function"
    name: str
    start: int                      # with the attributes in front of a Rust or C# test
    end: int
    body: tuple[int, int] | None    # None: there is none, or it is elsewhere
    place: int                      # of the name


@dataclass(frozen=True)
class Extra:
    """What the settings add: `test_definitions` and `assertion_patterns`, and the pytest
    markers that the project's commands leave out."""

    tests: tuple[str, ...] = ()
    assertions: tuple[str, ...] = ()
    left_out: tuple[str, ...] = ()


def read_source(language: Language | None, text: str | None, extra: Extra = Extra(), path: str = "") -> Source:
    if not language or not text:
        return Source()
    if language.name == "import-linter settings":
        text = _ignored_imports(text)
    return _Reader(language, text, extra, path).read()


def asserting(sources: list[Source]) -> set[str]:
    """Names of functions that hold an assertion, or call one that does."""
    known = {name for item in sources for name, (direct, _) in item.helpers.items() if direct}
    for _ in range(2):
        known |= {name for item in sources for name, (_, calls) in item.helpers.items() if calls & known}
    return known


class _Reader:
    def __init__(self, language: Language, text: str, extra: Extra, path: str) -> None:
        self.language, self.text, self.extra, self.path = language, text, extra, path
        self.code = blank_literals(language, text)
        self.pairs, self.outer = brackets(self.code) if language.style else ({}, [])

    def read(self) -> Source:
        language, code = self.language, self.code
        tests, unnamed = self._tests()
        if not language.style:
            source = Source(len(tests) + unnamed, [Case(item.name) for item in tests])
            for label, pattern in language.skips:
                for _ in re.finditer(pattern, code, FLAGS):
                    source.markers.append((label, range(0)))
            return source

        suites = self._definitions("suite", language.suite)
        functions = self._definitions("function", language.function)
        taken = {item.place for item in tests}
        functions = [item for item in functions if item.place not in taken]
        if language.style == "indent":
            tests, functions = self._python_tests(tests, functions, suites)
        self.tests = sorted(tests, key=lambda item: item.start)
        self.items = sorted([*tests, *suites, *functions], key=lambda item: (item.start, -item.end))
        self.starts = [item.start for item in self.items]
        self.test_starts = [item.start for item in self.tests]
        self._set_parents()

        source = Source(len(tests) + unnamed)
        if language.name == "rust":
            source.doc_tests, source.other_blocks = _doc_tests(self.text)
        maybe: list[tuple[str, range]] = []
        for label, pattern in language.skips:
            for match in re.finditer(pattern, code, FLAGS):
                source.markers.append((label, self._covered(match.start())))
        for label, pattern in language.maybe:
            maybe += [(label, self._covered(match.start())) for match in re.finditer(pattern, code, FLAGS)]
        for label, certain, covered in self._more_markers():
            (source.markers if certain else maybe).append((label, covered))
        skips, unsure = self._labels(source.markers), self._labels(maybe)
        not_collected = self._not_collected()
        source.cases = [self._case(item, frozenset(skips[index]), frozenset(unsure[index]), not_collected)
                        for index, item in enumerate(self.tests)]
        for index, item in enumerate(self.items):
            # What a test defines within itself is part of its own body.
            if item.kind == "function" and item.body and not self._in_test(index):
                start, end = item.body
                direct, calls = source.helpers.get(item.name, (False, frozenset()))
                source.helpers[item.name] = (
                    direct or self._assertions(start, end) > 0, calls | self._calls(start, end))
        return source

    # --- code that checks nothing

    def _never(self) -> list[tuple[int, int]]:
        """Blocks under `if False`."""
        return [body for match in re.finditer(_NEVER[self.language.style], self.code, FLAGS)
                if (body := self._block(match.end()))]

    def _swallowed(self) -> list[tuple[int, int]]:
        """Blocks of a `try` with a handler that does nothing about a failed assertion."""
        found, style = [], self.language.style
        for match in re.finditer(_TRIES[style], self.code, FLAGS):
            body = self._block(match.end())
            if not body:
                continue
            handler = _SWALLOWS[style].match(self.code, body[1] + (style != "indent"))
            if handler and style == "indent":
                inner = self._block(handler.end())
                handler = inner and (_NOTHING.issuperset(_WORD.findall(self.code, *inner))
                                     or re.compile(_LOG).fullmatch(self.code, *inner))
            if handler or "suppress" in match[0]:
                found.append(body)
        return found

    def _block(self, at: int) -> tuple[int, int] | None:
        if self.language.style == "indent":
            return self._indented(at)[0]
        return (at + 1, self.pairs[at]) if at in self.pairs else None

    @cached_property
    def _live(self) -> str:
        """The code without those blocks."""
        parts, done = [], 0
        for start, end in sorted(self._never() + self._swallowed()):
            if end > done:
                start = max(start, done)
                parts += [self.code[done:start], " " * (end - start)]
                done = end
        return "".join(parts) + self.code[done:]

    # --- definitions

    def _tests(self) -> tuple[list[_Item], int]:
        """(named tests, number of tests without a name)"""
        language, found, unnamed = self.language, [], 0
        for match in re.finditer(language.test, self.code, FLAGS) if language.test else ():
            start = match.start()
            if language.style == "call":
                item = self._call(match.end(), start, "test", match.group())
                if item is None:
                    continue
                if not item.name:
                    unnamed += 1
                    continue
                found.append(item)
            elif not match["name"]:
                unnamed += 1
            else:
                if language.name == "csharp":
                    start = self.code.index("[", start)
                body, end = self._body(match.end("name")) if language.style else (None, match.end())
                name = self.text[slice(*match.span("name"))]
                found.append(_Item("test", name, start, end, body, match.start("name")))
        places = {item.place for item in found}
        for pattern in self.extra.tests:
            for match in re.finditer(pattern, self.text, re.MULTILINE):
                place = match.start(1)
                if self._is_code(match.start()) and match[1] and place not in places:
                    places.add(place)
                    body, end = self._wrapped_body(match)
                    found.append(_Item("test", _plain_name(match[1]), match.start(), end, body, place))
        return found, unnamed

    def _definitions(self, kind: str, pattern: str) -> list[_Item]:
        found = []
        for match in re.finditer(pattern, self.code, FLAGS) if pattern else ():
            if kind == "suite" and self.language.style == "call":
                item = self._call(match.end(), match.start(), kind, "")
                if item:
                    found.append(item)
                continue
            group = "name" if match["name"] else "name2"
            body, end = self._body(match.end(group))
            if body:
                found.append(_Item(kind, match[group], match.start(), end, body, match.start(group)))
        return found

    def _call(self, at: int, start: int, kind: str, head: str) -> _Item | None:
        """A JavaScript test or suite, from the arguments that start `at`."""
        code = self.code
        if re.search(r"\b(?:each|for|skipIf|runIf)\s*(?:<.*>)?\s*$", head or code[start:at], re.DOTALL):
            # The first arguments are the cases or the condition; the next are the test.
            after = code.find("`", at + 1) + 1 if code[at] == "`" else self.pairs.get(at, -1) + 1
            opening = re.compile(r"\s*\(").match(code, after) if after else None
            if not opening:
                return _Item(kind, "", start, at + 1, None, at)
            at = opening.end() - 1
        end = self.pairs.get(at)
        if code[at] != "(" or end is None:
            return _Item(kind, "", start, at + 1, None, at)
        if not code[at + 1:end].strip():
            return None     # `await test()` calls something
        name = re.compile(r"\s*(\"[^\"]*\"|`[^`]*`)\s*(,?)").match(code, at + 1)
        if head and re.search(r"\b(?:skip|fixme|fail)\s*$", head):
            # `test.skip(condition, "reason")` in a test or a suite defines nothing.
            title = name if name and name[2] else re.compile(
                r"\s*[\w.]+\s*,\s*(?:async\b|function\b|\(|\w+\s*(?:=>|\)))").match(code, at + 1)
            if not title:
                return None
        rest = name.end() if name else at + 1
        function = re.compile(r"=>\s*|\bfunction\b[^{}()]*").search(code, rest, end)
        body = (rest, end)
        if function:
            opening = function.end()
            if function[0].startswith("function"):
                opening = self._skip_to("{", opening)
            if opening < end and code[opening] == "{":
                body = (opening + 1, min(self.pairs.get(opening, end), end))
            elif function[0].startswith("=>"):
                body = (opening, end)
        text = self.text[slice(*name.span(1))] if name else ""
        return _Item(kind, _plain_name(text) if text else "", start, end + 1, body, name.start(1) if name else at)

    def _skip_to(self, char: str, at: int) -> int:
        """The next `char` that is not within brackets, or the end."""
        for _ in range(20):
            found = re.compile(r"[(\[{;]").search(self.code, at)
            if not found:
                break
            if found[0] == char:
                return found.start()
            if found[0] == ";" or found.start() not in self.pairs:
                break
            at = self.pairs[found.start()] + 1
        return len(self.code)

    def _body(self, at: int) -> tuple[tuple[int, int] | None, int]:
        """(the body of the definition whose name ends `at`, its end)"""
        code, style = self.code, self.language.style
        if style == "indent":
            return self._indented(at)
        if style == "call":  # a function or a variable that holds one
            opening = re.compile(r"\bfunction\b[^{}()]*\(|\(|\w+\s*=>").search(code, at)
            if not opening:
                return None, at
            if opening[0].endswith("("):
                at = self.pairs.get(opening.end() - 1, at)
            found = re.compile(r"[^{};]{0,300}?(\{|=>\s*\{?)").match(code, at)
            if not found:
                return None, at
            if found[1].endswith("{"):
                end = self.pairs.get(found.end() - 1)
                return ((found.end(), end), end + 1) if end else (None, at)
            end = self._statement_end(found.end())
            return (found.end(), end), end
        for _ in range(20):
            found = re.compile(r"[(\[{;]|=>").search(code, at)
            if not found or found[0] == ";":
                return None, at
            if found[0] == "=>":
                end = self._statement_end(found.end())
                return (found.end(), end), end
            end = self.pairs.get(found.start())
            if end is None:
                return None, at
            if found[0] == "{":
                return (found.end(), end), end + 1
            at = end + 1
        return None, at

    def _statement_end(self, at: int) -> int:
        for _ in range(200):
            found = re.compile(r"[(\[{;)\]}]").search(self.code, at)
            if not found:
                break
            if found[0] not in "([{" or found.start() not in self.pairs:
                return found.start()
            at = self.pairs[found.start()] + 1
        return at

    def _indented(self, at: int) -> tuple[tuple[int, int] | None, int]:
        code = self.code
        line = code.rfind("\n", 0, at) + 1
        indent = _indent(code, line)
        for _ in range(20):
            found = re.compile(r"[(\[{:]").search(code, at, at + 500)
            if not found:
                return None, at
            if found[0] == ":":
                break
            at = self.pairs.get(found.start(), found.start()) + 1
        else:
            return None, at
        begin = found.end()
        end = code.find("\n", begin)
        while end >= 0:
            start = end + 1
            index = bisect_right(self.outer, (start,)) - 1
            if index >= 0 and self.outer[index][1] >= start:
                end = code.find("\n", self.outer[index][1])     # a line within brackets
                continue
            end = code.find("\n", start)
            if code[start:end if end >= 0 else None].strip() and _indent(code, start) <= indent:
                return (begin, start), start
        return (begin, len(code)), len(code)

    def _wrapped_body(self, match: re.Match[str]) -> tuple[tuple[int, int] | None, int]:
        """The body of a test found with a pattern of the project's own: the rest of the
        brackets that the pattern opened, or the next block."""
        opened = [at for at in range(match.start(), match.end()) if self.pairs.get(at, -1) >= match.end()]
        if opened:
            end = self.pairs[opened[-1]]
            block = re.compile(r"[\w\s*.:<>-]{0,100}\{").match(self.code, end + 1)
            if not block or self.language.style == "call":
                return (match.end(), end), end + 1
            start, end = block.end(), self.pairs.get(block.end() - 1, end)
            return (start, end), end + 1
        if self.language.style == "indent":
            return self._indented(match.end(1))
        found = self._skip_to("{", match.end())
        end = self.pairs.get(found)
        return ((found + 1, end), end + 1) if end else (None, match.end())

    def _python_tests(self, tests: list[_Item], functions: list[_Item], suites: list[_Item]
                      ) -> tuple[list[_Item], list[_Item]]:
        """Leave out what pytest does not collect, and add `def testfoo()` if it asserts."""
        if re.search(r"(?:^|/)conftest\.py$", self.path):
            for item in tests:
                item.kind = "function"
            return [], functions + tests
        end = 0
        for item in sorted((*tests, *functions), key=lambda item: item.start):
            if item.start < end:
                item.kind = "function"      # within another function
                continue
            end = item.end
            if item.kind == "function" and item.body and re.match(r"test\w", item.name) and self._assertions(*item.body):
                item.kind = "test"
                tests.append(item)
        starts = sorted(item.start for item in (*tests, *functions, *suites))
        fixtures = set()
        for match in re.finditer(r"^[ \t]*@[ \t]*(?:\w+\.)?(?:yield_)?fixture\b", self.code, FLAGS):
            index = bisect_left(starts, match.end())
            if index < len(starts):
                fixtures.add(starts[index])
        for item in tests:
            if item.start in fixtures:
                item.kind = "function"
        everything = {id(item): item for item in (*tests, *functions)}.values()
        return ([item for item in everything if item.kind == "test"],
                [item for item in everything if item.kind == "function"])

    # --- markers

    def _set_parents(self) -> None:
        self.parents: list[int] = []
        stack: list[int] = []
        for index, item in enumerate(self.items):
            while stack and self.items[stack[-1]].end <= item.start:
                stack.pop()
            self.parents.append(stack[-1] if stack else -1)
            stack.append(index)

    def _in_test(self, index: int) -> bool:
        while (index := self.parents[index]) >= 0:
            if self.items[index].kind == "test":
                return True
        return False

    def _around(self, at: int) -> _Item | None:
        """The innermost definition that `at` is in."""
        index = bisect_right(self.starts, at) - 1
        while index >= 0 and self.items[index].end <= at:
            index = self.parents[index]
        return self.items[index] if index >= 0 else None

    def _tests_in(self, item: _Item | None) -> range:
        if item is None:
            return range(len(self.tests))
        if item.kind == "function":
            return range(0)
        start = bisect_left(self.test_starts, item.start)
        return range(start, start + 1 if item.kind == "test" else bisect_left(self.test_starts, item.end))

    def _next(self, at: int) -> _Item | None:
        index = bisect_left(self.starts, at)
        return self.items[index] if index < len(self.items) else None

    def _covered(self, at: int) -> range:
        """The tests that a marker skips."""
        around = self._around(at)
        style = self.language.style
        if style == "indent":
            return self._covered_in_python(at, around)
        if around and around.kind == "test":
            return self._tests_in(around)
        if style == "braces":
            if self.code[at] == "[" or self.code.startswith("#[", at):
                return self._tests_in(following) if (following := self._attached(at)) else range(0)
            return self._tests_in(around) if self.code[at] == "#" else range(0)
        return self._tests_in(around)

    def _covered_in_python(self, at: int, around: _Item | None) -> range:
        code = self.code
        index = bisect_right(self.outer, (at,)) - 1
        inside = index >= 0 and self.outer[index][1] > at
        line = code.rfind("\n", 0, self.outer[index][0] if inside else at) + 1
        if re.compile(r"[ \t]*@").match(code, line):
            whole = re.fullmatch(r"[ \t]*@?[ \t]*(?:\w+\.)*", code[line:at])
            following = self._next(at)
            return self._tests_in(following) if whole and following else range(0)
        # A marker in a variable covers what uses the variable, see `_more_markers`.
        name = re.compile(r"[ \t]*(\w+)[ \t]*(?::[^=\n]*)?=").match(code, line)
        if name and name[1] not in ("pytestmark", "__test__") and code.startswith(("mark.", "collect"), at):
            return range(0)
        return self._tests_in(around)

    def _attached(self, at: int) -> _Item | None:
        """What an attribute in front of a definition belongs to."""
        following = self._next(at)
        while following and at < following.start:
            found = re.compile(r"[(\[;{}]").search(self.code, at, following.start)
            if not found:
                return following
            if found[0] in ";{}" or found.start() not in self.pairs:
                return None
            at = self.pairs[found.start()] + 1
        return following

    def _more_markers(self) -> list[tuple[str, bool, range]]:
        """(label, whether it always skips, what it covers) of markers that one pattern
        cannot describe."""
        name, code = self.language.name, self.code
        found = [("if False", True, self._starting_in(start, end)) for start, end in self._never()]
        found = [item for item in found if item[2]]
        if name == "python":
            # variable -> whether its marker needs no condition
            known = {match[1]: match[2] in ("skip", "xfail") for match in re.finditer(
                r"^[ \t]*(\w+)\s*=\s*(?:pytest\.)?(?:mark|unittest)\.((?:skip|xfail)\w*)", code, FLAGS)
                if match[1] != "pytestmark"}
            for use in re.finditer(r"@[ \t]*(?:\w+\.)*(\w+)|\bpytestmark\s*=([^\n]*)", code) if known else ():
                for word in dict.fromkeys(_WORD.findall(use[1] or use[2])):
                    if word in known:
                        found.append((f"@{word}", known[word], self._covered(use.start())))
            imports = " ".join(re.findall(r"^[ \t]*from[ \t]+pytest[ \t]+import\b([ \t]*\([^()]*\)|[^\n]*)", code, FLAGS))
            for word in {"skip", "xfail"}.intersection(_WORD.findall(imports)):
                found += [(f"pytest.{word}()", True, self._covered(use.start()))
                          for use in re.finditer(rf"(?<![\w.@]){word}\s*\(", code)]
            for word in self.extra.left_out:
                found += [(f"mark.{word} (left out by -m)", False, self._covered(use.start()))
                          for use in re.finditer(rf"\bmark\.{word}\b", code)]
        elif name == "javascript/typescript":
            known = {match[1] for match in re.finditer(
                r"\b(?:const|let|var)\s+(\w+)\s*=[^;\n]{0,200}?\b(?:it|test|describe)\s*\.\s*"
                r"(?:skip|fixme|todo)\b(?!\s*[(.`<])", code)}
            for use in re.finditer(r"(?<![\w.$])(\w+)\s*\(", code) if known else ():
                if use[1] in known:
                    found.append((f"{use[1]}()", False,
                                  self._starting_in(use.start(), self.pairs.get(use.end() - 1, use.end()))))
            # `(cond ? describe.skip : describe)("a", ...)`
            for use in re.finditer(r"\((?=(?:[^()]|\([^()]{0,200}+\)){0,300}?\b(?:describe|suite)\s*\.\s*(?:skip|fixme)\s*[:)])", code):
                opening = re.compile(r"\s*\(").match(code, self.pairs.get(use.start(), use.start()) + 1)
                if opening:
                    covered = self._starting_in(use.start(), self.pairs.get(opening.end() - 1, 0))
                    found.append(("? describe.skip", False, covered))
        elif name == "csharp":
            for certain, start, end in _switched_off(code):
                if covered := self._starting_in(start, end):
                    found.append(("#if false" if certain else "#if", certain, covered))
        return found

    def _starting_in(self, start: int, end: int) -> range:
        return range(bisect_left(self.test_starts, start), bisect_left(self.test_starts, end))

    def _labels(self, markers: list[tuple[str, range]]) -> list[set[str]]:
        """The labels that cover each test."""
        result: list[set[str]] = [set() for _ in self.tests]
        spans: dict[str, set[tuple[int, int]]] = {}
        for label, covered in markers:
            spans.setdefault(label, set()).add((covered.start, covered.stop))
        for label, found in spans.items():
            done = 0
            for start, stop in sorted(found):
                for index in range(max(start, done), stop):
                    result[index].add(label)
                done = max(done, stop)
        return result

    def _not_collected(self) -> set[int]:
        """Starts of the classes in which a runner with default settings finds no tests."""
        code, result = self.code, set()
        suites = [item for item in self.items if item.kind == "suite"]
        if self.language.name == "python":
            own_init = {id(self.items[parent]) for item, parent in zip(self.items, self.parents)
                        if parent >= 0 and item.name == "__init__"}
            for item in suites:
                bases = re.compile(r"\s*\(\s*(?!object\b)\w").match(code, item.place + len(item.name))
                if not bases and (not item.name.startswith("Test") or id(item) in own_init):
                    result.add(item.start)
        elif self.language.name == "csharp":
            marked = {id(self._attached(match.start("at"))) for match in re.finditer(
                r"(?P<at>\[)[^\[\]]{0,1000}?\bTestClass(?:Attribute)?\s*[\](,]", code)}
            result = {item.start for item in suites if id(item) not in marked}
        return result

    # --- bodies

    def _case(self, item: _Item, skips: frozenset[str], maybe: frozenset[str], not_collected: set[int]) -> Case:
        where, collected = [], True
        index = bisect_left(self.starts, item.start)
        while self.items[index] is not item:
            index += 1
        parent = self.parents[index]
        if parent >= 0 and self.items[parent].start in not_collected:
            collected = self.language.name == "csharp" and "TestMethod" not in self.code[item.start:item.place]
        while parent >= 0:
            where.append(self.items[parent].name)
            parent = self.parents[parent]
        if not item.body:
            return Case(item.name, tuple(where), skips=skips, maybe=maybe, collected=collected)
        start, end = item.body
        end = self._live_end(start, end)
        empty = _NOTHING.issuperset(_WORD.findall(self.code, start, end))
        return Case(item.name, tuple(where), self._plain_text(start, end), True, empty,
                    self._assertions(start, end), self._calls(start, end), skips, maybe, collected)

    def _live_end(self, start: int, end: int) -> int:
        """Where a body stops: at a plain `return` that nothing precedes on its level."""
        code = self.code
        if self.language.style == "indent":
            first = re.compile(r"\n([ \t]*)\S").search(code, start, end)
            found = first and re.compile(
                rf"^{first[1]}return[ \t]*(?:None)?[ \t]*$", re.MULTILINE).search(code, start, end)
            return found.start() if found else end
        pattern = re.compile(r"[(\[{]|\breturn\s*(?:;|Ok\(\(\)\);|Task\.CompletedTask;|(?=\n))")
        at = start
        while found := pattern.search(code, at, end):
            if found[0][0] not in "([{":
                return found.start()
            at = max(self.pairs.get(found.start(), 0), found.start()) + 1
        return end

    def _calls(self, start: int, end: int) -> frozenset[str]:
        # One character more on each side, for `it("a", helper)`.
        return frozenset(_CALL.findall(self._live, max(start - 1, 0), end + 1))

    def _assertions(self, start: int, end: int) -> int:
        count = 0
        if self.language.assertion:
            count = sum(1 for _ in self._assertion.finditer(self._live, start, end))
        for pattern in self.extra.assertions:
            count += sum(1 for match in re.compile(pattern, re.MULTILINE).finditer(self.text, start, end)
                         if self._is_code(match.start()) and not self._live[match.start()].isspace())
        return count

    @cached_property
    def _assertion(self) -> re.Pattern[str]:
        return re.compile(self.language.assertion, FLAGS)

    @cached_property
    def _bare(self) -> str:
        return blank_literals(self.language, self.text, strings=False)

    def _plain_text(self, start: int, end: int) -> str:
        return " ".join(_TOKEN.findall(re.sub(r"['`]", '"', self._bare[start:end])))

    def _is_code(self, at: int) -> bool:
        """False within a comment or a string."""
        return self.code[at] == self.text[at] or self.text[at] in "'`"


def brackets(code: str) -> tuple[dict[int, int], list[tuple[int, int]]]:
    """(opening -> closing position, the pairs that are in no other)"""
    pairs: dict[int, int] = {}
    outer: list[tuple[int, int]] = []
    stack: list[tuple[str, int]] = []
    open_now: Counter[str] = Counter()
    closes = {")": "(", "]": "[", "}": "{"}
    for match in re.finditer(r"[(){}\[\]]", code):
        char, at = match[0], match.start()
        if char not in closes:
            stack.append((char, at))
            open_now[char] += 1
            continue
        wanted = closes[char]
        while open_now[wanted]:  # an opening one without its partner is dropped
            opened, start = stack.pop()
            open_now[opened] -= 1
            if opened == wanted:
                pairs[start] = at
                if not stack:
                    outer.append((start, at))
                break
    return pairs, outer


def _doc_tests(text: str) -> tuple[int, int]:
    """(examples that `cargo test --doc` takes, other code blocks) in Rust comments."""
    count, others, fence = 0, 0, ""
    for match in re.finditer(r"^[ \t]*//[/!][ \t]*(```+|~~~+)([^\n]*)", text, re.MULTILINE):
        if fence:
            if match[1].startswith(fence) and not match[2].strip():
                fence = ""
            continue
        fence = match[1]
        tags = [tag for tag in re.split(r"[\s,{}]+", match[2]) if tag]
        if all(re.fullmatch(r"rust|should_panic|no_run|compile_fail|test_harness|edition\d+|E\d+", tag) for tag in tags):
            count += 1
        else:
            others += 1
    return count, others


def _indent(code: str, line: int) -> int:
    end = line
    while end < len(code) and code[end] in " \t":
        end += 1
    return len(code[line:end].expandtabs())


def _switched_off(code: str) -> list[tuple[bool, int, int]]:
    """(whether always, start, end) of C# that is under an `#if`."""
    result, stack = [], []
    for match in re.finditer(r"^[ \t]*#[ \t]*(if|elif|else|endif)\b[ \t]*([^\n]*)", code, FLAGS):
        if match[1] != "if" and stack:
            condition, start = stack.pop()
            if condition:
                result.append((condition in ("false", "!true"), start, match.start()))
        if match[1] in ("if", "elif"):
            stack.append((match[2].strip(), match.end()))
        elif match[1] == "else":
            stack.append(("", match.end()))
    return result


def _ignored_imports(text: str) -> str:
    """The imports that contracts of import-linter ignore, one per line."""
    keys = ("ignored_imports", "ignore_imports")  # the second one before version 2.18
    found: list[str] = []

    def collect(value: object) -> None:
        if isinstance(value, dict):
            for key, inner in value.items():
                if key in keys and isinstance(inner, list):
                    found.extend(str(item) for item in inner)
                else:
                    collect(inner)
        elif isinstance(value, list):
            for inner in value:
                collect(inner)

    try:
        collect(tomllib.loads(text))
    except tomllib.TOMLDecodeError:
        parser = ConfigParser(interpolation=None, strict=False)
        try:
            parser.read_string(text)
        except ConfigError:
            return ""  # import-linter cannot read it either
        for section in parser.sections():
            for key in keys:
                found += parser.get(section, key, fallback="").splitlines()
    return "\n".join(line.strip() for line in found if line.strip())


def _plain_name(name: str) -> str:
    """A test name without its quotes, so that another quote style is the same."""
    if name[0] in "'\"`" and name[-1] == name[0]:
        name = re.sub(r"\\(['\"`])", r"\1", name[1:-1])
    return name
