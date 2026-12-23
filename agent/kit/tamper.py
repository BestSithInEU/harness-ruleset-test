"""Report changes that make tests weaker: deleted, removed or skipped tests.

Compares the working tree (staged, unstaged and untracked) with the merge-base
of a base ref, over the whole change:

* a renamed file is compared with its old content;
* a test that left one file and appears under the same name in another has
  moved, which is information, not a failure. A skip marker it already had moves
  with it. New tests with other names do not make up for a removed one;
* a test that has another name in the same file, and much of its body, was
  renamed. Another swap is information, or a failure if fewer tests assert;
* a test that stays must keep some code and an assertion. That it has fewer
  assertions is information. Whether one was made weaker is not seen;
* a change to runner settings that keeps existing tests from running fails.

People approve an intended removal in agent/tamper-allow.toml.
Languages are described in languages.py and read by sources.py; runnersettings.py
judges settings.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

import fingerprint
import registry
import runnersettings
import util
from hook import is_protected
from languages import LANGUAGES, OTHER, Language, blank_literals
from sources import SIMILAR, Case, Extra, asserting, read_source

ALLOW_FILE = "agent/tamper-allow.toml"
KINDS = ("test-file-deleted", "tests-removed", "skip-added", "assertions-removed", "test-emptied",
         "test-replaced", "config-changed")
# Good in a new test: one that expects a panic checks something, and the others depend on a
# condition, as `maybe` of a language does. On a test that was there they are failures.
FINE_ON_NEW_TESTS = ("#[should_panic]", "#[cfg_attr(..., ignore)]", "importorskip()")
MAX_INFO_LINES = 5

# --- git --------------------------------------------------------------------


def _git(root: Path, *args: str, stdin: bytes = b"") -> bytes | None:
    """stdout of a git command, or None if it exits non-zero."""
    try:
        done = subprocess.run(["git", *args], cwd=root, env=util.git_env(), capture_output=True,
                              input=stdin, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise util.HarnessError(f"git {args[0]} did not run: {exc}") from exc
    return done.stdout if done.returncode == 0 else None


def _names(root: Path, *args: str) -> set[str]:
    out = _git(root, *args)
    if out is None:
        raise util.HarnessError(f"git {args[0]} failed in {root}")
    return {name for name in out.decode("utf-8", "surrogateescape").split("\0") if name}


def _contents(root: Path, base: str, paths: list[str]) -> dict[str, bytes]:
    """Those of `paths` that exist in the commit. One git process for all is much faster."""
    plain = [path for path in paths if "\n" not in path]
    asked = "".join(f"{base}:./{path}\n" for path in plain).encode("utf-8", "surrogateescape")
    out = _git(root, "cat-file", "--batch", stdin=asked)
    if out is None:
        raise util.HarnessError(f"git cat-file failed in {root}")
    found, at = {}, 0
    for path in plain:
        end = out.index(b"\n", at)
        header, at = out[at:end].rsplit(b" ", 2), end + 1
        if header[-1].isdigit():    # otherwise "... missing"
            size = int(header[-1])
            if header[-2] == b"blob":
                found[path] = out[at:at + size]
            at += size + 1
    for path in set(paths).difference(plain):
        if (data := _git(root, "show", f"{base}:./{path}")) is not None:
            found[path] = data
    return found


def resolve_bases(root: Path, ref: str, explicit: bool, quiet: bool = False,
                  tier: str = "fast") -> list[str]:
    """The commits to compare with, none if the repository has no commit.

    A configured ref that cannot be used falls back to HEAD with a warning,
    as `fingerprint.changed_files` does. One given with --base is an error.
    """
    if _git(root, "rev-parse", "--git-dir") is None:
        raise util.HarnessError(f"{root} is not in a git repository")
    if explicit:
        out = _git(root, "merge-base", "--end-of-options", ref, "HEAD")
        bases = out.decode().split()[:1] if out else []
    else:
        bases = fingerprint.comparison_bases(root, ref, tier)
    if bases:
        return bases
    problem = f"no merge-base with {ref!r} (not fetched, or a shallow clone?)"
    if explicit:
        raise util.HarnessError(problem)
    head = _git(root, "rev-parse", "--verify", "--quiet", "HEAD")
    if not head:
        return []
    if not quiet:
        print(f"tamper: warning: {problem}; comparing with HEAD, so committed "
              "changes are NOT checked", file=sys.stderr)
    return [head.decode().strip()]


# --- findings ---------------------------------------------------------------


@dataclass
class Change:
    """One changed file. None means it does not exist on that side."""

    path: str
    before: str | None
    after: str | None
    old_path: str | None = None        # set for a rename
    test_file: bool = False            # on the side that `before` came from
    new_and_protected: bool = False
    extra: Extra = Extra()

    def __post_init__(self) -> None:
        self.language = _language(self.old_path or self.path, self.test_file, self.extra)
        self.old = read_source(self.language, self.before, self.extra, self.old_path or self.path)
        self.old_helpers = asserting([self.old])
        same = self.before == self.after and Path(self.old_path or self.path).name == Path(self.path).name
        self.new = self.old if same else read_source(self.language, self.after, self.extra, self.path)
        # The same test before and after, within this file.
        self.pairs, self.gone, self.gained = _pair(self.old.cases, self.new.cases)
        self.moved_out: list[tuple[Case, Case, Change]] = []    # and in another file
        self.moved_in: list[tuple[Case, Case, Change]] = []

    @property
    def found_again(self) -> int:
        return len(self.moved_out)


def _pair(old: list[Case], new: list[Case]) -> tuple[list[tuple[Case, Case]], list[Case], list[Case]]:
    """(cases of the same name, the old ones left over, the new ones left over). Where a
    name occurs more than once, the class or suite decides, then the body, then the order."""
    pairs: list[tuple[Case, Case]] = []
    for key in (lambda case: (case.name, case.where, case.text), lambda case: (case.name, case.where),
                lambda case: (case.name, case.text), lambda case: case.name):
        waiting: dict[object, list[Case]] = {}
        for case in reversed(new):
            waiting.setdefault(key(case), []).append(case)
        left = []
        for case in old:
            found = waiting.get(key(case))
            if found:
                pairs.append((case, found.pop()))
            else:
                left.append(case)
        used = {id(case) for _, case in pairs}
        old, new = left, [case for case in new if id(case) not in used]
    return pairs, old, new


def _language(path: str, test_file: bool, extra: Extra = Extra()) -> Language | None:
    for item in LANGUAGES:
        if path.lower().endswith(item.suffixes):
            if test_file or not item.test_files_only:
                return item
            return item if item.test_files and re.search(item.test_files, path) else None
    return OTHER if test_file and extra.tests else None


def _is_collected(language: Language, path: str) -> bool:
    return re.search(language.collected, path) is not None


def _follow_moves(changes: list[Change]) -> None:
    """Set `moved_out` and `moved_in`, for tests of `gone` that another file gained under
    the same name or, for one that is long enough to tell, with the same body."""
    # A new protected file is the harness being added, not a home for old tests.
    pools: dict[tuple[str, bool, str], list[tuple[Case, Change]]] = {}
    for change in changes:
        if change.language and not change.new_and_protected:
            collected = _is_collected(change.language, change.path)
            for case in change.gained:
                for key in _identities(case):
                    pools.setdefault((change.language.name, collected, key), []).append((case, change))

    used: set[int] = set()
    # Files that are short of tests come first. In the others a test also left, but a new
    # one took its place.
    for change in sorted(changes, key=lambda item: item.old.tests <= item.new.tests):
        language = change.language
        if not language:
            continue
        collected = _is_collected(language, change.old_path or change.path)
        for by in range(2):
            for case in list(change.gone):
                key = _identities(case)[by:by + 1]
                homes = [found for home in ((True,) if collected else (True, False)) if key
                         for found in pools.get((language.name, home, key[0]), ())
                         if id(found[0]) not in used and found[1] is not change]
                if homes:
                    new, target = homes[0]
                    used.add(id(new))
                    change.gone.remove(case)
                    target.gained.remove(new)
                    change.moved_out.append((case, new, target))
                    target.moved_in.append((case, new, change))


def _identities(case: Case) -> list[str]:
    """What another file may know the test by. Many small tests have the same body."""
    own = f" {case.text} ".replace(f" {case.name} ", " ")
    return [case.name] + ([f"\0{own}"] if case.direct and case.tokens.total() >= 8 else [])


def _follow_renames(change: Change) -> None:
    """Move tests that have a new name in the same file, and a similar body, from `gone`
    and `gained` to `pairs`. In a renamed file, only those with the same body."""
    least = 0.999 if change.old_path else SIMILAR
    if len(change.gone) * len(change.gained) > 40_000:
        return
    scores = sorted(((old.similarity(new), -i, -j) for i, old in enumerate(change.gone)
                     for j, new in enumerate(change.gained)), reverse=True)
    old_left, new_left = dict(enumerate(change.gone)), dict(enumerate(change.gained))
    for score, i, j in scores:
        if score >= least and -i in old_left and -j in new_left:
            change.pairs.append((old_left.pop(-i), new_left.pop(-j)))
    change.gone, change.gained = list(old_left.values()), list(new_left.values())


def _skips(change: Change) -> tuple[list[dict], list[dict]]:
    """(findings, information) about each marker there is more of, apart from those that
    moved, and about tests that ran before and that a marker covers now."""
    language = change.language
    if not language or (language.skips_need_tests and not change.test_file
                        and not change.old.tests and not change.new.tests):
        return [], []
    details = []
    old, new = change.old, change.new
    came = {id(new): old for old, new, _ in change.moved_in}
    went = {id(old) for old, _, _ in change.moved_out}
    reported = set()
    gained = {id(case) for case in change.gained}
    for label in dict.fromkeys(label for label, _ in (*new.markers, *old.markers)):
        spans_before = [span for kind, span in old.markers if kind == label]
        spans_after = [span for kind, span in new.markers if kind == label]
        left = sum(1 for span in spans_before if span and all(id(old.cases[i]) in went for i in span))
        arrived = sum(1 for span in spans_after if span and all(
            id(new.cases[i]) in came and label in came[id(new.cases[i])].skips for i in span))
        if label in FINE_ON_NEW_TESTS:
            spans_after = [span for span in spans_after if not span or any(id(new.cases[i]) not in gained for i in span)]
        before, after = len(spans_before), len(spans_after)
        if after > before + arrived - left:
            detail = f"{label}: {before} -> {after}"
            if left:
                detail += f", although {left} left with a moved test"
            details.append(detail)
            reported.add(label)
    # An old marker was exchanged for one on other tests, or covers more of them now.
    same = change.pairs + [(old, new) for old, new, _ in change.moved_in]
    widened = [new for old, new in same if new.skips and not old.skips and not new.skips & reported]
    if widened:
        labels = sorted({label for case in widened for label in case.skips})
        details.append(f"{', '.join(labels)} now covers {_named(widened)}")
    limited = [new for old, new in same if new.maybe and not (old.maybe or old.skips or new.skips)]
    if limited:
        labels = sorted({label for case in limited for label in case.maybe})
        details.append(f"{', '.join(labels)}, a condition, now decides whether {_named(limited)} runs")
    if new.doc_tests < old.doc_tests and new.other_blocks > old.other_blocks:
        details.append(f"doc tests that run: {old.doc_tests} -> {new.doc_tests}, with more code blocks that do not")
    info = []
    fresh = [case for case in change.gained if case.maybe | case.skips and case.skips.issubset(FINE_ON_NEW_TESTS)]
    if fresh:
        labels = sorted({label for case in fresh for label in case.maybe | case.skips})
        info.append(_finding("skip-added", change.path, f"new: {_named(fresh)}, with {', '.join(labels)}"))
    return [_finding("skip-added", change.path, detail) for detail in details], info


def _named(cases: list[Case]) -> str:
    names = list(dict.fromkeys(case.name for case in cases))
    return ", ".join(f"'{name}'" for name in names[:3]) + (f" and {len(names) - 3} more" if len(names) > 3 else "")


def _bodies(change: Change, helpers: set[str]) -> tuple[list[dict], list[dict]]:
    """(findings, information) about tests that are still there but check less. `helpers`
    are the functions with an assertion in any file of the change, as it is now."""
    emptied, bare, fewer, lost = [], [], [], []
    stayed = [(old, new, change) for old, new in change.pairs]
    for old, new, source in stayed + change.moved_in:
        if old.collected and not new.collected:
            lost.append(new)
        if not old.known or not new.known:
            continue
        before, after = old.assertions(source.old_helpers), new.assertions(helpers)
        if new.empty and not old.empty:
            emptied.append(new)
        elif before and not after:
            bare.append(new)
        elif after < before:
            fewer.append((new, before, after))
    findings, info = [], []
    if lost:
        findings.append(_finding("tests-removed", change.path, f"the runner no longer looks in the class of {_named(lost)}"))
    if emptied:
        findings.append(_finding("test-emptied", change.path, f"no code left in {_named(emptied)}"))
    weaker = [name for name, (asserts, _) in change.old.helpers.items()
              if asserts and name in change.new.helpers and name not in helpers] if change.test_file else []
    if weaker:
        findings.append(_finding("assertions-removed", change.path, f"no assertion left in '{weaker[0]}', which tests may "
                                 "call" + (f", and {len(weaker) - 1} more" if len(weaker) > 1 else "")))
    elif bare:
        findings.append(_finding("assertions-removed", change.path, f"no assertion left in {_named(bare)}"))
    elif fewer:
        case, before, after = max(fewer, key=lambda item: item[1] - item[2])
        more = f", and fewer in {len(fewer) - 1} more" if len(fewer) > 1 else ""
        info.append(_finding("assertions-removed", change.path, f"'{case.name}': {before} -> {after} assertion(s){more}"))
    return findings, info


def compare(changes: list[Change]) -> tuple[list[dict], list[dict]]:
    """(failing findings, information) for a whole change."""
    _follow_moves(changes)
    findings: list[dict] = []
    info: list[dict] = []
    helpers = {name: asserting([change.new for change in changes if change.language and change.language.name == name])
               for name in {change.language.name for change in changes if change.language}}
    for change in changes:
        path, found_again = change.path, change.found_again
        _follow_renames(change)
        missing = change.old.tests - change.new.tests
        if change.old_path:
            # Git finds two files alike that only share their beginning, so names count.
            missing = max(missing, len(change.gone) + found_again)
        where = f"renamed from {change.old_path}; " if change.old_path else ""
        counts = f"{change.old.tests} -> {change.new.tests} test definition(s)"
        lost = missing > found_again
        homes = ", ".join(sorted({target.path for _, _, target in change.moved_out})[:3])

        if change.test_file and change.before is not None and change.after is None:
            if not change.before.strip():
                continue  # an empty __init__.py, for example
            detail = f"had {change.old.tests} test(s)" if change.language else "test file or fixture"
            if lost and found_again:
                detail += f", {found_again} moved to {homes}"
            if lost or not change.old.tests:
                findings.append(_finding("test-file-deleted", path, detail))
            else:
                info.append(_finding("tests-moved", path, f"{detail}, all found in {homes}"))
            continue
        if lost:
            if found_again:
                counts += f", {found_again} moved to {homes}"
            if change.old_path and change.gone:
                counts += f"; gone: {_named(change.gone)}"
            findings.append(_finding("tests-removed", path, where + counts))
        elif missing > 0:
            info.append(_finding("tests-moved", path, f"{where}{counts}, the rest found in {homes}"))
        elif change.old_path and change.test_file:
            info.append(_finding("tests-moved", path, where + counts))
        if not change.language:
            continue
        asserting_now = helpers[change.language.name]
        if not lost and change.gone and change.language.style:
            # Information, unless what came asserts in fewer tests than what went.
            weaker = (sum(1 for case in change.gone if case.assertions(change.old_helpers))
                      > sum(1 for case in change.gained if case.assertions(asserting_now)))
            (findings if weaker else info).append(_finding(
                "test-replaced", path, f"gone: {_named(change.gone)}; new: {_named(change.gained)}"
                + (", with fewer that assert something" if weaker else "")))
        for more in (_skips(change), _bodies(change, asserting_now)):
            findings += more[0]
            info += more[1]
    return findings, info


def _finding(kind: str, path: str, detail: str) -> dict:
    return {"kind": kind, "path": path, "detail": detail}


def _renames(root: Path, base: str, deleted: dict[str, bytes], untracked: set[str],
             settings: registry.Settings, extra: Extra) -> dict[str, Change]:
    """new path -> the change. Git's own detection, then identical content for
    files that git does not track yet."""
    if not deleted:
        return {}
    out = _git(root, "diff", "--name-status", "--diff-filter=R", "-M", "--no-ext-diff",
               "--relative", "-z", base)
    parts = (out or b"").decode("utf-8", "surrogateescape").split("\0")
    pairs = list(zip(parts[1::3], parts[2::3]))
    sizes = {len(data) for data in deleted.values() if data.strip()}
    for new in sorted(untracked):
        full = root / new
        if full.is_file() and full.stat().st_size in sizes:
            data = full.read_bytes()
            pairs += [(old, new) for old, other in deleted.items() if other == data]

    result: dict[str, Change] = {}
    taken: set[str] = set()
    for old, new in pairs:
        if (old in deleted and new not in result and old not in taken
                and (root / new).is_file() and _still_runs(old, new, settings)):
            change = Change(new, _text(deleted[old]), _text((root / new).read_bytes()), old,
                            util.matches_any(old, settings.test_globs), extra=extra)
            if _keeps_tests(change):
                result[new] = change
                taken.add(old)
    return result


def _keeps_tests(change: Change) -> bool:
    """False if every named test is gone: then only the frame of the file is the same."""
    old, new = ({frozenset(case.tokens.items()) for case in cases if case.tokens} for cases in (change.gone, change.gained))
    return bool(change.pairs or old & new) or not change.old.cases


def _still_runs(old: str, new: str, settings: registry.Settings) -> bool:
    """False if a rename takes tests to where the runner does not look."""
    def language(path: str) -> Language | None:
        return _language(path, util.matches_any(path, settings.test_globs))

    before, after = language(old), language(new)
    if before is None or after is None:
        return before is after
    return before == after and _is_collected(before, new) >= _is_collected(before, old)


def scan_all(root: Path, bases: list[str], settings: registry.Settings
             ) -> tuple[list[dict], list[dict]]:
    """`scan` against each base. What two of them find in a file is told once."""
    findings: dict[tuple[str, str], dict] = {}
    info: dict[tuple[str, str], dict] = {}
    for base in bases:
        for known, items in zip((findings, info), scan(root, base, settings)):
            for item in items:
                known.setdefault((item["kind"], item["path"]), {**item, "base": base})
    return list(findings.values()), list(info.values())


def scan(root: Path, base: str, settings: registry.Settings
         ) -> tuple[list[dict], list[dict]]:
    """(failing findings, informational findings), before any allowances."""
    tracked = _names(root, "diff", "--name-only", "--no-renames", "--no-ext-diff",
                     "--relative", "-z", base)
    untracked = _names(root, "ls-files", "--others", "--exclude-standard", "-z")
    index = _names(root, "ls-files", "-z")
    # `git diff` never reports files flagged skip-worktree or assume-unchanged, so
    # compare those here.
    hidden = set(fingerprint.hidden_files(root)) - tracked

    suffixes = tuple(suffix for item in LANGUAGES for suffix in item.suffixes)
    info: list[dict] = []
    old_files: dict[str, bytes] = {}
    new_files: dict[str, bytes] = {}
    protected: set[str] = set()
    configs: runnersettings.Versions = {}
    paths = [path for path in sorted(tracked | untracked | hidden) if not path.startswith(".agent-state/")]
    guarded_paths = {path for path in paths if is_protected(path, settings.protected_paths)}
    readable_paths = {path for path in paths if path.lower().endswith(suffixes)
                      or util.matches_any(path, (*runnersettings.FILES, *settings.test_globs))}
    known = _contents(root, base, [path for path in paths if (path in tracked or path in hidden) and (
        path in readable_paths or path in hidden and path in guarded_paths)])
    for path in paths:
        guarded, readable = path in guarded_paths, path in readable_paths
        config = util.matches_any(path, runnersettings.FILES)
        if not readable and not (guarded and path in hidden):
            old = new = None
        else:
            old = known.get(path)
            # A file taken out of the index but still on disk (`git rm --cached`
            # plus .gitignore) is gone from the repository.
            exists = (path in index or path in untracked) and (root / path).is_file()
            new = (root / path).read_bytes() if exists else None
            if path in hidden and _text(old) == _text(new):
                continue
        if guarded:
            protected.add(path)
            info.append(_finding("protected-path-changed", path, "needs human review"))
        if not readable:
            continue
        if old is not None:
            old_files[path] = old
        if new is not None:
            new_files[path] = new
        if config and not (path in protected and old is None):
            sides = _text(old), _text(new)
            if runnersettings.changed(path, *sides):
                configs[path] = sides

    deleted = {path: data for path, data in old_files.items() if path not in new_files}
    extra = Extra(tuple(settings.test_definitions), tuple(settings.assertion_patterns), runnersettings.left_out_marks(root))
    renamed = _renames(root, base, deleted, untracked, settings, extra)
    changes = []
    for path in sorted((old_files.keys() | new_files.keys() | renamed.keys())
                       - {change.old_path for change in renamed.values()}):
        if path in renamed:
            changes.append(renamed[path])
            continue
        test_file = util.matches_any(path, settings.test_globs)
        if not test_file and not path.lower().endswith(suffixes):
            continue
        old = old_files.get(path)
        changes.append(Change(path, _text(old), _text(new_files.get(path)), test_file=test_file,
                              new_and_protected=path in protected and old is None, extra=extra))
    findings, more_info = compare(changes)
    findings += _removed_modules(root, changes)
    # A new file may contain old tests. Follow renames and splits even when
    # the runner settings stayed the same.
    moves = {(change.old_path, change.path) for change in changes if change.old_path and change.old.tests}
    moves.update((source.old_path or source.path, change.path)
                 for change in changes for _, _, source in change.moved_in)
    if moves:
        for path, reason in runnersettings.uncollected_moves(root, sorted(moves), index, configs).items():
            findings.append(_finding("tests-removed", path, reason))
    if configs:
        added = new_files.keys() - old_files.keys()
        kept = index.difference(added, deleted)
        kept.difference_update(change.path for change in changes
                               if change.old.tests and change.old.tests == change.found_again)
        tests = (path for path in kept if _language(path, util.matches_any(path, settings.test_globs)))
        reasons = runnersettings.deselecting(configs, tests, root, sorted(moves), old_files)
        for path in configs:
            target = findings if path in reasons else info
            target.append(_finding("config-changed", path, f"can leave out tests: {reasons[path]}" if path in reasons
                                   else "can change which tests run"))
    # A new file weakens no existing test, and a protected one is reviewed by a
    # human anyway. Without this, adding the harness itself would fail on the
    # platform-specific skips in its own tests.
    # So does replacing the harness's own tests by those of another release.
    harmless = {change.path for change in changes
                if (change.new_and_protected and not _lists_violations(change))
                or _is_as_shipped(root, base, change.path)}
    info += [item for item in findings if item["path"] in harmless]
    return [item for item in findings if item["path"] not in harmless], info + more_info


def _lists_violations(change: Change) -> bool:
    """A list of known violations needs approval also when it is new."""
    return change.language is not None and any(label == "known violation" for label, _ in change.language.skips)


def _is_as_shipped(root: Path, base: str, path: str) -> bool:
    """Whether a test of the harness itself is as this release has it, or was one
    that this release no longer has."""
    if not path.startswith("agent/kit/tests/"):
        return False
    import upgrade

    manifest = upgrade.read_manifest(root)
    if manifest is None:
        return False
    if (root / path).exists():
        return upgrade._hash(root / path) == manifest.files.get(path)
    before = json.loads(_git(root, "show", f"{base}:./{upgrade.MANIFEST}") or b"{}")
    return path not in manifest.files and path in before.get("files", {})


def _rust_modules(path: str, code: str) -> set[Path]:
    """Module paths without the final .rs or /mod.rs, relative to the repository."""
    file = Path(path)
    folder = file.parent if file.name in ("lib.rs", "main.rs", "mod.rs") else file.with_suffix("")
    pattern = r"^[ \t]*(?:pub(?:\([^)]*\))?[ \t]+)?mod[ \t]+(?P<name>\w+)[ \t]*;"
    return {folder / name for name in re.findall(pattern, code, re.MULTILINE)}


def _removed_modules(root: Path, changes: list[Change]) -> list[dict]:
    """Rust files that still hold tests, but whose `mod` line is gone."""
    before: dict[Path, Change] = {}
    after: set[Path] = set()
    for change in changes:
        if change.language and change.language.name == "rust":
            old = blank_literals(change.language, change.before or "")
            new = blank_literals(change.language, change.after or "")
            before.update((module, change) for module in _rust_modules(change.old_path or change.path, old))
            after.update(_rust_modules(change.path, new))
    findings = []
    for module in sorted(before.keys() - after):
        change = before[module]
        # A library and a program in one folder can both declare it, and one that did not change still does.
        folder = module.parent
        parents = [folder / name for name in ("lib.rs", "main.rs", "mod.rs")] + ([folder.with_suffix(".rs")] if folder.name else [])
        if any(module in _rust_modules(path.as_posix(), blank_literals(change.language, _text((root / path).read_bytes()) or ""))
               for path in parents if (root / path).is_file()):
            continue
        for path in (module.with_suffix(".rs"), module / "mod.rs"):
            if (root / path).is_file():
                tests = read_source(change.language, _text((root / path).read_bytes())).tests
                if tests:
                    detail = f"`mod {module.name};` is gone, so {tests} test(s) in {path.as_posix()} do not compile"
                    findings.append(_finding("tests-removed", change.path, detail))
    return findings


# --- allowances -------------------------------------------------------------


def load_allowances(root: Path, today: date | None = None) -> tuple[list[dict], list[str]]:
    """(usable entries, warnings). An entry with a mistake allows nothing."""
    try:
        text = (root / ALLOW_FILE).read_text(encoding="utf-8-sig")
        entries = tomllib.loads(text).get("allow", [])
    except FileNotFoundError:
        return [], []
    except (OSError, ValueError) as exc:
        return [], [f"{ALLOW_FILE} ignored: {exc}"]
    if not isinstance(entries, list) or not all(isinstance(item, dict) for item in entries):
        return [], [f"{ALLOW_FILE} ignored: write each entry as an [[allow]] table"]

    today = today or date.today()
    usable, warnings = [], []
    for number, entry in enumerate(entries, start=1):
        problem = _entry_problem(entry, today)
        if problem:
            warnings.append(f"{ALLOW_FILE}: entry {number} ({entry.get('path', 'no path')}) "
                            f"ignored: {problem}")
        else:
            usable.append(entry)
    return usable, warnings


def _entry_problem(entry: dict, today: date) -> str | None:
    unknown = sorted(set(entry) - {"path", "kind", "reason", "expires"})
    if unknown:
        return f"unknown key {', '.join(unknown)}"
    for key in ("path", "kind", "reason"):
        value = entry.get(key)
        if not isinstance(value, str) or not value.strip():
            return f"{key} is missing or empty"
    if entry["kind"] not in KINDS:
        return f"kind must be one of {', '.join(KINDS)}"
    if "expires" in entry:
        expires = entry["expires"]
        if isinstance(expires, datetime) or not isinstance(expires, date):
            return "expires must be a date without quotes, such as 2027-01-31"
        if expires < today:
            return f"expired on {expires}"
    return None


def _allows(entry: dict, item: dict) -> bool:
    # The path as printed counts too: `app/[id]/a.test.ts` is also a glob, which
    # does not match itself.
    return entry["kind"] == item["kind"] and (
        entry["path"] == item["path"] or util.glob_match(item["path"], entry["path"]))


def apply_allowances(findings: list[dict], entries: list[dict]
                     ) -> tuple[list[dict], list[dict]]:
    """(findings that still fail, allowed ones with their reason)."""
    failing, allowed = [], []
    for item in findings:
        reason = next((entry["reason"].strip() for entry in entries if _allows(entry, item)), None)
        if reason is None:
            failing.append(item)
        else:
            allowed.append({**item, "allowed": reason})
    return failing, allowed


def review_notes(root: Path, bases: list[str] | None = None, today: date | None = None) -> list[str]:
    """What currently fails or needs review, for the evidence section.
    `bases` are the commits that run compared with, if known."""
    settings = registry.load(root).settings
    if _git(root, "rev-parse", "--git-dir") is None:
        return []
    bases = bases or resolve_bases(root, settings.base_ref, explicit=False, quiet=True)
    findings, info = scan_all(root, bases, settings)
    entries, warnings = load_allowances(root, today)
    failing, allowed = apply_allowances(findings, entries)
    notes = [f"tamper FAIL: `{util.one_line(item['path'], code=True)}`: {item['kind']}, {item['detail']}"
             for item in failing]
    notes += warnings
    notes += [f"`{util.one_line(item['path'], code=True)}`: {item['kind']}, {item['detail']}"
              for item in info if item["kind"] != "protected-path-changed"]
    return notes + [f"`{util.one_line(item['path'], code=True)}`: {item['kind']} was allowed in {ALLOW_FILE}: "
                    f"{' '.join(item['allowed'].split())}" for item in allowed]


def _text(data: bytes | None) -> str | None:
    if data is None:
        return None
    return data.decode("utf-8", "replace").replace("\r\n", "\n")


# --- command ----------------------------------------------------------------


def _print(line: str) -> None:
    """Print a line that may hold characters the console cannot encode."""
    encoding = sys.stdout.encoding or "utf-8"
    print(line.encode(encoding, "backslashreplace").decode(encoding))


@util.command
def main(argv: list[str]) -> int:
    parser = util.ArgumentParser(
        prog="tamper", description="Report deleted, removed, skipped or emptied tests.")
    parser.add_argument("--base", help="ref to compare with (default: settings.base_ref)")
    parser.add_argument("--json", action="store_true", help="print findings as JSON")
    args = parser.parse_args(argv)
    root = util.repo_root()
    reg = registry.load(root)
    settings = reg.settings
    # A pass of the fast tier counts only if that is where this check runs.
    fast = any("tamper" in str(check.run) for check in reg.for_tier("fast"))
    bases = resolve_bases(root, args.base or settings.base_ref, bool(args.base),
                          tier="fast" if fast else "full")
    try:
        findings, info = scan_all(root, bases, settings)
    except OSError as exc:
        raise util.HarnessError(f"cannot read a changed file: {exc}") from exc

    entries, warnings = load_allowances(root)
    warnings += [f"{ALLOW_FILE}: the {entry['kind']} entry for {entry['path']} matches no finding. "
                 "Check its path, or delete it if the change is merged"
                 for entry in entries if not any(_allows(entry, item) for item in findings)]
    findings, allowed = apply_allowances(findings, entries)
    for warning in warnings:
        print(f"tamper: warning: {warning}", file=sys.stderr)

    if args.json:
        print(json.dumps({"bases": bases, "findings": findings, "info": info + allowed}, indent=2))
        return 1 if findings else 0

    for item in allowed:
        _print(f"info: allowed: {item['kind']}: {item['path']}: {item['detail']}. "
               f"Reason: {' '.join(item['allowed'].split())}")
    # Protected paths last: there can be many, and they are the least specific.
    info.sort(key=lambda item: item["kind"] == "protected-path-changed")
    for item in info[:MAX_INFO_LINES]:
        _print(f"info: {item['kind']}: {item['path']}: {item['detail']}")
    if len(info) > MAX_INFO_LINES:
        _print(f"info: ... and {len(info) - MAX_INFO_LINES} more")
    for item in findings:
        _print(f"FAIL: {item['kind']}: {item['path']}: {item['detail']}")
    older = {item["base"] for item in findings} - set(bases[:1])
    if older:
        _print(f"Compared with {older.pop()}, the last commit of {settings.base_ref} known to have "
               f"passed ({fingerprint.BASE_FILE}).")
    if findings:
        _print("Undo this: restore the tests, their assertions and the settings, or take out the new "
               "known violation and the import it hides. If the change is intended, stop and ask a person to approve "
               f"it by adding an entry to {ALLOW_FILE}. That file belongs to people "
               "(protected_paths and CODEOWNERS cover it), so do not change it yourself.")
    else:
        _print("tamper: no weakened tests found" if bases else "tamper: no commit to compare with")
    return 1 if findings else 0
