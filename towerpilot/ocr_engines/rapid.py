"""RapidOCR (PaddleOCR models on ONNX Runtime, on the CPU): any operating system. The models ship in its package."""
from __future__ import annotations

import sys
from importlib.util import find_spec
from pathlib import Path

from towerpilot.ocr_engines.base import OcrEngine


class RapidEngine(OcrEngine):
    id = "rapidocr"
    script = Path(__file__).with_name("rapid_worker.py")
    startup_timeout_sec = 45.0  # it loads two models
    time_factor = 4.0

    def available(self) -> bool:
        return find_spec("rapidocr") is not None and find_spec("onnxruntime") is not None

    def arguments(self, script: str) -> list[str]:
        # -P: the script copy sits in the shared temp folder, where another user could plant a module it imports
        return [sys.executable, "-P", "-u", script]

    def crop_scale(self, requested: float) -> float:
        return 1.0  # enlarging a crop, which WinRT needs, only slows this one down (measured 2026-12-23)
