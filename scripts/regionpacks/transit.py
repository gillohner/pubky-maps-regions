"""A region's passenger public transport tiles (`<region>.transit.pmtiles`).

Built from the same OpenStreetMap extract as `<region>.openmaptiles.pmtiles` and
`<region>.search.db`, with pyosmium, as a PMTiles version 3 archive of gzipped Mapbox Vector
Tiles (version 2) for zooms 6 to 14.

Each tile holds two layers:

- `transit_routes` (`LineString`): OSM passenger route relations (`train`, `subway`, `light_rail`,
  `monorail`, `tram`, `ferry`, `trolleybus`, `bus`), collapsed per `(way, mode)` and coalesced
  along contiguous segments with identical properties inside each tile, carrying `mode`, `ref`,
  `refs`, `colour` (normalized `#RRGGBB` when set), `minzoom`, `rel_id`, `name`, `from`, `to`,
  `operator` and (when multiple routes share the segment) compact `routes` JSON.
- `transit_stops` (`Point`): named stops (`railway=station|halt|tram_stop|subway_entrance`,
  `highway=bus_stop`, `amenity=ferry_terminal|bus_station`, and modal
  `public_transport=station|platform`), deduplicated per `(normalized name, mode)` within 150 m,
  carrying `osm_type`, `osm_id`, `name`, `mode`, `rank`, `minzoom`, `refs`, `rel_ids` and `seqs`
  (the stop's position in each of those lines).

Only `read_extract` needs pyosmium; MVT encoding, tiling and PMTiles writing use the Python
standard library alone.
"""
from __future__ import annotations

import gzip
import json
import math
import re
import struct
import time
from array import array
from collections import defaultdict
from pathlib import Path

from . import pmtiles, search
from .cut import MAX_FILE_BYTES, PackError, check_size, file_stem
from .tools import sha256_of

FORMAT = 1
SCHEMA = f"pubky-maps-transit@{FORMAT}"
PYOSMIUM = search.PYOSMIUM
NAME = "transit"
KIND = "transit"

MIN_ZOOM = 6
MAX_ZOOM = 14
TILE_EXTENT = 4096
TILE_BUFFER = 64

NODE, WAY, RELATION = search.NODE, search.WAY, search.RELATION

ROUTE_MODES = ("train", "subway", "light_rail", "monorail", "tram", "ferry", "trolleybus", "bus")
MODE_PRIORITY = {mode: index for index, mode in enumerate(ROUTE_MODES)}

_COACH_SERVICES = frozenset(("long_distance", "international", "coach"))
_COACH_BRAND_RE = re.compile(
    r"\b(?:flixbus|blablacar\s+bus|blablabus|ouibus|id\s*bus|eurolines|isilines|isilinies|"
    r"megabus|regiojet|student\s+agency|lufthansa\s+express\s+bus|(?:db\s+)?ic[- ]bus|"
    r"ecolines|sindbad|itabus|marino\s*bus|scottish\s+citylink|"
    r"alsa\s+coach|deutsche\s+touring|pinkbus|deinbus)\b",
    re.IGNORECASE,
)
_NATIONAL_EXACT = re.compile(r"^national\s+express(?:\s+(?:coach(?:es)?|airport))?$", re.IGNORECASE)
_COACH_MAX_SPAN_KM = 110.0
_PLATFORM_LABEL = re.compile(
    r"^(?:"
    r"(?:\d+[a-z]?|[a-z])(?:\s*[;/,\-–&]\s*(?:\d+[a-z]?|[a-z]))*"
    r"|(?:east|west|north|south)bound"
    r"|(?:(?:east|west|north|south)bound\s+)?(?:platforms?|gleis(?:e)?|quais?|kante|steige?|bahnsteig(?:e)?|"
    r"tracks?|bays?|stands?|voies?|binari[oa]?|peron(?:y)?|sp[åo]r)\s+"
    r"(?:\d+[a-z]?|[a-z])(?:\s*[;/,\-–&]\s*(?:\d+[a-z]?|[a-z]))*"
    r")$",
    re.IGNORECASE,
)
_HIGH_SPEED_PREFIX = re.compile(r"^(?:ICE|TGV|EC|IC|IR|RJ|RJX|EN|NJ|AVE|THA|EST|FX)\b", re.IGNORECASE)
_STOP_ROLES = frozenset(("stop", "stop_exit_only", "stop_entry_only", "platform",
                         "platform_exit_only", "platform_entry_only"))
_SKIP_WAY_ROLES = frozenset(("platform", "platform_exit_only", "platform_entry_only", "stop",
                             "stop_exit_only", "stop_entry_only"))

_DEDUP_METERS = 150.0
# A line's stop member that is no stop in the file itself (a stop position on the track, a numbered
# platform) counts for the nearest stop of the same name, else for the nearest stop at all. Stops of
# the line's own kinds go before the other kinds it can share a stop with.
_MEMBER_NAMED_METERS = 500.0
_ENTRANCE_PRIO = 8
_MEMBER_NEAREST_METERS = {"rail": 300.0, "subway": 300.0, "ferry": 300.0, "tram": 100.0, "bus": 100.0}
_MEMBER_GRID_DEG = 0.005
_STOP_KINDS = {  # line mode: (its own kinds of stop, other kinds)
    "train": (("rail",), ("subway",)), "monorail": (("rail",), ()), "light_rail": (("rail", "tram"), ("subway",)),
    "subway": (("subway",), ("rail",)), "tram": (("tram",), ("rail",)), "ferry": (("ferry",), ()),
    "trolleybus": (("bus",), ()), "bus": (("bus",), ()),
}
_DEDUP_GRID_DEG = 0.002
_MAX_LAT = 85.05112877980659
_MAX_REFS_LEN = 120
_MAX_ROUTES_PER_SEGMENT = 8
_MAX_LEAF_ENTRIES = 4096
_ROOT_BUDGET_BYTES = 16384

_HEX6 = re.compile(r"^#[0-9a-f]{6}$")
_HEX3 = re.compile(r"^#[0-9a-f]{3}$")
_REF_PARTS = re.compile(r"(\d+|\D+)")

_CSS_COLORS = {
    "aqua": "#00FFFF", "black": "#000000", "blue": "#0000FF", "brown": "#A52A2A",
    "coral": "#FF7F50", "crimson": "#DC143C", "cyan": "#00FFFF", "darkblue": "#00008B",
    "darkcyan": "#008B8B", "darkgray": "#A9A9A9", "darkgreen": "#006400", "darkgrey": "#A9A9A9",
    "darkmagenta": "#8B008B", "darkolivegreen": "#556B2F", "darkorange": "#FF8C00",
    "darkorchid": "#9932CC", "darkred": "#8B0000", "darkslateblue": "#483D8B",
    "darkslategray": "#2F4F4F", "darkslategrey": "#2F4F4F", "darkturquoise": "#00CED1",
    "darkviolet": "#9400D3", "deeppink": "#FF1493", "deepskyblue": "#00BFFF",
    "dimgray": "#696969", "dimgrey": "#696969", "dodgerblue": "#1E90FF",
    "firebrick": "#B22222", "forestgreen": "#228B22", "fuchsia": "#FF00FF", "gold": "#FFD700",
    "goldenrod": "#DAA520", "gray": "#808080", "green": "#008000", "greenyellow": "#ADFF2F",
    "grey": "#808080", "hotpink": "#FF69B4", "indianred": "#CD5C5C", "indigo": "#4B0082",
    "khaki": "#F0E68C", "lavender": "#E6E6FA", "lightblue": "#ADD8E6", "lightcoral": "#F08080",
    "lightcyan": "#E0FFFF", "lightgray": "#D3D3D3", "lightgreen": "#90EE90",
    "lightgrey": "#D3D3D3", "lightpink": "#FFB6C1", "lightsalmon": "#FFA07A",
    "lightseagreen": "#20B2AA", "lightskyblue": "#87CEFA", "lightsteelblue": "#B0C4DE",
    "lime": "#00FF00", "limegreen": "#32CD32", "magenta": "#FF00FF", "maroon": "#800000",
    "mediumblue": "#0000CD", "mediumorchid": "#BA55D3", "mediumpurple": "#9370DB",
    "mediumseagreen": "#3CB371", "mediumslateblue": "#7B68EE", "mediumturquoise": "#48D1CC",
    "mediumvioletred": "#C71585", "midnightblue": "#191970", "navy": "#000080",
    "olive": "#808000", "olivedrab": "#6B8E23", "orange": "#FFA500", "orangered": "#FF4500",
    "orchid": "#DA70D6", "palegreen": "#98FB98", "paleturquoise": "#AFEEEE",
    "peru": "#CD853F", "pink": "#FFC0CB", "plum": "#DDA0DD", "purple": "#800080",
    "rebeccapurple": "#663399", "red": "#FF0000", "rosybrown": "#BC8F8F",
    "royalblue": "#4169E1", "saddlebrown": "#8B4513", "salmon": "#FA8072",
    "sandybrown": "#F4A460", "seagreen": "#2E8B57", "sienna": "#A0522D", "silver": "#C0C0C0",
    "skyblue": "#87CEEB", "slateblue": "#6A5ACD", "slategray": "#708090",
    "slategrey": "#708090", "springgreen": "#00FF7F", "steelblue": "#4682B4",
    "tan": "#D2B48C", "teal": "#008080", "thistle": "#D8BFD8", "tomato": "#FF6347",
    "turquoise": "#40E0D0", "violet": "#EE82EE", "white": "#FFFFFF", "yellow": "#FFFF00",
    "yellowgreen": "#9ACD32",
}


# Tag normalization

def normalize_colour(raw: str | None) -> str | None:
    """Normalizes an OSM `colour` tag into uppercase `#RRGGBB`, or None when invalid."""
    text = search.clean(raw, 64)
    if text is None:
        return None
    for part in text.split(";"):
        token = part.strip().lower()
        if not token:
            continue
        if _HEX6.fullmatch(token):
            return token.upper()
        if _HEX3.fullmatch(token):
            return ("#" + "".join(ch * 2 for ch in token[1:])).upper()
        named = _CSS_COLORS.get(token)
        if named is not None:
            return named
    return None


def _is_inactive(tags: dict[str, str]) -> bool:
    for key in ("disused", "abandoned", "construction", "proposed"):
        if tags.get(key, "").strip().lower() in ("yes", "true", "1"):
            return True
    state = tags.get("state", "").strip().lower()
    if state in ("proposed", "construction", "abandoned", "disused"):
        return True
    for key in ("railway", "highway"):
        if tags.get(key, "").strip().lower() in ("abandoned", "disused", "proposed", "construction"):
            return True
    return False


def route_minzoom(mode: str, tags: dict[str, str], ref: str) -> int:
    """Zoom level at which a route of `mode` first appears."""
    if mode in ("subway", "ferry"):
        return 6
    if mode == "train":
        service = tags.get("service", "").strip().lower()
        if (service in ("high_speed", "long_distance")
                or tags.get("highspeed", "").strip().lower() == "yes"
                or (ref and _HIGH_SPEED_PREFIX.match(ref))):
            return 6
        return 8
    if mode in ("light_rail", "monorail"):
        return 10
    if mode == "tram":
        return 11
    return 13


def _ref_sort_key(ref: str) -> tuple:
    if not ref:
        return ((1, ""),)
    parts: list[tuple[int, int | str]] = []
    for token in _REF_PARTS.findall(ref):
        if token.isdigit():
            parts.append((0, int(token)))
        else:
            parts.append((1, token.lower()))
    return tuple(parts)


def is_coach_bus(tags: dict[str, str]) -> bool:
    """Returns True when a `route=bus` relation is a long-distance coach by `service` or brand."""
    for token in tags.get("service", "").split(";"):
        if token.strip().lower() in _COACH_SERVICES:
            return True
    for key in ("network", "operator"):
        raw = tags.get(key, "")
        for part in raw.split(";"):
            token = part.strip()
            if not token:
                continue
            if _COACH_BRAND_RE.search(token) or _NATIONAL_EXACT.fullmatch(token):
                return True
    return False


def _route_span_km(way_ids: list[int], ways: dict[int, array]) -> float:
    min_lat = min_lon = 2_000_000_000
    max_lat = max_lon = -2_000_000_000
    has_pt = False
    for wid in way_ids:
        pts = ways.get(wid)
        if pts is None:
            continue
        for i in range(0, len(pts), 2):
            lat, lon = pts[i], pts[i + 1]
            if lat < min_lat:
                min_lat = lat
            if lat > max_lat:
                max_lat = lat
            if lon < min_lon:
                min_lon = lon
            if lon > max_lon:
                max_lon = lon
            has_pt = True
    if not has_pt:
        return 0.0
    cos_lat = max(0.01, math.cos(math.radians(((min_lat + max_lat) * 0.5) / 1e7)))
    dlat_km = (max_lat - min_lat) / 1e7 * 111.32
    dlon_km = (max_lon - min_lon) / 1e7 * 111.32 * cos_lat
    return math.hypot(dlat_km, dlon_km)


def stop_kind_of(
    tags: dict[str, str],
    route_modes: set[str] | None = None,
    name: str | None = None,
) -> tuple[str, int, int] | None:
    """(mode, kind_priority, base_rank) for a stop element, or None when not a transit stop.

    Lower `kind_priority` wins when deduplicating stops with the same normalized name and mode:
    primary OSM stop elements (`railway=station|halt`, `amenity=ferry_terminal|bus_station`,
    `railway=tram_stop`, `highway=bus_stop`) before `public_transport=station|platform`, and
    entrances last. Numbered/labelled standalone `public_transport=platform` items are skipped.
    """
    if _is_inactive(tags):
        return None
    railway = tags.get("railway", "").strip().lower()
    highway = tags.get("highway", "").strip().lower()
    amenity = tags.get("amenity", "").strip().lower()
    pt = tags.get("public_transport", "").strip().lower()
    station = tags.get("station", "").strip().lower()

    if railway == "station":
        if station == "subway" or (tags.get("subway", "").strip().lower() == "yes"
                                   and tags.get("train", "").strip().lower() != "yes"):
            return "subway", 0, 1
        if station == "light_rail":
            return "rail", 0, 1
        if tags.get("tram", "").strip().lower() == "yes" and tags.get("train", "").strip().lower() != "yes":
            return "tram", 0, 1
        return "rail", 0, 1
    if railway == "halt":
        return "rail", 1, 2
    if amenity == "ferry_terminal":
        return "ferry", 2, 1
    if amenity == "bus_station":
        return "bus", 3, 2
    if railway == "tram_stop":
        return "tram", 4, 2
    if highway == "bus_stop":
        return "bus", 5, 3
    if pt in ("station", "platform"):
        plat_name = name if name is not None else tags.get("name")
        if pt == "platform" and plat_name is not None and _PLATFORM_LABEL.fullmatch(plat_name.strip()):
            return None
        mode = _mode_from_pt_tags(tags, route_modes)
        if mode is not None:
            prio = 6 if pt == "station" else 7
            rank = 2 if pt == "station" else 3
            return mode, prio, rank
    if railway == "subway_entrance":
        return "subway", _ENTRANCE_PRIO, 2
    return None


def _mode_from_pt_tags(tags: dict[str, str], route_modes: set[str] | None) -> str | None:
    for tag, mode in (("subway", "subway"), ("train", "rail"), ("light_rail", "rail"), ("monorail", "rail"),
                      ("tram", "tram"), ("ferry", "ferry"), ("trolleybus", "bus"), ("bus", "bus")):
        if tags.get(tag, "").strip().lower() == "yes":
            return mode
    if route_modes:
        for rmode in ROUTE_MODES:
            if rmode in route_modes:
                if rmode in ("train", "light_rail", "monorail"):
                    return "rail"
                if rmode == "trolleybus":
                    return "bus"
                return rmode
    return None


def stop_minzoom(mode: str, rank: int) -> int:
    if rank <= 1:
        return 10
    if rank == 2:
        return 12
    return 13


# Geometry & MVT v2 encoding

def project(lat_e7: int, lon_e7: int) -> tuple[float, float]:
    """Web Mercator unit coordinates `(wx, wy)` in `[0, 1]` from `1e-7` degrees."""
    lat = max(-_MAX_LAT, min(_MAX_LAT, lat_e7 / 1e7))
    lon = max(-180.0, min(180.0, lon_e7 / 1e7))
    wx = (lon + 180.0) / 360.0
    sin_lat = math.sin(math.radians(lat))
    wy = 0.5 - math.log((1.0 + sin_lat) / (1.0 - sin_lat)) / (4.0 * math.pi)
    return max(0.0, min(1.0 - 1e-12, wx)), max(0.0, min(1.0 - 1e-12, wy))


def simplify_line(points: list[tuple[float, float]], tolerance: float) -> list[tuple[float, float]]:
    """Iterative Ramer-Douglas-Peucker simplification."""
    n = len(points)
    if n <= 2 or tolerance <= 0.0:
        return points
    tol_sq = tolerance * tolerance
    keep = bytearray(n)
    keep[0] = 1
    keep[-1] = 1
    stack = [(0, n - 1)]
    while stack:
        start, end = stack.pop()
        if end - start <= 1:
            continue
        ax, ay = points[start]
        bx, by = points[end]
        dx, dy = bx - ax, by - ay
        seg_len_sq = dx * dx + dy * dy
        max_d2 = -1.0
        best = -1
        for i in range(start + 1, end):
            px, py = points[i]
            if seg_len_sq == 0.0:
                d2 = (px - ax) ** 2 + (py - ay) ** 2
            else:
                t = ((px - ax) * dx + (py - ay) * dy) / seg_len_sq
                if t <= 0.0:
                    d2 = (px - ax) ** 2 + (py - ay) ** 2
                elif t >= 1.0:
                    d2 = (px - bx) ** 2 + (py - by) ** 2
                else:
                    cx, cy = ax + t * dx, ay + t * dy
                    d2 = (px - cx) ** 2 + (py - cy) ** 2
            if d2 > max_d2:
                max_d2 = d2
                best = i
        if max_d2 > tol_sq and best != -1:
            keep[best] = 1
            stack.append((start, best))
            stack.append((best, end))
    return [points[i] for i in range(n) if keep[i]]


def _clip_segment(x0: float, y0: float, x1: float, y1: float,
                  lo: float, hi: float) -> tuple[float, float, float, float] | None:
    """Liang-Barsky segment clip against square `[lo, hi] x [lo, hi]`."""
    dx = x1 - x0
    dy = y1 - y0
    t0, t1 = 0.0, 1.0
    for p, q in ((-dx, x0 - lo), (dx, hi - x0), (-dy, y0 - lo), (dy, hi - y0)):
        if p == 0.0:
            if q < 0.0:
                return None
        else:
            r = q / p
            if p < 0.0:
                if r > t1:
                    return None
                if r > t0:
                    t0 = r
            else:
                if r < t0:
                    return None
                if r < t1:
                    t1 = r
    return x0 + t0 * dx, y0 + t0 * dy, x0 + t1 * dx, y0 + t1 * dy


def _clip_polyline_to_tile(gpts: list[tuple[float, float]], ox: float, oy: float,
                           lo: float, hi: float) -> list[list[tuple[int, int]]]:
    parts: list[list[tuple[int, int]]] = []
    cur: list[tuple[int, int]] = []
    for i in range(len(gpts) - 1):
        ax, ay = gpts[i][0] - ox, gpts[i][1] - oy
        bx, by = gpts[i + 1][0] - ox, gpts[i + 1][1] - oy
        clipped = _clip_segment(ax, ay, bx, by, lo, hi)
        if clipped is None:
            if len(cur) >= 2:
                parts.append(cur)
            cur = []
            continue
        cx0, cy0, cx1, cy1 = clipped
        p0 = (round(cx0), round(cy0))
        p1 = (round(cx1), round(cy1))
        if not cur:
            cur.append(p0)
        elif cur[-1] != p0:
            # Segment entered at a different clipped point than previous segment ended.
            if len(cur) >= 2:
                parts.append(cur)
            cur = [p0]
        if p1 != cur[-1]:
            cur.append(p1)
    if len(cur) >= 2:
        parts.append(cur)
    return parts


def coalesce_lines(segments: list[list[tuple[int, int]]]) -> list[list[tuple[int, int]]]:
    """Merges contiguous polylines sharing endpoints within a tile into longer LineStrings."""
    if len(segments) <= 1:
        return segments
    endpoints: dict[tuple[int, int], list[int]] = defaultdict(list)
    active = [True] * len(segments)
    for idx, seg in enumerate(segments):
        endpoints[seg[0]].append(idx)
        if seg[-1] != seg[0]:
            endpoints[seg[-1]].append(idx)

    merged: list[list[tuple[int, int]]] = []
    for idx in range(len(segments)):
        if not active[idx]:
            continue
        active[idx] = False
        chain = list(segments[idx])
        # Extend forward from chain[-1], then backward from chain[0].
        for extend_end in (True, False):
            while True:
                target = chain[-1] if extend_end else chain[0]
                nxt_idx = None
                for cand in endpoints.get(target, ()):
                    if active[cand]:
                        nxt_idx = cand
                        break
                if nxt_idx is None:
                    break
                active[nxt_idx] = False
                other = segments[nxt_idx]
                if extend_end:
                    if other[0] == target:
                        chain.extend(other[1:])
                    else:
                        chain.extend(reversed(other[:-1]))
                else:
                    if other[-1] == target:
                        chain = other[:-1] + chain
                    else:
                        chain = list(reversed(other[1:])) + chain
        if len(chain) >= 2:
            merged.append(chain)
    return merged


def _varint(value: int) -> bytes:
    out = bytearray()
    while value >= 0x80:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def _zigzag(value: int) -> int:
    return (value << 1) ^ (value >> 31)


def _pb_varint(field: int, value: int, out: bytearray) -> None:
    out += _varint((field << 3) | 0)
    out += _varint(value)


def _pb_bytes(field: int, data: bytes, out: bytearray) -> None:
    out += _varint((field << 3) | 2)
    out += _varint(len(data))
    out += data


def _encode_value(value) -> bytes:
    buf = bytearray()
    if isinstance(value, bool):
        _pb_varint(7, 1 if value else 0, buf)
    elif isinstance(value, int):
        if value >= 0:
            _pb_varint(4, value, buf)
        else:
            _pb_varint(6, (value << 1) ^ (value >> 63), buf)
    elif isinstance(value, float):
        buf += _varint((3 << 3) | 1)
        buf += struct.pack("<d", value)
    else:
        _pb_bytes(1, str(value).encode("utf-8"), buf)
    return bytes(buf)


def _encode_point_geom(x: int, y: int) -> bytes:
    buf = bytearray()
    buf += _varint((1 << 3) | 1)  # MoveTo(1)
    buf += _varint(_zigzag(x))
    buf += _varint(_zigzag(y))
    return bytes(buf)


def _encode_lines_geom(parts: list[list[tuple[int, int]]]) -> bytes:
    buf = bytearray()
    cx = cy = 0
    for part in parts:
        # Deduplicate consecutive identical vertices.
        pts = [part[0]]
        for pt in part[1:]:
            if pt != pts[-1]:
                pts.append(pt)
        if len(pts) < 2:
            continue
        buf += _varint((1 << 3) | 1)  # MoveTo(1)
        x0, y0 = pts[0]
        buf += _varint(_zigzag(x0 - cx))
        buf += _varint(_zigzag(y0 - cy))
        cx, cy = x0, y0
        buf += _varint(((len(pts) - 1) << 3) | 2)  # LineTo(n-1)
        for px, py in pts[1:]:
            buf += _varint(_zigzag(px - cx))
            buf += _varint(_zigzag(py - cy))
            cx, cy = px, py
    return bytes(buf)


def encode_layer(name: str, features: list[tuple[int, int, dict, bytes]]) -> bytes:
    """Encodes one MVT v2 layer from `(feature_id, geom_type, properties, geometry_bytes)` items."""
    if not features:
        return b""
    keys: dict[str, int] = {}
    values: dict[tuple[type, object], tuple[int, bytes]] = {}
    layer_buf = bytearray()
    _pb_bytes(1, name.encode("utf-8"), layer_buf)

    for fid, geom_type, props, geom in features:
        if not geom:
            continue
        tags_buf = bytearray()
        for k, v in props.items():
            if v is None or v == "":
                continue
            k_idx = keys.get(k)
            if k_idx is None:
                k_idx = len(keys)
                keys[k] = k_idx
            v_key = (type(v), v)
            v_entry = values.get(v_key)
            if v_entry is None:
                v_entry = (len(values), _encode_value(v))
                values[v_key] = v_entry
            tags_buf += _varint(k_idx)
            tags_buf += _varint(v_entry[0])
        feat_buf = bytearray()
        _pb_varint(1, fid, feat_buf)
        if tags_buf:
            _pb_bytes(2, bytes(tags_buf), feat_buf)
        _pb_varint(3, geom_type, feat_buf)
        _pb_bytes(4, geom, feat_buf)
        _pb_bytes(2, bytes(feat_buf), layer_buf)

    for k in keys:
        _pb_bytes(3, k.encode("utf-8"), layer_buf)
    for _, v_bytes in values.values():
        _pb_bytes(4, v_bytes, layer_buf)
    _pb_varint(5, TILE_EXTENT, layer_buf)
    _pb_varint(15, 2, layer_buf)
    return bytes(layer_buf)


def encode_tile(layers: list[tuple[str, list[tuple[int, int, dict, bytes]]]]) -> bytes:
    """Encodes an MVT v2 `Tile` protobuf."""
    tile_buf = bytearray()
    for name, features in layers:
        if features:
            encoded = encode_layer(name, features)
            if encoded:
                _pb_bytes(3, encoded, tile_buf)
    return bytes(tile_buf)


# PMTiles v3 encoding

def tile_id(z: int, x: int, y: int) -> int:
    """Hilbert curve PMTiles v3 tile ID for `(z, x, y)`."""
    id_ = ((1 << (2 * z)) - 1) // 3
    px, py = x, y
    s = (1 << z) >> 1
    while s > 0:
        rx = 1 if (px & s) else 0
        ry = 1 if (py & s) else 0
        id_ += s * s * ((3 * rx) ^ ry)
        if ry == 0:
            if rx == 1:
                px = s - 1 - px
                py = s - 1 - py
            px, py = py, px
        s >>= 1
    return id_


def _encode_directory(entries: list[tuple[int, int, int, int]]) -> bytes:
    """Encodes PMTiles v3 directory entries `(tile_id, offset, length, run_length)`."""
    buf = bytearray(_varint(len(entries)))
    last_id = 0
    for tid, _, _, _ in entries:
        buf += _varint(tid - last_id)
        last_id = tid
    for _, _, _, run in entries:
        buf += _varint(run)
    for _, _, ln, _ in entries:
        buf += _varint(ln)
    last_end = None
    for _, off, ln, run in entries:
        if run > 0 and last_end is not None and off == last_end:
            buf += _varint(0)
        else:
            buf += _varint(off + 1)
        last_end = off + ln if run > 0 else None
    return bytes(buf)


def write_pmtiles(path: Path, tiles: dict[tuple[int, int, int], bytes], metadata: dict,
                  bounds: tuple[float, float, float, float]) -> int:
    """Writes a clustered, gzipped PMTiles v3 archive and returns `addressed_tiles`."""
    if not tiles:
        # At least one tile is required so header min_zoom/max_zoom satisfy `pmtiles verify`.
        west, south, east, north = bounds
        clat = max(-_MAX_LAT, min(_MAX_LAT, (south + north) * 0.5))
        clon = max(-180.0, min(180.0, (west + east) * 0.5))
        wx, wy = project(round(clat * 1e7), round(clon * 1e7))
        n = 1 << MIN_ZOOM
        tiles = {(MIN_ZOOM, min(n - 1, int(wx * n)), min(n - 1, int(wy * n))): b""}

    ordered = sorted((tile_id(z, x, y), z, x, y, raw) for (z, x, y), raw in tiles.items())
    min_zoom = min(item[1] for item in ordered)
    max_zoom = max(item[1] for item in ordered)

    tile_blobs: list[bytes] = []
    blob_offsets: dict[bytes, tuple[int, int]] = {}
    data_len = 0
    raw_entries: list[tuple[int, int, int]] = []
    for tid, _, _, _, raw in ordered:
        gz = gzip.compress(raw, compresslevel=6, mtime=0)
        loc = blob_offsets.get(gz)
        if loc is None:
            loc = (data_len, len(gz))
            blob_offsets[gz] = loc
            tile_blobs.append(gz)
            data_len += len(gz)
        raw_entries.append((tid, loc[0], loc[1]))

    # Run-length encode contiguous tiles sharing the same blob.
    entries: list[tuple[int, int, int, int]] = []
    for tid, off, ln in raw_entries:
        if entries and entries[-1][0] + entries[-1][3] == tid and entries[-1][1] == off and entries[-1][2] == ln:
            prev_tid, prev_off, prev_ln, prev_run = entries[-1]
            entries[-1] = (prev_tid, prev_off, prev_ln, prev_run + 1)
        else:
            entries.append((tid, off, ln, 1))

    meta_gz = gzip.compress(json.dumps(metadata, sort_keys=True, separators=(",", ":")).encode("utf-8"),
                            compresslevel=6, mtime=0)

    root_gz = gzip.compress(_encode_directory(entries), compresslevel=6, mtime=0)
    leaves_blob = b""
    if pmtiles.HEADER_BYTES + len(root_gz) + len(meta_gz) > _ROOT_BUDGET_BYTES and len(entries) > 1:
        leaf_size = max(_MAX_LEAF_ENTRIES, math.ceil(len(entries) / _MAX_LEAF_ENTRIES))
        while True:
            leaf_chunks: list[bytes] = []
            root_entries: list[tuple[int, int, int, int]] = []
            leaf_off = 0
            for start in range(0, len(entries), leaf_size):
                chunk = entries[start:start + leaf_size]
                chunk_gz = gzip.compress(_encode_directory(chunk), compresslevel=6, mtime=0)
                root_entries.append((chunk[0][0], leaf_off, len(chunk_gz), 0))
                leaf_chunks.append(chunk_gz)
                leaf_off += len(chunk_gz)
            candidate_root = gzip.compress(_encode_directory(root_entries), compresslevel=6, mtime=0)
            if pmtiles.HEADER_BYTES + len(candidate_root) + len(meta_gz) <= _ROOT_BUDGET_BYTES or leaf_size >= len(entries):
                root_gz = candidate_root
                leaves_blob = b"".join(leaf_chunks)
                break
            leaf_size *= 2

    root_off = pmtiles.HEADER_BYTES
    meta_off = root_off + len(root_gz)
    leaves_off = (meta_off + len(meta_gz)) if leaves_blob else 0
    data_off = meta_off + len(meta_gz) + len(leaves_blob)

    west, south, east, north = bounds
    west = max(-180.0, min(180.0, west))
    east = max(-180.0, min(180.0, east))
    south = max(-_MAX_LAT, min(_MAX_LAT, south))
    north = max(-_MAX_LAT, min(_MAX_LAT, north))
    cw = round(((west + east) * 0.5) * 1e7)
    cs = round(((south + north) * 0.5) * 1e7)
    cz = min(max_zoom, max(min_zoom, (min_zoom + max_zoom) // 2))

    header = b"PMTiles\x03" + struct.pack(
        "<11Q6B4iBii",
        root_off, len(root_gz),
        meta_off, len(meta_gz),
        leaves_off, len(leaves_blob),
        data_off, data_len,
        len(ordered),
        len(entries),
        len(tile_blobs),
        1,  # clustered
        2,  # internal compression: gzip
        2,  # tile compression: gzip
        1,  # tile type: mvt
        min_zoom,
        max_zoom,
        round(west * 1e7), round(south * 1e7), round(east * 1e7), round(north * 1e7),
        cz, cw, cs,
    )
    assert len(header) == pmtiles.HEADER_BYTES
    with Path(path).open("wb") as file:
        file.write(header)
        file.write(root_gz)
        file.write(meta_gz)
        if leaves_blob:
            file.write(leaves_blob)
        for blob in tile_blobs:
            file.write(blob)
    return len(ordered)


# Reading the extract

def _tags(element) -> dict[str, str]:
    return {tag.k: tag.v for tag in element.tags}


def _way_points(nodes) -> array | None:
    points = array("i")
    for node in nodes:
        location = node.location
        if location.valid():
            points.append(location.y)
            points.append(location.x)
    return points if len(points) >= 4 else None


def _centre(points: array) -> tuple[int, int]:
    count = len(points) // 2
    if count > 1 and points[0] == points[-2] and points[1] == points[-1]:
        count -= 1
    return round(sum(points[0:2 * count:2]) / count), round(sum(points[1:2 * count:2]) / count)


def read_extract(pbf: Path) -> dict:
    """Reads passenger transit routes, ways and stops from an OpenStreetMap extract with pyosmium."""
    try:
        import osmium
        from osmium.version import pyosmium_release
    except ImportError as error:
        raise PackError(f"the transit file needs pyosmium {PYOSMIUM} "
                        f"(pip install --no-deps --require-hashes -r requirements-search.txt): {error}") from error
    if pyosmium_release != PYOSMIUM:
        raise PackError(f"the transit file is built with pyosmium {PYOSMIUM}, and this is pyosmium {pyosmium_release}")

    reader = osmium.io.Reader(str(pbf))
    try:
        data = reader.header().get("osmosis_replication_timestamp")
    finally:
        reader.close()
    if not data:
        raise PackError(f"{Path(pbf).name} does not say how old its OpenStreetMap data is: it has no replication time")

    routes: dict[int, dict] = {}
    way_routes: dict[int, list[int]] = defaultdict(list)
    # Stop member -> {route relation: position among that relation's stop members}.
    node_routes: dict[int, dict[int, int]] = defaultdict(dict)
    stop_way_routes: dict[int, dict[int, int]] = defaultdict(dict)

    # Pass 1: route relations only (fast scan at end of PBF).
    rel_filter = osmium.filter.TagFilter(("type", "route"))
    for rel in osmium.FileProcessor(str(pbf), osmium.osm.osm_entity_bits.RELATION).with_filter(rel_filter):
        tags = _tags(rel)
        mode = tags.get("route", "").strip().lower()
        if mode not in MODE_PRIORITY or _is_inactive(tags):
            continue
        if mode == "bus" and is_coach_bus(tags):
            continue
        ref = search.clean(tags.get("ref"), 32) or ""
        name = search.clean(tags.get("name"), 120) or ""
        from_stop = search.clean(tags.get("from"), 80) or ""
        to_stop = search.clean(tags.get("to"), 80) or ""
        operator = search.clean(tags.get("operator"), 80) or search.clean(tags.get("network"), 80) or ""
        colour = normalize_colour(tags.get("colour") or tags.get("color")) or ""
        minzoom = route_minzoom(mode, tags, ref)

        routes[rel.id] = {
            "rel_id": rel.id,
            "mode": mode,
            "ref": ref,
            "name": name,
            "from": from_stop,
            "to": to_stop,
            "operator": operator,
            "colour": colour,
            "minzoom": minzoom,
            "service": tags.get("service", "").strip().lower(),
            "way_ids": [],
            "stop_refs": [],
        }
        seen_ways: set[int] = set()
        seq = 0
        for member in rel.members:
            role = (member.role or "").strip().lower()
            if member.type == "w":
                if role in _SKIP_WAY_ROLES or role.startswith("platform") or role.startswith("stop"):
                    if rel.id not in stop_way_routes[member.ref]:
                        stop_way_routes[member.ref][rel.id] = seq
                        seq += 1
                elif member.ref not in seen_ways:
                    seen_ways.add(member.ref)
                    way_routes[member.ref].append(rel.id)
                    routes[rel.id]["way_ids"].append(member.ref)
            elif member.type == "n":
                if (role in _STOP_ROLES or role == "" or role.startswith("platform")
                        or role.startswith("stop")) and rel.id not in node_routes[member.ref]:
                    node_routes[member.ref][rel.id] = seq
                    seq += 1
                    routes[rel.id]["stop_refs"].append(member.ref)

    # Pass 2: ways belonging to route relations.
    ways: dict[int, array] = {}
    if way_routes:
        way_proc = (osmium.FileProcessor(str(pbf))
                    .with_locations()
                    .with_filter(osmium.filter.EntityFilter(osmium.osm.WAY))
                    .with_filter(osmium.filter.IdFilter(list(way_routes))))
        for item in way_proc:
            pts = _way_points(item.nodes)
            if pts is not None:
                ways[item.id] = pts

    # Drop untagged long-distance bus coach routes spanning > 110 km (unless explicitly regional).
    dropped_bus_rels = {
        rid for rid, route in routes.items()
        if route["mode"] == "bus"
        and route["service"] != "regional"
        and _route_span_km(route["way_ids"], ways) > _COACH_MAX_SPAN_KM
    }
    for route in routes.values():
        del route["service"]
        del route["way_ids"]
    if dropped_bus_rels:
        for rid in dropped_bus_rels:
            del routes[rid]
        for wid in list(way_routes):
            way_routes[wid] = [rid for rid in way_routes[wid] if rid not in dropped_bus_rels]
            if not way_routes[wid]:
                del way_routes[wid]
        for seqs in (*node_routes.values(), *stop_way_routes.values()):
            for rid in dropped_bus_rels & seqs.keys():
                del seqs[rid]
        for wid in list(ways):
            if wid not in way_routes:
                del ways[wid]

    # Pass 3: transit stops (nodes and closed-way stations/platforms).
    stops: list[dict] = []
    stop_filter = osmium.filter.TagFilter(
        ("railway", "station"),
        ("railway", "halt"),
        ("railway", "tram_stop"),
        ("railway", "subway_entrance"),
        ("highway", "bus_stop"),
        ("amenity", "ferry_terminal"),
        ("amenity", "bus_station"),
        ("public_transport", "station"),
        ("public_transport", "platform"),
    )
    stop_names_by_node: dict[int, str] = {}
    stop_proc = (osmium.FileProcessor(str(pbf), osmium.osm.osm_entity_bits.NODE | osmium.osm.osm_entity_bits.WAY)
                 .with_locations()
                 .with_filter(stop_filter))
    for item in stop_proc:
        tags = _tags(item)
        name = search.clean(tags.get("name"), search.MAX_TEXT)
        if item.is_node():
            loc = item.location
            if not loc.valid():
                continue
            if name is not None:
                stop_names_by_node[item.id] = name
            else:
                continue
            seqs = node_routes.get(item.id, {})
            rmodes = {routes[rid]["mode"] for rid in seqs}
            kind = stop_kind_of(tags, rmodes, name=name)
            if kind is None:
                continue
            osm_type, osm_id, lat_e7, lon_e7 = NODE, item.id, loc.y, loc.x
        elif item.is_way():
            if name is None:
                continue
            pts = _way_points(item.nodes)
            if pts is None or pts[0] != pts[-2] or pts[1] != pts[-1]:
                continue
            seqs = stop_way_routes.get(item.id, {})
            rmodes = {routes[rid]["mode"] for rid in seqs}
            kind = stop_kind_of(tags, rmodes, name=name)
            if kind is None:
                continue
            osm_type, osm_id = WAY, item.id
            lat_e7, lon_e7 = _centre(pts)
        else:
            continue
        mode, prio, rank = kind
        stops.append({
            "osm_type": osm_type,
            "osm_id": osm_id,
            "name": name,
            "nname": search.normalize(name),
            "mode": mode,
            "prio": prio,
            "rank": rank,
            "lat": lat_e7,
            "lon": lon_e7,
            "seqs": dict(seqs),
        })

    # Pass 4: the lines' other stop members, which the file has no stop for.
    members: list[dict] = []
    known = {(stop["osm_type"], stop["osm_id"]) for stop in stops}
    loose_nodes = [nid for nid, seqs in node_routes.items() if seqs and (NODE, nid) not in known]
    loose_ways = [wid for wid, seqs in stop_way_routes.items() if seqs and (WAY, wid) not in known]
    if loose_nodes:
        for item in (osmium.FileProcessor(str(pbf), osmium.osm.osm_entity_bits.NODE)
                     .with_filter(osmium.filter.IdFilter(loose_nodes))):
            if item.location.valid():
                members.append({"nname": search.normalize(item.tags.get("name", "")), "lat": item.location.y,
                                "lon": item.location.x, "seqs": node_routes[item.id]})
    if loose_ways:
        for item in (osmium.FileProcessor(str(pbf))
                     .with_locations()
                     .with_filter(osmium.filter.EntityFilter(osmium.osm.WAY))
                     .with_filter(osmium.filter.IdFilter(loose_ways))):
            pts = _way_points(item.nodes)
            if pts is not None:
                lat_e7, lon_e7 = _centre(pts)
                members.append({"nname": search.normalize(item.tags.get("name", "")), "lat": lat_e7,
                                "lon": lon_e7, "seqs": stop_way_routes[item.id]})

    # Fill missing `from`/`to` on route relations from first/last named stop member.
    for route in routes.values():
        if not route["from"] or not route["to"]:
            named_stops = [stop_names_by_node[nid] for nid in route["stop_refs"] if nid in stop_names_by_node]
            if named_stops:
                if not route["from"]:
                    route["from"] = named_stops[0][:80].rstrip()
                if not route["to"]:
                    route["to"] = named_stops[-1][:80].rstrip()
        del route["stop_refs"]

    return {
        "data": data,
        "routes": routes,
        "way_routes": dict(way_routes),
        "ways": ways,
        "stops": stops,
        "members": members,
    }


# Deduplication and tile rendering

def _add_seqs(stop: dict, seqs: dict[int, int]) -> None:
    for rid, seq in seqs.items():
        stop["seqs"][rid] = min(seq, stop["seqs"].get(rid, seq))


def _attach_members(kept: list[dict], members: list[dict], routes: dict[int, dict]) -> None:
    """Gives each line's stop members without a stop of their own to the stop they belong to."""
    grid: dict[tuple[int, int], list[dict]] = defaultdict(list)
    for stop in kept:
        if stop["prio"] < _ENTRANCE_PRIO:
            grid[(math.floor(stop["lat"] / 1e7 / _MEMBER_GRID_DEG),
                  math.floor(stop["lon"] / 1e7 / _MEMBER_GRID_DEG))].append(stop)
    for member in members:
        lat, lon = member["lat"] / 1e7, member["lon"] / 1e7
        cos_lat = max(0.01, math.cos(math.radians(lat)))
        cy, cx = math.floor(lat / _MEMBER_GRID_DEG), math.floor(lon / _MEMBER_GRID_DEG)
        dx_max = math.ceil(_MEMBER_NAMED_METERS / (_MEMBER_GRID_DEG * search.METERS_PER_DEGREE * cos_lat))
        near = []
        for dy in (-1, 0, 1):
            for dx in range(-dx_max, dx_max + 1):
                for stop in grid.get((cy + dy, cx + dx), ()):
                    metres = math.hypot(lat - stop["lat"] / 1e7, (lon - stop["lon"] / 1e7) * cos_lat) * search.METERS_PER_DEGREE
                    if metres <= _MEMBER_NAMED_METERS:
                        near.append((metres, stop["osm_type"], stop["osm_id"], stop))
        near.sort(key=lambda item: item[:3])
        by_mode: dict[str, dict[int, int]] = defaultdict(dict)
        for rid, seq in member["seqs"].items():
            if rid in routes:
                by_mode[routes[rid]["mode"]][rid] = seq
        for mode, seqs in by_mode.items():
            own, others = _STOP_KINDS[mode]
            limit = max(_MEMBER_NEAREST_METERS[kind] for kind in own)
            named = [item for item in near if member["nname"] and item[3]["nname"] == member["nname"]]
            close = [item for item in near if item[0] <= min(limit, _MEMBER_NEAREST_METERS[item[3]["mode"]])]
            # `near` is sorted by distance, so the first match is the nearest.
            match = next((item[3] for items in (named, close) for kinds in (own, others)
                          for item in items if item[3]["mode"] in kinds), None)
            if match is not None:
                _add_seqs(match, seqs)


def deduplicate_stops(stops: list[dict], routes: dict[int, dict], members: list[dict] = ()) -> list[dict]:
    """Merges stops sharing `(normalized name, mode)` within 150 m, keeping the primary OSM stop.

    `members` are the lines' stop members that are no stops themselves; their lines go to the stop they belong to.
    """
    if not stops:
        return []
    ordered = sorted(stops, key=lambda s: (s["prio"], s["osm_type"], s["osm_id"]))
    grid: dict[tuple[str, str, int, int], list[dict]] = defaultdict(list)
    kept: list[dict] = []
    cos_scale = search.METERS_PER_DEGREE

    for stop in ordered:
        lat_deg = stop["lat"] / 1e7
        lon_deg = stop["lon"] / 1e7
        cy = math.floor(lat_deg / _DEDUP_GRID_DEG)
        cx = math.floor(lon_deg / _DEDUP_GRID_DEG)
        cos_lat = max(0.01, math.cos(math.radians(lat_deg)))
        dx_max = max(1, math.ceil(_DEDUP_METERS / (_DEDUP_GRID_DEG * cos_scale * cos_lat)))
        nname = stop["nname"]
        mode = stop["mode"]
        match = None
        for dy in (-1, 0, 1):
            for dx in range(-dx_max, dx_max + 1):
                for existing in grid.get((nname, mode, cy + dy, cx + dx), ()):
                    d_lat = (lat_deg - existing["lat"] / 1e7) * cos_scale
                    d_lon = (lon_deg - existing["lon"] / 1e7) * cos_scale * cos_lat
                    if math.hypot(d_lat, d_lon) <= _DEDUP_METERS:
                        match = existing
                        break
                if match is not None:
                    break
            if match is not None:
                break
        if match is not None:
            _add_seqs(match, stop["seqs"])
        else:
            copy = dict(stop)
            copy["seqs"] = dict(stop["seqs"])
            kept.append(copy)
            grid[(nname, mode, cy, cx)].append(copy)

    _attach_members(kept, members, routes)

    # Enrich kept stops with sorted refs and final rank/minzoom.
    for stop in kept:
        serving = [routes[rid] for rid in stop["seqs"] if rid in routes]
        serving.sort(key=lambda r: (MODE_PRIORITY[r["mode"]], _ref_sort_key(r["ref"]), r["rel_id"]))
        refs: list[str] = []
        seen_refs: set[str] = set()
        for r in serving:
            if r["ref"] and r["ref"] not in seen_refs:
                seen_refs.add(r["ref"])
                refs.append(r["ref"])
        refs_str = ", ".join(refs)
        if len(refs_str) > _MAX_REFS_LEN:
            refs_str = refs_str[:_MAX_REFS_LEN].rsplit(",", 1)[0].strip()
        rank = stop["rank"]
        distinct_lines = len(refs) if refs else len(serving)
        if stop["mode"] != "bus":
            if distinct_lines >= 5:
                rank = 1
            elif distinct_lines >= 2 and rank > 2:
                rank = 2
        elif distinct_lines >= 4 and rank > 2:
            rank = 2
        stop["rank"] = rank
        stop["minzoom"] = stop_minzoom(stop["mode"], rank)
        stop["refs"] = refs_str
        # Every line, not the first few: a line's stop list misses the stops that leave it out.
        stop["rel_ids_str"] = ",".join(str(r["rel_id"]) for r in serving)
        stop["seqs_str"] = ",".join(str(stop["seqs"][r["rel_id"]]) for r in serving)

    kept.sort(key=lambda s: (s["minzoom"], s["rank"], s["osm_type"], s["osm_id"]))
    return kept


def _segment_spec(mode: str, rel_ids: list[int], routes: dict[int, dict]) -> tuple | None:
    serving = [routes[rid] for rid in rel_ids if rid in routes and routes[rid]["mode"] == mode]
    if not serving:
        return None
    serving.sort(key=lambda r: (r["minzoom"], _ref_sort_key(r["ref"]), r["rel_id"]))
    refs: list[str] = []
    seen_refs: set[str] = set()
    distinct_routes: list[dict] = []
    for r in serving:
        ref = r["ref"]
        if ref:
            key = ref.strip().lower()
            if key not in seen_refs:
                seen_refs.add(key)
                refs.append(ref)
                distinct_routes.append(r)
        else:
            distinct_routes.append(r)
    refs_str = ", ".join(refs)
    if len(refs_str) > _MAX_REFS_LEN:
        refs_str = refs_str[:_MAX_REFS_LEN].rsplit(",", 1)[0].strip()
    primary = next((r for r in serving if r["ref"]), serving[0])
    colour = next((r["colour"] for r in serving if r["colour"]), "")
    minzoom = min(r["minzoom"] for r in serving)
    routes_json = ""
    if len(distinct_routes) > 1:
        chosen = distinct_routes[:_MAX_ROUTES_PER_SEGMENT]
        compact = [[r["rel_id"], r["ref"], r["from"], r["to"], r["colour"]] for r in chosen]
        routes_json = json.dumps(compact, ensure_ascii=False, separators=(",", ":"))
    return (
        mode,
        primary["ref"] or primary["name"],
        refs_str,
        colour,
        minzoom,
        primary["rel_id"],
        primary["name"],
        primary["from"],
        primary["to"],
        primary["operator"],
        routes_json,
    )


def _bounds_from(ways: dict[int, array], stops: list[dict],
                 bbox: tuple[float, float, float, float] | None) -> tuple[float, float, float, float]:
    if bbox is not None:
        return bbox
    min_lat = min_lon = 1e12
    max_lat = max_lon = -1e12
    for pts in ways.values():
        for i in range(0, len(pts), 2):
            lat, lon = pts[i], pts[i + 1]
            if lat < min_lat:
                min_lat = lat
            if lat > max_lat:
                max_lat = lat
            if lon < min_lon:
                min_lon = lon
            if lon > max_lon:
                max_lon = lon
    for stop in stops:
        lat, lon = stop["lat"], stop["lon"]
        if lat < min_lat:
            min_lat = lat
        if lat > max_lat:
            max_lat = lat
        if lon < min_lon:
            min_lon = lon
        if lon > max_lon:
            max_lon = lon
    if min_lat > max_lat:
        return (-180.0, -_MAX_LAT, 180.0, _MAX_LAT)
    return (min_lon / 1e7, min_lat / 1e7, max_lon / 1e7, max_lat / 1e7)


def _tile_bounds_at(z: int, bbox: tuple[float, float, float, float] | None) -> tuple[int, int, int, int] | None:
    if bbox is None:
        return None
    west, south, east, north = bbox
    wx0, wy1 = project(round(south * 1e7), round(west * 1e7))
    wx1, wy0 = project(round(north * 1e7), round(east * 1e7))
    n = 1 << z
    tx0 = max(0, min(n - 1, math.floor(wx0 * n)))
    tx1 = max(0, min(n - 1, math.floor(wx1 * n)))
    ty0 = max(0, min(n - 1, math.floor(wy0 * n)))
    ty1 = max(0, min(n - 1, math.floor(wy1 * n)))
    return tx0, tx1, ty0, ty1


def build_tiles(read: dict, bbox: tuple[float, float, float, float] | None = None) -> tuple[dict[tuple[int, int, int], bytes], list[dict], tuple[float, float, float, float]]:
    """Builds encoded MVT v2 tiles keyed by `(z, x, y)` from `read_extract` output."""
    routes: dict[int, dict] = read["routes"]
    way_routes: dict[int, list[int]] = read["way_routes"]
    ways: dict[int, array] = read["ways"]
    kept_stops = deduplicate_stops(read["stops"], routes, read.get("members", ()))
    bounds = _bounds_from(ways, kept_stops, bbox)

    # Pre-project all needed ways into Web Mercator unit coordinates once.
    projected_ways: dict[int, list[tuple[float, float]]] = {}
    way_specs: list[tuple[int, tuple]] = []
    for wid in sorted(ways):
        pts = ways[wid]
        rids = way_routes.get(wid, ())
        modes = sorted({routes[rid]["mode"] for rid in rids if rid in routes}, key=lambda m: MODE_PRIORITY[m])
        if not modes:
            continue
        projected_ways[wid] = [project(pts[i], pts[i + 1]) for i in range(0, len(pts), 2)]
        for mode in modes:
            spec = _segment_spec(mode, rids, routes)
            if spec is not None:
                way_specs.append((wid, spec))

    # Pre-project stops once.
    projected_stops = []
    for stop in kept_stops:
        wx, wy = project(stop["lat"], stop["lon"])
        projected_stops.append((stop, wx, wy))

    tiles: dict[tuple[int, int, int], bytes] = {}
    for z in range(MIN_ZOOM, MAX_ZOOM + 1):
        n = 1 << z
        scale = n * TILE_EXTENT
        clip_bounds = _tile_bounds_at(z, bbox)
        tol = 0.0 if z >= MAX_ZOOM else (1.0 if z >= 12 else 1.5) / scale

        # Group line segments in each tile by spec.
        route_buckets: dict[tuple[int, int], dict[tuple, list[list[tuple[int, int]]]]] = defaultdict(lambda: defaultdict(list))
        simplified_cache: dict[tuple[int, float], list[tuple[float, float]]] = {}

        for wid, spec in way_specs:
            if z < spec[4]:  # spec[4] is minzoom
                continue
            cache_key = (wid, tol)
            unit_pts = simplified_cache.get(cache_key)
            if unit_pts is None:
                unit_pts = simplify_line(projected_ways[wid], tol)
                simplified_cache[cache_key] = unit_pts
            if len(unit_pts) < 2:
                continue
            gpts = [(wx * scale, wy * scale) for wx, wy in unit_pts]
            min_gx = min(p[0] for p in gpts)
            max_gx = max(p[0] for p in gpts)
            min_gy = min(p[1] for p in gpts)
            max_gy = max(p[1] for p in gpts)
            tx0 = max(0, min(n - 1, math.floor((min_gx - TILE_BUFFER) / TILE_EXTENT)))
            tx1 = max(0, min(n - 1, math.floor((max_gx + TILE_BUFFER) / TILE_EXTENT)))
            ty0 = max(0, min(n - 1, math.floor((min_gy - TILE_BUFFER) / TILE_EXTENT)))
            ty1 = max(0, min(n - 1, math.floor((max_gy + TILE_BUFFER) / TILE_EXTENT)))
            single_tile = (tx0 == tx1 and ty0 == ty1)
            if clip_bounds is not None:
                btx0, btx1, bty0, bty1 = clip_bounds
                tx0, tx1 = max(tx0, btx0), min(tx1, btx1)
                ty0, ty1 = max(ty0, bty0), min(ty1, bty1)
                if tx0 > tx1 or ty0 > ty1:
                    continue

            if single_tile:
                ox, oy = tx0 * TILE_EXTENT, ty0 * TILE_EXTENT
                pts_tile = [(round(gx - ox), round(gy - oy)) for gx, gy in gpts]
                dedup = [pts_tile[0]]
                for pt in pts_tile[1:]:
                    if pt != dedup[-1]:
                        dedup.append(pt)
                if len(dedup) >= 2:
                    route_buckets[(tx0, ty0)][spec].append(dedup)
            else:
                lo = float(-TILE_BUFFER)
                hi = float(TILE_EXTENT + TILE_BUFFER)
                for tx in range(tx0, tx1 + 1):
                    ox = float(tx * TILE_EXTENT)
                    for ty in range(ty0, ty1 + 1):
                        oy = float(ty * TILE_EXTENT)
                        for part in _clip_polyline_to_tile(gpts, ox, oy, lo, hi):
                            route_buckets[(tx, ty)][spec].append(part)

        # Group stops in each tile.
        stop_buckets: dict[tuple[int, int], list[tuple[int, int, dict, bytes]]] = defaultdict(list)
        for stop, wx, wy in projected_stops:
            if z < stop["minzoom"]:
                continue
            gx = wx * scale
            gy = wy * scale
            tx = min(n - 1, max(0, math.floor(gx / TILE_EXTENT)))
            ty = min(n - 1, max(0, math.floor(gy / TILE_EXTENT)))
            if clip_bounds is not None:
                btx0, btx1, bty0, bty1 = clip_bounds
                if not (btx0 <= tx <= btx1 and bty0 <= ty <= bty1):
                    continue
            px = min(TILE_EXTENT - 1, max(0, round(gx - tx * TILE_EXTENT)))
            py = min(TILE_EXTENT - 1, max(0, round(gy - ty * TILE_EXTENT)))
            props = {
                "osm_type": stop["osm_type"],
                "osm_id": stop["osm_id"],
                "name": stop["name"],
                "mode": stop["mode"],
                "rank": stop["rank"],
                "minzoom": stop["minzoom"],
                "refs": stop["refs"],
                "rel_ids": stop["rel_ids_str"],
                "seqs": stop["seqs_str"],
            }
            fid = (stop["osm_id"] << 2) | stop["osm_type"]
            stop_buckets[(tx, ty)].append((fid, 1, props, _encode_point_geom(px, py)))

        all_coords = sorted(set(route_buckets) | set(stop_buckets))
        for tx, ty in all_coords:
            route_features: list[tuple[int, int, dict, bytes]] = []
            by_spec = route_buckets.get((tx, ty))
            if by_spec:
                sorted_specs = sorted(by_spec, key=lambda s: (MODE_PRIORITY[s[0]], _ref_sort_key(s[1]), s[5]))
                fid_seq = 1
                for spec in sorted_specs:
                    merged = coalesce_lines(by_spec[spec])
                    if not merged:
                        continue
                    geom = _encode_lines_geom(merged)
                    if not geom:
                        continue
                    mode, ref, refs_str, colour, minzoom, rel_id, name, from_stop, to_stop, operator, routes_json = spec
                    props = {
                        "mode": mode,
                        "ref": ref,
                        "refs": refs_str,
                        "colour": colour,
                        "minzoom": minzoom,
                        "rel_id": rel_id,
                        "name": name,
                        "from": from_stop,
                        "to": to_stop,
                        "operator": operator,
                        "routes": routes_json,
                    }
                    route_features.append((fid_seq, 2, props, geom))
                    fid_seq += 1
            stop_features = stop_buckets.get((tx, ty), [])
            raw = encode_tile([("transit_routes", route_features), ("transit_stops", stop_features)])
            if raw:
                tiles[(z, tx, ty)] = raw

    return tiles, kept_stops, bounds


# Writing and checking the archive

def file_name(region_id: str) -> str:
    return f"{file_stem(region_id)}.{NAME}.pmtiles"


def write(path: Path, region_id: str, read: dict, bbox: tuple[float, float, float, float] | None = None) -> dict:
    """Writes `<region>.transit.pmtiles` from `read_extract` output and returns summary counts."""
    tiles, kept_stops, bounds = build_tiles(read, bbox=bbox)
    min_zoom = min((z for z, _, _ in tiles), default=MIN_ZOOM)
    max_zoom = max((z for z, _, _ in tiles), default=MIN_ZOOM)
    metadata = {
        "name": f"Pubky Maps Transit ({region_id})",
        "format": "pbf",
        "minzoom": min_zoom,
        "maxzoom": max_zoom,
        "bounds": [round(value, 6) for value in bounds],
        "attribution": "© OpenStreetMap contributors",
        "transit:schema": SCHEMA,
        "transit:region": region_id,
        "transit:tool": f"pyosmium@{PYOSMIUM}",
        "transit:osm:osmosisreplicationtime": read["data"],
        "transit:routes": len(read["routes"]),
        "transit:stops": len(kept_stops),
        "vector_layers": [
            {
                "id": "transit_routes",
                "minzoom": MIN_ZOOM,
                "maxzoom": MAX_ZOOM,
                "fields": {
                    "mode": "String",
                    "ref": "String",
                    "refs": "String",
                    "colour": "String",
                    "minzoom": "Number",
                    "rel_id": "Number",
                    "name": "String",
                    "from": "String",
                    "to": "String",
                    "operator": "String",
                    "routes": "String",
                },
            },
            {
                "id": "transit_stops",
                "minzoom": 10,
                "maxzoom": MAX_ZOOM,
                "fields": {
                    "osm_type": "Number",
                    "osm_id": "Number",
                    "name": "String",
                    "mode": "String",
                    "rank": "Number",
                    "minzoom": "Number",
                    "refs": "String",
                    "rel_ids": "String",
                    "seqs": "String",
                },
            },
        ],
    }
    addressed = write_pmtiles(path, tiles, metadata, bounds)
    return {"tiles": addressed, "routes": len(read["routes"]), "stops": len(kept_stops)}


def check(path: Path, region_id: str | None = None) -> dict:
    """Checks `<region>.transit.pmtiles` and returns its manifest facts."""
    path = Path(path)
    try:
        header, metadata = pmtiles.read(path)
    except (pmtiles.PmtilesError, OSError) as error:
        raise PackError(str(error)) from error
    name = path.name
    if header.tile_compression != "gzip" or header.internal_compression != "gzip":
        raise PackError(f"{name} is not gzip: tiles {header.tile_compression}, directories {header.internal_compression}")
    if header.tile_type != "mvt":
        raise PackError(f"{name} holds {header.tile_type} tiles, not vector tiles")
    if not header.clustered:
        raise PackError(f"{name} is not clustered")
    if header.addressed_tiles == 0:
        raise PackError(f"{name} has no tiles")
    if not (MIN_ZOOM <= header.min_zoom <= header.max_zoom <= MAX_ZOOM):
        raise PackError(f"{name} has zoom {header.min_zoom} to {header.max_zoom}, outside {MIN_ZOOM} to {MAX_ZOOM}")
    size = check_size(path, MAX_FILE_BYTES)
    schema = metadata.get("transit:schema")
    tool = metadata.get("transit:tool")
    data = metadata.get("transit:osm:osmosisreplicationtime")
    if schema != SCHEMA:
        raise PackError(f"{name}: schema is {schema!r}, not {SCHEMA!r}")
    if not isinstance(tool, str) or not tool.startswith("pyosmium@"):
        raise PackError(f"{name}: tool is missing or unexpected ({tool!r})")
    if not isinstance(data, str) or not data:
        raise PackError(f"{name}: does not say how old its OpenStreetMap data is")
    if region_id is not None and metadata.get("transit:region") != region_id:
        raise PackError(f"{name} is the transit file of {metadata.get('transit:region')!r}, not of {region_id}")
    layers = {layer.get("id") for layer in metadata.get("vector_layers") or () if isinstance(layer, dict)}
    if not {"transit_routes", "transit_stops"} <= layers:
        raise PackError(f"{name}: vector_layers is missing transit_routes or transit_stops")
    return {
        "name": name,
        "kind": KIND,
        "size": size,
        "sha256": sha256_of(path),
        "tiles": header.addressed_tiles,
        "data": data,
        "source": {"schema": schema, "tool": tool},
        "routes": int(metadata.get("transit:routes") or 0),
        "stops": int(metadata.get("transit:stops") or 0),
    }


def build(pbf: Path, region_id: str, out_dir: Path, bbox: tuple[float, float, float, float] | None = None) -> dict:
    """Builds `<region>.transit.pmtiles` from its extract into `out_dir` and returns its facts."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / file_name(region_id)
    started = time.time()
    try:
        read = read_extract(Path(pbf))
        read_seconds = time.time() - started
        write(path, region_id, read, bbox=bbox)
        facts = check(path, region_id)
    except PackError:
        path.unlink(missing_ok=True)
        raise
    except (OSError, RuntimeError, ValueError) as error:
        path.unlink(missing_ok=True)
        raise PackError(f"{path.name} could not be built: {type(error).__name__}: {error}") from error
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    facts["seconds"] = round(time.time() - started, 1)
    facts["read_seconds"] = round(read_seconds, 1)
    return facts


__all__ = [
    "FORMAT", "KIND", "MAX_FILE_BYTES", "MAX_ZOOM", "MIN_ZOOM", "NAME", "PYOSMIUM", "ROUTE_MODES", "SCHEMA",
    "build", "build_tiles", "check", "coalesce_lines", "deduplicate_stops", "encode_layer", "encode_tile",
    "file_name", "is_coach_bus", "normalize_colour", "project", "read_extract", "route_minzoom", "simplify_line",
    "stop_kind_of", "stop_minzoom", "tile_id", "write", "write_pmtiles",
]
