# The pipeline

How a release of region packs is built, checked, signed and published, and how to run each part
yourself.

A build never holds the signing key. It ends with a pre-release that has every file and the
unsigned manifest. Signing happens afterwards on the machine that holds the key, and only then does
the app see the build.

## What a build does

The workflow [`build.yml`](../.github/workflows/build.yml) has three kinds of job:

1. **plan** (`scripts/plan_build.py`, `scripts/open_release.py`)
   - Takes the repository's copy of Geofabrik's index (`data/geofabrik-index-v1.json`). Every job
     uses this copy, and no job needs Geofabrik's server. The job also compares the copy with the
     live index and prints a warning when they differ (see
     [Refresh the region list](#refresh-the-region-list)).
   - Picks the regions: every region under the continent that has no parts gets a pack. A region
     with parts is a heading. Geofabrik's overlapping extras ("special" regions such as the Alps)
     are left out.
   - Splits the regions over 16 lists of about the same work, estimated from the number of tiles
     in each region's bounding box.
   - Opens the release as a pre-release. A release that is published, or that has a `regions.json`,
     is refused: a build never changes files the app may use. A test build's release is named
     "Test build".
2. **packs**, one job per list, eight at a time (`scripts/build_packs.py`). For each region, and for
   each of the two tile sets:
   1. `versatiles convert --bbox … --compress gzip` reads the bounding box of the region's polygon
      out of VersaTiles' planet file over HTTP range requests, as PMTiles with gzip tiles.
   2. `pmtiles extract --region` keeps the tiles that touch the polygon, and `pmtiles verify`
      checks the archive.
   3. The pack is checked: PMTiles 3, gzip tiles and directories, vector tiles, zoom 0 to 14
      (land cover: 0 to 10), at least one tile, and **under 2 GiB**, the limit for a release file.
      A pack that fails a check fails its region loudly and is not uploaded.
   4. The pack is hashed, uploaded and deleted, so a runner's disk holds one region at a time.
      GitHub answers an upload with the size and SHA-256 it stored; both must match the local file.
3. **finish** (`scripts/build_finish.py`)
   - Cuts the world pack (zoom 0 to 6) and writes the boundaries file.
   - Writes `regions.unsigned.json`. Every planned region must have its packs, and all packs must
     come from the same build of each planet file.
   - Compares the manifest with the release's files (name, size, SHA-256), uploads it, and writes
     the release's text.
   - Reads the manifest back from the release and checks it (`scripts/verify_manifest.py`).
   - Rehearses the signing with a key made for this run only: `scripts/sign_manifest.py --rehearsal`
     against the real release, then `scripts/verify_manifest.py` on the result. The key and the
     signed file are thrown away.

The first build of Europe (218 regions, 439 files, 26.7 GB) took 57 minutes. A job took between 7
and 29 minutes; the longest cut Svalbard and Jan Mayen, whose bounding box is 5.8 million tiles of
mostly open sea.

### When something fails

- **A range request fails:** `versatiles` tries it again by itself, up to 32 times. A cut that still
  broke off is tried again, three times in all, one and two minutes apart.
- **An upload fails:** it is tried again, replacing a half-uploaded file. A rate limit is waited
  out.
- **A region fails:** the other regions of the job are still built, and the job fails at its end,
  naming the region. Choose "Re-run failed jobs": the job builds its list again and replaces the
  files, and `finish` runs once every list is built. Replacing a file costs two requests instead
  of one. The workflow's token has 1,000 requests an hour, which a first build (about 470) and a
  re-run of some lists stay under; beyond that, the upload waits for the limit to open again.
- **The planet file changed during the build:** `finish` refuses to write a manifest of two planet
  builds. Run the whole build again, with a new tag.

## Start a build

- **Monthly:** the workflow runs on the 3rd of each month for Europe, into the release
  `<date>-europe`. It builds nothing while the newest such release already holds the planet files'
  current build; VersaTiles rebuilds its planet a few times a year.

  GitHub turns a scheduled workflow off when a public repository had no activity for 60 days, and
  sends an email first. Turn it on again under Actions → build, or with
  `gh workflow enable build.yml -R gillohner/pubky-maps-regions`.
- **By hand:** run the workflow `build` (Actions → build → Run workflow, or `gh workflow run`):

  | Input | Meaning | Default |
  | --- | --- | --- |
  | `continent` | The continent's id in Geofabrik's index | `europe` |
  | `regions` | A test build: only these region ids, comma-separated | all regions |
  | `tag` | The release's tag | `<date>-<continent>`, with `regions`: `<date>-<continent>-test` |

  A test build of two regions:

  ```sh
  gh workflow run build.yml -R gillohner/pubky-maps-regions \
    -f continent=europe -f regions=liechtenstein,switzerland
  ```

  A test build is built and checked like a full one. Its release is named "Test build", stays a
  pre-release, and `sign_manifest.py` refuses to sign it for the app.

Only one build of a continent runs at a time; a second one waits. `continent` must be a region
without a parent in Geofabrik's index. To build a part of a continent, name its regions.

## Sign and publish a build

Do this on the machine that holds the app's update-feed key. You need `python3` with the
`cryptography` package, a checkout of this repository, and `gh` signed in for the upload.

1. Sign the manifest. `<tag>` is the release's tag, `<key.pem>` the Ed25519 private key, and
   `<update-feed-key.pub>` the public key file of the app's repository
   (`release/update-feed-key.pub`):

   ```sh
   python3 scripts/sign_manifest.py --key <key.pem> --public-key <update-feed-key.pub> --release <tag>
   ```

   The command downloads `regions.unsigned.json` from the release and compares every file it names
   with the release: the file must be part of this release, at this release's address, with the
   manifest's size and SHA-256. Then it signs and writes `regions.json` into the current folder.
   When anything differs, it signs nothing and says what differs. It also signs nothing when the
   manifest has a top-level name a build does not write, or when the release is a test build.

2. Upload the signed manifest and publish the release:

   ```sh
   gh release upload <tag> regions.json -R gillohner/pubky-maps-regions
   gh release edit <tag> -R gillohner/pubky-maps-regions --prerelease=false --latest
   ```

   The app's default manifest address is the latest published release's `regions.json`, so the
   second command is what makes the app see the build.

### What the comparison rests on

The SHA-256 the command compares with is the one GitHub computed when the file was uploaded (the
`digest` of a release file in GitHub's API). The build has already compared that value with the
file it cut. So a signed manifest says: these are the sizes and hashes of the files this release
serves. For a file GitHub gives no `digest` for, the command downloads the file and hashes it
itself.

The command does not prove that a pack's tiles are right: it signs what the build made. The build's
workflow, the pinned tools and the public sources are what that rests on.

The key that signs manifests also signs the app's update feed. The command therefore signs only a
document that is a manifest and nothing more: `type` must be `pubky-maps-regions`, and every
top-level name must be one of [the manifest's](manifest.md#top-level). A document with an update
feed's names (`app`, `apk` and so on) is never signed.

`--rehearsal` is for trying the signing with a throwaway key, as the workflow does. It also signs
a test build, and prints no upload commands. Never give it the app's key.

## Refresh the region list

The region list and the polygons come from `data/geofabrik-index-v1.json`, a copy of Geofabrik's
`index-v1.json`; `data/geofabrik-index-v1.info.json` says when it was fetched. A build never
downloads the index: some of GitHub's runners cannot reach Geofabrik's server, and a new region
list should be a change someone looked at.

1. Refresh the copy. The command says which regions are new, gone, renamed or moved:

   ```sh
   python3 scripts/update_index.py
   ```

2. Read what changed. A region whose id is gone can no longer be updated on phones that have it;
   the app offers the new regions for the place instead.
3. Commit `data/` in a pull request. Its `rehearsal` job cuts a region with the new copy. The next
   build uses it.

`python3 scripts/update_index.py --check` only compares and writes nothing. The build's `plan` job
runs it and warns when Geofabrik's index has changed.

## Build a whole manifest locally

To make everything a release holds for a few regions, without uploading anything:

```sh
python3 scripts/plan_build.py --out plan --regions liechtenstein,monaco --repo gillohner/pubky-maps-regions
python3 scripts/build_packs.py --regions liechtenstein,monaco --index plan/index-v1.json --out out
python3 scripts/build_finish.py --plan plan --facts out/packs.json --out out --repo gillohner/pubky-maps-regions
python3 scripts/verify_manifest.py out/regions.unsigned.json --unsigned --files out --all-files
```

`out/` then holds the packs, the world pack, the boundaries file and `regions.unsigned.json`. The
manifest's addresses are those the files would have in the plan's release.

## Tests

```sh
pip install cryptography
python3 -m unittest discover -s tests
```

The tests need no network. They use stand-ins for the two tools and for GitHub, and sign and verify
with a key made in the test. [`test.yml`](../.github/workflows/test.yml) runs them on every pull
request.

A pull request that changes the pipeline (`scripts/`, `build.yml` or `requirements-ci.txt`) also
runs `build.yml`'s job `rehearsal`: it cuts Liechtenstein, the world pack and the boundaries from
the real planet files with the pinned tools, writes the manifest and checks the files against it.
It uploads nothing and its token can only read.

## Change a pinned tool

`scripts/regionpacks/tools.py` names the version, the download address and the SHA-256 of
`versatiles` and `pmtiles`. To move to another version, change all three, then run a test build:
`finish` must still pass, and a region's SHA-256 changes when the new version writes other bytes,
which makes every phone download the region again.
