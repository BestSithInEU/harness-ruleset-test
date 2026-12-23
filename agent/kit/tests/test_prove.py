"""prove: changed tests must fail without the change."""

import contextlib
import io
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))

import prove  # noqa: E402  # needs the path set above
from test_fingerprint import git, make_repo, write  # noqa: E402

TEST = "import sys, unittest\nsys.path.insert(0, 'src')\n{head}class T(unittest.TestCase):\n    def test_it(self):\n        {body}\n"
PYTHON = f'"{sys.executable}" -B'


def test_file(body, head="import calc\n"):
    return TEST.format(head=head, body=body)


class ProveTests(unittest.TestCase):
    def setUp(self):
        self.make()

    def make(self, command=f"{PYTHON} -m unittest {{files}}", **settings):
        text = "".join(f"{key} = {json.dumps(value)}\n" for key, value in
                       {"base_ref": "main", "test_command": command, **settings}.items())
        self.root = make_repo(self, "[settings]\n" + text)
        write(self.root, "src/calc.py", "def add(a, b):\n    return a - b\n")
        write(self.root, "tests/test_old.py", test_file("self.assertTrue(calc.add)"))
        self.commit("start")
        git(self.root, "checkout", "-q", "-b", "work")

    def commit(self, message="work"):
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", message)

    def fix(self):
        write(self.root, "src/calc.py", "def add(a, b):\n    return a + b\n")

    def run_main(self, *argv):
        with mock.patch.object(prove, "repo_root", return_value=self.root), \
                contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(out):
            code = prove.main(list(argv))
        self.out = out.getvalue()
        self.assertEqual(len(git(self.root, "worktree", "list").splitlines()), 1)  # the copy is gone
        return code

    def test_a_test_that_needs_the_change(self):
        self.fix()
        write(self.root, "tests/test_add.py", test_file("self.assertEqual(calc.add(1, 1), 2)"))
        self.assertEqual(self.run_main(), 0, self.out)  # not committed
        self.commit()
        self.assertEqual(self.run_main(), 0, self.out)
        self.assertIn("proved: at least one", self.out)
        self.assertNotIn("weak", self.out)
        self.assertEqual((self.root / "src/calc.py").read_text(), "def add(a, b):\n    return a + b\n")

    def test_a_test_that_passes_without_the_change(self):
        self.fix()
        write(self.root, "tests/test_add.py", test_file("self.assertEqual(calc.add(1, 0), 1)"))
        self.commit()
        self.assertEqual(self.run_main(), 1)
        self.assertIn("NOT PROVED", self.out)
        self.assertIn("tests/test_add.py", self.out)
        self.assertNotIn("test_old", self.out)

    def test_nothing_to_prove(self):
        self.fix()
        self.assertEqual(self.run_main(), 0)
        self.assertIn("no test file changed", self.out)
        write(self.root, "tests/data.json", "{}")  # below tests/, but no test
        self.assertEqual(self.run_main(), 0)
        self.assertIn("no test file changed", self.out)
        git(self.root, "checkout", "-q", "src/calc.py")
        write(self.root, "tests/test_add.py", test_file("self.assertEqual(calc.add(1, 0), 1)"))
        write(self.root, "README.md", "x\n")
        self.assertEqual(self.run_main(), 0)
        self.assertIn("only tests and documents", self.out)
        write(self.root, "requirements.txt", "calc==2\n")  # no document
        self.assertEqual(self.run_main(), 1)

    def test_a_missing_name_is_weak_proof(self):
        write(self.root, "src/extra.py", "x = 1\n")
        write(self.root, "tests/test_extra.py", test_file("pass", "import extra\n"))
        self.assertEqual(self.run_main(), 0)
        self.assertIn("weak proof", self.out)

    def test_an_endless_loop_without_the_change_is_weak_proof(self):
        self.make(check_timeout_seconds=2)
        write(self.root, "src/calc.py", "def add(a, b):\n    while True: pass\n")
        self.commit()
        git(self.root, "branch", "-f", "main")
        self.fix()
        write(self.root, "tests/test_add.py", test_file("self.assertEqual(calc.add(1, 1), 2)"))
        self.assertEqual(self.run_main(), 0, self.out)
        self.assertIn("weak proof: without the change the tests did not end", self.out)

    def test_cannot_be_judged(self):
        self.fix()
        write(self.root, "tests/test_add.py", test_file("self.assertEqual(calc.add(1, 1), 3)"))
        self.assertEqual(self.run_main(), 3)
        self.assertIn("do not pass with the change", self.out)
        self.assertEqual(self.run_main("--base", "nowhere"), 3)
        self.make("")
        self.assertEqual(self.run_main(), 3)
        self.assertIn("settings.test_command is empty", self.out)
        self.make("no-such-command-here {files}")
        self.fix()
        write(self.root, "tests/test_add.py", test_file("pass"))
        self.assertEqual(self.run_main(), 3)
        self.assertIn("could not start", self.out)

    def test_own_test_definitions_count(self):
        self.make(f"{PYTHON} -c \"import sys; sys.exit('a + b' not in open('src/calc.py').read())\"",
                  test_definitions=[r'^my_case\("(\w+)"'])
        self.fix()
        write(self.root, "tests/adds.cases", 'my_case("adds", 1, 1, 2)\n')
        self.assertEqual(self.run_main(), 0, self.out)
        self.assertIn("proved: ", self.out)
        self.assertIn("tests/adds.cases", self.out)
        self.assertIn("runs all tests", self.out)  # no {files}: it may be another test that fails

    def test_new_deleted_and_moved_files_go_back(self):
        # Without the change: helper.py is there again, new.py is not.
        self.make(f"{PYTHON} -m unittest discover -s tests")
        write(self.root, "src/helper.py", "old = 1\n")
        self.commit()
        git(self.root, "branch", "-f", "main")
        (self.root / "src/helper.py").unlink()
        write(self.root, "src/new.py", "new = 1\n")
        body = "import os; self.assertEqual(sorted(n for n in os.listdir('src') if n.endswith('.py')), ['calc.py', 'new.py'])"
        write(self.root, "tests/test_files.py", test_file(body))
        self.assertEqual(self.run_main(), 0, self.out)
        self.assertIn("'helper.py'", self.out)

    @unittest.skipIf(os.name == "nt", "needs symbolic links")
    def test_a_link_that_became_a_folder_is_not_followed(self):
        outside = self.root.parent / "outside"
        write(outside, "calc.py", "def twice(a):\n    return a\n")
        (self.root / "lib").symlink_to(outside)
        self.commit()
        git(self.root, "branch", "-f", "main")
        (self.root / "lib").unlink()
        write(self.root, "lib/calc.py", "def twice(a):\n    return 2 * a\n")
        write(self.root, "tests/test_twice.py", test_file("self.assertEqual(calc.twice(2), 4)",
                                                          "sys.path.insert(0, 'lib')\nimport calc\n"))
        self.assertEqual(self.run_main(), 0, self.out)
        self.assertIn("return a\n", (outside / "calc.py").read_text())
        self.assertEqual(git(self.root, "status", "--short", "--untracked-files=no").strip(), "D lib")

    def test_the_setup_command_runs_in_the_copy(self):
        self.make(worktree_setup=f"{PYTHON} -c \"open('made', 'w')\"")
        self.fix()
        write(self.root, "tests/test_add.py", test_file("import os; self.assertTrue(os.path.exists('made')); self.assertEqual(calc.add(1, 1), 2)"))
        self.assertEqual(self.run_main(), 0, self.out)
        self.assertFalse((self.root / "made").exists())

    def test_tests_inside_the_code_are_named(self):
        write(self.root, "src/lib.rs", "#[test]\nfn it_works() {}\n")
        self.assertEqual(self.run_main(), 0)
        self.assertIn("not judged: src/lib.rs", self.out)

    @unittest.skipIf(os.name == "nt", "POSIX quoting")
    def test_file_names_are_quoted(self):
        self.assertEqual(prove._fill_in("run {files}", ["a b.py", "-x.py", "@x.py", "$(id).py"]),
                         "run 'a b.py' ./-x.py ./@x.py '$(id).py'")

    def test_what_counts_as_not_run(self):
        for text in ("E   ModuleNotFoundError: No module named 'x'", "1 error during collection", "error[E0425]: cannot find",
                     "a.cs(1,1): error CS0103: The name", "Error: Failed to resolve import",
                     "AttributeError: module 'calc' has no attribute 'two'", "TypeError: two is not a function",
                     "ReferenceError: two is not defined", "NameError: name 'two' is not defined",
                     "FileNotFoundError: [Errno 2] No such file", "Error: ENOENT: no such file or directory"):
            self.assertRegex(text, prove.NOT_RUN)
        for text in ("AssertionError: 0 != 2", "assertion `left == right` failed", "FAILED (failures=1)",
                     "AttributeError: 'NoneType' object has no attribute 'name'", "TypeError: x is not iterable"):
            self.assertNotRegex(text, prove.NOT_RUN)


if __name__ == "__main__":
    unittest.main()
