"""Load and validate agent/checks.toml.

Validation is strict: a typo in a key must be an error, because a silently
ignored key is a check that does not do what its author believes.
"""

from __future__ import annotations

import math
import re
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

from util import REGISTRY_PATH, HarnessError

SUPPORTED_VERSION = 1
PACKS_DIR = "agent/packs"
# A pack may only add to lists. Everything else is for the project to decide.
PACK_SETTINGS = ("protected_paths", "test_globs", "fingerprint_exclude")
TIERS = ("fast", "full")
_NAME = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")


@dataclass
class Settings:
    max_hook_rounds: int = 3
    fast_timeout_seconds: float = 120
    check_timeout_seconds: float = 600
    base_ref: str = "origin/main"
    protected_paths: list[str] = field(
        default_factory=lambda: [
            "agent/", ".claude/", ".codex/", ".agents/", ".github/workflows/", "sgconfig.yml", "mise.toml",
        ]
    )
    test_globs: list[str] = field(
        default_factory=lambda: [
            "tests/**", "**/*_test.*", "**/test_*.py", "**/*.test.*", "**/*.spec.*",
        ]
    )
    fingerprint_exclude: list[str] = field(default_factory=list)
    required_docs: list[str] = field(default_factory=list)
    docs_max_age_days: int = 90   # 0: never overdue
    docs_follow: list[str] = field(default_factory=list)  # "glob -> document"
    worktree_setup: str = ""  # run in a new worktree, for example "npm ci"
    hook_failure: str = "block"  # what a broken hook does: "block" (bounded) or "allow"
    test_definitions: list[str] = field(default_factory=list)    # regexes; one group: the name
    assertion_patterns: list[str] = field(default_factory=list)  # regexes of own assertions
    test_command: str = ""  # for `prove`; {files} stands for the changed test files
    acceptance_paths: list[str] = field(default_factory=list)    # tests people own; protected
    approvers: list[str] = field(default_factory=list)  # GitHub logins that may approve rule changes


@dataclass
class Check:
    name: str
    tier: str
    run: str | list[str]
    fix: str = ""
    blocking: bool = True
    enabled: bool = True
    paths: list[str] = field(default_factory=list)
    timeout_seconds: float | None = None  # None: settings.check_timeout_seconds
    # Tracked files that it writes again with the same content, such as generated code.
    rewrites: list[str] = field(default_factory=list)


@dataclass
class Registry:
    settings: Settings
    checks: list[Check]
    packs: list[str] = field(default_factory=list)

    def for_tier(self, tier: str) -> list[Check]:
        """Enabled checks: "fast" is fast only; "full" is fast, then full."""
        if tier not in TIERS:
            raise HarnessError(f"unknown tier {tier!r} (expected one of: {', '.join(TIERS)})")
        wanted = ("fast",) if tier == "fast" else TIERS
        return [c for t in wanted for c in self.checks if c.enabled and c.tier == t]


def load(root: Path) -> Registry:
    """The project's registry with its packs added."""
    reg = load_file(Path(root) / REGISTRY_PATH)
    for name in reg.packs:
        _add_pack(reg, Path(root) / PACKS_DIR, name)
    settings = reg.settings
    settings.protected_paths = list(dict.fromkeys(settings.protected_paths + settings.acceptance_paths))
    return reg


def _add_pack(reg: Registry, folder: Path, name: str) -> None:
    path = folder / name / "pack.toml"
    if not path.is_file():
        known = ", ".join(sorted(p.parent.name for p in folder.glob("*/pack.toml"))) or "none"
        raise HarnessError(f"{REGISTRY_PATH}: packs: unknown pack {name!r} (available: {known})")
    pack = load_file(path)
    if pack.packs:
        raise HarnessError(f"{path}: a pack cannot use other packs")
    given = tomllib.loads(path.read_text(encoding="utf-8-sig")).get("settings", {})
    _reject_unknown(given, set(PACK_SETTINGS), f"{path}: [settings]")
    for key in given:
        setattr(reg.settings, key, list(dict.fromkeys(getattr(reg.settings, key) + given[key])))
    # The project may replace a check of a pack, for example to change its timeout.
    taken = {check.name for check in reg.checks}
    reg.checks += [check for check in pack.checks if check.name not in taken]


def load_file(path: Path) -> Registry:
    """Load any registry file; presets use the same format."""
    try:
        # utf-8-sig: some Windows editors save a byte order mark.
        text = Path(path).read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise HarnessError(f"cannot read {path}: {exc}") from exc
    return parse(text, str(path))


def parse(text: str, source: str = REGISTRY_PATH) -> Registry:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise HarnessError(f"{source}: not valid TOML: {exc}") from exc

    _reject_unknown(data, {"version", "packs", "settings", "check"}, source)
    version = data.get("version", SUPPORTED_VERSION)
    if type(version) is not int or version != SUPPORTED_VERSION:
        raise HarnessError(f"{source}: version must be {SUPPORTED_VERSION}, got {version!r}")

    packs = data.get("packs", [])
    if not isinstance(packs, list) or not all(isinstance(p, str) and _NAME.fullmatch(p) for p in packs):
        raise HarnessError(f"{source}: packs: must be a list of names, for example [\"tla\"]")

    settings = _parse_settings(data.get("settings", {}), f"{source}: [settings]")

    tables = data.get("check", [])
    if not isinstance(tables, list) or not all(isinstance(t, dict) for t in tables):
        raise HarnessError(f"{source}: check must be written as [[check]] tables")
    checks: list[Check] = []
    seen: set[str] = set()
    for number, table in enumerate(tables, start=1):
        check = _parse_check(table, number, source)
        if check.name in seen:
            raise HarnessError(f"{source}: check '{check.name}': name: duplicate name")
        seen.add(check.name)
        checks.append(check)
    return Registry(settings, checks, list(dict.fromkeys(packs)))


def _parse_settings(table: Any, where: str) -> Settings:
    if not isinstance(table, dict):
        raise HarnessError(f"{where} must be a table")
    _reject_unknown(table, {f.name for f in fields(Settings)}, where)
    settings = Settings()
    for key, value in table.items():
        spot = f"{where}: {key}"
        if key in ("max_hook_rounds", "docs_max_age_days"):
            if type(value) is not int or value < 0:
                raise HarnessError(f"{spot}: must be a whole number, 0 or more")
        elif key.endswith("_seconds"):
            _seconds(value, spot)
        elif key == "docs_follow":
            if not isinstance(value, list) or not all(isinstance(v, str) and v.count(" -> ") == 1 for v in value):
                raise HarnessError(f"{spot}: must be a list of 'glob -> document'")
            _globs([part.strip() for v in value for part in v.split(" -> ")], spot)
        elif key == "hook_failure":
            if value not in ("block", "allow"):
                raise HarnessError(f"{spot}: must be \"block\" or \"allow\"")
        elif key in ("test_definitions", "assertion_patterns"):
            _regexes(value, spot, groups=1 if key == "test_definitions" else None)
        elif key == "approvers":
            if not isinstance(value, list) or not all(
                    isinstance(v, str) and re.fullmatch(r"[A-Za-z0-9](?:[-_]?[A-Za-z0-9])*", v) for v in value):
                raise HarnessError(f"{spot}: must be a list of GitHub logins, without '@'")
        elif key in ("worktree_setup", "test_command"):
            if not isinstance(value, str):
                raise HarnessError(f"{spot}: must be a command as a string")
        elif key == "base_ref":
            _text(value, spot)
            if value.startswith("-"):
                raise HarnessError(f"{spot}: must not start with '-'")
        else:
            _globs(value, spot)
        setattr(settings, key, value)
    return settings


def _parse_check(table: dict[str, Any], number: int, source: str) -> Check:
    name = table.get("name")
    where = f"{source}: check '{name}'" if isinstance(name, str) else f"{source}: check #{number}"
    _reject_unknown(table, {f.name for f in fields(Check)}, where)
    for key in ("name", "tier", "run"):
        if key not in table:
            raise HarnessError(f"{where}: {key}: missing")

    if not isinstance(name, str) or not _NAME.fullmatch(name):
        raise HarnessError(f"{where}: name: must be kebab-case, for example 'unit-tests'")
    if table["tier"] not in TIERS:
        raise HarnessError(
            f"{where}: tier: unknown tier {table['tier']!r} (expected one of: {', '.join(TIERS)})"
        )
    run = table["run"]
    if isinstance(run, list):
        if not run or not all(isinstance(a, str) for a in run) or not run[0].strip():
            raise HarnessError(f"{where}: run: must be a non-empty list of strings")
    elif not isinstance(run, str) or not run.strip():
        raise HarnessError(f"{where}: run: must be a non-empty string or list of strings")
    if not isinstance(table.get("fix", ""), str):
        raise HarnessError(f"{where}: fix: must be a string")
    for key in ("blocking", "enabled"):
        if not isinstance(table.get(key, True), bool):
            raise HarnessError(f"{where}: {key}: must be true or false")
    for key in ("paths", "rewrites"):
        _globs(table.get(key, []), f"{where}: {key}")
    if "timeout_seconds" in table:
        _seconds(table["timeout_seconds"], f"{where}: timeout_seconds")
    return Check(**table)


def _reject_unknown(table: dict[str, Any], known: set[str], where: str) -> None:
    unknown = sorted(set(table) - known)
    if unknown:
        raise HarnessError(
            f"{where}: unknown key: {', '.join(unknown)} (known keys: {', '.join(sorted(known))})"
        )


def _text(value: Any, spot: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise HarnessError(f"{spot}: must be a non-empty string")


def _seconds(value: Any, spot: str) -> None:
    # bool is an int in Python, and TOML allows inf and nan.
    if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
        raise HarnessError(f"{spot}: must be a positive number of seconds")


def _regexes(value: Any, spot: str, groups: int | None) -> None:
    if not isinstance(value, list):
        raise HarnessError(f"{spot}: must be a list of strings")
    for item in value:
        _text(item, spot)
        try:
            found = re.compile(item)
        except re.error as exc:
            raise HarnessError(f"{spot}: {item!r}: not a regular expression: {exc}") from exc
        if groups is not None and found.groups != groups:
            raise HarnessError(f"{spot}: {item!r}: needs exactly {groups} group, for the name of the test")
        if found.match("") is not None:
            raise HarnessError(f"{spot}: {item!r}: matches empty text")


def _globs(value: Any, spot: str) -> None:
    if not isinstance(value, list):
        raise HarnessError(f"{spot}: must be a list of strings")
    for item in value:
        _text(item, spot)
        # These could never match a relative posix path, so the check would
        # be skipped for ever without anyone noticing.
        if "\\" in item or item.startswith(("/", "./")):
            raise HarnessError(
                f"{spot}: {item!r}: use forward slashes, relative to the repository root, "
                "without a leading '/' or './'"
            )
        parts = item.removesuffix("/").split("/")
        if item != item.strip() or not {"", ".", ".."}.isdisjoint(parts):
            raise HarnessError(
                f"{spot}: {item!r}: matches nothing. Leave out spaces at the ends and empty, '.' and "
                "'..' parts. Write '**' for every file and 'src/**' for all of a folder"
            )
        if any("**" in part and part != "**" for part in parts):
            raise HarnessError(
                f"{spot}: {item!r}: '**' must stand alone between slashes, or it means the same as '*' "
                "and misses files in subfolders. Write 'src/**/*.py' instead of 'src/**.py'"
            )
        if item.startswith("!") or "{" in item or "}" in item:
            raise HarnessError(
                f"{spot}: {item!r}: '{{a,b}}' and a leading '!' are not supported. Write one "
                "pattern for each case, and '?' for a brace in a file name"
            )
