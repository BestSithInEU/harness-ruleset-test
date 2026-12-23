"""Hook logic shared by all agents: stop gate, protected paths, shell guard, session note.

Two promises matter more than anything else here:

* the process always exits 0 and speaks only through JSON on stdout;
* a bug in the harness costs the agent one round or a refused edit, never an endless
  loop. An unexpected exception refuses an edit, and sends a stop back once per turn;
  then the work is released as UNVERIFIED. `hook_failure = "allow"` turns that off.
  Shell commands always go ahead: the agent needs them to find out what is wrong.

`hook.sh` starts this file, and gives the same answers if no Python does.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import ntpath
import os
import posixpath
import re
import signal
import sys
import threading
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path, PurePath, PureWindowsPath

import adapters

EVENTS = ("stop", "pretool", "shell-before", "shell-after", "session-start")
CLI = "uv run --no-cache --no-project --python 3.13 agent/kit/cli.py"
CHECK_COMMAND = f"{CLI} check --tier fast"

# The repository this file belongs to. The session's `cwd` is not used to find
# it: an agent chooses its own cwd, and could point it at another registry.
ROOT = Path(__file__).resolve().parents[2]
# Always refused, whatever settings.protected_paths says. The rest of
# .agent-state/ stays open: agents keep their task notes there.
BUILT_IN_PROTECTED = [".agent-state/evidence/", ".agent-state/hook/"]

KNOWN = "known worktrees"  # beside the paths in what the shell guard keeps for a command
MAX_REASON_CHARS = 1500
MAX_FIX_CHARS = 200
MAX_TAIL_LINES = 12
MAX_CONTEXT_CHARS = 600
# Where the hooks and their time limits are written down, and the limits as shipped.
HOOK_FILES = {"claude": ".claude/settings.json", "codex": ".codex/hooks.json"}
HOOK_SECONDS = {"stop": 300}
OTHER_HOOK_SECONDS = 30

# Kit modules are imported inside functions, so that a broken module is caught
# by the handler in main() instead of crashing at import time.


def main(argv: list[str]) -> int:
    event, agent = _parse_args(argv)
    if event is None or agent is None:
        adapters.warn(
            f"usage: hook {{{'|'.join(EVENTS)}}} --agent {{{'|'.join(adapters.AGENTS)}}}; "
            f"got {argv!r}. Allowing."
        )
        return 0

    call = _Call(agent, event)
    call.start_clock()
    try:
        call.data = adapters.parse_input(agent, adapters.read_stdin())
        # Nothing but the final reply may reach stdout.
        with contextlib.redirect_stdout(sys.stderr):
            action, text = _HANDLERS[event](call.data)
        return call.answer(action, text)
    except (Exception, SystemExit) as exc:
        return call.fail(f"{type(exc).__name__}: {str(exc)[:300]}")
    finally:
        call.clock.cancel()


class _Call:
    """One hook call, which gives one answer: the result, or in time the clock's.

    When a hook takes too long, the agent stops it and goes on without checks."""

    def __init__(self, agent: str, event: str) -> None:
        self.agent, self.event = agent, event
        self.data = adapters.HookInput()
        self.lock = threading.Lock()
        self.answered = False
        self.stdout = sys.stdout  # sys.stdout is another while the hook works, also for the clock

    def start_clock(self) -> None:
        self.clock = threading.Timer(_time_limit(self.agent, self.event), self._expire)
        self.clock.daemon = True
        self.clock.start()

    def answer(self, action: str, text: str) -> int:
        with self.lock, contextlib.redirect_stdout(self.stdout):
            if self.answered:
                return 0
            self.answered = True
            if action == "block":
                return adapters.emit_block(self.agent, "stop" if self.event == "stop" else "pretool", text)
            if action == "context":
                return adapters.emit_context(self.agent, text)
            if action == "note":  # about a command that has run
                return adapters.emit_context(self.agent, text, self.data.hook_event or "PostToolUse", text)
            return adapters.emit_allow(self.agent, text or None)

    def fail(self, problem: str) -> int:
        """Something broke that is not about the agent's work."""
        if self.answered:
            return 0
        data, block = self.data, False
        if _failure_blocks():
            # Edits: only what would write. Stops: only if the agent says that it was
            # not sent back in this turn already, or there would be no end to it.
            block = bool(data.file_paths) if self.event == "pretool" else (
                self.event == "stop" and data.continuation_known and not data.continuation)
        if block and self.event == "pretool":
            text = (f"The edit guard hit an internal error, so this edit was refused: {problem}\n"
                    "Try once more. If it goes on, stop and tell the user: a person has to repair the harness.")
        elif block:
            text = (f"The stop hook hit an internal error, so this work was not checked: {problem}\n"
                    f"Run: {CHECK_COMMAND}\n"
                    "Repair what you can. If the cause is a harness file, leave it, and finish by saying "
                    "that this work is UNVERIFIED and why.")
        else:
            text = f"{self.event} hook hit an internal error and allowed the action UNVERIFIED: {problem}"
        if self.event in ("stop", "pretool") and not block:
            with contextlib.suppress(Exception, SystemExit):  # best effort; the warning is still given
                _write_marker(ROOT, data.session_id, text)
        if self.event == "stop":
            with contextlib.suppress(Exception, SystemExit):
                _set_unverified(data.session_id, [ROOT], [])
        try:
            return self.answer("block" if block else "allow", text)
        except Exception:
            return 0

    def _expire(self) -> None:
        if self.answered:  # just in time
            return
        self.fail("it took too long, and the agent would have gone on without an answer")
        # The answer is out. Stop a check that still runs; cli.py turns the signal into
        # an exception. Then end, whatever happens.
        main_id = threading.main_thread().ident
        if main_id is not None and hasattr(signal, "pthread_kill") and callable(signal.getsignal(signal.SIGTERM)):
            signal.pthread_kill(main_id, signal.SIGTERM)
            threading.main_thread().join(5)
        os._exit(0)


def _failure_blocks() -> bool:
    """settings.hook_failure, read without the registry, which may be what is broken."""
    try:
        text = (ROOT / "agent" / "checks.toml").read_text(encoding="utf-8-sig")
    except (OSError, ValueError):
        return True
    return re.search(r"""(?m)^\s*hook_failure\s*=\s*["']allow["']""", text) is None


def _time_limit(agent: str, event: str) -> float:
    """Seconds until the clock answers: a little before the agent stops the hook."""
    limits = []
    with contextlib.suppress(OSError, ValueError, AttributeError, TypeError, RecursionError):
        config = json.loads((ROOT / HOOK_FILES[agent]).read_text(encoding="utf-8-sig"))
        limits = [hook["timeout"] for groups in config["hooks"].values() for group in groups for hook in group["hooks"]
                  if re.search(rf"cli\.py\W+hook\s+{event}\b", str(hook.get("command")))
                  and type(hook.get("timeout")) in (int, float) and hook["timeout"] > 0]
    limit = min(limits, default=HOOK_SECONDS.get(event, OTHER_HOOK_SECONDS))
    return max(limit - min(10, limit * 0.2), 0.5)


def _parse_args(argv: list[str]) -> tuple[str | None, str | None]:
    """Parsed by hand: argparse exits 2 on a mistake, which means "block"."""
    if len(argv) == 3 and argv[1] == "--agent":
        event, agent = argv[0], argv[2]
    elif len(argv) == 2 and argv[1].startswith("--agent="):
        event, agent = argv[0], argv[1].partition("=")[2]
    else:
        return None, None
    return (event if event in EVENTS else None,
            agent if agent in adapters.AGENTS else None)


# --- stop -------------------------------------------------------------------


def _stop(data: adapters.HookInput) -> tuple[str, str]:
    """Check each worktree that this session worked in. The budget and the number of
    rounds are for all of them together."""
    import registry

    settings = registry.load(ROOT).settings
    end = time.monotonic() + settings.fast_timeout_seconds
    counter = _counter_path(ROOT, data.session_id)
    # A false flag means a new user turn. A missing flag does not: resetting on
    # it would let the hook block for ever.
    if data.continuation_known and not data.continuation:
        counter.unlink(missing_ok=True)

    places, messages, lost, here = _workplaces(data, stopping=True)
    if not places:
        _write_marker(ROOT, data.session_id, "\n".join(messages))
    failing: list[tuple[Path, dict]] = []
    passed: list[Path] = []
    for root in places:
        budget = max(end - time.monotonic(), 0)
        try:
            message, record = _judge(root, data, budget)
        except Exception as exc:
            if len(places) == 1:
                raise
            message, record = f"{str(exc)[:300]}. This work is UNVERIFIED.", None
            with contextlib.suppress(OSError):
                _write_marker(root, data.session_id, message)
            _set_unverified(data.session_id, [root], [])
        if record:
            # Without its share of the time, a skipped check says nothing about these files.
            unfair = budget < 0.9 * settings.fast_timeout_seconds and not _failures(record) and _budget_skips(record)
            failing.append((root, {**record, "had_no_time": bool(unfair)}))
        elif message:
            messages.append(_named(root, message, here))
        else:
            passed.append(root)
            _forget_workplace(data.session_id, root)
    if passed:
        _set_unverified(data.session_id, [], passed)
    changed, notes = _changed_rules(data, [*passed, *(root for root, _ in failing)])
    messages += notes
    blocks = _read_blocks(counter)
    released = blocks >= settings.max_hook_rounds
    # Said once in a turn; the agent may be right to leave the files alone. Without the
    # flag there is no telling whether it was said.
    ask_about_rules = bool(changed) and not released and data.continuation_known and not data.continuation
    if (released or not failing) and not ask_about_rules:
        if changed or notes:
            messages += _accept_rules(data, changed)  # people read it now
        for root in lost:  # the message is given now
            _forget_workplace(data.session_id, root)
        if failing:
            messages += [_named(root, _release(root, data, record, blocks), here) for root, record in failing]
        else:
            counter.unlink(missing_ok=True)
        return "allow", "\n".join(messages)

    texts = []
    if ask_about_rules:
        texts.append(_rules_text(changed) + "\nThis is said once. Finish when you have looked at it.")
    if failing and not released:
        # Written before the block is sent: if the count cannot be stored, this
        # raises, and `fail` sends the agent back once instead of without a limit.
        counter.write_text(
            json.dumps({"blocks": blocks + 1, "last_tree": failing[0][1].get("tree")}),
            encoding="utf-8")
        root, record = failing[0]
        text = _named(root, _block_reason(record, blocks + 1, settings.max_hook_rounds), here)
        for root, record in failing[1:]:
            names = ", ".join(_problem_names(record)) or record["overall"]
            text += f"\nAlso not passing in {root}: {names[:200]}"
        texts.insert(0, text)
    if messages:
        texts.append(_clip("\n".join(messages), 600))
    return "block", "\n".join(texts)


def _named(root: Path, text: str, here: Path | None) -> str:
    """`text` with its place. Only the folder with the hook files goes without, and only
    while the agent is there: elsewhere the same command would check something else."""
    if root == ROOT and here in (None, ROOT):
        return text
    place = "the folder where this session started" if root == ROOT else "the worktree"
    return f"In {place} {root}:\n{text.replace('Run: ', 'Run there: ', 1)}"


def _release(root: Path, data: adapters.HookInput, record: dict, blocks: int) -> str:
    names = ", ".join(_problem_names(record)) or record["overall"]
    if record["had_no_time"]:
        message = (f"work is UNVERIFIED: checks in another folder used up the time, so these did not "
                   f"run ({names[:300]}). They run at the next stop.")
        _write_marker(root, data.session_id, message, record.get("tree"))
        _set_unverified(data.session_id, [root], [])
    else:
        message = (f"work is UNVERIFIED: fast checks still not passing after {blocks} "
                   f"rounds ({names[:300]}). A human must look.")
        _record_release(root, data.session_id, record, message)
    return message


def _record_release(root: Path, session_id: str, record: dict, message: str) -> None:
    """Remember both the session that may not push and the tree that need not be checked again."""
    _write_marker(root, session_id, message, record.get("tree"))
    _set_unverified(session_id, [root], [])
    released = {"tree": record.get("tree"), "bases": record.get("bases"), "message": message}
    if record.get("valid_through"):
        released["valid_through"] = record["valid_through"]
    _released_path(root).write_text(json.dumps(released), encoding="utf-8")


def _workplaces(
    data: adapters.HookInput, *, stopping: bool = False,
) -> tuple[list[Path], list[str], list[Path], Path | None]:
    """Where this session edited files since they last passed, and where it is now;
    messages about places that cannot be checked; those that are not there any more;
    and where the agent is.

    The hook files stay those of the folder the session started in, while Claude moves
    to a worktree. Not only `cwd` counts: the agent chooses it."""
    import fingerprint

    # Git goes on listing a worktree whose folder was deleted without it.
    depth = _depth_in_repository(ROOT)
    known = [root for root in fingerprint.worktrees(ROOT, with_harness=False)
             if root == ROOT or [root, *root.parents][depth].is_dir()]
    if stopping and len(known) > 1 and _shell_state(data.session_id).is_file():
        # An interrupted command has no after hook. A background one may write after it.
        with _watch(data.session_id, _configured_protection(ROOT)[0]) as watch:
            for root in watch.pending_changes(known):
                _note_workplace(data.session_id, root)
    edited = _read_workplaces(data.session_id)
    places = [root for root in known if str(root) in edited]
    lost = [Path(name) for name in sorted(set(edited) - {str(root) for root in known} - {str(ROOT)})]
    messages = [f"The worktree {root} was moved or removed. What was edited there was not checked again."
                for root in lost]
    here = _worktree_of(ROOT / data.cwd, known) if data.cwd else None
    if here is not None and here not in places:
        places.append(here)
    bare = [root for root in places if root != ROOT and not (root / "agent" / "checks.toml").is_file()]
    messages += [f"The worktree {root} has no agent/ folder, so nothing was checked there. "
                 "This work is UNVERIFIED." for root in bare]
    # Without any place known, the one with the hook files. Not if there is another: what
    # is in this one may be the unfinished work of someone else.
    return [root for root in places if root not in bare] or ([] if bare else [ROOT]), messages, lost, here


def _depth_in_repository(root: Path) -> int:
    """How many folders below the top of the repository the harness is."""
    return next((n for n, folder in enumerate([root, *root.parents]) if (folder / ".git").exists()), 0)


def _worktree_of(path: Path, known: list[Path]) -> Path | None:
    """The innermost worktree that holds `path`. The usual ones are inside the main one."""
    try:
        path = Path(os.path.realpath(path))
    except (OSError, ValueError):  # not a usable path, for example with a null byte
        return None
    inside = [root for root in known if _below(path, Path(os.path.realpath(root))) is not None]
    return max(inside, key=lambda root: len(root.parts), default=None)


# One small file for each worktree: hooks of edits that run side by side then cannot
# undo what the other one noted.


def _workplaces_folder(session_id: str) -> Path:
    return _hook_dir(ROOT) / f"{_safe_name(session_id)}.places"


def _workplace_file(session_id: str, root: Path) -> Path:
    digest = hashlib.sha256(str(root).encode("utf-8", "surrogateescape")).hexdigest()[:16]
    return _workplaces_folder(session_id) / f"{digest}.txt"


def _read_workplaces(session_id: str) -> list[str]:
    try:
        return [path.read_text(encoding="utf-8", errors="surrogateescape")
                for path in sorted(_workplaces_folder(session_id).glob("*.txt"))]
    except OSError:
        return []


def _note_workplace(session_id: str, root: Path) -> None:
    path = _workplace_file(session_id, root)
    if not path.exists():
        path.parent.mkdir(exist_ok=True)
        temporary = path.with_suffix(f".{os.getpid()}.tmp")
        temporary.write_text(str(root), encoding="utf-8", errors="surrogateescape")
        os.replace(temporary, path)


def _forget_workplace(session_id: str, root: Path) -> None:
    _workplace_file(session_id, root).unlink(missing_ok=True)


def _judge(root: Path, data: adapters.HookInput, budget: float) -> tuple[str, dict | None]:
    """(message for people, record of a run that has to be repaired)."""
    import check
    import evidence
    import fingerprint
    import registry

    if _has_fresh_pass(root, data.session_id):
        # Perhaps the files that passed were committed since.
        fingerprint.advance_base(root, registry.load(root).settings.base_ref, ("fast",))
        return "", None

    # A person has already been told about exactly these files. Sending the
    # agent round again would cost tokens and find the same failures.
    released = _read_released(root)
    if released and evidence.freshness(root, released) == "fresh":
        message = f"{released['message']} Nothing has changed since then."
        _write_marker(root, data.session_id, message, released["tree"])
        return message, None

    record = check.run_tier(root, "fast", deadline_s=budget)
    if record["overall"] == "pass":
        return "", None
    if not record["results"]:
        # The agent cannot fix this: the registry belongs to people.
        message = ("work is UNVERIFIED: no checks are enabled in the fast tier of "
                   "agent/checks.toml. A human must look.")
        _record_release(root, data.session_id, record, message)
        return message, None
    return "", record


def _has_fresh_pass(root: Path, session_id: str) -> bool:
    import evidence

    record = evidence.load_latest(root, "fast")
    return bool(record and record.get("overall") == "pass"
                and evidence.freshness(root, record) == "fresh"
                and not _is_distrusted(root, session_id))


def _read_blocks(counter: Path) -> int:
    try:
        blocks = json.loads(counter.read_text(encoding="utf-8"))["blocks"]
        return blocks if type(blocks) is int and blocks > 0 else 0
    except FileNotFoundError:
        return 0
    except (ValueError, KeyError, TypeError):
        adapters.warn(f"ignoring damaged counter file {counter.name}")
        return 0


def _released_path(root: Path) -> Path:
    # One record for all sessions. The dot keeps it apart from session files.
    return _hook_dir(root) / "released.tree.json"


def _read_released(root: Path) -> dict | None:
    try:
        data = json.loads(_released_path(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    usable = isinstance(data, dict) and all(isinstance(data.get(k), str) for k in ("tree", "message"))
    return data if usable else None


def _failures(record: dict) -> list[dict]:
    return [result for result in record.get("results", [])
            if result.get("blocking", True)
            and result.get("status") in ("fail", "timeout", "error")]


def _budget_skips(record: dict) -> list[dict]:
    return [result for result in record.get("results", [])
            if result.get("status") == "skip"
            and "time budget" in (result.get("output_tail") or "")]


def _problem_names(record: dict) -> list[str]:
    names = [result["name"] for result in _failures(record)]
    return names or [f"{result['name']} (not run)" for result in _budget_skips(record)]


def _block_reason(record: dict, round_no: int, limit: int) -> str:
    failures = _failures(record)
    if failures:
        header = f"Checks failed (round {round_no} of {limit}). Fix these before finishing:"
    else:
        header = f"Checks did not complete (round {round_no} of {limit}):"
    footer = (f"Run: {CHECK_COMMAND}\n"
              "If you cannot fix this, stop and say what is blocked. Do not weaken or\n"
              "delete tests or checks.")

    notes = []
    if not failures:
        skipped = _budget_skips(record)
        if skipped:
            names = ", ".join(result["name"] for result in skipped)
            notes.append(f"- not run, time budget exhausted: {names[:300]}. "
                         "Run the command below, which has no time budget.")
        if record.get("tree_stable") is False:
            notes.append("- files changed while the checks ran. Wait for background "
                         "work to end, then run the command below.")
        if not notes:
            notes.append(f"- result was {record.get('overall')!r}. Run the command below.")

    room = MAX_REASON_CHARS - len(header) - len(footer) - 2
    room -= sum(len(note) + 1 for note in notes)
    items: list[str] = []
    for index, result in enumerate(failures):
        left = len(failures) - index
        more = f"- and {left} more failing"
        # An equal share of what is left; the reserve keeps `more` affordable.
        share = (room - len(more) - 1) // left
        item = _failure_item(result, max(share, 120))
        if len(item) + 1 > room - (len(more) + 1 if left > 1 else 0):
            items.append(more)
            break
        items.append(item)
        room -= len(item) + 1
    return "\n".join([header, *items, *notes, footer])


def _failure_item(result: dict, limit: int) -> str:
    status = result["status"]
    label = result["name"] if status == "fail" else f"{result['name']} ({status})"
    fix = " ".join((result.get("fix") or "no fix hint").split())
    head = _clip(f"- {label}: {fix[:MAX_FIX_CHARS]}", limit)
    room = limit - len(head)
    tail: list[str] = []
    lines = [line.rstrip() for line in (result.get("output_tail") or "").splitlines()]
    for line in reversed([line for line in lines if line][-MAX_TAIL_LINES:]):
        line = "  " + _clip(line, 200)
        if len(line) + 1 > room:
            break
        tail.insert(0, line)
        room -= len(line) + 1
    return "\n".join([head, *tail])


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:max(limit - 3, 0)] + "..."


# --- pretool ----------------------------------------------------------------


def _pretool(data: adapters.HookInput) -> tuple[str, str]:
    if not data.file_paths:
        return "allow", ""
    root = ROOT
    base = root / data.cwd if data.cwd else root
    places = _edited_worktrees(data, base)
    targets = {place: [relative for raw in data.file_paths for relative in _repo_forms(raw, place, base)]
               for place in {root, *places}}

    # First, so that a registry that does not load cannot open these.
    for paths in targets.values():
        for relative in paths:
            if is_protected(relative, BUILT_IN_PROTECTED):
                return "block", _protected_reason(relative)

    protected, warning = _configured_protection(root)
    for place, paths in targets.items():
        entries, local_warning = _protection_at(place, protected)
        warning = warning or local_warning
        for relative in paths:
            if is_protected(relative, entries):
                return "block", " ".join([_protected_reason(relative), warning]).strip()
    for place in places:
        _remember_base(place)
        _note_work(data, place)
    return "allow", warning


def _should_check(data: adapters.HookInput, place: Path) -> bool:
    # A subagent's own worktree is for its parent to judge and merge. Claude Code
    # calls it agent-<id>.
    return not (data.subagent and place != ROOT and re.search(r"/\.claude/worktrees/agent-", place.as_posix()))


def _note_work(data: adapters.HookInput, place: Path) -> None:
    if _should_check(data, place):
        with contextlib.suppress(Exception):  # no reason to hold up the work
            _note_workplace(data.session_id, place)


def _repo_forms(raw: str, place: Path, base: Path) -> list[str]:
    """`_relative_forms`, but a file in a worktree of Claude's is judged by its place in
    there: they are under .claude/worktrees/, where otherwise no edit would be allowed."""
    return [re.sub(r"^\.claude/worktrees/[^/]+/(?=.)", "", relative) for relative in _relative_forms(raw, place, base)]


def _edited_worktrees(data: adapters.HookInput, base: Path) -> list[Path]:
    try:
        import fingerprint

        known = fingerprint.worktrees(ROOT, with_harness=False)
    except Exception:
        known = []  # the edit guard itself needs no git
    found = [_worktree_of(base / raw.replace("\\", "/") if os.sep == "/" else base / raw, known)
             for raw in data.file_paths]
    return list(dict.fromkeys(root for root in found if root is not None))


def _remember_base(root: Path) -> None:
    """Before the first edit, note what a local base_ref is, so that a commit made
    before the first check cannot move it along. No reason to hold up an edit."""
    import fingerprint
    import registry

    with contextlib.suppress(Exception):
        fingerprint.remember_base(root, registry.load(root).settings.base_ref)


def _protected_reason(relative: str) -> str:
    return (f"{relative} is a protected harness file. These files are changed "
            "only by a human through review. Leave it as it is; if the task "
            "needs this change, say so and propose it to the user.")


def _configured_protection(root: Path) -> tuple[list[str], str]:
    """The protected paths and a warning, if the defaults had to stand in."""
    import registry
    import util

    try:
        return registry.load(root).settings.protected_paths, ""
    except util.HarnessError as exc:
        return registry.Settings().protected_paths, (
            f"The edit guard uses the default protected paths: {str(exc)[:300]}")


def _protection_at(place: Path, trusted: list[str]) -> tuple[list[str], str]:
    """A worktree may protect more paths, but cannot weaken the session's rules."""
    # A branch without the harness has no rules of its own to add.
    if place == ROOT or not (place / "agent" / "checks.toml").is_file():
        return trusted, ""
    local, warning = _configured_protection(place)
    return list(dict.fromkeys([*trusted, *local])), warning


def _relative_forms(raw: str, root: Path, base: Path) -> set[str]:
    """Repo-relative spellings of a target: as written, and with links resolved.

    Both are needed. A link elsewhere may point into a protected folder, and a
    link inside a protected folder may point out of it.
    """
    forms = {relative_posix(raw, root, base)}
    with contextlib.suppress(OSError, ValueError, RuntimeError):
        full = Path(raw.replace("\\", "/")) if os.sep == "/" else Path(raw)
        forms.add(relative_posix(str((base / full).resolve()), root.resolve(), root))
    return {form for form in forms if form is not None}


IGNORE_CASE = sys.platform in ("win32", "darwin")


def _folded(text: str) -> str:
    # A Mac also takes both ways to write an accented letter for the same name.
    return unicodedata.normalize("NFC", text).casefold()


def _below(path: PurePath, root: PurePath, ignore_case: bool | None = None) -> PurePath | None:
    """`path` relative to `root`, or None if it is elsewhere. `relative_to` knows that
    Windows ignores case, but not that a Mac does."""
    if ignore_case is None:
        ignore_case = IGNORE_CASE
    size = len(root.parts)
    if ignore_case and [_folded(part) for part in path.parts[:size]] == [_folded(part) for part in root.parts]:
        return type(path)(*path.parts[size:])
    return path.relative_to(root) if path.is_relative_to(root) else None


def relative_posix(raw: str, root: PurePath, base: PurePath, ignore_case: bool | None = None) -> str | None:
    """`raw` relative to `root` with forward slashes, or None if outside.

    Pure path arithmetic, no disk access. A relative `raw` is taken from
    `base`. The kind of `root` decides the rules, so a PureWindowsPath root
    gets Windows rules (drive letters, case-insensitive) on any system.
    """
    flavour = type(root)
    if isinstance(root, PureWindowsPath):
        normalise = ntpath.normpath
        raw = raw.removeprefix("\\\\?\\")
    else:
        normalise = posixpath.normpath
        raw = raw.replace("\\", "/")
    target = flavour(normalise(str(base / raw)))
    relative = _below(target, flavour(normalise(str(root))), ignore_case)
    return None if relative is None else relative.as_posix()


def is_protected(relative: str, protected_paths: list[str],
                 ignore_case: bool = IGNORE_CASE) -> bool:
    """Whole path components only: "agent/" does not match "agent-notes/x".

    An entry is a file, a folder (with everything below it) or a glob.
    """
    if ignore_case:
        relative = _folded(relative)
    for entry in protected_paths:
        if any(char in entry for char in "*?["):
            import util

            pattern = _folded(entry) if ignore_case else entry
            # Without the slash too: a link or submodule may take the place of the folder.
            if util.glob_match(relative, pattern) or util.glob_match(relative, pattern.rstrip("/")):
                return True
            continue
        entry = posixpath.normpath(entry.replace("\\", "/")) if entry.strip() else "."
        if ignore_case:
            entry = _folded(entry)
        if entry != "." and (relative == entry or relative.startswith(entry + "/")):
            return True
    return False


# --- shell commands ---------------------------------------------------------


def _shell_before(data: adapters.HookInput) -> tuple[str, str]:
    if not data.command:
        return "allow", ""
    import shellguard

    base = ROOT / data.cwd if data.cwd else ROOT
    known = _known_worktrees()
    actions = shellguard.read(data.command, base, powershell=data.tool_name == "PowerShell", known={
        "CLAUDE_PROJECT_DIR": str(ROOT), "HOME": os.path.expanduser("~")})
    refusal = _refused_push(data, actions, known)
    if refusal:
        return "block", refusal
    protected, warning = _configured_protection(ROOT)
    places = [ROOT, *(root for root in known if root != ROOT)]
    found = _written_rule(data, actions, places, protected)
    if found:
        return "block", " ".join([
            f"This command would change {found}, so it did not run.", _protected_reason(found), warning]).strip()
    here = _worktree_of(base, known)
    named = _named_trees(data.command, actions, here, known)
    watched = list(dict.fromkeys([ROOT, *named]))
    for root in watched:
        _remember_base(root)  # the command may edit and commit before the first check
    trees = {str(root): shellguard.tree_state(root) for root in named if _should_check(data, root)}
    if re.search(r"\bworktree\b", data.command):
        trees[KNOWN] = "\n".join(map(str, known))  # to tell which ones this command makes
    with contextlib.suppress(Exception), _watch(data.session_id, protected) as watch:
        watch.before(data.call_id, watched, data.background or actions.background,
                     re.search(r"kit[/\\]cli\.py\W+check\b|\bmise\b.*\bcheck", data.command) is not None, trees)
    return "allow", ""


def _shell_after(data: adapters.HookInput) -> tuple[str, str]:
    if not data.command:
        return "allow", ""
    import shellguard

    protected, _ = _configured_protection(ROOT)
    with _watch(data.session_id, protected) as watch:
        news, trees = watch.after(data.call_id)
    earlier = trees.pop(KNOWN, None)
    for root in _known_worktrees() if earlier is not None else []:
        # Made by this command. Without changes it only shows what was on that branch before.
        if str(root) not in earlier.split("\n") and _has_changes(root):
            _note_work(data, root)
    for root, before in trees.items():
        # Edited by a command, so the stop hook has to check there too.
        if Path(root).is_dir() and shellguard.tree_state(Path(root)) != before:
            _note_work(data, Path(root))
    return ("note", _rules_text(news)) if news else ("allow", "")


def _has_changes(root: Path) -> bool:
    import fingerprint

    with contextlib.suppress(Exception):
        return fingerprint.has_uncommitted_changes(root)
    return False


def _shell_state(session_id: str) -> Path:
    return _hook_dir(ROOT) / f"{_safe_name(session_id)}.shell.json"


def _watch(session_id: str, protected: list[str]):
    import shellguard

    def snapshot(root: Path) -> dict[str, str]:
        entries, _ = _protection_at(root, protected)
        return shellguard.protected_files(root, entries, lambda name: is_protected(name, entries))

    return shellguard.Watch(_shell_state(session_id), snapshot)


def _known_worktrees() -> list[Path]:
    try:
        import fingerprint

        return fingerprint.worktrees(ROOT, with_harness=False)
    except Exception:
        return []  # the guard itself needs no git


def _written_rule(data: adapters.HookInput, actions, places: list[Path], protected: list[str]) -> str:
    """The first protected file that the text of the command says it changes."""
    import shellguard

    rules: dict[Path, list[str]] = {}
    for write in actions.writes:
        for path in shellguard.resolved(write):
            for place in places:
                for relative in _repo_forms(path, place, place):
                    if re.fullmatch(r"\.claude/worktrees(/[^/]*)?", relative):
                        continue  # a worktree as a whole is work, not a rule
                    if place not in rules:
                        rules[place] = [*BUILT_IN_PROTECTED, *_protection_at(place, protected)[0]]
                    entries = rules[place]
                    if is_protected(relative, entries):
                        if not (write.removes and _is_new_here(data, place, relative)):
                            return relative
                    elif write.removes:
                        # A folder with protected files in it. A second worktree may go.
                        inside = [entry for entry in entries if not re.search(r"[*?[]", entry)
                                  and (relative == "." or entry.startswith(relative + "/"))
                                  and os.path.lexists(place / entry)]
                        if inside and not (relative == "." and place != ROOT):
                            return inside[0]
    return ""


def _is_new_here(data: adapters.HookInput, place: Path, relative: str) -> bool:
    """A file that a command added, as this hook told the agent, may be taken away again."""
    with contextlib.suppress(OSError, ValueError, AttributeError):
        state = json.loads(_shell_state(data.session_id).read_text(encoding="utf-8"))
        old = state["roots"].get(str(place), {}).get("files", {})
        there = _files_in(place, relative)
        return bool(there) and all(name in state["reported"].get(str(place), {}) and name not in old for name in there)
    return False


def _files_in(place: Path, relative: str) -> list[str]:
    """`relative` itself, or the files in that folder."""
    if not (place / relative).is_dir() or (place / relative).is_symlink():
        return [relative]
    return [Path(folder, name).relative_to(place).as_posix()
            for folder, _, names in os.walk(place / relative) for name in names]


def _named_trees(command: str, actions, here: Path | None, known: list[Path]) -> list[Path]:
    """Worktrees this command may work in. With one there is nothing to find out."""
    if len(known) < 2:
        return []
    roots = {here} if here else set()
    roots |= {root for root in known if f"{root}/" in command + "/" and root != ROOT}
    roots |= {_worktree_of(base / word, known) for word, base in actions.paths[:50] if base and "\0" not in word}
    return [root for root in known if root in roots and root.is_dir()]


def _rules_text(changed: dict[str, list[str]]) -> str:
    lines = []
    for root, names in changed.items():
        shown = ", ".join(names[:8]) + (f" and {len(names) - 8} more" if len(names) > 8 else "")
        lines.append(f"Protected harness files changed while a command ran, in {root}: {shown}.")
    return "\n".join(lines) + (
        "\nThe harness cannot see who changed them. If a command of yours did, undo exactly that: compare "
        "with `git diff`, and use `git restore`, or `rm` for a file that is new. That also takes away what a "
        "person had changed there and not committed, so look first. If it was a person, a merge or "
        "another agent, leave them as they are and mention it in your final message. Only people change these "
        "files, through review.")


def _changed_rules(data: adapters.HookInput, checked: list[Path]) -> tuple[dict[str, list[str]], list[str]]:
    """Protected files that are still changed; and messages about changes at other times."""
    path = _shell_state(data.session_id)
    if not path.is_file():
        return {}, []  # no command ran, or these hooks are not set up
    try:
        with _watch(data.session_id, _configured_protection(ROOT)[0]) as watch:
            changed = watch.at_stop(checked)
            outside = watch.state["outside"]
    except Exception as exc:
        return {}, [f"Changes to protected files could not be looked for: {str(exc)[:200]}"]
    return changed, [f"For your information: {', '.join(names[:8])} changed in {root} during this session, but "
                     "not by an edit or a shell command that the harness saw." for root, names in outside.items()]


def _accept_rules(data: adapters.HookInput, changed: dict[str, list[str]]) -> list[str]:
    """Take the protected files as they are now. Returns what people have to know."""
    with _watch(data.session_id, _configured_protection(ROOT)[0]) as watch:
        watch.give_up()
    if not changed:
        return []
    message = " ".join(f"Protected harness files are changed in {root}: {', '.join(names[:8])}." for root, names in
                       changed.items()) + " Look at them before you trust a check: this work is UNVERIFIED."
    for root in changed:
        _write_marker(Path(root), data.session_id, message)
    return [message]


# --- pushing unverified work ---


def _set_unverified(session_id: str, add: list[Path], remove: list[Path]) -> None:
    """Which folders were released without a pass. Pushing from there is refused."""
    path = _hook_dir(ROOT) / f"{_safe_name(session_id)}.unverified.json"
    before = _read_unverified(session_id)
    after = [name for name in dict.fromkeys([*before, *map(str, add)]) if name not in map(str, remove)]
    if after != before:
        path.write_text(json.dumps(after), encoding="utf-8")


def _read_unverified(session_id: str) -> list[str]:
    try:
        names = json.loads((_hook_dir(ROOT) / f"{_safe_name(session_id)}.unverified.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [name for name in names if isinstance(name, str)] if isinstance(names, list) else []


def _is_distrusted(root: Path, session_id: str) -> bool:
    """Whether the record of the last check was written by a command that ran no check.
    That may be a script which does run it, so nobody is told; the check just runs again."""
    path = _shell_state(session_id)
    try:
        digest = json.loads(path.read_text(encoding="utf-8"))["distrusted"].get(str(root))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False
    import shellguard

    return bool(digest) and digest == shellguard.record_digest(root)


def _refused_push(data: adapters.HookInput, actions, known: list[Path]) -> str:
    """Why this push or pull request has to wait, or "". Commits are always fine."""
    if not actions.pushes:
        return ""
    import evidence

    flagged = [Path(name) for name in _read_unverified(data.session_id)]
    for push in actions.pushes:
        here = (_worktree_of(push.base, known) if push.base else None) or ROOT
        everything = {"--all", "--mirror", "--branches"}.intersection(push.words)
        for root in dict.fromkeys([here, *flagged]):
            if root != here and not everything and not _names_branch(push.words, root):
                continue
            released = _read_released(root)
            if root not in flagged and not (released and evidence.freshness(root, released) == "fresh"):
                continue
            if _has_fresh_pass(root, data.session_id):
                _set_unverified(data.session_id, [], [root])
                continue
            return _named(root, (
                "The work here was released as UNVERIFIED, so it cannot be pushed or put in a pull request yet.\n"
                f"Run: {CHECK_COMMAND}\n"
                "Once that passes, push again; if it says NOT RECORDED, finish your turn first, because the stop "
                "hook records the pass. If it cannot pass, commit, stop and say what is blocked: a person can "
                "look and push it."), here)
    return ""


def _names_branch(words: list[str], root: Path) -> bool:
    import fingerprint

    if not root.is_dir():
        return False
    branch = os.fsdecode(fingerprint._git(root, "symbolic-ref", "--short", "-q", "HEAD").stdout.strip())
    return bool(branch) and any(branch in re.split(r"[:+]", word.replace("refs/heads/", "")) for word in words)


# --- session start ----------------------------------------------------------


def _session_start(data: adapters.HookInput) -> tuple[str, str]:
    root = ROOT
    note = (f"Before finishing, run: {CHECK_COMMAND}\n"
            "A stop hook runs the same checks. Do not weaken, skip or delete tests "
            "or checks; fix the code, or say what is blocked.")
    task = _newest_task((_workplaces(data)[0] or [ROOT])[-1])
    if task:
        line = f"\nCurrent task file: {task}"
        if len(note) + len(line) <= MAX_CONTEXT_CHARS:
            note += line
    return "context", note


def _newest_task(root: Path) -> str | None:
    folder = root / ".agent-state" / "tasks"
    try:
        files = [(path.stat().st_mtime, path.name) for path in folder.iterdir()
                 if path.is_file()]
    except OSError:
        return None
    if not files:
        return None
    return " ".join(f".agent-state/tasks/{max(files)[1]}".split())


# --- shared -----------------------------------------------------------------


def _hook_dir(root: Path) -> Path:
    import util

    folder = util.state_dir(root) / "hook"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _safe_name(session_id: str) -> str:
    """The session id as a file name; ids that need changing get a hash too."""
    if re.fullmatch(r"[A-Za-z0-9_-]{1,100}", session_id):
        return session_id
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "_", session_id)[:60]
    digest = hashlib.sha256(session_id.encode("utf-8", "replace")).hexdigest()[:12]
    return f"{cleaned}-{digest}"


def _counter_path(root: Path, session_id: str) -> Path:
    return _hook_dir(root) / f"{_safe_name(session_id)}.json"


def _write_marker(root: Path, session_id: str, message: str,
                  tree: str | None = None) -> None:
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    path = _hook_dir(root) / f"UNVERIFIED-{_safe_name(session_id)}.txt"
    path.write_text(
        f"time: {now}\nsession: {session_id}\ntree: {tree or 'unknown'}\n{message}\n",
        encoding="utf-8", errors="replace")


_HANDLERS = {"stop": _stop, "pretool": _pretool, "shell-before": _shell_before, "shell-after": _shell_after,
             "session-start": _session_start}
