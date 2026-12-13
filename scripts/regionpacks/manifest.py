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

from .cut import MAX_FILE_BYTES, TILE_SETS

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


class ManifestError(ValueError):
    """A manifest cannot be written from what the build made, or a file is not a signed manifest."""


def release_url(repo: str, tag: str, name: str) -> str:
    return f"https://github.com/{repo}/releases/download/{urllib.parse.quote(tag, safe='')}/{name}"


def file_entry(facts: dict, url: str) -> dict:
    return {"url": url, "size": facts["size"], "sha256": facts["sha256"]}


def merged_sources(facts_by_tile_set: dict[str, list[dict]], boundaries_date: str) -> dict:
    """The manifest's `sources`; packs cut from different planet builds are refused."""
    sources: dict[str, dict] = {}
    for tile_set in TILE_SETS:
        seen = {json.dumps(facts["source"], sort_keys=True) for facts in facts_by_tile_set.get(tile_set.name, [])}
        if not seen:
            raise ManifestError(f"no {tile_set.name} pack was built")
        if len(seen) > 1:
            raise ManifestError(
                f"the {tile_set.name} packs come from different planet builds ({' / '.join(sorted(seen))}): "
                "the planet file changed during the build. Run the build again."
            )
        source = json.loads(seen.pop())
        entry = {"release": source["release"]}
        if "data" in source:
            entry["data"] = source["data"]
        entry["schema"] = source["schema"]
        sources[tile_set.name] = entry
    sources["boundaries"] = {"release": boundaries_date}
    return sources


def build(listed: list, packs: dict[str, dict[str, dict]], world: dict[str, dict], world_max_zoom: int,
          boundaries: dict, boundaries_date: str, built: str, url_of) -> dict:
    """The manifest of one build.

    listed: every region in tree order (objects with id, name, parent, bbox);
    packs: region id -> tile set name -> the pack's facts; world: tile set name -> facts;
    boundaries: the boundaries file's facts; url_of: a file's name -> its address.
    """
    kinds = {tile_set.name: tile_set.kind for tile_set in TILE_SETS}
    by_tile_set: dict[str, list[dict]] = {name: [] for name in kinds}
    regions = []
    for region in listed:
        entry = {
            "id": region.id,
            "name": region.name,
            "parent": region.parent,
            "bbox": [round(value, 6) for value in region.bbox],
        }
        if region.id in packs:
            files = {}
            for name, kind in kinds.items():
                if name not in packs[region.id]:
                    raise ManifestError(f"{region.id} has no {name} pack")
                facts = packs[region.id][name]
                by_tile_set[name].append(facts)
                files[kind] = file_entry(facts, url_of(facts["name"]))
            entry["files"] = files
        regions.append(entry)
    unlisted = sorted(set(packs) - {region.id for region in listed})
    if unlisted:
        raise ManifestError(f"packs of regions the build did not plan: {', '.join(unlisted)}")
    world_files = {}
    for name, kind in kinds.items():
        if name not in world:
            raise ManifestError(f"the world has no {name} pack")
        by_tile_set[name].append(world[name])
        world_files[kind] = file_entry(world[name], url_of(world[name]["name"]))
    manifest = {
        "format": FORMAT,
        "type": TYPE,
        "built": built,
        "sources": merged_sources(by_tile_set, boundaries_date),
        "boundaries": file_entry(boundaries, url_of(boundaries["name"])),
        "world": {"maxzoom": world_max_zoom, "files": world_files},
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

    sources = manifest.get("sources")
    if not isinstance(sources, dict):
        problems.append("sources is missing")
    else:
        for tile_set in TILE_SETS:
            source = sources.get(tile_set.name)
            if not isinstance(source, dict):
                problems.append(f"sources has no {tile_set.name}")
                continue
            if not isinstance(source.get("release"), str) or not _DATE.fullmatch(source["release"]):
                problems.append(f"sources {tile_set.name}: release is not a date")
            if not isinstance(source.get("schema"), str) or not source["schema"]:
                problems.append(f"sources {tile_set.name}: schema is missing")
            if tile_set.data_time_key is not None and (
                    not isinstance(source.get("data"), str) or not _TIME.fullmatch(source["data"])):
                problems.append(f"sources {tile_set.name}: data is not a UTC time")
        edges = sources.get("boundaries")
        if not isinstance(edges, dict) or not isinstance(edges.get("release"), str) or not _DATE.fullmatch(edges["release"]):
            problems.append("sources boundaries: release is not a date")

    _check_file("boundaries", manifest.get("boundaries"), problems)

    world = manifest.get("world")
    if not isinstance(world, dict):
        problems.append("world is missing")
    else:
        zoom = world.get("maxzoom")
        if not isinstance(zoom, int) or isinstance(zoom, bool) or not 0 <= zoom <= 14:
            problems.append("world: maxzoom is not a zoom from 0 to 14")
        _check_files("world", world.get("files"), problems)

    regions = manifest.get("regions")
    if not isinstance(regions, list) or not regions:
        problems.append("regions is missing or empty")
        return problems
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
        seen[region_id] = region
    for region_id, region in seen.items():
        if "files" not in region and region_id not in has_parts:
            problems.append(f"{region_id}: has neither files nor parts")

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
