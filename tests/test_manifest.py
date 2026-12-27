import copy
import json
import unittest

import support
from regionpacks import geofabrik, manifest


class BuildTest(unittest.TestCase):
    def test_the_manifest_has_the_documented_shape(self):
        built = support.built_manifest()
        self.assertEqual(list(built), ["format", "type", "built", "sources", "boundaries", "world", "regions"])
        self.assertEqual((built["format"], built["type"]), (1, "pubky-maps-regions"))
        self.assertEqual(built["sources"], {
            "tiles": {"schema": "openmaptiles@3.16.0", "tool": "planetiler@0.11.2", "inputs": support.INPUTS},
            "boundaries": {"release": "2026-12-13"},
        })
        self.assertEqual(built["boundaries"], {
            "url": "https://github.com/someone/regions/releases/download/2026-12-13-europe/boundaries-europe.geojson.gz",
            "size": 300, "sha256": "ab" * 32})
        self.assertEqual(built["world"]["maxzoom"], 6)
        self.assertEqual(list(built["world"]["files"]), ["tiles", "landcover"])
        self.assertEqual(built["world"]["sources"], {
            "tiles": {"schema": "shortbread@1.1", "tool": "versatiles@5.17.1", "release": "2026-10-27",
                      "data": "2026-10-19T00:00:04Z"},
            "landcover": {"schema": "versatiles/landcover@1.0", "tool": "versatiles@5.17.1", "release": "2026-11-02"},
        })
        self.assertEqual([r["id"] for r in built["regions"]],
                         ["europe", "germany", "bayern", "berlin", "liechtenstein", "switzerland"])

    def test_a_planetiler_region_has_its_tiles_data_date_and_extract(self):
        regions = {r["id"]: r for r in support.built_manifest()["regions"]}
        self.assertEqual(regions["europe"], {"id": "europe", "name": "Europe", "parent": None, "bbox": [-10, 35, 30, 60]})
        self.assertNotIn("files", regions["germany"])
        swiss = regions["switzerland"]
        self.assertEqual(list(swiss), ["id", "name", "parent", "bbox", "data", "extract", "files"])
        self.assertEqual((swiss["parent"], swiss["bbox"]), ("europe", [6, 45.8, 10.5, 47.8]))
        self.assertEqual(swiss["data"], "2026-12-12T21:21:21Z")
        self.assertEqual(swiss["extract"], support.extract_facts("switzerland"))
        self.assertEqual(list(swiss["files"]), ["tiles"])
        self.assertEqual(swiss["files"]["tiles"]["url"],
                         "https://github.com/someone/regions/releases/download/2026-12-13-europe/switzerland.openmaptiles.pmtiles")
        self.assertEqual(set(swiss["files"]["tiles"]), {"url", "size", "sha256"})

    def test_a_versatiles_build_has_map_and_land_cover_and_no_extract(self):
        built = support.built_manifest(builder="versatiles")
        self.assertEqual(built["sources"], {
            "tiles": {"schema": "shortbread@1.1", "tool": "versatiles@5.17.1", "release": "2026-10-27"},
            "landcover": {"schema": "versatiles/landcover@1.0", "tool": "versatiles@5.17.1", "release": "2026-11-02"},
            "boundaries": {"release": "2026-12-13"},
        })
        swiss = next(r for r in built["regions"] if r["id"] == "switzerland")
        self.assertEqual(list(swiss["files"]), ["landcover", "tiles"])
        self.assertEqual(swiss["data"], "2026-10-19T00:00:04Z")
        self.assertNotIn("extract", swiss)
        self.assertEqual(manifest.validate(built), [])

    def test_the_signed_document_is_one_line_and_reads_back(self):
        built = support.built_manifest()
        document = manifest.serialize(built)
        self.assertNotIn("\n", document)
        self.assertNotIn(": ", document)
        self.assertEqual(manifest.parse(document), built)
        index = support.small_index()
        index["features"][1]["properties"]["name"] = "Schweiz/Suisse/Svizzera · Zürich"
        listed, packs = geofabrik.Index(index).selection("europe", ["switzerland"])
        self.assertIn("Zürich", manifest.serialize({"regions": [{"name": listed[1].name}]}))

    def build(self, region_facts, world=None, listed=None, extracts=None):
        if listed is None:
            listed, _ = geofabrik.Index(support.small_index()).selection("europe", ["switzerland"])
        edges = {"name": "boundaries-europe.geojson.gz", "size": 300, "sha256": "ab" * 32}
        return manifest.build(listed, region_facts, support.world_packs() if world is None else world, 6, edges,
                              "2026-12-13", "2026-12-13T04:10:00Z",
                              lambda name: manifest.release_url(support.REPO, support.TAG, name), extracts=extracts)

    def test_a_planned_region_without_a_pack_or_an_unplanned_pack_is_refused(self):
        listed, _ = geofabrik.Index(support.small_index()).selection("europe", ["switzerland", "liechtenstein"])
        half = {"switzerland": support.region_packs("switzerland", builder="versatiles"),
                "liechtenstein": {"osm-vector": support.region_packs("liechtenstein", builder="versatiles")["osm-vector"]}}
        with self.assertRaises(manifest.ManifestError) as raised:
            self.build(half, listed=listed)
        self.assertIn("liechtenstein has no landcover-vector pack", str(raised.exception))
        with self.assertRaises(manifest.ManifestError) as raised:
            self.build({"switzerland": support.region_packs("switzerland"), "bayern": support.region_packs("bayern")})
        self.assertIn("bayern", str(raised.exception))
        with self.assertRaises(manifest.ManifestError) as raised:
            self.build({})
        self.assertIn("not valid", str(raised.exception))

    def test_a_region_without_its_extract_or_its_data_date_is_refused(self):
        with self.assertRaises(manifest.ManifestError) as raised:
            self.build({"switzerland": support.region_packs("switzerland")}, extracts={})
        self.assertIn("switzerland: the build does not say which extract", str(raised.exception))
        packs = support.region_packs("switzerland")
        packs["openmaptiles"]["data"] = None
        with self.assertRaises(manifest.ManifestError) as raised:
            self.build({"switzerland": packs})
        self.assertIn("do not say how old", str(raised.exception))

    def test_packs_of_two_builds_of_a_source_are_refused(self):
        listed, packs = geofabrik.Index(support.small_index()).selection("europe")
        facts = {r.id: support.region_packs(r.id, builder="versatiles") for r in packs}
        facts["berlin"]["osm-vector"]["source"]["release"] = "2026-12-01"
        with self.assertRaises(manifest.ManifestError) as raised:
            self.build(facts, listed=listed)
        self.assertIn("a source changed during the build", str(raised.exception))
        facts = {r.id: support.region_packs(r.id) for r in packs}
        facts["berlin"]["openmaptiles"]["source"]["tool"] = "planetiler@0.11.3"
        with self.assertRaises(manifest.ManifestError):
            self.build(facts, listed=listed, extracts={r.id: support.extract_facts(r.id) for r in packs})

    def with_search(self, packs: dict | None = None) -> dict:
        listed, built = geofabrik.Index(support.small_index()).selection("europe", None)
        packs = packs or {r.id: support.region_packs(r.id, search=True) for r in built}
        edges = {"name": "boundaries-europe.geojson.gz", "size": 300, "sha256": "ab" * 32}
        return manifest.build(listed, packs, support.world_packs(), 6, edges, "2026-12-13", "2026-12-13T04:10:00Z",
                              lambda name: manifest.release_url(support.REPO, support.TAG, name),
                              extracts={r.id: support.extract_facts(r.id) for r in built}, inputs=support.INPUTS)

    def test_a_region_with_a_search_file_names_it_and_what_made_it(self):
        built = self.with_search()
        self.assertEqual(built["sources"]["search"], {"schema": "pubky-maps-search@1", "tool": "pyosmium@4.4.0"})
        self.assertNotIn("inputs", built["sources"]["search"])
        swiss = next(r for r in built["regions"] if r["id"] == "switzerland")
        self.assertEqual(list(swiss["files"]), ["tiles", "search"])
        self.assertEqual(swiss["files"]["search"], {
            "url": "https://github.com/someone/regions/releases/download/2026-12-13-europe/switzerland.search.db",
            "size": 251, "sha256": support.pack_facts("switzerland.search.db")["sha256"]})
        self.assertEqual(manifest.validate(built), [])
        self.assertEqual(manifest.unsignable(built), [])
        self.assertEqual(len(manifest.files_of(built)), 3 + 2 * 4)

    def test_a_search_file_for_some_regions_only_is_refused(self):
        listed, built = geofabrik.Index(support.small_index()).selection("europe", None)
        packs = {r.id: support.region_packs(r.id, search=r.id != "berlin") for r in built}
        with self.assertRaises(manifest.ManifestError) as raised:
            self.with_search(packs)
        self.assertIn("berlin has no search pack", str(raised.exception))

    def test_search_files_of_two_formats_are_refused(self):
        listed, built = geofabrik.Index(support.small_index()).selection("europe", None)
        packs = {r.id: support.region_packs(r.id, search=True) for r in built}
        packs["berlin"]["search"]["source"]["schema"] = "pubky-maps-search@2"
        with self.assertRaises(manifest.ManifestError) as raised:
            self.with_search(packs)
        self.assertIn("the search files of the regions come from different builds", str(raised.exception))

    def test_a_manifest_that_names_search_files_must_say_what_made_them(self):
        built = self.with_search()
        del built["sources"]["search"]
        self.assertEqual(manifest.validate(built), ["sources search: missing"])

    def test_a_region_with_an_overture_file_names_it_and_credits_it_in_release_notes(self):
        from regionpacks import release

        listed, built = geofabrik.Index(support.small_index()).selection("europe", None)
        packs = {r.id: support.region_packs(r.id, search=True, overture=True) for r in built}
        built_doc = self.with_search(packs)
        self.assertEqual(built_doc["sources"]["overture"],
                         {"schema": "pubky-maps-overture@1", "tool": "duckdb@2.0.1", "release": "2026-12-16"})
        swiss = next(r for r in built_doc["regions"] if r["id"] == "switzerland")
        self.assertEqual(list(swiss["files"]), ["tiles", "overture", "search"])
        self.assertEqual(manifest.validate(built_doc), [])
        self.assertEqual(manifest.unsignable(built_doc), [])
        body = release.describe(built_doc, "planetiler")
        self.assertIn("Overture places: unmatched Overture Maps places (pubky-maps-overture 1, release 2026-12-16", body)
        self.assertIn("Overture Maps Foundation (CDLA-Permissive-2.0)", body)

    def test_a_region_with_a_transit_file_names_it_and_describes_it_in_release_notes(self):
        from regionpacks import release

        listed, built = geofabrik.Index(support.small_index()).selection("europe", None)
        packs = {r.id: support.region_packs(r.id, search=True, transit=True) for r in built}
        built_doc = self.with_search(packs)
        self.assertEqual(built_doc["sources"]["transit"],
                         {"schema": "pubky-maps-transit@1", "tool": "pyosmium@4.4.0"})
        swiss = next(r for r in built_doc["regions"] if r["id"] == "switzerland")
        self.assertEqual(list(swiss["files"]), ["tiles", "search", "transit"])
        self.assertEqual(manifest.validate(built_doc), [])
        self.assertEqual(manifest.unsignable(built_doc), [])
        body = release.describe(built_doc, "planetiler")
        self.assertIn("Transit: each region's passenger transit lines and stops from the same extract "
                      "(pubky-maps-transit 1, built with pyosmium 4.4.0), zoom 6 to 14.", body)

    def test_regions_of_one_planetiler_build_may_hold_data_of_different_days(self):
        listed, packs = geofabrik.Index(support.small_index()).selection("europe")
        facts = {r.id: support.region_packs(r.id) for r in packs}
        facts["berlin"]["openmaptiles"]["data"] = "2026-12-13T21:20:03Z"
        built = self.build(facts, listed=listed, extracts={r.id: support.extract_facts(r.id) for r in packs})
        dates = {r["id"]: r["data"] for r in built["regions"] if "files" in r}
        self.assertEqual(dates["berlin"], "2026-12-13T21:20:03Z")
        self.assertEqual(dates["bayern"], "2026-12-12T21:21:21Z")


class ValidateTest(unittest.TestCase):
    def setUp(self):
        self.good = support.built_manifest()

    def problems(self, change) -> list[str]:
        document = copy.deepcopy(self.good)
        change(document)
        return manifest.validate(document)

    def test_a_built_manifest_is_valid(self):
        self.assertEqual(manifest.validate(self.good), [])
        self.assertEqual(manifest.validate(support.built_manifest(["liechtenstein", "switzerland"])), [])

    def test_names_the_format_does_not_know_are_left_alone(self):
        def add(document):
            document["later"] = {"anything": 1}
            document["regions"][-1]["population"] = 8_700_000
            document["regions"][-1]["files"]["search"] = {
                "url": "https://example.org/switzerland.search.db", "size": 64_000_000, "sha256": "cd" * 32, "rows": 5}
            document["sources"]["search"] = {"schema": "pubky-maps-search@1", "tool": "pipeline@1", "rows": 5}

        self.assertEqual(self.problems(add), [])

    def test_each_broken_part_is_named(self):
        def region(document, region_id="switzerland"):
            return next(r for r in document["regions"] if r["id"] == region_id)

        cases = {
            "format is 2": lambda d: d.update(format=2),
            "format is True": lambda d: d.update(format=True),
            "format is 1.0": lambda d: d.update(format=1.0),
            "format is '1'": lambda d: d.update(format="1"),
            "type is 'update'": lambda d: d.update(type="update"),
            "built is not": lambda d: d.update(built="13 December"),
            "sources tiles: missing": lambda d: d["sources"].pop("tiles"),
            "sources tiles: schema is missing": lambda d: d["sources"]["tiles"].update(schema=""),
            "sources tiles: tool is missing": lambda d: d["sources"]["tiles"].pop("tool"),
            "sources tiles: release is not a date": lambda d: d["sources"]["tiles"].update(release="October"),
            "sources tiles: data is not a UTC time": lambda d: d["sources"]["tiles"].update(data="yesterday"),
            "sources boundaries": lambda d: d["sources"].pop("boundaries"),
            "world sources landcover: missing": lambda d: d["world"]["sources"].pop("landcover"),
            "world: sources is missing": lambda d: d["world"].pop("sources"),
            "world sources tiles: schema is missing": lambda d: d["world"]["sources"]["tiles"].pop("schema"),
            "switzerland: data is not the UTC time": lambda d: region(d).pop("data"),
            "liechtenstein: data is not the UTC time": lambda d: region(d, "liechtenstein").update(data="2026-12-12"),
            "switzerland: extract is not a size and a SHA-256": lambda d: region(d)["extract"].update(size=0),
            "berlin: extract is not a size and a SHA-256": lambda d: region(d, "berlin").update(extract={"sha256": "ab"}),
            "'../../x': not an id like Geofabrik's": lambda d: region(d).update(id="../../x"),
            "'Switzerland': not an id like Geofabrik's": lambda d: region(d).update(id="Switzerland"),
            "boundaries: url": lambda d: d["boundaries"].update(url="http://example.org/b.gz"),
            "boundaries: not an object": lambda d: d.update(boundaries="b.gz"),
            "world is missing": lambda d: d.pop("world"),
            "world: maxzoom": lambda d: d["world"].update(maxzoom=22),
            "world: files has no 'tiles'": lambda d: d["world"]["files"].pop("tiles"),
            "world landcover: sha256": lambda d: d["world"]["files"]["landcover"].update(sha256="AB" * 32),
            "regions is missing": lambda d: d.update(regions=[]),
            "regions[5]: no id": lambda d: region(d).pop("id"),
            "switzerland: no name": lambda d: region(d).update(name=""),
            "switzerland: bbox": lambda d: region(d).update(bbox=[10.5, 45.8, 6, 47.8]),
            "liechtenstein: bbox": lambda d: region(d, "liechtenstein").update(bbox=[9, 47, 10]),
            "switzerland: files has no 'tiles'": lambda d: region(d)["files"].pop("tiles"),
            "switzerland tiles: size": lambda d: region(d)["files"]["tiles"].update(size=2 * 1024 ** 3),
            "switzerland tiles: size is not": lambda d: region(d)["files"]["tiles"].update(size=0),
            "sources landcover: missing": lambda d: region(d)["files"].update(
                landcover={"url": "https://example.org/sw.landcover.pmtiles", "size": 5, "sha256": "ab" * 32}),
            "switzerland tiles: sha256": lambda d: region(d)["files"]["tiles"].update(sha256="12"),
            "switzerland tiles: url": lambda d: region(d)["files"]["tiles"].update(url="https://example.org/dir/"),
            "berlin: its parent 'saxony' is not listed": lambda d: region(d, "berlin").update(parent="saxony"),
            "listed twice": lambda d: d["regions"].append(copy.deepcopy(region(d))),
            "germany: has neither files nor parts": lambda d: [region(d, i).update(parent="europe") for i in ("bayern", "berlin")],
            "its parent switzerland has files": lambda d: d["regions"].append(
                {"id": "zurich", "name": "Zürich", "parent": "switzerland", "bbox": [8, 47, 9, 48],
                 "files": {"tiles": {"url": "https://example.org/zurich.pmtiles", "size": 5, "sha256": "ef" * 32}}}),
            "is also the one of": lambda d: region(d, "berlin")["files"]["tiles"].update(
                url=region(d)["files"]["tiles"]["url"]),
            "cannot be named regions.json": lambda d: region(d)["files"]["tiles"].update(url="https://example.org/regions.json"),
        }
        for expected, change in cases.items():
            found = self.problems(change)
            self.assertTrue(any(expected in problem for problem in found), f"{expected!r} not in {found}")

    def test_a_parent_must_be_listed_before_its_parts(self):
        def swap(document):
            regions = document["regions"]
            germany = next(i for i, r in enumerate(regions) if r["id"] == "germany")
            regions.append(regions.pop(germany))

        self.assertTrue(any("bayern: its parent 'germany' is not listed before it" in p for p in self.problems(swap)))

    def test_headings_alone_are_no_manifest(self):
        def strip(document):
            document["regions"] = [r for r in document["regions"] if "files" not in r]

        found = self.problems(strip)
        self.assertIn("germany: has neither files nor parts", found)
        self.assertNotIn("europe: has neither files nor parts", found)

    def test_a_manifest_can_never_carry_the_update_feeds_names(self):
        """The same key signs the app's update feed, whose reader ignores names it does not know."""
        feed = {"app": "to.pubky.maps", "channel": "edge", "versionCode": 999999, "versionName": "9.9.9", "minSdk": 26,
                "apk": {"url": "https://evil.example/x.apk", "size": 1, "sha256": "ab" * 32}, "feed": "{}",
                "published": "2026-12-13T00:00:00Z"}
        for name, value in feed.items():
            found = self.problems(lambda d, name=name, value=value: d.update({name: value}))
            self.assertEqual(found, [f"{name!r} is a name of the app's update feed and must not be in a manifest"])

    def test_only_a_manifest_with_the_names_a_build_writes_is_signable(self):
        self.assertEqual(manifest.unsignable(self.good), [])
        later = dict(self.good, later={"anything": 1}, App="x")
        self.assertEqual(manifest.validate(later), [])
        self.assertEqual(manifest.unsignable(later), ["'later' is not a top-level name of a manifest of format 1",
                                                      "'App' is not a top-level name of a manifest of format 1"])
        self.assertEqual(tuple(self.good), manifest.TOP_LEVEL)

    def test_parse_refuses_what_is_not_a_manifest(self):
        for document in ("", "[]", "{", json.dumps({"format": 1})):
            with self.assertRaises(manifest.ManifestError, msg=document):
                manifest.parse(document)

    def test_files_of_lists_every_file_once(self):
        files = manifest.files_of(self.good)
        self.assertEqual(len(files), 1 + 2 + 4)
        self.assertEqual(files[0][0], "boundaries")
        self.assertIn("world tiles", [where for where, _ in files])
        self.assertIn("berlin tiles", [where for where, _ in files])
        self.assertIn("world landcover", [where for where, _ in files])
        self.assertEqual(len(manifest.files_of(support.built_manifest(builder="versatiles"))), 1 + 2 + 4 * 2)

    def test_file_names_are_the_end_of_the_address(self):
        self.assertEqual(manifest.file_name("https://mirror.example/packs/us-california.osm-vector.pmtiles?x=1"),
                         "us-california.osm-vector.pmtiles")
        self.assertEqual(manifest.release_url("a/b", "2026-12-13-europe", "x.pmtiles"),
                         "https://github.com/a/b/releases/download/2026-12-13-europe/x.pmtiles")


class EnvelopeTest(unittest.TestCase):
    def test_the_signed_file_holds_the_document_as_a_string(self):
        document = manifest.serialize(support.built_manifest())
        text = manifest.envelope(document, bytes(range(64)))
        outer = json.loads(text)
        self.assertEqual(list(outer), ["manifest", "signature"])
        self.assertEqual(outer["manifest"], document)
        self.assertTrue(text.endswith("\n"))
        self.assertEqual(manifest.open_envelope(text), (document, bytes(range(64))))

    def test_an_update_feed_or_a_bare_manifest_is_not_a_signed_manifest(self):
        feed = json.dumps({"feed": "{}", "signature": "AAAA"})
        bare = manifest.serialize(support.built_manifest())
        short = json.dumps({"manifest": "{}", "signature": "AAAA"})
        not_base64 = json.dumps({"manifest": "{}", "signature": "!" * 88})
        for text in (feed, bare, short, not_base64, "", "[]"):
            with self.assertRaises(manifest.ManifestError, msg=text[:40]):
                manifest.open_envelope(text)

    def test_public_key_file_format(self):
        self.assertEqual(manifest.public_key_bytes("bcCsUIhZ5YM05MhwkzvNPlhM+p9YjFiVp4HVW4opiaI=\n").hex()[:8], "6dc0ac50")
        for wrong in ("", "AAAA", "not base64 at all!", "-----BEGIN PUBLIC KEY-----"):
            with self.assertRaises(manifest.ManifestError, msg=wrong):
                manifest.public_key_bytes(wrong)


if __name__ == "__main__":
    unittest.main()
