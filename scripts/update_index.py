#!/usr/bin/env python3
"""Refreshes the repository's copy of Geofabrik's index of extracts, or compares it with the live one.

Builds read the region list and the polygons from data/geofabrik-index-v1.json, not from
download.geofabrik.de: a build then does not depend on that server, a change of the region list
is a commit someone looked at, and Geofabrik gets one request per refresh instead of one per job.

Usage: update_index.py            download the index, say what changed, write data/
       update_index.py --check    only say what changed; writes nothing, never fails for a
                                  server that cannot be reached (the build's plan job runs this)

A live index that differs only in details no build reads (its download addresses) counts as the
same, and nothing is written.

A changed region list matters to the app: a region whose id is gone can no longer be updated.
Commit the refreshed files; the next build uses them.
"""
from __future__ import annotations

import argparse
import datetime
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from regionpacks import geofabrik, tools  # noqa: E402


def changes(old: geofabrik.Index, new: geofabrik.Index) -> list[str]:
    """What differs between two indexes, in the terms a manifest has: ids, names, parents, polygons."""
    found: list[str] = []
    for region_id in sorted(set(new.regions) - set(old.regions)):
        found.append(f"new region {region_id} ({new.regions[region_id].name}) under {new.regions[region_id].parent}")
    for region_id in sorted(set(old.regions) - set(new.regions)):
        found.append(f"region {region_id} ({old.regions[region_id].name}) is gone")
    polygons = 0
    for region_id in sorted(set(old.regions) & set(new.regions)):
        before, after = old.regions[region_id], new.regions[region_id]
        if before.name != after.name:
            found.append(f"{region_id} is now named {after.name} (was {before.name})")
        if before.parent != after.parent:
            found.append(f"{region_id} is now under {after.parent} (was {before.parent})")
        if sorted(before.special) != sorted(after.special):
            found.append(f"{region_id} has other overlapping extras: {', '.join(after.special) or 'none'}")
        if before.geometry != after.geometry:
            polygons += 1
    if polygons:
        found.append(f"{polygons} regions have another polygon")
    return found


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    info = geofabrik.snapshot_info()
    old = geofabrik.Index.read(geofabrik.SNAPSHOT) if geofabrik.SNAPSHOT.exists() else None
    with tempfile.TemporaryDirectory() as folder:
        fresh = Path(folder) / "index-v1.json"
        try:
            tools.download(geofabrik.INDEX_URL, fresh, tries=2 if args.check else 6)
        except tools.ToolError as error:
            if args.check:
                print(f"update_index: the live index could not be read, nothing compared: {error}")
                return
            sys.exit(f"update_index: {error}")
        sha256 = tools.sha256_of(fresh)
        if info is not None and info["sha256"] == sha256:
            print(f"update_index: the copy of {info['fetched']} is Geofabrik's index as it is now")
            return
        try:
            new = geofabrik.Index.read(fresh)
        except (geofabrik.GeofabrikError, ValueError) as error:
            if args.check:  # a maintenance page or a new format: only a notice, the build uses the copy
                print(f"::warning::update_index: the live index cannot be used, nothing compared: {error}")
                return
            sys.exit(f"update_index: the downloaded index cannot be used: {error}")
        found = changes(old, new) if old is not None else [f"{len(new.regions)} regions"]
        if not found:
            # Geofabrik's file also changes in details no build reads, such as its download addresses.
            print(f"update_index: the copy of {info['fetched']} has Geofabrik's regions as they are now: "
                  "the same ids, names, parents and polygons")
            return
        for line in found:
            print(f"update_index: {line}")
        if args.check:
            print(f"::warning::Geofabrik's index changed since the copy of {info['fetched'] if info else 'never'} "
                  f"({len(found)} differences). Run scripts/update_index.py and commit data/.")
            return
        geofabrik.SNAPSHOT.parent.mkdir(parents=True, exist_ok=True)
        geofabrik.SNAPSHOT.write_bytes(fresh.read_bytes())
        today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
        geofabrik.SNAPSHOT_INFO.write_text(json.dumps(
            {"url": geofabrik.INDEX_URL, "fetched": today, "bytes": fresh.stat().st_size, "sha256": sha256},
            indent=1) + "\n", encoding="utf-8")
        print(f"update_index: wrote {geofabrik.SNAPSHOT} ({fresh.stat().st_size} bytes, fetched {today})")


if __name__ == "__main__":
    main()
