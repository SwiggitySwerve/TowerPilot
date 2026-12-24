"""PaddleOCR's models on ONNX Runtime, on the CPU: any operating system. The models are the files in the `rapidocr`
package; its code is not used, because ppocr_worker.py reads the game's screens about seven times as fast."""
from __future__ import annotations

import sys
from importlib.util import find_spec
from pathlib import Path

from towerpilot.ocr_engines.base import OcrEngine

MODELS = ("PP-OCRv6_det_small.onnx", "PP-OCRv6_rec_small.onnx")


def model_files() -> list[Path] | None:
    """The detection and recognition models, or None when the package (or a file in it) is missing."""
    spec = find_spec("rapidocr")  # finds the folder without importing the package
    for folder in (spec.submodule_search_locations or []) if spec else []:
        files = [Path(folder) / "models" / name for name in MODELS]
        if all(f.is_file() for f in files):
            return files
    return None


class RapidEngine(OcrEngine):
    id = "rapidocr"
    script = Path(__file__).with_name("ppocr_worker.py")
    startup_timeout_sec = 45.0  # it loads two models
    image_suffix = ".bmp"  # uncompressed: a full screen takes a tenth of a PNG's time to write and read
    time_factor = 4.0

    def available(self) -> bool:
        return find_spec("onnxruntime") is not None and model_files() is not None

    def arguments(self, script: str) -> list[str]:
        # -P: the script copy sits in the shared temp folder, where another user could plant a module it imports
        return [sys.executable, "-P", "-u", script, *map(str, model_files() or ())]

    def crop_scale(self, requested: float) -> float:
        return 1.0  # enlarging a crop, which WinRT needs, only slows this one down (measured 2026-12-23)
