# The Overture places file

`<region>.overture.db` holds Overture Maps places inside a region's polygon that OpenStreetMap
does not yet list in [`<region>.search.db`](search.md). It is the file of kind `overture` in
[the manifest](manifest.md), kept in its own database so Overture data never mixes into
OpenStreetMap's ODbL database.

This page describes format 1: what goes into the file, how each place gets its Pubky link, its
tables, and how to build one locally. [`scripts/regionpacks/overture.py`](../scripts/regionpacks/overture.py)
writes the file.

## What the file is

- An SQLite database with 4,096-byte pages, in rollback journal mode (never write-ahead mode), so
  a phone can open it read-only where it lies.
- `PRAGMA application_id` is `0x504D524F` ("PMRO") and `PRAGMA user_version` is `1`.
- Built from the Overture Maps `places/place` GeoParquet release (discovered via
  `https://stac.overturemaps.org/catalog.json`) with DuckDB 2.0.1, matched against the region's
  `<region>.search.db` to drop places OpenStreetMap already has.
- The same inputs give the same bytes: places are sorted by grid cell, coordinates and `ov_id`,
  and no build time is stored in the file.

## What goes in

Only Overture places meeting all four conditions enter the file:

1. `operating_status` is `NULL` or `'open'` (`permanently_closed`, `temporarily_closed`, and empty values are excluded).
2. `confidence >= 0.80`.
3. The point lies inside the region's Geofabrik polygon (`Polygon` or `MultiPolygon`).
4. The place does not match any non-line OpenStreetMap place (`kind.line = 0`) in `<region>.search.db`
   within 300 m by:
   - normalized phone number within 250 m,
   - normalized non-portal website within 200 m (exact host+path, or host within 150 m or sharing a name token),
   - exact normalized name (with legal suffixes stripped) within 250 m,
   - whole-word containment or OSM `alt` word match within 150 m,
   - token Jaccard `>= 0.5` within 150 m or distinctive token overlap within 80 m, or
   - string similarity (`SequenceMatcher >= 0.85`) within 120 m.

### Pubky link (`place.uri`)

Each row's `uri` is computed deterministically across the **whole** Overture release (all open
`>= 0.80` places worldwide), so installing or removing neighbouring regions never changes a place's
Pubky target. `scripts/build_overture.py` refuses to build a region without `--duplicates` from
the same release, and `write()` / `build()` require both duplicate sets without empty defaults:

1. Its first valid `http://` or `https://` website (at most 500 characters; longer URLs are
   ignored rather than cut), normalized with lowercased host, fragment and tracking query parameters
   dropped (`utm_*`, `fbclid`, `gclid`, `dclid`, `msclkid`, `mc_cid`, `mc_eid`, `yclid`, `igshid`,
   `_ga`, `_gl`) while keeping scheme, `www.`, path, and other query parameters — **only if** no
   other open `>= 0.80` place in the release has the same website after folding scheme, leading
   `www.`, trailing `/`, and tracking parameters.
2. Otherwise `geo:<lat>,<lon>` rounded to 5 fraction digits (about 1 m, trailing zeros dropped,
   never `-0`), **only if** no other open `>= 0.80` place in the release shares that rounded point.
3. Otherwise `NULL` (co-located places sharing a chain website or having no website stay separate
   read-only places keyed locally by `ov_id`).

## Tables

Coordinates are whole numbers of `1e-7` degrees. Words are cut with the same `normalize` rule as
[the search file](search.md#words).

### `meta`

| Key | Value |
| --- | --- |
| `format` | `1` |
| `region` | The region's id, as in the manifest |
| `source` | `overture@<release>` (e.g. `overture@2026-12-16.0`) |
| `tool` | `duckdb@2.0.1` |
| `uris` | `release` (checked by `overture.check()` to confirm release-wide link uniqueness) |
| `places`, `details`, `words` | Row counts |
| `west`, `south`, `east`, `north` | The box of its places, in `1e-7` degrees (`0` when empty) |

### `place`, `kind`, `cell`, `term`, `prefix`, `word`, `place_word`, `details`

- `kind (id, name, places)`: Overture `taxonomy.primary` (else `basic_category`, else `place`),
  sorted by `name`.
- `place (id, ov_id, name, kind, lat, lon, conf, locality, address, uri)`: numbered from 1 in
  `cell` order (0.01-degree grid `(lat + 900000000) / 100000 * 65536 + (lon + 1800000000) / 100000`).
  `conf` is `round(confidence * 1000)`. `locality` joins `postcode` and `locality`; `address` is
  `freeform`. Indexes: `place_uri (uri)` and `place_kind (kind, id)`.
- `cell (id, first, places)`: contiguous `place.id` range per occupied 0.01-degree cell.
- `term (word, id, places)`, `prefix (prefix, places)`, `word (term, place)`, `place_word (place, term)`:
  words of `name` and `locality` (1–3-letter prefix counts in `prefix`).
- `details (place, facts)`: JSON object with `website`, `phone`, `email` when present.

## Build one yourself

`scripts/build_overture.py` builds `<region>.overture.db` using the pinned DuckDB 2.0.1 binary
(downloaded automatically into `work/tools` on Linux x86-64, or pointed to with `DUCKDB`), and
`scripts/build_packs.py` invokes it after `<region>.search.db` unless `--no-overture` is passed.
Passing `--plan-info <overture.json>` with `--write-duplicates` records the Overture release, STAC
parts and duplicate-file digest for `packs` jobs in `build.yml`. DuckDB defaults to
`--memory-limit 8GB` and spills temporary data into `work/duckdb-tmp` so the whole-release scan
fits inside a 16 GB runner:

```sh
python3 scripts/build_overture.py --write-duplicates work/overture-dups.json --plan-info work/overture.json
python3 scripts/build_overture.py --region liechtenstein --search out/liechtenstein.search.db \
  --duplicates work/overture-dups.json --out out
```

Measured on Overture `2026-12-16.0` with `--memory-limit 8GB`: `--write-duplicates` finished in
10 min 57 s (`657.3 s`), peaked at `8.29 GiB` (`8,687,604 KB` max RSS, `2.34 GB` spilled to
temporary disk), read `19.38 GB` (`19,381,224,772 B`) across the point and website scans, and
wrote a `91.7 MB` (`91,673,181 B`) JSON file (`1,906,909` shared websites and `1,761,101` shared
points). Building Liechtenstein with that file took `5.4 s` and produced `360,448 B` with `769`
places (`341` websites, `319` `geo:`, `109` `NULL`).
