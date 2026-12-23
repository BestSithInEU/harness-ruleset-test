"""Settings of test runners: what changed, and whether it can keep tests from running.

Settings are compared per folder and runner, not per file, so that moving them from
`setup.cfg` to `pyproject.toml` is no change. Patterns are tried on the test files that
exist: one that excludes nothing is harmless. What is computed in code is only listed.
"""

from __future__ import annotations

import ast
import configparser
import fnmatch
import json
import re
import shlex
import tomllib
from collections.abc import Iterable
from pathlib import Path

from languages import LANGUAGES, blank_literals
from sources import brackets

# Files that can change which tests run. Matched at any depth.
FILES = (
    "**/pytest.ini", "**/.pytest.ini", "**/pytest.toml", "**/.pytest.toml", "**/conftest.py",
    "**/setup.cfg", "**/tox.ini",
    "**/vitest.config.*", "**/vitest.workspace.*", "**/vite.config.*", "**/jest.config.*",
    "**/.mocharc*", "**/playwright.config.*", "**/.config/nextest.toml", "**/*.runsettings",
    # Only when the part about tests changes, see _test_part.
    "**/pyproject.toml", "**/package.json",
    "**/*.csproj", "**/Directory.Build.props", "**/Directory.Build.targets",
)
# The first one that has pytest settings counts.
_PYTEST = ("pytest.toml", ".pytest.toml", "pytest.ini", ".pytest.ini", "pyproject.toml", "tox.ini", "setup.cfg")
_PYTEST_FLAGS = ("-k", "-m", "--deselect", "--ignore", "--ignore-glob", "--lf", "--last-failed", "--sw", "--stepwise",
                 "--co", "--collect-only")
# In code of a conftest.py. Skip markers there are found like all others.
_CONFTEST = (
    ("deselects tests", r"\bpytest_deselected\b|\bitems\s*\[\s*:\s*\]\s*=|\bitems\.(?:clear|remove|pop)\s*\("
                        r"|\bdel\s+items\b"),
    ("has a hook that can leave tests out",
     r"\bdef\s+pytest_(?:ignore_collect|pyfunc_call|runtest_protocol|runtestloop|pycollect_makeitem)\b"),
    ("changes results", r"\bexitstatus\s*=(?!=)|\.outcome\s*=(?!=)"),
)
_JS_TOOLS = {"vitest": ("vitest.config.", "vitest.workspace.", "vite.config."), "jest": ("jest.config.",),
             "mocha": (".mocharc",), "playwright": ("playwright.config.",)}
_JS_FILTERS = ("grep", "grepInvert", "fgrep", "invert", "testNamePattern")
_JS_EXCLUDE = ("exclude", "testPathIgnorePatterns", "testIgnore", "ignore")
_JS_INCLUDE = ("include", "testMatch", "testRegex", "spec")
_JS_FOLDERS = ("testDir", "roots", "dir")
_JS_FLAGS = re.compile(r"(?:^|\s)(-t|-g|-k|--grep(?:-invert)?|--fgrep|--invert|--testNamePattern|--testPathIgnorePatterns"
                       r"|--exclude|--ignore|--deselect|--onlyChanged|--changed|--shard)(?=[\s=]|$)"
                       r"[\s=]*(\"[^\"]*\"|'[^']*'|[^\s-]\S*)?")
_ALWAYS_PASSES = re.compile(r"(?:\|\||;)\s*(?:true|:|exit 0|echo\b[^&|;]*)\s*$|^\s*(?:true|:|exit 0|echo\b[^&|;]*)\s*$")
_CS_TEST = re.compile(r"\[\s*(?:\w*Fact|\w*Theory|Test|TestCase|\w*TestMethod)\b")

Versions = dict[str, tuple[str | None, str | None]]    # path -> (before, after)
TestPaths = list[tuple[str, str]]    # (original, current), one per destination of a split


def changed(path: str, old: str | None, new: str | None) -> bool:
    """Whether the part about tests is another."""
    if old == new:
        return False
    try:
        return _test_part(path, old) != _test_part(path, new)
    except (ValueError, AttributeError):  # not valid, or not the usual shape
        return True


def _test_part(path: str, text: str | None) -> object:
    """All of a settings file, except of those that mostly hold other things."""
    name = _name(path)
    if name == "pyproject.toml":
        return tomllib.loads(text or "").get("tool", {}).get("pytest")
    if name == "package.json":
        data = json.loads(text or "{}")
        scripts = {key: value for key, value in data.get("scripts", {}).items() if "test" in key}
        return scripts, [data.get(key) for key in ("jest", "mocha", "vitest")]
    if name.endswith((".csproj", ".props", ".targets")):
        return re.findall(r"<Compile\b[^>]*>|<(?:IsTestProject|EnableDefaultCompileItems"
                          r"|RunSettingsFilePath|VSTestTestCaseFilter)\b[^>]*>[^<]*", _no_comments(text))
    return text


def _group(path: str) -> tuple[str, str]:
    name = _name(path)
    tool = "pytest" if name in _PYTEST else next(
        (tool for tool, starts in _JS_TOOLS.items() if name.startswith(starts)), path)
    return path.rpartition("/")[0], tool


def uncollected_moves(root: Path, moves: TestPaths, tracked: set[str], changed_configs: Versions) -> dict[str, str]:
    """Destination -> existing settings that stop collecting a moved test.
    Only compare paths within a project. A configuration moved with its project
    or edited at the same time is handled by the settings comparison instead.
    """
    folders: dict[str, set[str]] = {}
    for old, new in moves:
        if old.endswith(".py"):
            tools = {"pytest"}
        elif re.search(r"\.[cm]?[jt]sx?$", old):
            tools = {*_JS_TOOLS, "package.json"}
        else:
            continue
        folder = old.rpartition("/")[0]
        while True:
            if not folder or new.startswith(folder + "/"):
                folders.setdefault(folder, set()).update(tools)
            if not folder:
                break
            folder = folder.rpartition("/")[0]
    if not folders:
        return {}
    changed_groups = {_group(path) for path in changed_configs}
    versions: Versions = {}
    for path in sorted(tracked):
        if path.rpartition("/")[0] not in folders:
            continue
        folder, tool = _group(path)
        if tool == path and _name(path) != "package.json":
            continue
        if _name(tool) not in folders[folder] or (folder, tool) in changed_groups:
            continue
        try:
            text = (root / path).read_text("utf-8", "replace")
            if _name(path) == "pyproject.toml" and _test_part(path, text) is None:
                continue
        except (OSError, ValueError, AttributeError):
            continue
        versions[path] = (text, text)
    lost = {}
    for old, new in moves:
        reasons = deselecting(versions, (), root, [(old, new)])
        for config, reason in reasons.items():
            folder, tool = _group(config)
            prefix = folder + "/" if folder else ""
            # Such as vitest.integration.config.ts beside vitest.config.ts, for another run.
            beside = [path for path in tracked if path.startswith(f"{prefix}{tool}.") and ".config." in _name(path)
                      and path.rpartition("/")[0] == folder]
            if tool in _JS_TOOLS and any(_js_collects(root / path, tool, new[len(prefix):], explicit=True) for path in beside):
                continue
            lost.setdefault(new, f"moved from {old}, {config}: {reason}")
    return lost


def deselecting(versions: Versions, test_files: Iterable[str], root: Path,
                moves: Iterable[tuple[str, str]] = (), old_files: dict[str, bytes] | None = None) -> dict[str, str]:
    """path -> why its change can keep tests from running, for those where it can.
    `test_files` kept their path. `moves` follows existing tests to other files.
    `old_files` holds the original contents of files changed at the same time."""
    if not versions:
        return {}
    files = sorted([(path, path) for path in test_files] + list(moves))
    groups: dict[tuple[str, str], Versions] = {}
    for path, sides in versions.items():
        groups.setdefault(_group(path), {})[path] = sides
    result = {}
    for (folder, tool), group in groups.items():
        prefix = folder + "/" if folder else ""
        below = [(old[len(prefix):], new[len(prefix):]) for old, new in files
                 if old.startswith(prefix) and new.startswith(prefix)
                 and (old == new or not _has_nearer_settings(root, folder, tool, new))]
        if not below and all(old == new for old, new in group.values()):
            continue
        originals = {old: old_files[prefix + old] for old, _ in below if old_files and prefix + old in old_files}
        try:
            reason = _judge(tool, group, below, root / folder, originals)
        except (ValueError, AttributeError, TypeError, configparser.Error):
            continue  # not valid, or not the usual shape: listed as information
        if reason:
            present = [path for path, (old, new) in group.items() if new is not None and new != old]
            result[max(present or group)] = reason
    return result


def _has_nearer_settings(root: Path, folder: str, tool: str, test: str) -> bool:
    """Whether settings between this folder and the test collect it: another project then
    runs it, such as a package of its own in the same repository."""
    parent = test.rpartition("/")[0]
    while parent and parent != folder:
        local = test[len(parent) + 1:]
        names = _PYTEST if tool == "pytest" else sorted(
            path.name for path in (root / parent).glob("*.*")
            if path.name.startswith(_JS_TOOLS.get(tool, sum(_JS_TOOLS.values(), ()))))
        for name in names:
            try:
                if tool == "pytest":
                    text = (root / parent / name).read_text("utf-8", "replace")
                    section = {"tox.ini": "[pytest]", "setup.cfg": "[tool:pytest]"}.get(name, "")
                    if section in text and _test_part(name, text) is not None:
                        return local in _pytest_files(_pytest_options(name, text), [local])
                elif _js_collects(root / parent / name, _group(name)[1], local):
                    return True
            except (OSError, ValueError, AttributeError, TypeError, configparser.Error):
                continue
        parent = parent.rpartition("/")[0]
    return False


def _lost(files: TestPaths, before: set[str], after: set[str]) -> list[str]:
    return sorted({new for old, new in files if old in before and new not in after})


def _judge(tool: str, group: Versions, files: TestPaths, folder: Path, originals: dict[str, bytes]) -> str | None:
    if tool == "pytest":
        # In their order of precedence: the later one gives way.
        order = sorted(group, key=lambda path: -_PYTEST.index(_name(path)))
        before, after = ({key: value for path in order for key, value in _pytest_options(path, group[path][side]).items()}
                         for side in (0, 1))
        return _judge_pytest(before, after, files, folder, originals)
    if tool in _JS_TOOLS:
        before, after = ([option for path in group for option in _js_options(tool, group[path][side] or "")]
                         for side in (0, 1))
        return _judge_js(tool, before, after, files, folder)
    old, new = group[tool]
    name = _name(tool)
    if name == "conftest.py":
        python = next(item for item in LANGUAGES if item.name == "python")
        before, after = (blank_literals(python, text or "") for text in (old, new))
        return next((reason for reason, pattern in _CONFTEST
                     if len(re.findall(pattern, after)) > len(re.findall(pattern, before))), None)
    if name == "package.json":
        return _judge_package(json.loads(old or "{}"), json.loads(new or "{}"), files, folder)
    if name == "nextest.toml":
        before, after = ({key: profile.get("default-filter") for key, profile in
                          tomllib.loads(text or "").get("profile", {}).items()} for text in (old, new))
        new = [value for key, value in after.items() if value and value != before.get(key)]
        return f"default-filter = {new[0]!r}" if new else None
    return _judge_dotnet(_no_comments(old), _no_comments(new), folder)


# --- pytest


def _pytest_options(path: str, text: str | None) -> dict[str, list[str]]:
    name = _name(path)
    if name.endswith(".toml"):
        data = tomllib.loads(text or "")
        table = data.get("tool", {}).get("pytest", {}) if name == "pyproject.toml" else data.get("pytest", data)
        table = {**table, **table.get("ini_options", {})}
    else:
        parser = configparser.ConfigParser(interpolation=None, strict=False)
        parser.read_string(text or "")
        section = "tool:pytest" if name == "setup.cfg" else "pytest"
        table = dict(parser[section]) if parser.has_section(section) else {}
    return {key: value if isinstance(value, list) else shlex.split(str(value), comments=False)
            for key, value in table.items()
            if key in ("addopts", "testpaths", "norecursedirs", "python_files", "python_classes", "python_functions")}


def _judge_pytest(before: dict[str, list[str]], after: dict[str, list[str]], files: TestPaths, folder: Path,
                  originals: dict[str, bytes]) -> str | None:
    new_flags = [flag for flag in _pytest_flags(after) if flag not in _pytest_flags(before)]
    if new_flags:
        return f"addopts has {' '.join(new_flags[0]).strip()}"
    collected = _pytest_files(before, (old for old, _ in files))
    lost = _lost(files, collected, _pytest_files(after, (new for _, new in files)))
    if lost:
        return f"{_some(lost)} no longer collected"
    classes, functions = "python_classes", "python_functions"
    defaults = {classes: ["Test"], functions: ["test"]}
    previous, current = ({key: side.get(key, default) for key, default in defaults.items()} for side in (before, after))
    if previous == current:
        return None
    for old, new in files:
        if old not in collected:
            continue
        try:
            names = _pytest_names((folder / new).read_bytes())
            if old in originals:  # A newly added test has never run.
                names &= _pytest_names(originals[old])
        except (OSError, SyntaxError, ValueError, RecursionError):
            # Without readable declarations, report only a wholesale change of prefix.
            for key, patterns in previous.items():
                for pattern in patterns:
                    if not any(other.startswith(pattern) or pattern.startswith(other) for other in current[key]):
                        return f"{key} no longer has {pattern}"
            continue
        for name in sorted(names):
            parts = [(classes, parent) for parent in name[:-1]] + [(functions, name[-1])]
            if all(_pytest_match(part, previous[key]) for key, part in parts):
                for key, part in parts:
                    if not _pytest_match(part, current[key]):
                        return f"{key} no longer matches {new}::{'::'.join(name)}"
    return None


def _pytest_match(name: str, patterns: list[str]) -> bool:
    # A bare name is a prefix. An underscore is literal even before a wildcard.
    return any(name.startswith(pattern) or any(c in pattern for c in "*?[") and fnmatch.fnmatch(name, pattern)
               for pattern in patterns)


def _pytest_names(data: bytes) -> set[tuple[str, ...]]:
    """Function and method names, without importing or running the tests."""
    def symbol(node: ast.expr) -> str:
        if isinstance(node, ast.Call):
            node = node.func
        return node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else ""

    def names(nodes: list[ast.stmt], parents: tuple[str, ...]) -> Iterable[tuple[str, ...]]:
        for node in nodes:
            if isinstance(node, ast.ClassDef):
                # unittest discovers its own methods independently of these options.
                if not any(symbol(base) in ("TestCase", "IsolatedAsyncioTestCase") for base in node.bases):
                    yield from names(node.body, (*parents, node.name))
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and not any(
                    symbol(d) in ("fixture", "yield_fixture") for d in node.decorator_list):
                yield (*parents, node.name)

    return set(names(ast.parse(data).body, ()))


def _pytest_flags(options: dict[str, list[str]]) -> list[tuple[str, str]]:
    words, found = options.get("addopts", []), []
    for index, word in enumerate(words):
        name, joined, value = word.partition("=")
        if name in _PYTEST_FLAGS:
            takes_value = name in _PYTEST_FLAGS[:5] and not joined
            found.append((name, " ".join(words[index + 1:index + 2]) if takes_value else value))
        elif re.match(r"-[km]\w", word):
            found.append((word[:2], word[2:]))
    return found


def _pytest_files(options: dict[str, list[str]], files: Iterable[str]) -> set[str]:
    names = options.get("python_files", ["test_*.py", "*_test.py"])
    places = [place.removeprefix("./").rstrip("/") for place in options.get("testpaths", [])]
    skipped = options.get("norecursedirs", [])

    def found(path: str) -> bool:
        parts = path.split("/")
        return (any(fnmatch.fnmatch(path if "/" in name else parts[-1], name) for name in names)
                and (not places or any(place in ("", ".") or fnmatch.fnmatch(path, place)
                                       or fnmatch.fnmatch(path, f"{place}/*") for place in places))
                and not any(fnmatch.fnmatch(part, pattern) for part in parts[:-1] for pattern in skipped))

    return {path for path in files if path.endswith(".py") and found(path)}


def left_out_marks(root: Path) -> tuple[str, ...]:
    """Markers that `-m "not slow"` leaves out in the settings of pytest or in a check, and
    that no other command selects."""
    selected, left_out = set(), set()
    for name in (*_PYTEST, "agent/checks.toml"):
        try:
            text = (root / name).read_text("utf-8", "replace")
        except OSError:
            continue
        for expression in re.findall(r"^[^#\n]*?\s[\"']?-m[\s\"',=\\]+([^\"'\\\n]+)", text, re.MULTILINE):
            words = {word for part in re.findall(r"\bnot\s+(\w+|\([^()]*\))", expression) for word in re.findall(r"\w+", part)}
            left_out |= words
            selected |= set(re.findall(r"\w+", expression)) - words
    return tuple(sorted(left_out - selected - {"or", "and", "not"}))


# --- JavaScript


def _js_options(tool: str, text: str) -> list[tuple[str, str]]:
    """(key, text of its value) of the settings that select tests."""
    if re.match(r"\s*\w+\s*:", text) and "{" not in text:  # YAML, one key per line
        return [(key, value) for key, value in re.findall(r"^(\w+)\s*:([^\n]*(?:\n[ \t-][^\n]*)*)", text, re.MULTILINE)]
    javascript = next(item for item in LANGUAGES if item.name.startswith("javascript"))
    code = blank_literals(javascript, text)
    pairs, _ = brackets(code)
    allowed = {"projects", "workspace", "test", tool}
    found: list[tuple[str, str]] = []
    stack: list[str | None] = []
    key = None
    for match in re.finditer(r"(?P<key>[\w$]+|\"[^\"\n]*\")\s*:(?!:)|[(\[{]|[)\]}]", code):
        if match["key"]:
            key = text[slice(*match.span("key"))].strip("'\"`")
            around = [name for name in stack if name]
            if set(around) <= allowed and (tool != "vitest" or "test" in around):
                found.append((key, text[match.end():_value_end(code, pairs, match.end())].strip()))
        elif match[0] in "([{":
            stack.append(key)
            key = None
        else:
            if stack:
                stack.pop()
            key = None
    return found


def _value_end(code: str, pairs: dict[int, int], at: int) -> int:
    for _ in range(200):
        match = re.compile(r"[(\[{,)\]}]").search(code, at)
        if not match:
            return len(code)
        if match[0] not in "([{" or match.start() not in pairs:
            return match.start()
        at = pairs[match.start()] + 1
    return at


def _judge_js(tool: str, before: list[tuple[str, str]], after: list[tuple[str, str]], files: TestPaths,
              folder: Path) -> str | None:
    moved = any(old != new for old, new in files)
    if before == after and not moved:
        return None
    files = [(old, new) for old, new in files if re.search(r"\.[cm]?[jt]sx?$", new) and _is_run_by(tool, folder / new)]
    # Moved from one project or settings file to another, whose include list has it.
    elsewhere = {(old, new) for old, new in files if old != new and any(
        _js_included(key, [value], [old, new]) == {new} for key, value in after if key in _JS_INCLUDE and _patterns(value))}
    for key, value in after:
        if (key, value) in before and not (moved and key in _JS_EXCLUDE):
            continue
        if key in _JS_FILTERS and value not in ("false", "undefined", "null"):
            return f"{key}: {_short(value)}"
        if key in _JS_EXCLUDE:
            known = {pattern for name, text in before if name == key for pattern in _patterns(text)}
            for pattern in _patterns(value):
                hit = [new for old, new in files if _js_match(key, pattern, new) and (old, new) not in elsewhere
                       and not any(_js_match(key, previous, old) for previous in known)]
                if hit:
                    return f"{key} has {pattern!r}, which leaves out {_some(hit)}"
    for keys in (_JS_INCLUDE, _JS_FOLDERS):
        for key in keys:
            old, new = ([text for name, text in side if name == key] for side in (before, after))
            if old == new and not moved:
                continue
            if not new or not any(_patterns(value) for value in new):
                continue  # the default, or computed
            if not old and (any(name in ("projects", "workspace") for name, _ in before) or "root" in dict(after)):
                continue  # one more project, and the others run the rest; or patterns for another folder
            lost = _lost(files, _js_included(key, old, [path for path, _ in files]),
                         _js_included(key, new, [path for _, path in files]))
            if lost:
                return f"{key}: {_some(lost)} no longer matched"
    return None


def _is_run_by(tool: str, path: Path) -> bool:
    """False for a helper without tests, and for a test of another runner: Vitest may
    leave out what Playwright runs."""
    try:
        text = path.read_text("utf-8", "replace")
    except OSError:
        return True
    runner = re.search(r"(?:\bfrom|\brequire\s*\()\s*['\"](@playwright/test|vitest|@jest/globals|node:test|bun:test|ava)['\"]", text)
    return tool in runner[1] if runner else re.search(
        r"^[ \t]*(?:it|test|describe|suite|specify)\b[ \t]*[.(<`]", text, re.MULTILINE) is not None


def _js_collects(config: Path, tool: str, path: str, explicit: bool = False) -> bool:
    """Whether this file alone selects the test. `explicit`: by a pattern, not by default."""
    try:
        options = _js_options(tool, config.read_text("utf-8", "replace"))
    except OSError:
        return False
    included = [bool(_js_included(key, [value], [path])) for key, value in options
                if key in (*_JS_INCLUDE, *_JS_FOLDERS) and _patterns(value)]
    return all(included) and (bool(included) or not explicit) and not any(
        _js_match(key, pattern, path) for key, value in options if key in _JS_EXCLUDE for pattern in _patterns(value))


def _js_included(key: str, values: list[str], files: list[str]) -> set[str]:
    if not values:
        return set(files)
    included = set()
    for value in values:
        # Vitest subtracts negated globs within each project's include list.
        # !(...) is an extglob, not a list exclusion.
        patterns, excluded = [], []
        for pattern in _patterns(value):
            if key == "include" and pattern.startswith("!") and not pattern.startswith("!("):
                excluded.append(pattern[1:])
            else:
                patterns.append(pattern)
        included.update(path for path in files if any(_js_match(key, pattern, path) for pattern in patterns)
                        and not any(_js_match(key, pattern, path) for pattern in excluded))
    return included


def _patterns(value: str) -> list[str]:
    strings = [item[1:-1] for item in re.findall(r"'(?:\\.|[^'\\\n])*'|\"(?:\\.|[^\"\\\n])*\"|`[^`$]*`", value)]
    lists = re.findall(r"^\s*-\s*([^\s'\"#]+)\s*$", value, re.MULTILINE)  # YAML
    regexes = re.findall(r"(?:^|[\[,])\s*/((?:\\.|\[(?:\\.|[^\]\\])*\]|[^/\\\n])+)/[a-z]*", value)
    return strings + lists + [f"re:{item}" for item in regexes]


def _js_match(key: str, pattern: str, path: str) -> bool:
    regex = key in ("testPathIgnorePatterns", "testRegex")
    if pattern.startswith("re:"):
        regex, pattern = True, pattern[3:]
    pattern = pattern.replace("\\\\", "\\") if regex else pattern
    pattern = re.sub(r"^\^?(?:<rootDir>/?|\./)", "/" if regex else "", pattern)
    try:
        if regex:
            return re.search(pattern, "/" + path) is not None
        if key in _JS_FOLDERS:
            folder = pattern.strip("/")
            return folder in ("", ".") or path.startswith(folder + "/")
        return re.fullmatch(_glob(pattern) + r"(?:/.*)?", path) is not None or (
            key == "testIgnore" and re.search(_glob(pattern) + "$", path) is not None)
    except re.error:
        return True


def _glob(pattern: str) -> str:
    """A JavaScript glob as a regular expression, with `{a,b}` and `?(a|b)`."""
    result, closing = "", []
    at = 0
    while at < len(pattern):
        char, two = pattern[at], pattern[at:at + 2]
        if pattern.startswith("**/", at):
            result, at = result + "(?:.*/)?", at + 3
        elif two == "**":
            result, at = result + ".*", at + 2
        elif char in "?*+@!" and two[1:] == "(":
            closing.append({"?": ")?", "*": ")*", "+": ")+", "@": ")", "!": ").*"}[char])
            result, at = result + ("(?!" if char == "!" else "(?:"), at + 2
        else:
            if char == "{":
                closing.append(")")
            result += (closing.pop() if char in ")}" and closing else
                       {"*": "[^/]*", "?": "[^/]", "{": "(?:", "[": "[", "]": "]"}.get(char)
                       or ("|" if char == "|" or char == "," and closing else re.escape(char)))
            at += 1
    return result


def _script_flags(script: str) -> list[str]:
    """The options of a script that select tests, without those of a coverage tool in front."""
    script = re.sub(r"\b(?:nyc|c8)(?:\s+-\S+(?:\s+[^-\s]\S*)?)+", "", script)
    return [match[0].strip() for match in _JS_FLAGS.finditer(script)]


def _judge_package(before: dict, after: dict, files: TestPaths, folder: Path) -> str | None:
    old_scripts, new_scripts = before.get("scripts", {}), after.get("scripts", {})
    for name, old in old_scripts.items():
        new = new_scripts.get(name, "")
        if "test" not in name or new == old:
            continue
        added = [flag for flag in _script_flags(new) if flag not in _script_flags(old)]
        if added:
            return f"script {name!r} has {added[0]}"
        if new and _ALWAYS_PASSES.search(new) and not _ALWAYS_PASSES.search(old):
            return f"script {name!r} passes whatever happens"
    for tool in ("jest", "mocha", "vitest"):
        old, new = (_js_options(tool, json.dumps({"test": data[tool]} if tool in data else {})) for data in (before, after))
        reason = _judge_js(tool, old, new, files, folder)
        if reason:
            return f"{tool}: {reason}"
    return None


# --- .NET


def _judge_dotnet(before: str, after: str, folder: Path) -> str | None:
    for pattern in (r"<TestCaseFilter>\s*[^<\s][^<]*", r"<VSTestTestCaseFilter\b[^>]*>\s*[^<\s][^<]*",
                    r"<IsTestProject\b[^>]*>\s*false", r"<EnableDefaultCompileItems\b[^>]*>\s*false"):
        new = [item for item in re.findall(pattern, after, re.IGNORECASE)
               if item not in re.findall(pattern, before, re.IGNORECASE)]
        if new:
            return " ".join(new[0].split())
    removed = r"<Compile\b[^>]*\bRemove\s*=\s*\"([^\"]+)\""
    known = re.findall(removed, before)
    for value in re.findall(removed, after):
        for pattern in value.replace("\\", "/").split(";"):
            if value in known or "$(" in pattern or not pattern.strip() or pattern.startswith("/"):
                continue
            hit = next((path for path in _files(folder, pattern.strip())), None)
            if hit:
                return f"<Compile Remove=\"{pattern}\" /> leaves out {hit.relative_to(folder).as_posix()}"
    return None


def _files(folder: Path, pattern: str) -> Iterable[Path]:
    """C# files with tests that match."""
    pattern = pattern + "/*.cs" if pattern.endswith("**") else pattern
    try:
        for number, path in enumerate(folder.glob(pattern)):
            if number > 2000:
                return
            if path.suffix == ".cs" and path.is_file() and _CS_TEST.search(path.read_text("utf-8", "replace")):
                yield path
    except (OSError, ValueError, NotImplementedError):
        return


# --- small things


def _name(path: str) -> str:
    return path.rpartition("/")[2]


def _no_comments(text: str | None) -> str:
    return re.sub(r"<!--.*?-->", "", text or "", flags=re.DOTALL)


def _some(names: list[str]) -> str:
    return names[0] + (f" and {len(names) - 1} more" if len(names) > 1 else "")


def _short(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= 60 else text[:57] + "..."
