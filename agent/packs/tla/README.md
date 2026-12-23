# TLA+ pack

Checks models of your design with TLC in the full tier and in CI. Use it where the order
of events can go wrong: retries, queues, locks, caches, payments, permissions. For plain
logic, property tests find more for less work.

**It checks the design, not the code.** A model can hold while the code does something
else. See [Connect it to the code](#connect-it-to-the-code).

## Switch it on

1. Put this in `agent/checks.toml`, above `[settings]`:

   ```toml
   packs = ["tla"]
   ```

2. Start from the example: `mkdir -p specs && cp -r agent/packs/tla/example specs/payment`.
   The check fails while there is no model.
3. Install Java 11 or newer, then TLC. The file goes to `.agent-state/tools/`, and its
   checksum is compared on every run. Each clone and worktree needs this once:

   ```
   uv run --no-cache --no-project --python 3.13 agent/packs/tla/tlc.py --install
   ```

4. In `.github/workflows/ci.yml`, uncomment "Set up TLA+". CODEOWNERS has the line for
   the model files already, unless you wrote your own file.
5. Tell agents about it, under "Project facts" in `AGENTS.md`, for example: "The payment
   protocol is specified in `specs/payment/Payment.tla`. Change it before the code when a
   step is added or its order changes."

## Files

| File | Holds | Who changes it |
|---|---|---|
| `specs/x/X.tla` | the design: state and steps | anyone, with review |
| `specs/x/MCX.tla` | the properties | people |
| `specs/x/MCX.cfg` | which properties are checked, and the size of the model | people |
| `specs/x/MCX.large.cfg` | another size of the same model | people |

The edit guard refuses `specs/**/MC*` to agents. An agent proposes a property in its
message, and a person adds it. Modules that a model extends must be in the same folder.

## What counts as a failure

- A violated property, a deadlock, or an error in the specification.
- A plain condition under `PROPERTY`, such as `charges <= 1`. TLC looks at it in the first
  state only, so it would hold whatever happens later. Write `INVARIANT Name` for what is
  true in every state, and `PROPERTY Name` for what has `[]`, `<>` or `~>` in it.
- No model, a model without properties, or one in which nothing can happen.
- In `tamper`: a property removed from a `.cfg`, a new `CONSTRAINT`, which leaves states
  out, and `CHECK_DEADLOCK FALSE`.

The condition is found by reading the text. If its definition is indented, comes from a module
in another folder, or is replaced in the `.cfg`, this is not noticed.

It does not notice a property rewritten to be always true, a smaller constant, or a step
removed from the design, such as the loss of a message. Review those by hand. When you
write a property, break the design once to see it fail: in the example, let `Handle`
always charge.

A check named `tla` in `agent/checks.toml` replaces the one of the pack, for example to
raise `timeout_seconds`. Keep models small enough for CI, a minute or two.

## Connect it to the code

Pick one of these for each specification that matters:

- **Same steps in tests.** Turn each step of the design into an operation of a stateful
  property test (Hypothesis `RuleBasedStateMachine`, proptest-state-machine, fast-check
  commands) and assert the same properties on the real code.
- **Check traces.** Let the tests log each state change, and check with TLC that the
  logged sequence is one the specification allows.
