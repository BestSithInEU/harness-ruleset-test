"""Check every TLA+ model under specs/ with TLC.

A model is a pair MC<name>.cfg and MC<name>.tla. More configurations of one model
are named MC<name>.<size>.cfg. Nothing to check is a failure, not a pass.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
VERSION = "1.7.4"
URL = f"https://github.com/tlaplus/tlaplus/releases/download/v{VERSION}/tla2tools.jar"
SHA256 = "936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88"
JAR = ROOT / ".agent-state" / "tools" / f"tla2tools-{VERSION}.jar"
INSTALL = "uv run --no-cache --no-project --python 3.13 agent/packs/tla/tlc.py --install"

CANNOT_START = 127  # the harness reports this as "error", not as a failed check
MAX_LINES = 60      # of a trace; what went wrong comes first in it

_COMMENT = re.compile(r"\\\*[^\n]*|\(\*.*?\*\)", re.DOTALL)
_PROPERTY = re.compile(r"^[ \t]*(INVARIANT|PROPERTY)[ \t]+(\w+)[ \t]*$", re.MULTILINE)
_KEYWORD = re.compile(r"\b(?:INVARIANTS?|PROPERTY|PROPERTIES)\b")
_DEFINITION = re.compile(r"^(?:LOCAL[ \t]+)?(\w+)(?:\([^)\n]*\))?[ \t]*==", re.MULTILINE)
_INDENTED = re.compile(r"^[ \t]+(?:LOCAL[ \t]+)?(\w+)(?:\([^)\n]*\))?[ \t]*==", re.MULTILINE)
# What starts in the first column ends the definition before it.
_NEXT = re.compile(r"^(?:[A-Za-z_]|----|====)", re.MULTILINE)
# About more than one state. `[]` also separates the arms of a CASE; then nothing is said.
_TEMPORAL = re.compile(r"\[\]|<>|~>|-\+->|\\EE|\\AA|'|\]_|\b(?:[WS]F_|ENABLED\b|UNCHANGED\b)")
_STANDARD = {"Naturals", "Integers", "Reals", "Sequences", "FiniteSets", "Bags", "TLC", "TLCExt", "Randomization"}


def problem(config: Path) -> str | None:
    """Why a model proves nothing, if that shows before running it."""
    if not module(config).is_file():
        return f"{module(config).name} is missing next to it"
    text = _COMMENT.sub("", config.read_text(encoding="utf-8-sig"))
    names = _PROPERTY.findall(text)
    if not names:
        return "it has no INVARIANT or PROPERTY, so TLC would check nothing"
    if len(names) != len(_KEYWORD.findall(text)):
        # `tamper` counts these lines to notice one that was removed.
        return ("write each one on its own line: `INVARIANT Name` for what is true in every state, "
                "`PROPERTY Name` for what has [], <> or ~> in it")
    for keyword, name in names:
        if keyword == "PROPERTY" and is_plain(name, config, text):
            return (f"{name} is a condition on one state. Under PROPERTY, TLC looks at the first state only, so it "
                    f"proves nothing. Write `INVARIANT {name}`")
    return None


def is_plain(name: str, config: Path, text: str) -> bool:
    """Whether `name` surely says something about a single state. False if in doubt."""
    definitions: dict[str, str] = {}
    indented: set[str] = set()  # not read: where they end is not clear
    waiting, seen = [module(config).stem], set()
    while waiting:
        current = waiting.pop()
        path = config.with_name(current + ".tla")
        if current in seen or (current in _STANDARD and not path.is_file()):
            continue
        seen.add(current)
        if not path.is_file():
            return False  # a module from elsewhere could define anything
        code = re.sub(r'"[^"\n]*"', '""', _COMMENT.sub("", path.read_text(encoding="utf-8-sig", errors="replace")))
        if re.search(r"^[ \t]*(?:LOCAL[ \t]+)?INSTANCE\b", code, re.MULTILINE):
            return False  # it brings definitions of another module, perhaps with other names
        indented |= set(_INDENTED.findall(code))
        for match in _DEFINITION.finditer(code):
            end = _NEXT.search(code, match.end())
            definitions[match[1]] = code[match.end():end.start() if end else len(code)]
        for names in re.findall(r"\bEXTENDS\s+(\w+(?:\s*,\s*\w+)*)", code):
            waiting += re.split(r"\s*,\s*", names)
    replaced = set(re.findall(r"(\w+)\s*<-", text))
    waiting, seen = [name], set()
    while waiting:
        current = waiting.pop()
        if current in seen:
            continue
        seen.add(current)
        body = definitions.get(current)
        if current in replaced or (body is None and current == name):
            return False
        if body is None and current in indented:
            return False
        if body is None:
            continue  # a constant, a variable, a bound name or a standard operator
        if "!" in body or _TEMPORAL.search(body.replace("<<>>", "")):
            return False
        # What LET defines in there is part of the text already.
        waiting += set(re.findall(r"\b[A-Za-z_]\w*", body)) - set(re.findall(r"(\w+)(?:\([^)\n]*\))?[ \t]*==", body))
    return True


def module(config: Path) -> Path:
    return config.with_name(config.name.split(".")[0] + ".tla")


def verdict(exit_code: int, output: str) -> str | None:
    """What is wrong with a finished run, or None."""
    if exit_code != 0:
        # Repeated here, because only the end of a long output is kept.
        errors = re.findall(r"^Error: (.+)$", output, re.MULTILINE)
        return f"{errors[0] if errors else 'TLC found a problem'} (exit {exit_code})"
    states = re.findall(r"([\d,]+) distinct states found", output)
    if "No error has been found" not in output or not states:
        return "TLC did not report a complete check"
    if int(states[-1].replace(",", "")) < 2:
        return "the model has a single state: nothing can happen in it, so every property holds"
    return None


def check(config: Path) -> bool:
    name = config.relative_to(ROOT).as_posix()
    wrong, output = problem(config), ""
    if wrong is None:
        # In a copy, because TLC writes files next to the specification.
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp) / "specs"
            shutil.copytree(config.parent, folder)
            command = ["java", "-XX:+UseParallelGC", "-cp", str(JAR), "tlc2.TLC", "-workers", "auto",
                       "-metadir", str(Path(temp) / "states"), "-config", config.name, module(config).name]
            done = subprocess.run(command, cwd=folder, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, encoding="utf-8", errors="replace")
        output = done.stdout
        wrong = verdict(done.returncode, output)
    if wrong is None:
        print(f"ok    {name}: {re.findall(r'([0-9,]+) distinct states', output)[-1]} states")
        return True
    start = output.find("Error:")
    lines = output[max(start, 0):].splitlines()
    print("\n".join(lines[:MAX_LINES]))
    if len(lines) > MAX_LINES:
        print(f"... {len(lines) - MAX_LINES} more lines")
    print(f"FAIL  {name}: {wrong}")
    return False


def jar_is_good() -> bool:
    # Each time: an agent can write to this folder.
    return JAR.is_file() and hashlib.sha256(JAR.read_bytes()).hexdigest() == SHA256


def install() -> int:
    if not jar_is_good():
        with urllib.request.urlopen(URL, timeout=60) as reply:
            data = reply.read()
        if hashlib.sha256(data).hexdigest() != SHA256:
            print(f"{URL} is not the file this pack was tested with; nothing was installed", file=sys.stderr)
            return 1
        JAR.parent.mkdir(parents=True, exist_ok=True)
        temporary = JAR.with_suffix(f".{os.getpid()}.tmp")
        temporary.write_bytes(data)
        os.replace(temporary, JAR)
    print(f"TLC {VERSION} is in {JAR.relative_to(ROOT).as_posix()}")
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="tlc.py", description="Check the TLA+ models under specs/.")
    parser.add_argument("--install", action="store_true", help=f"download TLC {VERSION}")
    if parser.parse_args(argv).install:
        try:
            return install()
        except OSError as exc:
            print(f"cannot install TLC: {exc}", file=sys.stderr)
            return 1
    configs = sorted((ROOT / "specs").rglob("MC*.cfg"))
    if not configs:
        print("no model found: expected specs/**/MC*.cfg. See agent/packs/tla/README.md")
        return 1
    if shutil.which("java") is None:
        print("java is not on PATH. Install Java 11 or newer.")
        return CANNOT_START
    if not jar_is_good():
        print(f"TLC {VERSION} is not installed, or the file was changed. A person runs: {INSTALL}")
        return CANNOT_START
    results = [check(config) for config in configs]
    print(f"{results.count(True)} of {len(results)} models hold")
    return 0 if all(results) else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
