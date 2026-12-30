"""Daily Missions claim detection."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable

import cv2
import numpy as np

from towerpilot import detectors, frame_compare, screens
from towerpilot.routines.constants import _MAX_CLAIMS_PER_RUN, _REVEAL_WAIT_SEC
from towerpilot.routines.context import WorkerContext
from towerpilot.routines.event import resolve_claim_button_rect
from towerpilot.routines.geometry import ScrollDrag
from towerpilot.routines.vision import (
    _estimate_token_center_x,
    _find_green_claim_buttons,
    _green_checkmark_ratio,
    _has_dangerous_overlay_text,
)



_COMPLETED_RE = re.compile(r"completed\s*(\d{1,2})\s*/\s*(\d{1,2})", re.IGNORECASE)

_CHEST_CLAIMED_GREEN_MIN = 0.035  # live claimed Weekly Challenge chests read ~0.15

# A reached, unclaimed Weekly Challenge chest glows bright magenta; a locked one is a dim purple cube with a padlock.
# Live 2026-11-30 (120px boxes, 1080x2560): unlocked chest 5 read 0.385, locked chests 10-35 read 0.108-0.111.
# (The old padlock test read ~0.42 on both, so no chest was ever claimable.)
_CHEST_UNLOCKED_GLOW_MIN = 0.25
# The glow must also cover at least this share of each quadrant of the box's central half (the tapped interior,
# on both sides of its centre along both axes), so a strip along one side that stops short of the far quadrants
# (up to ~60px of a 120px box) does not pass. Live: unlocked chest 5's quadrants read 0.421-0.623, locked chests'
# 0.062-0.248.
_CHEST_CENTRE_QUADRANT_GLOW_MIN = 0.33
_CHEST_MILESTONES = (5, 10, 15, 20, 25, 30, 35)
_MAX_CHEST_SWIPES = 3  # the row holds five chests of seven: one swipe reaches either end
_REF_CHEST_SWIPE_Y = 465  # the milestone-number band: part of the scrolling row, not a chest button
_REF_CHEST_SWIPE_X = (200, 850)
# A chest is tapped only once it holds still: the quest claim that reaches its milestone fills the row's bar and
# unlocks it with an animation, and a press during it does nothing (live 12/09-12/11: every first tap within 0-2 s
# of that claim missed, every retap 2-4 s later opened). Two reads in a row with the same box, unchanged; bounded.
_CHEST_SETTLE_SEC = 0.5
_MAX_CHEST_SETTLE_WAITS = 6


@dataclass
class DailyCursor:
    """Weekly Challenge row scroll state; engine.start() gives each run a fresh one."""

    chest_swipes: int = 0
    chest_seen: set[int] = field(default_factory=set)
    chest_last_visible: set[int] | None = None
    chest_prev: tuple[tuple[int, tuple[int, int, int, int]], np.ndarray] | None = None  # (milestone, box), its pixels
    chest_settle_waits: int = 0


def new_cursor() -> DailyCursor:
    return DailyCursor()


def _unlocked_glow_ratio(crop: np.ndarray) -> float:
    """Fraction of bright magenta pixels in a chest box: the glow of a reached, unclaimed chest."""
    if crop is None or crop.size == 0:
        return 0.0
    glow = cv2.inRange(cv2.cvtColor(crop, cv2.COLOR_BGR2HSV), (135, 90, 150), (175, 255, 255))
    return float(np.count_nonzero(glow)) / float(crop.shape[0] * crop.shape[1])


def _chest_unlocked(crop: np.ndarray) -> bool:
    """A reached, unclaimed chest: magenta glow across the box and in each quadrant of its central half."""
    if crop is None or crop.size == 0:
        return False
    h, w = crop.shape[:2]
    c = crop[h // 4 : h - h // 4, w // 4 : w - w // 4]
    ch, cw = c.shape[:2]
    quadrants = (c[: ch // 2, : cw // 2], c[: ch // 2, cw // 2 :], c[ch // 2 :, : cw // 2], c[ch // 2 :, cw // 2 :])
    return _unlocked_glow_ratio(crop) >= _CHEST_UNLOCKED_GLOW_MIN and all(
        _unlocked_glow_ratio(q) >= _CHEST_CENTRE_QUADRANT_GLOW_MIN for q in quadrants
    )


def chest_band(sy: float) -> tuple[int, int]:
    """The milestone-number band, scaled: the same bounds screens.daily_chest_row_clean checks."""
    lo, hi = screens._REF_DAILY_CHEST_ROW_Y
    return int(round(lo * sy)), int(round(hi * sy))


def _chest_row_hits(lines: list[tuple[int, int, str]], w: int, sx: float, sy: float) -> list[tuple[int, int, int]]:
    """(milestone, line y, chest centre x) for every line in the number band. Only called on a row that
    screens.daily_chest_row_clean passed, so every line there reads milestone labels only."""
    num_y_lo, num_y_hi = chest_band(sy)
    chest_w = int(round(120 * sx))
    step_x = int(round(185 * sx))  # chest pitch, for a merged line like "15 20 25 30 35"
    hits: list[tuple[int, int, int]] = []
    for ly, lx, text in lines:
        tokens = str(text).split()
        if not (num_y_lo <= ly <= num_y_hi) or not tokens:
            continue
        base_x = max(chest_w // 2, min(w - chest_w // 2, lx + int(round(22 * sx))))
        for idx, tok in enumerate(tokens):
            hits.append((int(tok), ly, min(w - chest_w // 2, base_x + idx * step_x)))
    return hits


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
    # One row check feeds claims and scrolling: any other text in the number band ("BUY 10 GEMS") gives neither
    chest_claims: list[tuple[int, tuple[int, int, int, int]]] = []
    visible_milestones: set[int] = set()
    if completed is not None and completed >= 5 and screens.daily_chest_row_clean(lines, frame.shape):
        chest_w = int(round(120 * sx))
        chest_h = int(round(120 * sy))
        seen_milestones: set[int] = set()
        raw_hits = _chest_row_hits(lines, w, sx, sy)
        visible_milestones = {ms for ms, _ly, _cx in raw_hits}
        for ms, ly, cx in raw_hits:
            if ms > completed or ms in seen_milestones:
                continue
            seen_milestones.add(ms)
            cy = max(chest_h // 2, ly - int(round(78 * sy)))
            rect = (cx - chest_w // 2, cy - chest_h // 2, chest_w, chest_h)
            crop = frame[rect[1] : rect[1] + rect[3], rect[0] : rect[0] + rect[2]]
            if _green_checkmark_ratio(crop) >= _CHEST_CLAIMED_GREEN_MIN:
                continue
            if not _chest_unlocked(crop):
                continue  # locked, or not positively a reached chest: never tapped
            chest_claims.append((ms, rect))

    return {
        "completed": completed,
        "goal": goal,
        "mission_claims": mission_claims,
        "chest_claims": chest_claims,
        "visible_milestones": sorted(visible_milestones),
    }


def step_work(rt: WorkerContext, fresh: np.ndarray, disp: int | None, now: float) -> bool:
    hdr = rt._read_header(fresh)
    if "DAILY" not in hdr and "MISSION" not in hdr:
        return rt._abort_wrong_screen("DAILY MISSIONS", hdr)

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
            if rt._confirm_pending_claim(kind="daily_quest", still_present=still, frame=fresh):
                return True
        elif pk == "daily_chest":
            # Positive evidence only: its reward reveal (the engine SKIPs and counts it, ending this pending claim), or
            # the tapped chest box showing the claimed checkmark
            pending = rt._pending_claim
            x, y, w, h = pending.get("rect") or (0, 0, 0, 0)
            still = _green_checkmark_ratio(fresh[y : y + h, x : x + w]) < _CHEST_CLAIMED_GREEN_MIN
            waited = now >= pending["reveal_due"]
            if still and not (waited and pending.get("rechecked")):
                # The overlay can still read before the chest opens: wait as for a Guild chest, with no other tap and
                # one more look once the time is out
                pending["rechecked"] = waited
                return _wait_for_reveal(rt, pending["key"], now)
            # Counted or not, its reveal may still open: owed to this chest
            rt._unrevealed_claim = dict(pending)
            if rt._confirm_pending_claim(kind="daily_chest", still_present=still, frame=fresh):
                return True

    if rt._claim_attempts < _MAX_CLAIMS_PER_RUN:
        owed = rt._unrevealed_claim
        if owed is not None and ("daily_chest", owed["key"]) in rt._seen_keys:
            # Counted by its checkmark: its reveal still gets the rest of its time before anything else is tapped
            if now < owed["reveal_due"]:
                return _wait_for_reveal(rt, owed["key"], now)
            rt._unrevealed_claim = owed = None
        if home_labels or (found["mission_claims"] and rt.entry != "home"):
            # A quest claim fills the row's bar (and may unlock a chest): a chest read before it is stale
            rt.cursor.chest_prev, rt.cursor.chest_settle_waits = None, 0
        if home_labels:
            return _tap_home_daily_claim(rt, fresh, disp, lines, home_labels, now)
        if found["mission_claims"] and rt.entry != "home":
            rect = found["mission_claims"][0]
            pt = detectors.sample_interior_point(rect, inset_px=10)
            rt._safe_tap(pt, fresh, reason="battle_menu:claim_daily_quest", input_display=disp)
            if rt._tap_maybe_sent:  # sent, or its reply lost: either may have claimed, verified alike
                rt._claim_attempts += 1
                rt._pending_claim = {"kind": "daily_quest", "prev_count": len(found["mission_claims"])}
                rt._waiting_dismiss = True
                rt._failures = 0
                rt.detail = f"Claiming daily quest ({rt._claim_attempts})"
                rt._next_step_at = now + rt._step_delay_sec
            return rt.active
        # A chest that never showed proof may still open: no chest, itself included, is tapped this run
        chests = [c for c in found["chest_claims"] if owed is None and ("daily_chest", c[0]) not in rt._seen_keys]
        if chests:
            ms, rect = chests[0]
            if screens.text_in_rect(lines, _chest_guard_rect(rect, fresh.shape), fresh.shape):
                return rt._abort_via_return("unexpected text in the Weekly Challenge row; not tapping a chest")
            if not _chest_settled(rt, fresh, ms, rect, now):
                return True
            pt = rt._tap_point(rect, 14)
            if pt is None:
                return rt._abort_via_return(f"Weekly chest ({ms}) too small for an inset tap")
            rt._safe_tap(
                pt,
                fresh,
                reason=f"battle_menu:claim_weekly_{ms}",
                input_display=disp,
                target=screens.Target("daily_chest", rect, str(ms), ("daily",)),
            )
            if rt._tap_maybe_sent:  # sent, or its reply lost: either may have opened the chest
                rt._claim_attempts += 1
                rt._pending_claim = {
                    "kind": "daily_chest",
                    "key": ms,
                    "rect": rect,
                    "reveal_due": now + _REVEAL_WAIT_SEC,
                    "reveal_proves": True,
                }
                rt.cursor.chest_seen.add(ms)  # found: no swipe goes looking for it again this run
                rt._waiting_dismiss = True
                rt._failures = 0
                rt.detail = f"Claiming weekly chest ({ms})"
                rt._next_step_at = now + rt._step_delay_sec
            return rt.active
        if owed is None and _scroll_chest_row(rt, fresh, disp, hdr, found, now):
            return True
    rt.phase = "return_to_game"
    rt._failures = 0
    rt._next_step_at = now + 0.4
    return True


def _wait_for_reveal(rt: WorkerContext, ms: int, now: float) -> bool:
    """Own the tick with no tap; the engine checks for the chest's reveal first on each next one."""
    rt._waiting_dismiss = True
    rt._failures = 0  # this tick's reads succeeded
    rt.detail = f"Waiting for Weekly chest ({ms}) to open"
    rt._next_step_at = now + rt._step_delay_sec
    return True


def _chest_settled(rt: WorkerContext, fresh: np.ndarray, ms: int, rect: tuple[int, int, int, int], now: float) -> bool:
    """True once the chest read the same box with the same pixels on the previous step too (or the settle waits are
    spent); otherwise remember this read and look again shortly."""
    x, y, w, h = rect
    crop = fresh[y : y + h, x : x + w].copy()
    prev, cur = rt.cursor.chest_prev, (ms, rect)
    still = prev is not None and prev[0] == cur and frame_compare.same_region(prev[1], crop, (0, 0, w, h))
    if still or rt.cursor.chest_settle_waits >= _MAX_CHEST_SETTLE_WAITS:
        rt.cursor.chest_prev, rt.cursor.chest_settle_waits = None, 0  # the next chest (or a retap) settles afresh
        return True
    rt.cursor.chest_prev = (cur, crop)
    rt.cursor.chest_settle_waits += 1
    rt._failures = 0
    rt.detail = f"Waiting for Weekly chest ({ms}) to hold still"
    rt._next_step_at = now + _CHEST_SETTLE_SEC
    return False


def _chest_guard_rect(rect: tuple[int, int, int, int], frame_shape: tuple[int, ...]) -> tuple[int, int, int, int]:
    """The chest box stretched down to the number band: text there is in neither the box nor the band check."""
    x, y, w, h = rect
    return (x, y, w, max(h, chest_band(frame_shape[0] / float(detectors.REF_H))[0] - y))


def _chest_drag(frame: np.ndarray, *, toward_first: bool) -> ScrollDrag:
    sx, sy = frame.shape[1] / detectors.REF_W, frame.shape[0] / detectors.REF_H
    y = round(_REF_CHEST_SWIPE_Y * sy)
    left, right = (round(v * sx) for v in _REF_CHEST_SWIPE_X)
    start, end = (left, right) if toward_first else (right, left)
    return ScrollDrag("weekly", (start, y), (end, y), 700, _MAX_CHEST_SWIPES)


def restore_drag(frame: np.ndarray, lines: list[tuple[int, int, str]], *, weekly_done: bool) -> ScrollDrag | None:
    h, w = frame.shape[:2]
    sx, sy = w / detectors.REF_W, h / detectors.REF_H
    if not screens.daily_chest_row_clean(lines, frame.shape):
        return None
    if not weekly_done:
        # The row can still be at the far end after the week resets, before any chest is unlocked.
        visible = {ms for ms, _, _ in _chest_row_hits(lines, w, sx, sy)}
        if 5 not in visible and visible.intersection((30, 35)) and len(visible) >= 2:
            return _chest_drag(frame, toward_first=True)
    if not any(
        490 * sy <= y <= 565 * sy and x < 150 * sx and re.fullmatch(r"\d+\s*/\s*\d+\s+Missions", t.strip(), re.I)
        for y, x, t in lines
    ):
        return None
    # Start on a left-aligned mission description below the count, clear of CLAIM and the reroll icons.
    for y, x, text in sorted(lines):
        if (
            615 * sy <= y <= 1400 * sy and x < 120 * sx and len(text) >= 8
            and re.match(r"[a-zA-Z]{3}", text) and not _has_dangerous_overlay_text(text)
            and not text.upper().startswith(("CLAIM", "COMPLETED", "NEW MISSIONS"))
        ):
            lane, start = round(300 * sx), y + round(12 * sy)
            return ScrollDrag("daily", (lane, start), (lane, start + round(850 * sy)), 550, 3)
    return None


def _scroll_chest_row(rt: WorkerContext, fresh: np.ndarray, disp: int | None, hdr: str, found: dict[str, Any], now: float) -> bool:
    """Swipe the Weekly Challenge row toward a reached milestone this run has not seen yet; True when it swiped.

    The row shows five of its seven chests and keeps its scroll position between visits, so a reached chest can
    sit off-screen at either end. Bounded: at most _MAX_CHEST_SWIPES per run, and none once a swipe left the
    visible milestones unchanged (the row is at its end). The swipe frame must carry the full DAILY MISSIONS
    title; `found` reports visible milestones only for a number band holding milestone labels alone.
    """
    visible = set(found.get("visible_milestones") or [])
    completed = found.get("completed") or 0
    rt.cursor.chest_seen |= visible
    missing = [m for m in _CHEST_MILESTONES if m <= completed and m not in rt.cursor.chest_seen]
    if not missing or not visible or rt.cursor.chest_swipes >= _MAX_CHEST_SWIPES:
        return False
    if not re.search(r"\bDAILY\s+MISSIONS\b", hdr or ""):
        return False
    if rt.cursor.chest_swipes and rt.cursor.chest_last_visible == visible:
        return False
    rt.cursor.chest_last_visible = visible
    drag = _chest_drag(fresh, toward_first=min(missing) < min(visible))
    rt.cursor.chest_swipes += 1
    rt.cursor.chest_prev, rt.cursor.chest_settle_waits = None, 0  # the row moves: whatever was read is stale
    rt._swipe(
        drag.start, drag.end, fresh, duration_ms=drag.duration_ms,
        reason=f"battle_menu:scroll_weekly_{rt.cursor.chest_swipes}", input_display=disp,
    )
    rt.detail = f"Scrolling Weekly Challenge toward chest {min(missing)}"
    rt._next_step_at = now + rt._step_delay_sec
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
    tap_rect, reason = resolve_claim_button_rect(fresh, lines, labels[0], label_box, lane, "Daily")
    if reason is not None:
        return rt._abort_via_return(reason)
    assert tap_rect is not None
    pt = rt._tap_point(tap_rect, 16)
    if pt is None:
        return rt._abort_via_return("Daily CLAIM button too small for an inset tap")
    target = screens.Target("daily_claim", tap_rect, text, ("daily",), label_box=label_box)
    rt._safe_tap(pt, fresh, reason="battle_menu:claim_daily_quest", input_display=disp, target=target)
    if rt._tap_maybe_sent:  # sent, or its reply lost: either may have claimed, verified alike
        rt._claim_attempts += 1
        rt._pending_claim = {"kind": "daily_quest", "prev_count": len(labels)}
        rt._waiting_dismiss = True
        rt._failures = 0
        rt.detail = f"Claiming daily quest ({rt._claim_attempts})"
        rt._next_step_at = now + rt._step_delay_sec
    return rt.active
