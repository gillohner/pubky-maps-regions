#!/usr/bin/env python3
"""Opens the pre-release a build uploads into.

Usage: open_release.py --tag <tag> --target <commit> [--test] [--builder planetiler|versatiles]
                       [--repo owner/name]

Makes the release as a pre-release when it is not there. A release that is published, or that has a
signed regions.json, is refused: a build never changes files the app may already use. With --test
the release is named a test build, which sign_manifest.py signs only as a rehearsal. A release
holds the packs of one builder; it says which in its text. The token is
read from GITHUB_TOKEN.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from regionpacks import builders, github, release  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--target", required=True)
    parser.add_argument("--test", action="store_true")
    parser.add_argument("--builder", default=builders.DEFAULT, choices=sorted(builders.OUTPUTS))
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    args = parser.parse_args()
    try:
        hub = github.GitHub(args.repo, github.token_from_environment())
        release.open_release(hub, args.tag, args.target, args.test, args.builder)
    except github.GitHubError as error:
        sys.exit(f"open_release: {error}")


if __name__ == "__main__":
    main()
