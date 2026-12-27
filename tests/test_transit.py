"""The passenger transit PMTiles pack (`<region>.transit.pmtiles`).

Tests colour/zoom rules, stop deduplication, line coalescing, MVT v2 + PMTiles v3 encoding,
leaf-directory splitting, error handling, and full pyosmium extract building (`ExtractTest`).
"""
from __future__ import annotations

import contextlib
import gzip
import importlib
import importlib.util
import io
import json
import struct
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

import support  # noqa: F401
from regionpacks import cut, pmtiles, transit

build_transit = importlib.import_module("build_transit")
HAS_PYOSMIUM = importlib.util.find_spec("osmium") is not None


def _read_varint(data: bytes, idx: int) -> tuple[int, int]:
    val = shift = 0
    while True:
        b = data[idx]
        idx += 1
        val |= (b & 0x7F) << shift
        if b < 0x80:
            return val, idx
        shift += 7


def _zigzag_decode(v: int) -> int:
    return (v >> 1) ^ -(v & 1)


def _decode_mvt(raw: bytes) -> dict[str, list[tuple[int, dict, list[list[tuple[int, int]]]]]]:
    """Minimal MVT v2 decoder to verify encoded layers, properties and geometries."""
    idx = 0
    layers: dict[str, list[tuple[int, dict, list[list[tuple[int, int]]]]]] = {}
    while idx < len(raw):
        tag, idx = _read_varint(raw, idx)
        ln, idx = _read_varint(raw, idx)
        chunk = raw[idx:idx + ln]
        idx += ln
        if (tag >> 3) != 3:
            continue
        j = 0
        name = ""
        feats: list[bytes] = []
        keys: list[str] = []
        vals: list[object] = []
        while j < len(chunk):
            ftag, j = _read_varint(chunk, j)
            fn, wire = ftag >> 3, ftag & 7
            if wire == 2:
                fln, j = _read_varint(chunk, j)
                sub = chunk[j:j + fln]
                j += fln
                if fn == 1:
                    name = sub.decode("utf-8")
                elif fn == 3:
                    keys.append(sub.decode("utf-8"))
                elif fn == 4:
                    k = 0
                    val: object = None
                    while k < len(sub):
                        vt, k = _read_varint(sub, k)
                        vfn, vw = vt >> 3, vt & 7
                        if vw == 2:
                            sl, k = _read_varint(sub, k)
                            val = sub[k:k + sl].decode("utf-8")
                            k += sl
                        elif vw == 0:
                            val, k = _read_varint(sub, k)
                            if vfn == 6:
                                val = _zigzag_decode(val)
                            elif vfn == 7:
                                val = bool(val)
                        elif vw == 1:
                            val = struct.unpack_from("<d", sub, k)[0]
                            k += 8
                    vals.append(val)
                elif fn == 2:
                    feats.append(sub)
            else:
                _, j = _read_varint(chunk, j)

        decoded = []
        for fb in feats:
            k = 0
            tags: list[int] = []
            gtype = 0
            geom_bytes = b""
            while k < len(fb):
                ft, k = _read_varint(fb, k)
                ffn, fw = ft >> 3, ft & 7
                if fw == 0:
                    v, k = _read_varint(fb, k)
                    if ffn == 3:
                        gtype = v
                elif fw == 2:
                    fl, k = _read_varint(fb, k)
                    sub = fb[k:k + fl]
                    k += fl
                    if ffn == 2:
                        m = 0
                        while m < len(sub):
                            tv, m = _read_varint(sub, m)
                            tags.append(tv)
                    elif ffn == 4:
                        geom_bytes = sub
            props = {keys[tags[p]]: vals[tags[p + 1]] for p in range(0, len(tags), 2)}
            # Decode geometry commands
            parts: list[list[tuple[int, int]]] = []
            cur: list[tuple[int, int]] = []
            g_ints: list[int] = []
            m = 0
            while m < len(geom_bytes):
                gv, m = _read_varint(geom_bytes, m)
                g_ints.append(gv)
            p = 0
            cx = cy = 0
            while p < len(g_ints):
                cmd_int = g_ints[p]
                p += 1
                cmd, count = cmd_int & 7, cmd_int >> 3
                if cmd == 1:
                    if cur:
                        parts.append(cur)
                        cur = []
                    for _ in range(count):
                        cx += _zigzag_decode(g_ints[p])
                        cy += _zigzag_decode(g_ints[p + 1])
                        p += 2
                        cur.append((cx, cy))
                elif cmd == 2:
                    for _ in range(count):
                        cx += _zigzag_decode(g_ints[p])
                        cy += _zigzag_decode(g_ints[p + 1])
                        p += 2
                        cur.append((cx, cy))
            if cur:
                parts.append(cur)
            decoded.append((gtype, props, parts))
        layers[name] = decoded
    return layers


class TransitRulesTest(unittest.TestCase):
    def test_colour_normalization(self):
        self.assertEqual(transit.normalize_colour("#e3000f"), "#E3000F")
        self.assertEqual(transit.normalize_colour("#f0a"), "#FF00AA")
        self.assertEqual(transit.normalize_colour("red"), "#FF0000")
        self.assertEqual(transit.normalize_colour("none;#0099cc"), "#0099CC")
        self.assertIsNone(transit.normalize_colour("not-a-colour"))
        self.assertIsNone(transit.normalize_colour(None))

    def test_route_minzoom_hierarchy(self):
        self.assertEqual(transit.route_minzoom("train", {"service": "high_speed"}, "IC 1"), 6)
        self.assertEqual(transit.route_minzoom("train", {}, "IR 15"), 6)
        self.assertEqual(transit.route_minzoom("train", {}, "S1"), 8)
        self.assertEqual(transit.route_minzoom("subway", {}, "M1"), 6)
        self.assertEqual(transit.route_minzoom("ferry", {}, "3600"), 6)
        self.assertEqual(transit.route_minzoom("light_rail", {}, "S10"), 10)
        self.assertEqual(transit.route_minzoom("tram", {}, "4"), 11)
        self.assertEqual(transit.route_minzoom("bus", {}, "14"), 13)
        self.assertEqual(transit.route_minzoom("trolleybus", {}, "1"), 13)

    def test_stop_kind_and_inactive_filtering(self):
        self.assertEqual(transit.stop_kind_of({"railway": "station", "name": "HB"}), ("rail", 0, 1))
        self.assertEqual(transit.stop_kind_of({"railway": "station", "station": "subway"}), ("subway", 0, 1))
        self.assertEqual(transit.stop_kind_of({"railway": "station", "subway": "yes", "train": "yes"}), ("rail", 0, 1))
        self.assertEqual(transit.stop_kind_of({"railway": "station", "subway": "yes"}), ("subway", 0, 1))
        self.assertEqual(transit.stop_kind_of({"amenity": "ferry_terminal"}), ("ferry", 2, 1))
        self.assertEqual(transit.stop_kind_of({"amenity": "bus_station"}), ("bus", 3, 2))
        self.assertEqual(transit.stop_kind_of({"railway": "tram_stop"}), ("tram", 4, 2))
        self.assertEqual(transit.stop_kind_of({"highway": "bus_stop"}), ("bus", 5, 3))
        self.assertEqual(transit.stop_kind_of({"public_transport": "station"}, {"tram"}), ("tram", 6, 2))
        self.assertEqual(transit.stop_kind_of({"public_transport": "platform"}, {"bus"}), ("bus", 7, 3))
        self.assertEqual(transit.stop_kind_of({"railway": "subway_entrance"}), ("subway", 8, 2))
        # Standalone numbered/labelled platforms are not stops of their own; named stops are kept.
        for plat in ("1", "2", "19", "20", "3/4", "Westbound", "Platform 1", "Platforms 1;2", "Eastbound Platform 2", "Steig 1"):
            self.assertIsNone(transit.stop_kind_of({"public_transport": "platform"}, {"rail"}, name=plat), plat)
        self.assertEqual(
            transit.stop_kind_of({"public_transport": "platform"}, {"bus"}, name="Quai Philippe Suchard"),
            ("bus", 7, 3),
        )
        self.assertIsNone(transit.stop_kind_of({"public_transport": "platform"}, set()))
        self.assertIsNone(transit.stop_kind_of({"railway": "station", "disused": "yes"}))
        self.assertIsNone(transit.stop_kind_of({"highway": "bus_stop", "state": "proposed"}))

    def test_coach_filtering_drops_coaches_and_keeps_regional_operators(self):
        for tags in (
            {"route": "bus", "service": "long_distance", "operator": "Some Bus"},
            {"route": "bus", "service": "international", "ref": "107"},
            {"route": "bus", "network": "Flixbus", "operator": "Stiefvater Fernreisen GmbH", "ref": "007/033"},
            {"route": "bus", "network": "BlaBlaCar Bus", "operator": "VFD"},
            {"route": "bus", "operator": "Eurolines/Isilinies"},
            {"route": "bus", "network": "Megabus"},
            {"route": "bus", "network": "National Express", "operator": "National Express"},
            {"route": "bus", "operator": "RegioJet"},
            {"route": "bus", "operator": "Pinkbus"},
            {"route": "bus", "operator": "DeinBus.de"},
            {"route": "bus", "operator": "Deutsche Touring"},
            {"route": "bus", "operator": "Alsa Coach"},
            {"route": "bus", "operator": "Student Agency"},
            {"route": "bus", "operator": "Lufthansa Express Bus"},
            {"route": "bus", "operator": "Ecolines"},
            {"route": "bus", "operator": "Scottish Citylink"},
        ):
            self.assertTrue(transit.is_coach_bus(tags), tags)

        for tags in (
            {"route": "bus", "operator": "National Express West Midlands", "network": "TfWM", "ref": "50"},
            {"route": "bus", "operator": "ALSA", "ref": "1"},
            {"route": "bus", "operator": "Local Touring", "ref": "2"},
            {"route": "bus", "operator": "PAG", "ref": "171"},
            {"route": "bus", "operator": "VBL", "network": "Passepartout", "ref": "1"},
            {"route": "bus", "network": "TrawsCymru", "service": "regional", "ref": "T1"},
        ):
            self.assertFalse(transit.is_coach_bus(tags), tags)

    def test_stop_priority_matches_real_four_city_elements(self):
        def mk(osm_type, osm_id, name, tags, mode_hint=None):
            mode, prio, rank = transit.stop_kind_of(tags, mode_hint or set(), name=name)
            return {
                "osm_type": osm_type, "osm_id": osm_id, "name": name, "nname": transit.search.normalize(name),
                "mode": mode, "prio": prio, "rank": rank, "lat": 473_779_000, "lon": 85_403_000, "seqs": {1: 0},
            }

        # Zürich HB: railway=station node/1236383343 beats public_transport=station way/1420729449
        zh = transit.deduplicate_stops([
            mk(transit.WAY, 1420729449, "Zürich Hauptbahnhof", {"public_transport": "station", "train": "yes"}),
            mk(transit.NODE, 1236383343, "Zürich Hauptbahnhof", {"railway": "station", "public_transport": "station"}),
        ], {})
        self.assertEqual([(s["osm_type"], s["osm_id"]) for s in zh], [(transit.NODE, 1236383343)])

        # Luzern Bahnhof: amenity=bus_station node/1939897955 beats way/134989616, bus_stop node/598172352, and platform way/684149094
        lu = transit.deduplicate_stops([
            mk(transit.WAY, 684149094, "Luzern Bahnhof", {"public_transport": "platform", "bus": "yes"}),
            mk(transit.NODE, 598172352, "Luzern Bahnhof", {"highway": "bus_stop", "bus": "yes"}),
            mk(transit.WAY, 134989616, "Luzern Bahnhof", {"amenity": "bus_station", "public_transport": "station"}),
            mk(transit.NODE, 1939897955, "Luzern Bahnhof", {"amenity": "bus_station", "public_transport": "station"}),
        ], {})
        self.assertEqual([(s["osm_type"], s["osm_id"]) for s in lu], [(transit.NODE, 1939897955)])

        # London & Tokyo: primary stop beats platform/entrance; node beats way; lowest id breaks ties.
        lon_tok = transit.deduplicate_stops([
            mk(transit.NODE, 300, "Charing Cross", {"railway": "subway_entrance"}),
            mk(transit.WAY, 200, "Charing Cross", {"public_transport": "station", "subway": "yes"}),
            mk(transit.NODE, 400, "Charing Cross", {"railway": "station", "station": "subway"}),
            mk(transit.WAY, 10, "大手町", {"railway": "station", "station": "subway"}),
            mk(transit.NODE, 50, "大手町", {"railway": "station", "station": "subway"}),
            mk(transit.NODE, 40, "大手町", {"railway": "station", "station": "subway"}),
        ], {})
        by_name = {s["name"]: (s["osm_type"], s["osm_id"]) for s in lon_tok}
        self.assertEqual(by_name["Charing Cross"], (transit.NODE, 400))
        self.assertEqual(by_name["大手町"], (transit.NODE, 40))

    def test_stop_deduplication_merges_same_name_and_mode_within_150m_and_keeps_bus_off_z10(self):
        routes = {
            i: {"rel_id": i, "mode": "bus", "ref": str(i), "name": f"Bus {i}", "from": "A", "to": "B",
                "operator": "VBL", "colour": "", "minzoom": 13}
            for i in range(1, 7)
        }
        stops = [
            {"osm_type": 0, "osm_id": 10, "name": "Bahnhof", "nname": "bahnhof", "mode": "bus", "prio": 5,
             "rank": 3, "lat": 470_000_000, "lon": 80_000_000, "seqs": {1: 0, 2: 0, 3: 0}},
            # 30 m away with same name & mode -> merges into #10, combining lines 4..6
            {"osm_type": 0, "osm_id": 11, "name": "Bahnhof", "nname": "bahnhof", "mode": "bus", "prio": 5,
             "rank": 3, "lat": 470_002_500, "lon": 80_000_000, "seqs": {4: 0, 5: 0, 6: 0}},
            # Same name as rail station -> stays separate
            {"osm_type": 0, "osm_id": 12, "name": "Bahnhof", "nname": "bahnhof", "mode": "rail", "prio": 0,
             "rank": 1, "lat": 470_000_200, "lon": 80_000_200, "seqs": {}},
            # > 150 m away with same name -> stays separate
            {"osm_type": 0, "osm_id": 13, "name": "Bahnhof", "nname": "bahnhof", "mode": "bus", "prio": 5,
             "rank": 3, "lat": 470_020_000, "lon": 80_000_000, "seqs": {1: 0}},
        ]
        deduped = transit.deduplicate_stops(stops, routes)
        self.assertEqual(len(deduped), 3)
        rail = next(s for s in deduped if s["osm_id"] == 12)
        bus_hub = next(s for s in deduped if s["osm_id"] == 10)
        bus_far = next(s for s in deduped if s["osm_id"] == 13)
        self.assertEqual((rail["rank"], rail["minzoom"]), (1, 10))
        self.assertEqual((bus_hub["rank"], bus_hub["minzoom"]), (2, 12), "busy bus hub promotes to z12, never z10")
        self.assertEqual(bus_hub["refs"], "1, 2, 3, 4, 5, 6")
        self.assertEqual((bus_far["rank"], bus_far["minzoom"]), (3, 13))

    def test_stop_keeps_every_line_and_its_first_position_in_each(self):
        routes = {
            i: {"rel_id": i, "mode": "bus", "ref": str(i), "name": "", "from": "", "to": "", "operator": "",
                "colour": "", "minzoom": 13}
            for i in range(1, 13)
        }
        here = {"name": "Bahnhof", "nname": "bahnhof", "mode": "bus", "prio": 5, "rank": 3,
                "lat": 470_000_000, "lon": 80_000_000, "osm_type": 0}
        stop, = transit.deduplicate_stops([
            {**here, "osm_id": 10, "seqs": {i: 20 + i for i in range(1, 9)}},
            # The other platform: lines 9 to 12, and line 3, a ring that starts here.
            {**here, "osm_id": 11, "seqs": {3: 0, **{i: i for i in range(9, 13)}}},
        ], routes)
        self.assertEqual(stop["rel_ids_str"], "1,2,3,4,5,6,7,8,9,10,11,12")
        self.assertEqual(stop["seqs_str"], "21,22,0,24,25,26,27,28,9,10,11,12")

    def test_stop_members_without_a_stop_count_for_the_station_they_belong_to(self):
        def line(rid, mode):
            return {"rel_id": rid, "mode": mode, "ref": str(rid), "name": "", "from": "", "to": "", "operator": "",
                    "colour": "", "minzoom": 8}

        def stop(osm_id, name, mode, lat):
            return {"osm_type": 0, "osm_id": osm_id, "name": name, "nname": transit.search.normalize(name), "mode": mode,
                    "prio": 0, "rank": 1, "lat": lat, "lon": 80_000_000, "seqs": {}}

        def member(name, lat, seqs):
            return {"nname": transit.search.normalize(name), "lat": lat, "lon": 80_000_000, "seqs": seqs}

        metre = 90  # 1e-7 degrees of latitude
        kept = {s["osm_id"]: s for s in transit.deduplicate_stops(
            [stop(1, "Sursee", "rail", 470_000_000), stop(2, "Sursee", "bus", 470_000_000 + 50 * metre),
             {**stop(5, "Side door", "subway", 470_000_000 + 61 * metre), "prio": 8},  # an entrance, never a line's stop
             stop(3, "Bank", "rail", 471_000_000), stop(4, "Monument", "rail", 471_000_000 + 250 * metre)],
            {1: line(1, "train"), 2: line(2, "bus"), 3: line(3, "train")},
            [member("Sursee", 470_000_000 + 400 * metre, {1: 4}),         # stop position, by name
             member("Platform 2", 470_000_000 + 60 * metre, {1: 2, 2: 3}),  # no name: nearest of the line's mode
             member("Bank", 471_000_000 + 200 * metre, {3: 0}),           # the name goes before the nearer Monument
             member("", 471_000_000 + 800 * metre, {3: 1})])}             # nothing near
        self.assertEqual({key: s["seqs"] for key, s in kept.items()}, {1: {1: 2}, 2: {2: 3}, 3: {3: 0}, 4: {}, 5: {}})
        self.assertEqual((kept[1]["rel_ids_str"], kept[1]["refs"]), ("1", "1"))

    def test_a_platform_at_an_interchange_counts_for_the_lines_own_kind_of_stop(self):
        def stops_of(line_mode, *stops, prio=0):
            routes = {7: {"rel_id": 7, "mode": line_mode, "ref": "7", "name": "", "from": "", "to": "", "operator": "",
                          "colour": "", "minzoom": 11}}
            kept = transit.deduplicate_stops(
                [{"osm_type": 0, "osm_id": i, "name": f"{mode} {metres}", "nname": f"{mode} {metres}", "mode": mode,
                  "prio": prio, "rank": 1, "lat": 470_000_000 + 90 * metres, "lon": 80_000_000, "seqs": {}}
                 for i, (mode, metres) in enumerate(stops, 1)],
                routes, [{"nname": "2", "lat": 470_000_000, "lon": 80_000_000, "seqs": {7: 0}}])
            return [stop["name"] for stop in kept if stop["seqs"]]

        self.assertEqual(stops_of("tram", ("tram", 80), ("rail", 20)), ["tram 80"], "though the station is nearer")
        self.assertEqual(stops_of("tram", ("tram", 400), ("rail", 20)), ["rail 20"], "a stop mapped only as a station")
        self.assertEqual(stops_of("tram", ("rail", 200)), [], "a tram's stop is not 200 m away")
        self.assertEqual(stops_of("train", ("rail", 280), ("subway", 20)), ["rail 280"])
        self.assertEqual(stops_of("light_rail", ("tram", 10), ("rail", 290)), ["tram 10"], "both are its own: the nearest")
        self.assertEqual(stops_of("light_rail", ("tram", 250), ("rail", 290)), ["rail 290"], "a tram stop only within 100 m")
        self.assertEqual(stops_of("subway", ("subway", 20)), ["subway 20"])
        self.assertEqual(stops_of("subway", ("subway", 20), prio=8), [], "never an entrance")

    def test_high_latitude_east_west_stop_deduplication_within_150m(self):
        # At 60 N, 0.002 deg longitude is ~111 m (so 130 m east-west can land 2 grid cells apart).
        stops = [
            {"osm_type": 0, "osm_id": 1, "name": "Centralen", "nname": "centralen", "mode": "bus", "prio": 5,
             "rank": 3, "lat": 600_000_000, "lon": 100_000_000, "seqs": {}},
            {"osm_type": 0, "osm_id": 2, "name": "Centralen", "nname": "centralen", "mode": "bus", "prio": 5,
             "rank": 3, "lat": 600_000_000, "lon": 100_023_000, "seqs": {}},  # ~128 m east
        ]
        deduped = transit.deduplicate_stops(stops, {})
        self.assertEqual(len(deduped), 1)

    def test_multi_tile_line_is_clipped_even_when_bbox_covers_single_tile(self):
        # Way crosses from 8.0 E to 11.0 E across multiple z8 tiles while bbox narrows to Liechtenstein.
        read = {
            "data": "2026-12-25T21:21:35Z",
            "routes": {
                1: {"rel_id": 1, "mode": "train", "ref": "IC 1", "name": "IC 1", "from": "A", "to": "B",
                    "operator": "SBB", "colour": "", "minzoom": 6},
            },
            "way_routes": {10: [1]},
            "ways": {10: transit.array("i", [471_500_000, 80_000_000, 471_500_000, 110_000_000])},
            "stops": [],
        }
        tiles, _, _ = transit.build_tiles(read, bbox=(9.47, 47.05, 9.64, 47.27))
        lo, hi = -transit.TILE_BUFFER, transit.TILE_EXTENT + transit.TILE_BUFFER
        for (z, _, _), raw in tiles.items():
            layers = _decode_mvt(raw)
            for _, _, parts in layers.get("transit_routes", ()):
                for part in parts:
                    for x, y in part:
                        self.assertGreaterEqual(x, lo, f"z={z} x={x} escaped buffer")
                        self.assertLessEqual(x, hi, f"z={z} x={x} escaped buffer")
                        self.assertGreaterEqual(y, lo, f"z={z} y={y} escaped buffer")
                        self.assertLessEqual(y, hi, f"z={z} y={y} escaped buffer")

    def test_short_contiguous_ways_coalesce_at_low_zoom_and_edge_stop_is_kept(self):
        # Place a stop very close to a tile boundary (pixel ~4095.8) and two short ways (< 1 px at z6).
        wx = 100.99995 / (1 << 14)
        wy = 100.99995 / (1 << 14)
        lon_deg = wx * 360.0 - 180.0
        lat_deg = (2.0 * __import__("math").atan(__import__("math").exp((0.5 - wy) * 2.0 * __import__("math").pi))
                   - __import__("math").pi / 2.0) * 180.0 / __import__("math").pi
        lat_e7, lon_e7 = round(lat_deg * 1e7), round(lon_deg * 1e7)
        read = {
            "data": "2026-12-25T21:21:35Z",
            "routes": {
                1: {"rel_id": 1, "mode": "train", "ref": "IC 1", "name": "IC 1", "from": "A", "to": "B",
                    "operator": "SBB", "colour": "", "minzoom": 6},
            },
            "way_routes": {1: [1], 2: [1]},
            "ways": {
                1: transit.array("i", [470_000_000, 80_000_000, 470_004_000, 80_004_000]),
                2: transit.array("i", [470_004_000, 80_004_000, 470_008_000, 80_008_000]),
            },
            "stops": [{
                "osm_type": 0, "osm_id": 99, "name": "Edge Station", "nname": "edge station",
                "mode": "rail", "prio": 0, "rank": 1, "lat": lat_e7, "lon": lon_e7, "seqs": {},
            }],
        }
        tiles, _, _ = transit.build_tiles(read)
        # At z6, ways 1 & 2 (< 1 px each) must coalesce into a z6 line feature.
        z6_tiles = [(k, v) for k, v in tiles.items() if k[0] == 6]
        self.assertTrue(any("transit_routes" in _decode_mvt(raw) for _, raw in z6_tiles))
        # At z14, the edge stop must not be dropped when rounding near 4096.
        z14_stops = [
            s for k, raw in tiles.items() if k[0] == 14
            for s in _decode_mvt(raw).get("transit_stops", ())
        ]
        self.assertEqual(len(z14_stops), 1)
        px, py = z14_stops[0][2][0][0]
        self.assertTrue(0 <= px < transit.TILE_EXTENT and 0 <= py < transit.TILE_EXTENT)

    def test_coalesce_lines_joins_contiguous_segments_including_reversed(self):
        merged = transit.coalesce_lines([
            [(0, 0), (10, 0)],
            [(20, 0), (10, 0)],
            [(20, 0), (30, 10)],
        ])
        self.assertEqual(merged, [[(0, 0), (10, 0), (20, 0), (30, 10)]])

    def test_empty_pmtiles_falls_back_to_valid_single_empty_tile(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "empty.transit.pmtiles"
            read = {"data": "2026-12-25T21:21:35Z", "routes": {}, "way_routes": {}, "ways": {}, "stops": []}
            facts = transit.write(path, "empty-island", read, bbox=(9.47, 47.04, 9.64, 47.27))
            self.assertEqual(facts["tiles"], 1)
            raw_hdr = path.read_bytes()[:pmtiles.HEADER_BYTES]
            _, _, _, _, leaves_off, leaves_len, *_ = struct.unpack_from("<11Q", raw_hdr, 8)
            self.assertEqual((leaves_off, leaves_len), (0, 0))
            header, metadata = pmtiles.read(path)
            self.assertEqual((header.min_zoom, header.max_zoom), (transit.MIN_ZOOM, transit.MIN_ZOOM))
            self.assertEqual((metadata["minzoom"], metadata["maxzoom"]), (transit.MIN_ZOOM, transit.MIN_ZOOM))
            checked = transit.check(path, "empty-island")
            self.assertEqual((checked["routes"], checked["stops"], checked["tiles"]), (0, 0, 1))

    def test_leaf_directories_are_written_when_entries_exceed_root_budget(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "many.transit.pmtiles"
            tiles = {
                (14, 8500 + (i % 50) * 3, 5700 + (i // 50) * 3): f"tile-{i}-{'x' * (i % 23)}".encode("utf-8")
                for i in range(1500)
            }
            meta = {
                "name": "many", "format": "pbf", "minzoom": 14, "maxzoom": 14,
                "transit:schema": transit.SCHEMA, "transit:tool": f"pyosmium@{transit.PYOSMIUM}",
                "transit:osm:osmosisreplicationtime": "2026-12-25T00:00:00Z", "transit:region": "many",
                "vector_layers": [{"id": "transit_routes"}, {"id": "transit_stops"}],
            }
            with mock.patch.object(transit, "_ROOT_BUDGET_BYTES", 512), \
                    mock.patch.object(transit, "_MAX_LEAF_ENTRIES", 100):
                addressed = transit.write_pmtiles(path, tiles, meta, (8.0, 47.0, 9.0, 48.0))
            self.assertEqual(addressed, 1500)
            raw_hdr = path.read_bytes()[:pmtiles.HEADER_BYTES]
            _, root_len, _, meta_len, _, leaves_len, *_ = struct.unpack_from("<11Q", raw_hdr, 8)
            self.assertLessEqual(pmtiles.HEADER_BYTES + root_len + meta_len, 512)
            self.assertGreater(leaves_len, 0)
            checked = transit.check(path, "many")
            self.assertEqual(checked["tiles"], 1500)


@unittest.skipUnless(HAS_PYOSMIUM, "pyosmium is not installed")
class ExtractTest(unittest.TestCase):
    def _write_sample_pbf(self, pbf: Path) -> None:
        import osmium

        header = osmium.io.Header()
        header.set("osmosis_replication_timestamp", "2026-12-25T21:21:35Z")
        writer = osmium.SimpleWriter(str(pbf), header=header)
        try:
            n1 = 1
            n2 = 2
            n3 = 3
            n4 = 4
            n5 = 5
            writer.add_node(osmium.osm.mutable.Node(
                id=n1, location=(8.3102, 47.0502),
                tags={"railway": "station", "name": "Luzern", "operator": "SBB"}))
            writer.add_node(osmium.osm.mutable.Node(
                id=n2, location=(8.3150, 47.0520), tags={}))
            writer.add_node(osmium.osm.mutable.Node(
                id=n3, location=(8.3200, 47.0540),
                tags={"railway": "halt", "name": "Luzern Verkehrshaus"}))
            writer.add_node(osmium.osm.mutable.Node(
                id=n4, location=(8.3105, 47.0504),
                tags={"highway": "bus_stop", "name": "Luzern, Bahnhof"}))
            writer.add_node(osmium.osm.mutable.Node(
                id=n5, location=(8.3106, 47.0505),
                tags={"highway": "bus_stop", "name": "Luzern, Bahnhof"}))
            # Closed-way ferry terminal and modal public_transport=station.
            f_pts = [(8.3110, 47.0510), (8.3112, 47.0510), (8.3112, 47.0512), (8.3110, 47.0512)]
            f_nodes = []
            for idx, loc in enumerate(f_pts, start=10):
                writer.add_node(osmium.osm.mutable.Node(id=idx, location=loc, tags={}))
                f_nodes.append(idx)
            f_nodes.append(f_nodes[0])
            writer.add_way(osmium.osm.mutable.Way(
                id=103, nodes=f_nodes, tags={"amenity": "ferry_terminal", "name": "Luzern Quai"}))
            writer.add_node(osmium.osm.mutable.Node(
                id=20, location=(8.3120, 47.0515),
                tags={"public_transport": "station", "tram": "yes", "name": "Bahnhof Tram"}))
            # Far node for >110 km coach relation span test.
            writer.add_node(osmium.osm.mutable.Node(id=30, location=(9.9000, 47.0502), tags={}))
            # Two contiguous ways forming S1 & S9 corridor, plus a platform way that must be skipped as route line,
            # and a numbered platform way "19" that must not become a standalone stop.
            writer.add_way(osmium.osm.mutable.Way(id=100, nodes=[n1, n2], tags={"railway": "rail"}))
            writer.add_way(osmium.osm.mutable.Way(id=101, nodes=[n2, n3], tags={"railway": "rail"}))
            writer.add_way(osmium.osm.mutable.Way(id=102, nodes=[n1, n2, n3, n1],
                                                  tags={"railway": "platform", "name": "Gleis 1"}))
            writer.add_way(osmium.osm.mutable.Way(id=104, nodes=f_nodes,
                                                  tags={"public_transport": "platform", "name": "19"}))
            writer.add_way(osmium.osm.mutable.Way(id=105, nodes=[n1, 30], tags={"highway": "motorway"}))
            writer.add_relation(osmium.osm.mutable.Relation(
                id=200,
                members=[("n", n1, "stop"), ("n", n3, "stop"), ("w", 102, "platform"), ("w", 100, ""), ("w", 101, "")],
                tags={"type": "route", "route": "train", "ref": "S1", "name": "S1: Luzern - Sursee",
                      "colour": "#00ab4d", "operator": "SBB"}))
            writer.add_relation(osmium.osm.mutable.Relation(
                id=201,
                members=[("n", n1, "stop"), ("n", n3, "stop"), ("w", 100, ""), ("w", 101, "")],
                tags={"type": "route", "route": "train", "ref": "S1", "from": "Sursee", "to": "Luzern",
                      "colour": "#00ab4d"}))
            writer.add_relation(osmium.osm.mutable.Relation(
                id=204,
                members=[("n", n1, "stop"), ("n", n3, "stop"), ("w", 100, ""), ("w", 101, "")],
                tags={"type": "route", "route": "train", "ref": "S9", "from": "Luzern", "to": "Lenzburg",
                      "colour": "#1565c0"}))
            writer.add_relation(osmium.osm.mutable.Relation(
                id=202,
                members=[("n", n4, "platform"), ("n", n5, "platform"), ("w", 100, "")],
                tags={"type": "route", "route": "bus", "ref": "1", "from": "Kriens", "to": "Ebikon",
                      "colour": "blue"}))
            writer.add_relation(osmium.osm.mutable.Relation(
                id=203,
                members=[("w", 100, "")],
                tags={"type": "route", "route": "train", "ref": "OLD", "disused": "yes"}))
            # Coach routes: one tagged Flixbus, one untagged spanning > 110 km (with stop member to check cleanup),
            # plus a > 110 km service=regional bus route that must stay.
            writer.add_relation(osmium.osm.mutable.Relation(
                id=205,
                members=[("w", 100, "")],
                tags={"type": "route", "route": "bus", "ref": "007", "network": "Flixbus"}))
            writer.add_relation(osmium.osm.mutable.Relation(
                id=206,
                members=[("n", n4, "platform"), ("w", 105, "")],
                tags={"type": "route", "route": "bus", "ref": "999"}))
            writer.add_relation(osmium.osm.mutable.Relation(
                id=208,
                members=[("n", n4, "platform"), ("w", 105, "")],
                tags={"type": "route", "route": "bus", "ref": "171", "service": "regional", "operator": "PAG"}))
            writer.add_relation(osmium.osm.mutable.Relation(
                id=207,
                members=[("w", 104, "platform"), ("w", 100, ""), ("w", 101, "")],
                tags={"type": "route", "route": "train", "ref": "S2"}))
        finally:
            writer.close()

    def test_build_produces_deterministic_mvt_pmtiles_with_coalesced_lines_and_deduped_stops(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            pbf = root / "sample.osm.pbf"
            self._write_sample_pbf(pbf)

            out1 = root / "out1"
            out2 = root / "out2"
            facts1 = transit.build(pbf, "sample", out1)
            facts2 = transit.build(pbf, "sample", out2)
            self.assertEqual(facts1["sha256"], facts2["sha256"])
            self.assertEqual(facts1["routes"], 6, "disused route 203 and coach routes 205/206 skipped; regional 208 kept")
            self.assertEqual(facts1["stops"], 5, "two bus_stop nodes deduped + station + halt + closed-way ferry + pt tram; platform 19 skipped")

            archive = out1 / "sample.transit.pmtiles"
            # Locate z14 tile around (47.0502, 8.3102)
            wx, wy = transit.project(470_502_000, 83_102_000)
            n = 1 << 14
            tx, ty = int(wx * n), int(wy * n)

            read = transit.read_extract(pbf)
            tiles, _, _ = transit.build_tiles(read)
            layers = _decode_mvt(tiles[(14, tx, ty)])
            routes = layers["transit_routes"]
            stops = layers["transit_stops"]

            train_feats = [f for f in routes if f[1]["mode"] == "train"]
            self.assertEqual(len(train_feats), 1, "ways 100 and 101 coalesced into 1 train feature")
            _, props, parts = train_feats[0]
            self.assertEqual(props["ref"], "S1")
            self.assertEqual(props["colour"], "#00AB4D")
            self.assertEqual(props["from"], "Luzern")
            self.assertEqual(props["to"], "Luzern Verkehrshaus")
            self.assertEqual(len(parts[0]), 3, "3 vertices from coalesced 2 ways")
            # Routes JSON holds one representative per distinct ref (200 for S1, 207 for S2, 204 for S9).
            parsed_routes = json.loads(props["routes"])
            self.assertEqual([r[0] for r in parsed_routes], [200, 207, 204])

            bus_feats = [f for f in routes if f[1]["mode"] == "bus"]
            self.assertEqual(len(bus_feats), 2)
            bus_w100 = next(f for f in bus_feats if f[1]["ref"] == "1")
            self.assertEqual(bus_w100[1]["colour"], "#0000FF")

            stop_names = sorted(s[1]["name"] for s in stops)
            self.assertEqual(stop_names, ["Bahnhof Tram", "Luzern", "Luzern Quai", "Luzern Verkehrshaus", "Luzern, Bahnhof"])
            ferry_stop = next(s[1] for s in stops if s[1]["name"] == "Luzern Quai")
            self.assertEqual((ferry_stop["osm_type"], ferry_stop["mode"]), (transit.WAY, "ferry"))
            bus_stop = next(s[1] for s in stops if s[1]["name"] == "Luzern, Bahnhof")
            self.assertEqual(bus_stop["refs"], "1, 171")
            self.assertEqual((bus_stop["rel_ids"], bus_stop["seqs"]), ("202,208", "0,0"))
            halt = next(s[1] for s in stops if s[1]["name"] == "Luzern Verkehrshaus")
            self.assertEqual((halt["rel_ids"], halt["seqs"]), ("200,201,204", "1,1,1"), "second stop member of each line")
            self.assertTrue(archive.exists())

    def test_cli_build_transit_end_to_end(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            pbf = root / "switzerland.osm.pbf"
            self._write_sample_pbf(pbf)
            index_path = root / "index.json"
            index_path.write_text(json.dumps(support.small_index()), encoding="utf-8")
            out = root / "out"
            with mock.patch.object(sys, "argv", ["build_transit", "--pbf", str(pbf),
                                                "--region", "switzerland", "--out", str(out),
                                                "--index", str(index_path)]):
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    build_transit.main()
            archive = out / "switzerland.transit.pmtiles"
            self.assertTrue(archive.exists())
            checked = transit.check(archive, "switzerland")
            self.assertGreater(checked["tiles"], 1)
            self.assertEqual(checked["routes"], 6)

    def test_span_threshold_keeps_107km_interurban_bus_and_drops_120km_coach(self):
        import osmium

        with tempfile.TemporaryDirectory() as folder:
            pbf = Path(folder) / "span.osm.pbf"
            header = osmium.io.Header()
            header.set("osmosis_replication_timestamp", "2026-12-25T21:21:35Z")
            writer = osmium.SimpleWriter(str(pbf), header=header)
            try:
                writer.add_node(osmium.osm.mutable.Node(id=1, location=(8.3102, 47.0502), tags={}))
                # ~106.9 km east at lat 47.0502
                writer.add_node(osmium.osm.mutable.Node(id=2, location=(9.7200, 47.0502), tags={}))
                # ~120.6 km east at lat 47.0502
                writer.add_node(osmium.osm.mutable.Node(id=3, location=(9.9000, 47.0502), tags={}))
                writer.add_way(osmium.osm.mutable.Way(id=10, nodes=[1, 2], tags={"highway": "primary"}))
                writer.add_way(osmium.osm.mutable.Way(id=11, nodes=[1, 3], tags={"highway": "motorway"}))
                writer.add_relation(osmium.osm.mutable.Relation(
                    id=100, members=[("w", 10, "")],
                    tags={"type": "route", "route": "bus", "ref": "A", "network": "Excel"}))
                writer.add_relation(osmium.osm.mutable.Relation(
                    id=101, members=[("w", 11, "")],
                    tags={"type": "route", "route": "bus", "ref": "Falcon"}))
            finally:
                writer.close()

            read = transit.read_extract(pbf)
            self.assertEqual(sorted(read["routes"]), [100])
            self.assertEqual(read["routes"][100]["ref"], "A")

    def test_missing_timestamp_fails_as_pack_error(self):
        import osmium

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            plain = root / "plain.osm.pbf"
            writer = osmium.SimpleWriter(str(plain))
            writer.add_node(osmium.osm.mutable.Node(id=1, location=(8.0, 47.0), tags={"name": "x"}))
            writer.close()
            with self.assertRaises(cut.PackError) as raised:
                transit.build(plain, "plain", root / "out")
            self.assertIn("how old", str(raised.exception))
            self.assertFalse((root / "out" / "plain.transit.pmtiles").exists())


class WithoutPyosmiumTest(unittest.TestCase):
    def test_missing_pyosmium_and_wrong_pyosmium_fail_as_pack_error(self):
        dummy = Path("unused.osm.pbf")
        with mock.patch.dict(sys.modules, {"osmium": None}):
            with self.assertRaises(cut.PackError) as raised2:
                transit.read_extract(dummy)
        self.assertIn("requirements-search.txt", str(raised2.exception))

        other = types.ModuleType("osmium.version")
        other.pyosmium_release = "4.3.0"
        with mock.patch.dict(sys.modules, {"osmium": types.ModuleType("osmium"), "osmium.version": other}):
            with self.assertRaises(cut.PackError) as raised3:
                transit.read_extract(dummy)
        self.assertIn("pyosmium 4.4.0", str(raised3.exception))


if __name__ == "__main__":
    unittest.main()
