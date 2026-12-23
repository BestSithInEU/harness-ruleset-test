"""Everything that depends on which agent called the hook.

Reads the agent's stdin JSON into a neutral `HookInput` and prints replies in
the form the agent expects. Every reply is JSON on stdout (or nothing) with
exit code 0. Exit code 2 is never used: a missing script also exits 2, so it
cannot be told apart from a deliberate block.
"""

from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass, field
from urllib.parse import unquote, urlsplit

AGENTS = ("claude", "codex")

# tool_input keys that hold one target path.
_PATH_KEYS = ("file_path", "notebook_path")
# Claude's Monitor runs a command too. Codex calls each way to run one "Bash".
SHELL_TOOLS = ("Bash", "PowerShell", "Monitor")
# MCP servers choose their own names. These are the usual ones for a path, compared
# without case, "_" and "-".
_MCP_PATH_KEYS = {
    "path", "paths", "file", "files", "filepath", "filepaths", "filename", "notebookpath", "absolutepath",
    "relativepath", "targetfile", "targetpath", "target", "destination", "destinationpath", "dest",
    "newpath", "outputpath", "uri", "fileuri",
}
_MCP_SOURCE_KEYS = {"source", "sourcepath", "src", "oldpath", "from"}
_MCP_MOVES = {"move", "rename"}
_MCP_WRITES = _MCP_MOVES | {
    "write", "edit", "create", "update", "delete", "remove", "replace", "insert", "append", "patch",
    "apply", "save", "put", "modify", "copy", "overwrite", "format", "refactor",
}


@dataclass
class HookInput:
    session_id: str = "unknown"
    cwd: str | None = None
    # The agent's "a stop hook already blocked in this turn" flag.
    continuation: bool = False
    # False when the agent did not send that flag. The stop hook must then not
    # treat the call as a new turn, or its block counter would never advance.
    continuation_known: bool = False
    tool_name: str | None = None
    subagent: bool = False
    file_paths: list[str] = field(default_factory=list)
    hook_event: str | None = None  # as the agent calls it
    call_id: str = "unknown"
    command: str | None = None  # of a shell tool
    background: bool = False


def read_stdin() -> str:
    """Read stdin as bytes and decode UTF-8, whatever the console code page."""
    if sys.stdin is None:
        return ""
    return sys.stdin.buffer.read().decode("utf-8-sig", errors="replace")


def parse_input(agent: str, raw: str) -> HookInput:
    """Parse hook stdin. Empty, invalid or oddly typed input gives defaults."""
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        return HookInput()
    if not isinstance(data, dict):
        return HookInput()

    def text(key: str) -> str | None:
        value = data.get(key)
        return value if isinstance(value, str) and value else None

    flag = data.get("stop_hook_active")
    tool_name = text("tool_name")
    tool_input = data.get("tool_input")
    given = tool_input if isinstance(tool_input, dict) and tool_name in SHELL_TOOLS else {}
    command = given.get("command")
    return HookInput(
        session_id=text("session_id") or "unknown",
        cwd=text("cwd"),
        continuation=flag is True,
        continuation_known=isinstance(flag, bool),
        tool_name=tool_name,
        subagent=text("agent_id") is not None,
        file_paths=_tool_paths(tool_name, tool_input),
        hook_event=text("hook_event_name"),
        call_id=text("tool_use_id") or "unknown",
        command=command if isinstance(command, str) and command.strip() else None,
        background=given.get("run_in_background") is True or tool_name == "Monitor",
    )


def _tool_paths(tool_name: str | None, tool_input: object) -> list[str]:
    if not isinstance(tool_input, dict):
        return []
    if tool_name and tool_name.startswith("mcp__"):
        return mcp_paths(tool_name, tool_input)
    paths = [
        tool_input[key]
        for key in _PATH_KEYS
        if isinstance(tool_input.get(key), str) and tool_input[key]
    ]
    if tool_name == "apply_patch":
        command = tool_input.get("command")
        if isinstance(command, list):
            command = "\n".join(part for part in command if isinstance(part, str))
        if isinstance(command, str):
            paths.extend(codex_patch_paths(command))
    return paths


def mcp_paths(tool_name: str, tool_input: dict) -> list[str]:
    """Local files that an MCP tool changes, going by the usual names.

    Only for a tool whose name says that it writes: refusing to read a file would be
    worse than missing an unusual name."""
    action = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", tool_name.split("__", 2)[-1]).lower()
    verbs = _MCP_WRITES.intersection(re.split(r"[^a-z0-9]+", action))
    if not verbs or {"repo", "repository"} & set(tool_input):  # a file on a server
        return []
    keys = _MCP_PATH_KEYS | (_MCP_SOURCE_KEYS if verbs & _MCP_MOVES else set())
    paths: list[str] = []

    def collect(value: object, is_path: bool, depth: int) -> None:
        if isinstance(value, str) and is_path and value and "\n" not in value:
            paths.append(_from_uri(value))
        elif isinstance(value, dict) and depth < 4:
            for key, inner in value.items():
                collect(inner, re.sub(r"[_-]", "", str(key)).lower() in keys, depth + 1)
        elif isinstance(value, list) and depth < 4:
            for inner in value[:200]:
                collect(inner, is_path, depth + 1)

    collect(tool_input, False, 0)
    return [path for path in paths if path]


def _from_uri(value: str) -> str:
    if not re.match(r"[A-Za-z][A-Za-z0-9+.-]+://", value):
        return value  # a drive letter has one character
    if not value.startswith("file://"):
        return ""
    path = unquote(urlsplit(value).path)
    return path[1:] if re.match(r"/[A-Za-z]:", path) else path


def codex_patch_paths(patch: str) -> list[str]:
    """Target paths named in a Codex `apply_patch` text, in order.

    Mirrors codex-rs/apply-patch/src/streaming_parser.rs: headers may be
    indented, except inside an update hunk, where a leading space marks a
    context line of the file being edited.
    """
    paths: list[str] = []
    in_update = False
    for line in patch.split("\n"):
        candidate = line.rstrip() if in_update else line.strip()
        for marker in ("*** Add File: ", "*** Update File: ",
                       "*** Delete File: ", "*** Move to: "):
            if candidate.startswith(marker):
                paths.append(candidate[len(marker):].strip())
                if marker != "*** Move to: ":
                    in_update = marker == "*** Update File: "
                break
    return [path for path in paths if path]


def warn(message: str) -> None:
    """One line on stderr. Never raises: a warning must not break a hook."""
    if sys.stderr is None:  # print(file=None) would write to stdout
        return
    try:
        print("agent-harness: " + " ".join(message.split()), file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass


def _print_json(payload: dict) -> int:
    print(json.dumps(payload), flush=True)
    return 0


def emit_allow(agent: str, message: str | None = None) -> int:
    """Allow. A message goes to stderr and, so a human sees it, to the UI.

    Both agents hide stderr when a hook exits 0; `systemMessage` is the field
    both accept as a non-blocking warning to the user.
    """
    if not message:
        return 0
    warn(message)
    return _print_json({"systemMessage": message})


def emit_block(agent: str, event: str, reason: str) -> int:
    """Block a stop (`event="stop"`) or a tool call (`event="pretool"`)."""
    if event == "stop":
        return _print_json({"decision": "block", "reason": reason})
    if event == "pretool":
        return _print_json({
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "permissionDecision": "deny",
                "permissionDecisionReason": reason,
            }
        })
    raise ValueError(f"cannot block event {event!r}")


def emit_context(agent: str, text: str, event: str = "SessionStart", note: str = "") -> int:
    """Add text to the agent's context, and show `note` to people.

    After a command this is better than a "block", for which Codex drops the output."""
    reply: dict[str, object] = {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}
    if note:
        reply["systemMessage"] = note
    return _print_json(reply)
