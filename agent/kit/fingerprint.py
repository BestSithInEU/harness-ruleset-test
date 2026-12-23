"""Identify the exact state of the working tree.

Evidence is tied to this hash, so when in doubt the code includes a file: an
extra file causes a needless re-run, a missed file causes a false "pass".
"""

from __future__ import annotations

import contextlib
import errno
import functools
import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, NamedTuple

import registry
from util import (
    REGISTRY_PATH, STATE_DIR, ArgumentParser, HarnessError, command, git_env, matches_any, repo_root,
)

# In the folder that the edit guard always protects.
BASE_FILE = f"{STATE_DIR}/evidence/base.json"
CACHE_FILE = f"{STATE_DIR}/evidence/digests.json"
# The second copy of what is in BASE_FILE. Git does not push or fetch these by default.
BASE_REFS = "refs/agent-harness/base"
# A link may lead to a whole disk. Beyond the first two limits the files behind it are
# compared by name, size and time (`links_by_date`), beyond the last one not at all
# (`unhashed_links`).
MAX_LINKED_FILES = 10_000
MAX_LINKED_BYTES = 500_000_000
MAX_DATED_FILES = 100_000
# A file that changed this shortly before it was read may change again without a new
# timestamp: some file systems count in steps of two seconds, and Linux stamps a write
# through a memory map only once until the page is written to disk, after half a minute.
RACY_NS = 60_000_000_000
DIRTY_PAGES = Path("/proc/sys/vm")  # where Linux says how long that may take

# --- public API ------------------------------------------------------------


def tree_hash(root: Path) -> str:
    """SHA-256 over paths, content and POSIX execute bits of tracked or non-ignored files.

    A deleted file is left out, so that committing the deletion changes nothing.
    """
    root = Path(root)
    tree = _tree(root)
    digests = _Digests(root)
    total = hashlib.sha256()
    linked: dict[Path, str] = {}
    for rel in tree.hashed():
        path = root / rel
        entry = _entry(path, digests)
        if entry is None:
            continue
        if entry.startswith("LINK:") and os.path.isdir(path):
            target = _real(path)
            if target not in linked:
                linked[target] = _folder_digest(tree, target, digests)
            entry += linked[target]
        total.update(_encode(rel) + b"\0" + entry.encode("ascii") + b"\n")
    digests.save()
    return total.hexdigest()


def stat_state(root: Path) -> dict[str, tuple]:
    """Path -> size, times and identity of every file that `tree_hash` covers. Give two
    of these to `touched` to find edits in between, also those undone since."""
    root = Path(root)
    tree = _tree(root)
    out: dict[str, tuple] = {}
    linked: dict[Path, str] = {}
    for rel in tree.hashed():
        path = root / rel
        try:
            info = path.lstat()
            # A folder's time changes with every temporary file in it. For devices see _entry.
            if stat.S_ISDIR(info.st_mode) or stat.S_ISCHR(info.st_mode):
                continue
            state = _stamp(info)
            if stat.S_ISLNK(info.st_mode):
                if os.path.isdir(path):
                    target = _real(path)
                    if target not in linked:
                        linked[target] = _dated_digest(tree.behind(target))
                    state += (linked[target],)
                elif _leads_to_file(path):
                    state += _stamp(path.stat())
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError as exc:
            raise _unreadable(path, exc) from exc
        out[rel] = state
    return out


def touched(before: dict[str, tuple], after: dict[str, tuple]) -> list[str]:
    """Files written, replaced, added or removed between two `stat_state`s, even if
    their contents are the same again. A changed mode or a new hard link counts too."""
    return sorted((p for p in before.keys() | after.keys() if before.get(p) != after.get(p)), key=_encode)


def unhashed_links(root: Path) -> list[str]:
    """Links to folders with far too many files, or that cannot be read. A change
    behind one does not change the tree hash."""
    return [rel for rel, linked in _linked_folders(_tree(Path(root))) if linked.how == NOT_AT_ALL]


def links_by_date(root: Path) -> list[str]:
    """Links to folders too large to read each time. A change there is noticed by names,
    sizes and times only."""
    return [rel for rel, linked in _linked_folders(_tree(Path(root))) if linked.how == BY_DATE]


def partly_hashed_links(root: Path) -> list[str]:
    """Links to folders of which git lists some files and ignores others. Changes to the
    ignored ones go unnoticed, as they do without the link."""
    root = Path(root)
    if not _in_git(root):
        return []
    tree = _tree(root)
    found: dict[Path, bool] = {}
    ours: list[str] | None = None
    out = []
    for rel in tree.hashed():
        if not (root / rel).is_symlink() or not os.path.isdir(root / rel):
            continue
        target = _real(root / rel)
        if target not in found:
            inside = tree.relative(target)
            if tree.root.is_relative_to(target) or tree.accounts_for(target):
                found[target] = False  # the whole repository, or left out on purpose
            elif inside in tree.folders:
                ours = _ignored(root) if ours is None else ours
                found[target] = any(name.startswith(inside + "/") and not tree.accounts_for(tree.root / name)
                                    for name in ours)
            else:
                found[target] = inside is None and _is_repository(target) and bool(_ignored(target))
        if found[target]:
            out.append(rel)
    return out


def head_commit(root: Path) -> str | None:
    """Commit id of HEAD, or None without a repository or without a commit."""
    root = Path(root)
    return _resolve(root, "HEAD") if _in_git(root) else None


def changed_files(root: Path, base_ref: str, tier: str = "fast") -> list[str]:
    """Files differing from one of `comparison_bases`, plus uncommitted
    and untracked ones. Without any commit or repository: every file.

    Also listed, because git cannot say whether they changed: files whose
    changes it was told to hide, and links to something it does not track. A
    changed submodule or directory link adds an entry such as `lib/`, which `glob_match` takes as
    "unknown files below lib"."""
    root = Path(root)
    if not _in_git(root) or _resolve(root, "HEAD") is None or not _git_files(root):
        names = _list_files(root)  # also when an outer repository ignores this folder
        return _clean(names + [p + "/" for p in names if (root / p).is_symlink() and os.path.isdir(root / p)])
    # Without a common commit (shallow clone or unrelated history), comparing with
    # the ref itself lists too many files, never too few.
    bases = comparison_bases(root, base_ref, tier) or [_resolve(root, _qualified(root, base_ref)) or "HEAD"]
    names = [name for base in bases for name in _git_changes(root, base)]
    names += _expand(root, hidden_files(root)) + _hidden_in_submodules(root)
    return _clean(names + _changed_links(_tree(root), names))


def has_uncommitted_changes(root: Path) -> bool:
    """Whether git sees a difference with HEAD (False without a commit)."""
    root = Path(root)
    return head_commit(root) is not None and bool(_clean(_git_changes(root, "HEAD")))


def hidden_files(root: Path) -> list[str]:
    """Files marked skip-worktree or assume-unchanged. `git diff` never reports
    them, so an edit to one has to be looked for. In a sparse checkout, skip-worktree
    files that are not on disk are left out: see `sparse_files`."""
    root = Path(root)
    return _clean(sorted(_flagged(root) - set(sparse_files(root))))


def sparse_files(root: Path) -> list[str]:
    """Files that are not on disk because this is a sparse checkout. Nobody can tell
    these from files that someone deleted and then marked skip-worktree."""
    root = Path(root)
    missing = _missing_skipped(root)
    if not missing or _git(root, "config", "--type=bool", "core.sparseCheckout").stdout.strip() != b"true":
        return []
    return missing


def _missing_skipped(root: Path) -> list[str]:
    return _clean([p for p in _flagged(root, only_skipped=True) if not os.path.lexists(root / p)])


def require_materialized(root: Path, operation: str) -> None:
    """A missing file may be a customized tracked file outside the sparse checkout."""
    # Also protect missing files manually marked skip-worktree without sparse mode.
    missing = _missing_skipped(root)
    if missing:
        raise HarnessError(
            f"{operation} needs a full checkout. A sparse checkout or skip-worktree omits {len(missing)} "
            f"tracked file(s), including {missing[0]!r}. Run it in a full worktree")


def ref_exists(root: Path, ref: str) -> bool:
    """Whether `ref` names a commit here (False outside a repository)."""
    root = Path(root)
    return _in_git(root) and _resolve(root, _qualified(root, ref)) is not None


def merge_base(root: Path, ref: str) -> str | None:
    """The commit where HEAD and `ref` parted, or None if there is none."""
    root = Path(root)
    if head_commit(root) is None:
        return None
    target = _target(root, ref)
    return _common(root, "HEAD", target) if _resolve(root, target) else None


def comparison_bases(root: Path, ref: str, tier: str = "fast") -> list[str]:
    """The commits to compare with; a change against any of them counts.

    The merge-base alone is not enough if `ref` is a branch of this clone: it can
    be moved up to HEAD, renamed, or be the one being worked on, and then nothing
    is left to compare. So the last commit of it that passed counts as well."""
    root = Path(root)
    base, passed = merge_base(root, ref), _remembered(root, ref, tier)
    bases = [base] if base else []
    if passed is None or passed == base:
        return bases
    if _resolve(root, passed) is None:
        raise HarnessError(
            f"{BASE_FILE} names commit {passed}, which no longer exists, so earlier changes cannot "
            "be compared. A person should look at the history and then delete that file and the "
            f"refs under {BASE_REFS}/")
    if base is None or _contains(root, "HEAD", passed) or (
            not _follows_remote(root, ref) and _is_rewritten(root, ref, base, passed)):
        bases.append(passed)
    return bases


def _is_rewritten(root: Path, ref: str, base: str, passed: str) -> bool:
    """Whether HEAD is, or builds on, a base branch that no longer has `passed`. An
    older branch that never had that commit is not to blame for what it lacks."""
    target = _target(root, ref)
    if head_commit(root) == _resolve(root, target):
        return True
    return not _contains(root, target, passed) and not _contains(root, passed, base)


def is_local_base(root: Path, ref: str) -> bool:
    """Whether `ref` can be moved by anyone who can run git in this clone."""
    root = Path(root)
    return head_commit(root) is not None and (
        _remembered(root, ref, "fast") is not None or
        _target(root, ref).startswith(("refs/heads/", "refs/tags/")))


def remember_base(root: Path, ref: str) -> None:
    """Store where a local `ref` is now, unless there is a memory of it already."""
    root = Path(root)
    in_file = len(_read_memory(root / BASE_FILE, ref)) == len(registry.TIERS)
    if in_file and len(_read_refs(root, ref)) == len(registry.TIERS):
        return
    if head_commit(root) is None or not _is_named_here(root, ref):
        return
    now = _resolve(root, _target(root, ref))
    start = {tier: _latest_memory(root, ref, tier) or now for tier in registry.TIERS}
    entries = {tier: (commit, False) for tier, commit in start.items() if commit}
    if in_file:
        _write_refs(root, ref, entries)
    else:
        _store_memory(root, ref, entries)


def advance_base(root: Path, ref: str, tiers: tuple[str, ...]) -> list[str]:
    """After `tiers` passed: remember this commit, if it is the tip of `ref`. A pass
    elsewhere says nothing about that commit.

    Not if files differ from the commit. The pass may be owed to an edit that was
    never committed. Returns those files."""
    root = Path(root)
    head = head_commit(root)
    if head is None or not _is_named_here(root, ref) or head != _resolve(root, _target(root, ref)):
        return []
    known, copy = _read_memory(root / BASE_FILE, ref), _read_refs(root, ref)
    if all(known.get(tier) == (head, True) and copy.get(tier) == head for tier in tiers):
        return []
    excluded = registry.load(root).settings.fingerprint_exclude
    differing = [p for p in _clean(_git_changes(root, "HEAD") + hidden_files(root))
                 if not matches_any(p, excluded)]
    if not differing:
        _store_memory(root, ref, {tier: (head, True) for tier in tiers})
    return differing


def worktrees(root: Path, with_harness: bool = True) -> list[Path]:
    """This folder in every worktree of the clone, the main one first."""
    root = Path(root)
    prefix = os.fsdecode(_git(root, "rev-parse", "--show-prefix").stdout).rstrip("\n")
    found = [folder / prefix for folder in worktree_tops(root)]
    return [path for path in found if not with_harness or (path / REGISTRY_PATH).is_file()]


def worktree_tops(root: Path) -> list[Path]:
    """The top folder of every worktree of the clone, the main one first."""
    root = Path(root)
    listed = [Path(line.removeprefix("worktree ")) for line in
              os.fsdecode(_git(root, "worktree", "list", "--porcelain").stdout).splitlines()
              if line.startswith("worktree ")]
    if not listed:
        return []
    top = os.fsdecode(_git(root, "rev-parse", "--show-toplevel").stdout).rstrip("\n")
    if not (listed[0] / ".git").exists():
        # The git folder itself: a bare clone, a submodule or --separate-git-dir.
        real = _git(listed[0], "rev-parse", "--show-toplevel") if listed[0].is_dir() else None
        listed[:1] = [Path(os.fsdecode(real.stdout.rstrip(b"\n")))] if real and real.returncode == 0 else []
    if top and Path(top) not in listed:
        listed.insert(0, Path(top))
    return listed


def base_ref_resolved(root: Path, ref: str) -> bool | None:
    """Whether changes can be compared with `ref`: it names a commit that shares
    history with HEAD. None without a repository or a commit."""
    root = Path(root)
    return None if head_commit(root) is None else merge_base(root, ref) is not None


@command
def main(argv: list[str]) -> int:
    parser = ArgumentParser(prog="fingerprint", description="Print the tree hash.")
    parser.parse_args(argv)
    print(tree_hash(repo_root()))
    return 0


# --- git -------------------------------------------------------------------


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
    try:
        return subprocess.run(
            ["git", *args], cwd=str(root), env=git_env(),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
    except OSError as exc:
        raise HarnessError(f"cannot run git in {root}: {exc}") from exc


def _git_ok(root: Path, *args: str) -> bytes:
    result = _git(root, *args)
    if result.returncode != 0:
        message = result.stderr.decode("utf-8", errors="replace").strip()
        raise HarnessError(f"git {args[0]} failed in {root}: {message}")
    return result.stdout


def _in_git(root: Path) -> bool:
    try:
        result = _git(root, "rev-parse", "--is-inside-work-tree")
    except HarnessError:
        if any((p / ".git").exists() for p in (root, *root.resolve().parents)):
            raise
        return False  # no git program, and no repository either
    if result.returncode == 0:
        return result.stdout.strip() == b"true"
    message = result.stderr.decode("utf-8", errors="replace").strip()
    if "not a git repository" in message:
        return False
    # For example "dubious ownership": the user must fix it, not us guess.
    raise HarnessError(f"git cannot read the repository at {root}: {message}")


def _resolve(root: Path, ref: str) -> str | None:
    if not ref or ref.startswith("-"):
        raise HarnessError(f"not a usable git ref: {ref!r}")
    result = _git(root, "rev-parse", "--verify", "--quiet", ref + "^{commit}")
    return result.stdout.decode("ascii").strip() if result.returncode == 0 else None


def _full_name(root: Path, ref: str) -> str:
    return os.fsdecode(_git(root, "rev-parse", "--symbolic-full-name", ref).stdout.strip())


def _qualified(root: Path, ref: str) -> str:
    """`ref` spelled in full. Git itself prefers a tag to a branch and a branch to
    a remote one, so `git tag main` would change what `main` means."""
    for prefix in ("refs/remotes/", "refs/heads/", "refs/tags/"):
        if not ref.startswith("-") and _resolve(root, prefix + ref) is not None:
            return prefix + ref
    return _full_name(root, ref) or ref


def _target(root: Path, ref: str) -> str:
    """What to compare with: the remote branch that a local one follows, if any."""
    name = _qualified(root, ref)
    if name.startswith("refs/heads/"):
        upstream = _full_name(root, name.removeprefix("refs/heads/") + "@{upstream}")
        if upstream.startswith("refs/remotes/") and _resolve(root, upstream):
            return upstream
    return name


def _is_named_here(root: Path, ref: str) -> bool:
    """A branch or tag of this clone, or a name that is gone."""
    return not _qualified(root, ref).startswith("refs/remotes/") and ref != "HEAD"


def _follows_remote(root: Path, ref: str) -> bool:
    return _target(root, ref).startswith("refs/remotes/")


def _common(root: Path, one: str, other: str) -> str | None:
    result = _git(root, "merge-base", one, other)
    return result.stdout.decode("ascii").split()[0] if result.returncode == 0 else None


def _contains(root: Path, tip: str, commit: str) -> bool:
    return _git(root, "merge-base", "--is-ancestor", commit, tip).returncode == 0


def _store_memory(root: Path, ref: str, entries: dict[str, tuple[str, bool]]) -> None:
    """In this folder, in the main worktree, which outlives the others, and in git. A
    sandbox may deny any of these. That must not keep the checks from running."""
    _write_refs(root, ref, entries)
    with contextlib.suppress(HarnessError):
        _write_memory(root / BASE_FILE, ref, entries)
    for path in _worktree_memories(root)[:1]:
        kept = _read_memory(path, ref)
        news = {tier: entry for tier, entry in entries.items() if entry[1] or tier not in kept}
        if news and (path.parents[2] / REGISTRY_PATH).is_file():
            with contextlib.suppress(HarnessError):
                _write_memory(path, ref, news)


def _write_memory(path: Path, ref: str, entries: dict[str, tuple[str, bool]]) -> None:
    entries = {**_read_memory(path, ref), **entries}
    data: dict[str, Any] = {tier: {"commit": commit, "passed": passed} for tier, (commit, passed) in entries.items()}
    others = {name: {tier: table[tier] for tier in registry.TIERS if tier in table}
              for name, table in _memory_tables(path).items() if name != ref}
    if others:
        data["others"] = others
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(json.dumps({"base_ref": ref, **data}, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, path)
    except OSError as exc:
        raise HarnessError(f"cannot write {path}: {exc}") from exc


def _memory_tables(path: Path) -> dict[str, dict]:
    """base_ref -> its table. The last one written is at the top level of the file, where
    earlier versions of the harness, perhaps in another worktree, look for it."""
    data = _read_json(path)
    others = data.get("others")
    tables = {name: table for name, table in others.items() if isinstance(table, dict)} if isinstance(others, dict) else {}
    if isinstance(data.get("base_ref"), str):
        tables[data["base_ref"]] = data
    return tables


def _read_json(path: Path) -> dict[str, Any]:
    """Empty if there is no usable file."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _memory_ref(ref: str, tier: str) -> str:
    """One level per base_ref: git cannot hold both `x` and `x/y`."""
    name = "".join(chr(b) if chr(b).isalnum() and b < 128 or b in b"-_" else f"%{b:02X}" for b in _encode(ref))
    return f"{BASE_REFS}/{tier}/{name}"


def _read_refs(root: Path, ref: str) -> dict[str, str]:
    """tier -> commit. Read only when the files have nothing: a command that moves these
    refs then changes nothing, and one that deletes the files is not enough."""
    listed = _git(root, "for-each-ref", "--format=%(objecttype) %(objectname) %(refname)", BASE_REFS)
    names = {_memory_ref(ref, tier): tier for tier in registry.TIERS}
    lines = [line.split(" ", 2) for line in os.fsdecode(listed.stdout).splitlines()]
    return {names[name]: commit for kind, commit, name in lines if kind == "commit" and name in names}


def _write_refs(root: Path, ref: str, entries: dict[str, tuple[str, bool]]) -> None:
    """Does nothing if git may not write, as in a sandbox. An old ref is harmless then."""
    kept = _read_refs(root, ref)
    for tier, (commit, passed) in entries.items():
        if kept.get(tier) != commit and (passed or tier not in kept):
            _git(root, "-c", f"core.hooksPath={os.devnull}", "update-ref", _memory_ref(ref, tier), commit)


def _read_memory(path: Path, ref: str) -> dict[str, tuple[str, bool]]:
    """tier -> (commit, whether it passed that tier)."""
    data = _memory_tables(path).get(ref, {})
    entries = {}
    for tier in registry.TIERS:
        entry = data.get(tier)
        if not isinstance(entry, dict):
            continue
        commit = entry.get("commit")
        if isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{40,64}", commit):
            entries[tier] = (commit, entry.get("passed") is True)
    return entries


def _remembered(root: Path, ref: str, tier: str) -> str | None:
    """The last commit that passed, or None if a remote branch makes it needless."""
    if head_commit(root) is None or not _is_named_here(root, ref):
        return None
    commit = _latest_memory(root, ref, tier)
    if commit and _follows_remote(root, ref) and _contains(root, _target(root, ref), commit):
        return None
    return commit


def _latest_memory(root: Path, ref: str, tier: str) -> str | None:
    """The stored commit, or a later one that passed in another worktree. The copy in
    git counts only if no file has one."""
    best = _read_memory(root / BASE_FILE, ref).get(tier, (None, False))[0]
    for path in _worktree_memories(root):
        commit, passed = _read_memory(path, ref).get(tier, (None, False))
        if commit and commit != best and (best is None or (passed and _contains(root, commit, best))):
            best = commit
    return best or _read_refs(root, ref).get(tier)


def _worktree_memories(root: Path) -> list[Path]:
    folders = worktrees(root, with_harness=False)
    return [folder / BASE_FILE for folder in folders] if len(folders) > 1 else []


def _git_changes(root: Path, base: str) -> list[str]:
    diff = ("diff", "--raw", "-z", "--no-renames", "--no-ext-diff",
            "--relative", "--ignore-submodules=none")
    # The second one finds staged changes that the working tree has since undone.
    fields = _names(_git_ok(root, *diff, base, "--"))
    fields += _names(_git_ok(root, *diff, "--cached", "HEAD", "--"))
    names, folders = [], []
    for modes, name in zip(fields[::2], fields[1::2]):
        names.append(name)
        old, new = modes[1:].split()[:2]
        # Git does not say whether a removed link used to point to a directory.
        if "160000" in (old, new) or (old == "120000" and new != old):
            folders.append(name + "/")
    names += [name for name in _names(_git_ok(root, "ls-files", "-o", "--exclude-standard", "-z"))
              if not _is_device(root / name)]
    # Git says nothing about files in the folder of a submodule that was never fetched.
    names += [name for name in _gitlinks(root) if _is_unfilled(root / name) and _walk(root / name)]
    # Not expanded: a submodule's files may be gone or never fetched.
    return _expand(root, names) + folders


def _is_device(path: Path) -> bool:
    """Claude's sandbox puts these where a file may not be created. A link to one is a link."""
    try:
        return stat.S_ISCHR(path.lstat().st_mode)
    except OSError:
        return False


def _names(raw: bytes) -> list[str]:
    return [n.decode("utf-8", errors="surrogateescape") for n in raw.split(b"\0") if n]


# --- listing and hashing ---------------------------------------------------


def _encode(path: str) -> bytes:
    return path.encode("utf-8", errors="surrogateescape")


def _git_files(root: Path) -> list[str]:
    return _names(_git_ok(root, "ls-files", "-c", "-o", "--exclude-standard", "-z"))


def _list_files(root: Path, limit: int | None = None) -> list[str]:
    if _in_git(root):
        names = _git_files(root)
        if names:
            return _clean(_expand(root, names))
        # Nothing listed: probably a folder that an outer repository ignores.
        # Its hash would never change, so look at the disk instead.
    return _clean(_walk(root, limit))


def _clean(paths: list[str]) -> list[str]:
    """Unique, sorted, without the harness's own state."""
    return sorted(
        {p for p in paths if p != STATE_DIR and not p.startswith(STATE_DIR + "/")}, key=_encode
    )


def _expand(root: Path, names: list[str]) -> list[str]:
    """Git lists a submodule or nested repository as one path; add its files.

    Another worktree of this repository is left out: it is separate work. Git
    lists it with a trailing slash, unless someone added it as a submodule."""
    out = []
    submodules: set[str] | None = None
    for name in names:
        if name.endswith("/") and _is_linked_worktree(root, root / name):
            continue
        name = name.rstrip("/")
        out.append(name)
        path = root / name
        if not path.is_symlink() and os.path.isdir(path) and os.path.exists(path / ".git"):
            out += [f"{name}/{inner}" for inner in _list_files(path)]
        elif _is_unfilled(path):
            submodules = set(_gitlinks(root)) if submodules is None else submodules
            if name in submodules:
                out += [f"{name}/{inner}" for inner in _walk(path)]
    return out


def _gitlinks(root: Path) -> list[str]:
    """The submodules in the index, whether they were fetched or not."""
    staged = _names(_git_ok(root, "ls-files", "-s", "-z"))
    return [line.split("\t", 1)[1] for line in staged if line.startswith("160000")]


def _is_unfilled(path: Path) -> bool:
    """A folder that is no repository, though git lists it as one path."""
    return not path.is_symlink() and os.path.isdir(path) and not os.path.lexists(path / ".git")


def _flagged(root: Path, only_skipped: bool = False) -> set[str]:
    if not _in_git(root):
        return set()
    entries = _names(_git_ok(root, "ls-files", "-v", "-z"))
    return {e[2:] for e in entries if e[0] in "Ss" or (e[0].islower() and not only_skipped)}


def _hidden_in_submodules(root: Path) -> list[str]:
    out = []
    for name in _gitlinks(root):
        path = root / name
        if not path.is_symlink() and os.path.exists(path / ".git"):
            out += [f"{name}/{inner}" for inner in hidden_files(path) + _hidden_in_submodules(path)]
    return out


def _is_repository(folder: Path) -> bool:
    return _in_git(folder) and bool(_git_files(folder))


def _ignored(root: Path) -> list[str]:
    """What git ignores, a wholly ignored folder as one name. Without the caches that
    tools leave everywhere and that no check depends on."""
    names = _names(_git_ok(root, "ls-files", "-o", "-i", "--exclude-standard", "--directory", "-z"))
    return [name for name in names if PurePosixPath(name).name not in ("__pycache__", "node_modules", STATE_DIR)]


def _is_linked_worktree(root: Path, path: Path) -> bool:
    if not (path / ".git").is_file():
        return False
    ours, theirs = (_git(p, "rev-parse", "--git-common-dir") for p in (root, path))
    if ours.returncode or theirs.returncode:
        return False
    return ((root / os.fsdecode(ours.stdout.rstrip(b"\r\n"))).resolve()
            == (path / os.fsdecode(theirs.stdout.rstrip(b"\r\n"))).resolve())


def _walk(root: Path, limit: int | None = None) -> list[str]:
    def fail(exc: OSError) -> None:
        raise HarnessError(f"cannot list {exc.filename}: {exc.strerror}") from exc

    out = []
    seen = 0
    for folder, dirs, files in os.walk(root, onerror=fail):
        base = Path(folder)
        dirs[:] = [d for d in dirs if d != ".git" and not (base == root and d == STATE_DIR)]
        links = [d for d in dirs if (base / d).is_symlink()]  # listed, never entered
        inside = "" if base == root else base.relative_to(root).as_posix() + "/"
        out += [inside + n for n in files + links if n != ".git"]
        seen += 1 + len(files) + len(links)
        if limit is not None and seen > limit:
            raise HarnessError(f"more than {limit} files in {root}")
    return out


def _execute_bits(mode: int) -> int:
    """The owner's only, as in git: the umask of a checkout decides about the others."""
    return mode & stat.S_IXUSR if os.name == "posix" else 0


def _entry(path: Path, digests: _Digests) -> str | None:
    """What to hash for one path, or None if it does not exist."""
    try:
        mode = path.lstat().st_mode
        if stat.S_ISCHR(mode):  # Claude's sandbox puts these where a file may not be created
            return None
        if stat.S_ISREG(mode):
            return f"{_execute_bits(mode)}:{digests.of(path)}"
        if stat.S_ISLNK(mode):
            link = hashlib.sha256(os.fsencode(os.readlink(path))).hexdigest()
            # Also cover the target: it may be ignored or outside the tree.
            target = f"{_execute_bits(path.stat().st_mode)}:{digests.of(path)}" if _leads_to_file(path) else ""
            return f"LINK:{link}:{target}"
        return "DIRECTORY" if stat.S_ISDIR(mode) else "SPECIAL"
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as exc:
        raise _unreadable(path, exc) from exc


def _unreadable(path: Path, exc: OSError) -> HarnessError:
    return HarnessError(f"cannot read {path}: {exc.strerror or exc}. Fix its permissions, or list it "
                        "in .gitignore or settings.fingerprint_exclude")


def _leads_to_file(link: Path) -> bool:
    """False for a folder, a broken link or a loop. Raises if access is denied."""
    try:
        return stat.S_ISREG(os.stat(link).st_mode)
    except OSError as exc:
        if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
            return False
        raise


def _stamp(info: os.stat_result) -> tuple[int, ...]:
    return (info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino, info.st_dev)


def _in_memory(device: int) -> bool:
    """Whether this is a tmpfs, where pages are never written out: see RACY_NS."""
    try:
        mounts = Path("/proc/self/mountinfo").read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return False
    number = f"{os.major(device)}:{os.minor(device)}"
    return any(line.split()[2] == number and " - tmpfs " in line for line in mounts)


def _racy_ns() -> int:
    """RACY_NS, or more where Linux keeps written pages longer than the usual 35 seconds.
    Power savers for laptops set that to two minutes."""
    try:
        expire, interval = (int((DIRTY_PAGES / f"dirty_{name}_centisecs").read_text())
                            for name in ("expire", "writeback"))
    except (OSError, ValueError):
        return RACY_NS
    # Without an interval nothing is written out until memory runs short.
    return RACY_NS * max(3500, expire + interval) // 3500 if interval else RACY_NS * 1_000_000


class _Digests:
    """Digests of file contents, kept in CACHE_FILE to save reading unchanged files.

    A file counts as unchanged if its whole `_stamp` is. Any program can set the mtime
    back, but not the ctime. What cannot be relied on is not stored: a file that changed
    just before it was read, one on another file system than the cache, and everything if
    this file system has no true ctime. Windows has none, and CI does not use the cache,
    as a shell command could forge it, like all evidence here."""

    def __init__(self, root: Path) -> None:
        self.path = root / CACHE_FILE
        self.used = (os.name != "nt" and (root / REGISTRY_PATH).is_file()
                     and not any(os.environ.get(name) for name in ("CI", "HARNESS_NO_CACHE")))
        files = _read_json(self.path).get("files") if self.used else None
        self.old: dict[str, Any] = files if isinstance(files, dict) else {}
        self.new: dict[str, Any] = {}

    def of(self, path: Path) -> str:
        # Opened also if its digest is known: an unreadable file must not go unnoticed,
        # and a network file system then asks its server about changes.
        with open(path, "rb") as handle:
            if not self.used:
                return hashlib.file_digest(handle, "sha256").hexdigest()
            stamp = _stamp(os.fstat(handle.fileno()))
            known = self.old.get(str(path))
            if (isinstance(known, list) and tuple(known[:-1]) == stamp and isinstance(known[-1], str)
                    and re.fullmatch(r"[0-9a-f]{64}", known[-1])):
                self.new[str(path)] = known
                return known[-1]
            settled, device = self._clock  # before reading
            digest = hashlib.file_digest(handle, "sha256").hexdigest()
            changed, where = stamp[2], stamp[4]
            if where == device and changed < settled and _stamp(os.fstat(handle.fileno())) == stamp:
                self.new[str(path)] = [*stamp, digest]
        return digest

    @functools.cached_property
    def _clock(self) -> tuple[int, int | None]:
        """Before which time a change is old enough, by the clock of the file system, and which
        one that is. No device if its ctime follows the mtime, or if nothing can be written there."""
        early = 1_000_000_000_123_456_000
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryFile(dir=self.path.parent) as probe:
                os.utime(probe.fileno(), ns=(early, early))
                info = os.fstat(probe.fileno())
        except (OSError, TypeError, NotImplementedError):  # the last two: no utime on an open file
            return 0, None
        true = info.st_mtime_ns == early and info.st_ctime_ns != early and not _in_memory(info.st_dev)
        return info.st_ctime_ns - _racy_ns(), info.st_dev if true else None

    def save(self) -> None:
        if not self.used or self.new == self.old:
            return
        temporary = self.path.with_name(f"{self.path.name}.{os.getpid()}.tmp")
        with contextlib.suppress(OSError):  # slower next time, nothing else
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary.write_text(json.dumps({"files": self.new}, separators=(",", ":")), encoding="utf-8")
            os.replace(temporary, self.path)


# --- links -----------------------------------------------------------------
# os.path instead of Path.resolve(), is_dir() and is_file(): depending on the
# Python version, those raise on a loop or on a target we may not look at.


def _real(path: Path) -> Path:
    return Path(os.path.realpath(path))


BY_CONTENT, BY_DATE, NOT_AT_ALL = "content", "date", "not at all"


class _Linked(NamedTuple):
    """The files in a linked folder that the tree does not account for."""
    how: str  # they are compared
    files: list[tuple[str, Path]]


@dataclass(frozen=True)
class _Tree:
    root: Path  # with links resolved
    files: frozenset[str]
    excluded: list[str]
    known: dict[Path, _Linked] = field(default_factory=dict)

    def behind(self, target: Path) -> _Linked:
        if target not in self.known:
            self.known[target] = _behind_link(self, target)
        return self.known[target]

    def hashed(self) -> list[str]:
        return sorted((p for p in self.files if not matches_any(p, self.excluded)), key=_encode)

    @functools.cached_property
    def folders(self) -> set[str]:
        """Every folder that holds a listed file, "." included."""
        return {p.as_posix() for name in self.files for p in PurePosixPath(name).parents}

    def relative(self, path: Path) -> str | None:
        return path.relative_to(self.root).as_posix() if path.is_relative_to(self.root) else None

    def accounts_for(self, path: Path) -> bool:
        """Hashed under its own name, or left out on purpose."""
        rel = self.relative(path)
        return rel is not None and self.covers(rel)

    def covers(self, rel: str) -> bool:
        parts = rel.split("/")
        return (rel in self.files or parts[0] == STATE_DIR or ".git" in parts
                or matches_any(rel, self.excluded))


def _tree(root: Path) -> _Tree:
    excluded: list[str] = []
    if (root / REGISTRY_PATH).is_file():
        excluded = registry.load(root).settings.fingerprint_exclude
    return _Tree(root.resolve(), frozenset(_list_files(root)), excluded)


def _linked_folders(tree: _Tree) -> list[tuple[str, _Linked]]:
    links = [p for p in tree.hashed() if (tree.root / p).is_symlink() and os.path.isdir(tree.root / p)]
    return [(p, tree.behind(_real(tree.root / p))) for p in links]


def _behind_link(tree: _Tree, target: Path) -> _Linked:
    out: list[tuple[str, Path]] = []
    size = 0
    how = BY_CONTENT
    pending, seen = [target], set()
    try:
        while pending:
            folder = pending.pop()
            if folder in seen:
                continue
            seen.add(folder)
            within = tree.relative(folder)
            if within in tree.folders:
                continue  # git listed what is in it already; see partly_hashed_links
            # Files of this repository, seen from a folder above it, are hashed or ignored.
            below = tree.root.relative_to(folder).as_posix() + "/" if tree.root.is_relative_to(folder) else None
            for name in _list_files(folder, MAX_DATED_FILES):
                if below == "./" or (below and name.startswith(below)):
                    continue
                if within is not None and tree.covers(f"{within}/{name}"):
                    continue
                path = folder / name
                out.append((f"{len(seen)}/{name}", path))
                if path.is_symlink() and os.path.isdir(path):
                    pending.append(_real(path))
                elif how == BY_CONTENT and os.path.isfile(path):
                    size += path.stat().st_size
                    if not os.access(path, os.R_OK):
                        how = BY_DATE
                if len(out) > MAX_LINKED_FILES or size > MAX_LINKED_BYTES:
                    how = BY_DATE
                if len(out) > MAX_DATED_FILES:
                    return _Linked(NOT_AT_ALL, [])
    except (HarnessError, OSError):
        return _Linked(NOT_AT_ALL, [])
    return _Linked(how, out)


def _folder_digest(tree: _Tree, target: Path, digests: _Digests) -> str:
    linked = tree.behind(target)
    if linked.how != BY_CONTENT:
        return _dated_digest(linked)
    total = hashlib.sha256()
    for name, path in linked.files:
        entry = _entry(path, digests)
        if entry is not None:
            total.update(_encode(name) + b"\0" + entry.encode("ascii") + b"\n")
    return total.hexdigest()


def _dated_digest(linked: _Linked) -> str:
    """Of names, sizes and times. Not of inode and device: those may differ after a
    restart although nothing changed."""
    if linked.how == NOT_AT_ALL:
        return "NOT-HASHED"
    total = hashlib.sha256()
    for name, path in linked.files:
        try:
            info = path.lstat()
            if stat.S_ISDIR(info.st_mode):  # a repository; its files are listed too
                continue
            if stat.S_ISLNK(info.st_mode) and _leads_to_file(path):
                info = path.stat()
        except (FileNotFoundError, NotADirectoryError):
            continue
        except OSError as exc:
            raise _unreadable(path, exc) from exc
        total.update(_encode(name) + f"\0{_stamp(info)[:3]}:{_execute_bits(info.st_mode)}\n".encode("ascii"))
    return "BY-DATE:" + total.hexdigest()


def _changed_links(tree: _Tree, changed: list[str]) -> list[str]:
    """Links that lead to a changed path, or to files git knows nothing about."""
    targets = {}
    out = []
    for rel in sorted(tree.files, key=_encode):
        path = tree.root / rel
        if not path.is_symlink():
            continue
        if matches_any(rel, tree.excluded):
            unknown = False
        elif os.path.isdir(path):
            linked = tree.behind(_real(path))
            unknown = bool(linked.files) or linked.how == NOT_AT_ALL
        else:
            unknown = os.path.isfile(path) and not tree.accounts_for(_real(path))
        if unknown:
            out.append(rel)
        # Both ends: the link may lead to another link, which changed.
        direct = Path(os.path.normpath(path.parent / os.readlink(path)))
        targets[rel] = [_inside(tree, direct), _inside(tree, _real(path))]

    touched: set[str] = set()  # changed paths and the folders above them
    exact: set[str] = set()
    fresh = [*changed, *out]
    while fresh:
        exact.update(p.rstrip("/") for p in fresh)
        touched.update(a for p in fresh for a in _with_parents(p.rstrip("/")))
        fresh = [rel for rel, ends in targets.items() if rel not in exact and any(
            end is not None and (end in touched or exact.intersection(_with_parents(end)))
            for end in ends)]
        out += fresh
    out += [rel + "/" for rel in targets if rel in exact and os.path.isdir(tree.root / rel)]
    return out


def _inside(tree: _Tree, path: Path) -> str | None:
    """`path` from the root; "." for the root and any folder above it."""
    return "." if tree.root.is_relative_to(path) else tree.relative(path)


def _with_parents(path: str) -> list[str]:
    return [path, *(p.as_posix() for p in PurePosixPath(path).parents)]
