"""Find instructions that no longer match the repository.

Agents follow AGENTS.md, REVIEW.md and the like, so a path or command that is gone
misleads each of them. Only what can be told for certain is an error; the rest is a note.
"""

from __future__ import annotations

import json
import os
import posixpath
import re
from datetime import date, datetime, timezone
from pathlib import Path, PurePosixPath
from urllib.parse import unquote

import doctor
import fingerprint
import registry
from util import EXIT_FAILED, EXIT_OK, STATE_DIR, ArgumentParser, HarnessError, command, matches_any, repo_root

DOCS = (
    "AGENTS.md", "**/AGENTS.md", "CLAUDE.md", "**/CLAUDE.md", "REVIEW.md", "ARCHITECTURE.md", "CONTRIBUTING.md",
    ".github/*.md", ".github/ISSUE_TEMPLATE/*",
)
ARCHITECTURE = "ARCHITECTURE.md"
# When a person or agent last compared a document with the code: "2026-12-23 REVIEW.md".
CHECKED = ".docs-checked"
MAP_START, MAP_END = "<!-- map:start -->", "<!-- map:end -->"
CONTAINERS = {"src", "apps", "packages", "crates", "libs", "services", "modules"}  # their folders count too
TODO = "TODO: what is it for?"

_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_CODE = re.compile(r"```[^\n]*\n(.*?)```|~~~[^\n]*\n(.*?)~~~|`([^`\n]+)`", re.DOTALL)
# Where a link leads: `<in angle brackets>`, or a word that may hold balanced parentheses.
_LINKS = (
    re.compile(r"\]\((?:<([^<>\n]+)>|((?:[^()\s<>]|\([^()\s]*\))+))(?:\s+[\"'(][^)]*)?\)"),
    re.compile(r"^ {0,3}\[(?!\^)[^\]\n]+\]:[ \t]*(?:<([^<>\n]+)>|(\S*[./]\S*))[ \t]*(?:[\"'(].*)?$", re.MULTILINE),
    re.compile(r"<(?:a|img|source)\s[^<>]*?(?:href|src)=(?:\"([^\"\n]+)\"|'([^'\n]+)')", re.IGNORECASE),
)
# Pages of GitHub, which are linked relative to the file's own page.
_GITHUB_PAGE = re.compile(r"(?:\.\./)+(?:issues|discussions|pulls?|wiki|releases|actions|security|projects|labels"
                          r"|blob|tree|raw|blame|commits?|compare|milestones?)\b")
_IMPORT = re.compile(r"(?<!\S)@([\w.~-][\w./-]*)")  # Claude reads `@docs/guide.md`
_PATH = re.compile(r"[\w.@][\w.@+-]*(?:(?:/[\w.@+-]+)+/?|/)")
_NAME = re.compile(r"[\w.@][\w.@+-]*\.[A-Za-z][A-Za-z0-9]{0,9}")  # a file without its folder
_SCRIPT = re.compile(r"\bp?npm run ([A-Za-z][\w:.-]*)(?![\w:.*-])")
_TODO = re.compile(r"(?:^\s*(?:[-*+]\s+)?|\|\s*)TODO:")
_REVIEW_DATE = re.compile(r"\*\*Review date:\*\* (\d{4}-\d{2}-\d{2})")
# A bot changes these. It cannot read a document, so nothing becomes due with them.
_DEPENDENCIES = (
    "**/package.json", "**/package-lock.json", "**/pnpm-lock.yaml", "**/yarn.lock", "**/Cargo.toml", "**/Cargo.lock",
    "**/pyproject.toml", "**/uv.lock", "**/poetry.lock", "**/requirements*.txt", "**/*.csproj",
    "**/Directory.Packages.props", "**/packages.lock.json", ".github/workflows/*",
)


def _blank(pattern: re.Pattern[str], text: str) -> str:
    return pattern.sub(lambda match: re.sub(r"[^\n]", " ", match.group()), text)


def _word(word: str) -> str:
    """`./src/a.py:12` and `tests/test_a.py::test_x` name the file in front."""
    word = re.sub(r"(?:::.*|:\d+(?:[:-]\d+)*|#.*)$", "", word.rstrip(".,:;"))
    return word.removeprefix("./")


def mentions(text: str) -> list[tuple[int, str, str]]:
    """(line, kind, what) for each link, path and package script in a document."""
    text = _blank(_COMMENT, text)
    prose = _blank(_CODE, text)
    found = [(match.start(), "link", _target(match[1] or match[2])) for pattern in _LINKS
             for match in pattern.finditer(prose)]
    found += [(match.start(), "import", match[1].rstrip(".,:;")) for match in _IMPORT.finditer(prose) if "/" in match[1]]
    for block in _CODE.finditer(text):
        code = block[block.lastindex or 0]
        start = block.start(block.lastindex or 0)
        for word in re.finditer(r"[^\s\"'()=,|<>{}*$]+(?![^\s\"'()=,|]*[<>{}*$])", code):
            name = _word(word.group())
            if _PATH.fullmatch(name) or _NAME.fullmatch(name):
                found.append((start + word.start(), "path" if "/" in name else "name", name))
        found += [(start + match.start(), "script", match[1]) for match in _SCRIPT.finditer(code)]
    return [(text.count("\n", 0, at) + 1, kind, what) for at, kind, what in sorted(found) if what]


def _target(link: str) -> str:
    """The file that a link names, or "" if it leads to a page or a place in this one."""
    if re.match(r"[A-Za-z][A-Za-z0-9+.-]*:|//", link) or _GITHUB_PAGE.match(link):
        return ""
    return unquote(re.sub(r"\\([^\w\s])", r"\1", re.split(r"[?#]", link)[0]))


def problems(root: Path, texts: dict[str, str]) -> list[str]:
    """What the documents name and the repository no longer has. A path counts only if git
    knew it: `docs/fix-typo` may be a branch and `api/v1` a route. A bare name counts only if no
    file anywhere is called that: `setup.py` may have moved."""
    files = fingerprint._list_files(root)
    scripts = _package_scripts(root, files)
    # The index still lists files deleted in the working tree until the deletion is staged.
    omitted = set(fingerprint.sparse_files(root))
    names = {name.rsplit("/", 1)[-1] for name in files if name in omitted or os.path.lexists(root / name)}
    found: list[tuple[str, int, str]] = []
    unsure: list[tuple[str, int, str, list[str]]] = []
    for name, text in texts.items():
        folder = PurePosixPath(name).parent
        for line, kind, what in mentions(text):
            if kind == "script":
                if scripts is not None and what not in scripts:
                    found.append((name, line, f"no package.json has a script {what}"))
                continue
            if kind == "name" and what in names:
                continue
            far = _inside(PurePosixPath(what.lstrip("/")))
            if what.startswith("/"):
                # GitHub takes it from the root of the repository, but in a template from its own.
                if name.startswith(".github/") or not what.strip("/"):
                    continue
                kind = "link" if "." in what.rsplit("/", 1)[-1] else "path"  # else maybe a route of the app
                near = far
            else:
                near = _inside(folder / what)
            candidates = (near,) if kind == "link" else (near, far)
            places = list(dict.fromkeys(path for path in candidates if path))
            if not places or any((root / path).exists() for path in places):
                continue
            if kind == "link":
                found.append((name, line, f"the link leads nowhere: {what}"))
            else:
                unsure.append((name, line, what, places))
    gone = _gone(root, {path for *_, places in unsure for path in places})
    found += [(name, line, f"does not exist any more: {what}") for name, line, what, places in unsure
              if gone.intersection(places)]
    return list(dict.fromkeys(f"{name}:{line}: {text}" for name, line, text in sorted(found)))


def _inside(path: PurePosixPath) -> str | None:
    """Without `..`, or None if it leaves the repository."""
    clean = posixpath.normpath(path.as_posix())
    return None if clean.startswith(("..", "/")) else clean


def _package_scripts(root: Path, files: list[str]) -> set[str] | None:
    """Scripts across all packages, or None if no manifest could be read."""
    found: set[str] = set()
    known = False
    for name in files:
        if name.rsplit("/", 1)[-1] == "package.json":
            try:
                scripts = json.loads((root / name).read_text(encoding="utf-8")).get("scripts", {})
            except (OSError, ValueError, AttributeError):
                continue
            if isinstance(scripts, dict):
                known = True
                found.update(scripts)
    return found if known else None


def _gone(root: Path, paths: set[str]) -> set[str]:
    """Those that were once committed, apart from what a build or a submodule provides."""
    submodules = _submodules(root)
    paths = {path for path in paths if not path.startswith(STATE_DIR + "/")
             and not any(path == name or path.startswith(name + "/") for name in submodules)}
    if not paths or fingerprint.head_commit(root) is None:
        return set()
    # Once for all of them: each walk goes through the whole history.
    log = fingerprint._git(root, "log", "--format=", "--name-only", "--no-renames", "--relative", "-z", "--",
                           *(f":(literal){path}" for path in sorted(paths)))
    known: set[str] = set()
    for name in fingerprint._names(log.stdout):
        name = name.strip("\n")
        known.update((name, *(parent.as_posix() for parent in PurePosixPath(name).parents)))
    paths &= known
    if not paths:
        return set()
    try:  # with the slash too: `dist/` in .gitignore matches only a folder
        ignored = {name.rstrip("/") for name in doctor.ignored(root, [*paths, *(f"{path}/" for path in paths)])}
    except HarnessError:
        ignored = set()
    return paths - ignored


def _submodules(root: Path) -> set[str]:
    if not fingerprint._in_git(root):
        return set()
    staged = fingerprint._names(fingerprint._git_ok(root, "ls-files", "-s", "-z"))
    return {line.split("\t", 1)[1] for line in staged if line.startswith("160000")}


def new_folders(root: Path, base_ref: str) -> list[str]:
    """Folders on the first two levels that the base does not have."""
    bases = fingerprint.comparison_bases(root, base_ref)
    if not bases:
        return []
    folders = {parent.as_posix() for name in fingerprint.changed_files(root, base_ref) if (root / name).exists()
               for parent in PurePosixPath(name).parents if 1 <= len(parent.parts) <= 2}
    settings = registry.load(root).settings
    return sorted(
        folder for folder in folders
        if not folder.startswith(".") and folder != "agent" and not folder.startswith("agent/")
        and not matches_any(f"{folder}/x", settings.test_globs)
        and fingerprint._git(root, "cat-file", "-e", f"{bases[0]}:./{folder}").returncode != 0)


def folders(root: Path) -> list[str]:
    """What the map lists: top folders, and those in `src` and the like."""
    settings = registry.load(root).settings
    submodules = _submodules(root)
    found = set()
    # A submodule counts whether or not it is fetched here; what is in it does not.
    for name in [f"{name}/x" for name in submodules] + fingerprint._list_files(root):
        parts = PurePosixPath(name).parts[:-1]
        if (not parts or parts[0].startswith(".") or parts[0] == "agent" or matches_any(name, settings.test_globs)
                or not (root / parts[0]).is_dir()):
            continue
        found.add(parts[0])
        if parts[0] in CONTAINERS and len(parts) > 1 and (root / parts[0] / parts[1]).is_dir():
            found.add("/".join(parts[:2]))
    return sorted(folder for folder in found if not any(folder.startswith(name + "/") for name in submodules))


def _row(line: str) -> list[str]:
    """The folders, or files, that a row of the map is about."""
    match = re.match(r"\s*\|([^|]*)\|", line)
    codes = re.findall(r"`([^`]+)`", match[1]) if match else []
    return [name for code in codes if (name := code.strip().removeprefix("./").rstrip("/"))]


def _map(text: str) -> tuple[int, int] | None:
    start, end = text.find(MAP_START), text.find(MAP_END)
    return None if start < 0 or end < start else (start + len(MAP_START), end)


def map_differences(root: Path, text: str) -> tuple[list[str], list[str]]:
    """(folders without a row, names in a row that do not exist). A row may also be about a
    file, or a folder that git ignores and another clone lacks."""
    place = _map(text)
    if place is None:
        return [], []
    named = list(dict.fromkeys(name for line in text[slice(*place)].splitlines() for name in _row(line)))
    gone = [name for name in named if _inside(PurePosixPath(name)) and not os.path.lexists(root / name)]
    try:
        ignored = {name.rstrip("/") for name in doctor.ignored(root, [*gone, *(f"{name}/" for name in gone)])
                   } if gone else set()
    except HarnessError:
        ignored = set()
    return [name for name in folders(root) if name not in named], [name for name in gone if name not in ignored]


def with_map(root: Path, text: str) -> str:
    """Take out rows of which nothing is left, put in missing ones, touch nothing else."""
    missing, gone = map_differences(root, text)
    if not missing and not gone:
        return text
    start, end = _map(text) or (0, 0)
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = []
    for line in text[start:end].splitlines(keepends=True):
        if (row := _row(line)) and set(row) <= set(gone):
            print(f"removed from the map: {line.strip()}")
        else:
            lines.append(line)
    for name in missing:
        # After its nearest relative, or else at the end of the table.
        near = [at for at, line in enumerate(lines) if (row := _row(line))
                and any(name.startswith(other + "/") or ("/" in name and other.startswith(name.split("/")[0] + "/"))
                        for other in row)]
        table = [at for at, line in enumerate(lines) if line.lstrip().startswith("|")]
        at = max(near or table, default=len(lines) - 1) + 1
        if at and not lines[at - 1].endswith("\n"):
            lines[at - 1] += newline
        lines.insert(at, f"| `{name}` | {TODO} | |{newline}")
    return text[:start] + "".join(lines) + text[end:]


def _read(path: Path) -> str:
    try:
        return path.read_bytes().decode("utf-8")  # as it is, with its line endings
    except UnicodeDecodeError as exc:
        raise HarnessError(f"{path} is not UTF-8 text; convert it first") from exc


def _dates(text: str) -> dict[str, str]:
    lines = (line.split(None, 1) for line in text.splitlines())
    return {parts[1].strip(): parts[0] for parts in lines if len(parts) == 2}


def read_dates(root: Path) -> dict[str, str]:
    path = root / CHECKED
    return _dates(path.read_text(encoding="utf-8", errors="replace")) if path.is_file() else {}


def _guard(root: Path, name: str) -> None:
    if doctor.leads_outside(root, root / name):
        raise HarnessError(f"{name} leads outside the repository (a link), so it was not written")


def mark_checked(root: Path, names: list[str]) -> None:
    _guard(root, CHECKED)
    # With the time, so that a second look on the same day shows as well.
    now = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    dates = {**read_dates(root), **{name: now for name in names}}
    (root / CHECKED).write_text("".join(f"{day} {name}\n" for name, day in sorted(dates.items())), encoding="utf-8")


def _review_window(day: date, limit: int) -> tuple[int, int]:
    """Inclusive local calendar days. A UTC review stamp can be one day ahead."""
    return day.toordinal() - 1, day.toordinal() + limit


def next_deadline(root: Path, settings: registry.Settings, today: date) -> date | None:
    """Last day before a required document's age or future-date verdict can change."""
    dates = read_dates(root)
    deadlines = []
    for name in settings.required_docs:
        try:
            day = date.fromisoformat(dates[name][:10])
        except (KeyError, ValueError):
            continue  # missing or malformed dates do not become valid with time
        first, last = _review_window(day, settings.docs_max_age_days)
        deadlines.extend(d for d in (first - 1, last) if today.toordinal() <= d < date.max.toordinal())
    return date.fromordinal(min(deadlines)) if deadlines else None


def duties(root: Path, today: date) -> list[str]:
    """What is missing, unfinished or due."""
    settings = registry.load(root).settings
    found = []
    changed = set(fingerprint.changed_files(root, settings.base_ref))
    dates = read_dates(root)
    bases = fingerprint.comparison_bases(root, settings.base_ref)
    before = _dates(fingerprint._git(root, "show", f"{bases[0]}:./{CHECKED}").stdout.decode("utf-8", "replace")
                    ) if bases else {}
    for name in settings.required_docs:
        path = root / name
        if not path.is_file() or not path.read_text(encoding="utf-8", errors="replace").strip():
            found.append(f"{name}: is missing; `cli.py docs --write` creates it")
            continue
        text = _blank(_CODE, _blank(_COMMENT, path.read_text(encoding="utf-8", errors="replace")))
        left = [str(number) for number, line in enumerate(text.splitlines(), 1) if _TODO.search(line)]
        if left:
            found.append(f"{name}: not filled in, line {', '.join(left[:10])}")
        limit = settings.docs_max_age_days
        # Without a change there is nobody to do it: a finished branch does not turn red.
        if limit and any(file != CHECKED and not matches_any(file, list(_DEPENDENCIES)) for file in changed):
            try:
                day = date.fromisoformat(dates[name][:10])
                first, last = _review_window(day, limit)
            except KeyError:
                found.append(f"{name}: never compared with the code; read it, then `cli.py docs --checked {name}`")
            except ValueError:
                found.append(f"{CHECKED}: no usable date for {name}")
            else:
                if today.toordinal() > last:
                    found.append(f"{name}: last compared with the code on {day}; read it again, "
                                 f"then `cli.py docs --checked {name}`")
                elif today.toordinal() < first:
                    found.append(f"{CHECKED}: the date for {name} is in the future")
    for rule in settings.docs_follow:
        glob, name = (part.strip() for part in rule.split(" -> "))
        causes = sorted(file for file in changed if matches_any(file, [glob]) and not file.startswith("agent/"))
        if causes and name not in changed and dates.get(name) == before.get(name):
            found.append(f"{name}: {causes[0]} changed, so compare the two, then change {name} "
                         f"or run `cli.py docs --checked {name}`")
    return found


def write(root: Path) -> None:
    """Create what is missing and bring the map in step. Leaves text of people alone."""
    # Either a document or a folder named by a map row may be omitted from this checkout.
    fingerprint.require_materialized(root, "docs --write")
    settings = registry.load(root).settings
    for name in settings.required_docs:
        path = root / name
        if path.is_file() and path.read_text(encoding="utf-8", errors="replace").strip():
            continue
        shipped = _source(root, name)
        if shipped is None:
            print(f"note: no template for {name}; write it by hand")
            continue
        _guard(root, name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(shipped.read_text(encoding="utf-8"), encoding="utf-8")
        mark_checked(root, [name])
        print(f"created {name}")
    for name in _with_maps(root):
        old = _read(root / name)
        new = with_map(root, old)
        if new != old:
            _guard(root, name)
            (root / name).write_bytes(new.encode("utf-8"))
            print(f"updated the map in {name}")


def _with_maps(root: Path) -> list[str]:
    names = dict.fromkeys([ARCHITECTURE, *registry.load(root).settings.required_docs])
    return [name for name in names if (root / name).is_file()
            and _map((root / name).read_text(encoding="utf-8", errors="replace"))]


def _relative(root: Path, name: str) -> str:
    path = Path(os.path.abspath(name))
    if not path.is_file() or not path.is_relative_to(root):
        raise HarnessError(f"{name} is not a file in this repository")
    return path.relative_to(root).as_posix()


def _source(root: Path, name: str) -> Path | None:
    parts = PurePosixPath(name).parts
    installed = Path(*("dot-" + part[1:] if part.startswith(".") else part for part in parts))
    for path in (root / "agent" / "install" / installed, root / "agent" / "templates" / parts[-1].lower()):
        if path.is_file():
            return path
    return None


def notes(root: Path, today: date) -> list[str]:
    found = []
    for path in sorted((root / "agent" / "lessons").glob("[0-9]*.md")):
        match = _REVIEW_DATE.search(path.read_text(encoding="utf-8", errors="replace"))
        if match and match[1] < today.isoformat():
            found.append(f"{path.relative_to(root).as_posix()}: its review date {match[1]} has passed: "
                         "keep the rule, or remove both")
    agents = root / "AGENTS.md"
    if agents.is_file() and re.search(r"^- Example: ", agents.read_text(encoding="utf-8", errors="replace"), re.M):
        found.append("AGENTS.md: still has the example lines under Project facts")
    return found


@command
def main(argv: list[str]) -> int:
    parser = ArgumentParser(prog="docs", description="Find instructions that no longer match the repository.")
    parser.add_argument("--write", action="store_true", help="create missing documents, update the map of folders")
    parser.add_argument("--checked", nargs="+", metavar="FILE", help="record that you compared FILE with the code")
    args = parser.parse_args(argv)
    root = repo_root()
    checked = [_relative(root, name) for name in args.checked or []]
    if args.write:
        write(root)
    if checked:
        mark_checked(root, checked)
    submodules = _submodules(root)
    names = [name for name in fingerprint._list_files(root)
             if matches_any(name, list(DOCS)) and not name.startswith("agent/") and (root / name).is_file()
             and not any(name.startswith(module + "/") for module in submodules)]
    texts = {name: (root / name).read_text(encoding="utf-8", errors="replace") for name in names}
    found = duties(root, date.today()) + problems(root, texts)
    maps = _with_maps(root)
    for name in maps:
        text = _read(root / name)
        missing, gone = map_differences(root, text)
        # In a row that also names something else, only a person can say what the text is about.
        rows = [row for line in text[slice(*(_map(text) or (0, 0)))].splitlines() if (row := _row(line))]
        partly = {item for row in rows if not set(row) <= set(gone) for item in row if item in gone}
        wrong = missing + [item for item in gone if item not in partly]
        if wrong:
            found.append(f"{name}: the map is out of step ({', '.join(wrong[:5])}); run `cli.py docs --write`")
        found += [f"{name}: a row of the map names {item}, which does not exist; correct that row"
                  for item in sorted(partly)]
    if ARCHITECTURE in texts and ARCHITECTURE not in maps:
        text = _blank(_COMMENT, texts[ARCHITECTURE])
        found += [f"{ARCHITECTURE}: does not mention the new folder {folder}/"
                  for folder in new_folders(root, registry.load(root).settings.base_ref)
                  if not re.search(rf"(?<![\w/-]){re.escape(folder)}(?![\w-])", text)]
    for note in notes(root, date.today()):
        print(f"note: {note}")
    for item in found:
        print(f"OUTDATED: {item}")
    if not found:
        print(f"docs: {len(names)} files match the repository")
    return EXIT_FAILED if found else EXIT_OK
