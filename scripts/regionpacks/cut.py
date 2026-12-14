"""What every pack must be, and the VersaTiles builder.

Every pack, whichever builder made it, is checked here (`check_pack`: PMTiles 3, gzip, vector
tiles, its zooms, under 2 GiB) and hashed.

The VersaTiles builder (the fallback; Planetiler, planetiler.py, is the default) cuts the tiles of
one tile set that touch a region's polygon out of VersaTiles' planet files:

1. `versatiles convert --bbox` reads the polygon's bounding box out of the planet file over HTTP
   range requests and writes it as PMTiles with gzip tiles. The planet file is never downloaded.
2. `pmtiles extract --region` keeps the tiles that touch the polygon. They stay whole, so a tile
   that two neighbouring packs hold is the same in both.

The world pack (zoom 0 to 6) is always cut this way, whichever builder made the regions.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import pmtiles
from .tools import PINNED, ToolError, run, sha256_of

# A file of a GitHub release must be under 2 GiB.
MAX_FILE_BYTES = 2 * 1024 ** 3
# One cut may take this long; a job has six hours.
CUT_TIMEOUT_SECONDS = 4 * 3600


@dataclass(frozen=True)
class TileSet:
    """One of VersaTiles' planet files, and the packs cut from it."""

    name: str  # VersaTiles' name, part of the file name
    kind: str  # the name of the file in the manifest's `files`
    max_zoom: int
    build_time_key: str  # the metadata name that says when the planet file was built
    data_time_key: str | None  # and of which date its OpenStreetMap data is

    def url(self, base: str) -> str:
        return f"{base.rstrip('/')}/{self.name}/{self.name}.versatiles"

    def describe(self, metadata: dict) -> tuple[dict, str | None]:
        """(what the manifest's `sources` says of a pack's tiles, the time of its OpenStreetMap data)."""
        built = metadata.get(self.build_time_key)
        schema = metadata.get("tile_schema")
        if not isinstance(built, str) or len(built) < 10 or not isinstance(schema, str) or not schema:
            raise PackError(f"the {self.name} pack does not say which planet build or schema it holds")
        data = None
        if self.data_time_key is not None:
            data = metadata.get(self.data_time_key)
            if not isinstance(data, str) or not data:
                raise PackError(f"the {self.name} pack does not say how old its OpenStreetMap data is")
        tool = f"versatiles@{PINNED['versatiles']['version']}"
        return {"schema": schema, "tool": tool, "release": built[:10]}, data


PLANET_BASE = "https://download.versatiles.org"
TILE_SETS = (
    TileSet("osm-vector", "tiles", 14, "planetiler:buildtime", "planetiler:osm:osmosisreplicationtime"),
    TileSet("landcover-vector", "landcover", 10, "landcover:buildtime", None),
)
WORLD_MAX_ZOOM = 6


sleep = time.sleep  # the pause between two tries; a name of its own so tests can replace it


class PackError(RuntimeError):
    """A pack could not be cut or must not be published."""


def file_stem(region_id: str) -> str:
    """A region's id as the start of its file names: "us/california" is "us-california"."""
    return region_id.replace("/", "-")


def pack_name(region_id: str, output) -> str:
    return f"{file_stem(region_id)}.{output.name}.pmtiles"


def check_size(path: Path, limit: int = MAX_FILE_BYTES) -> int:
    """The file's size, refused when a release cannot take it."""
    size = Path(path).stat().st_size
    if size >= limit:
        raise PackError(
            f"{Path(path).name} is {size} bytes ({size / 1024 ** 3:.2f} GiB): a release file must be "
            f"under {limit} bytes ({limit / 1024 ** 3:.0f} GiB). Split the region into its parts."
        )
    if size == 0:
        raise PackError(f"{Path(path).name} is empty")
    return size


def check_pack(path: Path, output, max_zoom: int | None = None) -> dict:
    """The facts of a finished pack; anything the app could not read or a release not take is refused.

    `output` is what made it: a TileSet here, or planetiler.OPENMAPTILES. Its `describe` reads what
    the manifest says of the pack from the pack's metadata.
    """
    max_zoom = output.max_zoom if max_zoom is None else max_zoom
    try:
        header, metadata = pmtiles.read(path)
    except (pmtiles.PmtilesError, OSError) as error:
        raise PackError(str(error)) from error
    name = Path(path).name
    if header.tile_compression != "gzip" or header.internal_compression != "gzip":
        raise PackError(f"{name} is not gzip: tiles {header.tile_compression}, directories {header.internal_compression}")
    if header.tile_type != "mvt":
        raise PackError(f"{name} holds {header.tile_type} tiles, not vector tiles")
    if not header.clustered:
        raise PackError(f"{name} is not clustered")
    if header.min_zoom != 0 or header.max_zoom != max_zoom:
        raise PackError(f"{name} has zoom {header.min_zoom} to {header.max_zoom}, not 0 to {max_zoom}")
    if header.addressed_tiles == 0:
        raise PackError(f"{name} has no tiles")
    size = check_size(path)
    source, data = output.describe(metadata)
    return {
        "name": name,
        "kind": output.kind,
        "size": size,
        "sha256": sha256_of(path),
        "tiles": header.addressed_tiles,
        "source": source,
        "data": data,
    }


def with_retries(action: Callable[[], None], what: str, tries: int, pause: float) -> None:
    """Runs the action, again after a failure, up to `tries` times with a growing pause."""
    for attempt in range(1, tries + 1):
        try:
            action()
            return
        except ToolError as error:
            if attempt == tries:
                raise PackError(f"{what} failed {tries} times, last: {error}") from error
            last_lines = " ".join(str(error)[-400:].split())
            print(f"::warning::{what} failed (try {attempt} of {tries}), trying again: {last_lines}", flush=True)
            sleep(pause * attempt)


def cut_bbox(versatiles: Path, tile_set: TileSet, bbox: tuple[float, float, float, float] | None, max_zoom: int,
             out: Path, planet_base: str = PLANET_BASE, tries: int = 3, pause: float = 60.0) -> None:
    """A bounding box (or the whole world) of the remote planet file, as PMTiles with gzip."""
    command = [str(versatiles), "-q", "convert", "--min-zoom", "0", "--max-zoom", str(max_zoom), "--compress", "gzip"]
    if bbox is not None:
        command.append("--bbox=" + ",".join(repr(float(value)) for value in bbox))
    command += [tile_set.url(planet_base), str(out)]

    def action() -> None:
        Path(out).unlink(missing_ok=True)
        run(command, timeout=CUT_TIMEOUT_SECONDS)

    # versatiles itself tries a failed range request again (32 times, up to 60 s apart); these tries
    # are for a cut that still broke off.
    with_retries(action, f"reading {tile_set.name} from the planet file", tries, pause)


def cut_region(versatiles: Path, pmtiles_tool: Path, tile_set: TileSet, feature: dict,
               bbox: tuple[float, float, float, float], out_dir: Path, work_dir: Path,
               planet_base: str = PLANET_BASE) -> dict:
    """Cuts a region's pack of one tile set into out_dir and returns its facts."""
    region_id = feature["properties"]["id"]
    out_dir, work_dir = Path(out_dir), Path(work_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)
    stem = f"{file_stem(region_id)}.{tile_set.name}"
    polygon = work_dir / f"{stem}.geojson"
    box = work_dir / f"{stem}.bbox.pmtiles"
    pack = out_dir / pack_name(region_id, tile_set)
    started = time.time()
    try:
        polygon.write_text(json.dumps(feature), encoding="utf-8")
        cut_bbox(versatiles, tile_set, bbox, tile_set.max_zoom, box, planet_base)
        box_bytes = box.stat().st_size
        pack.unlink(missing_ok=True)
        try:
            run([str(pmtiles_tool), "extract", str(box), str(pack), f"--region={polygon}"], timeout=CUT_TIMEOUT_SECONDS)
            run([str(pmtiles_tool), "verify", str(pack)], timeout=CUT_TIMEOUT_SECONDS)
        except ToolError as error:
            raise PackError(f"{pack.name}: {error}") from error
        facts = check_pack(pack, tile_set)
    except BaseException:
        pack.unlink(missing_ok=True)
        raise
    finally:
        box.unlink(missing_ok=True)
        polygon.unlink(missing_ok=True)
    facts["bbox_cut_bytes"] = box_bytes
    facts["seconds"] = round(time.time() - started, 1)
    return facts


def cut_world(versatiles: Path, pmtiles_tool: Path, tile_set: TileSet, out_dir: Path,
              planet_base: str = PLANET_BASE, max_zoom: int = WORLD_MAX_ZOOM) -> dict:
    """The whole world of one tile set at the low zooms: the map around the regions."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    zoom = min(max_zoom, tile_set.max_zoom)
    pack = out_dir / f"world.{tile_set.name}.pmtiles"
    started = time.time()
    try:
        cut_bbox(versatiles, tile_set, None, zoom, pack, planet_base)
        try:
            run([str(pmtiles_tool), "verify", str(pack)], timeout=CUT_TIMEOUT_SECONDS)
        except ToolError as error:
            raise PackError(f"{pack.name}: {error}") from error
        facts = check_pack(pack, tile_set, zoom)
    except BaseException:
        pack.unlink(missing_ok=True)
        raise
    facts["seconds"] = round(time.time() - started, 1)
    return facts
