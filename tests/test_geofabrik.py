import json
import tempfile
import unittest
from pathlib import Path

import support  # noqa: F401
from regionpacks import geofabrik


class RegionListTest(unittest.TestCase):
    def setUp(self):
        self.index = geofabrik.Index(support.small_index())

    def test_tree_has_parents_before_parts_and_parts_by_name(self):
        ids = [region.id for region in self.index.tree("europe")]
        self.assertEqual(ids, ["europe", "germany", "bayern", "berlin", "liechtenstein", "switzerland"])

    def test_special_regions_are_left_out(self):
        self.assertNotIn("alps", [region.id for region in self.index.tree("europe")])
        self.assertIn("alps", self.index.regions)

    def test_packs_are_the_regions_without_parts(self):
        listed, packs = self.index.selection("europe")
        self.assertEqual([r.id for r in packs], ["bayern", "berlin", "liechtenstein", "switzerland"])
        headings = [r.id for r in listed if r.id not in {p.id for p in packs}]
        self.assertEqual(headings, ["europe", "germany"])

    def test_a_region_list_keeps_what_is_above_the_regions(self):
        listed, packs = self.index.selection("europe", ["switzerland", "berlin", "berlin"])
        self.assertEqual([r.id for r in packs], ["berlin", "switzerland"])
        self.assertEqual([r.id for r in listed], ["europe", "germany", "berlin", "switzerland"])

    def test_a_heading_or_an_unknown_or_foreign_region_cannot_be_built(self):
        for wrong in ("germany", "atlantis", "alps", "us/california", "europe"):
            with self.assertRaises(geofabrik.GeofabrikError, msg=wrong) as raised:
                self.index.selection("europe", [wrong])
            self.assertIn(wrong, str(raised.exception))

    def test_an_unknown_root_is_refused(self):
        with self.assertRaises(geofabrik.GeofabrikError):
            self.index.selection("mars")

    def test_a_root_that_is_a_part_of_another_region_is_refused(self):
        with self.assertRaises(geofabrik.GeofabrikError) as raised:
            self.index.selection("germany")
        self.assertIn("germany is a part of europe", str(raised.exception))

    def test_ids_with_a_slash_are_read(self):
        _, packs = self.index.selection("asia")
        self.assertEqual([r.id for r in packs], ["us/california"])

    def test_bbox_of_polygon_and_multipolygon(self):
        self.assertEqual(self.index.get("switzerland").bbox, (6, 45.8, 10.5, 47.8))
        self.assertEqual(self.index.get("berlin").bbox, (13.0, 52.3, 13.8, 52.7))

    def test_feature_carries_the_manifests_names(self):
        feature = self.index.get("bayern").feature()
        self.assertEqual(feature["id"], "bayern")
        self.assertEqual(feature["properties"], {"id": "bayern", "name": "Bayern", "parent": "germany"})
        self.assertEqual(feature["geometry"]["type"], "Polygon")

    def test_a_broken_index_is_refused(self):
        def broken(change):
            document = support.small_index()
            change(document)
            return document

        cases = {
            "no collection": lambda d: d.update(type="Feature"),
            "odd id": lambda d: d["features"][1]["properties"].update(id="Switzer land"),
            "path in id": lambda d: d["features"][1]["properties"].update(id="../switzerland"),
            "twice": lambda d: d["features"].append(d["features"][1]),
            "no name": lambda d: d["features"][1]["properties"].update(name=" "),
            "no polygon": lambda d: d["features"][1].update(geometry={"type": "Point", "coordinates": [1, 2]}),
            "unknown parent": lambda d: d["features"][1]["properties"].update(parent="nowhere"),
        }
        for name, change in cases.items():
            with self.assertRaises(geofabrik.GeofabrikError, msg=name):
                geofabrik.Index(broken(change))

    def test_a_region_that_is_its_own_ancestor_is_refused(self):
        document = support.small_index()
        document["features"][3]["properties"]["parent"] = "bayern"  # germany under bayern under germany
        index = geofabrik.Index(document)
        with self.assertRaises(geofabrik.GeofabrikError):
            index.ancestors("bayern")

    def test_a_polygon_beyond_the_maps_edge_is_refused(self):
        document = support.small_index()
        document["features"][1]["geometry"] = support.square(170, 45, 190, 47)
        with self.assertRaises(geofabrik.GeofabrikError) as raised:
            geofabrik.Index(document).selection("europe")
        self.assertIn("switzerland", str(raised.exception))

    def test_read_from_a_file(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "index-v1.json"
            path.write_text(json.dumps(support.small_index()), encoding="utf-8")
            self.assertEqual(len(geofabrik.Index.read(path).regions), 9)


class TileCountTest(unittest.TestCase):
    def test_the_world_at_zoom_0_to_2(self):
        self.assertEqual(geofabrik.tiles_in_bbox((-180, -85, 180, 85), 2), 1 + 4 + 16)

    def test_a_small_box_is_one_tile_per_zoom_until_it_spans_tiles(self):
        box = (9.47, 47.05, 9.64, 47.27)  # Liechtenstein
        self.assertEqual(geofabrik.tiles_in_bbox(box, 8), 9)
        self.assertGreater(geofabrik.tiles_in_bbox(box, 14), geofabrik.tiles_in_bbox(box, 13))

    def test_columns_and_rows(self):
        self.assertEqual(geofabrik.tile_column(-180, 3), 0)
        self.assertEqual(geofabrik.tile_column(180, 3), 7)
        self.assertEqual(geofabrik.tile_row(89, 3), 0)
        self.assertEqual(geofabrik.tile_row(-89, 3), 7)
        self.assertEqual((geofabrik.tile_column(9.52, 14), geofabrik.tile_row(47.14, 14)), (8625, 5753))


if __name__ == "__main__":
    unittest.main()
