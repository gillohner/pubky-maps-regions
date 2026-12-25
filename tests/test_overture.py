"""The Overture Maps places file: URI uniqueness, polygon check, OSM matching, SQLite format and CLI."""
import contextlib
import hashlib
import importlib
import io
import json
import sqlite3
import stat
import struct
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

import support
from regionpacks import cut, geofabrik, github, overture, search, tools

build_overture = importlib.import_module("build_overture")


def wkb_point(lon: float, lat: float, little_endian: bool = True) -> str:
    endian = "<" if little_endian else ">"
    order = b"\x01" if little_endian else b"\x00"
    return (order + struct.pack(f"{endian}Idd", 1, lon, lat)).hex()


def rows(path: Path, sql: str) -> list[tuple]:
    db = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)
    try:
        return db.execute(sql).fetchall()
    finally:
        db.close()


def make_search_db(path: Path, osm_places: list[dict]) -> Path:
    """Writes a minimal `<region>.search.db` holding `osm_places` for matching tests."""
    details = []
    places = []
    for p in osm_places:
        places.append({
            "name": p["name"],
            "alt": p.get("alt"),
            "osm_type": p.get("osm_type", 0),
            "osm_id": p["osm_id"],
            "key": p.get("key", "amenity"),
            "value": p.get("value", "cafe"),
            "lat": round(p["lat"] * 1e7),
            "lon": round(p["lon"] * 1e7),
            "line": 0,
            "address": None,
        })
        if p.get("facts"):
            details.append((p["osm_id"], p.get("osm_type", 0), json.dumps(p["facts"])))
    search.write(path, "seldwyla", {
        "data": "2026-12-12T21:21:21Z",
        "places": places,
        "lines": [],
        "addresses": [],
        "details": details,
    })
    return path


class UriTest(unittest.TestCase):
    def test_normalize_website_keeps_scheme_www_path_and_non_tracking_query(self):
        self.assertEqual(
            overture.normalize_website("  HTTP://WWW.Example.CH/cafe/?id=3&utm_source=maps&fbclid=abc#menu "),
            "http://www.example.ch/cafe/?id=3",
        )
        self.assertEqual(
            overture.normalize_website("https://sub.Example.org/Path/Page?gclid=1&lang=de&mc_cid=2"),
            "https://sub.example.org/Path/Page?lang=de",
        )
        self.assertEqual(overture.normalize_website("https://example.ch"), "https://example.ch")

    def test_normalize_website_refuses_invalid_non_http_and_userinfo(self):
        for bad in (None, "", "   ", "ftp://example.ch", "javascript:alert(1)",
                    "example.ch", "https://user:pass@example.ch", "https://bad host.ch"):
            self.assertIsNone(overture.normalize_website(bad), repr(bad))

    def test_normalize_website_refuses_addresses_over_max_uri(self):
        exact = "https://example.ch/" + "a" * (overture.MAX_URI - len("https://example.ch/"))
        self.assertEqual(len(exact), overture.MAX_URI)
        self.assertEqual(overture.normalize_website(exact), exact)
        too_long = exact + "b"
        self.assertIsNone(overture.normalize_website(too_long))
        too_long_with_tracking = "https://example.ch/?" + "a=1&" * 120 + "utm_source=maps"
        self.assertGreater(len(too_long_with_tracking), overture.MAX_URI)
        self.assertIsNone(overture.normalize_website(too_long_with_tracking))

    def test_fold_website_folds_scheme_www_trailing_slash_and_tracking(self):
        a = overture.normalize_website("https://www.Cafe.ch/menu/?id=1&utm_medium=cpc#top")
        b = overture.normalize_website("http://cafe.ch/menu?id=1&igshid=xyz")
        c = overture.normalize_website("https://cafe.ch/menu?id=2")
        self.assertEqual(overture.fold_website(a), "cafe.ch/menu?id=1")
        self.assertEqual(overture.fold_website(a), overture.fold_website(b))
        self.assertNotEqual(overture.fold_website(a), overture.fold_website(c))

    def test_geo_uri_matches_rust_five_digit_format(self):
        self.assertEqual(overture.geo_uri(47.3768712, -8.5), "geo:47.37687,-8.5")
        self.assertEqual(overture.geo_uri(47.0, 8.0), "geo:47,8")
        self.assertEqual(overture.geo_uri(-0.000001, 0.000001), "geo:0,0")

    def test_choose_uri_priority_across_website_geo_and_null(self):
        dup_sites = frozenset(("chain.ch",))
        dup_points = frozenset(("geo:47.1,8.1",))
        # Unique website wins even at a duplicate point.
        self.assertEqual(
            overture.choose_uri(["http://WWW.Unique.ch/?utm_source=x"], 47.1, 8.1, dup_sites, dup_points),
            "http://www.unique.ch/",
        )
        # Duplicate folded website falls back to unique geo:.
        self.assertEqual(
            overture.choose_uri(["https://www.chain.ch/"], 47.2, 8.2, dup_sites, dup_points),
            "geo:47.2,8.2",
        )
        # Duplicate website and duplicate point -> NULL.
        self.assertIsNone(
            overture.choose_uri(["https://chain.ch"], 47.1, 8.1, dup_sites, dup_points),
        )
        # No website at unique point -> geo:, at duplicate point -> NULL.
        self.assertEqual(overture.choose_uri([], 47.2, 8.2, dup_sites, dup_points), "geo:47.2,8.2")
        self.assertIsNone(overture.choose_uri([], 47.1, 8.1, dup_sites, dup_points))


class GeometryTest(unittest.TestCase):
    def test_polygon_hole_and_multipolygon(self):
        poly = {
            "type": "Polygon",
            "coordinates": [
                [[0.0, 0.0], [10.0, 0.0], [10.0, 10.0], [0.0, 10.0], [0.0, 0.0]],
                [[2.0, 2.0], [4.0, 2.0], [4.0, 4.0], [2.0, 4.0], [2.0, 2.0]],
            ],
        }
        self.assertTrue(overture.point_in_geometry(1.0, 1.0, poly))
        self.assertTrue(overture.point_in_geometry(0.0, 5.0, poly))
        self.assertFalse(overture.point_in_geometry(3.0, 3.0, poly))
        self.assertFalse(overture.point_in_geometry(11.0, 5.0, poly))
        multi = {
            "type": "MultiPolygon",
            "coordinates": [poly["coordinates"], [[[20.0, 20.0], [22.0, 20.0], [22.0, 22.0], [20.0, 22.0], [20.0, 20.0]]]],
        }
        self.assertTrue(overture.point_in_geometry(21.0, 21.0, multi))
        self.assertFalse(overture.point_in_geometry(15.0, 15.0, multi))


class MatchTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.search_db = make_search_db(Path(self.folder.name) / "seldwyla.search.db", [
            {"osm_id": 1, "name": "Bäckerei Müller", "lat": 47.001, "lon": 8.001,
             "facts": {"phone": "+41 44 123 45 67", "website": "https://mueller-baeck.ch"}},
            {"osm_id": 2, "name": "Café Krone AG", "lat": 47.004, "lon": 8.004,
             "facts": {"website": "https://krone-seldwyla.ch/cafe"}},
            {"osm_id": 3, "name": "Gasthof zum Löwen", "alt": "loewen", "lat": 47.008, "lon": 8.008},
            {"osm_id": 4, "name": "Praxis Dr. Schmid", "lat": 47.012, "lon": 8.012},
            {"osm_id": 5, "name": "Coop Pronto", "lat": 47.016, "lon": 8.016,
             "facts": {"website": "https://coop.ch"}},
        ])

    def test_matches_by_phone_website_name_and_keeps_unmatched(self):
        candidates = [
            # 1: international vs local phone within 250 m
            {"id": "ov-1", "name": "Different Name", "lat": 47.0012, "lon": 8.0012, "phones": ["044 123 45 67"]},
            # 2: non-portal exact website within 200 m
            {"id": "ov-2", "name": "Krone Coffee", "lat": 47.0042, "lon": 8.0042,
             "websites": ["http://www.krone-seldwyla.ch/cafe/"]},
            # 3: legal suffix stripped exact name within 250 m
            {"id": "ov-3", "name": "Café Krone", "lat": 47.0045, "lon": 8.0045},
            # 4: alt word match within 150 m
            {"id": "ov-4", "name": "Loewen", "lat": 47.0083, "lon": 8.0083},
            # 5: fuzzy similarity within 120 m
            {"id": "ov-5", "name": "Praxis Dr. Schmidt", "lat": 47.0122, "lon": 8.0122},
            # 6: portal host shared with Coop does NOT match a different shop nearby
            {"id": "ov-6", "name": "PostAuto Kiosk", "lat": 47.0161, "lon": 8.0161,
             "websites": ["https://coop.ch/other"]},
            # 7: genuinely unmatched place
            {"id": "ov-7", "name": "Atelier Farbenfroh", "lat": 47.020, "lon": 8.020},
        ]
        unmatched, matched = overture.filter_unmatched(candidates, self.search_db)
        self.assertEqual(matched, 5)
        self.assertEqual([p["id"] for p in unmatched], ["ov-6", "ov-7"])

    def test_high_latitude_match_crosses_more_than_one_grid_cell_in_longitude(self):
        # At 60 deg N, 0.003 deg longitude is ~167 m, so 240 m east-west spans two grid cells.
        lat = 60.0
        dlon = 240.0 / (111320.0 * 0.5)
        high_db = make_search_db(Path(self.folder.name) / "north.search.db", [
            {"osm_id": 100, "name": "Nordlys Café", "lat": lat, "lon": 10.0},
        ])
        unmatched, matched = overture.filter_unmatched(
            [{"id": "ov-n", "name": "Nordlys Café", "lat": lat, "lon": 10.0 + dlon}],
            high_db,
        )
        self.assertEqual((matched, unmatched), (1, []))

    def test_url_parts_ignores_non_http_schemes(self):
        self.assertEqual(overture._url_parts("mailto:info@foo.ch"), ("", ""))
        self.assertEqual(overture._url_parts("tel:+41441234567"), ("", ""))
        self.assertEqual(overture._url_parts("ftp://files.foo.ch/a"), ("", ""))
        self.assertEqual(overture._url_parts("example.ch:8080/Cafe/"), ("example.ch", "example.ch/cafe"))


class FileTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name) / "seldwyla.overture.db"
        self.places = [
            {
                "id": "ov-b",
                "name": "Café Zürich",
                "lat": 47.002,
                "lon": 8.002,
                "confidence": 0.92,
                "category": "coffee_shop",
                "websites": ["http://WWW.Cafe-Zuerich.ch/?id=3&utm_source=x#top"],
                "phones": ["+41 44 111 22 33"],
                "emails": ["hello@cafe-zuerich.ch"],
                "addr_postcode": "8001",
                "addr_locality": "Zürich",
                "addr_freeform": "Bahnhofstrasse 1",
            },
            {
                "id": "ov-a",
                "name": "Migros",
                "lat": 47.001,
                "lon": 8.001,
                "confidence": 0.85,
                "category": "supermarket",
                "websites": ["https://www.migros.ch/"],
                "phones": [],
                "emails": [],
                "addr_postcode": None,
                "addr_locality": "Seldwyla",
                "addr_freeform": None,
            },
            {
                "id": "ov-c1",
                "name": "Institut Eins",
                "lat": 47.005,
                "lon": 8.005,
                "confidence": 0.81,
                "category": "place",
                "websites": ["https://migros.ch"],
            },
        ]
        self.counts = overture.write(
            self.path, "seldwyla", "2026-12-16.0", self.places,
            duplicate_websites=frozenset(("migros.ch",)),
            duplicate_points=frozenset(("geo:47.005,8.005",)),
        )

    def test_format_tables_indexes_uri_and_determinism(self):
        self.assertEqual(rows(self.path, "PRAGMA application_id"), [(overture.APPLICATION_ID,)])
        self.assertEqual(rows(self.path, "PRAGMA user_version"), [(overture.FORMAT,)])
        self.assertEqual(rows(self.path, "PRAGMA journal_mode")[0][0].lower(), "delete")
        self.assertEqual(rows(self.path, "PRAGMA page_size"), [(4096,)])
        self.assertEqual(rows(self.path, "PRAGMA integrity_check"), [("ok",)])
        tables = {name for (name,) in rows(self.path, "SELECT name FROM sqlite_schema WHERE type = 'table'")}
        self.assertEqual(tables - {"sqlite_stat1"}, {
            "meta", "kind", "place", "cell", "term", "prefix", "word", "place_word", "details",
        })
        indexes = {name for (name,) in rows(self.path, "SELECT name FROM sqlite_schema WHERE type = 'index'")}
        self.assertTrue({"place_uri", "place_kind"}.issubset(indexes))

        stored = rows(self.path, "SELECT id, ov_id, name, uri, locality, address, conf FROM place ORDER BY id")
        self.assertEqual(stored, [
            (1, "ov-a", "Migros", "geo:47.001,8.001", "Seldwyla", None, 850),
            (2, "ov-b", "Café Zürich", "http://www.cafe-zuerich.ch/?id=3", "8001 Zürich", "Bahnhofstrasse 1", 920),
            (3, "ov-c1", "Institut Eins", None, None, None, 810),
        ])
        details = rows(self.path, "SELECT place, facts FROM details ORDER BY place")
        self.assertEqual(details, [
            (1, '{"website":"https://www.migros.ch/"}'),
            (2, '{"website":"http://www.cafe-zuerich.ch/?id=3","phone":"+41 44 111 22 33","email":"hello@cafe-zuerich.ch"}'),
            (3, '{"website":"https://migros.ch"}'),
        ])
        # Words include name + locality, not raw category tokens.
        terms = dict(rows(self.path, "SELECT word, places FROM term"))
        self.assertEqual(terms["zurich"], 1)
        self.assertEqual(terms["8001"], 1)
        self.assertNotIn("coffee", terms)
        self.assertEqual(self.counts, {"places": 3, "details": 3, "words": 7})

        facts = overture.check(self.path, "seldwyla")
        self.assertEqual(facts["source"], {"schema": "pubky-maps-overture@1", "tool": "duckdb@2.0.1", "release": "2026-12-16"})
        again = self.path.with_name("again.overture.db")
        overture.write(
            again, "seldwyla", "2026-12-16.0", list(reversed(self.places)),
            duplicate_websites=frozenset(("migros.ch",)),
            duplicate_points=frozenset(("geo:47.005,8.005",)),
        )
        self.assertEqual(tools.sha256_of(self.path), tools.sha256_of(again))

    def test_empty_region_is_valid(self):
        empty = self.path.with_name("empty.overture.db")
        overture.write(empty, "seldwyla", "2026-12-16.0", [],
                       duplicate_websites=frozenset(), duplicate_points=frozenset())
        facts = overture.check(empty, "seldwyla")
        self.assertEqual((facts["places"], facts["details"]), (0, 0))

    def test_write_and_build_require_duplicates_without_defaults(self):
        with self.assertRaises(TypeError):
            overture.write(self.path.with_name("no-dups.overture.db"), "seldwyla", "2026-12-16.0", [])  # type: ignore[call-arg]
        with self.assertRaises(ValueError):
            overture.write(self.path.with_name("none-dups.overture.db"), "seldwyla", "2026-12-16.0", [],
                           duplicate_websites=None, duplicate_points=frozenset())  # type: ignore[arg-type]
        region = geofabrik.Index(support.small_index()).get("liechtenstein")
        with self.assertRaises(TypeError):
            overture.build(region, Path(self.folder.name) / "missing.search.db", Path(self.folder.name),
                           Path("/bin/true"), [], "2026-12-16.0")  # type: ignore[call-arg]

    def test_broken_files_are_refused(self):
        def broken(statement: str, expected: str, region: str = "seldwyla") -> None:
            copy = self.path.with_name("broken.overture.db")
            copy.write_bytes(self.path.read_bytes())
            db = sqlite3.connect(copy)
            db.execute(statement)
            db.commit()
            db.close()
            with self.assertRaises(cut.PackError, msg=statement) as raised:
                overture.check(copy, region)
            self.assertIn(expected, str(raised.exception))

        broken("PRAGMA application_id = 7", "not an Overture places file")
        broken("PRAGMA user_version = 2", "format 1")
        broken("DROP INDEX place_uri", "no place_uri index")
        broken("DROP TABLE details", "no table details")
        broken("DELETE FROM meta WHERE key = 'uris'", "not checked against the whole release")
        broken("UPDATE meta SET value = 'region' WHERE key = 'uris'", "not checked against the whole release")
        broken("UPDATE meta SET value = '0' WHERE key = 'places'", "names 0 places and holds 3")
        broken("DELETE FROM cell", "cell table counts 0 places")
        broken("PRAGMA user_version = 1", "of 'seldwyla', not of unterwil", region="unterwil")
        broken("PRAGMA journal_mode = WAL", "write-ahead")


def fake_duckdb(folder: Path) -> Path:
    """A stand-in for DuckDB CLI answering `--version` and `COPY (...) TO '...' (FORMAT JSON);`."""
    binary = folder / "duckdb"
    binary.write_text(textwrap.dedent(f"""\
        #!{sys.executable}
        import json, re, sys
        from pathlib import Path
        args = sys.argv[1:]
        if args == ["--version"]:
            print("v2.0.1 (Cyanoptera) 8d78114e90"); sys.exit(0)
        assert args[0] == "-c", args
        sql = args[1]
        m = re.search(r"TO '([^']+)' \\(FORMAT JSON\\)", sql)
        assert m, sql
        out = Path(m.group(1))
        rows = json.loads((Path({str(folder)!r}) / "duckdb_answers.json").read_text(encoding="utf-8"))
        if "FROM raw r" in sql:
            key = "points"
        elif "FROM keyed k JOIN dups d" in sql:
            key = "sites"
        else:
            key = "places"
        with (Path({str(folder)!r}) / "duckdb_calls").open("a", encoding="utf-8") as log:
            log.write(json.dumps({{"key": key, "sql": sql, "out": str(out),
                                   "points_exists": any(out.parent.glob("points.jsonl"))}}) + "\\n")
        out.write_text("\\n".join(json.dumps(r) for r in rows[key]) + ("\\n" if rows[key] else ""), encoding="utf-8")
        """), encoding="utf-8")
    binary.chmod(binary.stat().st_mode | stat.S_IXUSR)
    return binary


class DuckDbAndCliTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        self.duckdb = fake_duckdb(self.root)
        self.index_file = self.root / "index.json"
        self.index_file.write_text(json.dumps(support.small_index()), encoding="utf-8")
        self.search_db = make_search_db(self.root / "liechtenstein.search.db", [
            {"osm_id": 10, "name": "Gasthof Adler", "lat": 47.14, "lon": 9.52},
        ])
        (self.root / "duckdb_answers.json").write_text(json.dumps({
            "points": [
                {"lat": 47.15, "lon": 9.53, "cnt": 2},
                # Two distinct raw points whose Python f"{x:.5f}" matches even on a .xxxx5 rounding boundary.
                {"lat": 47.000005, "lon": 9.5, "cnt": 1},
                {"lat": 47.000014, "lon": 9.5, "cnt": 1},
            ],
            "sites": [
                {"site": "https://www.chain.li/", "cnt": 1},
                {"site": "http://chain.li", "cnt": 1},
                {"site": "https://shop.li/?id=1", "cnt": 1},
                {"site": "https://shop.li/?id=2", "cnt": 1},
            ],
            "places": [
                # Matched in OSM -> excluded
                {"id": "ov-osm", "wkb": wkb_point(9.52, 47.14), "confidence": 0.95, "name": "Gasthof Adler",
                 "category": "restaurant", "websites": [], "phones": [], "emails": []},
                # Outside Liechtenstein polygon (still inside bbox [9.47, 47.05, 9.64, 47.27]?)
                {"id": "ov-out", "wkb": wkb_point(9.45, 47.14), "confidence": 0.95, "name": "Across Rhine",
                 "category": "cafe", "websites": [], "phones": [], "emails": []},
                # Unmatched with duplicate chain website + duplicate point -> NULL uri
                {"id": "ov-null", "wkb": wkb_point(9.53, 47.15), "confidence": 0.90, "name": "Chain Branch",
                 "category": "bank", "websites": ["https://www.chain.li/?utm_source=x"], "phones": [], "emails": []},
                # Unmatched with unique query website -> keeps normalized website
                {"id": "ov-web", "wkb": wkb_point(9.54, 47.16), "confidence": 0.88, "name": "Buchladen",
                 "category": "bookstore", "websites": ["http://shop.li/?id=1&fbclid=9"],
                 "phones": ["+423 123 45 67"], "emails": [], "addr_postcode": "9490", "addr_locality": "Vaduz",
                 "addr_freeform": "Städtle 5"},
            ],
        }), encoding="utf-8")

    def test_stac_discovery_and_bbox_intersection(self):
        pages = {
            overture.STAC_CATALOG: {"latest": "2026-12-16.0"},
            "https://stac.overturemaps.org/2026-12-16.0/places/place/collection.json": {
                "links": [
                    {"rel": "item", "href": "./00000/00000.json"},
                    {"rel": "item", "href": "./00009/00009.json"},
                ],
            },
            "https://stac.overturemaps.org/2026-12-16.0/places/place/00000/00000.json": {
                "id": "00000", "bbox": [-180.0, -85.0, -75.0, 30.0],
                "assets": {"aws": {"href": "https://s3.example/00000.parquet"}},
            },
            "https://stac.overturemaps.org/2026-12-16.0/places/place/00009/00009.json": {
                "id": "00009", "bbox": [4.48, 42.68, 35.86, 47.93],
                "assets": {"aws": {"href": "https://s3.example/00009.parquet"},
                           "azure": {"href": "https://az.example/00009.parquet"}},
            },
        }
        with mock.patch.object(github, "fetch", lambda url, **_: json.dumps(pages[url]).encode("utf-8")):
            release, parts = overture.discover_release()
        self.assertEqual(release, "2026-12-16.0")
        li = geofabrik.Index.read(self.index_file).get("liechtenstein")
        hit = overture.intersecting_parts(parts, li.bbox)
        self.assertEqual([p["id"] for p in hit], ["00009"])

        with mock.patch.object(github, "fetch", lambda url, **_: json.dumps(pages[url]).encode("utf-8")):
            with self.assertRaises(cut.PackError):
                overture.discover_release(catalog_url="http://stac.overturemaps.org/catalog.json")

        bad_item = dict(pages["https://stac.overturemaps.org/2026-12-16.0/places/place/00009/00009.json"],
                        assets={"bad": {"href": "file:///etc/passwd"}})
        bad_pages = dict(pages, **{"https://stac.overturemaps.org/2026-12-16.0/places/place/00009/00009.json": bad_item})
        with mock.patch.object(github, "fetch", lambda url, **_: json.dumps(bad_pages[url]).encode("utf-8")):
            with self.assertRaises(cut.PackError):
                overture.discover_release()

    def test_read_overture_skips_non_finite_confidence_and_cli_handles_local_dups(self):
        # NaN / Inf / bool confidence values are skipped safely.
        answers = json.loads((self.root / "duckdb_answers.json").read_text(encoding="utf-8"))
        answers["places"].append(
            {"id": "ov-nan", "wkb": wkb_point(9.54, 47.16), "confidence": float("nan"), "name": "NaN Place"},
        )
        answers["places"].append(
            {"id": "ov-bool", "wkb": wkb_point(9.54, 47.16), "confidence": True, "name": "Bool Place"},
        )
        (self.root / "duckdb_answers.json").write_text(json.dumps(answers), encoding="utf-8")

        dup_file = self.root / "local-dups.json"
        out_dir = self.root / "local-out"
        with mock.patch.dict("os.environ", {"DUCKDB": str(self.duckdb)}):
            for argv in (
                ["build_overture", "--write-duplicates", str(dup_file), "--parquet", "local.parquet",
                 "--work", str(self.root / "work")],
                ["build_overture", "--region", "liechtenstein", "--search", str(self.search_db),
                 "--out", str(out_dir), "--index", str(self.index_file),
                 "--parquet", "local.parquet", "--duplicates", str(dup_file), "--work", str(self.root / "work")],
            ):
                printed = io.StringIO()
                with mock.patch.object(sys, "argv", argv):
                    with contextlib.redirect_stdout(printed), contextlib.redirect_stderr(printed):
                        build_overture.main()
        facts = overture.check(out_dir / "liechtenstein.overture.db", "liechtenstein")
        self.assertEqual(facts["source"]["release"], "1970-01-01")
        self.assertEqual(facts["places"], 2)

        for bad_payload, expected in (
            ("[]", "not a JSON object"),
            (json.dumps({"duplicate_websites": [], "duplicate_points": []}), "release"),
            (json.dumps({"release": " 2026-12-16.0 ", "duplicate_websites": [], "duplicate_points": []}), "release"),
            (json.dumps({"release": "2026-12-16.0", "duplicate_points": []}), "duplicate_websites"),
            (json.dumps({"release": "2026-12-16.0", "duplicate_websites": []}), "duplicate_points"),
            (json.dumps({"release": "2026-12-16.0", "duplicate_websites": "x", "duplicate_points": []}), "duplicate_websites"),
            (json.dumps({"release": "2026-12-16.0", "duplicate_websites": [], "duplicate_points": [1]}), "duplicate_points"),
        ):
            bad_dup = self.root / "bad-dups.json"
            bad_dup.write_text(bad_payload, encoding="utf-8")
            with mock.patch.dict("os.environ", {"DUCKDB": str(self.duckdb)}), \
                    mock.patch.object(sys, "argv", ["build_overture", "--region", "liechtenstein",
                                                    "--search", str(self.search_db), "--out", str(out_dir),
                                                    "--index", str(self.index_file), "--parquet", "local.parquet",
                                                    "--duplicates", str(bad_dup)]):
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                    with self.assertRaises(SystemExit) as raised:
                        build_overture.main()
                self.assertIn(expected, str(raised.exception))

        no_dup_out = self.root / "no-dup-out"
        with mock.patch.dict("os.environ", {"DUCKDB": str(self.duckdb)}), \
                mock.patch.object(sys, "argv", ["build_overture", "--region", "liechtenstein",
                                                "--search", str(self.search_db), "--out", str(no_dup_out),
                                                "--index", str(self.index_file), "--parquet", "local.parquet"]):
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    build_overture.main()
        self.assertIn("--duplicates", str(raised.exception))
        self.assertFalse(no_dup_out.exists())

    def test_cli_write_duplicates_and_build_overture(self):
        dup_file = self.root / "dups.json"
        plan_info = self.root / "plan" / "overture.json"
        out_dir = self.root / "out"
        work_dir = self.root / "work"
        temp_dir = work_dir / "duckdb-tmp"
        stac_parts = [{"id": "00009", "bbox": (4.0, 42.0, 35.0, 48.0), "assets": {"aws": "https://x/0.parquet"}}]
        with mock.patch.dict("os.environ", {"DUCKDB": str(self.duckdb)}), \
                mock.patch.object(overture, "discover_release", return_value=("2026-12-16.0", stac_parts)):
            for argv in (
                ["build_overture", "--write-duplicates", str(dup_file), "--plan-info", str(plan_info),
                 "--release", "2026-12-16.0", "--memory-limit", "4GB",
                 "--work", str(work_dir)],
                ["build_overture", "--region", "liechtenstein", "--search", str(self.search_db),
                 "--out", str(out_dir), "--index", str(self.index_file),
                 "--parquet", "local.parquet", "--duplicates", str(dup_file), "--work", str(work_dir)],
            ):
                printed = io.StringIO()
                with mock.patch.object(sys, "argv", argv):
                    with contextlib.redirect_stdout(printed), contextlib.redirect_stderr(printed):
                        build_overture.main()

        dups = json.loads(dup_file.read_text(encoding="utf-8"))
        self.assertEqual(dups["duplicate_websites"], ["chain.li"])
        self.assertEqual(dups["duplicate_points"], ["geo:47.00001,9.5", "geo:47.15,9.53"])
        calls = [json.loads(line) for line in (self.root / "duckdb_calls").read_text(encoding="utf-8").splitlines()]
        self.assertIn("SET memory_limit = '4GB';", calls[0]["sql"])
        self.assertIn(f"SET temp_directory = '{temp_dir}", calls[0]["sql"])
        self.assertIn("SET memory_limit = '8GB';", calls[2]["sql"])
        # All intermediate JSONL exports live inside temp_dir (not /tmp), and points.jsonl is unlinked before sites_sql.
        for call in calls:
            self.assertEqual(Path(call["out"]).parent.parent, temp_dir)
        self.assertEqual(calls[1]["key"], "sites")
        self.assertFalse(calls[1]["points_exists"])

        loaded_plan = overture.read_plan_info(self.root / "plan")
        self.assertEqual(overture.check_duplicates_file(dup_file, loaded_plan), (
            "2026-12-16.0", frozenset(("chain.li",)), frozenset(("geo:47.00001,9.5", "geo:47.15,9.53")),
        ))

        db_path = out_dir / "liechtenstein.overture.db"
        self.assertTrue(db_path.exists())
        stored = rows(db_path, "SELECT ov_id, name, uri, locality, address FROM place ORDER BY id")
        self.assertEqual(stored, [
            ("ov-null", "Chain Branch", None, None, None),
            ("ov-web", "Buchladen", "http://shop.li/?id=1", "9490 Vaduz", "Städtle 5"),
        ])
        facts = overture.check(db_path, "liechtenstein")
        self.assertEqual((facts["places"], facts["details"]), (2, 2))

    def test_check_duplicates_file_rejects_missing_tampered_and_wrong_release(self):
        dups_path = self.root / "overture-dups.json"
        facts = overture.write_duplicates_file(dups_path, "2026-12-16.0", frozenset(("a.ch",)), frozenset())
        plan_dir = self.root / "plan"
        overture.write_plan_info(
            plan_dir / overture.PLAN_INFO_FILE,
            "2026-12-16.0",
            [{"id": "00009", "bbox": [4.0, 42.0, 35.0, 48.0], "assets": {"aws": "https://x/0.parquet"}}],
            "aws",
            facts,
        )
        expected = overture.read_plan_info(plan_dir)
        self.assertEqual(
            overture.check_duplicates_file(dups_path, expected),
            ("2026-12-16.0", frozenset(("a.ch",)), frozenset()),
        )

        # Release mismatch inside plan info vs duplicates file
        wrong_release_facts = overture.write_duplicates_file(dups_path, "2026-12-17.0", frozenset(("a.ch",)), frozenset())
        expected_wrong = dict(expected, duplicates={"size": wrong_release_facts["size"],
                                                     "sha256": wrong_release_facts["sha256"]})
        with self.assertRaises(cut.PackError) as raised:
            overture.check_duplicates_file(dups_path, expected_wrong)
        self.assertIn("for release '2026-12-17.0', not '2026-12-16.0'", str(raised.exception))

        # Tampered bytes
        dups_path.write_text(dups_path.read_text() + " ", encoding="utf-8")
        with self.assertRaises(cut.PackError) as raised:
            overture.check_duplicates_file(dups_path, expected)
        self.assertIn("not the one the plan names", str(raised.exception))

        # Missing file
        dups_path.unlink()
        with self.assertRaises(cut.PackError) as raised:
            overture.check_duplicates_file(dups_path, expected)
        self.assertIn("is missing", str(raised.exception))

    def test_read_plan_info_rejects_malformed_or_unsafe_entries(self):
        plan_dir = self.root / "bad-plan"
        plan_dir.mkdir()
        valid = {
            "release": "2026-12-16.0",
            "mirror": "aws",
            "parts": [{"id": "0", "bbox": [4.0, 42.0, 35.0, 48.0], "assets": {"aws": "https://x/0.parquet"}}],
            "duplicates": {"size": 10, "sha256": "a" * 64},
        }
        cases = [
            ("{bad json", "could not read"),
            ("[]", "not a JSON object"),
            (dict(valid, release=" 2026-12-16.0 "), "release"),
            (dict(valid, mirror="gcp"), "invalid mirror"),
            (dict(valid, parts=[]), "parts"),
            (dict(valid, parts=["local.parquet"]), "invalid part entry"),
            (dict(valid, parts=["https://x/0.parquet"]), "invalid part entry"),
            (dict(valid, parts=[valid["parts"][0], "https://x/1.parquet"]), "invalid part entry"),
            (dict(valid, parts=[{"id": "0", "bbox": ["x", 0, 1, 1], "assets": {"aws": "https://x/0.parquet"}}]),
             "invalid part bbox"),
            (dict(valid, parts=[{"id": "0", "bbox": [True, 0, 1, 1], "assets": {"aws": "https://x/0.parquet"}}]),
             "invalid part bbox"),
            (dict(valid, parts=[{"id": "0", "bbox": [float("nan"), 0, 1, 1], "assets": {"aws": "https://x/0.parquet"}}]),
             "invalid part bbox"),
            (dict(valid, parts=[{"id": "0", "bbox": [10.0, 0.0, 5.0, 1.0], "assets": {"aws": "https://x/0.parquet"}}]),
             "inverted part bbox"),
            (dict(valid, parts=[{"id": "0", "bbox": [4.0, 42.0, 35.0, 48.0], "assets": {"aws": "file:///etc/passwd"}}]),
             "invalid part assets"),
            (dict(valid, duplicates={"size": 10, "sha256": "Z" * 64}), "duplicates"),
            (dict(valid, duplicates={"size": True, "sha256": "a" * 64}), "duplicates"),
        ]
        for payload, expected in cases:
            (plan_dir / overture.PLAN_INFO_FILE).write_text(
                payload if isinstance(payload, str) else json.dumps(payload), encoding="utf-8",
            )
            with self.assertRaises(cut.PackError, msg=repr(payload)) as raised:
                overture.read_plan_info(plan_dir)
            self.assertIn(expected, str(raised.exception))

        with self.assertRaises(cut.PackError):
            overture.write_plan_info(
                plan_dir / overture.PLAN_INFO_FILE, "2026-12-16.0", ["local.parquet"], "aws",
                {"size": 10, "sha256": "a" * 64},
            )

        with mock.patch.object(sys, "argv", [
            "build_overture", "--write-duplicates", str(plan_dir / "dups.json"),
            "--plan-info", str(plan_dir / overture.PLAN_INFO_FILE), "--parquet", "local.parquet",
        ]):
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    build_overture.main()
        self.assertIn("--plan-info requires STAC discovery", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
