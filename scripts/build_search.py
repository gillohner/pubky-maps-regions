#!/usr/bin/env python3
"""Builds the search file of one region from an OpenStreetMap extract on this machine.

The file holds the region's named places, its addresses by street and house number, and the details
a place page shows (opening hours, phone, website, ...), as an SQLite database the app opens
read-only; docs/search.md describes it. The build's packs job makes the same file from the extract
it downloads (build_packs.py); this command is for a local build, and for the app's test file.

Needs pyosmium, pinned in requirements-search.txt:

    python3 -m venv .venv && .venv/bin/pip install --no-deps --require-hashes -r requirements-search.txt
    .venv/bin/python scripts/build_search.py --extract liechtenstein-latest.osm.pbf --region liechtenstein --out out

Usage: build_search.py --extract <file.osm.pbf> --region <id> --out <dir>

Prints the file's name, size, SHA-256 and what it holds.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from regionpacks import cut, geofabrik, search  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--extract", required=True, help="the region's OpenStreetMap extract (.osm.pbf)")
    parser.add_argument("--region", required=True, help="the region's id, as in Geofabrik's index")
    parser.add_argument("--out", required=True)
    args = parser.parse_args()
    if not geofabrik.ID.fullmatch(args.region):
        sys.exit(f"build_search: {args.region!r} is not an id like Geofabrik's (switzerland, us/california)")
    try:
        facts = search.build(Path(args.extract), args.region, Path(args.out))
    except (cut.PackError, OSError, RuntimeError) as error:
        sys.exit(f"build_search: {error}")
    print(json.dumps(facts, indent=1))
    print(f"{facts['name']}: {facts['size'] / 1e6:.1f} MB, {facts['places']} places ({facts['streets']} streets and "
          f"waterways), {facts['addresses']} addresses, {facts['details']} with details, {facts['seconds']:.0f} s",
          file=sys.stderr)


if __name__ == "__main__":
    main()
