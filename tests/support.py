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


SOURCES = {
    "openmaptiles": ("tiles", {"schema": "openmaptiles@3.16.0", "tool": "planetiler@0.11.2"}, "2026-12-12T21:21:21Z"),
    "osm-vector": ("tiles", {"schema": "shortbread@1.1", "tool": "versatiles@5.17.1", "release": "2026-10-27"},
                   "2026-10-19T00:00:04Z"),
    "landcover-vector": ("landcover", {"schema": "versatiles/landcover@1.0", "tool": "versatiles@5.17.1",
                                       "release": "2026-11-02"}, None),
    "search": ("search", {"schema": "pubky-maps-search@1", "tool": "pyosmium@4.4.0"}, "2026-12-12T21:21:21Z"),
    "transit": ("transit", {"schema": "pubky-maps-transit@1", "tool": "pyosmium@4.4.0"}, "2026-12-12T21:21:21Z"),
    "overture": ("overture", {"schema": "pubky-maps-overture@1", "tool": "duckdb@2.0.1", "release": "2026-12-16"}, None),
}


def pack_facts(name: str, size: int = 1000, output: str = "openmaptiles", sha: str | None = None) -> dict:
    """Facts as check_pack gives them for a pack of one of the three outputs."""
    import hashlib

    kind, source, data = SOURCES[output]
    return {"name": name, "kind": kind, "size": size, "sha256": sha or hashlib.sha256(name.encode()).hexdigest(),
            "tiles": 7, "source": dict(source), "data": data}


def region_packs(region_id: str, size: int = 1000, builder: str = "planetiler", search: bool = False,
                 overture: bool = False, transit: bool = False) -> dict:
    stem = region_id.replace("/", "-")
    if builder == "planetiler":
        packs = {"openmaptiles": pack_facts(f"{stem}.openmaptiles.pmtiles", size)}
        if search:
            packs["search"] = pack_facts(f"{stem}.search.db", size // 4 + 1, "search")
        if transit:
            packs["transit"] = pack_facts(f"{stem}.transit.pmtiles", size // 10 + 1, "transit")
        if overture:
            packs["overture"] = pack_facts(f"{stem}.overture.db", size // 8 + 1, "overture")
        return packs
    return {"osm-vector": pack_facts(f"{stem}.osm-vector.pmtiles", size, "osm-vector"),
            "landcover-vector": pack_facts(f"{stem}.landcover-vector.pmtiles", size // 10 + 1, "landcover-vector")}


def world_packs() -> dict:
    return {"osm-vector": pack_facts("world.osm-vector.pmtiles", 5000, "osm-vector"),
            "landcover-vector": pack_facts("world.landcover-vector.pmtiles", 4000, "landcover-vector")}


def extract_facts(region_id: str) -> dict:
    import hashlib

    return {"size": 2000 + len(region_id), "sha256": hashlib.sha256(f"extract {region_id}".encode()).hexdigest()}


INPUTS = {"natural-earth": {"version": "5.1.2", "files": 22, "sha256": "ab" * 32},
          "water-polygons": {"size": 791246178, "sha256": "cd" * 32, "modified": "Sun, 13 Dec 2026 06:11:29 GMT"},
          "lake-centerlines": {"size": 67884453, "sha256": "ef" * 32, "modified": "Wed, 11 Nov 2026 10:40:05 GMT"}}

REPO, TAG = "someone/regions", "2026-12-13-europe"


def built_manifest(only: list[str] | None = None, builder: str = "planetiler") -> dict:
    """A valid manifest of the small index, with addresses in release TAG of REPO."""
    from regionpacks import geofabrik, manifest

    listed, packs = geofabrik.Index(small_index()).selection("europe", only)
    edges = {"name": "boundaries-europe.geojson.gz", "size": 300, "sha256": "ab" * 32}
    planetiler = builder == "planetiler"
    return manifest.build(listed, {r.id: region_packs(r.id, builder=builder) for r in packs}, world_packs(), 6, edges,
                          "2026-12-13", "2026-12-13T04:10:00Z", lambda name: manifest.release_url(REPO, TAG, name),
                          extracts={r.id: extract_facts(r.id) for r in packs} if planetiler else None,
                          inputs=INPUTS if planetiler else None)


def assets_of(manifest_document: dict, digests: bool = True) -> list[dict]:
    """The release files a manifest names, as GitHub's API lists them."""
    from regionpacks import manifest

    assets = []
    for number, (_, entry) in enumerate(manifest.files_of(manifest_document), start=1):
        assets.append({"id": number, "name": manifest.file_name(entry["url"]), "size": entry["size"],
                       "state": "uploaded", "digest": f"sha256:{entry['sha256']}" if digests else None,
                       "browser_download_url": entry["url"]})
    return assets


OMT_METADATA = {
    "name": "OpenMapTiles",
    "version": "3.16.0",
    "planetiler:version": "0.11.2",
    "planetiler:osm:osmosisreplicationtime": "2026-12-12T21:21:21Z",
    "attribution": "&copy; OpenMapTiles &copy; OpenStreetMap contributors",
}


def fake_planetiler(folder: Path) -> Path:
    """A stand-in for Planetiler that checks it was asked to run offline from existing files.

    It fails as often as the number in <folder>/planetiler-fail says, and logs each call to
    <folder>/planetiler-calls.
    """
    support = Path(__file__).resolve()
    tool = folder / "planetiler"
    tool.write_text(textwrap.dedent(f"""\
        #!{sys.executable}
        import json, os, sys
        from pathlib import Path
        sys.path.insert(0, {str(support.parent)!r})
        import support
        args = sys.argv[1:]
        if args == ["--version"]:
            print("planetiler 0.11.2 (2c7abb8, 2026-12-08T00:39:02.023Z)"); sys.exit(0)
        options = dict(a[2:].split("=", 1) for a in args if a.startswith("--") and "=" in a)
        folder = Path({str(folder)!r})
        record = {{"args": args, "token": os.environ.get("GITHUB_TOKEN"),
                   "poly": Path(options["polygon"]).read_text().splitlines()[:2]}}
        with (folder / "planetiler-calls").open("a") as log:
            log.write(json.dumps(record) + "\\n")
        fail = folder / "planetiler-fail"
        if fail.exists() and int(fail.read_text()) > 0:
            fail.write_text(str(int(fail.read_text()) - 1)); print("ERROR: out of memory"); sys.exit(1)
        assert "--offline" in args, args
        for name in ("osm-path", "water-polygons-path", "lake-centerlines-path", "natural-earth-path"):
            assert Path(options[name]).exists(), name
        Path(options["tmpdir"]).mkdir(parents=True, exist_ok=True)
        (Path(options["tmpdir"]) / "node.map").write_bytes(b"x")
        Path(options["output"]).write_bytes(support.pmtiles_bytes(support.OMT_METADATA, max_zoom=14))
        print("Wrote " + options["output"])
        """), encoding="utf-8")
    tool.chmod(tool.stat().st_mode | stat.S_IXUSR)
    return tool


def fake_inputs(folder: Path) -> tuple[Path, list, dict]:
    """A folder of Planetiler inputs with its inputs.json, and the Natural Earth pins it matches."""
    import hashlib

    folder = Path(folder)
    (folder / "natural_earth").mkdir(parents=True, exist_ok=True)
    pins = []
    for name in ("ne_10m_lakes.zip", "ne_110m_ocean.zip"):
        data = f"natural earth {name}".encode()
        (folder / "natural_earth" / name).write_bytes(data)
        pins.append((f"https://naciscdn.example/{name}", len(data), hashlib.sha256(data).hexdigest()))
    facts = {}
    for name, file in (("water-polygons", "water_polygons.parquet"), ("lake-centerlines", "lake_centerline.parquet")):
        data = f"{name} of today".encode()
        (folder / file).write_bytes(data)
        facts[name] = {"url": f"https://inputs.example/{file}", "size": len(data),
                       "sha256": hashlib.sha256(data).hexdigest(), "modified": None}
    return folder, pins, facts


def fake_search(extract: Path, region_id: str, out_dir: Path) -> dict:
    """A stand-in for search.build: a real search file of one town, written without reading the extract."""
    from regionpacks import search

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    assert Path(extract).exists(), "the search file is built while the extract is still there"
    path = out_dir / search.file_name(region_id)
    place = {"name": f"Town of {region_id}", "alt": None, "osm_type": 0, "osm_id": 1, "key": "place", "value": "town",
             "lat": 470_000_000, "lon": 80_000_000, "line": 0, "address": None}
    search.write(path, region_id, {"data": OMT_METADATA["planetiler:osm:osmosisreplicationtime"], "places": [place],
                                   "lines": [], "addresses": [], "details": []})
    facts = search.check(path, region_id)
    facts["seconds"] = 0.1
    return facts


def fake_overture(region_id: str, out_dir: Path, release: str = "2026-12-16.0") -> dict:
    """A stand-in for overture.build: a real Overture places file of one place, written without DuckDB."""
    from regionpacks import overture

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / overture.file_name(region_id)
    place = {
        "id": f"ov-{region_id}",
        "name": f"Shop of {region_id}",
        "lat": 47.1,
        "lon": 8.1,
        "confidence": 0.9,
        "category": "cafe",
        "websites": [f"https://{region_id.replace('/', '-')}.example.ch/"],
        "phones": [],
        "emails": [],
    }
    overture.write(path, region_id, release, [place],
                   duplicate_websites=frozenset(), duplicate_points=frozenset())
    facts = overture.check(path, region_id)
    facts["matched"] = 0
    facts["seconds"] = 0.1
    return facts


def fake_transit(extract: Path, region_id: str, out_dir: Path, bbox=None) -> dict:
    """A stand-in for transit.build: a real transit PMTiles file of one route and stop, without pyosmium."""
    from regionpacks import transit

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    assert Path(extract).exists(), "the transit file is built while the extract is still there"
    path = out_dir / transit.file_name(region_id)
    read = {
        "data": OMT_METADATA["planetiler:osm:osmosisreplicationtime"],
        "routes": {
            1: {"rel_id": 1, "mode": "train", "ref": "S1", "name": "S1", "from": "A", "to": "B",
                "operator": "SBB", "colour": "#008800", "minzoom": 8},
        },
        "way_routes": {10: [1]},
        "ways": {10: transit.array("i", [470_000_000, 80_000_000, 470_100_000, 80_100_000])},
        "stops": [{
            "osm_type": 0, "osm_id": 1, "name": f"Stop of {region_id}", "nname": f"stop of {region_id}",
            "mode": "rail", "prio": 0, "rank": 1, "lat": 470_000_000, "lon": 80_000_000, "seqs": {1: 0},
        }],
    }
    transit.write(path, region_id, read, bbox=bbox)
    facts = transit.check(path, region_id)
    facts["seconds"] = 0.1
    return facts
