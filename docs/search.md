# The search file

`<region>.search.db` holds what the app needs to search a region and to show a place page without
a connection: the region's named places, its addresses by street and house number, and the details
of its places (opening hours, phone, website and so on). It is the file of kind `search` in
[the manifest](manifest.md).

This page describes format 1: what goes into the file, its tables, and the rules a change follows.
[`scripts/regionpacks/search.py`](../scripts/regionpacks/search.py) writes the file.

## What the file is

- An [SQLite](https://www.sqlite.org/fileformat2.html) database with 4,096-byte pages, in rollback
  journal mode (never write-ahead mode), so that a phone can open it read-only where it lies.
- Built from the region's OpenStreetMap extract, the same file the region's tiles are built from,
  with [pyosmium](https://osmcode.org/pyosmium/) 4.4.0. The map, the search and the details of a
  region therefore hold the same day's data and the same OpenStreetMap elements.
- The same extract gives the same bytes with the same versions of Python and SQLite: the file
  names no build time, only the time of its data. (The file's header names the SQLite that wrote
  it, and Python's Unicode tables say what a letter is.)
- `PRAGMA application_id` is `0x504D5253` ("PMRS") and `PRAGMA user_version` is the format, `1`.
- It uses nothing beyond plain tables, tables without a rowid and one index. It needs no full-text
  extension: the words of names are a table of their own (see [Words](#words)).

## What goes in

| What | From OpenStreetMap |
| --- | --- |
| Places | Every node, way and multipolygon relation with a `name` and a tag that says what it is (see [Kinds](#kinds)) |
| Streets and waterways | Every way with a `name` and `highway` (except `bus_stop`, `platform`, `services`, `rest_area`, `construction`, `proposed`, `elevator`, `corridor`, `razed` and `abandoned`), or `waterway` of `river`, `canal` or `stream`, merged as described in [Streets](#streets) |
| Addresses | Every element with `addr:housenumber` and `addr:street`, or `addr:place` where it has no street |
| Details | For every node, way and relation with a `name`: the tags of [Details](#details) it has. A relation that is no area (a site, a route, a stop area) has no point and is no place, but keeps its details |

A way's place is at the middle of its nodes, a relation's at the middle of the nodes of its outer
ring with the most nodes. Text is kept as OpenStreetMap has it, without control characters, without
the characters that turn the direction of text, and without spaces around it, and cut at 500
characters (a kind's value at 80, a house number at 24).

### Kinds

The first of these that an element has says what it is:

1. `place`, except `continent`, `country`, `state`, `province`, `region`, `county`, `municipality`,
   `sea` and `ocean`. A boundary relation that is also tagged `place` is not a place: the town's
   label node is.
2. `aeroway` of `aerodrome`, `terminal` or `heliport`; `railway` of `station`, `halt`, `tram_stop`
   or `subway_entrance`; `highway` of `bus_stop`, `services`, `rest_area` or `motorway_junction`.
3. `amenity`, `shop`, `tourism`, `leisure`, `historic`, `office`, `craft`, `healthcare`,
   `emergency`, `club`, with any value but `no`.
4. `natural`, except `tree`, `tree_row`, `shrub` and `coastline`; `waterway` of `waterfall`, `dam`,
   `weir`, `lock_gate`, `dock` or `boatyard`; `man_made`.
5. `public_transport` of `station` or `platform` on an element without `highway` and `railway`.
6. `boundary` of `national_park` or `protected_area`; `landuse`; `building`.

A named element with none of them is no place, but keeps its details.

The file stores the tag, not a label for it. The app names a kind in its own words ("Café",
"Bus stop") and finds a kind by those words, so the labels can change without a new file.

### Streets

A street is drawn as many ways. The named ways of one name are merged into one place when their
nodes lie in the same or neighbouring squares of 0.003 degrees (about 300 m) and their middles
lie in the same city, town or village. So "Hauptstrasse" is one place in each town it passes
through, and two streets of one name in one town stay two places.

The place is at the middle node of the way nearest the middle of all of them, carries that way's
id, and has the most important `highway` value among them. Waterways are merged the same way.

### District and town

Each place gets the district and the town it lies in, "Hottingen, Zürich", from the region's own
place labels, as the app does for its own offline areas: the nearest district (`borough`,
`suburb`, `quarter`, `neighbourhood`, `hamlet`) and the nearest settlement (`city`, `town`,
`village`), each distance divided by how far a label of its kind reaches.

| Label | Reach |
| --- | --- |
| `city` | 12 km |
| `borough` | 4 km |
| `town` | 5 km |
| `suburb` | 2.5 km |
| `village` | 2 km |
| `quarter` | 1.2 km |
| `hamlet` | 800 m |
| `neighbourhood` | 600 m |

A label farther than its reach names nothing. A settlement's own label has no district and town, a
district's label only its town.

### Details

The tags a place page shows: `opening_hours`, `phone`, `contact:phone`, `website`,
`contact:website`, `email`, `contact:email`, `wheelchair`, `cuisine`, `operator`, `level`,
`payment:lightning`, `payment:lightning_contactless`, `payment:onchain` and `currency:XBT`.

## Words

A name is cut into words as the app's search compares text:

1. Lower case.
2. The accents of Latin letters are removed (`ü` is `u`, `ø` is `o`), and `ß` is `ss`, `æ` is
   `ae`, `œ` is `oe`, `ł` is `l`.
3. Every character that is no letter and no digit separates words. So does a character beyond
   Unicode's Basic Multilingual Plane.

"Café Zürcher Stübli" has the words `cafe`, `zurcher` and `stubli`.

A place is also found by the words of its other names (`alt_name`, `short_name`, `official_name`,
`int_name`, `loc_name`, `name:en`), and a place with the `place` key by its name in every
language (`name:de`, `name:fr`, ...). Words of one character from these names are left out, and
so are the words beyond 500 characters, the last languages' first.

The builder and the app must cut words alike, and find district and town alike.
[`tests/fixtures/search/contract.json`](../tests/fixtures/search/contract.json) holds cases of both.
The tests of this repository and of the app read the same file; change it in both.

## Tables

Coordinates are whole numbers of 1e-7 degrees (OpenStreetMap's own precision): `470012000` is
47.0012 degrees. An element's type is `0` for a node, `1` for a way, `2` for a relation.

### `meta`

`key` and `value`, both text.

| Key | Value |
| --- | --- |
| `format` | `1` |
| `region` | The region's id, as in the manifest |
| `data` | The time of the OpenStreetMap data, UTC, as the extract names it |
| `tool` | What read the extract, `pyosmium@4.4.0` |
| `places`, `streets`, `addresses`, `details`, `words` | How many places (streets and waterways among them), addresses, elements with details, and words of places the file holds |
| `west`, `south`, `east`, `north` | The box of its places, in 1e-7 degrees |

### `place`

One row for each place. The rows are numbered from 1 in the order of the grid (see [`cell`](#cell)),
so the places of one part of the map are neighbours in the file.

| Column | Value |
| --- | --- |
| `id` | The row's number |
| `name` | The `name` tag |
| `alt` | The words of its other names that the name lacks, with spaces between them; null when none |
| `osm_type`, `osm_id` | Its OpenStreetMap element; for a street, one of its ways |
| `kind` | The `id` of its row in `kind` |
| `lat`, `lon` | Its point |
| `locality` | The `id` of its district and town in `locality`; null when no label reaches it |
| `street`, `number`, `area` | Its own address, when it has `addr:street` or `addr:place`: the street's `id` in `street`, its `addr:housenumber` (null without one), and its postcode and town's `id` in `area` (null without them) |

The index `place_kind` on (`kind`, `id`) finds the places of a kind in a part of the map.

### `kind`

| Column | Value |
| --- | --- |
| `id` | Numbered from 1 in the order of `tag_key`, `tag_value`, `line` |
| `tag_key`, `tag_value` | The tag, such as `amenity` and `cafe` |
| `line` | `1` for a kind of merged streets or waterways, else `0` |
| `places` | How many places are of this kind |

### `locality`, `street`, `area`

Each has `id`, numbered from 1 in the order of the names, and `name`: a district and town
("Hottingen, Zürich"), a street's name as addresses write it, and a postcode and town
("8001 Zürich", from `addr:postcode` and `addr:city`).

### `cell`

The grid has cells of 0.01 degrees. A cell's number is its row from the south pole times 65,536
plus its column from 180 degrees west:

```text
(lat + 900000000) / 100000 * 65536 + (lon + 1800000000) / 100000
```

with whole-number division. A row of `cell` has the cell's number as `id`, the `id` of its first
place as `first` and how many places it has as `places`. Only cells with a place have a row. The
places of a box are those of each grid row's cells between its west and east column, which are one
range of place ids each.

### `term`, `prefix`, `word`, `place_word`

| Table | Columns | What |
| --- | --- | --- |
| `term` | `word`, `id`, `places`, `streets` | Every word of the file, numbered from 1 in the order of the words (as SQLite compares text, byte by byte), with how many places and how many address streets have it |
| `prefix` | `prefix`, `places` | For every start of a word of 1, 2 or 3 characters: how many times a place has a word that starts so |
| `word` | `term`, `place` | For each word, the places that have it |
| `place_word` | `place`, `term` | The same pairs, by place |

The words that start with what was typed are one range of `term.word`, and, because the numbers
follow the words, one range of `term.id`, to look up in `word` or to test a place for in
`place_word`.

### `street_word` and `address`

`street_word` has `term` and `street`: for each word, the address streets that have it.

`address` has one row for the houses of one street in one cell of a coarser grid, 0.1 degrees
wide. A cell of that grid has the number
`(lat + 900000000) / 1000000 * 4096 + (lon + 1800000000) / 1000000`.

| Column | Value |
| --- | --- |
| `id` | The `id` of the street in `street` times 8,388,608, plus the cell's number. The rows of one street are one range of ids. |
| `houses` | The houses, packed |

`houses` is one house after the other, in the order of their numbers. Every number in it is a
varint: 7 bits in each byte, the lowest first, with the high bit set on every byte but the last.

| Part | Value |
| --- | --- |
| Length | The number of bytes of the house number |
| House number | UTF-8: `addr:housenumber` in lower case without spaces ("12 A" is `12a`) |
| Latitude | The distance north of the cell's south edge, in 1e-7 degrees (0 to 999,999) |
| Longitude | The distance east of the cell's west edge |
| Element | The element's id times 4, plus its type; 0 for a house that only a named place gives (the element is that place, listed under its name) |
| Area | The `id` of its postcode and town in `area`, or 0 for none |

- An `addr:housenumber` with several numbers ("3;5") is one house for each, up to eight.
- Of several elements with one street and number within about 55 m of each other, one is kept: an
  address without a name before a named place, one with a postcode or town before one without.

### `details`

`osm_id`, `osm_type` and `facts`: a JSON object of the element's tags of [Details](#details),
such as `{"opening_hours":"Mo-Fr 07:00-18:30","phone":"+41 44 000 00 01"}`.

## Sizes

Built on 2026-12-15 from Geofabrik's extracts of 2026-12-13:

| Region | Extract | Search file | Gzipped | Places | Addresses | With details | Peak memory |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Liechtenstein | 3.5 MB | 0.8 MB | 0.4 MB | 3,237 | 12,561 | 1,819 | 0.1 GB |
| Switzerland | 553.5 MB | 137.6 MB | 67.0 MB | 612,758 | 2,193,551 | 240,379 | 1.7 GB |
| Baden-Württemberg (its four parts as one extract) | 656.3 MB | 169.5 MB | 81.7 MB | 719,476 | 2,868,599 | 312,268 | 1.9 GB |

- A search file is about a quarter of its extract (23 to 26 % for these three). Europe's extracts
  are 33.0 GB, so by that share its search files come to about 8 GB, 4 GB gzipped; the largest
  extract, Sweden's 1.1 GB, gives a file far under the 2 GiB a release file may have.
- Where the bytes go, in Switzerland's file: addresses 40 MB (18 bytes each), places 31 MB, the
  word tables 32 MB, details 18 MB, the index of kinds 9 MB.
- The build reads the extract twice (once for the relations of multipolygons) on one thread, and
  writes the file in about a fifth of the time. Build times on a runner are in
  [The pipeline](pipeline.md#what-a-build-does).

## Versions

- **`format` rises for a change an app of format 1 cannot read correctly**: a table or column of
  this page that is removed or changes its meaning, or another way to cut words. The file then
  gets a new kind in the manifest beside `search`, as
  [the manifest's rules](manifest.md#versions) ask, so older apps keep the files they can read.
- **A new table or column does not change the format.** A reader ignores what it does not know.
- **A change of what goes in does not change the format**: another kind of place, another detail
  tag. A reader must not rely on a kind or a tag being there.

## Build one yourself

You need Python 3.12 or newer and pyosmium 4.4.0. The pinned wheel in
[`requirements-search.txt`](../requirements-search.txt) is for Python 3.12 on Linux x86-64;
anywhere else, install it with `pip install --no-deps osmium==4.4.0`.

1. Install pyosmium into a virtual environment:

   ```sh
   python3 -m venv .venv
   .venv/bin/pip install --no-deps --require-hashes -r requirements-search.txt
   ```

   The build refuses another version of pyosmium than the one the file's `tool` names.

2. Build the file from an extract you downloaded, into `out/`:

   ```sh
   .venv/bin/python scripts/build_search.py --extract liechtenstein-latest.osm.pbf --region liechtenstein --out out
   ```

   The command prints the file's facts and ends with one line:

   ```text
   liechtenstein.search.db: 0.8 MB, 3237 places (1284 streets and waterways), 12561 addresses, 1819 with details, 1 s
   ```

3. Look into it with any SQLite tool:

   ```sh
   sqlite3 out/liechtenstein.search.db "SELECT p.name, k.tag_value FROM term t JOIN word w ON w.term = t.id JOIN place p ON p.id = w.place JOIN kind k ON k.id = p.kind WHERE t.word = 'vaduz' LIMIT 5"
   ```

`scripts/build_packs.py` builds the search file with the region's tiles (see
[The pipeline](pipeline.md)); `--no-search` leaves it out.
