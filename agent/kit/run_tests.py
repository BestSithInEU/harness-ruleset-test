"""Run the harness's own tests, one process per file, a few at a time.

One after the other they take over a minute, too much of the stop hook's budget.
"""

from __future__ import annotations

import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

TESTS = Path(__file__).resolve().parent / "tests"
SLOWEST_FIRST = ("test_check.py", "test_cli.py", "test_tamper.py", "test_hook.py")


def run(path: Path) -> subprocess.CompletedProcess[str]:
    command = [sys.executable, "-m", "unittest", "discover", "-s", str(TESTS), "-p", path.name]
    return subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, encoding="utf-8", errors="replace")


def main() -> int:
    files = sorted(TESTS.glob("test_*.py"), key=lambda path: (path.name not in SLOWEST_FIRST, path.name))
    if not files:
        print(f"no tests found in {TESTS}", file=sys.stderr)
        return 1
    failed = []
    with ThreadPoolExecutor(max(2, min(6, (os.cpu_count() or 2) // 2))) as pool:
        for path, done in zip(files, pool.map(run, files)):
            if done.returncode:
                failed.append(path.name)
                print(done.stdout)
    # Last, because only the end of the output is kept.
    print(f"failed: {', '.join(failed)}" if failed else f"{len(files)} test files passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
