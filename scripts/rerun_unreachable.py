#!/usr/bin/env python3
"""Re-runs the failed jobs of a build whose only failures were extracts that could not be downloaded.

Some of GitHub's runners cannot reach Geofabrik's server at all. A packs job on such a runner fails
with "the extract could not be downloaded" or "not tried: ...". Running the failed jobs again gets
other runners; it is the same downloads tried again, nothing that gets around the server.

Usage: rerun_unreachable.py --run <run id> [--attempt <n>] [--max-attempts 3] [--repo owner/name]
                            [--dry-run]

The failed jobs are re-run only when every failed job is a packs job and every region error in its
log is one of those two; any other failure (a pack too large, an upload refused, a broken build)
needs a person, and nothing is re-run. A run is re-run at most until its attempt --max-attempts.
The workflow rerun.yml runs this when a build run fails.
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from regionpacks import github  # noqa: E402

# How build_packs.py says a region failed because Geofabrik's server did not answer.
UNREACHABLE = re.compile(r"^[a-z0-9/-]+: (the extract could not be downloaded|not tried: the extracts of)")
# Workflow commands as the log shows them; the step's own last line is no region error.
ERROR = re.compile(r"(?:##\[error\]|::error::)(.*)$")
STEP_FAILED = re.compile(r"^Process completed with exit code \d+\.?$")


def region_errors(log: str) -> list[str]:
    """The error lines of a job's log, without the step's exit line."""
    found = []
    for line in log.splitlines():
        match = ERROR.search(line)
        if match and not STEP_FAILED.match(match.group(1).strip()):
            found.append(match.group(1).strip())
    return found


def decide(jobs: list[dict], logs: dict[int, str]) -> tuple[bool, str]:
    """(re-run the failed jobs, why) for a run's jobs and the logs of its failed jobs."""
    failed = [job for job in jobs if job.get("conclusion") == "failure"]
    if not failed:
        return False, "no job failed"
    for job in failed:
        if not job.get("name", "").startswith("packs"):
            return False, f"job {job.get('name')} failed, which is not a packs job"
        errors = region_errors(logs.get(job["id"], ""))
        if not errors:
            return False, f"job {job['name']} failed without a region error"
        other = [error for error in errors if not UNREACHABLE.match(error)]
        if other:
            return False, f"job {job['name']} failed for another reason: {other[0][:200]}"
    return True, f"{len(failed)} packs jobs failed only on extracts that could not be downloaded"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--run", type=int, required=True)
    parser.add_argument("--attempt", type=int, default=1, help="the attempt of the run that failed")
    parser.add_argument("--max-attempts", type=int, default=3)
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    if args.attempt >= args.max_attempts:
        print(f"rerun_unreachable: run {args.run} is at attempt {args.attempt} of {args.max_attempts}: not re-run")
        return
    try:
        hub = github.GitHub(args.repo, github.token_from_environment())
        jobs = hub.run_jobs(args.run)
        logs = {job["id"]: hub.job_log(job["id"]) for job in jobs
                if job.get("conclusion") == "failure" and job.get("name", "").startswith("packs")}
        rerun, why = decide(jobs, logs)
        print(f"rerun_unreachable: run {args.run}: {why}")
        if rerun and not args.dry_run:
            hub.rerun_failed_jobs(args.run)
            print(f"rerun_unreachable: the failed jobs of run {args.run} run again (attempt {args.attempt + 1})")
    except github.GitHubError as error:
        sys.exit(f"rerun_unreachable: {error}")


if __name__ == "__main__":
    main()
