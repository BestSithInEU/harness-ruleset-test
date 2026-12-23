"""Look for setup problems. Prints one line per finding and never raises."""

from __future__ import annotations

import base64
import json
import os
import posixpath
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import quote, urlsplit

import fingerprint
import registry
from util import (
    EXIT_OK, EXIT_USAGE, REGISTRY_PATH, STATE_DIR, ArgumentParser, HarnessError, command, glob_match,
    matches_any, repo_root, run_command, tail,
)

CLAUDE_HOOKS = ".claude/settings.json"
CODEX_HOOKS = ".codex/hooks.json"
HOOK_FILES = (CLAUDE_HOOKS, CODEX_HOOKS)
CLAUDE_LOCAL = ".claude/settings.local.json"
WORKFLOW = ".github/workflows/ci.yml"
GUARD = ".github/workflows/harness-guard.yml"
ACTIONS_APP_ID = 15368  # github.com only. An Enterprise Server can have a different id.
SOLO_RULESET = ".github/ruleset-solo.json"
OPTIONAL_DIR = "agent/install-optional"
PRE_PUSH = f"{OPTIONAL_DIR}/pre-push"
STATE_FOLDERS = (f"{STATE_DIR}/evidence", f"{STATE_DIR}/hook")
WORKTREES = ".claude/worktrees"  # where Claude Code puts its worktrees
# GitHub reads the first of these that exists and ignores the others.
CODEOWNERS_FILES = (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS")
CLI_PATH = r"agent[/\\]kit[/\\]cli\.py[\"']?"
HOOK_PATH = r"agent[/\\]kit[/\\](?:cli\.py[\"']?\s+hook|hook\.\w+[\"']?(?:\s+hook)?)"  # or a script that starts it
# The first form is a call, the second a task of the mise.toml that the harness ships.
CHECK_CALL = rf"(?:{CLI_PATH}\s+check\b|\bmise\s+(?:run\s+|r\s+)?check(?:-full)?(?![\w-]))"
NOT_AT_THE_TOP = ("the harness is not in the top folder of the git repository. GitHub reads .github/ and "
                  "CODEOWNERS only there, so nothing of it is enforced; copy them to the top")

DEFAULT_HOOK_TIMEOUT = 600  # seconds, in both agents
# Hashing, starting up and reporting also take time inside the hook's limit.
HOOK_TIMEOUT_MARGIN = 30
# Words the shell itself provides, so they are never on PATH.
SHELL_WORDS = {
    "cd", "set", "export", "if", "for", "while", "test", "[", "{", "(", "!", ".", "source",
    "echo", "exit", "true", "false", "call", "exec", "eval", "dir", "type", "command",
}


def _say(level: str, text: str) -> None:
    print(f"{level:<5} {text}")


def first_word(run: str | list[str]) -> str | None:
    """The program a check starts, or None if that cannot be told."""
    if isinstance(run, list):
        return run[0]
    try:
        words = shlex.split(run, posix=os.name != "nt")
    except ValueError:
        return None
    for word in words:
        if not re.match(r"[A-Za-z_]\w*=", word):  # skip VAR=value prefixes
            return word.strip('"').rstrip(";")
    return None


def _found(root: Path, word: str) -> bool:
    if "/" in word or "\\" in word:
        return shutil.which(str(root / word)) is not None
    return shutil.which(word) is not None


def _check_python(root: Path) -> None:
    version = ".".join(str(n) for n in sys.version_info[:3])
    ok = sys.version_info >= (3, 11)
    _say("ok" if ok else "FAIL", f"Python {version}" + ("" if ok else ": 3.11 or later is needed"))


def _check_git(root: Path) -> None:
    if shutil.which("git") is None:
        _say("warn", "git: not found on PATH")
    elif fingerprint.head_commit(root) is None:
        _say("warn", "git: available, but this is not a repository with a commit")
    else:
        _say("ok", "git: available")


def _check_commands(root: Path, reg: registry.Registry) -> None:
    for check in reg.for_tier("full"):
        word = first_word(check.run)
        if word is None:
            _say("warn", f"check '{check.name}': cannot tell which program it starts")
        elif word in SHELL_WORDS or word.startswith("("):
            _say("ok", f"check '{check.name}': starts with a shell word ({word}), not looked up")
        elif _found(root, word):
            _say("ok", f"check '{check.name}': {word} found")
        else:
            _say("warn", f"check '{check.name}': {word} is not on PATH")
        for pattern in check.paths:
            if "/" not in pattern and any(c in pattern for c in "*?["):
                _say("warn", f"check '{check.name}': paths '{pattern}' matches only files in the "
                             f"root folder; use '**/{pattern}' for any depth")
    for tier in registry.TIERS:
        if not reg.for_tier(tier):
            _say("warn", f"{tier} tier: no enabled checks, so it is always unverified and 'check' fails")


def _gh(root: Path, *args: str) -> Any:
    try:  # only stdout: gh writes hints to stderr
        done = subprocess.run(["gh", *args], cwd=root, stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise HarnessError(f"gh did not run: {exc}") from exc
    if done.returncode != 0:
        raise HarnessError(" ".join(tail(done.stderr.decode("utf-8", "replace"), 2, 200).split()) or "no answer")
    return json.loads(done.stdout)


def _check_github(root: Path) -> str:
    """Whether GitHub enforces what the rest only advises: "yes", "partly", "no" or "unknown"."""
    try:
        repo = _gh(root, "repo", "view", "--json", "nameWithOwner,defaultBranchRef,visibility,url")
        name, branch = repo["nameWithOwner"], repo["defaultBranchRef"]["name"]
        host = urlsplit(repo["url"]).netloc.lower()
        if not host:
            raise HarnessError("cannot identify the GitHub host")
        app = ACTIONS_APP_ID
        if host != "github.com":
            app = _gh(root, "api", "apps/github-actions", "--hostname", host)["id"]
        if type(app) is not int or app <= 0:
            raise HarnessError(f"cannot identify the GitHub Actions app on {host}")
        ref = quote(branch, safe="")
        rules = _gh(root, "api", f"repos/{name}/rules/branches/{ref}", "--hostname", host)
        classic = _gh(root, "api", f"repos/{name}/branches/{ref}", "--hostname", host).get("protected") is True
    except (HarnessError, ValueError, KeyError, TypeError) as exc:
        _say("warn", f"GitHub: could not be asked: {exc}")
        return "unknown"
    problems = github_problems(rules, classic, app)
    public = repo.get("visibility") == "PUBLIC" and host == "github.com"
    if public:
        _say("note", "GitHub: confirm the Actions event policy allows pull_request_target and check harness-guard "
                     "on a test pull request (setup step 8)")
    if not (root / GUARD).is_file():
        problems.append(f"{GUARD} is missing locally")
    elif problem := _guard_run_problem(root, name, public, host):
        problems.append(problem)
    _check_bypass(root, name, rules, host)
    try:
        errors = _gh(root, "api", f"repos/{name}/codeowners/errors", "--hostname", host)["errors"]
        if errors:
            lines = sorted({error.get("line", 0) for error in errors})
            problems.append(f"CODEOWNERS has lines that GitHub ignores: {', '.join(map(str, lines[:10]))}; "
                            "the owner may not exist or may lack write access")
    except (HarnessError, ValueError, KeyError, TypeError) as exc:
        problems.append(f"could not verify CODEOWNERS: {exc}")
    for problem in problems:
        _say("warn", f"GitHub: {branch}: {problem}")
    if not problems and not _local_gate_ready(root):
        _say("warn", "GitHub: the required rules exist, but the local workflows, approvers or owners need attention")
        return "partly"
    if not problems:
        _say("ok", f"GitHub: {branch} requires code-owner review, check-full and harness-guard")
        return "yes"
    if not rules and classic:
        return "unknown"
    return "partly" if any(check.get("context") == "check-full" for check in _required_checks(rules)) else "no"


def _guard_run_problem(root: Path, name: str, public: bool, host: str) -> str | None:
    """A merge queue run says nothing about whether the guard starts on ordinary pull requests."""
    path = f"repos/{name}/actions/workflows/{Path(GUARD).name}"
    try:
        state = _gh(root, "api", path, "--hostname", host)["state"]
        if state != "active":
            return f"harness-guard is not active on GitHub ({state})"
        runs = _gh(root, "api", f"{path}/runs?event=pull_request_target&per_page=1",
                   "--hostname", host)["workflow_runs"]
        if runs:
            conclusion = runs[0]["conclusion"]
            if conclusion not in ("success", "failure"):  # failure can be an ordinary request for approval
                return f"could not confirm harness-guard ran on the latest pull request ({conclusion or 'in progress'})"
            # The job and step checks below read the local workflow. A successful run can include
            # skipped jobs, so it is insufficient if the default branch runs a different workflow.
            file = _gh(root, "api", f"repos/{name}/contents/{GUARD}", "--hostname", host)
            if file["encoding"] != "base64":
                return f"could not read {GUARD} on the default branch"
            content = base64.b64decode(file["content"]).decode("utf-8").replace("\r\n", "\n")
            if content != (root / GUARD).read_text(encoding="utf-8"):
                return f"{GUARD} on the default branch differs from the workflow checked here"
            return None
        if public and _gh(root, "api", f"repos/{name}/actions/policies", "--hostname", host,
                          "-H", "X-GitHub-Api-Version: 2026-03-10")["total_count"] == 0:
            return ("no harness-guard run or repository Actions policy found. Check inherited policies and "
                    ".github/actions-policy.json (setup step 8)")
        return "no pull_request_target run of harness-guard found. Verify it on a test pull request (setup step 8)"
    except (HarnessError, OSError, ValueError, LookupError, TypeError) as exc:
        return f"could not verify harness-guard on GitHub: {exc}"


def _check_bypass(root: Path, name: str, rules: list[dict[str, Any]], host: str) -> None:
    for number in sorted({rule["ruleset_id"] for rule in rules if rule.get("ruleset_id")}):
        try:
            may = _gh(root, "api", f"repos/{name}/rulesets/{number}", "--hostname", host).get("current_user_can_bypass")
        except (HarnessError, ValueError, AttributeError):
            continue
        if may not in (None, "never"):
            _say("note", "GitHub: the account that gh uses here may bypass the rules"
                         + (" in a pull request" if may == "pull_requests_only" else "")
                         + ". So can an agent that works with it: give the agent an account of its own")


def _required_checks(rules: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [check for rule in rules if rule.get("type") == "required_status_checks"
            for check in (rule.get("parameters") or {}).get("required_status_checks", [])]


def github_problems(rules: list[dict[str, Any]], classic: bool, actions_app: int = ACTIONS_APP_ID) -> list[str]:
    if not rules:
        if classic:
            return ["protected by a classic rule, which is not looked into; compare it with .github/ruleset.json"]
        return ["not protected: anyone with write access, an agent too, can merge or push without a check or "
                "review. Apply .github/ruleset.json (setup step 8)"]
    found = {}
    for rule in rules:
        found.setdefault(rule.get("type"), []).append(rule.get("parameters") or {})
    problems = []
    reviews = found.get("pull_request", [])
    if not reviews:
        problems.append("changes do not need a pull request")
    elif not any(item.get("require_code_owner_review") and item.get("required_approving_review_count", 0) > 0
                 for item in reviews):
        problems.append("a code owner's approval is not required")
    for wanted in ("check-full", "harness-guard"):
        checks = [check for check in _required_checks(rules) if check.get("context") == wanted]
        if not checks:
            problems.append(f"the check {wanted} is not required")
        elif not any(check.get("integration_id") == actions_app for check in checks):  # rulesets add up
            problems.append(f"{wanted} must require GitHub Actions as its source (integration_id {actions_app})")
    if reviews and not any(item.get("dismiss_stale_reviews_on_push") or item.get("require_last_push_approval")
                           for item in reviews):
        problems.append("a change can be altered after it was approved")
    if "deletion" not in found:
        problems.append("the branch can be deleted")
    if "non_fast_forward" not in found:
        problems.append("force pushes are allowed")
    return problems


def _check_version(root: Path) -> None:
    import upgrade

    manifest = upgrade.read_manifest(root)
    if manifest is None:
        return _say("note", f"harness: no {upgrade.MANIFEST}, so its version is unknown")
    changed = [name for name, value in manifest.files.items() if upgrade._hash(root / name) not in (value, None)]
    _say("ok", f"harness: version {manifest.version}")
    waiting = list(upgrade.still_pending(root))
    if waiting:
        _say("warn", f"harness: still to merge after an upgrade, see {upgrade.PENDING}: {', '.join(waiting)}")
    if changed:
        _say("note", f"harness: {len(changed)} shipped files were changed here, which an upgrade leaves for "
                     f"you to merge: {', '.join(changed[:5])}{' ...' if len(changed) > 5 else ''}")


def _check_base_ref(root: Path, reg: registry.Registry) -> None:
    ref = reg.settings.base_ref
    if fingerprint.ref_exists(root, ref):
        _say("ok", f"base_ref: {ref} found")
    else:
        return _say("warn", f"base_ref: {ref} not found; only uncommitted changes will count as changed")
    if fingerprint.is_local_base(root, ref):
        _say("warn", f"base_ref: {ref} can be moved by anyone in this clone; the harness remembers here what "
                     "it last compared with, but a remote ref such as origin/main is a firmer base")


# --- installed files; init uses these too ------------------------------------


def inactive(root: Path, name: str) -> list[str]:
    """Why the installed file `name` does not do its job, if that can be told."""
    if name in HOOK_FILES:
        return hook_problems(root, name)
    if name == WORKFLOW:
        return workflow_problems(root)
    if name == GUARD:
        return _guard_problems(root)
    if name in ("AGENTS.md", "CLAUDE.md"):
        return instruction_problems(root, name)
    if name in CODEOWNERS_FILES:
        return owner_problems(root, name)
    return []


def is_below_top(root: Path) -> bool:
    return fingerprint._git(root, "rev-parse", "--show-prefix").stdout.strip() != b""


def top_level(root: Path) -> Path:
    """The top folder of the git repository, or `root` without one."""
    found = fingerprint._git(root, "rev-parse", "--show-toplevel")
    top = found.stdout.decode("utf-8", "surrogateescape").rstrip("\r\n")
    return Path(top) if found.returncode == 0 and top else root


def leads_outside(root: Path, target: Path) -> bool:
    """Whether writing `target` would reach outside the repository, through a link."""
    return not Path(os.path.realpath(target)).is_relative_to(os.path.realpath(root))


def _shipped(name: str) -> str:
    return "agent/install/" + (name.replace(".", "dot-", 1) if name.startswith(".") else name)


def read_json(path: Path) -> dict[str, Any]:
    """The settings in `path`. Raises ValueError with a readable reason."""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except OSError as exc:
        raise ValueError(f"cannot be read ({exc.strerror or exc})") from exc
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"is not valid JSON, so its hooks do not load ({exc})") from exc
    if not isinstance(data, dict):
        raise ValueError("is not a JSON object, so its hooks do not load")
    return data


def _command_text(hook: dict[str, Any]) -> str:
    args = hook.get("args")
    parts = [hook.get("command"), *(args if isinstance(args, list) else [])]
    return " ".join(part for part in parts if isinstance(part, str))


def harness_hooks(config: dict[str, Any], event: str, name: str) -> Iterator[tuple[Any, dict]]:
    """(matcher, hook) for each hook under `event` that runs `cli.py hook <name>`."""
    events = config.get("hooks")
    groups = events.get(event) if isinstance(events, dict) else None
    for group in groups if isinstance(groups, list) else []:
        hooks = group.get("hooks") if isinstance(group, dict) else None
        for hook in hooks if isinstance(hooks, list) else []:
            # A hook in the background cannot block anything.
            if (isinstance(hook, dict) and hook.get("type") == "command" and hook.get("async") is not True
                    and re.search(rf"{HOOK_PATH}\s+{name}\b", _command_text(hook))):
                yield group.get("matcher"), hook


def _matches(matcher: Any, tool: str, exact: bool) -> bool:
    """Whether a matcher covers `tool`. Codex always reads it as a pattern;
    Claude (`exact`) reads one made of plain names as a list of whole names."""
    if matcher in (None, "", "*"):
        return True
    if not isinstance(matcher, str):
        return False
    if exact and re.fullmatch(r"[\w\-, |]+", matcher):
        return tool in re.split(r"\s*[|,]\s*", matcher.strip())
    try:
        return re.search(matcher, tool) is not None
    except re.error:
        return False


def _unguarded_tools(name: str, config: dict[str, Any]) -> list[str]:
    """Edit tools that no harness hook looks at."""
    matchers = [matcher for matcher, _ in harness_hooks(config, "PreToolUse", "pretool")]
    if name == CLAUDE_HOOKS:
        return [tool for tool in ("Edit", "Write", "NotebookEdit")
                if not any(_matches(m, tool, exact=True) for m in matchers)]
    # Codex has one edit tool, which answers to three names.
    names = ("apply_patch", "Edit", "Write")
    covered = any(_matches(m, tool, exact=False) for m in matchers for tool in names)
    return [] if covered else ["apply_patch"]


def hook_problems(root: Path, name: str) -> list[str]:
    """Why the hooks in this file do not guard anything, or not everything."""
    try:
        config = read_json(root / name)
    except ValueError as exc:
        return [str(exc)]
    problems = []
    disabled = config.get("disableAllHooks"), name
    if name == CLAUDE_HOOKS and os.path.lexists(root / CLAUDE_LOCAL):
        try:
            local = read_json(root / CLAUDE_LOCAL)
        except ValueError as exc:
            problems.append(f"may be overridden: {CLAUDE_LOCAL} {exc}")
        else:
            if "disableAllHooks" in local:
                disabled = local["disableAllHooks"], CLAUDE_LOCAL
    if name == CLAUDE_HOOKS and disabled[0] is True:
        problems.append(f"its hooks are off: disableAllHooks is true in {disabled[1]}")

    merge = f"merge by hand from {_shipped(name)}"
    stops = any(harness_hooks(config, "Stop", "stop"))
    unguarded = _unguarded_tools(name, config)
    if not stops and not any(harness_hooks(config, "PreToolUse", "pretool")):
        problems.append(f"does not call the harness; {merge}")
    elif not stops:
        problems.append(f"has no Stop hook that calls the harness; {merge}")
    elif unguarded:
        problems.append(f"has no PreToolUse hook that calls the harness for {', '.join(unguarded)}; {merge}")
    return problems


def _jobs(text: str) -> dict[str, str]:
    """Job name -> its text, for a GitHub workflow in the usual block style."""
    jobs: dict[str, list[str]] = {}
    indent = key = None
    inside = False
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        depth = len(line) - len(line.lstrip())
        if depth == 0:
            inside = re.match(r"jobs:\s*(#|$)", line) is not None
        elif inside:
            indent = depth if indent is None else indent
            if depth <= indent:
                key = line.split(":")[0].strip().strip("\"'")
                jobs[key] = []
            elif key is not None:
                jobs[key].append(line)
    named = {}
    for key, lines in jobs.items():
        # A `name:` directly under the job replaces the key.
        depth = len(lines[0]) - len(lines[0].lstrip()) if lines else 0
        names = [m[1] for line in lines if (m := re.match(rf" {{{depth}}}name:\s*(.*?)\s*(?: #.*)?$", line))]
        named[names[0].strip("\"'") if names else key] = "\n".join(lines)
    return named


def hook_gaps(root: Path, name: str) -> list[str]:
    """What the hook file of this version watches and the installed one does not. An upgrade
    leaves a file that the project changed for a person to merge."""
    try:
        shipped = read_json(root / _shipped(name))
    except ValueError:
        return []  # nothing to compare with
    ours = read_json(root / name)
    gaps = []
    events = shipped.get("hooks")
    for event in events if isinstance(events, dict) else {}:
        for matcher, hook in harness_hooks(shipped, event, r"[\w-]+"):
            match = re.search(rf"{HOOK_PATH}\s+([\w-]+)", _command_text(hook))
            if match is None:
                continue
            called = match[1]
            installed = [found for found, _ in harness_hooks(ours, event, called)]
            if not installed:
                gaps.append(f"{event}: {called}")
            for tool in ("Bash", "mcp__files__write_file"):
                if installed and _matches(matcher, tool, name == CLAUDE_HOOKS) and not any(
                        _matches(found, tool, name == CLAUDE_HOOKS) for found in installed):
                    gaps.append(f"{event}: {called} for {'shell commands' if tool == 'Bash' else 'MCP tools'}")
    return list(dict.fromkeys(gaps))


def _workflow(text: str) -> tuple[str, dict[str, str]]:
    start = re.search(r"^[\"']?on[\"']?:(.*(?:\n(?:[ \t#].*)?)*)", text, re.MULTILINE)
    return re.sub(r"#.*", "", start[1]) if start else "", _jobs(text)


def _workflows(root: Path) -> list[tuple[str, dict[str, str]]]:
    """(what starts it, its jobs) for each workflow."""
    folder = root / ".github" / "workflows"
    found = []
    for path in sorted([*folder.glob("*.yml"), *folder.glob("*.yaml")]):
        if path.is_file():
            found.append(_workflow(path.read_text(encoding="utf-8", errors="replace")))
    return found


def _condition(job: str, key: str) -> str | None:
    """The value of `key` directly under a job or step."""
    lines = job.strip("\n").splitlines()
    depth = len(lines[0]) - len(lines[0].lstrip()) if lines else 0
    values = [m[1] for line in lines if (m := re.match(rf" {{{depth}}}[\"']?{key}[\"']?:\s*(.*?)\s*(?: #.*)?$", line))]
    value = re.sub(r"^([\"'])(.*)\1$", r"\2", values[0]) if values else ""
    return re.sub(r"^\$\{\{\s*(.*?)\s*\}\}$", r"\1", value) or None


def workflow_problems(root: Path) -> list[str]:
    workflows = _workflows(root)
    jobs: dict[str, str] = {}
    for _, found in workflows:
        for name, text in found.items():
            jobs[name] = jobs.get(name, "") + "\n" + text
    problems = []
    if not any(re.search(CHECK_CALL, text) for text in jobs.values()):
        problems.append("no workflow in .github/workflows/ runs the harness check, so CI does not "
                        f"enforce it; copy the job from {_shipped(WORKFLOW)}")
    if "check-full" not in jobs:
        problems.append("no workflow has a job named check-full; the ruleset waits for that name, "
                        "so with it applied no pull request could merge")
    starts = [start for start, found in workflows if "check-full" in found and start]
    if starts and not any(re.search(r"\b(pull_request|merge_group|workflow_call)\b", start) for start in starts):
        problems.append("the workflow with the job check-full does not run on `pull_request`, so pull requests "
                        "never get a result")
    if _condition(jobs.get("check-full", ""), "if") == "false":
        problems.append("the job check-full has `if: false`; GitHub counts a skipped job as passed")
    if any(re.search(CHECK_CALL + r"[^\n]*\|\|\s*(?:true|:|exit 0)(?![\w-])", text) for text in jobs.values()):
        problems.append("the harness check is followed by `|| true` or the like, so its failure does not count")
    return problems


def workflow_notes(root: Path) -> list[str]:
    """What may be meant so: another job can do the work and this one only collect it."""
    jobs = [found for _, found in _workflows(root)]
    gate = next((found["check-full"] for found in jobs if "check-full" in found), "")
    notes = []
    condition = _condition(gate, "if")
    if condition and condition != "false" and not re.search(r"always\(\)|!\s*cancelled\(\)", condition):
        notes.append(f"the job check-full runs only if {condition}. GitHub counts a skipped job as passed")
    if _condition(gate, "continue-on-error") == "true":
        notes.append("the job check-full has `continue-on-error: true`; see that a failure still fails it")
    calls = [line for found in jobs for text in found.values() for line in text.splitlines()
             if re.search(CHECK_CALL, line)]
    if calls and not any(re.search(r"--tier[= ]full|\bcheck-full\b", line) for line in calls):
        notes.append("the harness check runs without `--tier full`, so the slower checks run nowhere")
    return notes


def owner_problems(root: Path, name: str) -> list[str]:
    """Why this CODEOWNERS file does not protect the harness."""
    text = (root / name).read_text(encoding="utf-8", errors="replace")
    rules = [line.split("#")[0].split() for line in text.splitlines()]
    rules = [(words[0], [word for word in words[1:] if "@" in word]) for words in rules if words]
    merge = f"see {_shipped(CODEOWNERS_FILES[0])}"
    if any(owner.startswith("@your-org/") for _, owners in rules for owner in owners):
        return ["still names @your-org/..., which does not exist, and GitHub ignores such lines. Put in your "
                "own teams or users (setup step 6)"]
    open_ = []
    for path in (REGISTRY_PATH, "agent/kit/cli.py", WORKFLOW):
        owners = [owners for pattern, owners in rules if _owns(pattern, path)]
        if not owners or not owners[-1]:  # the last match wins
            open_.append(path)
    return [f"gives no owner to {', '.join(open_)}, so changes there need no code owner's approval; {merge}"
            ] if open_ else []


def _owns(pattern: str, path: str) -> bool:
    if "/" not in pattern.rstrip("/"):
        pattern = f"**/{pattern}"  # a plain name, at any depth
    pattern = pattern.lstrip("/")
    below = [] if pattern.endswith("/*") else [pattern.rstrip("/") + "/"]
    return any(glob_match(path, each) for each in ([] if pattern.endswith("/") else [pattern]) + below)


# --- optional parts ----------------------------------------------------------


def sandbox_paths(root: Path, reg: registry.Registry) -> list[str]:
    """What shell commands must not write to. The sandbox takes no wildcards on Linux. A name
    that does not exist is left out: Claude puts an empty file in its place for each command,
    and a tool would take an empty `pytest.ini` for its settings."""
    found: list[str] = list(STATE_FOLDERS)
    for pattern in reg.settings.protected_paths:
        pattern = re.sub(r"/(\*\*)?$", "", pattern)
        if any(c in pattern for c in "*?["):
            found += [name for name in fingerprint._list_files(root) if matches_any(name, [pattern])]
        elif WORKTREES.startswith(f"{pattern}/") and (root / pattern).is_dir():
            # Agents work in there, and a folder cannot be opened again below a closed one.
            found += sorted({CLAUDE_LOCAL, *(f"{pattern}/{path.name}" for path in (root / pattern).iterdir())}
                            - {WORKTREES})
        elif os.path.lexists(root / pattern):
            found.append(pattern)
    found = list(dict.fromkeys(found))
    return [name for name in found if not any(name.startswith(f"{other}/") for other in found)]


def git_hook_path(root: Path) -> Path:
    """Where git looks for the pre-push hook: core.hooksPath, or .git/hooks."""
    folder = root / fingerprint._git_ok(root, "rev-parse", "--git-path", "hooks").decode(
        "utf-8", "surrogateescape").rstrip("\r\n")
    if folder.name == "_" and folder.parent.name == ".husky":
        folder = folder.parent  # husky writes the inner folder itself and calls the hooks from here
    return Path(os.path.normpath(folder / "pre-push"))


def is_own_hook_folder(root: Path, folder: Path) -> bool:
    common = root / fingerprint._git_ok(root, "rev-parse", "--git-common-dir").decode(
        "utf-8", "surrogateescape").rstrip("\r\n")
    real = os.path.realpath(folder)
    return any(Path(real).is_relative_to(os.path.realpath(place)) for place in (top_level(root), common))


def main_checkout(root: Path) -> Path:
    """Where Claude reads .claude/settings.local.json, also in a worktree."""
    return (fingerprint.worktrees(root, with_harness=False) or [root])[0]


def calls_pre_push(path: Path) -> bool:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return any(PRE_PUSH in line for line in text.splitlines() if not line.lstrip().startswith("#"))


def instruction_problems(root: Path, name: str) -> list[str]:
    try:
        text = (root / name).read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return [f"cannot be read ({exc.strerror or exc})"]
    if name == "AGENTS.md" or _same_file(root / name, root / "AGENTS.md"):
        if re.search(rf"{CLI_PATH}\s+check\b", text):
            return []
        return [f"does not tell agents to run the harness check; merge by hand from {_shipped('AGENTS.md')}"]
    # Claude does not follow imports inside code. It reads a path from the file's own folder.
    text = re.sub(r"```.*?```|`[^`\n]*`", "", text, flags=re.DOTALL)
    folders = {posixpath.dirname(name)}
    if (root / name).is_symlink() and not leads_outside(root, root / name):
        folders.add(Path(os.path.realpath(root / name)).parent.relative_to(os.path.realpath(root)).as_posix())
    imports = re.findall(r"(?<!\S)@((?:[\w.-]+/)*AGENTS\.md)\b", text)
    if any(posixpath.normpath(posixpath.join(folder, path)) == "AGENTS.md" for folder in folders for path in imports):
        return []
    return ["does not import AGENTS.md, so Claude may not see the harness instructions; "
            f"add a line with @{posixpath.relpath('AGENTS.md', posixpath.dirname(name) or '.')}"]


def _same_file(one: Path, other: Path) -> bool:
    return one.exists() and other.exists() and one.samefile(other)


def ignored(root: Path, names: list[str]) -> list[str]:
    """The names that git leaves out of commits because of an ignore rule."""
    asked = {name: _names_for_git(root, name) for name in names}
    result = fingerprint._git(root, "check-ignore", "--", *(p for paths in asked.values() for p in paths))
    if result.returncode not in (0, 1):
        message = result.stderr.decode("utf-8", errors="replace").strip()
        raise HarnessError(f"git check-ignore failed: {message}")
    found = set(result.stdout.decode("utf-8", errors="replace").splitlines())
    return [name for name, paths in asked.items() if found.intersection(paths)]


def _names_for_git(root: Path, name: str) -> list[str]:
    """Git refuses a path that passes through a link. Ask about the link instead,
    and about the real file if that is in the repository too."""
    for folder in reversed(Path(name).parents):
        if (root / folder).is_symlink():
            real = Path(os.path.realpath(root / name))
            top = Path(os.path.realpath(root))
            inside = [real.relative_to(top).as_posix()] if real.is_relative_to(top) else []
            return [folder.as_posix(), *inside]
    return [name]


# --- probes for these files -------------------------------------------------


def _check_hooks(root: Path, reg: registry.Registry | None) -> None:
    for name in HOOK_FILES:
        if not os.path.lexists(root / name):
            _say("warn", f"hooks: {name} is missing; run init")
            continue
        problems = hook_problems(root, name)
        for problem in problems:
            _say("warn", f"hooks: {name} exists but {problem}")
        if not problems:
            _say("ok", f"hooks: {name} calls the harness")
            if gaps := hook_gaps(root, name):
                _say("warn", f"hooks: {name} lacks what this version adds ({'; '.join(gaps)}); "
                             f"merge by hand from {_shipped(name)}")
            _check_hook_commands(root, name, reg)
    if (root / CODEX_HOOKS).is_file():
        _say("note", "hooks: Codex runs them only after you trust them with /hooks; this cannot be "
                     "checked from here")


def _check_hook_commands(root: Path, name: str, reg: registry.Registry | None) -> None:
    config = read_json(root / name)
    stops = [hook for _, hook in harness_hooks(config, "Stop", "stop")]
    edits = [hook for _, hook in harness_hooks(config, "PreToolUse", "pretool")]
    direct = [hook for hook in stops + edits if re.search(rf"{CLI_PATH}\s+hook\b", _command_text(hook))]
    if any("|| exit 1" not in _command_text(hook) or "args" in hook for hook in direct):
        _say("warn", f"hooks: {name}: a command without '|| exit 1' at the end blocks the agent when uv "
                     f"cannot start; copy the commands from {_shipped(name)}")
    elif any("hook.sh" not in _command_text(hook) for hook in direct) and (
            root / "agent/kit/hook.sh").is_file() and (reg is None or reg.settings.hook_failure == "block"):
        _say("warn", f"hooks: {name}: when uv cannot start, these commands let everything through; the new ones "
                     f"in {_shipped(name)} refuse, as settings.hook_failure says")
    for hook in stops:
        limit = hook.get("timeout", DEFAULT_HOOK_TIMEOUT)
        budget = reg.settings.fast_timeout_seconds if reg else 0
        if isinstance(limit, (int, float)) and budget + HOOK_TIMEOUT_MARGIN > limit:
            _say("warn", f"hooks: {name}: the Stop hook may run {limit:g} seconds, too close to "
                         f"fast_timeout_seconds ({budget:g}). The hook then answers before the checks are "
                         f"done, and ends as UNVERIFIED; keep {HOOK_TIMEOUT_MARGIN} seconds between them")
    _try_hook(root, name, edits[0])


def _try_hook(root: Path, name: str, hook: dict[str, Any]) -> None:
    """Start the edit guard as the agent would. Without input it only allows."""
    run = (os.name == "nt" and hook.get("commandWindows")) or hook["command"]
    words = [run, *hook["args"]] if isinstance(hook.get("args"), list) else [run]
    os.environ["CLAUDE_PROJECT_DIR"] = str(root)  # Claude sets it as well as filling it in
    words = [str(word).replace("${CLAUDE_PROJECT_DIR}", str(root)) for word in words]
    result = run_command(words if "args" in hook else words[0], root, 30)
    # hook.sh answers itself, with a refusal, if no Python could run the rest.
    if result.exit_code == 0 and not result.timed_out and not re.search(
            r'"permissionDecision": *"deny"|could not start', result.output):
        _say("ok", f"hooks: {name}: the edit guard starts")
    else:
        _say("warn", f"hooks: {name}: the edit guard does not start: "
                     + " ".join(tail(result.output, 3, 300).split()))


def _check_instructions(root: Path) -> None:
    for name in ("AGENTS.md", "CLAUDE.md"):
        # Claude also reads .claude/CLAUDE.md. AGENTS.md has only one place.
        places = [p for p in (name, ".claude/CLAUDE.md") if os.path.lexists(root / p)
                  and p.endswith(name)]
        if not places:
            _say("warn", f"{name} is missing; run init")
        elif problems := instruction_problems(root, places[0]):
            _say("warn", f"{places[0]} {problems[0]}")
        else:
            _say("ok", f"{places[0]} carries the harness instructions")


def _check_workflows(root: Path) -> None:
    problems = workflow_problems(root)
    if is_below_top(root):
        problems.insert(0, NOT_AT_THE_TOP)
    for problem in problems:
        _say("warn", f"CI: {problem}")
    if not problems:
        _say("ok", "CI: a workflow runs the harness check, and a job is named check-full")
    for note in workflow_notes(root):
        _say("note", f"CI: {note}")


def _steps(job: str) -> Iterator[str]:
    """Individual steps in block style, with their first key aligned with the remaining keys."""
    first = re.search(r"^ *steps: *(?:#.*)?\n( *)- +", job, re.MULTILINE)
    if first:
        for step in re.split(rf"^{first[1]}- ", job[first.start():], flags=re.MULTILINE)[1:]:
            yield first[1] + "  " + step


def _guard_problems(root: Path) -> list[str]:
    """Check the guard's own job and approval step. A matching job elsewhere cannot stand in for either."""
    if not (root / GUARD).is_file():
        return [f"{GUARD} is missing, so a pull request can relax its own rules; run init"]
    text = (root / GUARD).read_text(encoding="utf-8", errors="replace")
    start, jobs = _workflow(text)
    job = jobs.get("harness-guard")
    problems = []
    if not re.search(r"\bpull_request_target\b", start):
        problems.append(f"{GUARD} does not run on `pull_request_target`, so a pull request can change it")
    if re.search(r"\b(?:paths|branches)(?:-ignore)?\s*:", start):
        problems.append(f"{GUARD} filters branches or paths, so it can miss a pull request")
    if re.search(r"\btypes\s*:", start) and not {"opened", "synchronize", "reopened"} <= set(re.findall(r"\w+", start)):
        problems.append(f"{GUARD} omits a pull request event. Include opened, synchronize and reopened")
    if job is None:
        problems.append(f"{GUARD} has no job named harness-guard, the name the ruleset waits for")
    else:
        calls = [step for step in _steps(job) if re.fullmatch(
            r"""python(?:3(?:\.\d+)?)?\s+["']?(?:\./)?agent/kit/approval\.py["']?""", _condition(step, "run") or "")]
        if not calls:
            problems.append("cannot verify that the harness-guard job runs python3 agent/kit/approval.py")
        for name, block in [("job", job)] + [("approval step", step) for step in calls]:
            condition = _condition(block, "if")
            if condition not in (None, "true", "always()"):
                problems.append(f"harness-guard {name} has `if: {condition}`. Skipping it can count as a pass")
            if _condition(block, "continue-on-error") not in (None, "false"):
                problems.append(f"harness-guard {name} has continue-on-error, so a failed approval can be ignored")
        if not (root / "agent/kit/approval.py").is_file():
            problems.append("agent/kit/approval.py is missing")
    if "actions/checkout" in text and re.search(r"ref:.*(head\.|head_ref|refs/pull)", text):
        problems.append(f"{GUARD} checks out the pull request's own code, with more rights than it may have; "
                        f"take over {_shipped(GUARD)}")
    return problems


def _check_guard(root: Path, reg: registry.Registry | None) -> None:
    problems = _guard_problems(root)
    if reg is None:
        problems.append("could not read the approvers")
    elif not reg.settings.approvers:
        problems.append("settings.approvers in agent/checks.toml is empty, so nobody can approve a change to the "
                        "rules; put in the GitHub logins of people")
    for problem in problems:
        _say("warn", f"rules: {problem}")
    if not problems and reg:
        _say("ok", "rules: the local harness-guard calls approval.py with approvers "
                   + " or ".join(reg.settings.approvers))


def _check_sandbox(root: Path, reg: registry.Registry | None) -> None:
    shared, local = ({}, {})
    if (root / CLAUDE_HOOKS).is_file():
        shared = read_json(root / CLAUDE_HOOKS)
    mine = main_checkout(root) / CLAUDE_LOCAL
    if mine.is_file():
        local = read_json(mine)
    boxes = [box if isinstance(box, dict) else {} for box in (shared.get("sandbox"), local.get("sandbox"))]
    box = {**boxes[0], **boxes[1]}
    if box.get("enabled") is not True:
        return _say("note", "sandbox: this project does not turn on Claude's, so a shell command can write to "
                            "protected files and to evidence; `init --with-sandbox` closes that")
    files = [each["filesystem"] for each in boxes if isinstance(each.get("filesystem"), dict)]
    missing = [name for name in ("bwrap", "socat") if shutil.which(name) is None] if sys.platform == "linux" else []
    problems = []
    if os.name == "nt":
        problems.append("does not exist on native Windows; use WSL2")
    if missing:
        problems.append(f"cannot start without {' and '.join(missing)}, and Claude then runs commands without it; "
                        "install bubblewrap and socat")
    if any(each.get("disabled") is True for each in files):
        problems.append("does not cover files: sandbox.filesystem.disabled is true")
    closed = {re.sub(r"^\./|/(\*\*)?$", "", path) for each in files for path in each.get("denyWrite") or []
              if isinstance(path, str)}
    rules = [rule for each in (shared, local) for rule in (each.get("permissions") or {}).get("deny") or []]
    closed |= {match[1] for rule in rules if (match := re.fullmatch(r"Edit\(/([^*?]+?)(?:/\*\*)?\)", str(rule)))}
    open_ = [path for path in (sandbox_paths(root, reg) if reg else STATE_FOLDERS)
             if not any(path == other or path.startswith(f"{other}/") for other in closed)]
    if open_:
        problems.append(f"does not protect {', '.join(open_[:5])}{' ...' if len(open_) > 5 else ''}; "
                        "run `init --with-sandbox` again")
    for problem in problems:
        _say("warn", f"sandbox: {problem}")
    if not problems:
        _say("ok", "sandbox: on for Claude's shell commands, which cannot write to protected files")
    if box.get("allowUnsandboxedCommands") is not False:
        _say("note", "sandbox: Claude may ask to run a command outside it, and some permission modes agree without "
                     "asking you; sandbox.allowUnsandboxedCommands = false prevents that")
    outside = [str(item) for each in boxes for item in each.get("excludedCommands") or []]
    if outside:
        _say("note", f"sandbox: these commands run outside it: {', '.join(outside[:5])}")


def _check_git_hook(root: Path) -> None:
    path = git_hook_path(root)
    if calls_pre_push(path) and (root / PRE_PUSH).is_file():
        if os.name == "nt" or path.parent.name == ".husky" or os.access(path, os.X_OK):
            _say("ok", "git: a push needs a pass of the fast checks (`git push --no-verify` skips that)")
        else:
            _say("warn", f"git: {path} is not executable, so git does not run it; chmod +x")
    else:
        _say("note", "git: a push does not need a pass of the checks here; `init --with-git-hooks` adds that")


def _local_gate_ready(root: Path) -> bool:
    owners = [name for name in CODEOWNERS_FILES if (root / name).is_file()]
    try:
        return bool(len(owners) == 1 and not owner_problems(root, owners[0])
                    and not workflow_problems(root) and not workflow_notes(root)
                    and not _guard_problems(root) and registry.load(root).settings.approvers)
    except (OSError, HarnessError):
        return False


def enforcement(root: Path, github: str | None) -> str:
    """What happens in the end to unfinished work, in plain words."""
    jobs = "".join(text for _, found in _workflows(root) for text in found.values())
    if is_below_top(root) or not re.search(CHECK_CALL, jobs):
        return "local only: the hooks send an agent back, but nothing stops a merge. No CI runs the checks"
    return {
        "yes": "enforced by the ruleset: GitHub requires check-full, harness-guard and code-owner review",
        "partly": "partly enforced: GitHub requires check-full, but some requirements are missing or unverified. "
                  "See the warnings above",
        "no": "CI only: a failed check is a red mark, and does not stop a merge",
    }.get(github or "", "CI runs the checks, but whether GitHub requires them is not known here; "
                        "`doctor --github` asks")


def _check_code_owners(root: Path) -> None:
    present = [name for name in CODEOWNERS_FILES if (root / name).is_file()]
    if len(present) > 1:
        _say("warn", f"CODEOWNERS: GitHub uses only {present[0]} and ignores {', '.join(present[1:])}; "
                     "merge them into one file")
    elif not present:
        _say("warn", "CODEOWNERS: missing, so no review of harness files is required; run init")
    else:
        problems = owner_problems(root, present[0])
        for problem in problems:
            _say("warn", f"CODEOWNERS: {present[0]} {problem}")
        if not problems:
            _say("ok", f"CODEOWNERS: {present[0]} gives the harness files an owner")


def _check_ignored(root: Path) -> None:
    local = (STATE_DIR, WORKTREES)
    if (root / CLAUDE_LOCAL).is_file() and not ignored(root, [CLAUDE_LOCAL]):
        _say("warn", f"{CLAUDE_LOCAL} is not gitignored, and it is meant for one person")
    shared = [*HOOK_FILES, REGISTRY_PATH, "agent/kit/cli.py"]
    try:
        found = ignored(root, [f"{name}/probe" for name in local] + shared)
    except HarnessError:
        return _say("warn", f"cannot tell whether {STATE_DIR}/ is gitignored (not a git repository?)")
    for name in local:
        if f"{name}/probe" in found:
            _say("ok", f"{name}/ is gitignored")
        else:
            _say("warn", f"{name}/ is not gitignored; run init, or add it to .gitignore")
    for name in shared:
        if name in found:
            _say("warn", f"{name} is gitignored, so other clones and worktrees do not get it; "
                         "correct .gitignore")


@command
def main(argv: list[str]) -> int:
    parser = ArgumentParser(prog="doctor", description="Look for problems in the setup.")
    parser.add_argument("--github", action="store_true", help="also ask GitHub how the branch is protected")
    args = parser.parse_args(argv)
    root = repo_root()
    code = EXIT_OK
    github: list[str] = []
    steps = [("python", lambda: _check_python(root)), ("git", lambda: _check_git(root))]
    reg = None
    try:
        reg = registry.load(root)
    except HarnessError as exc:
        code = EXIT_USAGE
        problem = str(exc)
        steps.append(("registry", lambda: _say("FAIL", f"registry: {problem}")))
    else:
        steps += [
            ("registry", lambda: _say("ok", f"registry: {len(reg.checks)} checks, "
                                            f"{len(reg.for_tier('full'))} enabled")),
            ("commands", lambda: _check_commands(root, reg)),
            ("base_ref", lambda: _check_base_ref(root, reg)),
        ]
    steps += [
        ("hooks", lambda: _check_hooks(root, reg)),
        ("instructions", lambda: _check_instructions(root)),
        ("CI", lambda: _check_workflows(root)),
        ("rules", lambda: _check_guard(root, reg)),
        ("CODEOWNERS", lambda: _check_code_owners(root)),
        ("sandbox", lambda: _check_sandbox(root, reg)),
        ("git hook", lambda: _check_git_hook(root)),
        ("gitignore", lambda: _check_ignored(root)),
        ("version", lambda: _check_version(root)),
        ("GitHub", lambda: github.append(_check_github(root)) if args.github else _say(
            "note", "GitHub: not asked; `doctor --github` checks that the branch is protected (needs gh)")),
        ("enforcement", lambda: _say("note", "In short, " + enforcement(
            root, github[0] if github else None))),
    ]
    for name, step in steps:
        try:
            step()
        except Exception as exc:  # one broken probe must not hide the others
            _say("warn", f"{name}: could not be checked: {exc}")
    return code
