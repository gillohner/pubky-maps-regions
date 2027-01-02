"""The other continents of the manifest the app reads, carried into the build of one continent.

The app reads one manifest: `regions.json` of the latest published release. A build cuts one
continent. So that this manifest lists every continent built so far, a full build copies the other
continents from the latest published manifest: their regions as they are there, with each file at
its address in the release that holds it, and their polygons into the build's boundaries file. A
continent the build cuts itself replaces the one of the latest manifest.

docs/pipeline.md#several-continents says how to add a continent and what must then stay.
"""
from __future__ import annotations

import gzip
import hashlib
import io
import json
from dataclasses import dataclass, field
from typing import Callable

from . import manifest as manifests

# A boundaries file unpacked: Europe's is 0.6 MB packed and 3 MB unpacked.
MAX_BOUNDARIES_BYTES = 256 << 20


@dataclass
class Carried:
    """What a build takes over from the latest published manifest."""

    # The tag of the release whose manifest the regions come from; None when there is none.
    tag: str | None = None
    # The carried regions, each parent before its parts, as the latest manifest has them.
    regions: list[dict] = field(default_factory=list)
    # `sources` of the kinds of file only the carried regions have.
    sources: dict[str, dict] = field(default_factory=dict)
    # The carried regions' polygons, as the latest boundaries file has them.
    features: list[dict] = field(default_factory=list)

    @property
    def continents(self) -> list[str]:
        return [region["name"] for region in self.regions if region.get("parent") is None]

    @property
    def releases(self) -> list[str]:
        """The tags of the releases the carried files are in, oldest first."""
        tags = {manifests.release_tag(entry["url"]) for region in self.regions for entry in region.get("files", {}).values()}
        return sorted(tag for tag in tags if tag)


def latest_manifest(hub, fetch: Callable[[str], bytes]) -> tuple[str, dict] | None:
    """(tag, manifest) of the latest published release, the one the app reads; None when there is
    none or it holds no signed manifest."""
    latest = hub.latest_release()
    if latest is None:
        return None
    signed = [asset for asset in hub.assets(latest["id"]) if asset.get("name") == manifests.SIGNED_NAME]
    if not signed or signed[0].get("state") != "uploaded":
        # Carrying nothing here would drop every other continent from this and each later manifest.
        raise manifests.ManifestError(
            f"the latest release {latest.get('tag_name')} has no {manifests.SIGNED_NAME}: publish only signed builds, "
            "or start this build with carry none")
    document, _ = manifests.open_envelope(fetch(signed[0]["browser_download_url"]).decode("utf-8"))
    return latest["tag_name"], manifests.parse(document)


def _continents(regions: list[dict]) -> dict[str, str]:
    """Each region's continent: region id -> the id of its region without a parent."""
    found: dict[str, str] = {}
    for region in regions:
        found[region["id"]] = found.get(region.get("parent"), region["id"])
    return found


def dropped(document: dict, tag: str, latest: tuple[str, dict] | None) -> list[str]:
    """What publishing the manifest of release `tag` would hide or take back of the latest published
    manifest: each continent the build did not cut whose regions it does not list as the latest does.

    A build carries what was latest when it finished. Published after another continent's build, it
    would hide that continent from every phone; this is checked again before signing.
    """
    if latest is None or latest[0] == tag:
        return []
    latest_tag, old = latest
    mine = _continents(document["regions"])
    cut = {mine[region["id"]] for region in document["regions"]
           if any(manifests.release_tag(entry["url"]) == tag for entry in region.get("files", {}).values())}
    listed = {region["id"]: region for region in document["regions"]}
    theirs = _continents(old["regions"])
    names = {region["id"]: region["name"] for region in old["regions"] if region.get("parent") is None}
    lost = sorted({theirs[region["id"]] for region in old["regions"]
                   if theirs[region["id"]] not in cut and listed.get(region["id"]) != region})
    return [f"{names[continent]} of release {latest_tag}, the latest, is not in this manifest as it is there"
            for continent in lost]


def select(latest: dict, tag: str, root: str, built_ids: set[str], sources: dict[str, dict]) -> Carried:
    """The regions of `latest` under other continents than `root`, checked against the build.

    built_ids: every region the build lists; sources: the build's `sources` by kind of file.
    """
    taken: set[str] = set()
    regions = []
    for region in latest["regions"]:
        parent = region.get("parent")
        if (parent is None and region["id"] != root) or parent in taken:
            taken.add(region["id"])
            regions.append(region)
    carried = Carried(tag=tag, regions=regions)
    if not regions:
        return carried
    continent_of = {}
    for region in regions:
        continent_of[region["id"]] = continent_of.get(region.get("parent"), region["name"])
    twice = sorted(taken & built_ids)
    if twice:
        raise manifests.ManifestError(
            f"{', '.join(twice[:10])} would be listed twice: the build has them and so has "
            f"{continent_of[twice[0]]} of release {tag}")
    kinds = sorted({kind for region in regions for kind in region.get("files", {})})
    for kind in kinds:
        old = latest["sources"].get(kind, {})
        if kind not in sources:
            carried.sources[kind] = old
        elif old.get("schema") != sources[kind].get("schema"):
            continents = sorted({continent_of[region["id"]] for region in regions if kind in region.get("files", {})})
            raise manifests.ManifestError(
                f"the {kind} files of {', '.join(continents)} in release {tag} are {old.get('schema')}, this build's "
                f"{sources[kind].get('schema')}. The app reads one schema per kind of file, so the manifest cannot "
                f"list both: build {', '.join(continents)} again first, or run this build with carry none")
    return carried


def boundaries(latest: dict, carried: Carried, fetch: Callable[[str], bytes]) -> list[dict]:
    """The carried regions' polygons from the latest manifest's boundaries file, checked against it."""
    if not carried.regions:
        return []
    entry = latest["boundaries"]
    data = fetch(entry["url"])
    if len(data) != entry["size"] or hashlib.sha256(data).hexdigest() != entry["sha256"]:
        raise manifests.ManifestError(
            f"{manifests.file_name(entry['url'])} of release {carried.tag} is not the file its manifest names")
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as packed:
            raw = packed.read(MAX_BOUNDARIES_BYTES + 1)
        if len(raw) > MAX_BOUNDARIES_BYTES:
            raise ValueError("too large")
        features = json.loads(raw.decode("utf-8"))["features"]
    except (OSError, EOFError, ValueError, KeyError, TypeError) as error:
        raise manifests.ManifestError(f"the boundaries file of release {carried.tag} cannot be read: {error}") from error
    wanted = {region["id"] for region in carried.regions}
    kept = [feature for feature in features if isinstance(feature, dict) and feature.get("id") in wanted]
    missing = sorted(wanted - {feature["id"] for feature in kept})
    if missing:
        raise manifests.ManifestError(
            f"the boundaries file of release {carried.tag} has no polygon of {', '.join(missing[:10])}")
    return kept
