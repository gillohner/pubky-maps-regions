#!/usr/bin/env python3
"""Downloads what Planetiler reads besides a region's extract, once per build, or checks a copy.

Usage: fetch_inputs.py --out <dir>                 download into <dir>, write <dir>/inputs.json
       fetch_inputs.py --check <dir> --plan <dir>  check <dir> against the plan's inputs.json

The inputs are Natural Earth (22 files pinned by SHA-256 in scripts/regionpacks/planetiler.py),
OpenStreetMap's water polygons and the lake centerlines (both rebuilt by their publishers; the
build records the SHA-256 of what it downloaded). Files already in <dir> that are right are kept,
so a folder restored from the build's cache is not downloaded again.

In the workflow, the plan job downloads them and saves them in the build's cache, and every job
that builds packs restores them and checks them against the plan's inputs.json.
"""
from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from regionpacks import cut, planetiler, tools  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out")
    parser.add_argument("--check")
    parser.add_argument("--plan", help="the plan's folder, with inputs.json")
    args = parser.parse_args()
    try:
        if args.check:
            if not args.plan:
                sys.exit("fetch_inputs: --check needs --plan")
            planetiler.check_inputs(Path(args.check), planetiler.read_inputs(Path(args.plan)))
            print(f"fetch_inputs: {args.check} holds the inputs the plan names")
            return
        if not args.out:
            sys.exit("fetch_inputs: give --out <dir> or --check <dir> --plan <dir>")
        facts = planetiler.fetch_inputs(Path(args.out))
        planetiler.check_inputs(Path(args.out), facts)
    except (tools.ToolError, cut.PackError, OSError, ValueError, KeyError) as error:
        sys.exit(f"fetch_inputs: {error}")
    total = sum(path.stat().st_size for path in Path(args.out).rglob("*") if path.is_file())
    print(f"fetch_inputs: {args.out}: {total / 1e6:.0f} MB, water polygons {facts['water-polygons']['sha256'][:12]}, "
          f"lake centerlines {facts['lake-centerlines']['sha256'][:12]}")


if __name__ == "__main__":
    main()
