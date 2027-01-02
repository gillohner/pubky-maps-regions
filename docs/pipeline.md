# The pipeline

How a release of region packs is built, checked, signed and published, and how to run each part
yourself.

A build never holds the signing key. It ends with a pre-release that has every file and the
unsigned manifest. Signing happens afterwards on the machine that holds the key, and only then does
the app see the build.

## The two builders

| | `planetiler` (the default) | `versatiles` (the fallback) |
| --- | --- | --- |
| Made from | the region's OpenStreetMap extract from Geofabrik, downloaded once | VersaTiles' planet files, read over HTTP range requests |
| Built with | [Planetiler](https://github.com/onthegomap/planetiler) 0.11.2 | `versatiles convert` and `pmtiles extract` |
| Schema | OpenMapTiles, as the app's online map | Shortbread |
| Files per region | `<region>.openmaptiles.pmtiles` (zoom 0 to 14), `<region>.search.db` ([the search file](search.md)), `<region>.transit.pmtiles` ([the transit pack](transit.md)) and `<region>.overture.db` ([the Overture places file](overture.md)) | `<region>.osm-vector.pmtiles` (0 to 14) and `<region>.landcover-vector.pmtiles` (0 to 10) |
| Data | Geofabrik's extract of the day, so every build is new | the planet files' build, rebuilt a few times a year |
| Release tag | `<date>-<continent>` | `<date>-<continent>-versatiles` |

With either builder:

- A pack holds every tile that touches the region's polygon, at every zoom, as PMTiles 3 with gzip.
- The world pack (zoom 0 to 6) is cut from VersaTiles' planet files. A Planetiler build of the whole
  world needs the planet's extract (about 86 GB) and much more memory and disk than a runner has.
- A release holds the packs of one builder only and says which in its text (`Builder: …`).

With Planetiler, the extract a region's tiles come from is also what its search file is built
from, in the same job, and what its routing data is to be built from, so all of a region's files
hold the same day's data.

## What a build does

The workflow [`build.yml`](../.github/workflows/build.yml) has three kinds of job:

1. **plan** (`scripts/plan_build.py`, `scripts/open_release.py`)
   - Takes the repository's copy of Geofabrik's index (`data/geofabrik-index-v1.json`). Every job
     uses this copy, so planning needs no answer from Geofabrik's server (the packs jobs of the
     Planetiler builder do: they download the extracts). The job also compares the copy with the
     live index and prints a warning when they differ (see
     [Refresh the region list](#refresh-the-region-list)).
   - Picks the regions: every region under the continent that has no parts gets a pack. A region
     with parts is a heading. Geofabrik's overlapping extras ("special" regions such as the Alps)
     are left out.
   - Splits the regions over 16 lists of about the same work. With Planetiler, when an earlier full
     build exists, a region's work is the size of its extract in that build's manifest (plus its
     bounding box's tiles, for regions of mostly sea); otherwise, and with VersaTiles, the number
     of tiles in its bounding box.
   - Opens the release as a pre-release. A release that is published, has a `regions.json`, is of
     the other kind (test or full) or holds the other builder's packs is refused: a build never
     changes files the app may use. A test build's release is named "Test build".
   - With the planetiler builder, downloads Planetiler's inputs once (`scripts/fetch_inputs.py`):
     Natural Earth (22 files, 39 MB, pinned by SHA-256 in the code), OpenStreetMap's water polygons
     (791 MB) and the lake centerlines (68 MB). The last two are rebuilt by their publishers, so the
     plan records the SHA-256 of what it downloaded (`inputs.json`), and the manifest names them.
     The inputs go into this run's cache, which every packs job restores.
   - With Overture places enabled (the default for `planetiler`), discovers the latest Overture Maps
     `places/place` release once and runs `scripts/build_overture.py --write-duplicates` to write the
     release-wide duplicate websites and `geo:` points (`overture-dups.json`, saved in the run's
     cache) and `plan/overture.json` (the release tag, STAC parts and duplicate-file digest).
2. **packs**, one job per list, eight at a time (`scripts/build_packs.py`). Each job first checks
   the release as `plan` did, since a job run again later can find it published in the meantime,
   and checks Planetiler's inputs and Overture's duplicates file against the plan. Then, for each region:
   1. With Planetiler: the region's extract is downloaded from Geofabrik and compared with
      Geofabrik's MD5 sum (read once more if the sum is of the next day's extract). Planetiler then
      builds the tiles that touch the region's polygon, offline. Then
      [pyosmium](https://osmcode.org/pyosmium/) reads the same extract once more for the region's
      [search file](search.md) and [transit pack](transit.md), DuckDB 2.0.1 builds `<region>.overture.db` from the Overture parts
      overlapping the region's box against `<region>.search.db` and `overture-dups.json`, and the
      extract is deleted.
      With VersaTiles, for each of the two tile sets: `versatiles convert --bbox … --compress gzip`
      reads the bounding box of the region's polygon out of the planet file, and
      `pmtiles extract --region` keeps the tiles that touch the polygon.
   2. The pack is checked: PMTiles 3, gzip tiles and directories, vector tiles, zoom 0 to 14
      (land cover: 0 to 10), at least one tile, and **under 2 GiB**, the limit for a release file.
      A pack that fails a check fails its region loudly and is not uploaded. The search file,
      transit pack and Overture places file are checked too: SQLite databases of their format's
      application id and version, not in write-ahead mode, for this region, matching their row
      counts, and under 2 GiB, and the transit pack as PMTiles 3 with gzip MVT
      `transit_routes`/`transit_stops` layers for zooms 6 to 14 and under 2 GiB.
      A region whose search, transit or Overture file fails is not uploaded at all: a region is all
      of its files. Any failure of the search, transit or Overture build (a damaged extract, a
      missing GeoParquet read, a full disk) is that region's alone.
   3. Each file is hashed, uploaded and deleted, so a runner's disk holds one region at a time.
      When a later file of a region cannot be uploaded, the files uploaded before it are deleted from
      the release again. GitHub answers an upload with the size and SHA-256 it stored; both must
      match the local file.
3. **finish** (`scripts/build_finish.py`)
   - Checks the release as `plan` did. A full build reads the latest published manifest and takes
     over its other continents ([Several continents](#several-continents)). Then it cuts the world
     pack (zoom 0 to 6) and writes the boundaries file.
   - Writes `regions.unsigned.json`. Every planned region must have its packs, and all packs of a
     kind must come from the same tool and, with VersaTiles, the same build of the planet file.
   - Compares the manifest with the release's files (name, size, SHA-256), and each carried file
     with the published release that holds it, uploads it, and writes the release's text.
   - Reads the manifest back from the release and checks it (`scripts/verify_manifest.py`).
   - Rehearses the signing with a key made for this run only: `scripts/sign_manifest.py --rehearsal`
     against the real release, then `scripts/verify_manifest.py` on the result. The key and the
     signed file are thrown away.

The first build of Europe with Planetiler (2026-12-13, 218 regions, 221 files, 27.9 GB, from 33.0
GB of extracts) took jobs of 1 to 89 minutes; Geofabrik served the extracts at about 0.77 MB/s to
each runner, which was 75 % of the jobs' time. Sweden's pack (1.70 GB) is the largest, 79 % of the
2 GiB limit; Ukraine (1.19 GB) is the only other one over 1 GiB. Five of its 16 jobs got runners that
could not reach Geofabrik's server, and it took six attempts until every job had one that could.
With VersaTiles the same regions were 439 files and 26.7 GB, built in 57 minutes.

A test build with search files (2026-12-15, Planetiler; before the details of relations that are
no areas were kept, which add 1.2 MB to Switzerland's file) took on a runner, for each region:

| Region | Extract | Download | Map file | Planetiler | Search file | pyosmium |
| --- | --- | --- | --- | --- | --- | --- |
| Liechtenstein | 3.5 MB | 30 s | 2.4 MB | 6 s | 0.8 MB | 1 s |
| Tübingen | 129.6 MB | 300 s | 83.0 MB | 65 s | 31.0 MB | 52 s |
| Karlsruhe | 155.9 MB | 220 s | 87.1 MB | 88 s | 43.4 MB | 80 s |
| Freiburg | 161.1 MB | 257 s | 103.2 MB | 77 s | 37.9 MB | 58 s |
| Stuttgart | 213.2 MB | 312 s | 128.9 MB | 102 s | 55.9 MB | 112 s |
| Switzerland | 553.5 MB | 946 s | 348.7 MB | 147 s | 136.4 MB | 182 s |

Beyond Liechtenstein the search file takes 0.8 to 1.2 times as long as the tiles, 0.3 to 0.5 s for each MB of
extract. For Europe's 33.0 GB of extracts that is 3 to 5 hours of runner time: 11 to 19 minutes
more for each of the 16 jobs, whose limit is 350 minutes. The download stays the largest part of a
job.

### When something fails

- **An extract cannot be downloaded:** each download is tried for about three minutes. Some of
  GitHub's runners cannot reach Geofabrik's server at all; when the extracts of two regions in a
  row could not be downloaded, the job does not try the rest of its list, and fails. When a build's
  only failures are of this kind, the workflow [`rerun.yml`](../.github/workflows/rerun.yml) runs
  its failed jobs again on other runners, up to the run's third attempt
  (`scripts/rerun_unreachable.py`); after that, or for any other failure, choose "Re-run failed
  jobs" yourself. An error answer such as 404, or an extract that fails its MD5 check twice, fails
  only its region and is never re-run by itself. Geofabrik replaces its extracts every night,
  between about midnight and 03:00 UTC; during that time a sum may not match twice, or the server
  answers 502, and a run again later works. The pipeline never tries to get around a server that
  refuses it.
- **A range request fails:** `versatiles` tries it again by itself, up to 32 times. A cut that still
  broke off is tried again, three times in all, one and two minutes apart.
- **An upload fails:** it is tried again, replacing a half-uploaded file. A rate limit is waited
  out.
- **A region fails:** the other regions of the job are still built, and the job fails at its end,
  naming the region. Choose "Re-run failed jobs": the job keeps every region an earlier attempt
  finished whose files are in the release unchanged (its facts are kept in the run's cache from one
  attempt to the next) and builds the rest; `finish` runs once every list is built. Replacing a file costs two requests instead
  of one. The workflow's token has 1,000 requests an hour, which a first build (about 470) and a
  re-run of some lists stay under; beyond that, the upload waits for the limit to open again.
- **The planet file changed during the build** (VersaTiles builder): `finish` refuses to write a
  manifest of two planet builds. Run the whole build again, with a new tag.
- **A job is run again after the release was published or signed:** the job refuses before it
  uploads or deletes anything.

## Start a build

- **Monthly:** the workflow runs on the 3rd of each month for Europe with Planetiler, into the
  release `<date>-europe`. Geofabrik's extracts are new every day, so each monthly build is new data.
  (With the VersaTiles builder, `--skip-if-current` builds nothing while the newest such release
  already holds the planet files' current build.)

  GitHub turns a scheduled workflow off when a public repository had no activity for 60 days, and
  sends an email first. Turn it on again under Actions → build, or with
  `gh workflow enable build.yml -R gillohner/pubky-maps-regions`.
- **By hand:** run the workflow `build` (Actions → build → Run workflow, or `gh workflow run`):

  | Input | Meaning | Default |
  | --- | --- | --- |
  | `continent` | The continent's id in Geofabrik's index | `europe` |
  | `regions` | A test build: only these region ids, comma-separated | all regions |
  | `tag` | The release's tag | `<date>-<continent>`, with `regions`: `<date>-<continent>-test` |
  | `builder` | `planetiler` or `versatiles` (see [The two builders](#the-two-builders)) | `planetiler` |
  | `carry` | `latest`: also list the other continents of the latest published manifest; `none`: only this build's regions (see [Several continents](#several-continents)) | `latest` |

  A test build of two regions:

  ```sh
  gh workflow run build.yml -R gillohner/pubky-maps-regions \
    -f continent=europe -f regions=liechtenstein,switzerland
  ```

  A test build is built and checked like a full one. Its release is named "Test build", stays a
  pre-release, and `sign_manifest.py` refuses to sign it for the app.

Only one build of a continent runs at a time; a second one waits. GitHub keeps one waiting run per
continent, so a third one started meanwhile cancels the waiting second. `continent` must be a region
without a parent in Geofabrik's index. To build a part of a continent, name its regions.

## Several continents

The app reads one manifest: `regions.json` of the latest published release. A build cuts one
continent. So that this one manifest lists every continent built so far, a full build carries the
other continents of the latest published manifest into its own:

- Their regions go into the new manifest as the latest one has them, after the build's own. Their
  files stay where they are: each file's address is in the published release that holds it.
- Their polygons go into the new boundaries file. The latest boundaries file is downloaded and must
  have the size and SHA-256 its manifest names.
- The continent the build cuts is not carried: its new regions replace the old ones.
- `finish` refuses, and uploads no manifest, when a region would be listed twice, or when a carried
  continent's files of a kind the build also makes have another schema (`openmaptiles@3.16.0`
  beside `shortbread@1.1`, say): the app reads one schema for each kind of file. Build that
  continent again first, or start the build with `carry` `none`.
- A carried file must be a file of a published release of this repository with the manifest's size
  and SHA-256: `finish`, `sign_manifest.py` and `verify_manifest.py --release` compare it there. A
  pre-release, a draft or a test build is refused.
- A test build and a build with `carry` `none` list only their own regions. `carry` `none` drops
  every other continent from the app once the build is published.
- A latest release without a signed `regions.json` fails a full build: carrying nothing would drop
  every other continent from this manifest and each later one. `build_finish.py` has no signing key
  and no `cryptography` package, so it checks the latest `regions.json`'s address, size and SHA-256
  against the release API without verifying its Ed25519 signature; `sign_manifest.py` verifies the
  signature before signing.
- A region Geofabrik moves into the continent being built from another one is listed twice and
  refused. Build the other continent again first (it then leaves the region out), or use `carry`
  `none` and build the other continents again afterwards.
- The app asks a server of its list for a file by its name beside the list's `regions.json` first,
  then at the file's address. Beside `releases/latest/download/regions.json` are only the latest
  build's own files, so for a carried file that first ask answers 404 and the app takes the
  address. A mirror still holds every file the manifest names.

So a continent is added once: build it (`-f continent=north-america`), then sign and publish its
release. It becomes the latest release and lists Europe too. The monthly build of Europe then
carries the other continents on. Only the continent a build cuts gets new data: the others keep
the data of their last build (each region's `data` says how old).

**Never delete, unpublish or change a release whose files the latest manifest names.** Phones would
fail to download those regions, and the next build would refuse to carry them. An older release
can go once no published manifest names its files.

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
   manifest's size and SHA-256 (`boundaries` and `world` only in this release, each region's files
   from one release); a carried continent's file must be so part of the published release
   its address names. Then, unless `--rehearsal`, it verifies the latest published manifest's
   Ed25519 signature with `--public-key` (or the signing key's own public key), requires every
   carried region to match that verified manifest, and checks that every continent the build did
   not cut is in it as the latest manifest has it, or publishing it would hide that continent (a
   build carries what was latest when its `finish` ran: run that job again; `--allow-dropped` signs
   anyway, for a build that is meant to leave continents out, while still refusing unverified carried
   regions). After a change of the signing key, the first build is `carry: none` with
   `--allow-dropped`, and the other continents are built again after it. Then it signs
   and writes `regions.json` into the current folder. When anything differs, it signs nothing and
   says what differs. It also signs nothing when the manifest has a top-level name a build does not
   write, or when the release is a test build.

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
file it cut. So a signed manifest says: these are the sizes and hashes of the files this release,
and for carried continents the published releases it names, serve. For a file GitHub gives no `digest` for, the command downloads the file and hashes it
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
python3 scripts/fetch_inputs.py --out inputs && cp inputs/inputs.json plan/
python3 scripts/build_overture.py --write-duplicates overture/overture-dups.json --plan-info overture/overture.json --work work && cp overture/overture.json plan/
python3 scripts/build_packs.py --regions liechtenstein,monaco --index plan/index-v1.json --inputs inputs --overture-dups overture/overture-dups.json --plan plan --out out
python3 scripts/build_finish.py --plan plan --facts out/packs.json --out out --repo gillohner/pubky-maps-regions
python3 scripts/verify_manifest.py out/regions.unsigned.json --unsigned --files out --all-files
```

With `--builder versatiles` on `plan_build.py` and `build_packs.py`, leave out `fetch_inputs.py`,
`build_overture.py`, `--inputs`, `--overture-dups` and `--plan`.

Run `build_packs.py` with a Python that has pyosmium (see
[Build one yourself](search.md#build-one-yourself)), or pass `--no-overture` to build only the map
and search files, or `--no-search --no-overture` for a manifest of map packs alone.

`out/` then holds the packs, the search files, the Overture places files, the world pack, the
boundaries file and `regions.unsigned.json`. The manifest's addresses are those the files would
have in the plan's release.

## Tests

```sh
pip install cryptography
pip install --no-deps osmium==4.4.0
python3 -m unittest discover -s tests
```

The tests need no network. They use stand-ins for the tools and for GitHub, and sign and verify
with a key made in the test. The search file's tests read a made-up extract of a town that does
not exist (`tests/fixtures/search/seldwyla.osm.pbf`, written by `make_fixture.py` beside it) with
pyosmium; without pyosmium they are skipped. [`test.yml`](../.github/workflows/test.yml) runs all of
them on every pull request, with the pinned pyosmium, and fails when one was skipped.

A pull request that changes the pipeline (`scripts/`, `data/`, `build.yml`, `requirements-ci.txt`
or `requirements-search.txt`) also runs `build.yml`'s job `rehearsal`: it builds Liechtenstein with
each builder from the real sources with the pinned tools (Planetiler, the search file and the
Overture places file from Geofabrik's extract and Overture's release, and the VersaTiles cut), cuts
the world pack, writes the boundaries and both manifests, and checks the files against them. It
uploads nothing and its token can only read.

## Change a pinned tool

`scripts/regionpacks/tools.py` names the version, the download address and the SHA-256 of
`planetiler`, `versatiles` and `pmtiles`. To move to another version, change all three, then run a
test build: `finish` must still pass. A new Planetiler can change the tiles, and its OpenMapTiles
version (the manifest's `schema`) is what the app's style must draw.

Natural Earth's 22 files are pinned in `scripts/regionpacks/planetiler.py`, as Planetiler 0.11.2
reads them. When a newer Planetiler reads other files, list them there with their sizes and
SHA-256; `fetch_inputs.py` refuses any file that is not the pinned one.

pyosmium is pinned in `requirements-search.txt` by version and by the SHA-256 of its wheel for
Python 3.12 on Linux x86-64, and `PYOSMIUM` in `scripts/regionpacks/search.py` names the same
version (a test compares them). To move to another version, change both and run the tests: the
search file of the made-up extract must still hold the same places.
