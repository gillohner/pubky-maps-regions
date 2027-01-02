"""What the pipeline does with a build's release: open it, upload to it, compare it with a manifest."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Callable

from . import manifest as manifests
from .github import GitHub, GitHubError, digest_sha256
from .tools import sha256_of

# Tags name a build: "2026-12-13-europe". They are part of every file's address.
TAG = manifests.RELEASE_TAG

# The line of a release's text that names the builder its packs come from.
BUILDER_LINE = re.compile(r"(?m)^Builder: ([a-z]+)\r?$")
# Releases made before the line existed were all cut from VersaTiles' planet files.
OLD_BUILDER = "versatiles"


def open_body(builder: str) -> str:
    return (
        "Region packs for Pubky Maps, built by this repository's `build` workflow.\n\n"
        "This build is still running. The app uses a build once it has `regions.json`, the signed manifest.\n\n"
        f"Builder: {builder}\n"
    )


def builder_of(release: dict) -> str:
    found = BUILDER_LINE.search(str(release.get("body") or ""))
    return found.group(1) if found else OLD_BUILDER


def check_tag(tag: str) -> str:
    if not manifests.is_usable_tag(tag):
        raise GitHubError(f"not a usable release tag: {tag!r} (letters, digits, '.', '_' and '-')")
    return tag


# A test build's release is named so; such a release is never signed for the app.
TEST_NAME = "Test build"


def release_name(tag: str, test: bool) -> str:
    return f"{TEST_NAME} {tag}" if test else f"Region packs {tag}"


def is_test(release: dict) -> bool:
    return str(release.get("name") or "").startswith(TEST_NAME)


def check_writable(github: GitHub, release: dict, test: bool, builder: str) -> list[dict]:
    """Raises unless a build may write into the release; returns the release's files.

    A build writes only into a pre-release of its own kind (test or full) and builder, which has no
    signed manifest: files a signed manifest names must never change. Every job that uploads checks
    this before its first upload, as a job run again can find the release published since.
    """
    tag = release.get("tag_name", "?")
    if not release.get("prerelease") or release.get("draft"):
        raise GitHubError(f"release {tag} is published (or a draft): a build only writes into a pre-release. Use another tag.")
    if is_test(release) != test:
        raise GitHubError(f"release {tag} is there as a {'test' if is_test(release) else 'full'} build: "
                          f"a {'test' if test else 'full'} build needs another tag.")
    if builder_of(release) != builder:
        raise GitHubError(f"release {tag} holds packs of the {builder_of(release)} builder: "
                          f"a build with {builder} needs another tag.")
    assets = github.assets(release["id"])
    if any(asset.get("name") == manifests.SIGNED_NAME for asset in assets):
        raise GitHubError(
            f"release {tag} has a signed {manifests.SIGNED_NAME}: new packs would no longer match it. Use another tag."
        )
    return assets


def open_release(github: GitHub, tag: str, target: str, test: bool = False, builder: str = "planetiler",
                 log: Callable[[str], None] = print) -> dict:
    """The build's pre-release, made when it is not there; one the build may not write into is refused."""
    check_tag(tag)
    release = github.release_by_tag(tag)
    if release is None:
        release = github.create_release(tag, target, release_name(tag, test), open_body(builder), prerelease=True)
        log(f"release {tag}: created as a pre-release")
        return release
    assets = check_writable(github, release, test, builder)
    log(f"release {tag}: there already, a pre-release with {len(assets)} files; files of the same name are replaced")
    return release


def upload(github: GitHub, release: dict, path: Path, sha256: str | None = None,
           log: Callable[[str], None] = print, replaces: dict[str, int] | None = None) -> dict:
    """Uploads one file and returns GitHub's record of it.

    `replaces` is the release's files by name as they were listed before (a build run again): a
    file of the same name is deleted first, which costs one request instead of a listing.
    """
    path = Path(path)
    if replaces and path.name in replaces:
        github.delete_asset(replaces.pop(path.name))
    kind = "application/json" if path.suffix == ".json" else "application/octet-stream"
    asset = github.upload_asset(release["id"], path, sha256 or sha256_of(path), kind)
    log(f"uploaded {path.name}: {asset['size']} bytes")
    return asset


def published_assets(github: GitHub) -> Callable[[str], list[dict] | None]:
    """The files of a published release by its tag, for `compare`; None for a tag whose release is
    missing, a pre-release, a draft or a test build. Each release is asked once."""
    asked: dict[str, list[dict] | None] = {}

    def assets_of(tag: str) -> list[dict] | None:
        if not manifests.is_usable_tag(tag):
            return None
        if tag not in asked:
            found = github.release_by_tag(tag)
            usable = (isinstance(found, dict) and found.get("tag_name") == tag
                      and not found.get("prerelease") and not found.get("draft") and not is_test(found))
            asked[tag] = github.assets(found["id"]) if usable else None
        return asked[tag]

    return assets_of


def compare(manifest: dict, assets: list[dict], repo: str, tag: str,
            hash_url: Callable[[str], tuple[int, str]],
            other: Callable[[str], list[dict] | None] | None = None) -> tuple[list[str], list[str]]:
    """Compares a manifest with the files of its release: (what is wrong, what else was noticed).

    Each file the manifest names must be a file of the release, at the release's address, with the
    manifest's size and SHA-256. The SHA-256 is the one GitHub computed when the file was uploaded
    (`digest`). For a file without one, the file is read from its address and hashed here.

    With `other` (a tag -> the files of that published release of `repo`, see published_assets), a
    carried continent's files may also be in another published release of the repository: the
    continents carried from the latest published manifest. Boundaries, world files, every file of
    any built continent (any continent with a file in `tag`), and all files of one region still come
    from one release.
    """
    problems: list[str] = []
    notes: list[str] = []
    by_name = {asset.get("name"): asset for asset in assets}
    named: set[str] = set()
    hashed = carried = 0
    continent_of: dict[str, str] = {}
    for region in manifest["regions"]:
        continent_of[region["id"]] = continent_of.get(region.get("parent"), region["id"])
    continent_tags: dict[str, set[str]] = {}
    region_releases: dict[str, tuple[str, set[str]]] = {}

    def check_entry(where: str, entry: dict, allow_other: bool, region_tags: set[str] | None = None) -> None:
        nonlocal hashed, carried
        name = manifests.file_name(entry["url"])
        found = manifests.release_of(entry["url"])
        if entry["url"] == manifests.release_url(repo, tag, name):
            named.add(name)
            if region_tags is not None:
                region_tags.add(tag)
            asset = by_name.get(name)
        elif (allow_other and other is not None and found is not None and found[0] == repo and found[1] != tag
              and entry["url"] == manifests.release_url(repo, found[1], name)):
            if region_tags is not None:
                region_tags.add(found[1])
            files = other(found[1])
            if files is None:
                problems.append(f"{where}: {entry['url']} is a file of release {found[1]}, which is not a published "
                                "release of the region packs")
                return
            asset = next((item for item in files if item.get("name") == name), None)
            carried += 1
        else:
            problems.append(f"{where}: {entry['url']} is not a file of release {tag} of {repo}")
            return
        if asset is None:
            problems.append(f"{where}: the release has no file {name}")
            return
        if asset.get("state") != "uploaded":
            problems.append(f"{where}: {name} is not fully uploaded (state {asset.get('state')})")
            return
        if asset.get("size") != entry["size"]:
            problems.append(f"{where}: {name} is {asset.get('size')} bytes in the release, {entry['size']} in the manifest")
            return
        stored = digest_sha256(asset)
        if stored is None:
            size, stored = hash_url(entry["url"])
            hashed += 1
            if size != entry["size"]:
                problems.append(f"{where}: {name} downloads as {size} bytes, {entry['size']} in the manifest")
                return
        if stored != entry["sha256"]:
            problems.append(f"{where}: {name} has SHA-256 {stored} in the release, {entry['sha256']} in the manifest")

    check_entry("boundaries", manifest["boundaries"], allow_other=False)
    for kind, entry in manifest["world"]["files"].items():
        check_entry(f"world {kind}", entry, allow_other=False)
    for region in manifest["regions"]:
        region_tags: set[str] = set()
        for kind, entry in region.get("files", {}).items():
            check_entry(f"{region['id']} {kind}", entry, allow_other=True, region_tags=region_tags)
        if len(region_tags) > 1:
            problems.append(f"{region['id']}: its files come from different releases ({', '.join(sorted(region_tags))})")
        if region_tags:
            continent = continent_of[region["id"]]
            continent_tags.setdefault(continent, set()).update(region_tags)
            region_releases[region["id"]] = (continent, region_tags)

    for continent, tags in continent_tags.items():
        if len(tags) <= 1:
            continue
        if tag in tags:
            for region_id, (owner, r_tags) in region_releases.items():
                if owner == continent and len(r_tags) == 1 and r_tags != {tag}:
                    problems.append(f"{region_id}: its files are in release {next(iter(r_tags))}, not {tag}")
        else:
            problems.append(f"{continent}: its regions come from different releases ({', '.join(sorted(tags))})")

    if hashed:
        notes.append(f"{hashed} files had no SHA-256 from GitHub and were downloaded and hashed")
    if carried:
        notes.append(f"{carried} files are in earlier published releases (other continents) and were compared there")
    extra = sorted(name for name in by_name
                   if name not in named and name not in (manifests.UNSIGNED_NAME, manifests.SIGNED_NAME))
    if extra:
        notes.append(f"{len(extra)} files of the release are not in the manifest: {', '.join(extra[:8])}"
                     + (" ..." if len(extra) > 8 else ""))
    return problems, notes


def totals(manifest: dict) -> dict:
    """Numbers for people: how many packs and files, their total size, the largest file."""
    files = manifests.files_of(manifest)
    largest_where, largest = max(files, key=lambda item: item[1]["size"])
    return {
        "regions": sum(1 for region in manifest["regions"] if "files" in region),
        "headings": sum(1 for region in manifest["regions"] if "files" not in region),
        "files": len(files),
        "bytes": sum(entry["size"] for _, entry in files),
        "largest": {"file": manifests.file_name(largest["url"]), "bytes": largest["size"], "where": largest_where},
    }


def describe(manifest: dict, builder: str, carried=None) -> str:
    """The release's text once its manifest is written; true before and after signing.

    carried: the continents taken over from the latest published manifest (carry.Carried), if any.
    """
    numbers = totals(manifest)
    tiles = manifest["sources"]["tiles"]
    others = {region["id"] for region in carried.regions} if carried else set()
    dates = sorted(region["data"][:10] for region in manifest["regions"] if "files" in region and region["id"] not in others)
    data = dates[0] if dates[0] == dates[-1] else f"{dates[0]} to {dates[-1]}"
    world = manifest["world"]["sources"]["tiles"]
    if tiles["schema"].startswith("openmaptiles@"):
        made = (f"- Map: built with {tiles['tool'].replace('@', ' ')} from each region's OpenStreetMap extract "
                f"(Geofabrik, data of {data}), {tiles['schema'].replace('@', ' ')} schema, zoom 0 to 14.\n")
        credit = ("Map data © OpenStreetMap contributors, Open Database License; extracts by Geofabrik. "
                  "Tile schema © OpenMapTiles, CC BY 4.0. Low zooms: Natural Earth (public domain). ")
    else:
        made = (f"- Map: VersaTiles `osm-vector` built {tiles['release']} from OpenStreetMap data of {data} "
                f"({tiles['schema']}), zoom 0 to 14.\n")
        cover = manifest["sources"].get("landcover")
        if cover:
            made += f"- Land cover: VersaTiles `landcover-vector` built {cover['release']} ({cover['schema']}), zoom 0 to 10.\n"
        credit = "Map data © OpenStreetMap contributors, Open Database License. "
    found = manifest["sources"].get("search")
    if found:
        made += (f"- Search: each region's places, addresses and place details from the same extract "
                 f"({found['schema'].replace('@', ' ')}, built with {found['tool'].replace('@', ' ')}).\n")
    tr = manifest["sources"].get("transit")
    if tr:
        made += (f"- Transit: each region's passenger transit lines and stops from the same extract "
                 f"({tr['schema'].replace('@', ' ')}, built with {tr['tool'].replace('@', ' ')}), zoom 6 to 14.\n")
    overture = manifest["sources"].get("overture")
    if overture:
        made += (f"- Overture places: unmatched Overture Maps places "
                 f"({overture['schema'].replace('@', ' ')}, release {overture.get('release', '?')}, "
                 f"built with {overture['tool'].replace('@', ' ')}).\n")
        credit += ("Overture places: Overture Maps Foundation (CDLA-Permissive-2.0), "
                   "Foursquare (Apache-2.0), AllThePlaces (CC0-1.0). ")
    return (
        "Region packs for Pubky Maps, built by this repository's `build` workflow.\n\n"
        f"- {numbers['regions']} regions, {numbers['files']} files, {numbers['bytes'] / 1e9:.2f} GB; "
        f"the largest is `{numbers['largest']['file']}` ({numbers['largest']['bytes'] / 1e6:.1f} MB).\n"
        + made +
        (f"- Also lists {', '.join(carried.continents)} as release {carried.tag}'s manifest does "
         f"({sum(1 for region in carried.regions if 'files' in region)} regions), each file in the release that holds "
         f"it ({', '.join(carried.releases)}).\n" if carried and carried.regions else "") +
        f"- World, zoom 0 to {manifest['world']['maxzoom']}: VersaTiles `osm-vector` and `landcover-vector` built "
        f"{world.get('release', '?')} ({world['schema']}).\n"
        f"- Region boundaries: Geofabrik's index of {manifest['sources']['boundaries']['release']}.\n\n"
        "`regions.unsigned.json` lists every file with its size and SHA-256. The app uses a build once it has "
        "`regions.json`, the same manifest signed.\n\n"
        + credit +
        "World map and land cover: VersaTiles, © OpenStreetMap contributors, ODbL; land cover © ESA WorldCover "
        "project 2021 / Contains modified Copernicus Sentinel data (2021) processed by ESA WorldCover consortium, "
        "CC BY 4.0.\n\n"
        f"Builder: {builder}\n"
    )
