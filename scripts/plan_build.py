#!/usr/bin/env python3
"""Plans a build: which regions, in which jobs, into which release.

Downloads Geofabrik's index once (every job of the build then uses this copy), picks the regions,
splits them over the jobs and writes the plan. In the workflow it also writes the job matrix to
$GITHUB_OUTPUT.

Usage: plan_build.py --out <dir> [--root europe] [--regions id,id] [--tag <tag>] [--jobs 16]
                     [--repo owner/name] [--skip-if-current] [--work <dir>]

--regions       build only these regions (a test build); the tag then ends in "-test" by default
--tag           the release's tag; by default <today>-<root>
--skip-if-current
                plan nothing when the newest dated build of this root already holds the planet
                files' current build (the scheduled run uses this: VersaTiles rebuilds its planet
                only a few times a year)

Writes <dir>/index-v1.json and <dir>/plan.json.
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from regionpacks import cut, geofabrik, github, manifest, plan, pmtiles, release, tools  # noqa: E402


def current_sources(work: Path, planet_base: str) -> dict:
    """Each tile set's planet build as it is now, read from the one tile of zoom 0."""
    work.mkdir(parents=True, exist_ok=True)
    versatiles = tools.tool("versatiles", work / "tools")
    found = {}
    for tile_set in cut.TILE_SETS:
        probe = work / f"probe.{tile_set.name}.pmtiles"
        cut.cut_bbox(versatiles, tile_set, None, 0, probe, planet_base)
        _, metadata = pmtiles.read(probe)
        probe.unlink()
        found[tile_set.name] = cut.source_of(metadata, tile_set)["release"]
    return found


def newest_build(hub: github.GitHub, root: str) -> tuple[str, dict] | None:
    """(tag, manifest) of the newest dated build of the root that has a manifest, signed or not."""
    dated = re.compile(r"\d{4}-\d{2}-\d{2}-" + re.escape(root))
    for candidate in sorted((r for r in hub.recent_releases() if dated.fullmatch(r.get("tag_name", ""))),
                            key=lambda r: r["tag_name"], reverse=True):
        for asset in hub.assets(candidate["id"]):
            if asset.get("name") == manifest.UNSIGNED_NAME and asset.get("state") == "uploaded":
                document = github.fetch(asset["browser_download_url"]).decode("utf-8")
                return candidate["tag_name"], manifest.parse(document)
    return None


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", required=True)
    parser.add_argument("--root", default="europe")
    parser.add_argument("--regions", default="")
    parser.add_argument("--tag", default="")
    parser.add_argument("--jobs", type=int, default=16)
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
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
        tag = release.check_tag(args.tag.strip() or plan.default_tag(today, root.replace("/", "-"), only is not None))
        index_file = tools.download(geofabrik.INDEX_URL, out / "index-v1.json")
        index = geofabrik.Index.read(index_file)
        listed, packs = index.selection(root, only)
        build, reason = True, ""
        if args.skip_if_current:
            hub = github.GitHub(args.repo, github.token_from_environment())
            newest = newest_build(hub, root)
            if newest is not None:
                now = current_sources(Path(args.work), args.planet)
                then = {name: newest[1]["sources"][name]["release"] for name in now}
                if now == then:
                    build, reason = False, f"release {newest[0]} already holds the planet builds {now}"
    except (geofabrik.GeofabrikError, tools.ToolError, cut.PackError, github.GitHubError, manifest.ManifestError,
            pmtiles.PmtilesError, OSError, ValueError) as error:
        sys.exit(f"plan_build: {error}")

    chunks = plan.chunks(packs, args.jobs)
    document = {
        "root": root,
        "tag": tag,
        "test": only is not None,
        "index_date": today,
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
            output.write(f"matrix={json.dumps(matrix, separators=(',', ':'))}\n")
    if not build:
        print(f"plan_build: nothing to build: {reason}")
        return
    print(f"plan_build: {root} into release {tag}: {len(packs)} packs in {len(chunks)} jobs, "
          f"{len(listed) - len(packs)} headings")
    for number, ids in enumerate(chunks, start=1):
        print(f"  job {number}: {len(ids)} regions, first {ids[0]}")


if __name__ == "__main__":
    main()
