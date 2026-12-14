"""Splits a build's regions over the workflow's jobs.

Each job builds its regions one after the other. A region's work is estimated from the number of
tiles in its bounding box (what `versatiles convert --bbox` reads), plus a fixed part per region for
the files' checks and uploads.

With Planetiler, a region's work is mostly downloading and reading its extract. When an earlier
build says how large each extract was, the work is estimated from that (`extract_weights`).
"""
from __future__ import annotations

from .geofabrik import tiles_in_bbox

MAX_ZOOM = 14
# The fixed work of a region, in tiles: checking, hashing and uploading its files.
REGION_OVERHEAD_TILES = 40_000


def weight(region) -> int:
    return tiles_in_bbox(region.bbox, MAX_ZOOM) + REGION_OVERHEAD_TILES


# With extract sizes: the fixed work of a region in bytes, and what one tile of its bounding box adds
# (Planetiler writes every tile of the polygon, so a region of open sea is mostly tiles, not data).
REGION_OVERHEAD_BYTES = 20_000_000
BYTES_PER_BBOX_TILE = 5  # Svalbard: 3.6 million tiles of sea in 26 s, as long as 20 MB of download


def extract_weights(packs: list, sizes: dict[str, int]) -> dict[str, int]:
    """Each region's work from its extract's size (the median for a region the sizes do not name)."""
    known = sorted(sizes[region.id] for region in packs if region.id in sizes)
    median = known[len(known) // 2] if known else 0
    return {region.id: sizes.get(region.id, median) + REGION_OVERHEAD_BYTES
            + tiles_in_bbox(region.bbox, MAX_ZOOM) * BYTES_PER_BBOX_TILE for region in packs}


def chunks(packs: list, count: int, weights: dict[str, int] | None = None) -> list[list[str]]:
    """The regions' ids in at most `count` lists of about the same work, the heaviest region first."""
    if count < 1:
        raise ValueError("at least one job is needed")
    work = weights if weights is not None else {region.id: weight(region) for region in packs}
    bins: list[tuple[int, list[str]]] = [(0, []) for _ in range(min(count, len(packs)))]
    for region in sorted(packs, key=lambda r: (-work[r.id], r.id)):
        lightest = min(range(len(bins)), key=lambda i: (bins[i][0], i))
        total, ids = bins[lightest]
        bins[lightest] = (total + work[region.id], ids + [region.id])
    return [ids for _, ids in bins]


def default_tag(date: str, root: str, test: bool, builder: str = "planetiler") -> str:
    """A release's tag: the build's date and what it holds, such as 2026-12-13-europe.

    A build with the fallback builder says so (2026-12-13-europe-versatiles).
    """
    tag = f"{date}-{root}" if builder == "planetiler" else f"{date}-{root}-{builder}"
    return f"{tag}-test" if test else tag
