#!/usr/bin/env python3
"""Finishes a build: the world pack, the boundaries file and the unsigned manifest.

1. Cuts the whole world at zoom 0 to 6 from VersaTiles' two planet files: the map around the
   regions. This is so with either builder: a planet-wide Planetiler build does not fit a runner.
2. Writes boundaries-<root>.geojson.gz: the polygon of every region of the build, from the
   plan's copy of Geofabrik's index, and of every carried region (3).
3. A full build carries the other continents of the latest published manifest, the one the app
   reads: their regions, each file at its address in the release that holds it, and their
   polygons. So the new manifest lists every continent built so far.
4. Writes regions.unsigned.json from the facts files build_packs.py wrote, and checks it.

Usage: build_finish.py --plan <dir> --facts <dir or file>... --out <dir>
                       [--repo owner/name] [--work <dir>] [--upload] [--carry latest|none]

--plan    the folder plan_build.py wrote (plan.json, index-v1.json; with the planetiler builder
          also inputs.json, which the manifest names)
--facts   packs.json files of build_packs.py, or folders that hold them
--upload  upload the three kinds of file to the plan's release, compare the manifest with the
          release's files (a carried file with the one of its own published release), and write
          the release's text. A release the build may not write into (published, signed, another
          kind or builder) is refused before anything is cut.
--carry   latest (the default): a full build lists the other continents of the latest published
          manifest; none: only the build's own. A test build carries nothing.

The manifest's addresses are those of the plan's release in --repo, also without --upload.
"""
from __future__ import annotations

import argparse
import datetime
import gzip
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from regionpacks import builders, carry, cut, geofabrik, github, manifest, planetiler, release, tools  # noqa: E402


def boundaries(listed: list, root: str, out: Path, carried: list[dict] | None = None) -> dict:
    """Writes the regions' polygons as gzipped GeoJSON and returns the file's facts.

    carried: the polygons of the carried continents' regions, as the latest boundaries file has them.
    """
    collection = {"type": "FeatureCollection", "features": [region.feature() for region in listed] + (carried or [])}
    data = json.dumps(collection, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    path = out / f"boundaries-{cut.file_stem(root)}.geojson.gz"
    path.write_bytes(gzip.compress(data, compresslevel=9, mtime=0))
    return {"name": path.name, "size": cut.check_size(path), "sha256": tools.sha256_of(path)}


def read_facts(paths: list[str], wanted: list[str], builder: str) -> tuple[dict[str, dict], dict[str, dict]]:
    """(the packs' facts by region, the extracts by region); a planned region without facts, facts
    twice, or facts of another builder are an error."""
    files: list[Path] = []
    for path in map(Path, paths):
        files += sorted(path.rglob("*.json")) if path.is_dir() else [path]
    facts: dict[str, dict] = {}
    extracts: dict[str, dict] = {}
    for file in files:
        document = json.loads(file.read_text(encoding="utf-8"))
        if document.get("builder", "versatiles") != builder:
            raise manifest.ManifestError(f"{file} holds packs of the {document.get('builder')} builder, the plan {builder}")
        for region_id, packs in document["regions"].items():
            if region_id in facts:
                raise manifest.ManifestError(f"{region_id} was built twice ({file})")
            facts[region_id] = packs
        extracts.update(document.get("extracts", {}))
    missing = [region_id for region_id in wanted if region_id not in facts]
    if missing:
        raise manifest.ManifestError(f"{len(missing)} planned regions were not built: {', '.join(missing[:20])}")
    return facts, extracts


def inputs_of(plan_dir: Path) -> dict:
    """What the manifest says of Planetiler's inputs: which files the build used."""
    facts = planetiler.read_inputs(plan_dir)
    return {name: {key: facts[name][key] for key in ("version", "files", "size", "sha256", "modified")
                   if facts[name].get(key) is not None}
            for name in ("natural-earth", "water-polygons", "lake-centerlines")}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--plan", required=True)
    parser.add_argument("--facts", required=True, nargs="+")
    parser.add_argument("--out", required=True)
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--work", default="work")
    parser.add_argument("--upload", action="store_true")
    parser.add_argument("--carry", choices=("latest", "none"), default="latest",
                        help="list the other continents of the latest published manifest (full builds only)")
    parser.add_argument("--planet", default=cut.PLANET_BASE, help="where the planet files are")
    args = parser.parse_args()

    out, work = Path(args.out), Path(args.work)
    out.mkdir(parents=True, exist_ok=True)
    try:
        plan = json.loads((Path(args.plan) / "plan.json").read_text(encoding="utf-8"))
        tag = release.check_tag(plan["tag"])
        hub = github.GitHub(args.repo, github.token_from_environment())
        index = geofabrik.Index.read(Path(args.plan) / "index-v1.json")
        listed = [index.get(region_id) for region_id in plan["regions"]]
        builder = plan.get("builder", "versatiles")
        packs, extracts = read_facts(args.facts, plan["packs"], builder)
        target = None
        if args.upload:
            target = hub.release_by_tag(tag)
            if target is None:
                sys.exit(f"build_finish: there is no release {tag}")
            release.check_writable(hub, target, plan["test"], builder)

        carried = carry.Carried()
        if args.carry == "latest" and not plan["test"]:
            latest = carry.latest_manifest(hub, github.fetch)
            if latest is None:
                print("carry: there is no published manifest yet; the manifest lists only this build")
            else:
                own = {facts["kind"]: facts["source"] for made in packs.values() for facts in made.values()}
                carried = carry.select(latest[1], latest[0], plan["root"], set(plan["regions"]), own)
                carried.features = carry.boundaries(latest[1], carried, hub.repo, github.fetch)
                print(f"carry: release {latest[0]}: {len(carried.regions)} regions of "
                      f"{', '.join(carried.continents) or 'no other continent'}")

        versatiles = tools.tool("versatiles", work / "tools")
        pmtiles_tool = tools.tool("pmtiles", work / "tools")
        world = {tile_set.name: cut.cut_world(versatiles, pmtiles_tool, tile_set, out, args.planet)
                 for tile_set in builders.WORLD}
        for name, facts in world.items():
            print(f"world {name}: {facts['size'] / 1e6:.1f} MB, {facts['tiles']} tiles, {facts['seconds']:.0f} s")
        edges = boundaries(listed, plan["root"], out, carried.features)
        print(f"{edges['name']}: {edges['size'] / 1e6:.2f} MB, {len(listed) + len(carried.features)} regions")

        built = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        document = manifest.build(listed, packs, world, cut.WORLD_MAX_ZOOM, edges, plan["index_date"], built,
                                  lambda name: manifest.release_url(args.repo, tag, name),
                                  extracts=extracts if builder == "planetiler" else None,
                                  inputs=inputs_of(Path(args.plan)) if builder == "planetiler" else None,
                                  carried=carried)
        unsigned = out / manifest.UNSIGNED_NAME
        unsigned.write_text(manifest.serialize(document), encoding="utf-8")
        numbers = release.totals(document)
        print(f"{unsigned.name}: {numbers['regions']} regions, {numbers['files']} files, {numbers['bytes'] / 1e9:.2f} GB, "
              f"largest {numbers['largest']['file']} ({numbers['largest']['bytes'] / 1e6:.1f} MB)")

        if target is not None:
            release.check_writable(hub, target, plan["test"], builder)  # again: the world took minutes
            for facts in [*world.values(), edges]:
                release.upload(hub, target, out / facts["name"], facts["sha256"])
            problems, notes = release.compare(document, hub.assets(target["id"]), args.repo, tag, github.hash_url,
                                              release.published_assets(hub))
            for note in notes:
                print(f"note: {note}")
            if problems:
                for problem in problems[:50]:
                    print(f"::error::{problem}")
                sys.exit(f"build_finish: the manifest does not match release {tag} in {len(problems)} points; "
                         f"{manifest.UNSIGNED_NAME} was not uploaded")
            release.upload(hub, target, unsigned)
            hub.update_release(target["id"], body=release.describe(document, builder, carried))
            print(f"build_finish: release {tag} matches its manifest and is ready to be signed")
    except (geofabrik.GeofabrikError, tools.ToolError, cut.PackError, github.GitHubError, manifest.ManifestError,
            OSError, KeyError, ValueError) as error:
        sys.exit(f"build_finish: {error}")

    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as file:
            file.write(f"### Release `{tag}`\n\n{release.describe(document, builder, carried)}\n")


if __name__ == "__main__":
    main()
