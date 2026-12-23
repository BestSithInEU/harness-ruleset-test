"""Worktrees for agents that work at the same time, one folder and branch each.

They are in .claude/worktrees/, where Claude Code puts its own, so both kinds show up
in `list`. Any other way to make a worktree works with the harness too.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path, PurePosixPath

import doctor
import evidence
import fingerprint
import registry
from util import EXIT_FAILED, EXIT_OK, ArgumentParser, HarnessError, command, git_env, repo_root, run_command, tail

INCLUDE = ".worktreeinclude"  # the file that Claude Code reads for the same purpose
SETUP_SECONDS = 1800


def _main_root(root: Path) -> Path:
    return (fingerprint.worktrees(root, with_harness=False) or [root])[0]


def folder_for(root: Path, name: str) -> Path:
    # As Claude Code does it: one folder level, whatever the branch is called.
    return _main_root(root) / doctor.WORKTREES / name.replace("/", "+")


def _refresh(root: Path, ref: str) -> None:
    remote, _, branch = ref.partition("/")
    if branch and fingerprint._git(root, "remote", "get-url", remote).returncode == 0:
        done = run_command(["git", "fetch", "--quiet", remote, branch], root, 30)
        if done.exit_code != 0 or done.timed_out:
            print(f"note: could not fetch {ref}; starting from what is here")


def new(root: Path, name: str, start: str | None) -> int:
    if name.startswith("-") or fingerprint._git(root, "check-ref-format", "--branch", name).returncode != 0:
        raise HarnessError(f"{name!r} cannot be a branch name")
    main = _main_root(root)
    if not doctor.ignored(main, [f"{doctor.WORKTREES}/probe"]):
        raise HarnessError(f"{doctor.WORKTREES}/ is not gitignored, so git would list its files here. "
                           "Run init, or add it to .gitignore")
    path = folder_for(root, name)
    if path.exists():
        raise HarnessError(f"{path} exists already")
    missing = _fetch_branch(root, name)
    remote = [ref for ref in fingerprint._git_ok(root, "for-each-ref", "--format=%(refname:short)", "refs/remotes")
              .decode("utf-8", "replace").split() if ref.partition("/")[2] == name and ref not in missing]
    if fingerprint._git(root, "show-ref", "--verify", "--quiet", f"refs/heads/{name}").returncode == 0:
        if start:
            raise HarnessError(f"the branch {name} exists already, so --from does not apply")
        fingerprint._git_ok(root, "worktree", "add", str(path), name)
        for ref in remote:
            _say_if_behind(root, name, ref)
    elif remote and not start:
        fingerprint._git_ok(root, "worktree", "add", "--track", "-b", name, str(path), remote[0])
        print(f"{name} exists as {remote[0]}, so this continues it")
    else:
        ref = start or registry.load(root).settings.base_ref
        _refresh(root, ref)
        if not fingerprint.ref_exists(root, ref):
            raise HarnessError(f"{ref} not found; name a starting point with --from")
        fingerprint._git_ok(root, "worktree", "add", "--no-track", "-b", name, str(path), ref)
    path /= _prefix(root)
    print(f"created {path} on branch {name}")
    return setup(path)


def _ignored_destinations(root: Path, names: set[str]) -> set[str]:
    """Ask about the destination branch. By default check-ignore also excludes
    tracked paths, even if they are missing on disk and match an ignore rule."""
    if not names:
        return set()
    data = b"".join(f"./{name}\0".encode("utf-8", "surrogateescape") for name in names)
    result = subprocess.run(["git", "check-ignore", "--stdin", "-z"], cwd=root,
                            env=git_env(), input=data, capture_output=True)
    if result.returncode not in (0, 1):
        # One path behind a link or in a submodule makes git refuse them all: find it, keep the others.
        if len(names) > 1:
            each = sorted(names)
            half = len(each) // 2
            return _ignored_destinations(root, set(each[:half])) | _ignored_destinations(root, set(each[half:]))
        print(f"note: {result.stderr.decode('utf-8', 'replace').strip()}")
        return set()
    return {name.removeprefix("./") for name in fingerprint._names(result.stdout)}


def setup(root: Path, *, setup_command: str | None = None) -> int:
    """Make a fresh checkout usable: copy local files, then run the project's command."""
    main = _main_root(root)
    if main != root and (main / INCLUDE).is_file():
        wanted = _listed(main, "--exclude-from", str(main / INCLUDE)) & _listed(main, "--exclude-standard")
        wanted = {name for name in wanted if not name.startswith((f"{doctor.WORKTREES}/", ".agent-state/"))
                  and not os.path.lexists(root / name)}
        ignored = _ignored_destinations(root, wanted)
        for name in sorted(wanted):
            if name.endswith("/"):
                print(f"note: not copied, because it is a repository of its own: {name}")
                continue
            if name not in ignored:
                print(f"note: not copied, because it is tracked or not gitignored in this worktree: {name}")
                continue
            try:
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(main / name, root / name, follow_symlinks=False)
            except OSError as exc:
                print(f"note: could not copy {name}: {exc}")
            else:
                print(f"copied {name}")
    line = registry.load(root).settings.worktree_setup if setup_command is None else setup_command
    if not line:
        print("note: settings.worktree_setup is empty, so no dependencies were installed")
        return EXIT_OK
    print(f"running: {line}", flush=True)
    done = run_command(line, root, SETUP_SECONDS)
    if done.exit_code != 0 or done.timed_out:
        print(f"{tail(done.output)}\nthe setup failed; correct it and run `worktree setup` in {root}")
        return EXIT_FAILED
    return EXIT_OK


def _say_if_behind(root: Path, name: str, ref: str) -> None:
    """Not brought up to date here: it is the user's branch."""
    local = f"refs/heads/{name}"
    count = fingerprint._git(root, "rev-list", "--count", f"{local}..{ref}", "--").stdout.decode("ascii").strip()
    if count in ("", "0"):
        return
    ahead = fingerprint._contains(root, ref, local)
    print(f"note: {ref} has {count} commits that the branch here lacks. To get them, run there: "
          f"git merge {'--ff-only ' if ahead else ''}{ref}")


def _prefix(root: Path) -> str:
    """Where in the repository the harness is, usually "" for the top."""
    return fingerprint._git_ok(root, "rev-parse", "--show-prefix").decode("utf-8", "surrogateescape").rstrip("\n")


def _fetch_branch(root: Path, name: str) -> set[str]:
    """Fetch the branch if present. Ignore a stale tracking ref only when the
    server confirms its absence, leaving the ref itself alone."""
    remotes = fingerprint._git_ok(root, "remote").decode("utf-8", "replace").split()
    missing = set()
    source = f"refs/heads/{name}"
    for remote in remotes[:3]:
        done = run_command(["git", "ls-remote", "--exit-code", "--heads", remote, source], root, 30)
        if done.exit_code == 2 and not done.timed_out:
            missing.add(f"{remote}/{name}")
            continue
        if done.exit_code == 0 and not done.timed_out:
            done = run_command(["git", "fetch", "--quiet", remote, f"+{source}:refs/remotes/{remote}/{name}"], root, 30)
        if done.exit_code != 0 or done.timed_out:
            print(f"note: could not ask {remote} about {name}; going by what is here")
    return missing


def _listed(root: Path, *rule: str) -> set[str]:
    return set(fingerprint._names(fingerprint._git_ok(root, "ls-files", "-o", "-i", "-z", *rule)))


def show(root: Path) -> int:
    changed: dict[str, list[str]] = {}
    for path in fingerprint.worktrees(root, with_harness=False):
        depth = len(PurePosixPath(_prefix(root)).parts)
        name = "main folder" if path == _main_root(root) else [path, *path.parents][depth].name
        if not path.is_dir():
            print(f"{name}: folder is gone; `git worktree prune` forgets it")
            continue
        branch = fingerprint._git(path, "branch", "--show-current").stdout.decode("utf-8", "replace").strip()
        try:
            files = fingerprint.changed_files(path, registry.load(path).settings.base_ref)
            state = ", ".join(f"{tier} {_state(path, tier)}" for tier in evidence.TIERS)
        except HarnessError as exc:
            print(f"{name}: {branch or 'no branch'}: not checked by the harness: {exc}")
            continue
        for file in files:
            changed.setdefault(file, []).append(name)
        dirty = ", uncommitted changes" if fingerprint.has_uncommitted_changes(path) else ""
        print(f"{name}: {branch or 'no branch'}, {len(files)} files changed{dirty}; {state}\n  {path}")
    shared = {file: names for file, names in changed.items() if len(names) > 1}
    if shared:
        print("changed in more than one place, so expect conflicts:")
        for file, names in sorted(shared.items())[:20]:
            print(f"  {file}: {', '.join(names)}")
    return EXIT_OK


def _state(root: Path, tier: str) -> str:
    record = evidence.load_latest(root, tier)
    state = evidence.freshness(root, record)
    return record["overall"] if record and state == "fresh" else state


def _differing(main: Path, path: Path, names: set[str]) -> list[str]:
    """Keep anything we cannot establish has an identical copy in the main folder."""
    def same(one: Path, other: Path) -> bool:
        try:
            if one.is_symlink() and not other.is_symlink():
                return os.path.samefile(one, other)  # it leads to the main folder's own copy
            if one.is_symlink() or other.is_symlink():
                return one.is_symlink() and other.is_symlink() and os.readlink(one) == os.readlink(other)
            return one.is_file() and other.is_file() and one.read_bytes() == other.read_bytes()
        except OSError:
            return False

    return [name for name in sorted(names) if not same(path / name, main / name)]


def _env_files(path: Path) -> set[str]:
    """Ignored .env and .env.* files at any depth, but not inside an ignored folder."""
    ignored = _listed(path, "--exclude-standard", "--directory")
    return {name for name in ignored if (PurePosixPath(name).name + ".").startswith(".env.")
            and not (path / name / "pyvenv.cfg").is_file()}  # a virtual environment can be made again


def _reasons_to_keep(root: Path, path: Path) -> list[str]:
    """What would be lost with the worktree at `path`. The harness may be further down in
    it, but the whole folder goes."""
    prefix = _prefix(root)
    reasons = []
    if fingerprint.has_uncommitted_changes(path):
        reasons.append("it has uncommitted changes")
    if fingerprint.hidden_files(path):
        reasons.append("it has files whose changes git was told to hide")
    for step in ("rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD", "BISECT_LOG"):
        where = fingerprint._git_ok(path, "rev-parse", "--path-format=absolute", "--git-path", step).decode("utf-8", "surrogateescape").strip()
        if (path / where).exists():
            reasons.append("a rebase, merge or the like is not finished")
            break
    # Named one by one: the harness keeps refs of its own.
    if not fingerprint._git_ok(path, "for-each-ref", "--contains", "HEAD", "--count=1",
                               "refs/heads", "refs/remotes", "refs/tags").strip():
        reasons.append("its last commits are on no branch; name one with `git branch NAME` there")
    tops = fingerprint.worktree_tops(root)
    if not tops:
        raise HarnessError(f"cannot find the main checkout to compare with {path}")
    inner = [other for other in tops if other != path and other.is_relative_to(path)]
    if inner:
        reasons.append(f"another worktree is inside it: {inner[0]}")
    drafts = [folder for folder in ("lessons", "tasks") if any((path / prefix / ".agent-state" / folder).glob("**/*"))]
    if drafts:
        reasons.append(f"it holds drafts or notes in .agent-state/{' and '.join(drafts)}")
    local = _env_files(path)
    folder = path / prefix
    wanted = set()
    for rules in (tops[0] / prefix / INCLUDE, folder / INCLUDE):
        if os.path.lexists(rules):
            wanted.update(_listed(folder, "--exclude-from", str(rules)))
    if wanted:
        local.update(f"{prefix}{name}" for name in wanted & _listed(folder, "--exclude-standard"))
    changed = _differing(tops[0], path, local)
    if changed:
        reasons.append(f"local files differ from those in the main folder: {', '.join(changed[:5])}")
    return reasons


def remove(root: Path, name: str) -> int:
    path = folder_for(root, name)
    if not (path / ".git").is_file():
        raise HarnessError(f"{path} is not a worktree")
    if root.is_relative_to(path):
        raise HarnessError("run this from another folder")
    reasons = _reasons_to_keep(root, path)
    if reasons:
        raise HarnessError(f"{path} was kept: {'; '.join(reasons)}. To remove it all the same: "
                           "git worktree remove --force")
    branch = fingerprint._git_ok(path, "branch", "--show-current").decode("utf-8", "replace").strip()
    fingerprint._git_ok(root, "worktree", "remove", str(path))
    print(f"removed {path}" + (f"; the branch {branch} is still there" if branch else ""))
    return EXIT_OK


@command
def main(argv: list[str]) -> int:
    parser = ArgumentParser(prog="worktree", description="A folder and branch for each agent.")
    actions = parser.add_subparsers(dest="action", required=True)
    for action, text in (("new", "create one and set it up"), ("remove", "remove one without unsaved work")):
        actions.add_parser(action, help=text).add_argument("name", help="branch name")
    actions.choices["new"].add_argument("--from", dest="start", help="start here (default: settings.base_ref)")
    actions.add_parser("setup", help="set up the current worktree, however it was made")
    actions.add_parser("list", help="show all, with their evidence and files changed twice")
    args = parser.parse_args(argv)
    root = repo_root()
    if fingerprint.head_commit(root) is None:
        raise HarnessError("worktrees need a git repository with a commit")
    if args.action == "new":
        return new(root, args.name, args.start)
    if args.action == "remove":
        return remove(root, args.name)
    return setup(root) if args.action == "setup" else show(root)
