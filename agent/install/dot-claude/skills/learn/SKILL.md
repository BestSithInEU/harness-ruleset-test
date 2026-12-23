---
name: learn
description: Turn a mistake that a person had to correct into a lesson and, where possible, a check that catches it next time. Use when the user corrects your work and wants it remembered, or asks to learn from a mistake.
---

# Learn from a correction

The result is a draft. People own `agent/`, so do not write there.

1. **State the mistake** in one sentence, with the user's own words for the correction.
   If you are not sure what was wrong, ask. Leave out matters of taste that came up once.
2. **Look for what exists.** Read `agent/lessons/`, `agent/rules/` and `agent/checks.toml`.
   If a rule covers it, say why it did not fire, and draft a change to that rule instead.
3. **Choose the highest layer that works**, as `agent/lessons/README.md` describes: make
   the mistake impossible in the code, then a static check, a test, a line in
   `AGENTS.md`, or a reviewer. Say why the layers above do not work.
4. **Draft it** under `.agent-state/lessons/<short-name>/`, with the paths the files will
   have later: the record from `agent/lessons/0001-example.md`, and the rule with its rule
   test, or the check. Match the structure of the code with ast-grep where you can. A text
   pattern is easy to get around without meaning to.
5. **Try it.** Show that it fires on the mistake and is silent on the corrected code and on
   the rest of the repository. For an ast-grep rule, copy `agent/sgconfig.yml` next to the
   drafted `rules/` and `rule-tests/`, and run both with that copy, since the usual command
   does not see drafts:

   ```
   ast-grep test --skip-snapshot-tests -c .agent-state/lessons/<short-name>/agent/sgconfig.yml
   ast-grep scan -c .agent-state/lessons/<short-name>/agent/sgconfig.yml --globs "!agent/**"
   ```

   Say so if you could not run it.
6. **Hand it over.** Show the draft, what it would have caught, its false alarms, and the
   command with which the user copies it into place. New checks start with
   `blocking = false`. Stop there.
