"""Harness entry point: python agent/kit/cli.py <command> [args]. Dispatch only."""

from __future__ import annotations

import importlib
import signal
import sys
import traceback
from pathlib import Path

# The kit may be tracked in a repository that does not ignore __pycache__.
# Writing it would change the very tree that is being fingerprinted.
sys.dont_write_bytecode = True

COMMANDS = {
    "check": ("check", "run the checks of a tier and record the evidence"),
    "fingerprint": ("fingerprint", "print the hash of the working tree"),
    "evidence": ("evidence", "print the evidence section for a pull request"),
    "doctor": ("doctor", "look for problems in the setup"),
    "init": ("initcmd", "install the agent files into this repository"),
    "upgrade": ("upgrade", "bring this repository to the version of the kit you run"),
    "hook": ("hook", "entry point for agent hooks"),
    "tamper": ("tamper", "report weakened or deleted tests"),
    "worktree": ("worktree", "a folder and branch for each agent that works in parallel"),
    "base-rules": ("baserules", "check a change by the rules of its base branch"),
    "prove": ("prove", "show that the changed tests fail without the change"),
    "docs": ("docs", "find instructions that no longer match the repository"),
    "metrics": ("metrics", "summarise merged pull requests"),
}
EXIT_USAGE = 3  # never 2: agents read 2 from a hook as "block"


def usage() -> str:
    lines = ["usage: python agent/kit/cli.py <command> [args]", "", "commands:"]
    lines += [f"  {name:<12} {text}" for name, (_, text) in COMMANDS.items()]
    return "\n".join(lines)


def _exit_on_signals() -> None:
    """Turn a request to end into an exception, so that a running check, which
    has its own process group, is stopped too."""
    def stop(number: int, frame: object) -> None:
        signal.signal(number, signal.SIG_IGN)  # a repeat must not cut the clean-up short
        raise SystemExit(128 + number)

    for name in ("SIGTERM", "SIGHUP"):  # Windows has no SIGHUP
        number = getattr(signal, name, None)
        try:
            # Anything but the default was chosen by the caller, e.g. nohup.
            if number is not None and signal.getsignal(number) == signal.SIG_DFL:
                signal.signal(number, stop)
        except ValueError:  # not in the main thread
            return


def main(argv: list[str]) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8", errors="backslashreplace")

    if sys.version_info < (3, 11):
        print(f"error: Python 3.11 or later is needed, this is {sys.version.split()[0]}", file=sys.stderr)
        return EXIT_USAGE
    if argv and argv[0] in ("-h", "--help", "help"):
        print(usage())
        return 0
    if not argv or argv[0] not in COMMANDS:
        problem = f"unknown command '{argv[0]}'" if argv else "no command given"
        print(f"error: {problem}\n{usage()}", file=sys.stderr)
        return EXIT_USAGE

    name, module_name = argv[0], COMMANDS[argv[0]][0]
    kit = str(Path(__file__).resolve().parent)
    if kit not in sys.path:
        sys.path.insert(0, kit)
    try:
        module = importlib.import_module(module_name)
        run = module.main
    except Exception as exc:
        print(
            f"error: command '{name}' is not available: cannot load {module_name}.py "
            f"({type(exc).__name__}: {exc})",
            file=sys.stderr,
        )
        return EXIT_USAGE

    from util import HarnessError, trust_exit_codes

    trust_exit_codes()
    _exit_on_signals()
    try:
        return run(argv[1:])
    except HarnessError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130
    except Exception:
        # Exit code 1 means "a check failed"; a crash is a different thing.
        traceback.print_exc()
        print(f"error: internal error in command '{name}'", file=sys.stderr)
        return EXIT_USAGE


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
