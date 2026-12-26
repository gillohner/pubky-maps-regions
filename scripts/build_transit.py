#!/usr/bin/env python3
"""Builds the passenger transit map pack (`<region>.transit.pmtiles`) of one region.

Reads the region's OpenStreetMap extract with pyosmium (`requirements-search.txt`) and writes a
PMTiles version 3 archive of gzipped Mapbox Vector Tiles (zooms 6 to 14) with `transit_routes` and
`transit_stops`.

Usage:
  build_transit.py --pbf <region.osm.pbf> --region <id> --out <dir> [--index <index-v1.json>]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from regionpacks import cut, geofabrik, transit  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--pbf", required=True, help="OpenStreetMap extract (.osm.pbf)")
    parser.add_argument("--region", required=True, help="region id, as in Geofabrik's index")
    parser.add_argument("--out", required=True, help="output directory for <region>.transit.pmtiles")
    parser.add_argument("--index", help="optional Geofabrik index copy for region bbox clipping")
    args = parser.parse_args()

    if not geofabrik.ID.fullmatch(args.region):
        sys.exit(f"build_transit: {args.region!r} is not an id like Geofabrik's (switzerland, us/california)")

    bbox = None
    if args.index:
        try:
            bbox = geofabrik.Index.read(Path(args.index)).get(args.region).bbox
        except (geofabrik.GeofabrikError, OSError) as error:
            sys.exit(f"build_transit: {error}")

    try:
        facts = transit.build(Path(args.pbf), args.region, Path(args.out), bbox=bbox)
    except (cut.PackError, OSError) as error:
        sys.exit(f"build_transit: {error}")

    print(json.dumps(facts, indent=1))
    print(f"{facts['name']}: {facts['size'] / 1e6:.2f} MB, {facts['tiles']} tiles "
          f"({facts['routes']} routes, {facts['stops']} stops), {facts['seconds']:.1f} s",
          file=sys.stderr)


if __name__ == "__main__":
    main()
