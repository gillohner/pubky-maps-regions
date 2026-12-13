"""Reads the header and the metadata of a PMTiles archive (version 3), to check a finished pack.

https://github.com/protomaps/PMTiles/blob/main/spec/v3/spec.md
"""
from __future__ import annotations

import gzip
import json
import struct
import zlib
from dataclasses import dataclass
from pathlib import Path

HEADER_BYTES = 127
COMPRESSIONS = {0: "unknown", 1: "none", 2: "gzip", 3: "brotli", 4: "zstd"}
TILE_TYPES = {0: "unknown", 1: "mvt", 2: "png", 3: "jpeg", 4: "webp", 5: "avif"}
# More than any tile set's metadata needs; a damaged length must not fill the memory.
MAX_METADATA_BYTES = 16 << 20


class PmtilesError(ValueError):
    """The file is not a PMTiles archive this pipeline can publish."""


@dataclass(frozen=True)
class Header:
    metadata_offset: int
    metadata_length: int
    data_end: int
    addressed_tiles: int
    tile_entries: int
    tile_contents: int
    clustered: bool
    internal_compression: str
    tile_compression: str
    tile_type: str
    min_zoom: int
    max_zoom: int
    bounds: tuple[float, float, float, float]


def parse_header(raw: bytes) -> Header:
    if len(raw) < HEADER_BYTES or raw[:7] != b"PMTiles":
        raise PmtilesError("not a PMTiles archive")
    if raw[7] != 3:
        raise PmtilesError(f"PMTiles version {raw[7]}, not 3")
    (root_offset, root_length, metadata_offset, metadata_length, leaves_offset, leaves_length, data_offset,
     data_length, addressed, entries, contents) = struct.unpack_from("<11Q", raw, 8)
    clustered, internal, tile, kind, min_zoom, max_zoom = struct.unpack_from("<6B", raw, 96)
    west, south, east, north = (value / 1e7 for value in struct.unpack_from("<4i", raw, 102))
    return Header(
        metadata_offset=metadata_offset,
        metadata_length=metadata_length,
        data_end=max(root_offset + root_length, metadata_offset + metadata_length,
                     leaves_offset + leaves_length, data_offset + data_length),
        addressed_tiles=addressed,
        tile_entries=entries,
        tile_contents=contents,
        clustered=clustered == 1,
        internal_compression=COMPRESSIONS.get(internal, f"unknown ({internal})"),
        tile_compression=COMPRESSIONS.get(tile, f"unknown ({tile})"),
        tile_type=TILE_TYPES.get(kind, f"unknown ({kind})"),
        min_zoom=min_zoom,
        max_zoom=max_zoom,
        bounds=(west, south, east, north),
    )


def read(path: Path) -> tuple[Header, dict]:
    """The archive's header and its JSON metadata."""
    path = Path(path)
    size = path.stat().st_size
    with path.open("rb") as file:
        header = parse_header(file.read(HEADER_BYTES))
        if header.data_end > size:
            raise PmtilesError(f"{path.name} is cut short: {size} bytes, its header says {header.data_end}")
        if header.metadata_length > MAX_METADATA_BYTES:
            raise PmtilesError(f"{path.name} has {header.metadata_length} bytes of metadata")
        file.seek(header.metadata_offset)
        raw = file.read(header.metadata_length)
    try:
        if header.internal_compression == "gzip":
            raw = gzip.decompress(raw)
        elif header.internal_compression != "none":
            raise PmtilesError(f"{path.name} has {header.internal_compression} directories, not gzip")
        metadata = json.loads(raw.decode("utf-8")) if raw else {}
    except (OSError, EOFError, zlib.error, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise PmtilesError(f"{path.name} has metadata that cannot be read: {error}") from error
    if not isinstance(metadata, dict):
        raise PmtilesError(f"{path.name} has metadata that is not an object")
    return header, metadata
