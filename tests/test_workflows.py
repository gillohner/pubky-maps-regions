"""Rules every workflow of this repository keeps."""
import re
import unittest
from pathlib import Path

import support  # noqa: F401  (puts the scripts on the path)

WORKFLOWS = sorted((Path(__file__).resolve().parent.parent / ".github" / "workflows").glob("*.yml"))
BY_NAME = {path.stem: path.read_text() for path in WORKFLOWS}


class WorkflowRulesTest(unittest.TestCase):
    def test_there_are_the_two_workflows(self):
        self.assertEqual([path.name for path in WORKFLOWS], ["build.yml", "rerun.yml", "test.yml"])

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
        test, build, again = BY_NAME["test"], BY_NAME["build"], BY_NAME["rerun"]
        self.assertRegex(again, r"(?m)^permissions: \{\}\n")
        self.assertIn("    permissions:\n      actions: write # re-runs the failed jobs of the build run\n", again)
        self.assertNotIn("contents: write", again)
        self.assertIn("github.event.workflow_run.event != 'pull_request'", again)
        self.assertRegex(test, r"(?m)^permissions:\n  contents: read\n")
        self.assertNotIn("write", test)
        self.assertRegex(build, r"(?m)^permissions: \{\}\n")
        granted = re.findall(r"(?m)^    permissions:\n((?:      .*\n)+)", build)
        self.assertEqual(len(granted), 4, "each job names its permissions")
        self.assertEqual(granted[0], "      contents: read\n", "the pull request's job cannot write")
        for block in granted[1:]:
            self.assertRegex(block, r"^      contents: write( #.*)?\n$")
        self.assertNotIn("secrets.", build)

    def test_a_pull_request_runs_only_the_job_that_cannot_write(self):
        build = BY_NAME["build"]
        jobs = dict(re.findall(r"(?m)^  (\w+):\n((?:    .*\n|\n)+)", build.split("\njobs:\n", 1)[1]))
        self.assertEqual(list(jobs), ["rehearsal", "plan", "packs", "finish"])
        self.assertIn("if: github.event_name == 'pull_request'", jobs["rehearsal"])
        self.assertNotIn("github.token", jobs["rehearsal"])
        self.assertNotIn("--upload", jobs["rehearsal"])
        self.assertIn("github.event_name != 'pull_request'", jobs["plan"])
        for later in ("packs", "finish"):
            self.assertRegex(jobs[later], r"needs: (plan|\[plan, packs\])")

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

    def test_the_build_runs_monthly_and_by_hand_with_its_five_inputs(self):
        build = BY_NAME["build"]
        self.assertRegex(build, r'cron: "\d+ \d+ \d+ \* \*"')
        inputs = re.findall(r"(?m)^      (\w+):\n        description:", build)
        self.assertEqual(inputs, ["continent", "regions", "tag", "builder", "carry"])
        self.assertIn("options: [planetiler, versatiles]\n        default: planetiler", build)
        self.assertIn("BUILDER: ${{ inputs.builder || 'planetiler' }}", build, "the monthly run has no inputs")
        self.assertIn("options: [latest, none]\n        default: latest", build)
        finish = build[build.index("\n  finish:"):]
        self.assertIn("CARRY: ${{ inputs.carry || 'latest' }}", finish, "the monthly run carries the other continents")
        self.assertIn('--upload --carry "$CARRY"', finish)

    def test_planetilers_inputs_are_downloaded_once_and_shared_through_the_runs_cache(self):
        build = BY_NAME["build"]
        keys = [key for key in re.findall(r"(?<!-)key: (.+)", build) if key.startswith("planetiler-inputs")]
        self.assertEqual(keys, ["planetiler-inputs-${{ github.run_id }}"] * 3)
        self.assertEqual(build.count("scripts/fetch_inputs.py --out"), 2, "in plan, and in the rehearsal")
        packs = build[build.index("\n  packs:"):build.index("\n  finish:")]
        self.assertIn("fail-on-cache-miss: true", packs)
        self.assertNotIn("fetch_inputs.py", packs, "a packs job never downloads them itself")
        self.assertIn('args+=(--inputs "$RUNNER_TEMP/inputs" --plan plan)', packs)
        self.assertIn("fail-fast: false", build)
        self.assertNotIn("--skip-if-current", build, "the monthly Planetiler build always builds")

    def test_builds_of_a_continent_never_run_at_the_same_time(self):
        build = BY_NAME["build"]
        group = re.search(r"(?ms)^concurrency:\n.*?group: >-\n(.*?)\n  cancel-in-progress: false", build).group(1)
        self.assertIn("format('build-{0}', inputs.continent || 'europe')", group)
        self.assertNotIn("inputs.tag", group)
        self.assertNotIn("inputs.regions", group)

    def test_a_packs_job_keeps_its_facts_from_one_attempt_to_the_next(self):
        packs = BY_NAME["build"][BY_NAME["build"].index("\n  packs:"):BY_NAME["build"].index("\n  finish:")]
        key = "facts-${{ github.run_id }}-${{ matrix.chunk }}-${{ github.run_attempt }}"
        self.assertEqual(packs.count(f"key: {key}"), 2, "restored and saved under the attempt's key")
        self.assertIn("restore-keys: facts-${{ github.run_id }}-${{ matrix.chunk }}-\n", packs)
        save = packs[packs.index("actions/cache/save"):]
        self.assertTrue(save.split("\n")[1].strip() == "if: always()", "saved also when the job failed")
        self.assertIn('--upload --tag "$TAG" --resume', packs)

    def test_the_search_file_is_built_with_the_pinned_pyosmium(self):
        build, test = BY_NAME["build"], BY_NAME["test"]
        install = '"$RUNNER_TEMP/venv/bin/pip" install --quiet --no-deps --require-hashes -r requirements-search.txt'
        jobs = dict(re.findall(r"(?m)^  (\w+):\n((?:    .*\n|\n)+)", build.split("\njobs:\n", 1)[1]))
        for name in ("rehearsal", "packs"):
            self.assertEqual(jobs[name].count(install), 1, name)
            self.assertLess(jobs[name].index(install), jobs[name].index("scripts/build_packs.py"), name)
        self.assertIn('"$RUNNER_TEMP/venv/bin/python" -I scripts/build_packs.py --regions liechtenstein', jobs["rehearsal"])
        self.assertIn('python="$RUNNER_TEMP/venv/bin/python"', jobs["packs"])
        self.assertIn('"$python" -I scripts/build_packs.py "${args[@]}"', jobs["packs"])
        self.assertNotIn("--no-search", build, "every Planetiler build makes search files")
        self.assertNotIn("--no-transit", build, "every Planetiler build makes transit files")
        self.assertIn("liechtenstein.search.db", jobs["rehearsal"], "the rehearsal's manifest must name the search file")
        self.assertIn("liechtenstein.transit.pmtiles", jobs["rehearsal"], "the rehearsal's manifest must name the transit file")
        self.assertIn("      - requirements-search.txt", build.split("\n  schedule:")[0])
        self.assertIn(install, test)
        self.assertIn("tests were skipped", test, "with pyosmium installed no test may be skipped")
        pins = (Path(__file__).resolve().parent.parent / "requirements-search.txt").read_text()
        self.assertRegex(pins, r"(?m)^osmium==4\.4\.0 \\\n    --hash=sha256:[0-9a-f]{64}$")
        from regionpacks import search, transit
        self.assertIn(f"osmium=={search.PYOSMIUM} ", pins)
        self.assertEqual(transit.PYOSMIUM, search.PYOSMIUM)

    def test_step_keys_align_in_every_workflow(self):
        """Checks stdlib-only that every workflow step's mapping keys align two spaces inside `- ...`."""
        for path in WORKFLOWS:
            step_indent = None
            in_block = False
            block_indent = 0
            for lineno, line in enumerate(path.read_text().splitlines(), start=1):
                if not line.strip() or line.lstrip().startswith("#"):
                    continue
                indent = len(line) - len(line.lstrip(" "))
                if in_block:
                    if indent > block_indent:
                        continue
                    in_block = False
                if re.match(r"^\s*- (name|uses|id|if|run):", line):
                    step_indent = indent
                    if line.rstrip().endswith(("|", ">", "|-", ">-")):
                        in_block, block_indent = True, indent + 2
                    continue
                if step_indent is not None:
                    if indent < step_indent:
                        step_indent = None
                        continue
                    if indent == step_indent:
                        self.fail(f"{path.name}:{lineno}: misaligned step key at step indent: {line}")
                    if indent == step_indent + 2:
                        self.assertRegex(
                            line.lstrip(" "),
                            r"^(name|uses|id|if|env|with|run|shell|working-directory|timeout-minutes|continue-on-error):",
                            f"{path.name}:{lineno}: unexpected step key indentation: {line}",
                        )
                        if line.rstrip().endswith(("|", ">", "|-", ">-")):
                            in_block, block_indent = True, indent

    def test_overture_duplicates_are_scanned_once_and_shared_through_the_runs_cache(self):
        build = BY_NAME["build"]
        keys = [key for key in re.findall(r"(?<!-)key: (.+)", build) if key.startswith("overture-dups")]
        self.assertEqual(keys, ["overture-dups-${{ github.run_id }}"] * 3)
        self.assertEqual(build.count("scripts/build_overture.py --write-duplicates"), 2,
                         "once in plan and once in rehearsal")
        jobs = dict(re.findall(r"(?m)^  (\w+):\n((?:    .*\n|\n)+)", build.split("\njobs:\n", 1)[1]))
        self.assertIn("overture: ${{ steps.plan.outputs.overture }}", jobs["plan"])
        self.assertIn('cp "$RUNNER_TEMP/overture/overture.json" plan/', jobs["plan"])
        self.assertIn("liechtenstein.overture.db", jobs["rehearsal"])
        self.assertIn("--overture-dups", jobs["rehearsal"])
        self.assertNotIn("build_overture.py --write-duplicates", jobs["packs"])
        self.assertIn("fail-on-cache-miss: true", jobs["packs"])
        self.assertIn("--overture-dups", jobs["packs"])
        self.assertIn("OVERTURE: ${{ needs.plan.outputs.overture }}", jobs["packs"])

    def test_runners_are_pinned(self):
        for path in WORKFLOWS:
            self.assertEqual(set(re.findall(r"runs-on:\s*(\S+)", path.read_text())), {"ubuntu-24.04"}, path.name)


if __name__ == "__main__":
    unittest.main()
