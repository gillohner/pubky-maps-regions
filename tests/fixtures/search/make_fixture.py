#!/usr/bin/env python3
"""Writes tests/fixtures/search/seldwyla.osm.pbf, the made-up extract the search tests read.

Seldwyla is a town that does not exist (it is Gottfried Keller's), drawn here by hand around
47.00 N, 8.00 E with a village, Unterwil, 6 km east of it. Nothing in the file is OpenStreetMap
data. Run it again after changing it, with the pinned pyosmium:

    python3 tests/fixtures/search/make_fixture.py

and commit the file it writes. tests/test_search.py fails when the two differ.
"""
from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
DATA_TIME = "2026-12-01T21:20:59Z"

# (id, latitude, longitude, tags)
NODES: list[tuple[int, float, float, dict[str, str]]] = []
# (id, node ids, tags)
WAYS: list[tuple[int, list[int], dict[str, str]]] = []
# (id, [(type, ref, role)], tags)
RELATIONS: list[tuple[int, list[tuple[str, int, str]], dict[str, str]]] = []

_next_node = [1000]


def node(lat: float, lon: float, node_id: int | None = None, **tags: str) -> int:
    if node_id is None:
        _next_node[0] += 1
        node_id = _next_node[0]
    NODES.append((node_id, lat, lon, {key.replace("__", ":"): value for key, value in tags.items()}))
    return node_id


def way(way_id: int, points: list[tuple[float, float]] | list[int], closed: bool = False, **tags: str) -> int:
    refs = [point if isinstance(point, int) else node(*point) for point in points]
    if closed:
        refs.append(refs[0])
    WAYS.append((way_id, refs, {key.replace("__", ":"): value for key, value in tags.items()}))
    return way_id


def square(lat: float, lon: float, half: float = 0.0001) -> list[tuple[float, float]]:
    return [(lat - half, lon - half), (lat - half, lon + half), (lat + half, lon + half), (lat + half, lon - half)]


def draw() -> None:
    # Labels: a town with a suburb and a quarter, a village, a hamlet near the village.
    node(47.0000, 8.0000, 1, place="town", name="Seldwyla", name__en="Seldwyla Town", name__fr="Seldvile",
         alt_name="Seldwyl", population="12000")
    node(47.0100, 8.0050, 2, place="suburb", name="Oberdorf")
    node(47.0010, 8.0010, 3, place="quarter", name="Altstadt")
    node(47.0000, 8.0800, 4, place="village", name="Unterwil")
    node(47.0050, 8.0850, 5, place="hamlet", name="Hinterwil")
    node(46.9000, 8.0000, 6, place="country", name="Helvetia")  # too large to list
    node(47.0600, 8.0600, 7, place="locality", name="Im Moos")  # no label reaches it

    # Places of interest: a node with every detail, a building, a multipolygon, an unnamed one.
    node(47.0012, 8.0012, 10, amenity="cafe", name="Café Zürcher Stübli", opening_hours="Mo-Fr 07:00-18:30; Sa 08:00-16:00",
         phone="+41 44 000 00 01", website="https://stuebli.example", cuisine="coffee_shop;cake", wheelchair="yes",
         addr__street="Bahnhofstrasse", addr__housenumber="12", addr__postcode="8999", addr__city="Seldwyla",
         payment__lightning="yes", level="0")
    way(100, square(47.0020, 8.0020), closed=True, building="yes", amenity="restaurant", name="Gasthaus Krone",
        contact__phone="+41 44 000 00 02", contact__website="https://krone.example", cuisine="regional",
        wheelchair="limited", opening_hours="Tu-Su 11:00-23:00", operator="Krone AG",
        addr__street="Kirchgasse", addr__housenumber="3")
    outer = way(101, square(47.0040, 8.0040, 0.0004), closed=True)
    inner = way(102, square(47.0040, 8.0040, 0.0001), closed=True)
    RELATIONS.append((200, [("w", outer, "outer"), ("w", inner, "inner")],
                      {"type": "multipolygon", "tourism": "museum", "name": "Museum Seldwyla",
                       "website": "https://museum.example", "wheelchair": "yes", "email": "info@museum.example"}))
    limits = way(104, square(47.0000, 8.0000, 0.02), closed=True)
    RELATIONS.append((201, [("w", limits, "outer")],  # the town's boundary, tagged as the town: the label is the place
                      {"type": "boundary", "boundary": "administrative", "admin_level": "8", "place": "town",
                       "name": "Seldwyla"}))
    node(46.9500, 8.0000, 8, place="county", name="Bezirk Seldwyla")  # an administrative area: not listed
    node(47.0013, 8.0013, 11, amenity="bench")  # no name: nothing
    node(47.0014, 8.0014, 12, name="Nur ein Name", website="https://name.example")  # no kind: details only
    node(47.0015, 8.0015, 13, shop="bakery", name="Bäckerei Weiß", opening_hours="Mo-Sa 06:00-18:00")
    node(47.0016, 8.0016, 14, tourism="information", information="guidepost", name="Seldwyla Bahnhof")
    node(47.0003, 8.0003, 15, highway="bus_stop", public_transport="platform", name="Seldwyla, Bahnhof")
    node(47.0004, 8.0004, 16, public_transport="stop_position", name="Seldwyla, Bahnhof")  # the stop has it
    node(47.0005, 8.0005, 17, railway="station", name="Seldwyla", operator="SBB")
    node(47.0500, 8.0300, 18, natural="peak", name="Seldwyler Horn", ele="1205")
    way(103, square(47.0200, 8.0200, 0.002), closed=True, natural="water", water="lake", name="Seldwylersee")
    node(47.0001, 8.0801, 19, amenity="cafe", name="Café Zürcher Stübli")  # the same name in the village
    node(47.0017, 8.0017, 20, shop="supermarket", name="Dorfladen \U0001F6D2 Seldwyla")  # a character beyond the BMP
    node(47.0018, 8.0018, 21, amenity="pub", name="Zum Löwen", name__en="The Lion", short_name="Löwen",
         opening_hours="  Mo-Su\t16:00-24:00 ")

    # Streets: Bahnhofstrasse as three touching ways in the town and one in the village;
    # Hauptstrasse through both; a street cut in two far pieces inside the town.
    a = node(47.0000, 8.0000 + 0.0005)
    b = node(47.0010, 8.0010)
    c = node(47.0020, 8.0020)
    d = node(47.0030, 8.0030)
    way(110, [a, b], highway="residential", name="Bahnhofstrasse")
    way(111, [b, c], highway="tertiary", name="Bahnhofstrasse")
    way(112, [c, d], highway="residential", name="Bahnhofstrasse")
    way(113, [(47.0000, 8.0790), (47.0005, 8.0800)], highway="residential", name="Bahnhofstrasse")
    way(114, [(46.9990, 7.9900), (46.9990, 8.0000), (46.9990, 8.0100)], highway="primary", name="Hauptstrasse")
    way(115, [(46.9990, 8.0100), (46.9990, 8.0400)], highway="primary", name="Hauptstrasse")  # between the two
    way(116, [(46.9990, 8.0700), (46.9990, 8.0800), (46.9990, 8.0900)], highway="primary", name="Hauptstrasse")
    way(117, [(47.0100, 7.9900), (47.0102, 7.9902)], highway="footway", name="Uferweg")
    way(118, [(47.0100, 8.0150), (47.0102, 8.0152)], highway="footway", name="Uferweg")  # 2 km from the other
    way(119, [(47.0060, 8.0000), (47.0061, 8.0001)], highway="construction", name="Neue Strasse")  # not yet a street
    way(120, [(47.0070, 7.9900), (47.0070, 8.0000), (47.0070, 8.0100)], waterway="river", name="Wyl")
    way(121, [(47.0070, 8.0100), (47.0070, 8.0200)], waterway="river", name="Wyl")
    way(122, [(47.0080, 8.0000), (47.0081, 8.0001)], railway="rail", name="Seldwylabahn")  # no line to find

    # Addresses: nodes, a building, a building with its entrance node, several numbers, a named place.
    node(47.0011, 8.0011, 30, addr__street="Bahnhofstrasse", addr__housenumber="10", addr__postcode="8999",
         addr__city="Seldwyla")
    node(47.00111, 8.00111, 31, addr__street="Bahnhofstrasse", addr__housenumber="12 A", addr__postcode="8999",
         addr__city="Seldwyla")
    way(130, square(47.0025, 8.0025), closed=True, building="residential", addr__street="Kirchgasse",
        addr__housenumber="5", addr__postcode="8999", addr__city="Seldwyla")
    node(47.00251, 8.00251, 32, entrance="main", addr__street="Kirchgasse", addr__housenumber="5")  # in way 130
    node(47.0026, 8.0026, 33, addr__street="Kirchgasse", addr__housenumber="7;9", addr__city="Seldwyla")
    node(47.0002, 8.0802, 34, addr__street="Bahnhofstrasse", addr__housenumber="12", addr__postcode="8998",
         addr__city="Unterwil")
    node(47.0051, 8.0851, 35, addr__place="Hinterwil", addr__housenumber="2")
    node(47.0029, 8.0029, 38, addr__street="Kirchgasse", addr__housenumber="11.1")  # numbers people type as two words
    node(47.0031, 8.0031, 39, addr__street="Kirchgasse", addr__housenumber="4-6")
    node(47.0027, 8.0027, 36, addr__housenumber="99")  # no street: cannot be looked up
    node(47.0028, 8.0028, 37, addr__street="Kirchgasse")  # no number


def write(path: Path) -> None:
    import osmium

    NODES.clear()
    WAYS.clear()
    RELATIONS.clear()
    _next_node[0] = 1000
    draw()
    header = osmium.io.Header()
    header.set("generator", "pubky-maps-regions test fixture")
    header.set("osmosis_replication_timestamp", DATA_TIME)
    path.unlink(missing_ok=True)
    writer = osmium.SimpleWriter(str(path), header=header)
    try:
        for node_id, lat, lon, tags in sorted(NODES):
            writer.add_node(osmium.osm.mutable.Node(id=node_id, location=(lon, lat), tags=tags, version=1))
        for way_id, refs, tags in sorted(WAYS):
            writer.add_way(osmium.osm.mutable.Way(id=way_id, nodes=refs, tags=tags, version=1))
        for relation_id, members, tags in sorted(RELATIONS):
            writer.add_relation(osmium.osm.mutable.Relation(id=relation_id, members=members, tags=tags, version=1))
    finally:
        writer.close()


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else HERE / "seldwyla.osm.pbf"
    write(target)
    print(f"{target}: {target.stat().st_size} bytes")
