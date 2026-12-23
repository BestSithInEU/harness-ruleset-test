"""Do the tests of this change fail without it?

A test that passes with and without the change says nothing about it. Run
`settings.test_command` in two fresh copies, one with the current work and one
with the same tests at the point where the branch left `base_ref`. The tests
have to pass the first time and fail the second time.

It shows that at least one changed test exercises the change, not that the change is right.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import fingerprint
import registry
import tamper
import worktree
from baserules import NO_HOOKS
from util import (
    EXIT_FAILED, EXIT_OK, STATE_DIR, ArgumentParser, CommandResult, HarnessError, _ANSI, command, matches_any,
    one_line, repo_root, run_command, tail,
)

DOCUMENTS = (".md", ".rst")  # not .txt: requirements.txt, CMakeLists.txt
# Then a test did not run at all. Without the change it lacks a name, so any test would "fail".
NOT_RUN = re.compile(
    r"\b(?:ImportError|ModuleNotFoundError|SyntaxError)\b|errors? during collection"
    r"|\b(?:module|type object) '[^'\n]*' has no attribute|\bNameError: name|is not (?:a function|defined)\b"
    r"|\bFileNotFoundError\b|\bENOENT\b"
    r"|Cannot find (?:module|package)|Failed to (?:load|resolve)|error\[E\d+\]|could not compile"
    r"|\berror (?:TS|CS|MSB|NU)\d+|\[build failed\]")

# Look for a test failure count. Vitest's "Test Files" count and pytest setup
# errors do not establish that a test failed. A custom runner can print a line
# such as "1 failed" and exit 1.
TEST_FAILURE = re.compile(
    r"(?m)^[ \t]*(?:FAILED \(failures=[1-9]\d*\b"  # unittest
    # An exception in a test, not in the setup of its class or while loading it.
    r"|ERROR: (?!(?:setUp|tearDown)(?:Class|Module)\b)\w+ \((?!unittest\.loader\.)"
    r"|FAILED .+?::"                                # pytest -qq, also -q twice, prints no count
    r"|(?:=+ )?[1-9]\d* failed(?:,| in \d|$)"       # pytest
    r"|Tests:?[ \t]+[1-9]\d* failed\b"              # Vitest, Jest
    r"|[1-9]\d* failing$"                           # Mocha
    r"|(?:\u2139|#) fail [1-9]"                     # node --test
    r"|--- FAIL: "                                  # go test
    r"|test result: FAILED\..*; [1-9]\d* failed;"    # cargo test
    r"|Summary \[.*\b[1-9]\d* failed\b"             # cargo nextest
    r"|Failed! +- Failed: +[1-9]\d*\b)")             # dotnet (VSTest)
# Under Microsoft.Testing.Platform, dotnet test exits 2 for failed tests.
MTP_FAILURE = re.compile(r"(?m)^Test run summary: Failed!\n +total: \d+\n +failed: [1-9]\d*\b")
LOAD_OR_COMPILE = re.compile(
    r"FAILED \(errors=|errors? during collection|ERROR collecting |ImportError while loading conftest"
    r"|Test Files +[1-9]\d* failed|Test Suites: +[1-9]\d* failed|Exception during run:|\[build failed\]"
    r"|error\[E\d+\]|could not compile|\berror (?:TS|CS)\d+")
NO_TESTS = re.compile(
    r"(?im)^[ \t=]*(?:no tests? (?:ran|collected|found|is available|matches)|no test files found"
    r"|ran 0 tests?\b|collected 0 items *$)")
# Then a project without tests beside it does not matter. Not Vitest's and Jest's count of files.
PASSED = re.compile(
    r"(?m)\b(?:Passed|succeeded): +[1-9]|^(?![ \t]*Test (?:Files|Suites)).*\b[1-9]\d* pass(?:ed|ing)\b"
    r"|^Ran [1-9]\d* tests?\b|^(?:\u2139|#) pass [1-9]")


def _tests_in(path: Path, extra: tamper.Extra, test_file: bool = True) -> int:
    language = tamper._language(path.name, test_file, extra)
    try:
        return tamper.read_source(language, tamper._text(path.read_bytes()), extra).tests
    except OSError:
        return 0


def _changed(root: Path, base: str) -> list[str]:
    """Also what is not committed, and what the working tree has undone since."""
    names = {*fingerprint._git_changes(root, base), *fingerprint._git_changes(root, "HEAD")}
    # A folder at the end of a name is a submodule: the copy has none.
    return sorted(name for name in names if not name.endswith("/") and not name.startswith(("agent/", f"{STATE_DIR}/")))


def _fill_in(line: str, files: list[str]) -> str:
    if os.name == "nt":
        if any(char in name for name in files for char in '%"'):
            raise HarnessError("a test file has % or \" in its name, which cmd.exe would misread")
        return line.replace("{files}", subprocess.list2cmdline(files))
    # A name that starts with "-" would be read as an option, and pytest reads "@name" as a list.
    return line.replace("{files}", " ".join(shlex.quote(f"./{name}" if name.startswith(("-", "@")) else name) for name in files))


def _bring_over(root: Path, copy: Path, names: list[str]) -> None:
    """Make these files in the copy what they are in the working tree."""
    def linked(path: Path) -> bool:  # never write through a link: it may lead out of the copy
        return any(parent.is_symlink() for parent in path.parents if parent != copy and parent.is_relative_to(copy))

    for name in names:  # sorted, so a link comes before what is now below a folder of that name
        path = copy / name
        if not linked(path) and (path.is_symlink() or path.is_file()):
            path.unlink()
            for parent in path.parents:
                if parent == copy or any(parent.iterdir()):
                    break
                parent.rmdir()
    for name in names:
        if (root / name).is_symlink() or (root / name).is_file():
            if linked(copy / name):
                raise HarnessError(f"cannot copy {name} through a link in the temporary checkout")
            (copy / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(root / name, copy / name, follow_symlinks=False)


@contextmanager
def _copy(root: Path, revision: str, names: list[str]) -> Iterator[Path]:
    """Check out a revision and overlay the named files from the working tree."""
    prefix = worktree._prefix(root)
    with tempfile.TemporaryDirectory(prefix="prove-", ignore_cleanup_errors=True) as temp:
        top = Path(temp).resolve() / "tree"
        copy = top / prefix
        try:
            fingerprint._git_ok(root, *NO_HOOKS, "worktree", "add", "--detach", "-q", str(top), revision)
            if copy.resolve() != copy:
                raise HarnessError(f"cannot copy files through a link at {prefix}")
            try:
                _bring_over(root, copy, names)
            except OSError as exc:
                raise HarnessError(f"could not prepare the temporary checkout: {exc}") from exc
            yield copy
        finally:
            fingerprint._git(root, "worktree", "remove", "--force", "--force", str(top))


def _run(copy: Path, line: str, settings: registry.Settings) -> CommandResult:
    if worktree.setup(copy, setup_command=settings.worktree_setup) != EXIT_OK:
        raise HarnessError("the copy could not be set up, so nothing was proved")
    result = run_command(line, copy, settings.check_timeout_seconds)
    if result.exit_code == 0 and not result.timed_out and _empty_suite(settings.test_command, result.output):
        raise HarnessError(f"could not be judged: no passing tests reported.\n{tail(result.output)}")
    return result


def _empty_suite(command: str, output: str) -> bool:
    """Cargo may have several empty crates alongside the one with tests.
    dotnet test on a solution with no test projects can report just a restore."""
    output = _ANSI.sub("", output)
    if re.search(r"\bcargo(?:\.exe)? +test\b", command):
        return not re.search(r"(?m)^test result: ok\. [1-9]\d* passed;", output)
    if re.search(r"\bdotnet(?:\.exe)? +test\b", command):
        return not re.search(r"\b(?:Passed|succeeded): +[1-9]\d*\b", output)
    if re.search(r"\b(?:pytest|vitest)\b", command):
        # Both can succeed when every selected test was skipped. Do not
        # mistake Vitest's separate count of passing test files for tests.
        summaries = re.findall(r"(?m)^[ \t=]*(?:Tests[ \t]+)?(\d+ (?:passed|skipped|deselected|xfailed|todo)\b.*)$",
                               output)
        return bool(summaries) and not any(re.search(r"\b[1-9]\d* passed\b", line) for line in summaries)
    return False


def prove(root: Path, base: str, settings: registry.Settings) -> int:
    changed = _changed(root, base)
    tests = [name for name in changed if matches_any(name, settings.test_globs)]
    rest = [name for name in changed if name not in tests]
    extra = tamper.Extra(tuple(settings.test_definitions))
    runnable = [name for name in tests if _tests_in(root / name, extra)]
    inline = [name for name in rest if _tests_in(root / name, extra, test_file=False)]
    if inline:
        print(f"note: tests inside other files cannot be separated from the code, so they are not judged: "
              f"{', '.join(inline[:5])}{' ...' if len(inline) > 5 else ''}")
    if not runnable:
        print("nothing to prove: no test file changed")
        return EXIT_OK
    if all(name.endswith(DOCUMENTS) for name in rest):
        print("nothing to prove: only tests and documents changed")
        return EXIT_OK

    line = _fill_in(settings.test_command, runnable)
    # Prepare both copies before running anything. A generated module or a
    # leftover file from the first run must never reach the second one.
    with _copy(root, "HEAD", changed) as current, _copy(root, base, tests) as previous:
        print(f"With the change: {line}", flush=True)
        result = _run(current, line, settings)
        if _failed(result):
            raise HarnessError(
                f"could not be judged: the tests do not pass with the change.\n{tail(result.output)}\nRepair that "
                "first. If they pass in your folder, this copy lacks something: set settings.worktree_setup")
        print("Without it:", flush=True)
        result = _run(previous, line, settings)
    return _verdict(result, runnable, everything="{files}" not in settings.test_command)


def _failed(result: CommandResult) -> bool:
    if not result.started or result.exit_code in ((9009,) if os.name == "nt" else (126, 127)):
        raise HarnessError(f"settings.test_command could not start: {tail(result.output, 5)}")
    if result.flooded:
        raise HarnessError("could not be judged: the test command exceeded the output limit")
    output = _ANSI.sub("", result.output)
    if not result.timed_out and NO_TESTS.search(output) and not PASSED.search(output) and not TEST_FAILURE.search(output):
        raise HarnessError(f"could not be judged: no tests ran.\n{tail(result.output)}")
    return result.timed_out or result.exit_code != 0


def _verdict(result: CommandResult, runnable: list[str], everything: bool) -> int:
    names = one_line(", ".join(runnable[:5])) + (" ..." if len(runnable) > 5 else "")
    if not _failed(result):
        print(tail(result.output))
        print(f"NOT PROVED: the changed tests also pass without the change ({names}). Add a test that fails without it. "
              "This is also what a refactoring looks like, or a new test of old code: then say so. If the tests "
              "load an installed copy of the code, let settings.worktree_setup install the copy's own.")
        return EXIT_FAILED
    print(tail(result.output, 12))
    output = _ANSI.sub("", result.output)
    # Not only 1: Mocha exits with the number of failures, make with 2, cargo nextest with 100.
    ended = 0 < result.exit_code < 126
    failed = ended and (TEST_FAILURE.search(output) or MTP_FAILURE.search(output))
    if result.timed_out:
        print(f"weak proof: without the change the tests did not end in time ({names})")
    elif ended and (failed or LOAD_OR_COMPILE.search(output)) and NOT_RUN.search(output):
        print(f"weak proof: without the change a test could not be loaded or compiled, or lacks a name or a file "
              f"({names}). Something missing is enough for that, so it does not show that the tests look at what the change does.")
    elif not failed:
        raise HarnessError(f"could not be judged: the command exited {result.exit_code} without a recognized "
                           "test failure. For a custom runner, report the failure count (for example, '1 failed') and exit 1.")
    elif everything:
        print(f"proved: at least one test fails without the change. The command runs all tests, so see above whether it "
              f"is one of the changed ones ({names})")
    else:
        print(f"proved: at least one of the changed tests fails without the change ({names})")
    return EXIT_OK


@command
def main(argv: list[str]) -> int:
    parser = ArgumentParser(prog="prove", description="Show that the changed tests fail without the change. "
                            "Works in temporary copies, also with uncommitted changes.")
    parser.add_argument("--base", help="branch or commit to compare with (default: settings.base_ref)")
    args = parser.parse_args(argv)
    root = repo_root()
    settings = registry.load(root).settings
    if not settings.test_command.strip():
        raise HarnessError('settings.test_command is empty. Set it to a command that runs tests, such as "pytest -q {files}"')
    ref = args.base or settings.base_ref
    base = fingerprint.merge_base(root, ref)
    if base is None:
        raise HarnessError(f"nothing in common with {ref}; is it fetched?")
    if not args.base and base == fingerprint.head_commit(root):
        # On a local base branch: what was committed there since it last passed.
        base = fingerprint.comparison_bases(root, ref, "full")[-1]
    return prove(root, base, settings)


if __name__ == "__main__":
    sys.dont_write_bytecode = True
    raise SystemExit(main(sys.argv[1:]))
