"""Check a change by the rules of the branch it goes to, not by its own.

A pull request brings its own agent/checks.toml, so one that relaxes a rule is judged
by the relaxed version. This runs the full tier with the protected files as they are on
the base branch. It works in a temporary worktree and leaves this folder alone. CI has a
folder to throw away, with everything installed, and uses that: --in-place. It also runs
the program from a copy of the base branch, so that the change cannot alter it.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from pathlib import Path

import fingerprint
import registry
import worktree
from hook import is_protected
from util import EXIT_FAILED, EXIT_OK, REGISTRY_PATH, ArgumentParser, HarnessError, command, git_env, repo_root

# Git hooks of the user have no business in a copy that is thrown away.
NO_HOOKS = ("-c", f"core.hooksPath={os.devnull}")


def _changed(root: Path, base: str) -> list[str]:
    return fingerprint._names(fingerprint._git_ok(
        root, "diff", "--name-only", "--no-renames", "--no-ext-diff", "--relative", "-z", base, "HEAD"))


def _put(root: Path, commit: str, names: list[str]) -> list[str]:
    """Make files what they are in `commit`, in a folder that may be thrown away.
    Returns the submodules among them, which stay as they are."""
    listed = fingerprint._names(fingerprint._git_ok(root, "ls-tree", "-r", "-z", commit)) if names else []
    there = {line.split("\t", 1)[1]: line.split(" ", 1)[0] for line in listed}
    staged = fingerprint._names(fingerprint._git_ok(root, "ls-files", "-s", "-z")) if names else []
    submodules = {line.split("\t", 1)[1] for line in staged if line.startswith("160000")}
    submodules |= {name for name, mode in there.items() if mode == "160000"}
    names = [name for name in names if name not in submodules]
    # First what has to go: a folder may take the place of a file, or the reverse.
    for name in sorted(set(names) - there.keys(), reverse=True):
        fingerprint._git_ok(root, "rm", "-q", "-f", "--cached", "--ignore-unmatch", "--", f":(literal){name}")
        path = root / name
        linked = any(parent.is_symlink() for parent in path.parents if parent.is_relative_to(root) and parent != root)
        if not linked and os.path.lexists(path) and (path.is_symlink() or not path.is_dir()):
            path.unlink()
            for parent in path.parents:
                if parent == root or any(parent.iterdir()):
                    break
                parent.rmdir()
    for name in names:
        if name in there:
            fingerprint._git_ok(root, *NO_HOOKS, "checkout", commit, "--", f":(literal){name}")
    return sorted(submodules)


def judge(root: Path, base: str, changed: list[str]) -> int:
    """`root` is a folder that may be changed at will."""
    touched = [name for name in changed if name == "agent" or name.startswith("agent/")]
    kept = _put(root, base, touched)
    protected = registry.load(root).settings.protected_paths
    rest = [name for name in changed if name not in touched and is_protected(name, protected)]
    kept += _put(root, base, rest)
    touched += rest
    if not touched:
        print("this change leaves the rules as they are")
        return EXIT_OK
    print("Checking with these files as they are on the base branch:")
    for name in touched[:30]:
        print(f"  {name}{' (a submodule: not changed back)' if name in kept else ''}")
    if len(touched) > 30:
        print(f"  ... and {len(touched) - 30} more")
    sys.stdout.flush()
    code = _run([sys.executable, "agent/kit/cli.py", "check", "--tier", "full", "--all"], root)
    if code == 0:
        print("The change also passes by the rules of the base branch.")
        return EXIT_OK
    if code == EXIT_FAILED:
        print("\nThat failed. Now with the change's own files, to see whether the rules are the reason:", flush=True)
        _put(root, "HEAD", touched)
        code = _run([sys.executable, "agent/kit/cli.py", "check", "--tier", "full", "--all"], root)
        if code != 0:
            raise HarnessError("could not be judged: the checks fail here by the change's own rules too. Repair that "
                               "first. If they pass in your folder, this copy lacks something: set "
                               "settings.worktree_setup")
    else:
        raise HarnessError(f"the check could not run with the rules of the base branch (exit {code})")
    print("The change passes only by its own rules. If it is meant to change them, or a person "
          "approved an exception in agent/tamper-allow.toml, look at that part of the diff.")
    return EXIT_FAILED


def _run(argv: list[str], root: Path) -> int:
    process = subprocess.Popen(argv, cwd=root, env=git_env(), stdin=subprocess.DEVNULL)
    try:
        return process.wait()
    except BaseException:
        process.terminate()  # it stops its own check, which is in another process group
        try:
            process.wait(10)
        except subprocess.TimeoutExpired:
            process.kill()
        raise


def _in_a_copy(root: Path, base: str, changed: list[str]) -> int:
    prefix = fingerprint._git_ok(root, "rev-parse", "--show-prefix").decode("utf-8", "surrogateescape").rstrip("\n")
    with tempfile.TemporaryDirectory(prefix="base-rules-") as temp:
        top = Path(temp).resolve() / "tree"
        try:
            done = fingerprint._git(root, *NO_HOOKS, "worktree", "add", "--detach", "-q", str(top), "HEAD")
            if done.returncode != 0:
                raise HarnessError(f"no copy could be made: {done.stderr.decode('utf-8', 'replace').strip()}")
            if worktree.setup(top / prefix) != EXIT_OK:
                raise HarnessError("the copy could not be set up, so nothing was checked")
            return judge(top / prefix, base, changed)
        finally:
            fingerprint._git(root, "worktree", "remove", "--force", "--force", str(top))


@command
def main(argv: list[str]) -> int:
    parser = ArgumentParser(prog="base-rules", description="Run the full tier with the protected files "
                            "of the base branch. Looks at commits only.")
    parser.add_argument("--base", help="branch or commit (default: settings.base_ref)")
    parser.add_argument("--in-place", action="store_true",
                        help="change this folder and do not restore it: only for CI")
    args = parser.parse_args(argv)
    root = repo_root()
    if args.in_place and not os.environ.get("CI"):
        raise HarnessError("--in-place overwrites files for good; it is for CI, which sets the variable CI")
    ref = args.base or registry.load(root).settings.base_ref
    base = fingerprint.merge_base(root, ref)
    if base is None:
        raise HarnessError(f"nothing in common with {ref}; is it fetched?")
    if fingerprint._git(root, "cat-file", "-e", f"{base}:./{REGISTRY_PATH}").returncode != 0:
        print("the base branch has no harness yet, so it has no rules to apply")
        return EXIT_OK
    changed = _changed(root, base)
    if not args.in_place:
        if fingerprint.has_uncommitted_changes(root):
            print("note: uncommitted changes are left out")
        return _in_a_copy(root, base, changed)
    return judge(root, base, changed)
