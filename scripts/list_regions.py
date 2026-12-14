#!/usr/bin/env python3
"""Lists the regions the pipeline builds for a continent, from Geofabrik's index.

A region without parts is one pack. A region with parts (a country that Geofabrik splits, or the
continent) is a heading: the app lists it and offers its parts.

Usage: list_regions.py [--root europe] [--index index-v1.json] [--json]

Without --index, the repository's copy of the index is read (data/geofabrik-index-v1.json).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from regionpacks import geofabrik  # noqa: E402


def read_index(path: str | None) -> geofabrik.Index:
    return geofabrik.Index.read(Path(path) if path else geofabrik.SNAPSHOT)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", default="europe", help="the continent's id in Geofabrik's index")
    parser.add_argument("--index", help="a downloaded index-v1.json")
    parser.add_argument("--json", action="store_true", help="print JSON instead of the tree")
    args = parser.parse_args()
    try:
        index = read_index(args.index)
        listed, packs = index.selection(args.root)
    except (geofabrik.GeofabrikError, OSError, ValueError) as error:
        sys.exit(f"list_regions: {error}")
    pack_ids = {region.id for region in packs}
    if args.json:
        rows = [{"id": r.id, "name": r.name, "parent": r.parent, "pack": r.id in pack_ids,
                 "bbox": [round(v, 6) for v in r.bbox]} for r in listed]
        json.dump(rows, sys.stdout, ensure_ascii=False, indent=1)
        print()
        return
    for region in listed:
        depth = len(index.ancestors(region.id)) - len(index.ancestors(args.root))
        mark = "" if region.id in pack_ids else "  (heading)"
        print(f"{'  ' * depth}{region.id}  {region.name}{mark}")
    print(f"{len(packs)} packs, {len(listed) - len(packs)} headings", file=sys.stderr)


if __name__ == "__main__":
    main()
