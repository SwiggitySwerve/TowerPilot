"""Runtime maintenance: delete screen captures older than 48 hours, at tray start and then every hour.

Covers every PNG under ``logs/captures/`` (the tournament reference frames and anything saved beside them) and the
``tp_ocr_*.png`` crops `ocr.read_texts` leaves in the temp folder when a read is killed mid-way. Nothing else is touched.
"""
from __future__ import annotations

import tempfile
import threading
import time
from pathlib import Path
from typing import Callable

CAPTURE_MAX_AGE_SEC = 48 * 3600.0
CLEANUP_INTERVAL_SEC = 3600.0


def prune_old_captures(
    captures_dir: Path,
    *,
    temp_dir: Path | None = None,
    now: float | None = None,
    max_age_sec: float = CAPTURE_MAX_AGE_SEC,
) -> int:
    """Delete capture PNGs (and stale OCR temp crops) last written more than ``max_age_sec`` ago; returns how many."""
    cutoff = (time.time() if now is None else now) - max_age_sec
    temp = Path(tempfile.gettempdir()) if temp_dir is None else temp_dir
    candidates = [*(Path(captures_dir).rglob("*.png") if Path(captures_dir).is_dir() else ()),
                  *(temp.glob("tp_ocr_*.png") if temp.is_dir() else ())]
    deleted = 0
    for path in candidates:
        try:
            if path.is_file() and path.stat().st_mtime < cutoff:
                path.unlink()
                deleted += 1
        except OSError:
            continue  # in use or already gone: the next pass tries again
    return deleted


def start_capture_cleanup(
    captures_dir: Path,
    stop_event: threading.Event,
    *,
    log: Callable[..., object] | None = None,
    interval_sec: float = CLEANUP_INTERVAL_SEC,
    prune: Callable[..., int] = prune_old_captures,
) -> threading.Thread:
    """Run ``prune`` now and then every ``interval_sec`` on a daemon thread until ``stop_event`` is set."""

    def loop() -> None:
        while True:
            try:
                deleted = prune(captures_dir)
            except Exception as exc:  # noqa: BLE001 - maintenance must never take the tray down
                if log is not None:
                    log(f"Capture cleanup failed: {exc}", event="captures_prune_error", error=str(exc))
            else:
                if deleted and log is not None:
                    log(f"Deleted {deleted} screen captures older than 48 h", event="captures_pruned", deleted=deleted)
            if stop_event.wait(interval_sec):
                return

    thread = threading.Thread(target=loop, name="capture-cleanup", daemon=True)
    thread.start()
    return thread
