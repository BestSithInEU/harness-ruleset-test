"""Shared helpers for the harness. Standard library only."""

from __future__ import annotations

import argparse
import contextlib
import functools
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, NoReturn

REGISTRY_PATH = "agent/checks.toml"
STATE_DIR = ".agent-state"

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 3


class HarnessError(Exception):
    """A usage or configuration problem. Commands report it and exit 3."""


# --- locations -------------------------------------------------------------


def repo_root(start: Path | None = None) -> Path:
    """First directory at or above `start` that contains agent/checks.toml.

    Not one outside a linked worktree of the same repository: worktrees often lie
    inside the main one, whose files would then be judged instead."""
    here = Path(start if start is not None else Path.cwd()).resolve()
    worktree = None  # (folder, its shared git folder)
    for candidate in (here, *here.parents):
        if (candidate / REGISTRY_PATH).is_file():
            if worktree and worktree[1] == _shared_git_dir(candidate):
                raise HarnessError(
                    f"{worktree[0]} is a worktree of a branch without {REGISTRY_PATH}, so its files cannot "
                    f"be checked. Merge a branch that has it, or work in {candidate}")
            return candidate
        if worktree is None and (candidate / ".git").is_file() and _shared_git_dir(candidate):
            worktree = candidate, _shared_git_dir(candidate)
    raise HarnessError(f"no {REGISTRY_PATH} found in {here} or any parent directory")


def _shared_git_dir(folder: Path) -> Path | None:
    """The git folder that all worktrees of the repository around `folder` share. For
    a submodule or a clone with a separate git folder: None."""
    top = next((p for p in (folder, *folder.parents) if (p / ".git").exists()), None)
    if top is None or (top / ".git").is_dir():
        return top and (top / ".git").resolve()
    try:
        own = top / (top / ".git").read_text(encoding="utf-8").removeprefix("gitdir:").strip()
        return (own / (own / "commondir").read_text(encoding="utf-8").strip()).resolve()
    except (OSError, UnicodeDecodeError):
        return None


def state_dir(root: Path) -> Path:
    """Return root/.agent-state, creating it if needed."""
    path = Path(root) / STATE_DIR
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise HarnessError(f"cannot create {path}: {exc}") from exc
    return path


# --- git -------------------------------------------------------------------

# Inherited when run from a git hook; they could point at another repository.
_GIT_ENV = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX", "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE",
)


def git_env() -> dict[str, str]:
    """The environment for a git command about the repository in its cwd."""
    env = {k: v for k, v in os.environ.items() if k not in _GIT_ENV}
    env.update(LC_ALL="C", LANGUAGE="C", GIT_OPTIONAL_LOCKS="0")
    return env


# --- running commands ------------------------------------------------------


MAX_OUTPUT_BYTES = 200_000_000  # a command that prints more is stopped
KEPT_OUTPUT_BYTES = 64_000
GRACE_SECONDS = 3.0  # between asking a command to end and killing it


@dataclass
class CommandResult:
    exit_code: int
    output: str  # the end of stdout and stderr, interleaved
    duration_s: float
    timed_out: bool
    started: bool = True  # False when it could not be started
    flooded: bool = False  # stopped for printing without end; exit_code is then not 0


def trust_exit_codes() -> bool:
    """An ignored SIGCHLD is inherited, and then every command seems to return 0.
    Undo that. False if it is not possible, outside the main thread."""
    number = getattr(signal, "SIGCHLD", None)  # Windows has none
    if number is None or signal.getsignal(number) != signal.SIG_IGN:
        return True
    try:
        signal.signal(number, signal.SIG_DFL)
    except ValueError:
        return False
    return True


def shell_command(script: str) -> str | list[str]:
    """How to run a string: a list for bash, or a string for the platform shell.

    That shell tells only how the last command ended. So a script with a pipe or
    several lines runs in bash, which stops at the first failure in either."""
    script = script.strip()
    lines = "\n" in re.sub(r"\\\r?\n", " ", script)
    pipe = _has_pipe(script, exact=not lines)
    if not lines and not pipe:
        return script
    bash = _bash()
    if bash:
        return [bash, "-e", "-o", "pipefail", "-c", script]
    if not pipe and os.name != "nt":
        return ["/bin/sh", "-e", "-c", script]
    raise HarnessError("a command with a pipe or several lines needs bash, which was not found; without it "
                       "a failure in the middle is lost. Install bash, use a list, or call a script file")


_QUOTED = re.compile(r'''\\.|'[^']*'|"(?:\\.|[^"\\`$]|\$(?!\())*"''', re.DOTALL)


def _has_pipe(script: str, exact: bool) -> bool:
    if exact:
        # A pipe in quotes is text, except in "$(a | b)". Whatever has quotes left is
        # not understood here, and then any pipe counts.
        rest = _QUOTED.sub("", script)
        script = script if re.search("[\"']", rest) else rest
    return re.search(r"(?<![|>])\|(?!\|)", script) is not None


def _bash() -> str | None:
    found = shutil.which("bash")
    if os.name != "nt":
        return found
    # The bash of Git for Windows. The one in System32 is WSL: another system.
    git = shutil.which("git")
    for folder in Path(git).parents[:3] if git else ():
        if (folder / "bin" / "bash.exe").is_file():
            return str(folder / "bin" / "bash.exe")
    return None if found and re.search(r"system32|windowsapps", found, re.IGNORECASE) else found


def run_command(cmd: str | list[str], cwd: Path, timeout: float) -> CommandResult:
    """Run `cmd` with a time limit. A string runs as `shell_command` says.

    Output goes to a temporary file, not a pipe, so a background process that
    outlives the command cannot make us wait on an open pipe. Never raises for
    a command that cannot start: see `CommandResult.started`.
    """
    # A test that creates a repository must not find the user's instead.
    env = {k: v for k, v in os.environ.items() if k not in _GIT_ENV}
    # Python checks would otherwise write __pycache__ while the tree is being
    # verified, which looks like an edit wherever that is not gitignored.
    env.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    # Python holds back output to a file, and loses it when it is stopped.
    env.setdefault("PYTHONUNBUFFERED", "1")

    begin = time.monotonic()
    try:
        argv = shell_command(cmd) if isinstance(cmd, str) else cmd
        if not trust_exit_codes():
            raise HarnessError("SIGCHLD is ignored here, so its exit code would be lost")
    except HarnessError as exc:
        return CommandResult(127, f"could not start: {exc}", 0.0, False, started=False)
    if os.name == "nt" and not isinstance(argv, str) and argv:
        # CreateProcess does not search PATHEXT, so "npx" misses "npx.cmd".
        argv = [shutil.which(argv[0]) or argv[0], *argv[1:]]

    with tempfile.TemporaryFile() as sink:
        try:
            proc = subprocess.Popen(
                argv,
                shell=isinstance(argv, str),
                cwd=str(cwd),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=sink,
                stderr=subprocess.STDOUT,
                # Own process group, so a timeout can stop the children too.
                start_new_session=os.name != "nt",
            )
        except (OSError, ValueError, IndexError) as exc:
            elapsed = time.monotonic() - begin
            return CommandResult(127, f"could not start: {exc}", elapsed, False, started=False)

        def size() -> int:
            return os.fstat(sink.fileno()).st_size

        timed_out = False
        try:
            while proc.poll() is None and size() <= MAX_OUTPUT_BYTES and not timed_out:
                left = begin + timeout - time.monotonic()
                timed_out = left <= 0
                with contextlib.suppress(subprocess.TimeoutExpired):
                    proc.wait(timeout=max(min(left, 0.1), 0))
        except BaseException:  # e.g. Ctrl-C: do not leave the check running
            _kill_tree(proc, grace=1.0)
            raise
        elapsed = time.monotonic() - begin
        timed_out = timed_out and proc.returncode is None
        if proc.returncode is None:
            _kill_tree(proc, GRACE_SECONDS)
        flooded = size() > MAX_OUTPUT_BYTES and not timed_out
        sink.seek(max(size() - KEPT_OUTPUT_BYTES, 0))
        output = sink.read(KEPT_OUTPUT_BYTES).decode("utf-8", errors="replace").replace("\r\n", "\n")
    code = proc.returncode if proc.returncode is not None else -1
    return CommandResult(code or int(flooded), output, elapsed, timed_out, flooded=flooded)


def _kill_tree(proc: subprocess.Popen, grace: float) -> None:
    """Ask the command and its children to end, then kill what is left."""
    try:
        if os.name != "nt":
            os.killpg(proc.pid, signal.SIGTERM)
            end = time.monotonic() + grace
            # The group outlives its leader while a child is still cleaning up.
            while time.monotonic() < end:
                proc.poll()
                os.killpg(proc.pid, 0)
                time.sleep(0.05)
    except OSError:
        pass  # the group is gone
    finally:  # also after a second Ctrl-C
        _kill_now(proc)


def _kill_now(proc: subprocess.Popen) -> None:
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
            )
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass


_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


def tail(text: str, max_lines: int = 25, max_chars: int = 2000) -> str:
    """The end of `text`, without colour codes, within both limits."""
    if max_lines <= 0 or max_chars <= 0:
        return ""
    lines = _ANSI.sub("", text).rstrip().splitlines()
    return "\n".join(lines[-max_lines:])[-max_chars:]


def one_line(text: str, code: bool = False) -> str:
    """`text` with line breaks and other invisible characters written out, so that a file
    name cannot add lines to a report. With `code`, also fit to stand in backticks."""
    return "".join(
        char if char.isprintable() and not (code and char == "`")
        else f"\\x{ord(char):02x}" if ord(char) < 256 else f"\\u{ord(char):04x}"
        for char in text)


# --- globs -----------------------------------------------------------------


def glob_match(path: str, pattern: str) -> bool:
    """Match a posix-style relative path against a glob, on every platform alike.

    `*`, `?` and `[...]` stay within one path component. `**` spans any number
    of components, including none in front of a name. A pattern ending in `/`
    covers everything below it. Patterns are anchored at the repository root:
    `*.py` matches only root files; write `**/*.py` for any depth.

    A path ending in `/` stands for unknown files below that folder. It matches
    if the pattern could match one of them.
    """
    if path.endswith("/"):
        return _may_match_below(path[:-1].split("/"), pattern)
    return _glob_regex(pattern).fullmatch(path) is not None


def matches_any(path: str, patterns: Iterable[str]) -> bool:
    """Match against patterns from the settings, where a bare folder name such as
    `src` also covers everything below it."""
    return any(
        glob_match(path, pattern)
        or (not any(c in pattern for c in "*?[") and glob_match(path, pattern.rstrip("/") + "/"))
        for pattern in patterns
    )


def _may_match_below(folder: list[str], pattern: str) -> bool:
    parts = (pattern + "**" if pattern.endswith("/") else pattern).split("/")
    for name, part in zip(folder, parts):
        if part == "**":
            return True
        if not glob_match(name, part):
            return False
    return len(parts) > len(folder)


@functools.lru_cache(maxsize=512)
def _glob_regex(pattern: str) -> re.Pattern[str]:
    if pattern.endswith("/"):
        pattern += "**"
    parts = pattern.split("/")
    out = []
    for index, part in enumerate(parts):
        last = index == len(parts) - 1
        if part == "**":
            out.append(".+" if last else "(?:[^/]+/)*")
        else:
            out.append(_component_regex(part) + ("" if last else "/"))
    return re.compile("".join(out), re.DOTALL)


def _component_regex(part: str) -> str:
    out, i = [], 0
    while i < len(part):
        char = part[i]
        i += 1
        if char == "*":
            out.append("[^/]*")
        elif char == "?":
            out.append("[^/]")
        elif char == "[":
            # A ']' directly after '[' or '[!' is a literal member of the set.
            start = i + 1 if part[i : i + 1] == "!" else i
            end = part.find("]", start + 1)
            if end == -1:
                out.append(r"\[")
                continue
            body = re.sub(r"([\\\[\]^&~|])", r"\\\1", part[start:end])
            candidate = f"(?!/)[{'^' if start > i else ''}{body}]"
            try:
                re.compile(candidate)
            except re.error:  # e.g. a reversed range such as [z-a]
                out.append(re.escape(part[i - 1 : end + 1]))
            else:
                out.append(candidate)
            i = end + 1
        else:
            out.append(re.escape(char))
    return "".join(out)


# --- command line ----------------------------------------------------------


class ArgumentParser(argparse.ArgumentParser):
    """argparse exits 2 on a usage error; hooks treat 2 as "block", so raise."""

    def error(self, message: str) -> NoReturn:
        raise HarnessError(f"{message}\n{self.format_usage().strip()}")


def command(func: Callable[[list[str]], int]) -> Callable[[list[str]], int]:
    """Decorator for `main(argv)`: report HarnessError and return exit code 3."""

    @functools.wraps(func)
    def wrapper(argv: list[str]) -> int:
        try:
            return func(argv)
        except HarnessError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return EXIT_USAGE

    return wrapper
