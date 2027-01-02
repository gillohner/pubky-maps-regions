#!/usr/bin/env python3
"""Checks a manifest of region packs: its signature, its format, and optionally its files.

Usage: verify_manifest.py <regions.json> --public-key <file>
       verify_manifest.py <regions.unsigned.json> --unsigned
       either with: [--files <dir>] [--all-files] [--release <tag> [--repo owner/name]]

The manifest is a file or an https address.

--public-key  the Ed25519 public key, 32 bytes as base64: the format of the app repository's
              release/update-feed-key.pub. The signature must be valid for the manifest's exact
              bytes. Needs the Python package `cryptography`.
--unsigned    the file is the bare manifest, as a build writes it; only the format is checked.
--files       a folder of downloaded files (a mirror): each file found there by its name must have
              the manifest's size and SHA-256. With --all-files, every file must be there.
--release     compare the manifest with the files of this GitHub release, as sign_manifest.py does
              (a carried continent's files with those of their own published release).

Ends with an error when a check fails.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from regionpacks import github, manifest, release, tools  # noqa: E402

DEFAULT_REPO = "gillohner/pubky-maps-regions"


def check_signature(document: str, signature: bytes, public_key: bytes) -> None:
    """Raises ManifestError unless the signature is the key's over the document's UTF-8 bytes."""
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except ImportError:
        sys.exit("verify_manifest: the Python package 'cryptography' is needed (pip install cryptography)")
    try:
        Ed25519PublicKey.from_public_bytes(public_key).verify(signature, document.encode("utf-8"))
    except InvalidSignature:
        raise manifest.ManifestError("the signature is not valid for this manifest and this public key") from None


def check_files(parsed: dict, folder: Path, need_all: bool) -> tuple[int, list[str], list[str]]:
    """(files checked, what is wrong, names not in the folder)."""
    checked, problems, absent = 0, [], []
    for where, entry in manifest.files_of(parsed):
        name = manifest.file_name(entry["url"])
        path = folder / name
        if not path.is_file():
            absent.append(name)
            if need_all:
                problems.append(f"{where}: {name} is not in {folder}")
            continue
        checked += 1
        size = path.stat().st_size
        if size != entry["size"]:
            problems.append(f"{where}: {name} is {size} bytes, the manifest says {entry['size']}")
        elif tools.sha256_of(path) != entry["sha256"]:
            problems.append(f"{where}: {name} does not have the manifest's SHA-256")
    return checked, problems, absent


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("manifest", help="a file or an https address")
    parser.add_argument("--public-key")
    parser.add_argument("--unsigned", action="store_true")
    parser.add_argument("--files")
    parser.add_argument("--all-files", action="store_true")
    parser.add_argument("--release")
    parser.add_argument("--repo", default=DEFAULT_REPO)
    args = parser.parse_args()
    if args.unsigned == bool(args.public_key):
        sys.exit("verify_manifest: give either --public-key <file> (a signed manifest) or --unsigned")

    problems: list[str] = []
    try:
        if args.manifest.startswith("https://"):
            text = github.fetch(args.manifest).decode("utf-8")
        else:
            text = Path(args.manifest).read_bytes().decode("utf-8")
        if args.unsigned:
            document = text
        else:
            document, signature = manifest.open_envelope(text)
            check_signature(document, signature, manifest.public_key_bytes(Path(args.public_key).read_text()))
        parsed = manifest.parse(document)
        numbers = release.totals(parsed)
        print(f"verify_manifest: {'the format is' if args.unsigned else 'the signature and the format are'} right: "
              f"built {parsed['built']}, {numbers['regions']} regions and {numbers['headings']} headings, "
              f"{numbers['files']} files, {numbers['bytes'] / 1e9:.2f} GB, "
              f"largest {numbers['largest']['file']} ({numbers['largest']['bytes'] / 1e6:.1f} MB)")
        if args.files:
            checked, found, absent = check_files(parsed, Path(args.files), args.all_files)
            problems += found
            print(f"verify_manifest: {checked} files in {args.files} compared, {len(absent)} not there")
        if args.release:
            tag = release.check_tag(args.release)
            hub = github.GitHub(args.repo, github.token_from_environment())
            target = hub.release_by_tag(tag)
            if target is None:
                sys.exit(f"verify_manifest: {args.repo} has no release {tag}")
            found, notes = release.compare(parsed, hub.assets(target["id"]), args.repo, tag, github.hash_url,
                                           release.published_assets(hub))
            problems += found
            for note in notes:
                print(f"verify_manifest: note: {note}")
            if not found:
                print(f"verify_manifest: every file matches release {tag}")
    except (manifest.ManifestError, github.GitHubError, OSError, UnicodeDecodeError) as error:
        sys.exit(f"verify_manifest: {error}")
    if problems:
        for problem in problems[:50]:
            print(f"verify_manifest: {problem}", file=sys.stderr)
        sys.exit(f"verify_manifest: {len(problems)} checks failed")


if __name__ == "__main__":
    main()
