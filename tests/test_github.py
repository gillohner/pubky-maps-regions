import json
import tempfile
import unittest
from pathlib import Path

import support
from regionpacks import github, manifest, release, tools

SECRET = "ghs_this-token-must-never-be-printed"


class FakeHub:
    """Answers GitHub's API from a list: each entry is (method, url part, status, headers, body)."""

    def __init__(self, answers):
        self.answers = list(answers)
        self.calls = []
        self.slept = []
        self.logged = []

    def transport(self, method, url, headers, body, timeout):
        data = body.read() if hasattr(body, "read") else body
        self.calls.append((method, url, dict(headers), data))
        if not self.answers:
            raise AssertionError(f"unexpected call {method} {url}")
        want_method, part, status, answer_headers, answer = self.answers.pop(0)
        assert method == want_method and part in url, f"expected {want_method} {part}, got {method} {url}"
        if isinstance(status, Exception):
            raise status
        raw = answer if isinstance(answer, bytes) else json.dumps(answer).encode()
        return status, answer_headers, raw

    def hub(self, token=SECRET):
        return github.GitHub(support.REPO, token, transport=self.transport, sleep=self.slept.append,
                             now=lambda: 1000.0, log=self.logged.append)


class RequestTest(unittest.TestCase):
    def test_the_token_is_sent_and_never_logged(self):
        fake = FakeHub([("GET", "/releases/tags/t", 500, {}, b"oops"), ("GET", "/releases/tags/t", 200, {}, {"id": 7})])
        self.assertEqual(fake.hub().release_by_tag("t"), {"id": 7})
        self.assertEqual(fake.calls[0][2]["Authorization"], f"Bearer {SECRET}")
        self.assertIn("pubky-maps-regions", fake.calls[0][2]["User-Agent"])
        self.assertEqual(fake.slept, [15.0])
        self.assertNotIn(SECRET, " ".join(fake.logged))

    def test_without_a_token_no_authorization_is_sent(self):
        fake = FakeHub([("GET", "/releases/tags/t", 404, {}, {"message": "Not Found"})])
        self.assertIsNone(fake.hub(token=None).release_by_tag("t"))
        self.assertNotIn("Authorization", fake.calls[0][2])

    def test_a_rate_limit_is_waited_out(self):
        fake = FakeHub([
            ("GET", "/assets", 403, {"retry-after": "30"}, {"message": "secondary rate limit"}),
            ("GET", "/assets", 429, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1100"}, {"message": "limit"}),
            ("GET", "/assets", 200, {}, []),
        ])
        self.assertEqual(fake.hub().assets(1), [])
        self.assertEqual(fake.slept, [31.0, 105.0])

    def test_a_refusal_that_is_no_rate_limit_fails_at_once(self):
        fake = FakeHub([("GET", "/assets", 403, {}, {"message": "Resource not accessible by integration"})])
        with self.assertRaises(github.GitHubError) as raised:
            fake.hub().assets(1)
        self.assertEqual(raised.exception.status, 403)
        self.assertEqual(fake.slept, [])
        self.assertNotIn(SECRET, str(raised.exception))

    def test_network_errors_are_tried_five_times(self):
        fake = FakeHub([("GET", "/assets", ConnectionResetError("reset"), {}, b"")] * 5)
        with self.assertRaises(github.GitHubError) as raised:
            fake.hub().assets(1)
        self.assertIn("failed 5 times", str(raised.exception))
        self.assertEqual(fake.slept, [15.0, 30.0, 45.0, 60.0])

    def test_every_page_of_files_is_read(self):
        page = [{"id": n, "name": f"f{n}"} for n in range(100)]
        fake = FakeHub([("GET", "page=1", 200, {}, page), ("GET", "page=2", 200, {}, page[:17])])
        self.assertEqual(len(fake.hub().assets(1)), 117)
        fake = FakeHub([("GET", "page=1", 200, {}, page), ("GET", "page=2", 200, {}, [])])
        self.assertEqual(len(fake.hub().assets(1)), 100, "exactly one full page")

    def test_a_rate_limit_longer_than_an_hour_fails(self):
        fake = FakeHub([("GET", "/assets", 403, {"retry-after": "7200"}, {"message": "rate limit"})])
        with self.assertRaises(github.GitHubError) as raised:
            fake.hub().assets(1)
        self.assertIn("rate limited for 7201 s", str(raised.exception))
        self.assertEqual(fake.slept, [])

    def test_a_body_cut_short_is_tried_again(self):
        import http.client

        fake = FakeHub([("GET", "/assets", http.client.IncompleteRead(b"[{"), {}, b""), ("GET", "/assets", 200, {}, [])])
        self.assertEqual(fake.hub().assets(1), [])
        self.assertEqual(fake.slept, [15.0])

    def test_recent_releases(self):
        fake = FakeHub([("GET", "/repos/someone/regions/releases?per_page=30", 200, {}, [{"tag_name": "a"}])])
        self.assertEqual(fake.hub().recent_releases(), [{"tag_name": "a"}])

    def test_a_repository_must_be_owner_and_name(self):
        for wrong in ("regions", "a/b/c", "/b", "a/"):
            with self.assertRaises(github.GitHubError):
                github.GitHub(wrong)


class UploadTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name) / "switzerland.osm-vector.pmtiles"
        self.path.write_bytes(b"tiles" * 1000)
        self.sha = tools.sha256_of(self.path)
        self.stored = {"id": 5, "name": self.path.name, "size": 5000, "state": "uploaded", "digest": f"sha256:{self.sha}"}

    def test_an_upload_sends_the_file_and_checks_what_github_stored(self):
        fake = FakeHub([("POST", "uploads.github.com", 201, {}, self.stored)])
        asset = fake.hub().upload_asset(9, self.path, self.sha)
        self.assertEqual(asset["id"], 5)
        method, url, headers, body = fake.calls[0]
        self.assertTrue(url.endswith("/repos/someone/regions/releases/9/assets?name=switzerland.osm-vector.pmtiles"))
        self.assertEqual((headers["Content-Length"], headers["Content-Type"]), ("5000", "application/octet-stream"))
        self.assertEqual(body, b"tiles" * 1000)

    def test_a_file_of_the_same_name_is_replaced(self):
        fake = FakeHub([
            ("POST", "uploads.github.com", 422, {}, {"errors": [{"code": "already_exists"}]}),
            ("GET", "/releases/9/assets", 200, {}, [{"id": 4, "name": self.path.name}, {"id": 3, "name": "other"}]),
            ("DELETE", "/releases/assets/4", 204, {}, b""),
            ("POST", "uploads.github.com", 201, {}, self.stored),
        ])
        self.assertEqual(fake.hub().upload_asset(9, self.path, self.sha)["id"], 5)
        self.assertEqual(fake.slept, [])

    def test_a_file_github_stored_differently_is_uploaded_again_then_refused(self):
        wrong = dict(self.stored, digest="sha256:" + "0" * 64)
        delete = ("DELETE", "/releases/assets/5", 204, {}, b"")
        upload = ("POST", "uploads.github.com", 201, {}, wrong)
        fake = FakeHub([upload, delete, upload, delete, upload, delete])
        with self.assertRaises(github.GitHubError) as raised:
            fake.hub().upload_asset(9, self.path, self.sha)
        self.assertIn("failed 3 times", str(raised.exception))
        self.assertIn("0" * 64, str(raised.exception))
        self.assertEqual(fake.answers, [], "the wrong file is deleted after the last try too")

    def test_a_short_upload_is_not_accepted(self):
        short = dict(self.stored, size=4999, digest=None)
        fake = FakeHub([("POST", "uploads", 201, {}, short), ("DELETE", "/releases/assets/5", 204, {}, b""),
                        ("POST", "uploads", 201, {}, dict(self.stored, digest=None))])
        self.assertEqual(fake.hub().upload_asset(9, self.path, self.sha)["size"], 5000)

    def test_an_upload_github_refuses_leaves_no_file_behind(self):
        refused = ("POST", "uploads", 400, {}, {"message": "Bad Size"})
        listing = ("GET", "/releases/9/assets", 200, {}, [{"id": 8, "name": self.path.name}, {"id": 3, "name": "other"}])
        delete = ("DELETE", "/releases/assets/8", 204, {}, b"")
        fake = FakeHub([refused, listing, delete] * 3)
        with self.assertRaises(github.GitHubError) as raised:
            fake.hub().upload_asset(9, self.path, self.sha)
        self.assertIn("HTTP 400", str(raised.exception))
        self.assertEqual(fake.answers, [])
        self.assertEqual(fake.slept, [10.0, 20.0])

    def test_a_name_that_stays_taken_fails_without_deleting_at_the_end(self):
        taken = ("POST", "uploads", 422, {}, {"errors": [{"code": "already_exists"}]})
        listing = ("GET", "/releases/9/assets", 200, {}, [{"id": 4, "name": self.path.name}])
        delete = ("DELETE", "/releases/assets/4", 204, {}, b"")
        fake = FakeHub([taken, listing, delete, taken, listing, delete, taken])
        with self.assertRaises(github.GitHubError) as raised:
            fake.hub().upload_asset(9, self.path, self.sha)
        self.assertIn("already there", str(raised.exception))
        self.assertEqual(fake.answers, [])

    def test_a_broken_connection_is_tried_again_with_the_whole_file(self):
        fake = FakeHub([("POST", "uploads", BrokenPipeError("pipe"), {}, b""), ("POST", "uploads", 201, {}, self.stored)])
        fake.hub().upload_asset(9, self.path, self.sha)
        self.assertEqual(fake.calls[1][3], b"tiles" * 1000)


class OpenReleaseTest(unittest.TestCase):
    def test_a_missing_release_is_made_as_a_pre_release(self):
        fake = FakeHub([("GET", "/releases/tags/2026-12-13-europe", 404, {}, {}),
                        ("POST", "/repos/someone/regions/releases", 201, {}, {"id": 1, "prerelease": True})])
        release.open_release(fake.hub(), "2026-12-13-europe", "abc123", log=fake.logged.append)
        sent = json.loads(fake.calls[1][3])
        self.assertEqual((sent["tag_name"], sent["target_commitish"], sent["prerelease"], sent["make_latest"]),
                         ("2026-12-13-europe", "abc123", True, "false"))
        self.assertEqual(sent["name"], "Region packs 2026-12-13-europe")
        self.assertFalse(release.is_test(sent))

    def test_a_test_build_is_named_so_and_never_shares_a_release_with_a_full_build(self):
        fake = FakeHub([("GET", "/releases/tags/t", 404, {}, {}), ("POST", "/releases", 201, {}, {"id": 1})])
        release.open_release(fake.hub(), "t", "abc", test=True, log=fake.logged.append)
        sent = json.loads(fake.calls[1][3])
        self.assertEqual(sent["name"], "Test build t")
        self.assertTrue(release.is_test(sent))
        self.assertEqual(release.builder_of(sent), "planetiler")
        for name, test in (("Test build t", False), ("Region packs t", True)):
            fake = FakeHub([("GET", "/releases/tags/t", 200, {},
                             {"id": 1, "prerelease": True, "name": name, "body": release.open_body("planetiler")})])
            with self.assertRaises(github.GitHubError) as raised:
                release.open_release(fake.hub(), "t", "abc", test=test, log=fake.logged.append)
            self.assertIn("needs another tag", str(raised.exception))

    def test_a_file_listed_before_is_deleted_with_one_request_before_its_upload(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "berlin.osm-vector.pmtiles"
            path.write_bytes(b"new")
            sha = tools.sha256_of(path)
            stored = {"id": 6, "name": path.name, "size": 3, "state": "uploaded", "digest": f"sha256:{sha}"}
            fake = FakeHub([("DELETE", "/releases/assets/44", 204, {}, b""), ("POST", "uploads", 201, {}, stored)])
            replaces = {path.name: 44, "other": 45}
            release.upload(fake.hub(), {"id": 9}, path, sha, log=fake.logged.append, replaces=replaces)
            self.assertEqual(replaces, {"other": 45})
            fake = FakeHub([("POST", "uploads", 201, {}, stored)])
            release.upload(fake.hub(), {"id": 9}, path, sha, log=fake.logged.append, replaces=replaces)

    def open(self, existing, assets=None, **options):
        answers = [("GET", "/releases/tags/t", 200, {}, existing)]
        if assets is not None:
            answers.append(("GET", "/releases/1/assets", 200, {}, assets))
        fake = FakeHub(answers)
        return release.open_release(fake.hub(), "t", "abc", log=fake.logged.append, **options)

    def test_an_open_pre_release_is_used_again(self):
        mine = {"id": 1, "prerelease": True, "draft": False, "body": release.open_body("planetiler")}
        self.assertEqual(self.open(mine, [{"name": "regions.unsigned.json"}])["id"], 1)

    def test_a_release_of_the_other_builder_is_refused(self):
        theirs = {"id": 1, "tag_name": "t", "prerelease": True, "draft": False, "body": release.open_body("versatiles")}
        with self.assertRaises(github.GitHubError) as raised:
            self.open(theirs)
        self.assertIn("holds packs of the versatiles builder: a build with planetiler needs another tag", str(raised.exception))
        self.assertEqual(self.open(theirs, [], builder="versatiles")["id"], 1)
        older = {"id": 1, "prerelease": True, "draft": False, "body": "Region packs, made before the builder line"}
        self.assertEqual(release.builder_of(older), "versatiles")
        with self.assertRaises(github.GitHubError):
            self.open(older)

    def test_a_published_release_is_refused(self):
        fake = FakeHub([("GET", "/releases/tags/t", 200, {}, {"id": 1, "prerelease": False, "draft": False})])
        with self.assertRaises(github.GitHubError) as raised:
            release.open_release(fake.hub(), "t", "abc", log=fake.logged.append)
        self.assertIn("published", str(raised.exception))

    def test_a_signed_release_is_refused(self):
        mine = {"id": 1, "prerelease": True, "draft": False, "body": release.open_body("planetiler")}
        with self.assertRaises(github.GitHubError) as raised:
            self.open(mine, [{"name": "regions.json"}])
        self.assertIn("signed", str(raised.exception))

    def test_tags_that_would_break_an_address_are_refused(self):
        for wrong in ("", "a b", "a/b", "../x", "latest", "x" * 101, "-x", "ä"):
            with self.assertRaises(github.GitHubError, msg=wrong):
                release.check_tag(wrong)
        self.assertEqual(release.check_tag("2026-12-13-europe-test"), "2026-12-13-europe-test")


class CompareTest(unittest.TestCase):
    def setUp(self):
        self.manifest = support.built_manifest()
        self.assets = support.assets_of(self.manifest)

    def compare(self, assets=None, document=None, hash_url=None, tag=support.TAG):
        def no_download(url):
            raise AssertionError(f"downloaded {url}")

        return release.compare(document or self.manifest, self.assets if assets is None else assets,
                               support.REPO, tag, hash_url or no_download)

    def asset(self, name):
        return next(a for a in self.assets if a["name"] == name)

    def test_a_release_that_holds_exactly_the_manifests_files_matches(self):
        self.assertEqual(self.compare(), ([], []))

    def test_each_difference_is_found(self):
        name = "switzerland.openmaptiles.pmtiles"
        cases = {
            "the release has no file": lambda: self.assets.remove(self.asset(name)),
            "bytes in the release": lambda: self.asset(name).update(size=999),
            "has SHA-256": lambda: self.asset(name).update(digest="sha256:" + "0" * 64),
            "not fully uploaded": lambda: self.asset(name).update(state="new"),
        }
        for expected, change in cases.items():
            self.setUp()
            change()
            problems, _ = self.compare()
            self.assertEqual(len(problems), 1, expected)
            self.assertIn(expected, problems[0])
            self.assertIn("switzerland tiles", problems[0])

    def test_addresses_outside_the_release_are_refused(self):
        problems, _ = self.compare(tag="2026-11-13-europe")
        self.assertEqual(len(problems), len(self.assets))
        self.manifest["regions"][-1]["files"]["tiles"]["url"] = "https://evil.example/switzerland.openmaptiles.pmtiles"
        problems, _ = self.compare()
        self.assertEqual(len(problems), 1)
        self.assertIn("is not a file of release", problems[0])

    def test_a_file_without_a_digest_is_downloaded_and_hashed(self):
        swiss = self.manifest["regions"][-1]["files"]["tiles"]
        self.asset("switzerland.openmaptiles.pmtiles")["digest"] = None
        asked = []

        def hash_url(url):
            asked.append(url)
            return swiss["size"], swiss["sha256"]

        problems, notes = self.compare(hash_url=hash_url)
        self.assertEqual((problems, asked), ([], [swiss["url"]]))
        self.assertIn("1 files had no SHA-256 from GitHub", notes[0])
        problems, _ = self.compare(hash_url=lambda url: (swiss["size"], "f" * 64))
        self.assertIn("has SHA-256 " + "f" * 64, problems[0])
        problems, _ = self.compare(hash_url=lambda url: (3, swiss["sha256"]))
        self.assertIn("downloads as 3 bytes", problems[0])

    def test_other_files_of_the_release_are_only_noted(self):
        self.assets += [{"name": "regions.unsigned.json"}, {"name": "regions.json"}, {"name": "old.osm-vector.pmtiles"}]
        problems, notes = self.compare()
        self.assertEqual(problems, [])
        self.assertEqual(notes, ["1 files of the release are not in the manifest: old.osm-vector.pmtiles"])

    def test_totals_and_release_text(self):
        numbers = release.totals(self.manifest)
        self.assertEqual((numbers["regions"], numbers["headings"], numbers["files"]), (4, 2, 7))
        self.assertEqual(numbers["bytes"], 300 + 5000 + 4000 + 4 * 1000)
        self.assertEqual(numbers["largest"]["file"], "world.osm-vector.pmtiles")
        text = release.describe(self.manifest, "planetiler")
        self.assertIn("4 regions, 7 files", text)
        self.assertIn("built with planetiler 0.11.2 from each region's OpenStreetMap extract (Geofabrik, data of 2026-12-12)", text)
        self.assertIn("openmaptiles 3.16.0 schema", text)
        self.assertIn("© OpenMapTiles", text)
        self.assertIn("© OpenStreetMap contributors", text)
        self.assertIn("ESA WorldCover", text)
        self.assertTrue(text.endswith("Builder: planetiler\n"))
        self.assertEqual(release.builder_of({"body": text}), "planetiler")
        old = release.describe(support.built_manifest(builder="versatiles"), "versatiles")
        self.assertIn("4 regions, 11 files", old)
        self.assertIn("OpenStreetMap data of 2026-10-19", old)
        self.assertIn("Land cover: VersaTiles `landcover-vector` built 2026-11-02", old)
        self.assertEqual(release.builder_of({"body": old}), "versatiles")
        edited = text.replace("\n", "\r\n") + "\r\nA note added in GitHub's form.\r\n"
        self.assertEqual(release.builder_of({"body": edited}), "planetiler", "text saved from the web form")

    def test_digest_field(self):
        self.assertEqual(github.digest_sha256({"digest": "sha256:" + "AB" * 32}), "ab" * 32)
        for missing in ({}, {"digest": None}, {"digest": "md5:abc"}, {"digest": "sha256:abc"}):
            self.assertIsNone(github.digest_sha256(missing))


class RealSocketTest(unittest.TestCase):
    """The parts that talk HTTP, against a server on this machine."""

    def setUp(self):
        import http.server
        import threading

        test = self
        test.requests = []
        test.cut_short = 0

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def answer(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length)
                test.requests.append((self.command, self.path, dict(self.headers), body))
                if self.path == "/missing":
                    data = b'{"message":"Not Found"}'
                    self.send_response(404)
                elif self.path == "/big":
                    data = b"x" * 5000
                    self.send_response(200)
                else:
                    data = b'{"ok":true}'
                    self.send_response(200)
                self.send_header("X-RateLimit-Remaining", "59")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                if test.cut_short > 0:
                    test.cut_short -= 1
                    self.wfile.write(data[:3])
                    self.connection.close()
                    return
                self.wfile.write(data)

            do_GET = do_POST = answer

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def test_transport_gives_status_headers_and_body_also_for_errors(self):
        status, headers, body = github.urllib_transport("GET", self.base + "/x", {"User-Agent": "t"}, None, 10)
        self.assertEqual((status, headers["x-ratelimit-remaining"], body), (200, "59", b'{"ok":true}'))
        status, _, body = github.urllib_transport("GET", self.base + "/missing", {}, None, 10)
        self.assertEqual((status, json.loads(body)["message"]), (404, "Not Found"))

    def test_transport_sends_a_file_with_its_length(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "pack"
            path.write_bytes(b"tiles" * 20000)
            with path.open("rb") as file:
                status, _, _ = github.urllib_transport(
                    "POST", self.base + "/upload", {"Content-Length": "100000", "Content-Type": "application/octet-stream"},
                    file, 10)
        method, _, headers, body = self.requests[0]
        self.assertEqual((status, method, headers["Content-Length"], len(body)), (200, "POST", "100000", 100000))
        self.assertNotIn("Transfer-Encoding", headers)

    def test_fetch_and_hash_url(self):
        import hashlib

        self.assertEqual(github.fetch(self.base + "/x"), b'{"ok":true}')
        self.assertEqual(github.hash_url(self.base + "/big"), (5000, hashlib.sha256(b"x" * 5000).hexdigest()))
        with self.assertRaises(github.GitHubError) as raised:
            github.fetch(self.base + "/big", limit=100)
        self.assertIn("larger than 100 bytes", str(raised.exception))
        self.assertIn("pubky-maps-regions", self.requests[0][2]["User-Agent"])
        self.assertNotIn("Authorization", self.requests[0][2])

    def test_a_download_cut_short_is_tried_again_and_a_missing_file_fails(self):
        slept = []
        self.cut_short = 2
        self.assertEqual(github.hash_url(self.base + "/big", sleep=slept.append)[0], 5000)
        self.assertEqual(slept, [10.0, 20.0])
        with self.assertRaises(github.GitHubError) as raised:
            github.fetch(self.base + "/missing", sleep=slept.append)
        self.assertIn("could not download", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
