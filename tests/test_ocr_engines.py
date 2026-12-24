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


@pytest.fixture(scope="module")
def ppocr_reader():
    """The PP-OCR worker's reader, in this process."""
    from towerpilot.ocr_engines.rapid import model_files

    if not RapidEngine().available():
        pytest.skip("rapidocr or onnxruntime is not installed")
    from towerpilot.ocr_engines import ppocr_worker

    return ppocr_worker.Reader(*model_files())


def _label(text: str, size: tuple[int, int] = (120, 420), at: tuple[int, int] = (40, 75)):
    import cv2
    import numpy as np

    image = np.full((*size, 3), (60, 40, 30), dtype=np.uint8)
    cv2.putText(image, text, at, cv2.FONT_HERSHEY_SIMPLEX, 1.5, (255, 255, 255), 3, cv2.LINE_AA)
    return image


def test_the_engine_needs_its_model_files(monkeypatch):
    from towerpilot.ocr_engines import rapid

    monkeypatch.setattr(rapid, "MODELS", ("missing.onnx",))
    assert rapid.model_files() is None
    assert not RapidEngine().available()


def test_a_line_is_placed_where_it_is_on_a_full_screen(ppocr_reader):
    image = _label("Tier 11 Wave 4821", (2560, 1080), (200, 1300))
    ((y, x, text),) = ppocr_reader.read(image)
    assert text == "Tier 11 Wave 4821"
    assert abs(x - 200) <= 16 and abs(y - 1265) <= 16


def test_one_changed_character_is_read_again(ppocr_reader):
    """Only identical pixels share a result: a price or a wave that changed is never answered from an earlier read."""
    texts = [ppocr_reader.read(_label(t))[0][2] for t in ("Wave 4821", "Wave 4827", "Wave 4821", "$4.99", "$4.98")]
    assert texts == ["Wave 4821", "Wave 4827", "Wave 4821", "$4.99", "$4.98"]


def test_every_currency_symbol_survives(ppocr_reader):
    """The never-spend checks look for these: a recognizer cut down to ASCII read a euro price as "E9.99"."""
    assert {"$", "\u20ac", "\u00a3", "\u00a5"} <= set(ppocr_reader._chars)


def test_an_empty_or_tiny_crop_reads_as_nothing(ppocr_reader):
    import numpy as np

    for shape in ((1, 1, 3), (8, 8, 3), (3, 900, 3), (400, 300, 3)):
        assert ppocr_reader.read(np.zeros(shape, dtype=np.uint8)) == []


def test_a_currency_symbol_wins_over_the_letter_it_was_misread_as(ppocr_reader):
    """A drawn symbol keeps some of the model's score when a letter beats it; text that only looks like a price does not."""
    import numpy as np

    from towerpilot.ocr_engines import ppocr_worker

    def decoded(text: str, symbol: str, score: float) -> str:
        probs = np.zeros((2 * len(text), len(ppocr_reader._chars)), dtype=np.float32)
        probs[:, 0] = 0.9
        for i, char in enumerate(text):
            probs[2 * i + 1, 0] = 0.0
            probs[2 * i + 1, ppocr_reader._chars.index(char)] = 0.9
        at = next(i for i, char in enumerate(text) if char in "SE5" and text[i + 1 :][:1].isdigit())
        probs[2 * at + 1, ppocr_reader._chars.index(symbol)] = score
        return ppocr_reader._decode(probs)

    enough = ppocr_worker.SYMBOL_SCORE * 1.5
    assert decoded("S0.99", "$", enough) == "$0.99"
    assert decoded("USS14.99", "$", enough) == "US$14.99"
    assert decoded("E9.99", "\u20ac", enough) == "\u20ac9.99"
    assert decoded("S0.99", "$", ppocr_worker.SYMBOL_SCORE / 2) == "S0.99"
    assert decoded("Wave 5821", "$", enough) == "Wave 5821"


def test_compare_reports_lost_lines_and_symbols():
    from towerpilot.ocr_engines.__main__ import compare

    same = [(10, 20, "GAME STATS"), (50, 20, "$4.99")]
    assert compare(same, [(12, 22, "GAME  STATS"), (50, 20, "$4.99")]) == []
    assert compare(same, [(10, 20, "GAME STATS"), (50, 20, "S4.99")]) == [("$4.99", "S4.99")]
    assert compare(same, [(50, 20, "$4.99")]) == [("GAME STATS", "")]
    assert compare([(5, 5, "\u25cf")], []) == []
