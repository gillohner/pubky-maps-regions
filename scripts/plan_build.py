#!/usr/bin/env python3
"""Plans a build: which regions, in which jobs, into which release.

Takes the repository's copy of Geofabrik's index (data/geofabrik-index-v1.json; every job of the
build then uses it), picks the regions, splits them over the jobs and writes the plan. In the
workflow it also writes the job matrix to $GITHUB_OUTPUT.

Usage: plan_build.py --out <dir> [--root europe] [--regions id,id] [--tag <tag>] [--jobs 16]
                     [--builder planetiler|versatiles] [--no-overture] [--repo owner/name]
                     [--skip-if-current] [--work <dir>]

--regions       build only these regions (a test build); the tag then ends in "-test" by default
--tag           the release's tag; by default <today>-<root> (with the versatiles builder
                <today>-<root>-versatiles)
--builder       planetiler (default): each region from its own OpenStreetMap extract;
                versatiles (fallback): cut from VersaTiles' planet files
--skip-if-current
                versatiles builder only: plan nothing when the newest dated build of this root with
                that builder already holds the planet files' current build. Planetiler builds use
                Geofabrik's extracts, which are new every day, so they always build.

Writes <dir>/index-v1.json and <dir>/plan.json.
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from regionpacks import builders, cut, geofabrik, github, manifest, plan, pmtiles, release, tools  # noqa: E402


def current_sources(work: Path, planet_base: str) -> dict:
    """Each kind of file's planet build as it is now, read from the one tile of zoom 0."""
    work.mkdir(parents=True, exist_ok=True)
    versatiles = tools.tool("versatiles", work / "tools")
    found = {}
    for tile_set in cut.TILE_SETS:
        probe = work / f"probe.{tile_set.name}.pmtiles"
        cut.cut_bbox(versatiles, tile_set, None, 0, probe, planet_base)
        _, metadata = pmtiles.read(probe)
        probe.unlink()
        found[tile_set.kind] = tile_set.describe(metadata)[0]["release"]
    return found


def newest_build(hub: github.GitHub, root: str, builder: str) -> tuple[str, dict] | None:
    """(tag, manifest) of the newest dated full build of the root with the builder that has a manifest.

    A tag counts when it starts with a date and the root (2026-12-13-europe, also with a suffix such
    as -openmaptiles); test builds, the other builder's releases and manifests of an older shape are
    left out.
    """
    dated = re.compile(r"\d{4}-\d{2}-\d{2}-" + re.escape(root.replace("/", "-")) + r"(-[a-z0-9]+)*")
    candidates = [r for r in hub.recent_releases() if dated.fullmatch(r.get("tag_name", ""))
                  and not release.is_test(r) and release.builder_of(r) == builder]
    for candidate in sorted(candidates, key=lambda r: r["tag_name"], reverse=True):
        for asset in hub.assets(candidate["id"]):
            if asset.get("name") == manifest.UNSIGNED_NAME and asset.get("state") == "uploaded":
                document = github.fetch(asset["browser_download_url"]).decode("utf-8")
                try:
                    return candidate["tag_name"], manifest.parse(document)
                except manifest.ManifestError:
                    break  # a manifest of an older shape: look at the next release
    return None


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", required=True)
    parser.add_argument("--root", default="europe")
    parser.add_argument("--regions", default="")
    parser.add_argument("--tag", default="")
    parser.add_argument("--jobs", type=int, default=16)
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--builder", default=builders.DEFAULT, choices=sorted(builders.OUTPUTS))
    parser.add_argument("--no-overture", action="store_true", help="plan no Overture Maps places files")
    parser.add_argument("--skip-if-current", action="store_true")
    parser.add_argument("--work", default="work")
    parser.add_argument("--planet", default=cut.PLANET_BASE, help="where the planet files are")
    args = parser.parse_args()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    root = args.root.strip() or "europe"
    only = [region.strip() for region in args.regions.replace(" ", ",").split(",") if region.strip()] or None
    try:
        tag = release.check_tag(args.tag.strip() or plan.default_tag(today, root.replace("/", "-"), only is not None,
                                                                    args.builder))
        info = geofabrik.snapshot_info()
        if info is None or tools.sha256_of(geofabrik.SNAPSHOT) != info["sha256"]:
            sys.exit(f"plan_build: {geofabrik.SNAPSHOT} is missing or is not the file its info names; "
                     "run scripts/update_index.py")
        index_file = out / "index-v1.json"
        shutil.copyfile(geofabrik.SNAPSHOT, index_file)
        index = geofabrik.Index.read(index_file)
        listed, packs = index.selection(root, only)
        build, reason = True, ""
        if args.skip_if_current and args.builder == "versatiles":
            hub = github.GitHub(args.repo, github.token_from_environment())
            newest = newest_build(hub, root, args.builder)
            if newest is not None:
                now = current_sources(Path(args.work), args.planet)
                then = {kind: newest[1]["sources"].get(kind, {}).get("release") for kind in now}
                if now == then:
                    build, reason = False, f"release {newest[0]} already holds the planet builds {now}"
    except (geofabrik.GeofabrikError, tools.ToolError, cut.PackError, github.GitHubError, manifest.ManifestError,
            pmtiles.PmtilesError, OSError, ValueError) as error:
        sys.exit(f"plan_build: {error}")

    weights, weighed_by = None, "the tiles of each region's bounding box"
    if build and args.builder == "planetiler" and args.repo:
        try:
            newest = newest_build(github.GitHub(args.repo, github.token_from_environment()), root, args.builder)
        except (github.GitHubError, manifest.ManifestError, OSError, ValueError) as error:
            print(f"plan_build: note: no earlier build to weigh the regions by: {error}")
            newest = None
        if newest is not None:
            sizes = {region["id"]: region["extract"]["size"] for region in newest[1]["regions"] if "extract" in region}
            if sizes:
                weights = plan.extract_weights(packs, sizes)
                weighed_by = f"the extract sizes of release {newest[0]}"
    chunks = plan.chunks(packs, args.jobs, weights)
    with_overture = build and args.builder == "planetiler" and not args.no_overture
    document = {
        "root": root,
        "tag": tag,
        "test": only is not None,
        "builder": args.builder,
        "overture": with_overture,
        "index_date": info["fetched"],
        "regions": [region.id for region in listed],
        "packs": [region.id for region in packs],
        "chunks": chunks,
    }
    (out / "plan.json").write_text(json.dumps(document, indent=1) + "\n", encoding="utf-8")
    matrix = [{"chunk": number, "regions": ",".join(ids)} for number, ids in enumerate(chunks, start=1)]
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            output.write(f"tag={tag}\n")
            output.write(f"build={'true' if build else 'false'}\n")
            output.write(f"test={'true' if only is not None else 'false'}\n")
            output.write(f"builder={args.builder}\n")
            output.write(f"overture={'true' if with_overture else 'false'}\n")
            output.write(f"matrix={json.dumps(matrix, separators=(',', ':'))}\n")
    if not build:
        print(f"plan_build: nothing to build: {reason}")
        return
    print(f"plan_build: {root} with {args.builder} into release {tag}: {len(packs)} packs in {len(chunks)} jobs "
          f"(split by {weighed_by}), {len(listed) - len(packs)} headings")
    for number, ids in enumerate(chunks, start=1):
        print(f"  job {number}: {len(ids)} regions, first {ids[0]}")


if __name__ == "__main__":
    main()
