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
        listing = ("GET", "/releases/9/assets", 200, {}, [{"id": 5, "name": self.path.name}])
        delete = ("DELETE", "/releases/assets/5", 204, {}, b"")
        upload = ("POST", "uploads.github.com", 201, {}, wrong)
        fake = FakeHub([upload, listing, delete, upload, listing, delete, upload])
        with self.assertRaises(github.GitHubError) as raised:
            fake.hub().upload_asset(9, self.path, self.sha)
        self.assertIn("failed 3 times", str(raised.exception))
        self.assertIn("0" * 64, str(raised.exception))

    def test_a_short_upload_is_not_accepted(self):
        short = dict(self.stored, size=4999, digest=None)
        fake = FakeHub([("POST", "uploads", 201, {}, short), ("GET", "/assets", 200, {}, []),
                        ("POST", "uploads", 201, {}, dict(self.stored, digest=None))])
        self.assertEqual(fake.hub().upload_asset(9, self.path, self.sha)["size"], 5000)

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

    def test_an_open_pre_release_is_used_again(self):
        fake = FakeHub([("GET", "/releases/tags/t", 200, {}, {"id": 1, "prerelease": True, "draft": False}),
                        ("GET", "/releases/1/assets", 200, {}, [{"name": "regions.unsigned.json"}])])
        self.assertEqual(release.open_release(fake.hub(), "t", "abc", log=fake.logged.append)["id"], 1)

    def test_a_published_release_is_refused(self):
        fake = FakeHub([("GET", "/releases/tags/t", 200, {}, {"id": 1, "prerelease": False, "draft": False})])
        with self.assertRaises(github.GitHubError) as raised:
            release.open_release(fake.hub(), "t", "abc", log=fake.logged.append)
        self.assertIn("published", str(raised.exception))

    def test_a_signed_release_is_refused(self):
        fake = FakeHub([("GET", "/releases/tags/t", 200, {}, {"id": 1, "prerelease": True, "draft": False}),
                        ("GET", "/releases/1/assets", 200, {}, [{"name": "regions.json"}])])
        with self.assertRaises(github.GitHubError) as raised:
            release.open_release(fake.hub(), "t", "abc", log=fake.logged.append)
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
        name = "switzerland.osm-vector.pmtiles"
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
        self.manifest["regions"][-1]["files"]["tiles"]["url"] = "https://evil.example/switzerland.osm-vector.pmtiles"
        problems, _ = self.compare()
        self.assertEqual(len(problems), 1)
        self.assertIn("is not a file of release", problems[0])

    def test_a_file_without_a_digest_is_downloaded_and_hashed(self):
        swiss = self.manifest["regions"][-1]["files"]["tiles"]
        self.asset("switzerland.osm-vector.pmtiles")["digest"] = None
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
        self.assertEqual((numbers["regions"], numbers["headings"], numbers["files"]), (4, 2, 11))
        self.assertEqual(numbers["bytes"], 300 + 5000 + 4000 + 4 * (1000 + 101))
        self.assertEqual(numbers["largest"]["file"], "world.osm-vector.pmtiles")
        text = release.describe(self.manifest)
        self.assertIn("4 regions, 11 files", text)
        self.assertIn("OpenStreetMap data of 2026-10-19", text)
        self.assertIn("© OpenStreetMap contributors", text)
        self.assertIn("ESA WorldCover", text)

    def test_digest_field(self):
        self.assertEqual(github.digest_sha256({"digest": "sha256:" + "AB" * 32}), "ab" * 32)
        for missing in ({}, {"digest": None}, {"digest": "md5:abc"}, {"digest": "sha256:abc"}):
            self.assertIsNone(github.digest_sha256(missing))
        self.assertEqual(manifest.UNSIGNED_NAME, "regions.unsigned.json")


if __name__ == "__main__":
    unittest.main()
