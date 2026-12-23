# Setup

Do this once per repository, in one pull request opened by a human. Later clones
need only step 2, your project's own tools, and steps 9 to 11.

Commands run from the repository root. `python agent/kit/cli.py <command>` also
works if `python` is 3.11 or newer.

## Steps

1. **Copy the harness.** Copy the `agent/` folder into the root of your
   repository. The repository must use git.

2. **Install uv.** Follow <https://docs.astral.sh/uv/getting-started/installation/>.
   Check with `uv --version`. uv downloads Python 3.13 on first use if needed.

3. **Run init with a preset:** `rust`, `python`, `typescript` or `dotnet`.

   ```
   uv run --no-cache --no-project --python 3.13 agent/kit/cli.py init --preset python --dry-run
   uv run --no-cache --no-project --python 3.13 agent/kit/cli.py init --preset python
   ```

   This copies the files under `agent/install/` to the repository root and puts
   the preset in `agent/checks.toml`. Existing files are skipped, not merged. If
   you already have, say, `.claude/settings.json`, merge the two by hand. `init`
   prints NOT ACTIVE, and `doctor` warns, while your own version does not do its job:
   a hook file, `AGENTS.md` or `CLAUDE.md` that does not lead to the harness, no
   workflow that runs the check, or a `CODEOWNERS` file in another place. Do not use
   `--force` to get past this: it overwrites your file.

   A file that differs only in upper and lower case counts as existing, because macOS and
   Windows cannot hold both. So does a pull request template in the root or in `docs/`.
   `--force` does not change that: merge the text by hand.

   `init` also adds `.agent-state/` and `.claude/worktrees/` to `.gitignore`, and
   warns about installed files that git ignores: those would never reach your team. It
   does not write through a `.gitignore` that is a symbolic link.

   Then open `agent/checks.toml`:

   - Follow the setup notes at the top. Install the tools it names, disable what you do
     not use, and set `base_ref` to your default branch if it is not `origin/main`.
   - **Say who may change the rules.** Put their GitHub logins in `approvers`, for example
     `approvers = ["alice", "bob"]`. People only, never the agent's login. Nobody can
     approve their own pull request, so with one name that person cannot change the rules
     without going round the ruleset. Do it in this first pull request: the list on the
     default branch counts, so later nobody could approve the change that adds it.
   - Do not skip the notes about excluding `agent/` from your own linters and test
     tools (Python and TypeScript). The lint and format commands leave it out by
     themselves, but type checkers and test runners need the setting. Without it, the
     first run fails on the harness's own files.
   - If a Rust project has no library crate, disable `api-compatibility`. In TypeScript, if
     `types` fails with TS6310, change its command to `npx --no-install tsc -b --force`.
     That one writes build output, so gitignore each `outDir`.
   - A command with a pipe or several lines runs in `bash` and fails if any part fails.
     `head` and `grep -q` can end a pipe early; the part in front then fails with exit 141.
     Use `sed -n 1p` for `head -1`, and plain `grep` for `grep -q`: they read everything.
     On Windows the `bash` of Git for Windows is used, not WSL's. A pipe without `bash` is
     an `error` that says so. All other strings run in the platform's shell.

   mise is optional and not installed by default. `init --with-mise` adds a
   `mise.toml` that pins the tools. Everyone who clones the repository must then run
   `mise trust && mise install`. Until they do, tools that mise provides do not start
   there. If uv is one of them, the hooks need a `python3` of 3.11 or newer instead.

4. **Look at the two workflows.** Change `main` in `.github/workflows/ci.yml` if your
   default branch has another name, and uncomment the whole setup step for your stack, or
   CI will not have your tools. Keep the job name `check-full`. If you had a `ci.yml`
   already, copy the `check-full` job into it or into another workflow, with its
   `permissions`.

   `.github/workflows/harness-guard.yml` needs no change; a public repository has to allow it
   once (step 8). It fails when a pull request changes
   protected files and nobody in `approvers` approved exactly that commit. It always runs in
   the version of the default branch, so it starts with the pull request after this one. The
   runner needs `python3` 3.11 or newer, which `ubuntu-latest` has. With a merge queue, add
   `merge_group:` to `ci.yml`; `harness-guard.yml` has it.

   The actions are pinned to commit SHAs. Dependabot or Renovate can update them; those
   pull requests change workflows, so they need an approval too.

5. **Edit the documents.** In `AGENTS.md`, replace the example lines under "Project facts"
   with things an agent cannot learn from the code. Keep the whole file under about
   100 lines, because it is read in every session.

   `.gitmessage` is a template for commit messages, and `.github/pull_request_template.md` one
   for pull requests. Change both to your own conventions. GitHub fills in the second by itself
   in the browser. Git shows the first only in an editor, and only after each person has run
   `git config commit.template .gitmessage`; agents read of it in `AGENTS.md`. Nothing checks
   the format. If you squash when merging, the pull request's title becomes the subject.

   Then let `docs --write` create `ARCHITECTURE.md` with the folders of your repository.
   Replace each TODO; an agent can draft it. The `docs` check fails until then.

   ```
   uv run --no-cache --no-project --python 3.13 agent/kit/cli.py docs --write
   ```

6. **Edit `.github/CODEOWNERS`.** Replace `@your-org/devs` and
   `@your-org/harness-owners` with real teams or users that have write access.
   GitHub ignores lines whose owner it cannot resolve. It uses only the first of
   `.github/CODEOWNERS`, `CODEOWNERS` and `docs/CODEOWNERS`. If you have one in the
   root or in `docs/`, `init` creates none: merge the lines into yours by hand.
   `doctor` warns while the file still names `@your-org`, or gives the harness files no
   owner.

   The last blocks, one per language, give the harness owners the files that can relax
   checks. Delete the lines for languages you do not use. `pyproject.toml`,
   `setup.cfg`, `Cargo.toml`, `package.json` and `vite.config.*` need this review most:
   agents may edit them, because they also change for ordinary reasons. The other
   files are in the preset's `protected_paths` too, in any folder, so the edit guard
   refuses them and `harness-guard` asks for an approval. In a TypeScript monorepo this
   also covers the `tsconfig.json` of a new package. The preset says how to allow that.

7. **Create a separate GitHub identity for the agent.** Use a GitHub App that you own, which is
   free and needs no second account, or a machine user, with write access to this repository
   only. For an App: Settings, Developer settings, GitHub Apps, New GitHub App. Untick the
   webhook. Give "Contents" and "Pull requests" read and write, and nothing else. Then generate a
   private key and install the App on this repository only. The agent must not be an
   administrator, a code owner, one of the `approvers` or a bypass actor. Pull requests
   authored by it can then be approved by any human code owner, and nobody approves their
   own work. Do not give it permission to write commit statuses or checks if you can leave
   that out.

   **Do not let it change workflows.** A GitHub App or fine-grained token without the
   "Workflows" permission, or a classic token without the `workflow` scope, cannot push a
   changed file under `.github/workflows/`. An SSH key has no such limit. Without this, an
   agent can push a workflow that deletes the failed run of `harness-guard` and reports a passing
   one itself. For the same reason, do not give it "Actions: write".

   **Do not leave a login of someone in `approvers` where the agent works**, such as `gh` or a
   browser: it could approve for them. `gh auth status` shows who is signed in. Without a
   second machine, run the agent in a container or as another user of the system.

8. **Check, merge, then apply the ruleset.** First run doctor and both tiers:

   ```
   uv run --no-cache --no-project --python 3.13 agent/kit/cli.py doctor
   uv run --no-cache --no-project --python 3.13 agent/kit/cli.py check --tier fast
   uv run --no-cache --no-project --python 3.13 agent/kit/cli.py check --tier full
   uv run --no-cache --no-project --python 3.13 agent/kit/cli.py evidence
   ```

   An existing codebase will probably fail some checks. Fix what is quick. Set
   `blocking = false` on the rest and tighten them one at a time. Then open the pull
   request and merge it. Until the ruleset is active, a failed check is only a red mark.

   **Public repository?** GitHub's [default event policy](https://docs.github.com/en/actions/reference/security/securely-using-pull_request_target#default-policy-for-pull_request_target)
   blocks `pull_request_target` there. Check the Actions policies that apply to
   `.github/workflows/harness-guard.yml`, including organization and enterprise restrictions.
   If the default applies, an administrator can [register the policy](https://docs.github.com/en/rest/actions/policies#create-a-repository-actions-policy)
   for that file only. Committing the JSON alone has no effect.

   ```
   gh api --method POST -H "X-GitHub-Api-Version: 2026-03-10" repos/OWNER/REPO/actions/policies --input .github/actions-policy.json
   ```

   The policy allows only `pull_request_target` and `merge_group` for that file. Keep the
   checkout on the trusted default branch. Never run code from the pull request in this job.

   **Before requiring the checks**, open a test pull request after both workflows are on
   the default branch, or close and reopen an existing test pull request. Confirm that
   `check-full` and `harness-guard` both report on the new revision. In the guard run, confirm
   the approval step actually ran. Resolve any startup failure, skipped job or missing
   check before proceeding. A required check that never starts can block every merge.

   Review `.github/ruleset.json`. An administrator then runs the following command with your
   own owner and repository name.

   ```
   gh api --method POST repos/OWNER/REPO/rulesets --input .github/ruleset.json
   ```

   The required checks are `check-full` and `harness-guard`. They must match the job names
   exactly, or no pull request can merge. Only GitHub Actions can report them
   (`integration_id` 15368, the app on github.com; look the number up if you use GitHub
   Enterprise Server). The ruleset also asks for one approval from someone other than the
   last person to push.

   **Working alone?** Use `.github/ruleset-solo.json` instead. It is the same, but
   administrators may merge past it, through a pull request only. You approve the agent's
   pull requests as usual, and need the bypass only for your own. This works only if the
   agent has its own identity (step 7): with yours, it can use the bypass too.

   On GitHub's Free plan, rulesets work for public repositories only. For a private one
   GitHub answers "Upgrade to GitHub Pro or make this repository public" (HTTP 403). The
   CI jobs still run there and show their result, but nothing stops a merge.

   `doctor --github` then asks GitHub through `gh` about branch protection, the source of
   both checks and the latest guard run. Missing permissions or a missing run can leave
   the result inconclusive. Inspect the run on the test pull request as well.

9. **Trust the Codex hooks** (skip if you do not use Codex). Open Codex in the
   repository, trust the project, then run `/hooks` and trust each hook. Until
   you do, they are disabled. Any edit to `.codex/hooks.json` disables them again
   until they are re-trusted. Each developer does this on their own machine.

10. **Confirm that the hooks work.** Ask the agent to edit a file under `agent/`; it
    should be refused. Break a test and ask the agent to finish; it should be sent back.
    If either does not happen, the hook is not running, and only CI looks at the work.
    Run `doctor`: only an `agent/checks.toml` that does not load is a failure there, the
    rest are warnings. It looks at the tools, `base_ref`, both hook files (it also starts
    the edit guard once, and compares them with those of this version), the CI job, the
    `harness-guard` workflow and `approvers`, `AGENTS.md`, `CLAUDE.md`, the owners in
    `CODEOWNERS`, the sandbox, the pre-push hook and what git ignores. The last line says
    in plain words what is enforced. It cannot see whether you trusted the Codex hooks,
    and does not read your own `~/.claude/settings.json`. With `--github` it also names the
    lines of `CODEOWNERS` that GitHub ignores, and says if your account may bypass the
    rules.

11. **Close two gaps on this machine**, if you want. Each person does this once per clone.

    ```
    uv run --no-cache --no-project --python 3.13 agent/kit/cli.py init --with-sandbox
    uv run --no-cache --no-project --python 3.13 agent/kit/cli.py init --with-git-hooks
    ```

    `--with-sandbox` turns on [Claude's sandbox](https://code.claude.com/docs/en/sandboxing.md)
    in `.claude/settings.local.json`. Shell commands then cannot write to the files in
    `protected_paths` or to the evidence. It adds to your settings and keeps your values,
    apart from `sandbox.enabled`. Linux and WSL2 need `bubblewrap` and `socat`; without them
    Claude runs commands without a sandbox, and `doctor` warns. Run it in the main
    checkout, not in a worktree, and restart Claude Code afterwards. The price:

    - Commands cannot leave the sandbox (`allowUnsandboxedCommands: false`). If a tool needs
      more, such as another folder, a server or Docker, see
      [Claude's guide](https://code.claude.com/docs/en/sandbox-setup.md).
    - **A `check` that the agent runs is not recorded** ("NOT RECORDED"). The stop hook runs
      outside the sandbox and records the fast tier. Nothing there records the full tier, so
      `evidence` says it is missing: run `check --tier full` in your own terminal, or leave
      it to CI. After work was released as UNVERIFIED, the agent can push only after a stop
      at which the checks pass.
    - Inside it, `git add -A` fails on Linux ("can only add regular files"), because Claude
      puts empty devices in place of protected names. Name the files, or use `git add -u`.
    - Git cannot replace protected files either. Switching to a branch where they differ, or
      pulling such a change, fails or leaves the old ones in place. Do that in your own terminal.
    - It covers protected files that exist when you run it. Run it again when `doctor` says
      that some are missing. Not covered: protected files of a worktree, from a session that
      started in the main checkout.

    `--with-git-hooks` makes git refuse a push without a fresh pass of the fast checks. If
    there is none, it runs them first. It changes neither a pre-push hook that you have nor
    git's settings: it prints the line to add. If `core.hooksPath` is a folder in the
    repository, such as `.husky`, commit the new file. `git push --no-verify` skips the hook,
    for an agent too.

12. **Turn on `prove`**, if you want to know whether new tests need the change they come
    with. In `agent/checks.toml`, set `enabled = true` on the check named `prove`, and set
    `worktree_setup` if a fresh copy of the repository needs its dependencies first, for
    example `"npm ci"`. See [Do the tests need the change?](#do-the-tests-need-the-change)

    With the ruleset active, this and every later change to `agent/` needs the
    [approval](#approving-a-change-to-the-rules) of someone in `approvers`.

13. **Write acceptance tests of your own.** Put them in a folder such as `acceptance/`, let
    a check run them, and list the folder: `acceptance_paths = ["acceptance/"]`. Agents run
    them but may not edit them, and `harness-guard` asks for an approval when they change.
    Add the folder to `CODEOWNERS` too; the line is there as a comment.

## Upgrading

`agent/` holds files of the harness and files of yours. `agent/manifest.json` has the
version and tells them apart. To upgrade, get the new version somewhere outside the
repository, commit your work, and run the **new** kit from your repository's root:

```
uv run --no-cache --no-project --python 3.13 /path/to/new/agent/kit/cli.py upgrade --dry-run
uv run --no-cache --no-project --python 3.13 /path/to/new/agent/kit/cli.py upgrade
```

- Files of the harness that you did not change are replaced, also the copies at the
  repository root, such as `.claude/settings.json`.
- Files that you and the new version both changed stay as they are. The command lists them
  as MERGE BY HAND, puts the new version in `.agent-state/upgrade/<version>/` and exits 1.
  `agent/upgrade-pending.json` remembers them until you edit the file. Commit it. If there
  is nothing to take over, delete the line there. `doctor` and the next upgrade remind you.
- A copy at the root whose file the new version no longer has is deleted if you did not
  change it, and named otherwise.
- New files for the root are only named. `init` without `--force` creates them and leaves
  the rest alone.
- If it stops half-way, correct the cause and run the same command again.
- `agent/checks.toml`, `agent/tamper-allow.toml`, `agent/trust.toml`, your lessons and
  your own rules are never touched.
- `--force` never overwrites an earlier copy of your version: the next one goes to
  `replaced-2/`.
- If `agent/` is a link to a folder outside the repository, the command refuses.
- If it says that the sandbox settings are new, everyone who uses them runs
  `init --with-sandbox` again.

Do it in a pull request of its own. With many repositories, a script can do the same in
each and open the pull requests. Use the same version everywhere.

### Upgrading from 1.0

In this order:

1. Run the upgrade as above, then `init` to add `harness-guard.yml`, `harness-review.yml` and
   `harness-rerun.yml` in `.github/workflows/`,
   `.github/actions-policy.json` and `.github/ruleset-solo.json`.
2. **Merge the hook files** if they are listed. New in `.claude/settings.json` and
   `.codex/hooks.json` are entries under `PreToolUse` for shell and MCP tools,
   `PostToolUse`, and for Claude `PostToolUseFailure`. Old hook files keep working, but
   without the shell guard and without the fallback to `python3`. `doctor` names what is
   missing.
3. **Trust the Codex hooks again** (step 9), each developer.
4. **Compare `agent/checks.toml` with your preset**, since it is yours. Take over
   `approvers`, `acceptance_paths`, `test_command`, the `prove` check and the `**/` in
   `protected_paths`; for Rust also `--all-features`. Set `approvers` in this same pull
   request.
5. **Correct what is now an error or stricter** in that file:
   - Globs that match nothing (`.`, `../x`, `a//b`, `a/./b`, spaces at the ends), and `**`
     joined to a name (`src/**.py`, `**.py`), are errors that say what to write. The latter
     matched one level only.
   - A pipe fails if any part fails, so `grep x f | wc -l` fails without a match. After a
     line that fails, the next ones do not run. Such commands run in `bash`, not `sh` or
     `cmd`.
   - Checks no longer see `GIT_DIR`, `GIT_INDEX_FILE` and the like, for example in a
     pre-commit hook; they see the normal index.
   - A check that prints more than 200 MB is stopped and fails.
   - A check that rewrites a tracked file, even with the same content, makes the run
     `unverified`. The usual case is `make generate && git diff --exit-code`. Name such files
     in that check: `rewrites = ["src/gen/**"]`.
   - Commands in a worktree of a branch without `agent/checks.toml` end with an error. They
     used to judge the main worktree around it.
6. **Expect new kinds of `tamper` findings** on branches that are already open:
   `assertions-removed`, `test-emptied`, `test-replaced`, a `config-changed` that fails, and
   `skip-added` for a new condition on an old test. See
   [approving](#approving-a-removed-or-skipped-test).
7. After the merge, check the Actions policy and try both workflows on a test pull request
   as described in step 8. Then
   bring the ruleset up to date: it now requires `harness-guard` too. Find
   its number, then replace it with the file for a team or the one for working alone:

   ```
   gh api repos/OWNER/REPO/rulesets
   gh api --method PUT repos/OWNER/REPO/rulesets/NUMBER --input .github/ruleset.json
   ```

8. Each person may then turn on the sandbox and the pre-push hook (step 11).

### From a copy without `agent/manifest.json`

The command cannot tell your changes from an old version. It lists every file that
differs, and `--force` replaces those under `agent/`, except the ones that are yours. Your
versions are kept in `.agent-state/upgrade/<version>/replaced/`. In `.claude/settings.json`,
take over all hook commands, and replace the deny rule `Edit(/.claude/**)` by the new list:
the old rule also blocked work in Claude's worktrees. Then follow the list above from 1.

## Several agents at once

Give each agent a worktree: its own folder and branch, with the same history. Then their
edits, checks and evidence do not mix.

```
uv run --no-cache --no-project --python 3.13 agent/kit/cli.py worktree new feat/login
cd .claude/worktrees/feat+login
claude        # or codex
```

`new` starts at `base_ref` and copies files named by `.worktreeinclude` (such as `.env`) only
if Git ignores them in both checkouts and the destination is absent and untracked.
It then runs `worktree_setup` from `[settings]` in `agent/checks.toml`, for example
`worktree_setup = "npm ci"`. If the branch exists here already, `new` continues it as it is,
and says so if the branch on the server has commits that it lacks. These work as well:

- `claude --worktree NAME`, or asking Claude to work in a worktree. Claude copies the
  `.worktreeinclude` files itself, but does not install anything: run `cli.py worktree setup`
  there once.
- `git worktree add`, or a tool such as worktrunk, also for folders next to the repository.

`cli.py worktree list` shows every worktree with its branch and evidence, and the files that
were changed in more than one of them, before they turn into merge conflicts.
`cli.py worktree remove NAME` keeps the branch, and refuses if work would be lost anywhere in
the worktree: uncommitted changes, commits on no branch, another worktree inside, drafts in
`.agent-state/`, or a file that differs from the one in the main folder or is missing there.
That last test covers the ignored files named `.env` or `.env.*`, and those that
either checkout names in `.worktreeinclude`. A symlink must have an identical link target
in the main folder, or lead to the file there. A virtual environment in a folder called `.env` does
not count. Other files that git ignores, such as build output, go with the
folder, and so does a `.env` inside a folder that is ignored as a whole. Git itself refuses to
remove a worktree with initialised submodules; use `git worktree remove --force` after a look.

- Give each agent a task that touches other files. Two or three at a time is what one person
  can review.
- Each branch becomes a pull request. After one is merged, the others rebase and run the
  checks again: their evidence is stale then.
- Folders are separate, but ports, databases and containers are not. Derive names and ports
  from the folder name in your own scripts.
- The hooks follow the agent into a worktree. Edits to protected files are refused in all.

## What agents must do, and what they are only told

A model follows written instructions most of the time, not always. So the harness does not
rely on it where a program can decide:

| | Examples | If an agent ignores it |
|---|---|---|
| **Enforced by GitHub**, once the ruleset is active | required checks, approval of rule changes (`harness-guard`), code-owner approval (steps 6 to 8) | the change cannot merge |
| **Checked by a program** | tests, lint, boundaries, `tamper`, `docs`, protected files | it is sent back, up to three times, then the work is marked UNVERIFIED and its pushes are refused; CI fails |
| **Only written down** | `AGENTS.md`, `REVIEW.md`, skills | nothing, unless a reviewer sees it |

If a written rule is broken twice, move it up a row: see the
[lessons](../lessons/README.md). Without the ruleset the first row is empty, and CI only
shows a red mark.

## Keeping instructions up to date

- The `docs` check fails when an instruction names a file that git once had and that is gone,
  a dead link, or an unknown package script. The agent that
  moved or removed it corrects the line in the same change, and a code owner sees it.
- It does not follow links to pages of GitHub, such as `../blob/main/x`, and links that start
  with `/` in templates. A name without a folder and without an extension, such as
  `Makefile`, is not looked up; one such as `legacy.py` only if no other file has that name.
- In the map, a row may name a file, several folders, or a folder that git ignores. `docs
  --write` removes a row only if nothing it names exists, and prints it. If one of several is
  gone, a person corrects the row.
- Nothing rewrites rules by itself. An agent that could change `REVIEW.md` unseen would be
  setting its own exam. It may correct a path; what a rule demands is for people.
- **Mandatory documents.** `required_docs` in `agent/checks.toml` lists what has to exist:
  `AGENTS.md`, `REVIEW.md`, `ARCHITECTURE.md` and the issue template. `cli.py docs --write`
  creates what is missing and takes the map of folders from the repository. The check fails
  until each TODO is replaced, and whenever folders and map differ.
- **Mandatory updates.** With `docs_follow`, a document has to change with its subject, for
  example `ARCHITECTURE.md` with the boundary rules. And each required document is compared
  with the code every `docs_max_age_days` (90): the first change after that has to do it.
  Changes to dependencies alone, as bots make them, do not count. If nothing needs to
  change, `cli.py docs --checked FILE` records the time in `.docs-checked`, which is
  committed. No program can tell whether someone really read it.
- `docs` also notes lessons whose review date has passed, and example lines never replaced.
- New versions of the shipped files come with [`upgrade`](#upgrading).
- It cannot tell whether a sentence is still true. Look through `AGENTS.md` and `REVIEW.md`
  when the model or the structure changes.

## When evidence turns stale

A record counts while two things stay the same: the files, and the commit that your
branch is compared with (its merge-base with `base_ref`). So merging or rebasing onto a
newer base makes it stale even if no file changed. Committing does not, and neither does
committing a deletion that was already on disk.

## A `base_ref` without a server

Use a remote ref such as `origin/main` if there is one. A local branch works too. If it
follows a remote branch, that one is used. Otherwise anyone who can run git here can move
the branch, or commit on it, and there would be nothing left to compare. So the harness
compares with two commits: the merge-base, as always, and the last commit of that branch
that passed. It keeps the latter, for each base branch and tier, in
`.agent-state/evidence/base.json` and in git under `refs/agent-harness/base/`, and starts
with the tip of the branch at the first edit or check. If one copy is lost, the other
restores it.

- A test deleted after that keeps failing until it is restored or a person allows it, also
  if the branch is moved, renamed or rewritten. Going back to an older commit counts too.
- A commit is remembered as passed only if it is the tip of the base branch and no file
  differs from it. `check` says so if a file does. Permanent untracked files belong in
  `.gitignore` or in `settings.fingerprint_exclude`.
- After merging an approved removal, run the checks on the base branch once before you
  delete the entry from `agent/tamper-allow.toml`, or the finding comes back.

The memory belongs to this clone and is shared by its worktrees. An ordinary `git push` does
not send these refs; `git push --mirror` does. The file counts, the refs only when there is
no file. In a sandbox with a read-only `.git` the file alone is kept, and the refs follow at
the next pass outside. A shell command can still change the file, delete both copies, or set
up a remote that is no real server, and a new clone starts without a memory. The evidence
names the commits under "Not verified", and `doctor` recommends a remote ref.

To start again after a person has looked at the history, delete `base.json` in every worktree
and the refs:

```
git for-each-ref --format='delete %(refname)' refs/agent-harness/base | git update-ref --stdin
```

## Approving a change to the rules

`harness-guard` judges the files in `protected_paths` and `acceptance_paths`, and always
`agent/`, the agents' settings, the workflows, `CODEOWNERS` and the rulesets. If a pull
request changes one of them:

1. Someone in `approvers` who is not its author reviews and approves it.
2. **Wait half a minute.** `harness-rerun.yml` runs `harness-guard` again. If it does not, open
   the run of `harness-guard` and press "Re-run failed jobs". If `check-full` failed for the
   same reason (its last step says so), that starts again too, and runs all checks once more.

The approval is for that commit only. A later push needs a new one. If it is dismissed, the check turns red. If an
approver asked for changes, that counts until they approve or it is dismissed.

If the default branch has no `approvers` yet, nobody can approve. With `ruleset-solo.json` an
administrator merges past the check. `ruleset.json` lets nobody past, so an administrator
switches the ruleset off for that one merge.

## Approving a removed or skipped test

`tamper` fails when a change deletes a test, removes one, adds a skip, leaves a test
without code or without any assertion, or changes a runner setting so that tests that
exist no longer run. Moving a test to another file under the same name is fine, with a
skip or xfail marker it already had. So is renaming a test file, or a test within its file
if much of its body stays. A condition that decides whether a test runs (`skipif`,
`it.skipIf`, `#[cfg(windows)]`, `#if`) is fine on a new test and is listed; on a test that
ran everywhere before, it needs a person. Turning a test into `it.todo` counts as removing
it; a new `it.todo` is fine. The rest needs a person, for example when two tests become one
parametrized test, a renamed file also gets tests with other names and changed bodies, or
a new test is marked `xfail`.

The person adds an entry to `agent/tamper-allow.toml` in the same pull request, with the
path, the kind of finding and a reason. The path can be copied exactly as printed. The
file explains the format. An entry that matches no finding gives a warning. The finding
is then printed with its reason, and listed under "Not verified" in the evidence, but no
longer fails. Delete the entry after the merge, or give it an `expires` date.
With a local `base_ref`, let the checks pass once on that branch before you delete it.

Two settings in `agent/checks.toml` teach `tamper` your own forms.

- `test_definitions` holds patterns for tests defined by your own macros, attributes or
  wrappers, each with one group for the name:
  `test_definitions = ['my_test!\s*\(\s*(\w+)', "scenario\\(\\s*'([^']+)'"]`. It also makes
  `tamper` read test files in other languages, such as Go: `'^func (Test\w+)\('`.
- `assertion_patterns` holds patterns that count as an assertion, such as
  `'\bcompare_with_golden\('`. Helpers in the same change that contain an assertion are
  found without it. So are names such as `check_total(...)` or `verifyOrder(...)`.

## Do the tests need the change?

`cli.py prove` makes two independent temporary checkouts. One contains the current change,
including uncommitted files. The other contains the same tests on the base code. The
current `worktree_setup` and `test_command` run in each checkout. Allow time and disk space
for both installations. The tests have to pass with the change and fail without it.

- **proved** means the runner reported a test failure without the change. If the command
  runs the entire suite, check that a changed test was among the failures.
- **weak proof** means a test failed to load or compile, lacked a name or file, or timed out
  without the change. This exits 0 and appears under "Not verified" in the evidence, as
  does **nothing to prove** when there is no suitable change to compare.
- **NOT PROVED** (exit 1) means the tests pass without it. That is also normal for a refactoring
  or a new test of old code.
- **Could not be judged** (exit 3) covers empty collection, failed setup, tests failing
  with the change, or an unrecognized failure. A custom runner can report a genuine test
  failure by printing a summary line such as `1 failed` and exiting 1.

It says that at least one changed test exercises the change, not that the change or the test
is right. For that, write tests of your own (step 13). Tests inside source files, as in
Rust's `src/`, are not judged. The presets have it as a check that is switched off, with a
`test_command` for the language.

## Limits

**On GitHub**

- **Nothing is enforced until the ruleset is active** (step 8). Without it, for example in a
  private repository on the Free plan, `check-full` and `harness-guard` only show a red mark.
- **Rules change only with an approval, if the ruleset is active.** `check-full` runs the pull
  request's own `agent/`. So `harness-guard`, in the version of the default branch, fails when
  protected files change without an approval by someone in `approvers`. `check-full` also judges
  such a change by the rules of the base branch, and fails without that approval. What is left:
  - `pyproject.toml`, `package.json` and other files that agents may edit are not covered.
    Code-owner review of them (step 6) is not optional.
  - Someone who can push workflow files can add or change one so that it reports the same check
    name, also on another branch. That alone does not help: GitHub refuses the merge while one of
    the two has failed. But such a workflow can also ask for `actions: write` and delete the
    failed run, and then the check counts as passed. Steps 7 and 8 guard this from two sides: a
    token that cannot push workflows, and the code owner's review.
  - **The agent can approve pull requests of a code owner.** GitHub counted the App's review of
    a pull request that the only code owner had opened. Changes to the rules stay blocked,
    since `harness-guard` accepts `approvers` only. Its own pull requests it cannot approve.
- **Each new commit needs a new approval**, also for harmless changes, such as a bot that
  updates an action in a workflow. `harness-rerun.yml` starts the check again after a review; it
  takes about half a minute. A pull request on top of another
  one is red while that one changes rules without an approval.

**Hooks, on the agent's machine**

- **The guards for protected files are not a wall.** Edits to `protected_paths` with edit
  tools and with MCP tools whose name says that they write are refused. So are shell
  commands whose text plainly writes there (`>`, `rm`, `sed -i`, `cp`). A script gets past
  that, so the protected files are compared before and after each command. A change that
  does not come from a pull, a checkout or a stash is told to the agent, and sends it back
  once if it is still there at the stop. Not noticed: files that git ignores (except hooks in
  `.claude/settings.local.json`), and commands that also remove or forge `.agent-state/hook/`.
  A record in `.agent-state/evidence/` that a command wrote without naming `check` in its text
  is not used at the stop; the check runs again. All of this runs on the agent's machine, so
  CI reruns everything. If `agent/checks.toml` does not load, the guard uses the default
  protected paths and says so.
- **The shell guard gives false alarms.** It cannot see who made a change: it may have been
  you, or another agent. A merge that combines rule changes of two branches is reported too,
  because the result is in no earlier commit. The agent is asked to leave such changes and
  mention them. The guard adds 0.2 to 0.5 seconds before and after each command, more in very
  large repositories or after work in several worktrees. It watches at most 5,000 protected files
  in each folder.
- **The sandbox is optional and covers Claude only.** With `init --with-sandbox`, Claude's
  shell commands cannot write to protected files. It is off until each person turns it on, has
  [its price](#steps) (step 11), and Anthropic does not call it a security boundary. Codex has
  a sandbox of its own, which the harness does not set up.
- **A broken hook costs a round, not the check.** If `uv` is missing or fails, the hook uses
  `python3` or `python`, 3.11 or later. If nothing starts, or the hook crashes, edits are
  refused and a stop is sent back once per turn; then it is allowed as UNVERIFIED. Shell
  commands go ahead, so that the agent can look for the cause. If all of `agent/kit/` is
  missing, only edits are refused and stops are allowed. `hook_failure = "allow"` in
  `[settings]` lets everything go ahead with a warning, as long as `agent/kit/hook.sh` is there.
  Refusing edits without `agent/kit/` needs Claude Code 2.1.295 or newer.
- **A hook that takes too long is not a pass.** It answers up to 10 seconds before the
  `timeout` in the hook file (300 seconds for the stop hook): the agent is sent back once
  and then finishes as UNVERIFIED. Keep `fast_timeout_seconds` at least 30 seconds below
  the timeout, or raise it in both hook files. This does not cover a `uv` that itself
  hangs. `doctor` warns.
- **Hooks give up, but unverified work is not pushed.** After `max_hook_rounds` blocks in one
  turn the stop is allowed as UNVERIFIED. While no file changes, later stops are allowed at
  once with the same message, in every session. The agent's `git push` and `gh pr create`,
  `merge` and `ready` are then refused; commits are not. That lasts until the fast checks
  pass and are recorded; in another session, only while no file changes. You can push from
  your own terminal. A push inside a script or under a git alias is not seen. If the cause was
  outside the files, such as a missing tool, run `check --tier fast` by hand once it is fixed.
- **The stop hook finds other worktrees by what a command names.** It checks the worktree
  where the agent is, and those where it changed files since they last passed: with its edit
  tools, or with a shell command that ran there or names the folder. A worktree that one command
  makes and changes is seen too, unless it also commits there. A script that changes a
  worktree it does not name is not seen. A subagent's own worktree is for its parent to
  check before it merges.
- **The pre-push hook is a reminder, not a gate.** `git push --no-verify` skips it, and each
  clone needs `init --with-git-hooks`. It judges the files on disk: with uncommitted
  changes it says so and goes on. It refuses to push a commit that is neither checked out
  nor on a server.

**Checks and evidence**

- **No enabled checks is not a pass.** `check` then fails as `unverified`; the stop
  hook allows, with a message, and the agent cannot push until a pass is recorded. If checks exist but path filters skipped them all, the
  result is a pass labelled "no checks applied to the changed files".
- **A command can still hide a failure.** A string in `run` with a pipe or several lines
  stops at the first failure and fails. Not noticed: `a; b` on one line without a pipe,
  `a || true`, `a && b` on a line that is not the last, `x=$(a) b`, and `! a | grep bad`,
  which passes when `a` itself fails. Give each command its own check, or call a script.
- **A run without a record does not count.** If a sandbox forbids writing to
  `.agent-state/evidence/`, `check` prints its result and "NOT RECORDED". The stop hook, which
  runs outside that sandbox, runs the fast tier again and stores the record. The full tier,
  and both tiers without hooks, need a run outside the sandbox.
- **Checks may not rewrite tracked files.** A file that is written during a run makes the
  run `unverified`, also when it ends with the same content, because the checks may have
  seen something else. The result names the files. Name generated files in `rewrites` of the
  check that writes them: they may then be written again with the same content. An edit to those
  that is undone during the run is not noticed. Nor is a file that is made and deleted again.
- **A pipe that ends early fails.** `producer | head -1` and `producer | grep -q x` can fail with
  exit 141, depending on timing, because the producer is cut off. Write its output to a file first.
- **`prove` shows little.** One changed test that fails without the change is enough, and a
  missing name counts as weak proof. It is off until you enable it.
- **An unknown `base_ref` weakens the comparison.** If it is not fetched or shares no
  history with HEAD, commits may go unchecked. `check` warns, and the evidence lists
  it under "Not verified".
- **Some files are listed even if you did not change them.** Files that git was told to
  hide (`skip-worktree`, `assume-unchanged`) are named under "Not verified". In a sparse
  checkout, tests that are not on disk are named there too. Run `init`, `docs --write` and
  `upgrade` in a full checkout so they can distinguish omitted files from deleted files.
- **Evidence can expire without an edit.** A dated allowance is valid through the stated
  day. Rerun the checks after that day or when a required document becomes due. Stop and
  the pre-push hook use the same deadlines as `evidence`.
- **Large folders behind a link are compared by date.** Beyond 10,000 files or 500 MB, or
  with a file that cannot be read, the harness compares names, sizes and times, not
  contents. Such links are named under "Not verified". Beyond 100,000 files, or if a folder
  cannot be read, changes are not noticed at all, and that is said there too.
- **Ignored files are not watched, not even behind a link.** If a link leads to a folder
  of which git lists some files and ignores others, changes to the ignored ones go
  unnoticed. The evidence names the link.
- **A link to a build folder can make every run unverified.** If a check writes into a
  folder behind a link in the repository, the files change while the checks run. This
  includes large folders. List that link in `settings.fingerprint_exclude`.
- **Contents are remembered between runs.** A file is read again only if its size, times,
  inode or device changed. The memory is `.agent-state/evidence/digests.json`. A shell
  command that forges it can make old evidence look fresh, as if it forged the evidence.
  CI does not use it. To do without, set `HARNESS_NO_CACHE=1`.

**`tamper`**

- **It reads patterns, not meaning.** It fails if a test loses its last assertion or
  all of its code. It only lists a test that has fewer assertions than before, or was
  exchanged for a different one in the same file. It does not see an assertion that was
  made weaker (`== 3` to `> 0`), changed expected values, assertions that cannot be
  reached because of a `throw`, a `return` with a value or an environment variable, mocks of the
  code under test, a second Python test of the same name, or removed rows of a table of cases.
  Assertions under `if False`, or whose failure is swallowed, do not count.
- **It follows tests by name.** A deleted test counts as moved if another changed file
  gains a test of the same name, also if that is a different test. The message names
  that file. Names such as `renders` occur often, so look at it.
- **It knows the usual spellings only.** List others in `test_definitions` and
  `assertion_patterns`. A marker in a variable is seen if the variable is in the same file,
  or its name contains `skip` or `xfail`. A test that calls an unchanged helper in
  another file counts as asserting only if the helper's name says so (`check_...`,
  `assert_...`). Python and JavaScript are read only in test files: those in `test_globs`
  and those with the usual names and folders. A test moved to where the runner's
  settings do not look fails, if those can be read. One moved to a place that your build does not
  compile is not noticed, except for a removed Rust `mod` line.
- **It fails on some changes that are right**, such as a new `skipif` on an old test, two
  tests that become one, or a deleted helper in a test folder. A person then [allows](#approving-a-removed-or-skipped-test) them.
- **Rust doc tests are only counted.** Turning an example into ` ```ignore ` or ` ```text `
  fails. Deleting one, or marking it `no_run`, is not noticed.
- **Test settings are judged where they can be read.** A change fails if it filters tests
  (`-k`, `-m`, `--deselect`, `grep`, `testNamePattern`, `default-filter`,
  `TestCaseFilter`), leaves out a test file that existed before (`testpaths`, `python_files`,
  `norecursedirs`, `exclude`, `testMatch`, `testDir`, `<Compile Remove>`), or makes
  a test script pass always (`|| true`). Values that code computes, imported presets,
  file names given to a test script and all other changes are only listed under
  "Not verified". These files are read. For Python: `pytest.ini`, `pytest.toml` (also with a
  leading dot), `conftest.py`, `setup.cfg`, `tox.ini` and `[tool.pytest]`. For JavaScript:
  Vitest, Vite, Jest, Mocha and Playwright settings, and in `package.json` the `jest`, `mocha`
  and `vitest` keys and scripts with "test" in the name. For Rust: `.config/nextest.toml`.
  For .NET: `*.runsettings`, and in `*.csproj` and `Directory.Build.props` or `.targets` the
  `Compile` items and test properties. Other places, such as a `Makefile`, are not read.

## Windows

- **Claude Code:** run it in WSL2 or in the dev container that `init` installs at
  `.devcontainer/devcontainer.json`.
- **Codex:** can run natively on Windows with its own sandbox. The hook file has a
  separate Windows command, which is untested. It does not use `hook.sh`: if neither `uv`
  nor `py` starts, nothing is checked there.
- **WSL2:** keep the repository on the Linux filesystem, for example
  `~/code/project`, not under `/mnt/c`. File access across that boundary is slow,
  and every check run hashes the whole tree. Nothing is remembered between runs on native
  Windows, which has no reliable time of last change.
- **One clone per environment.** Do not share a working tree between Windows and
  WSL2.
- **Interpreter names:** hooks try `uv` first, which has the same name everywhere, so it
  does not matter whether the machine has `python`, `python3` or `py`. Do not
  replace it with a bare interpreter name.
- **Line endings:** `init` creates `.gitattributes` with `* text=auto eol=lf` if you
  have none. If you have one, add that line yourself.

## What is unverified

The hooks were tried on Linux in Claude Code 2.1.357 and Codex 0.179.0, with a mock
model in place of a real one. [Build notes](build-notes.md) say exactly what ran. Check
the rest in your own setup before relying on it.

- Nothing has been tested on native Windows or macOS. This includes the
  `commandWindows` lines in `.codex/hooks.json`, the search for Git's `bash`, and the
  pre-push hook on Windows.
- No session with a real model has used the hooks.
- The Codex trust step: the test sessions used the flag that bypasses it.
- The Claude session-start hook, which repeats the rules after a compaction.
- Code mode in both agents. Their docs say that hooks see the calls made from code.
- The guard for PowerShell commands, which rests on unit tests, and Claude's Monitor tool.
- The sandbox settings were tried in Claude Code 2.1.357 on Linux with a mock model, not on
  macOS or WSL2.
- The pre-push hook with a real husky, lefthook or Git LFS.
- On GitHub, `ruleset.json`, `harness-guard.yml` and the policy were tried in a public
  repository, with a GitHub App as the agent; [build notes](build-notes.md) say how. Not tried:
  a team with several code owners, pull requests from forks, the merge queue, and the approval
  step in `ci.yml`.
- The dev container was built with the command line tool, not opened in an editor, and
  nobody signed in to Claude in it.
- The tasks in `mise.toml` were not run. CI did install its tools from it.
- The Rust, Python and TypeScript preset commands were run on Linux, except
  `api-extractor`. cargo-machete 0.10.1 did not compile on Rust 1.97; 0.9.1 did.
- After that, some commands changed. The Rust ones now have `--all-features`, and no run of
  them in that form is recorded. The new TypeScript `types` and .NET `build` commands
  were run; the setup notes for ESLint, Vitest and Pyright were not.
- For .NET, restore, build, format, pack and `dotnet test` with xUnit were run, but `dotnet stryker`
  was not.
- `prove` was run with cargo, pytest and Vitest on tiny projects. For .NET, only its reading of
  real `dotnet test` output was tried; for cargo nextest, output written from memory.
- `metrics` was run only on a tiny test repository. Its default agent logins are guesses;
  pass your own with `--agent-login`.
