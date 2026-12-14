import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import support
from regionpacks import cut, geofabrik, pmtiles, tools

OSM, LANDCOVER = cut.TILE_SETS


class PmtilesHeaderTest(unittest.TestCase):
    def test_header_and_metadata_are_read(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "a.pmtiles"
            path.write_bytes(support.pmtiles_bytes(support.OSM_METADATA, tiles=143))
            header, metadata = pmtiles.read(path)
        self.assertEqual((header.min_zoom, header.max_zoom, header.addressed_tiles), (0, 14, 143))
        self.assertEqual((header.tile_compression, header.internal_compression, header.tile_type), ("gzip", "gzip", "mvt"))
        self.assertTrue(header.clustered)
        self.assertAlmostEqual(header.bounds[0], 9.471078)
        self.assertEqual(metadata["tile_schema"], "shortbread@1.1")

    def test_files_that_are_not_pmtiles_3_are_refused(self):
        good = support.pmtiles_bytes(support.OSM_METADATA)
        cases = {
            "empty": b"",
            "other file": b"SQLite format 3\x00" + bytes(200),
            "version 2": support.pmtiles_bytes(support.OSM_METADATA, version=2),
            "cut short": good[:-4],
            "metadata damaged": good[:140] + b"\xff\xff\xff" + good[143:],
        }
        with tempfile.TemporaryDirectory() as folder:
            for name, data in cases.items():
                path = Path(folder) / "a.pmtiles"
                path.write_bytes(data)
                with self.assertRaises(pmtiles.PmtilesError, msg=name):
                    pmtiles.read(path)


class CheckPackTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name) / "x.osm-vector.pmtiles"

    def write(self, metadata=support.OSM_METADATA, **header):
        self.path.write_bytes(support.pmtiles_bytes(metadata, **header))
        return self.path

    def test_a_good_pack_gives_its_facts(self):
        facts = cut.check_pack(self.write(tiles=21060), OSM)
        self.assertEqual(facts["name"], "x.osm-vector.pmtiles")
        self.assertEqual(facts["size"], self.path.stat().st_size)
        self.assertEqual(facts["sha256"], tools.sha256_of(self.path))
        self.assertEqual(facts["tiles"], 21060)
        self.assertEqual(facts["kind"], "tiles")
        self.assertEqual(facts["source"], {"schema": "shortbread@1.1", "tool": "versatiles@5.17.1", "release": "2026-10-27"})
        self.assertEqual(facts["data"], "2026-10-19T00:00:04Z")

    def test_land_cover_has_no_data_date(self):
        facts = cut.check_pack(self.write(support.LANDCOVER_METADATA, max_zoom=10), LANDCOVER)
        self.assertEqual(facts["kind"], "landcover")
        self.assertEqual(facts["source"], {"schema": "versatiles/landcover@1.0", "tool": "versatiles@5.17.1",
                                           "release": "2026-11-02"})
        self.assertIsNone(facts["data"])

    def test_what_the_app_cannot_read_is_refused(self):
        cases = {
            "brotli tiles": dict(tile_compression=3),
            "plain directories": dict(internal_compression=1),
            "raster": dict(tile_type=2),
            "not clustered": dict(clustered=0),
            "zoom 13 only": dict(max_zoom=13),
            "starts at zoom 2": dict(min_zoom=2),
            "no tiles": dict(tiles=0),
        }
        for name, header in cases.items():
            with self.assertRaises(cut.PackError, msg=name):
                cut.check_pack(self.write(**header), OSM)

    def test_a_pack_that_does_not_name_its_planet_build_is_refused(self):
        for metadata in ({}, {"tile_schema": "shortbread@1.1"}, {"planetiler:buildtime": "2026-10-27T09:36:13Z"},
                         {"planetiler:buildtime": "2026-10-27T09:36:13Z", "tile_schema": "shortbread@1.1"}):
            with self.assertRaises(cut.PackError, msg=str(metadata)):
                cut.check_pack(self.write(metadata), OSM)


class SizeCheckTest(unittest.TestCase):
    def test_two_gib_and_more_fail_loudly(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "france.osm-vector.pmtiles"
            path.write_bytes(b"x")
            os.truncate(path, cut.MAX_FILE_BYTES)  # sparse: takes no disk
            with self.assertRaises(cut.PackError) as raised:
                cut.check_size(path)
            self.assertIn("france.osm-vector.pmtiles", str(raised.exception))
            self.assertIn("2147483648", str(raised.exception))
            self.assertIn("2 GiB", str(raised.exception))
            os.truncate(path, cut.MAX_FILE_BYTES - 1)
            self.assertEqual(cut.check_size(path), 2147483647)

    def test_an_empty_file_is_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "a.pmtiles"
            path.write_bytes(b"")
            with self.assertRaises(cut.PackError):
                cut.check_size(path)

    def test_a_pack_over_the_limit_is_refused_by_the_pack_check(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "big.osm-vector.pmtiles"
            path.write_bytes(support.pmtiles_bytes(support.OSM_METADATA))
            with mock.patch.object(cut, "MAX_FILE_BYTES", 100):
                with mock.patch.object(cut.check_size, "__defaults__", (100,)):
                    with self.assertRaises(cut.PackError) as raised:
                        cut.check_pack(path, OSM)
            self.assertIn("big.osm-vector.pmtiles", str(raised.exception))


class CutTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        self.versatiles, self.pmtiles = support.fake_tools(self.root)
        self.region = geofabrik.Index(support.small_index()).get("switzerland")
        sleep = mock.patch.object(cut, "sleep")
        self.sleep = sleep.start()
        self.addCleanup(sleep.stop)

    def calls(self):
        return (self.root / "calls").read_text().splitlines()

    def cut(self, tile_set=OSM):
        return cut.cut_region(self.versatiles, self.pmtiles, tile_set, self.region.feature(), self.region.bbox,
                              self.root / "out", self.root / "work", "https://planet.example")

    def test_a_region_is_cut_by_bbox_then_polygon_and_only_the_pack_stays(self):
        facts = self.cut()
        self.assertEqual(facts["name"], "switzerland.osm-vector.pmtiles")
        self.assertEqual(sorted(p.name for p in (self.root / "out").iterdir()), ["switzerland.osm-vector.pmtiles"])
        self.assertEqual(list((self.root / "work").iterdir()), [], "the bounding box cut and the polygon are deleted")
        call = self.calls()[0]
        self.assertIn("--bbox=6.0,45.8,10.5,47.8", call)
        self.assertIn("--min-zoom 0 --max-zoom 14 --compress gzip", call)
        self.assertIn("https://planet.example/osm-vector/osm-vector.versatiles", call)
        self.assertGreater(facts["bbox_cut_bytes"], 0)

    def test_land_cover_is_cut_to_zoom_10(self):
        facts = self.cut(LANDCOVER)
        self.assertEqual(facts["name"], "switzerland.landcover-vector.pmtiles")
        self.assertIn("--max-zoom 10", self.calls()[0])
        self.assertIn("/landcover-vector/landcover-vector.versatiles", self.calls()[0])

    def test_a_failed_read_is_tried_again(self):
        (self.root / "fail").write_text("2")
        with mock.patch("builtins.print") as printed:
            facts = self.cut()
        self.assertEqual(facts["tiles"], 7)
        self.assertEqual(len(self.calls()), 3)
        self.assertEqual([call.args[0] for call in self.sleep.call_args_list], [60.0, 120.0])
        self.assertTrue(all(line.args[0].startswith("::warning::") for line in printed.call_args_list))

    def test_three_failed_reads_fail_the_region_and_leave_nothing(self):
        (self.root / "fail").write_text("3")
        with mock.patch("builtins.print"), self.assertRaises(cut.PackError) as raised:
            self.cut()
        self.assertIn("failed 3 times", str(raised.exception))
        self.assertEqual(list((self.root / "out").iterdir()), [])
        self.assertEqual(list((self.root / "work").iterdir()), [])

    def test_a_pack_that_fails_its_check_is_deleted(self):
        with mock.patch.object(cut, "check_pack", side_effect=cut.PackError("too large")):
            with self.assertRaises(cut.PackError):
                self.cut()
        self.assertEqual(list((self.root / "out").iterdir()), [])

    def test_the_world_is_cut_whole_at_the_low_zooms(self):
        facts = cut.cut_world(self.versatiles, self.pmtiles, OSM, self.root / "out", "https://planet.example")
        self.assertEqual(facts["name"], "world.osm-vector.pmtiles")
        self.assertNotIn("--bbox", self.calls()[0])
        self.assertIn("--max-zoom 6", self.calls()[0])

    def test_file_names(self):
        self.assertEqual(cut.pack_name("us/california", OSM), "us-california.osm-vector.pmtiles")
        self.assertEqual(cut.pack_name("baden-wuerttemberg", LANDCOVER), "baden-wuerttemberg.landcover-vector.pmtiles")


class ToolsTest(unittest.TestCase):
    def test_a_tool_named_in_the_environment_must_be_the_pinned_version(self):
        with tempfile.TemporaryDirectory() as folder:
            versatiles, _ = support.fake_tools(Path(folder))
            with mock.patch.dict(os.environ, {"VERSATILES": str(versatiles)}):
                self.assertEqual(tools.tool("versatiles", Path(folder) / "tools"), versatiles)
            other = Path(folder) / "old"
            other.write_text("#!/bin/sh\necho versatiles 5.17.10\n")
            other.chmod(0o755)
            with mock.patch.dict(os.environ, {"VERSATILES": str(other)}):
                with self.assertRaises(tools.ToolError) as raised:
                    tools.tool("versatiles", Path(folder) / "tools")
            self.assertIn("5.17.1", str(raised.exception))

    def test_a_download_with_another_checksum_is_refused(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "source"
            source.write_bytes(b"not the tool")
            with self.assertRaises(tools.ToolError) as raised:
                tools.download(source.as_uri(), Path(folder) / "copy", "0" * 64)
            self.assertIn("expected " + "0" * 64, str(raised.exception))
            self.assertEqual(tools.download(source.as_uri(), Path(folder) / "copy", tools.sha256_of(source)).read_bytes(),
                             b"not the tool")

    def test_a_server_that_cannot_be_reached_is_tried_for_minutes(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "index-v1.json"
            source.write_bytes(b"{}")
            failures = [OSError(101, "Network is unreachable")] * 3
            real = tools.urllib.request.urlopen

            def flaky(request, timeout):
                if failures:
                    raise failures.pop()
                return real(request, timeout=timeout)

            with mock.patch.object(tools.urllib.request, "urlopen", flaky), mock.patch.object(tools, "sleep") as slept, \
                    mock.patch("builtins.print") as printed:
                tools.download(source.as_uri(), Path(folder) / "copy")
            self.assertEqual((Path(folder) / "copy").read_bytes(), b"{}")
            self.assertEqual([call.args[0] for call in slept.call_args_list], [10.0, 20.0, 40.0])
            self.assertEqual(printed.call_count, 3)

            with mock.patch.object(tools.urllib.request, "urlopen", side_effect=OSError(101, "Network is unreachable")), \
                    mock.patch.object(tools, "sleep") as slept, mock.patch("builtins.print"):
                with self.assertRaises(tools.ToolError) as raised:
                    tools.download("https://download.example/index-v1.json", Path(folder) / "copy")
            self.assertIn("in 6 tries", str(raised.exception))
            self.assertEqual(sum(call.args[0] for call in slept.call_args_list), 10 + 20 + 40 + 60 + 60)

    def test_an_error_answer_is_not_tried_again_but_a_server_error_is(self):
        import http.server
        import threading

        answers = {"/missing": [404], "/busy": [503, 503, 200]}
        seen = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                seen.append(self.path)
                code = answers[self.path].pop(0) if len(answers[self.path]) > 1 else answers[self.path][0]
                body = b"ok" if code == 200 else b"no"
                self.send_response(code)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = f"http://127.0.0.1:{server.server_address[1]}"
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(tools, "sleep") as slept, \
                mock.patch("builtins.print"):
            with self.assertRaises(tools.ToolError) as raised:
                tools.download(base + "/missing", Path(folder) / "a")
            self.assertTrue(raised.exception.answered)
            self.assertIn("answered 404", str(raised.exception))
            self.assertEqual((seen.count("/missing"), slept.call_count), (1, 0))
            self.assertEqual(tools.download(base + "/busy", Path(folder) / "b").read_bytes(), b"ok")
            self.assertEqual(seen.count("/busy"), 3)
            self.assertEqual(slept.call_count, 2)

    def test_pins_are_full_checksums_of_release_files(self):
        for name, pin in tools.PINNED.items():
            self.assertRegex(pin["sha256"], r"^[0-9a-f]{64}$", name)
            self.assertIn(f"v{pin['version']}/", pin["url"], name)
            self.assertTrue(pin["url"].startswith("https://github.com/"), name)

    def test_a_tool_never_gets_the_jobs_token(self):
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "ghs_secret", "GH_TOKEN": "ghp_secret", "KEEP": "yes"}):
            printed = tools.run([sys.executable, "-c",
                                 "import os; print(sorted(k for k in ('GITHUB_TOKEN', 'GH_TOKEN', 'KEEP') if k in os.environ))"])
        self.assertIn("['KEEP']", printed)
        self.assertNotIn("secret", printed)

    def test_a_failing_command_says_what_it_printed(self):
        with self.assertRaises(tools.ToolError) as raised:
            tools.run(["sh", "-c", "echo broken pipe >&2; exit 3"])
        self.assertIn("broken pipe", str(raised.exception))
        self.assertIn("failed with 3", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
