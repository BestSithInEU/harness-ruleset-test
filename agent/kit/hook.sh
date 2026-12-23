#!/bin/sh
# Starts the hook logic for an agent: sh agent/kit/hook.sh EVENT AGENT < payload
#
# Tries every Python that could run it. If none does, this script answers itself,
# because an agent goes on without checks after a hook that only fails. It always
# exits 0: agents read 2 as "block", and other codes as "never mind".
# settings.hook_failure = "allow" in agent/checks.toml turns the refusals off.

event=$1 agent=$2
kit=$(dirname "$0")
input=$(cat)
answer=

try() {
    command -v "$1" >/dev/null 2>&1 || return 1
    answer=$(printf '%s' "$input" | "$@" "$kit/cli.py" hook "$event" --agent "$agent")
}
plain() { # no matter which version: cli.py exits 3 if it is too old
    # On a Mac without developer tools this name opens an installer window.
    if [ "$(command -v "$1")" = /usr/bin/python3 ] && [ "$(uname)" = Darwin ]; then
        xcode-select -p >/dev/null 2>&1 || return 1
    fi
    try "$1" -I
}
with_uv() { try uv run "$@" --no-cache --no-project --python 3.13; }

start() {
    case $event in
        shell-*) # before and after each command, so the quickest way first
            plain python3 || with_uv --no-python-downloads || plain python || with_uv ;;
        *)  # a download can take longer than the agent waits, so that comes last
            with_uv --no-python-downloads || plain python3 || plain python || with_uv ;;
    esac
}

if start; then
    [ -z "$answer" ] || printf '%s\n' "$answer"
    exit 0
fi

# --- nothing could run the hook ----------------------------------------------

why="The harness hook could not start: neither uv nor python3 (3.11 or later) could run agent/kit/cli.py."
allow() { printf '{"systemMessage": "%s %s"}\n' "$why" "$1"; exit 0; }
has() { printf '%s' "$input" | grep -Eq "$1"; }

policy="^[[:space:]]*hook_failure[[:space:]]*=[[:space:]]*[\"']allow[\"']"
if grep -Eq "$policy" "$kit/../checks.toml" 2>/dev/null; then
    allow "Allowed UNVERIFIED, as settings.hook_failure says."
fi
case $event in
    pretool)
        # Refuse edits. Of the MCP tools, only those whose name says that they write.
        if has '"tool_name"[[:space:]]*:[[:space:]]*"mcp__' &&
            ! has '"tool_name"[[:space:]]*:[[:space:]]*"mcp__[^"]*__[^"]*([Ww]rite|[Ee]dit|[Cc]reate|[Uu]pdate|[Dd]elete|[Rr]emove|[Mm]ove|[Rr]ename|[Rr]eplace|[Ii]nsert|[Aa]ppend|[Pp]atch)'; then
            allow "This tool call was not checked."
        fi
        printf '{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": "%s Edits are refused until it can. Shell commands still work, so you can look for the cause; if you cannot repair it, stop and tell the user."}}\n' "$why"
        ;;
    stop)
        # Once per turn. Without the flag there is no telling, so allow.
        if has '"stop_hook_active"[[:space:]]*:[[:space:]]*false'; then
            printf '{"decision": "block", "reason": "%s So nothing was checked. Repair it if you can, for example by installing uv. If you cannot, finish and say that this work is UNVERIFIED and why."}\n' "$why"
        else
            allow "This work is UNVERIFIED. A human must look."
        fi
        ;;
    *) allow "This command was not checked." ;;
esac
exit 0
