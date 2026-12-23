"""Which text recognizer runs, and the worker protocol every engine speaks."""
from __future__ import annotations

import subprocess

import pytest

from towerpilot import ocr, ocr_engines
from towerpilot.ocr_engines.rapid import RapidEngine
from towerpilot.ocr_engines.winrt import WinRtEngine


def test_the_first_engine_that_can_run_is_chosen(monkeypatch):
    monkeypatch.delenv("TOWER_PILOT_OCR", raising=False)
    monkeypatch.setattr(WinRtEngine, "available", lambda self: True)
    monkeypatch.setattr(RapidEngine, "available", lambda self: True)
    assert ocr_engines.select().id == "winrt"
    monkeypatch.setattr(WinRtEngine, "available", lambda self: False)
    assert ocr_engines.select().id == "rapidocr"


def test_the_environment_can_name_the_engine(monkeypatch):
    monkeypatch.setattr(RapidEngine, "available", lambda self: True)
    monkeypatch.setenv("TOWER_PILOT_OCR", "RapidOCR")
    assert ocr_engines.select().id == "rapidocr"
    monkeypatch.setenv("TOWER_PILOT_OCR", "tesseract")
    with pytest.raises(ocr_engines.OcrUnavailable, match="not an OCR engine"):
        ocr_engines.select()


def test_no_engine_counts_as_failing_ocr(monkeypatch):
    import numpy as np

    monkeypatch.delenv("TOWER_PILOT_OCR", raising=False)
    monkeypatch.setattr(ocr, "_engine", None)
    for cls in ocr_engines.ENGINES:
        monkeypatch.setattr(cls, "available", lambda self: False)
    for _ in range(ocr.FAILING_AFTER):
        with pytest.raises(ocr.ERRORS):
            ocr.read_lines([np.zeros((8, 8, 3), dtype=np.uint8)])
    assert ocr.failing()


def test_a_module_planted_beside_the_worker_copy_is_not_imported(tmp_path):
    """The copy runs from the shared temp folder: Python must not look for modules there."""
    script = tmp_path / "worker.py"
    script.write_text("import json; print(json.__file__)", encoding="utf-8")
    (tmp_path / "json.py").write_text("print('planted')", encoding="utf-8")
    out = subprocess.run(RapidEngine().arguments(str(script)), capture_output=True, text=True, timeout=20).stdout
    assert out and "planted" not in out and str(tmp_path) not in out


def test_this_machines_engine_reads_the_probe_text():
    """The real worker, end to end: started, asked and shut down."""
    try:
        engine = ocr_engines.select()
    except ocr_engines.OcrUnavailable as exc:
        pytest.skip(str(exc))
    import cv2
    import numpy as np

    image = np.zeros((64, 300, 3), dtype=np.uint8)
    cv2.putText(image, "TOWER 4821", (10, 46), cv2.FONT_HERSHEY_SIMPLEX, 1.2, (255, 255, 255), 2, cv2.LINE_AA)
    previous, ocr._engine = ocr._engine, engine
    warm, ocr._WARM = ocr._WARM, ocr.WarmOCR()
    try:
        assert "4821" in ocr.read_texts([image, image], timeout=10.0)[1]
    finally:
        ocr._WARM.close()
        engine.release()
        ocr._engine, ocr._WARM = previous, warm
