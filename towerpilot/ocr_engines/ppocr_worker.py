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
# A screen is searched below full size, and a crop, which is cheap, at full size. The smaller search marks taller boxes:
# untrimmed, small text such as the "$" of a price is misread more often (measured 2026-12-24)
SCREEN_SCALE = 0.75
SCREEN_TRIM = 0.1  # of the box height, off the top and the bottom
SCREEN_SIDE_TRIM = 0.1  # the same, off each end: a button's border there reads as a bracket
CROP_PIXELS = 500_000  # an image up to this size counts as a crop
DET_MARGIN = 16  # pixels of border added around the image, so text at a crop's edge is found
PIXEL_THRESHOLD = 0.3
BOX_THRESHOLD = 0.5
UNCLIP = 1.6  # the detector marks a shrunken core of each line; this grows it back (PaddleOCR's formula)
TEXT_SCORE = 0.5
REC_HEIGHT = 48
ROW_SHARE = 0.5  # of the lower box's height: how far apart the middles of two boxes on one line may be
CURRENCY = "$\u20ac\u00a3\u00a5"
# Characters the model confuses in the game's fonts: where a pattern's group 1 reads as the wrong one, the right one still
# has some of the score, and wins from the given score up. Measured 2026-12-24 on drawn text, right one against look-alike:
SUFFIX_PREFIX = r"^(?=\$|\d+\.\d{3}/)\$?\s*\d+\.\d\d"
CONFUSED = (
    # a price's symbol read as a letter or a 5 (at least 0.058 against 0.028); the never-spend checks need the symbol
    (re.compile(r"(?<!\S)(?:US)?([SE5])\s?\d+[.,]\d\d(?!\d)"), CURRENCY, 0.03),
    (re.compile(r"^\d+?(1)(?=\d+$)"), "/", 0.003),  # a counter's "0 / 4" read as "014" (0.01 against 0.0001)
    # A bare decimal may be followed by a currency code or GEMS in a different box.
    # Change a digit to a suffix only on the cash counter or before a ratio's slash.
    (re.compile(SUFFIX_PREFIX + r"(8)(?=$|/)"), "B", 0.002),
    (re.compile(SUFFIX_PREFIX + r"(9)(?=$|/)"), "q", 0.002),
    (re.compile(r"\d\.\d\d(g)(?=$|/)"), "q", 0.002),
)
# The cash counter's "$" stands apart from its amount, so it can be found as a line of its own or not at all
SYMBOL_GAP = 1.2  # in line heights: the widest space between them
INK = 60  # the brightness range of a strip that may hold a symbol; less is plain background
AMOUNT = re.compile(r"\d[\d.,]*\s?[A-Za-z]{0,2}")
CACHE_LINES = 4096
CACHE_IMAGES = 8


Box = tuple[int, int, int, int]  # left, top, right, bottom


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


def _rows(boxes: list[Box]) -> list[list[Box]]:
    """Boxes side by side on one visual line, left to right: their middles are close for their height."""
    rows: list[list[Box]] = []
    for box in sorted(boxes, key=lambda b: b[1] + b[3]):
        for row in rows[-4:]:
            _, top, _, bottom = row[0]
            near = ROW_SHARE * min(bottom - top, box[3] - box[1])
            if abs((top + bottom) - (box[1] + box[3])) / 2 < near:
                row.append(box)
                break
        else:
            rows.append([box])
    return [sorted(row) for row in rows]


class Reader:
    def __init__(self, det: Path, rec: Path) -> None:
        self._det = _session(det, THREADS)
        self._rec = _session(rec, 1)  # one thread per batch, THREADS batches at once
        self._chars = ["", *self._rec.get_modelmeta().custom_metadata_map["character"].split("\n"), " "]  # 0: CTC's blank
        self._confused = [(p, [self._chars.index(c) for c in right], least) for p, right, least in CONFUSED]
        self._pool = ThreadPoolExecutor(THREADS)
        self._lines: OrderedDict[bytes, str] = OrderedDict()  # least recently used first
        self._images: deque[tuple[np.ndarray, list[tuple[int, int, str]]]] = deque(maxlen=CACHE_IMAGES)

    def boxes(self, image: np.ndarray) -> list[Box]:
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
        return [self._decode(p) for p in probs]

    def _decode(self, probs: np.ndarray) -> str:
        """The text of one line's (step, class) scores."""
        best, score = probs.argmax(-1), probs.max(-1)
        steps = np.flatnonzero((best != 0) & np.insert(best[1:] != best[:-1], 0, True))
        if not steps.size or score[steps].mean() < TEXT_SCORE:
            return ""
        chars = [self._chars[k] for k in best[steps]]
        for pattern, right, least in self._confused:
            for match in pattern.finditer("".join(chars)):
                i = match.start(1)
                start = steps[i - 1] + 1 if i else 0
                end = steps[i + 1] if i + 1 < len(steps) else len(probs)
                scores = probs[start:end, right].max(0)
                if scores.max() >= least:
                    chars[i] = self._chars[right[scores.argmax()]]
        # Full-width punctuation (the models also know Chinese) reads as its ASCII form, and so does the katakana that looks
        # like a slash; no tab or line break inside
        return " ".join(unicodedata.normalize("NFKC", "".join(chars)).replace("\u30ce", "/").split())

    def _texts(self, crops: list[np.ndarray]) -> list[str]:
        """Each crop's text, read only when these exact pixels were not read before."""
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
        results = self._pool.map(lambda job: self._recognize([c for _, c in job[0]], job[1]), jobs)
        for (items, _), read in zip(jobs, results):
            for (key, _), text in zip(items, read):
                texts[key] = text
        self._lines.update(texts)
        while len(self._lines) > CACHE_LINES:
            self._lines.popitem(last=False)
        return [texts[k] for k in keys]

    def _find_symbols(self, image: np.ndarray, rows: list[list[Box]], texts: dict[Box, str]) -> None:
        """Give each amount the currency symbol standing just left of it, found as its own line or not at all."""
        looks: dict[Box, Box] = {}
        misread: dict[Box, Box] = {}
        for row in rows:
            for before, box in zip([None, *row], row):
                left, top, right, bottom = box
                if not AMOUNT.fullmatch(texts[box]):
                    continue
                # Only the upper-left HUD cash counter can absorb a separate box. Elsewhere both
                # positions matter: a price may straddle the edge of a guarded button or tile.
                cash = (image.shape[0] > image.shape[1] and top < image.shape[0] * 0.05
                        and left < image.shape[1] * 0.25 and texts[box][-1].isalpha())
                reach = left - round(SYMBOL_GAP * (bottom - top))
                if before is not None and texts[before] and before[2] > reach:
                    if not cash:
                        continue
                    if len(texts[before]) == 1 and texts[before] in CURRENCY:
                        texts[before] += " " + texts[box]
                        texts[box] = ""
                    elif texts[before] in ("S", "E", "5"):  # a symbol misread on its own: read again with its amount
                        looks[box] = (before[0], min(top, before[1]), right, max(bottom, before[3]))
                        misread[box] = before
                    continue
                wider = (max(0, reach - (bottom - top)), top, right, bottom)
                if image[top:bottom, wider[0] : left].size and np.ptp(image[top:bottom, wider[0] : left]) > INK:
                    looks[box] = wider
        for (box, wider), text in zip(looks.items(), self._texts([image[t:b, l:r] for l, t, r, b in looks.values()])):
            # Only the same amount with a symbol before it counts: anything else there leaves the line as it was
            if text[:1] and text[0] in CURRENCY and text[1:].strip() == texts[box]:
                texts[box] = text
                if box in misread:
                    texts[misread[box]] = ""

    def read(self, image: np.ndarray) -> list[tuple[int, int, str]]:
        """(y, x, text) of each line, top left corner, in reading order. Keep each original position for spatial tap guards."""
        for seen, lines in self._images:
            if seen.shape == image.shape and np.array_equal(seen[::64], image[::64]) and np.array_equal(seen, image):
                return lines
        rows = _rows(self.boxes(image))
        boxes = [box for row in rows for box in row]
        texts = dict(zip(boxes, self._texts([image[t:b, l:r] for l, t, r, b in boxes])))
        self._find_symbols(image, rows, texts)
        lines = [(box[1], box[0], texts[box]) for row in rows for box in row if texts[box]]
        self._images.append((image, lines))
        return lines


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace", newline="\n")
    reader = Reader(Path(sys.argv[1]), Path(sys.argv[2]))
    print("TP_OCR_READY", flush=True)
    for line in sys.stdin:
        job_id = "unparsed"
        try:
            job = json.loads(line)
            request_id = str(job["id"])
            if not request_id.isascii() or not request_id.isdecimal():
                raise ValueError("invalid request id")
            job_id = request_id
            if not isinstance(job["images"], list):
                raise ValueError("invalid image list")
            reply = []
            for index, entry in enumerate(job["images"]):
                if type(entry["index"]) is not int or entry["index"] != index:
                    raise ValueError("invalid image index")
                image = cv2.imread(entry["path"])
                if image is None:
                    raise ValueError(f"unreadable image {entry['path']}")
                reply.append(f"TP_OCR_IMAGE\t{index}")
                reply += [f"{y}\t{x}\t{text}" for y, x, text in reader.read(image)]
            print("\n".join([f"TP_OCR_BEGIN\t{job_id}", *reply, f"TP_OCR_DONE\t{job_id}"]), flush=True)
        except Exception as exc:  # one bad request must not end the worker
            print(f"TP_OCR_ERROR\t{job_id}\t{' '.join(str(exc).split())}", flush=True)


if __name__ == "__main__":
    main()
