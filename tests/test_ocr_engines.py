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


@pytest.mark.parametrize(
    ("read", "at", "right", "score", "text"),
    [
        ("$59.99", 1, "€", 0.05, "$59.99"),
        ("4.999 USD", 4, "q", 0.01, "4.999 USD"),
        ("4.999 GEMS", 4, "q", 0.01, "4.999 GEMS"),
        ("S0.99", 0, "$", 0.05, "$0.99"),
        ("USS14.99", 2, "$", 0.05, "US$14.99"),
        ("E9.99", 0, "\u20ac", 0.05, "\u20ac9.99"),
        ("S5.70", 0, "$", 0.028, "S5.70"),  # as high as a drawn S gets
        ("014", 1, "/", 0.01, "0/4"),
        ("4812", 2, "/", 0.0001, "4812"),
        ("$8.918", 5, "B", 0.003, "$8.91B"),
        ("8.918", 4, "B", 0.003, "8.918"),
        ("8.918", 4, "B", 0.0001, "8.918"),
        ("744.729/1T", 6, "q", 0.01, "744.72q/1T"),
        ("USD 4.999", 8, "q", 0.01, "USD 4.999"),
        ("Wave 5821", 5, "$", 0.05, "Wave 5821"),
    ],
)
def test_a_confused_character_is_corrected_only_by_its_own_score(ppocr_reader, read, at, right, score, text):
    import numpy as np

    probs = np.zeros((2 * len(read), len(ppocr_reader._chars)), dtype=np.float32)
    probs[::2, 0] = 0.9
    for i, char in enumerate(read):
        probs[2 * i + 1, ppocr_reader._chars.index(char)] = 0.9
    probs[2 * at + 1, ppocr_reader._chars.index(right)] = score
    assert ppocr_reader._decode(probs) == text


def _screen(*labels: tuple[str, tuple[int, int]]):
    import cv2

    image = _label("", (2560, 1080))
    for text, at in labels:
        cv2.putText(image, text, at, cv2.FONT_HERSHEY_SIMPLEX, 1.2, (255, 255, 255), 3, cv2.LINE_AA)
    return image


def test_a_row_reads_left_to_right_when_a_value_starts_higher(ppocr_reader):
    """The leaderboard's "Gems 425" must not become "425 Gems", which reads as a gem price."""
    lines = ppocr_reader.read(_screen(("Rank 1", (60, 600)), ("Gems", (400, 604)), ("425", (700, 597)), ("Stones", (60, 700))))
    assert [text for _, _, text in lines] == ["Rank 1", "Gems", "425", "Stones"]


def test_a_symbol_standing_apart_joins_its_amount(ppocr_reader):
    lines = ppocr_reader.read(_screen(("$", (60, 80)), ("416.67K", (110, 80)), ("Wave", (60, 800)), ("4821", (200, 800))))
    assert "$416.67K" in ["".join(text.split()) for _, _, text in lines]
    assert not any("$" in text and "4821" in text for _, _, text in lines)


def test_compare_reports_lost_lines_and_symbols():
    from towerpilot.ocr_engines.__main__ import compare

    same = [(10, 20, "GAME STATS"), (50, 20, "$4.99")]
    assert compare(same, [(12, 22, "GAME  STATS"), (50, 20, "$4.99")]) == []
    assert compare(same, [(10, 20, "GAME STATS"), (50, 20, "S4.99")]) == [("$4.99", "S4.99")]
    assert compare(same, [(50, 20, "$4.99")]) == [("GAME STATS", "")]
    for symbol in ("$", "€", "₹"):
        assert compare([(5, 5, symbol), (5, 110, "5")], [(5, 110, "5")]) == [(symbol, "")]
    assert compare([(5, 5, "\u25cf")], []) == []
    assert compare([(10, 20, "Boss Stats")], [(10, 20, "Boss"), (12, 90, "Stats")]) == []
    assert compare([(10, 20, "x2 this event")], [(10, 76, "x2 this event")]) == []


@pytest.mark.parametrize("extra", ["BUY", "$4.99", "50 GEMS"])
def test_store_boundary_keeps_each_labels_position(ppocr_reader, extra):
    from towerpilot.routines.store import store_gift_tile

    frame = _screen(("PACK", (700, 1245)), (extra, (230, 1262)), ("FREE", (271, 1600)),
                    ("CLAIM", (255, 1708)), ("REWARDS", (232, 1765)))
    lines = ppocr_reader.read(frame)
    assert extra in [t for _, _, t in lines]
    assert store_gift_tile(lines, frame.shape) == ("foreign", None), lines


def test_symbol_outside_tile_does_not_hide_amount_inside(ppocr_reader, monkeypatch):
    from towerpilot.routines.store import store_gift_tile

    frame = _screen()
    boxes = [(35, 1450, 85, 1510), (120, 1450, 160, 1510), (271, 1572, 380, 1600),
             (268, 1691, 410, 1720), (235, 1737, 440, 1770)]
    monkeypatch.setattr(ppocr_reader, "boxes", lambda image: boxes)
    monkeypatch.setattr(ppocr_reader, "_texts", lambda crops: ["$", "5", "FREE", "CLAIM", "REWARDS"] if crops else [])
    lines = ppocr_reader.read(frame)
    assert (1450, 120, "5") in lines
    assert store_gift_tile(lines, frame.shape) == ("foreign", None)


def test_compare_refuses_unreadable_inputs(tmp_path, capsys):
    from towerpilot.ocr_engines.__main__ import main

    path = tmp_path / "bad.png"
    path.write_bytes(b"invalid")
    assert main([str(path)]) == 1
    assert "readable" in capsys.readouterr().out


def test_compare_requires_local_models(monkeypatch):
    from towerpilot.ocr_engines import __main__, rapid

    monkeypatch.setattr(rapid, "MODELS", ("missing.onnx",))
    with pytest.raises(ocr_engines.OcrUnavailable, match="models"):
        __main__._package_reader()


def test_bad_worker_requests_do_not_corrupt_the_next_reply():
    import json

    engine = RapidEngine()
    if not engine.available():
        pytest.skip("PP-OCR models unavailable")
    jobs = [{"id": value, "images": []} for value in ("1\nTP_OCR_READY", "\ud800")]
    jobs += [{"id": "1", "images": value} for value in ({}, "")]
    jobs += [{"id": "2", "images": [{"index": "0\nTP_OCR_READY", "path": "missing"}]}, {"id": "3", "images": []}]
    try:
        result = subprocess.run(engine.command(), input="".join(json.dumps(job) + "\n" for job in jobs),
                                text=True, capture_output=True, timeout=45, check=True)
    finally:
        engine.release()
    assert [line.split("\t")[0] for line in result.stdout.splitlines()] == [
        "TP_OCR_READY", *(["TP_OCR_ERROR"] * (len(jobs) - 1)), "TP_OCR_BEGIN", "TP_OCR_DONE"]


def test_worker_order_survives_batch_parsing_without_moving_labels(monkeypatch):
    from unittest.mock import Mock

    monkeypatch.setattr(ocr, "_engine", RapidEngine())
    worker = Mock()
    worker.recognize.side_effect = lambda entries, deadline, validate: validate(
        ["TP_OCR_IMAGE\t0", "604\t400\tGems", "597\t700\t425"])
    monkeypatch.setattr(ocr, "_WARM", worker)
    assert ocr.read_lines([_label("")]) == [[(604, 400, "Gems"), (597, 700, "425")]]
