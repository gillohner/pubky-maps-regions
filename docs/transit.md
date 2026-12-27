# The transit pack

`<region>.transit.pmtiles` holds a region's passenger public transport lines and stops for
[Pubky Maps](https://github.com/gillohner/pubky-maps). It is the file of kind `transit` in
[the manifest](manifest.md), used both offline from downloaded region packs and online via HTTP
Range requests.

This page describes format 1 (`pubky-maps-transit@1`): what goes into the file, its vector layers,
and how to build one locally. [`scripts/regionpacks/transit.py`](../scripts/regionpacks/transit.py)
writes the file.

## What the file is

- A [PMTiles](https://github.com/protomaps/PMTiles) version 3 archive, clustered, with gzipped
  directories and gzipped [Mapbox Vector Tiles](https://github.com/mapbox/vector-tile-spec/tree/master/2.1)
  (version 2, extent `4096`, `64`-unit line buffer) for zooms `6` to `14`.
- Built from the region's OpenStreetMap extract with [pyosmium](https://osmcode.org/pyosmium/)
  `4.4.0` and the Python standard library.
- The same extract gives the same bytes: routes, stops and tiles are written in sorted order with
  `mtime = 0` gzip streams and no build timestamp.

## Vector layers

### `transit_routes` (`LineString`)

Built from OpenStreetMap `type=route` relations whose `route` tag is one of `train`, `subway`,
`light_rail`, `monorail`, `tram`, `ferry`, `trolleybus` or `bus` (skipping `disused`, `abandoned`,
`construction` and `proposed` relations, `platform` and `stop` member ways, and long-distance
`route=bus` coaches identified by `service=long_distance|international|coach`, coach brand in
`network`/`operator`, or a member-way span above `110 km` unless `service=regional`).

| Mode | `minzoom` | Notes |
| --- | ---: | --- |
| `train` (high-speed / long-distance), `subway`, `ferry` | `6` | `service=high_speed|long_distance`, `highspeed=yes`, or `ICE`/`TGV`/`EC`/`IC`/`IR`/`RJ`/`RJX`/`EN`/`NJ`/`AVE`/`THA`/`EST`/`FX` prefix |
| `train` (regional / S-Bahn) | `8` | |
| `light_rail`, `monorail` | `10` | |
| `tram` | `11` | |
| `trolleybus`, `bus` | `13` | |

Routes sharing a way and `mode` are collapsed into one segment spec, and contiguous ways with the
exact same spec inside a tile are coalesced into longer `LineString`s for upright corridor labels.

| Field | Type | Value |
| --- | --- | --- |
| `mode` | String | One of the 8 route modes above |
| `ref` | String | Primary route line number (or `name` when `ref` is absent) |
| `refs` | String | Comma-separated unique line numbers sharing the corridor |
| `colour` | String | Validated `#RRGGBB` from OSM `colour` when set (omitted otherwise) |
| `minzoom` | Number | Zoom threshold (`6`, `8`, `10`, `11` or `13`) |
| `rel_id` | Number | Primary OSM relation ID |
| `name`, `from`, `to`, `operator` | String | Primary route metadata (`from`/`to` filled from first/last named stop when absent) |
| `routes` | String | When >1 distinct line uses the segment, compact JSON of up to 8 lines (`[rel_id, ref, from, to, colour]`), one per distinct `ref` |

### `transit_stops` (`Point`)

Built from named `railway=station|halt|tram_stop|subway_entrance`, `highway=bus_stop`,
`amenity=ferry_terminal|bus_station` and modal `public_transport=station|platform` nodes and closed
ways (skipping standalone numbered/labelled `public_transport=platform` items), deduplicated per
`(normalized name, mode)` within `150 m` keeping primary stop tags before `public_transport`
elements and entrances, nodes before ways, and lowest OSM ID first, while merging the serving
`rel_ids`, `seqs` and `refs`. Stop members of a line that are no stop here themselves (stop
positions on the track, numbered platforms) count for the stop of the same name within `500 m`, else
for the nearest stop (`300 m` for trains, metros and ferries, `100 m` for trams and buses). Stops of the
line's own kind go first (a tram platform beside a station counts for the tram stop).

| Field | Type | Value |
| --- | --- | --- |
| `osm_type`, `osm_id` | Number | Representative OSM element (`0` node, `1` way) |
| `name` | String | Stop name |
| `mode` | String | `rail`, `subway`, `tram`, `ferry` or `bus` |
| `rank`, `minzoom` | Number | `1` (`z10`) stations (`railway=station`), subway stations, ferry terminals, or non-bus stops with >= 5 lines; `2` (`z12`) halts, `amenity=bus_station`, tram stops, subway entrances, `public_transport=station`, non-bus stops with >= 2 lines, or bus hubs with >= 4 lines; `3` (`z13`) other bus stops |
| `refs` | String | Comma-separated sorted line numbers serving the stop |
| `rel_ids` | String | Comma-separated OSM relation IDs of every line that serves the stop |
| `seqs` | String | The stop's position in each line of `rel_ids`, same order: its index among the relation's stop and platform members (the first one when the line passes twice). Sort by it to list a line's stops |

## Build one yourself

Run with the Python environment that has `pyosmium` 4.4.0 (`requirements-search.txt`):

```sh
python3 scripts/build_transit.py --pbf switzerland-latest.osm.pbf --region switzerland --out out --index data/geofabrik-index-v1.json
```
