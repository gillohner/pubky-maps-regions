# Decisions

One line per decision, newest last: `- YYYY-MM-DD **Decision.** Why.` The decisions about the pack
format, the cut and the manifest's shape that the app shares are in the app's repository
(`docs/decisions/offline.md`, "Region packs").

- 2026-12-13 **The pipeline is Python with only the standard library; signing and checking a signature need `cryptography`.** The build's jobs then run on a runner as it comes, and the signing machine needs one package.
- 2026-12-13 **The tools that cut packs (`versatiles` 5.17.1, `pmtiles` 1.31.2) are release downloads pinned by SHA-256, and actions are pinned by commit.** A build must not change because a tool or an action did.
- 2026-12-13 **A pack is checked by reading its PMTiles header and metadata in our own code, not by reading a tool's printed text.** The checks (version 3, gzip, zooms, tile count, under 2 GiB) are what the app relies on, and the planet build a pack holds is in its metadata.
- 2026-12-13 **Every build writes into a pre-release and never into a published release or one that has `regions.json`.** The app's default address is the latest published release, so an unsigned or half-built release must never be the latest, and files a signed manifest names must not change.
- 2026-12-13 **The build has no signing key; it rehearses the signing with a key made for the run.** The key that signs manifests also signs app updates and stays on one machine; the rehearsal still proves on every build that the release can be signed and verified.
- 2026-12-13 **`sign_manifest.py` compares the manifest with the SHA-256 GitHub computed for each release file, and downloads and hashes a file only when GitHub gives none.** The build already compared that value with the file it cut, and downloading 26 GB again on the signing machine would prove the same.
- 2026-12-13 **Release files are uploaded through GitHub's API by our own code, one request per file.** The answer carries the stored size and SHA-256 to compare at once, and a build of 440 files stays far under the token's 1,000 requests an hour.
- 2026-12-13 **The regions are split over 16 jobs by the number of tiles in their bounding boxes, eight jobs at a time.** The bounding box is what is read from the planet file; eight runners keep the load on VersaTiles' server moderate and a build well under the six hours a job may run.
- 2026-12-13 **A region that fails does not stop its job's other regions, and the job fails at its end.** One broken region should cost one re-run of one list, not hide behind a green build or lose the other regions' work.
- 2026-12-13 **The monthly run builds nothing while the newest build holds the planet files' current build.** VersaTiles rebuilt its planet four times in 2026; the same packs again would only cost traffic.
- 2026-12-13 **The manifest gets a `world` entry: the whole world at zoom 0 to 6 from both tile sets.** The app draws it around the downloaded regions; it is not a region of the tree, so it has its own name.
- 2026-12-13 **A region id with a slash (`us/california`) becomes a file name with a dash (`us-california.osm-vector.pmtiles`).** A release file's name cannot hold a slash, and the id itself stays Geofabrik's in the manifest.
- 2026-12-13 **The boundaries file holds every region of the manifest, headings too, with Geofabrik's polygons unchanged.** The app then finds a place's region and its country from one file, and unchanged polygons are the ones the packs were cut with.
