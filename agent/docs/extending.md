# Extending the harness

Files under `agent/` are changed by humans through review. After any change here,
run the harness's own tests:

```
uv run --no-cache --no-project --python 3.13 -m unittest discover -s agent/kit/tests -v
```

The language presets leave these tests out of the registry, so neither the hooks nor
CI run them unless you add them as a check.

Below, `cli.py <command>` is short for
`uv run --no-cache --no-project --python 3.13 agent/kit/cli.py <command>`.

## Where a rule goes

For folders, module boundaries and moving to a new structure, see
[structure.md](structure.md).

Rules about your own project, such as its structure and conventions, live in its own
repository: commands in `agent/checks.toml`, code patterns in `agent/rules/`, and what no
tool can check in `AGENTS.md` and `REVIEW.md`. Keep a rule out until the convention is
settled, or set `blocking = false` while the code moves to it.

A pack is for a set of checks that several projects use unchanged. Switch it on above
`[settings]` in `agent/checks.toml`:

```toml
packs = ["tla"]
```

There is one: [`tla`](../packs/tla/README.md) checks TLA+ models of a design. To write
another, add `agent/packs/<name>/pack.toml`. It has the format of `agent/checks.toml`, but
its `[settings]` may only add to `protected_paths`, `test_globs` and `fingerprint_exclude`.
A check of the same name in `agent/checks.toml` replaces the one of the pack. Add its
protected paths to `.github/CODEOWNERS`.

## Add a check

1. Add a block to `agent/checks.toml`:

   ```toml
   [[check]]
   name = "migration-order"   # must differ from every other check in the file
   tier = "full"
   run = "python scripts/check_migrations.py"
   fix = "Renumber your migration so that it comes last. Do not edit a merged one."
   blocking = false
   ```

2. Choose the tier. `fast` runs each time an agent tries to finish, within
   `fast_timeout_seconds` for the whole tier. Put anything slow in `full`. If you raise
   that setting, keep it at least 30 seconds below the stop hook's `timeout` (300) in
   `.claude/settings.json` and `.codex/hooks.json`, or raise both timeouts too.
   Otherwise the hook answers before the checks are done, and the work ends as UNVERIFIED.
3. Write `fix` as an instruction. It is what the agent reads on failure.
4. If the tool is new, make sure `.github/workflows/ci.yml` installs it, and add it to
   `mise.toml` if you use that.
5. Run `cli.py check --tier full --all`. Unknown or misspelled keys are reported
   as errors.
6. Set `blocking = true` once the check has caught a real mistake and stayed
   silent on correct code.

To limit a check to some files, set `paths`. Patterns start at the repository root:
`*.py` matches files in the root only, `**/*.py` at any depth, and a plain folder name
such as `src` everything below it. `{a,b}` and a leading `!` are errors: write one pattern
per case, and `?` for a brace in a file name. `**` stands alone between slashes:
`src/**/*.py`, not `src/**.py`. The same goes for the other lists of
patterns in `agent/checks.toml`.

Changes to `agent/tamper-allow.toml` need no code either: see "Approving a removed or
skipped test" in [setup.md](setup.md).

To teach `tamper` a new skip marker, add a pattern to `skips` of the language in
`agent/kit/languages.py`, or to `maybe` if a condition decides. Add an example to
`agent/kit/tests/test_tamper.py`, and an awkward line to `SLOW` there, which checks that
large files stay fast. A new language needs a `test` pattern with a group `name`, and a
group `blank` for comments in `literals`. With a `style`, and patterns for `suite`,
`function` and `assertion`, bodies are compared too. Settings files are in
`agent/kit/runnersettings.py`: add the name to `FILES`, and to `_judge` what can leave tests
out. Own macros and helpers of one project need no code: see `test_definitions` and
`assertion_patterns` in [setup.md](setup.md#approving-a-removed-or-skipped-test).

## Add a lesson

1. Copy `agent/lessons/0001-example.md` to the next number.
2. Fill it in, and choose the layer using `agent/lessons/README.md`.
3. Add the check, rule, test or `AGENTS.md` line it calls for, in the same pull
   request.
4. Set the review date.

## Add an ast-grep rule with its test

1. Create `agent/rules/<id>.yml` with `severity: warning`. Copy an existing rule
   as a start. `message` says what is wrong; `note` says what to do instead.
2. Create `agent/rule-tests/<id>-test.yml` with the same `id`, at least one
   `valid` case (the fixed code) and one `invalid` case (the original mistake).
3. Run `ast-grep test -c agent/sgconfig.yml --skip-snapshot-tests`.
4. Run `ast-grep scan -c agent/sgconfig.yml --globs "!agent/**"` on the repository and look for false
   alarms.
5. Change to `severity: error` when it has proved itself. Only `error` findings
   make the scan fail.
6. Look at the `ast-grep-scan` check in `agent/checks.toml`. It must be enabled, and
   `blocking = true`, before any rule can stop a merge.

Always type `ast-grep`. On Linux, `sg` is a different program.

## Add another agent

1. Add its hook file under `agent/install/dot-<agent>/`. It holds no logic: it
   calls `sh agent/kit/hook.sh EVENT <agent>` with the events `stop`, `pretool` (before
   edits), `shell-before` and `shell-after`, as far as the agent has them. Copy the form of
   the existing files: they fall back to `cli.py hook EVENT --agent <agent>`, and end in
   `|| exit 1`, because uv exits 2 when it cannot start and agents read 2 as "block".
2. Add the agent to `AGENTS` in `agent/kit/adapters.py`, with a function for its input
   or replies where they differ from the existing ones. Add the name
   of its shell tool to `SHELL_TOOLS` there, its hook file to `HOOK_FILES` in both
   `agent/kit/doctor.py` and `agent/kit/hook.py`, and its edit tools to `_unguarded_tools`.
3. Add tests with its real input and output to `agent/kit/tests/test_adapters.py`.
4. Add its config folder to `protected_paths` in `agent/checks.toml` and to
   `.github/CODEOWNERS`.
5. Run `cli.py init` to install the new file. Existing files are left alone.
6. Try it: break a test, ask the agent to finish, and confirm it is sent back.

## Add a trigger later

A trigger starts an agent without a person asking, for example on a failed build
or a new issue. There are none today. Add one only when all of these hold:

- The task type has reached its `promote_after` count in `agent/trust.toml`.
- CI, the ruleset and the separate agent identity are in place and working.
- Someone is named to look at the results, and there is a spending cap.
- The trigger cannot be fed by people outside the team, or their text is treated
  as untrusted.

Then:

1. Pick one narrow task type, for example `failing-build-fix`.
2. Add one workflow, for example `.github/workflows/agent-build-fix.yml`, using the
   agent identity with only the permissions it needs.
3. Limit it to one run at a time, with a time limit and no automatic retry.
4. Have it open a pull request. Do not let it merge.
5. Run `cli.py metrics` before you start and again after a month. Remove the
   trigger if reverts and follow-up fixes rise.

## Swap the engine

The engine is `agent/kit/`. Everything else is data or one-line calls to it, so it
can be replaced by another tool or language.

1. Keep `agent/checks.toml`, `agent/rules/`, `agent/lessons/` and
   `agent/templates/`. Convert the registry only if the new tool cannot read it.
2. Keep the promises that the rest depends on: exit codes 0, 1 and 3; evidence tied
   to a tree hash; a broken hook costs one round, never an endless loop; three blocks at most; no
   enabled checks is never a pass; `agent/tamper-allow.toml` needs a reason.
3. Change the callers, and `CLI_PATH` in `doctor.py` and `CLI` in `hook.py` if you keep
   those: `agent/checks.toml`, `agent/install/dot-claude/settings.json`,
   `agent/install/dot-codex/hooks.json`, `agent/kit/hook.sh`,
   `agent/install/dot-github/workflows/ci.yml` and `harness-guard.yml`,
   `agent/install-optional/pre-push`,
   `agent/install/mise.toml` and `agent/install/AGENTS.md`, plus the copies already
   installed at the repository root.
4. Keep the CI job names `check-full` and `harness-guard`, which the ruleset requires.
5. Run both engines on the same commits for a week and compare the results.
6. Delete `agent/kit/`, and ask everyone to re-trust the Codex hooks.
