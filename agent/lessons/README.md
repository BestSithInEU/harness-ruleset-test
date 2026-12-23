# Lessons

When the agent makes a mistake that a human had to catch, record it here and
decide what should catch it next time.

This folder is yours: it starts almost empty and fills up with what really happens. Do not
fill it in advance. An agent can draft a record: ask it to use the `learn`
skill, which writes to `.agent-state/lessons/`. A person decides
what goes in, because it can lead to a rule for everyone. An upgrade does not touch it.

## The loop

1. Copy `0001-example.md` to the next number, for example
   `0002-short-title.md`, and fill it in.
2. Pick the highest layer that can absorb the mistake.
3. Apply the break-even test.
4. Add the check or rule, or write down why you did not.
5. Set a review date. On that date, delete rules that no longer earn their place.

## Layers, highest first

| Layer | What it means | Where it goes |
|---|---|---|
| 1. Redesign | Change the code so the mistake is impossible, for example a type that cannot hold the bad value | The product code |
| 2. Static check | A lint, type or ast-grep rule | `agent/rules/` or `agent/checks.toml` |
| 3. Test | A test that fails on the mistake | The product test suite |
| 4. Instruction | One line in `AGENTS.md` | `AGENTS.md` at the repository root |
| 5. Human review | Leave it to the reviewer | `REVIEW.md`, or nowhere |

Higher layers cost no tokens per session and do not depend on the agent paying
attention. An `AGENTS.md` line is read in every session, so it has to earn its
place.

## Break-even test

Compare the two costs over the next six months:

- Recurrence: how often it will happen, times the cost each time it does.
- Automation: the time to write the check, plus its run time, plus the time
  people lose to false alarms.

Automate if recurrence costs more. For a first occurrence with a low cost, write
the record and wait. For anything that can lose data or leak secrets, once is
enough.

## New checks start non-blocking

1. Add the check with `blocking = false` in `agent/checks.toml`. For an ast-grep
   rule, use `severity: warning`.
2. Show that it fires on the original mistake: run it on the commit before the
   fix.
3. Show that it stays silent on the fix.
4. Promote it: `blocking = true`, or `severity: error`. An ast-grep rule blocks only
   if the `ast-grep-scan` check in `agent/checks.toml` is enabled and blocking too.

If it fires on correct code, fix the check or remove it. Do not teach people to
ignore it.
