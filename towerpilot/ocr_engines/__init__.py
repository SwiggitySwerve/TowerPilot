"""Text recognition engines. `select()` picks the first one this machine can run, or the one TOWER_PILOT_OCR names.

To support another recognizer, subclass `OcrEngine`, write its worker, and add it to `ENGINES`.
"""
from __future__ import annotations

import os

from towerpilot.ocr_engines.base import OcrEngine
from towerpilot.ocr_engines.rapid import RapidEngine
from towerpilot.ocr_engines.winrt import WinRtEngine

ENGINES: tuple[type[OcrEngine], ...] = (WinRtEngine, RapidEngine)


class OcrUnavailable(OSError):
    """No text recognition engine can run here. An OSError, so callers treat it as any failed read."""


def select() -> OcrEngine:
    wanted = os.environ.get("TOWER_PILOT_OCR", "").strip().lower()
    names = ", ".join(cls.id for cls in ENGINES)
    if wanted and wanted not in {cls.id for cls in ENGINES}:
        raise OcrUnavailable(f"TOWER_PILOT_OCR={wanted!r} is not an OCR engine ({names})")
    for cls in ENGINES:
        if wanted and cls.id != wanted:
            continue
        engine = cls()
        if engine.available():
            return engine
    raise OcrUnavailable(f"No OCR engine can run here ({wanted or names}); install the packages in requirements.txt")
