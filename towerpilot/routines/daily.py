"""Daily Missions claim detection."""
from __future__ import annotations

import re
from typing import Any, Callable

import cv2
import numpy as np

from towerpilot import detectors
from towerpilot.routines.vision import (
    _estimate_token_center_x,
    _find_green_claim_buttons,
    _green_checkmark_ratio,
    _has_dangerous_overlay_text,
)



_COMPLETED_RE = re.compile(r"completed\s*(\d{1,2})\s*/\s*(\d{1,2})", re.IGNORECASE)

_CHEST_CLAIMED_GREEN_MIN = 0.035  # live claimed Weekly Challenge chests read ~0.15

# Grey cube outline of a Weekly Challenge chest: live chest boxes read ~0.29, the banner between chests ~0.18,
# a blank box 0. Calibrated on claimed chests only, so a Home chest claim fails safe (no tap) if unclaimed
# chests look different; the battle entry still claims them.
_CHEST_ART_GREY_MIN = 0.22



def _chest_artwork_ratio(crop: np.ndarray) -> float:
    """Fraction of light-grey pixels (the chest's cube outline) inside a chest box."""
    if crop is None or crop.size == 0:
        return 0.0
    grey = cv2.inRange(cv2.cvtColor(crop, cv2.COLOR_BGR2HSV), (0, 0, 100), (180, 50, 200))
    return float(np.count_nonzero(grey)) / float(crop.shape[0] * crop.shape[1])



def _white_lock_ratio(crop: np.ndarray) -> float:
    """Detect the bright white padlock icon centered inside a locked chest box."""
    if crop is None or crop.size == 0:
        return 0.0
    h, w = crop.shape[:2]
    inner = crop[int(h * 0.28) : int(h * 0.78), int(w * 0.28) : int(w * 0.72)]
    if inner.size == 0:
        return 0.0
    hsv = cv2.cvtColor(inner, cv2.COLOR_BGR2HSV)
    white = cv2.inRange(hsv, (0, 0, 215), (180, 45, 255))
    return float(np.count_nonzero(white)) / float(inner.shape[0] * inner.shape[1])



def detect_daily_missions_claimables(
    frame: np.ndarray,
    lines: list[tuple[int, int, str]],
    *,
    button_ocr_fn: Callable[[list[np.ndarray]], list[str]] | None = None,
) -> dict[str, Any]:
    """Identify safe, zero-spend claim targets on a verified DAILY MISSIONS screen.

    Uses HSV green-button contour + tight crop OCR first (never mis-aims on merged text),
    with a strict token-offset fallback when a standalone `CLAIM` line is detected
    inside `x < 860` (far from the x~1030 5-gem reroll button).
    """
    h, w = frame.shape[:2]
    sx, sy = w / float(detectors.REF_W), h / float(detectors.REF_H)

    completed: int | None = None
    goal: int | None = None
    for _y, _x, text in lines:
        m = _COMPLETED_RE.search(text)
        if m:
            completed = int(m.group(1))
            goal = int(m.group(2))
            break

    # 1. Mission card CLAIM buttons: HSV green contour + tight crop OCR preferred
    mission_claims = _find_green_claim_buttons(frame, ocr_fn=button_ocr_fn)
    if not mission_claims:
        min_card_y = int(round(560 * sy))
        max_card_y = int(round(2280 * sy))
        max_safe_x = int(round(860 * sx))
        for ly, lx, text in lines:
            if not (min_card_y <= ly <= max_card_y and lx <= max_safe_x):
                continue
            up = " ".join(text.upper().split())
            if _has_dangerous_overlay_text(up) or "GEM" in up:
                continue
            m_claim = re.search(r"\bCLAIM\b", up)
            if not m_claim:
                continue
            # Aim at the CLAIM token position (never at a merged description prefix)
            cx = _estimate_token_center_x(lx, up, m_claim.start(), m_claim.end(), frame_width=w, sx=sx, char_px=18.0)
            rw = int(round(200 * sx))
            rh = int(round(70 * sy))
            cx = min(max_safe_x - rw // 2, max(int(round(120 * sx)), cx))
            cy = ly + int(round(14 * sy))
            mission_claims.append((cx - rw // 2, cy - rh // 2, rw, rh))

    # 2. Weekly Challenge milestone chests (numbers 5..35 along y ~ 390..500)
    chest_claims: list[tuple[int, tuple[int, int, int, int]]] = []
    if completed is not None and completed >= 5:
        num_y_lo, num_y_hi = int(round(390 * sy)), int(round(500 * sy))
        chest_w = int(round(120 * sx))
        chest_h = int(round(120 * sy))
        seen_milestones: set[int] = set()
        # Collect (ms, ly, cx) for every visible milestone token; spread merged lines across 5 fixed slots
        raw_hits: list[tuple[int, int, int]] = []
        for ly, lx, text in lines:
            if not (num_y_lo <= ly <= num_y_hi):
                continue
            matches = list(re.finditer(r"\b(5|10|15|20|25|30|35)\b", text))
            if len(matches) == 1:
                m = matches[0]
                cx = max(chest_w // 2, min(w - chest_w // 2, lx + int(round(22 * sx))))
                raw_hits.append((int(m.group(1)), ly, cx))
            elif len(matches) > 1:
                # Merged OCR line (e.g. "15 20 25 30 35"): map each match proportionally across chest pitch (~185px)
                step_x = int(round(185 * sx))
                base_x = max(chest_w // 2, lx + int(round(22 * sx)))
                for idx, m in enumerate(matches):
                    cx = min(w - chest_w // 2, base_x + idx * step_x)
                    raw_hits.append((int(m.group(1)), ly, cx))

        for ms, ly, cx in raw_hits:
            if ms > completed or ms in seen_milestones:
                continue
            seen_milestones.add(ms)
            cy = max(chest_h // 2, ly - int(round(78 * sy)))
            rect = (cx - chest_w // 2, cy - chest_h // 2, chest_w, chest_h)
            crop = frame[rect[1] : rect[1] + rect[3], rect[0] : rect[0] + rect[2]]
            if _green_checkmark_ratio(crop) >= _CHEST_CLAIMED_GREEN_MIN:
                continue
            if _white_lock_ratio(crop) >= 0.14:
                continue
            chest_claims.append((ms, rect))

    return {
        "completed": completed,
        "goal": goal,
        "mission_claims": mission_claims,
        "chest_claims": chest_claims,
    }
