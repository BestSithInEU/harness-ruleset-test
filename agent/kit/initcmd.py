"""Install the harness files into the repository that contains agent/."""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
from pathlib import Path, PurePosixPath
from typing import Any

import doctor
import fingerprint
import registry
from hook import CLI
from util import EXIT_OK, EXIT_USAGE, REGISTRY_PATH, STATE_DIR, ArgumentParser, HarnessError, command, repo_root

INSTALL_DIR = "agent/install"
PRESET_DIR = "agent/presets"
SANDBOX = f"{doctor.OPTIONAL_DIR}/sandbox.json"
PULL_REQUEST_TEMPLATE = ".github/pull_request_template.md"
GITATTRIBUTES = "* text=auto eol=lf\n"
# Only on request: until each person runs `mise trust`, this file stops every tool
# that mise provides, which may include the uv that starts the hooks.
MISE_CONFIG = "mise.toml"
SKIPPED_NAMES = {"__pycache__", ".DS_Store", "Thumbs.db"}

# Content hash (line endings normalised) of the agent/checks.toml that ships
# with the harness. `init --preset` may replace that file without --force.
# Update it when the shipped default changes; test_init.py checks it. Add the
# replaced value to OLD_DEFAULT_SHA256: some repositories still hold that file.
SHIPPED_DEFAULT_SHA256 = "05d28e352577b6260885d22be0c8dcb33f50e1eb37a7798cc265483ad69643a5"
OLD_DEFAULT_SHA256 = {
    "5e45e7e61670f0bdac5dcedb5728918544e62ba27166e681cf5397d65f4c4f59",
    "22bffa25a18c8a90db348613f50ad9a32b0f4b7c393ef4b191f16a8eb291f72e",
    "0f723cf3cddb0c8abe5748e5c0039e1e2885d1a7249ddcbfc10b0376b7b59c65",
}


def target_path(relative: PurePosixPath) -> PurePosixPath:
    """dot-claude/settings.json -> .claude/settings.json, for any component."""
    return PurePosixPath(
        *("." + p[4:] if p.startswith("dot-") and len(p) > 4 else p for p in relative.parts)
    )


def content_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def other_case(root: Path, name: str) -> str | None:
    """The file that is there under this name in other letters. On macOS and Windows the two
    would be one file."""
    found = PurePosixPath()
    for part in PurePosixPath(name).parts:
        try:
            present = os.listdir(root / found)
        except OSError:
            return None
        if part not in present:
            part = next((other for other in sorted(present) if other.lower() == part.lower()), None)
            if part is None:
                return None
        found /= part
    return None if found.as_posix() == name else found.as_posix()


def merge_settings(old: dict[str, Any], new: dict[str, Any], kept: list[str], place: str = "") -> dict[str, Any]:
    """`old` with what `new` adds. `kept` gets each value of `old` that stays although `new` differs."""
    result = dict(old)
    for key, value in new.items():
        have = old.get(key)
        if key not in old:
            result[key] = value
        elif isinstance(have, dict) and isinstance(value, dict):
            result[key] = merge_settings(have, value, kept, f"{place}{key}.")
        elif isinstance(have, list) and isinstance(value, list):
            result[key] = have + [item for item in value if item not in have]
        elif have != value:
            kept.append(f"{place}{key} = {json.dumps(have)}")
    return result


class Installer:
    def __init__(self, root: Path, force: bool, dry_run: bool, with_mise: bool = False) -> None:
        self.root = root
        self.force = force
        self.dry_run = dry_run
        self.with_mise = with_mise
        self.failed = False
        self.planned: set[Path] = set()
        self.created: list[str] = []

    def say(self, done: str, planned: str, name: str) -> None:
        print(f"{planned if self.dry_run else done}: {name}")

    def problem(self, name: str, reason: str) -> None:
        self.failed = True
        print(f"failed ({reason}): {name}")

    def _blocked(self, target: Path) -> str | None:
        """Why `target` must not be written, if so."""
        # .claude may be a link to a folder shared with other projects.
        if doctor.leads_outside(self.root, target.parent):
            return "a parent folder leads outside the repository"
        for parent in target.parents:
            if parent == self.root:
                break
            if os.path.lexists(parent) and not parent.is_dir():
                return "a parent folder is a file"
        if target.is_dir() and not target.is_symlink():
            return "a folder with this name exists"
        return None

    def install_file(self, source: Path, name: str) -> None:
        target = self.root / name
        self.planned.add(target)
        reason = self._blocked(target)
        if reason:
            return self.problem(name, reason)
        exists = os.path.lexists(target)  # also true for a broken link
        twin = other_case(self.root, name) or (None if exists else self._other_template(name))
        if twin:  # --force does not change this: it would make a second file
            self.say(f"skipped ({twin} exists)", f"would skip ({twin} exists)", name)
            print(f"  To use the new text, merge {source.relative_to(self.root).as_posix()} into {twin} by hand.")
            return
        if name == doctor.CODEOWNERS_FILES[0] and not exists and self._other_code_owners(source):
            return
        if exists and not self.force:
            self.say("skipped (exists)", "would skip (exists)", name)
            for problem in doctor.inactive(self.root, name):
                print(f"  NOT ACTIVE: {name}: {problem}")
            return
        if not self.dry_run:
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.is_symlink():
                    target.unlink()  # replace the link, not what it points to
                shutil.copy(source, target)
            except OSError as exc:
                return self.problem(name, str(exc))
        if exists:
            self.say("overwritten", "would overwrite", name)
        else:
            self.say("created", "would create", name)
            self.created.append(name)

    def _other_template(self, name: str) -> str | None:
        """GitHub also takes a pull request template from the root and from docs/."""
        if name != PULL_REQUEST_TEMPLATE:
            return None
        for folder in ("docs", "."):
            for path in sorted((self.root / folder).glob("*.*")):
                if path.is_file() and path.stem.lower() == "pull_request_template":
                    return path.relative_to(self.root).as_posix()
        return None

    def _other_code_owners(self, source: Path) -> bool:
        """GitHub reads .github/CODEOWNERS first, so a new one would switch off
        the team's own file elsewhere. --force does not change that."""
        for name in doctor.CODEOWNERS_FILES[1:]:
            if os.path.lexists(self.root / name):
                self.say(f"skipped ({name} exists)", f"would skip ({name} exists)", doctor.CODEOWNERS_FILES[0])
                print(f"  NOT ACTIVE: merge the lines from {source.relative_to(self.root).as_posix()} "
                      f"into {name} by hand.")
                return True
        return False

    def install_tree(self) -> None:
        base = self.root / INSTALL_DIR
        if not base.is_dir():
            print(f"note: {INSTALL_DIR}/ does not exist, so there are no files to install")
            return
        for source in sorted(p for p in base.rglob("*") if p.is_file()):
            relative = source.relative_to(base)
            if relative.as_posix() == MISE_CONFIG and not self.with_mise:
                continue
            if not SKIPPED_NAMES.intersection(relative.parts):
                self.install_file(source, str(target_path(PurePosixPath(relative.as_posix()))))

    def sandbox(self) -> None:
        """Turn on Claude's sandbox for this clone, and add to what the person has set."""
        name = doctor.CLAUDE_LOCAL
        path = self.root / name
        reason = self._blocked(path) or ("it is a link" if path.is_symlink() else None)
        main = doctor.main_checkout(self.root)
        if main != self.root:
            reason = f"Claude reads this file from the main checkout; run init in {main}"
        if reason:
            return self.problem(name, reason)
        new = json.loads((self.root / SANDBOX).read_text(encoding="utf-8"))
        files = new["sandbox"]["filesystem"]
        paths = doctor.sandbox_paths(self.root, registry.load(self.root))
        # `./` means the folder where Claude starts, which may be a worktree. The full paths
        # protect the main checkout from there too.
        files["denyWrite"] = list(dict.fromkeys(
            files["denyWrite"] + [f"./{p}" for p in paths] + [(self.root / p).as_posix() for p in paths]))
        try:
            old = doctor.read_json(path) if path.exists() else {}
        except ValueError as exc:
            return self.problem(name, f"it {exc}; correct it first")
        kept: list[str] = []
        merged = merge_settings(old, new, kept)
        if not isinstance(merged["sandbox"], dict):
            return self.problem(name, "its `sandbox` is not an object; correct it first")
        merged["sandbox"]["enabled"] = True  # that is what was asked for
        kept = [item for item in kept if not item.startswith("sandbox.enabled ")]
        if merged != old and not self.dry_run:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                for folder in doctor.STATE_FOLDERS:  # on Linux only what exists can be protected
                    (self.root / folder).mkdir(parents=True, exist_ok=True)
                temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
                temporary.write_text(json.dumps(merged, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                os.replace(temporary, path)
            except OSError as exc:
                return self.problem(name, str(exc))
        self.say("unchanged" if merged == old else "sandbox turned on",
                 "unchanged" if merged == old else "would turn on the sandbox", name)
        for item in kept:
            print(f"  kept your setting: {item}")
        if fingerprint._git(self.root, "ls-files", "--error-unmatch", "--", name).returncode == 0:
            print(f"warning: {name} is committed, so everyone gets it. It is meant for one person: "
                  f"git rm --cached {name}")

    def git_hook(self) -> None:
        """Make git call our script before a push. Never changes a hook of the project, or git's settings."""
        try:
            path = doctor.git_hook_path(self.root)
            prefix = fingerprint._git_ok(self.root, "rev-parse", "--show-prefix").decode("utf-8", "surrogateescape")
        except HarnessError as exc:
            return self.problem("pre-push hook", str(exc))
        script = f'"$(git rev-parse --show-toplevel)"/{shlex.quote(prefix.rstrip(chr(10)) + doctor.PRE_PUSH)}'
        name = path.relative_to(self.root).as_posix() if path.is_relative_to(self.root) else str(path)
        by_hand = (f'Add this line yourself:\n    refs=$(cat); printf "%s\\n" "$refs" | sh {script} "$@" || exit 1\n'
                   '  What follows it no longer gets the refs on standard input; if it needs them (Git LFS '
                   'does), give it "$refs" in the same way')
        if not doctor.is_own_hook_folder(self.root, path.parent):
            return self.problem(name, "core.hooksPath leads outside this repository, so the hook would run in "
                                      f"others too. {by_hand}")
        if os.path.lexists(path):
            if doctor.calls_pre_push(path):
                return self.say("unchanged", "unchanged", name)
            return self.problem(name, f"you have a pre-push hook, which stays as it is. {by_hand}")
        if not self.dry_run:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes((
                    "#!/bin/sh\n# From `init --with-git-hooks` of agent/. `git push --no-verify` skips it.\n"
                    f'script={script}\n[ ! -f "$script" ] || exec sh "$script" "$@"\n').encode("utf-8", "surrogateescape"))
                path.chmod(0o755)
            except OSError as exc:
                return self.problem(name, str(exc))
        self.say("created", "would create", f"{name} (a push needs a pass of the fast checks; --no-verify skips it)")

    def ignore_state(self, *more: str) -> None:
        path = self.root / ".gitignore"
        reason = self._blocked(path)
        if reason:
            return self.problem(".gitignore", reason)
        if path.is_symlink():
            return self.problem(".gitignore", "it is a link, which git ignores; replace it with a real file")
        try:
            old = path.read_bytes() if path.exists() else b""
            lines = {line.strip().strip(b"/") for line in old.splitlines()}
            missing = [f"{name}/" for name in (STATE_DIR, doctor.WORKTREES) if name.encode() not in lines]
            missing += [name for name in more if name.encode() not in lines]
            if not missing:
                return self.say("unchanged", "unchanged", ".gitignore")
            newline = b"\r\n" if b"\r\n" in old else b"\n"
            gap = newline if old and not old.endswith(b"\n") else b""
            if not self.dry_run:
                with open(path, "ab") as handle:  # append: keep the rest as it is
                    handle.write(gap + b"".join(name.encode() + newline for name in missing))
        except OSError as exc:
            return self.problem(".gitignore", str(exc))
        for name in missing:
            self.say(f"appended {name}", f"would append {name}", ".gitignore")

    def warn_ignored(self) -> None:
        """An ignored file works here but never reaches anyone else."""
        names = [path.relative_to(self.root).as_posix() for path in sorted(self.planned)]
        try:
            found = doctor.ignored(self.root, [*names, REGISTRY_PATH, "agent/kit/cli.py"])
        except HarnessError:
            return  # not a repository; doctor reports that
        for name in found:
            print(f"warning: {name} is gitignored, so it will not be committed; correct .gitignore")
        if doctor.is_below_top(self.root):
            print(f"warning: {doctor.NOT_AT_THE_TOP}")

    def attributes(self) -> None:
        path = self.root / ".gitattributes"
        if path in self.planned:
            return
        if os.path.lexists(path):
            return self.say("skipped (exists)", "would skip (exists)", ".gitattributes")
        if not self.dry_run:
            try:
                path.write_bytes(GITATTRIBUTES.encode())
            except OSError as exc:
                return self.problem(".gitattributes", str(exc))
        self.say("created", "would create", ".gitattributes")


def _choose_preset(root: Path, name: str, force: bool) -> Path | None:
    """The preset to copy, or None if it is already in place. May refuse."""
    presets = {p.stem: p for p in sorted((root / PRESET_DIR).glob("*.toml"))}
    if name not in presets:
        raise HarnessError(f"unknown preset '{name}' (available: {', '.join(presets) or 'none'})")
    if not (root / REGISTRY_PATH).parent.resolve().is_relative_to(root.resolve()):
        raise HarnessError(f"{REGISTRY_PATH} is outside the repository (agent/ is a link); nothing was changed")
    registry.load_file(presets[name])  # never install a registry that cannot load
    current = content_hash(root / REGISTRY_PATH)
    if current == content_hash(presets[name]):
        return None
    # An untouched preset holds no work of the team either.
    untouched = {SHIPPED_DEFAULT_SHA256, *OLD_DEFAULT_SHA256, *(content_hash(p) for p in presets.values())}
    if current not in untouched and not force:
        raise HarnessError(
            f"{REGISTRY_PATH} has been edited; nothing was changed. Use --force to replace it "
            "(--force also overwrites the installed files)"
        )
    return presets[name]


@command
def main(argv: list[str]) -> int:
    parser = ArgumentParser(prog="init", description="Install the harness files at the repository root.")
    parser.add_argument("--preset", metavar="NAME", help="also use this preset as agent/checks.toml")
    parser.add_argument("--with-mise", action="store_true",
                        help="also install mise.toml, which pins the tools for mise users")
    parser.add_argument("--with-sandbox", action="store_true",
                        help="also turn on Claude's sandbox in .claude/settings.local.json, so that shell "
                             "commands cannot write to protected files")
    parser.add_argument("--with-git-hooks", action="store_true",
                        help="also add a git hook that refuses a push without a pass of the fast checks")
    parser.add_argument("--force", action="store_true", help="overwrite existing files")
    parser.add_argument("--dry-run", action="store_true", help="only print what would happen")
    args = parser.parse_args(argv)
    root = repo_root()
    fingerprint.require_materialized(root, "init")

    # Decide about the preset first, so a refusal leaves everything untouched.
    preset = _choose_preset(root, args.preset, args.force) if args.preset else None

    installer = Installer(root, args.force, args.dry_run, args.with_mise)
    installer.install_tree()
    installer.ignore_state(*([doctor.CLAUDE_LOCAL] if args.with_sandbox else []))
    installer.attributes()
    installer.warn_ignored()
    if args.preset:
        if preset is None:
            print(f"unchanged: {REGISTRY_PATH} (already the {args.preset} preset)")
        else:
            if not args.dry_run:
                try:
                    if (root / REGISTRY_PATH).is_symlink():
                        (root / REGISTRY_PATH).unlink()  # replace the link, not what it points to
                    shutil.copyfile(preset, root / REGISTRY_PATH)
                except OSError as exc:
                    raise HarnessError(f"cannot write {REGISTRY_PATH}: {exc}") from exc
            installer.say("overwritten", "would overwrite", f"{REGISTRY_PATH} ({args.preset} preset)")

    if args.with_sandbox:  # after the preset, which says what is protected
        installer.sandbox()
    if args.with_git_hooks:
        installer.git_hook()

    if not args.dry_run:
        import docs

        due = [name for name in registry.load(root).settings.required_docs if name in installer.created]
        if due:
            docs.mark_checked(root, due)
    if installer.failed:
        print("\nSome files were not installed; see the 'failed' lines above.")
        return EXIT_USAGE
    if not args.dry_run:
        print("\nNext steps:")
        if args.with_mise:
            print("0. Run: mise trust && mise install (everyone who clones the repository must do "
                  "this;\n   until then the tools that mise provides, perhaps uv, do not start here)")
        print(
            "1. Read agent/checks.toml; adjust the commands and settings.base_ref.\n"
            f"2. Run: {CLI} doctor\n"
            f"3. Run: {CLI} docs --write\n   Then replace each TODO in ARCHITECTURE.md; an agent can draft it.\n"
            f"4. Run: {CLI} check --tier fast\n"
            "5. Review the new files and commit them.\n"
            "Per clone, if you want: init --with-sandbox and init --with-git-hooks; see agent/docs/setup.md.\n"
            "To see the commit template in your editor: git config commit.template .gitmessage"
        )
    return EXIT_OK
