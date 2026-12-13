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

A manifest of one region, with line breaks added. The real document is one line.

```json
{
  "format": 1,
  "type": "pubky-maps-regions",
  "built": "2026-12-13T04:10:00Z",
  "sources": {
    "osm-vector": {"release": "2026-10-27", "data": "2026-10-19T00:00:04Z", "schema": "shortbread@1.1"},
    "landcover-vector": {"release": "2026-11-02", "schema": "versatiles/landcover@1.0"},
    "boundaries": {"release": "2026-12-13"}
  },
  "boundaries": {
    "url": "https://github.com/gillohner/pubky-maps-regions/releases/download/2026-12-13-europe/boundaries-europe.geojson.gz",
    "size": 412345,
    "sha256": "<64 hex digits>"
  },
  "world": {
    "maxzoom": 6,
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
      "files": {
        "tiles": {"url": ".../switzerland.osm-vector.pmtiles", "size": 350586797, "sha256": "..."},
        "landcover": {"url": ".../switzerland.landcover-vector.pmtiles", "size": 4334153, "sha256": "..."}
      }
    }
  ]
}
```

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

| Name | Value |
| --- | --- |
| `osm-vector` | The planet file of the map tiles: `release` is the day it was built, `data` the time of its OpenStreetMap data, `schema` the tile schema a style must draw. |
| `landcover-vector` | The planet file of the land cover: `release` and `schema`. |
| `boundaries` | `release` is the day the index of regions was fetched from Geofabrik. |

Every pack of a manifest comes from the same build of a planet file.

### Regions

| Name | Value |
| --- | --- |
| `id` | The region's id in Geofabrik's index, such as `switzerland` or `us/california`. Unique. |
| `name` | The region's name as Geofabrik writes it. |
| `parent` | The `id` of the region this one is a part of, or `null` for a continent. The parent comes earlier in the list. |
| `bbox` | West, south, east, north of the region's polygon, in degrees. |
| `files` | Only for a region that can be downloaded: its files by kind. |

- A region with `files` can be downloaded and has no parts. A region without `files` is a heading
  for its parts; its size is the sum of theirs.
- The kinds of `files`:

  | Kind | File |
  | --- | --- |
  | `tiles` | The map: PMTiles 3, gzip, vector tiles in `sources.osm-vector.schema`, zoom 0 to 14. Always there. |
  | `landcover` | The land cover: PMTiles 3, gzip, zoom 0 to 10. |

  A later build may add kinds, such as a search index or routing data. A kind a build does not make
  is left out.
- A region's file changed when its `sha256` did. Cutting the same region from the same planet build
  gives the same bytes, so a new release without new data changes nothing for a downloaded region.

### Boundaries

`boundaries` is a gzipped GeoJSON `FeatureCollection` with one feature for every region of the
manifest, headings too. A feature's `id` is the region's `id`, its `properties` are `id`, `name`
and `parent`, and its geometry is the region's `Polygon` or `MultiPolygon` from Geofabrik's index.
The polygons are drawn generously around the borders and overlap at the edges.

### World pack

`world.files` has the same kinds as a region's `files`, for the whole world from zoom 0 to
`maxzoom` (the land cover never beyond its own highest zoom). It draws the map where no region is
downloaded.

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
- **Addresses are per build.** Each build's files live under that build's release, and the manifest
  of a build names only its own files. A published release is not changed afterwards.

## Check a manifest

```sh
pip install cryptography
python3 scripts/verify_manifest.py regions.json --public-key update-feed-key.pub
python3 scripts/verify_manifest.py regions.unsigned.json --unsigned
```

The first command checks the signature and the format. The second checks the format only and needs
no extra package. Add `--files <folder>` to compare downloaded files with the manifest, or
`--release <tag>` to compare the manifest with the files of a GitHub release.
