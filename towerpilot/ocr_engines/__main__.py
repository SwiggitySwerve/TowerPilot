"""Compare text recognizers on saved screens, on this machine. Never taps, and never touches the emulator.

    python -m towerpilot.ocr_engines IMAGE_OR_FOLDER... [--engines winrt,rapidocr] [--limit 40]

The first engine is the reference: the summary counts its lines that another engine reads differently. `package` is the
`rapidocr` package's own code on the same models. The report holds text from the screens, so it stays in logs/, which git
ignores.
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
import unicodedata
from collections.abc import Callable
from pathlib import Path

import cv2
import numpy as np

from towerpilot import ocr, ocr_engines

Line = tuple[int, int, str]  # y, x, text
SUFFIXES = {".png", ".jpg", ".jpeg", ".bmp", ".webp"}
REPORT = Path(__file__).resolve().parents[2] / "logs" / "ocr_compare.json"
NEAR = (24, 80)  # pixels a line's top left corner may differ by, down and across (an icon can be in one's box)


def _plain(text: str) -> str:
    return "".join(text.split())


def compare(reference: list[Line], other: list[Line]) -> list[tuple[str, str]]:
    """The reference's lines the other engine did not read the same, each with what it read there."""
    lost = []
    for y, x, text in reference:
        if not any(c.isalnum() or unicodedata.category(c) == "Sc" for c in text):
            continue  # a dot or an icon taken for text
        row = sorted((ox, t) for oy, ox, t in other if abs(oy - y) < NEAR[0] and ox > x - NEAR[1])
        # One line here can be several there
        starts = [i for i, (ox, _) in enumerate(row) if ox < x + NEAR[1]]
        joined = {_plain("".join(t for _, t in row[i:j])) for i in starts for j in range(i + 1, len(row) + 1)}
        if _plain(text) not in joined:
            lost.append((text, " | ".join(row[i][1] for i in starts)))
    return lost


def _package_reader() -> Callable[[np.ndarray], list[Line]]:
    from towerpilot.ocr_engines.rapid import model_files

    models = model_files()
    if not models:
        raise ocr_engines.OcrUnavailable("Missing local RapidOCR models. Install requirements.txt first.")
    from rapidocr import RapidOCR

    engine = RapidOCR(params={
        "Det.model_path": str(models[0]), "Rec.model_path": str(models[1]),
        "Global.log_level": "critical", "Global.use_cls": False, "Global.max_side_len": 4096,
        "Det.limit_type": "max", "Det.limit_side_len": 2560, "EngineConfig.onnxruntime.intra_op_num_threads": 4,
    })

    def read(image: np.ndarray) -> list[Line]:
        found = engine(image)
        if found.boxes is None or found.txts is None:
            return []
        return [
            (int(box[:, 1].min()), int(box[:, 0].min()), unicodedata.normalize("NFKC", text))
            for box, text in zip(found.boxes, found.txts)
        ]

    return read


def _worker_reader(name: str) -> Callable[[np.ndarray], list[Line]]:
    engine = {cls.id: cls for cls in ocr_engines.ENGINES}[name]()
    if not engine.available():
        raise ocr_engines.OcrUnavailable(f"{name} cannot run here")

    def read(image: np.ndarray) -> list[Line]:
        if ocr._engine is not engine:  # one worker at a time, the app's own path
            ocr._WARM.close()
            if ocr._engine is not None:
                ocr._engine.release()
            ocr._engine = engine
        return ocr.read_lines([image], timeout=15.0)[0]

    return read


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m towerpilot.ocr_engines", description=__doc__.splitlines()[0])
    parser.add_argument("paths", nargs="+", type=Path)
    parser.add_argument("--engines", default="winrt,rapidocr" if sys.platform == "win32" else "package,rapidocr")
    parser.add_argument("--limit", type=int, default=40, help="at most this many images, spread over all found")
    args = parser.parse_args(argv)
    found = sorted({
        f for path in args.paths for f in (path.rglob("*") if path.is_dir() else [path]) if f.suffix.lower() in SUFFIXES
    })
    files = found[:: max(1, -(-len(found) // max(1, args.limit)))]
    if not files:
        print("No images found")
        return 1
    names = args.engines.split(",")
    known = {"package", *(cls.id for cls in ocr_engines.ENGINES)}
    if unknown := set(names) - known:
        parser.error(f"unknown engine {', '.join(sorted(unknown))} (known: {', '.join(sorted(known))})")
    images = [(f, image) for f in files if (image := cv2.imread(str(f))) is not None]
    if not images:
        print("No readable images found")
        return 1
    reads: dict[str, list[list[Line]]] = {}
    try:
        for name in names:
            reader = _package_reader() if name == "package" else _worker_reader(name)
            reader(np.zeros((64, 64, 3), dtype=np.uint8))  # starts the worker, so its models do not count
            times, reads[name] = [], []
            for _, image in images:
                started = time.perf_counter()
                reads[name].append(reader(image))
                times.append(1000 * (time.perf_counter() - started))
            lines = sum(map(len, reads[name]))
            print(f"{name:9} {len(images)} images, {lines} lines, median {statistics.median(times):.0f} ms", flush=True)
    except ocr_engines.OcrUnavailable as exc:
        print(exc, file=sys.stderr)
        return 1
    finally:
        ocr.shutdown()
    report = {}
    for name in names[1:]:
        lost = {str(f): compare(a, b) for (f, _), a, b in zip(images, reads[names[0]], reads[name])}
        symbols = sum(
            any(unicodedata.category(c) == "Sc" and c not in b for c in a)
            for rows in lost.values() for a, b in rows
        )
        print(f"{name}: {sum(map(len, lost.values()))} of {names[0]}'s lines read differently, {symbols} lost a currency symbol")
        report[name] = {f: rows for f, rows in lost.items() if rows}
    REPORT.parent.mkdir(exist_ok=True)
    REPORT.write_text(json.dumps(report, indent=1, ensure_ascii=False), encoding="utf-8")
    print(f"Differences: {REPORT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
