"""Store evidence records and report whether they still apply."""

from __future__ import annotations

import json
import os
from datetime import date
from pathlib import Path
from typing import Any

import fingerprint
import registry
from util import (
    EXIT_FAILED, EXIT_OK, STATE_DIR, ArgumentParser, HarnessError, command, matches_any, one_line,
    repo_root, state_dir,
)

SCHEMA = 1
TIERS = ("fast", "full")
NONE_APPLIED = "no checks applied to the changed files"
MAX_NOTES = 10


# --- storage ---------------------------------------------------------------


def _file(root: Path, tier: str) -> Path:
    return Path(root) / STATE_DIR / "evidence" / f"latest-{tier}.json"


def save(root: Path, record: dict[str, Any]) -> Path:
    state_dir(root)
    path = _file(root, record["tier"])
    temporary = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, path)  # a reader never sees half a record
    except OSError as exc:
        raise HarnessError(f"cannot write {path}: {exc}") from exc
    return path


def discard(root: Path, tier: str) -> None:
    path = _file(root, tier)
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        raise HarnessError(f"cannot replace {path}: {exc}") from exc


def try_writing(root: Path) -> None:
    """Raise if records cannot be stored, before the checks spend their time."""
    path = _file(root, "try").with_suffix(f".{os.getpid()}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"")
        path.unlink()
    except OSError as exc:
        raise HarnessError(f"cannot write {path.parent}: {exc}") from exc


def load_latest(root: Path, tier: str) -> dict[str, Any] | None:
    """The latest record of a tier, or None if there is no usable one."""
    try:
        record = json.loads(_file(root, tier).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    usable = (
        isinstance(record, dict)
        and record.get("schema") == SCHEMA
        and record.get("tier") == tier
        and isinstance(record.get("tree"), str)
        and isinstance(record.get("overall"), str)
        and isinstance(record.get("results"), list)
        and all(isinstance(r, dict) and "name" in r and "status" in r and isinstance(r.get("proof", ""), str)
                for r in record["results"])
    )
    return record if usable else None


# --- reporting -------------------------------------------------------------


def none_applied(record: dict[str, Any]) -> bool:
    """A pass in which path filters skipped every check."""
    results = record["results"]
    return record["overall"] == "pass" and all(r["status"] == "skip" for r in results)


def unresolved_base(record: dict[str, Any]) -> str:
    return (f"base_ref {record.get('base_ref')} was not found, or shares no history with HEAD, so "
            "committed changes may not have been compared. Fetch it or correct settings.base_ref")


def local_base(record: dict[str, Any]) -> str:
    return (f"base_ref {record.get('base_ref')} can be moved by anyone in this clone. Changes since "
            f"{' and '.join(record.get('bases') or ['no commit'])} were compared, which includes the last "
            "commit known here to be good. A branch on a server, such as origin/main, is a firmer base")


def valid_through(root: Path, settings: registry.Settings) -> str | None:
    """Last local day before any approval or document review can change status."""
    import tamper

    today = date.today()
    entries, _ = tamper.load_allowances(root, today)
    deadlines = [entry["expires"] for entry in entries if "expires" in entry]
    if settings.required_docs and settings.docs_max_age_days:
        import docs

        deadline = docs.next_deadline(root, settings, today)
        if deadline:
            deadlines.append(deadline)
    return min(deadlines).isoformat() if deadlines else None


def expired(deadline: str | None) -> bool:
    if deadline is None:
        return False
    try:
        return date.today() > date.fromisoformat(deadline)
    except (ValueError, TypeError):
        return True


def freshness(root: Path, record: dict[str, Any] | None) -> str:
    """ "fresh", "stale" or "missing"."""
    if record is None:
        return "missing"
    return _freshness(root, record, fingerprint.tree_hash(root))


def _freshness(root: Path, record: dict[str, Any] | None, tree: str) -> str:
    if record is None:
        return "missing"
    if record["tree"] != tree or expired(record.get("valid_through")):
        return "stale"
    # `tamper` and path filters compare with these. To have compared with more is fine.
    base_ref = registry.load(root).settings.base_ref
    now = fingerprint.comparison_bases(root, base_ref, record.get("tier", "fast"))
    if not fingerprint.has_uncommitted_changes(root):
        # Nothing differs from HEAD, for example after committing what was checked.
        now = [base for base in now if base != fingerprint.head_commit(root)]
    if not now:
        return "fresh"
    return "fresh" if set(now) <= set(record.get("bases") or []) else "stale"


def _collect(root: Path) -> dict[str, tuple[dict[str, Any] | None, str]]:
    tree = fingerprint.tree_hash(root)
    records = {tier: load_latest(root, tier) for tier in TIERS}
    return {tier: (record, _freshness(root, record, tree)) for tier, record in records.items()}


def render_markdown(root: Path) -> str:
    """The evidence section of a pull request."""
    return _render(Path(root), _collect(Path(root)))


def _render(root: Path, collected: dict[str, tuple[dict[str, Any] | None, str]]) -> str:
    lines = ["## Evidence", ""]
    gaps: list[str] = []
    head = fingerprint.head_commit(root)
    for tier, (record, state) in collected.items():
        if record is None:
            lines += [f"### {tier} tier: MISSING", "", "No usable record.", ""]
            gaps.append(f"{tier} tier: never run here")
            continue
        # Every line that shows a result carries this mark, so that no line
        # can be quoted alone as if it described the current code.
        mark = "STALE " if state == "stale" else ""
        commit = record.get("head")
        lines += [
            f"### {tier} tier: {mark}{record['overall']}"
            + (f" ({NONE_APPLIED})" if none_applied(record) else ""),
            "",
            f"- Freshness: {state.upper() if mark else state}",
            f"- Commit: {commit or 'none'}"
            + (f" (HEAD is now {head or 'none'})" if commit != head else ""),
            f"- Started: {record.get('started', 'unknown')}",
        ]
        if expired(record.get("valid_through")):
            gaps.append(f"{tier} tier: STALE, an allowance or document review was valid through "
                        f"{record['valid_through']}. Run the tier again")
        elif mark:
            gaps.append(f"{tier} tier: STALE, the code or the commit it is compared with changed after this run")
        if record["overall"] != "pass":
            gaps.append(f"{tier} tier: overall is {record['overall']}")
        if record.get("tree_stable") is not True:
            names = record.get("touched_files") or []
            gaps.append(f"{tier} tier: files changed while the checks ran{names and ': ' + _some(names) or ''}")
        ran = 0
        for r in record["results"]:
            status = r["status"]
            ran += status != "skip"
            optional = "" if r.get("blocking", True) else " (non-blocking)"
            lines.append(f"- `{r['name']}`: {mark}{status}{optional}")
            if r.get("proof"):
                proof = one_line(r["proof"], code=True)
                lines[-1] += f" — `{proof}`"
                if not proof.startswith("proved:"):
                    gaps.append(f"{tier} tier: {mark}`{proof}`")
            if status != "pass":
                reason = f" - {r.get('output_tail')}" if status == "skip" else ""
                gaps.append(f"{tier} tier: `{r['name']}`: {status}{optional}{reason}")
        if not record["results"]:
            gaps.append(f"{tier} tier: no checks are enabled")
        elif not ran:
            gaps.append(f"{tier} tier: no check ran"
                        + (f": {NONE_APPLIED}" if none_applied(record) else ""))
        if record.get("base_ref_resolved") is False:
            gaps.append(f"{tier} tier: {unresolved_base(record)}")
        if record.get("base_ref_local"):
            gaps.append(f"{tier} tier: {local_base(record)}")
        lines.append("")
    if fingerprint.has_uncommitted_changes(root):
        gaps.append("the working tree has uncommitted changes, so no commit matches it exactly")
    hidden = fingerprint.hidden_files(root)
    if hidden:
        gaps.append("git is told to hide changes to these files (skip-worktree or "
                    f"assume-unchanged), so commits may lack them: {_some(hidden)}")
    links = fingerprint.unhashed_links(root)
    if links:
        gaps.append("these links lead to folders that are too large or unreadable, so changes "
                    f"there go unnoticed: {_some(links)}")
    by_date = fingerprint.links_by_date(root)
    if by_date:
        gaps.append("these links lead to large folders, where changes are noticed by date and size "
                    f"only: {_some(by_date)}")
    partly = fingerprint.partly_hashed_links(root)
    if partly:
        gaps.append("git ignores some files in the folders behind these links, so changes to those "
                    f"go unnoticed: {_some(partly)}")
    sparse = fingerprint.sparse_files(root)
    if sparse:
        globs = registry.load(root).settings.test_globs
        missing = [path for path in sparse if matches_any(path, globs)]
        if missing:
            gaps.append("these tests are not on disk, because this is a sparse checkout: "
                        f"{_some(missing)}")
    # Even after expiry, the old comparison can be the only record of the
    # tests an approval covered (the local base may have advanced on a pass).
    bases = [base for record, state in collected.values()
             if record and (state == "fresh" or expired(record.get("valid_through")))
             for base in record.get("bases") or []]
    gaps += _review_notes(root, list(dict.fromkeys(bases)))
    lines += ["### Not verified", ""]
    lines += [f"- {one_line(gap)}" for gap in gaps] or ["- Nothing outstanding in the recorded tiers."]
    return "\n".join(lines) + "\n"


def _some(paths: list[str]) -> str:
    more = f" and {len(paths) - MAX_NOTES} more" if len(paths) > MAX_NOTES else ""
    return ", ".join(f"`{one_line(path, code=True)}`" for path in paths[:MAX_NOTES]) + more


def _review_notes(root: Path, bases: list[str]) -> list[str]:
    """Changes that fail `tamper` or need a reviewer."""
    try:
        import tamper

        notes = tamper.review_notes(root, bases, date.today())
    except (HarnessError, OSError, ImportError) as exc:
        return [f"changes to tests and test settings could not be listed: {exc}"]
    more = [f"... and {len(notes) - MAX_NOTES} more, see `tamper --json`"] if len(notes) > MAX_NOTES else []
    return [f"for the reviewer: {note}" for note in notes[:MAX_NOTES]] + more


@command
def main(argv: list[str]) -> int:
    parser = ArgumentParser(prog="evidence", description="Print the evidence section.")
    parser.add_argument("--format", choices=("md", "json"), default="md")
    args = parser.parse_args(argv)
    root = repo_root()
    collected = _collect(root)
    if args.format == "json":
        data: dict[str, Any] = {tier: record for tier, (record, _) in collected.items()}
        data["freshness"] = {tier: state for tier, (_, state) in collected.items()}
        print(json.dumps(data, indent=2))
    else:
        print(_render(root, collected), end="")
    record, state = collected["fast"]
    good = record is not None and state == "fresh" and record["overall"] == "pass"
    return EXIT_OK if good else EXIT_FAILED
