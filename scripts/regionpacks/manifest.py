"""The manifest of region packs: how it is written, checked and wrapped for signing.

docs/manifest.md describes the format. The manifest is one JSON document. Signed, it travels as a
string inside an outer object, next to an Ed25519 signature over that string's exact UTF-8 bytes:

    {"manifest": "{\\"format\\":1,\\"type\\":\\"pubky-maps-regions\\",...}", "signature": "<base64>"}
"""
from __future__ import annotations

import base64
import binascii
import json
import re
import urllib.parse

from .cut import MAX_FILE_BYTES
from .geofabrik import ID as REGION_ID

FORMAT = 1
TYPE = "pubky-maps-regions"
UNSIGNED_NAME = "regions.unsigned.json"
SIGNED_NAME = "regions.json"
# The kinds of file this format knows; a manifest may name others, which are checked like these.
REQUIRED_KIND = "tiles"
# The names of format 1's top level. A build writes exactly these, and only these are signed.
TOP_LEVEL = ("format", "type", "built", "sources", "boundaries", "world", "regions")
# The names of the app's update feed, which is signed with the same key and also has "format": 1.
# A reader of feeds ignores names it does not know, so a manifest that carried these could be handed
# to the app as an update feed. No manifest may have them.
RESERVED = ("feed", "app", "channel", "versionCode", "versionName", "minSdk", "apk", "published")

_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
RELEASE_TAG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")


class ManifestError(ValueError):
    """A manifest cannot be written from what the build made, or a file is not a signed manifest."""


def is_usable_tag(tag: str) -> bool:
    return bool(RELEASE_TAG.fullmatch(tag)) and tag != "latest"


def release_url(repo: str, tag: str, name: str) -> str:
    return f"https://github.com/{repo}/releases/download/{urllib.parse.quote(tag, safe='')}/{name}"


def release_of(url: str) -> tuple[str, str] | None:
    """(owner/name, tag) of a GitHub release file's address; None for any other address."""
    parts = urllib.parse.urlsplit(url)
    path = parts.path.split("/")
    if (parts.scheme != "https" or parts.netloc != "github.com" or parts.query or parts.fragment or len(path) != 7
            or path[0] != "" or path[3:5] != ["releases", "download"] or not all(path[1:])):
        return None
    tag = urllib.parse.unquote(path[5])
    if not is_usable_tag(tag):
        return None
    return f"{path[1]}/{path[2]}", tag


def release_tag(url: str) -> str | None:
    """The tag of the release a file's address is in; None when it is not a GitHub release file."""
    found = release_of(url)
    return found[1] if found else None


def file_entry(facts: dict, url: str) -> dict:
    return {"url": url, "size": facts["size"], "sha256": facts["sha256"]}


def merged_source(kind: str, facts: list[dict], where: str) -> dict:
    """What `sources` says of one kind of file; packs from different builds of a source are refused."""
    seen = {json.dumps(item["source"], sort_keys=True) for item in facts}
    if len(seen) > 1:
        raise ManifestError(
            f"the {kind} files of {where} come from different builds of their source ({' / '.join(sorted(seen))}): "
            "a source changed during the build. Run the build again."
        )
    return json.loads(seen.pop())


def build(listed: list, packs: dict[str, dict[str, dict]], world: dict[str, dict], world_max_zoom: int,
          boundaries: dict, boundaries_date: str, built: str, url_of,
          extracts: dict[str, dict] | None = None, inputs: dict | None = None, carried=None) -> dict:
    """The manifest of one build.

    listed: every region in tree order (objects with id, name, parent, bbox);
    packs: region id -> the name of what made it ("openmaptiles", "osm-vector", ...) -> the pack's
    facts (kind, size, sha256, source, data); world: the same for the world;
    boundaries: the boundaries file's facts; url_of: a file's name -> its address;
    extracts: region id -> size and SHA-256 of the OpenStreetMap extract it was built from;
    inputs: what else the tiles were built from, for `sources`;
    carried: the other continents taken over from the latest published manifest (carry.Carried),
    listed after the build's own regions.
    """
    unlisted = sorted(set(packs) - {region.id for region in listed})
    if unlisted:
        raise ManifestError(f"packs of regions the build did not plan: {', '.join(unlisted)}")
    names = sorted({name for made in packs.values() for name in made})
    by_kind: dict[str, list[dict]] = {}
    regions = []
    for region in listed:
        entry = {
            "id": region.id,
            "name": region.name,
            "parent": region.parent,
            "bbox": [round(value, 6) for value in region.bbox],
        }
        if region.id in packs:
            missing = [name for name in names if name not in packs[region.id]]
            if missing:
                raise ManifestError(f"{region.id} has no {', '.join(missing)} pack")
            files = {}
            for name in names:
                facts = packs[region.id][name]
                by_kind.setdefault(facts["kind"], []).append(facts)
                files[facts["kind"]] = file_entry(facts, url_of(facts["name"]))
            data = next((facts["data"] for facts in packs[region.id].values() if facts["kind"] == "tiles"), None)
            if data is None:
                raise ManifestError(f"{region.id}: its tiles do not say how old their OpenStreetMap data is")
            entry["data"] = data
            if extracts is not None:
                if region.id not in extracts:
                    raise ManifestError(f"{region.id}: the build does not say which extract it was built from")
                entry["extract"] = {"size": extracts[region.id]["size"], "sha256": extracts[region.id]["sha256"]}
            entry["files"] = files
        regions.append(entry)
    sources = {kind: merged_source(kind, facts, "the regions") for kind, facts in by_kind.items()}
    if inputs:
        sources["tiles"]["inputs"] = inputs
    if carried is not None:
        regions += carried.regions
        for kind, source in carried.sources.items():
            sources.setdefault(kind, source)
    sources["boundaries"] = {"release": boundaries_date}
    world_sources, world_files = {}, {}
    for facts in world.values():
        source = dict(facts["source"])
        if facts.get("data"):
            source["data"] = facts["data"]
        world_sources[facts["kind"]] = source
        world_files[facts["kind"]] = file_entry(facts, url_of(facts["name"]))
    manifest = {
        "format": FORMAT,
        "type": TYPE,
        "built": built,
        "sources": sources,
        "boundaries": file_entry(boundaries, url_of(boundaries["name"])),
        "world": {"maxzoom": world_max_zoom, "sources": world_sources, "files": world_files},
        "regions": regions,
    }
    problems = validate(manifest)
    if problems:
        raise ManifestError("the build's manifest is not valid: " + "; ".join(problems[:10]))
    return manifest


def serialize(manifest: dict) -> str:
    """The manifest as the one-line document that is signed."""
    return json.dumps(manifest, separators=(",", ":"), ensure_ascii=False)


def file_name(url: str) -> str:
    """A file's name: the end of its address. A mirror serves the file under this name."""
    return urllib.parse.unquote(urllib.parse.urlsplit(url).path.rsplit("/", 1)[-1])


def files_of(manifest: dict) -> list[tuple[str, dict]]:
    """Every file the manifest names, with where it is named ("switzerland tiles")."""
    found = [("boundaries", manifest["boundaries"])]
    found += [(f"world {kind}", entry) for kind, entry in manifest["world"]["files"].items()]
    for region in manifest["regions"]:
        found += [(f"{region['id']} {kind}", entry) for kind, entry in region.get("files", {}).items()]
    return found


def _check_file(where: str, entry, problems: list[str]) -> None:
    if not isinstance(entry, dict):
        problems.append(f"{where}: not an object with url, size and sha256")
        return
    url, size, sha256 = entry.get("url"), entry.get("size"), entry.get("sha256")
    if not isinstance(url, str) or not url.startswith("https://") or not _NAME.fullmatch(file_name(url)):
        problems.append(f"{where}: url is not an https address that ends in a file name")
    if not isinstance(size, int) or isinstance(size, bool) or not 0 < size < MAX_FILE_BYTES:
        problems.append(f"{where}: size is not a number of bytes over 0 and under 2 GiB")
    if not isinstance(sha256, str) or not _SHA256.fullmatch(sha256):
        problems.append(f"{where}: sha256 is not 64 lower-case hex digits")


def _check_files(where: str, files, problems: list[str]) -> None:
    if not isinstance(files, dict) or REQUIRED_KIND not in files:
        problems.append(f"{where}: files has no {REQUIRED_KIND!r}")
        return
    for kind, entry in files.items():
        _check_file(f"{where} {kind}", entry, problems)


def _check_source(where: str, source, problems: list[str]) -> None:
    """A kind of file's source: the schema its tiles are in, the tool that made them, maybe a release."""
    if not isinstance(source, dict):
        problems.append(f"{where}: missing")
        return
    for name in ("schema", "tool"):
        if not isinstance(source.get(name), str) or not source[name]:
            problems.append(f"{where}: {name} is missing")
    if "release" in source and (not isinstance(source["release"], str) or not _DATE.fullmatch(source["release"])):
        problems.append(f"{where}: release is not a date")
    if "data" in source and (not isinstance(source["data"], str) or not _TIME.fullmatch(source["data"])):
        problems.append(f"{where}: data is not a UTC time")


def _is_number(value) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def validate(manifest) -> list[str]:
    """What is wrong with a manifest of format 1; nothing when an app can use it.

    Names this format does not know are left alone: a later pipeline may add some.
    """
    problems: list[str] = []
    if not isinstance(manifest, dict):
        return ["the manifest is not a JSON object"]
    if type(manifest.get("format")) is not int or manifest["format"] != FORMAT:
        problems.append(f"format is {manifest.get('format')!r}, not {FORMAT}")
    for name in RESERVED:
        if name in manifest:
            problems.append(f"{name!r} is a name of the app's update feed and must not be in a manifest")
    if manifest.get("type") != TYPE:
        problems.append(f"type is {manifest.get('type')!r}, not {TYPE!r}")
    if not isinstance(manifest.get("built"), str) or not _TIME.fullmatch(manifest["built"]):
        problems.append("built is not a UTC time like 2026-12-13T04:10:00Z")

    _check_file("boundaries", manifest.get("boundaries"), problems)

    regions = manifest.get("regions")
    used: set[str] = set()
    if not isinstance(regions, list) or not regions:
        problems.append("regions is missing or empty")
        regions = []
    seen: dict[str, dict] = {}
    has_parts: set[str] = set()
    for position, region in enumerate(regions):
        if not isinstance(region, dict) or not isinstance(region.get("id"), str) or not region["id"]:
            problems.append(f"regions[{position}]: no id")
            continue
        region_id = region["id"]
        if region_id in seen:
            problems.append(f"{region_id}: listed twice")
            continue
        if not REGION_ID.fullmatch(region_id):
            problems.append(f"{region_id!r}: not an id like Geofabrik's (switzerland, us/california)")
        if not isinstance(region.get("name"), str) or not region["name"].strip():
            problems.append(f"{region_id}: no name")
        parent = region.get("parent")
        if parent is not None:
            if not isinstance(parent, str) or parent not in seen:
                problems.append(f"{region_id}: its parent {parent!r} is not listed before it")
            else:
                has_parts.add(parent)
                if "files" in seen[parent]:
                    problems.append(f"{region_id}: its parent {parent} has files, so it cannot have parts")
        bbox = region.get("bbox")
        if (not isinstance(bbox, list) or len(bbox) != 4 or not all(_is_number(value) for value in bbox)
                or not (-180 <= bbox[0] < bbox[2] <= 180 and -90 <= bbox[1] < bbox[3] <= 90)):
            problems.append(f"{region_id}: bbox is not west, south, east, north in degrees")
        if "files" in region:
            _check_files(region_id, region["files"], problems)
            if isinstance(region["files"], dict):
                used.update(region["files"])
            if not isinstance(region.get("data"), str) or not _TIME.fullmatch(region["data"]):
                problems.append(f"{region_id}: data is not the UTC time of its OpenStreetMap data")
            extract = region.get("extract")
            if extract is not None and (
                    not isinstance(extract, dict) or not isinstance(extract.get("size"), int)
                    or isinstance(extract.get("size"), bool) or extract["size"] <= 0
                    or not isinstance(extract.get("sha256"), str) or not _SHA256.fullmatch(extract["sha256"])):
                problems.append(f"{region_id}: extract is not a size and a SHA-256")
        seen[region_id] = region
    for region_id, region in seen.items():
        if "files" not in region and region_id not in has_parts:
            problems.append(f"{region_id}: has neither files nor parts")

    sources = manifest.get("sources")
    if not isinstance(sources, dict):
        problems.append("sources is missing")
    else:
        for kind in sorted(used):
            _check_source(f"sources {kind}", sources.get(kind), problems)
        edges = sources.get("boundaries")
        if not isinstance(edges, dict) or not isinstance(edges.get("release"), str) or not _DATE.fullmatch(edges["release"]):
            problems.append("sources boundaries: release is not a date")

    world = manifest.get("world")
    if not isinstance(world, dict):
        problems.append("world is missing")
    else:
        zoom = world.get("maxzoom")
        if not isinstance(zoom, int) or isinstance(zoom, bool) or not 0 <= zoom <= 14:
            problems.append("world: maxzoom is not a zoom from 0 to 14")
        _check_files("world", world.get("files"), problems)
        world_sources = world.get("sources")
        if not isinstance(world_sources, dict):
            problems.append("world: sources is missing")
        elif isinstance(world.get("files"), dict):
            for kind in sorted(world["files"]):
                _check_source(f"world sources {kind}", world_sources.get(kind), problems)

    if not problems:
        names: dict[str, str] = {}
        for where, entry in files_of(manifest):
            name = file_name(entry["url"])
            if name in (UNSIGNED_NAME, SIGNED_NAME):
                problems.append(f"{where}: a file cannot be named {name}")
            if name in names:
                problems.append(f"{where}: its file name {name} is also the one of {names[name]}")
            names[name] = where
    return problems


def unsignable(manifest: dict) -> list[str]:
    """Why a valid manifest must still not be signed: it has top-level names a build does not write.

    A reader accepts names it does not know. The signing key is also the app's update key, so it
    signs only documents whose every top-level name is one of this format.
    """
    return [f"{name!r} is not a top-level name of a manifest of format {FORMAT}"
            for name in manifest if name not in TOP_LEVEL]


def parse(document: str) -> dict:
    """The manifest in a document, checked."""
    try:
        manifest = json.loads(document)
    except json.JSONDecodeError as error:
        raise ManifestError(f"the manifest is not JSON: {error}") from error
    problems = validate(manifest)
    if problems:
        shown = "\n  ".join(problems[:20])
        more = f"\n  and {len(problems) - 20} more" if len(problems) > 20 else ""
        raise ManifestError(f"the manifest is not valid:\n  {shown}{more}")
    return manifest


def envelope(document: str, signature: bytes) -> str:
    """The signed file: the manifest as a string and the signature over its UTF-8 bytes."""
    return json.dumps({"manifest": document, "signature": base64.b64encode(signature).decode()},
                      indent=2, ensure_ascii=False) + "\n"


def open_envelope(text: str) -> tuple[str, bytes]:
    """(the manifest document, the signature) of a signed file; the signature is not checked here."""
    try:
        outer = json.loads(text)
    except json.JSONDecodeError as error:
        raise ManifestError(f"not a signed manifest: not JSON ({error})") from error
    if not isinstance(outer, dict) or not isinstance(outer.get("manifest"), str) or not isinstance(outer.get("signature"), str):
        raise ManifestError('not a signed manifest: it needs "manifest" and "signature", both strings')
    try:
        signature = base64.b64decode(outer["signature"], validate=True)
    except (binascii.Error, ValueError) as error:
        raise ManifestError("not a signed manifest: the signature is not base64") from error
    if len(signature) != 64:
        raise ManifestError("not a signed manifest: an Ed25519 signature is 64 bytes")
    return outer["manifest"], signature


def public_key_bytes(text: str) -> bytes:
    """The 32 bytes of an Ed25519 public key written as base64 (the app's release/update-feed-key.pub)."""
    try:
        key = base64.b64decode(text.strip(), validate=True)
    except (binascii.Error, ValueError) as error:
        raise ManifestError("the public key is not base64") from error
    if len(key) != 32:
        raise ManifestError("the public key is not 32 bytes")
    return key


def verify_signature(document: str, signature: bytes, public_key: bytes) -> None:
    """Raises ManifestError unless `signature` is `public_key`'s Ed25519 signature over `document`."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    try:
        Ed25519PublicKey.from_public_bytes(public_key).verify(signature, document.encode("utf-8"))
    except (InvalidSignature, ValueError):
        raise ManifestError("the signature is not valid for this manifest and this public key") from None
