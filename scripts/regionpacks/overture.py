"""A region's Overture Maps places file (`<region>.overture.db`): unmatched open places.

The file holds Overture Maps `places/place` entries (`confidence >= 0.80`, `operating_status` empty
or `'open'`) inside the region's polygon that do not match any OpenStreetMap place in
`<region>.search.db`. It lives in its own SQLite database (`PRAGMA application_id = 0x504D524F`,
"PMRO") separate from OpenStreetMap's search file (`search.py`).

Each place's `uri` column is filled from the whole Overture release:

1. Its normalized primary website (`http`/`https`, lowercased host, fragment and tracking parameters
   dropped; scheme, `www.`, path and other query parameters kept) when no other open `>= 0.80`
   place of the release has the same folded website (scheme, `www.`, trailing `/` and tracking
   parameters folded).
2. Otherwise `geo:<lat>,<lon>` rounded to 5 fraction digits when no other open `>= 0.80` place of
   the release shares that rounded point.
3. Otherwise `NULL`.
"""
from __future__ import annotations

import difflib
import json
import math
import re
import sqlite3
import struct
import tempfile
import time
import urllib.parse
from collections import defaultdict
from pathlib import Path

from . import github, search, tools
from .cut import MAX_FILE_BYTES, PackError, check_size, file_stem
from .tools import PINNED, ToolError, sha256_of

FORMAT = 1
SCHEMA = f"pubky-maps-overture@{FORMAT}"
# "PMRO": says the file is a Pubky Maps region Overture places file, in SQLite's application_id.
APPLICATION_ID = 0x504D524F
NAME = "overture"
KIND = "overture"
DUPLICATES_FILE = "overture-dups.json"
PLAN_INFO_FILE = "overture.json"

STAC_CATALOG = "https://stac.overturemaps.org/catalog.json"
MIN_CONFIDENCE = 0.80
# Margin in degrees around a region's box (~500 m) when loading OSM places for border matches.
OSM_MARGIN_DEGREES = 0.005
# Grid size in degrees (~330 m) for fast spatial lookup of OSM match candidates.
OSM_GRID_DEGREES = 0.003

MAX_PHONE = 100
MAX_EMAIL = 200
MAX_URI = 500
DEFAULT_DUCKDB_MEMORY = "8GB"
DUCKDB_TIMEOUT_SECONDS = 3600
_MEMORY_LIMIT = re.compile(r"\d+(?:\.\d+)?\s*(?:[KMGT]i?B|B)", re.IGNORECASE)

# Tracking query parameters stripped from websites and ignored when checking release-wide uniqueness.
TRACKING_PARAMS = frozenset((
    "fbclid", "gclid", "dclid", "msclkid", "mc_cid", "mc_eid", "yclid", "igshid", "_ga", "_gl",
))

# Corporate and legal words stripped when comparing business names between Overture and OSM.
LEGAL_SUFFIXES = frozenset((
    "ag", "gmbh", "sa", "sarl", "sàrl", "llc", "inc", "ltd", "co", "kg", "ohg", "ug",
    "bv", "nv", "oy", "ab", "as", "aps", "sp", "zoo", "srl", "spa", "sl", "lda",
    "kft", "zrt", "sro", "stiftung", "verein", "genossenschaft", "holding", "group",
))

# Generic category and stop words excluded from distinctive token matching.
GENERIC_TOKENS = frozenset((
    "restaurant", "cafe", "bar", "bistro", "hotel", "praxis", "apotheke", "shop",
    "store", "studio", "salon", "coiffeur", "kiosk", "bakery", "baeckerei", "bäckerei",
    "metzgerei", "bank", "atm", "p", "der", "die", "das", "und", "im", "am", "an",
    "in", "bei", "beim", "zum", "zur", "von", "für", "fur", "la", "le", "les", "de",
    "du", "et", "en", "au", "the", "and", "of", "by", "dr", "med", "dipl", "dent",
))

# Multi-branch portals and nationwide directories: sharing a host here does not match two different places.
PORTAL_HOSTS = frozenset((
    "facebook.com", "instagram.com", "linkedin.com", "twitter.com", "x.com",
    "youtube.com", "tiktok.com", "yelp.com", "tripadvisor.com", "tripadvisor.ch",
    "local.ch", "search.ch", "google.com", "maps.google.com", "linktr.ee",
    "sbb.ch", "post.ch", "coop.ch", "migros.ch", "denner.ch", "aldi-suisse.ch",
    "lidl.ch", "zkb.ch", "ubs.com", "raiffeisen.ch", "credit-suisse.com",
    "swisscom.ch", "sunrise.ch", "salt.ch", "valora.com", "kkiosk.ch",
))


# Geometry

def _on_segment(lon: float, lat: float, x1: float, y1: float, x2: float, y2: float) -> bool:
    cross = (lon - x1) * (y2 - y1) - (lat - y1) * (x2 - x1)
    if abs(cross) > 1e-12:
        return False
    return min(x1, x2) - 1e-12 <= lon <= max(x1, x2) + 1e-12 and min(y1, y2) - 1e-12 <= lat <= max(y1, y2) + 1e-12


def _in_ring(lon: float, lat: float, ring: list) -> bool:
    if len(ring) < 3:
        return False
    inside = False
    n = len(ring)
    x1, y1 = ring[-1][0], ring[-1][1]
    for point in ring:
        x2, y2 = point[0], point[1]
        if _on_segment(lon, lat, x1, y1, x2, y2):
            return True
        if (y1 > lat) != (y2 > lat):
            at_lon = (x2 - x1) * (lat - y1) / (y2 - y1) + x1
            if lon < at_lon:
                inside = not inside
        x1, y1 = x2, y2
    return inside


def _in_polygon(lon: float, lat: float, rings: list) -> bool:
    if not rings or not _in_ring(lon, lat, rings[0]):
        return False
    return not any(_in_ring(lon, lat, hole) for hole in rings[1:])


def point_in_geometry(lon: float, lat: float, geometry: dict) -> bool:
    """Whether (lon, lat) lies inside a GeoJSON Polygon or MultiPolygon (or on its boundary)."""
    kind = geometry.get("type")
    coords = geometry.get("coordinates") or []
    if kind == "Polygon":
        return _in_polygon(lon, lat, coords)
    if kind == "MultiPolygon":
        return any(_in_polygon(lon, lat, polygon) for polygon in coords)
    raise ValueError(f"not a Polygon or MultiPolygon: {kind!r}")


# Websites, geo: URIs and place.uri selection

def _is_tracking_param(part: str) -> bool:
    key = urllib.parse.unquote(part.split("=", 1)[0]).strip().lower()
    return key.startswith("utm_") or key in TRACKING_PARAMS


def _format_netloc(host: str, port: int | None) -> str:
    formatted = f"[{host}]" if ":" in host else host
    return f"{formatted}:{port}" if port is not None else formatted


def normalize_website(url: str | None) -> str | None:
    """Normalizes an Overture website for storage as `place.uri` / `details.website`.

    Keeps `http`/`https` scheme, `www.`, path and non-tracking query parameters as Overture gives
    them; lowercases the host and drops the fragment and tracking parameters. Returns None for empty,
    non-HTTP(S), over-long (> MAX_URI) or invalid URLs.
    """
    if not isinstance(url, str):
        return None
    cleaned = search.clean(url, limit=max(len(url), MAX_URI) + 1)
    if not cleaned or len(cleaned) > MAX_URI:
        return None
    try:
        parsed = urllib.parse.urlsplit(cleaned)
    except ValueError:
        return None
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        return None
    if parsed.username is not None or parsed.password is not None:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host or any(ch.isspace() for ch in host):
        return None
    netloc = _format_netloc(host, port)
    query = "&".join(part for part in parsed.query.split("&") if part and not _is_tracking_param(part)) if parsed.query else ""
    result = urllib.parse.urlunsplit((scheme, netloc, parsed.path, query, ""))
    return result if len(result) <= MAX_URI else None


def fold_website(normalized_url: str) -> str:
    """The release-wide uniqueness key of a normalized website: folds scheme, `www.` and trailing `/`."""
    parsed = urllib.parse.urlsplit(normalized_url)
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    try:
        port = parsed.port
    except ValueError:
        port = None
    netloc = _format_netloc(host, port)
    path = parsed.path.rstrip("/")
    return f"{netloc}{path}" + (f"?{parsed.query}" if parsed.query else "")


def _format_coord(value: float) -> str:
    text = f"{value:.5f}"
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text == "-0" else text


def geo_uri(lat: float, lon: float) -> str:
    """Canonical `geo:<lat>,<lon>` rounded to 5 fraction digits, matching the Rust core."""
    return f"geo:{_format_coord(lat)},{_format_coord(lon)}"


def primary_website(websites) -> str | None:
    """The first valid HTTP(S) website in `websites`, normalized."""
    for raw in websites or ():
        if isinstance(raw, str):
            site = normalize_website(raw)
            if site is not None:
                return site
    return None


def choose_uri(websites, lat: float, lon: float,
               duplicate_websites: frozenset[str],
               duplicate_points: frozenset[str]) -> str | None:
    """The `place.uri` Pubky target for an Overture place across the whole release."""
    if duplicate_websites is None or duplicate_points is None:
        raise ValueError("duplicate_websites and duplicate_points are required")
    site = primary_website(websites)
    if site is not None and fold_website(site) not in duplicate_websites:
        return site
    point = geo_uri(lat, lon)
    if point not in duplicate_points:
        return point
    return None


# Overture STAC catalog and DuckDB queries

# STAC helpers

def _fetch_json(url: str) -> dict:
    if urllib.parse.urlsplit(url).scheme != "https":
        raise PackError(f"refusing non-https Overture STAC address: {url}")
    try:
        return json.loads(github.fetch(url, limit=16 << 20).decode("utf-8"))
    except (github.GitHubError, UnicodeDecodeError, ValueError) as error:
        raise PackError(f"could not read Overture STAC {url}: {error}") from error


def discover_release(release: str | None = None, catalog_url: str = STAC_CATALOG) -> tuple[str, list[dict]]:
    """Returns `(release_tag, parts)` for Overture `places/place`, each part having `bbox` and `assets`."""
    if release is None:
        catalog = _fetch_json(catalog_url)
        release = catalog.get("latest")
        if not isinstance(release, str) or not release:
            raise PackError(f"{catalog_url} names no latest Overture release")
    base = catalog_url.rsplit("/", 1)[0]
    collection_url = f"{base}/{urllib.parse.quote(release, safe='')}/places/place/collection.json"
    collection = _fetch_json(collection_url)
    items = [link["href"] for link in collection.get("links", ()) if link.get("rel") == "item" and link.get("href")]
    if not items:
        raise PackError(f"{collection_url} lists no GeoParquet parts")
    parts: list[dict] = []
    for href in items:
        item_url = urllib.parse.urljoin(collection_url, href)
        item = _fetch_json(item_url)
        bbox = item.get("bbox")
        assets = {name: asset["href"] for name, asset in (item.get("assets") or {}).items()
                  if isinstance(asset, dict) and isinstance(asset.get("href"), str)
                  and urllib.parse.urlsplit(asset["href"]).scheme == "https"}
        if not isinstance(bbox, list) or len(bbox) != 4 or not assets:
            raise PackError(f"{item_url} has no bbox or https parquet assets")
        parts.append({"id": item.get("id", ""), "bbox": tuple(float(v) for v in bbox), "assets": assets})
    return release, parts


def intersecting_parts(parts: list[dict], bbox: tuple[float, float, float, float]) -> list[dict]:
    """The STAC parts whose bounding box overlaps `(west, south, east, north)`."""
    west, south, east, north = bbox
    return [part for part in parts
            if part["bbox"][0] <= east and part["bbox"][2] >= west
            and part["bbox"][1] <= north and part["bbox"][3] >= south]


def _sql_str(value: str) -> str:
    if "\x00" in value:
        raise ValueError("NUL byte in SQL string")
    return "'" + value.replace("'", "''") + "'"


def _parquet_list_sql(sources: list[str]) -> str:
    if not sources:
        raise ValueError("no parquet sources given")
    return "[" + ", ".join(_sql_str(s) for s in sources) + "]"


def _duckdb_version(duckdb_bin: Path) -> str:
    try:
        answer = tools.run([str(duckdb_bin), "--version"], timeout=60)
    except ToolError:
        return PINNED["duckdb"]["version"]
    for token in answer.replace(",", " ").split():
        clean = token.lstrip("v")
        if clean and clean[0].isdigit() and "." in clean:
            return clean
    return PINNED["duckdb"]["version"]


def _checked_memory_limit(memory_limit: str) -> str:
    cleaned = memory_limit.strip()
    if not _MEMORY_LIMIT.fullmatch(cleaned):
        raise ValueError(f"invalid DuckDB memory limit: {memory_limit!r}")
    return cleaned


def _run_duckdb_jsonl(duckdb_bin: Path, select_sql: str, out_path: Path,
                      memory_limit: str = DEFAULT_DUCKDB_MEMORY,
                      temp_dir: Path | None = None) -> None:
    limit = _checked_memory_limit(memory_limit)
    spill_parent = Path(temp_dir) if temp_dir is not None else out_path.parent
    spill_parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=spill_parent, prefix="duckdb-") as spill_dir:
        sql = (
            f"SET memory_limit = {_sql_str(limit)}; "
            f"SET temp_directory = {_sql_str(spill_dir)}; "
            "SET preserve_insertion_order = false; "
            f"COPY ({select_sql}) TO {_sql_str(str(out_path))} (FORMAT JSON);"
        )
        try:
            tools.run([str(duckdb_bin), "-c", sql], timeout=DUCKDB_TIMEOUT_SECONDS)
        except ToolError as error:
            raise PackError(f"duckdb failed: {error}") from error


def _part_mirrors(parts: list[dict] | list[str], mirror: str = "aws") -> list[list[str]]:
    """For each source variant (`[primary_urls, fallback_urls, ...]`), the list of parquet paths/URLs."""
    if not parts:
        return []
    if isinstance(parts[0], str):
        return [list(parts)]  # type: ignore[arg-type]
    order = [mirror, *sorted({k for part in parts for k in part["assets"] if k != mirror})]  # type: ignore[index]
    variants = []
    for key in order:
        if all(key in part["assets"] for part in parts):  # type: ignore[index]
            variants.append([part["assets"][key] for part in parts])  # type: ignore[index]
    if not variants:
        variants.append([next(iter(part["assets"].values())) for part in parts])  # type: ignore[index]
    return variants


def _run_with_mirrors(duckdb_bin: Path, parts: list[dict] | list[str], mirror: str,
                      build_sql, out_path: Path,
                      memory_limit: str = DEFAULT_DUCKDB_MEMORY,
                      temp_dir: Path | None = None) -> None:
    variants = _part_mirrors(parts, mirror)
    last_error: PackError | None = None
    for sources in variants:
        out_path.unlink(missing_ok=True)
        try:
            _run_duckdb_jsonl(duckdb_bin, build_sql(sources), out_path,
                              memory_limit=memory_limit, temp_dir=temp_dir)
            return
        except PackError as error:
            last_error = error
    assert last_error is not None
    raise last_error


def _temp_root(temp_dir: Path | None) -> Path | None:
    if temp_dir is None:
        return None
    root = Path(temp_dir)
    root.mkdir(parents=True, exist_ok=True)
    return root


def scan_release_duplicates(duckdb_bin: Path, parts: list[dict] | list[str],
                            mirror: str = "aws",
                            memory_limit: str = DEFAULT_DUCKDB_MEMORY,
                            temp_dir: Path | None = None) -> tuple[frozenset[str], frozenset[str]]:
    """Finds folded websites and rounded `geo:` points shared by 2+ open `>= 0.80` places in the release."""
    if not parts:
        return frozenset(), frozenset()
    with tempfile.TemporaryDirectory(dir=_temp_root(temp_dir), prefix="overture-dups-") as folder:
        root = Path(folder)
        points_file = root / "points.jsonl"
        sites_file = root / "sites.jsonl"

        def points_sql(sources: list[str]) -> str:
            parquets = _parquet_list_sql(sources)
            return (
                "WITH pts AS ("
                "SELECT geometry::GEOMETRY::VARCHAR AS wkt "
                f"FROM read_parquet({parquets}) "
                f"WHERE geometry IS NOT NULL AND confidence >= {MIN_CONFIDENCE} AND isfinite(confidence) "
                "AND (operating_status = 'open' OR operating_status IS NULL)"
                "), coords AS ("
                "SELECT "
                "TRY_CAST(regexp_extract(wkt, '^POINT \\(([^ ]+) ([^ )]+)\\)$', 2) AS DOUBLE) AS lat, "
                "TRY_CAST(regexp_extract(wkt, '^POINT \\(([^ ]+) ([^ )]+)\\)$', 1) AS DOUBLE) AS lon "
                "FROM pts WHERE regexp_matches(wkt, '^POINT \\([^ ]+ [^ )]+\\)$')"
                "), raw AS MATERIALIZED ("
                "SELECT lat, lon, COUNT(*) AS cnt "
                "FROM coords WHERE lat IS NOT NULL AND lon IS NOT NULL AND isfinite(lat) AND isfinite(lon) "
                "GROUP BY lat, lon"
                "), g00 AS ("
                "SELECT floor(lat * 50000.0) AS ay, floor(lon * 50000.0) AS ax FROM raw GROUP BY 1, 2 HAVING SUM(cnt) > 1"
                "), g10 AS ("
                "SELECT floor(lat * 50000.0 + 0.5) AS ay, floor(lon * 50000.0) AS ax FROM raw GROUP BY 1, 2 HAVING SUM(cnt) > 1"
                "), g01 AS ("
                "SELECT floor(lat * 50000.0) AS ay, floor(lon * 50000.0 + 0.5) AS ax FROM raw GROUP BY 1, 2 HAVING SUM(cnt) > 1"
                "), g11 AS ("
                "SELECT floor(lat * 50000.0 + 0.5) AS ay, floor(lon * 50000.0 + 0.5) AS ax FROM raw GROUP BY 1, 2 HAVING SUM(cnt) > 1"
                ") "
                "SELECT r.lat, r.lon, r.cnt FROM raw r "
                "WHERE r.cnt > 1 "
                "OR EXISTS (SELECT 1 FROM g00 g WHERE g.ay = floor(r.lat * 50000.0) AND g.ax = floor(r.lon * 50000.0)) "
                "OR EXISTS (SELECT 1 FROM g10 g WHERE g.ay = floor(r.lat * 50000.0 + 0.5) AND g.ax = floor(r.lon * 50000.0)) "
                "OR EXISTS (SELECT 1 FROM g01 g WHERE g.ay = floor(r.lat * 50000.0) AND g.ax = floor(r.lon * 50000.0 + 0.5)) "
                "OR EXISTS (SELECT 1 FROM g11 g WHERE g.ay = floor(r.lat * 50000.0 + 0.5) AND g.ax = floor(r.lon * 50000.0 + 0.5))"
            )

        def sites_sql(sources: list[str]) -> str:
            parquets = _parquet_list_sql(sources)
            return (
                "WITH sites AS ("
                "SELECT list_filter(websites, "
                f"lambda w: w IS NOT NULL AND length(trim(w)) <= {MAX_URI} "
                "AND regexp_matches(trim(w), '^https?://[^/@\\s]+([/?#]|$)', 'i'))[1] AS site "
                f"FROM read_parquet({parquets}) "
                f"WHERE confidence >= {MIN_CONFIDENCE} AND isfinite(confidence) "
                "AND (operating_status = 'open' OR operating_status IS NULL) "
                "AND websites IS NOT NULL AND len(websites) > 0"
                "), stripped AS ("
                "SELECT site, "
                "split_part(split_part(regexp_replace(trim(site), '^https?://(www\\.)?', '', 'i'), '#', 1), '?', 1) "
                "AS raw_base "
                "FROM sites WHERE site IS NOT NULL"
                "), keyed AS ("
                "SELECT site, "
                "rtrim(lower(regexp_replace("
                "regexp_replace(raw_base, '^([^/:]+?)\\.+(:[0-9]+)?(/|$)', '\\1\\2\\3'), "
                "'^([^/:]+):(/|$)', '\\1\\2')), '/') AS base, "
                "COUNT(*) AS cnt "
                "FROM stripped GROUP BY 1, 2"
                "), dups AS ("
                "SELECT base FROM keyed GROUP BY base HAVING SUM(cnt) > 1"
                ") SELECT k.site, k.cnt FROM keyed k JOIN dups d ON k.base = d.base"
            )

        _run_with_mirrors(duckdb_bin, parts, mirror, points_sql, points_file,
                          memory_limit=memory_limit, temp_dir=temp_dir)

        point_counts: dict[str, int] = defaultdict(int)
        if points_file.exists():
            with points_file.open(encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    row = json.loads(line)
                    lat, lon = row.get("lat"), row.get("lon")
                    cnt = int(row.get("cnt") or 0)
                    if (isinstance(lat, (int, float)) and not isinstance(lat, bool)
                            and isinstance(lon, (int, float)) and not isinstance(lon, bool)
                            and math.isfinite(lat) and math.isfinite(lon) and cnt > 0):
                        point_counts[geo_uri(float(lat), float(lon))] += cnt
        points_file.unlink(missing_ok=True)
        dup_points = frozenset(point for point, count in point_counts.items() if count > 1)

        _run_with_mirrors(duckdb_bin, parts, mirror, sites_sql, sites_file,
                          memory_limit=memory_limit, temp_dir=temp_dir)

        folded_counts: dict[str, int] = defaultdict(int)
        if sites_file.exists():
            with sites_file.open(encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    row = json.loads(line)
                    site = normalize_website(row.get("site"))
                    cnt = int(row.get("cnt") or 0)
                    if site is not None and cnt > 0:
                        folded_counts[fold_website(site)] += cnt
        dup_websites = frozenset(key for key, count in folded_counts.items() if count > 1)
        return dup_websites, dup_points


def _point_from_wkb(hex_wkb: str | None) -> tuple[float, float] | None:
    if not isinstance(hex_wkb, str) or len(hex_wkb) < 42:
        return None
    try:
        raw = bytes.fromhex(hex_wkb)
    except ValueError:
        return None
    if len(raw) < 21 or raw[0] not in (0, 1):
        return None
    endian = "<" if raw[0] == 1 else ">"
    geom_type = struct.unpack_from(f"{endian}I", raw, 1)[0]
    if (geom_type & 0xFF) != 1:
        return None
    lon, lat = struct.unpack_from(f"{endian}dd", raw, 5)
    if not (math.isfinite(lat) and math.isfinite(lon) and -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return None
    return lat, lon


def read_overture(duckdb_bin: Path, parts: list[dict] | list[str], bbox: tuple[float, float, float, float],
                  geometry: dict | None = None, mirror: str = "aws",
                  memory_limit: str = DEFAULT_DUCKDB_MEMORY,
                  temp_dir: Path | None = None) -> list[dict]:
    """Reads open `>= 0.80` Overture places inside `bbox` (and `geometry` when given)."""
    if not parts:
        return []
    west, south, east, north = bbox
    with tempfile.TemporaryDirectory(dir=_temp_root(temp_dir), prefix="overture-read-") as folder:
        out_path = Path(folder) / "places.jsonl"

        def places_sql(sources: list[str]) -> str:
            parquets = _parquet_list_sql(sources)
            return (
                "SELECT id, hex(geometry::BLOB) AS wkb, confidence, "
                "names.\"primary\" AS name, "
                "coalesce(taxonomy.\"primary\", basic_category) AS category, "
                "websites, phones, emails, "
                "addresses[1].freeform AS addr_freeform, "
                "addresses[1].locality AS addr_locality, "
                "addresses[1].postcode AS addr_postcode "
                f"FROM read_parquet({parquets}) "
                f"WHERE bbox.xmin <= {float(east)} AND bbox.xmax >= {float(west)} "
                f"AND bbox.ymin <= {float(north)} AND bbox.ymax >= {float(south)} "
                f"AND confidence >= {MIN_CONFIDENCE} AND isfinite(confidence) "
                "AND (operating_status = 'open' OR operating_status IS NULL)"
            )

        _run_with_mirrors(duckdb_bin, parts, mirror, places_sql, out_path,
                          memory_limit=memory_limit, temp_dir=temp_dir)
        places: list[dict] = []
        seen_ids: set[str] = set()
        if out_path.exists():
            with out_path.open(encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    row = json.loads(line)
                    ov_id = search.clean(row.get("id"), 200)
                    name = search.clean(row.get("name"), search.MAX_TEXT)
                    if ov_id is None or name is None or ov_id in seen_ids:
                        continue
                    point = _point_from_wkb(row.get("wkb"))
                    if point is None:
                        continue
                    lat, lon = point
                    if not (south <= lat <= north and west <= lon <= east):
                        continue
                    if geometry is not None and not point_in_geometry(lon, lat, geometry):
                        continue
                    conf = row.get("confidence")
                    if isinstance(conf, bool) or not isinstance(conf, (int, float)) or not math.isfinite(conf) or conf < MIN_CONFIDENCE:
                        continue
                    seen_ids.add(ov_id)
                    places.append({
                        "id": ov_id,
                        "name": name,
                        "lat": lat,
                        "lon": lon,
                        "confidence": float(conf),
                        "category": search.clean(row.get("category"), search.MAX_VALUE) or "place",
                        "websites": [w for w in (row.get("websites") or ()) if isinstance(w, str)],
                        "phones": [p for p in (row.get("phones") or ()) if isinstance(p, str)],
                        "emails": [e for e in (row.get("emails") or ()) if isinstance(e, str)],
                        "addr_freeform": search.clean(row.get("addr_freeform"), search.MAX_TEXT),
                        "addr_locality": search.clean(row.get("addr_locality"), 80),
                        "addr_postcode": search.clean(row.get("addr_postcode"), 16),
                    })
        return places


# OSM matching

def _strip_legal(normalized_name: str) -> str:
    tokens = [token for token in normalized_name.split() if token not in LEGAL_SUFFIXES]
    return " ".join(tokens) if tokens else normalized_name


def _phone_forms(raw: str) -> tuple[str, str] | None:
    digits = re.sub(r"\D", "", raw or "")
    if digits.startswith("00"):
        digits = digits[2:]
    if len(digits) < 7:
        return None
    stripped = digits.lstrip("0")
    if len(stripped) < 7:
        return None
    tail = digits[-8:] if len(digits) >= 8 and len(set(digits[-8:])) >= 3 else ""
    return stripped, tail


def _phones_match(a_forms: set[tuple[str, str]], b_forms: set[tuple[str, str]]) -> bool:
    for a_full, a_tail in a_forms:
        for b_full, b_tail in b_forms:
            if a_full == b_full:
                return True
            if a_tail and a_tail == b_tail:
                return True
    return False


def _url_parts(raw: str) -> tuple[str, str]:
    text = (raw or "").strip()
    if not text:
        return "", ""
    if "://" in text:
        if not text.lower().startswith(("http://", "https://")):
            return "", ""
    else:
        head = text.split("/", 1)[0]
        if ":" in head and head.split(":", 1)[0].isalpha():
            return "", ""
        text = "https://" + text
    try:
        parsed = urllib.parse.urlsplit(text)
    except ValueError:
        return "", ""
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    if not host:
        return "", ""
    path = (parsed.path or "").rstrip("/").lower()
    return host, f"{host}{path}"


def _distance_meters(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    d_lat = (lat1 - lat2) * search.METERS_PER_DEGREE
    d_lon = (lon1 - lon2) * search.METERS_PER_DEGREE * math.cos(math.radians((lat1 + lat2) * 0.5))
    return math.hypot(d_lat, d_lon)


def load_osm(search_db: Path, bbox: tuple[float, float, float, float] | None = None) -> tuple[list[dict], dict, float]:
    """Loads non-line OpenStreetMap places and their details from `<region>.search.db`."""
    con = sqlite3.connect(Path(search_db).resolve().as_uri() + "?mode=ro", uri=True)
    try:
        sql = (
            "SELECT p.id, p.name, p.alt, p.osm_type, p.osm_id, k.tag_key, k.tag_value, "
            "p.lat / 1e7, p.lon / 1e7, d.facts "
            "FROM place p JOIN kind k ON p.kind = k.id "
            "LEFT JOIN details d ON p.osm_id = d.osm_id AND p.osm_type = d.osm_type "
            "WHERE k.line = 0"
        )
        args: tuple = ()
        if bbox is not None:
            west, south, east, north = bbox
            sql += " AND p.lon BETWEEN ? AND ? AND p.lat BETWEEN ? AND ?"
            args = (
                round((west - OSM_MARGIN_DEGREES) * 1e7),
                round((east + OSM_MARGIN_DEGREES) * 1e7),
                round((south - OSM_MARGIN_DEGREES) * 1e7),
                round((north + OSM_MARGIN_DEGREES) * 1e7),
            )
        rows = con.execute(sql, args).fetchall()
    finally:
        con.close()

    places: list[dict] = []
    grid: dict[tuple[int, int], list[int]] = defaultdict(list)
    for pid, name, alt, osm_type, osm_id, tag_key, tag_value, lat, lon, facts_raw in rows:
        norm_name = search.normalize(name)
        stripped = _strip_legal(norm_name)
        alt_set = set((alt or "").split())
        phones: set[tuple[str, str]] = set()
        hosts: set[str] = set()
        host_paths: set[str] = set()
        if facts_raw:
            try:
                facts = json.loads(facts_raw)
            except ValueError:
                facts = {}
            for key in ("phone", "contact:phone"):
                if isinstance(facts.get(key), str):
                    for part in re.split(r"[;,/]", facts[key]):
                        form = _phone_forms(part)
                        if form is not None:
                            phones.add(form)
            for key in ("website", "contact:website"):
                if isinstance(facts.get(key), str):
                    host, host_path = _url_parts(facts[key])
                    if host:
                        hosts.add(host)
                        host_paths.add(host_path)
        record = {
            "id": pid,
            "name": name,
            "nname": norm_name,
            "sname": stripped,
            "tokens": set(stripped.split()),
            "alt_set": alt_set,
            "osm": f"{osm_type}:{osm_id}",
            "tag": f"{tag_key}={tag_value}",
            "lat": lat,
            "lon": lon,
            "phones": phones,
            "hosts": hosts,
            "host_paths": host_paths,
        }
        idx = len(places)
        places.append(record)
        grid[(math.floor(lat / OSM_GRID_DEGREES), math.floor(lon / OSM_GRID_DEGREES))].append(idx)
    return places, grid, OSM_GRID_DEGREES


def match_osm(ov: dict, osm_places: list[dict], osm_grid: dict, cell_sz: float):
    """Best matching OSM place `(rank, distance_m, reason, osm_record)` or None."""
    lat, lon = ov["lat"], ov["lon"]
    oname = search.normalize(ov.get("name") or "")
    osname = _strip_legal(oname)
    otoks = set(osname.split())
    odistinct = {t for t in otoks if t not in GENERIC_TOKENS and len(t) >= 2}

    ophones: set[tuple[str, str]] = set()
    for phone in ov.get("phones") or ():
        form = _phone_forms(phone)
        if form is not None:
            ophones.add(form)
    ohosts: set[str] = set()
    ohps: set[str] = set()
    for website in ov.get("websites") or ():
        host, host_path = _url_parts(website)
        if host:
            ohosts.add(host)
            ohps.add(host_path)

    cy, cx = math.floor(lat / cell_sz), math.floor(lon / cell_sz)
    dx_max = max(1, math.ceil(300.0 / (cell_sz * search.METERS_PER_DEGREE * max(math.cos(math.radians(lat)), 0.01))))
    best = None
    for dy in (-1, 0, 1):
        for dx in range(-dx_max, dx_max + 1):
            for idx in osm_grid.get((cy + dy, cx + dx), ()):
                op = osm_places[idx]
                dist = _distance_meters(lat, lon, op["lat"], op["lon"])
                if dist > 300.0:
                    continue

                if dist <= 250.0 and ophones and _phones_match(ophones, op["phones"]):
                    cand = (1, dist, "phone", op)
                    if best is None or cand[:2] < best[:2]:
                        best = cand
                    continue

                if dist <= 200.0 and ohosts:
                    if (ohps & op["host_paths"]) and any(h not in PORTAL_HOSTS for h in (ohosts & op["hosts"])):
                        cand = (2, dist, "website_exact", op)
                        if best is None or cand[:2] < best[:2]:
                            best = cand
                        continue
                    shared_non_portal = (ohosts & op["hosts"]) - PORTAL_HOSTS
                    if shared_non_portal and (dist <= 150.0 or bool(otoks & op["tokens"])):
                        cand = (3, dist, "website_host", op)
                        if best is None or cand[:2] < best[:2]:
                            best = cand
                        continue

                if not oname or not op["nname"]:
                    continue

                if dist <= 250.0 and (oname == op["nname"] or (osname and osname == op["sname"])):
                    cand = (4, dist, "name_exact", op)
                    if best is None or cand[:2] < best[:2]:
                        best = cand
                    continue

                if dist <= 150.0:
                    if len(osname) >= 4 and len(op["sname"]) >= 4:
                        if (f" {osname} " in f" {op['sname']} ") or (f" {op['sname']} " in f" {osname} "):
                            cand = (5, dist, "name_contains", op)
                            if best is None or cand[:2] < best[:2]:
                                best = cand
                            continue
                    if otoks and otoks.issubset(op["alt_set"] | op["tokens"]):
                        cand = (6, dist, "alt_words", op)
                        if best is None or cand[:2] < best[:2]:
                            best = cand
                        continue

                    osm_distinct = {t for t in op["tokens"] if t not in GENERIC_TOKENS and len(t) >= 2}
                    if otoks and op["tokens"]:
                        jacc = len(otoks & op["tokens"]) / len(otoks | op["tokens"])
                        if jacc >= 0.5 or (dist <= 80.0 and odistinct and osm_distinct and (odistinct & osm_distinct)):
                            cand = (7, dist, "token_overlap", op)
                            if best is None or cand[:2] < best[:2]:
                                best = cand
                            continue

                if dist <= 120.0 and len(osname) >= 5 and len(op["sname"]) >= 5:
                    ratio = difflib.SequenceMatcher(None, osname, op["sname"]).ratio()
                    if ratio >= 0.85:
                        cand = (8, dist, f"fuzzy_{ratio:.2f}", op)
                        if best is None or cand[:2] < best[:2]:
                            best = cand
    return best


def filter_unmatched(ov_places: list[dict], search_db: Path,
                     bbox: tuple[float, float, float, float] | None = None) -> tuple[list[dict], int]:
    """Splits `ov_places` into `(unmatched_places, matched_count)` against `search_db`."""
    osm_places, osm_grid, cell_sz = load_osm(search_db, bbox)
    unmatched: list[dict] = []
    matched = 0
    for place in ov_places:
        if match_osm(place, osm_places, osm_grid, cell_sz) is not None:
            matched += 1
        else:
            unmatched.append(place)
    return unmatched, matched


# Writing and checking <region>.overture.db

_TABLES = """
CREATE TABLE meta (key TEXT NOT NULL PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID;
CREATE TABLE kind (id INTEGER PRIMARY KEY, name TEXT NOT NULL, places INTEGER NOT NULL);
CREATE TABLE place (
    id INTEGER PRIMARY KEY,
    ov_id TEXT NOT NULL,
    name TEXT NOT NULL,
    kind INTEGER NOT NULL,
    lat INTEGER NOT NULL,
    lon INTEGER NOT NULL,
    conf INTEGER NOT NULL,
    locality TEXT,
    address TEXT,
    uri TEXT
);
CREATE TABLE cell (id INTEGER PRIMARY KEY, first INTEGER NOT NULL, places INTEGER NOT NULL);
CREATE TABLE term (word TEXT NOT NULL PRIMARY KEY, id INTEGER NOT NULL, places INTEGER NOT NULL) WITHOUT ROWID;
CREATE TABLE prefix (prefix TEXT NOT NULL PRIMARY KEY, places INTEGER NOT NULL) WITHOUT ROWID;
CREATE TABLE word (term INTEGER NOT NULL, place INTEGER NOT NULL, PRIMARY KEY (term, place)) WITHOUT ROWID;
CREATE TABLE place_word (place INTEGER NOT NULL, term INTEGER NOT NULL, PRIMARY KEY (place, term)) WITHOUT ROWID;
CREATE TABLE details (place INTEGER PRIMARY KEY, facts TEXT NOT NULL);
CREATE INDEX place_uri ON place (uri);
CREATE INDEX place_kind ON place (kind, id);
"""

_REQUIRED_TABLES = frozenset(("meta", "kind", "place", "cell", "term", "prefix", "word", "place_word", "details"))


def _first_clean(values, limit: int) -> str | None:
    for value in values or ():
        if isinstance(value, str):
            cleaned = search.clean(value, limit)
            if cleaned is not None:
                return cleaned
    return None


def _locality_of(place: dict) -> str | None:
    parts = [
        search.clean(place.get("addr_postcode"), 16),
        search.clean(place.get("addr_locality"), 80),
    ]
    return " ".join(part for part in parts if part) or None


def write(path: Path, region_id: str, release: str, places: list[dict], *,
          duplicate_websites: frozenset[str],
          duplicate_points: frozenset[str],
          duckdb_version: str = PINNED["duckdb"]["version"]) -> dict:
    """Writes `<region>.overture.db` (PMRO v1) and returns its counts."""
    if duplicate_websites is None or duplicate_points is None:
        raise ValueError("duplicate_websites and duplicate_points are required")
    path = Path(path)
    path.unlink(missing_ok=True)

    prepared = []
    for raw in places:
        name = search.clean(raw.get("name"), search.MAX_TEXT)
        ov_id = search.clean(raw.get("id") or raw.get("ov_id"), 200)
        if name is None or ov_id is None:
            continue
        lat = float(raw["lat"])
        lon = float(raw["lon"])
        lat_e7 = round(lat * 1e7)
        lon_e7 = round(lon * 1e7)
        kind_name = search.clean(raw.get("category"), search.MAX_VALUE) or "place"
        locality = _locality_of(raw) if ("addr_postcode" in raw or "addr_locality" in raw) else search.clean(
            raw.get("locality"), 120)
        address = search.clean(raw.get("addr_freeform") if "addr_freeform" in raw else raw.get("address"),
                               search.MAX_TEXT)
        conf_bp = round(float(raw.get("confidence", 0.0)) * 1000)
        uri = choose_uri(raw.get("websites"), lat, lon, duplicate_websites, duplicate_points)

        facts = {}
        website = primary_website(raw.get("websites"))
        if website is not None:
            facts["website"] = website
        phone = _first_clean(raw.get("phones"), MAX_PHONE)
        if phone is not None:
            facts["phone"] = phone
        email = _first_clean(raw.get("emails"), MAX_EMAIL)
        if email is not None:
            facts["email"] = email

        prepared.append({
            "cell": search.cell_of(lat_e7, lon_e7),
            "lat_e7": lat_e7,
            "lon_e7": lon_e7,
            "ov_id": ov_id,
            "name": name,
            "kind_name": kind_name,
            "conf": conf_bp,
            "locality": locality,
            "address": address,
            "uri": uri,
            "facts": json.dumps(facts, ensure_ascii=False, separators=(",", ":")) if facts else None,
        })

    prepared.sort(key=lambda item: (item["cell"], item["lat_e7"], item["lon_e7"], item["ov_id"]))

    kind_ids = {kname: idx for idx, kname in enumerate(sorted({item["kind_name"] for item in prepared}), start=1)}
    kind_counts = dict.fromkeys(kind_ids, 0)

    place_rows = []
    detail_rows = []
    cell_rows = []
    place_words: list[tuple[int, list[str]]] = []

    current_cell = None
    cell_first = 1
    cell_count = 0
    for pid, item in enumerate(prepared, start=1):
        cid = item["cell"]
        if cid != current_cell:
            if current_cell is not None:
                cell_rows.append((current_cell, cell_first, cell_count))
            current_cell = cid
            cell_first = pid
            cell_count = 0
        cell_count += 1

        kind_counts[item["kind_name"]] += 1
        place_rows.append((
            pid, item["ov_id"], item["name"], kind_ids[item["kind_name"]],
            item["lat_e7"], item["lon_e7"], item["conf"],
            item["locality"], item["address"], item["uri"],
        ))
        if item["facts"] is not None:
            detail_rows.append((pid, item["facts"]))

        words = list(dict.fromkeys(search.words_of(item["name"]) + (search.words_of(item["locality"]) if item["locality"] else [])))
        place_words.append((pid, words))

    if current_cell is not None:
        cell_rows.append((current_cell, cell_first, cell_count))

    all_words = sorted({word for _, words in place_words for word in words})
    term_ids = {word: idx for idx, word in enumerate(all_words, start=1)}
    term_counts = dict.fromkeys(term_ids, 0)
    prefixes: dict[str, int] = {}
    word_pairs: list[tuple[int, int]] = []
    for pid, words in place_words:
        for word in words:
            term_counts[word] += 1
            word_pairs.append((term_ids[word], pid))
            for length in range(1, min(3, len(word)) + 1):
                pref = word[:length]
                prefixes[pref] = prefixes.get(pref, 0) + 1
    word_pairs.sort()

    west = min((item["lon_e7"] for item in prepared), default=0)
    east = max((item["lon_e7"] for item in prepared), default=0)
    south = min((item["lat_e7"] for item in prepared), default=0)
    north = max((item["lat_e7"] for item in prepared), default=0)

    counts = {
        "places": len(place_rows),
        "details": len(detail_rows),
        "words": len(word_pairs),
    }
    meta = {
        "format": str(FORMAT),
        "region": region_id,
        "source": f"overture@{release}",
        "tool": f"duckdb@{duckdb_version}",
        "uris": "release",
        "west": str(west),
        "south": str(south),
        "east": str(east),
        "north": str(north),
        **{key: str(val) for key, val in counts.items()},
    }

    db = sqlite3.connect(path, isolation_level=None)
    try:
        db.execute("PRAGMA page_size = 4096")
        db.execute("PRAGMA journal_mode = OFF")
        db.execute("PRAGMA synchronous = OFF")
        db.execute("PRAGMA temp_store = FILE")
        db.execute(f"PRAGMA application_id = {APPLICATION_ID}")
        db.execute(f"PRAGMA user_version = {FORMAT}")
        db.execute("BEGIN")
        for statement in _TABLES.split(";"):
            if statement.strip():
                db.execute(statement)
        db.executemany("INSERT INTO kind VALUES (?, ?, ?)",
                       [(idx, kname, kind_counts[kname]) for kname, idx in sorted(kind_ids.items(), key=lambda kv: kv[1])])
        db.executemany("INSERT INTO place VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", place_rows)
        db.executemany("INSERT INTO cell VALUES (?, ?, ?)", cell_rows)
        db.executemany("INSERT INTO term VALUES (?, ?, ?)",
                       [(word, term_ids[word], term_counts[word]) for word in all_words])
        db.executemany("INSERT INTO prefix VALUES (?, ?)", sorted(prefixes.items()))
        db.executemany("INSERT INTO word VALUES (?, ?)", word_pairs)
        db.executemany("INSERT INTO place_word VALUES (?, ?)", sorted((pid, tid) for tid, pid in word_pairs))
        db.executemany("INSERT INTO details VALUES (?, ?)", detail_rows)
        db.executemany("INSERT INTO meta VALUES (?, ?)", sorted(meta.items()))
        db.execute("COMMIT")
        db.execute("ANALYZE")
        db.execute("VACUUM")
        problems = [row[0] for row in db.execute("PRAGMA integrity_check")]
        if problems != ["ok"]:
            raise PackError(f"{path.name}: SQLite finds it damaged: {problems[:3]}")
    finally:
        db.close()
    return counts


def _release_date(source_value: str) -> str:
    raw = source_value.removeprefix("overture@").strip()
    date_part = raw.split(".", 1)[0]
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_part):
        return date_part
    raise PackError(f"Overture source {source_value!r} names no YYYY-MM-DD release date")


def check(path: Path, region_id: str | None = None) -> dict:
    """Checks an Overture places file against the app's PMRO format 1 contract and returns its facts."""
    path = Path(path)
    size = check_size(path, MAX_FILE_BYTES)
    try:
        db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            if db.execute("PRAGMA application_id").fetchone()[0] != APPLICATION_ID:
                raise PackError(f"{path.name} is not an Overture places file: its application id is another")
            if db.execute("PRAGMA user_version").fetchone()[0] != FORMAT:
                raise PackError(f"{path.name} is not an Overture places file of format {FORMAT}")
            if db.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal":
                raise PackError(f"{path.name} is in write-ahead mode, which cannot be opened read-only on a phone")
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type = 'table'")}
            missing_tables = sorted(_REQUIRED_TABLES - tables)
            if missing_tables:
                raise PackError(f"{path.name} has no table {missing_tables[0]}")
            columns = {row[1] for row in db.execute("PRAGMA table_info(place)")}
            if "uri" not in columns:
                raise PackError(f"{path.name}: place table has no uri column")
            indexes = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type = 'index' AND tbl_name = 'place'")}
            if "place_uri" not in indexes:
                raise PackError(f"{path.name}: place table has no place_uri index")
            meta = dict(db.execute("SELECT key, value FROM meta"))
            counted = {
                "places": db.execute("SELECT COUNT(*) FROM place").fetchone()[0],
                "details": db.execute("SELECT COUNT(*) FROM details").fetchone()[0],
            }
            cell_sum = db.execute("SELECT COALESCE(SUM(places), 0) FROM cell").fetchone()[0]
        finally:
            db.close()
    except (sqlite3.Error, IndexError, UnicodeDecodeError) as error:
        raise PackError(f"{path.name} is not an Overture places file: {error}") from error

    if meta.get("format") != str(FORMAT):
        raise PackError(f"{path.name}: its meta table names format {meta.get('format')!r}, not {FORMAT}")
    if region_id is not None and meta.get("region") != region_id:
        raise PackError(f"{path.name} is the Overture places file of {meta.get('region')!r}, not of {region_id}")
    source_val = meta.get("source") or ""
    if not source_val.startswith("overture@"):
        raise PackError(f"{path.name} does not name its Overture release")
    release_date = _release_date(source_val)
    if meta.get("uris") != "release":
        raise PackError(f"{path.name}: its links were not checked against the whole release (meta uris={meta.get('uris')!r})")
    for name, count in counted.items():
        if meta.get(name) != str(count):
            raise PackError(f"{path.name}: it names {meta.get(name)} {name} and holds {count}")
    if cell_sum != counted["places"]:
        raise PackError(f"{path.name}: cell table counts {cell_sum} places, place table holds {counted['places']}")

    return {
        "name": path.name,
        "kind": KIND,
        "size": size,
        "sha256": sha256_of(path),
        "source": {"schema": SCHEMA, "tool": meta.get("tool", ""), "release": release_date},
        "places": counted["places"],
        "details": counted["details"],
    }


def read_duplicates_file(path: Path) -> tuple[str, frozenset[str], frozenset[str]]:
    """Reads and strictly validates an Overture duplicates JSON file."""
    path = Path(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise PackError(f"{path}: could not read Overture duplicates: {error}") from error
    if not isinstance(data, dict):
        raise PackError(f"{path} is not a JSON object")
    release = data.get("release")
    if not isinstance(release, str) or not release or release != release.strip():
        raise PackError(f"{path}: missing or invalid 'release'")
    _release_date(f"overture@{release}")
    websites = data.get("duplicate_websites")
    if not isinstance(websites, list) or not all(isinstance(item, str) for item in websites):
        raise PackError(f"{path}: missing or invalid 'duplicate_websites' list")
    points = data.get("duplicate_points")
    if not isinstance(points, list) or not all(isinstance(item, str) for item in points):
        raise PackError(f"{path}: missing or invalid 'duplicate_points' list")
    return release, frozenset(websites), frozenset(points)


def write_duplicates_file(path: Path, release: str,
                          duplicate_websites: frozenset[str],
                          duplicate_points: frozenset[str]) -> dict:
    """Writes the release-wide duplicates JSON file and returns its size and SHA-256."""
    _release_date(f"overture@{release}")
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "release": release,
        "duplicate_websites": sorted(duplicate_websites),
        "duplicate_points": sorted(duplicate_points),
    }
    path.write_text(json.dumps(payload, separators=(",", ":")) + "\n", encoding="utf-8")
    return {"release": release, "size": path.stat().st_size, "sha256": sha256_of(path)}


def write_plan_info(path: Path, release: str, parts: list[dict] | list[str], mirror: str,
                    duplicates_facts: dict) -> dict:
    """Writes `<plan>/overture.json` pinning the Overture release, STAC parts and duplicates digest."""
    _release_date(f"overture@{release}")
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    serial_parts: list[dict | str] = []
    for part in parts:
        if isinstance(part, str):
            serial_parts.append(part)
        else:
            serial_parts.append({
                "id": part.get("id", ""),
                "bbox": [float(v) for v in part["bbox"]],
                "assets": dict(part["assets"]),
            })
    info = {
        "release": release,
        "mirror": mirror,
        "parts": serial_parts,
        "duplicates": {"size": int(duplicates_facts["size"]), "sha256": str(duplicates_facts["sha256"])},
    }
    path.write_text(json.dumps(info, indent=1) + "\n", encoding="utf-8")
    return info


def read_plan_info(plan_dir: Path) -> dict:
    """Reads and validates `<plan>/overture.json`."""
    path = Path(plan_dir) / PLAN_INFO_FILE
    try:
        info = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise PackError(f"{path}: could not read the plan's Overture info: {error}") from error
    if not isinstance(info, dict):
        raise PackError(f"{path}: not a JSON object")
    release = info.get("release")
    if not isinstance(release, str) or not release or release != release.strip():
        raise PackError(f"{path}: missing or invalid 'release'")
    _release_date(f"overture@{release}")
    mirror = info.get("mirror")
    if not isinstance(mirror, str) or mirror not in ("aws", "azure"):
        raise PackError(f"{path}: invalid mirror {mirror!r}")
    parts = info.get("parts")
    if not isinstance(parts, list) or not parts:
        raise PackError(f"{path}: missing or empty 'parts'")
    parsed_parts: list[dict | str] = []
    for part in parts:
        if isinstance(part, str) and part:
            parsed_parts.append(part)
        elif isinstance(part, dict):
            bbox = part.get("bbox")
            assets = part.get("assets")
            if (not isinstance(bbox, list) or len(bbox) != 4
                    or any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v))
                           for v in bbox)):
                raise PackError(f"{path}: invalid part bbox")
            west, south, east, north = (float(v) for v in bbox)
            if west > east or south > north:
                raise PackError(f"{path}: inverted part bbox")
            if (not isinstance(assets, dict) or not assets
                    or any(not isinstance(k, str) or not k or not isinstance(v, str)
                           or urllib.parse.urlsplit(v).scheme != "https" for k, v in assets.items())):
                raise PackError(f"{path}: invalid part assets")
            parsed_parts.append({
                "id": str(part.get("id", "")),
                "bbox": (west, south, east, north),
                "assets": dict(assets),
            })
        else:
            raise PackError(f"{path}: invalid part entry")
    dups = info.get("duplicates")
    if (not isinstance(dups, dict) or not isinstance(dups.get("size"), int) or isinstance(dups.get("size"), bool)
            or dups["size"] <= 0 or not isinstance(dups.get("sha256"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", dups["sha256"])):
        raise PackError(f"{path}: missing or invalid 'duplicates' size/sha256")
    return {"release": release, "mirror": mirror, "parts": parsed_parts, "duplicates": dups}


def check_duplicates_file(path: Path, expected: dict) -> tuple[str, frozenset[str], frozenset[str]]:
    """Checks `path` against `<plan>/overture.json` and returns `(release, dup_websites, dup_points)`."""
    path = Path(path)
    if not path.exists():
        raise PackError(f"the Overture duplicates file {path.name} is missing (the build's cache was not restored)")
    if path.stat().st_size != expected["duplicates"]["size"] or sha256_of(path) != expected["duplicates"]["sha256"]:
        raise PackError(f"the Overture duplicates file {path.name} is not the one the plan names")
    release, dup_websites, dup_points = read_duplicates_file(path)
    if release != expected["release"]:
        raise PackError(f"the Overture duplicates file is for release {release!r}, not {expected['release']!r}")
    return release, dup_websites, dup_points


def file_name(region_id: str) -> str:
    return f"{file_stem(region_id)}.{NAME}.db"


def build(region, search_db: Path, out_dir: Path, duckdb_bin: Path,
          parts: list[dict] | list[str], release: str, *,
          duplicate_websites: frozenset[str],
          duplicate_points: frozenset[str],
          mirror: str = "aws",
          memory_limit: str = DEFAULT_DUCKDB_MEMORY,
          temp_dir: Path | None = None) -> dict:
    """Builds `<region>.overture.db` into `out_dir` from Overture parts + `<region>.search.db`."""
    if duplicate_websites is None or duplicate_points is None:
        raise ValueError("duplicate_websites and duplicate_points are required")
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / file_name(region.id)
    started = time.time()
    try:
        box = region.bbox
        relevant = intersecting_parts(parts, box) if parts and isinstance(parts[0], dict) else list(parts)
        raw_places = read_overture(duckdb_bin, relevant, box, getattr(region, "geometry", None),
                                   mirror=mirror, memory_limit=memory_limit, temp_dir=temp_dir)
        unmatched, matched = filter_unmatched(raw_places, search_db, box)
        version = _duckdb_version(duckdb_bin)
        write(path, region.id, release, unmatched, duckdb_version=version,
              duplicate_websites=duplicate_websites, duplicate_points=duplicate_points)
        facts = check(path, region.id)
    except PackError:
        path.unlink(missing_ok=True)
        raise
    except (sqlite3.Error, RuntimeError, ValueError, OSError) as error:
        path.unlink(missing_ok=True)
        raise PackError(f"{path.name} could not be built: {type(error).__name__}: {error}") from error
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    facts["matched"] = matched
    facts["seconds"] = round(time.time() - started, 1)
    return facts


__all__ = [
    "APPLICATION_ID", "DEFAULT_DUCKDB_MEMORY", "DUPLICATES_FILE", "FORMAT", "KIND", "MAX_FILE_BYTES",
    "MIN_CONFIDENCE", "NAME", "PLAN_INFO_FILE", "SCHEMA", "STAC_CATALOG", "TRACKING_PARAMS", "build",
    "check", "check_duplicates_file", "choose_uri", "discover_release", "file_name", "filter_unmatched",
    "fold_website", "geo_uri", "intersecting_parts", "load_osm", "match_osm", "normalize_website",
    "point_in_geometry", "primary_website", "read_duplicates_file", "read_overture", "read_plan_info",
    "scan_release_duplicates", "write", "write_duplicates_file", "write_plan_info",
]
