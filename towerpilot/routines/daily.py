"""Daily Missions claim detection."""
from __future__ import annotations

import re
from typing import Any, Callable

import cv2
import numpy as np

from towerpilot import detectors, screens
from towerpilot.routines.constants import _MAX_CLAIMS_PER_RUN, _MAX_FAILURES
from towerpilot.routines.context import WorkerContext
from towerpilot.routines.event import detect_event_claim_button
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


def step_work(rt: WorkerContext, fresh: np.ndarray, disp: int | None, now: float) -> bool:
    if rt._waiting_dismiss and rt.entry == "home":
        # From Home there is no fixed-point dismiss: wait until Daily Missions is identified again
        if screens.identify_rail_overlay(rt._read_header(fresh), rt._read_return_bar(fresh)) != "daily":
            rt._failures += 1
            if rt._failures >= _MAX_FAILURES:
                return rt._abort("Weekly chest reward popup did not clear; not tapping an unidentified popup")
            rt._next_step_at = now + rt._step_delay_sec
            return True
        rt._waiting_dismiss = False
        rt._failures = 0
    if rt._waiting_dismiss:
        rt._waiting_dismiss = False
        rt._tap_verified_reward_dismiss(fresh, disp, reason="battle_menu:dismiss_daily_reward")
        if not rt.active:
            return False
        rt._next_step_at = now + rt._step_delay_sec
        return True
    hdr = rt._read_header(fresh)
    if "DAILY" not in hdr and "MISSION" not in hdr:
        return rt._abort_via_return(f"expected DAILY MISSIONS, saw '{hdr[:32]}'")

    lines = rt._read_lines(fresh, scale=1.5)
    found = detect_daily_missions_claimables(fresh, lines, button_ocr_fn=rt._button_ocr_fn)

    # From Home, mission claims are picked and counted by the exact CLAIM label only
    home_labels = _home_daily_claim_labels(fresh, lines) if rt.entry == "home" else []
    claim_count = len(home_labels) if rt.entry == "home" else len(found["mission_claims"])

    # Verify any pending claim from previous tick before tapping again
    if rt._pending_claim is not None:
        pk = rt._pending_claim.get("kind")
        if pk == "daily_quest":
            prev_cnt = int(rt._pending_claim.get("prev_count", 0))
            still = claim_count >= prev_cnt
            rt._confirm_pending_claim(kind="daily_quest", still_present=still)
        elif pk == "daily_chest":
            # Positive evidence only: the tapped chest box now shows the claimed checkmark
            x, y, w, h = rt._pending_claim.get("rect") or (0, 0, 0, 0)
            still = _green_checkmark_ratio(fresh[y : y + h, x : x + w]) < _CHEST_CLAIMED_GREEN_MIN
            rt._confirm_pending_claim(kind="daily_chest", still_present=still)

    if rt._claim_attempts < _MAX_CLAIMS_PER_RUN:
        if home_labels:
            return _tap_home_daily_claim(rt, fresh, disp, lines, home_labels, now)
        if found["mission_claims"] and rt.entry != "home":
            rect = found["mission_claims"][0]
            pt = detectors.sample_interior_point(rect, inset_px=10)
            res = rt._safe_tap(pt, fresh, reason="battle_menu:claim_daily_quest", input_display=disp)
            if res is not None:
                rt._claim_attempts += 1
                rt._pending_claim = {"kind": "daily_quest", "prev_count": len(found["mission_claims"])}
                rt._failures = 0
                rt.detail = f"Claiming daily quest ({rt._claim_attempts})"
                rt._next_step_at = now + rt._step_delay_sec
            return rt.active
        if found["chest_claims"]:
            ms, rect = found["chest_claims"][0]
            if rt.entry == "home" and (
                not screens.daily_chest_row_clean(lines, fresh.shape) or screens.text_in_rect(lines, rect, fresh.shape)
            ):
                return rt._abort_via_return("unexpected text in the Weekly Challenge row; not tapping a chest")
            x, y, w, h = rect
            if rt.entry == "home" and _chest_artwork_ratio(fresh[y : y + h, x : x + w]) < _CHEST_ART_GREY_MIN:
                return rt._abort_via_return(f"no chest artwork at Weekly chest ({ms}); not tapping")
            pt = rt._tap_point(rect, 14)
            if pt is None:
                return rt._abort_via_return(f"Weekly chest ({ms}) too small for an inset tap")
            res = rt._safe_tap(
                pt,
                fresh,
                reason=f"battle_menu:claim_weekly_{ms}",
                input_display=disp,
                target=screens.Target("daily_chest", rect, str(ms), ("daily",)),
            )
            if res is not None:
                rt._claim_attempts += 1
                rt._pending_claim = {"kind": "daily_chest", "key": ms, "rect": rect}
                rt._waiting_dismiss = True
                rt._failures = 0
                rt.detail = f"Claiming weekly chest ({ms})"
                rt._next_step_at = now + rt._step_delay_sec
            return rt.active
    rt.phase = "return_to_game"
    rt._failures = 0
    rt._next_step_at = now + 0.4
    return True


def _home_daily_claim_labels(fresh: np.ndarray, lines: list[tuple[int, int, str]]) -> list[tuple[int, int, str]]:
    """Exact CLAIM labels on the Daily mission cards, top first (left of the reroll icons)."""
    sx, sy = fresh.shape[1] / float(detectors.REF_W), fresh.shape[0] / float(detectors.REF_H)
    return sorted(
        (int(ly), int(lx), t)
        for ly, lx, t in lines
        if t.strip().upper() == "CLAIM" and lx <= 860 * sx and 560 * sy <= ly <= 2280 * sy
    )


def _tap_home_daily_claim(
    rt: WorkerContext,
    fresh: np.ndarray,
    disp: int | None,
    lines: list[tuple[int, int, str]],
    labels: list[tuple[int, int, str]],
    now: float,
) -> bool:
    """Home-entry Daily claim: tap the real CLAIM button under the topmost exact CLAIM label on a mission
    card, only when that label is the button's only text. The battle entry keeps its own aim."""
    sx, sy = fresh.shape[1] / float(detectors.REF_W), fresh.shape[0] / float(detectors.REF_H)
    ly, lx, text = labels[0]
    label_box = screens.ocr_label_box(ly, lx, text, fresh.shape)
    lane = (int(round(120 * sx)), ly - int(round(40 * sy)), int(round(740 * sx)), int(round(130 * sy)))
    button = detect_event_claim_button(fresh, label_box, lane)
    if button is None:
        return rt._abort_via_return("Daily CLAIM button not found unambiguously; not tapping")
    outer, _fill = button
    if not screens.box_inside(label_box, outer) or not screens.only_label_on(lines, labels[0], outer, fresh.shape):
        return rt._abort_via_return("other text on the Daily CLAIM button; not tapping")
    tap_rect = screens.event_claim_tap_rect(outer, lane)
    if tap_rect is None or not screens.box_inside(label_box, tap_rect):
        return rt._abort_via_return("Daily CLAIM label is off the claim lane; not tapping")
    pt = rt._tap_point(tap_rect, 16)
    if pt is None:
        return rt._abort_via_return("Daily CLAIM button too small for an inset tap")
    target = screens.Target("daily_claim", tap_rect, text, ("daily",), label_box=label_box)
    res = rt._safe_tap(pt, fresh, reason="battle_menu:claim_daily_quest", input_display=disp, target=target)
    if res is not None:
        rt._claim_attempts += 1
        rt._pending_claim = {"kind": "daily_quest", "prev_count": len(labels)}
        rt._failures = 0
        rt.detail = f"Claiming daily quest ({rt._claim_attempts})"
        rt._next_step_at = now + rt._step_delay_sec
    return rt.active
