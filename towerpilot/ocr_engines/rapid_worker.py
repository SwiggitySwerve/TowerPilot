"""RapidOCR worker process. Protocol: ocr_engines/base.py. Runs as a private copy, so it imports nothing from Tower Pilot."""
import json
import os
import sys
import unicodedata

import cv2
from rapidocr import RapidOCR


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8", newline="\n")
    engine = RapidOCR(params={
        "Global.log_level": "critical",
        "Global.use_cls": False,  # the game never shows upside-down text
        "Global.max_side_len": 4096,
        "Det.limit_type": "max",  # the default enlarges every small crop: ten times slower and no more accurate
        "Det.limit_side_len": 2560,
        "EngineConfig.onnxruntime.intra_op_num_threads": max(1, min(4, (os.cpu_count() or 2) // 2)),
    })

    def rows(path: str) -> list[str]:
        image = cv2.imread(path)
        if image is None:
            raise ValueError(f"unreadable image {path}")
        result = engine(image)
        if result.boxes is None or result.txts is None:
            return []
        found = []
        for box, text in zip(result.boxes, result.txts):
            # Full-width punctuation (the models also know Chinese) reads as its ASCII form; no tab or line break inside
            text = " ".join(unicodedata.normalize("NFKC", text).split())
            if text:
                found.append((int(box[:, 1].min()), int(box[:, 0].min()), text))
        return [f"{y}\t{x}\t{text}" for y, x, text in sorted(found)]

    print("TP_OCR_READY", flush=True)
    for line in sys.stdin:
        job_id = "unparsed"
        try:
            job = json.loads(line)
            job_id = str(job["id"])
            reply = []
            for entry in job["images"]:
                reply.append(f"TP_OCR_IMAGE\t{entry['index']}")
                reply += rows(entry["path"])
            print("\n".join([f"TP_OCR_BEGIN\t{job_id}", *reply, f"TP_OCR_DONE\t{job_id}"]), flush=True)
        except Exception as exc:  # one bad request must not end the worker
            print(f"TP_OCR_ERROR\t{job_id}\t{' '.join(str(exc).split())}", flush=True)


main()
