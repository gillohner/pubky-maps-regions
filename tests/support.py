"""Shared by the tests: a small index, a PMTiles file made by hand, and stand-ins for the tools."""
from __future__ import annotations

import gzip
import json
import stat
import struct
import sys
import textwrap
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))


def square(west: float, south: float, east: float, north: float) -> dict:
    ring = [[west, south], [east, south], [east, north], [west, north], [west, south]]
    return {"type": "Polygon", "coordinates": [ring]}


def feature(region_id: str, name: str, parent: str | None, geometry: dict, special: list[str] | None = None) -> dict:
    properties = {"id": region_id, "name": name, "urls": {"pbf": f"https://example.org/{region_id}.osm.pbf"}}
    if parent is not None:
        properties["parent"] = parent
    if special:
        properties["special_regions"] = special
    return {"type": "Feature", "properties": properties, "geometry": geometry}


def small_index() -> dict:
    """A continent with two plain countries, one split country, one special region and a neighbour continent."""
    return {
        "type": "FeatureCollection",
        "features": [
            feature("europe", "Europe", None, square(-10, 35, 30, 60), ["alps"]),
            feature("switzerland", "Switzerland", "europe", square(6, 45.8, 10.5, 47.8)),
            feature("liechtenstein", "Liechtenstein", "europe", square(9.47, 47.05, 9.64, 47.27)),
            feature("germany", "Germany", "europe", square(5.8, 47.2, 15.1, 55.1)),
            feature("bayern", "Bayern", "germany", square(8.9, 47.2, 13.9, 50.6)),
            feature("berlin", "Berlin", "germany", {"type": "MultiPolygon", "coordinates": [
                square(13.0, 52.3, 13.8, 52.7)["coordinates"]]}),
            feature("alps", "Alps", "europe", square(5, 43, 17, 48.5)),
            feature("asia", "Asia", None, square(30, 0, 150, 70)),
            feature("us/california", "California", "asia", square(100, 10, 110, 20)),
        ],
    }


def pmtiles_bytes(metadata: dict, max_zoom: int = 14, min_zoom: int = 0, tiles: int = 7,
                  tile_compression: int = 2, internal_compression: int = 2, tile_type: int = 1,
                  clustered: int = 1, version: int = 3, data: bytes = b"tile-data") -> bytes:
    """A PMTiles file with a real header and metadata; its directories are not real."""
    raw = json.dumps(metadata).encode()
    meta = gzip.compress(raw, mtime=0) if internal_compression == 2 else raw
    root = b"\x00"
    root_offset = 127
    meta_offset = root_offset + len(root)
    data_offset = meta_offset + len(meta)
    header = b"PMTiles" + bytes([version])
    header += struct.pack("<11Q", root_offset, len(root), meta_offset, len(meta), 0, 0, data_offset, len(data),
                          tiles, tiles, tiles)
    header += struct.pack("<6B", clustered, internal_compression, tile_compression, tile_type, min_zoom, max_zoom)
    header += struct.pack("<4i", 94710780, 470477400, 96362170, 472712800)
    header += struct.pack("<Bii", 2, 95536480, 471595100)
    assert len(header) == 127
    return header + root + meta + data


OSM_METADATA = {
    "planetiler:buildtime": "2026-10-27T09:36:13.063Z",
    "planetiler:osm:osmosisreplicationtime": "2026-10-19T00:00:04Z",
    "tile_schema": "shortbread@1.1",
}
LANDCOVER_METADATA = {"landcover:buildtime": "2026-11-02T03:48:55.670Z", "tile_schema": "versatiles/landcover@1.0"}


def fake_tools(folder: Path) -> tuple[Path, Path]:
    """Stand-ins for versatiles and pmtiles that answer the pinned versions and write small packs.

    The stand-in for versatiles fails as often as the number in <folder>/fail says, counting down.
    """
    support = Path(__file__).resolve()
    versatiles = folder / "versatiles"
    versatiles.write_text(textwrap.dedent(f"""\
        #!{sys.executable}
        import sys
        from pathlib import Path
        sys.path.insert(0, {str(support.parent)!r})
        import support
        args = sys.argv[1:]
        if args == ["--version"]:
            print("versatiles 5.17.1"); sys.exit(0)
        fail = Path({str(folder)!r}) / "fail"
        left = int(fail.read_text()) if fail.exists() else 0
        with (Path({str(folder)!r}) / "calls").open("a") as log:
            log.write(" ".join(args) + "\\n")
        if left > 0:
            fail.write_text(str(left - 1)); print("range request failed", file=sys.stderr); sys.exit(1)
        url, out = args[-2], args[-1]
        zoom = int(args[args.index("--max-zoom") + 1])
        metadata = support.LANDCOVER_METADATA if "landcover" in url else support.OSM_METADATA
        Path(out).write_bytes(support.pmtiles_bytes(metadata, max_zoom=zoom))
        """), encoding="utf-8")
    pmtiles = folder / "pmtiles"
    pmtiles.write_text(textwrap.dedent(f"""\
        #!{sys.executable}
        import shutil, sys
        args = sys.argv[1:]
        if args == ["version"]:
            print("pmtiles 1.31.2, commit abc, built at 2026-07-22T18:59:03Z"); sys.exit(0)
        if args[0] == "extract":
            assert args[3].startswith("--region="), args
            shutil.copyfile(args[1], args[2])
        elif args[0] != "verify":
            sys.exit(2)
        """), encoding="utf-8")
    for tool in (versatiles, pmtiles):
        tool.chmod(tool.stat().st_mode | stat.S_IXUSR)
    return versatiles, pmtiles


def pack_facts(name: str, size: int = 1000, tile_set: str = "osm-vector", sha: str | None = None) -> dict:
    """Facts as check_pack gives them for a pack of one of the two tile sets."""
    import hashlib

    source = ({"release": "2026-10-27", "schema": "shortbread@1.1", "built": "2026-10-27T09:36:13.063Z",
               "data": "2026-10-19T00:00:04Z"} if tile_set == "osm-vector" else
              {"release": "2026-11-02", "schema": "versatiles/landcover@1.0", "built": "2026-11-02T03:48:55.670Z"})
    return {"name": name, "size": size, "sha256": sha or hashlib.sha256(name.encode()).hexdigest(), "tiles": 7,
            "source": source}


def region_packs(region_id: str, size: int = 1000) -> dict:
    stem = region_id.replace("/", "-")
    return {"osm-vector": pack_facts(f"{stem}.osm-vector.pmtiles", size),
            "landcover-vector": pack_facts(f"{stem}.landcover-vector.pmtiles", size // 10 + 1, "landcover-vector")}


REPO, TAG = "someone/regions", "2026-12-13-europe"


def built_manifest(only: list[str] | None = None) -> dict:
    """A valid manifest of the small index, with addresses in release TAG of REPO."""
    from regionpacks import geofabrik, manifest

    listed, packs = geofabrik.Index(small_index()).selection("europe", only)
    world = {"osm-vector": pack_facts("world.osm-vector.pmtiles", 5000),
             "landcover-vector": pack_facts("world.landcover-vector.pmtiles", 4000, "landcover-vector")}
    edges = {"name": "boundaries-europe.geojson.gz", "size": 300, "sha256": "ab" * 32}
    return manifest.build(listed, {r.id: region_packs(r.id) for r in packs}, world, 6, edges, "2026-12-13",
                          "2026-12-13T04:10:00Z", lambda name: manifest.release_url(REPO, TAG, name))


def assets_of(manifest_document: dict, digests: bool = True) -> list[dict]:
    """The release files a manifest names, as GitHub's API lists them."""
    from regionpacks import manifest

    assets = []
    for number, (_, entry) in enumerate(manifest.files_of(manifest_document), start=1):
        assets.append({"id": number, "name": manifest.file_name(entry["url"]), "size": entry["size"],
                       "state": "uploaded", "digest": f"sha256:{entry['sha256']}" if digests else None,
                       "browser_download_url": entry["url"]})
    return assets
