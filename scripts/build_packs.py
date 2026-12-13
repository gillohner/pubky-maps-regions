#!/usr/bin/env python3
"""Builds the packs of some regions, one region after the other.

With the planetiler builder (the default), for each region: download its OpenStreetMap extract
from Geofabrik and check it against Geofabrik's MD5 sum, build the tiles that touch its polygon
with Planetiler (OpenMapTiles schema, zoom 0 to 14), check the pack (PMTiles 3, gzip, zooms, under
2 GiB) and hash it. Planetiler's other inputs come from --inputs (fetch_inputs.py).

With the versatiles builder (the fallback), for each region and each tile set (the map, zoom 0 to
14; land cover, zoom 0 to 10): read the polygon's bounding box out of VersaTiles' planet file, keep
the tiles that touch the polygon, check and hash the file.

Usage: build_packs.py --regions id,id --out <dir> [--builder planetiler|versatiles]
                      [--inputs <dir> [--plan <dir>]] [--index index-v1.json] [--work <dir>]
                      [--facts <file>] [--upload --tag <tag> [--test] [--repo owner/name]]

Without --index, the repository's copy of Geofabrik's index is read. With --plan, the inputs are
checked against the plan's inputs.json first. Without --upload, the packs stay in --out. With
--upload, each pack is uploaded to the release and deleted here before the next region, so the
disk never holds more than one region. A release that is published, signed, of the other kind
(test or full) or of the other builder is refused before anything is uploaded.

--facts is where the packs' names, sizes, SHA-256, tile counts and extracts are written (default:
<out>/packs.json); build_finish.py reads these files.

A region that fails does not stop the others, but the command then ends with an error. When the
extracts of two regions in a row could not be downloaded at all, the remaining regions are not
tried: this runner does not reach Geofabrik, and "Re-run failed jobs" gets another one.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from regionpacks import builders, cut, geofabrik, github, planetiler, release, tools  # noqa: E402

# Regions in a row whose extract could not be downloaded before the rest are not tried.
UNREACHABLE_AFTER = 2


class Unreachable(Exception):
    """An extract could not be downloaded at all."""


def build_planetiler(region, tool: Path, inputs: Path, out: Path, work: Path) -> tuple[dict, dict]:
    if region.pbf_url is None:
        raise cut.PackError(f"Geofabrik's index names no extract of {region.id}")
    extract = work / f"{cut.file_stem(region.id)}.osm.pbf"
    started = time.time()
    try:
        try:
            fetched = planetiler.fetch_extract(region.pbf_url, extract)
        except tools.ToolError as error:
            raise Unreachable(str(error)) from error
        fetched.update(url=region.pbf_url, seconds=round(time.time() - started, 1))
        pack = planetiler.build_region(tool, region.feature(), extract, inputs, out, work / "build")
    finally:
        extract.unlink(missing_ok=True)
    return {planetiler.OPENMAPTILES.name: pack}, fetched


def build_versatiles(region, versatiles: Path, pmtiles_tool: Path, out: Path, work: Path, planet: str) -> dict:
    return {tile_set.name: cut.cut_region(versatiles, pmtiles_tool, tile_set, region.feature(), region.bbox,
                                          out, work / "cut", planet)
            for tile_set in cut.TILE_SETS}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--regions", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--builder", default=builders.DEFAULT, choices=sorted(builders.OUTPUTS))
    parser.add_argument("--inputs", help="Planetiler's inputs (fetch_inputs.py)")
    parser.add_argument("--plan", help="the plan's folder: its inputs.json is what --inputs must hold")
    parser.add_argument("--index")
    parser.add_argument("--work", default="work")
    parser.add_argument("--facts")
    parser.add_argument("--upload", action="store_true")
    parser.add_argument("--tag")
    parser.add_argument("--test", action="store_true", help="the release is a test build's")
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--planet", default=cut.PLANET_BASE, help="where the planet files are")
    args = parser.parse_args()

    out, work = Path(args.out), Path(args.work)
    out.mkdir(parents=True, exist_ok=True)
    work.mkdir(parents=True, exist_ok=True)
    ids = [region.strip() for region in args.regions.replace(" ", ",").split(",") if region.strip()]
    try:
        index = geofabrik.Index.read(Path(args.index) if args.index else geofabrik.SNAPSHOT)
        regions = [index.get(region_id) for region_id in dict.fromkeys(ids)]
        if args.builder == "planetiler":
            if not args.inputs:
                sys.exit("build_packs: the planetiler builder needs --inputs (fetch_inputs.py --out <dir>)")
            inputs = Path(args.inputs)
            planetiler.check_inputs(inputs, planetiler.read_inputs(Path(args.plan) if args.plan else inputs))
            tool = tools.tool("planetiler", work / "tools")
        else:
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
            assets = release.check_writable(hub, target, args.test, args.builder)
            replaces = {asset["name"]: asset["id"] for asset in assets}
    except (geofabrik.GeofabrikError, tools.ToolError, cut.PackError, github.GitHubError, OSError, ValueError,
            KeyError) as error:
        sys.exit(f"build_packs: {error}")

    facts: dict[str, dict] = {}
    extracts: dict[str, dict] = {}
    failed: list[str] = []
    unreachable = 0
    for number, region in enumerate(regions, start=1):
        if unreachable >= UNREACHABLE_AFTER:
            failed.append(region.id)
            print(f"::error::{region.id}: not tried: the extracts of {unreachable} regions in a row could not be "
                  "downloaded from Geofabrik on this runner", flush=True)
            continue
        started = time.time()
        try:
            if args.builder == "planetiler":
                packs, extracts[region.id] = build_planetiler(region, tool, inputs, out, work)
            else:
                packs = build_versatiles(region, versatiles, pmtiles_tool, out, work, args.planet)
            unreachable = 0
            for pack in packs.values():
                if hub is not None:
                    try:
                        release.upload(hub, target, out / pack["name"], pack["sha256"], log=lambda line: None,
                                       replaces=replaces)
                    finally:
                        (out / pack["name"]).unlink()  # also after a failed upload: the disk is small
        except Unreachable as error:
            unreachable += 1
            failed.append(region.id)
            print(f"::error::{region.id}: the extract could not be downloaded: {error}", flush=True)
            continue
        except (cut.PackError, tools.ToolError, github.GitHubError, OSError) as error:
            unreachable = 0
            failed.append(region.id)
            print(f"::error::{region.id}: {error}", flush=True)
            for pack_file in out.glob(f"{cut.file_stem(region.id)}.*.pmtiles"):
                pack_file.unlink()
            continue
        facts[region.id] = packs
        sizes = ", ".join(f"{name} {pack['size'] / 1e6:.1f} MB ({pack['tiles']} tiles, {pack['seconds']:.0f} s)"
                          for name, pack in packs.items())
        fetched = (f"extract {extracts[region.id]['size'] / 1e6:.1f} MB ({extracts[region.id]['seconds']:.0f} s), "
                   if region.id in extracts else "")
        print(f"{number}/{len(regions)} {region.id}: {fetched}{sizes}, {time.time() - started:.0f} s", flush=True)

    facts_file = Path(args.facts) if args.facts else out / "packs.json"
    facts_file.parent.mkdir(parents=True, exist_ok=True)
    facts_file.write_text(json.dumps({"builder": args.builder, "regions": facts,
                                      "extracts": {k: v for k, v in extracts.items() if k in facts}},
                                     indent=1) + "\n", encoding="utf-8")
    if failed:
        sys.exit(f"build_packs: {len(failed)} of {len(regions)} regions failed: {', '.join(failed)}")
    total = sum(pack["size"] for packs in facts.values() for pack in packs.values())
    print(f"build_packs: {len(facts)} regions, {total / 1e6:.1f} MB")


if __name__ == "__main__":
    main()
