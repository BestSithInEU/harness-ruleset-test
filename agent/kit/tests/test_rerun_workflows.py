"""harness-review.yml runs in a pull request's own version, and harness-rerun.yml may write.
So the first must have no permissions, and the second must touch nothing of the pull request."""

import re
import unittest
from pathlib import Path

FLOWS = Path(__file__).resolve().parents[2] / "install" / "dot-github" / "workflows"


def flow(name):
    text = (FLOWS / name).read_text(encoding="utf-8")
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


class RerunTests(unittest.TestCase):
    def test_the_notice_has_no_permissions(self):
        text = flow("harness-review.yml")
        self.assertIn("\npermissions: {}\n", text)
        self.assertEqual(text.count("permissions:"), 1)
        self.assertIn("types: [submitted, dismissed]", text)
        self.assertNotIn("uses:", text)

    def test_the_rerun_takes_nothing_from_the_pull_request(self):
        text = flow("harness-rerun.yml")
        self.assertIn(f"workflows: [{re.search(r'(?m)^name: (.+)$', flow('harness-review.yml'))[1]}]", text)
        self.assertIn("\npermissions:\n  actions: write\n\n", text)
        self.assertEqual(text.count("permissions:"), 1)
        self.assertNotIn("uses:", text)  # no checkout
        self.assertNotIn("${{", text.split("run: |")[1])
        self.assertEqual(set(re.findall(r"\$\{\{ (.+?) \}\}", text)),
                         {"github.token", "github.event.workflow_run.head_sha"})

    def test_it_names_what_the_other_workflows_have(self):
        text = flow("harness-rerun.yml")
        self.assertIn("pull_request_target:", flow("harness-guard.yml"))
        self.assertIn("latest harness-guard.yml pull_request_target", text)
        self.assertIn("latest ci.yml pull_request", text)
        step = re.search(r'\.name == "(.+?)"', text)[1]
        self.assertIn(f"- name: {step}\n", flow("ci.yml"))


if __name__ == "__main__":
    unittest.main()
