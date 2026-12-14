import unittest

import support  # noqa: F401
from regionpacks import geofabrik, plan


class ChunksTest(unittest.TestCase):
    def setUp(self):
        self.index = geofabrik.Index(support.small_index())
        _, self.packs = self.index.selection("europe")

    def test_every_region_is_in_exactly_one_job(self):
        for count in (1, 2, 3, 4, 9):
            chunks = plan.chunks(self.packs, count)
            self.assertEqual(sorted(i for chunk in chunks for i in chunk), sorted(r.id for r in self.packs))
            self.assertEqual(len(chunks), min(count, len(self.packs)))
            self.assertTrue(all(chunks), "no job without a region")

    def test_the_heaviest_region_comes_first_and_gets_the_lightest_company(self):
        chunks = plan.chunks(self.packs, 2)
        self.assertEqual(chunks[0][0], "bayern")
        weights = [sum(plan.weight(self.index.get(i)) for i in chunk) for chunk in chunks]
        heaviest = max(plan.weight(r) for r in self.packs)
        self.assertLessEqual(max(weights) - min(weights), heaviest)

    def test_the_same_regions_give_the_same_jobs(self):
        self.assertEqual(plan.chunks(self.packs, 3), plan.chunks(list(reversed(self.packs)), 3))

    def test_no_jobs_is_an_error(self):
        with self.assertRaises(ValueError):
            plan.chunks(self.packs, 0)

    def test_a_small_region_still_weighs_its_fixed_work(self):
        self.assertGreater(plan.weight(self.index.get("liechtenstein")), plan.REGION_OVERHEAD_TILES)

    def test_extract_sizes_weigh_the_regions_and_a_new_region_gets_the_median(self):
        sizes = {"bayern": 900_000_000, "berlin": 80_000_000, "switzerland": 550_000_000}
        weights = plan.extract_weights(self.packs, sizes)
        self.assertEqual(set(weights), {"bayern", "berlin", "liechtenstein", "switzerland"})
        tiles = lambda region_id: plan.tiles_in_bbox(self.index.get(region_id).bbox, plan.MAX_ZOOM)
        self.assertEqual(weights["liechtenstein"], 550_000_000 + plan.REGION_OVERHEAD_BYTES
                         + tiles("liechtenstein") * plan.BYTES_PER_BBOX_TILE)
        chunks = plan.chunks(self.packs, 2, weights)
        self.assertEqual(chunks, [["bayern", "berlin"], ["switzerland", "liechtenstein"]])

    def test_default_tags(self):
        self.assertEqual(plan.default_tag("2026-12-13", "europe", False), "2026-12-13-europe")
        self.assertEqual(plan.default_tag("2026-12-13", "europe", True), "2026-12-13-europe-test")


if __name__ == "__main__":
    unittest.main()
