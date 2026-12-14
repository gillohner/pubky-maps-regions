"""The two ways a build makes a region's packs, and what each makes.

- `planetiler` (the default): one pack of OpenMapTiles tiles per region, built from the region's own
  OpenStreetMap extract (planetiler.py).
- `versatiles` (the fallback): two packs per region, map and land cover in the Shortbread schema,
  cut from VersaTiles' planet files (cut.py).

The world pack (zoom 0 to 6) is VersaTiles' with either builder: a planet-wide Planetiler build
does not fit a runner.
"""
from __future__ import annotations

from . import cut, planetiler

DEFAULT = "planetiler"
OUTPUTS = {
    "planetiler": (planetiler.OPENMAPTILES,),
    "versatiles": cut.TILE_SETS,
}
WORLD = cut.TILE_SETS


def outputs(builder: str):
    if builder not in OUTPUTS:
        raise ValueError(f"no builder {builder!r}: {', '.join(OUTPUTS)}")
    return OUTPUTS[builder]
