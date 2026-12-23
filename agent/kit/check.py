"""Run the checks of a tier and write the evidence record."""

from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import evidence
import fingerprint
import registry
from util import (
    EXIT_FAILED, EXIT_OK, EXIT_USAGE, MAX_OUTPUT_BYTES, ArgumentParser, CommandResult, HarnessError, command,
    matches_any, one_line, repo_root, run_command, tail,
)

BUDGET_SKIP = "skipped: time budget exhausted"
# What a shell returns when it cannot find or execute the command. Windows
# cmd often returns plain 1 instead, which is then reported as "fail".
_SHELL_CANNOT_START = (9009, 126, 127) if os.name == "nt" else (126, 127)
_SIGPIPE = 141  # how bash reports a command that wrote to a closed pipe
MAX_TOUCHED = 5


def run_tier(
    root: Path, tier: str, all_checks: bool = False, deadline_s: float | None = None,
    must_record: bool = True,
) -> dict[str, Any]:
    """Run a tier, write its evidence record and return the record.

    `deadline_s` is the time budget for the whole tier. A check still running
    when it ends is stopped with status "timeout"; later ones are skipped.

    Without `must_record`, a record that cannot be written, as in a sandbox, is no
    error: the result is returned with the reason under "not_recorded".
    """
    root = Path(root)
    begin = time.monotonic()
    started = datetime.now(timezone.utc).isoformat(timespec="seconds")
    reg = registry.load(root)
    checks = reg.for_tier(tier)
    base_ref = reg.settings.base_ref

    # If this run is killed half-way, an older pass must not stand in for it.
    not_recorded = ""
    try:
        evidence.discard(root, tier)
        evidence.try_writing(root)
    except HarnessError as exc:
        if must_record:
            raise
        not_recorded = str(exc)

    head = fingerprint.head_commit(root)
    if not not_recorded:
        fingerprint.remember_base(root, base_ref)
    bases = fingerprint.comparison_bases(root, base_ref, tier)
    # Hash first: an edit made after this either shows up in the list of changed
    # files or makes the tree unstable.
    stats = fingerprint.stat_state(root)
    before = fingerprint.tree_hash(root)
    valid_through = evidence.valid_through(root, reg.settings)
    changed: list[str] = []
    if not all_checks and any(c.paths for c in checks):
        changed = fingerprint.changed_files(root, base_ref, tier)

    results = []
    out_of_time = False
    for check in checks:
        if check.paths and not all_checks and not any(matches_any(f, check.paths) for f in changed):
            note = "skipped: no changed file matches its paths"
            if head and not fingerprint.ref_exists(root, base_ref):
                note += f" (base_ref {base_ref} not found, so only uncommitted changes count)"
            results.append(_result(check, "skip", None, 0.0, note))
            continue

        limit = check.timeout_seconds or reg.settings.check_timeout_seconds
        cut_short = False
        if deadline_s is not None:
            remaining = deadline_s - (time.monotonic() - begin)
            if remaining <= 0:
                out_of_time = True
                results.append(_result(check, "skip", None, 0.0, BUDGET_SKIP))
                continue
            cut_short = remaining < limit
            limit = min(limit, remaining)

        outcome = run_command(check.run, root, limit)
        status = _status(check, outcome)
        text = "" if status == "pass" else tail(outcome.output)
        if outcome.flooded:
            text = tail(f"{outcome.output.rstrip()}\nstopped after {outcome.duration_s:.1f}s: "
                        f"more than {MAX_OUTPUT_BYTES // 1_000_000} MB of output")
        elif status in ("fail", "warn") and isinstance(check.run, str) and outcome.exit_code == _SIGPIPE:
            text = tail(f"{outcome.output.rstrip()}\nexit {_SIGPIPE}: probably a part of a pipe such as `head` "
                        "or `grep -q` stopped reading before the part in front of it had ended")
        if status == "timeout":
            why = f"the tier's {deadline_s:g}s budget ran out" if cut_short else f"limit {limit:g}s"
            text = tail(f"{outcome.output.rstrip()}\nstopped after {outcome.duration_s:.1f}s: {why}")
        code = None if outcome.timed_out or outcome.flooded or not outcome.started else outcome.exit_code
        result = _result(check, status, code, outcome.duration_s, text)
        if status == "pass" and _is_proof(check):
            verdict = tail(outcome.output, max_lines=1)
            if verdict.startswith(("proved:", "weak proof:", "nothing to prove:")):
                result["proof"] = verdict
        results.append(result)

    # An edit that was undone leaves the same hash, but the checks may have seen it.
    after = fingerprint.tree_hash(root)
    expected = [glob for check, result in zip(checks, results) if result["status"] != "skip"
                for glob in check.rewrites]
    touched = [name for name in fingerprint.touched(stats, fingerprint.stat_state(root))
               if not matches_any(name, expected)]
    stable = after == before and not touched
    overall = _overall(results, stable and not evidence.expired(valid_through), out_of_time)
    held_by: list[str] = []
    if overall == "pass" and not not_recorded and fingerprint.head_commit(root) == head:
        # A fast pass says nothing about checks that only the full tier has.
        everything_ran = all(check in checks for check in reg.for_tier("full"))
        held_by = fingerprint.advance_base(root, base_ref, registry.TIERS if everything_ran else ("fast",))
    record = {
        "schema": evidence.SCHEMA,
        "tier": tier,
        "tree": before,
        "tree_stable": stable,
        "touched_files": touched[:MAX_TOUCHED],
        "head": head,
        "bases": bases,
        "base_ref": base_ref,
        "base_ref_resolved": fingerprint.base_ref_resolved(root, base_ref),
        "base_held_by": held_by[:5],
        "base_ref_local": fingerprint.is_local_base(root, base_ref),
        "started": started,
        "duration_s": round(time.monotonic() - begin, 2),
        "overall": overall,
        "results": results,
    }
    if valid_through:
        record["valid_through"] = valid_through
    if not_recorded:
        record["not_recorded"] = not_recorded
    else:
        evidence.save(root, record)
    return record


def _is_proof(check: registry.Check) -> bool:
    args = check.run.split() if isinstance(check.run, str) else check.run
    return check.name == "prove" or any(
        arg.endswith("cli.py") and command == "prove" for arg, command in zip(args, args[1:]))


def _status(check: registry.Check, outcome: CommandResult) -> str:
    if not outcome.started:
        return "error"
    if outcome.timed_out:
        return "timeout"
    if outcome.exit_code == 0:
        return "pass"
    if outcome.exit_code == EXIT_USAGE and _is_proof(check):
        return "error"
    if isinstance(check.run, str) and outcome.exit_code in _SHELL_CANNOT_START:
        return "error"
    return "fail" if check.blocking else "warn"


def _overall(results: list[dict[str, Any]], stable: bool, out_of_time: bool) -> str:
    if any(r["blocking"] and r["status"] in ("fail", "timeout", "error") for r in results):
        return "fail"
    # No results at all: no check is enabled, so nothing can have passed.
    return "pass" if results and stable and not out_of_time else "unverified"


def _result(
    check: registry.Check, status: str, exit_code: int | None, duration_s: float, text: str
) -> dict[str, Any]:
    return {
        "name": check.name,
        "tier": check.tier,
        "status": status,
        "blocking": check.blocking,
        "exit_code": exit_code,
        "duration_s": round(duration_s, 2),
        "output_tail": text,
        "fix": check.fix,
    }


def summary(record: dict[str, Any]) -> str:
    """Short text for people and agents: details only where action is needed."""
    label = f" - {evidence.NONE_APPLIED}" if evidence.none_applied(record) else ""
    lines = [f"check {record['tier']}: {record['overall'].upper()}{label} ({record['duration_s']:.1f}s)"]
    for r in record["results"]:
        if r["status"] == "skip":
            lines.append(f"  skip     {r['name']} - {r['output_tail']}")
            continue
        extra = f", exit {r['exit_code']}" if r["exit_code"] else ""
        extra += "" if r["blocking"] else ", non-blocking"
        lines.append(f"  {r['status']:<8} {r['name']} ({r['duration_s']:.1f}s{extra})")
        if r.get("proof"):
            lines.append(f"    {one_line(r['proof'])}")
        if r["status"] != "pass":
            lines += [f"    | {line}" for line in r["output_tail"].splitlines()]
            if r["fix"]:
                lines.append(f"    fix: {r['fix']}")
    if not record["results"]:
        lines.append(f"  No checks are enabled for the {record['tier']} tier, so nothing was verified. "
                     "Ask a person to enable some in agent/checks.toml.")
    elif not any(r["status"] != "skip" for r in record["results"]):
        lines.append("  WARNING: no check ran, so nothing was verified.")
    if record["base_ref_resolved"] is False:
        lines.append(f"  WARNING: {evidence.unresolved_base(record)}")
    if evidence.expired(record.get("valid_through")):
        lines.append("  An allowance or document review reached its deadline. Run the checks again.")
    if record["base_held_by"]:
        lines.append("  This commit is not remembered as passed, because files differ from it "
                     f"({one_line(', '.join(record['base_held_by']))}). Commit, ignore or remove them.")
    if not record["tree_stable"]:
        names = ", ".join(one_line(name) for name in record["touched_files"])
        lines.append(
            f"  Files changed while the checks ran{names and f' ({names})'}, so the result does not count. "
            "An edit that was undone counts too, and so does writing the same content again. If a check does "
            "that to generated code, a person can name those files in `rewrites` of that check. "
            "Run again; if it repeats, a check writes files that are not gitignored, or writes "
            "into a folder behind a link. List that link in settings.fingerprint_exclude."
        )
    if record.get("not_recorded"):
        how = ("the stop hook runs the fast tier again and records it" if record["tier"] == "fast" else
               "the stop hook records only the fast tier, so a person has to run this one outside")
        lines.append(f"  NOT RECORDED: {one_line(record['not_recorded'])}. This is normal in a sandbox: {how}. "
                     "Any stored record is from an earlier run.")
    return "\n".join(lines)


@command
def main(argv: list[str]) -> int:
    parser = ArgumentParser(prog="check", description="Run the checks of a tier.")
    parser.add_argument("--tier", choices=registry.TIERS, required=True)
    parser.add_argument("--json", action="store_true", help="print the evidence record")
    parser.add_argument("--all", action="store_true", help="also run checks whose paths did not change")
    args = parser.parse_args(argv)
    record = run_tier(repo_root(), args.tier, all_checks=args.all, must_record=False)
    print(json.dumps(record, indent=2) if args.json else summary(record))
    return EXIT_OK if record["overall"] == "pass" else EXIT_FAILED
