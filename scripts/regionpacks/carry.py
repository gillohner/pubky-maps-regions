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

from . import github, manifest as manifests

# A boundaries file unpacked: Europe's is 0.6 MB packed and 3 MB unpacked.
MAX_BOUNDARIES_BYTES = 256 << 20


class NoSignedManifestError(manifests.ManifestError):
    """The latest published release has no uploaded signed manifest yet."""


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


def latest_manifest(hub, fetch: Callable[[str], bytes], public_key: bytes | None = None) -> tuple[str, dict] | None:
    """(tag, manifest) of the latest published release, the one the app reads; None when there is
    no published latest release. Raises ManifestError when the latest release has no signed
    manifest, its downloaded file does not match the release, or (when `public_key` is given) its
    Ed25519 signature is invalid.
    """
    latest = hub.latest_release()
    if latest is None:
        return None
    latest_tag = latest.get("tag_name")
    if not isinstance(latest_tag, str) or not manifests.is_usable_tag(latest_tag):
        raise manifests.ManifestError(f"the latest release has an unusable tag: {latest_tag!r}")
    signed = [asset for asset in hub.assets(latest["id"]) if asset.get("name") == manifests.SIGNED_NAME]
    if not signed or signed[0].get("state") != "uploaded":
        # Carrying nothing here would drop every other continent from this and each later manifest.
        raise NoSignedManifestError(
            f"the latest release {latest_tag} has no {manifests.SIGNED_NAME}: publish only signed builds, "
            "or start this build with carry none")
    asset = signed[0]
    url = asset.get("browser_download_url")
    repo = getattr(hub, "repo", None)
    found = manifests.release_of(url) if isinstance(url, str) else None
    if (not isinstance(url, str) or found is None or found[1] != latest_tag
            or (repo and url != manifests.release_url(repo, latest_tag, manifests.SIGNED_NAME))):
        raise manifests.ManifestError(f"{manifests.SIGNED_NAME} of release {latest_tag} is not at that release's address")
    raw = fetch(url)
    if len(raw) != asset.get("size"):
        raise manifests.ManifestError(
            f"{manifests.SIGNED_NAME} of release {latest_tag} downloaded as {len(raw)} bytes, "
            f"the release says {asset.get('size')}")
    stored = github.digest_sha256(asset)
    if stored is not None and stored != hashlib.sha256(raw).hexdigest():
        raise manifests.ManifestError(
            f"{manifests.SIGNED_NAME} of release {latest_tag} is not the file the release holds (SHA-256 differs)")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as error:
        raise manifests.ManifestError(f"{manifests.SIGNED_NAME} of release {latest_tag} is not UTF-8: {error}") from error
    document, signature = manifests.open_envelope(text)
    if public_key is not None:
        try:
            manifests.verify_signature(document, signature, public_key)
        except manifests.ManifestError as error:
            raise manifests.ManifestError(
                f"the latest release {latest_tag}'s {manifests.SIGNED_NAME} cannot be trusted: {error}"
            ) from None
    return latest_tag, manifests.parse(document)


def _continents(regions: list[dict]) -> dict[str, str]:
    """Each region's continent: region id -> the id of its region without a parent."""
    found: dict[str, str] = {}
    for region in regions:
        found[region["id"]] = found.get(region.get("parent"), region["id"])
    return found


def _cut_continents(regions: list[dict], tag: str) -> set[str]:
    mine = _continents(regions)
    return {
        mine[region["id"]]
        for region in regions
        if any(manifests.release_tag(entry["url"]) == tag for entry in region.get("files", {}).values())
    }


def has_carried_regions(document: dict, tag: str) -> bool:
    """Whether `document` lists any region outside continents cut by `tag`, or any file outside `tag`."""
    mine = _continents(document["regions"])
    cut = _cut_continents(document["regions"], tag)
    for region in document["regions"]:
        if mine[region["id"]] not in cut:
            return True
        if any(manifests.release_tag(entry["url"]) != tag for entry in region.get("files", {}).values()):
            return True
    return False


def check_carried(document: dict, tag: str, latest: tuple[str, dict] | None) -> list[str]:
    """Checks that every carried region and its carried-only sources match `latest`, and no cut
    continent mixes in files from another release."""
    problems: list[str] = []
    mine = _continents(document["regions"])
    cut = _cut_continents(document["regions"], tag)
    cut_kinds: set[str] = set()
    carried_regions: list[dict] = []
    for region in document["regions"]:
        if mine[region["id"]] in cut:
            for kind, entry in region.get("files", {}).items():
                cut_kinds.add(kind)
                if manifests.release_tag(entry["url"]) != tag:
                    problems.append(f"{region['id']} {kind}: a region of the built continent has a file in another release")
        else:
            carried_regions.append(region)
    if not carried_regions:
        return problems
    if latest is None:
        problems.append("the manifest carries regions from earlier releases, but there is no latest signed manifest")
        return problems
    latest_tag, old = latest
    old_by_id = {region["id"]: region for region in old["regions"]}
    carried_kinds: set[str] = set()
    for region in carried_regions:
        if old_by_id.get(region["id"]) != region:
            problems.append(f"{region['id']}: does not match the signed manifest of release {latest_tag}")
        carried_kinds.update(region.get("files", {}))
    for kind in sorted(carried_kinds):
        old_source = old.get("sources", {}).get(kind)
        new_source = document.get("sources", {}).get(kind)
        if kind not in cut_kinds:
            if new_source != old_source:
                problems.append(f"sources {kind}: does not match the signed manifest of release {latest_tag}")
        elif (not isinstance(old_source, dict) or not isinstance(new_source, dict)
              or new_source.get("schema") != old_source.get("schema")):
            problems.append(f"sources {kind}: schema does not match the signed manifest of release {latest_tag}")
    return problems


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


def boundaries(latest: dict, carried: Carried, repo: str, fetch: Callable[[str], bytes]) -> list[dict]:
    """The carried regions' polygons from the latest manifest's boundaries file, checked against it."""
    if not carried.regions:
        return []
    entry = latest["boundaries"]
    name = manifests.file_name(entry["url"])
    if not carried.tag or not manifests.is_usable_tag(carried.tag) or entry["url"] != manifests.release_url(repo, carried.tag, name):
        raise manifests.ManifestError(
            f"the boundaries file of release {carried.tag} is not a file of that release of {repo}")
    data = fetch(entry["url"])
    if len(data) != entry["size"] or hashlib.sha256(data).hexdigest() != entry["sha256"]:
        raise manifests.ManifestError(
            f"{name} of release {carried.tag} is not the file its manifest names")
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as packed:
            raw = packed.read(MAX_BOUNDARIES_BYTES + 1)
        if len(raw) > MAX_BOUNDARIES_BYTES:
            raise ValueError("too large")
        parsed = json.loads(raw.decode("utf-8"))
        if not isinstance(parsed, dict) or parsed.get("type") != "FeatureCollection":
            raise ValueError("not a GeoJSON FeatureCollection")
        features = parsed.get("features")
        if not isinstance(features, list):
            raise ValueError("features is not a list")
    except (OSError, EOFError, ValueError, KeyError, TypeError) as error:
        raise manifests.ManifestError(f"the boundaries file of release {carried.tag} cannot be read: {error}") from error
    wanted = {region["id"] for region in carried.regions}
    kept: list[dict] = []
    seen: set[str] = set()
    for feature in features:
        if not isinstance(feature, dict):
            continue
        feature_id = feature.get("id")
        if not isinstance(feature_id, str) or feature_id not in wanted:
            continue
        if feature_id in seen:
            raise manifests.ManifestError(f"the boundaries file of release {carried.tag} lists {feature_id} twice")
        geometry = feature.get("geometry")
        if (feature.get("type") != "Feature" or not isinstance(geometry, dict)
                or geometry.get("type") not in ("Polygon", "MultiPolygon")
                or not isinstance(geometry.get("coordinates"), list)):
            raise manifests.ManifestError(
                f"the boundaries file of release {carried.tag} has an invalid polygon for {feature_id}")
        seen.add(feature_id)
        kept.append(feature)
    missing = sorted(wanted - seen)
    if missing:
        raise manifests.ManifestError(
            f"the boundaries file of release {carried.tag} has no polygon of {', '.join(missing[:10])}")
    return kept
