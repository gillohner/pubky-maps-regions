"""Runs the build's scripts from end to end with stand-ins for the two tools and for GitHub."""
import contextlib
import gzip
import hashlib
import importlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import support
from regionpacks import cut, geofabrik, github, manifest, overture, planetiler, release, search, tools, transit

REAL_SNAPSHOT, REAL_INFO = geofabrik.SNAPSHOT, geofabrik.SNAPSHOT_INFO
REAL_SEARCH_BUILD = search.build
REAL_OVERTURE_BUILD = overture.build
REAL_TRANSIT_BUILD = transit.build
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
    latest: str | None = None  # the tag of the release GitHub calls latest
    served: dict = {}  # address -> bytes, for github.fetch

    def __init__(self, repo, token=None, **_):
        assert repo == support.REPO, repo
        self.repo = repo

    @classmethod
    def reset(cls):
        cls.releases, cls.uploads, cls.deleted, cls.fail_uploads_of = {}, [], [], set()
        cls.latest, cls.served = None, {}

    def release_by_tag(self, tag):
        return self.releases.get(tag)

    def latest_release(self):
        return self.releases.get(self.latest) if self.latest else None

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
        self.served[asset["browser_download_url"]] = path.read_bytes()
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
        fake_planetiler = support.fake_planetiler(self.root)
        self.inputs, pins, inputs_facts = support.fake_inputs(self.root / "inputs")
        self.index_file = self.root / "source-index.json"
        self.index_file.write_text(json.dumps(support.small_index()), encoding="utf-8")
        Hub.reset()

        self.info_file = self.root / "source-index.info.json"
        self.info_file.write_text(json.dumps({"url": geofabrik.INDEX_URL, "fetched": "2026-12-01", "bytes": 1,
                                              "sha256": tools.sha256_of(self.index_file)}))
        self.live = support.small_index()

        self.unreachable: set[str] = set()
        self.missing: set[str] = set()
        self.bad_md5: set[str] = set()
        self.extract_downloads: list[str] = []
        self.no_search: set[str] = set()
        self.searched: list[str] = []
        self.no_transit: set[str] = set()
        self.transited: list[str] = []
        self.no_overture: set[str] = set()
        self.overtured: list[str] = []
        self.fake_duckdb = self.root / "duckdb"
        self.fake_duckdb.write_text(f"#!{sys.executable}\nprint('v2.0.1')\n", encoding="utf-8")
        self.fake_duckdb.chmod(0o755)
        self.overture_dups = self.root / "overture" / "overture-dups.json"
        self.overture_dups_facts = overture.write_duplicates_file(
            self.overture_dups, "2026-12-16.0", frozenset(("chain.ch",)), frozenset(("geo:47.1,8.1",)),
        )
        self.overture_parts = [{"id": "00009", "bbox": [-180.0, -90.0, 180.0, 90.0],
                                "assets": {"aws": "https://example.org/00009.parquet"}}]

        def download(url, to, sha256=None, **_):
            if url.startswith("https://example.org/"):  # an extract of the small index, or its MD5 sum
                region_id = url.split("/")[-1].split(".")[0]
                if region_id in self.unreachable:
                    raise tools.ToolError(f"could not download {url} in 6 tries: Network is unreachable")
                if region_id in self.missing:
                    error = tools.ToolError(f"{url}: the server answered 404 Not Found")
                    error.answered = True
                    raise error
                data = f"osm data of {region_id}".encode()
                if url.endswith(".md5"):
                    digest = "0" * 32 if region_id in self.bad_md5 else hashlib.md5(data).hexdigest()
                    Path(to).write_text(f"{digest}  {region_id}.osm.pbf\n")
                else:
                    Path(to).write_bytes(data)
                    self.extract_downloads.append(region_id)
                return Path(to)
            assert url == geofabrik.INDEX_URL, url
            if self.live is None:
                raise tools.ToolError(f"could not download {url} in 2 tries: Network is unreachable")
            Path(to).write_text(self.live if isinstance(self.live, str) else json.dumps(self.live), encoding="utf-8")
            return Path(to)

        self.output = self.root / "github-output"
        for patch in (
            mock.patch.dict(os.environ, {"VERSATILES": str(versatiles), "PMTILES": str(pmtiles),
                                         "PLANETILER": str(fake_planetiler), "DUCKDB": str(self.fake_duckdb),
                                         "GITHUB_TOKEN": "ghs_job-token",
                                         "GITHUB_OUTPUT": str(self.output), "GITHUB_REPOSITORY": support.REPO}),
            mock.patch.object(planetiler, "NATURAL_EARTH", tuple(pins)),
            mock.patch.object(tools, "download", download),
            mock.patch.object(geofabrik, "SNAPSHOT", self.index_file),
            mock.patch.object(geofabrik, "SNAPSHOT_INFO", self.info_file),
            mock.patch.object(github, "GitHub", Hub),
            mock.patch.object(github, "fetch", lambda url, **_: Hub.served[url]),
            mock.patch.object(search, "build", self.search),
            mock.patch.object(transit, "build", self.transit),
            mock.patch.object(overture, "build", self.overture),
            mock.patch.object(overture, "discover_release",
                              lambda release_tag=None: (release_tag or "2026-12-16.0", self.overture_parts)),
            mock.patch.object(cut, "sleep"),
            mock.patch.object(planetiler, "sleep"),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        os.environ.pop("GITHUB_STEP_SUMMARY", None)
        inputs_facts["natural-earth"] = {"version": "5.1.2", "files": len(pins), "sha256": planetiler._natural_earth_digest()}
        (self.inputs / "inputs.json").write_text(json.dumps(inputs_facts))

    def search(self, extract, region_id, out_dir):
        """In search.build's place: a real search file, without pyosmium; fails for the regions of self.no_search."""
        if region_id in self.no_search:
            raise cut.PackError(f"{region_id}.search.db holds no place")
        self.searched.append(region_id)
        return support.fake_search(extract, region_id, out_dir)

    def transit(self, extract, region_id, out_dir, bbox=None):
        """In transit.build's place: a real transit PMTiles file, without pyosmium."""
        if region_id in self.no_transit:
            raise cut.PackError(f"{region_id}.transit.pmtiles could not be built")
        self.transited.append(region_id)
        return support.fake_transit(extract, region_id, out_dir, bbox=bbox)

    def overture(self, region, search_db, out_dir, duckdb_bin, parts, ov_release, **kwargs):
        """In overture.build's place: a real Overture places file, without DuckDB."""
        assert Path(search_db).exists(), "search.db must be built before overture.db"
        if region.id in self.no_overture:
            raise cut.PackError(f"{region.id}.overture.db could not be built")
        self.overtured.append(region.id)
        return support.fake_overture(region.id, out_dir, release=ov_release)

    def write_plan_overture(self):
        overture.write_plan_info(
            self.root / "plan" / overture.PLAN_INFO_FILE,
            "2026-12-16.0",
            self.overture_parts,
            "aws",
            self.overture_dups_facts,
        )

    def packs(self, *args, builder="planetiler", overture_dups=True):
        """Runs build_packs.py; with the planetiler builder, with the test's inputs."""
        extra = ["--builder", builder]
        if builder == "planetiler":
            extra += ["--inputs", self.inputs]
            if (self.root / "plan" / "inputs.json").exists():
                extra += ["--plan", self.root / "plan"]
            if overture_dups and "--no-overture" not in args:
                extra += ["--overture-dups", self.overture_dups]
        return run(build_packs, *args, "--out", self.root / "out", "--work", self.root / "work", *extra)

    def finish(self, *args):
        return run(build_finish, "--plan", self.root / "plan", "--facts", self.root / "facts", "--out",
                   self.root / "out", "--work", self.root / "work", *args)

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

    def scheduled_versatiles_releases(self, document):
        hub = Hub(support.REPO)
        for tag, test in (("2026-11-02-europe-versatiles", False), ("2027-01-02-europe-versatiles", True),
                          ("2026-10-01-europe-versatiles", False), ("2026-12-01-europe", False)):
            hub.create_release(tag, "abc", release.release_name(tag, test), release.open_body("versatiles"))
        for tag in ("2026-11-02-europe-versatiles", "2027-01-02-europe-versatiles"):
            hub.releases[tag]["assets"]["regions.unsigned.json"] = {
                "name": "regions.unsigned.json", "state": "uploaded", "browser_download_url": f"https://x/{tag}.json"}
        raw = {"value": manifest.serialize(document).encode()}
        return raw, mock.patch.object(github, "fetch", lambda url, **_: raw["value"] if "2026-11-02" in url else b"{}")

    def test_the_scheduled_versatiles_build_is_skipped_when_the_planet_did_not_change(self):
        raw, fetch = self.scheduled_versatiles_releases(support.built_manifest(builder="versatiles"))
        with fetch:
            code, printed = self.plan("--skip-if-current", "--builder", "versatiles")
            self.assertEqual(code, 0, printed)
            self.assertEqual(self.outputs()["build"], "false")
            self.assertIn("release 2026-11-02-europe-versatiles already holds the planet builds", printed)

            older = support.built_manifest(builder="versatiles")
            older["sources"]["tiles"]["release"] = "2026-06-08"
            raw["value"] = manifest.serialize(older).encode()
            self.output.unlink()
            code, printed = self.plan("--skip-if-current", "--builder", "versatiles")
            self.assertEqual(self.outputs()["build"], "true", printed)

    def test_a_test_build_never_counts_as_the_newest_build(self):
        """A test build given a dated tag (here 2027-01-02) must not make the monthly run skip."""
        hub = Hub(support.REPO)
        raw, fetch = self.scheduled_versatiles_releases(support.built_manifest(builder="versatiles"))
        with fetch:
            newest = plan_build.newest_build(hub, "europe", "versatiles")
        self.assertEqual(newest[0], "2026-11-02-europe-versatiles")

    def test_a_planetiler_build_splits_its_jobs_by_the_last_builds_extract_sizes(self):
        hub = Hub(support.REPO)
        tag = "2026-11-03-europe-openmaptiles"
        hub.create_release(tag, "abc", release.release_name(tag, False), release.open_body("planetiler"))
        hub.releases[tag]["assets"]["regions.unsigned.json"] = {
            "name": "regions.unsigned.json", "state": "uploaded", "browser_download_url": "https://x/last.json"}
        last = support.built_manifest()
        sizes = {"bayern": 900_000_000, "berlin": 80_000_000, "liechtenstein": 3_500_000, "switzerland": 550_000_000}
        for region in last["regions"]:
            if region["id"] in sizes:
                region["extract"]["size"] = sizes[region["id"]]
        with mock.patch.object(github, "fetch", lambda url, **_: manifest.serialize(last).encode()):
            code, printed = self.plan("--jobs", "2")
        self.assertEqual(code, 0, printed)
        self.assertIn(f"split by the extract sizes of release {tag}", printed)
        chunks = json.loads((self.root / "plan" / "plan.json").read_text())["chunks"]
        self.assertEqual(sorted(map(sorted, chunks)), [["bayern"], ["berlin", "liechtenstein", "switzerland"]])

    def test_without_an_earlier_build_jobs_are_split_by_bounding_boxes(self):
        older = "2026-12-13-europe"  # the VersaTiles release of the older manifest shape, without a builder line
        hub = Hub(support.REPO)
        hub.create_release(older, "abc", release.release_name(older, False), "Region packs")
        hub.releases[older]["assets"]["regions.unsigned.json"] = {
            "name": "regions.unsigned.json", "state": "uploaded", "browser_download_url": "https://x/old.json"}
        with mock.patch.object(github, "fetch", lambda url, **_: b'{"format": 1, "sources": {"osm-vector": {}}}'):
            code, printed = self.plan("--jobs", "2")
            self.assertEqual(code, 0, printed)
            self.assertIn("split by the tiles of each region's bounding box", printed)
            self.assertIsNone(plan_build.newest_build(hub, "europe", "versatiles"), "an older shape is left out")

    def test_the_scheduled_build_runs_when_there_is_no_build_yet(self):
        self.plan("--skip-if-current", "--builder", "versatiles")
        self.assertEqual(self.outputs()["build"], "true")

    def test_a_scheduled_planetiler_build_always_builds(self):
        """Geofabrik's extracts are new every day; the planet files' build does not matter."""
        raw, fetch = self.scheduled_versatiles_releases(support.built_manifest(builder="versatiles"))
        with fetch:
            code, printed = self.plan("--skip-if-current")
        self.assertEqual((code, self.outputs()["build"], self.outputs()["builder"]), (0, "true", "planetiler"), printed)
        self.assertNotIn("versatiles", " ".join(self.root.joinpath("calls").read_text().split()) if
                         self.root.joinpath("calls").exists() else "", "no planet file was read")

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
        code, printed = run(update_index, "--check")
        self.assertEqual(code, 0, "in a build it is only a notice")
        self.assertIn("::warning::update_index: the live index cannot be used, nothing compared", printed)
        self.live = "<html>Down for maintenance</html>"
        code, printed = run(update_index, "--check")
        self.assertEqual(code, 0)
        self.assertIn("cannot be used", printed)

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

    def build(self, *plan_args, upload=True, builder="planetiler", with_overture=True):
        self.plan(*plan_args, "--builder", builder, *([] if with_overture else ["--no-overture"]))
        plan = json.loads((self.root / "plan" / "plan.json").read_text())
        tag = plan["tag"]
        test = ["--test"] if plan["test"] else []
        if builder == "planetiler":
            (self.root / "plan" / "inputs.json").write_bytes((self.inputs / "inputs.json").read_bytes())
            if with_overture:
                self.write_plan_overture()
        if upload:
            code, printed = run(open_release, "--tag", tag, "--target", "abc123", "--builder", builder, *test)
            self.assertEqual(code, 0, printed)
        for number, ids in enumerate(plan["chunks"], start=1):
            args = ["--regions", ",".join(ids), "--index", self.root / "plan" / "index-v1.json",
                    "--facts", self.root / "facts" / f"packs-{number}.json"]
            if builder == "planetiler" and not with_overture:
                args.append("--no-overture")
            code, printed = self.packs(*args, *(["--upload", "--tag", tag, *test] if upload else []), builder=builder)
            self.assertEqual(code, 0, printed)
        return plan

    def test_a_whole_build_ends_with_a_manifest_that_matches_its_release(self):
        plan = self.build("--jobs", "2")
        tag = plan["tag"]
        self.assertEqual(list((self.root / "out").iterdir()), [], "each pack is deleted once it is uploaded")
        self.assertEqual(sorted(p.name for p in (self.root / "work").glob("*.osm.pbf")), [], "and each extract")
        self.assertEqual(sorted(Hub.uploads), [
            "bayern.openmaptiles.pmtiles", "bayern.overture.db", "bayern.search.db", "bayern.transit.pmtiles",
            "berlin.openmaptiles.pmtiles", "berlin.overture.db", "berlin.search.db", "berlin.transit.pmtiles",
            "liechtenstein.openmaptiles.pmtiles", "liechtenstein.overture.db", "liechtenstein.search.db",
            "liechtenstein.transit.pmtiles",
            "switzerland.openmaptiles.pmtiles", "switzerland.overture.db", "switzerland.search.db",
            "switzerland.transit.pmtiles"])
        self.assertEqual(sorted(self.extract_downloads), ["bayern", "berlin", "liechtenstein", "switzerland"])
        self.assertEqual(sorted(self.searched), ["bayern", "berlin", "liechtenstein", "switzerland"])
        self.assertEqual(sorted(self.transited), ["bayern", "berlin", "liechtenstein", "switzerland"])
        self.assertEqual(sorted(self.overtured), ["bayern", "berlin", "liechtenstein", "switzerland"])
        code, printed = self.finish("--upload")
        self.assertEqual(code, 0, printed)
        self.assertIn("matches its manifest and is ready to be signed", printed)
        self.assertEqual(Hub.uploads[16:], ["world.osm-vector.pmtiles", "world.landcover-vector.pmtiles",
                                            "boundaries-europe.geojson.gz", "regions.unsigned.json"])
        published = Hub.releases[tag]
        self.assertTrue(published["prerelease"])
        self.assertEqual(published["name"], f"Region packs {tag}")
        self.assertIn("4 regions, 19 files", published["body"])
        self.assertIn("- Search: each region's places, addresses and place details from the same extract "
                      "(pubky-maps-search 1, built with pyosmium 4.4.0).\n", published["body"])
        self.assertIn("- Transit: each region's passenger transit lines and stops from the same extract "
                      "(pubky-maps-transit 1, built with pyosmium 4.4.0), zoom 6 to 14.\n", published["body"])
        self.assertIn("- Overture places: unmatched Overture Maps places "
                      "(pubky-maps-overture 1, release 2026-12-16, built with duckdb 2.0.1).\n", published["body"])
        self.assertEqual(release.builder_of(published), "planetiler")

        unsigned = self.root / "out" / "regions.unsigned.json"
        code, printed = run(verify_manifest, unsigned, "--unsigned", "--release", tag, "--repo", support.REPO)
        self.assertEqual(code, 0, printed)
        document = json.loads(unsigned.read_text(encoding="utf-8"))
        self.assertEqual([r["id"] for r in document["regions"]], plan["regions"])
        self.assertTrue(all(entry["url"].startswith(f"https://github.com/{support.REPO}/releases/download/{tag}/")
                            for _, entry in manifest.files_of(document)))
        self.assertEqual(document["sources"]["boundaries"]["release"], "2026-12-01", "the day the copy was fetched")
        self.assertEqual(document["sources"]["tiles"]["schema"], "openmaptiles@3.16.0")
        self.assertEqual(document["sources"]["tiles"]["inputs"]["water-polygons"]["sha256"],
                         json.loads((self.inputs / "inputs.json").read_text())["water-polygons"]["sha256"])
        swiss = next(r for r in document["regions"] if r["id"] == "switzerland")
        data = b"osm data of switzerland"
        self.assertEqual(swiss["extract"], {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()})
        self.assertEqual(swiss["data"], "2026-12-12T21:21:21Z")
        self.assertEqual(document["sources"]["search"], {"schema": "pubky-maps-search@1", "tool": "pyosmium@4.4.0"})
        self.assertEqual(document["sources"]["transit"], {"schema": "pubky-maps-transit@1", "tool": "pyosmium@4.4.0"})
        self.assertEqual(document["sources"]["overture"],
                         {"schema": "pubky-maps-overture@1", "tool": "duckdb@2.0.1", "release": "2026-12-16"})
        self.assertEqual(list(swiss["files"]), ["tiles", "overture", "search", "transit"])
        self.assertTrue(swiss["files"]["search"]["url"].endswith(f"/{tag}/switzerland.search.db"))
        self.assertTrue(swiss["files"]["transit"]["url"].endswith(f"/{tag}/switzerland.transit.pmtiles"))
        self.assertTrue(swiss["files"]["overture"]["url"].endswith(f"/{tag}/switzerland.overture.db"))
        stored = Hub.releases[tag]["assets"]["switzerland.search.db"]
        self.assertEqual((swiss["files"]["search"]["size"], "sha256:" + swiss["files"]["search"]["sha256"]),
                         (stored["size"], stored["digest"]))
        stored_ov = Hub.releases[tag]["assets"]["switzerland.overture.db"]
        self.assertEqual((swiss["files"]["overture"]["size"], "sha256:" + swiss["files"]["overture"]["sha256"]),
                         (stored_ov["size"], stored_ov["digest"]))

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
        code, printed = self.packs("--regions", "berlin,bayern", "--index", self.root / "plan" / "index-v1.json",
                                   "--upload", "--tag", plan["tag"])
        self.assertEqual(code, 0, printed)
        self.assertEqual(sorted(Hub.deleted), ["bayern.openmaptiles.pmtiles", "bayern.overture.db", "bayern.search.db",
                                               "bayern.transit.pmtiles", "berlin.openmaptiles.pmtiles",
                                               "berlin.overture.db", "berlin.search.db", "berlin.transit.pmtiles"])
        now = {name: asset["id"] for name, asset in Hub.releases[plan["tag"]]["assets"].items()}
        self.assertEqual(sorted(now), sorted(first))
        self.assertNotEqual(now["berlin.openmaptiles.pmtiles"], first["berlin.openmaptiles.pmtiles"])
        self.assertEqual(now["switzerland.openmaptiles.pmtiles"], first["switzerland.openmaptiles.pmtiles"])

    def publish(self, tag):
        """Does what the signer does with a finished build: regions.json beside it, published as latest."""
        out = self.root / "out"
        document = (out / manifest.UNSIGNED_NAME).read_text(encoding="utf-8")
        signed = out / manifest.SIGNED_NAME
        signed.write_text(manifest.envelope(document, bytes(64)), encoding="utf-8")
        target = Hub.releases[tag]
        Hub(support.REPO).upload_asset(target["id"], signed, tools.sha256_of(signed), "application/json")
        target["prerelease"] = False
        Hub.latest = tag
        shutil.rmtree(self.root / "facts")  # the next build writes its own
        return json.loads(document)

    def test_a_continent_build_lists_the_continents_the_latest_manifest_has(self):
        europe = self.build("--jobs", "2")["tag"]
        self.assertEqual(self.finish("--upload")[0], 0)
        first = self.publish(europe)

        asia = self.build("--root", "asia", "--jobs", "1")["tag"]
        code, printed = self.finish("--upload")
        self.assertEqual(code, 0, printed)
        self.assertIn(f"carry: release {europe}: 6 regions of Europe", printed)
        self.assertIn("files are in earlier published releases (other continents) and were compared there", printed)
        unsigned = self.root / "out" / manifest.UNSIGNED_NAME
        document = json.loads(unsigned.read_text(encoding="utf-8"))
        self.assertEqual([r["id"] for r in document["regions"]],
                         ["asia", "us/california", "europe", "germany", "bayern", "berlin", "liechtenstein", "switzerland"])
        self.assertEqual(document["regions"][2:], first["regions"], "carried as the latest manifest has them")
        own = next(r for r in document["regions"] if r["id"] == "us/california")
        self.assertTrue(own["files"]["tiles"]["url"].endswith(f"/{asia}/us-california.openmaptiles.pmtiles"))
        edges = self.root / "out" / "boundaries-asia.geojson.gz"
        polygons = json.loads(gzip.decompress(edges.read_bytes()))["features"]
        self.assertEqual(sorted(f["id"] for f in polygons), sorted(r["id"] for r in document["regions"]))
        self.assertIn(f"- Also lists Europe as release {europe}'s manifest does (4 regions), each file in the "
                      f"release that holds it ({europe}).\n", Hub.releases[asia]["body"])
        code, printed = run(verify_manifest, unsigned, "--unsigned", "--release", asia, "--repo", support.REPO)
        self.assertEqual(code, 0, printed)

        # Europe built again: it replaces the Europe of the latest manifest and carries Asia.
        self.publish(asia)
        again = self.build("--tag", "2027-02-03-europe", "--jobs", "1")["tag"]
        code, printed = self.finish("--upload")
        self.assertEqual(code, 0, printed)
        document = json.loads(unsigned.read_text(encoding="utf-8"))
        self.assertEqual([r["id"] for r in document["regions"]],
                         ["europe", "germany", "bayern", "berlin", "liechtenstein", "switzerland", "asia", "us/california"])
        tags = {manifest.release_tag(entry["url"]) for _, entry in manifest.files_of(document)}
        self.assertEqual(tags, {again, asia}, "nothing is left of the first Europe build")

    def test_a_carried_file_must_be_in_a_published_release(self):
        europe = self.build("--jobs", "1")["tag"]
        self.assertEqual(self.finish("--upload")[0], 0)
        self.publish(europe)
        Hub.releases[europe]["prerelease"] = True  # taken back after the Asia build read its manifest
        self.build("--root", "asia", "--jobs", "1")
        code, printed = self.finish("--upload")
        self.assertIn(f"which is not a published release of the region packs", printed)
        self.assertIn("regions.unsigned.json was not uploaded", str(code))

    def test_test_builds_and_carry_none_list_only_their_own_regions(self):
        europe = self.build("--jobs", "1")["tag"]
        self.assertEqual(self.finish("--upload")[0], 0)
        self.publish(europe)
        for plan_args, finish_args in ((["--jobs", "1"], ["--carry", "none"]), (["--regions", "us/california"], [])):
            shutil.rmtree(self.root / "facts", ignore_errors=True)
            self.build("--root", "asia", *plan_args)
            code, printed = self.finish("--upload", *finish_args)
            self.assertEqual(code, 0, printed)
            self.assertNotIn("carry: release", printed)
            document = json.loads((self.root / "out" / manifest.UNSIGNED_NAME).read_text(encoding="utf-8"))
            self.assertEqual([r["id"] for r in document["regions"]], ["asia", "us/california"])

    def test_a_job_run_again_builds_only_what_it_did_not_finish(self):
        self.plan("--jobs", "1")
        tag = self.outputs()["tag"]
        (self.root / "plan" / "inputs.json").write_bytes((self.inputs / "inputs.json").read_bytes())
        self.write_plan_overture()
        run(open_release, "--tag", tag, "--target", "abc")
        facts = self.root / "facts" / "packs-1.json"
        args = ("--regions", "bayern,berlin,liechtenstein,switzerland", "--index", self.root / "plan" / "index-v1.json",
                "--facts", facts, "--upload", "--tag", tag, "--resume")
        self.missing = {"liechtenstein"}
        code, printed = self.packs(*args)
        self.assertIn("1 of 4 regions failed: liechtenstein", str(code))
        self.assertEqual(sorted(json.loads(facts.read_text())["regions"]), ["bayern", "berlin", "switzerland"])

        self.missing, self.extract_downloads = set(), []
        del Hub.releases[tag]["assets"]["berlin.openmaptiles.pmtiles"]  # gone since: built again
        code, printed = self.packs(*args)
        self.assertEqual(code, 0, printed)
        self.assertIn("1/4 bayern: kept from an earlier attempt", printed)
        self.assertEqual(sorted(self.extract_downloads), ["berlin", "liechtenstein"])
        document = json.loads(facts.read_text())
        self.assertEqual(sorted(document["regions"]), ["bayern", "berlin", "liechtenstein", "switzerland"])
        self.assertEqual(sorted(document["extracts"]), ["bayern", "berlin", "liechtenstein", "switzerland"])
        code, printed = self.finish("--upload")
        self.assertEqual(code, 0, printed)

    def test_resume_keeps_nothing_of_another_builder_or_a_changed_file(self):
        from regionpacks import github as hubs

        facts = self.root / "facts.json"
        packs = {"bayern": support.region_packs("bayern")}
        facts.write_text(json.dumps({"builder": "versatiles", "regions": packs, "extracts": {}}))
        assets = [{"name": "bayern.openmaptiles.pmtiles", "size": 1000, "state": "uploaded",
                   "digest": "sha256:" + packs["bayern"]["openmaptiles"]["sha256"]}]
        self.assertEqual(build_packs.kept(facts, "planetiler", assets), ({}, {}))
        facts.write_text(json.dumps({"builder": "planetiler", "regions": packs, "extracts": {"bayern": {"size": 1}}}))
        self.assertEqual(build_packs.kept(facts, "planetiler", assets)[0], packs)
        assets[0]["digest"] = "sha256:" + "0" * 64
        self.assertEqual(build_packs.kept(facts, "planetiler", assets), ({}, {}))
        self.assertEqual(build_packs.kept(self.root / "missing.json", "planetiler", assets), ({}, {}))
        self.assertIsNotNone(hubs)

    def test_a_local_build_keeps_its_files_and_uploads_nothing(self):
        self.build("--regions", "liechtenstein", upload=False)
        code, printed = self.finish()
        self.assertEqual(code, 0, printed)
        self.assertEqual(Hub.uploads, [])
        code, printed = run(verify_manifest, self.root / "out" / "regions.unsigned.json", "--unsigned", "--files",
                            self.root / "out", "--all-files")
        self.assertEqual(code, 0, printed)
        self.assertIn("7 files in", printed)
        self.assertEqual(search.check(self.root / "out" / "liechtenstein.search.db", "liechtenstein")["places"], 1)
        self.assertEqual(transit.check(self.root / "out" / "liechtenstein.transit.pmtiles", "liechtenstein")["routes"], 1)
        self.assertEqual(overture.check(self.root / "out" / "liechtenstein.overture.db", "liechtenstein")["places"], 1)

    def test_a_region_whose_search_file_fails_is_not_uploaded_at_all(self):
        self.plan("--jobs", "1")
        tag = self.outputs()["tag"]
        (self.root / "plan" / "inputs.json").write_bytes((self.inputs / "inputs.json").read_bytes())
        self.write_plan_overture()
        run(open_release, "--tag", tag, "--target", "abc")
        self.no_search = {"berlin"}
        code, printed = self.packs("--regions", "bayern,berlin,liechtenstein", "--index",
                                   self.root / "plan" / "index-v1.json", "--upload", "--tag", tag)
        self.assertIn("1 of 3 regions failed: berlin", str(code))
        self.assertIn("::error::berlin: berlin.search.db holds no place", printed)
        self.assertNotIn("berlin.openmaptiles.pmtiles", Hub.uploads, "a region is its map and its search file")
        self.assertEqual(len(Hub.uploads), 8)
        self.assertEqual([p.name for p in (self.root / "out").iterdir()], ["packs.json"], "berlin's map is deleted")
        self.assertEqual(sorted(p.name for p in (self.root / "work").glob("*.osm.pbf")), [])

    def test_a_region_whose_second_file_cannot_be_uploaded_leaves_nothing_in_the_release(self):
        self.plan("--jobs", "1")
        tag = self.outputs()["tag"]
        (self.root / "plan" / "inputs.json").write_bytes((self.inputs / "inputs.json").read_bytes())
        self.write_plan_overture()
        run(open_release, "--tag", tag, "--target", "abc")
        Hub.fail_uploads_of = {"berlin.search.db"}
        code, printed = self.packs("--regions", "bayern,berlin,liechtenstein", "--index",
                                   self.root / "plan" / "index-v1.json", "--upload", "--tag", tag)
        self.assertIn("1 of 3 regions failed: berlin", str(code))
        self.assertEqual(sorted(Hub.releases[tag]["assets"]), [
            "bayern.openmaptiles.pmtiles", "bayern.overture.db", "bayern.search.db", "bayern.transit.pmtiles",
            "liechtenstein.openmaptiles.pmtiles", "liechtenstein.overture.db", "liechtenstein.search.db",
            "liechtenstein.transit.pmtiles",
        ], "berlin's map, uploaded before the failure, is deleted again")
        self.assertEqual(Hub.deleted, ["berlin.openmaptiles.pmtiles"])
        self.assertEqual([p.name for p in (self.root / "out").iterdir()], ["packs.json"])
        self.assertEqual(sorted(json.loads((self.root / "out" / "packs.json").read_text())["regions"]),
                         ["bayern", "liechtenstein"])

    def test_a_region_whose_third_file_cannot_be_uploaded_deletes_the_first_two_from_the_release(self):
        self.plan("--jobs", "1")
        tag = self.outputs()["tag"]
        (self.root / "plan" / "inputs.json").write_bytes((self.inputs / "inputs.json").read_bytes())
        self.write_plan_overture()
        run(open_release, "--tag", tag, "--target", "abc")
        Hub.fail_uploads_of = {"berlin.overture.db"}
        code, printed = self.packs("--regions", "bayern,berlin,liechtenstein", "--index",
                                   self.root / "plan" / "index-v1.json", "--upload", "--tag", tag)
        self.assertIn("1 of 3 regions failed: berlin", str(code))
        self.assertEqual(sorted(Hub.releases[tag]["assets"]), [
            "bayern.openmaptiles.pmtiles", "bayern.overture.db", "bayern.search.db", "bayern.transit.pmtiles",
            "liechtenstein.openmaptiles.pmtiles", "liechtenstein.overture.db", "liechtenstein.search.db",
            "liechtenstein.transit.pmtiles",
        ])
        self.assertEqual(sorted(Hub.deleted), ["berlin.openmaptiles.pmtiles", "berlin.search.db",
                                               "berlin.transit.pmtiles"])
        self.assertEqual([p.name for p in (self.root / "out").iterdir()], ["packs.json"])

    def test_a_region_whose_overture_file_fails_is_not_uploaded_at_all(self):
        self.plan("--jobs", "1")
        tag = self.outputs()["tag"]
        (self.root / "plan" / "inputs.json").write_bytes((self.inputs / "inputs.json").read_bytes())
        self.write_plan_overture()
        run(open_release, "--tag", tag, "--target", "abc")
        self.no_overture = {"berlin"}
        code, printed = self.packs("--regions", "bayern,berlin,liechtenstein", "--index",
                                   self.root / "plan" / "index-v1.json", "--upload", "--tag", tag)
        self.assertIn("1 of 3 regions failed: berlin", str(code))
        self.assertIn("::error::berlin: berlin.overture.db could not be built", printed)
        self.assertNotIn("berlin.openmaptiles.pmtiles", Hub.uploads)
        self.assertNotIn("berlin.search.db", Hub.uploads)
        self.assertEqual(len(Hub.uploads), 8)
        self.assertEqual([p.name for p in (self.root / "out").iterdir()], ["packs.json"])

    def test_an_overture_build_that_breaks_in_any_way_fails_only_its_region(self):
        self.plan("--jobs", "1")
        (self.root / "plan" / "inputs.json").write_bytes((self.inputs / "inputs.json").read_bytes())
        self.write_plan_overture()

        def read_ov(duckdb_bin, parts, box, geometry=None, **_):
            if box[0] > 12.0:  # berlin bbox west=13.0
                raise RuntimeError("Parquet read failed")
            return []

        for patch in (mock.patch.object(overture, "build", REAL_OVERTURE_BUILD),
                      mock.patch.object(overture, "read_overture", read_ov)):
            patch.start()
            self.addCleanup(patch.stop)
        code, printed = self.packs("--regions", "bayern,berlin,liechtenstein", "--index",
                                   self.root / "plan" / "index-v1.json")
        self.assertIn("1 of 3 regions failed: berlin", str(code))
        self.assertIn("::error::berlin: berlin.overture.db could not be built: RuntimeError: Parquet read failed", printed)
        self.assertEqual(sorted(p.name for p in (self.root / "out").iterdir()), [
            "bayern.openmaptiles.pmtiles", "bayern.overture.db", "bayern.search.db", "bayern.transit.pmtiles",
            "liechtenstein.openmaptiles.pmtiles", "liechtenstein.overture.db", "liechtenstein.search.db",
            "liechtenstein.transit.pmtiles", "packs.json",
        ])

    def test_a_search_build_that_breaks_in_any_way_fails_only_its_region(self):
        self.plan("--jobs", "1")
        (self.root / "plan" / "inputs.json").write_bytes((self.inputs / "inputs.json").read_bytes())
        self.write_plan_overture()
        def read(extract):
            if "berlin" in Path(extract).name:
                raise RuntimeError("PBF error: unexpected EOF")
            return {"data": "2026-12-12T21:21:21Z", "places": [dict(name="Town", alt=None, osm_type=0, osm_id=1, key="place",
                                                                   value="town", lat=470_000_000, lon=80_000_000, line=0,
                                                                   address=None)],
                    "lines": [], "addresses": search.Spool(8), "details": []}

        # The real build, over a stand-in for the reading of the extract.
        for patch in (mock.patch.object(search, "build", REAL_SEARCH_BUILD), mock.patch.object(search, "read_extract", read)):
            patch.start()
            self.addCleanup(patch.stop)
        code, printed = self.packs("--regions", "bayern,berlin,liechtenstein", "--index",
                                   self.root / "plan" / "index-v1.json")
        self.assertIn("1 of 3 regions failed: berlin", str(code))
        self.assertIn("::error::berlin: berlin.search.db could not be built: RuntimeError: PBF error: unexpected EOF", printed)
        self.assertEqual(sorted(p.name for p in (self.root / "out").iterdir()), [
            "bayern.openmaptiles.pmtiles", "bayern.overture.db", "bayern.search.db", "bayern.transit.pmtiles",
            "liechtenstein.openmaptiles.pmtiles", "liechtenstein.overture.db", "liechtenstein.search.db",
            "liechtenstein.transit.pmtiles", "packs.json",
        ], "berlin's map is deleted, and liechtenstein was still built")
        self.assertEqual(sorted(p.name for p in (self.root / "work").glob("*.osm.pbf")), [])

    def test_a_job_run_again_builds_a_region_whose_search_or_overture_file_the_release_lacks(self):
        self.plan("--jobs", "1")
        tag = self.outputs()["tag"]
        (self.root / "plan" / "inputs.json").write_bytes((self.inputs / "inputs.json").read_bytes())
        self.write_plan_overture()
        run(open_release, "--tag", tag, "--target", "abc")
        facts = self.root / "facts" / "packs-1.json"
        args = ("--regions", "bayern,berlin", "--index", self.root / "plan" / "index-v1.json", "--facts", facts,
                "--upload", "--tag", tag, "--resume")
        self.assertEqual(self.packs(*args)[0], 0)
        del Hub.releases[tag]["assets"]["berlin.search.db"]
        self.searched, self.overtured = [], []
        code, printed = self.packs(*args)
        self.assertEqual(code, 0, printed)
        self.assertEqual(self.searched, ["berlin"])
        self.assertEqual(self.overtured, ["berlin"])
        self.assertIn("1/2 bayern: kept from an earlier attempt", printed)

        del Hub.releases[tag]["assets"]["berlin.overture.db"]
        self.searched, self.overtured = [], []
        code, printed = self.packs(*args)
        self.assertEqual(code, 0, printed)
        self.assertEqual(self.searched, ["berlin"])
        self.assertEqual(self.overtured, ["berlin"])
        self.assertIn("1/2 bayern: kept from an earlier attempt", printed)

    def test_the_log_names_what_each_file_holds(self):
        self.build("--regions", "liechtenstein", upload=False)
        code, printed = self.packs("--regions", "liechtenstein", "--index", self.root / "plan" / "index-v1.json")
        self.assertEqual(code, 0, printed)
        self.assertRegex(printed, r"1/1 liechtenstein: extract 0\.0 MB \(\d+ s\), openmaptiles 0\.0 MB \(7 tiles, \d+ s\), "
                                  r"search 0\.\d MB \(1 places, 0 addresses, 0 with details, 0 s\), "
                                  r"transit 0\.\d MB \(\d+ tiles, 1 routes, 1 stops, 0 s\), "
                                  r"overture 0\.\d MB \(1 places, 0 matched OSM, 1 with details, 0 s\), \d+ s")

    def test_without_overture_a_build_makes_only_map_and_search(self):
        plan = self.build("--regions", "liechtenstein", upload=False, with_overture=False)
        self.assertFalse(plan["overture"])
        self.assertEqual(self.outputs()["overture"], "false")
        self.assertEqual(self.overtured, [])
        self.assertEqual(sorted(p.name for p in (self.root / "out").iterdir()),
                         ["liechtenstein.openmaptiles.pmtiles", "liechtenstein.search.db", "liechtenstein.transit.pmtiles"])
        code, printed = self.finish()
        self.assertEqual(code, 0, printed)
        document = json.loads((self.root / "out" / "regions.unsigned.json").read_text())
        self.assertNotIn("overture", document["sources"])
        self.assertEqual(list(document["regions"][-1]["files"]), ["tiles", "search", "transit"])

    def test_without_search_and_transit_a_build_makes_only_the_map(self):
        self.plan("--regions", "liechtenstein", "--no-overture")
        (self.root / "plan" / "inputs.json").write_bytes((self.inputs / "inputs.json").read_bytes())
        code, printed = self.packs("--regions", "liechtenstein", "--index", self.root / "plan" / "index-v1.json",
                                   "--no-search", "--no-overture", "--no-transit")
        self.assertEqual(code, 0, printed)
        self.assertEqual(self.searched, [])
        self.assertEqual(self.transited, [])
        self.assertEqual(self.overtured, [])
        self.assertEqual(sorted(p.name for p in (self.root / "out").iterdir()),
                         ["liechtenstein.openmaptiles.pmtiles", "packs.json"])
        code, printed = run(build_finish, "--plan", self.root / "plan", "--facts", self.root / "out" / "packs.json",
                            "--out", self.root / "out", "--work", self.root / "work")
        self.assertEqual(code, 0, printed)
        document = json.loads((self.root / "out" / "regions.unsigned.json").read_text())
        self.assertNotIn("search", document["sources"])
        self.assertNotIn("transit", document["sources"])
        self.assertNotIn("overture", document["sources"])
        self.assertEqual(list(document["regions"][-1]["files"]), ["tiles"])

    def test_without_transit_a_build_makes_map_search_and_overture(self):
        self.plan("--regions", "liechtenstein")
        (self.root / "plan" / "inputs.json").write_bytes((self.inputs / "inputs.json").read_bytes())
        self.write_plan_overture()
        code, printed = self.packs("--regions", "liechtenstein", "--index", self.root / "plan" / "index-v1.json",
                                   "--no-transit")
        self.assertEqual(code, 0, printed)
        self.assertEqual(self.transited, [])
        self.assertEqual(self.searched, ["liechtenstein"])
        self.assertEqual(self.overtured, ["liechtenstein"])
        self.assertEqual(sorted(p.name for p in (self.root / "out").iterdir()), [
            "liechtenstein.openmaptiles.pmtiles", "liechtenstein.overture.db", "liechtenstein.search.db", "packs.json",
        ])

    def test_a_region_whose_transit_file_fails_is_not_uploaded_at_all(self):
        self.plan("--jobs", "1")
        tag = self.outputs()["tag"]
        (self.root / "plan" / "inputs.json").write_bytes((self.inputs / "inputs.json").read_bytes())
        self.write_plan_overture()
        run(open_release, "--tag", tag, "--target", "abc")
        self.no_transit = {"berlin"}
        code, printed = self.packs("--regions", "bayern,berlin,liechtenstein", "--index",
                                   self.root / "plan" / "index-v1.json", "--upload", "--tag", tag)
        self.assertIn("1 of 3 regions failed: berlin", str(code))
        self.assertIn("::error::berlin: berlin.transit.pmtiles could not be built", printed)
        self.assertNotIn("berlin.openmaptiles.pmtiles", Hub.uploads)
        self.assertNotIn("berlin.search.db", Hub.uploads)
        self.assertNotIn("berlin.transit.pmtiles", Hub.uploads)
        self.assertEqual(len(Hub.uploads), 8)
        self.assertEqual([p.name for p in (self.root / "out").iterdir()], ["packs.json"])

    def test_a_transit_build_that_breaks_in_any_way_fails_only_its_region(self):
        self.plan("--jobs", "1")
        (self.root / "plan" / "inputs.json").write_bytes((self.inputs / "inputs.json").read_bytes())
        self.write_plan_overture()

        def read_tr(extract):
            if "berlin" in Path(extract).name:
                raise RuntimeError("PBF error: truncated transit block")
            return {"data": "2026-12-12T21:21:21Z", "routes": {}, "way_routes": {}, "ways": {}, "stops": []}

        for patch in (mock.patch.object(transit, "build", REAL_TRANSIT_BUILD),
                      mock.patch.object(transit, "read_extract", read_tr)):
            patch.start()
            self.addCleanup(patch.stop)
        code, printed = self.packs("--regions", "bayern,berlin,liechtenstein", "--index",
                                   self.root / "plan" / "index-v1.json")
        self.assertIn("1 of 3 regions failed: berlin", str(code))
        self.assertIn("::error::berlin: berlin.transit.pmtiles could not be built: RuntimeError: PBF error: truncated",
                      printed)
        self.assertEqual(sorted(p.name for p in (self.root / "out").iterdir()), [
            "bayern.openmaptiles.pmtiles", "bayern.overture.db", "bayern.search.db", "bayern.transit.pmtiles",
            "liechtenstein.openmaptiles.pmtiles", "liechtenstein.overture.db", "liechtenstein.search.db",
            "liechtenstein.transit.pmtiles", "packs.json",
        ])

    def test_overture_requires_search_duplicates_and_matching_plan_info(self):
        code, _ = self.packs("--regions", "liechtenstein", "--index", self.index_file, "--no-search")
        self.assertIn("need search files", str(code))
        code, _ = self.packs("--regions", "liechtenstein", "--index", self.index_file, overture_dups=False)
        self.assertIn("need --overture-dups", str(code))
        self.plan("--regions", "liechtenstein")
        (self.root / "plan" / "inputs.json").write_bytes((self.inputs / "inputs.json").read_bytes())
        # Missing plan/overture.json when --plan is given and Overture is enabled
        code, _ = self.packs("--regions", "liechtenstein", "--index", self.root / "plan" / "index-v1.json")
        self.assertIn("could not read the plan's Overture info", str(code))
        self.write_plan_overture()
        self.overture_dups.write_text(self.overture_dups.read_text() + " ", encoding="utf-8")
        code, _ = self.packs("--regions", "liechtenstein", "--index", self.root / "plan" / "index-v1.json")
        self.assertIn("not the one the plan names", str(code))
        self.assertEqual(self.extract_downloads, [])

    def test_the_versatiles_builder_is_still_there_behind_its_flag(self):
        plan = self.build("--jobs", "2", builder="versatiles")
        self.assertTrue(plan["tag"].endswith("-europe-versatiles"))
        self.assertEqual(plan["builder"], "versatiles")
        self.assertFalse(plan["overture"])
        self.assertEqual(self.outputs()["overture"], "false")
        self.assertEqual(len(Hub.uploads), 8)
        self.assertEqual(self.extract_downloads, [], "no extract is downloaded")
        self.assertEqual(self.searched, [], "so there is no search file")
        self.assertEqual(self.overtured, [], "so there is no overture file")
        code, printed = self.finish("--upload")
        self.assertEqual(code, 0, printed)
        document = json.loads((self.root / "out" / "regions.unsigned.json").read_text())
        self.assertEqual(document["sources"]["tiles"]["schema"], "shortbread@1.1")
        self.assertEqual(release.builder_of(Hub.releases[plan["tag"]]), "versatiles")
        self.assertIn("4 regions, 11 files", Hub.releases[plan["tag"]]["body"])

    def test_packs_of_one_builder_never_go_into_a_release_of_the_other(self):
        plan = self.build("--jobs", "1")
        code, printed = self.packs("--regions", "berlin", "--index", self.root / "plan" / "index-v1.json",
                                   "--upload", "--tag", plan["tag"], builder="versatiles")
        self.assertIn("holds packs of the planetiler builder", str(code))
        (self.root / "facts" / "packs-1.json").write_text(json.dumps(
            dict(json.loads((self.root / "facts" / "packs-1.json").read_text()), builder="versatiles")))
        code, _ = self.finish()
        self.assertIn("holds packs of the versatiles builder, the plan planetiler", str(code))

    def test_no_tool_ever_gets_the_jobs_token(self):
        self.build("--regions", "liechtenstein")
        calls = [json.loads(line) for line in (self.root / "planetiler-calls").read_text().splitlines()]
        self.assertEqual(os.environ["GITHUB_TOKEN"], "ghs_job-token")
        self.assertEqual([call["token"] for call in calls], [None])
        self.assertEqual(calls[0]["poly"], ["liechtenstein", "1"])
        self.assertIn("--offline", calls[0]["args"])

    def test_the_boundaries_file_is_the_same_bytes_every_time(self):
        index = geofabrik.Index(support.small_index())
        listed, _ = index.selection("europe")
        first = build_finish.boundaries(listed, "europe", self.root)["sha256"]
        self.assertEqual(build_finish.boundaries(listed, "europe", self.root)["sha256"], first)

    def test_a_region_that_fails_does_not_stop_the_others_but_fails_the_job(self):
        self.plan()
        run(open_release, "--tag", self.outputs()["tag"], "--target", "abc")
        Hub.fail_uploads_of = {"berlin.openmaptiles.pmtiles"}
        code, printed = self.packs("--regions", "bayern,berlin,switzerland", "--index", self.root / "plan" / "index-v1.json",
                                   "--upload", "--tag", self.outputs()["tag"])
        self.assertIn("1 of 3 regions failed: berlin", str(code))
        self.assertIn("::error::berlin:", printed)
        facts = json.loads((self.root / "out" / "packs.json").read_text())["regions"]
        self.assertEqual(sorted(facts), ["bayern", "switzerland"])
        self.assertEqual([p.name for p in (self.root / "out").iterdir()], ["packs.json"],
                         "a pack whose upload failed does not stay on the disk")

    def test_a_pack_over_the_size_limit_fails_loudly(self):
        with mock.patch.object(cut.check_size, "__defaults__", (200,)):
            code, printed = self.packs("--regions", "switzerland", "--index", self.index_file)
        self.assertIn("1 of 1 regions failed: switzerland", str(code))
        self.assertIn("::error::switzerland: switzerland.openmaptiles.pmtiles is", printed)
        self.assertIn("must be under", printed)
        self.assertEqual([p.name for p in (self.root / "out").iterdir()], ["packs.json"])

    def test_a_build_with_a_missing_region_writes_no_manifest(self):
        plan = self.build("--jobs", "2")
        (self.root / "facts" / "packs-2.json").unlink()
        code, _ = self.finish("--upload")
        self.assertIn("planned regions were not built", str(code))
        self.assertNotIn("regions.unsigned.json", Hub.releases[plan["tag"]]["assets"])
        self.assertFalse((self.root / "out" / "regions.unsigned.json").exists())

    def test_a_release_that_lost_a_pack_gets_no_manifest(self):
        plan = self.build("--jobs", "2")
        del Hub.releases[plan["tag"]]["assets"]["berlin.openmaptiles.pmtiles"]
        code, printed = self.finish("--upload")
        self.assertIn("does not match release", str(code))
        self.assertIn("::error::berlin tiles: the release has no file berlin.openmaptiles.pmtiles", printed)
        self.assertNotIn("regions.unsigned.json", Hub.releases[plan["tag"]]["assets"])

    def test_packs_are_not_uploaded_without_an_open_release(self):
        code, _ = self.packs("--regions", "berlin", "--index", self.index_file, "--upload", "--tag", "2026-12-13-europe")
        self.assertIn("there is no release 2026-12-13-europe", str(code))
        code, _ = self.packs("--regions", "berlin", "--index", self.index_file, "--upload")
        self.assertIn("--upload needs --tag", str(code))
        code, _ = self.packs("--regions", "atlantis", "--index", self.index_file)
        self.assertIn("no region 'atlantis'", str(code))
        code, _ = run(build_packs, "--regions", "berlin", "--out", self.root / "out", "--work", self.root / "work")
        self.assertIn("needs --inputs", str(code))

    def published_since_the_plan(self, change):
        """A build's release, changed by `change` after its packs were built (a job run again later)."""
        plan = self.build("--jobs", "1")
        change(Hub.releases[plan["tag"]])
        uploads = len(Hub.uploads)
        return plan, uploads

    def test_a_job_run_again_never_writes_into_a_published_or_signed_release(self):
        """Re-running an old run's jobs does not run `plan` again: each job checks the release itself."""
        cases = {
            "is published": lambda r: r.update(prerelease=False),
            "is published (or a draft)": lambda r: r.update(draft=True),
            "has a signed regions.json": lambda r: r["assets"].update(
                {"regions.json": {"id": 999, "name": "regions.json", "state": "uploaded"}}),
        }
        for expected, change in cases.items():
            self.setUp()
            plan, uploads = self.published_since_the_plan(change)
            code, printed = self.packs("--regions", "berlin", "--index", self.root / "plan" / "index-v1.json",
                                       "--upload", "--tag", plan["tag"])
            self.assertIn(expected, str(code), printed)
            code, printed = self.finish("--upload")
            self.assertIn(expected, str(code), printed)
            self.assertEqual(len(Hub.uploads), uploads, f"{expected}: nothing was uploaded")
            self.assertEqual(Hub.deleted, [], f"{expected}: nothing was deleted")
            self.assertNotIn("world", " ".join(p.name for p in (self.root / "out").iterdir()),
                             "finish refuses before it cuts the world")

    def test_a_runner_that_does_not_reach_geofabrik_stops_trying_after_two_regions(self):
        self.plan()
        run(open_release, "--tag", self.outputs()["tag"], "--target", "abc")
        self.unreachable = {"bayern", "berlin"}
        code, printed = self.packs("--regions", "liechtenstein,bayern,berlin,switzerland", "--index",
                                   self.root / "plan" / "index-v1.json", "--upload", "--tag", self.outputs()["tag"])
        self.assertIn("3 of 4 regions failed: bayern, berlin, switzerland", str(code))
        self.assertIn("::error::bayern: the extract could not be downloaded", printed)
        self.assertIn("::error::switzerland: not tried: the extracts of 2 regions in a row could not be downloaded", printed)
        self.assertEqual(self.extract_downloads, ["liechtenstein"])

    def test_one_extract_that_cannot_be_downloaded_does_not_stop_the_job(self):
        self.plan()
        run(open_release, "--tag", self.outputs()["tag"], "--target", "abc")
        self.unreachable = {"bayern"}
        code, printed = self.packs("--regions", "bayern,berlin,switzerland", "--index",
                                   self.root / "plan" / "index-v1.json", "--upload", "--tag", self.outputs()["tag"])
        self.assertIn("1 of 3 regions failed: bayern", str(code))
        self.assertEqual(self.extract_downloads, ["berlin", "switzerland"])

    def test_only_regions_in_a_row_without_an_answer_stop_the_job(self):
        """A 404, an MD5 mismatch or a failed build is the region's problem, not the runner's."""
        self.plan()
        run(open_release, "--tag", self.outputs()["tag"], "--target", "abc")
        self.unreachable = {"bayern", "liechtenstein"}
        self.missing = {"berlin"}
        code, printed = self.packs("--regions", "bayern,berlin,liechtenstein,switzerland", "--index",
                                   self.root / "plan" / "index-v1.json", "--upload", "--tag", self.outputs()["tag"])
        self.assertIn("3 of 4 regions failed: bayern, berlin, liechtenstein", str(code))
        self.assertIn("::error::berlin: ", printed)
        self.assertIn("answered 404", printed)
        self.assertNotIn("not tried", printed)
        self.assertEqual(self.extract_downloads, ["switzerland"])

    def test_an_extract_that_keeps_failing_its_md5_check_fails_only_its_region(self):
        self.plan()
        run(open_release, "--tag", self.outputs()["tag"], "--target", "abc")
        self.bad_md5 = {"bayern", "berlin"}
        code, printed = self.packs("--regions", "bayern,berlin,switzerland", "--index",
                                   self.root / "plan" / "index-v1.json", "--upload", "--tag", self.outputs()["tag"])
        self.assertIn("2 of 3 regions failed: bayern, berlin", str(code))
        self.assertIn("does not match Geofabrik's MD5 sum, 2 times", printed)
        self.assertNotIn("not tried", printed)
        self.assertEqual(sorted(json.loads((self.root / "out" / "packs.json").read_text())["regions"]), ["switzerland"])

    def test_inputs_that_are_not_the_plans_stop_the_job_before_any_region(self):
        plan = self.build("--regions", "liechtenstein", upload=False)
        (self.inputs / "water_polygons.parquet").write_bytes(b"another day's water")
        code, _ = self.packs("--regions", "switzerland", "--index", self.root / "plan" / "index-v1.json")
        self.assertIn("water_polygons.parquet is not the one the plan names", str(code))
        self.assertEqual(self.extract_downloads, ["liechtenstein"])
        self.assertTrue(plan["test"])

    def test_overture_can_build_without_plan_discovering_release(self):
        code, printed = self.packs("--regions", "liechtenstein", "--index", self.index_file)
        self.assertEqual(code, 0, printed)
        self.assertEqual(self.overtured, ["liechtenstein"])
        self.assertTrue((self.root / "out" / "liechtenstein.overture.db").exists())


if __name__ == "__main__":
    unittest.main()
