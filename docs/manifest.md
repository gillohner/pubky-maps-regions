# The manifest

`regions.json` lists every region of a build and the files to download for it. The app reads it to
show the region list, to find the region a place is in, and to check each downloaded file.

This page describes format 1: the signed file, the manifest inside it, and the rules a change to
the format follows.

## The signed file

`regions.json` holds the manifest as a string, and an Ed25519 signature over that string's exact
UTF-8 bytes:

```json
{"manifest": "{\"format\":1,\"type\":\"pubky-maps-regions\", ...}", "signature": "<base64, 64 bytes>"}
```

- The app checks the signature with the public key it also checks its update feed with
  (`release/update-feed-key.pub` in the app's repository: the key's 32 bytes as base64). It reads
  the manifest only after the signature is valid.
- The signature covers the string as it is. A reader must check the bytes of the string and then
  parse them, never parse and write the manifest again before checking.
- The same key signs the app's update feed, so neither document may pass as the other:
  - A reader of manifests requires `type` to be `"pubky-maps-regions"`, which no update feed has.
  - A manifest never has one of the update feed's names at its top level (`feed`, `app`, `channel`,
    `versionCode`, `versionName`, `minSdk`, `apk`, `published`). A reader refuses a manifest that
    has one. The outer names (`manifest`, `feed`) are not signed and prove nothing.
  - `scripts/sign_manifest.py` signs only a manifest whose top-level names are exactly those of
    [Top level](#top-level).

`regions.unsigned.json` is the manifest alone, as the build wrote it: the same bytes that become
the string. Check either file with `scripts/verify_manifest.py`.

## The manifest

A manifest of one region, built with Planetiler, with line breaks added. The real document is one
line.

```json
{
  "format": 1,
  "type": "pubky-maps-regions",
  "built": "2026-12-13T21:40:00Z",
  "sources": {
    "tiles": {
      "schema": "openmaptiles@3.16.0",
      "tool": "planetiler@0.11.2",
      "inputs": {
        "natural-earth": {"version": "5.1.2", "files": 22, "sha256": "..."},
        "water-polygons": {"size": 791246178, "sha256": "...", "modified": "Sun, 13 Dec 2026 06:11:29 GMT"},
        "lake-centerlines": {"size": 67884453, "sha256": "...", "modified": "Wed, 11 Nov 2026 10:40:05 GMT"}
      }
    },
    "search": {"schema": "pubky-maps-search@1", "tool": "pyosmium@4.4.0"},
    "boundaries": {"release": "2026-12-13"}
  },
  "boundaries": {
    "url": "https://github.com/gillohner/pubky-maps-regions/releases/download/2026-12-13-europe/boundaries-europe.geojson.gz",
    "size": 562737,
    "sha256": "<64 hex digits>"
  },
  "world": {
    "maxzoom": 6,
    "sources": {
      "tiles": {"schema": "shortbread@1.1", "tool": "versatiles@5.17.1", "release": "2026-10-27", "data": "2026-10-19T00:00:04Z"},
      "landcover": {"schema": "versatiles/landcover@1.0", "tool": "versatiles@5.17.1", "release": "2026-11-02"}
    },
    "files": {
      "tiles": {"url": ".../world.osm-vector.pmtiles", "size": 34132697, "sha256": "..."},
      "landcover": {"url": ".../world.landcover-vector.pmtiles", "size": 27812534, "sha256": "..."}
    }
  },
  "regions": [
    {"id": "europe", "name": "Europe", "parent": null, "bbox": [-32.683233, 29.635548, 46.75348, 81.47299]},
    {
      "id": "switzerland",
      "name": "Switzerland",
      "parent": "europe",
      "bbox": [5.9544, 45.8164, 10.4958, 47.8113],
      "data": "2026-12-12T21:21:21Z",
      "extract": {"size": 553340901, "sha256": "..."},
      "files": {
        "tiles": {"url": ".../switzerland.openmaptiles.pmtiles", "size": 348605906, "sha256": "..."},
        "search": {"url": ".../switzerland.search.db", "size": 137576448, "sha256": "..."}
      }
    }
  ]
}
```

A build with the VersaTiles builder has the same shape. Its `sources` has `tiles` (`shortbread@1.1`)
and `landcover` (`versatiles/landcover@1.0`), each with the planet file's `release`; its regions
have `files.tiles` and `files.landcover`, the planet's `data` time, and no `extract` and no
`files.search`.

### Top level

| Name | Value |
| --- | --- |
| `format` | `1`. See [Versions](#versions). |
| `type` | `"pubky-maps-regions"`. |
| `built` | When the manifest was written, UTC. |
| `sources` | What the files were made from. See [Sources](#sources). |
| `boundaries` | A [file](#files): the regions' polygons. See [Boundaries](#boundaries). |
| `world` | The map around the regions. See [World pack](#world-pack). |
| `regions` | The regions, each parent before its parts. See [Regions](#regions). |

### Files

Every file is an object with three names:

| Name | Value |
| --- | --- |
| `url` | The file's `https` address. Its last part is the file's name. |
| `size` | The file's size in bytes: more than 0 and less than 2 GiB (2,147,483,648). |
| `sha256` | The file's SHA-256 as 64 lower-case hex digits. |

A file's name is unique in the manifest. A mirror serves each file under this name beside its
`regions.json`, so the app can ask a mirror for the file by its name, and use `url` otherwise. The
app accepts a downloaded file only with this size and SHA-256, wherever it came from.

### Sources

`sources` has one entry for every kind of file the regions have, and `boundaries`:

| Name | Value |
| --- | --- |
| `<kind>.schema` | The schema of the files, with its version, such as `openmaptiles@3.16.0` or `shortbread@1.1` for tiles and `pubky-maps-search@1` for search files. The app draws tiles with the style for their schema, and reads a search file only in a format it knows. |
| `<kind>.tool` | What made the files, with its version, such as `planetiler@0.11.2`. |
| `<kind>.release` | When the source the files were cut or built from was released (VersaTiles' planet files and Overture Maps releases). |
| `tiles.inputs` | With Planetiler: the inputs besides each region's extract, with their sizes and SHA-256. For people; the app ignores it. |
| `boundaries.release` | The day the index of regions was fetched from Geofabrik, for the build's own regions. A carried continent's polygons are those of its own build's index. |

`sources` describes the build that wrote the manifest. Every file of a kind in the manifest has the
same schema. The files of one build were made by the same tool from the same build of their
source; a continent carried from an earlier build (see [Versions](#versions)) may be of an older
tool or source release, which that build's release names.

### Regions

| Name | Value |
| --- | --- |
| `id` | The region's id in Geofabrik's index, such as `switzerland` or `us/california`: lower-case letters and digits, parts joined by `-` or `/`. Unique. |
| `name` | The region's name as Geofabrik writes it. |
| `parent` | The `id` of the region this one is a part of, or `null` for a continent. The parent comes earlier in the list. |
| `bbox` | West, south, east, north of the region's polygon, in degrees. |
| `data` | Only with `files`: the time of the OpenStreetMap data the region's files hold, UTC. |
| `extract` | Only with `files`, when the files were built from the region's OpenStreetMap extract: its `size` and `sha256`. |
| `files` | Only for a region that can be downloaded: its files by kind. |

- A region with `files` can be downloaded and has no parts. A region without `files` is a heading
  for its parts; its size is the sum of theirs.
- The kinds of `files`:

  | Kind | File |
  | --- | --- |
  | `tiles` | The map: PMTiles 3, gzip, vector tiles in `sources.tiles.schema`, zoom 0 to 14. Always there. |
  | `landcover` | The land cover: PMTiles 3, gzip, zoom 0 to 10. Only from the VersaTiles builder; the OpenMapTiles schema has land cover in `tiles`. |
  | `search` | [The search file](search.md): an SQLite database of the region's named places, addresses and place details, built from the region's extract. Only from the Planetiler builder. Every region of a build has one, or none has. |
  | `transit` | [The transit pack](transit.md): PMTiles 3, gzip, vector tiles of passenger public transport routes and stops, zoom 6 to 14, built from the region's extract. Only from the Planetiler builder. |
  | `overture` | [The Overture places file](overture.md): an SQLite database of open Overture Maps places inside the region that do not match OpenStreetMap's search file. |

  A later build may add kinds, such as routing data, each with its entry in `sources`. A kind a
  build does not make is left out.
- Regions of one build may hold data of different days: Geofabrik makes each extract on its own.
- A region's file changed when its `sha256` did.
- A tile at the border of a region holds what the region's extract holds: the region and the strip
  of Geofabrik's polygon beyond its border. Where two downloaded regions meet, each has its own
  tiles of the border, each with its own side.

### Boundaries

`boundaries` is a gzipped GeoJSON `FeatureCollection` with one feature for every region of the
manifest, headings too. A feature's `id` is the region's `id`, its `properties` are `id`, `name`
and `parent`, and its geometry is the region's `Polygon` or `MultiPolygon` from Geofabrik's index.
The polygons are drawn generously around the borders and overlap at the edges.

### World pack

`world.files` holds the whole world from zoom 0 to `maxzoom` (the land cover never beyond its own
highest zoom), and `world.sources` says what its kinds of file are, as `sources` does for the
regions, with the time of its OpenStreetMap data. It draws the map where no region is downloaded.
The world can be in another schema than the regions: today it is cut from VersaTiles' planet files
(Shortbread) with either builder.

## Versions

- **Readers ignore names they do not know**, at every level: top level, `sources`, a region, a
  region's `files`, a file. The pipeline adds names without changing `format`. The one exception is
  the update feed's names at the top level, which a reader refuses (see
  [The signed file](#the-signed-file)). A new top-level name also needs a signing script that
  knows it.
- **`format` rises only for a change an older app cannot read correctly**: a name of this page that
  is removed or changes its meaning, or a file whose content an app of format 1 cannot read under
  the same kind. An app refuses a manifest whose `format` it does not know and keeps the last one
  it could read.
- **A kind of file keeps its content format.** A pack in another container or compression gets a new
  kind beside the old one, not the old kind's name.
- **`id`s stay.** A region keeps its id across builds as long as Geofabrik keeps it. When Geofabrik
  splits or renames a region, the old id is gone from the next manifest and the app offers the new
  regions for the place.
- **Addresses are per build.** Each build's files live under that build's release. A manifest names
  its own build's files and, for the other continents it carried from the latest published manifest,
  the files of the published releases that hold them ([Several continents](pipeline.md#several-continents)).
  A published release is not changed afterwards, and is not deleted while the latest manifest names
  its files.

## Check a manifest

```sh
pip install cryptography
python3 scripts/verify_manifest.py regions.json --public-key update-feed-key.pub
python3 scripts/verify_manifest.py regions.unsigned.json --unsigned
```

The first command checks the signature and the format. The second checks the format only and needs
no extra package. Add `--files <folder>` to compare downloaded files with the manifest, or
`--release <tag>` to compare the manifest with the files of a GitHub release.
