"""Independent hook processes must serialize updates to the same session."""

import itertools
import json
import multiprocessing
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import shellguard  # noqa: E402


def _command(path, call, started):
    # Simulate a long wait without making the test take a full hook timeout.
    with mock.patch.object(shellguard, "time", wraps=time) as clock:
        clock.monotonic.side_effect = itertools.count(0, 60)
        started.set()
        with shellguard.Watch(path, lambda root: {}) as watch:
            watch.before(call, [], False, False, {})
            if call == "crash":
                os._exit(23)  # Skip __exit__ and all other cleanup.


class WatchLock(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.path = Path(directory) / "s.shell.json"

    def worker(self, call):
        context = multiprocessing.get_context("spawn")
        started = context.Event()
        process = context.Process(target=_command, args=(self.path, call, started))
        process.start()
        self.addCleanup(self.stop, process)
        self.assertTrue(started.wait(10))
        return process

    @staticmethod
    def stop(process):
        if process.is_alive():
            process.kill()
        process.join(10)

    def test_a_slow_owner_keeps_its_lock(self):
        with shellguard.Watch(self.path, lambda root: {}) as watch:
            watch.before("first", [], False, False, {})
            second = self.worker("second")
            second.join(0.2)
            self.assertTrue(second.is_alive())
        second.join(10)
        self.assertEqual(second.exitcode, 0)
        state = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(set(state["open"]), {"first", "second"})

    def test_a_crash_releases_the_lock_without_committing(self):
        owner = self.worker("crash")
        owner.join(10)
        self.assertEqual(owner.exitcode, 23)
        next_hook = self.worker("next")
        next_hook.join(10)
        self.assertEqual(next_hook.exitcode, 0)
        state = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(set(state["open"]), {"next"})


if __name__ == "__main__":
    unittest.main()
