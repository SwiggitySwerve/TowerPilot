"""Reference frames: a screenshot of a screen the bot held on, so the next narrow escape is written from real frames.

Saved under ``logs/captures/<kind>/`` (git-ignored; the hourly maintenance deletes PNGs there older than 48 hours),
keeping the newest ``keep`` per folder. Never raises: a frame that cannot be written is skipped.
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path

import cv2
import numpy as np

CAPTURE_ROOT = Path(__file__).resolve().parents[1] / "logs" / "captures"


def save_reference_frame(frame: np.ndarray, kind: str, *, keep: int = 50) -> Path | None:
    """Write ``frame`` as ``logs/captures/<kind>/<timestamp>_<kind>.png``; the path, or None when it was not saved."""
    folder = CAPTURE_ROOT / kind
    path = folder / f"{datetime.now():%Y%m%d_%H%M%S}_{kind}.png"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        if not cv2.imwrite(str(path), frame):
            return None
    except (OSError, cv2.error):
        return None
    try:
        for old in sorted(folder.glob(f"*_{kind}.png"))[:-keep]:
            old.unlink(missing_ok=True)
    except OSError:
        pass  # a file in use stays until the next save
    return path
