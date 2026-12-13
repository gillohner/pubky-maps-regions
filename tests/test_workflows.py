"""Rules every workflow of this repository keeps."""
import re
import unittest
from pathlib import Path

WORKFLOWS = sorted((Path(__file__).resolve().parent.parent / ".github" / "workflows").glob("*.yml"))


class WorkflowRulesTest(unittest.TestCase):
    def test_there_are_the_two_workflows(self):
        self.assertEqual([path.name for path in WORKFLOWS], ["build.yml", "test.yml"])

    def test_actions_are_pinned_by_commit(self):
        for path in WORKFLOWS:
            uses = re.findall(r"^\s*-?\s*uses:\s*(\S+)(.*)$", path.read_text(), flags=re.M)
            self.assertTrue(uses, path.name)
            for action, rest in uses:
                self.assertRegex(action, r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}$", f"{path.name}: {action}")
                self.assertRegex(rest, r"#\s*v\d+\.\d+\.\d+", f"{path.name}: {action} names no version")

    def test_checkouts_do_not_keep_the_token(self):
        for path in WORKFLOWS:
            text = path.read_text()
            self.assertEqual(text.count("actions/checkout@"), text.count("persist-credentials: false"), path.name)

    def test_permissions_are_minimal(self):
        test, build = (WORKFLOWS[1].read_text(), WORKFLOWS[0].read_text())
        self.assertRegex(test, r"(?m)^permissions:\n  contents: read\n")
        self.assertNotIn("write", test)
        self.assertRegex(build, r"(?m)^permissions: \{\}\n")
        granted = re.findall(r"(?m)^    permissions:\n((?:      .*\n)+)", build)
        self.assertEqual(len(granted), 3, "each job that uploads names its permissions")
        for block in granted:
            self.assertRegex(block, r"^      contents: write( #.*)?\n$")
        self.assertNotIn("secrets.", build)
        self.assertNotIn("pull_request", build)

    def test_inputs_reach_the_shell_only_through_the_environment(self):
        for path in WORKFLOWS:
            in_run = False
            for line in path.read_text().splitlines():
                if re.match(r"^\s*(- )?run:", line):
                    in_run = True
                elif in_run and re.match(r"^\s*(- )?(name|uses|env|with|id|if):", line):
                    in_run = False
                if in_run:
                    self.assertNotIn("${{", line, f"{path.name}: {line.strip()}")

    def test_the_build_runs_monthly_and_by_hand_with_the_three_inputs(self):
        build = WORKFLOWS[0].read_text()
        self.assertRegex(build, r'cron: "\d+ \d+ \d+ \* \*"')
        inputs = re.findall(r"(?m)^      (\w+):\n        description:", build)
        self.assertEqual(inputs, ["continent", "regions", "tag"])
        self.assertIn("fail-fast: false", build)
        self.assertIn("--skip-if-current", build)

    def test_runners_are_pinned(self):
        for path in WORKFLOWS:
            self.assertEqual(set(re.findall(r"runs-on:\s*(\S+)", path.read_text())), {"ubuntu-24.04"}, path.name)


if __name__ == "__main__":
    unittest.main()
