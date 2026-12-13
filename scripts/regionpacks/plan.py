"""Splits a build's regions over the workflow's jobs.

Each job cuts its regions one after the other. A region's work is estimated from the number of
tiles in its bounding box (what `versatiles convert --bbox` reads), plus a fixed part per region for
the files' checks and uploads.
"""
from __future__ import annotations

from .cut import TILE_SETS
from .geofabrik import tiles_in_bbox

# The fixed work of a region, in tiles: checking, hashing and uploading its files.
REGION_OVERHEAD_TILES = 40_000


def weight(region) -> int:
    return tiles_in_bbox(region.bbox, max(tile_set.max_zoom for tile_set in TILE_SETS)) + REGION_OVERHEAD_TILES


def chunks(packs: list, count: int) -> list[list[str]]:
    """The regions' ids in at most `count` lists of about the same work, the heaviest region first."""
    if count < 1:
        raise ValueError("at least one job is needed")
    bins: list[tuple[int, list[str]]] = [(0, []) for _ in range(min(count, len(packs)))]
    for region in sorted(packs, key=lambda r: (-weight(r), r.id)):
        lightest = min(range(len(bins)), key=lambda i: (bins[i][0], i))
        total, ids = bins[lightest]
        bins[lightest] = (total + weight(region), ids + [region.id])
    return [ids for _, ids in bins]


def default_tag(date: str, root: str, test: bool) -> str:
    """A release's tag: the build's date and what it holds, such as 2026-12-13-europe."""
    return f"{date}-{root}-test" if test else f"{date}-{root}"
