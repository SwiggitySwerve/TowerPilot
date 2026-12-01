"""Pure helpers shared by more than one in-battle menu routine."""
from __future__ import annotations

import re
from typing import Callable

import cv2
import numpy as np

from towerpilot import detectors, ocr
from towerpilot.input import TAP_DRIFT_PX, TAP_JITTER_PX



_DANGER_OVERLAY_RE = re.compile(
    r"(\$\s*\d|\bBUY\b|\bSPECIAL\s+OFFER\b|\bLIMITED\s+OFFER\b|\bEVENT\s+BOOST\b|"
    r"\bGET\s+ANOTHER\s+TICKET\b|\bSHATTER\b|\bMERGE\b|\bSURRENDER\b|\bEXIT\s+BATTLE\b|"
    r"\bEND\s+ROUND\b|\bREROLL\b|\bLEAVE\s+GUILD\b|\bGAME\s+STATS\b)",
    re.IGNORECASE,
)



def _clean_amount(raw: str | None) -> str | None:
    if not raw:
        return None
    s = raw.strip().replace(",", "").replace(" ", "")
    if s in ("O", "o"):
        return "0"
    return s



def _green_checkmark_ratio(crop: np.ndarray) -> float:
    """Fraction of bright green pixels (the claimed checkmark icon) inside a chest box."""
    if crop is None or crop.size == 0:
        return 0.0
    hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
    green = cv2.inRange(hsv, (40, 100, 120), (88, 255, 255))
    return float(np.count_nonzero(green)) / float(crop.shape[0] * crop.shape[1])



def _has_dangerous_overlay_text(text: str) -> bool:
    if not text:
        return False
    return bool(_DANGER_OVERLAY_RE.search(text))



def _estimate_token_center_x(
    lx: int,
    text: str,
    match_start: int,
    match_end: int,
    *,
    frame_width: int,
    sx: float,
    char_px: float = 20.0,
) -> int:
    """Estimate horizontal center of a token inside a potentially merged OCR line."""
    mid_char = (match_start + match_end) * 0.5
    est = int(round(lx + mid_char * char_px * sx))
    return max(int(round(60 * sx)), min(frame_width - int(round(60 * sx)), est))



def _find_green_claim_buttons(
    frame: np.ndarray,
    *,
    ocr_fn: Callable[[list[np.ndarray]], list[str]] | None = None,
) -> list[tuple[int, int, int, int]]:
    """Locate bright green CLAIM buttons inside Daily Mission cards via HSV contour + tight crop OCR."""
    h, w = frame.shape[:2]
    sx, sy = w / float(detectors.REF_W), h / float(detectors.REF_H)
    bx, by = int(round(40 * sx)), int(round(560 * sy))
    bw, bh = int(round(820 * sx)), int(round(1720 * sy))
    band = frame[by : by + bh, bx : bx + bw]
    if band.size == 0 or int(band.max()) < 40:
        return []

    hsv = cv2.cvtColor(band, cv2.COLOR_BGR2HSV)
    green = cv2.inRange(hsv, (40, 80, 120), (92, 255, 255))
    cnts, _ = cv2.findContours(green, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    min_w, max_w = int(round(140 * sx)), int(round(780 * sx))
    min_h, max_h = int(round(44 * sy)), int(round(140 * sy))

    candidates: list[tuple[int, int, int, int]] = []
    for c in cnts:
        x, y, cw, ch = cv2.boundingRect(c)
        if min_w <= cw <= max_w and min_h <= ch <= max_h:
            candidates.append((bx + x, by + y, cw, ch))
    if not candidates:
        return []
    candidates.sort(key=lambda r: (r[1], r[0]))
    crops = [frame[y : y + ch, x : x + cw] for x, y, cw, ch in candidates]
    reader = ocr_fn if ocr_fn is not None else (lambda items: ocr.read_texts(items, scale=2.0, timeout=2.0))
    try:
        texts = reader(crops)
    except Exception:
        return []
    hits: list[tuple[int, int, int, int]] = []
    for rect, raw in zip(candidates, texts):
        up = " ".join((raw or "").upper().split())
        if re.search(r"\bCLAIM\b", up) and not _has_dangerous_overlay_text(up) and "GEM" not in up:
            hits.append(rect)
    return hits


def _home_tap_fit(rect: tuple[int, int, int, int]) -> tuple[int, int] | None:
    """(edge margin, jitter cap) for a Home-entry tap in `rect`: the 16px inset and press drift always hold;
    jitter only goes as far as the rect leaves room. None when even inset + drift does not fit."""
    room = (min(rect[2], rect[3]) - 1) // 2 - 16 - TAP_DRIFT_PX
    if room < 0:
        return None
    jitter = min(TAP_JITTER_PX, room)
    return 16 + TAP_DRIFT_PX + jitter, jitter


def _inset_refusal(pt: tuple[int, int], rect: tuple[int, int, int, int]) -> str | None:
    """Why a menu tap at `pt` breaks the `_home_tap_fit` inset of `rect`, or None when it keeps it."""
    fit = _home_tap_fit(rect)
    x, y, w, h = rect
    if fit is None or not (x + fit[0] <= pt[0] <= x + w - 1 - fit[0] and y + fit[0] <= pt[1] <= y + h - 1 - fit[0]):
        return "tap point inside the inset margin"
    return None
