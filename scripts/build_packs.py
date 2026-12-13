#!/usr/bin/env python3
"""Cuts the packs of some regions, one region after the other.

For each region and each tile set (the map, zoom 0 to 14; land cover, zoom 0 to 10): read the
polygon's bounding box out of VersaTiles' planet file, keep the tiles that touch the polygon, check
the file (PMTiles 3, gzip, zooms, under 2 GiB) and hash it.

Usage: build_packs.py --regions id,id --out <dir> [--index index-v1.json] [--work <dir>]
                      [--facts <file>] [--upload --tag <tag> [--repo owner/name]]

Without --index, the index is downloaded from download.geofabrik.de. Without --upload, the packs
stay in --out. With --upload, each pack is uploaded to the release and deleted here before the next
one is cut, so the disk never holds more than one region.

--facts is where the packs' names, sizes, SHA-256 and tile counts are written (default:
<out>/packs.json); build_finish.py reads these files.

A region that fails does not stop the others, but the command then ends with an error.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from regionpacks import cut, geofabrik, github, release, tools  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--regions", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--index")
    parser.add_argument("--work", default="work")
    parser.add_argument("--facts")
    parser.add_argument("--upload", action="store_true")
    parser.add_argument("--tag")
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--planet", default=cut.PLANET_BASE, help="where the planet files are")
    args = parser.parse_args()

    out, work = Path(args.out), Path(args.work)
    out.mkdir(parents=True, exist_ok=True)
    work.mkdir(parents=True, exist_ok=True)
    ids = [region.strip() for region in args.regions.replace(" ", ",").split(",") if region.strip()]
    try:
        index_file = Path(args.index) if args.index else tools.download(geofabrik.INDEX_URL, work / "index-v1.json")
        index = geofabrik.Index.read(index_file)
        regions = [index.get(region_id) for region_id in dict.fromkeys(ids)]
        versatiles = tools.tool("versatiles", work / "tools")
        pmtiles_tool = tools.tool("pmtiles", work / "tools")
        hub = target = None
        replaces: dict[str, int] = {}
        if args.upload:
            if not args.tag:
                sys.exit("build_packs: --upload needs --tag")
            hub = github.GitHub(args.repo, github.token_from_environment())
            target = hub.release_by_tag(release.check_tag(args.tag))
            if target is None:
                sys.exit(f"build_packs: there is no release {args.tag}; plan the build first")
            # A job that runs again replaces its files: list the release once, not once per file.
            replaces = {asset["name"]: asset["id"] for asset in hub.assets(target["id"])}
    except (geofabrik.GeofabrikError, tools.ToolError, github.GitHubError, OSError, ValueError) as error:
        sys.exit(f"build_packs: {error}")

    facts: dict[str, dict] = {}
    failed: list[str] = []
    for number, region in enumerate(regions, start=1):
        started = time.time()
        packs: dict[str, dict] = {}
        try:
            for tile_set in cut.TILE_SETS:
                pack = cut.cut_region(versatiles, pmtiles_tool, tile_set, region.feature(), region.bbox,
                                      out, work / "cut", args.planet)
                packs[tile_set.name] = pack
                if hub is not None:
                    try:
                        release.upload(hub, target, out / pack["name"], pack["sha256"], log=lambda line: None,
                                       replaces=replaces)
                    finally:
                        (out / pack["name"]).unlink()  # also after a failed upload: the disk is small
        except (cut.PackError, tools.ToolError, github.GitHubError, OSError) as error:
            failed.append(region.id)
            print(f"::error::{region.id}: {error}", flush=True)
            continue
        facts[region.id] = packs
        sizes = ", ".join(f"{name} {pack['size'] / 1e6:.1f} MB ({pack['tiles']} tiles)" for name, pack in packs.items())
        print(f"{number}/{len(regions)} {region.id}: {sizes}, {time.time() - started:.0f} s", flush=True)

    facts_file = Path(args.facts) if args.facts else out / "packs.json"
    facts_file.parent.mkdir(parents=True, exist_ok=True)
    facts_file.write_text(json.dumps({"regions": facts}, indent=1) + "\n", encoding="utf-8")
    if failed:
        sys.exit(f"build_packs: {len(failed)} of {len(regions)} regions failed: {', '.join(failed)}")
    total = sum(pack["size"] for packs in facts.values() for pack in packs.values())
    print(f"build_packs: {len(facts)} regions, {total / 1e6:.1f} MB")


if __name__ == "__main__":
    main()
