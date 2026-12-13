"""Runs the build's scripts from end to end with stand-ins for the two tools and for GitHub."""
import contextlib
import gzip
import importlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import support
from regionpacks import cut, geofabrik, github, manifest, tools

REAL_SNAPSHOT, REAL_INFO = geofabrik.SNAPSHOT, geofabrik.SNAPSHOT_INFO
list_regions = importlib.import_module("list_regions")
update_index = importlib.import_module("update_index")
plan_build = importlib.import_module("plan_build")
build_packs = importlib.import_module("build_packs")
build_finish = importlib.import_module("build_finish")
open_release = importlib.import_module("open_release")
verify_manifest = importlib.import_module("verify_manifest")


def run(module, *args) -> tuple[int | str, str]:
    printed = io.StringIO()
    code: int | str = 0
    with mock.patch.object(sys, "argv", [module.__name__, *map(str, args)]):
        with contextlib.redirect_stdout(printed), contextlib.redirect_stderr(printed):
            try:
                module.main()
            except SystemExit as stop:
                code = stop.code if stop.code is not None else 0
    return code, printed.getvalue() + (code if isinstance(code, str) else "")


class Hub:
    """A GitHub that keeps one repository's releases in memory."""

    releases: dict = {}
    uploads: list = []
    deleted: list = []
    fail_uploads_of: set = set()

    def __init__(self, repo, token=None, **_):
        assert repo == support.REPO, repo

    @classmethod
    def reset(cls):
        cls.releases, cls.uploads, cls.deleted, cls.fail_uploads_of = {}, [], [], set()

    def release_by_tag(self, tag):
        return self.releases.get(tag)

    def recent_releases(self):
        return list(self.releases.values())

    def create_release(self, tag, target, name, body, prerelease=True):
        self.releases[tag] = {"id": len(self.releases) + 1, "tag_name": tag, "prerelease": prerelease, "draft": False,
                              "target": target, "name": name, "body": body, "assets": {}}
        return self.releases[tag]

    def _by_id(self, release_id):
        return next(r for r in self.releases.values() if r["id"] == release_id)

    def assets(self, release_id):
        return list(self._by_id(release_id)["assets"].values())

    def upload_asset(self, release_id, path, sha256, content_type="application/octet-stream"):
        path = Path(path)
        if path.name in self.fail_uploads_of:
            raise github.GitHubError(f"upload of {path.name} failed 3 times, last: HTTP 502")
        assert tools.sha256_of(path) == sha256
        tag = self._by_id(release_id)["tag_name"]
        asset = {"id": len(self.uploads) + 1, "name": path.name, "size": path.stat().st_size, "state": "uploaded",
                 "digest": f"sha256:{sha256}", "browser_download_url": manifest.release_url(support.REPO, tag, path.name)}
        self._by_id(release_id)["assets"][path.name] = asset
        self.uploads.append(path.name)
        return asset

    def delete_asset(self, asset_id):
        for release in self.releases.values():
            for name, asset in list(release["assets"].items()):
                if asset["id"] == asset_id:
                    del release["assets"][name]
                    self.deleted.append(name)

    def update_release(self, release_id, **fields):
        self._by_id(release_id).update(fields)
        return self._by_id(release_id)


class ScriptsTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        versatiles, pmtiles = support.fake_tools(self.root)
        self.index_file = self.root / "source-index.json"
        self.index_file.write_text(json.dumps(support.small_index()), encoding="utf-8")
        Hub.reset()

        self.info_file = self.root / "source-index.info.json"
        self.info_file.write_text(json.dumps({"url": geofabrik.INDEX_URL, "fetched": "2026-12-01", "bytes": 1,
                                              "sha256": tools.sha256_of(self.index_file)}))
        self.live = support.small_index()

        def download(url, to, sha256=None, **_):
            assert url == geofabrik.INDEX_URL, url
            if self.live is None:
                raise tools.ToolError(f"could not download {url} in 2 tries: Network is unreachable")
            Path(to).write_text(json.dumps(self.live), encoding="utf-8")
            return Path(to)

        self.output = self.root / "github-output"
        for patch in (
            mock.patch.dict(os.environ, {"VERSATILES": str(versatiles), "PMTILES": str(pmtiles),
                                         "GITHUB_OUTPUT": str(self.output), "GITHUB_REPOSITORY": support.REPO}),
            mock.patch.object(tools, "download", download),
            mock.patch.object(geofabrik, "SNAPSHOT", self.index_file),
            mock.patch.object(geofabrik, "SNAPSHOT_INFO", self.info_file),
            mock.patch.object(github, "GitHub", Hub),
            mock.patch.object(cut, "sleep"),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        os.environ.pop("GITHUB_STEP_SUMMARY", None)

    def outputs(self) -> dict:
        return dict(line.split("=", 1) for line in self.output.read_text().splitlines())

    def plan(self, *args):
        return run(plan_build, "--out", self.root / "plan", "--work", self.root / "work", *args)

    # list_regions

    def test_list_regions_prints_the_tree_with_headings(self):
        code, printed = run(list_regions, "--index", self.index_file)
        self.assertEqual(code, 0)
        self.assertEqual(printed.splitlines()[:4], ["europe  Europe  (heading)", "  germany  Germany  (heading)",
                                                    "    bayern  Bayern", "    berlin  Berlin"])
        self.assertIn("4 packs, 2 headings", printed)
        code, printed = run(list_regions, "--index", self.index_file, "--json", "--root", "asia")
        rows = json.loads(printed[:printed.rindex("]") + 1])
        self.assertEqual([(row["id"], row["pack"]) for row in rows], [("asia", False), ("us/california", True)])
        code, _ = run(list_regions, "--index", self.index_file, "--root", "mars")
        self.assertIn("no region 'mars'", str(code))

    # plan_build

    def test_a_full_build_is_planned_into_a_dated_release(self):
        code, printed = self.plan("--jobs", "3")
        self.assertEqual(code, 0, printed)
        plan = json.loads((self.root / "plan" / "plan.json").read_text())
        self.assertRegex(plan["tag"], r"^\d{4}-\d{2}-\d{2}-europe$")
        self.assertEqual(plan["regions"], ["europe", "germany", "bayern", "berlin", "liechtenstein", "switzerland"])
        self.assertEqual(sorted(plan["packs"]), ["bayern", "berlin", "liechtenstein", "switzerland"])
        self.assertEqual(len(plan["chunks"]), 3)
        self.assertFalse(plan["test"])
        self.assertTrue((self.root / "plan" / "index-v1.json").exists())
        outputs = self.outputs()
        self.assertEqual((outputs["tag"], outputs["build"], outputs["test"]), (plan["tag"], "true", "false"))
        matrix = json.loads(outputs["matrix"])
        self.assertEqual([entry["chunk"] for entry in matrix], [1, 2, 3])
        self.assertEqual(sorted(",".join(entry["regions"] for entry in matrix).split(",")), sorted(plan["packs"]))

    def test_a_region_list_is_a_test_build(self):
        code, printed = self.plan("--regions", "liechtenstein, switzerland", "--jobs", "16")
        self.assertEqual(code, 0, printed)
        plan = json.loads((self.root / "plan" / "plan.json").read_text())
        self.assertTrue(plan["tag"].endswith("-europe-test"))
        self.assertEqual((plan["packs"], plan["test"]), (["liechtenstein", "switzerland"], True))
        self.assertEqual(self.outputs()["test"], "true")
        self.assertEqual(len(json.loads(self.outputs()["matrix"])), 2)

    def test_a_given_tag_is_used_and_checked(self):
        self.plan("--tag", "europe-try-2")
        self.assertEqual(self.outputs()["tag"], "europe-try-2")
        code, _ = self.plan("--tag", "not a tag")
        self.assertIn("not a usable release tag", str(code))
        code, _ = self.plan("--regions", "germany")
        self.assertIn("not a region without parts under europe: germany", str(code))
        code, _ = self.plan("--root", "germany")
        self.assertIn("germany is a part of europe", str(code))

    def test_the_scheduled_build_is_skipped_when_the_planet_did_not_change(self):
        document = support.built_manifest()
        raw = manifest.serialize(document).encode()
        hub = Hub(support.REPO)
        for tag in ("2026-11-02-europe", "2026-12-13-europe-test", "2026-10-01-europe"):
            hub.create_release(tag, "abc", tag, "")
        hub.releases["2026-11-02-europe"]["assets"]["regions.unsigned.json"] = {
            "name": "regions.unsigned.json", "state": "uploaded", "browser_download_url": "https://x/regions.unsigned.json"}
        with mock.patch.object(github, "fetch", lambda url, **_: raw):
            code, printed = self.plan("--skip-if-current")
            self.assertEqual(code, 0, printed)
            self.assertEqual(self.outputs()["build"], "false")
            self.assertIn("release 2026-11-02-europe already holds the planet builds", printed)

            older = json.loads(raw)
            older["sources"]["osm-vector"]["release"] = "2026-06-08"
            raw = manifest.serialize(older).encode()
            self.output.unlink()
            code, printed = self.plan("--skip-if-current")
            self.assertEqual(self.outputs()["build"], "true", printed)

    def test_the_scheduled_build_runs_when_there_is_no_build_yet(self):
        self.plan("--skip-if-current")
        self.assertEqual(self.outputs()["build"], "true")

    def test_the_plan_reads_the_repositorys_copy_and_never_the_server(self):
        self.live = None
        code, printed = self.plan()
        self.assertEqual(code, 0, printed)
        self.assertEqual(json.loads((self.root / "plan" / "plan.json").read_text())["index_date"], "2026-12-01")
        self.assertEqual((self.root / "plan" / "index-v1.json").read_bytes(), self.index_file.read_bytes())
        self.index_file.write_text(json.dumps(support.small_index()) + " ")
        code, _ = self.plan()
        self.assertIn("is not the file its info names", str(code))

    # update_index

    def test_the_copy_is_compared_with_the_live_index(self):
        code, printed = run(update_index, "--check")
        self.assertEqual(code, 0)
        self.assertIn("the copy of 2026-12-01 is Geofabrik's index as it is now", printed)

        self.live["features"][1]["properties"]["urls"] = {"pbf": "https://example.org/moved/switzerland.osm.pbf"}
        before = self.index_file.read_bytes()
        for args in (["--check"], []):
            code, printed = run(update_index, *args)
            self.assertEqual(code, 0)
            self.assertIn("has Geofabrik's regions as they are now", printed)
            self.assertNotIn("::warning::", printed)
            self.assertEqual(self.index_file.read_bytes(), before, "details no build reads change nothing")

        self.live["features"][0]["properties"]["special_regions"] = ["alps", "dach"]
        self.live["features"][1]["properties"]["name"] = "Schweiz"
        self.live["features"] = [f for f in self.live["features"] if f["properties"]["id"] != "liechtenstein"]
        self.live["features"].append(support.feature("sachsen", "Sachsen", "germany", support.square(11.8, 50.1, 15.1, 51.7)))
        self.live["features"][4]["geometry"] = support.square(8.9, 47.2, 13.9, 50.7)
        before = self.index_file.read_bytes()
        code, printed = run(update_index, "--check")
        self.assertEqual(code, 0)
        for line in ("new region sachsen (Sachsen) under germany", "region liechtenstein (Liechtenstein) is gone",
                     "switzerland is now named Schweiz (was Switzerland)", "1 regions have another polygon",
                     "europe has other overlapping extras: alps, dach",
                     "::warning::Geofabrik's index changed since the copy of 2026-12-01 (5 differences)"):
            self.assertIn(line, printed)
        self.assertEqual(self.index_file.read_bytes(), before, "--check writes nothing")

        code, printed = run(update_index)
        self.assertEqual(code, 0, printed)
        info = json.loads(self.info_file.read_text())
        self.assertEqual(info["sha256"], tools.sha256_of(self.index_file))
        self.assertRegex(info["fetched"], r"^\d{4}-\d{2}-\d{2}$")
        self.assertNotEqual(info["fetched"], "2026-12-01")
        self.assertIn("sachsen", geofabrik.Index.read(self.index_file).regions)
        code, printed = self.plan()
        self.assertEqual(code, 0, printed)

    def test_a_server_that_cannot_be_reached_only_fails_a_refresh(self):
        self.live = None
        code, printed = run(update_index, "--check")
        self.assertEqual(code, 0)
        self.assertIn("could not be read, nothing compared", printed)
        code, _ = run(update_index)
        self.assertIn("could not download", str(code))

    def test_a_live_index_that_cannot_be_used_is_not_written(self):
        self.live = {"type": "FeatureCollection", "features": [{"properties": {"id": "Bad Id"}}]}
        before = self.index_file.read_bytes()
        code, _ = run(update_index)
        self.assertIn("cannot be used", str(code))
        self.assertEqual(self.index_file.read_bytes(), before)

    def test_the_repository_has_a_copy_that_matches_its_info(self):
        for patch in (mock.patch.object(geofabrik, "SNAPSHOT", REAL_SNAPSHOT), mock.patch.object(geofabrik, "SNAPSHOT_INFO", REAL_INFO)):
            patch.start()
            self.addCleanup(patch.stop)
        info = geofabrik.snapshot_info()
        self.assertEqual(info["sha256"], tools.sha256_of(REAL_SNAPSHOT))
        self.assertEqual(info["bytes"], REAL_SNAPSHOT.stat().st_size)
        listed, packs = geofabrik.Index.read(REAL_SNAPSHOT).selection("europe")
        self.assertGreater(len(packs), 200)
        self.assertEqual(listed[0].id, "europe")
        self.assertIn("switzerland", {region.id for region in packs})
        self.assertNotIn("alps", {region.id for region in listed})
        self.assertIn("germany", {region.id for region in listed} - {region.id for region in packs})

    # open_release, build_packs, build_finish

    def build(self, *plan_args, upload=True):
        self.plan(*plan_args)
        plan = json.loads((self.root / "plan" / "plan.json").read_text())
        tag = plan["tag"]
        if upload:
            code, printed = run(open_release, "--tag", tag, "--target", "abc123", *(["--test"] if plan["test"] else []))
            self.assertEqual(code, 0, printed)
        for number, ids in enumerate(plan["chunks"], start=1):
            args = ["--regions", ",".join(ids), "--index", self.root / "plan" / "index-v1.json", "--out", self.root / "out",
                    "--work", self.root / "work", "--facts", self.root / "facts" / f"packs-{number}.json"]
            code, printed = run(build_packs, *args, *(["--upload", "--tag", tag] if upload else []))
            self.assertEqual(code, 0, printed)
        return plan

    def test_a_whole_build_ends_with_a_manifest_that_matches_its_release(self):
        plan = self.build("--jobs", "2")
        tag = plan["tag"]
        self.assertEqual(list((self.root / "out").iterdir()), [], "each pack is deleted once it is uploaded")
        self.assertEqual(len(Hub.uploads), 8)
        code, printed = run(build_finish, "--plan", self.root / "plan", "--facts", self.root / "facts", "--out",
                            self.root / "out", "--work", self.root / "work", "--upload")
        self.assertEqual(code, 0, printed)
        self.assertIn("matches its manifest and is ready to be signed", printed)
        self.assertEqual(Hub.uploads[8:], ["world.osm-vector.pmtiles", "world.landcover-vector.pmtiles",
                                           "boundaries-europe.geojson.gz", "regions.unsigned.json"])
        release = Hub.releases[tag]
        self.assertTrue(release["prerelease"])
        self.assertEqual(release["name"], f"Region packs {tag}")
        self.assertIn("4 regions, 11 files", release["body"])

        unsigned = self.root / "out" / "regions.unsigned.json"
        code, printed = run(verify_manifest, unsigned, "--unsigned", "--release", tag, "--repo", support.REPO)
        self.assertEqual(code, 0, printed)
        document = json.loads(unsigned.read_text(encoding="utf-8"))
        self.assertEqual([r["id"] for r in document["regions"]], plan["regions"])
        self.assertTrue(all(entry["url"].startswith(f"https://github.com/{support.REPO}/releases/download/{tag}/")
                            for _, entry in manifest.files_of(document)))
        self.assertEqual(document["sources"]["boundaries"]["release"], "2026-12-01", "the day the copy was fetched")

        edges = json.loads(gzip.decompress((self.root / "out" / "boundaries-europe.geojson.gz").read_bytes()))
        self.assertEqual([f["id"] for f in edges["features"]], plan["regions"])
        self.assertEqual(edges["features"][2]["properties"], {"id": "bayern", "name": "Bayern", "parent": "germany"})
        self.assertEqual(edges["features"][2]["geometry"], support.small_index()["features"][4]["geometry"])

    def test_a_test_build_gets_a_release_named_a_test_build(self):
        plan = self.build("--regions", "liechtenstein,switzerland")
        self.assertEqual(Hub.releases[plan["tag"]]["name"], f"Test build {plan['tag']}")
        code, _ = run(open_release, "--tag", plan["tag"], "--target", "abc123")
        self.assertIn("needs another tag", str(code))

    def test_a_job_that_runs_again_replaces_its_files(self):
        plan = self.build("--jobs", "1")
        first = {name: asset["id"] for name, asset in Hub.releases[plan["tag"]]["assets"].items()}
        code, printed = run(build_packs, "--regions", "berlin,bayern", "--index", self.root / "plan" / "index-v1.json",
                            "--out", self.root / "out", "--work", self.root / "work", "--upload", "--tag", plan["tag"])
        self.assertEqual(code, 0, printed)
        self.assertEqual(sorted(Hub.deleted), ["bayern.landcover-vector.pmtiles", "bayern.osm-vector.pmtiles",
                                               "berlin.landcover-vector.pmtiles", "berlin.osm-vector.pmtiles"])
        now = {name: asset["id"] for name, asset in Hub.releases[plan["tag"]]["assets"].items()}
        self.assertEqual(sorted(now), sorted(first))
        self.assertNotEqual(now["berlin.osm-vector.pmtiles"], first["berlin.osm-vector.pmtiles"])
        self.assertEqual(now["switzerland.osm-vector.pmtiles"], first["switzerland.osm-vector.pmtiles"])

    def test_a_local_build_keeps_its_files_and_uploads_nothing(self):
        self.build("--regions", "liechtenstein", upload=False)
        code, printed = run(build_finish, "--plan", self.root / "plan", "--facts", self.root / "facts", "--out",
                            self.root / "out", "--work", self.root / "work")
        self.assertEqual(code, 0, printed)
        self.assertEqual(Hub.uploads, [])
        code, printed = run(verify_manifest, self.root / "out" / "regions.unsigned.json", "--unsigned", "--files",
                            self.root / "out", "--all-files")
        self.assertEqual(code, 0, printed)
        self.assertIn("5 files in", printed)

    def test_the_boundaries_file_is_the_same_bytes_every_time(self):
        index = geofabrik.Index(support.small_index())
        listed, _ = index.selection("europe")
        first = build_finish.boundaries(listed, "europe", self.root)["sha256"]
        self.assertEqual(build_finish.boundaries(listed, "europe", self.root)["sha256"], first)

    def test_a_region_that_fails_does_not_stop_the_others_but_fails_the_job(self):
        self.plan()
        run(open_release, "--tag", self.outputs()["tag"], "--target", "abc")
        Hub.fail_uploads_of = {"berlin.landcover-vector.pmtiles"}
        code, printed = run(build_packs, "--regions", "bayern,berlin,switzerland", "--index",
                            self.root / "plan" / "index-v1.json", "--out", self.root / "out", "--work", self.root / "work",
                            "--upload", "--tag", self.outputs()["tag"])
        self.assertIn("1 of 3 regions failed: berlin", str(code))
        self.assertIn("::error::berlin:", printed)
        facts = json.loads((self.root / "out" / "packs.json").read_text())["regions"]
        self.assertEqual(sorted(facts), ["bayern", "switzerland"])
        self.assertEqual([p.name for p in (self.root / "out").iterdir()], ["packs.json"],
                         "a pack whose upload failed does not stay on the disk")

    def test_a_pack_over_the_size_limit_fails_loudly(self):
        with mock.patch.object(cut.check_size, "__defaults__", (200,)):
            code, printed = run(build_packs, "--regions", "switzerland", "--index", self.index_file, "--out",
                                self.root / "out", "--work", self.root / "work")
        self.assertIn("1 of 1 regions failed: switzerland", str(code))
        self.assertIn("::error::switzerland: switzerland.osm-vector.pmtiles is", printed)
        self.assertIn("must be under", printed)
        self.assertEqual([p.name for p in (self.root / "out").iterdir()], ["packs.json"])

    def test_a_build_with_a_missing_region_writes_no_manifest(self):
        plan = self.build("--jobs", "2")
        (self.root / "facts" / "packs-2.json").unlink()
        code, _ = run(build_finish, "--plan", self.root / "plan", "--facts", self.root / "facts", "--out",
                      self.root / "out", "--work", self.root / "work", "--upload")
        self.assertIn("planned regions were not built", str(code))
        self.assertNotIn("regions.unsigned.json", Hub.releases[plan["tag"]]["assets"])
        self.assertFalse((self.root / "out" / "regions.unsigned.json").exists())

    def test_a_release_that_lost_a_pack_gets_no_manifest(self):
        plan = self.build("--jobs", "2")
        del Hub.releases[plan["tag"]]["assets"]["berlin.osm-vector.pmtiles"]
        code, printed = run(build_finish, "--plan", self.root / "plan", "--facts", self.root / "facts", "--out",
                            self.root / "out", "--work", self.root / "work", "--upload")
        self.assertIn("does not match release", str(code))
        self.assertIn("::error::berlin tiles: the release has no file berlin.osm-vector.pmtiles", printed)
        self.assertNotIn("regions.unsigned.json", Hub.releases[plan["tag"]]["assets"])

    def test_packs_are_not_uploaded_without_an_open_release(self):
        code, _ = run(build_packs, "--regions", "berlin", "--index", self.index_file, "--out", self.root / "out",
                      "--work", self.root / "work", "--upload", "--tag", "2026-12-13-europe")
        self.assertIn("there is no release 2026-12-13-europe", str(code))
        code, _ = run(build_packs, "--regions", "berlin", "--index", self.index_file, "--out", self.root / "out",
                      "--work", self.root / "work", "--upload")
        self.assertIn("--upload needs --tag", str(code))
        code, _ = run(build_packs, "--regions", "atlantis", "--index", self.index_file, "--out", self.root / "out",
                      "--work", self.root / "work")
        self.assertIn("no region 'atlantis'", str(code))


if __name__ == "__main__":
    unittest.main()
