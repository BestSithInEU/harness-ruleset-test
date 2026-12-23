# Working in this repository

## Run the checks

From the repository root:

```
uv run --no-cache --no-project --python 3.13 agent/kit/cli.py check --tier fast
uv run --no-cache --no-project --python 3.13 agent/kit/cli.py check --tier full
uv run --no-cache --no-project --python 3.13 agent/kit/cli.py evidence
```

- Run the fast tier while you work and before you finish.
- Run both tiers before you open or update a pull request. The full tier repeats the
  fast checks, but `evidence` reads one record per tier.
- `evidence` prints the pull request section from the latest check records. It
  does not run anything. "NOT RECORDED" means that a sandbox kept the record from being
  written: the stop hook records the fast tier, and a person has to run the full one.
- Each failing check prints a `fix` hint. Read it before trying something else.

## Definition of done

1. The change does what the task asked, and nothing else.
2. The fast tier passes on the final tree. Any edit after a run makes that run
   stale, and so does merging or rebasing onto a newer base branch. So commit,
   then check, then print the evidence.
3. The output of `evidence` is pasted unedited into the pull request.
4. Everything you did not verify is listed under "Not verified" in the pull
   request: skipped checks, behaviour you could not exercise, assumptions you made.

Do not write "done", "fixed" or "tests pass" without a fresh record behind it.
If you could not run something, say so.

## Rules

- Do not delete, skip or weaken a test or check to make a run pass. If a test is
  wrong, say why and let a human decide.
- If `tamper` fails on a change that is intended, stop and ask a person to add an
  entry to `agent/tamper-allow.toml`. Do not edit that file.
- If a result is UNVERIFIED, report it as such. It is not a pass, and it is not pushed.
  Commit it and say what is blocked.
- If you are told that protected files changed during a command of yours, undo exactly that.
  If it was not you, leave them and say so.
- Do not add ignore, allow or suppress comments to silence a check. Fix the
  cause.
- Do not edit `agent/`, `.claude/`, `.codex/`, `.agents/`, `.github/workflows/`,
  `.agent-state/evidence/` or `.agent-state/hook/`, nor the other `protected_paths` and the
  `acceptance_paths` in `agent/checks.toml`. The harness writes the two in `.agent-state/`;
  people change the rest, and a pull request that does so needs their approval. Propose a
  change you need in your final message.
- When your change makes an instruction or a document wrong, correct it in the same change.
  Do not change what a rule in `AGENTS.md` or `REVIEW.md` demands: propose that.
- `AGENTS.md`, `REVIEW.md`, `ARCHITECTURE.md` and the issue template have to exist and be
  true. The `docs` check says when one is due. `docs --checked FILE` states that you
  compared it with the code: read it first.
- In a worktree, run every command from its root and leave the other worktrees alone:
  another agent may be working there.
- If you are blocked, stop and say what is blocked and what you tried. Do not
  work around it.
- Write commit messages, and the title of a pull request, as `.gitmessage` says. With `-m` git
  does not show it. Say what you did not verify. One purpose per commit.
- Fill in every section of the pull request template. Do not remove one: write "none" and why.
- Keep changes small. Delete code that your change makes obsolete.
- Search for an existing helper before writing a new one.
- If there is an `ARCHITECTURE.md`, read it before you add a module, move code or
  import across modules.

## How much to plan

Scale planning to how costly the decision is to reverse.

| Change | Before writing code |
|---|---|
| Cosmetic change, copy, obvious one-line fix | Nothing |
| Ordinary bug fix or small feature | State the approach in a few sentences |
| Change to a public interface or several modules | Fill in `agent/templates/plan.md` |
| Schema, auth, payment or migration change | Fill in `agent/templates/plan.md`, then wait for a human to approve it |

Save plans, and notes for long tasks (`agent/templates/task-notes.md`), under
`.agent-state/tasks/`. That folder is not committed, so put an approved plan in
the pull request too.

## Project facts

<!-- Replace these examples. Keep only facts that cannot be found by reading the
code. Delete a line when it stops being true. -->

- Example: the `legacy_orders` table is still written by the billing system. Do
  not drop or rename its columns.
- Example: staging shares its payment sandbox with another team. Do not run load
  tests against it.
- Example: customer names must never appear in logs. This is a contract term.
- Example: releases go out on Tuesdays. Migrations must be merged by Monday noon.
