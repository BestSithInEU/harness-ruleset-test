# 0001: Swallowed exception hid a failed import (example)

This record is invented, to show the format. Replace it with your first real
lesson.

- **Date:** 2026-01-15
- **What happened:** The agent wrapped a file import in `except Exception: pass`,
  which left the result empty. A malformed file was reported as "0 rows imported"
  instead of an error. A human noticed in review.
- **Root cause:** The task said the import must not crash. The agent met that by
  hiding the error. No check objected.
- **Layer chosen and why:** 2, static check. Layer 1 would mean redesigning error
  handling across the importer. The pattern is easy to match, and we expect it
  more than once a month, so a ten-minute rule pays for itself.
- **Check or rule added:** `agent/rules/python-no-swallowed-exception.yml`, with its
  test in `agent/rule-tests/python-no-swallowed-exception-test.yml`.
- **Fires on the mistake, silent on the fix:** yes / yes. (In a real record, name
  the two commits you ran it on.)
- **Fix commit:** `<sha>`
- **Model and version in use:** `<agent, version, model>`
- **Review date:** 2026-07-15. Remove the rule if it has not fired by then or if a
  linter now covers it.
