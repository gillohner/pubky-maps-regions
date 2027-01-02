#!/usr/bin/env python3
"""Signs a build's manifest: checks regions.unsigned.json against its release, writes regions.json.

Usage: sign_manifest.py --key <Ed25519 private key, PEM> --release <tag>
                        [--public-key <file>] [--repo owner/name] [--out regions.json] [--rehearsal]

1. Downloads regions.unsigned.json from the release and checks its format. The manifest may hold
   only the names a build writes at its top level: the key also signs the app's update feed, and a
   document with other names is not signed.
2. Compares every file the manifest names with the release: it must be a file of this release, at
   this release's address, with the manifest's size and SHA-256. A file of a continent the build
   carried from the latest published manifest must be so a file of the published release it names
   (never a pre-release or a test build). The SHA-256 is the one GitHub computed when the file was
   uploaded (the release API's `digest`). A file without one is downloaded and hashed here instead.
3. Checks the latest published manifest (the one the app reads now) and its Ed25519 signature
   with `--public-key` (or the signing key's own public key), unless `--rehearsal`. Every carried
   region must match that verified manifest, and every continent the build did not cut must be in
   it as the latest manifest has it. A build carries what was latest when it finished, so one
   published after another continent's build would hide that continent. Run its `finish` job again
   then; `--allow-dropped` signs anyway when continents are left out, while still verifying any
   carried regions against the signed latest manifest.
4. Signs the manifest's exact bytes with the key (Ed25519) and writes the signed file:

       {"manifest": "<the manifest as a string>", "signature": "<base64>"}

   --public-key names the public key the app checks with (the app repository's
   release/update-feed-key.pub: 32 bytes as base64). A signing key that does not match it is
   refused, so a manifest no app accepts is never written.

Nothing is uploaded. The command prints how to publish the signed file.

A test build (a build of a region list) is refused, so that it cannot become the release the app
reads. --rehearsal signs any build to try the signing, with a throwaway key: it must not be given
the app's key, and what it writes must not be uploaded.

Needs python3 and the `cryptography` package. The repository is public, so no token is needed; with
GITHUB_TOKEN set, the API calls use it. The key is only read; nothing of it is printed.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import stat
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from regionpacks import carry, github, manifest, release  # noqa: E402

DEFAULT_REPO = "gillohner/pubky-maps-regions"


def load_key(path: Path):
    """The Ed25519 private key of a PEM file. An error never quotes the file."""
    try:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    except ImportError:
        sys.exit("sign_manifest: the Python package 'cryptography' is needed (pip install cryptography)")
    try:
        if stat.S_IMODE(path.stat().st_mode) & 0o077:
            print(f"sign_manifest: warning: {path} can be read by other users of this machine", file=sys.stderr)
        key = serialization.load_pem_private_key(path.read_bytes(), password=None)
    except OSError as error:
        sys.exit(f"sign_manifest: the key file cannot be read: {error.strerror}")
    except Exception:  # noqa: BLE001 - whatever the parser says could quote the key
        sys.exit("sign_manifest: the key file is not an unencrypted private key in PEM")
    if not isinstance(key, Ed25519PrivateKey):
        sys.exit("sign_manifest: the key is not an Ed25519 key")
    return key


def public_bytes(key) -> bytes:
    from cryptography.hazmat.primitives import serialization

    return key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)


def sign(document: str, key, expected_public: bytes | None) -> bytes:
    """The signature over the document's UTF-8 bytes, checked with the key's own public key."""
    raw = public_bytes(key)
    if expected_public is not None and raw != expected_public:
        sys.exit("sign_manifest: the signing key does not match the public key the app checks with")
    signature = key.sign(document.encode("utf-8"))
    key.public_key().verify(signature, document.encode("utf-8"))
    return signature


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--key", required=True, help="the Ed25519 private key, PEM")
    parser.add_argument("--release", required=True, help="the release's tag")
    parser.add_argument("--public-key", help="the app's public key file, to check the signing key against")
    parser.add_argument("--repo", default=DEFAULT_REPO)
    parser.add_argument("--out", default=manifest.SIGNED_NAME)
    parser.add_argument("--rehearsal", action="store_true", help="try the signing with a throwaway key")
    parser.add_argument("--allow-dropped", action="store_true",
                        help="sign although the manifest leaves out continents the latest published manifest lists")
    args = parser.parse_args()

    key = load_key(Path(args.key))
    try:
        expected = manifest.public_key_bytes(Path(args.public_key).read_text()) if args.public_key else None
        tag = release.check_tag(args.release)
        hub = github.GitHub(args.repo, github.token_from_environment())
        target = hub.release_by_tag(tag)
        if target is None:
            sys.exit(f"sign_manifest: {args.repo} has no release {tag}")
        if release.is_test(target) and not args.rehearsal:
            sys.exit(f"sign_manifest: release {tag} is a test build and is not signed for the app "
                     "(--rehearsal tries the signing with a throwaway key)")
        assets = hub.assets(target["id"])
        unsigned = [asset for asset in assets if asset.get("name") == manifest.UNSIGNED_NAME]
        if not unsigned or unsigned[0].get("state") != "uploaded":
            sys.exit(f"sign_manifest: release {tag} has no {manifest.UNSIGNED_NAME}: its build did not finish")
        raw = github.fetch(unsigned[0]["browser_download_url"])
        if len(raw) != unsigned[0].get("size"):
            sys.exit(f"sign_manifest: {manifest.UNSIGNED_NAME} downloaded as {len(raw)} bytes, the release says "
                     f"{unsigned[0].get('size')}")
        stored = github.digest_sha256(unsigned[0])
        if stored is not None and stored != hashlib.sha256(raw).hexdigest():
            sys.exit(f"sign_manifest: {manifest.UNSIGNED_NAME} is not the file the release holds (SHA-256 differs)")
        document = raw.decode("utf-8")
        parsed = manifest.parse(document)
        unknown = manifest.unsignable(parsed)
        if unknown:
            sys.exit("sign_manifest: nothing was signed: " + "; ".join(unknown))
        problems, notes = release.compare(parsed, assets, args.repo, tag, github.hash_url, release.published_assets(hub))
        latest_key = None if args.rehearsal else (expected if expected is not None else public_bytes(key))
        try:
            latest = carry.latest_manifest(hub, github.fetch, public_key=latest_key)
        except carry.NoSignedManifestError as error:
            if not (args.rehearsal or args.allow_dropped):
                raise
            if not args.rehearsal and carry.has_carried_regions(parsed, tag):
                raise
            print(f"sign_manifest: note: {error}")
            latest = None
        if not args.rehearsal:
            problems.extend(carry.check_carried(parsed, tag, latest))
        lost = carry.dropped(parsed, tag, latest)
    except (github.GitHubError, manifest.ManifestError, OSError, UnicodeDecodeError) as error:
        sys.exit(f"sign_manifest: {error}")
    for note in notes:
        print(f"sign_manifest: note: {note}")
    if problems:
        for problem in problems[:50]:
            print(f"sign_manifest: {problem}", file=sys.stderr)
        sys.exit(f"sign_manifest: the manifest does not match release {tag} in {len(problems)} points; nothing was signed")
    if lost and not (args.allow_dropped or args.rehearsal):
        for problem in lost:
            print(f"sign_manifest: {problem}", file=sys.stderr)
        sys.exit("sign_manifest: publishing this manifest would hide continents the app lists now; nothing was signed. "
                 "Run the build's finish job again, so that it carries them (or --allow-dropped)")
    for problem in lost:
        print(f"sign_manifest: note: {problem}")

    signature = sign(document, key, expected)
    out = Path(args.out)
    out.write_text(manifest.envelope(document, signature), encoding="utf-8")
    out.chmod(0o644)
    numbers = release.totals(parsed)
    from cryptography.hazmat.primitives import serialization

    public = key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    print(f"sign_manifest: {out}: release {tag}, {numbers['regions']} regions, {numbers['files']} files, "
          f"{numbers['bytes'] / 1e9:.2f} GB, each compared with the release")
    print(f"sign_manifest: signed with the key whose public key is {base64.b64encode(public).decode()}"
          + ("" if expected is not None else " (not compared with the app's key: no --public-key)"))
    if args.rehearsal:
        print("sign_manifest: this was a rehearsal: do not upload the file")
        return
    print("To publish it:")
    print(f"  gh release upload {tag} {out} -R {args.repo}")
    print(f"  gh release edit {tag} -R {args.repo} --prerelease=false --latest")


if __name__ == "__main__":
    main()
