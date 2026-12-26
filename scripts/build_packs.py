#!/usr/bin/env python3
"""Builds the packs of some regions, one region after the other.

With the planetiler builder (the default), for each region: download its OpenStreetMap extract
from Geofabrik and check it against Geofabrik's MD5 sum, build the tiles that touch its polygon
with Planetiler (OpenMapTiles schema, zoom 0 to 14), check the pack (PMTiles 3, gzip, zooms, under
2 GiB) and hash it. Planetiler's other inputs come from --inputs (fetch_inputs.py). Then the
region's search file (its named places, addresses and place details; docs/search.md) is built from
the same extract with pyosmium (requirements-search.txt), checked and hashed, followed by its
Overture Maps places file (<region>.overture.db; docs/overture.md) built with DuckDB 2.0.1 against
the search file and release-wide duplicate links (--overture-dups), and its passenger transit
map pack (<region>.transit.pmtiles; docs/transit.md). --no-search leaves out the search file (and
needs --no-overture); --no-overture leaves out Overture places; --no-transit leaves out transit.

With the versatiles builder (the fallback), for each region and each tile set (the map, zoom 0 to
14; land cover, zoom 0 to 10): read the polygon's bounding box out of VersaTiles' planet file, keep
the tiles that touch the polygon, check and hash the file.

Usage: build_packs.py --regions id,id --out <dir> [--builder planetiler|versatiles]
                      [--no-search] [--no-overture] [--no-transit]
                      [--inputs <dir> [--plan <dir>]] [--overture-dups <file.json>]
                      [--overture-mirror aws|azure] [--overture-memory <size>]
                      [--index index-v1.json] [--work <dir>] [--facts <file>]
                      [--upload --tag <tag> [--test] [--resume] [--repo owner/name]]

Without --index, the repository's copy of Geofabrik's index is read. With --plan, the inputs are
checked against the plan's inputs.json first. Without --upload, the packs stay in --out. With
--upload, each pack is uploaded to the release and deleted here before the next region, so the
disk never holds more than one region. A release that is published, signed, of the other kind
(test or full) or of the other builder is refused before anything is uploaded.

--facts is where the packs' names, sizes, SHA-256, tile counts and extracts are written (default:
<out>/packs.json), after each region; build_finish.py reads these files.

--resume (with --upload) reads the facts file an earlier attempt of the same job left and keeps
each region of it whose files are in the release with the same size and SHA-256: a job run again
builds only what it did not finish. In the workflow the facts file is kept in the run's cache from
one attempt to the next.

A region is all its files: when one of them cannot be built, none is uploaded, and when one cannot
be uploaded, those uploaded before it are deleted from the release again.

A region that fails does not stop the others, but the command then ends with an error. When the
extracts of two regions in a row could not be downloaded at all (no answer from Geofabrik's server,
not an error answer such as 404), the remaining regions are not tried: this runner does not reach
Geofabrik, and "Re-run failed jobs" gets another one.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from regionpacks import builders, cut, geofabrik, github, overture, planetiler, release, search, tools, transit  # noqa: E402

# Regions in a row whose extract could not be downloaded before the rest are not tried.
UNREACHABLE_AFTER = 2


def kept(facts_file: Path, builder: str, assets: list[dict]) -> tuple[dict, dict]:
    """The regions of an earlier attempt's facts whose files the release holds unchanged."""
    if not facts_file.exists():
        return {}, {}
    try:
        earlier = json.loads(facts_file.read_text(encoding="utf-8"))
    except ValueError:
        return {}, {}
    if earlier.get("builder") != builder:
        return {}, {}
    stored = {asset.get("name"): asset for asset in assets if asset.get("state") == "uploaded"}
    regions = {}
    for region_id, packs in earlier.get("regions", {}).items():
        if all(pack["name"] in stored and stored[pack["name"]].get("size") == pack["size"]
               and github.digest_sha256(stored[pack["name"]]) == pack["sha256"] for pack in packs.values()):
            regions[region_id] = packs
    extracts = {k: v for k, v in earlier.get("extracts", {}).items() if k in regions}
    return regions, extracts


def build_planetiler(region, tool: Path, inputs: Path, out: Path, work: Path,
                     with_search: bool = True, overture_options: tuple | None = None,
                     with_transit: bool = True) -> tuple[dict, dict]:
    """A region's tiles and, from the same extract, its search, transit and Overture places files."""
    if region.pbf_url is None:
        raise cut.PackError(f"Geofabrik's index names no extract of {region.id}")
    extract = work / f"{cut.file_stem(region.id)}.osm.pbf"
    started = time.time()
    try:
        fetched = planetiler.fetch_extract(region.pbf_url, extract)
        fetched.update(url=region.pbf_url, seconds=round(time.time() - started, 1))
        packs = {planetiler.OPENMAPTILES.name: planetiler.build_region(tool, region.feature(), extract, inputs, out,
                                                                       work / "build")}
        if with_search:
            packs[search.NAME] = search.build(extract, region.id, out)
        if with_transit:
            packs[transit.NAME] = transit.build(extract, region.id, out, bbox=region.bbox)
        if overture_options is not None:
            duckdb_bin, parts, ov_release, dup_websites, dup_points, mirror, memory_limit = overture_options
            packs[overture.NAME] = overture.build(
                region, out / packs[search.NAME]["name"], out, duckdb_bin, parts, ov_release,
                duplicate_websites=dup_websites, duplicate_points=dup_points, mirror=mirror,
                memory_limit=memory_limit, temp_dir=work / "duckdb-tmp",
            )
    finally:
        extract.unlink(missing_ok=True)
    return packs, fetched


def described(name: str, pack: dict) -> str:
    """One file of a region for the log: its size, what it holds and how long it took."""
    if pack["kind"] == search.KIND:
        holds = f"{pack['places']} places, {pack['addresses']} addresses, {pack['details']} with details"
    elif pack["kind"] == transit.KIND:
        holds = f"{pack['tiles']} tiles, {pack['routes']} routes, {pack['stops']} stops"
    elif pack["kind"] == overture.KIND:
        holds = f"{pack['places']} places, {pack['matched']} matched OSM, {pack['details']} with details"
    else:
        holds = f"{pack['tiles']} tiles"
    return f"{name} {pack['size'] / 1e6:.1f} MB ({holds}, {pack['seconds']:.0f} s)"


def build_versatiles(region, versatiles: Path, pmtiles_tool: Path, out: Path, work: Path, planet: str) -> dict:
    return {tile_set.name: cut.cut_region(versatiles, pmtiles_tool, tile_set, region.feature(), region.bbox,
                                          out, work / "cut", planet)
            for tile_set in cut.TILE_SETS}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--regions", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--builder", default=builders.DEFAULT, choices=sorted(builders.OUTPUTS))
    parser.add_argument("--no-search", action="store_true", help="build no search files (they need pyosmium)")
    parser.add_argument("--no-overture", action="store_true", help="build no Overture Maps places files")
    parser.add_argument("--no-transit", action="store_true", help="build no passenger transit map packs (they need pyosmium)")
    parser.add_argument("--inputs", help="Planetiler's inputs (fetch_inputs.py)")
    parser.add_argument("--plan", help="the plan's folder: its inputs.json and overture.json are checked")
    parser.add_argument("--overture-dups", help="release-wide duplicate links JSON (build_overture.py --write-duplicates)")
    parser.add_argument("--overture-mirror", default="aws", choices=("aws", "azure"), help="Overture STAC mirror")
    parser.add_argument("--overture-memory", default=overture.DEFAULT_DUCKDB_MEMORY,
                        help=f"DuckDB memory limit for Overture builds (default: {overture.DEFAULT_DUCKDB_MEMORY})")
    parser.add_argument("--index")
    parser.add_argument("--work", default="work")
    parser.add_argument("--facts")
    parser.add_argument("--upload", action="store_true")
    parser.add_argument("--tag")
    parser.add_argument("--test", action="store_true", help="the release is a test build's")
    parser.add_argument("--resume", action="store_true", help="keep what an earlier attempt finished")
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
        overture_options = None
        if args.builder == "planetiler":
            if not args.inputs:
                sys.exit("build_packs: the planetiler builder needs --inputs (fetch_inputs.py --out <dir>)")
            inputs = Path(args.inputs)
            planetiler.check_inputs(inputs, planetiler.read_inputs(Path(args.plan) if args.plan else inputs))
            tool = tools.tool("planetiler", work / "tools")
            if not args.no_overture:
                if args.no_search:
                    sys.exit("build_packs: Overture places files need search files (pass --no-overture with --no-search)")
                if not args.overture_dups:
                    sys.exit("build_packs: Overture places files need --overture-dups (or pass --no-overture)")
                overture_memory = overture._checked_memory_limit(args.overture_memory)
                duckdb_bin = tools.tool("duckdb", work / "tools")
                if args.plan:
                    overture_plan = overture.read_plan_info(Path(args.plan))
                    ov_release, dup_websites, dup_points = overture.check_duplicates_file(
                        Path(args.overture_dups), overture_plan,
                    )
                    ov_parts = overture_plan["parts"]
                    ov_mirror = overture_plan["mirror"]
                else:
                    ov_release, dup_websites, dup_points = overture.read_duplicates_file(Path(args.overture_dups))
                    discovered_release, ov_parts = overture.discover_release(ov_release)
                    if discovered_release != ov_release:
                        raise cut.PackError(f"discovered Overture release {discovered_release!r}, expected {ov_release!r}")
                    ov_mirror = args.overture_mirror
                overture_options = (duckdb_bin, ov_parts, ov_release, dup_websites, dup_points, ov_mirror, overture_memory)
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

    facts_file = Path(args.facts) if args.facts else out / "packs.json"
    facts_file.parent.mkdir(parents=True, exist_ok=True)
    facts: dict[str, dict] = {}
    extracts: dict[str, dict] = {}
    if args.resume and hub is not None:
        facts, extracts = kept(facts_file, args.builder, assets)

    def write_facts() -> None:
        document = {"builder": args.builder, "regions": facts,
                    "extracts": {k: v for k, v in extracts.items() if k in facts}}
        facts_file.write_text(json.dumps(document, indent=1) + "\n", encoding="utf-8")

    failed: list[str] = []
    unreachable = 0
    for number, region in enumerate(regions, start=1):
        if region.id in facts:
            print(f"{number}/{len(regions)} {region.id}: kept from an earlier attempt", flush=True)
            continue
        if unreachable >= UNREACHABLE_AFTER:
            failed.append(region.id)
            print(f"::error::{region.id}: not tried: the extracts of {unreachable} regions in a row could not be "
                  "downloaded from Geofabrik on this runner", flush=True)
            continue
        started = time.time()
        try:
            if args.builder == "planetiler":
                packs, extracts[region.id] = build_planetiler(region, tool, inputs, out, work,
                                                              with_search=not args.no_search,
                                                              overture_options=overture_options,
                                                              with_transit=not args.no_transit)
            else:
                packs = build_versatiles(region, versatiles, pmtiles_tool, out, work, args.planet)
            unreachable = 0
            uploaded: list[dict] = []
            try:
                for pack in packs.values():
                    if hub is not None:
                        try:
                            uploaded.append(release.upload(hub, target, out / pack["name"], pack["sha256"],
                                                           log=lambda line: None, replaces=replaces))
                        finally:
                            (out / pack["name"]).unlink()  # also after a failed upload: the disk is small
            except github.GitHubError:
                # A region is all its files: what of it was uploaded before the failure goes again.
                for asset in uploaded:
                    try:
                        hub.delete_asset(asset["id"])
                    except github.GitHubError as error:
                        print(f"::warning::{region.id}: {asset['name']} stays in the release without the "
                              f"region's other files: {error}", flush=True)
                raise
        except planetiler.ExtractUnreachable as error:
            unreachable += 1
            failed.append(region.id)
            print(f"::error::{region.id}: the extract could not be downloaded: {error}", flush=True)
            continue
        except (cut.PackError, tools.ToolError, github.GitHubError, OSError) as error:
            unreachable = 0
            failed.append(region.id)
            print(f"::error::{region.id}: {error}", flush=True)
            for pattern in ("pmtiles", "db"):
                for pack_file in out.glob(f"{cut.file_stem(region.id)}.*.{pattern}"):
                    pack_file.unlink()
            continue
        facts[region.id] = packs
        sizes = ", ".join(described(name, pack) for name, pack in packs.items())
        fetched = (f"extract {extracts[region.id]['size'] / 1e6:.1f} MB ({extracts[region.id]['seconds']:.0f} s), "
                   if region.id in extracts else "")
        print(f"{number}/{len(regions)} {region.id}: {fetched}{sizes}, {time.time() - started:.0f} s", flush=True)
        write_facts()

    write_facts()
    if failed:
        sys.exit(f"build_packs: {len(failed)} of {len(regions)} regions failed: {', '.join(failed)}")
    total = sum(pack["size"] for packs in facts.values() for pack in packs.values())
    print(f"build_packs: {len(facts)} regions, {total / 1e6:.1f} MB")


if __name__ == "__main__":
    main()
