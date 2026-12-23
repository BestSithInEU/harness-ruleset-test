"""The shipped data files parse, validate and agree with each other."""

import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

KIT = Path(__file__).resolve().parents[1]
AGENT = KIT.parent
INSTALL = AGENT / "install"
sys.path.insert(0, str(KIT))

import hook  # noqa: E402  # needs the path set above
import registry  # noqa: E402
import run_tests  # noqa: E402
import rust_doc_tests  # noqa: E402
import util  # noqa: E402

# checks.toml is not here: `init --preset` replaces it with a team's own checks.
PRESETS = sorted((AGENT / "presets").glob("*.toml"))
# A project edits checks.toml, so what it says is tested only where it is shipped from.
DEFAULT = [AGENT / "checks.toml"] if (AGENT.parent / "SPEC.md").is_file() and (AGENT.parent / "RESEARCH.md").is_file() else []
PACKS = sorted((AGENT / "packs").glob("*/pack.toml"))
NO_PROJECT = "uv run --no-cache --no-project --python 3.13 "
STOP_HOOK_MARGIN = 30  # seconds the hook needs besides running checks
# Settings live in these too, but agents must be able to edit them for other reasons.
REVIEW_ONLY = {"pyproject.toml", "setup.cfg", "Cargo.toml", "package.json", "vite.config.*"}


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def check_named(preset: str, name: str) -> registry.Check:
    checks = registry.load_file(AGENT / "presets" / f"{preset}.toml").checks
    return next(check for check in checks if check.name == name)


def command_text(check: registry.Check) -> str:
    if not isinstance(check.run, str):
        raise AssertionError(f"Expected a shell command for {check.name}, got {check.run!r}")
    return check.run


def code_owner_lines() -> list[tuple[str, str]]:
    lines = read(INSTALL / "dot-github" / "CODEOWNERS").splitlines()
    entries = []
    for line in lines:
        if line.strip() and not line.startswith("#"):
            pattern, owner = line.split()
            entries.append((pattern, owner))
    return entries


def stop_hook_timeouts() -> list[int]:
    found = []
    for name in ("dot-claude/settings.json", "dot-codex/hooks.json"):
        for group in json.loads(read(INSTALL / name))["hooks"]["Stop"]:
            found += [hook["timeout"] for hook in group["hooks"]]
    return found


class RegistryFileTests(unittest.TestCase):
    def test_all_presets_are_present(self):
        self.assertEqual({p.stem for p in PRESETS}, {"dotnet", "python", "rust", "typescript"})

    def test_registry_in_use_is_valid(self):
        self.assertTrue(registry.load(AGENT.parent).for_tier("fast"))

    def test_presets_are_valid_and_complete(self):
        for path in PRESETS:
            with self.subTest(preset=path.stem):
                loaded = registry.load_file(path)
                fast = loaded.for_tier("fast")
                full_only = [c for c in loaded.for_tier("full") if c.tier == "full"]
                self.assertTrue(any(c.blocking and "tests" in c.name for c in fast))
                self.assertTrue(any(c.name == "tamper" and c.blocking for c in fast))
                self.assertTrue(full_only)
                names = {c.name for c in loaded.checks}
                self.assertLessEqual({"mutation", "api-compatibility", "ast-grep-scan"}, names)
                self.assertIn("agent/", loaded.settings.protected_paths)

    def test_every_check_tells_the_agent_what_to_do(self):
        for path in PRESETS:
            for check in registry.load_file(path).checks:
                with self.subTest(preset=path.stem, check=check.name):
                    self.assertGreater(len(check.fix), 40)

    def test_kit_commands_use_the_standard_launcher(self):
        for path in PRESETS:
            for check in registry.load_file(path).checks:
                if "agent/kit/" in check.run:
                    with self.subTest(preset=path.stem, check=check.name):
                        self.assertTrue(command_text(check).startswith(NO_PROJECT))

    def test_every_shipped_uv_command_works_without_a_cache(self):
        # uv cannot write its cache in Codex's sandbox and would exit 2.
        files = [*DEFAULT, *PRESETS, INSTALL / "AGENTS.md",
                 INSTALL / "dot-github" / "pull_request_template.md",
                 INSTALL / "dot-github" / "workflows" / "ci.yml"]
        for path in files:
            with self.subTest(file=path.name):
                commands = re.findall(r"uv run --.*", read(path))
                self.assertTrue(commands)
                for command in commands:
                    self.assertTrue(command.startswith(NO_PROJECT), command)

    def test_fast_budget_fits_in_the_stop_hook(self):
        limit = min(stop_hook_timeouts())
        for path in (*DEFAULT, *PRESETS):
            with self.subTest(file=path.name):
                budget = registry.load_file(path).settings.fast_timeout_seconds
                self.assertLessEqual(budget + STOP_HOOK_MARGIN, limit)
                comment = read(path).split("\nfast_timeout_seconds")[0].split("max_hook_rounds")[1]
                self.assertIn(f"after {limit} seconds", comment)

    def test_dotnet_build_cannot_hide_earlier_warnings(self):
        run = check_named("dotnet", "build").run
        self.assertIn(" --no-incremental ", run)
        self.assertIn("-warnaserror", run)

    def test_typescript_checks_referenced_projects(self):
        # Plain `tsc --noEmit` passes without reading a file when the root config
        # has "files": [] and references.
        run = check_named("typescript", "types").run
        for option in (" -b", " --noEmit", " --force"):
            self.assertIn(option, run)
        settings = registry.load_file(AGENT / "presets" / "typescript.toml").settings
        for name in ("tsconfig.tsbuildinfo", "packages/a/tsconfig.app.tsbuildinfo"):
            self.assertTrue(util.matches_any(name, settings.fingerprint_exclude), name)

    def test_rust_checks_cover_every_feature(self):
        # A test behind a feature that is off never runs, and no output says so.
        for check in registry.load_file(AGENT / "presets" / "rust.toml").checks:
            if re.match(r"cargo (check|clippy|nextest|test)|.*cargo mutants", command_text(check)):
                self.assertIn(" --all-features", check.run, check.name)
        for command in re.findall(r"cargo (?:nextest run|test) [^`\n]*", read(AGENT / "presets" / "rust.toml")):
            self.assertIn("--all-features", command)

    def test_prove_is_ready_to_switch_on(self):
        for path in PRESETS:
            with self.subTest(preset=path.stem):
                loaded = registry.load_file(path)
                prove = check_named(path.stem, "prove")
                self.assertEqual((prove.enabled, prove.blocking, prove.tier), (False, False, "full"))
                self.assertTrue(loaded.settings.test_command)
                self.assertEqual("{files}" in loaded.settings.test_command, path.stem in ("python", "typescript"))
                self.assertEqual((loaded.settings.approvers, loaded.settings.acceptance_paths), ([], []))

    def test_rust_doc_tests_need_a_library(self):
        self.assertIn("agent/kit/rust_doc_tests.py", check_named("rust", "doc-tests").run)
        for kinds, expected in ((["bin"], False), (["bin", "lib"], True), (["cdylib", "test"], False),
                                (["proc-macro"], True), ([], False)):
            data = {"packages": [{"targets": [{"kind": [kind], "doctest": False}]} for kind in kinds]}
            self.assertIs(rust_doc_tests.has_doc_tests(data), expected)

    def test_rust_doc_tests_exit_codes(self):
        library, binary = (json.dumps({"packages": [{"targets": [{"kind": [kind]}]}]}) for kind in ("lib", "bin"))
        done = subprocess.CompletedProcess
        for results, expected in (([done([], 0, binary)], 0), ([done([], 101, "")], 1),
                                  ([done([], 0, library), done([], 0)], 0),
                                  ([done([], 0, library), done([], 101)], 1), ([FileNotFoundError("cargo")], 127)):
            with mock.patch.object(rust_doc_tests.subprocess, "run", side_effect=results), \
                    contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(rust_doc_tests.main(), expected)

    def test_the_runner_reports_a_failing_file(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(run_tests, "TESTS", Path(folder)), \
                contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(run_tests.main(), 1)  # nothing found is not a pass
            for name, result in (("good", "True"), ("bad", "False")):
                (Path(folder) / f"test_{name}.py").write_text(
                    f"import unittest\nclass T(unittest.TestCase):\n    def test(self): self.assertTrue({result})\n",
                    encoding="utf-8")
            self.assertEqual(run_tests.main(), 1)
            self.assertIn("failed: test_bad.py", out.getvalue())
            (Path(folder) / "test_bad.py").unlink()
            self.assertEqual(run_tests.main(), 0)

    def test_house_rules_leave_out_the_harness(self):
        for path in (*DEFAULT, *PRESETS):
            for check in registry.load_file(path).checks:
                if check.name == "ast-grep-scan":
                    with self.subTest(file=path.name):
                        self.assertIn('--globs "!agent/**"', check.run)

    def test_lint_and_format_leave_out_the_harness(self):
        for name in ("python", "typescript"):
            for check in registry.load_file(AGENT / "presets" / f"{name}.toml").checks:
                if check.name in ("lint", "format"):
                    with self.subTest(preset=name, check=check.name):
                        self.assertRegex(command_text(check), r"(--extend-exclude|--ignore-pattern|!).*agent")
                        for command in re.findall(r"`((?:npx|ruff)[^`]*)`", check.fix):
                            self.assertRegex(command, r"(--extend-exclude|--ignore-pattern|!).*agent")

    def test_python_fast_tier_runs_every_test(self):
        fast = registry.load_file(AGENT / "presets" / "python.toml").for_tier("fast")
        self.assertIn("pytest -q", [check.run for check in fast])
        self.assertFalse([check.name for check in fast if "testmon" in check.run])

    def test_example_in_the_docs_can_be_added_to_any_preset(self):
        blocks = re.findall(r"```toml\n(.*?)```", read(AGENT / "docs" / "extending.md"), re.DOTALL)
        example = re.sub(r"(?m)^   ", "", next(b for b in blocks if "[[check]]" in b))
        for path in (*DEFAULT, *PRESETS):
            with self.subTest(file=path.name):
                registry.parse(read(path) + "\n" + example)

    def test_npx_never_downloads_a_missing_tool(self):
        for check in registry.load_file(AGENT / "presets" / "typescript.toml").checks:
            for call in re.findall(r"\bnpx\b.*", command_text(check)):
                self.assertTrue(call.startswith("npx --no-install "), call)

    def test_commands_and_settings_name_the_same_base(self):
        for path in PRESETS:
            loaded = registry.load_file(path)
            for check in loaded.checks:
                for ref in re.findall(r"origin/[\w-]+", command_text(check)):
                    with self.subTest(preset=path.stem, check=check.name):
                        self.assertEqual(ref, loaded.settings.base_ref)


class RuleFileTests(unittest.TestCase):
    """Text checks only; `ast-grep test` checks what the rules match."""

    @staticmethod
    def ids(folder: str) -> list[str]:
        found = []
        for path in sorted((AGENT / folder).glob("*.yml")):
            found += re.findall(r"^id: (\S+)$", read(path), re.MULTILINE)
        return found

    def test_each_rule_has_one_test_file(self):
        rules, tests = self.ids("rules"), self.ids("rule-tests")
        self.assertEqual(len(rules), len(set(rules)))
        self.assertEqual(sorted(rules), sorted(tests))

    def test_each_rule_has_a_message_and_a_note(self):
        for path in sorted((AGENT / "rules").glob("*.yml")):
            for document in read(path).split("\n---\n"):
                with self.subTest(rule=path.stem):
                    self.assertRegex(document, r"(?m)^message: \S")
                    self.assertRegex(document, r"(?m)^note: \S")


class InstallFileTests(unittest.TestCase):
    def test_code_owners_cover_every_protected_path(self):
        owned = [name.lstrip("/") for name, owner in code_owner_lines()
                 if owner.endswith("/harness-owners")]
        for path in (*PRESETS, *PACKS):
            for entry in registry.load_file(path).settings.protected_paths:
                entry = entry.removeprefix("**/")  # CODEOWNERS: a name without a slash is any folder
                with self.subTest(preset=path.stem, entry=entry):
                    self.assertTrue(any(entry == name or (name.endswith("/") and entry.startswith(name))
                                        for name in owned))
        self.assertLessEqual(REVIEW_ONLY, set(owned))

    def test_presets_protect_every_tool_setting_with_a_code_owner(self):
        protected = {entry.removeprefix("**/") for path in (*PRESETS, *PACKS)
                     for entry in registry.load_file(path).settings.protected_paths}
        # Lines before .editorconfig are the harness's own files.
        names = [name.lstrip("/") for name, _ in code_owner_lines()]
        settings = set(names[names.index(".editorconfig"):])
        self.assertEqual(settings - protected, REVIEW_ONLY)

    def test_presets_protect_what_code_owners_do_in_any_folder(self):
        # A settings file next to the code wins over the one in the root.
        settings = {path.stem: registry.load_file(path).settings.protected_paths for path in PRESETS}
        everything = sum(settings.values(), [])
        for name, _ in code_owner_lines():
            if "/" in name.rstrip("/") or name == "*" or name in REVIEW_ONLY:
                continue
            sample = name.replace("*", "x") + ("x" if name.endswith("/") else "")
            for path in (sample, f"packages/a/{sample}"):
                with self.subTest(path):
                    self.assertTrue(hook.is_protected(path, everything))
        for preset, path in (("python", "src/ruff.toml"), ("typescript", "packages/a/tsconfig.json"),
                             ("rust", "crates/a/clippy.toml"), ("dotnet", "src/.editorconfig")):
            self.assertTrue(hook.is_protected(path, settings[preset]), path)
        self.assertFalse(hook.is_protected("packages/a/package.json", everything))

    def test_no_later_line_takes_files_from_the_harness_owners(self):
        # The last matching line wins, so the general owner must come first.
        lines = code_owner_lines()
        self.assertEqual(lines[0][0], "*")
        self.assertEqual({owner for _, owner in lines[1:]}, {"@your-org/harness-owners"})

    def test_toml_and_json_parse(self):
        tomllib.loads(read(INSTALL / "mise.toml"))
        json.loads(read(INSTALL / "dot-devcontainer" / "devcontainer.json"))

    def test_dev_container_user_owns_the_config_volume(self):
        config = json.loads(read(INSTALL / "dot-devcontainer" / "devcontainer.json"))
        user, folder = config["remoteUser"], config["containerEnv"]["CLAUDE_CONFIG_DIR"]
        self.assertIn(f"target={folder},type=volume", config["mounts"][0])
        # Docker creates a new volume as root.
        self.assertTrue(config["postCreateCommand"].startswith(f"sudo chown -R {user}:{user} {folder} && "))

    def test_rulesets_require_both_jobs(self):
        ruleset = json.loads(read(INSTALL / "dot-github" / "ruleset.json"))
        solo = json.loads(read(INSTALL / "dot-github" / "ruleset-solo.json"))
        # Administrators (5) may pass, through a pull request only. Nothing else differs.
        self.assertEqual(solo.pop("bypass_actors"),
                         [{"actor_id": 5, "actor_type": "RepositoryRole", "bypass_mode": "pull_request"}])
        self.assertEqual(ruleset.pop("bypass_actors"), [])
        self.assertEqual(solo, ruleset)
        checks = [
            check
            for rule in ruleset["rules"] if rule["type"] == "required_status_checks"
            for check in rule["parameters"]["required_status_checks"]
        ]
        # 15368 is GitHub Actions. Without it, any token with write access can post
        # a passing status under this name.
        self.assertEqual(checks, [{"context": name, "integration_id": 15368} for name in ("check-full", "harness-guard")])
        for name, file in (("check-full", "ci.yml"), ("harness-guard", "harness-guard.yml")):
            self.assertRegex(read(INSTALL / "dot-github" / "workflows" / file), rf"(?m)^    name: {name}$")

    def test_guard_workflow_runs_nothing_of_the_pull_request(self):
        text = read(INSTALL / "dot-github" / "workflows" / "harness-guard.yml")
        code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
        self.assertRegex(code, r"(?m)^  pull_request_target:$")
        self.assertRegex(code, r"(?m)^permissions:\n  contents: read\n  pull-requests: read\n\n")
        self.assertEqual(re.findall(r"\$\{\{(.*?)\}\}", code), [" github.event.repository.default_branch ", " github.token "])
        self.assertRegex(code, r"uses: actions/checkout@\S+ # \S+\n        with:\n          ref: "
                               r"\$\{\{ github\.event\.repository\.default_branch \}\}\n          persist-credentials: false\n")
        self.assertEqual(re.findall(r"run: (.*)", code), ["python3 agent/kit/approval.py"])
        self.assertEqual(code.count("uses:"), 1)
        for banned in ("write", "secrets", "head", "paths:", "branches:", "\n    if:", "cache"):
            self.assertNotIn(banned, code)

    def test_workflow_is_safe_for_forks(self):
        workflow = read(INSTALL / "dot-github" / "workflows" / "ci.yml")
        code = "\n".join(line for line in workflow.splitlines() if not line.lstrip().startswith("#"))
        self.assertRegex(code, r"(?m)^permissions:\n  contents: read$")
        for banned in ("pull_request_target", "secrets.", "write"):
            self.assertNotIn(banned, code)

    def test_workflow_setup_steps_can_be_uncommented_one_by_one(self):
        # No YAML parser here: a step must be one unbroken run of "# " lines, since
        # a comment left inside `run: |` ends the block.
        text = read(INSTALL / "dot-github/workflows/ci.yml")
        steps = re.findall(r"^      # - name: (Set up .*)\n((?:      #  .*\n)+)(.*)\n", text, re.MULTILINE)
        self.assertEqual(len(steps), 5)
        for name, body, following in steps:
            with self.subTest(step=name):
                self.assertEqual(following, "")
                self.assertTrue(body.startswith("      #   run: "))
                self.assertNotIn("# ", body.replace("      # ", ""))

    def test_learn_skill_is_the_same_for_both_agents(self):
        texts = {read(INSTALL / folder / "skills/learn/SKILL.md") for folder in ("dot-claude", "dot-agents")}
        self.assertEqual(len(texts), 1)
        self.assertRegex(texts.pop(), r"\A---\nname: learn\ndescription: .+\n---\n")

    def test_workflow_judges_with_the_program_of_the_base_branch(self):
        text = read(INSTALL / "dot-github/workflows/ci.yml")
        self.assertIn('"$RUNNER_TEMP/base/agent/kit/cli.py" base-rules --in-place --base "$BASE"', text)
        self.assertNotRegex(text, r"run:.*\$\{\{")  # nothing from the event reaches the shell as code
        for script in re.findall(r"run: \|\n((?:          .*\n)+)", text):
            self.assertNotIn("${{", script)

    @unittest.skipUnless(shutil.which("bash"), "runs the step with bash")
    def test_breaking_the_base_rules_needs_an_approval(self):
        steps = read(INSTALL / "dot-github/workflows/ci.yml").split("\n      - name: ")
        judge, approval = steps[-2:]
        self.assertIn("\n        id: base-rules\n", judge)
        # Out of time is a failure of the step, which the next one then handles.
        self.assertRegex(judge, r"\n        continue-on-error: true\n        timeout-minutes: \d+\n")
        self.assertIn("!cancelled() && steps.base-rules.outcome != 'success'\n", approval)
        self.assertNotIn("continue-on-error", approval)
        script = "".join(line[10:] + "\n" for line in approval.split("run: |\n")[1].splitlines())
        for files, expected in (((), 1), (("baserules.py",), 0), (("baserules.py", "approval.py"), 5)):
            with self.subTest(files=files), tempfile.TemporaryDirectory() as temp:
                (Path(temp) / "base/agent/kit").mkdir(parents=True)
                for name in files:
                    (Path(temp) / "base/agent/kit" / name).write_text("raise SystemExit(5)\n", encoding="utf-8")
                done = subprocess.run(["bash", "-e", "-c", script], env={**os.environ, "RUNNER_TEMP": temp},
                                      stdout=subprocess.DEVNULL)
                self.assertEqual(done.returncode, expected)

    def test_time_limits_of_the_steps_fit_in_the_job(self):
        text = read(INSTALL / "dot-github/workflows/ci.yml")
        job, *steps = [int(number) for number in re.findall(r"^ +timeout-minutes: (\d+)$", text, re.MULTILINE)]
        self.assertEqual(len(steps), 2)
        self.assertLess(sum(steps), job)

    def test_workflow_pins_actions_to_a_commit(self):
        for path in (INSTALL / "dot-github" / "workflows").glob("*.yml"):
            uses = re.findall(r"uses: (.*)", read(path))
            without = path.name in ("harness-review.yml", "harness-rerun.yml")  # on purpose: they need none
            self.assertEqual(bool(uses), not without, path.name)
            for action in uses:
                self.assertRegex(action, r"^[\w.-]+/[\w./-]+@[0-9a-f]{40} # v\d+\.\d+\.\d+$")

    def test_ci_and_mise_pin_the_same_versions(self):
        tools = tomllib.loads(read(INSTALL / "mise.toml"))["tools"]
        workflow = read(INSTALL / "dot-github" / "workflows" / "ci.yml")
        self.assertIn(f"uv=={tools['uv']}", workflow)
        self.assertIn(f"ast-grep-cli=={tools['ast-grep']}", workflow)


if __name__ == "__main__":
    unittest.main()
