"""Delivery metrics from merged pull requests, read through the GitHub CLI.

Four numbers: merged count, median time to merge, share of merged PRs that
needed a follow-up fix or revert, and share authored by the agent.

How they are worked out (all heuristics; use them for trends, not targets):

* Time to merge runs from PR creation to merge.
* PR A "needed a follow-up" when a later PR B merged within the window (14 days
  by default) and both of these hold:
    1. B looks like a fix or revert, by title ("Revert ...", "fix: ...",
       "Hotfix ...", "... regression ...") or by label (see FIX_LABELS);
    2. B points at A: its title or body mentions #A, owner/repo#A or A's URL, or
       its title is Revert "<A's title>" and A is the latest with that title. If
       B has GitHub's line "Reverts owner/repo#N", only that counts. References to
       another repository, such as upstream release notes in a dependency update,
       do not count.
  A fix PR that never mentions the PR it repairs is missed, so read the result
  as a lower bound. PRs younger than the window are left out of this share,
  because their follow-up may still be coming.
* A PR is the agent's when its author is in the agent logins or it carries an
  agent label. If agents open PRs under a person's account, label those PRs.

`fetch` is the only function that runs `gh`; everything else is pure.
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
import subprocess
import sys
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone

FIELDS = "number,title,body,url,author,labels,createdAt,mergedAt"
FIX_TITLE = re.compile(r"^\W*(revert|hotfix|bugfix|fix(es|ed)?)\b|\bregression\b", re.IGNORECASE)
FIX_LABELS = {"bug", "bugfix", "fix", "hotfix", "regression", "revert"}
# `gh` shows a GitHub App author as "app/<name>". Override with --agent-login.
AGENT_LOGINS = ("app/claude", "app/chatgpt-codex-connector")
AGENT_LABELS = ("agent",)
SEARCH_CAP = 1000  # GitHub search returns no more, whatever --limit says
# A Markdown or HTML link. Its text can be "#12" while it points elsewhere.
LINK = re.compile(
    r"\[[^\[\]\n]{0,300}\]\(([^()\s]+)[^()\n]{0,300}\)"
    r"|<a\s[^<>]{0,300}?href=[\"']([^\"'<>]+)[^<>]{0,300}>.{0,300}?</a>",
    re.IGNORECASE | re.DOTALL,
)


REVERTS = re.compile(r"^[ \t]*Reverts[ \t]+([\w.-]+/[\w.-]+)?#(\d+)[ \t.]*\r?$", re.IGNORECASE | re.MULTILINE)


class MetricsError(Exception):
    """A problem the user can fix; the message says how."""


def parse_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _login(value: str) -> str:
    """Treat "name[bot]" (REST API form) and "app/name" (gh form) as the same."""
    value = value.lower()
    return f"app/{value[:-5]}" if value.endswith("[bot]") else value


def _labels(pr: dict) -> set[str]:
    return {label.get("name", "").lower() for label in pr.get("labels") or []}


def is_agent(pr: dict, logins=AGENT_LOGINS, labels=AGENT_LABELS) -> bool:
    author = _login((pr.get("author") or {}).get("login") or "")
    return author in {_login(name) for name in logins} or bool(
        _labels(pr) & {name.lower() for name in labels}
    )


def looks_like_fix(pr: dict) -> bool:
    return bool(FIX_TITLE.search(pr.get("title") or "")) or bool(_labels(pr) & FIX_LABELS)


def _repository(pr: dict) -> str:
    match = re.fullmatch(r"https?://[^/]+/([^/]+/[^/]+)/pull/\d+", pr.get("url") or "")
    return match[1].lower() if match else ""


def reverted(later: dict) -> set[int]:
    """The pull requests named in the line that GitHub writes into a revert."""
    return {int(match[2]) for match in REVERTS.finditer(later.get("body") or "")
            if (match[1] or "").lower() in ("", _repository(later))}


def refers_to(later: dict, earlier: dict, prs: Iterable[dict] = ()) -> bool:
    """`prs` holds all others: a title can occur more than once."""
    named = reverted(later)
    if named:
        return earlier["number"] in named
    title = later.get("title") or ""
    if earlier.get("title") and title == f'Revert "{earlier["title"]}"' and not any(
        other.get("title") == earlier["title"]
        and parse_time(earlier["mergedAt"]) < parse_time(other["mergedAt"]) < parse_time(later["mergedAt"])
        for other in prs
    ):
        return True
    text = LINK.sub(lambda link: f" {link[1] or link[2]} ", f"{title}\n{later.get('body') or ''}")
    number = earlier["number"]
    patterns = [rf"(?<![\w/&])#{number}(?!\d)"]
    repository = re.fullmatch(r"(https?://[^/]+/([^/]+/[^/]+))/pull/\d+", earlier.get("url") or "")
    if repository:
        address, name = map(re.escape, repository.groups())
        patterns += [rf"{address}/(?:pull|issues)/{number}(?!\d)",
                     rf"(?<![\w./-]){name}#{number}(?!\d)"]
    return any(re.search(pattern, text, re.IGNORECASE) for pattern in patterns)


def needed_follow_up(pr: dict, prs: list[dict], window: timedelta) -> bool:
    merged = parse_time(pr["mergedAt"])
    return any(
        other["number"] != pr["number"]
        and merged < parse_time(other["mergedAt"]) <= merged + window
        and looks_like_fix(other)
        and refers_to(other, pr, prs)
        for other in prs
    )


def _share(part: int, whole: int) -> float | None:
    return part / whole if whole else None


def compute(
    prs: list[dict],
    now: datetime,
    window_days: int = 14,
    agent_logins=AGENT_LOGINS,
    agent_labels=AGENT_LABELS,
) -> dict:
    """Return the metrics for a list of PRs in `gh pr list --json` form."""
    merged = [pr for pr in prs if pr.get("mergedAt")]
    window = timedelta(days=window_days)
    hours = [
        (parse_time(pr["mergedAt"]) - parse_time(pr["createdAt"])).total_seconds() / 3600
        for pr in merged
    ]
    settled = [pr for pr in merged if parse_time(pr["mergedAt"]) + window <= now]
    followed = [pr["number"] for pr in settled if needed_follow_up(pr, merged, window)]
    agent = sum(is_agent(pr, agent_logins, agent_labels) for pr in merged)
    return {
        "merged": len(merged),
        "median_hours_to_merge": statistics.median(hours) if hours else None,
        "follow_up_window_days": window_days,
        "follow_up_eligible": len(settled),
        "follow_up_prs": sorted(followed),
        "follow_up_share": _share(len(followed), len(settled)),
        "agent_authored": agent,
        "agent_share": _share(agent, len(merged)),
    }


def _percent(share: float | None) -> str:
    return "n/a" if share is None else f"{share:.0%}"


def _duration(hours: float | None) -> str:
    if hours is None:
        return "n/a"
    return f"{hours:.1f} hours" if hours < 48 else f"{hours / 24:.1f} days"


def render(result: dict, days: int) -> str:
    numbers = ", ".join(f"#{n}" for n in result["follow_up_prs"])
    return "\n".join(
        [
            f"Merged PRs (last {days} days): {result['merged']}",
            f"Median time to merge: {_duration(result['median_hours_to_merge'])}",
            f"Follow-up fix or revert within {result['follow_up_window_days']} days: "
            f"{_percent(result['follow_up_share'])} "
            f"({len(result['follow_up_prs'])} of {result['follow_up_eligible']} old enough to judge)"
            + (f": {numbers}" if numbers else ""),
            f"Authored by the agent: {_percent(result['agent_share'])} "
            f"({result['agent_authored']} of {result['merged']})",
        ]
    )


def parse_prs(text: str) -> list[dict]:
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise MetricsError(f"gh returned output that is not JSON: {exc}") from exc
    if not isinstance(data, list):
        raise MetricsError("gh returned JSON that is not a list of pull requests.")
    return data


def fetch(since: str, limit: int) -> list[dict]:
    """Run `gh` for PRs merged on or after `since` (YYYY-MM-DD)."""
    command = [
        "gh", "pr", "list", "--state", "merged", "--limit", str(limit),
        "--search", f"merged:>={since}", "--json", FIELDS,
    ]  # fmt: skip
    try:
        done = subprocess.run(
            command, capture_output=True, encoding="utf-8", errors="replace", timeout=120
        )
    except FileNotFoundError as exc:
        raise MetricsError(
            "The GitHub CLI (gh) is not installed. Install it from https://cli.github.com, "
            "then run: gh auth login"
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise MetricsError("gh did not answer within 120 seconds.") from exc
    if done.returncode != 0:
        detail = done.stderr.strip()[-500:]
        # gh documents exit code 4 for "authentication required".
        if done.returncode == 4 or "gh auth login" in detail:
            raise MetricsError(f"gh is not signed in. Run: gh auth login\n{detail}")
        raise MetricsError(f"gh failed with exit code {done.returncode}: {detail}")
    return parse_prs(done.stdout)


def _positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return number


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="metrics", description="Merged-PR metrics from GitHub.")
    parser.add_argument("--days", type=_positive, default=90, help="look back this far (default 90)")
    parser.add_argument("--window", type=_positive, default=14, help="follow-up window in days")
    parser.add_argument("--limit", type=_positive, default=1000, help="most PRs to read")
    parser.add_argument("--agent-login", action="append", help="agent author login (repeatable)")
    parser.add_argument("--agent-label", action="append", help="agent PR label (repeatable)")
    parser.add_argument("--json", action="store_true", help="print JSON")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 0 if exc.code in (0, None) else 3

    now = datetime.now(timezone.utc)
    try:
        prs = fetch((now - timedelta(days=args.days)).date().isoformat(), args.limit)
    except MetricsError as exc:
        print(f"metrics: {exc}", file=sys.stderr)
        return 3
    result = compute(
        prs, now, args.window, args.agent_login or AGENT_LOGINS, args.agent_label or AGENT_LABELS
    )
    print(json.dumps(result, indent=2) if args.json else render(result, args.days))
    if SEARCH_CAP <= len(prs) and SEARCH_CAP < args.limit:
        print(f"metrics: GitHub search returns at most {SEARCH_CAP} pull requests, so some are "
              "missing. Use fewer --days.", file=sys.stderr)
    elif len(prs) >= args.limit:
        print(f"metrics: reached --limit {args.limit}; older PRs are missing.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
