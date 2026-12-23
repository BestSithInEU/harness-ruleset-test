# 0001: Harness design

Date: 2026-12-22. Status: accepted. Amended 2026-12-23 for version 1.1: hooks no longer fail
open, and changes to the rules need an approval.

## Context

A small team uses Claude Code first and Codex second. At least one developer is on
native Windows. The team has subscriptions but does not want to waste tokens. The
problem to solve is an agent saying work is finished when it is not. The team also
wants to change checks and rules without touching code.

## Decision

- **Data-driven registry.** Checks live in `agent/checks.toml`; rules, lessons and
  templates are plain files. Most changes need no code.
- **Standard-library Python, launched by uv.** Nothing to compile and no packages to
  install. `uv` has the same name on Windows, WSL2 and CI.
- **Hooks are nudges; CI is the gate.** Hooks give quick feedback on a developer's
  machine, where they can be off or broken. CI reruns the checks and the ruleset
  requires it to pass.
- **A broken hook costs one round.** A bug in the harness must not trap an agent, but
  should not pass unnoticed either. If nothing can run the hook, or it crashes, edits are
  refused and a stop is sent back once per turn, then allowed as UNVERIFIED. Shell commands
  go on, so that the agent can find the cause. `hook_failure = "allow"` brings back the
  first version, in which hooks failed open. The hook commands end in `|| exit 1`, since
  uv's own exit code 2 would mean "block". This is why Claude's hooks use shell form.
- **People approve changes to the rules.** CI runs the pull request's own rules, so a second
  workflow, in the version of the default branch, asks for an approval of the exact commit by
  a person named there. It never runs code of the pull request. Pressing "Re-run" after an
  approval is the price: the event that would do it runs the pull request's own version.
- **Three rounds at most.** After three blocks in one turn the hook lets go, marks
  the work UNVERIFIED and leaves it to a human. The agent may commit it, but not push it. More rounds mostly burn tokens. One
  record of the released tree is shared by all sessions, so nobody starts again on
  files that a human has already been told about.
- **The hook finds the repository from its own location**, not from the session's
  working directory, which the agent controls.
- **Nothing enabled is `unverified`, not a pass.** An emptied registry must not look
  like success.
- **People approve removed tests in a file.** `tamper` follows tests by name across
  the whole change. For the rest, a person records a reason in
  `agent/tamper-allow.toml`. An unrelated new test does not make up for a removed one.
- **Evidence tied to a tree hash.** A record counts only while the files are exactly
  those that were checked, and the branch is compared with the same commit. Any later
  edit or rebase makes it stale.
- **One reviewer, at the end.** One fresh-context review using `REVIEW.md`.
- **Triggers deferred.** A person starts every task until the trust table shows a
  task type is reliable.

## Alternatives rejected

| Alternative | Why not |
|---|---|
| Rust xtask | Needs a toolchain and a compile step in every repository, including those not in Rust. The glue is small and speed is set by the checks it runs. |
| Node kit | Adds a runtime and a package tree to repositories that do not use Node. |
| Third-party verification tool as the engine | The glue is small enough to own, and we avoid relying on another project's formats. Open to change: see "Swap the engine" in `../extending.md`. |
| Multi-agent role teams | Every role rereads the same context, so tokens multiply, and hand-offs lose detail. |
| Code-graph indexing | Another index to keep fresh. The agents already search the code well enough for a small team's repository. |

These are judgements made at design time, not measurements.

## Consequences and known limits

- An agent that writes both the code and the tests can satisfy its own checks. A
  passing run shows that the checks passed, not that the change is right. A human
  therefore approves the acceptance criteria in the brief.
- Evidence is local and could be forged or pasted from elsewhere. CI is what counts.
- The guards read edit tools and the text of shell commands, and compare the protected
  files around each command. A script can still get past them, and can forge the evidence
  too; `harness-guard`, code owner review and CI are the backstop.
- These enforce something only while the ruleset is active.
- `tamper` compares the tests by pattern: their number, names, skips, and whether they still
  have code and an assertion. It does not notice an assertion that was made weaker.
- The hooks were tried in Claude Code 2.1.357 and Codex 0.179.0 with a mock model only.
  `../build-notes.md` lists what ran.
- Nothing has been tested on native Windows or macOS, and the rulesets and `harness-guard`
  have never been active on GitHub.
- The team owns the Python in `agent/kit/` and has to update it when Claude Code or
  Codex change their hook formats.

## Revisit when

- A maintained tool covers the registry, evidence and hooks for both agents.
- Hook upkeep takes more than a few hours a quarter.
- The team starts using triggers.
