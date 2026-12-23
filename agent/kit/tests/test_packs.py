"""Packs in general, and the runner of the TLA+ pack without Java."""

import contextlib
import importlib.util
import io
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))

import hook  # noqa: E402
import registry  # noqa: E402
import util  # noqa: E402
from test_check import entry  # noqa: E402
from test_fingerprint import make_repo, write  # noqa: E402

TLA = KIT.parent / "packs" / "tla"
spec = importlib.util.spec_from_file_location("tlc", TLA / "tlc.py")
if spec is None or spec.loader is None:
    raise ImportError(f"Cannot load {TLA / 'tlc.py'}")
tlc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tlc)

GOOD = "Model checking completed. No error has been found.\n12 states generated, 1,234 distinct states found, 0 states left"


class PackTests(unittest.TestCase):
    def load(self, head, pack, body=""):
        root = make_repo(self, head + "\n" + body, init=False)
        if pack is not None:
            write(root, "agent/packs/extra/pack.toml", pack)
        return registry.load(root)

    def test_a_pack_adds_checks_and_paths(self):
        reg = self.load('packs = ["extra"]', '[settings]\nprotected_paths = ["specs/**/MC*"]\n' + entry("more"), entry("own"))
        self.assertEqual([check.name for check in reg.checks], ["own", "more"])
        self.assertIn("agent/", reg.settings.protected_paths)
        self.assertTrue(hook.is_protected("specs/a/MCA.cfg", reg.settings.protected_paths))
        self.assertEqual(self.load("", entry("more"), entry("own")).checks[-1].name, "own")  # not switched on

    def test_the_project_can_replace_a_check(self):
        reg = self.load('packs = ["extra", "extra"]', entry("same"), entry("same", timeout_seconds=7))
        self.assertEqual([check.timeout_seconds for check in reg.checks], [7])

    def test_mistakes_are_errors(self):
        for head, pack in (('packs = ["extra"]', None), ('packs = "extra"', ""), ('packs = ["../x"]', ""),
                           ('packs = ["extra"]', "[settings]\nmax_hook_rounds = 0\n"),
                           ('packs = ["extra"]', 'packs = ["other"]\n'), ('packs = ["extra"]', "nonsense = 1\n")):
            with self.subTest(head=head, pack=pack), self.assertRaises(util.HarnessError):
                self.load(head, pack)

    def test_shipped_packs_load(self):
        for path in KIT.parent.glob("packs/*/pack.toml"):
            root = make_repo(self, f'packs = ["{path.parent.name}"]\n', init=False)
            write(root, f"agent/packs/{path.parent.name}/pack.toml", path.read_text(encoding="utf-8"))
            self.assertTrue(registry.load(root).checks)


class TlcTests(unittest.TestCase):
    def setUp(self):
        self.root = make_repo(self, init=False)
        for name, value in (("ROOT", self.root), ("jar_is_good", lambda: True)):
            patcher = mock.patch.object(tlc, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def model(self, config="INVARIANT A\n", name="MCA.cfg"):
        write(self.root, "specs/a/MCA.tla")
        write(self.root, f"specs/a/{name}", config)

    def run_main(self, output=GOOD, code=0, java: str | None = "/bin/java"):
        done = subprocess.CompletedProcess([], code, output)
        with mock.patch.object(tlc.subprocess, "run", return_value=done) as self.ran, \
                mock.patch.object(tlc.shutil, "which", return_value=java), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            result = tlc.main([])
        self.out = out.getvalue()
        return result

    def test_good_model(self):
        self.model()
        self.model(name="MCA.large.cfg")
        self.assertEqual(self.run_main(), 0)
        self.assertIn("2 of 2 models hold", self.out)
        self.assertEqual({call.args[0][-1] for call in self.ran.call_args_list}, {"MCA.tla"})

    def test_nothing_to_check_is_a_failure(self):
        self.assertEqual(self.run_main(), 1)
        for config in ("SPECIFICATION Spec\n", "\\* INVARIANT A\n", "(* INVARIANT A *)\n",
                       "INVARIANTS A B\n", "INVARIANT\n  A\n", "INVARIANT A B\n", "INVARIANT A\nPROPERTIES B\n"):
            with self.subTest(config):
                self.model(config)
                self.assertEqual(self.run_main(), 1)
                self.ran.assert_not_called()

    def judged_plain(self, definition, config="PROPERTY P\n", **modules):
        write(self.root, "specs/a/MCA.cfg", config)
        write(self.root, "specs/a/MCA.tla", "---- MODULE MCA ----\nEXTENDS Naturals, A\nVARIABLE x\n" + definition + "\n====\n")
        for name, text in {"A": "Low == x <= 1\nInit == x = 0\n", **modules}.items():
            write(self.root, f"specs/a/{name}.tla", text)
        return "INVARIANT P" in (tlc.problem(self.root / "specs/a/MCA.cfg") or "")

    def test_a_condition_on_one_state_is_no_property(self):
        # TLC looks at it in the first state only, and says that it holds.
        for definition in ("P == x <= 1", "P == Low", "P ==\n  /\\ Low\n  /\\ x # <<>>", 'P == x = "[]x"',
                           "P == Low \\* [] is what it needs", "Q == [](x = 1)\nP == Low\nR == <>Low",
                           "LOCAL P == \\A y \\in {1} : x = y", "P ==\n  LET\n    Q == x\n  IN Q = 1"):
            with self.subTest(definition):
                self.assertTrue(self.judged_plain(definition))
        self.model("PROPERTY P\nINVARIANT P\n")
        write(self.root, "specs/a/MCA.tla", "P == TRUE\n")
        self.assertEqual(self.run_main(), 1)
        self.ran.assert_not_called()

    def test_a_property_over_time_is_left_to_tlc(self):
        for definition in ("P == []Low", "P == <>(x = 1)", "P == Low ~> x = 2", "Q == []Low\nP == Q", "P == WF_x(Low)",
                           "P == [][x' = 1]_x", "P == [Low]_x", "P ==\n  LET Q == x\n  IN <>(Q = 1)",
                           "P ==\n\n  /\\ Low\n\n  /\\ []Low"):
            with self.subTest(definition):
                self.assertFalse(self.judged_plain(definition))

    def test_in_doubt_a_property_is_left_to_tlc(self):
        for definition, config, modules in (
                ("", "PROPERTY P\n", {}),                                           # not found
                ("  P == Low", "PROPERTY P\n", {}),
                ("  Q == []Low\nP == Q", "PROPERTY P\n", {}),  # as in the `define` of PlusCal
                ("Abstract == INSTANCE B\nP == Abstract!Spec", "PROPERTY P\n", {}),  # a refinement
                ("INSTANCE B\nP == Spec", "PROPERTY P\n", {}),
                ("P == Low", "CONSTANT Low <- Real\nPROPERTY P\n", {}),
                ("P == Low", "PROPERTY P\n", {"A": "EXTENDS Elsewhere\n"})):
            with self.subTest(definition=definition, config=config):
                self.assertFalse(self.judged_plain(definition, config, **modules))

    def test_the_example_is_accepted(self):
        for config in (TLA / "example").glob("*.cfg"):
            self.assertIsNone(tlc.problem(config))
            text = config.read_text(encoding="utf-8").replace("INVARIANT C", "PROPERTY C")
            for path in (TLA / "example").glob("*.tla"):
                write(self.root, f"specs/a/{path.name}", path.read_text(encoding="utf-8"))
            write(self.root, f"specs/a/{config.name}", text)
            self.assertIn("INVARIANT ChargedAtMostOnce", tlc.problem(self.root / "specs/a" / config.name))

    def test_results_that_are_not_a_pass(self):
        self.model()
        for output, code in (("Error: Invariant A is violated.", 12), ("", 0), ("No error has been found", 0),
                             (GOOD.replace("1,234", "1"), 0)):
            with self.subTest(output):
                self.assertEqual(self.run_main(output, code), 1)
                self.assertIn("FAIL  specs/a/MCA.cfg", self.out)
        self.run_main("x\nError: Invariant A is violated.\nError: The behavior\n", 12)
        self.assertIn("MCA.cfg: Invariant A is violated. (exit 12)", self.out)

    def test_missing_module_java_or_jar(self):
        write(self.root, "specs/b/MCB.cfg", "INVARIANT A\n")
        self.assertEqual(self.run_main(), 1)
        self.assertIn("MCB.tla is missing", self.out)
        self.assertEqual(self.run_main(java=None), 127)
        with mock.patch.object(tlc, "jar_is_good", return_value=False):
            self.assertEqual(self.run_main(), 127)
            self.assertIn("--install", self.out)

    def test_install_refuses_another_file(self):
        with mock.patch.object(tlc, "JAR", self.root / "x.jar"), mock.patch.object(tlc, "jar_is_good", return_value=False), \
                mock.patch.object(tlc.urllib.request, "urlopen", return_value=io.BytesIO(b"other")), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(tlc.main(["--install"]), 1)
            self.assertFalse((self.root / "x.jar").exists())


if __name__ == "__main__":
    unittest.main()
