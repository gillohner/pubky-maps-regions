"""Carrying the other continents of the latest published manifest into a continent's build."""
import gzip
import hashlib
import json
import unittest

import support
from regionpacks import carry, geofabrik, manifest, release

ASIA_TAG = "2026-12-20-asia"


def asia_manifest(schema: str = "openmaptiles@3.16.0", transit: bool = False) -> dict:
    """A published manifest of Asia alone, in release ASIA_TAG."""
    listed, packs = geofabrik.Index(support.small_index()).selection("asia")
    made = {r.id: support.region_packs(r.id, transit=transit) for r in packs}
    for facts in made.values():
        facts["openmaptiles"]["source"]["schema"] = schema
    edges = {"name": "boundaries-asia.geojson.gz", "size": 200, "sha256": "cd" * 32}
    return manifest.build(listed, made, support.world_packs(), 6, edges, "2026-12-20", "2026-12-20T04:10:00Z",
                          lambda name: manifest.release_url(support.REPO, ASIA_TAG, name),
                          extracts={r.id: support.extract_facts(r.id) for r in packs}, inputs=support.INPUTS)


def europe_sources() -> dict:
    return {"tiles": dict(support.SOURCES["openmaptiles"][1]), "search": dict(support.SOURCES["search"][1])}


class SelectTest(unittest.TestCase):
    def test_the_other_continents_are_carried_as_they_are(self):
        latest = asia_manifest()
        carried = carry.select(latest, ASIA_TAG, "europe", {"europe", "switzerland"}, europe_sources())
        self.assertEqual(carried.regions, latest["regions"])
        self.assertEqual((carried.continents, carried.releases, carried.sources), (["Asia"], [ASIA_TAG], {}))

    def test_the_continent_the_build_cuts_is_not_carried(self):
        carried = carry.select(asia_manifest(), ASIA_TAG, "asia", {"asia", "us/california"}, europe_sources())
        self.assertEqual((carried.regions, carried.continents), ([], []))

    def test_a_region_in_both_is_refused(self):
        with self.assertRaises(manifest.ManifestError) as raised:
            carry.select(asia_manifest(), ASIA_TAG, "europe", {"europe", "us/california"}, europe_sources())
        self.assertIn("us/california would be listed twice", str(raised.exception))
        self.assertIn(f"Asia of release {ASIA_TAG}", str(raised.exception))

    def test_another_schema_of_a_kind_the_build_makes_is_refused(self):
        with self.assertRaises(manifest.ManifestError) as raised:
            carry.select(asia_manifest("openmaptiles@3.17.0"), ASIA_TAG, "europe", {"europe"}, europe_sources())
        message = str(raised.exception)
        self.assertIn("the tiles files of Asia in release 2026-12-20-asia are openmaptiles@3.17.0", message)
        self.assertIn("this build's openmaptiles@3.16.0", message)

    def test_a_kind_only_carried_regions_have_keeps_its_source(self):
        carried = carry.select(asia_manifest(transit=True), ASIA_TAG, "europe", {"europe"}, europe_sources())
        self.assertEqual(carried.sources, {"transit": support.SOURCES["transit"][1]})

    def test_a_manifest_with_carried_regions_is_valid_and_lists_them_last(self):
        latest = asia_manifest(transit=True)
        carried = carry.select(latest, ASIA_TAG, "europe", {r["id"] for r in support.built_manifest()["regions"]},
                               europe_sources())
        listed, packs = geofabrik.Index(support.small_index()).selection("europe")
        edges = {"name": "boundaries-europe.geojson.gz", "size": 300, "sha256": "ab" * 32}
        document = manifest.build(listed, {r.id: support.region_packs(r.id) for r in packs}, support.world_packs(), 6,
                                  edges, "2026-12-13", "2026-12-13T04:10:00Z",
                                  lambda name: manifest.release_url(support.REPO, support.TAG, name),
                                  extracts={r.id: support.extract_facts(r.id) for r in packs}, inputs=support.INPUTS,
                                  carried=carried)
        self.assertEqual(manifest.validate(document), [])
        self.assertEqual([r["id"] for r in document["regions"]][-2:], ["asia", "us/california"])
        self.assertEqual(document["sources"]["transit"], support.SOURCES["transit"][1])
        self.assertEqual(document["sources"]["tiles"]["inputs"], support.INPUTS)
        text = release.describe(document, "planetiler", carried)
        self.assertIn("- 5 regions, ", text)
        self.assertIn(f"- Also lists Asia as release {ASIA_TAG}'s manifest does (1 regions), each file in the release "
                      f"that holds it ({ASIA_TAG}).\n", text)
        self.assertIn("(Geofabrik, data of 2026-12-12)", text)


class BoundariesTest(unittest.TestCase):
    def setUp(self):
        self.latest = asia_manifest()
        self.carried = carry.select(self.latest, ASIA_TAG, "europe", {"europe"}, europe_sources())
        index = geofabrik.Index(support.small_index())
        features = [index.get(region_id).feature() for region_id in ("asia", "us/california", "europe")]
        self.set_file(gzip.compress(json.dumps({"type": "FeatureCollection", "features": features}).encode(), mtime=0))

    def set_file(self, data: bytes):
        self.data = data
        self.latest["boundaries"].update(size=len(data), sha256=hashlib.sha256(data).hexdigest())

    def fetch(self, url):
        self.assertEqual(url, self.latest["boundaries"]["url"])
        return self.data

    def test_only_the_carried_regions_polygons_are_kept(self):
        kept = carry.boundaries(self.latest, self.carried, support.REPO, self.fetch)
        self.assertEqual([feature["id"] for feature in kept], ["asia", "us/california"])

    def test_nothing_is_downloaded_when_nothing_is_carried(self):
        self.assertEqual(carry.boundaries(self.latest, carry.Carried(), support.REPO, lambda url: self.fail(url)), [])

    def test_a_file_that_is_not_the_one_the_manifest_names_is_refused(self):
        self.latest["boundaries"]["sha256"] = "0" * 64
        with self.assertRaises(manifest.ManifestError) as raised:
            carry.boundaries(self.latest, self.carried, support.REPO, self.fetch)
        self.assertIn("is not the file its manifest names", str(raised.exception))

    def test_a_missing_polygon_or_a_broken_file_is_refused(self):
        only = {"type": "FeatureCollection", "features": [geofabrik.Index(support.small_index()).get("asia").feature()]}
        self.set_file(gzip.compress(json.dumps(only).encode(), mtime=0))
        with self.assertRaises(manifest.ManifestError) as raised:
            carry.boundaries(self.latest, self.carried, support.REPO, self.fetch)
        self.assertIn("has no polygon of us/california", str(raised.exception))
        self.set_file(b"not gzip")
        with self.assertRaises(manifest.ManifestError) as raised:
            carry.boundaries(self.latest, self.carried, support.REPO, self.fetch)
        self.assertIn("cannot be read", str(raised.exception))

    def test_boundaries_from_another_host_repo_or_release_are_refused_before_fetch(self):
        for bad_url in (
            "https://evil.example/boundaries-asia.geojson.gz",
            manifest.release_url("other/repo", ASIA_TAG, "boundaries-asia.geojson.gz"),
            manifest.release_url(support.REPO, "2026-11-01-asia", "boundaries-asia.geojson.gz"),
        ):
            self.latest["boundaries"]["url"] = bad_url
            with self.assertRaises(manifest.ManifestError, msg=bad_url):
                carry.boundaries(self.latest, self.carried, support.REPO, lambda url: self.fail(f"fetched {url}"))

    def test_non_list_features_duplicate_ids_and_invalid_geometry_are_refused(self):
        self.set_file(gzip.compress(json.dumps({"type": "FeatureCollection", "features": "not-a-list"}).encode(), mtime=0))
        with self.assertRaises(manifest.ManifestError) as raised:
            carry.boundaries(self.latest, self.carried, support.REPO, self.fetch)
        self.assertIn("cannot be read", str(raised.exception))

        index = geofabrik.Index(support.small_index())
        dup = [index.get("asia").feature(), index.get("asia").feature(), index.get("us/california").feature()]
        self.set_file(gzip.compress(json.dumps({"type": "FeatureCollection", "features": dup}).encode(), mtime=0))
        with self.assertRaises(manifest.ManifestError) as raised:
            carry.boundaries(self.latest, self.carried, support.REPO, self.fetch)
        self.assertIn("asia", str(raised.exception))

        bad_geom = [
            {"type": "Feature", "id": ["not-hashable"], "properties": {}, "geometry": index.get("asia").feature()["geometry"]},
            {"type": "Feature", "id": "asia", "properties": {}, "geometry": {"type": "Point", "coordinates": [0, 0]}},
            index.get("us/california").feature(),
        ]
        self.set_file(gzip.compress(json.dumps({"type": "FeatureCollection", "features": bad_geom}).encode(), mtime=0))
        with self.assertRaises(manifest.ManifestError):
            carry.boundaries(self.latest, self.carried, support.REPO, self.fetch)


class LatestManifestTest(unittest.TestCase):
    def test_the_signed_manifest_of_the_latest_release_is_read(self):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        key = Ed25519PrivateKey.generate()
        other_key = Ed25519PrivateKey.generate()
        pub = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        other_pub = other_key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        document = manifest.serialize(asia_manifest())
        payload = manifest.envelope(document, key.sign(document.encode("utf-8"))).encode("utf-8")
        url = manifest.release_url(support.REPO, ASIA_TAG, manifest.SIGNED_NAME)

        class Hub:
            repo = support.REPO
            latest = {"id": 7, "tag_name": ASIA_TAG}
            files = [{"name": manifest.SIGNED_NAME, "state": "uploaded", "size": len(payload),
                      "digest": "sha256:" + hashlib.sha256(payload).hexdigest(), "browser_download_url": url}]

            def latest_release(self):
                return self.latest

            def assets(self, release_id):
                return self.files if release_id == 7 else []

        fetched = carry.latest_manifest(Hub(), lambda asked: payload, public_key=pub)
        self.assertEqual(fetched, (ASIA_TAG, json.loads(document)))
        with self.assertRaises(manifest.ManifestError):
            carry.latest_manifest(Hub(), lambda asked: payload, public_key=other_pub)
        with self.assertRaises(manifest.ManifestError):
            carry.latest_manifest(Hub(), lambda asked: payload[:len(payload) - 1] + b" ", public_key=pub)
        Hub.files[0]["size"] += 1
        with self.assertRaises(manifest.ManifestError):
            carry.latest_manifest(Hub(), lambda asked: payload, public_key=pub)
        Hub.files[0]["size"] -= 1
        Hub.files[0]["browser_download_url"] = manifest.release_url("other/repo", ASIA_TAG, manifest.SIGNED_NAME)
        with self.assertRaises(manifest.ManifestError):
            carry.latest_manifest(Hub(), lambda asked: self.fail(asked), public_key=pub)

        Hub.files = [{"name": manifest.UNSIGNED_NAME, "state": "uploaded", "browser_download_url": url}]
        with self.assertRaises(manifest.ManifestError) as raised:  # carrying nothing would drop Asia for good
            carry.latest_manifest(Hub(), lambda asked: self.fail(asked))
        self.assertIn(f"the latest release {ASIA_TAG} has no regions.json", str(raised.exception))
        Hub.latest = None
        self.assertIsNone(carry.latest_manifest(Hub(), lambda asked: self.fail(asked)))


class DroppedTest(unittest.TestCase):
    """What signing checks again: a manifest must not hide a continent published after its build finished."""

    def setUp(self):
        self.asia = asia_manifest()
        self.europe = support.built_manifest()  # cut in release support.TAG

    def test_a_manifest_that_carries_the_latest_continents_drops_nothing(self):
        self.europe["regions"] += self.asia["regions"]
        self.assertEqual(carry.dropped(self.europe, support.TAG, (ASIA_TAG, self.asia)), [])

    def test_a_continent_published_after_the_build_finished_is_found(self):
        self.assertEqual(carry.dropped(self.europe, support.TAG, (ASIA_TAG, self.asia)),
                         [f"Asia of release {ASIA_TAG}, the latest, is not in this manifest as it is there"])

    def test_an_older_copy_of_a_continent_counts_as_dropped(self):
        old = asia_manifest()
        old["regions"][-1]["files"]["tiles"]["sha256"] = "0" * 64
        self.europe["regions"] += old["regions"]
        self.assertEqual(len(carry.dropped(self.europe, support.TAG, (ASIA_TAG, self.asia))), 1)

    def test_the_continent_the_build_cut_replaces_the_latest_one(self):
        latest = asia_manifest()
        latest["regions"] = self.europe["regions"] + latest["regions"]
        latest["regions"][3]["name"] = "Bavaria"  # the latest Europe differs: this build cut Europe anew
        self.europe["regions"] += self.asia["regions"]
        self.assertEqual(carry.dropped(self.europe, support.TAG, (ASIA_TAG, latest)), [])

    def test_nothing_to_compare_with_or_the_release_itself(self):
        self.assertEqual(carry.dropped(self.europe, support.TAG, None), [])
        self.assertEqual(carry.dropped(self.europe, support.TAG, (support.TAG, self.asia)), [])


class CompareCarriedTest(unittest.TestCase):
    def setUp(self):
        self.document = support.built_manifest()
        self.assets = support.assets_of(self.document)
        asia = asia_manifest()
        self.document["regions"] += asia["regions"]
        self.asia_assets = [a for a in support.assets_of(asia) if a["name"] == "us-california.openmaptiles.pmtiles"]
        self.published = {ASIA_TAG: self.asia_assets}

    def compare(self, other="published"):
        other = (lambda tag: self.published.get(tag)) if other == "published" else other
        return release.compare(self.document, self.assets, support.REPO, support.TAG,
                               lambda url: self.fail(f"downloaded {url}"), other)

    def test_a_carried_file_of_a_published_release_matches(self):
        problems, notes = self.compare()
        self.assertEqual(problems, [])
        self.assertIn("1 files are in earlier published releases (other continents) and were compared there", notes)

    def test_without_the_other_releases_a_carried_file_is_refused_as_before(self):
        problems, _ = self.compare(other=None)
        self.assertEqual(len(problems), 1)
        self.assertIn(f"is not a file of release {support.TAG}", problems[0])

    def test_a_carried_file_of_an_unpublished_or_missing_release_is_refused(self):
        self.published = {}
        problems, _ = self.compare()
        self.assertEqual(len(problems), 1)
        self.assertIn(f"is a file of release {ASIA_TAG}, which is not a published release", problems[0])

    def test_a_carried_file_that_differs_or_is_gone_is_refused(self):
        self.asia_assets[0]["digest"] = "sha256:" + "0" * 64
        problems, _ = self.compare()
        self.assertIn("us/california tiles: us-california.openmaptiles.pmtiles has SHA-256 " + "0" * 64, problems[0])
        self.asia_assets.clear()
        problems, _ = self.compare()
        self.assertIn("the release has no file us-california.openmaptiles.pmtiles", problems[0])

    def test_a_file_of_another_repository_is_refused(self):
        entry = self.document["regions"][-1]["files"]["tiles"]
        entry["url"] = manifest.release_url("someone/else", ASIA_TAG, "us-california.openmaptiles.pmtiles")
        problems, _ = self.compare()
        self.assertIn(f"is not a file of release {support.TAG} of {support.REPO}", problems[0])

    def test_boundaries_and_world_must_come_from_the_release_itself(self):
        asia = asia_manifest()
        self.published[ASIA_TAG] += [a for a in support.assets_of(asia)
                                     if a["name"] in ("boundaries-asia.geojson.gz", "world.osm-vector.pmtiles")]
        for key, entry in (("boundaries", asia["boundaries"]), ("world", asia["world"]["files"]["tiles"])):
            doc_before = json.loads(json.dumps(self.document))
            if key == "boundaries":
                self.document["boundaries"] = dict(entry)
            else:
                self.document["world"]["files"]["tiles"] = dict(entry)
            problems, _ = self.compare()
            self.assertEqual(len(problems), 1, (key, problems))
            self.assertIn(f"is not a file of release {support.TAG} of {support.REPO}", problems[0])
            self.document = doc_before

    def test_a_region_cannot_mix_files_from_different_releases(self):
        search_entry = {
            "url": manifest.release_url(support.REPO, support.TAG, "us-california.search.db"),
            "size": 100,
            "sha256": "ee" * 32,
        }
        self.assets.append({"id": 99, "name": "us-california.search.db", "size": 100, "state": "uploaded",
                            "digest": "sha256:" + "ee" * 32, "browser_download_url": search_entry["url"]})
        self.document["sources"]["search"] = dict(support.SOURCES["search"][1])
        self.document["regions"][-1]["files"]["search"] = search_entry
        problems, _ = self.compare()
        self.assertTrue(any("us/california" in p and "different releases" in p for p in problems), problems)

    def test_odd_tag_in_a_carried_url_is_a_listed_problem(self):
        entry = self.document["regions"][-1]["files"]["tiles"]
        entry["url"] = f"https://github.com/{support.REPO}/releases/download/../us-california.openmaptiles.pmtiles"
        problems, _ = self.compare()
        self.assertEqual(len(problems), 1)
        self.assertIn(f"is not a file of release {support.TAG} of {support.REPO}", problems[0])

    def test_a_region_of_the_built_continent_cannot_point_to_another_release(self):
        berlin = next(region for region in self.document["regions"] if region["id"] == "berlin")
        other_url = manifest.release_url(support.REPO, ASIA_TAG, "berlin.openmaptiles.pmtiles")
        berlin["files"]["tiles"]["url"] = other_url
        self.published[ASIA_TAG].append({
            "id": 88,
            "name": "berlin.openmaptiles.pmtiles",
            "size": berlin["files"]["tiles"]["size"],
            "state": "uploaded",
            "digest": "sha256:" + berlin["files"]["tiles"]["sha256"],
            "browser_download_url": other_url,
        })
        problems, _ = self.compare()
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("berlin:", problems[0])
        self.assertIn(f"release {ASIA_TAG}, not {support.TAG}", problems[0])


class PublishedAssetsTest(unittest.TestCase):
    def test_only_published_releases_answer_and_each_is_asked_once(self):
        asked = []

        class Hub:
            releases = {
                "published": {"id": 1, "tag_name": "published", "prerelease": False, "draft": False, "name": "Region packs published"},
                "pre": {"id": 2, "tag_name": "pre", "prerelease": True, "draft": False, "name": "Region packs pre"},
                "draft": {"id": 3, "tag_name": "draft", "prerelease": False, "draft": True, "name": "Region packs draft"},
                "test": {"id": 4, "tag_name": "test", "prerelease": False, "draft": False, "name": "Test build test"},
                "wrong-tag": {"id": 5, "tag_name": "other", "prerelease": False, "draft": False, "name": "Region packs other"},
                "..": [{"id": 6}],
            }

            def release_by_tag(self, tag):
                asked.append(tag)
                return self.releases.get(tag)

            def assets(self, release_id):
                return [{"name": f"file-{release_id}"}]

        assets_of = release.published_assets(Hub())
        self.assertEqual(assets_of("published"), [{"name": "file-1"}])
        self.assertEqual(assets_of("published"), [{"name": "file-1"}])
        for tag in ("pre", "draft", "test", "wrong-tag", "gone", ".."):
            self.assertIsNone(assets_of(tag), tag)
        self.assertEqual(asked, ["published", "pre", "draft", "test", "wrong-tag", "gone"])


class ReleaseOfTest(unittest.TestCase):
    def test_a_release_files_address_names_its_repository_and_tag(self):
        url = manifest.release_url("a/b", "2026-12-27-europe", "x.pmtiles")
        self.assertEqual(manifest.release_of(url), ("a/b", "2026-12-27-europe"))
        self.assertEqual(manifest.release_tag(url), "2026-12-27-europe")
        for other in ("https://evil.example/a/b/releases/download/t/x", "http://github.com/a/b/releases/download/t/x",
                      "https://github.com/a/b/releases/download/t/x?y=1", "https://github.com/a/b/releases/t/x",
                      "https://github.com/a/b/releases/download/t/sub/x",
                      "https://github.com/a/b/releases/download/../x",
                      "https://github.com/a/b/releases/download/./x",
                      "https://github.com/a/b/releases/download/%2e%2e/x",
                      "https://github.com/a/b/releases/download/latest/x",
                      "https://github.com/a/b/releases/download/a%2Fb/x",
                      "https://github.com/a/b/releases/download/-bad/x"):
            self.assertIsNone(manifest.release_of(other), other)


if __name__ == "__main__":
    unittest.main()
