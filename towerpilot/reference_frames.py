"""Reference frames: a screenshot of a screen the bot held on, so the next narrow escape is written from real frames.

Saved under ``logs/captures/<kind>/`` (git-ignored); the hourly maintenance deletes PNGs there older than 48 hours, so
nothing here deletes. Writes stay inside the capture tree: a capture folder or kind folder that is a link or junction
is refused, the PNG is encoded in memory and written by Python (any path, Unicode included), and an existing file is
never overwritten. Never raises: a frame that cannot be written is skipped.
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

import cv2
import numpy as np

from towerpilot.runtime.maintenance import _is_link

CAPTURE_ROOT = Path(__file__).resolve().parents[1] / "logs" / "captures"


def save_reference_frame(frame: np.ndarray, kind: str) -> Path | None:
    """Write ``frame`` as ``logs/captures/<kind>/<timestamp>_<kind>.png``; the path, or None when it was not saved."""
    root = CAPTURE_ROOT
    folder = root / kind
    try:
        root.mkdir(parents=True, exist_ok=True)
        folder.mkdir(exist_ok=True)
        if _is_link(root) or _is_link(folder):
            return None
        ok, png = cv2.imencode(".png", frame)
        if not ok:
            return None
        path = folder / f"{datetime.now():%Y%m%d_%H%M%S}_{kind}.png"
        with open(path, "xb") as fh:
            fh.write(png.tobytes())
    except (OSError, cv2.error):
        return None
    return path
