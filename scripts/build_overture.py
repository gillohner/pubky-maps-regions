#!/usr/bin/env python3
"""Builds the Overture Maps places file (`<region>.overture.db`) of one region.

The file holds open (`confidence >= 0.80`) Overture Maps places inside the region's polygon that
do not match any OpenStreetMap place in `<region>.search.db`, as an SQLite database (`PMRO`
format 1) the app opens read-only; docs/overture.md describes it.

Needs DuckDB 2.0.1 (pinned in scripts/regionpacks/tools.py, downloaded into --work on Linux x86-64
or named by DUCKDB).

Usage:
  build_overture.py --region <id> --search <file.search.db> --duplicates <file.json> --out <dir>
                    [--release <tag>] [--index <index-v1.json>] [--parquet <file_or_url>...]
                    [--mirror aws|azure] [--memory-limit <size>] [--work <dir>]
  build_overture.py --write-duplicates <file.json> [--release <tag>] [--parquet <file_or_url>...]
                    [--mirror aws|azure] [--memory-limit <size>] [--work <dir>]

Prints the file's facts as JSON (or the duplicate-index summary with --write-duplicates).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from regionpacks import cut, geofabrik, overture, tools  # noqa: E402


def _read_duplicates(path: Path) -> tuple[str, frozenset[str], frozenset[str]]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path} is not a JSON object")
    release = data.get("release")
    if not isinstance(release, str) or not release or release != release.strip():
        raise ValueError(f"{path}: missing or invalid 'release'")
    overture._release_date(f"overture@{release}")
    websites = data.get("duplicate_websites")
    if not isinstance(websites, list) or not all(isinstance(item, str) for item in websites):
        raise ValueError(f"{path}: missing or invalid 'duplicate_websites' list")
    points = data.get("duplicate_points")
    if not isinstance(points, list) or not all(isinstance(item, str) for item in points):
        raise ValueError(f"{path}: missing or invalid 'duplicate_points' list")
    return release, frozenset(websites), frozenset(points)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--region", help="the region's id, as in Geofabrik's index")
    parser.add_argument("--search", help="the region's OpenStreetMap search file (<region>.search.db)")
    parser.add_argument("--out", help="output directory for <region>.overture.db")
    parser.add_argument("--release", help="Overture release tag (default: latest from STAC)")
    parser.add_argument("--index", help="Geofabrik index copy (default: data/geofabrik-index-v1.json)")
    parser.add_argument("--parquet", nargs="+", help="local or remote Overture parquet files instead of STAC")
    parser.add_argument("--duplicates", help="JSON file written by --write-duplicates for the release (required)")
    parser.add_argument("--write-duplicates", help="scan the release and write duplicate websites/points to JSON")
    parser.add_argument("--mirror", default="aws", choices=("aws", "azure"), help="Overture STAC mirror")
    parser.add_argument("--memory-limit", default=overture.DEFAULT_DUCKDB_MEMORY,
                        help=f"DuckDB memory limit (default: {overture.DEFAULT_DUCKDB_MEMORY})")
    parser.add_argument("--work", default="work", help="directory for pinned tools and DuckDB temporary files")
    args = parser.parse_args()

    work = Path(args.work)
    temp_dir = work / "duckdb-tmp"
    try:
        memory_limit = overture._checked_memory_limit(args.memory_limit)
        if args.release is not None:
            overture._release_date(f"overture@{args.release}")
        if args.write_duplicates:
            duckdb_bin = tools.tool("duckdb", work / "tools")
            if args.parquet:
                release = args.release or "1970-01-01.0"
                parts = list(args.parquet)
            else:
                release, parts = overture.discover_release(args.release)
            dup_websites, dup_points = overture.scan_release_duplicates(
                duckdb_bin, parts, mirror=args.mirror, memory_limit=memory_limit, temp_dir=temp_dir,
            )
            target = Path(args.write_duplicates)
            target.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "release": release,
                "duplicate_websites": sorted(dup_websites),
                "duplicate_points": sorted(dup_points),
            }
            target.write_text(json.dumps(payload, separators=(",", ":")) + "\n", encoding="utf-8")
            print(json.dumps({
                "release": release,
                "duplicate_websites": len(dup_websites),
                "duplicate_points": len(dup_points),
                "path": str(target),
            }, indent=1))
            return

        if not args.region or not args.search or not args.out:
            sys.exit("build_overture: give --region, --search, --duplicates and --out (or --write-duplicates)")
        if not args.duplicates:
            sys.exit("build_overture: --duplicates is required (run --write-duplicates for the release first)")
        if not geofabrik.ID.fullmatch(args.region):
            sys.exit(f"build_overture: {args.region!r} is not an id like Geofabrik's (switzerland, us/california)")
        index = geofabrik.Index.read(Path(args.index) if args.index else geofabrik.SNAPSHOT)
        region = index.get(args.region)

        dup_release, dup_websites, dup_points = _read_duplicates(Path(args.duplicates))
        duckdb_bin = tools.tool("duckdb", work / "tools")

        if args.parquet:
            release = args.release or dup_release
            parts = list(args.parquet)
        else:
            release, parts = overture.discover_release(args.release or dup_release)
        if dup_release != release:
            sys.exit(f"build_overture: --duplicates is for release {dup_release!r}, not {release!r}")

        facts = overture.build(
            region, Path(args.search), Path(args.out), duckdb_bin, parts, release,
            duplicate_websites=dup_websites, duplicate_points=dup_points, mirror=args.mirror,
            memory_limit=memory_limit, temp_dir=temp_dir,
        )
    except (geofabrik.GeofabrikError, tools.ToolError, cut.PackError, OSError, RuntimeError, ValueError) as error:
        sys.exit(f"build_overture: {error}")

    print(json.dumps(facts, indent=1))
    print(f"{facts['name']}: {facts['size'] / 1e6:.2f} MB, {facts['places']} places "
          f"({facts['matched']} matched OSM, {facts['details']} with details), {facts['seconds']:.1f} s",
          file=sys.stderr)


if __name__ == "__main__":
    main()
