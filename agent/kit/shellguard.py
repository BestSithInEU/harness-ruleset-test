"""What a shell command does to protected files.

Two parts. `read` looks at the text of a command before it runs and finds the obvious
writes. That is a convenience: it saves the agent a mistake, and a script or a variable
gets past it. `Watch` compares the protected files before and after, which is what counts.

Neither accuses anyone. While a command runs, a person or another agent can change the
same files, and this module cannot tell who did.
"""

from __future__ import annotations

import contextlib
import glob
import hashlib
import json
import os
import re
import stat
import subprocess
import time
from dataclasses import dataclass, field
from itertools import islice
from pathlib import Path
from typing import Callable, Iterator

from util import git_env

# --- the text of a command -------------------------------------------------

_PREFIXES = {
    "sudo", "doas", "command", "builtin", "exec", "nohup", "time", "env", "xargs", "nice", "setsid",
    "stdbuf", "timeout", "then", "do", "else", "elif", "if", "while", "until", "!", "{",
}
_REMOVE = {"rm", "rmdir", "unlink", "shred", "remove-item", "ri", "del", "erase", "rd"}
# Every argument that is not an option is a file to change.
_CHANGE = {
    "touch", "truncate", "tee", "chmod", "chown", "chgrp", "patch", "set-content", "add-content",
    "clear-content", "out-file", "new-item", "rename-item", "tee-object", "ni", "ren",
}
_COPY = {"cp", "ln", "install", "rsync", "scp", "copy-item", "copy", "cpi"}
_MOVE = {"mv", "move-item", "move", "mi"}
_IN_PLACE = {"sed", "gsed", "perl", "ruby"}
_SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "fish"}
_UNKNOWN = "\0"  # stands for the output of an inner command


@dataclass
class Write:
    path: str
    base: Path | None  # where a relative path starts; None if a `cd` hides it
    removes: bool = False


@dataclass
class Push:
    words: list[str]
    base: Path | None


@dataclass
class Actions:
    writes: list[Write] = field(default_factory=list)
    pushes: list[Push] = field(default_factory=list)
    paths: list[tuple[str, Path | None]] = field(default_factory=list)  # all that is named
    background: bool = False


def read(script: str, base: Path | None, powershell: bool = False, known: dict[str, str] | None = None) -> Actions:
    """The writes and pushes that the text of `script` shows, if it runs in `base`."""
    actions = Actions()
    _read(script, base, powershell, known or {}, actions, 0)
    return actions


def _read(script: str, base: Path | None, powershell: bool, known: dict[str, str], actions: Actions, depth: int) -> None:
    if depth > 4:
        return
    outer: list[Path | None] = []
    for kind, words, targets, inner in _commands(script, powershell):
        for text in inner:
            _read(text, base, powershell, known, actions, depth + 1)
        if kind == "(":
            outer.append(base)
        elif kind == ")":
            base = outer.pop() if outer else base
        elif kind == "&":
            actions.background = True
        known = {**known, "PWD": str(base or "$PWD")}
        words = [_fill_in(word, known) for word in words]
        actions.writes += [Write(_fill_in(target, known), base) for target in targets]
        words = _without_prefix(words)
        actions.paths += [(word, base) for word in words + targets if "/" in word or "\\" in word or word == ".."]
        if not words:
            continue
        name = re.split(r"[/\\]", words[0])[-1].removesuffix(".exe").lower()
        rest = words[1:]
        if name in ("cd", "pushd", "set-location", "sl"):
            plain = [word for word in rest if not word.startswith("-")]
            base = _enter(base, plain[0]) if len(plain) == 1 and "-" not in rest else None
        elif name == "popd":
            base = None
        elif name == "eval":
            _read(" ".join(rest), base, powershell, known, actions, depth + 1)
        elif name in _SHELLS:
            flag = next((n for n, word in enumerate(rest) if re.fullmatch(r"-[a-z]*c", word)), None)
            if flag is not None and len(rest) > flag + 1:
                _read(rest[flag + 1], base, False, known, actions, depth + 1)
        elif name in ("git", "gh"):
            _read_git(name, rest, base, actions)
        else:
            actions.writes += [Write(path, base, removes) for path, removes in _changed_by(name, rest)]


def _enter(base: Path | None, folder: str) -> Path | None:
    if _is_unclear(folder):
        return None
    try:
        return Path(folder) if os.path.isabs(folder) else base and base / folder
    except (ValueError, TypeError):
        return None


def _is_unclear(word: str) -> bool:
    return _UNKNOWN in word or "$" in word


def _fill_in(word: str, known: dict[str, str]) -> str:
    if word == "~" or word.startswith("~/"):
        word = "$HOME" + word[1:]
    return re.sub(r"\$(?:\{(\w+)\}|(\w+))", lambda m: known.get(m[1] or m[2], m[0]), word)


def _without_prefix(words: list[str]) -> list[str]:
    after = ""
    while words:
        word = words[0]
        if word in _PREFIXES:
            after = word
        elif word == "-u" and after in ("env", "sudo"):
            words = words[1:]  # it has a value
        elif not (re.match(r"[A-Za-z_]\w*\+?=", word) or (after and word.startswith("-"))
                  or (after in ("timeout", "nice", "xargs") and re.fullmatch(r"[\d.]+[smhd]?", word))):
            break
        words = words[1:]
    return words


def _plain(words: list[str]) -> list[str]:
    """The words that are not options. After `--` nothing is an option."""
    if "--" in words:
        end = words.index("--")
        return _plain(words[:end]) + words[end + 1:]
    return [word for word in words if not word.startswith("-")]


def _changed_by(name: str, words: list[str]) -> Iterator[tuple[str, bool]]:
    """(path, whether it is removed)"""
    lowered = [word.lower() for word in words]
    for option in ("-value", "-encoding", "-itemtype"):  # PowerShell; what follows is no path
        if option in lowered:
            at = lowered.index(option)
            words = words[:at] + words[at + 2:]
            lowered = lowered[:at] + lowered[at + 2:]
    plain = _plain(words)
    if name in _REMOVE:
        yield from ((word, True) for word in plain)
    elif name in _CHANGE:
        yield from ((word, False) for word in plain)
    elif name in _COPY | _MOVE:
        folder = _option(words, ("-t",), "--target-directory") if name in ("cp", "mv", "ln", "install") else None
        sources, target = (plain[:-1], plain[-1]) if folder is None and len(plain) > 1 else (plain, folder or "")
        if name in ("ln", "install") and folder is None and len(plain) < 2:
            return
        if folder is not None:
            sources = [word for word in plain if word != folder]
        if name in _MOVE:
            yield from ((word, True) for word in sources)
        if target:
            yield target, False
            yield from ((f"{target.rstrip('/')}/{re.split(r'[/]', word.rstrip('/'))[-1]}", False)
                        for word in sources if word.strip("/"))
    elif name in _IN_PLACE:
        # Not the i of `perl -MFile::Spec` or `ruby -Ilib`.
        if any(re.match(r"-[acElnprsuwz0]*i|--in-place", word) for word in words):
            yield from ((word, False) for word in plain)
    elif name == "dd":
        yield from ((word[3:], False) for word in words if word.startswith("of="))
    elif name in ("curl", "wget", "sort"):
        option = _option(words, ("-O",) if name == "wget" else ("-o",), "--output")
        if option:
            yield option, False
    elif name == "find":
        ends = [n for n, word in enumerate(words) if word.startswith("-") and len(word) > 2 or word in ("(", "!")]
        runs = [words[n + 1].split("/")[-1] for n, word in enumerate(words[:-1]) if word in ("-exec", "-execdir")]
        if "-delete" in words or _REMOVE.intersection(runs):
            yield from ((word, False) for word in _plain(words[:ends[0]] if ends else words))


def _option(words: list[str], short: tuple[str, ...], long: str) -> str | None:
    for word, following in zip(words, [*words[1:], ""]):
        if word in short or word == long:
            return following
        if word.startswith(long + "="):
            return word.partition("=")[2]
    return None


def _read_git(name: str, words: list[str], base: Path | None, actions: Actions) -> None:
    if name == "gh":
        plain = _plain(words)
        if any(one == "pr" and two in ("create", "merge", "ready") for one, two in zip(plain, plain[1:])):
            actions.pushes.append(Push(words, base))
        return
    while words and words[0].startswith("-"):
        if words[0] == "-C" and len(words) > 1:
            base = _enter(base, words[1])
        words = words[2 if words[0] in ("-C", "-c", "--git-dir", "--work-tree", "--namespace") else 1:]
    if words[:1] == ["push"] and not {"-n", "--dry-run"}.intersection(words):
        actions.pushes.append(Push(words, base))
    elif words[:1] == ["rm"] and "--cached" not in words:
        actions.writes += [Write(word, base, True) for word in _plain(words[1:])]
    elif words[:1] == ["mv"]:
        actions.writes += [Write(word, base, removes) for word, removes in _changed_by("mv", words[1:])]


def _commands(text: str, powershell: bool) -> Iterator[tuple[str, list[str], list[str], list[str]]]:
    """(what ended it, words, files it writes to by `>`, inner commands), without the quotes.

    Only as much of the shell grammar as tells a word from an operator. Stops at a quote
    that is never closed: such a command does not run."""
    words: list[str] = []
    targets: list[str] = []
    inner: list[str] = []
    word: str | None = None
    role = "word"  # of the word being read
    heredocs: list[tuple[str, bool]] = []
    escape = "`" if powershell else "\\"
    at, size = 0, len(text)

    def finish() -> None:
        nonlocal word, role
        if word is None:
            return
        if role == "target":
            targets.append(word)
        elif role in ("heredoc", "heredoc-"):
            heredocs.append((word, role == "heredoc-"))
        elif role == "word":
            words.append(word)
        word, role = None, "word"

    while at < size:
        char = text[at]
        if char == escape and at + 1 < size:
            if text[at + 1] != "\n":
                word = (word or "") + text[at + 1]
            at += 2
        elif quoted := _ANSI_QUOTE.match(text, at):
            word = (word or "") + re.sub(r"\\(.)", r"\1", quoted[1], flags=re.DOTALL)
            at = quoted.end()
        elif char == "'":
            end = text.find("'", at + 1)
            if end < 0:
                return
            word = (word or "") + text[at + 1:end]
            at = end + 1
        elif char == '"':
            at += 1
            word = word or ""
            while at < size and text[at] != '"':
                if text[at] == escape and at + 1 < size:
                    word += text[at + 1] if text[at + 1] in '"\\$`' else text[at:at + 2]
                    at += 2
                elif text.startswith("$(", at) or (text[at] == "`" and not powershell):
                    at = _inner(text, at, inner)
                    word += _UNKNOWN
                else:
                    plain = _NO_MEANING.match(text, at + 1)
                    end = plain.end() if plain else at + 1
                    word += text[at:end]
                    at = end
            if at >= size:
                return
            at += 1
        elif text.startswith(("$(", "<(", ">("), at) or (char == "`" and not powershell):
            at = _inner(text, at, inner)
            word = (word or "") + _UNKNOWN
        elif char == "#" and word is None:
            end = text.find("\n", at)
            at = size if end < 0 else end
        elif char in " \t\r":
            finish()
            at += 1
        elif char == "<":
            finish()
            mark = next(m for m in ("<<<", "<<-", "<<", "<>", "<&", "<") if text.startswith(m, at))
            role = {"<<-": "heredoc-", "<<": "heredoc", "<>": "target"}.get(mark, "input")
            at += len(mark)
        elif char == ">" or text.startswith("&>", at):
            if word is not None and word.isdigit():
                word = None  # the number of a stream
            finish()
            mark = next(m for m in ("&>>", "&>", ">>", ">|", ">&", ">") if text.startswith(m, at))
            at += len(mark)
            copied = re.match(r"\d+-?|-", text[at:]) if mark == ">&" else None
            role = "input" if copied else "target"
        elif char in "\n;&|()":
            finish()
            mark = next(m for m in ("&&", "||", "|&", "\n", ";", "&", "|", "(", ")") if text.startswith(m, at))
            if mark in "()":
                yield "", words, targets, inner
                yield mark, [], [], []
            else:
                yield mark, words, targets, inner
            words, targets, inner, role = [], [], [], "word"
            at += len(mark)
            if char == "\n":
                for end_word, tabs in heredocs:
                    at = _after_heredoc(text, at, end_word, tabs)
                heredocs = []
        else:
            word = (word or "") + char
            at += 1
    finish()
    yield "", words, targets, inner


def _after_heredoc(text: str, at: int, end_word: str, tabs: bool) -> int:
    while at < len(text):
        end = text.find("\n", at)
        end = len(text) if end < 0 else end
        line = text[at:end]
        at = end + 1
        if (line.lstrip("\t") if tabs else line) == end_word:
            break
    return min(at, len(text))


_NO_MEANING = re.compile(r"""[^"\\`$]*""")  # between double quotes
_ANSI_QUOTE = re.compile(r"\$'((?:[^'\\]|\\.)*)'", re.DOTALL)
_HEREDOC = re.compile(r"""<<(-?)[ \t]*(\\?)(["']?)([^\s"'<>;&|()`\\]+)\3""")


def _inner(text: str, at: int, found: list[str]) -> int:
    """Note the command inside $(...), <(...) or `...`; returns where it ends.

    A heredoc in there is skipped. Agents write commit messages like that, and an
    apostrophe or a bracket in the message says nothing about the command."""
    if text[at] == "`":
        end = text.find("`", at + 1)
        end = len(text) if end < 0 else end
        found.append(text[at + 1:end])
        return end + 1
    start = at = at + 2
    depth, quote = 1, ""
    heredocs: list[re.Match[str]] = []
    while at < len(text) and depth:
        char = text[at]
        if not quote and text.startswith("<<<", at):
            at += 2
        elif not quote and (heredoc := _HEREDOC.match(text, at)):
            heredocs.append(heredoc)
            at = heredoc.end() - 1
        elif char == "\n" and heredocs and not quote:
            for heredoc in heredocs:
                at = _after_heredoc(text, at + 1, heredoc[4], bool(heredoc[1])) - 1
            heredocs = []
        elif not quote and (quoted := _ANSI_QUOTE.match(text, at)):
            at = quoted.end() - 1
        elif char == "\\" and quote != "'":
            at += 1
        elif quote:
            quote = "" if char == quote else quote
        elif char in "'\"":
            quote = char
        else:
            depth += (char == "(") - (char == ")")
        at += 1
    if text[start:start + 1] != "(":  # else arithmetic
        found.append(text[start:at - 1])
    return at


def resolved(write: Write) -> list[str]:
    """The path of `write` as an absolute one; more than one for a pattern."""
    if _is_unclear(write.path) or not write.path:
        return []
    if not os.path.isabs(write.path) and write.base is None:
        return []
    full = os.path.join(str(write.base or ""), write.path)
    if any(char in write.path for char in "*?[{"):
        with contextlib.suppress(OSError, ValueError, re.error):
            return [full, *islice(glob.iglob(full.replace("**", "*")), 500)]
    return [full]


# --- the files -------------------------------------------------------------

LOCAL_SETTINGS = ".claude/settings.local.json"
WORKTREES = ".claude/worktrees/"
MAX_FILES = 5000
MAX_BYTES = 4_000_000  # a larger file goes by its size and date
GIT_SECONDS = 5
MAX_TIPS = 300
MAX_SEARCHED = 500
STATE_DAYS = 14


def _git(root: Path, *args: str, data: bytes | None = None) -> bytes | None:
    """Output of a git command, or None if it failed or took too long."""
    try:
        done = subprocess.run(["git", *args], cwd=str(root), env=git_env(), input=data if data is not None else b"",
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=GIT_SECONDS)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def protected_files(root: Path, entries: list[str], is_protected: Callable[[str], bool]) -> dict[str, str]:
    """path -> what is in it, for the protected files that git does not ignore."""
    plain = [entry.rstrip("/") or "." for entry in entries]
    # Git only narrows the list, as asking about each file of a large repository is slow.
    listed = _git(root, "ls-files", "-c", "-o", "--exclude-standard", "-z", "--", *map(_pathspec, entries))
    if listed is None:
        patterns = any(char in entry for entry in entries for char in "*?[")
        names = [name for entry in ([""] if patterns else plain) for name in _walk(root, entry)]
    else:
        names = [os.fsdecode(name) for name in listed.split(b"\0") if name]
    wanted = (name for name in sorted({*names, LOCAL_SETTINGS})
              if is_protected(name) and not name.startswith((WORKTREES, ".agent-state/")))
    return {name: content for name in islice(wanted, MAX_FILES) if (content := _read_content(root, name))}


def _pathspec(entry: str) -> str:
    """What git calls `entry`. It may find more than `is_protected` does, never less."""
    if "[" in entry or "\\" in entry:  # read in another way by git
        return "."
    if any(char in entry for char in "*?"):
        return f":(glob,icase){entry}" + ("**" if entry.endswith("/") else "")
    return f":(literal,icase){entry.rstrip('/') or '.'}"


def _read_content(root: Path, name: str) -> str:
    return _local_settings(root) if name == LOCAL_SETTINGS else _content(root / name)


def _walk(root: Path, entry: str) -> Iterator[str]:
    top = root / entry
    if top.is_file():
        yield entry
    for folder, dirs, names in islice(os.walk(top), MAX_FILES):
        dirs[:] = [d for d in dirs if d not in (".git", "node_modules", "__pycache__", ".agent-state")
                   and not (Path(folder) / d).as_posix().endswith(WORKTREES.rstrip("/"))]
        yield from (Path(folder, name).relative_to(root).as_posix() for name in names)


def _content(path: Path) -> str:
    try:
        info = path.lstat()
        link = os.readlink(path) if stat.S_ISLNK(info.st_mode) else ""
        if link:
            info = path.stat()
        if not stat.S_ISREG(info.st_mode):
            return f"other:{link}"
        if info.st_size > MAX_BYTES:
            return f"large:{link}:{info.st_size}:{info.st_mtime_ns}"
        return f"{link}:{hashlib.sha256(path.read_bytes()).hexdigest()}"
    except (FileNotFoundError, NotADirectoryError):
        return f"link:{os.readlink(path)}" if path.is_symlink() else ""
    except OSError as exc:
        return f"unreadable:{exc.errno}"


def _local_settings(root: Path) -> str:
    """Only what can switch the hooks off. Claude Code itself adds permissions to this
    file when a person says "do not ask again", often just before a command runs."""
    try:
        data = json.loads((root / LOCAL_SETTINGS).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError):
        return ""
    kept = {key: data[key] for key in ("disableAllHooks", "hooks") if data.get(key)} if isinstance(data, dict) else {}
    return json.dumps(kept, sort_keys=True) if kept else ""


# --- history ---------------------------------------------------------------


def _tips(root: Path) -> list[str]:
    """Commits that this clone has a name for, stashes and recent places included."""
    found = b""
    for args in (["for-each-ref", "--format=%(objectname)"], ["rev-parse", "HEAD"],
                 ["reflog", "-n", "50", "--format=%H"], ["stash", "list", "--format=%H"]):
        found += b"\n" + (_git(root, *args) or b"")
    return list(dict.fromkeys(found.decode("ascii", "replace").split()))


def _fetched(root: Path, before: list[str]) -> list[str]:
    """Commits that came from elsewhere since `before`. What was pushed from here did not."""
    listed = (_git(root, "for-each-ref", "--format=%(objectname) %(refname)", "refs/remotes") or b"").splitlines()
    refs = [(os.fsdecode(ref), tip.decode("ascii")) for tip, _, ref in (line.partition(b" ") for line in listed)]
    here = set((_git(root, "for-each-ref", "--format=%(objectname)", "refs/heads") or b"").split()
               + (_git(root, "reflog", "-n", "50", "--format=%H") or b"").split()) if refs else set()
    pushed = {tip for ref, tip in refs if tip not in before and tip.encode("ascii") in here
              and (_git(root, "reflog", "-n1", "--format=%gs", ref) or b"").strip() == b"update by push"}
    # A pull request of a fork has no remote branch.
    fork = (_git(root, "rev-parse", "-q", "--verify", "FETCH_HEAD") or b"").decode("ascii").split()
    return [tip for tip in dict.fromkeys([tip for _, tip in refs] + fork) if tip not in pushed]


def explained(root: Path, names: list[str], now: dict[str, str], tips: list[str]) -> set[str]:
    """Those whose present state comes from `tips` or a remote branch: a pull, a
    checkout, a stash. The commit that a command has just made does not count."""
    known = list(dict.fromkeys(tips + _fetched(root, tips)))
    names = [name for name in names if name != LOCAL_SETTINGS]
    if not known or not names:
        return set()
    lines = "".join(f"{tip}\n" for tip in known).encode("ascii")
    fine: set[str] = set()
    if _git(root, "rev-list", "-n1", "HEAD", "--not", "--stdin", data=lines) == b"":
        # An old commit is checked out. Fine is what is as in there.
        differs = _names(_git(root, "diff", "--name-only", "--no-renames", "--relative", "-z", "HEAD", "--", *names))
        committed = _names(_git(root, "ls-tree", "-z", "--name-only", "HEAD", "--", *names))
        if differs is not None and committed is not None:
            fine = {name for name in names if name not in differs and (name in committed or not now.get(name))}
    rest = [name for name in names if name not in fine]
    return fine | _from_commits(root, rest, now, known, lines)


def _names(listed: bytes | None) -> set[str] | None:
    return None if listed is None else {os.fsdecode(name) for name in listed.split(b"\0") if name}


def _from_commits(root: Path, names: list[str], now: dict[str, str], known: list[str], lines: bytes) -> set[str]:
    prefix = os.fsdecode(_git(root, "rev-parse", "--show-prefix") or b"").rstrip("\n")
    present = [name for name in names if now.get(name) and "\n" not in name and not (root / name).is_symlink()]
    hashed = (_git(root, "hash-object", "--stdin-paths", data="".join(f"{prefix}{name}\n" for name in present)
                   .encode("utf-8", "surrogateescape")) or b"").split() if present else []
    blobs = dict(zip(present, hashed)) if len(hashed) == len(present) else {}
    tips = ["HEAD", *known[:MAX_TIPS]]
    asked = "".join(f"{tip}:{prefix}{name}\n" for name in names for tip in tips)
    answers = (_git(root, "cat-file", "--batch-check=%(objectname)", data=asked.encode("utf-8", "surrogateescape"))
               or b"").splitlines()
    if len(answers) != len(names) * len(tips):
        return set()
    fine: set[str] = set()
    missing: dict[str, str] = {}
    for number, name in enumerate(names):
        ids = [b"" if b" " in answer else answer for answer in answers[number * len(tips):(number + 1) * len(tips)]]
        if not now.get(name):
            # Gone, also from the present commit, as it is from a commit this one builds on.
            gone = [tip for tip, blob in zip(tips[1:], ids[1:]) if not blob]
            if not ids[0] and any(_git(root, "merge-base", "--is-ancestor", tip, "HEAD") is not None
                                  for tip in gone[:20]):
                fine.add(name)
        elif name in blobs:
            if blobs[name] in ids[1:]:
                fine.add(name)
            else:
                missing[name] = blobs[name].decode("ascii")
    return fine | _from_older_commits(root, missing, lines)


def _from_older_commits(root: Path, blobs: dict[str, str], lines: bytes) -> set[str]:
    """One search for all, as it may read the whole history."""
    if not blobs:
        return set()
    names = list(blobs)[:MAX_SEARCHED]
    listed = _git(root, "log", "--stdin", "-m", "--format=", "--raw", "--no-abbrev", "--no-renames", "--relative", "-z",
                  *(f"--find-object={blob}" for blob in {blobs[name] for name in names}),
                  data=lines + b"--\n" + b"".join(os.fsencode(name) + b"\n" for name in names))
    # ":<mode> <mode> <blob> <blob> <letter>", then the path
    parts = (listed or b"").split(b"\0")
    pairs = {(os.fsdecode(path), blob) for entry, path in zip(parts, parts[1:]) if entry.lstrip(b"\n").startswith(b":")
             for blob in entry.decode("ascii", "replace").split()[2:4]}
    return {name for name in names if (name, blobs[name]) in pairs}


# --- before, after and at the stop -----------------------------------------


class Watch:
    """Compares the protected files over the commands of one session.

    Kept in one file per session. `files` is the last state that nobody has to explain,
    per folder. It moves on only while no command runs, so that of two commands side by
    side neither hides what the other did."""

    def __init__(self, path: Path, snapshot: Callable[[Path], dict[str, str]]) -> None:
        self.path = path
        self.snapshot = snapshot
        self.state: dict = {}

    def __enter__(self) -> Watch:
        # The state is replaced on every write. Keep the lock file in place so
        # even callers already waiting on its descriptor share the same lock.
        lock = self.path.with_name(self.path.name + ".lock")
        self._lock_fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            # Some network folders cannot lock. Better to lose what a command side
            # by side notes than to do without the guard and to fail every stop.
            with contextlib.suppress(OSError):
                self._lock()
            self._read_state()
        except BaseException:
            os.close(self._lock_fd)
            raise
        return self

    def _read_state(self) -> None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
            self._clear_old()
        self.state = data if isinstance(data, dict) else {}
        for key, kind in (("roots", dict), ("open", dict), ("reported", dict), ("outside", dict),
                          ("records", dict), ("distrusted", dict), ("unverified", list), ("background_trees", dict)):
            if not isinstance(self.state.get(key), kind):
                self.state[key] = kind()

    def __exit__(self, kind: object, *rest: object) -> None:
        try:
            if kind is None:
                temporary = self.path.with_name(f"{self.path.name}.{os.getpid()}.tmp")
                temporary.write_text(json.dumps(self.state), encoding="utf-8")
                os.replace(temporary, self.path)
        finally:
            os.close(self._lock_fd)

    def _clear_old(self) -> None:
        """These lists of files are of no use once their session is over."""
        for path in self.path.parent.glob("*.shell.json"):
            with contextlib.suppress(OSError):
                if time.time() - path.stat().st_mtime > STATE_DAYS * 86400:
                    path.unlink()

    def _lock(self) -> None:
        """The OS releases the lock on close, including when a hook is killed."""
        if os.name != "nt":
            import fcntl

            fcntl.flock(self._lock_fd, fcntl.LOCK_EX)
            return

        import msvcrt

        # LK_LOCK gives up after ten tries. A snapshot can take longer.
        while True:
            try:
                msvcrt.locking(self._lock_fd, msvcrt.LK_NBLCK, 1)
                return
            except PermissionError:
                time.sleep(0.02)

    def _changes(self, root: str, now: dict[str, str], again: bool = False) -> dict[str, str]:
        """path -> present content, of what changed and does not come from history. What was
        told before is not looked up `again` for each command: that can take seconds."""
        saved = self.state["roots"].get(root) or {}
        old, told = saved.get("files", {}), self.state["reported"].get(root, {})
        # A file that is as it was, but not protected any more, did not change.
        changed = [name for name in {*old, *now} if old.get(name, "") != now.get(name, "")
                   and (name in now or old[name] != _read_content(Path(root), name))]
        same = {name for name in changed if not again and name in told and told[name] == now.get(name, "")}
        rest = [name for name in changed if name not in same]
        fine = explained(Path(root), rest, now, saved.get("tips", [])) if rest else set()
        return {name: now.get(name, "") for name in changed if name not in fine}

    def _accept(self, root: str, now: dict[str, str], but: dict[str, str]) -> None:
        saved = self.state["roots"].get(root) or {}
        old = saved.get("files", {})
        files = {name: content for name, content in now.items() if name not in but}
        files |= {name: old[name] for name in but if name in old}
        # A commit made since holds the change that is still to be explained.
        tips = saved["tips"] if but and "tips" in saved else _tips(Path(root))
        self.state["roots"][root] = {"files": files, "tips": tips}

    def before(self, call: str, roots: list[Path], background: bool, runs_check: bool,
               trees: dict[str, str]) -> None:
        state = self.state
        quiet = not state["open"] and not state.get("background")
        for root in dict.fromkeys([*map(str, roots), *state["roots"]]):
            if not Path(root).is_dir():
                state["roots"].pop(root, None)
                continue
            now = self.snapshot(Path(root))
            if root not in state["roots"]:
                self._accept(root, now, {})
            elif quiet:
                changes = self._changes(root, now)
                told = state["reported"].get(root, {})
                new = [name for name in changes if name not in told]
                if new:
                    state["outside"][root] = sorted({*state["outside"].get(root, []), *new})
                self._accept(root, now, {name: changes[name] for name in changes if name in told})
            if quiet:
                state["records"][root] = record_digest(Path(root))
        state["background"] = bool(state.get("background") or background)
        if background:
            for root, before in trees.items():
                state["background_trees"].setdefault(root, before)
        state["open"][call] = {"check": runs_check, "trees": trees}

    def after(self, call: str) -> tuple[dict[str, list[str]], dict[str, str]]:
        """(folder -> what is newly changed, what `before` got as `trees`)"""
        state = self.state
        entry = state["open"].pop(call, None) or {}
        for root in state["roots"]:
            digest = record_digest(Path(root))
            if entry.get("check"):
                state["records"][root] = digest
            elif digest and digest != state["records"].get(root) and not any(
                    other.get("check") for other in state["open"].values()):
                state["distrusted"][root] = digest
        return self._compare(), entry.get("trees") or {}

    def pending_changes(self, known: list[Path]) -> list[Path]:
        """Work that had no after hook, or that continued past one.

        A background job may outlive this turn. Keep one snapshot per worktree
        and move it forward at each stop, so a past edit is not counted twice."""
        ongoing = self.state["background_trees"]
        snapshots = [ongoing, *(entry.get("trees", {}) for entry in self.state["open"].values())]
        changed = []
        for root in known:
            name = str(root)
            previous = [trees[name] for trees in snapshots if name in trees]
            if previous and root.is_dir():
                now = tree_state(root)
                if any(before != now for before in previous):
                    changed.append(root)
                if name in ongoing:
                    ongoing[name] = now
        return changed

    def _compare(self, again: bool = False) -> dict[str, list[str]]:
        state = self.state
        news = {}
        for root in list(state["roots"]):
            now = self.snapshot(Path(root))
            changes = self._changes(root, now, again)
            told = state["reported"].get(root, {})
            new = sorted(name for name in changes if told.get(name) != changes[name])
            if new:
                news[root] = new
            state["reported"][root] = changes
            if not state["open"] and not state.get("background"):
                self._accept(root, now, changes)
        return news

    def at_stop(self, checked: list[Path]) -> dict[str, list[str]]:
        """What is still changed. No command of this turn runs any more, except in the
        background; one that was interrupted never told us that it ended.

        The stop hook wrote or accepted the records in `checked` itself."""
        self.state["records"] |= {str(root): record_digest(root) for root in checked}
        if self.state["open"] or self.state.get("background") or any(self.state["reported"].values()):
            self.state["open"] = {}
            self._compare(again=True)
        return {root: sorted(names) for root, names in self.state["reported"].items() if names}

    def give_up(self) -> None:
        """People have been told, so this is how the files are from now on."""
        for root in list(self.state["roots"]):
            self._accept(root, self.snapshot(Path(root)), {})
        self.state["reported"], self.state["outside"] = {}, {}


def record_digest(root: Path) -> str:
    try:
        return hashlib.sha256((root / ".agent-state/evidence/latest-fast.json").read_bytes()).hexdigest()
    except OSError:
        return ""


def tree_state(root: Path) -> str:
    """Changes when a file, the commit or the branch does. Cheaper than hashing the tree."""
    listed = _git(root, "status", "--porcelain=v1", "-z", "--branch", "--no-renames", "-uall") or b""
    # Paths start at the top of the repository, which may be above `root`.
    top = os.path.join(os.fsencode(root), (_git(root, "rev-parse", "--show-cdup") or b"").strip())
    total = hashlib.sha256(listed + (_git(root, "rev-parse", "HEAD") or b""))
    for entry in listed.split(b"\0"):
        # The branch header and the empty field after the last NUL name no
        # files. Statting the latter would count creation of .agent-state/ as work.
        if not entry or entry.startswith(b"## "):
            continue
        with contextlib.suppress(OSError, ValueError):
            info = os.lstat(os.path.join(top, entry[3:]))
            total.update(f"{info.st_size}:{info.st_mtime_ns}\n".encode("ascii"))
    return total.hexdigest()
