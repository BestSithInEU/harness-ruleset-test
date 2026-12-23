"""Run the documentation tests of a Rust workspace, if it can have any.

`cargo test --doc` fails with "no library targets found" when there are only
binaries. This asks cargo first, and passes when no crate can hold a doc test.
"""

from __future__ import annotations

import json
import subprocess
import sys

METADATA = ["cargo", "metadata", "--no-deps", "--format-version", "1"]
DOC_TESTS = ["cargo", "test", "--doc", "--workspace", "--all-features"]


def has_doc_tests(metadata: dict) -> bool:
    """Whether the workspace has a library of a kind whose examples cargo tests.
    Not its `doctest` setting: `cargo test --doc` ignores that, and so an agent
    cannot switch the examples off with it."""
    kinds = {kind for package in metadata["packages"] for target in package["targets"]
             for kind in target["kind"]}
    return not kinds.isdisjoint({"lib", "rlib", "proc-macro"})


def main() -> int:
    try:
        found = subprocess.run(METADATA, stdout=subprocess.PIPE)
        if found.returncode != 0:
            return 1  # cargo has printed why
        if not has_doc_tests(json.loads(found.stdout)):
            print("no library crate here that can have doc tests, so there are none to run")
            return 0
        return 1 if subprocess.run(DOC_TESTS).returncode else 0
    except OSError as exc:
        print(f"cannot run cargo: {exc}", file=sys.stderr)
        return 127  # reported as "error": the check could not start


if __name__ == "__main__":
    raise SystemExit(main())
