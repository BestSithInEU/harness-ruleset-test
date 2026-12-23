"""Has a person approved that this pull request changes the rules?

`harness-guard.yml` runs this, from the default branch, for every pull request. A change
to a protected file needs an approving review of exactly the commit being judged, by one of
`settings.approvers` who is not the author. The list of protected files and the approvers
come from the folder this program is in, never from the pull request.

It only asks GitHub's API. Nothing of the pull request is checked out or run, and its file
and branch names are data: they are never part of a command. Every error is a failure.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import registry
from hook import is_protected
from util import EXIT_FAILED, EXIT_OK, ArgumentParser, HarnessError, command

ROOT = Path(__file__).resolve().parents[2]
# Protected here whatever the settings say: they decide what is judged, and by whom.
ALWAYS = [
    "agent/", ".claude/", ".codex/", ".agents/", ".github/workflows/", ".github/actions/",
    ".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS", ".github/ruleset*.json",
]
MAX_REVIEW_PAGES = 100
MAX_SHOWN = 50
DECISIONS = ("APPROVED", "CHANGES_REQUESTED", "DISMISSED")  # a comment does not change the last one


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None  # it would take the token along


class GitHub:
    def __init__(self, url: str, repository: str, token: str) -> None:
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", repository):
            raise HarnessError("GITHUB_REPOSITORY is not set to owner/name")
        self.base = f"{url.rstrip('/')}/repos/{repository}/"
        self.headers = {"Accept": "application/vnd.github+json", "User-Agent": "agent-harness"}
        if token:
            self.headers["Authorization"] = f"Bearer {token}"
        self.opener = urllib.request.build_opener(_NoRedirect)

    def get(self, path: str, **query: int) -> Any:
        url = self.base + urllib.parse.quote(path, safe="/.") + ("?" + urllib.parse.urlencode(query) if query else "")
        for attempt in range(3):
            try:
                with self.opener.open(urllib.request.Request(url, headers=self.headers), timeout=30) as reply:
                    return json.loads(reply.read())
            except urllib.error.HTTPError as exc:
                if exc.code < 500 or attempt == 2:
                    raise HarnessError(f"GitHub answered {exc.code} to {path!r}") from exc
            except (OSError, ValueError) as exc:
                if attempt == 2:
                    raise HarnessError(f"GitHub gave no usable answer to {path!r}: {exc}") from exc
            time.sleep(attempt + 1)
        raise AssertionError("not reached")


# --- what the pull request changes -----------------------------------------


def changed_files(github: GitHub, base: str, head: str) -> set[str]:
    """Every path that differs between `head` and where it left `base`, under its old and its
    new name. From the two file trees, because GitHub lists at most 3,000 changed files."""
    # The three dots mean: from the merge-base on.
    left = github.get(f"compare/{base}...{head}", per_page=1)["merge_base_commit"]
    old, new = _sha(left["commit"]["tree"]["sha"]), _sha(github.get(f"git/commits/{head}")["tree"]["sha"])
    before, after = (_tree(github, sha, recursive=True) for sha in (old, new))
    if before is not None and after is not None:
        return _differing(before, after)
    return _walk(github, old, new)


def _tree(github: GitHub, sha: str, recursive: bool = False) -> dict[str, tuple[str, str, str]] | None:
    """path -> (type, mode, sha), or None if there are too many for one answer."""
    answer = github.get(f"git/trees/{sha}", **({"recursive": 1} if recursive else {}))
    if answer["truncated"] is not False:
        return None
    return {item["path"]: (item["type"], item["mode"], item["sha"]) for item in answer["tree"]
            if not (recursive and item["type"] == "tree")}


def _differing(old: dict[str, Any], new: dict[str, Any]) -> set[str]:
    return {path for path in old.keys() | new.keys() if old.get(path) != new.get(path)}


def _walk(github: GitHub, old: str | None, new: str | None, prefix: str = "") -> set[str]:
    """The same for a repository too large for one answer: only into folders that differ."""
    before, after = (_tree(github, sha) if sha else {} for sha in (old, new))
    if before is None or after is None:
        raise HarnessError(f"the folder {prefix!r} is too large for GitHub's API, so it cannot be judged")
    found = set()
    for name in _differing(before, after):
        sides = before.get(name), after.get(name)
        found |= {prefix + name for side in sides if side and side[0] != "tree"}
        old_folder, new_folder = (side[2] if side and side[0] == "tree" else None for side in sides)
        if old_folder or new_folder:
            found |= _walk(github, old_folder, new_folder, f"{prefix}{name}/")
    return found


# --- who approved it -------------------------------------------------------


def verdicts(reviews: list[dict[str, Any]], head: str, author: str, approvers: list[str]
             ) -> tuple[list[str], list[str]]:
    """(who approved `head`, who asked for changes), of the approvers. The last decision of each
    person counts. A push after an approval makes it one of another commit."""
    allowed = {login.casefold() for login in approvers} - {author.casefold()}
    last: dict[str, dict[str, Any]] = {}
    for review in reviews:  # GitHub lists them in the order in which they were made
        login = ((review.get("user") or {}).get("login") or "").casefold()  # no user: a deleted account
        if login in allowed and review.get("state") in DECISIONS:
            last[login] = review
    return (sorted(who for who, review in last.items()
                   if review["state"] == "APPROVED" and review.get("commit_id") == head),
            sorted(who for who, review in last.items() if review["state"] == "CHANGES_REQUESTED"))


def _reviews(github: GitHub, number: int) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for page in range(1, MAX_REVIEW_PAGES + 1):
        items = github.get(f"pulls/{number}/reviews", per_page=100, page=page)
        if not isinstance(items, list):
            raise HarnessError("GitHub's list of reviews is not a list")
        found += items
        if len(items) < 100:
            return found
    raise HarnessError("too many reviews to read them all")


# --- judging ---------------------------------------------------------------


def _sha(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", value):
        raise HarnessError("not a commit id where GitHub should give one")
    return value


def _subject(github: GitHub, event: dict[str, Any]) -> tuple[int, str, list[tuple[str, str]]]:
    """(number, commit that needs the approval, pairs of (base, head) to compare)."""
    default = event["repository"]["default_branch"]
    if "merge_group" in event:
        # The queue tests each pull request together with those before it, in a branch that is
        # named after it. Its own last commit is what a person approved. What it does to those
        # before it is compared: its branch need not be up to date here, and then can have
        # more than one merge-base, of which GitHub shows one.
        group = event["merge_group"]
        found = re.search(r"/pr-(\d+)-[0-9a-f]+$", group["head_ref"])
        if not found:
            raise HarnessError("the merge queue's branch does not name a pull request")
        number = int(found[1])
        head = _sha(github.get(f"pulls/{number}")["head"]["sha"])
        return number, head, [(default, head), (_sha(group["base_sha"]), _sha(group["head_sha"]))]
    pull = event["pull_request"]
    # A check belongs to a commit, not to a pull request. If this one passed because it was
    # compared with another branch, that would count for the default branch as well.
    head = _sha(pull["head"]["sha"])
    return int(pull["number"]), head, [(branch, head) for branch in sorted({default, pull["base"]["ref"]})]


def _is_rule(name: str, protected: list[str]) -> bool:
    if is_protected(name, protected + [entry.rstrip("/") for entry in protected], ignore_case=True):
        return True
    # Only files, links and submodules are listed here. One in the place of a folder that has a
    # protected file, such as `.config`, can bring that file from anywhere.
    return any(entry.casefold().startswith(name.casefold() + "/") for entry in protected)


def _show(name: str) -> str:
    # Quoted: a line break or "##[" in a file name could give the runner a command.
    return ascii(name).replace("##[", "# #[")


def judge(github: GitHub, event: dict[str, Any], settings: registry.Settings) -> int:
    number, head, comparisons = _subject(github, event)
    protected = ALWAYS + settings.protected_paths  # acceptance_paths are among them
    touched = sorted({name for pair in comparisons for name in changed_files(github, *pair)
                      if _is_rule(name, protected)})
    if not touched:
        print("No protected file changed, so nobody has to approve that.")
        return EXIT_OK
    print(f"Pull request {number} changes files that decide what has to pass:")
    for name in touched[:MAX_SHOWN]:
        print(f"  {_show(name)}")
    if len(touched) > MAX_SHOWN:
        print(f"  ... and {len(touched) - MAX_SHOWN} more")
    if not settings.approvers:
        print("\n::error title=harness-guard::This changes protected files, and nobody may approve that yet. "
              "A person sets approvers in agent/checks.toml on the default branch.")
        print("Write the GitHub logins of people, not of an agent: approvers = [\"login\"] under [settings]. The "
              "list on the default branch counts, so an administrator has to merge that one change past this check. "
              "ruleset.json lets nobody do that: switch the ruleset off for that one merge.")
        return EXIT_FAILED
    author = (github.get(f"pulls/{number}").get("user") or {}).get("login") or ""
    approved, against = verdicts(_reviews(github, number), head, author, settings.approvers)
    if approved and not against:
        print(f"\nApproved for commit {head} by {', '.join(approved)}.")
        return EXIT_OK
    if against:
        print(f"\n{', '.join(against)} asked for changes. That counts until they approve, or it is dismissed.")
    able = [login for login in settings.approvers if login.casefold() != author.casefold()]
    print(f"\n::error title=harness-guard::This changes protected files. It needs an approving review of commit "
          f"{head[:12]} by one of: {', '.join(able) or 'nobody but the author is in approvers'}. "
          "This runs again after a review.")
    print("The approval is for this commit only: a later push needs a new one. If this "
          "does not start again within a few minutes after a review, press `Re-run failed jobs` in this run.")
    return EXIT_FAILED


@command
def main(argv: list[str]) -> int:
    ArgumentParser(prog="approval", description="For GitHub Actions: fail if a pull request changes protected "
                   "files without the approval of one of settings.approvers.").parse_args(argv)
    if not os.environ.get("GITHUB_EVENT_PATH"):
        raise HarnessError("this runs in GitHub Actions only: GITHUB_EVENT_PATH is not set")
    try:
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
        github = GitHub(os.environ.get("GITHUB_API_URL") or "https://api.github.com",
                        os.environ.get("GITHUB_REPOSITORY", ""), os.environ.get("GITHUB_TOKEN", ""))
        return judge(github, event, registry.load(ROOT).settings)
    except (OSError, ValueError, LookupError, TypeError, AttributeError) as exc:
        raise HarnessError(f"the event or an answer of GitHub is not as expected: {exc!r}") from exc


if __name__ == "__main__":
    sys.dont_write_bytecode = True
    raise SystemExit(main(sys.argv[1:]))
