# Structure and boundaries

How to give a repository a structure that stays, and how to move an existing one there.
The rules themselves are yours and live in your repository. The harness runs them.

Folder names matter less than whether something enforces the boundaries. Group code by
feature, let imports run one way (`shared` → `features` → `app`), and do not let features
import each other.

## Moving an existing repository

1. **Write `ARCHITECTURE.md`**: `cli.py docs --write` starts it from
   [the template](../templates/architecture.md) with your folders. Describe the target, and under "On the move" what new code does until you get there.
2. **Write the boundary rules** for the target, as below.
3. **Record today's violations.** From then on only new ones fail.
4. **Set `blocking = true`** on `import-boundaries`. This works before any file has moved.
5. **Move one module at a time**, each in its own pull request without other changes. The
   list of known violations gets shorter with each.
6. When the list is empty, delete it and the "On the move" section.

Moving a test to another file under the same name is fine for `tamper`. A changed boundary
file is a rule: in a pull request it needs an
[approval](setup.md#approving-a-change-to-the-rules).

## The rules, per language

| Language | Boundary | Known violations |
|---|---|---|
| TypeScript | `forbidden` rules in `.dependency-cruiser.cjs` | `.dependency-cruiser-known-violations.json` |
| Python | contracts in `.importlinter` or `pyproject.toml` | `ignored_imports` in the contract |
| Rust | a crate per module; a crate can only use what its `Cargo.toml` names | not needed |
| .NET | a project per module, with its `ProjectReference`s, or an ArchUnitNET test | in the test |

**TypeScript.** No feature imports another:

```js
{ name: "no-cross-feature", severity: "error",
  from: { path: "^src/features/([^/]+)/" },
  to: { path: "^src/features/", pathNot: "^src/features/$1/" } }
```

The preset has the command that writes the list. The check fails if the file is missing;
without violations it holds `[]`. After a repair, take the entry out with the command
below. Nothing reminds you, and until then the same violation may come back:

```
npx --no-install depcruise src --config .dependency-cruiser.cjs --baseline --baseline-mode shrink-only
```

After moving files, their old paths are still in the list, so the check fails. A person
then records the list again with the command from the preset, on a commit that does nothing
but move. The number of entries must stay the same: that command takes in new violations too.

**Python.** The same rule, with one known violation. It needs import-linter 2.18; before
that, the option is called `ignore_imports`:

```ini
[importlinter]
root_package = shop

[importlinter:contract:features]
name = Features do not import each other
type = independence
modules =
    shop.orders
    shop.billing
ignored_imports =
    shop.orders -> shop.billing
```

import-linter fails when a listed import is gone, so the list cannot go stale. After moving
a module, change its path in the list. Agents may not edit `.importlinter` or
`importlinter.toml`, so there a person deletes the line; in `pyproject.toml` they can.

## The list may only shrink

`tamper` reports `skip-added` when a pull request adds known violations, also the first
time. A person approves that in `agent/tamper-allow.toml` (kind `skip-added`, the file as
path) and deletes the entry after the merge. A moved file changes its line in the list, not
the number of lines, so that passes. For the same reason `tamper` does not notice one
violation exchanged for another. It does report a new entry with `*`. Look at the list in review; code owners see each change.

A boundary check says nothing about what happens at run time. The real test of a module is
that it can be built and tested alone.

## One repository or several

Put what has to be released together in one repository. Use several if teams release
independently or some code needs restricted access. With several:

- Upgrade the harness in each with the same version, see [setup.md](setup.md#upgrading).
- Never count on merging in two repositories at once: add the new interface, move the
  users, then remove the old one.
- Test contracts between services with a tool made for it, such as Pact, as a check in
  each repository.
