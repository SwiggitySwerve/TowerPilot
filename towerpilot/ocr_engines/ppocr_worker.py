"""PP-OCR worker process: PaddleOCR's models on ONNX Runtime, with only the steps the game's screens need.

Protocol: ocr_engines/base.py. Runs as a private copy, so it imports nothing from Tower Pilot; argv[1] and argv[2] are the
detection and recognition models. Finding text is most of the cost and does not need full resolution, so on a screen it
runs on a smaller image; recognition reads each line from the original pixels. An image or a line with exactly the pixels of an
earlier one is not read again.
"""
from __future__ import annotations

import json
import os
import re
import sys
import unicodedata
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
from hashlib import blake2b
from pathlib import Path

import cv2
import numpy as np
import onnxruntime

THREADS = max(1, min(4, (os.cpu_count() or 2) // 2))
# A screen is searched at the smallest scale that finds as many lines as full size did, and a crop, which is cheap, at
# full size. The smaller search marks taller boxes: trimmed, or small text such as the "$" of a price is misread
# (measured 2026-12-24: 248 of 272 prices right untrimmed, 269 trimmed, 272 with the second look below)
SCREEN_SCALE = 0.625
SCREEN_TRIM = 0.1  # of the box height, off the top and the bottom
SCREEN_SIDE_TRIM = 0.1  # the same, off each end: a button's border there reads as a bracket
CROP_PIXELS = 500_000  # an image up to this size counts as a crop
DET_MARGIN = 16  # pixels of border added around the image, so text at a crop's edge is found
PIXEL_THRESHOLD = 0.3
BOX_THRESHOLD = 0.5
UNCLIP = 1.6  # the detector marks a shrunken core of each line; this grows it back (PaddleOCR's formula)
TEXT_SCORE = 0.5
REC_HEIGHT = 48
# A currency symbol misread as a letter. The never-spend checks need the symbol, so such a line gets a second look
MAYBE_PRICE = re.compile(r"(?<![A-Za-z])(?:US)?[SE5]\s?\d+[.,]\d\d(?!\d)")
CURRENCY = re.compile("[$\u20ac\u00a3\u00a5]")
SECOND_LOOK_TRIM = 0.05
CACHE_LINES = 4096
CACHE_IMAGES = 8


def _session(path: Path, threads: int) -> onnxruntime.InferenceSession:
    options = onnxruntime.SessionOptions()
    options.intra_op_num_threads = threads
    options.inter_op_num_threads = 1
    options.log_severity_level = 3
    # The detector ships with 255,958 denormal weights, which x86 multiplies very slowly: two of its layers took 70% of
    # its time. Read as zero, its output is bit-identical and it runs 2-3 times as fast.
    options.add_session_config_entry("session.set_denormal_as_zero", "1")
    return onnxruntime.InferenceSession(str(path), options, providers=["CPUExecutionProvider"])


def _key(crop: np.ndarray) -> bytes:
    """Exact pixels and shape: only an identical crop shares a text."""
    return blake2b(np.ascontiguousarray(crop), digest_size=16, person=b"%dx%d" % crop.shape[:2]).digest()


def _batch_width(crop: np.ndarray) -> int:
    """The crop's width at the recognizer's height, rounded up so that similar lines share a batch."""
    return max(1, -(-crop.shape[1] * REC_HEIGHT // (crop.shape[0] * 32))) * 32


class Reader:
    def __init__(self, det: Path, rec: Path) -> None:
        self._det = _session(det, THREADS)
        self._rec = _session(rec, 1)  # one thread per batch, THREADS batches at once
        self._chars = ["", *self._rec.get_modelmeta().custom_metadata_map["character"].split("\n"), " "]  # 0: CTC's blank
        self._pool = ThreadPoolExecutor(THREADS)
        self._lines: OrderedDict[bytes, str] = OrderedDict()  # least recently used first
        self._images: deque[tuple[np.ndarray, list[tuple[int, int, str]]]] = deque(maxlen=CACHE_IMAGES)

    def boxes(self, image: np.ndarray) -> list[tuple[int, int, int, int]]:
        """Each text line's (left, top, right, bottom)."""
        h, w = image.shape[:2]
        m = DET_MARGIN
        scale, trim, side_trim = 1.0, 0.0, 0.0
        if h * w > CROP_PIXELS:
            scale, trim, side_trim = SCREEN_SCALE, SCREEN_TRIM, SCREEN_SIDE_TRIM
        padded = cv2.copyMakeBorder(image, m, m, m, m, cv2.BORDER_REPLICATE)
        small = cv2.resize(padded, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
        sh, sw = small.shape[:2]
        small = cv2.copyMakeBorder(small, 0, -sh % 32, 0, -sw % 32, cv2.BORDER_REPLICATE)
        blob = cv2.dnn.blobFromImage(small, 1 / 127.5, mean=(127.5, 127.5, 127.5))
        prob = self._det.run(None, {self._det.get_inputs()[0].name: blob})[0][0, 0]
        count, labels, stats, _ = cv2.connectedComponentsWithStats((prob > PIXEL_THRESHOLD).astype(np.uint8))
        found = []
        for i in range(1, count):
            x, y, bw, bh, _area = stats[i]
            if bw < 3 or bh < 2:
                continue
            window = np.s_[y : y + bh, x : x + bw]
            if prob[window][labels[window] == i].mean() < BOX_THRESHOLD:
                continue
            grow = bw * bh * UNCLIP / (2 * (bw + bh))
            left, top = max(0, int((x - grow) / scale) - m), max(0, int((y - grow) / scale) - m)
            right = min(w, int((x + bw + grow) / scale + 1) - m)
            bottom = min(h, int((y + bh + grow) / scale + 1) - m)
            cut, side = round(trim * (bottom - top)), round(side_trim * (bottom - top))
            if right - left - 2 * side >= 4 and bottom - top - 2 * cut >= 4:
                found.append((left + side, top + cut, right - side, bottom - cut))
        return found

    def _recognize(self, crops: list[np.ndarray], width: int) -> list[str]:
        batch = np.zeros((len(crops), 3, REC_HEIGHT, width), np.float32)
        for i, crop in enumerate(crops):
            w = min(width, max(1, round(crop.shape[1] * REC_HEIGHT / crop.shape[0])))
            batch[i, :, :, :w] = cv2.resize(crop, (w, REC_HEIGHT)).transpose(2, 0, 1) / 127.5 - 1
        probs = self._rec.run(None, {self._rec.get_inputs()[0].name: batch})[0]
        texts = []
        for best, score in zip(probs.argmax(-1), probs.max(-1)):
            keep = (best != 0) & np.insert(best[1:] != best[:-1], 0, True)
            # Full-width punctuation (the models also know Chinese) reads as its ASCII form; no tab or line break inside
            text = " ".join(unicodedata.normalize("NFKC", "".join(self._chars[k] for k in best[keep])).split())
            texts.append(text if keep.any() and score[keep].mean() >= TEXT_SCORE else "")
        return texts

    def _read_group(self, crops: list[np.ndarray], width: int) -> list[str]:
        """Each crop's text. A second look counts only when it shows a currency symbol, so it can add a price the first
        one missed and never remove one."""
        texts = self._recognize(crops, width)
        for i, text in enumerate(texts):
            if MAYBE_PRICE.search(text) and not CURRENCY.search(text):
                cut = max(1, round(SECOND_LOOK_TRIM * crops[i].shape[0]))
                tighter = crops[i][cut:-cut]
                again = self._recognize([tighter], _batch_width(tighter))[0] if tighter.shape[0] >= 4 else ""
                if CURRENCY.search(again):
                    texts[i] = again
        return texts

    def read(self, image: np.ndarray) -> list[tuple[int, int, str]]:
        """(y, x, text) of each line, top left corner."""
        for seen, lines in self._images:
            if seen.shape == image.shape and np.array_equal(seen[::64], image[::64]) and np.array_equal(seen, image):
                return lines
        boxes = self.boxes(image)
        crops = [image[t:b, l:r] for l, t, r, b in boxes]
        keys = [_key(c) for c in crops]
        texts = {k: self._lines.pop(k, None) for k in dict.fromkeys(keys)}
        groups: dict[int, dict[bytes, np.ndarray]] = {}
        for key, crop in zip(keys, crops):
            if texts[key] is None:
                groups.setdefault(_batch_width(crop), {})[key] = crop
        jobs = []
        for width, group in sorted(groups.items(), reverse=True):
            items = list(group.items())
            jobs += [(items[i : i + 4], width) for i in range(0, len(items), 4)]
        results = self._pool.map(lambda job: self._read_group([c for _, c in job[0]], job[1]), jobs)
        for (items, _), read in zip(jobs, results):
            for (key, _), text in zip(items, read):
                texts[key] = text
        self._lines.update(texts)
        while len(self._lines) > CACHE_LINES:
            self._lines.popitem(last=False)
        lines = sorted((t, l, texts[k]) for (l, t, _r, _b), k in zip(boxes, keys) if texts[k])
        self._images.append((image, lines))
        return lines


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    reader = Reader(Path(sys.argv[1]), Path(sys.argv[2]))
    print("TP_OCR_READY", flush=True)
    for line in sys.stdin:
        job_id = "unparsed"
        try:
            job = json.loads(line)
            job_id = str(job["id"])
            reply = []
            for entry in job["images"]:
                image = cv2.imread(entry["path"])
                if image is None:
                    raise ValueError(f"unreadable image {entry['path']}")
                reply.append(f"TP_OCR_IMAGE\t{entry['index']}")
                reply += [f"{y}\t{x}\t{text}" for y, x, text in reader.read(image)]
            print("\n".join([f"TP_OCR_BEGIN\t{job_id}", *reply, f"TP_OCR_DONE\t{job_id}"]), flush=True)
        except Exception as exc:  # one bad request must not end the worker
            print(f"TP_OCR_ERROR\t{job_id}\t{' '.join(str(exc).split())}", flush=True)


if __name__ == "__main__":
    main()
