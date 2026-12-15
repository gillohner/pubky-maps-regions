"""The search file: how words, kinds, streets and addresses are made, and what the file holds.

The tests of `ExtractTest` read the made-up extract tests/fixtures/search/seldwyla.osm.pbf with
pyosmium and are skipped where it is not installed (CI installs the pinned one).
"""
import importlib.util
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import support
from regionpacks import cut, search

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "search"
EXTRACT = FIXTURES / "seldwyla.osm.pbf"
CONTRACT = json.loads((FIXTURES / "contract.json").read_text(encoding="utf-8"))
HAS_PYOSMIUM = importlib.util.find_spec("osmium") is not None


class WordsTest(unittest.TestCase):
    def test_text_is_compared_as_the_app_compares_it(self):
        for text, expected in CONTRACT["normalize"]:
            self.assertEqual(search.normalize(text), expected, repr(text))

    def test_the_contract_covers_every_folded_letter(self):
        folded = "".join(text for text, _ in CONTRACT["normalize"]).lower()
        missing = [letter for letter in search._FOLDS if letter not in folded]
        self.assertEqual(missing, [], "add a case with these letters to contract.json")

    def test_a_word_is_listed_once(self):
        self.assertEqual(search.words_of("Café Zürich, Zürich-Café"), ["cafe", "zurich"])
        self.assertEqual(search.words_of(" - "), [])

    def test_house_numbers(self):
        self.assertEqual(search.numbers_of("12"), ["12"])
        self.assertEqual(search.numbers_of("12 A"), ["12a"])
        self.assertEqual(search.numbers_of("3;5, 7 ;3"), ["3", "5", "7"])
        self.assertEqual(search.numbers_of("12-14"), ["12-14"])
        self.assertEqual(search.numbers_of(" ; "), [])
        self.assertEqual(search.numbers_of(None), [])
        self.assertEqual(len(search.numbers_of(",".join(map(str, range(40))))), 8)
        self.assertEqual(len(search.numbers_of("1" * 200)[0]), search.MAX_NUMBER)
        self.assertEqual(search.numbers_of("1\x022;3\x01;\x07"), ["12", "3"])

    def test_values_are_cleaned(self):
        self.assertEqual(search.clean("  Mo-Su\t16:00-24:00\n"), "Mo-Su 16:00-24:00")
        self.assertIsNone(search.clean(" \x00 "))
        self.assertIsNone(search.clean(None))
        self.assertEqual(search.clean("\u202eevil\u202c caf\u200be\ufeff"), "evil caf e")
        self.assertEqual(search.clean("\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645"),
                         "\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645", "a joiner inside a word stays")
        self.assertEqual(len(search.clean("x" * 5000)), search.MAX_TEXT)

    def test_other_names_give_only_words_the_name_lacks(self):
        tags = {"name": "Genève", "name:en": "Geneva", "name:de": "Genf", "alt_name": "Genève Ville;Geneve",
                "name:etymology": "x", "old_name": "Genava", "name:hi": "\u091c\u093f\u0928\u0947\u0935\u093e"}
        self.assertEqual(search.other_words(tags, "Genève", every_language=True), "geneva genf ville")
        self.assertEqual(search.other_words(tags, "Genève", every_language=False), "geneva ville")
        self.assertIsNone(search.other_words({"name": "Krone", "name:en": "Krone"}, "Krone", every_language=True))

    def test_other_names_beyond_the_limit_lose_whole_words_the_last_languages_first(self):
        tags = {"name": "Stadt", "name:en": "City of Zz"}
        tags.update({f"name:{a}{b}": f"{a}{b}stadt" * 4 for a in "abcdefgh" for b in "abcdefgh"})
        words = search.other_words(tags, "Stadt", every_language=True).split()
        self.assertLessEqual(len(" ".join(words)), search.MAX_TEXT)
        self.assertEqual(words, sorted(words))
        self.assertTrue({"city", "of", "zz"} <= set(words), "the names people use come before the languages")
        self.assertIn("aastadt" * 4, words)
        self.assertNotIn("hhstadt" * 4, words)
        self.assertTrue(all(len(word) in (2, 4, 28) for word in words), "no word is cut in two")


class LocalitiesTest(unittest.TestCase):
    def test_districts_and_towns_are_found_as_the_app_finds_them(self):
        labels = [tuple(label) for label in CONTRACT["localities"]["labels"]]
        localities = search.Localities(labels)
        for key, value, name, lat, lon, expected in CONTRACT["localities"]["places"]:
            self.assertEqual(localities.of(key, value, name, lat, lon), expected, (key, value, name, lat, lon))

    def test_the_contract_has_every_kind_of_label_and_both_answers(self):
        kinds = {label[1] for label in CONTRACT["localities"]["labels"]}
        self.assertEqual(kinds - {"locality"}, set(search.SETTLEMENT_REACH) | set(search.DISTRICT_REACH))
        answers = [place[5] for place in CONTRACT["localities"]["places"]]
        self.assertIn(None, answers)
        self.assertTrue(any(answer and ", " in answer for answer in answers))

    def test_a_town_alone(self):
        localities = search.Localities([("Seldwyla", "town", 47.0, 8.0)])
        self.assertEqual(localities.settlement_at(47.01, 8.0), "Seldwyla")
        self.assertIsNone(localities.settlement_at(47.2, 8.0))
        self.assertEqual(localities.at(47.01, 8.0), "Seldwyla")


class KindTest(unittest.TestCase):
    def test_the_first_tag_that_says_what_a_place_is(self):
        for tags, expected in (
            ({"amenity": "cafe"}, ("amenity", "cafe")),
            ({"building": "yes", "amenity": "restaurant"}, ("amenity", "restaurant")),
            ({"building": "yes"}, ("building", "yes")),
            ({"place": "town", "boundary": "administrative"}, ("place", "town")),
            ({"place": "country"}, None),
            ({"place": "state", "amenity": "townhall"}, ("amenity", "townhall")),
            ({"highway": "bus_stop", "public_transport": "platform"}, ("highway", "bus_stop")),
            ({"public_transport": "platform"}, ("public_transport", "platform")),
            ({"public_transport": "stop_position"}, None),
            ({"public_transport": "platform", "railway": "platform"}, None),
            ({"railway": "station", "public_transport": "station"}, ("railway", "station")),
            ({"railway": "rail"}, None),
            ({"natural": "peak"}, ("natural", "peak")),
            ({"natural": "tree"}, None),
            ({"waterway": "waterfall"}, ("waterway", "waterfall")),
            ({"waterway": "river"}, None),
            ({"shop": "no"}, None),
            ({"boundary": "administrative"}, None),
            ({"boundary": "national_park"}, ("boundary", "national_park")),
            ({"landuse": "cemetery"}, ("landuse", "cemetery")),
            ({"aeroway": "aerodrome", "landuse": "military"}, ("aeroway", "aerodrome")),
            ({"aeroway": "runway"}, None),
            ({"tourism": "hotel", "amenity": "restaurant"}, ("amenity", "restaurant")),
            ({"name": "only"}, None),
        ):
            self.assertEqual(search.kind_of(tags), expected, tags)

    def test_streets_and_waterways_are_lines(self):
        self.assertEqual(search.line_of({"highway": "residential"}), ("highway", "residential"))
        self.assertEqual(search.line_of({"highway": "footway", "waterway": "river"}), ("highway", "footway"))
        self.assertEqual(search.line_of({"waterway": "stream"}), ("waterway", "stream"))
        for tags in ({"highway": "bus_stop"}, {"highway": "construction"}, {"highway": "platform"},
                     {"waterway": "dam"}, {"railway": "rail"}, {"highway": "no"}, {}):
            self.assertIsNone(search.line_of(tags), tags)

    def test_only_the_tags_a_place_page_shows_are_details(self):
        tags = {"name": "x", "opening_hours": " Mo-Fr 08:00-12:00 ", "phone": "", "website": "https://x.example",
                "currency:XBT": "yes", "description": "long", "contact:instagram": "x"}
        self.assertEqual(search.details_of(tags), {"opening_hours": "Mo-Fr 08:00-12:00", "website": "https://x.example",
                                                   "currency:XBT": "yes"})
        self.assertEqual(len(search.DETAIL_KEYS), 15)

    def test_a_cell_is_a_hundredth_of_a_degree(self):
        cell = search.cell_of(470_012_000, 80_012_000)
        self.assertEqual(cell, (9000 + 4700) * 65536 + 18000 + 800)
        self.assertEqual(search.cell_of(470_099_999, 80_099_999), cell)
        self.assertEqual(search.cell_of(470_100_000, 80_012_000), cell + 65536)
        self.assertEqual(search.cell_of(470_012_000, 80_100_000), cell + 1)
        self.assertEqual(search.cell_of(-900_000_000, -1_800_000_000), 0)
        self.assertEqual(search.cell_of(-1, -1), 8999 * 65536 + 17999)


def canned() -> dict:
    """What `read_extract` gives for a region of one town, without reading a file."""
    def place(name, osm_type, osm_id, key, value, lat, lon, alt=None, address=None):
        return {"name": name, "alt": alt, "osm_type": osm_type, "osm_id": osm_id, "key": key, "value": value,
                "lat": lat, "lon": lon, "line": 0, "address": address}
    return {
        "data": "2026-12-01T21:20:59Z",
        "places": [
            place("Seldwyla", 0, 1, "place", "town", 470_000_000, 80_000_000, alt="seldwyl"),
            place("Café Stübli", 0, 10, "amenity", "cafe", 470_012_000, 80_012_000,
                  address=("Bahnhofstrasse", "12", "8999 Seldwyla")),
            place("Krone", 1, 100, "amenity", "restaurant", 470_020_000, 80_020_000),
        ],
        "lines": [],
        "addresses": [("Bahnhofstrasse", "12", 470_012_000, 80_012_000, 0, 10, "8999 Seldwyla", 1),
                      ("Bahnhofstrasse", "10", 470_011_000, 80_011_000, 0, 30, None, 0)],
        "details": [(10, 0, '{"opening_hours":"Mo-Fr 07:00-18:30"}')],
        "read": {"nodes": 4, "ways": 1, "relations": 0},
    }


def rows(path: Path, sql: str) -> list[tuple]:
    db = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)
    try:
        return db.execute(sql).fetchall()
    finally:
        db.close()


def houses(path: Path) -> list[tuple]:
    """Every address of a file: (street, number, latitude, longitude, element type, element id, postcode and town)."""
    areas = dict(rows(path, "SELECT id, name FROM area"))
    found = []
    for street, cell, packed in rows(path, "SELECT s.name, a.id % 8388608, a.houses FROM address a "
                                           "JOIN street s ON s.id = a.id / 8388608 ORDER BY a.id"):
        found += [(street, number, lat, lon, osm_type, osm_id, areas.get(area))
                  for number, lat, lon, osm_type, osm_id, area in search.unpack_houses(cell, packed)]
    return found


PLACES = ("SELECT p.name, p.osm_type, p.osm_id, k.tag_key, k.tag_value, l.name FROM place p JOIN kind k ON k.id = p.kind "
          "LEFT JOIN locality l ON l.id = p.locality ")


class FileTest(unittest.TestCase):
    """The file's format, written from canned data: needs no pyosmium."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "seldwyla.search.db"
        self.counts = search.write(self.path, "seldwyla", canned())

    def test_the_file_says_what_it_is(self):
        self.assertEqual(rows(self.path, "PRAGMA application_id"), [(search.APPLICATION_ID,)])
        self.assertEqual(rows(self.path, "PRAGMA user_version"), [(search.FORMAT,)])
        self.assertEqual(rows(self.path, "PRAGMA journal_mode")[0][0].lower(), "delete")
        self.assertEqual(rows(self.path, "PRAGMA page_size"), [(4096,)])
        meta = dict(rows(self.path, "SELECT key, value FROM meta"))
        self.assertEqual(meta, {
            "format": "1", "region": "seldwyla", "data": "2026-12-01T21:20:59Z", "tool": "pyosmium@4.4.0",
            "places": "3", "streets": "0", "addresses": "2", "details": "1", "words": "5",
            "west": "80000000", "east": "80020000", "south": "470000000", "north": "470020000"})
        self.assertEqual(self.counts, {"places": 3, "streets": 0, "addresses": 2, "details": 1, "words": 5})

    def test_its_tables_are_the_formats(self):
        tables = {name for (name,) in rows(self.path, "SELECT name FROM sqlite_schema WHERE type = 'table'")}
        self.assertEqual(tables - {"sqlite_stat1"}, {
            "meta", "kind", "locality", "street", "area", "place", "cell", "term", "prefix", "word", "place_word",
            "street_word", "address", "details"})

    def test_the_check_reads_its_facts(self):
        facts = search.check(self.path, "seldwyla")
        self.assertEqual({key: facts[key] for key in ("name", "kind", "data", "source", "places", "addresses", "details")}, {
            "name": "seldwyla.search.db", "kind": "search", "data": "2026-12-01T21:20:59Z",
            "source": {"schema": "pubky-maps-search@1", "tool": "pyosmium@4.4.0"},
            "places": 3, "addresses": 2, "details": 1})
        self.assertEqual(facts["size"], self.path.stat().st_size)
        self.assertRegex(facts["sha256"], "^[0-9a-f]{64}$")

    def test_a_file_an_app_could_not_read_is_refused(self):
        def broken(statement: str, expected: str, region: str = "seldwyla") -> None:
            copy = self.path.with_name("copy.search.db")
            copy.write_bytes(self.path.read_bytes())
            db = sqlite3.connect(copy)
            db.execute(statement)
            db.commit()
            db.close()
            with self.assertRaises(cut.PackError, msg=statement) as raised:
                search.check(copy, region)
            self.assertIn(expected, str(raised.exception))

        broken("PRAGMA application_id = 7", "not a search file")
        broken("PRAGMA user_version = 2", "format 1")
        broken("UPDATE meta SET value = '2' WHERE key = 'format'", "format '2'")
        broken("DELETE FROM meta WHERE key = 'data'", "how old")
        broken("DELETE FROM address", "names 2 addresses and holds 0")
        broken("UPDATE meta SET value = '0' WHERE key = 'places'", "names 0 places and holds 3")
        broken("PRAGMA user_version = 1", "of 'seldwyla', not of unterwil", region="unterwil")
        broken("DROP TABLE details", "not a search file")
        broken("UPDATE address SET houses = x'05'", "not a search file")
        broken("PRAGMA journal_mode = WAL", "write-ahead")

    def test_a_file_that_is_no_database_or_too_large_is_refused(self):
        other = self.path.with_name("text.search.db")
        other.write_bytes(b"not a database" * 100)
        with self.assertRaises(cut.PackError):
            search.check(other)
        other.write_bytes(b"")
        with self.assertRaises(cut.PackError):
            search.check(other)
        with mock.patch.object(search, "MAX_FILE_BYTES", self.path.stat().st_size):
            with self.assertRaises(cut.PackError) as raised:
                search.check(self.path)
        self.assertIn("a release file must be under", str(raised.exception))
        with mock.patch.object(search, "MAX_FILE_BYTES", self.path.stat().st_size + 1):
            self.assertEqual(search.check(self.path)["places"], 3)

    def test_a_file_in_a_folder_with_an_odd_name_is_checked_all_the_same(self):
        for name in ("run#2", "what?", "100%41 done"):
            folder = self.path.parent / name
            folder.mkdir()
            copy = folder / "seldwyla.search.db"
            copy.write_bytes(self.path.read_bytes())
            self.assertEqual(search.check(copy, "seldwyla")["places"], 3, name)
            self.assertEqual(sorted(p.name for p in folder.iterdir()), ["seldwyla.search.db"], name)

    def test_a_region_without_a_place_gets_no_file(self):
        empty = dict(canned(), places=[], addresses=[], details=[])
        search.write(self.path, "seldwyla", empty)
        with self.assertRaises(cut.PackError) as raised:
            search.check(self.path, "seldwyla")
        self.assertIn("no place", str(raised.exception))

    def test_a_house_only_a_named_place_gives_has_no_element(self):
        read = canned()
        read["addresses"] = [("Bahnhofstrasse", "12", 470_012_000, 80_012_000, 0, 10, "8999 Seldwyla", 1),
                             ("Bahnhofstrasse", "10", 470_011_000, 80_011_000, 1, 30, None, 0)]
        search.write(self.path, "seldwyla", read)
        self.assertEqual([(number, osm_type, osm_id) for _, number, _, _, osm_type, osm_id, _ in houses(self.path)],
                         [("10", 1, 30), ("12", 0, 0)])

    def test_a_plain_address_wins_over_a_named_place_at_the_same_spot(self):
        read = canned()
        read["addresses"].append(("Bahnhofstrasse", "12", 470_012_100, 80_012_100, 1, 500, None, 0))
        read["addresses"].append(("Bahnhofstrasse", "12", 470_012_200, 80_012_200, 1, 400, "8999 Seldwyla", 0))
        search.write(self.path, "seldwyla", read)
        self.assertEqual([(number, osm_type, osm_id, area) for _, number, _, _, osm_type, osm_id, area in houses(self.path)],
                         [("10", 0, 30, None), ("12", 1, 400, "8999 Seldwyla")])

    def test_two_elements_of_one_address_are_one_house_wherever_the_grid_puts_them(self):
        read = canned()
        # A building and its entrance 1 cm apart, either side of a multiple of 5,000 units; then the
        # same number 80 m further north, another house of that street and number.
        read["addresses"] = [("Kirchgasse", "5", 470_024_999, 80_025_000, 1, 130, None, 0),
                             ("Kirchgasse", "5", 470_025_000, 80_025_000, 0, 32, None, 0),
                             ("Kirchgasse", "5", 470_025_000, 80_029_999, 0, 33, None, 0),
                             ("Kirchgasse", "5", 470_032_200, 80_025_000, 0, 34, None, 0),
                             ("Kirchgasse", "6", 470_025_000, 80_025_000, 0, 35, None, 0),
                             ("Am Bach", "5", 470_025_000, 80_025_000, 0, 36, None, 0)]
        search.write(self.path, "seldwyla", read)
        self.assertEqual([(street, number, osm_id) for street, number, _, _, _, osm_id, _ in houses(self.path)],
                         [("Am Bach", "5", 36), ("Kirchgasse", "5", 32), ("Kirchgasse", "5", 34), ("Kirchgasse", "6", 35)])

    def test_east_and_west_count_as_far_as_they_are_at_the_houses_latitude(self):
        # 6,000 units of longitude are 46 m at 47 degrees north (one house) and 67 m at the equator (two).
        for lat, expected in ((470_000_000, 1), (0, 2)):
            read = canned()
            read["addresses"] = [("Kirchgasse", "5", lat, 80_000_000, 0, 1, None, 0),
                                 ("Kirchgasse", "5", lat, 80_006_000, 0, 2, None, 0)]
            search.write(self.path, "seldwyla", read)
            self.assertEqual(len(houses(self.path)), expected, lat)

    def test_a_streets_houses_are_packed_by_the_part_of_the_map_they_are_in(self):
        read = canned()
        read["addresses"] = [("Bahnhofstrasse", "1", 470_012_000, 80_012_000, 0, 1, None, 0),
                             ("Bahnhofstrasse", "3", 470_999_999, 80_999_999, 1, 3, None, 0),
                             ("Bahnhofstrasse", "2", 471_000_000, 80_012_000, 0, 2, None, 0),
                             ("Am Bach", "2", 470_012_000, 81_000_000, 0, 4, None, 0)]
        search.write(self.path, "seldwyla", read)
        found = rows(self.path, "SELECT s.name, a.id % 8388608 FROM address a JOIN street s ON s.id = a.id / 8388608 "
                                "ORDER BY a.id")
        cell = (900 + 470) * 4096 + 1800 + 80
        self.assertEqual(found, [("Am Bach", cell + 1), ("Bahnhofstrasse", cell), ("Bahnhofstrasse", cell + 4096)])
        self.assertEqual([house[1] for house in houses(self.path)], ["2", "1", "3", "2"])
        self.assertEqual(dict(rows(self.path, "SELECT key, value FROM meta"))["addresses"], "4")

    def test_houses_pack_and_unpack(self):
        for lat, lon in ((470_012_000, 80_012_000), (-337_000_001, -703_999_999), (0, 0), (-1, -1),
                         (899_999_999, 1_799_999_999), (-900_000_000, -1_800_000_000)):
            cell = search.address_cell_of(lat, lon)
            packed = [("12a", lat, lon, 1, 123_456_789_012, 7), ("№ 5", lat, lon, 0, 1, 0), ("1", lat, lon, 2, 2 ** 40, 300),
                      ("2", lat, lon, 0, 0, 0)]
            self.assertEqual(search.unpack_houses(cell, search.pack_houses(packed)), packed, (lat, lon))
        self.assertEqual(search.pack_houses([("7", 470_000_005, 80_000_300, 1, 5, 0)]), bytes([1, 0x37, 5, 0xAC, 0x02, 21, 0]))
        self.assertEqual(search.pack_houses([]), b"")
        self.assertEqual(search.address_cell_of(470_012_000, 80_012_000), (900 + 470) * 4096 + 1800 + 80)
        self.assertLess(search.address_cell_of(899_999_999, 1_799_999_999), search.ADDRESS_STREET)

    def test_the_same_data_gives_the_same_bytes(self):
        first = self.path.read_bytes()
        search.write(self.path, "seldwyla", canned())
        self.assertEqual(self.path.read_bytes(), first)


@unittest.skipUnless(HAS_PYOSMIUM, "pyosmium is not installed")
class ExtractTest(unittest.TestCase):
    """The made-up extract, read with pyosmium."""

    @classmethod
    def setUpClass(cls):
        cls.folder = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.folder.cleanup)
        cls.facts = search.build(EXTRACT, "seldwyla", Path(cls.folder.name))
        cls.path = Path(cls.folder.name) / "seldwyla.search.db"

    def rows(self, sql: str) -> list[tuple]:
        return rows(self.path, sql)

    def test_the_committed_extract_is_what_its_script_writes(self):
        sys.path.insert(0, str(FIXTURES))
        try:
            import make_fixture
        finally:
            sys.path.remove(str(FIXTURES))
        again = Path(self.folder.name) / "again.osm.pbf"
        make_fixture.write(again)

        def plain(read: dict) -> dict:
            lines = sorted((line.key, line.value, line.name, line.way, list(line.points)) for line in read["lines"])
            return dict(read, lines=lines, places=sorted(read["places"], key=lambda p: (p["osm_type"], p["osm_id"])),
                        addresses=sorted(read["addresses"]), details=sorted(read["details"]))

        made, committed = search.read_extract(again), search.read_extract(EXTRACT)
        try:
            self.assertEqual(plain(made), plain(committed),
                             "run tests/fixtures/search/make_fixture.py and commit seldwyla.osm.pbf")
        finally:
            made["addresses"].close()
            committed["addresses"].close()
        self.assertLess(EXTRACT.stat().st_size, 20_000)

    def test_the_facts_name_the_file_and_its_data(self):
        self.assertEqual({key: self.facts[key] for key in ("name", "kind", "data", "source", "places", "streets",
                                                           "addresses", "details")}, {
            "name": "seldwyla.search.db", "kind": "search", "data": "2026-12-01T21:20:59Z",
            "source": {"schema": "pubky-maps-search@1", "tool": "pyosmium@4.4.0"},
            "places": 25, "streets": 7, "addresses": 11, "details": 7})
        self.assertEqual(search.file_name("us/california"), "us-california.search.db")

    def test_named_places_with_their_kind_element_and_locality(self):
        found = self.rows(PLACES + "WHERE k.line = 0 ORDER BY p.osm_type, p.osm_id")
        self.assertEqual(found, [
            ("Seldwyla", 0, 1, "place", "town", None),
            ("Oberdorf", 0, 2, "place", "suburb", "Seldwyla"),
            ("Altstadt", 0, 3, "place", "quarter", "Seldwyla"),
            ("Unterwil", 0, 4, "place", "village", None),
            ("Hinterwil", 0, 5, "place", "hamlet", "Unterwil"),
            ("Im Moos", 0, 7, "place", "locality", None),
            ("Café Zürcher Stübli", 0, 10, "amenity", "cafe", "Altstadt, Seldwyla"),
            ("Bäckerei Weiß", 0, 13, "shop", "bakery", "Altstadt, Seldwyla"),
            ("Seldwyla Bahnhof", 0, 14, "tourism", "information", "Altstadt, Seldwyla"),
            ("Seldwyla, Bahnhof", 0, 15, "highway", "bus_stop", "Altstadt, Seldwyla"),
            ("Seldwyla", 0, 17, "railway", "station", "Altstadt, Seldwyla"),
            ("Seldwyler Horn", 0, 18, "natural", "peak", None),
            ("Café Zürcher Stübli", 0, 19, "amenity", "cafe", "Hinterwil, Unterwil"),
            ("Dorfladen \U0001F6D2 Seldwyla", 0, 20, "shop", "supermarket", "Altstadt, Seldwyla"),
            ("Zum Löwen", 0, 21, "amenity", "pub", "Altstadt, Seldwyla"),
            ("Gasthaus Krone", 1, 100, "amenity", "restaurant", "Altstadt, Seldwyla"),
            ("Seldwylersee", 1, 103, "natural", "water", "Oberdorf, Seldwyla"),
            ("Museum Seldwyla", 2, 200, "tourism", "museum", "Oberdorf, Seldwyla"),
        ])

    def test_what_is_no_place_is_left_out(self):
        names = {name for (name,) in self.rows("SELECT name FROM place")}
        for absent in ("Helvetia", "Bezirk Seldwyla", "Nur ein Name", "Neue Strasse", "Seldwylabahn"):
            self.assertNotIn(absent, names)
        self.assertEqual(self.rows("SELECT COUNT(*) FROM place WHERE osm_type = 0 AND osm_id IN (11, 16)"), [(0,)])
        self.assertEqual(self.rows("SELECT osm_type, osm_id FROM place p JOIN kind k ON k.id = p.kind "
                                   "WHERE k.tag_key = 'place' AND k.tag_value = 'town'"), [(0, 1)],
                         "the boundary relation tagged as the town is not a second town")

    def test_a_place_is_at_its_node_or_the_middle_of_its_outline(self):
        points = dict((osm_id, (lat, lon)) for osm_id, lat, lon in self.rows(
            "SELECT osm_id, lat, lon FROM place WHERE osm_id IN (10, 100, 200, 103)"))
        self.assertEqual(points[10], (470_012_000, 80_012_000))
        self.assertEqual(points[100], (470_020_000, 80_020_000))
        self.assertEqual(points[200], (470_040_000, 80_040_000), "the middle of the outer ring")
        self.assertEqual(points[103], (470_200_000, 80_200_000))

    def test_a_street_is_one_place_per_town_at_a_node_of_it(self):
        streets = self.rows("SELECT p.name, p.osm_id, k.tag_key, k.tag_value, l.name, p.lat, p.lon FROM place p "
                            "JOIN kind k ON k.id = p.kind LEFT JOIN locality l ON l.id = p.locality "
                            "WHERE k.line = 1 ORDER BY p.name, p.lon")
        self.assertEqual(streets, [
            ("Bahnhofstrasse", 111, "highway", "tertiary", "Altstadt, Seldwyla", 470_010_000, 80_010_000),
            ("Bahnhofstrasse", 113, "highway", "residential", "Hinterwil, Unterwil", 470_000_000, 80_790_000),
            ("Hauptstrasse", 114, "highway", "primary", "Altstadt, Seldwyla", 469_990_000, 80_000_000),
            ("Hauptstrasse", 116, "highway", "primary", "Hinterwil, Unterwil", 469_990_000, 80_800_000),
            ("Uferweg", 117, "highway", "footway", "Oberdorf, Seldwyla", 470_100_000, 79_900_000),
            ("Uferweg", 118, "highway", "footway", "Oberdorf, Seldwyla", 470_100_000, 80_150_000),
            ("Wyl", 120, "waterway", "river", "Oberdorf, Seldwyla", 470_070_000, 80_000_000),
        ])
        self.assertEqual(self.rows("SELECT DISTINCT osm_type FROM place p JOIN kind k ON k.id = p.kind WHERE k.line = 1"),
                         [(search.WAY,)])

    def test_other_names_are_words_to_find_a_place_by(self):
        alt = dict(self.rows("SELECT osm_id, alt FROM place WHERE alt IS NOT NULL"))
        self.assertEqual(alt, {1: "seldvile seldwyl town", 21: "lion the"})
        lion = self.rows("SELECT p.name FROM term t JOIN word w ON w.term = t.id JOIN place p ON p.id = w.place "
                         "WHERE t.word = 'lion'")
        self.assertEqual(lion, [("Zum Löwen",)])

    def test_a_places_own_address(self):
        found = self.rows("SELECT p.osm_id, s.name, p.number, a.name FROM place p JOIN street s ON s.id = p.street "
                          "LEFT JOIN area a ON a.id = p.area ORDER BY 1")
        self.assertEqual(found, [(10, "Bahnhofstrasse", "12", "8999 Seldwyla"), (100, "Kirchgasse", "3", None)])

    def test_addresses_by_street_and_number(self):
        self.assertEqual(sorted(houses(self.path), key=lambda house: (house[0], house[1], house[2])), [
            ("Bahnhofstrasse", "10", 470_011_000, 80_011_000, 0, 30, "8999 Seldwyla"),
            ("Bahnhofstrasse", "12", 470_002_000, 80_802_000, 0, 34, "8998 Unterwil"),
            ("Bahnhofstrasse", "12", 470_012_000, 80_012_000, 0, 0, "8999 Seldwyla"),
            ("Bahnhofstrasse", "12a", 470_011_100, 80_011_100, 0, 31, "8999 Seldwyla"),
            ("Hinterwil", "2", 470_051_000, 80_851_000, 0, 35, None),
            ("Kirchgasse", "11.1", 470_029_000, 80_029_000, 0, 38, None),
            ("Kirchgasse", "3", 470_020_000, 80_020_000, 0, 0, None),
            ("Kirchgasse", "4-6", 470_031_000, 80_031_000, 0, 39, None),
            ("Kirchgasse", "5", 470_025_000, 80_025_000, 1, 130, "8999 Seldwyla"),
            ("Kirchgasse", "7", 470_026_000, 80_026_000, 0, 33, "Seldwyla"),
            ("Kirchgasse", "9", 470_026_000, 80_026_000, 0, 33, "Seldwyla"),
        ])
        self.assertEqual(self.rows("SELECT COUNT(*) FROM address"), [(3,)], "a street's houses in one part of the map are one row")
        # The café's and the restaurant's addresses are houses without an element: the element is the place.
        self.assertEqual(self.rows("SELECT osm_id FROM place WHERE number IN ('12', '3') ORDER BY 1"), [(10,), (100,)])

    def test_a_streets_words_find_its_addresses(self):
        found = self.rows("SELECT DISTINCT s.name FROM term t JOIN street_word w ON w.term = t.id "
                          "JOIN street s ON s.id = w.street WHERE t.word >= 'bahn' AND t.word < 'baho'")
        self.assertEqual(found, [("Bahnhofstrasse",)])
        self.assertEqual(self.rows("SELECT streets FROM term WHERE word = 'kirchgasse'"), [(1,)])

    def test_details_of_named_elements(self):
        details = {(osm_type, osm_id): json.loads(facts) for osm_id, osm_type, facts in
                   self.rows("SELECT osm_id, osm_type, facts FROM details")}
        self.assertEqual(sorted(details), [(0, 10), (0, 12), (0, 13), (0, 17), (0, 21), (1, 100), (2, 200)])
        self.assertEqual(details[(0, 10)], {
            "opening_hours": "Mo-Fr 07:00-18:30; Sa 08:00-16:00", "phone": "+41 44 000 00 01",
            "website": "https://stuebli.example", "wheelchair": "yes", "cuisine": "coffee_shop;cake", "level": "0",
            "payment:lightning": "yes"})
        self.assertEqual(details[(1, 100)]["contact:phone"], "+41 44 000 00 02")
        self.assertEqual(details[(2, 200)], {"website": "https://museum.example", "email": "info@museum.example",
                                             "wheelchair": "yes"})
        self.assertEqual(details[(0, 21)], {"opening_hours": "Mo-Su 16:00-24:00"})
        self.assertEqual(details[(0, 12)], {"website": "https://name.example"}, "a named element that is no place")

    def test_a_named_relation_that_is_no_area_keeps_its_details(self):
        import osmium

        with tempfile.TemporaryDirectory() as folder:
            extract = Path(folder) / "site.osm.pbf"
            header = osmium.io.Header()
            header.set("osmosis_replication_timestamp", "2026-12-01T21:20:59Z")
            writer = osmium.SimpleWriter(str(extract), header=header)
            try:
                writer.add_node(osmium.osm.mutable.Node(id=1, location=(8.0, 47.0), version=1,
                                                         tags={"name": "Campus Nord", "amenity": "university"}))
                writer.add_relation(osmium.osm.mutable.Relation(
                    id=300, members=[("n", 1, "label")], version=1,
                    tags={"type": "site", "name": "Campus", "website": "https://campus.example",
                          "opening_hours": "Mo-Fr 08:00-18:00"}))
                writer.add_relation(osmium.osm.mutable.Relation(
                    id=301, members=[("n", 1, "stop")], version=1, tags={"type": "public_transport", "name": "Campus"}))
                writer.add_relation(osmium.osm.mutable.Relation(
                    id=302, members=[("n", 1, "")], version=1, tags={"type": "site", "website": "https://unnamed.example"}))
            finally:
                writer.close()
            search.build(extract, "site", Path(folder))
            found = rows(Path(folder) / "site.search.db", "SELECT osm_id, osm_type, facts FROM details")
            self.assertEqual([(osm_id, osm_type) for osm_id, osm_type, _ in found], [(300, 2)])
            self.assertEqual(json.loads(found[0][2]),
                             {"opening_hours": "Mo-Fr 08:00-18:00", "website": "https://campus.example"})
            # Without a point it is no place: only its page, opened from elsewhere, has the details.
            self.assertEqual(rows(Path(folder) / "site.search.db", "SELECT name FROM place"), [("Campus Nord",)])

    def test_a_damaged_extract_is_a_failed_pack_and_leaves_no_file(self):
        with tempfile.TemporaryDirectory() as folder:
            damaged = Path(folder) / "cut.osm.pbf"
            whole = EXTRACT.read_bytes()
            damaged.write_bytes(whole[:len(whole) * 2 // 3])
            out = Path(folder) / "out"
            out.mkdir()
            with self.assertRaises(cut.PackError) as raised:
                search.build(damaged, "cut", out)
            self.assertIn("cut.search.db could not be built", str(raised.exception))
            self.assertEqual(list(out.iterdir()), [])

    def test_places_are_numbered_in_the_order_of_the_grid(self):
        places = self.rows("SELECT id, lat, lon FROM place ORDER BY id")
        self.assertEqual([place[0] for place in places], list(range(1, len(places) + 1)))
        cells = [search.cell_of(lat, lon) for _, lat, lon in places]
        self.assertEqual(cells, sorted(cells))
        listed = self.rows("SELECT id, first, places FROM cell ORDER BY id")
        self.assertEqual(sum(count for _, _, count in listed), len(places))
        for cell, first, count in listed:
            self.assertEqual(cells[first - 1:first - 1 + count], [cell] * count)
            self.assertNotIn(cell, cells[:first - 1])

    def test_words_are_numbered_in_their_order_and_counted(self):
        terms = self.rows("SELECT word, id, places, streets FROM term ORDER BY word")
        self.assertEqual([number for _, number, _, _ in terms], list(range(1, len(terms) + 1)))
        self.assertEqual([word for word, _, _, _ in terms], sorted(word for word, _, _, _ in terms))
        counted = dict(self.rows("SELECT term, COUNT(*) FROM word GROUP BY term"))
        streets = dict(self.rows("SELECT term, COUNT(*) FROM street_word GROUP BY term"))
        for word, number, places, in_streets in terms:
            self.assertEqual(places, counted.get(number, 0), word)
            self.assertEqual(in_streets, streets.get(number, 0), word)
        by_word = {word: (places, in_streets) for word, _, places, in_streets in terms}
        self.assertEqual(by_word["seldwyla"], (6, 0))
        self.assertEqual(by_word["bahnhofstrasse"], (2, 1))
        self.assertEqual(by_word["kirchgasse"], (0, 1))
        self.assertEqual(by_word["weiss"], (1, 0))
        self.assertNotIn("\U0001F6D2", by_word)

    def test_every_word_of_a_place_is_listed_both_ways(self):
        forward = sorted(self.rows("SELECT term, place FROM word"))
        self.assertEqual(sorted(self.rows("SELECT term, place FROM place_word")), forward)
        names = dict(self.rows("SELECT id, name FROM place"))
        alts = dict(self.rows("SELECT id, alt FROM place"))
        words = {number: word for word, number in self.rows("SELECT word, id FROM term")}
        for place, name in names.items():
            expected = set(search.words_of(name)) | set((alts[place] or "").split())
            self.assertEqual({words[term] for term, of in forward if of == place}, expected, name)

    def test_short_prefixes_are_counted(self):
        prefixes = dict(self.rows("SELECT prefix, places FROM prefix"))
        self.assertEqual(max(map(len, prefixes)), 3)
        for prefix in ("s", "se", "sel", "b", "ba", "bah", "z", "im"):
            counted = self.rows(f"SELECT COUNT(*) FROM word w JOIN term t ON t.id = w.term "
                                f"WHERE substr(t.word, 1, {len(prefix)}) = '{prefix}'")[0][0]
            self.assertEqual(prefixes[prefix], counted, prefix)
        self.assertNotIn("ki", prefixes, "a word only streets of addresses have")

    def test_kinds_are_counted(self):
        kinds = {(key, value, line): places for key, value, line, places in
                 self.rows("SELECT tag_key, tag_value, line, places FROM kind")}
        self.assertEqual(kinds[("amenity", "cafe", 0)], 2)
        self.assertEqual(kinds[("highway", "primary", 1)], 2)
        self.assertEqual(kinds[("highway", "bus_stop", 0)], 1)
        self.assertEqual(sum(kinds.values()), 25)

    def test_the_file_is_whole_and_the_same_every_time(self):
        self.assertEqual(self.rows("PRAGMA integrity_check"), [("ok",)])
        again = search.build(EXTRACT, "seldwyla", Path(self.folder.name) / "again")
        self.assertEqual(again["sha256"], self.facts["sha256"])
        self.assertLess(self.facts["size"], 200_000)

    def test_a_kinds_value_and_a_house_number_are_cleaned(self):
        import osmium

        odd = Path(self.folder.name) / "odd.osm.pbf"
        header = osmium.io.Header()
        header.set("osmosis_replication_timestamp", "2026-12-01T21:20:59Z")
        writer = osmium.SimpleWriter(str(odd), header=header)
        node = osmium.osm.mutable.Node
        writer.add_node(node(id=1, location=(8.0, 47.0), tags={"name": "Odd", "amenity": "ca\x02fe\n\x07"}))
        writer.add_node(node(id=2, location=(8.0, 47.001), tags={"name": "Nothing", "amenity": "\x02\x07"}))
        writer.add_node(node(id=3, location=(8.0, 47.002), tags={"addr:street": "Am Bach", "addr:housenumber": "1\x022;3\x01"}))
        writer.close()
        search.build(odd, "odd", Path(self.folder.name) / "odd")
        path = Path(self.folder.name) / "odd" / "odd.search.db"
        self.assertEqual(rows(path, "SELECT tag_key, tag_value FROM kind"), [("amenity", "ca fe")])
        self.assertEqual(rows(path, "SELECT name FROM place"), [("Odd",)])
        self.assertEqual([house[1] for house in houses(path)], ["12", "3"])

    def test_an_extract_that_is_cut_short_fails_as_a_pack_does(self):
        cut_short = Path(self.folder.name) / "short.osm.pbf"
        cut_short.write_bytes(EXTRACT.read_bytes()[:-200])
        with self.assertRaises(cut.PackError):
            search.build(cut_short, "short", Path(self.folder.name) / "short")
        self.assertFalse((Path(self.folder.name) / "short" / "short.search.db").exists())

    def test_an_extract_without_a_data_time_is_refused(self):
        import osmium

        plain = Path(self.folder.name) / "plain.osm.pbf"
        writer = osmium.SimpleWriter(str(plain))
        writer.add_node(osmium.osm.mutable.Node(id=1, location=(8.0, 47.0), tags={"name": "x", "place": "town"}))
        writer.close()
        with self.assertRaises(cut.PackError) as raised:
            search.build(plain, "plain", Path(self.folder.name) / "plain")
        self.assertIn("how old", str(raised.exception))
        self.assertFalse((Path(self.folder.name) / "plain" / "plain.search.db").exists())


class WithoutPyosmiumTest(unittest.TestCase):
    def test_a_build_without_pyosmium_says_what_to_install(self):
        with mock.patch.dict(sys.modules, {"osmium": None}):
            with self.assertRaises(cut.PackError) as raised:
                search.read_extract(EXTRACT)
        self.assertIn("requirements-search.txt", str(raised.exception))

    def test_another_pyosmium_than_the_pinned_one_is_refused(self):
        import types

        other = types.ModuleType("osmium.version")
        other.pyosmium_release = "4.3.0"
        with mock.patch.dict(sys.modules, {"osmium": types.ModuleType("osmium"), "osmium.version": other}):
            with self.assertRaises(cut.PackError) as raised:
                search.read_extract(EXTRACT)
        self.assertIn("built with pyosmium 4.4.0, and this is pyosmium 4.3.0", str(raised.exception))

    def test_any_failure_of_a_build_is_a_failed_pack_and_leaves_no_file(self):
        import sqlite3

        with tempfile.TemporaryDirectory() as folder:
            for error in (RuntimeError("PBF error: unexpected EOF"), sqlite3.OperationalError("database or disk is full"),
                          UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")):
                def failing(path, region_id, read, error=error):
                    Path(path).write_bytes(b"half")
                    raise error

                with mock.patch.object(search, "read_extract", return_value={"addresses": search.Spool(8)}), \
                        mock.patch.object(search, "write", failing):
                    with self.assertRaises(cut.PackError) as raised:
                        search.build(EXTRACT, "seldwyla", Path(folder))
                self.assertIn(f"seldwyla.search.db could not be built: {type(error).__name__}", str(raised.exception))
                self.assertEqual(list(Path(folder).iterdir()), [])

    def test_a_failed_check_is_passed_on_as_it_is(self):
        with tempfile.TemporaryDirectory() as folder:
            empty = dict(canned(), places=[], addresses=[], details=[])
            empty["addresses"] = search.Spool(8)
            with mock.patch.object(search, "read_extract", return_value=empty):
                with self.assertRaises(cut.PackError) as raised:
                    search.build(EXTRACT, "seldwyla", Path(folder))
            self.assertEqual(str(raised.exception), "seldwyla.search.db holds no place")
            self.assertEqual(list(Path(folder).iterdir()), [])


if __name__ == "__main__":
    unittest.main()
