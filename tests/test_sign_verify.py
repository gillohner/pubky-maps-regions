"""Signs a manifest with a throwaway key and checks it, as the key's machine and the app do."""
import base64
import contextlib
import importlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519

import support
from regionpacks import github, manifest

sign_manifest = importlib.import_module("sign_manifest")
verify_manifest = importlib.import_module("verify_manifest")


def run(module, *args) -> tuple[int | str, str]:
    """Runs a script's main: (its exit code or message, everything it printed)."""
    printed = io.StringIO()
    code: int | str = 0
    with mock.patch.object(sys, "argv", [module.__name__, *map(str, args)]):
        with contextlib.redirect_stdout(printed), contextlib.redirect_stderr(printed):
            try:
                module.main()
            except SystemExit as stop:
                code = stop.code if stop.code is not None else 0
    return code, printed.getvalue() + (code if isinstance(code, str) else "")


class Release:
    """Stands in for GitHub: one release with the manifest's files and regions.unsigned.json."""

    def __init__(self, document: dict, digests: bool = True):
        self.raw = manifest.serialize(document).encode("utf-8")
        self.assets = support.assets_of(document, digests)
        self.unsigned = {"id": 900, "name": "regions.unsigned.json", "size": len(self.raw), "state": "uploaded",
                         "digest": "sha256:" + __import__("hashlib").sha256(self.raw).hexdigest(),
                         "browser_download_url": manifest.release_url(support.REPO, support.TAG, "regions.unsigned.json")}
        self.tokens = []
        self.name = f"Region packs {support.TAG}"
        self.hashed = []
        self.sizes = {a["browser_download_url"]: (a["size"], a["digest"][7:] if a["digest"] else None) for a in self.assets}
        self.by_url = {}
        self.others: dict[str, tuple[dict, list[dict]]] = {}  # other releases: tag -> (release, files)
        self.latest: str | None = None  # the tag GitHub calls latest
        self.served: dict[str, bytes] = {}  # other addresses github.fetch answers

    def patches(self):
        outer = self

        class Hub:
            def __init__(self, repo, token=None, **_):
                assert repo == support.REPO, repo
                self.repo = repo
                outer.tokens.append(token)

            def release_by_tag(self, tag):
                found = {"id": 1, "tag_name": tag, "prerelease": True, "name": outer.name}
                return found if tag == support.TAG else outer.others.get(tag, (None,))[0]

            def latest_release(self):
                return self.release_by_tag(outer.latest) if outer.latest else None

            def assets(self, release_id):
                if release_id == 1:
                    return outer.assets + [outer.unsigned]
                return next(files for found, files in outer.others.values() if found["id"] == release_id)

        def fetch(url, **_):
            if url in outer.served:
                return outer.served[url]
            assert url == outer.unsigned["browser_download_url"], url
            return outer.raw

        def hash_url(url, **_):
            outer.hashed.append(url)
            return outer.by_url[url]

        return (mock.patch.object(github, "GitHub", Hub), mock.patch.object(github, "fetch", fetch),
                mock.patch.object(github, "hash_url", hash_url))


class SignVerifyTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        self.key = ed25519.Ed25519PrivateKey.generate()
        self.pem = self.key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                          serialization.NoEncryption())
        self.key_file = self.root / "throwaway.pem"
        self.key_file.write_bytes(self.pem)
        self.key_file.chmod(0o600)
        self.public_file = self.write_public(self.key, "key.pub")
        self.out = self.root / "regions.json"
        self.document = support.built_manifest()
        self.release = Release(self.document)

    def write_public(self, key, name) -> Path:
        raw = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
        path = self.root / name
        path.write_text(base64.b64encode(raw).decode() + "\n")
        return path

    def sign(self, *extra, release=None, key=None):
        with contextlib.ExitStack() as stack:
            for patch in (release or self.release).patches():
                stack.enter_context(patch)
            return run(sign_manifest, "--key", key or self.key_file, "--release", support.TAG, "--repo", support.REPO,
                       "--out", self.out, *extra)

    def test_sign_then_verify(self):
        code, printed = self.sign("--public-key", self.public_file)
        self.assertEqual(code, 0, printed)
        outer = json.loads(self.out.read_text(encoding="utf-8"))
        self.assertEqual(list(outer), ["manifest", "signature"])
        self.assertEqual(outer["manifest"].encode("utf-8"), self.release.raw, "the signed string is the unsigned file's bytes")
        self.key.public_key().verify(base64.b64decode(outer["signature"]), self.release.raw)
        self.assertIn(f"gh release upload {support.TAG} {self.out} -R {support.REPO}", printed)
        self.assertIn("--prerelease=false --latest", printed)
        self.assertIn("4 regions, 7 files", printed)

        code, printed = run(verify_manifest, self.out, "--public-key", self.public_file)
        self.assertEqual(code, 0, printed)
        self.assertIn("the signature and the format are right", printed)

    def asia(self, release, published=True, carried=True, signed_by=None, has_signed=True):
        """Asia's release, published and the latest, with its signed manifest; with `carried`, the
        manifest to sign lists Asia as that manifest does (a Europe build that carried it)."""
        import hashlib
        import test_carry

        asia = test_carry.asia_manifest()
        url = manifest.release_url(support.REPO, test_carry.ASIA_TAG, manifest.SIGNED_NAME)
        serialized = manifest.serialize(asia)
        sig_key = signed_by if signed_by is not None else self.key
        sig = sig_key.sign(serialized.encode("utf-8")) if sig_key != "bad" else bytes(64)
        payload = manifest.envelope(serialized, sig).encode("utf-8")
        files = [a for a in support.assets_of(asia) if a["name"] == "us-california.openmaptiles.pmtiles"]
        if has_signed:
            release.served[url] = payload
            files.append({"id": 77, "name": manifest.SIGNED_NAME, "state": "uploaded", "size": len(payload),
                          "digest": "sha256:" + hashlib.sha256(payload).hexdigest(), "browser_download_url": url})
        found = {"id": 2, "tag_name": test_carry.ASIA_TAG, "prerelease": not published, "draft": False,
                 "name": f"Region packs {test_carry.ASIA_TAG}"}
        release.others[test_carry.ASIA_TAG] = (found, files)
        release.latest = test_carry.ASIA_TAG if published else None
        if carried:
            document = support.built_manifest()
            document["regions"] += asia["regions"]
            own = Release(document)
            release.raw, release.unsigned = own.raw, own.unsigned
        return release

    def test_a_carried_continent_is_signed_only_from_a_published_release(self):
        code, printed = self.sign("--public-key", self.public_file, release=self.asia(Release(self.document)))
        self.assertEqual(code, 0, printed)
        self.assertIn("1 files are in earlier published releases (other continents) and were compared there", printed)
        self.out.unlink()
        code, printed = self.sign("--public-key", self.public_file,
                                  release=self.asia(Release(self.document), published=False))
        self.assertIn("which is not a published release of the region packs", printed)
        self.assertFalse(self.out.exists())

    def test_latest_manifest_with_wrong_signature_or_tampered_carried_region_is_refused(self):
        other = ed25519.Ed25519PrivateKey.generate()
        for bad_sig in ("bad", other):
            bad_latest = self.asia(Release(self.document), signed_by=bad_sig)
            for flags in (["--public-key", self.public_file], [], ["--public-key", self.public_file, "--allow-dropped"]):
                code, printed = self.sign(*flags, release=bad_latest)
                self.assertNotEqual(code, 0, (bad_sig, flags, printed))
                self.assertFalse(self.out.exists())
            code, printed = self.sign("--rehearsal", release=bad_latest)
            self.assertEqual(code, 0, printed)
            self.out.unlink()

        # Tampered carried region inside regions.unsigned.json is refused even with --allow-dropped.
        tampered = self.asia(Release(self.document), carried=False)
        import test_carry
        mod_asia = test_carry.asia_manifest()
        mod_asia["regions"][-1]["name"] = "Other California"
        doc = support.built_manifest()
        doc["regions"] += mod_asia["regions"]
        own = Release(doc)
        tampered.raw, tampered.unsigned = own.raw, own.unsigned
        code, printed = self.sign("--public-key", self.public_file, "--allow-dropped", release=tampered)
        self.assertNotEqual(code, 0, printed)
        self.assertFalse(self.out.exists())

        # Tampered carried-only source or a built-continent region pointing to another release is refused.
        from regionpacks import carry
        asia_tr = test_carry.asia_manifest(transit=True)
        latest_tr = (test_carry.ASIA_TAG, asia_tr)
        doc_tr = support.built_manifest()
        doc_tr["regions"] += asia_tr["regions"]
        doc_tr["sources"]["transit"] = dict(support.SOURCES["transit"][1], tool="other@1.0")
        self.assertTrue(any("sources transit" in p for p in carry.check_carried(doc_tr, support.TAG, latest_tr)))

        doc_mixed = support.built_manifest()
        berlin = next(r for r in doc_mixed["regions"] if r["id"] == "berlin")
        berlin["files"]["tiles"]["url"] = manifest.release_url(support.REPO, test_carry.ASIA_TAG, "berlin.openmaptiles.pmtiles")
        self.assertTrue(any("berlin tiles" in p for p in carry.check_carried(doc_mixed, support.TAG, latest_tr)))

    def test_rehearsal_and_allow_dropped_handle_latest_without_signed_manifest(self):
        no_signed_carried = self.asia(Release(self.document), carried=True, has_signed=False)
        code, printed = self.sign("--public-key", self.public_file, release=no_signed_carried)
        self.assertIn("has no regions.json", printed)
        self.assertFalse(self.out.exists())
        # --allow-dropped must not skip checking carried regions against a verified latest manifest.
        code, printed = self.sign("--public-key", self.public_file, "--allow-dropped", release=no_signed_carried)
        self.assertNotEqual(code, 0, printed)
        self.assertFalse(self.out.exists())
        code, printed = self.sign("--rehearsal", release=no_signed_carried)
        self.assertEqual(code, 0, printed)
        self.assertIn("sign_manifest: note:", printed)
        self.out.unlink()

        # carry none (no carried regions) with --allow-dropped succeeds when latest has no regions.json.
        no_signed_uncarried = self.asia(Release(self.document), carried=False, has_signed=False)
        code, printed = self.sign("--public-key", self.public_file, "--allow-dropped", release=no_signed_uncarried)
        self.assertEqual(code, 0, printed)
        self.assertIn("sign_manifest: note:", printed)
        self.out.unlink()

        # Also when latest IS the release being rehearsed (published without regions.json).
        self.release.latest = support.TAG
        code, printed = self.sign("--rehearsal")
        self.assertEqual(code, 0, printed)
        self.assertIn("sign_manifest: note:", printed)

    def test_broken_or_differently_signed_latest_manifest_recovery(self):
        import hashlib
        import test_carry

        other = ed25519.Ed25519PrivateKey.generate()
        url = manifest.release_url(support.REPO, test_carry.ASIA_TAG, manifest.SIGNED_NAME)

        def make_case(kind: str, carried: bool) -> Release:
            rel = self.asia(Release(self.document), carried=carried,
                            signed_by=other if kind == "wrong_key" else self.key)
            files = rel.others[test_carry.ASIA_TAG][1]
            asset = next(item for item in files if item["name"] == manifest.SIGNED_NAME)
            if kind in ("corrupt_json", "non_utf8"):
                payload = b"{not json" if kind == "corrupt_json" else b"\xff\xfe"
                rel.served[url] = payload
                asset["size"] = len(payload)
                asset["digest"] = "sha256:" + hashlib.sha256(payload).hexdigest()
            elif kind == "wrong_digest":
                asset["digest"] = "sha256:" + "0" * 64
            return rel

        for kind in ("wrong_key", "corrupt_json", "non_utf8", "wrong_digest"):
            with self.subTest(kind=kind):
                # Rehearsal passes even when latest is broken or differently signed.
                code, printed = self.sign("--rehearsal", "--public-key", self.public_file,
                                          release=make_case(kind, carried=True))
                self.assertEqual(code, 0, printed)
                self.out.unlink()

                # carry: none (nothing carried) with --allow-dropped passes and notes the broken latest manifest.
                code, printed = self.sign("--public-key", self.public_file, "--allow-dropped",
                                          release=make_case(kind, carried=False))
                self.assertEqual(code, 0, printed)
                self.assertIn("sign_manifest: note:", printed)
                self.out.unlink()

                # --allow-dropped with a carried region still refuses.
                code, printed = self.sign("--public-key", self.public_file, "--allow-dropped",
                                          release=make_case(kind, carried=True))
                self.assertNotEqual(code, 0, printed)
                self.assertFalse(self.out.exists())

                # Plain signing (without --allow-dropped or --rehearsal) refuses, whether carried or not.
                for carried in (False, True):
                    code, printed = self.sign("--public-key", self.public_file,
                                              release=make_case(kind, carried=carried))
                    self.assertNotEqual(code, 0, (kind, carried, printed))
                    self.assertFalse(self.out.exists())

    def test_a_manifest_that_would_hide_the_latest_continent_is_not_signed(self):
        # Europe's build finished (carrying nothing) before Asia's release was published.
        late = self.asia(Release(self.document), carried=False)
        code, printed = self.sign("--public-key", self.public_file, release=late)
        self.assertIn("Asia of release 2026-12-20-asia, the latest, is not in this manifest as it is there", printed)
        self.assertIn("would hide continents the app lists now; nothing was signed", str(code))
        self.assertFalse(self.out.exists())
        code, printed = self.sign("--public-key", self.public_file, "--allow-dropped", release=late)
        self.assertEqual(code, 0, printed)
        code, printed = self.sign("--rehearsal", release=late)
        self.assertEqual(code, 0, printed)
        self.assertIn("sign_manifest: note: Asia of release 2026-12-20-asia", printed)

    def test_nothing_of_the_key_is_printed(self):
        _, printed = self.sign("--public-key", self.public_file)
        secret_lines = [line for line in self.pem.decode().splitlines() if not line.startswith("-----")]
        seed = self.key.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw,
                                      serialization.NoEncryption())
        for secret in (*secret_lines, base64.b64encode(seed).decode(), seed.hex()):
            self.assertNotIn(secret, printed)
            self.assertNotIn(secret, self.out.read_text())
        self.assertIn(self.public_file.read_text().strip(), printed, "the public key is named")

    def test_the_api_is_asked_without_a_token_unless_one_is_set(self):
        with mock.patch.dict("os.environ", {}, clear=False) as env:
            env.pop("GITHUB_TOKEN", None)
            env.pop("GH_TOKEN", None)
            self.sign()
            env["GITHUB_TOKEN"] = "ghp_a-token-of-the-signer"
            self.out.unlink()
            _, printed = self.sign()
        self.assertEqual(self.release.tokens, [None, "ghp_a-token-of-the-signer"])
        self.assertNotIn("ghp_a-token-of-the-signer", printed)

    def test_a_manifest_that_could_pass_as_an_update_feed_is_never_signed(self):
        """The key also signs app updates, and the app's feed reader ignores names it does not know."""
        feed_names = {"app": "to.pubky.maps", "channel": "edge", "versionCode": 999999, "versionName": "9.9.9",
                      "minSdk": 26, "apk": {"url": "https://evil.example/x.apk", "size": 1, "sha256": "ab" * 32}}
        code, printed = self.sign(release=Release(dict(self.document, **feed_names)))
        self.assertIn("is a name of the app's update feed", str(code))
        self.assertFalse(self.out.exists())
        for name, value in feed_names.items():
            code, _ = self.sign(release=Release(dict(self.document, **{name: value})))
            self.assertIn(f"'{name}' is a name of the app's update feed", str(code))
            self.assertFalse(self.out.exists())

    def test_a_manifest_with_a_top_level_name_no_build_writes_is_not_signed(self):
        code, _ = self.sign(release=Release(dict(self.document, later={"anything": 1})))
        self.assertIn("nothing was signed: 'later' is not a top-level name", str(code))
        self.assertFalse(self.out.exists())

    def test_a_test_build_is_signed_only_as_a_rehearsal(self):
        test_build = Release(self.document)
        test_build.name = f"Test build {support.TAG}"
        code, _ = self.sign(release=test_build)
        self.assertIn("is a test build and is not signed for the app", str(code))
        self.assertFalse(self.out.exists())
        code, printed = self.sign("--rehearsal", "--public-key", self.public_file, release=test_build)
        self.assertEqual(code, 0, printed)
        self.assertTrue(self.out.exists())
        self.assertIn("this was a rehearsal: do not upload the file", printed)
        self.assertNotIn("gh release", printed)

    def test_a_key_that_is_not_the_apps_is_refused(self):
        other = self.write_public(ed25519.Ed25519PrivateKey.generate(), "app.pub")
        code, printed = self.sign("--public-key", other)
        self.assertIn("does not match the public key the app checks with", str(code))
        self.assertFalse(self.out.exists())

    def test_verify_refuses_another_key_a_changed_manifest_and_a_changed_signature(self):
        self.sign()
        other = self.write_public(ed25519.Ed25519PrivateKey.generate(), "other.pub")
        code, _ = run(verify_manifest, self.out, "--public-key", other)
        self.assertIn("signature is not valid", str(code))

        outer = json.loads(self.out.read_text(encoding="utf-8"))
        changed = self.root / "changed.json"
        changed.write_text(json.dumps(dict(outer, manifest=outer["manifest"].replace("switzerland", "swaziland"))))
        code, _ = run(verify_manifest, changed, "--public-key", self.public_file)
        self.assertIn("signature is not valid", str(code))

        spaced = self.root / "spaced.json"
        spaced.write_text(json.dumps(dict(outer, manifest=outer["manifest"] + " ")))
        code, _ = run(verify_manifest, spaced, "--public-key", self.public_file)
        self.assertIn("signature is not valid", str(code), "the exact bytes are signed")

        signature = bytearray(base64.b64decode(outer["signature"]))
        signature[0] ^= 1
        flipped = self.root / "flipped.json"
        flipped.write_text(json.dumps(dict(outer, signature=base64.b64encode(bytes(signature)).decode())))
        code, _ = run(verify_manifest, flipped, "--public-key", self.public_file)
        self.assertIn("signature is not valid", str(code))

    def test_a_validly_signed_file_that_is_no_manifest_is_refused(self):
        feed = '{"format":1,"app":"to.pubky.maps","channel":"edge"}'
        path = self.root / "feed.json"
        path.write_text(manifest.envelope(feed, self.key.sign(feed.encode())))
        code, _ = run(verify_manifest, path, "--public-key", self.public_file)
        self.assertIn("not valid", str(code))
        self.assertIn("type is None", str(code))

    def test_a_release_that_differs_from_the_manifest_is_not_signed(self):
        changed = Release(self.document)
        changed.assets[3]["size"] += 1
        code, printed = self.sign(release=changed)
        self.assertIn("does not match release", str(code))
        self.assertIn("nothing was signed", str(code))
        self.assertFalse(self.out.exists())

        replaced = Release(self.document)
        replaced.assets[3]["digest"] = "sha256:" + "0" * 64
        code, printed = self.sign(release=replaced)
        self.assertIn("has SHA-256 " + "0" * 64, printed)
        self.assertFalse(self.out.exists())

    def test_an_unsigned_manifest_that_is_not_the_releases_is_not_signed(self):
        swapped = Release(self.document)
        swapped.raw = swapped.raw.replace(b"Switzerland", b"Swizzerland")
        code, _ = self.sign(release=swapped)
        self.assertIn("SHA-256 differs", str(code))
        short = Release(self.document)
        short.unsigned["size"] += 1
        code, _ = self.sign(release=short)
        self.assertIn("the release says", str(code))
        self.assertFalse(self.out.exists())

    def test_files_without_a_digest_are_downloaded_and_hashed_before_signing(self):
        bare = Release(self.document, digests=False)
        entries = [entry for _, entry in manifest.files_of(self.document)]
        bare.by_url = {entry["url"]: (entry["size"], entry["sha256"]) for entry in entries}
        code, printed = self.sign(release=bare)
        self.assertEqual(code, 0, printed)
        self.assertEqual(sorted(bare.hashed), sorted(entry["url"] for entry in entries))
        self.assertIn("7 files had no SHA-256 from GitHub and were downloaded and hashed", printed)
        self.out.unlink()
        bare.by_url[entries[4]["url"]] = (entries[4]["size"], "f" * 64)
        code, printed = self.sign(release=bare)
        self.assertIn("nothing was signed", str(code))
        self.assertFalse(self.out.exists())

    def test_a_build_that_did_not_finish_or_a_missing_release_is_not_signed(self):
        unfinished = Release(self.document)
        unfinished.unsigned = {"name": "something-else"}
        code, _ = self.sign(release=unfinished)
        self.assertIn("has no regions.unsigned.json", str(code))
        with contextlib.ExitStack() as stack:
            for patch in self.release.patches():
                stack.enter_context(patch)
            code, _ = run(sign_manifest, "--key", self.key_file, "--release", "2020-01-01-europe", "--repo", support.REPO,
                          "--out", self.out)
        self.assertIn("has no release 2020-01-01-europe", str(code))
        self.assertFalse(self.out.exists())

    def test_keys_that_are_not_ed25519_pem_are_refused_without_quoting_them(self):
        other = ec.generate_private_key(ec.SECP256R1()).private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        locked = self.key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                        serialization.BestAvailableEncryption(b"password"))
        cases = {"not an Ed25519 key": other, "not an unencrypted private key in PEM": locked,
                 "not an unencrypted private key in PEM ": b"garbage-that-is-secret"}
        for expected, content in cases.items():
            path = self.root / "bad.pem"
            path.write_bytes(content)
            path.chmod(0o600)
            code, printed = self.sign(key=path)
            self.assertIn(expected.strip(), str(code))
            self.assertNotIn("garbage-that-is-secret", printed)
            self.assertFalse(self.out.exists())
        code, _ = self.sign(key=self.root / "missing.pem")
        self.assertIn("cannot be read", str(code))

    def test_a_key_file_others_can_read_gets_a_warning(self):
        self.key_file.chmod(0o644)
        code, printed = self.sign()
        self.assertEqual(code, 0)
        self.assertIn("can be read by other users", printed)


class VerifyTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.root = Path(self.folder.name)
        self.document = support.built_manifest(["liechtenstein"])
        self.unsigned = self.root / "regions.unsigned.json"
        self.unsigned.write_text(manifest.serialize(self.document), encoding="utf-8")

    def test_an_unsigned_manifest_is_checked_for_its_format_only(self):
        code, printed = run(verify_manifest, self.unsigned, "--unsigned")
        self.assertEqual(code, 0, printed)
        self.assertIn("the format is right", printed)
        self.assertIn("1 regions and 1 headings, 4 files", printed)

    def test_a_broken_unsigned_manifest_fails(self):
        broken = dict(self.document, format=2)
        self.unsigned.write_text(manifest.serialize(broken))
        code, _ = run(verify_manifest, self.unsigned, "--unsigned")
        self.assertIn("format is 2", str(code))

    def test_signed_and_unsigned_are_not_mixed_up(self):
        code, _ = run(verify_manifest, self.unsigned)
        self.assertIn("either --public-key", str(code))
        code, _ = run(verify_manifest, self.unsigned, "--unsigned", "--public-key", self.unsigned)
        self.assertIn("either --public-key", str(code))
        public = self.root / "key.pub"
        public.write_text(base64.b64encode(bytes(32)).decode())
        code, _ = run(verify_manifest, self.unsigned, "--public-key", public)
        self.assertIn("not a signed manifest", str(code))

    def test_a_mirror_folder_is_compared_file_by_file(self):
        mirror = self.root / "mirror"
        mirror.mkdir()
        import hashlib

        document = json.loads(json.dumps(self.document))
        for _, entry in manifest.files_of(document):
            data = entry["url"].encode()
            (mirror / manifest.file_name(entry["url"])).write_bytes(data)
            entry["size"], entry["sha256"] = len(data), hashlib.sha256(data).hexdigest()
        self.unsigned.write_text(manifest.serialize(document))
        code, printed = run(verify_manifest, self.unsigned, "--unsigned", "--files", mirror, "--all-files")
        self.assertEqual(code, 0, printed)
        self.assertIn("4 files in", printed)

        (mirror / "liechtenstein.openmaptiles.pmtiles").write_bytes(b"x" * len(document["regions"][1]["files"]["tiles"]["url"]))
        (mirror / "world.osm-vector.pmtiles").write_bytes(b"short")
        (mirror / "boundaries-europe.geojson.gz").unlink()
        code, printed = run(verify_manifest, self.unsigned, "--unsigned", "--files", mirror)
        self.assertIn("2 checks failed", str(code))
        self.assertIn("does not have the manifest's SHA-256", printed)
        self.assertIn("world.osm-vector.pmtiles is 5 bytes", printed)
        self.assertIn("1 not there", printed)
        code, printed = run(verify_manifest, self.unsigned, "--unsigned", "--files", mirror, "--all-files")
        self.assertIn("3 checks failed", str(code))

    def test_a_release_is_compared_like_before_signing(self):
        document = support.built_manifest()
        self.unsigned.write_text(manifest.serialize(document))
        fake = Release(document)
        with contextlib.ExitStack() as stack:
            for patch in fake.patches():
                stack.enter_context(patch)
            code, printed = run(verify_manifest, self.unsigned, "--unsigned", "--release", support.TAG, "--repo", support.REPO)
            self.assertEqual(code, 0, printed)
            self.assertIn(f"every file matches release {support.TAG}", printed)
            fake.assets.pop()
            code, printed = run(verify_manifest, self.unsigned, "--unsigned", "--release", support.TAG, "--repo", support.REPO)
            self.assertIn("1 checks failed", str(code))

            import test_carry
            mixed = support.built_manifest()
            berlin = next(region for region in mixed["regions"] if region["id"] == "berlin")
            other_url = manifest.release_url(support.REPO, test_carry.ASIA_TAG, "berlin.openmaptiles.pmtiles")
            berlin["files"]["tiles"]["url"] = other_url
            mixed_unsigned = self.root / "mixed.unsigned.json"
            mixed_unsigned.write_text(manifest.serialize(mixed), encoding="utf-8")
            fake_mixed = Release(support.built_manifest())
            fake_mixed.others[test_carry.ASIA_TAG] = (
                {"id": 2, "tag_name": test_carry.ASIA_TAG, "prerelease": False, "draft": False,
                 "name": f"Region packs {test_carry.ASIA_TAG}"},
                [{"id": 88, "name": "berlin.openmaptiles.pmtiles", "size": berlin["files"]["tiles"]["size"],
                  "state": "uploaded", "digest": "sha256:" + berlin["files"]["tiles"]["sha256"],
                  "browser_download_url": other_url}],
            )
            with contextlib.ExitStack() as mixed_stack:
                for patch in fake_mixed.patches():
                    mixed_stack.enter_context(patch)
                code, printed = run(verify_manifest, mixed_unsigned, "--unsigned", "--release", support.TAG,
                                    "--repo", support.REPO)
            self.assertIn("1 checks failed", str(code))
            self.assertIn("berlin:", printed)
            self.assertIn(f"not {support.TAG}", printed)


if __name__ == "__main__":
    unittest.main()
