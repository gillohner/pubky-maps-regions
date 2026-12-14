"""The Planetiler builder: a region's tiles from its own OpenStreetMap extract, in the OpenMapTiles schema.

For each region, its extract (Geofabrik's `.osm.pbf`) is downloaded once and checked against
Geofabrik's MD5 sum. Planetiler builds the tiles that touch the region's polygon, zoom 0 to 14,
as PMTiles with gzip, in the OpenMapTiles schema: the schema of the app's online map style, so the
map looks the same online and offline. The same extract is what a region's search file and
routing data are to be built from, so all three hold the same day's data.

Planetiler also reads three inputs that are the same for every region (`fetch_inputs.py` downloads
them once per build, and every job checks them against the plan):

- Natural Earth (low zooms: coastlines, borders, lakes), 22 files pinned below by SHA-256;
- OpenStreetMap's water polygons (the sea), rebuilt every day, pinned per build;
- lake centerlines (lake labels), pinned per build.

Planetiler runs offline: it never downloads anything itself.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from . import USER_AGENT, tools
from .cut import PackError, check_pack, file_stem
from .tools import ToolError

# One build of a region may take this long; a job has six hours.
BUILD_TIMEOUT_SECONDS = 3 * 3600

# Natural Earth 5.1.2 as Planetiler 0.11.2 reads it: (address, size, SHA-256).
NATURAL_EARTH = (
    ("https://naciscdn.org/naturalearth/10m/cultural/ne_10m_admin_0_boundary_lines_land.zip",
     1036202, "16ead035f539c8b6c23650c5845d86ad3556553e7456bdf9b4730210f26aacbe"),
    ("https://naciscdn.org/naturalearth/10m/cultural/ne_10m_admin_0_countries.zip",
     4930492, "ce1ac7036499a0edd641fbc093cd209a98f96a49d2eca8480aaacad35138a7f6"),
    ("https://naciscdn.org/naturalearth/10m/cultural/ne_10m_admin_1_states_provinces.zip",
     14909524, "efc59726337323058f9446210adc96673179cd344e053666ee3d28cb58ba2b05"),
    ("https://naciscdn.org/naturalearth/10m/cultural/ne_10m_admin_1_states_provinces_lines.zip",
     5993148, "86acd56ce6c0e47f5fa79725591533b5766f26d6ed1437b086f2b8d4028fe456"),
    ("https://naciscdn.org/naturalearth/10m/cultural/ne_10m_populated_places.zip",
     2811199, "cd149186f03d2603e0410da399b980a4357d0ac32d3a2305a49ed3dffcc41d7b"),
    ("https://naciscdn.org/naturalearth/10m/physical/ne_10m_antarctic_ice_shelves_polys.zip",
     163651, "1d421d2487e2721a6e0aee8187e008c9bd8f0adbf4a5297b8503f7bf3c30b04d"),
    ("https://naciscdn.org/naturalearth/10m/physical/ne_10m_geography_marine_polys.zip",
     940563, "a2d3395904c41e718e02c3ec5bc988712164c524c236fad32d95d282ca303b2a"),
    ("https://naciscdn.org/naturalearth/10m/physical/ne_10m_glaciated_areas.zip",
     1644604, "de6ff396ab7eee8cbe2146030cc29278ef67c468e5675c748b1372e241ecbbff"),
    ("https://naciscdn.org/naturalearth/10m/physical/ne_10m_lakes.zip",
     2349685, "0803a06f9c3cb4671d89b68c48b142aad9366ba40f665245e12a913fbc61722a"),
    ("https://naciscdn.org/naturalearth/10m/physical/ne_10m_ocean.zip",
     3189765, "db626fcd5d50b096b156c78a2cc95011b39f32a61b4e47d147e3f7a77b8b2719"),
    ("https://naciscdn.org/naturalearth/50m/cultural/ne_50m_admin_0_boundary_lines_land.zip",
     309389, "02f369ae10578c4ce33fc4a08f8cdd69ea11eb39b44d7923e88eb7199aaff8ea"),
    ("https://naciscdn.org/naturalearth/50m/cultural/ne_50m_urban_areas.zip",
     452644, "69e916a46e663eefe8469cf4154bd34ff9486fb91e4a54762dbe85c1bbfb912b"),
    ("https://naciscdn.org/naturalearth/50m/physical/ne_50m_antarctic_ice_shelves_polys.zip",
     80398, "036a87f0e1873cbb848e5570622ea337e25ddfefc9759094207a1431a2ec329c"),
    ("https://naciscdn.org/naturalearth/50m/physical/ne_50m_glaciated_areas.zip",
     216484, "f48644b4523482501bcd380c4b7345ba574ab79b87df753447d772ea239b7daf"),
    ("https://naciscdn.org/naturalearth/50m/physical/ne_50m_lakes.zip",
     252615, "f28d42c286d96b57a17aac2cbeb432f8c65532c20063495711fbc64e24666df3"),
    ("https://naciscdn.org/naturalearth/50m/physical/ne_50m_ocean.zip",
     461745, "abf268ba229f5eaab5012d7bfba340b424a4d25ed1efa085815c4a17ee0fd77d"),
    ("https://naciscdn.org/naturalearth/50m/physical/ne_50m_rivers_lake_centerlines.zip",
     504454, "c607d9d7e7702827a7996fff6dc17b87a338c5ed3b52d12c402e0c9669cc7b56"),
    ("https://naciscdn.org/naturalearth/110m/cultural/ne_110m_admin_0_boundary_lines_land.zip",
     57325, "bb2954981570498a4b4344f8e83fa54caa5858e15e800094112407d2bd2f940d"),
    ("https://naciscdn.org/naturalearth/110m/physical/ne_110m_glaciated_areas.zip",
     19590, "7247fc9dc9b7d66b0bd8970fad81c46cb18d392ed52be348a313bbd8c1f4b990"),
    ("https://naciscdn.org/naturalearth/110m/physical/ne_110m_lakes.zip",
     23622, "f2eed3c738a93010770acb0ba44273ea6a83b053641588bc902d9d6fd1cdafcb"),
    ("https://naciscdn.org/naturalearth/110m/physical/ne_110m_ocean.zip",
     67461, "69defc462d126f2dca698f14da6771f491254b23ba81fbb7c5ae5fbe0bce3fa0"),
    ("https://naciscdn.org/naturalearth/110m/physical/ne_110m_rivers_lake_centerlines.zip",
     30879, "1a010128c0801de738307eda7fd0ad3533a5985bc7e223c6640bdd749495f655"),
)
# Rebuilt by their publishers from time to time; each build records what it used.
WATER_POLYGONS_URL = "https://planetiler.onthegomap.com/water_polygons.parquet"
LAKE_CENTERLINES_URL = "https://planetiler.onthegomap.com/lake_centerline.parquet"
INPUTS_FILE = "inputs.json"

sleep = time.sleep  # the pause before an extract is read again; a name of its own so tests can replace it


@dataclass(frozen=True)
class Output:
    """What Planetiler makes of a region: one pack of OpenMapTiles vector tiles."""

    name: str = "openmaptiles"
    kind: str = "tiles"
    max_zoom: int = 14

    def describe(self, metadata: dict) -> tuple[dict, str | None]:
        """(what the manifest's `sources` says of the pack's tiles, the time of its OpenStreetMap data)."""
        version, tool, data = (metadata.get("version"), metadata.get("planetiler:version"),
                               metadata.get("planetiler:osm:osmosisreplicationtime"))
        if metadata.get("name") != "OpenMapTiles" or not isinstance(version, str) or not version:
            raise PackError("the pack is not OpenMapTiles: its metadata names no OpenMapTiles version")
        if not isinstance(tool, str) or not tool:
            raise PackError("the pack does not say which Planetiler built it")
        if not isinstance(data, str) or not data:
            raise PackError("the pack does not say how old its OpenStreetMap data is: the extract has no "
                            "replication time")
        return {"schema": f"openmaptiles@{version}", "tool": f"planetiler@{tool}"}, data


OPENMAPTILES = Output()


# Inputs

def _natural_earth_digest() -> str:
    """One SHA-256 over the pinned Natural Earth files, for the manifest."""
    lines = "".join(f"{url.rsplit('/', 1)[-1]} {sha256}\n" for url, _, sha256 in NATURAL_EARTH)
    return hashlib.sha256(lines.encode()).hexdigest()


def fetch_inputs(folder: Path, log=print) -> dict:
    """Downloads the inputs into the folder (keeping files already there that are right) and returns their facts.

    A file of Natural Earth must have its pinned size and SHA-256. The water polygons and the lake
    centerlines have no pin: their facts say which ones this build uses.
    """
    folder = Path(folder)
    (folder / "natural_earth").mkdir(parents=True, exist_ok=True)
    known = read_inputs(folder) if (folder / INPUTS_FILE).exists() else {}
    for url, size, sha256 in NATURAL_EARTH:
        path = folder / "natural_earth" / url.rsplit("/", 1)[-1]
        if not (path.exists() and path.stat().st_size == size and tools.sha256_of(path) == sha256):
            tools.download(url, path, sha256)
    facts = {"natural-earth": {"version": "5.1.2", "files": len(NATURAL_EARTH), "sha256": _natural_earth_digest()}}
    for name, url, file in (("water-polygons", WATER_POLYGONS_URL, "water_polygons.parquet"),
                            ("lake-centerlines", LAKE_CENTERLINES_URL, "lake_centerline.parquet")):
        path = folder / file
        if name in known and path.exists() and path.stat().st_size == known[name]["size"]:
            facts[name] = known[name]  # from the build's cache: checked against the plan in each job
            continue
        modified = _last_modified(url)
        tools.download(url, path)
        facts[name] = {"url": url, "size": path.stat().st_size, "sha256": tools.sha256_of(path), "modified": modified}
        log(f"{name}: {facts[name]['size'] / 1e6:.1f} MB, changed {modified}")
    (folder / INPUTS_FILE).write_text(json.dumps(facts, indent=1) + "\n", encoding="utf-8")
    return facts


def _last_modified(url: str) -> str | None:
    try:
        request = urllib.request.Request(url, method="HEAD", headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.headers.get("Last-Modified")
    except OSError:
        return None


def read_inputs(folder: Path) -> dict:
    return json.loads((Path(folder) / INPUTS_FILE).read_text(encoding="utf-8"))


def check_inputs(folder: Path, expected: dict) -> None:
    """Raises PackError unless the folder holds the inputs the plan names, byte for byte."""
    folder = Path(folder)
    if expected.get("natural-earth", {}).get("sha256") != _natural_earth_digest():
        raise PackError("the plan names other Natural Earth files than this code pins")
    wanted = [(folder / "natural_earth" / url.rsplit("/", 1)[-1], size, sha256) for url, size, sha256 in NATURAL_EARTH]
    for name, file in (("water-polygons", "water_polygons.parquet"), ("lake-centerlines", "lake_centerline.parquet")):
        if name not in expected:
            raise PackError(f"the plan names no {name}")
        wanted.append((folder / file, expected[name]["size"], expected[name]["sha256"]))
    for path, size, sha256 in wanted:
        if not path.exists():
            raise PackError(f"the input {path.name} is missing (the build's cache was not restored)")
        if path.stat().st_size != size or tools.sha256_of(path) != sha256:
            raise PackError(f"the input {path.name} is not the one the plan names")


# Extracts

def poly_text(feature: dict) -> str:
    """A region's polygon in the .poly format Planetiler reads: rings of lon/lat, holes marked with "!"."""
    geometry = feature["geometry"]
    polygons = geometry["coordinates"] if geometry["type"] == "MultiPolygon" else [geometry["coordinates"]]
    lines = [feature["properties"]["id"]]
    number = 0
    for polygon in polygons:
        for position, ring in enumerate(polygon):
            number += 1
            lines.append(("!" if position else "") + str(number))
            lines += [f"   {lon:.7E}   {lat:.7E}" for lon, lat in ring]
            lines.append("END")
    lines.append("END")
    return "\n".join(lines) + "\n"


class ExtractUnreachable(ToolError):
    """Geofabrik's server could not be reached at all for an extract (no answer, not an error answer)."""


def reachability(url: str, timeout: float = 10.0) -> str:
    """What a TCP connection to each address of the URL's host gives, for the log.

    A failed download reports only its first address's error, often the IPv6 one on a runner without
    IPv6. This says what each address did, so a person can tell a filter (timed out) from a refusal.
    """
    import socket
    import urllib.parse

    host = urllib.parse.urlsplit(url).hostname or ""
    try:
        addresses = sorted({info[4][0] for info in socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)})
    except OSError as error:
        return f"{host}: no address ({error})"
    results = []
    for address in addresses:
        try:
            with socket.create_connection((address, 443), timeout=timeout):
                results.append(f"{address} connects")
        except OSError as error:
            results.append(f"{address} {type(error).__name__}: {getattr(error, 'strerror', None) or error}")
    return f"{host}: " + "; ".join(results)


def _download(url: str, to: Path) -> None:
    try:
        tools.download(url, to)
    except ToolError as error:
        if error.answered:  # such as 404: the server was reached; this runner is not the problem
            raise
        raise ExtractUnreachable(f"{error} [{reachability(url)}]") from error


def fetch_extract(url: str, to: Path, tries: int = 2) -> dict:
    """Downloads a Geofabrik extract and checks it against Geofabrik's MD5 sum; returns its size and SHA-256.

    The MD5 sum and the extract are read one after the other. Geofabrik replaces both every day, so
    a sum that does not match may be the new day's: then both are read once more, and a second
    mismatch fails the region (PackError). A server that cannot be reached raises
    ExtractUnreachable; one that answers with an error, ToolError.
    """
    for attempt in range(1, tries + 1):
        md5_file = Path(str(to) + ".md5")
        _download(url + ".md5", md5_file)
        expected = md5_file.read_text(encoding="ascii", errors="replace").split()[0].lower()
        md5_file.unlink()
        _download(url, to)
        digest_md5, digest_sha = hashlib.md5(), hashlib.sha256()
        with Path(to).open("rb") as file:
            for block in iter(lambda: file.read(1 << 20), b""):
                digest_md5.update(block)
                digest_sha.update(block)
        if digest_md5.hexdigest() == expected:
            return {"size": Path(to).stat().st_size, "sha256": digest_sha.hexdigest()}
        if attempt == tries:
            raise PackError(f"{url} does not match Geofabrik's MD5 sum, {tries} times")
        sleep(60)
    raise AssertionError("not reached")


def memory_for(extract_bytes: int) -> str:
    """Planetiler's memory: about 1.5 times the extract, from 2 to 8 GB (a runner has 16 GB)."""
    gigabytes = min(max(int(extract_bytes * 1.5 / 1e9) + 2, 2), 8)
    return f"{gigabytes}g"


def build_region(planetiler: Path, feature: dict, extract: Path, inputs: Path, out_dir: Path, work_dir: Path,
                 threads: int | None = None) -> dict:
    """Builds a region's pack from its extract into out_dir and returns its facts."""
    region_id = feature["properties"]["id"]
    out_dir, work_dir, inputs = Path(out_dir), Path(work_dir), Path(inputs)
    out_dir.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)
    stem = file_stem(region_id)
    poly = work_dir / f"{stem}.poly"
    tmp = work_dir / f"{stem}.tmp"
    pack = out_dir / f"{stem}.{OPENMAPTILES.name}.pmtiles"
    started = time.time()
    command = [
        str(planetiler), f"--osm-path={extract}", f"--polygon={poly}", "--offline",
        f"--water-polygons-path={inputs / 'water_polygons.parquet'}",
        f"--lake-centerlines-path={inputs / 'lake_centerline.parquet'}",
        f"--natural-earth-path={inputs / 'natural_earth'}",
        f"--output={pack}", "--force", f"--tmpdir={tmp}", f"--memory={memory_for(Path(extract).stat().st_size)}",
        "--color=false", "--loginterval=1m",
    ]
    if threads:
        command.append(f"--threads={threads}")
    try:
        poly.write_text(poly_text(feature), encoding="utf-8")
        pack.unlink(missing_ok=True)
        try:
            tools.run(command, timeout=BUILD_TIMEOUT_SECONDS)
        except ToolError as error:
            raise PackError(f"{pack.name}: {error}") from error
        facts = check_pack(pack, OPENMAPTILES)
    except BaseException:
        pack.unlink(missing_ok=True)
        raise
    finally:
        poly.unlink(missing_ok=True)
        shutil.rmtree(tmp, ignore_errors=True)
    facts["seconds"] = round(time.time() - started, 1)
    return facts
