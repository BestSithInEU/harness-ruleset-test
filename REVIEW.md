# Review rules

For the single reviewer that runs once, at the end of a task. Review the diff
against the brief. Use a fresh context, not the session that wrote the code.

## What counts as important

Report as important only what should stop the merge:

- The change does not do what the brief asked, or does something it ruled out.
- Wrong results, data loss, a security hole, a race, or a broken public interface.
- An error that is swallowed or hidden from the caller.
- A test or check that was weakened, or a claim the evidence does not support.

For each one give the file and line, the input or sequence that triggers it, and
what goes wrong. If you cannot describe the failure, mark it as a question.

## Nit cap

At most three nits per review. If there are more, say how many you left out.
Nits never block a merge.

## Do not report

- Style, formatting or naming that a formatter or linter owns.
- Problems in code outside the diff, unless the diff makes them reachable. If one is
  serious, list it last as **pre-existing**. It does not block, and its repair is another
  task.
- Hypothetical future needs.
- Praise or a restatement of the diff.

## Always check

- Does the change meet every "done when" item in the brief?
- Does the evidence section name the final commit, with no tier marked STALE or
  missing? Is its "Not verified" list acceptable for this change?
- Were tests or checks deleted, skipped, loosened or silenced?
- Do the new tests fail without the change? If the `prove` check is on, read what it says:
  "weak proof" and "NOT PROVED" need your own look.
- Does the diff duplicate an existing helper? Name the helper.
- Is there an abstraction, option or layer with only one user? Say what to inline.
- Is code that the change made obsolete still there?

## Re-review

- Review only what changed since the last round.
- Do not repeat earlier findings. List any that are still open in one line each.
- Report a kind of bug once, and name every place in the diff that has it, so that one
  round repairs them all.
- Do not raise new nits after the first round.
- After three rounds, stop. Summarise what is unresolved and hand it to a human.
