# Installed only on request

- **`sandbox.json`**: `init --with-sandbox` merges it into `.claude/settings.local.json`, and
  adds your `protected_paths`. Claude's shell commands then cannot write to those files.
  Each person does this once per clone. It has a price: see step 11 of the setup.
- **`pre-push`**: `init --with-git-hooks` makes git call it before a push. It refuses a push
  without a fresh pass of the fast checks. `git push --no-verify` skips it. Also once per
  clone.
- **`ruleset-solo.json`** is not here but in `.github/`, next to `ruleset.json`: the rules for
  a person who works alone. Apply one of the two.

See [setup.md](../docs/setup.md).
