"""Frame-to-frame comparison: whether a screen held still between two fresh frames."""
from __future__ import annotations

import numpy as np

_SAME_REGION_MAX_DIFF = 12.0  # mean absolute grey-level change a region may show between two frames and count as same
_TILE_GRID = (8, 4)  # rows, cols: a dialog of about a tile's size moves that tile's mean well past the limit


def same_region(a: np.ndarray, b: np.ndarray, rect: tuple[int, int, int, int]) -> bool:
    """`rect` reads the same on both frames (mean absolute change within `_SAME_REGION_MAX_DIFF`)."""
    x, y, w, h = rect
    ca, cb = a[y : y + h, x : x + w], b[y : y + h, x : x + w]
    if ca.size == 0 or ca.shape != cb.shape:
        return False
    return float(np.abs(ca.astype(np.int16) - cb.astype(np.int16)).mean()) <= _SAME_REGION_MAX_DIFF


def same_tiles(a: np.ndarray, b: np.ndarray) -> bool:
    """Every tile of a rows x cols grid, and of the same grid shifted by half a tile, unchanged: a local change
    cannot hide in a whole-frame mean, nor by straddling the corner of four tiles."""
    if a.shape != b.shape:
        return False
    rows, cols = _TILE_GRID
    h, w = a.shape[:2]
    th, tw = h // rows, w // cols
    for oy, ox in ((0, 0), (th // 2, tw // 2)):
        for y0 in range(oy, h - th + 1, th):
            for x0 in range(ox, w - tw + 1, tw):
                if not same_region(a, b, (x0, y0, tw, th)):
                    return False
    return True
