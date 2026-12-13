"""The region tree of Geofabrik's index of extracts (https://download.geofabrik.de/index-v1.json).

The index is a GeoJSON FeatureCollection. Each feature is one region: its `id`, `name`, `parent`
(another id, or none for a continent) and its polygon. A region lists the ids of its "special"
sub-regions (`special_regions`): extracts that overlap the others, such as the Alps under Europe.
They are left out of the tree, so every place belongs to one branch only.
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from pathlib import Path

INDEX_URL = "https://download.geofabrik.de/index-v1.json"
# The repository's copy of the index, which builds read, and when and from where it was fetched
# (scripts/update_index.py refreshes both).
SNAPSHOT = Path(__file__).resolve().parent.parent.parent / "data" / "geofabrik-index-v1.json"
SNAPSHOT_INFO = SNAPSHOT.with_name("geofabrik-index-v1.info.json")
# Ids as Geofabrik writes them: "switzerland", "baden-wuerttemberg", "us/california".
ID = re.compile(r"[a-z0-9]+(?:[-/][a-z0-9]+)*")
# Web Mercator ends here; tiles do not exist beyond it.
MAX_LATITUDE = 85.0511


class GeofabrikError(ValueError):
    """The index, or a region asked from it, cannot be used."""


@dataclass
class Region:
    id: str
    name: str
    parent: str | None
    geometry: dict
    special: tuple[str, ...] = ()
    children: list[str] = field(default_factory=list)
    pbf_url: str | None = None  # Geofabrik's latest OpenStreetMap extract of the region

    @property
    def bbox(self) -> tuple[float, float, float, float]:
        return bbox_of(self.geometry)

    def feature(self) -> dict:
        """The region as a GeoJSON feature with the manifest's names."""
        return {
            "type": "Feature",
            "id": self.id,
            "properties": {"id": self.id, "name": self.name, "parent": self.parent},
            "geometry": self.geometry,
        }


def snapshot_info() -> dict | None:
    """The facts of the repository's copy of the index: url, fetched (a date), bytes, sha256."""
    if not SNAPSHOT_INFO.exists():
        return None
    return json.loads(SNAPSHOT_INFO.read_text(encoding="utf-8"))


def bbox_of(geometry: dict) -> tuple[float, float, float, float]:
    """West, south, east, north of a Polygon or MultiPolygon."""
    polygons = geometry["coordinates"] if geometry["type"] == "MultiPolygon" else [geometry["coordinates"]]
    points = [point for polygon in polygons for ring in polygon for point in ring]
    if not points:
        raise GeofabrikError("a polygon without points")
    lons, lats = [p[0] for p in points], [p[1] for p in points]
    return min(lons), min(lats), max(lons), max(lats)


def tile_column(lon: float, zoom: int) -> int:
    n = 1 << zoom
    return min(max(int((lon + 180.0) / 360.0 * n), 0), n - 1)


def tile_row(lat: float, zoom: int) -> int:
    n = 1 << zoom
    lat = min(max(lat, -MAX_LATITUDE), MAX_LATITUDE)
    return min(max(int((1.0 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2.0 * n), 0), n - 1)


def tiles_in_bbox(bbox: tuple[float, float, float, float], max_zoom: int) -> int:
    """How many tiles of zoom 0 to max_zoom the box touches: the work of cutting it."""
    west, south, east, north = bbox
    total = 0
    for zoom in range(max_zoom + 1):
        columns = tile_column(east, zoom) - tile_column(west, zoom) + 1
        rows = tile_row(south, zoom) - tile_row(north, zoom) + 1
        total += columns * rows
    return total


class Index:
    """The regions of the index by id, each with its children that are not special."""

    def __init__(self, document: dict):
        if (not isinstance(document, dict) or document.get("type") != "FeatureCollection"
                or not isinstance(document.get("features"), list)):
            raise GeofabrikError("not Geofabrik's index: no FeatureCollection")
        self.regions: dict[str, Region] = {}
        for feature in document["features"]:
            properties = feature.get("properties") or {}
            region_id, name, geometry = properties.get("id"), properties.get("name"), feature.get("geometry")
            if not isinstance(region_id, str) or not ID.fullmatch(region_id):
                raise GeofabrikError(f"a region with an id the pipeline does not expect: {region_id!r}")
            if region_id in self.regions:
                raise GeofabrikError(f"the index names {region_id} twice")
            if not isinstance(name, str) or not name.strip():
                raise GeofabrikError(f"{region_id} has no name")
            if not isinstance(geometry, dict) or geometry.get("type") not in ("Polygon", "MultiPolygon"):
                raise GeofabrikError(f"{region_id} has no polygon")
            parent = properties.get("parent")
            if parent is not None and not isinstance(parent, str):
                raise GeofabrikError(f"{region_id} has a parent that is not an id")
            special = tuple(properties.get("special_regions") or ())
            pbf = (properties.get("urls") or {}).get("pbf")
            pbf = pbf if isinstance(pbf, str) and pbf.startswith("https://") else None
            self.regions[region_id] = Region(region_id, name.strip(), parent, geometry, special, pbf_url=pbf)
        for region in self.regions.values():
            if region.parent is None:
                continue
            if region.parent not in self.regions:
                raise GeofabrikError(f"{region.id} names a parent the index does not have: {region.parent}")
            if region.id not in self.regions[region.parent].special:
                self.regions[region.parent].children.append(region.id)
        for region in self.regions.values():
            region.children.sort(key=lambda child: (self.regions[child].name.casefold(), child))

    @classmethod
    def read(cls, path: Path) -> "Index":
        return cls(json.loads(Path(path).read_text(encoding="utf-8")))

    def get(self, region_id: str) -> Region:
        if region_id not in self.regions:
            raise GeofabrikError(f"Geofabrik's index has no region {region_id!r}")
        return self.regions[region_id]

    def tree(self, root: str) -> list[Region]:
        """The root and everything under it, parents before their parts, parts by name."""
        seen: set[str] = set()
        ordered: list[Region] = []

        def walk(region_id: str) -> None:
            if region_id in seen:
                raise GeofabrikError(f"{region_id} is its own ancestor")
            seen.add(region_id)
            region = self.get(region_id)
            ordered.append(region)
            for child in region.children:
                walk(child)

        walk(root)
        return ordered

    def leaves(self, root: str) -> list[Region]:
        """The regions under the root that have no parts: one pack each."""
        return [region for region in self.tree(root) if not region.children and region.id != root]

    def ancestors(self, region_id: str) -> list[str]:
        """The ids above a region, nearest first."""
        found: list[str] = []
        parent = self.get(region_id).parent
        while parent is not None:
            if parent in found:
                raise GeofabrikError(f"{region_id} is its own ancestor")
            found.append(parent)
            parent = self.get(parent).parent
        return found

    def selection(self, root: str, only: list[str] | None = None) -> tuple[list[Region], list[Region]]:
        """What a build of the root makes: (every region of the manifest in tree order, the packs).

        With `only`, the packs are these regions and the manifest holds them and what is above them.
        """
        if self.get(root).parent is not None:
            raise GeofabrikError(
                f"{root} is a part of {self.get(root).parent}: a build is of a region without a parent "
                f"(a continent). To build only some regions, name them."
            )
        packs = self.leaves(root)
        if only is not None:
            wanted = list(dict.fromkeys(only))
            by_id = {region.id: region for region in packs}
            unknown = [region_id for region_id in wanted if region_id not in by_id]
            if unknown:
                raise GeofabrikError(
                    f"not a region without parts under {root}: {', '.join(unknown)} "
                    "(list_regions.py prints the ids)"
                )
            packs = [region for region in packs if region.id in set(wanted)]
        if not packs:
            raise GeofabrikError(f"{root} has no regions to build")
        kept = {root}
        for region in packs:
            kept.add(region.id)
            kept.update(self.ancestors(region.id))
        listed = [region for region in self.tree(root) if region.id in kept]
        for region in packs:
            west, south, east, north = region.bbox
            if west < -180 or east > 180 or south < -90 or north > 90:
                raise GeofabrikError(f"{region.id} has a polygon beyond the map's edge: {region.bbox}")
        return listed, packs
