"""Store Gift: claim the Store's free daily gem gift, the one Rule 2 carve-out inside the Store.

Opened from the battle side menu (the cart icon) or from Home (the bottom-bar cart tab). On the Store the only taps
are the gift tile's CLAIM REWARDS (screens.store_gift_tile, re-read on the tap frame by engine._store_tap_refusal)
and the gem reveal's CLAIM (screens.store_reveal_target). A countdown in place of the button means nothing to claim.
Each tap's post-condition is checked on a later frame: the reveal (or the countdown) after the gift tap, the Store
with its countdown after the reveal's CLAIM. Anything else is waited on, bounded, then left through the verified
return path with no further Store tap.
"""
from __future__ import annotations

from dataclasses import dataclass

import cv2
import numpy as np

from towerpilot import detectors, ocr, screens
from towerpilot.routines.constants import _MAX_REWARD_TAPS, _REWARD_WAIT_TICKS
from towerpilot.routines.context import WorkerContext
from towerpilot.routines.geometry import REF_MENU_STORE
from towerpilot.routines.vision import _home_tap_fit

TASK = "store_gift"
# Gold pixels in the side menu's cart icon at 1080x2560 (live 2026-12-01: 1446-1460 with the menu closed or open,
# 0 on the Store and Home screens)
_CART_GOLD_MIN = 300


@dataclass
class StoreCursor:
    """tile: on the Store, before any tap; reveal: after the gift tap; after: after a reveal CLAIM tap."""

    stage: str = "tile"


def new_cursor() -> StoreCursor:
    return StoreCursor()


def cart_icon_visible(frame: np.ndarray) -> bool:
    """The gold cart icon where the side menu shows it (the battle entry's target)."""
    x, y, w, h = detectors.scale_rect(REF_MENU_STORE, frame.shape)
    crop = frame[y : y + h, x : x + w]
    if crop.size == 0:
        return False
    gold = cv2.inRange(cv2.cvtColor(crop, cv2.COLOR_BGR2HSV), (15, 80, 120), (40, 255, 255))
    scale = (w * h) / float(REF_MENU_STORE[2] * REF_MENU_STORE[3])
    return int(np.count_nonzero(gold)) >= _CART_GOLD_MIN * scale


def menu_tap_point(rect: tuple[int, int, int, int]) -> tuple[int, int] | None:
    """A point keeping the 16px inset after jitter and drift, from either entry (every Store tap is a menu tap)."""
    fit = _home_tap_fit(rect)
    return None if fit is None else detectors.sample_strict_interior_point(rect, margin_px=fit[0])


def step_work(rt: WorkerContext, fresh: np.ndarray, disp: int | None, now: float) -> bool:
    cursor = rt.cursor
    try:
        lines = rt._read_lines(fresh)
        hdr, bar = rt._read_header(fresh), rt._read_return_bar(fresh)
    except ocr.ERRORS as exc:
        return _wait(rt, now, f"OCR failed: {exc}")
    reveal = screens.store_reveal_target(lines, fresh.shape)
    if reveal is not None:
        if cursor.stage == "tile":
            return rt._abort_via_return("a reward reveal showed before the gift was claimed")
        return tap_reveal_claim(rt, fresh, disp, now, reveal, reason=f"battle_menu:collect_{TASK}")
    if not screens.identify_store_screen(hdr, bar, battle=rt.entry != "home"):
        return _wait(rt, now, f"saw '{_seen(lines, hdr)}'")
    state, target = screens.store_gift_tile(lines, fresh.shape)
    if cursor.stage == "tile":
        if state == "cooldown":
            rt.detail = "Store Gift not ready (countdown showing)"
            return _leave(rt, now)
        if state == "claimable" and target is not None:
            return _tap_gift(rt, fresh, disp, now, target)
        return rt._abort_via_return("free gift tile not verified (FREE + CLAIM REWARDS, nothing else); not tapping")
    if state == "cooldown":
        # The post-condition: the Store back with the countdown where the button was
        rt._claims_done += 1
        rt.detail = "Claimed the Store's free gem gift"
        rt._log("Store free gem gift claimed", event="store_gift_claimed", count=rt._claims_done)
        return _leave(rt, now)
    # Still claimable, or unread: a slow reveal or transition. Wait, never a second gift tap.
    return _wait(rt, now, f"gift tile reads {state} after the claim")


def _tap_gift(rt: WorkerContext, fresh: np.ndarray, disp: int | None, now: float, target: screens.Target) -> bool:
    pt = menu_tap_point(target.rect)
    if pt is None:
        return rt._abort_via_return("gift button too small for an inset tap")
    res = rt._safe_tap(pt, fresh, reason=f"battle_menu:claim_{TASK}", input_display=disp, target=target)
    if not rt.active:
        return False
    if res is None:
        # Refused by the dispatcher after the gate passed: one try per run
        return rt._abort_via_return("gift tap was not sent")
    rt.cursor.stage = "reveal"
    rt._reward_waits = 0
    rt._failures = 0
    rt.detail = "Claiming the Store's free gem gift"
    rt._next_step_at = now + rt._step_delay_sec
    return True


def tap_reveal_claim(
    rt: WorkerContext, fresh: np.ndarray, disp: int | None, now: float, target: screens.Target, *, reason: str
) -> bool:
    """One verified CLAIM tap on the gem reveal; every attempt counts against the cap, sent or not."""
    if rt._reward_taps >= _MAX_REWARD_TAPS:
        return rt._abort(f"gem reveal still showing after {rt._reward_taps} CLAIM taps — refusing more taps")
    pt = menu_tap_point(target.rect)
    if pt is None:
        return rt._abort("reveal CLAIM too small for an inset tap")
    rt._reward_taps += 1
    rt._reward_waits = 0
    rt.cursor.stage = "after"
    rt._safe_tap(pt, fresh, reason=reason, input_display=disp, target=target)
    rt._next_step_at = now + rt._step_delay_sec
    return rt.active


def _leave(rt: WorkerContext, now: float) -> bool:
    rt.phase = "return_to_game"
    rt._failures = 0
    rt._next_step_at = now + 0.4
    return True


def _wait(rt: WorkerContext, now: float, seen: str) -> bool:
    """Nothing verified to tap this tick: look again next step; once the wait runs out, leave with no Store tap."""
    rt._reward_waits += 1
    if rt._reward_waits >= _REWARD_WAIT_TICKS:
        return rt._abort_via_return(f"Store Gift screen not verified ({seen[:80]})")
    rt._next_step_at = now + rt._step_delay_sec
    return True


def _seen(lines: list[tuple[int, int, str]], hdr: str) -> str:
    return "; ".join([hdr.strip()] + [t.strip() for _y, _x, t in lines[:3] if t.strip()]).strip("; ") or "no text"
