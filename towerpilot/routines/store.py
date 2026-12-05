"""Store Gift: claim the Store's free daily gem gift, the one Rule 2 carve-out inside the Store.

Opened from the battle side menu (the cart icon) or from Home (the bottom-bar cart tab). On the Store the only taps
are the gift tile's CLAIM REWARDS (store_gift_tile) and the gem reveal's CLAIM (store_reveal_target), plus the way
back (the battle Store's return bar, the Home Store's Battle tab); tap_refusal re-reads each on its tap frame for
engine._safe_tap. A countdown in place of the button means nothing to claim. Each tap's post-condition is checked on
a later frame: the reveal (or the countdown) after the gift tap, the Store with its countdown after the reveal's
CLAIM. Anything else is waited on, bounded, then left through the verified way back with no further Store tap.
"""
from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

import cv2
import numpy as np

from towerpilot import detectors, ocr, screens
from towerpilot.routines.constants import _MAX_RETURN_ATTEMPTS, _MAX_REWARD_TAPS, _REWARD_WAIT_TICKS
from towerpilot.routines.context import WorkerContext
from towerpilot.routines.geometry import REF_MENU_STORE, REF_REWARD_PRIZE_BAND, REF_REWARD_SKIP_BUTTON
from towerpilot.routines.vision import _home_tap_fit, _inset_refusal

TASK = "store_gift"
# Gold pixels in the side menu's cart icon at 1080x2560 (live 2026-12-01: 1446-1460 with the menu closed or open,
# 0 on the Store and Home screens)
_CART_GOLD_MIN = 300

# Live 1080x2560 (2026-12-01): the gift is the left tile of the row under the Power Stones packs. Its OCR reads
# 'x 20' (1444,302), 'FREE' (1572,271), then 'CLAIM' (1691,268) and 'REWARDS' (1737,235) on its button; once claimed,
# a countdown ('7h 19m' at (1714,256)) replaces the button. The tile to its right reads "VISIT OUR WEBSITE / FOR A
# FREE GIFT!" and paid packs with prices sit above and below. The reveal reads 'SKIP' (358,850) in its button,
# '20 GEMS' (1439,358) and 'CLAIM' (1945,435); CLAIM collects the gems and goes back to the Store.
_REF_GIFT_TILE = (118, 1258, 412, 566)
_REF_GIFT_FREE = (271, 1572)  # where 'FREE' reads: the tile and its button move with it (the pack rows above vary)
_GIFT_FREE_X_TOL = 40
_FREE_RE = re.compile(r"^\s*FREE\s*$", re.IGNORECASE)
_REWARDS_RE = re.compile(r"^\s*REWARDS\s*$", re.IGNORECASE)
_AMOUNT_RE = re.compile(r"^\s*[xX]\s*\d{1,4}\s*$")
_COUNTDOWN_RE = re.compile(r"^\s*\d{1,2}\s*[dhms]\s*(?:\d{1,2}\s*[hms])?\s*$", re.IGNORECASE)
# Narrow WinRT OCR digit/letter confusions seen on live Store countdowns (e.g. 'lh 24m', 'IOh 8m', '1411 37m');
# strictly confined to the no-tap 'cooldown' branch and never admits prices, BUY, or words.
_OCR_COOLDOWN_RE = re.compile(r"^\s*[0-9lI|Oo]{1,2}\s*(?:[dhms]|11)\s+[0-9lI|Oo]{1,2}\s*[hms]\s*$", re.IGNORECASE)
_PRIZE_RE = re.compile(r"^\s*\d{1,4}\s*GEMS?\s*$", re.IGNORECASE)


def _is_countdown(text: str) -> bool:
    return bool(_COUNTDOWN_RE.match(text) or _OCR_COOLDOWN_RE.match(text))
# Reads of the tile before leaving it untapped: the Store can still be settling on the first frame after it opens
_TILE_READS = 3

Lines = Sequence[tuple[int, int, str]]


@dataclass
class StoreCursor:
    """tile: on the Store, before any tap; reveal: after the gift tap; after: after a reveal CLAIM tap.
    tile_reads: reads of the gift tile so far, before any tap."""

    stage: str = "tile"
    tile_reads: int = 0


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


def _norm(lines: Lines) -> list[tuple[int, int, str]]:
    return [(int(y), int(x), str(t).strip()) for y, x, t in lines if str(t).strip()]


def _box(line: tuple[int, int, str], frame_shape: tuple[int, ...]) -> tuple[int, int, int, int]:
    return screens.ocr_label_box(*line, frame_shape)


def store_gift_tile(lines: Lines, frame_shape: tuple[int, ...]) -> tuple[str, screens.Target | None]:
    """The free gift tile from full-frame OCR lines `(y_top, x_left, text)`: ('claimable', its CLAIM REWARDS button
    target), ('cooldown', None) when a countdown shows in place of the button, ('foreign', None) when anything else
    reads in or across the tile, ('partial', None) when the tile holds only its own text but part of its button, else
    ('unknown', None): no tile found, or one that contradicts itself (a countdown with claim text).

    Anchored on the one exact 'FREE' label in the tile's column; every line touching the tile must be the tile's own
    text (the 'x N' amount, FREE, CLAIM, REWARDS, a countdown), so a price, BUY, the website tile's text or anything
    else in or across the tile means 'unknown': no tap.
    """
    found = _tile_lines(lines, frame_shape)
    if found is None:
        return "unknown", None
    free, in_tile, button = found
    bx, by, bw, bh = button
    on_button = [ln for ln in in_tile if screens.box_inside(_box(ln, frame_shape), button)]
    on_button_cd = [
        ln for ln in in_tile
        if _is_countdown(ln[2]) and bx <= ln[1] <= bx + bw and by <= ln[0] <= by + bh
    ]
    button_text = (screens.STORE_CLAIM_RE, _REWARDS_RE, screens.STORE_CLAIM_REWARDS_RE)
    for ln in in_tile:
        if ln in on_button and any(r.match(ln[2]) for r in button_text):
            continue
        if ln in on_button_cd:
            continue
        if ln == free or (ln not in on_button and _AMOUNT_RE.match(ln[2])):
            continue
        return "foreign", None  # anything else in or across the tile: a price, BUY, website text, a stray read
    claim = [ln for ln in on_button if screens.STORE_CLAIM_RE.match(ln[2]) or screens.STORE_CLAIM_REWARDS_RE.match(ln[2])]
    rewards = [ln for ln in on_button if _REWARDS_RE.match(ln[2]) or screens.STORE_CLAIM_REWARDS_RE.match(ln[2])]
    countdown = on_button_cd
    if countdown and not claim and not rewards:
        return "cooldown", None
    if countdown or len(claim) > 1 or len(rewards) > 1:
        return "unknown", None  # a countdown with claim text, or doubled labels: a tile that contradicts itself
    if len(claim) == 1 and len(rewards) == 1:
        target = screens.Target("store_gift", button, "CLAIM REWARDS", ("store_reveal",), label_box=_box(claim[0], frame_shape))
        return "claimable", target
    return "partial", None


def _tile_lines(
    lines: Lines, frame_shape: tuple[int, ...]
) -> tuple[tuple[int, int, str], list[tuple[int, int, str]], tuple[int, int, int, int]] | None:
    """The tile's one 'FREE' label, every line touching the tile and its button rect; None unless exactly one FREE
    anchors a tile lying inside the Store's content."""
    sx, sy = frame_shape[1] / detectors.REF_W, frame_shape[0] / detectors.REF_H
    norm = _norm(lines)
    fx, tol = round(_REF_GIFT_FREE[0] * sx), round(_GIFT_FREE_X_TOL * sx)
    free = [ln for ln in norm if _FREE_RE.match(ln[2]) and abs(ln[1] - fx) <= tol]
    if len(free) != 1:
        return None
    dy = free[0][0] - round(_REF_GIFT_FREE[1] * sy)
    tx, ty, tw, th = detectors.scale_rect(_REF_GIFT_TILE, frame_shape)
    ty += dy
    bx, by, bw, bh = detectors.scale_rect(screens.REF_STORE_GIFT_BUTTON, frame_shape)
    lo, hi = (round(v * sy) for v in screens.REF_STORE_CONTENT_Y)
    if ty < lo or ty + th > hi:
        return None
    in_tile = [ln for ln in norm if screens.text_in_rect([ln], (tx, ty, tw, th), frame_shape)]
    return free[0], in_tile, (bx, by + dy, bw, bh)


def _tile_text(lines: Lines, frame_shape: tuple[int, ...]) -> str:
    """What the gift tile read, for an abort's log line."""
    found = _tile_lines(lines, frame_shape)
    if found is None:
        return "no gift tile anchored inside the Store"
    return "; ".join(t for _y, _x, t in found[1]) or "no text"


def store_reveal_target(lines: Lines, frame_shape: tuple[int, ...]) -> screens.Target | None:
    """The gem reveal a gift claim opens: exactly SKIP in its button, one 'N GEMS' prize in the middle band and one
    CLAIM on its button, and no other text at all. Returns the CLAIM button target."""
    norm = _norm(lines)
    skip_r, band, claim_r = (
        detectors.scale_rect(r, frame_shape) for r in (REF_REWARD_SKIP_BUTTON, REF_REWARD_PRIZE_BAND, screens.REF_STORE_REVEAL_CLAIM)
    )
    skip = [ln for ln in norm if ln[2].upper() == "SKIP" and screens.box_inside(_box(ln, frame_shape), skip_r)]
    prize = [ln for ln in norm if _PRIZE_RE.match(ln[2]) and screens.box_inside(_box(ln, frame_shape), band)]
    claim = [ln for ln in norm if screens.STORE_CLAIM_RE.match(ln[2]) and screens.box_inside(_box(ln, frame_shape), claim_r)]
    if len(skip) != 1 or len(prize) != 1 or len(claim) != 1 or len(norm) != 3:
        return None
    return screens.Target("store_reveal_claim", claim_r, "CLAIM", ("store",), label_box=_box(claim[0], frame_shape))


def menu_tap_point(rect: tuple[int, int, int, int]) -> tuple[int, int] | None:
    """A point keeping the 16px inset after jitter and drift, from either entry (every Store tap is a menu tap)."""
    fit = _home_tap_fit(rect)
    return None if fit is None else detectors.sample_strict_interior_point(rect, margin_px=fit[0])


def tap_refusal(rt: WorkerContext, pt: tuple[int, int], frame: np.ndarray, target: screens.Target | None) -> str | None:
    """Rule 2 / 3 gate for a tap on the Store, from either entry (engine._safe_tap): why it is refused, or None.

    The target is re-read on this very frame: no offer dialog anywhere, then the reveal, or the Store identified and
    the gift tile (or the way back) found again, and the target validated by screens.validate_target.
    """
    if target is None or not target.name.startswith("store_"):
        return "no validated Store target"
    why = _inset_refusal(pt, target.rect)
    if why is not None:
        return why
    battle = rt.entry != "home"
    try:
        lines = rt._read_lines(frame)
        if screens.has_modal_offer_text([t for _y, _x, t in lines]):
            return "an offer dialog is on the screen"
        if target.name == "store_reveal_claim":
            again = store_reveal_target(lines, frame.shape)
            if again is None or again.rect != target.rect:
                return "screen not identified as the gift's gem reveal"
            return None if screens.validate_target("store_reveal", target, frame.shape) else "reveal CLAIM not allowed"
        if not screens.identify_store_screen(rt._read_header(frame), rt._read_return_bar(frame), battle=battle):
            return "screen not identified as the Store"
    except ocr.ERRORS as exc:
        return f"Store not re-read ({exc})"
    if target.name == "store_gift":
        state, again = store_gift_tile(lines, frame.shape)
        if state != "claimable" or again is None or again.rect != target.rect:
            return f"free gift tile not verified on the tap frame ({state})"
    elif target.name in ("store_return", "store_nav_battle"):
        if battle != (target.name == "store_return"):
            return f"{target.name} is not this entry's way back"
        if target.name == "store_nav_battle" and screens.text_in_rect(lines, target.rect, frame.shape):
            return "text on the Battle tab (an icon): something covers it"
        if target.name == "store_return" and not screens.return_bar_clear(lines, frame.shape):
            return "other text across the return bar"
    else:
        return f"target {target.name} not allowed on the Store"
    return None if screens.validate_target("store", target, frame.shape) else f"target {target.name} not allowed on the Store"


def step_work(rt: WorkerContext, fresh: np.ndarray, disp: int | None, now: float) -> bool:
    cursor = rt.cursor
    try:
        lines = rt._read_lines(fresh)
        hdr, bar = rt._read_header(fresh), rt._read_return_bar(fresh)
    except ocr.ERRORS as exc:
        return _wait(rt, now, f"OCR failed: {exc}")
    reveal = store_reveal_target(lines, fresh.shape)
    if reveal is not None:
        if cursor.stage == "tile":
            return rt._abort_via_return("a reward reveal showed before the gift was claimed")
        return tap_reveal_claim(rt, fresh, disp, now, reveal, reason=f"battle_menu:collect_{TASK}")
    if not screens.identify_store_screen(hdr, bar, battle=rt.entry != "home"):
        return _wait(rt, now, f"saw '{_seen(lines, hdr)}'")
    state, target = store_gift_tile(lines, fresh.shape)
    if cursor.stage == "tile":
        if state == "cooldown":
            rt.detail = "Store Gift not ready (countdown showing)"
            return _leave(rt, now)
        if state == "claimable" and target is not None:
            return _tap_gift(rt, fresh, disp, now, target)
        cursor.tile_reads += 1
        if state == "partial" and cursor.tile_reads < _TILE_READS:  # the tile found, only its own text: read it again
            rt._next_step_at = now + rt._step_delay_sec
            return True
        # Foreign text in the tile (a price, BUY, ...) or no tile found leaves at once: a later read cannot outvote it
        seen = _tile_text(lines, fresh.shape)
        return rt._abort_via_return(f"free gift tile not verified (FREE + CLAIM REWARDS, nothing else; read {seen[:80]}); not tapping")
    if state == "cooldown":
        # The post-condition: the Store back with the countdown where the button was
        rt._claims_done += 1
        rt.detail = "Claimed the Store's free gem gift"
        rt._log("Store free gem gift claimed", event="store_gift_claimed", count=rt._claims_done)
        return _leave(rt, now)
    # Still claimable, or unread: a slow reveal or transition. Wait, never a second gift tap.
    return _wait(rt, now, f"gift tile reads {state} after the claim")


def step_leave(rt: WorkerContext, fresh: np.ndarray, disp: int | None, now: float) -> bool:
    """Leave the Store (engine RETURN_TO_GAME, once the battle HUD or Home is not on screen yet): collect the gem
    reveal this run's own gift tap opened, else take the verified way back; anything else is waited on, bounded."""
    try:
        lines = rt._read_lines(fresh)
    except ocr.ERRORS:
        lines = []
    reveal = store_reveal_target(lines, fresh.shape)
    if reveal is not None and rt.cursor.stage != "tile":
        return tap_reveal_claim(rt, fresh, disp, now, reveal, reason=f"battle_menu:return_collect_{TASK}")
    rt._return_attempts += 1
    if rt._return_attempts > _MAX_RETURN_ATTEMPTS:
        return rt._abort("could not leave the Store")
    battle = rt.entry != "home"
    try:
        hdr, bar = rt._read_header(fresh), rt._read_return_bar(fresh)
    except ocr.ERRORS:
        hdr = bar = ""
    if reveal is None and screens.identify_store_screen(hdr, bar, battle=battle):
        if not rt._return_tap_ready(fresh):  # still closing after a sent way-back tap
            rt._next_step_at = now + rt._step_delay_sec
            return True
        if battle:
            target = screens.Target("store_return", detectors.scale_rect(screens.REF_BATTLE_RETURN_BAR, fresh.shape), bar, ("battle",))
        else:
            target = screens.Target("store_nav_battle", detectors.scale_rect(screens.REF_NAV_HOME, fresh.shape), "BATTLE", ("home",))
        pt = menu_tap_point(target.rect)
        if pt is None:
            return rt._abort("way back too small for an inset tap")
        rt._arm_return_tap()
        rt._safe_tap(pt, fresh, reason=f"battle_menu:return_{TASK}", input_display=disp, target=target)
        if not rt.active:
            return False
    # Otherwise mid-transition or an unexpected screen: wait, never tap blind
    rt._next_step_at = now + rt._step_delay_sec
    return True


def _tap_gift(rt: WorkerContext, fresh: np.ndarray, disp: int | None, now: float, target: screens.Target) -> bool:
    pt = menu_tap_point(target.rect)
    if pt is None:
        return rt._abort_via_return("gift button too small for an inset tap")
    rt._safe_tap(pt, fresh, reason=f"battle_menu:claim_{TASK}", input_display=disp, target=target)
    if not rt.active or rt.phase != "work":
        return rt.active  # the gate refused and is already leaving with its own reason
    if not rt._tap_maybe_sent:  # sent, or its reply lost, is this run's own gift tap
        return rt._abort_via_return("gift tap was not sent")  # never reached the game: one try per run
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


def _seen(lines: Lines, hdr: str) -> str:
    return "; ".join([hdr.strip()] + [t.strip() for _y, _x, t in lines[:3] if t.strip()]).strip("; ") or "no text"
