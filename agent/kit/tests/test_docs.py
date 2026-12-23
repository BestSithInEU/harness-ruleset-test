"""Outdated instructions."""

import contextlib
import io
import os
import shutil
import sys
import time
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))

import docs  # noqa: E402
from test_fingerprint import git, make_repo, write  # noqa: E402


class DocsTests(unittest.TestCase):
    def setUp(self):
        self.root = make_repo(self, '[settings]\nbase_ref = "main"\n')
        write(self.root, "old/thing.py")
        write(self.root, "docs/guide.md")
        self.commit()

    def commit(self):
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "x")

    def run_main(self, *args):
        before = os.getcwd()
        os.chdir(self.root)
        try:
            with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
                code = docs.main(list(args))
        finally:
            os.chdir(before)
        self.out = out.getvalue()
        return code

    def outdated(self, text, name="AGENTS.md"):
        write(self.root, name, text)
        code = self.run_main()
        found = [line.removeprefix("OUTDATED: ") for line in self.out.splitlines() if line.startswith("OUTDATED")]
        self.assertEqual(code, 1 if found else 0)
        return found

    def test_paths(self):
        write(self.root, "tests/test_a.py")
        write(self.root, "tools/x")
        self.commit()
        text = ("`src/a.txt`, `src/`\n`./old/thing.py`\n```\nrun old/thing.py --x\n```\n`old/thing.py:12`\n"
                "`tests/test_a.py::test_x`\n`tools/`\nSee @docs/guide.md\n")
        self.assertEqual(self.outdated(text), [])
        git(self.root, "rm", "-qr", "old", "tests", "tools", "docs")
        self.assertEqual([item.split(": ")[0] for item in self.outdated(text)],
                         [f"AGENTS.md:{line}" for line in (2, 4, 6, 7, 8, 9)])

    def test_what_is_no_path(self):
        for name in ("api/x", "internal/auth/x", "src/utils/date.ts", "test/x"):
            write(self.root, name)
        write(self.root, ".gitignore", ".agent-state/\ndist/\n")
        self.commit()
        self.assertEqual(self.outdated(
            "`feat/login` `application/json` `origin/main` `src/*.py` `src/<name>` `/etc/x` `https://a.b/src/c`\n"
            "`docs/fix-typo` `api/v1/users` `internal/auth.Service` `import x from 'src/utils/date'` `@scope/pkg`\n"
            "src/gone.txt without code marks, <!-- `old/gone.txt` --> `.agent-state/tasks/x` `src/dist/` `a@b.c`\n"), [])

    def test_build_folder_that_was_once_committed(self):
        write(self.root, "web/dist/x")
        self.commit()
        git(self.root, "rm", "-qr", "web")
        write(self.root, ".gitignore", ".agent-state/\ndist/\n")
        self.assertEqual(self.outdated("`web/dist/`\n"), [])

    def test_links(self):
        write(self.root, "docs/My Doc.md")
        self.assertEqual(self.outdated(
            "[a](docs/guide.md#x) [b](https://x.y) [c](#top) [d](mailto:a@b.c) [e](docs/My%20Doc.md) [f](docs/guide.md \"T\")\n"
            "[i](../../issues/new) `![alt](image-url)`\n```ts\nhandlers[event.type](payload)\n```\n"), [])
        self.assertEqual(self.outdated("[a](docs/gone.md \"T\")\n"), ["AGENTS.md:1: the link leads nowhere: docs/gone.md"])

    def test_root_relative_link_keeps_the_base_of_other_links(self):
        write(self.root, "AGENTS.md", "root")
        guide = write(self.root, "src/more.md", "more")
        for text in ("[Root](/AGENTS.md) [More](more.md)", "[More](more.md) [Root](/AGENTS.md)"):
            self.assertEqual(self.outdated(text, "src/AGENTS.md"), [])
        guide.rename(self.root / "more.md")
        self.assertEqual(self.outdated("[Root](/AGENTS.md) [More](more.md)", "src/AGENTS.md"),
                         ["src/AGENTS.md:1: the link leads nowhere: more.md"])

    def test_link_forms(self):
        for name in ("src/app/(auth)/page.tsx", "docs/a.png", "docs/a b.md"):
            write(self.root, name)
        self.assertEqual(self.outdated(
            "[a](src/app/(auth)/page.tsx) [b](docs/a.png?raw=true) [c](</docs/a b.md> \"T\") [d](/docs/guide.md#x)\n"
            "[e](/login) [f](//cdn.x/y.js) [g](src/app/\\(auth\\)/page.tsx)\n<img src=\"docs/a.png\"> <a href='#x'>x</a>\n"
            "[h]: docs/guide.md \"T\"\n[i]: https://x.y/z\n[^1]: Text, e.g./and more.\n[WIP]: draft\n"), [])
        write(self.root, "AGENTS.md", "x")
        template = "[a](../blob/main/docs/a.png) [b](../../tree/main/x) [c](/owner/repo/wiki/x.md)\n"
        self.assertEqual(self.outdated(template, ".github/pull_request_template.md"), [])
        for text, what in (("[a](/docs/gone.md)", "/docs/gone.md"), ("[a]: docs/gone.md", "docs/gone.md"),
                           ("[a](<docs/not here.md>)", "docs/not here.md"), ("[a](x(1)/(2).md)", "x(1)/(2).md"),
                           ('<a class="x" href="docs/gone.html">x</a>', "docs/gone.html")):
            with self.subTest(text):
                self.assertEqual(self.outdated(text + "\n"), [f"AGENTS.md:1: the link leads nowhere: {what}"])

    def test_removed_file_at_the_root(self):
        for name in ("legacy.py", "setup.py", "gen.json"):
            write(self.root, name)
        self.commit()
        text = "`legacy.py`, `python setup.py`, `gen.json`, `never.py`, `os.path`\n[x](/old)\n"
        self.assertEqual(self.outdated(text), [])
        git(self.root, "rm", "-qr", "legacy.py", "setup.py", "gen.json", "old")
        write(self.root, "tools/setup.py")  # moved
        write(self.root, ".gitignore", ".agent-state/\ngen.json\n")
        self.assertEqual(self.outdated(text), ["AGENTS.md:1: does not exist any more: legacy.py",
                                               "AGENTS.md:2: does not exist any more: /old"])

    def test_unstaged_deletion_of_a_bare_name(self):
        script = write(self.root, "build_app.py", "print('build')")
        self.commit()
        script.unlink()
        text = "Run `python build_app.py`"
        expected = ["AGENTS.md:1: does not exist any more: build_app.py"]
        self.assertEqual(self.outdated(text), expected)
        self.commit()
        self.assertEqual(self.outdated(text), expected)

    @unittest.skipIf(os.name == "nt", "symbolic links need a privilege on Windows")
    def test_bare_name_of_an_omitted_file_or_a_dangling_link(self):
        write(self.root, "build_app.py")
        (self.root / "local.toml").symlink_to("not-here")
        self.commit()
        git(self.root, "sparse-checkout", "set", "--no-cone", "/*", "!/build_app.py")
        self.assertFalse((self.root / "build_app.py").exists())
        self.assertEqual(self.outdated("`build_app.py` `local.toml`"), [])

    def test_package_scripts_and_nested_documents(self):
        write(self.root, "package.json", '{"scripts": {"lint": "x"}}')
        write(self.root, "packages/web/package.json", '{"scripts": {"dev": "x"}}')
        write(self.root, "packages/web/src/app.tsx")
        write(self.root, "packages/web/old/x")
        self.commit()
        git(self.root, "rm", "-qr", "packages/web/old")
        self.assertEqual(self.outdated(
            "`npm run lint` `cd packages/web && npm run dev` `npm run --silent x` `npm run -w web x` `pnpm run -r x`\n"
            "`yarn run eslint src` `npm run build:*`\n"), [])
        self.assertEqual(self.outdated("`npm run gone`\n"), ["AGENTS.md:1: no package.json has a script gone"])
        write(self.root, "AGENTS.md", "x")
        self.assertEqual(self.outdated("`src/app.tsx` `src/a.txt` `npm run dev`\n`old/x`\n", "packages/web/AGENTS.md"),
                         ["packages/web/AGENTS.md:2: does not exist any more: old/x"])

    def test_last_package_script_removed(self):
        text = "Use `npm run build`"
        self.assertEqual(self.outdated(text), [])  # no package information
        write(self.root, "package.json", '{"scripts": {"build": "tsc"}}')
        self.assertEqual(self.outdated(text), [])
        for manifest in ('{"scripts": {}}', '{}'):
            write(self.root, "package.json", manifest)
            self.assertEqual(self.outdated(text), ["AGENTS.md:1: no package.json has a script build"])

    def test_history_is_read_once(self):
        with mock.patch.object(docs.fingerprint, "_git", wraps=docs.fingerprint._git) as calls:
            docs.problems(self.root, {"AGENTS.md": " ".join(f"`a{number}/b`" for number in range(50))})
        self.assertEqual(sum("log" in call.args for call in calls.call_args_list), 1)

    def test_new_folder_and_the_architecture(self):
        write(self.root, "ARCHITECTURE.md", "| `src` | code |\n")
        self.assertEqual(self.run_main(), 0)
        write(self.root, "src/billing/deep/x", "x")
        write(self.root, "tests/x", "x")
        self.assertEqual(self.run_main(), 1)
        self.assertIn("does not mention the new folder src/billing/", self.out)
        self.assertNotIn("tests", self.out)
        self.assertEqual(self.outdated("`src`, `src/billing`\n", "ARCHITECTURE.md"), [])

    def duties(self, settings, *args, fail=True):
        write(self.root, "agent/checks.toml", '[settings]\nbase_ref = "main"\n' + settings)
        self.assertEqual(self.run_main(*args), 1 if fail else 0, self.out)
        return self.out

    def install(self):
        shutil.copytree(KIT.parent / "install", self.root / "agent/install")
        shutil.copytree(KIT.parent / "templates", self.root / "agent/templates")
        self.commit()
        git(self.root, "switch", "-q", "-c", "work")

    REQUIRED = 'required_docs = ["REVIEW.md", "ARCHITECTURE.md", ".github/ISSUE_TEMPLATE/agent-task.md"]\n'

    def test_missing_documents_are_created_and_have_to_be_filled_in(self):
        self.install()
        write(self.root, "src/orders/x", "1")
        write(self.root, "tests/x", "1")
        self.assertEqual(self.duties(self.REQUIRED).count("is missing"), 3)
        out = self.duties(self.REQUIRED, "--write")
        self.assertIn("ARCHITECTURE.md: not filled in", out)
        self.assertNotIn("REVIEW.md: ", out)
        text = (self.root / "ARCHITECTURE.md").read_text(encoding="utf-8")
        for folder in ("docs", "old", "src", "src/orders"):
            self.assertIn(f"| `{folder}` | TODO", text)
        self.assertNotIn("| `tests`", text)
        text = text.replace("TODO: what is it for?", "Mine.").replace("TODO:", "Done:")
        write(self.root, "ARCHITECTURE.md", text)
        self.duties(self.REQUIRED, fail=False)
        # The folders change: the rows follow, and what people wrote stays.
        git(self.root, "rm", "-rq", "old")
        write(self.root, "src/billing/x", "1")
        self.assertIn("out of step (src/billing, old)", self.duties(self.REQUIRED))
        self.assertIn("not filled in", self.duties(self.REQUIRED, "--write"))
        text = (self.root / "ARCHITECTURE.md").read_text(encoding="utf-8")
        self.assertIn("| `src/orders` | Mine.", text)
        self.assertIn("| `src/billing` | TODO", text)
        self.assertNotIn("`old`", text)
        self.run_main("--write")
        self.assertEqual((self.root / "ARCHITECTURE.md").read_text(encoding="utf-8"), text)

    def test_the_map_keeps_what_people_wrote(self):
        write(self.root, "tests/x", "1")
        write(self.root, "docs/guides/x", "1")
        write(self.root, "src/new/x", "1")
        lines = ["", "Deployed apart. See ADR 7.", "", "| Folder | Holds | Owner |", "|---|---|---|",
                 "| **Runtime** | | |", "| [`src`](src) | code | me |", "| **Rest** | | |", "  | `docs/` | texts | |",
                 "| `docs/guides` | how-tos | |", "| `tests` | end to end | |", "| `old` | gone soon | |", "",
                 "Folders under `zeta` are generated.", ""]
        text = "# A\r\n" + docs.MAP_START + "\r\n".join(lines) + docs.MAP_END + "\r\nEnd"
        write(self.root, "ARCHITECTURE.md", text)
        git(self.root, "rm", "-qr", "old")
        self.assertEqual(docs.map_differences(self.root, text), (["src/new"], ["old"]))
        self.run_main("--write")
        expected = [line for line in lines if "`old`" not in line]
        expected.insert(expected.index("| [`src`](src) | code | me |") + 1, f"| `src/new` | {docs.TODO} | |")
        self.assertEqual((self.root / "ARCHITECTURE.md").read_bytes().decode(),
                         "# A\r\n" + docs.MAP_START + "\r\n".join(expected) + docs.MAP_END + "\r\nEnd")

    def test_the_map_may_name_files_and_several_folders(self):
        for name in ("Makefile", "apps/web/x", "apps/api/x"):
            write(self.root, name, "1")
        write(self.root, ".gitignore", ".agent-state/\ndata/\n")
        rows = ["| `Makefile` | how we build | me |", "| `apps/web`, `apps/api` | two deployables | me |",
                "| `data` | local only | me |", "| `apps` `docs` `old` `src` | the rest | |"]
        text = "\n".join(["", *rows, ""])
        write(self.root, "ARCHITECTURE.md", docs.MAP_START + text + docs.MAP_END + "\n")
        self.assertEqual(self.run_main("--write"), 0, self.out)
        git(self.root, "rm", "-qr", "old")
        shutil.rmtree(self.root / "apps/api")
        self.assertEqual(self.run_main("--write"), 1)
        for name in ("old", "apps/api"):
            self.assertIn(f"a row of the map names {name}, which does not exist; correct that row", self.out)
        self.assertIn(text, (self.root / "ARCHITECTURE.md").read_text(encoding="utf-8"))
        (self.root / "Makefile").unlink()
        self.run_main("--write")
        self.assertIn(f"removed from the map: {rows[0]}", self.out)

    @unittest.skipIf(os.name == "nt", "symbolic links need a privilege on Windows")
    def test_nothing_is_written_outside_the_repository(self):
        self.install()
        outside = self.root.parent / "outside"
        outside.mkdir()
        map_only = docs.MAP_START + "\n" + docs.MAP_END + "\n"
        for name, target in ((".github", outside), ("ARCHITECTURE.md", outside / "arch.md")):
            (self.root / name).symlink_to(target)
        for required in (".github/ISSUE_TEMPLATE/agent-task.md", "ARCHITECTURE.md"):
            write(self.root, "agent/checks.toml", f'[settings]\nbase_ref = "main"\nrequired_docs = ["{required}"]\n')
            self.assertEqual(self.run_main("--write"), 3)
            self.assertEqual(list(outside.iterdir()), [])
        write(outside, "arch.md", map_only)
        self.assertEqual(self.run_main("--write"), 3)
        self.assertEqual((outside / "arch.md").read_text(), map_only)
        (self.root / "ARCHITECTURE.md").unlink()
        write(self.root, "docs/arch.md", map_only)
        (self.root / "ARCHITECTURE.md").symlink_to("docs/arch.md")  # inside is fine
        self.run_main("--write")
        self.assertIn("| `src` |", (self.root / "docs/arch.md").read_text())
        (self.root / ".docs-checked").unlink(missing_ok=True)
        (self.root / ".docs-checked").symlink_to(outside / "dates")
        self.assertEqual(self.run_main("--checked", "docs/arch.md"), 3)
        self.assertFalse((outside / "dates").exists())

    def test_the_map_is_the_same_before_and_after_the_commit(self):
        (self.root / "old/thing.py").unlink()
        (self.root / "old").rmdir()
        self.assertNotIn("old", docs.folders(self.root))
        self.commit()
        self.assertNotIn("old", docs.folders(self.root))

    def test_sparse_checkout_preserves_custom_documents_and_map(self):
        self.install()
        template = ".github/ISSUE_TEMPLATE/agent-task.md"
        write(self.root, template, "Custom task template\n")
        write(self.root, "agent/checks.toml", f'[settings]\nbase_ref = "main"\nrequired_docs = ["{template}"]\n')
        write(self.root, "ARCHITECTURE.md", f"{docs.MAP_START}\n| `docs` | Our guides | |\n{docs.MAP_END}\n")
        self.commit()
        git(self.root, "sparse-checkout", "set", "--cone", "agent", "src")
        self.assertIn(template, docs.fingerprint.sparse_files(self.root))
        for args in ((), ("--checked", "ARCHITECTURE.md")):
            self.assertEqual(self.run_main("--write", *args), 3)
            self.assertFalse((self.root / template).exists())
            self.assertFalse((self.root / ".docs-checked").exists())
            self.assertEqual(git(self.root, "status", "--porcelain"), "")

    def test_submodule_counts_also_where_it_is_not_fetched(self):
        library = make_repo(self)
        write(library, "AGENTS.md", "`src/core.c`\n")
        write(library, "inc/x.h")
        git(library, "add", "-A")
        git(library, "commit", "-q", "-m", "x")
        git(self.root, "submodule", "add", "-q", str(library), "lib")
        self.commit()
        clone = self.root.parent / "clone"
        git(self.root, "clone", "-q", str(self.root), str(clone))
        for root in (self.root, clone):
            self.assertIn("lib", docs.folders(root))
            self.assertEqual(docs.problems(root, {"AGENTS.md": "`lib/inc/x.h`"}), [])
        self.assertEqual(self.run_main(), 0, self.out)

    def test_a_rule_about_todo_comments_is_no_gap(self):
        write(self.root, "REVIEW.md", "- Leftovers need a ticket: `// TODO: ABC-12`. No TODO: without one.\n")
        required = 'required_docs = ["REVIEW.md"]\n'
        self.duties(required, "--checked", "REVIEW.md", fail=False)
        for text in ("TODO: x", "- TODO: x", "| `a` | TODO: x |"):
            write(self.root, "REVIEW.md", text + "\n")
            self.assertIn("not filled in", self.duties(required))

    def test_overdue(self):
        self.install()
        write(self.root, "REVIEW.md", "Rules.\n")
        required = 'required_docs = ["REVIEW.md"]\n'
        self.assertIn("never compared", self.duties(required))
        write(self.root, ".docs-checked", "2020-01-01 REVIEW.md\n")
        self.assertIn("last compared with the code on 2020-01-01", self.duties(required))
        self.duties(required + "docs_max_age_days = 0\n", fail=False)
        for day, text in (("2999-01-01", "in the future"), ("soon", "no usable date")):
            write(self.root, ".docs-checked", f"{day} REVIEW.md\n")
            self.assertIn(text, self.duties(required))
        # A bot that raises a version cannot read a document.
        git(self.root, "stash", "-qu")
        write(self.root, "REVIEW.md", "Rules.\n")
        write(self.root, ".docs-checked", "2020-01-01 REVIEW.md\n")
        write(self.root, "agent/checks.toml", '[settings]\nbase_ref = "main"\n' + required)
        self.commit()
        git(self.root, "branch", "-f", "main")
        write(self.root, "package.json", "{}")
        self.assertEqual(self.run_main(), 0, self.out)
        write(self.root, "src/x", "1")
        self.assertEqual(self.run_main(), 1)
        self.duties(required, "--checked", "./REVIEW.md", fail=False)
        self.duties(required, "--checked", str(self.root / "REVIEW.md"), fail=False)
        self.assertRegex((self.root / ".docs-checked").read_text(), r"\A\d{4}-\d\d-\d\dT[\d:]+Z REVIEW.md\n\Z")
        for name in ("nope.md", str(self.root.parent / "x"), "src"):
            self.assertEqual(self.run_main("--checked", name), 3)
        # A branch without changes, such as main after a merge, does not turn red with time.
        write(self.root, ".docs-checked", "2020-01-01 REVIEW.md\n")
        self.commit()
        git(self.root, "switch", "-q", "-C", "main")
        self.duties(required, fail=False)

    def test_document_that_has_to_follow(self):
        self.install()
        write(self.root, "ARCHITECTURE.md", "`src`\n")
        docs.mark_checked(self.root, ["ARCHITECTURE.md"])  # today, as on the day of installation
        follow = 'docs_follow = ["*.rules -> ARCHITECTURE.md"]\n'
        write(self.root, "agent/checks.toml", '[settings]\nbase_ref = "main"\n' + follow)
        self.commit()
        git(self.root, "branch", "-f", "main")
        self.duties(follow, fail=False)
        write(self.root, "x.rules", "1")
        self.assertIn("x.rules changed, so compare", self.duties(follow))
        time.sleep(1.1)
        self.duties(follow, "--checked", "ARCHITECTURE.md", fail=False)
        git(self.root, "checkout", "-q", ".docs-checked")
        write(self.root, "ARCHITECTURE.md", "`src` and rules\n")
        self.duties(follow, fail=False)

    def test_notes_do_not_fail(self):
        write(self.root, "agent/lessons/0002-x.md", "- **Review date:** 2026-01-15. Remove it.\n")
        write(self.root, "agent/lessons/0003-x.md", "- **Review date:** 2999-01-15.\n")
        self.assertEqual(self.outdated("- Example: replace me\n"), [])
        self.assertIn("0002-x.md: its review date 2026-01-15 has passed", self.out)
        self.assertNotIn("0003", self.out)
        self.assertIn("example lines", self.out)
        self.assertEqual(docs.notes(self.root, date(2026, 1, 1))[0][:9], "AGENTS.md")

    def test_shipped_instructions_match_the_harness(self):
        install = KIT.parent / "install"
        for name in ("AGENTS.md", "REVIEW.md", "dot-github/pull_request_template.md"):
            text = (install / name).read_text(encoding="utf-8")
            for _, kind, what in docs.mentions(text):
                if kind == "path" and what.startswith("agent/"):
                    self.assertTrue((KIT.parents[1] / what).exists(), f"{name}: {what}")


if __name__ == "__main__":
    unittest.main()
