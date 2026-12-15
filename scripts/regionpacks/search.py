"""A region's search file: its named places, its address points and the details of its places.

The file is built from the same OpenStreetMap extract as the region's tiles, with pyosmium, and is
an SQLite database the app opens read-only. docs/search.md describes its format; this module is
what writes it.

What goes in:

- **Places:** every named element with a tag that says what it is (`amenity`, `shop`, `place`,
  `tourism`, ...; `kind_of`), at its node, at the middle of its way or of its multipolygon's
  largest outer ring.
- **Streets and waterways:** the named ways of one name are one place per city, town or village
  they pass through, at a point on one of them (`merge_lines`).
- **Addresses:** every element with `addr:housenumber` and `addr:street` (or `addr:place`), by
  street name, packed per street and part of the map (`pack_houses`).
- **Details:** for every named element, the tags a place page shows (`DETAIL_KEYS`).

The words of a name are compared as the app compares them (`normalize`, the app's
`normalizeForMatch`), and a place's district and town are found as the app finds them
(`Localities`, the app's class of that name). tests/fixtures/search/contract.json holds cases of
both that the app's tests read too.

Only `build` needs pyosmium; everything else is Python's standard library.
"""
from __future__ import annotations

import json
import math
import sqlite3
import time
import unicodedata
from array import array
from pathlib import Path

from .cut import MAX_FILE_BYTES, PackError, check_size, file_stem
from .tools import sha256_of

FORMAT = 1
SCHEMA = f"pubky-maps-search@{FORMAT}"
# "PMRS": says the file is a Pubky Maps region search file, in SQLite's application_id.
APPLICATION_ID = 0x504D5253
# The pinned pyosmium (requirements-search.txt); `read_extract` refuses another version.
PYOSMIUM = "4.4.0"
NAME = "search"
KIND = "search"

NODE, WAY, RELATION = 0, 1, 2

# The tags a place page shows: the app's OsmDetails.KEYS.
DETAIL_KEYS = (
    "opening_hours", "phone", "contact:phone", "website", "contact:website", "email", "contact:email",
    "wheelchair", "cuisine", "operator", "level", "payment:lightning", "payment:lightning_contactless",
    "payment:onchain", "currency:XBT",
)

# Other names a place is found by, besides `name`. A town or district also by its name in any language.
OTHER_NAMES = ("alt_name", "short_name", "official_name", "int_name", "loc_name", "name:en")

# Side of a cell of the place grid, in 1e-7 degrees (0.01 degrees, about 1 km), and how a cell is numbered.
CELL = 100_000
CELL_COLUMNS = 65_536

# Side of a cell of the address grid, in 1e-7 degrees (0.1 degrees, about 10 km: a town), and its numbering.
ADDRESS_CELL = 1_000_000
ADDRESS_CELL_COLUMNS = 4_096
# A row of `address` is numbered by its street and its cell: more than any cell's number.
ADDRESS_STREET = 8_388_608

# A value longer than this is cut: no name, number or detail is that long, and a file must not grow by one bad tag.
MAX_TEXT = 500
MAX_NUMBER = 24
# The value of a kind's tag (`cafe`) is cut here.
MAX_VALUE = 80
# An `addr:housenumber` gives at most this many houses.
MAX_NUMBERS = 8


# Words

def _folds() -> dict[str, str]:
    table: dict[str, str] = {}
    for letters, to in (
        ("àáâãäåāăą", "a"), ("çćĉċč", "c"), ("ďđ", "d"), ("èéêëēĕėęě", "e"), ("ĝğġģ", "g"),
        ("ìíîïĩīĭįı", "i"), ("ñńņňŉ", "n"), ("òóôõöøōŏő", "o"), ("ŕŗř", "r"), ("śŝşšș", "s"),
        ("ţťŧț", "t"), ("ùúûüũūŭůűų", "u"), ("ýÿŷ", "y"), ("źżž", "z"),
    ):
        for letter in letters:
            table[letter] = to
    table.update({"ß": "ss", "æ": "ae", "œ": "oe", "ł": "l"})
    return table


_FOLDS = _folds()
_LETTER_OR_DIGIT = frozenset(("Lu", "Ll", "Lt", "Lm", "Lo", "Nd"))


def _fold(char: str) -> str:
    """One lower-case character as the app compares it: folded, kept, or a space."""
    folded = _FOLDS.get(char)
    if folded is not None:
        return folded
    # The app walks UTF-16 units: a character beyond the Basic Multilingual Plane is two units that
    # are no letters, so it separates words there, and it must here.
    if ord(char) <= 0xFFFF and unicodedata.category(char) in _LETTER_OR_DIGIT:
        return char
    return " "


def normalize(text: str) -> str:
    """Text as the app's search compares it (its `normalizeForMatch`).

    Lower case, the accents of Latin letters removed (ü as u, ß as ss), everything that is no
    letter or digit a space, single spaces.
    """
    return " ".join("".join(_fold(char) for char in text.lower()).split())


def words_of(text: str) -> list[str]:
    """The words of a text, each once, in the order they come."""
    return list(dict.fromkeys(normalize(text).split()))


# Districts and towns

METERS_PER_DEGREE = 111_320.0
SETTLEMENT_REACH = {"city": 12_000.0, "town": 5_000.0, "village": 2_000.0}
DISTRICT_REACH = {"borough": 4_000.0, "suburb": 2_500.0, "quarter": 1_200.0, "neighbourhood": 600.0, "hamlet": 800.0}
_LOCALITY_CELL_DEGREES = 0.02
_MIN_COS = 0.01


def _meters_between(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    d_lat = (lat1 - lat2) * METERS_PER_DEGREE
    d_lon = (lon1 - lon2) * METERS_PER_DEGREE * math.cos((lat1 + lat2) / 2 * math.pi / 180)
    return math.sqrt(d_lat * d_lat + d_lon * d_lon)


class _LabelGrid:
    """Labels in cells of 0.02 degrees, each in every cell its reach touches."""

    def __init__(self, labels: list[tuple[str, str, float, float]], reach: dict[str, float]):
        self.cells: dict[tuple[int, int], list[tuple[str, str, float, float, float]]] = {}
        for name, kind, lat, lon in labels:
            far = reach[kind]
            lat_cells = far / METERS_PER_DEGREE / _LOCALITY_CELL_DEGREES
            lon_cells = lat_cells / max(math.cos(lat * math.pi / 180), _MIN_COS)
            row, column = lat / _LOCALITY_CELL_DEGREES, lon / _LOCALITY_CELL_DEGREES
            label = (name, normalize(name), lat, lon, far)
            for r in range(math.floor(row - lat_cells), math.ceil(row + lat_cells) + 1):
                for c in range(math.floor(column - lon_cells), math.ceil(column + lon_cells) + 1):
                    self.cells.setdefault((r, c), []).append(label)

    def _at(self, lat: float, lon: float):
        return self.cells.get((math.floor(lat / _LOCALITY_CELL_DEGREES), math.floor(lon / _LOCALITY_CELL_DEGREES)), ())

    def nearest(self, lat: float, lon: float, own: str | None):
        """The label nearest the point for its reach, not named `own`; None when none reaches it."""
        best, best_share = None, math.inf
        for label in self._at(lat, lon):
            share = _meters_between(lat, lon, label[2], label[3]) / label[4]
            if share > 1.0 or share >= best_share or label[1] == own:
                continue
            best, best_share = label, share
        return best


class Localities:
    """Where a place lies, "Hottingen, Zürich": the app's `Localities`, over a region's place labels.

    The district (borough, suburb, quarter, neighbourhood, hamlet) and the settlement (city, town,
    village) whose label is nearest, each distance divided by how far a label of its kind reaches.
    A label farther than its reach names nothing.
    """

    def __init__(self, labels: list[tuple[str, str, float, float]]):
        """labels: (name, the value of its `place` tag, latitude, longitude) of every place label."""
        self.districts = _LabelGrid([label for label in labels if label[1] in DISTRICT_REACH], DISTRICT_REACH)
        self.settlements = _LabelGrid([label for label in labels if label[1] in SETTLEMENT_REACH], SETTLEMENT_REACH)

    def of(self, key: str, value: str, name: str, lat: float, lon: float) -> str | None:
        """The district and settlement of a place; a settlement's label has none, a district's only its settlement."""
        if key != "place":
            return self._name(lat, lon, None, True)
        if value in SETTLEMENT_REACH:
            return None
        return self._name(lat, lon, normalize(name), value not in DISTRICT_REACH)

    def at(self, lat: float, lon: float) -> str | None:
        return self._name(lat, lon, None, True)

    def settlement_at(self, lat: float, lon: float) -> str | None:
        """The city, town or village a point lies in, without its district."""
        label = self.settlements.nearest(lat, lon, None)
        return None if label is None else label[0]

    def _name(self, lat: float, lon: float, own: str | None, with_district: bool) -> str | None:
        settlement = self.settlements.nearest(lat, lon, own)
        district = self.districts.nearest(lat, lon, own) if with_district else None
        if district is not None and settlement is not None and district[1] == settlement[1]:
            district = None  # "Winterthur, Winterthur" says it once
        return ", ".join(label[0] for label in (district, settlement) if label is not None) or None


# What an element is

# Places too large to look for inside a region (the app leaves the same out of its own index).
_SKIPPED_PLACES = frozenset(("continent", "country", "state", "province", "region", "county", "municipality",
                             "sea", "ocean"))
_RAILWAY = frozenset(("station", "halt", "tram_stop", "subway_entrance"))
_HIGHWAY_POINTS = frozenset(("bus_stop", "services", "rest_area", "motorway_junction"))
# Ways with `highway` that are no street to find by name.
_NOT_STREETS = frozenset(("bus_stop", "platform", "services", "rest_area", "construction", "proposed", "elevator",
                          "corridor", "razed", "abandoned"))
_WATERWAY_LINES = frozenset(("river", "canal", "stream"))
_WATERWAY_POINTS = frozenset(("waterfall", "dam", "weir", "lock_gate", "dock", "boatyard"))
_NOT_NATURAL = frozenset(("tree", "tree_row", "shrub", "coastline"))
_BOUNDARY = frozenset(("national_park", "protected_area"))
_NO = frozenset(("no", ""))
# The first of these keys an element has says what it is.
_ANY_VALUE = ("amenity", "shop", "tourism", "leisure", "historic", "office", "craft", "healthcare", "emergency", "club")

LINE_KEYS = ("highway", "waterway")


def line_of(tags: dict[str, str]) -> tuple[str, str] | None:
    """(key, value) when a named way is a street or a waterway, to merge with the others of its name."""
    highway = tags.get("highway")
    if highway is not None and highway not in _NOT_STREETS and highway not in _NO:
        return "highway", highway
    if "highway" not in tags and tags.get("waterway") in _WATERWAY_LINES:
        return "waterway", tags["waterway"]
    return None


def kind_of(tags: dict[str, str]) -> tuple[str, str] | None:
    """The tag that says what a named element is, or None when it is nothing search lists."""
    value = tags.get("place")
    if value is not None and value not in _SKIPPED_PLACES and value not in _NO:
        return "place", value
    if tags.get("aeroway") in ("aerodrome", "terminal", "heliport"):
        return "aeroway", tags["aeroway"]
    if tags.get("railway") in _RAILWAY:
        return "railway", tags["railway"]
    if tags.get("highway") in _HIGHWAY_POINTS:
        return "highway", tags["highway"]
    for key in _ANY_VALUE:
        value = tags.get(key)
        if value is not None and value not in _NO:
            return key, value
    value = tags.get("natural")
    if value is not None and value not in _NOT_NATURAL and value not in _NO:
        return "natural", value
    if tags.get("waterway") in _WATERWAY_POINTS:
        return "waterway", tags["waterway"]
    value = tags.get("man_made")
    if value is not None and value not in _NO:
        return "man_made", value
    if tags.get("public_transport") in ("station", "platform") and "highway" not in tags and "railway" not in tags:
        return "public_transport", tags["public_transport"]
    if tags.get("boundary") in _BOUNDARY:
        return "boundary", tags["boundary"]
    value = tags.get("landuse")
    if value is not None and value not in _NO:
        return "landuse", value
    value = tags.get("building")
    if value is not None and value not in _NO:
        return "building", value
    return None


# Characters that turn the direction of the text after them, and the byte order mark: never part of a name.
_DIRECTION = frozenset("\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069\ufeff")


def _plain(char: str) -> str:
    if char in _DIRECTION:
        return ""
    # A control character or the space without a width separates what is beside it, as a space does.
    return " " if unicodedata.category(char) == "Cc" or char == "\u200b" else char


def clean(value: str | None, limit: int = MAX_TEXT) -> str | None:
    """A tag's value without control characters and spaces around it; None when nothing is left.

    The characters that set the direction of text are left out too: they would reorder the text
    beside them on a screen. Joiners inside words stay.
    """
    if value is None:
        return None
    text = " ".join("".join(map(_plain, value)).split())
    return text[:limit].rstrip() or None


def details_of(tags: dict[str, str]) -> dict[str, str]:
    found = {}
    for key in DETAIL_KEYS:
        value = clean(tags.get(key))
        if value is not None:
            found[key] = value
    return found


def numbers_of(value: str | None) -> list[str]:
    """The house numbers of an `addr:housenumber`: "12 A" is "12a", "3;5" and "3, 5" are two."""
    if value is None:
        return []
    numbers = []
    for part in value.replace(";", ",").split(","):
        number = "".join((clean(part) or "").lower().split())[:MAX_NUMBER]
        if number and number not in numbers:
            numbers.append(number)
    return numbers[:MAX_NUMBERS]


def other_words(tags: dict[str, str], name: str, every_language: bool) -> str | None:
    """The words of an element's other names that its name does not have, as one text."""
    own = set(words_of(name))
    languages = sorted(key for key in tags if key.startswith("name:") and 2 <= len(key) - 5 <= 3) if every_language else []
    found: dict[str, None] = {}
    # The names people use first, then the languages in their order: when a place has more words
    # than fit, the last languages' are the ones left out, and no word is cut in two.
    for key in [*OTHER_NAMES, *languages]:
        for part in tags.get(key, "").split(";"):
            for word in words_of(part[:MAX_TEXT]):
                # One character alone is what the app's folding leaves of scripts it cannot split into words.
                if word not in own and len(word) > 1:
                    found[word] = None
    kept: list[str] = []
    length = 0
    for word in found:
        if length + len(word) + (1 if kept else 0) > MAX_TEXT:
            break
        length += len(word) + (1 if kept else 0)
        kept.append(word)
    return " ".join(sorted(kept)) or None


def cell_of(lat: int, lon: int) -> int:
    """The grid cell of a point in 1e-7 degrees: its row from the south pole, its column from 180 west."""
    return (lat + 900_000_000) // CELL * CELL_COLUMNS + (lon + 1_800_000_000) // CELL


def address_cell_of(lat: int, lon: int) -> int:
    """The cell of the address grid a point lies in."""
    return (lat + 900_000_000) // ADDRESS_CELL * ADDRESS_CELL_COLUMNS + (lon + 1_800_000_000) // ADDRESS_CELL


# Addresses

def _varint(value: int, out: bytearray) -> None:
    while value >= 0x80:
        out.append(value & 0x7F | 0x80)
        value >>= 7
    out.append(value)


def pack_houses(houses: list[tuple[str, int, int, int, int, int]]) -> bytes:
    """The houses of one street in one cell of the address grid, as the file keeps them.

    houses: (number, latitude, longitude, element type, element id, area id or 0), in the order
    they are kept; element id 0 for a house without an element of its own. Each becomes: the
    number's length in bytes and its UTF-8 bytes; the latitude and the longitude, each as its
    distance from the cell's south-west corner in 1e-7 degrees; the element id times 4 plus its
    type, 0 for none; the area's id, 0 for none. Every number is a varint: 7 bits a byte, the
    lowest first, the high bit set on every byte but the last.
    """
    out = bytearray()
    for number, lat, lon, osm_type, osm_id, area in houses:
        text = number.encode("utf-8")
        _varint(len(text), out)
        out += text
        _varint((lat + 900_000_000) % ADDRESS_CELL, out)
        _varint((lon + 1_800_000_000) % ADDRESS_CELL, out)
        _varint(osm_id * 4 + osm_type if osm_id else 0, out)
        _varint(area, out)
    return bytes(out)


def unpack_houses(cell: int, data: bytes) -> list[tuple[str, int, int, int, int, int]]:
    """What `pack_houses` packed for the cell: (number, latitude, longitude, element type, element id, area id)."""
    south = cell // ADDRESS_CELL_COLUMNS * ADDRESS_CELL - 900_000_000
    west = cell % ADDRESS_CELL_COLUMNS * ADDRESS_CELL - 1_800_000_000
    position = 0

    def varint() -> int:
        nonlocal position
        value = shift = 0
        while True:
            byte = data[position]
            position += 1
            value |= (byte & 0x7F) << shift
            if byte < 0x80:
                return value
            shift += 7

    houses = []
    while position < len(data):
        length = varint()
        number = data[position:position + length].decode("utf-8")
        position += length
        lat, lon, osm, area = varint(), varint(), varint(), varint()
        houses.append((number, south + lat, west + lon, osm % 4, osm // 4, area))
    return houses


# Streets and waterways

# Ways of one name whose nodes lie in the same or neighbouring cells of this size are one line (about 300 m).
_LINE_CELL = 30_000
# The more important road names the street when its pieces differ.
_HIGHWAY_ORDER = ("motorway", "trunk", "primary", "secondary", "tertiary", "unclassified", "residential",
                  "living_street", "pedestrian", "service", "track", "cycleway", "footway", "path", "steps")


class _Line:
    __slots__ = ("key", "value", "name", "way", "points")

    def __init__(self, key: str, value: str, name: str, way: int, points: array):
        self.key, self.value, self.name, self.way, self.points = key, value, name, way, points


def _middle(points: array) -> tuple[int, int]:
    """The node of a way nearest the mean of its nodes: a point on the way."""
    count = len(points) // 2
    mean_lat = sum(points[0::2]) / count
    mean_lon = sum(points[1::2]) / count
    best = min(range(count), key=lambda i: (points[2 * i] - mean_lat) ** 2 + (points[2 * i + 1] - mean_lon) ** 2)
    return points[2 * best], points[2 * best + 1]


def merge_lines(lines: list[_Line], localities: Localities) -> list[dict]:
    """One place for the ways of one name that touch, per town they pass through.

    A street is drawn as many ways, and a long one passes through several towns: "Hauptstrasse" is
    one row in each of them, with the district its middle piece lies in, and never one row for a
    whole valley.
    """
    groups: dict[tuple[str, str, str | None], list[tuple[_Line, int, int]]] = {}
    for line in lines:
        lat, lon = _middle(line.points)
        town = localities.settlement_at(lat / 1e7, lon / 1e7)
        groups.setdefault((line.key, line.name, town), []).append((line, lat, lon))
    places = []
    for (key, name, _), members in groups.items():
        parent = list(range(len(members)))

        def find(i: int) -> int:
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        seen: dict[tuple[int, int], int] = {}
        for index, (line, _, _) in enumerate(members):
            points = line.points
            cells = {(points[i] // _LINE_CELL, points[i + 1] // _LINE_CELL) for i in range(0, len(points), 2)}
            for row, column in cells:
                for r in (row - 1, row, row + 1):
                    for c in (column - 1, column, column + 1):
                        other = seen.get((r, c))
                        if other is not None:
                            parent[find(index)] = find(other)
            for cell in cells:
                seen[cell] = index
        clusters: dict[int, list[int]] = {}
        for index in range(len(members)):
            clusters.setdefault(find(index), []).append(index)
        for indexes in clusters.values():
            # The piece nearest the middle of all of them stands for the street.
            mean_lat = sum(members[i][1] for i in indexes) / len(indexes)
            mean_lon = sum(members[i][2] for i in indexes) / len(indexes)
            best = min(indexes, key=lambda i: ((members[i][1] - mean_lat) ** 2 + (members[i][2] - mean_lon) ** 2,
                                               members[i][0].way))
            values = {members[i][0].value for i in indexes}
            value = next((v for v in _HIGHWAY_ORDER if v in values), None) if key == "highway" else None
            places.append({
                "name": name, "alt": None, "osm_type": WAY, "osm_id": members[best][0].way,
                "key": key, "value": value or min(values), "lat": members[best][1], "lon": members[best][2],
                "locality": localities.at(members[best][1] / 1e7, members[best][2] / 1e7), "line": 1, "address": None,
            })
    return places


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
    return points if points else None


def _centre(points: array) -> tuple[int, int]:
    """The middle of a way's or ring's nodes; a closed one's first node counts once."""
    count = len(points) // 2
    if count > 1 and points[0] == points[-2] and points[1] == points[-1]:
        count -= 1
    return round(sum(points[0:2 * count:2]) / count), round(sum(points[1:2 * count:2]) / count)


class Spool:
    """Rows kept in a temporary file instead of in memory: a large region has millions of addresses."""

    def __init__(self, columns: int):
        self._db = sqlite3.connect("", isolation_level=None)  # a private file, gone when closed
        self._db.execute("PRAGMA journal_mode = OFF")
        self._db.execute("PRAGMA synchronous = OFF")
        self._db.execute(f"CREATE TABLE rows ({', '.join(f'c{i}' for i in range(columns))})")
        self._insert = f"INSERT INTO rows VALUES ({', '.join('?' * columns)})"
        self._waiting: list[tuple] = []
        self._count = 0

    def append(self, row: tuple) -> None:
        self._waiting.append(row)
        self._count += 1
        if len(self._waiting) >= 50_000:
            self._flush()

    def _flush(self) -> None:
        if self._waiting:
            self._db.execute("BEGIN")
            self._db.executemany(self._insert, self._waiting)
            self._db.execute("COMMIT")
            self._waiting = []

    def __len__(self) -> int:
        return self._count

    def __iter__(self):
        self._flush()
        return iter(self._db.execute("SELECT * FROM rows"))

    def close(self) -> None:
        self._db.close()


def read_extract(pbf: Path) -> dict:
    """What a search file is made of, read from an OpenStreetMap extract with pyosmium.

    The addresses come in a `Spool`; close it when the file is written.
    """
    try:
        import osmium
        from osmium.version import pyosmium_release
    except ImportError as error:
        raise PackError(f"the search file needs pyosmium {PYOSMIUM} "
                        f"(pip install --no-deps --require-hashes -r requirements-search.txt): {error}") from error
    if pyosmium_release != PYOSMIUM:
        raise PackError(f"the search file is built with pyosmium {PYOSMIUM}, and this is pyosmium {pyosmium_release}")
    reader = osmium.io.Reader(str(pbf))
    try:
        data = reader.header().get("osmosis_replication_timestamp")
    finally:
        reader.close()
    if not data:
        raise PackError(f"{Path(pbf).name} does not say how old its OpenStreetMap data is: it has no replication time")

    places: list[dict] = []
    lines: list[_Line] = []
    addresses = Spool(8)
    details: list[tuple[int, int, str]] = []
    detailed_relations: set[int] = set()
    counts = {"nodes": 0, "ways": 0, "relations": 0}

    def keep_details(osm_type: int, osm_id: int, tags: dict[str, str]) -> None:
        """A relation is read as itself and, when it is an area, once more as the area: its details are kept once."""
        facts = details_of(tags)
        if not facts or (osm_type == RELATION and osm_id in detailed_relations):
            return
        if osm_type == RELATION:
            detailed_relations.add(osm_id)
        details.append((osm_id, osm_type, json.dumps(facts, ensure_ascii=False, separators=(",", ":"))))

    def element(osm_type: int, osm_id: int, tags: dict[str, str], point, way_points: array | None) -> None:
        """point: () -> (lat, lon) in 1e-7 degrees, asked only when the element is kept."""
        name = clean(tags.get("name"))
        located = None
        if name is not None:
            keep_details(osm_type, osm_id, tags)
            line = line_of(tags) if osm_type == WAY and way_points is not None else None
            kind = None if line is not None else kind_of(tags)
            if kind is not None and kind[0] == "place" and osm_type == RELATION and "boundary" in tags:
                # A town's boundary, tagged as the town: its label node is the place.
                kind = kind_of({key: value for key, value in tags.items() if key != "place"})
            # A value is a word like `cafe`; one that is only control characters says nothing.
            value = clean((line or kind or ("", ""))[1], MAX_VALUE)
            if value is None:
                line = kind = None
            if line is not None:
                lines.append(_Line(line[0], value, name, osm_id, way_points))
            elif kind is not None:
                located = point()
                places.append({
                    "name": name, "alt": other_words(tags, name, every_language=kind[0] == "place"),
                    "osm_type": osm_type, "osm_id": osm_id, "key": kind[0], "value": value,
                    "lat": located[0], "lon": located[1], "line": 0, "address": _address(tags),
                })
        numbers = numbers_of(tags.get("addr:housenumber"))
        street = clean(tags.get("addr:street")) or clean(tags.get("addr:place"))
        if numbers and street is not None:
            located = located or point()
            area = _area(tags)
            for number in numbers:
                addresses.append((street, number, located[0], located[1], osm_type, osm_id, area,
                                  0 if name is None else 1))

    try:
        processor = (osmium.FileProcessor(str(pbf))
                     .with_locations()
                     .with_areas(osmium.filter.KeyFilter("name", "addr:housenumber"))
                     .with_filter(osmium.filter.KeyFilter("name", "addr:housenumber")))
        for item in processor:
            if item.is_node():
                counts["nodes"] += 1
                location = item.location
                if location.valid():
                    element(NODE, item.id, _tags(item), lambda: (location.y, location.x), None)
            elif item.is_way():
                counts["ways"] += 1
                points = _way_points(item.nodes)
                if points is not None:
                    element(WAY, item.id, _tags(item), lambda: _centre(points), points)
            elif item.is_relation():
                # Every named relation keeps its details, as the app's Overpass query for a custom area
                # answers them. One that is no area (a site, a stop area) has no point: it is no place.
                tags = _tags(item)
                if clean(tags.get("name")) is not None:
                    keep_details(RELATION, item.id, tags)
            elif item.is_area() and not item.from_way():
                counts["relations"] += 1
                rings = [_way_points(ring) for ring in item.outer_rings()]
                rings = [ring for ring in rings if ring is not None]
                if rings:
                    largest = max(rings, key=len)
                    element(RELATION, item.orig_id(), _tags(item), lambda: _centre(largest), None)
    except BaseException:
        addresses.close()
        raise
    return {"data": data, "places": places, "lines": lines, "addresses": addresses, "details": details,
            "read": counts}


def _area(tags: dict[str, str]) -> str | None:
    """An address's postcode and town, "8001 Zürich"."""
    parts = [clean(tags.get("addr:postcode"), 16), clean(tags.get("addr:city"), 80)]
    return " ".join(part for part in parts if part) or None


def _address(tags: dict[str, str]) -> tuple[str, str | None, str | None] | None:
    """A place's own address: (street, house number, postcode and town), when it names a street."""
    street = clean(tags.get("addr:street")) or clean(tags.get("addr:place"))
    if street is None:
        return None
    return street, clean(tags.get("addr:housenumber"), MAX_NUMBER), _area(tags)


# Writing the file

_TABLES = """
CREATE TABLE meta (key TEXT NOT NULL PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID;
CREATE TABLE kind (id INTEGER PRIMARY KEY, tag_key TEXT NOT NULL, tag_value TEXT NOT NULL,
    line INTEGER NOT NULL, places INTEGER NOT NULL);
CREATE TABLE locality (id INTEGER PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE street (id INTEGER PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE area (id INTEGER PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE place (id INTEGER PRIMARY KEY, name TEXT NOT NULL, alt TEXT, osm_type INTEGER NOT NULL,
    osm_id INTEGER NOT NULL, kind INTEGER NOT NULL, lat INTEGER NOT NULL, lon INTEGER NOT NULL, locality INTEGER,
    street INTEGER, number TEXT, area INTEGER);
CREATE TABLE cell (id INTEGER PRIMARY KEY, first INTEGER NOT NULL, places INTEGER NOT NULL);
CREATE TABLE term (word TEXT NOT NULL PRIMARY KEY, id INTEGER NOT NULL, places INTEGER NOT NULL,
    streets INTEGER NOT NULL) WITHOUT ROWID;
CREATE TABLE prefix (prefix TEXT NOT NULL PRIMARY KEY, places INTEGER NOT NULL) WITHOUT ROWID;
CREATE TABLE word (term INTEGER NOT NULL, place INTEGER NOT NULL, PRIMARY KEY (term, place)) WITHOUT ROWID;
CREATE TABLE place_word (place INTEGER NOT NULL, term INTEGER NOT NULL, PRIMARY KEY (place, term)) WITHOUT ROWID;
CREATE TABLE street_word (term INTEGER NOT NULL, street INTEGER NOT NULL, PRIMARY KEY (term, street)) WITHOUT ROWID;
CREATE TABLE address (id INTEGER PRIMARY KEY, houses BLOB NOT NULL);
CREATE TABLE details (osm_id INTEGER NOT NULL, osm_type INTEGER NOT NULL, facts TEXT NOT NULL,
    PRIMARY KEY (osm_id, osm_type)) WITHOUT ROWID;
CREATE INDEX place_kind ON place (kind, id);
"""

# Addresses of one street and number nearer than this are one (a building and the entrance node in it).
_SAME_ADDRESS = 5_000  # 1e-7 degrees of latitude: about 55 m


def _near(lat: int, lon: int, kept: dict[int, list[tuple[int, int]]]) -> bool:
    """Whether a point of `kept` (points by their band of latitude) lies within _SAME_ADDRESS of the point."""
    band = lat // _SAME_ADDRESS
    narrow = math.cos(lat / 1e7 * math.pi / 180)
    for other in (band - 1, band, band + 1):
        for other_lat, other_lon in kept.get(other, ()):
            north, east = lat - other_lat, (lon - other_lon) * narrow
            if north * north + east * east <= _SAME_ADDRESS * _SAME_ADDRESS:
                return True
    return False


def _ids(values) -> dict:
    """Every value its number from 1, in sorted order."""
    return {value: number for number, value in enumerate(sorted(set(values)), start=1)}


def write(path: Path, region_id: str, read: dict) -> dict:
    """Writes the search file of what was read and returns its counts."""
    path = Path(path)
    path.unlink(missing_ok=True)
    labels = [(p["name"], p["value"], p["lat"] / 1e7, p["lon"] / 1e7) for p in read["places"] if p["key"] == "place"]
    localities = Localities(labels)
    places = list(read["places"])
    for place in places:
        place["locality"] = localities.of(place["key"], place["value"], place["name"], place["lat"] / 1e7,
                                          place["lon"] / 1e7)
    places += merge_lines(read["lines"], localities)
    # One element is one place; rows in the order of the grid, so that a cell's places are neighbours in the file.
    unique: dict[tuple[int, int], dict] = {}
    for place in places:
        unique.setdefault((place["osm_type"], place["osm_id"]), place)
    places = sorted(unique.values(), key=lambda p: (cell_of(p["lat"], p["lon"]), p["osm_type"], p["osm_id"]))

    db = sqlite3.connect(path, isolation_level=None)
    try:
        db.execute("PRAGMA page_size = 4096")
        db.execute("PRAGMA journal_mode = OFF")
        db.execute("PRAGMA synchronous = OFF")
        db.execute("PRAGMA temp_store = FILE")
        db.execute(f"PRAGMA application_id = {APPLICATION_ID}")
        db.execute(f"PRAGMA user_version = {FORMAT}")
        counts = _fill(db, region_id, read, places)
        db.execute("ANALYZE")
        db.execute("VACUUM")
        problems = [row[0] for row in db.execute("PRAGMA integrity_check")]
        if problems != ["ok"]:
            raise PackError(f"{path.name}: SQLite finds it damaged: {problems[:3]}")
    finally:
        db.close()
    return counts


def _houses(db: sqlite3.Connection, street_ids: dict[str, int], area_ids: dict[str, int], counted: list[int]):
    """The rows of `address`, in their order, from the staged addresses; counts the houses into counted[0].

    One house per street and number within about 55 m. A plain address comes before an element
    with a name (a shop in the building), and one that names its postcode and town before one that
    does not. A house that only a named element gives has no element: the element is the place,
    which is listed under its name with this address, and a house's row must not open the place's
    page under the house's name.
    """
    cells: dict[int, list[tuple]] = {}
    current = None
    kept: dict[int, list[tuple[int, int]]] = {}
    number_before = None

    def flush():
        for cell in sorted(cells):
            houses = sorted(cells[cell])
            counted[0] += len(houses)
            yield street_ids[current] * ADDRESS_STREET + cell, pack_houses(houses)
        cells.clear()

    for street, number, lat, lon, osm_type, osm_id, area, named in db.execute(
            "SELECT street, number, lat, lon, osm_type, osm_id, area, named FROM staged "
            "ORDER BY street, number, named, area IS NULL, osm_type, osm_id"):
        if street != current:
            yield from flush()
            current, number_before = street, None
            kept.clear()
        if number != number_before:
            number_before = number
            kept.clear()
        if _near(lat, lon, kept):
            continue
        kept.setdefault(lat // _SAME_ADDRESS, []).append((lat, lon))
        cells.setdefault(address_cell_of(lat, lon), []).append(
            (number, lat, lon, 0 if named else osm_type, 0 if named else osm_id, area_ids[area] if area is not None else 0))
    yield from flush()


def _fill(db: sqlite3.Connection, region_id: str, read: dict, places: list[dict]) -> dict:
    """Writes every table of the file."""
    db.execute("CREATE TEMP TABLE staged (street TEXT, number TEXT, lat INTEGER, lon INTEGER, osm_type INTEGER, "
               "osm_id INTEGER, area TEXT, named INTEGER)")
    db.execute("BEGIN")
    db.executemany("INSERT INTO staged VALUES (?, ?, ?, ?, ?, ?, ?, ?)", read["addresses"])
    db.execute("COMMIT")
    kinds = _ids((p["key"], p["value"], p["line"]) for p in places)
    locality_ids = _ids(p["locality"] for p in places if p["locality"] is not None)
    street_ids = _ids([row[0] for row in db.execute("SELECT DISTINCT street FROM staged")]
                      + [p["address"][0] for p in places if p["address"]])
    area_ids = _ids([row[0] for row in db.execute("SELECT DISTINCT area FROM staged WHERE area IS NOT NULL")]
                    + [p["address"][2] for p in places if p["address"] and p["address"][2] is not None])

    place_words: list[tuple[int, list[str]]] = []
    for number, place in enumerate(places, start=1):
        place["id"] = number
        place_words.append((number, list(dict.fromkeys(words_of(place["name"]) + (place["alt"] or "").split()))))
    street_words = [(number, words_of(name)) for name, number in street_ids.items()]
    terms = _ids([word for _, words in place_words for word in words] + [word for _, words in street_words for word in words])
    term_places = dict.fromkeys(terms, 0)
    term_streets = dict.fromkeys(terms, 0)
    prefixes: dict[str, int] = {}
    for _, words in place_words:
        for word in words:
            term_places[word] += 1
            for length in range(1, min(3, len(word)) + 1):
                prefixes[word[:length]] = prefixes.get(word[:length], 0) + 1
    for _, words in street_words:
        for word in words:
            term_streets[word] += 1

    kind_counts = dict.fromkeys(kinds, 0)
    cells: dict[int, list[int]] = {}
    for place in places:
        kind_counts[(place["key"], place["value"], place["line"])] += 1
        entry = cells.setdefault(cell_of(place["lat"], place["lon"]), [place["id"], 0])
        entry[1] += 1

    west = min((p["lon"] for p in places), default=0)
    east = max((p["lon"] for p in places), default=0)
    south = min((p["lat"] for p in places), default=0)
    north = max((p["lat"] for p in places), default=0)
    db.execute("BEGIN")
    for statement in _TABLES.split(";"):
        if statement.strip():
            db.execute(statement)
    db.executemany("INSERT INTO kind VALUES (?, ?, ?, ?, ?)",
                   [(number, key, value, line, kind_counts[(key, value, line)])
                    for (key, value, line), number in sorted(kinds.items(), key=lambda item: item[1])])
    db.executemany("INSERT INTO locality VALUES (?, ?)", sorted((n, name) for name, n in locality_ids.items()))
    db.executemany("INSERT INTO street VALUES (?, ?)", sorted((n, name) for name, n in street_ids.items()))
    db.executemany("INSERT INTO area VALUES (?, ?)", sorted((n, name) for name, n in area_ids.items()))
    db.executemany(
        "INSERT INTO place VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ((p["id"], p["name"], p["alt"], p["osm_type"], p["osm_id"], kinds[(p["key"], p["value"], p["line"])],
          p["lat"], p["lon"], locality_ids.get(p["locality"]),
          street_ids[p["address"][0]] if p["address"] else None,
          p["address"][1] if p["address"] else None,
          area_ids.get(p["address"][2]) if p["address"] else None) for p in places))
    db.executemany("INSERT INTO cell VALUES (?, ?, ?)", sorted((cell, first, n) for cell, (first, n) in cells.items()))
    db.executemany("INSERT INTO term VALUES (?, ?, ?, ?)",
                   ((word, number, term_places[word], term_streets[word])
                    for word, number in sorted(terms.items(), key=lambda item: item[1])))
    db.executemany("INSERT INTO prefix VALUES (?, ?)", sorted(prefixes.items()))
    pairs = sorted((terms[word], place) for place, words in place_words for word in words)
    db.executemany("INSERT INTO word VALUES (?, ?)", pairs)
    db.executemany("INSERT INTO place_word VALUES (?, ?)", sorted((place, term) for term, place in pairs))
    del pairs
    db.executemany("INSERT INTO street_word VALUES (?, ?)",
                   sorted((terms[word], street) for street, words in street_words for word in words))
    houses = [0]
    db.executemany("INSERT INTO address VALUES (?, ?)", _houses(db, street_ids, area_ids, houses))
    details = sorted({(osm_id, osm_type): facts for osm_id, osm_type, facts in read["details"]}.items())
    db.executemany("INSERT INTO details VALUES (?, ?, ?)", ((key[0], key[1], facts) for key, facts in details))
    counts = {"places": len(places), "streets": sum(1 for p in places if p["line"]), "addresses": houses[0],
              "details": len(details), "words": sum(len(words) for _, words in place_words)}
    meta = {
        "format": str(FORMAT), "region": region_id, "data": read["data"], "tool": f"pyosmium@{PYOSMIUM}",
        "west": str(west), "south": str(south), "east": str(east), "north": str(north),
        **{name: str(count) for name, count in counts.items()},
    }
    db.executemany("INSERT INTO meta VALUES (?, ?)", sorted(meta.items()))
    db.execute("COMMIT")
    db.execute("DROP TABLE staged")
    return counts


def check(path: Path, region_id: str | None = None) -> dict:
    """What a search file says of itself, after checking that an app of this format can read it.

    Raises PackError when it is not a search file of this format, is empty, or is 2 GiB or more.
    """
    path = Path(path)
    size = check_size(path, MAX_FILE_BYTES)
    try:
        db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            if db.execute("PRAGMA application_id").fetchone()[0] != APPLICATION_ID:
                raise PackError(f"{path.name} is not a search file: its application id is another")
            if db.execute("PRAGMA user_version").fetchone()[0] != FORMAT:
                raise PackError(f"{path.name} is not a search file of format {FORMAT}")
            if db.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal":
                raise PackError(f"{path.name} is in write-ahead mode, which cannot be opened read-only on a phone")
            meta = dict(db.execute("SELECT key, value FROM meta"))
            counted = {
                "places": db.execute("SELECT COUNT(*) FROM place").fetchone()[0],
                "addresses": sum(len(unpack_houses(row % ADDRESS_STREET, houses))
                                 for row, houses in db.execute("SELECT id, houses FROM address")),
                "details": db.execute("SELECT COUNT(*) FROM details").fetchone()[0],
            }
        finally:
            db.close()
    except (sqlite3.Error, IndexError, UnicodeDecodeError) as error:
        raise PackError(f"{path.name} is not a search file: {error}") from error
    if meta.get("format") != str(FORMAT):
        raise PackError(f"{path.name}: its meta table names format {meta.get('format')!r}, not {FORMAT}")
    if region_id is not None and meta.get("region") != region_id:
        raise PackError(f"{path.name} is the search file of {meta.get('region')!r}, not of {region_id}")
    if not meta.get("data"):
        raise PackError(f"{path.name} does not say how old its OpenStreetMap data is")
    for name, count in counted.items():
        if meta.get(name) != str(count):
            raise PackError(f"{path.name}: it names {meta.get(name)} {name} and holds {count}")
    if counted["places"] == 0:
        raise PackError(f"{path.name} holds no place")
    return {
        "name": path.name, "kind": KIND, "size": size, "sha256": sha256_of(path), "data": meta["data"],
        "source": {"schema": SCHEMA, "tool": meta.get("tool", "")},
        "places": counted["places"], "addresses": counted["addresses"], "details": counted["details"],
        "streets": int(meta.get("streets", "0")),
    }


def file_name(region_id: str) -> str:
    return f"{file_stem(region_id)}.{NAME}.db"


def build(pbf: Path, region_id: str, out_dir: Path) -> dict:
    """Builds a region's search file from its extract into out_dir and returns its facts."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / file_name(region_id)
    started = time.time()
    try:
        read = read_extract(Path(pbf))
        read_seconds = time.time() - started
        try:
            write(path, region_id, read)
        finally:
            read["addresses"].close()
        del read
        facts = check(path, region_id)
    except PackError:
        path.unlink(missing_ok=True)
        raise
    except (sqlite3.Error, RuntimeError, ValueError) as error:
        # What pyosmium says of a damaged extract, a text that is no UTF-8, a full disk while writing:
        # this region's failure, as a pack that fails its check is.
        path.unlink(missing_ok=True)
        raise PackError(f"{path.name} could not be built: {type(error).__name__}: {error}") from error
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    facts["seconds"] = round(time.time() - started, 1)
    facts["read_seconds"] = round(read_seconds, 1)
    return facts


__all__ = ["DETAIL_KEYS", "FORMAT", "KIND", "MAX_FILE_BYTES", "NAME", "SCHEMA", "Localities", "Spool", "build", "check",
           "file_name", "kind_of", "line_of", "merge_lines", "normalize", "numbers_of", "pack_houses", "read_extract",
           "unpack_houses", "words_of", "write"]
