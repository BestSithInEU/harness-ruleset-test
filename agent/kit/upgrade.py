"""Bring a repository's copy of the harness up to the version this file belongs to.

Run the new version's kit from the root of the repository to upgrade:

    python /path/to/new/agent/kit/cli.py upgrade --dry-run

agent/manifest.json lists every shipped file with its hash. A file that still has
the hash it was shipped with is replaced. One that the project changed is kept, and
the new version is put aside for merging. Files that are not listed belong to the
project: agent/checks.toml, the lessons, and rules of its own.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

import fingerprint
import registry
from initcmd import INSTALL_DIR, SANDBOX, SKIPPED_NAMES, content_hash, target_path
from util import EXIT_FAILED, EXIT_OK, STATE_DIR, ArgumentParser, HarnessError, command, repo_root

SOURCE = Path(__file__).resolve().parents[2]
MANIFEST = "agent/manifest.json"
ASIDE = f"{STATE_DIR}/upgrade"
# Names the version of an upgrade that has begun and not ended.
RUNNING = f"{ASIDE}/running"
# What is still to be merged: path -> hash the project's file had then. Committed, so
# that everyone sees it and the next upgrade does not forget it.
PENDING = "agent/upgrade-pending.json"
# Shipped as a start, then the project's own. An upgrade never touches them.
PROJECT_FILES = {
    "agent/checks.toml", "agent/tamper-allow.toml", "agent/trust.toml", "agent/lessons/0001-example.md", PENDING,
}
_VERSION = re.compile(r"\d+\.\d+\.\d+")


@dataclass
class Manifest:
    version: str = "0.0.0"
    files: dict[str, str] = field(default_factory=dict)

    def key(self) -> tuple[int, ...]:
        return tuple(int(part) for part in self.version.split("."))


def read_manifest(root: Path) -> Manifest | None:
    path = root / MANIFEST
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        version, files = data["version"], data["files"]
        good = _VERSION.fullmatch(version) and all(
            name.startswith("agent/") and ".." not in PurePosixPath(name).parts and isinstance(value, str)
            for name, value in files.items())
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise HarnessError(f"cannot read {path}: {exc}") from exc
    if not good:
        raise HarnessError(f"{path} is damaged")
    return Manifest(version, files)


def shipped_files(root: Path) -> dict[str, str]:
    names = [p.relative_to(root).as_posix() for p in sorted((root / "agent").rglob("*"))
             if p.is_file() and not SKIPPED_NAMES.intersection(p.parts)]
    return {name: content_hash(root / name) for name in names if name not in PROJECT_FILES | {MANIFEST}}


def write_manifest(root: Path, version: str) -> None:
    data = {"version": version, "files": shipped_files(root)}
    _write_text(root / MANIFEST, json.dumps(data, indent=1) + "\n")


def _hash(path: Path) -> str | None:
    """None if there is no file. A link is never what was shipped."""
    if path.is_symlink():
        return "link"
    return content_hash(path) if path.is_file() else None


def read_pending(root: Path) -> dict[str, str]:
    try:
        data = json.loads((root / PENDING).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise HarnessError(f"cannot read {PENDING}: {exc}") from exc
    if not isinstance(data, dict):
        raise HarnessError(f"{PENDING} is damaged")
    return data


def still_pending(root: Path) -> dict[str, str]:
    """Without those that were edited since: a person has merged them."""
    return {name: value for name, value in read_pending(root).items() if _hash(root / name) == value}


@dataclass
class Plan:
    write: dict[str, str] = field(default_factory=dict)  # path in the repository -> path in the source
    delete: list[str] = field(default_factory=list)
    merge: dict[str, str] = field(default_factory=dict)  # changed on both sides
    replaced: dict[str, str] = field(default_factory=dict)  # by --force -> folder that keeps a copy
    notes: list[str] = field(default_factory=list)


def make_plan(root: Path, new: Manifest, old: Manifest | None, force: bool) -> Plan:
    plan = Plan()
    known = old.files if old else {}
    pending = still_pending(root)
    for name, wanted in new.files.items():
        have = _hash(root / name)
        if have == wanted:
            continue
        ours = have not in (None, known.get(name))
        if _blocked(root, name):
            plan.merge[name] = name
        elif have is None and name in known:
            plan.notes.append(f"left out, because you deleted it: {name}")
        elif not ours:
            plan.write[name] = name
        elif force and (name in known or not old):
            plan.write[name] = name
            plan.replaced[name] = _backup(root, new.version, name)
        elif wanted != known.get(name) or name in pending:  # else only the project changed it
            plan.merge[name] = name
    for name in sorted(known.keys() - new.files.keys()):
        have = _hash(root / name)
        if have == known[name] and not _blocked(root, name):
            plan.delete.append(name)
        elif have is not None:
            plan.notes.append(f"no longer shipped, but changed or linked, so it stays: {name}")

    # The copies that `init` made at the root. The project edits most of them.
    for name, wanted in new.files.items():
        if not name.startswith(INSTALL_DIR + "/"):
            continue
        target = str(target_path(PurePosixPath(name).relative_to(INSTALL_DIR)))
        have = _hash(root / target)
        if have == wanted or (known.get(name) == wanted and target not in pending):
            continue
        if have is None and not (root / target).is_dir():
            if name not in known and old:
                plan.notes.append(f"new, `init` installs it: {target}")
        elif have == known.get(name) and not _blocked(root, target):
            plan.write[target] = name
        else:  # --force does not reach these: they hold the project's own text
            plan.merge[target] = name
    # And the copies of files that this version no longer has, such as a retired skill.
    root_copies = {target_path(PurePosixPath(name).relative_to(INSTALL_DIR)): name for name in known
                   if name.startswith(INSTALL_DIR + "/") and name not in new.files}
    for copy, name in root_copies.items():
        target = str(copy)
        have = _hash(root / target)
        if have == known[name] and not _blocked(root, target):
            plan.delete.append(target)
        elif have is not None:
            plan.notes.append(f"no longer shipped, but changed or linked, so it stays: {target}")
    if old and SANDBOX in plan.write:
        plan.notes.append("the sandbox settings are new. Everyone who uses `init --with-sandbox` runs it again")
    presets = [name for name in new.files if name.startswith("agent/presets/")
               and name in {**plan.write, **plan.merge} and (not old or name in known)]
    if presets:
        plan.notes.append("agent/checks.toml is yours and stays as it is. Compare it with the preset you "
                          f"started from. Changed: {', '.join(presets)}")
    return plan


def _same_backup(original: Path, saved: Path) -> bool:
    """A backup must preserve the exact link text or file bytes."""
    if original.is_symlink() or saved.is_symlink():
        return original.is_symlink() and saved.is_symlink() and os.readlink(original) == os.readlink(saved)
    return original.is_file() and saved.is_file() and original.read_bytes() == saved.read_bytes()


def _backup(root: Path, version: str, name: str) -> str:
    """Where to keep the project's version. An earlier copy with other content stays."""
    number = 1
    while True:
        folder = f"{ASIDE}/{version}/replaced{f'-{number}' if number > 1 else ''}"
        saved = root / folder / name
        if not os.path.lexists(saved) or _same_backup(root / name, saved):
            return folder
        number += 1


def _blocked(root: Path, name: str) -> bool:
    """Whether writing or deleting would reach outside the repository, or hit a folder."""
    target = root / name
    return (not target.parent.resolve().is_relative_to(root.resolve())
            or (target.is_dir() and not target.is_symlink())
            or any(p.exists() and not p.is_dir() for p in target.parents if p != root and p.is_relative_to(root)))


def apply(root: Path, plan: Plan, new: Manifest) -> None:
    aside = root / ASIDE / new.version
    try:
        aside.mkdir(parents=True, exist_ok=True)
        _write_text(root / RUNNING, new.version)
        for name, folder in plan.replaced.items():
            original, saved = root / name, root / folder / name
            _copy(original, saved, follow_symlinks=False)
            if not _same_backup(original, saved):
                raise OSError(f"could not verify backup of {name} in {folder}")
        for target, source in plan.write.items():
            _copy(SOURCE / source, root / target)
        for target, source in plan.merge.items():
            if not (aside / target).exists():  # someone may be merging in it
                _copy(SOURCE / source, aside / target)
        for name in plan.delete:
            (root / name).unlink()
        waiting = {name: _hash(root / name) for name in sorted(plan.merge)}
        if waiting:
            _write_text(root / PENDING, json.dumps(waiting, indent=1) + "\n")
        else:
            (root / PENDING).unlink(missing_ok=True)
        _copy(SOURCE / MANIFEST, root / MANIFEST)  # last: until then, this version is not in place
        (root / RUNNING).unlink()
    except OSError as exc:
        raise HarnessError(f"stopped half-way: {exc}. Correct that and run the same command again") from exc


@contextmanager
def _replacement(target: Path) -> Iterator[Path]:
    """Stage beside the target so a failed write leaves the previous file intact."""
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent) as folder:
        temporary = Path(folder) / target.name
        yield temporary
        os.replace(temporary, target)


def _write_text(target: Path, text: str) -> None:
    with _replacement(target) as temporary:
        if temporary.write_text(text, encoding="utf-8") != len(text):
            raise OSError(f"short write to {target}")


def _copy(source: Path, target: Path, *, follow_symlinks: bool = True) -> None:
    with _replacement(target) as temporary:
        shutil.copy(source, temporary, follow_symlinks=follow_symlinks)


def _uncommitted(root: Path) -> bool:
    if fingerprint.head_commit(root) is None:
        return False
    return bool(fingerprint._git_ok(root, "status", "--porcelain", "--", "agent").strip())


def _is_resumed(root: Path, new: Manifest) -> bool:
    try:
        return (root / RUNNING).read_text(encoding="utf-8") == new.version
    except OSError:
        return False


@command
def main(argv: list[str]) -> int:
    parser = ArgumentParser(prog="upgrade", description="Upgrade the harness in the current repository "
                            "to the version that this command comes from.")
    parser.add_argument("--dry-run", action="store_true", help="only print what would happen")
    parser.add_argument("--force", action="store_true",
                        help="also replace files under agent/ that the project changed, or go back a version")
    parser.add_argument("--release", metavar="VERSION", help="for maintainers: write agent/manifest.json")
    args = parser.parse_args(argv)
    root = repo_root()
    fingerprint.require_materialized(root, "upgrade")
    if args.release:
        if not _VERSION.fullmatch(args.release):
            raise HarnessError("a version looks like 1.2.0")
        if not all((root / name).is_file() for name in ("SPEC.md", "RESEARCH.md")):
            # It would list the project's own rules as shipped, and an upgrade delete them.
            raise HarnessError("--release is for the repository where the harness itself is developed")
        write_manifest(root, args.release)
        print(f"wrote {MANIFEST} for {args.release}")
        return EXIT_OK
    if SOURCE == root.resolve():
        raise HarnessError("this is the kit of the repository itself. Get the new version of the harness "
                           "and, from here, run its agent/kit/cli.py upgrade")
    if not (root / "agent").resolve().is_relative_to(root.resolve()):
        raise HarnessError("agent/ is a link to a folder outside this repository, so nothing was changed. "
                           "Upgrade the repository that holds it, or put a copy here")
    new, old = read_manifest(SOURCE), read_manifest(root)
    if new is None or shipped_files(SOURCE) != new.files:
        raise HarnessError(f"{SOURCE} is not an unchanged release: its files do not match {MANIFEST}")
    if old and new.key() < old.key() and not args.force:
        raise HarnessError(f"this repository has {old.version}, newer than {new.version}; use --force to go back")
    if not args.dry_run and not _is_resumed(root, new) and _uncommitted(root):
        raise HarnessError("agent/ has uncommitted changes. Commit or stash them first, so that you can "
                           "review the upgrade by itself")

    plan = make_plan(root, new, old, args.force)
    if not args.dry_run:
        apply(root, plan, new)
    would = "would " if args.dry_run else ""
    print(f"harness {old.version if old else 'without a version'} -> {new.version}")
    for name in plan.write:
        if name not in plan.replaced:
            print(f"{would}update: {name}")
    for name, folder in plan.replaced.items():
        print(f"{would}replace YOUR VERSION of: {name} (kept in {folder}/)")
    for name in plan.delete:
        print(f"{would}delete: {name}")
    for note in plan.notes:
        print(f"note: {note}")
    for target in plan.merge:
        print(f"MERGE BY HAND: {target} (you changed it; the new version "
              f"{'would be' if args.dry_run else 'is'} in {ASIDE}/{new.version}/{target})")
    if plan.merge:
        print(f"note: {PENDING} lists these until you edit the file. Nothing to take over? Delete its line there.")
    if ".codex/hooks.json" in plan.write or ".codex/hooks.json" in plan.merge:
        print("note: everyone who uses Codex has to trust the changed hooks again with /hooks")
    try:
        registry.load(root)
    except HarnessError as exc:
        print(f"note: agent/checks.toml needs a change for this version: {exc}")
    if not args.dry_run:
        print("\nNext: review the diff, merge what is listed above, then run doctor and both tiers.")
    return EXIT_FAILED if plan.merge else EXIT_OK
