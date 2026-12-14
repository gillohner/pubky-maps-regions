import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import support
from regionpacks import cut, geofabrik, planetiler, tools

REAL_NATURAL_EARTH = planetiler.NATURAL_EARTH


class DescribeTest(unittest.TestCase):
    def test_an_openmaptiles_pack_names_its_schema_tool_and_data_date(self):
        source, data = planetiler.OPENMAPTILES.describe(support.OMT_METADATA)
        self.assertEqual(source, {"schema": "openmaptiles@3.16.0", "tool": "planetiler@0.11.2"})
        self.assertEqual(data, "2026-12-12T21:21:21Z")
        self.assertEqual((planetiler.OPENMAPTILES.kind, planetiler.OPENMAPTILES.max_zoom), ("tiles", 14))

    def test_a_pack_that_is_not_openmaptiles_or_has_no_data_date_is_refused(self):
        for broken, expected in (({"name": "Shortbread"}, "not OpenMapTiles"), ({"version": ""}, "not OpenMapTiles"),
                                 ({"planetiler:version": None}, "which Planetiler"),
                                 ({"planetiler:osm:osmosisreplicationtime": ""}, "how old")):
            with self.assertRaises(cut.PackError, msg=str(broken)) as raised:
                planetiler.OPENMAPTILES.describe(dict(support.OMT_METADATA, **broken))
            self.assertIn(expected, str(raised.exception))

    def test_the_pack_check_takes_planetiler_packs(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "liechtenstein.openmaptiles.pmtiles"
            path.write_bytes(support.pmtiles_bytes(support.OMT_METADATA, tiles=143))
            facts = cut.check_pack(path, planetiler.OPENMAPTILES)
            self.assertEqual((facts["kind"], facts["tiles"], facts["data"]), ("tiles", 143, "2026-12-12T21:21:21Z"))
            path.write_bytes(support.pmtiles_bytes(support.OMT_METADATA, max_zoom=13))
            with self.assertRaises(cut.PackError):
                cut.check_pack(path, planetiler.OPENMAPTILES)


class PolyTest(unittest.TestCase):
    def test_rings_holes_and_parts(self):
        outer = [[0, 0], [2, 0], [2, 2], [0, 0]]
        hole = [[0.5, 0.5], [1, 0.5], [1, 1], [0.5, 0.5]]
        feature = {"properties": {"id": "island"}, "geometry": {"type": "MultiPolygon", "coordinates": [
            [outer, hole], [[[5, 5], [6, 5], [6, 6], [5, 5]]]]}}
        lines = planetiler.poly_text(feature).splitlines()
        self.assertEqual(lines[0], "island")
        self.assertEqual([line for line in lines if not line.startswith(" ")], ["island", "1", "END", "!2", "END", "3", "END", "END"])
        self.assertEqual(lines[2:4], ["   0.0000000E+00   0.0000000E+00", "   2.0000000E+00   0.0000000E+00"])

    def test_a_region_of_the_index(self):
        region = geofabrik.Index(support.small_index()).get("switzerland")
        text = planetiler.poly_text(region.feature())
        self.assertTrue(text.startswith("switzerland\n1\n   6.0000000E+00   4.5800000E+01\n"))
        self.assertTrue(text.endswith("END\nEND\n"))


class MemoryTest(unittest.TestCase):
    def test_memory_follows_the_extract_within_a_runner(self):
        self.assertEqual(planetiler.memory_for(3_500_000), "2g")
        self.assertEqual(planetiler.memory_for(553_340_901), "2g")
        self.assertEqual(planetiler.memory_for(1_122_700_000), "3g")
        self.assertEqual(planetiler.memory_for(20_000_000_000), "8g")


class ExtractTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        self.source = self.root / "liechtenstein-latest.osm.pbf"
        self.source.write_bytes(b"osm data")
        sleep = mock.patch.object(planetiler, "sleep")
        self.slept = sleep.start()
        self.addCleanup(sleep.stop)

    def md5(self, text):
        Path(str(self.source) + ".md5").write_text(f"{text}  liechtenstein-latest.osm.pbf\n")

    def test_an_extract_that_matches_its_md5_sum_is_kept(self):
        self.md5(hashlib.md5(b"osm data").hexdigest())
        facts = planetiler.fetch_extract(self.source.as_uri(), self.root / "copy.osm.pbf")
        self.assertEqual(facts, {"size": 8, "sha256": hashlib.sha256(b"osm data").hexdigest()})
        self.assertFalse(Path(str(self.root / "copy.osm.pbf") + ".md5").exists())

    def test_a_sum_of_another_day_is_read_again_once_then_refused(self):
        self.md5("0" * 32)
        with self.assertRaises(cut.PackError) as raised:
            planetiler.fetch_extract(self.source.as_uri(), self.root / "copy.osm.pbf")
        self.assertIn("does not match Geofabrik's MD5 sum, 2 times", str(raised.exception))
        self.assertEqual([call.args[0] for call in self.slept.call_args_list], [60])

        calls = []
        real = tools.download

        def new_day(url, to, sha256=None, **options):
            calls.append(url)
            if url.endswith(".md5") and len(calls) > 1:
                self.md5(hashlib.md5(b"osm data").hexdigest())
            return real(url, to, sha256, **options)

        with mock.patch.object(tools, "download", new_day):
            facts = planetiler.fetch_extract(self.source.as_uri(), self.root / "copy.osm.pbf")
        self.assertEqual((facts["size"], len(calls)), (8, 4))


    def test_a_server_that_cannot_be_reached_and_one_that_answers_404_are_told_apart(self):
        def unreachable(url, to, sha256=None, **_):
            raise tools.ToolError(f"could not download {url} in 6 tries: [Errno 101] Network is unreachable")

        def missing(url, to, sha256=None, **_):
            error = tools.ToolError(f"{url}: the server answered 404 Not Found")
            error.answered = True
            raise error

        with mock.patch.object(tools, "download", unreachable), \
                mock.patch.object(planetiler, "reachability", lambda url: "download.example: 192.0.2.1 TimeoutError: timed out"):
            with self.assertRaises(planetiler.ExtractUnreachable) as raised:
                planetiler.fetch_extract("https://download.example/x.osm.pbf", self.root / "x.osm.pbf")
        self.assertIn("[download.example: 192.0.2.1 TimeoutError: timed out]", str(raised.exception))
        with mock.patch.object(tools, "download", missing):
            with self.assertRaises(tools.ToolError) as raised:
                planetiler.fetch_extract("https://download.example/x.osm.pbf", self.root / "x.osm.pbf")
        self.assertNotIsInstance(raised.exception, planetiler.ExtractUnreachable)


class ReachabilityTest(unittest.TestCase):
    def test_each_address_is_named_with_what_it_did(self):
        import socket

        server = socket.socket()
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        self.addCleanup(server.close)
        port = server.getsockname()[1]
        infos = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443)),
                 (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.2", 443))]

        real = socket.create_connection

        def connect(address, timeout):
            if address[0] == "127.0.0.2":
                raise TimeoutError("timed out")
            return real(("127.0.0.1", port), timeout=timeout)

        resolve = socket.getaddrinfo
        with mock.patch.object(socket, "getaddrinfo",
                               lambda host, *a, **k: infos if host == "download.example" else resolve(host, *a, **k)), \
                mock.patch.object(socket, "create_connection", connect):
            text = planetiler.reachability("https://download.example/x.osm.pbf", timeout=1)
        self.assertEqual(text, "download.example: 127.0.0.1 connects; 127.0.0.2 TimeoutError: timed out")


class InputsTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        self.served, pins, _ = support.fake_inputs(self.root / "served")
        served_pins = [((self.served / "natural_earth" / url.rsplit("/", 1)[-1]).as_uri(), size, sha)
                       for url, size, sha in pins]
        for patch in (mock.patch.object(planetiler, "NATURAL_EARTH", tuple(served_pins)),
                      mock.patch.object(planetiler, "WATER_POLYGONS_URL", (self.served / "water_polygons.parquet").as_uri()),
                      mock.patch.object(planetiler, "LAKE_CENTERLINES_URL", (self.served / "lake_centerline.parquet").as_uri())):
            patch.start()
            self.addCleanup(patch.stop)
        self.downloads = []
        real = tools.download

        def counted(url, to, sha256=None, **options):
            self.downloads.append(url.rsplit("/", 1)[-1])
            return real(url, to, sha256, **options)

        patch = mock.patch.object(tools, "download", counted)
        patch.start()
        self.addCleanup(patch.stop)

    def test_inputs_are_downloaded_once_and_checked(self):
        out = self.root / "inputs"
        facts = planetiler.fetch_inputs(out, log=lambda line: None)
        self.assertEqual(sorted(self.downloads), ["lake_centerline.parquet", "ne_10m_lakes.zip", "ne_110m_ocean.zip",
                                                  "water_polygons.parquet"])
        self.assertEqual(facts["water-polygons"]["sha256"], tools.sha256_of(self.served / "water_polygons.parquet"))
        self.assertEqual(facts["natural-earth"]["files"], 2)
        self.assertEqual(json.loads((out / "inputs.json").read_text()), facts)
        planetiler.check_inputs(out, facts)

        self.downloads.clear()
        self.assertEqual(planetiler.fetch_inputs(out, log=lambda line: None), facts)
        self.assertEqual(self.downloads, [], "a folder restored from the cache is not downloaded again")

    def test_a_natural_earth_file_that_is_not_the_pinned_one_is_refused(self):
        (self.served / "natural_earth" / "ne_10m_lakes.zip").write_bytes(b"changed upstream")
        with self.assertRaises(tools.ToolError) as raised:
            planetiler.fetch_inputs(self.root / "inputs", log=lambda line: None)
        self.assertIn("ne_10m_lakes.zip has SHA-256", str(raised.exception))

    def test_a_copy_that_is_not_the_plans_is_refused(self):
        out = self.root / "inputs"
        facts = planetiler.fetch_inputs(out, log=lambda line: None)
        cases = {
            "water_polygons.parquet is not the one the plan names":
                lambda: (out / "water_polygons.parquet").write_bytes(b"tomorrow's water"),
            "lake_centerline.parquet is missing": lambda: (out / "lake_centerline.parquet").unlink(),
            "ne_110m_ocean.zip is not the one the plan names":
                lambda: (out / "natural_earth" / "ne_110m_ocean.zip").write_bytes(b"x"),
        }
        for expected, change in cases.items():
            for file in ("water_polygons.parquet", "lake_centerline.parquet"):
                (out / file).write_bytes((self.served / file).read_bytes())
            for path in (self.served / "natural_earth").iterdir():
                (out / "natural_earth" / path.name).write_bytes(path.read_bytes())
            change()
            with self.assertRaises(cut.PackError, msg=expected) as raised:
                planetiler.check_inputs(out, facts)
            self.assertIn(expected, str(raised.exception))
        with self.assertRaises(cut.PackError) as raised:
            planetiler.check_inputs(out, dict(facts, **{"natural-earth": {"sha256": "0" * 64}}))
        self.assertIn("other Natural Earth files than this code pins", str(raised.exception))

    def test_the_real_pins_are_natural_earth_on_its_own_server(self):
        real = REAL_NATURAL_EARTH
        self.assertEqual(len(real), 22)
        for url, size, sha256 in real:
            self.assertRegex(url, r"^https://naciscdn\.org/naturalearth/(10m|110m|50m)/(cultural|physical)/ne_\w+\.zip$")
            self.assertGreater(size, 0)
            self.assertRegex(sha256, r"^[0-9a-f]{64}$")


class BuildTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        self.tool = support.fake_planetiler(self.root)
        self.inputs, _, _ = support.fake_inputs(self.root / "inputs")
        self.extract = self.root / "switzerland.osm.pbf"
        self.extract.write_bytes(b"osm data")
        self.region = geofabrik.Index(support.small_index()).get("switzerland")

    def build(self):
        return planetiler.build_region(self.tool, self.region.feature(), self.extract, self.inputs, self.root / "out",
                                       self.root / "work", threads=4)

    def test_a_region_is_built_offline_and_only_its_pack_stays(self):
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "ghs_job-token"}):
            facts = self.build()
        self.assertEqual(facts["name"], "switzerland.openmaptiles.pmtiles")
        self.assertEqual([p.name for p in (self.root / "out").iterdir()], ["switzerland.openmaptiles.pmtiles"])
        self.assertEqual(list((self.root / "work").iterdir()), [], "the polygon and the temporary files are deleted")
        call = json.loads((self.root / "planetiler-calls").read_text())
        args = call["args"]
        self.assertIsNone(call["token"])
        for expected in ("--offline", "--force", "--threads=4", "--memory=2g", f"--osm-path={self.extract}",
                         f"--natural-earth-path={self.inputs / 'natural_earth'}"):
            self.assertIn(expected, args)
        self.assertEqual(call["poly"], ["switzerland", "1"])

    def test_a_failed_build_leaves_nothing(self):
        (self.root / "planetiler-fail").write_text("1")
        with self.assertRaises(cut.PackError) as raised:
            self.build()
        self.assertIn("out of memory", str(raised.exception))
        self.assertEqual(list((self.root / "out").iterdir()), [])
        self.assertEqual(list((self.root / "work").iterdir()), [])

    def test_the_pinned_planetiler_is_the_linux_launcher(self):
        pin = tools.PINNED["planetiler"]
        self.assertEqual(pin["version"], "0.11.2")
        self.assertTrue(pin["url"].endswith("/v0.11.2/planetiler_linux_amd64.tar.gz"))
        with mock.patch.dict(os.environ, {"PLANETILER": str(self.tool)}):
            self.assertEqual(tools.tool("planetiler", self.root / "tools"), self.tool)


if __name__ == "__main__":
    unittest.main()
