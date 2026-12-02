"""Reference frames: a screenshot of a screen the bot held on, so the next narrow escape is written from real frames.

Saved under ``logs/captures/<kind>/`` (git-ignored); the hourly maintenance deletes PNGs there older than 48 hours, so
nothing here deletes. Each folder from ``logs`` down is checked before anything is created inside it, and one that is a
link or junction refuses the save; the PNG is encoded in memory and written by Python (any path, Unicode included),
and an existing file is never overwritten. Never raises: a frame that cannot be written is skipped.
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

import cv2
import numpy as np

from towerpilot.runtime.maintenance import _is_link

CAPTURE_ROOT = Path(__file__).resolve().parents[1] / "logs" / "captures"


def _real_folder(folder: Path) -> bool:
    """``folder`` exists, or is created, as a real directory (not a link or junction)."""
    if _is_link(folder):
        return False
    folder.mkdir(exist_ok=True)
    return not _is_link(folder) and folder.is_dir()


def save_reference_frame(frame: np.ndarray, kind: str) -> Path | None:
    """Write ``frame`` as ``logs/captures/<kind>/<timestamp>_<kind>.png``; the path, or None when it was not saved."""
    root = CAPTURE_ROOT
    try:
        for folder in (root.parent, root, root / kind):  # logs, captures, kind: outermost first
            if not _real_folder(folder):
                return None
        ok, png = cv2.imencode(".png", frame)
        if not ok:
            return None
        path = root / kind / f"{datetime.now():%Y%m%d_%H%M%S}_{kind}.png"
        with open(path, "xb") as fh:
            fh.write(png.tobytes())
    except (OSError, cv2.error):
        return None
    return path
