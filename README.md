# Pubky Maps regions

Offline region packs for [Pubky Maps](https://github.com/gillohner/pubky-maps), and the pipeline
that builds them. A pack is the map of one region (a country, or a part of a large one) as files the
app downloads once and then reads without a connection.

Status: the pipeline builds one continent per run, and each manifest lists every continent built
so far ([Several continents](docs/pipeline.md#several-continents)). Published today: Europe, 218
regions, 27.9 GB in all, half of them under 67 MB, the largest (Sweden) 1.7 GB. The packs are the files of this repository's
[releases](https://github.com/gillohner/pubky-maps-regions/releases).

## What a release holds

| File | What it is |
| --- | --- |
| `<region>.openmaptiles.pmtiles` | The region's map: vector tiles in the OpenMapTiles schema, zoom 0 to 14, built from the region's OpenStreetMap extract |
| `<region>.search.db` | The region's search: its named places, its addresses by street and house number, and the details of its places (opening hours, phone, website), built from the same extract |
| `<region>.transit.pmtiles` | The region's passenger public transport lines and stops (vector tiles, zoom 6 to 14), built from the same extract |
| `<region>.overture.db` | Overture Maps places (`confidence >= 0.80`) inside the region that are missing from OpenStreetMap, kept separate from OpenStreetMap's search file |
| `world.osm-vector.pmtiles`, `world.landcover-vector.pmtiles` | The whole world at zoom 0 to 6 in the Shortbread schema, with land cover: the map around the regions |
| `boundaries-<continent>.geojson.gz` | The polygon of every region, to find the region a place is in |
| `regions.unsigned.json` | The manifest as the build wrote it: every region and file with its size and SHA-256 |
| `regions.json` | The same manifest, signed. The app reads this file and trusts nothing else |

- Packs are [PMTiles](https://github.com/protomaps/PMTiles) version 3 with gzip tiles. A pack holds
  every tile that touches the region's polygon. A tile at a border holds what the region's extract
  holds: the region and a strip beyond its border.
- The OpenMapTiles schema is the one of the app's online map style, so a downloaded region looks as
  the online map does.
- There is one pack per region that Geofabrik does not split further. A country with parts, such as
  Germany or France, is a heading in the app, and you download its parts.
- A fallback builder cuts packs from VersaTiles' planet files instead, in the Shortbread schema
  (`<region>.osm-vector.pmtiles` and `<region>.landcover-vector.pmtiles`); see
  [The pipeline](docs/pipeline.md#the-two-builders).
- The search file is an SQLite database the app reads where it lies;
  [The search file](docs/search.md) describes it. The fallback builder makes none.
- [The manifest](docs/manifest.md) describes `regions.json`, and
  [The pipeline](docs/pipeline.md) how a release is built, signed and published.

## Where the data comes from

- **Map data:** OpenStreetMap, © [OpenStreetMap contributors](https://www.openstreetmap.org/copyright),
  available under the [Open Database License](https://opendatacommons.org/licenses/odbl/) (ODbL), in
  [Geofabrik](https://download.geofabrik.de/)'s extracts of each region (ODbL 1.0).
- **Search and transit files of a region:** read from the same extract with
  [pyosmium](https://osmcode.org/pyosmium/). Both hold OpenStreetMap data only (ODbL). See
  [The search file](docs/search.md) and [The transit pack](docs/transit.md).
- **Overture places file of a region:** built from [Overture Maps](https://overturemaps.org/)
  `places/place` GeoParquet releases with [DuckDB](https://duckdb.org/) 2.0.1, filtered to places
  not matched in `<region>.search.db`: Overture Maps Foundation (CDLA-Permissive-2.0), Foursquare
  (Apache-2.0) and AllThePlaces (CC0-1.0). See [The Overture places file](docs/overture.md).
- **Tiles of a region:** built with [Planetiler](https://github.com/onthegomap/planetiler) in the
  [OpenMapTiles](https://openmaptiles.org/) schema. The schema is © OpenMapTiles,
  [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/): a map drawn from these tiles credits
  "© OpenMapTiles © OpenStreetMap contributors". At the low zooms Planetiler adds
  [Natural Earth](https://www.naturalearthdata.com/) (public domain), and for the sea and lakes
  OpenStreetMap's [water polygons](https://osmdata.openstreetmap.de/data/water-polygons.html) and
  [lake centerlines](https://github.com/acalcutt/osm-lakelines), both made from OpenStreetMap (ODbL).
- **World pack and the fallback builder:** [VersaTiles](https://versatiles.org/)' planet files
  `osm-vector` (OpenStreetMap, ODbL) and `landcover-vector`: ESA WorldCover 2021 with
  OpenStreetMap's land use. © OpenStreetMap contributors, ODbL. © ESA WorldCover project 2021 /
  Contains modified Copernicus Sentinel data (2021) processed by ESA WorldCover consortium,
  [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/).
- **Region list and boundaries:** [Geofabrik](https://download.geofabrik.de/)'s index of extracts,
  `index-v1.json`. The polygons are Geofabrik's. Geofabrik gives its data as
  © Geofabrik GmbH and OpenStreetMap contributors, ODbL 1.0. Builds read the copy of the index in
  [`data/`](data/), which is that data and not under this repository's code licence.

Each release names, for every region, the time of the OpenStreetMap data its tiles hold and the
SHA-256 of the extract they were built from.

## Build a region yourself

You need Python 3.12 or newer, Linux on x86-64, and disk for Planetiler's inputs (about 0.9 GB)
plus about ten times the region's extract (Sweden: a 1.1 GB extract, 6.9 GB of temporary files and
a 1.7 GB pack). The search file also needs [pyosmium](https://osmcode.org/pyosmium/) 4.4.0 and
memory of about three times the extract. The tools,
[Planetiler](https://github.com/onthegomap/planetiler) 0.11.2 (its launcher, which brings its own
Java), [`versatiles`](https://github.com/versatiles-org/versatiles-rs) 5.17.1,
[`pmtiles`](https://github.com/protomaps/go-pmtiles) 1.31.2 and
[DuckDB](https://duckdb.org/) 2.0.1, are downloaded into `work/` and checked against pinned SHA-256
sums. On another system, install these versions yourself and set `PLANETILER`, `VERSATILES`,
`PMTILES` and `DUCKDB` to their paths.

1. List the regions and pick an id:

   ```sh
   python3 scripts/list_regions.py --root europe
   ```

2. Download Planetiler's inputs into `inputs/` (Natural Earth, water polygons, lake centerlines):

   ```sh
   python3 scripts/fetch_inputs.py --out inputs
   ```

3. Install pyosmium, which reads the extract for the search file, into a virtual environment
   (the pinned wheel is for Python 3.12; with another Python, `pip install --no-deps osmium==4.4.0`):

   ```sh
   python3 -m venv .venv
   .venv/bin/pip install --no-deps --require-hashes -r requirements-search.txt
   ```

4. Build the region's pack, search file and Overture places file into `out/` (or pass
   `--no-overture` to skip Overture and build only the map and search file):

   ```sh
   python3 scripts/build_overture.py --write-duplicates overture-dups.json
   .venv/bin/python scripts/build_packs.py --regions liechtenstein --inputs inputs --overture-dups overture-dups.json --out out
   ```

   The command downloads the region's extract from Geofabrik, checks it against Geofabrik's MD5
   sum, builds the tiles, the search file and the Overture places file, and deletes the extract.
   Liechtenstein takes a few seconds and makes 2.3 MB of map, 0.8 MB of search and 0.4 MB of
   Overture places; Switzerland's extract is 553 MB, its pack 349 MB, its search file 138 MB and its
   Overture places file 60 MB. It ends with one line per region:

   ```text
   1/1 liechtenstein: extract 3.5 MB (1 s), openmaptiles 2.3 MB (143 tiles, 8 s), search 0.8 MB (3237 places, 12561 addresses, 1819 with details, 1 s), overture 0.4 MB (769 places, 555 matched OSM, 750 with details, 5 s), 15 s
   ```

   `--no-search --no-overture` builds only the map and needs no pyosmium or DuckDB. `--builder
   versatiles` cuts the region from VersaTiles' planet files instead and needs no inputs; it makes
   no search or Overture file.

To also get the world pack, the boundaries and a manifest for your packs, see
[Build a whole manifest locally](docs/pipeline.md#build-a-whole-manifest-locally).

## Run a mirror

A mirror is a folder on a web server that holds `regions.json` and the release's files beside it,
under their own names. The app asks a mirror for a file by its name, and checks every file against
the signed manifest, so a mirror cannot change a pack.

1. Download the published release into a folder. When `regions.json` carries other continents, their
   packs live in the earlier releases that `regions.json` names, so download those releases' files
   into the same folder too (keeping `<tag>`'s `regions.json` last so it stays in place):

   ```sh
   gh release download <earlier-tag> -R gillohner/pubky-maps-regions -D mirror --clobber
   gh release download <tag> -R gillohner/pubky-maps-regions -D mirror --clobber
   ```

2. Check the folder against the signed manifest. `update-feed-key.pub` is the public key in the
   app's repository, `release/update-feed-key.pub`:

   ```sh
   pip install cryptography
   python3 scripts/verify_manifest.py mirror/regions.json --public-key update-feed-key.pub \
     --files mirror --all-files
   ```

   The command ends with an error when the signature, the manifest's format, or a file's size or
   SHA-256 is wrong.

3. Serve the folder over HTTPS. The server must answer range requests, so that a download can
   continue after a break.

In the app, add the address of the mirror's `regions.json` to the region servers in Settings.

## Repository layout

| Path | What |
| --- | --- |
| `scripts/` | The pipeline's commands; each prints its usage with `--help` |
| `scripts/regionpacks/` | Their shared code: region list, cutting, the search file, manifest, GitHub releases |
| `data/` | The copy of Geofabrik's index that builds read, and when it was fetched |
| `tests/` | Unit tests: `python3 -m unittest discover -s tests` (needs `cryptography`, and pyosmium for the search file's); no network |
| `.github/workflows/build.yml` | Builds a continent's packs into a pre-release, monthly and by hand |
| `.github/workflows/rerun.yml` | Runs a build's failed jobs again when they only could not reach Geofabrik |
| `.github/workflows/test.yml` | Runs the tests on every pull request |
| `docs/` | [The manifest](docs/manifest.md), [the search file](docs/search.md), [the Overture places file](docs/overture.md), [the pipeline](docs/pipeline.md), [decisions](docs/decisions.md) |

## Licence

The code is under the [MIT licence](LICENSE). The packs are data under the licences named in
[Where the data comes from](#where-the-data-comes-from).
