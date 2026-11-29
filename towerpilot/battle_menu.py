"""In-battle Side Menu routine controller & Battle History persistent store.

Safely opens the live battle side menu (`REF_SIDE_MENU_TOGGLE`) to execute
read-only observations and zero-spend free reward claims without ever ending
or disrupting a live battle:
- `history`:       View Battle History -> scrape authoritative Coins, Coins/hr,
                   Cells, Wave, Tier, Date, and exact real duration -> merge into
                   `data/battle_history.json` to reconcile the Run Ledger.
- `cards`:         View Cards -> scan owned/equipped cards into AccountStore.
- `modules`:       View Modules -> scan equipped/owned modules into AccountStore.
- `daily_quests`:  View Daily Missions -> claim completed free quests (excluding
                   5-gem reroll icons) and unlocked Weekly Challenge reward chests.
- `guild_rewards`: View Guild -> claim unlocked free Guild contribution chests
                   (100 / 250 / 500 / 750), strictly excluding Store and Leave.
- `event_missions`: View Event (star icon) Missions tab -> claim completed free
                   mission medals (`CLAIM n`) top-down, verified by the medal counter,
                   stopping at the first COMPLETED card. Never touches the Event Boost
                   price button, Event Shop, or Bots.

`guild_rewards`, `event_missions` and `daily_quests` also have a Home entry (`entry="home"`):
off-battle, on a confirmed Home, tap the rail's Event / Guild "Ends in" label or the top-right
MISSIONS button, verify the opened screen's header, run the same claim work, and return via
the verified bar to Home.

Safety invariants (CLAUDE.md Rules 2 & 3):
- Runs 1 step per collector tick (0 extra threads) with fresh ADB + foreground
  checks before every tap/swipe.
- Every dismiss/return tap verifies the frame is an unobstructed overlay with
  zero promo/purchase/denylisted text; return-to-game taps require fresh OCR
  reading `RETURN TO GAME` inside the bottom bar.
- Every tap passes a point-level forbidden-zone check (Store, EXIT BATTLE,
  Guild Leave, Guild Store).
- Daily/Guild claims are verified on the subsequent frame before incrementing
  claim counters or logging claimed events.
"""
from __future__ import annotations

import copy
import json
import os
import re
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable

import cv2
import numpy as np

from towerpilot import detectors, loadouts, ocr, run_rules, screens
from towerpilot.config import ROOT
from towerpilot.input import TAP_DRIFT_PX, TAP_JITTER_PX

DEFAULT_HISTORY_PATH = ROOT / "data" / "battle_history.json"

# Pixel-verified 1080x2560 Battle Side Menu icon rects (x, y, w, h)
REF_MENU_DAILY = (864, 124, 92, 92)
REF_MENU_CARDS = (864, 229, 92, 92)
REF_MENU_MODULES = (969, 334, 92, 92)
REF_MENU_HISTORY = (864, 544, 92, 92)
REF_MENU_GUILD = (969, 544, 92, 92)
REF_MENU_EVENT = (864, 439, 92, 92)  # star icon (Event screen, opens on the Missions tab)
REF_MENU_CLOSE = (969, 19, 92, 92)

# Bottom "Tap To Return To Game" bar shared across in-battle menu overlays
REF_RETURN_BAR = screens.REF_BATTLE_RETURN_BAR
REF_OVERLAY_HEADER = (0, 80, 820, 140)
REF_REWARD_DISMISS_PT = (540, 2220)

# Strictly forbidden rects (Store, Exit Battle, Guild Leave, Guild Store tab)
REF_FORBIDDEN_STORE = (850, 0, 114, 120)
REF_FORBIDDEN_EXIT = (850, 640, 230, 110)
REF_FORBIDDEN_GUILD_LEAVE = (840, 440, 240, 100)
REF_FORBIDDEN_GUILD_STORE = (620, 235, 330, 105)

VALID_TASKS = ("history", "cards", "modules", "daily_quests", "guild_rewards", "event_missions")

# Off-battle the same overlays open from Home (Event / Guild from the left rail, Daily Missions from the
# top-right MISSIONS button): task -> (Home entry / overlay name, header token on the opened screen)
_HOME_RAIL_ENTRY: dict[str, tuple[str, str]] = {
    "event_missions": ("event", "EVENT"),
    "guild_rewards": ("guild", "GUILD"),
    "daily_quests": ("daily", "DAILY"),
}
HOME_ENTRY_TASKS = tuple(_HOME_RAIL_ENTRY)
# Home-entry taps are menu taps: a 16px inset that still holds after the tapper's jitter and press drift
_HOME_TAP_MARGIN_PX = 16 + TAP_JITTER_PX + TAP_DRIFT_PX


def _home_tap_fit(rect: tuple[int, int, int, int]) -> tuple[int, int] | None:
    """(edge margin, jitter cap) for a Home-entry tap in `rect`: the 16px inset and press drift always hold;
    jitter only goes as far as the rect leaves room. None when even inset + drift does not fit."""
    room = (min(rect[2], rect[3]) - 1) // 2 - 16 - TAP_DRIFT_PX
    if room < 0:
        return None
    jitter = min(TAP_JITTER_PX, room)
    return 16 + TAP_DRIFT_PX + jitter, jitter

_STEP_DELAY_SEC = 1.0
_MOD_STEP_DELAY_SEC = 0.55
_MAX_FAILURES = 4
_MAX_SCROLL_PAGES = 3
_MAX_MOD_INV_PAGES = 5
_MAX_MOD_INV_TOP_SWIPES = 4
_MAX_MOD_INV_TAPS = 50
_MOD_INV_STALL_MAD = 2.5
_MAX_CLAIMS_PER_RUN = 10
_MAX_RETURN_ATTEMPTS = 4

# Module scan safety fences (1080x2560 reference)
_REF_MOD_SLOT_X = (100, 980)
_REF_MOD_SLOT_Y = (450, 870)
_REF_MOD_INV_X = (40, 1040)
_REF_MOD_INV_Y = (1100, 2235)
_REF_MOD_INV_ROI = (30, 1090, 1020, 1170)
_REF_MOD_SAFE_DISMISS = (540, 140)
_REF_MOD_BUY_Y = (310, 420)
_REF_MOD_CLOSE_X_MIN = 680
_REF_MOD_CLOSE_Y = (130, 900)

_TASK_ICON_RECTS: dict[str, tuple[int, int, int, int]] = {
    "history": REF_MENU_HISTORY,
    "cards": REF_MENU_CARDS,
    "modules": REF_MENU_MODULES,
    "daily_quests": REF_MENU_DAILY,
    "guild_rewards": REF_MENU_GUILD,
    "event_missions": REF_MENU_EVENT,
}

_TASK_LABELS: dict[str, str] = {
    "history": "Battle History",
    "cards": "Cards",
    "modules": "Modules",
    "daily_quests": "Daily Quests",
    "guild_rewards": "Guild Rewards",
    "event_missions": "Event Missions",
}

# Event Missions list geometry (1080x2560 reference)
_REF_EVT_LIST_Y = (380, 2360)       # below the Missions / Event Shop / Bots tab row, above the return bar
_REF_EVT_CLAIM_LX = (150, 700)      # OCR left edge of a "CLAIM n" button label
_REF_EVT_MEDALS_BOX = (760, 60, 320, 100)  # top-right medal counter (x, y, w, h)
_REF_EVT_BUY_GUARD_PX = 200         # never tap within this many px (vertically) of purchase text
_REF_EVT_SWIPE_X = 540              # scroll lane (same as other menus), left of the $ Event Boost button (x >= 790)
_MAX_EVT_PAGES = 6
_MAX_EVT_TOP_SWIPES = 4
_EVT_CLAIM_RE = screens.EVENT_CLAIM_LABEL_RE  # one definition: the Home-entry tap gate validates the same label
_EVT_VERIFY_CHECKS = 4   # extra 0.8s re-reads for the animated medal counter to rise after a claim
_EVT_SETTLE_CHECKS = 5   # max 0.6s waits for the counter to stop moving before the next claim
_EVT_PURCHASE_RE = re.compile(r"(\$\s*\d|\bEVENT\s+BOOST\b|\bPURCHASE)", re.IGNORECASE)
_EVT_STAGE_RE = re.compile(r"^\s*\d\s*/\s*\d\s*$")

# Pixel-verified 1080px horizontal chest centers on Guild screen (measured from live_guild.png)
_GUILD_CHEST_X_BY_THRESHOLD: dict[int, int] = {
    100: 181,
    250: 375,
    500: 695,
    750: 1015,
}

_DATE_RE = re.compile(r"\b(\d{1,2}/\d{1,2}/\d{2,4})\b")
_TIER_RE = re.compile(r"\bTier\s*[:#-]?\s*([0-9IliOo]{1,2})\s*(\+)?", re.IGNORECASE)
_WAVE_RE = re.compile(r"\bWave\s*[:#-]?\s*([\d,]{1,7})\b", re.IGNORECASE)
_COINS_RE = re.compile(r"\bCoins\s*:\s*([\d,.Oo]+\s*[kKmMbBtTqQsSoOnNdD]?)", re.IGNORECASE)
_CPH_RE = re.compile(r"Coins\s*/\s*Hour\s*:\s*([\d,.Oo]+\s*[kKmMbBtTqQsSoOnNdD]?)", re.IGNORECASE)
_CELLS_RE = re.compile(r"\bCells\s*:\s*([\d,.Oo]+\s*[kKmMbBtTqQsSoOnNdD]?)", re.IGNORECASE)
_COMPLETED_RE = re.compile(r"completed\s*(\d{1,2})\s*/\s*(\d{1,2})", re.IGNORECASE)
_CONTRIB_RE = re.compile(r"Total\s+Contribution\s*[:#-]?\s*([\d,]+)", re.IGNORECASE)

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


def _pt_in_rect(pt: tuple[int, int], rect: tuple[int, int, int, int]) -> bool:
    x, y, w, h = rect
    return x <= pt[0] <= x + w and y <= pt[1] <= y + h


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


def _green_checkmark_ratio(crop: np.ndarray) -> float:
    """Fraction of bright green pixels (the claimed checkmark icon) inside a chest box."""
    if crop is None or crop.size == 0:
        return 0.0
    hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
    green = cv2.inRange(hsv, (40, 100, 120), (88, 255, 255))
    return float(np.count_nonzero(green)) / float(crop.shape[0] * crop.shape[1])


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


def _date_sort_key(date_str: str | None) -> tuple[int, int, int]:
    if not date_str:
        return (0, 0, 0)
    m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{2,4})$", date_str.strip())
    if not m:
        return (0, 0, 0)
    mo, dy, yr = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if yr < 100:
        yr += 2000
    return (yr, mo, dy)


def _has_dangerous_overlay_text(text: str) -> bool:
    if not text:
        return False
    return bool(_DANGER_OVERLAY_RE.search(text))


def history_entry_key(entry: dict[str, Any]) -> tuple[Any, ...]:
    """Stable deduplication key for a Battle History row."""
    return (
        str(entry.get("date") or ""),
        entry.get("tier"),
        bool(entry.get("tournament", False)),
        entry.get("wave"),
        str(entry.get("total_coins_raw") or entry.get("coins_raw") or ""),
    )


def parse_battle_history_page(
    lines: list[tuple[int, int, str]],
    *,
    frame_height: int = detectors.REF_H,
) -> list[dict[str, Any]]:
    """Parse OCR lines `(y, x, text)` from a BATTLE HISTORY screen into run records.

    Skips partially clipped bottom cards whose metrics row (`Coins:` / `Coins/Hour:`)
    is missing so incomplete rows never pollute deduplication or ledger reconciliation.
    """
    if not lines:
        return []
    sy = frame_height / float(detectors.REF_H)
    row_band = max(45, int(round(135 * sy)))
    min_y = int(round(230 * sy))
    max_y = int(round(2390 * sy))

    body = [(y, x, t.strip()) for y, x, t in lines if min_y <= y <= max_y and t and t.strip()]
    body.sort(key=lambda it: (it[0], it[1]))

    anchors: list[int] = []
    for y, _x, text in body:
        if _TIER_RE.search(text) or _WAVE_RE.search(text):
            if not anchors or (y - anchors[-1]) > int(round(90 * sy)):
                anchors.append(y)

    entries: list[dict[str, Any]] = []
    for idx, ay in enumerate(anchors):
        next_ay = anchors[idx + 1] if idx + 1 < len(anchors) else max_y
        lo_y = ay - int(round(36 * sy))
        hi_y = min(ay + row_band, next_ay - int(round(30 * sy)))
        card_lines = [t for y, _x, t in body if lo_y <= y <= hi_y]
        joined = " ".join(card_lines)

        m_tier = _TIER_RE.search(joined)
        m_wave = _WAVE_RE.search(joined)
        if not m_tier or not m_wave:
            continue

        m_coins = _COINS_RE.search(joined)
        m_cph = _CPH_RE.search(joined)
        # Skip clipped bottom cards that are missing their Coins metrics line
        if not m_coins and not m_cph:
            continue

        tier_digits = m_tier.group(1).translate(str.maketrans("IliOo", "11100"))
        if not tier_digits.isdigit():
            continue
        tier = int(tier_digits)
        tournament = bool(m_tier.group(2))
        wave = int(m_wave.group(1).replace(",", ""))
        m_date = _DATE_RE.search(joined)
        date_str = m_date.group(1) if m_date else None

        m_cells = _CELLS_RE.search(joined)

        coins_raw = _clean_amount(m_coins.group(1)) if m_coins else None
        cph_raw = _clean_amount(m_cph.group(1)) if m_cph else None
        cells_raw = _clean_amount(m_cells.group(1)) if m_cells else None

        coins_val = run_rules.parse_coins(coins_raw)
        cph_val = run_rules.parse_coins(cph_raw)
        cells_val = run_rules.parse_coins(cells_raw)
        if coins_val is None and cph_val is None:
            continue

        duration_sec: float | None = None
        if coins_val is not None and coins_val > 0 and cph_val is not None and cph_val > 0:
            dur = (coins_val / cph_val) * 3600.0
            if 10.0 <= dur <= 72.0 * 3600.0:
                duration_sec = round(dur, 1)

        entries.append(
            {
                "source": "battle_history",
                "date": date_str,
                "tier": tier,
                "tournament": tournament,
                "wave": wave,
                "total_coins_raw": coins_raw,
                "total_coins": coins_val,
                "coins_verified": coins_val is not None,
                "coins_per_hour": cph_val,
                "coins_per_hour_fmt": cph_raw or (run_rules.format_coins(cph_val) if cph_val else None),
                "cells_raw": cells_raw,
                "cells": cells_val,
                "duration_sec": duration_sec,
                "duration_exact": duration_sec is not None,
                "profile": "Tournament" if tournament else "",
            }
        )
    return entries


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


def detect_event_mission_claims(
    lines: list[tuple[int, int, str]],
    frame_shape: tuple[int, ...],
) -> dict[str, Any]:
    """Read an Event screen Missions tab from full-frame OCR lines `(y, x, text)`.

    Returns the `CLAIM n` button rects (top to bottom), the medal counter, and where the
    list is: `at_top` (relic track / Event Boost card visible, so no missions hidden above),
    `completed_seen` (claimed-out cards sort last, so nothing below needs reading) and
    `end_seen` ("New missions in ..." footer). Claims within `_REF_EVT_BUY_GUARD_PX` of any
    price / Event Boost text are dropped; mission descriptions such as "Buy 80 cards" are not
    purchase controls and do not block a claim.
    """
    fh, fw = frame_shape[:2]
    sx, sy = fw / float(detectors.REF_W), fh / float(detectors.REF_H)
    list_lo, list_hi = int(round(_REF_EVT_LIST_Y[0] * sy)), int(round(_REF_EVT_LIST_Y[1] * sy))
    lx_lo, lx_hi = int(round(_REF_EVT_CLAIM_LX[0] * sx)), int(round(_REF_EVT_CLAIM_LX[1] * sx))
    guard = int(round(_REF_EVT_BUY_GUARD_PX * sy))
    mx, my, mw, mh = _REF_EVT_MEDALS_BOX
    m_x0, m_y0, m_y1 = int(round(mx * sx)), int(round(my * sy)), int(round((my + mh) * sy))

    medals: int | None = None
    purchase_ys: list[int] = []
    raw_claims: list[tuple[int, int, str]] = []
    stage_seen = completed_seen = end_seen = at_top = False
    for ly, lx, text in lines:
        up = " ".join((text or "").upper().split())
        if not up:
            continue
        if m_y0 <= ly <= m_y1 and lx >= m_x0:
            m_med = re.search(r"(\d[\d,]*)\s*$", up)
            if m_med:
                medals = int(m_med.group(1).replace(",", ""))
        if _EVT_PURCHASE_RE.search(up):
            purchase_ys.append(ly)
        if "RELICS" in up:
            at_top = True
        if not (list_lo <= ly <= list_hi):
            continue
        if up == "COMPLETED":
            completed_seen = True
        elif up.startswith("NEW MISSIONS IN"):
            end_seen = True
        elif _EVT_STAGE_RE.match(up):
            stage_seen = True
        elif (
            _EVT_CLAIM_RE.match(up)
            and lx_lo <= lx <= lx_hi
            and "$" not in up
            and "GEM" not in up
            and not _has_dangerous_overlay_text(up)
        ):
            raw_claims.append((ly, lx, up))

    claims: list[tuple[int, int, int, int]] = []
    claim_labels: list[tuple[int, int, str]] = []  # the OCR line (y, x, text) each claim rect came from
    rw, rh = int(round(360 * sx)), int(round(60 * sy))
    cx = int(round(540 * sx))
    for ly, lx, up in sorted(raw_claims):
        if any(abs(ly - py) < guard for py in purchase_ys):
            continue
        cy = ly + int(round(25 * sy))
        claims.append((cx - rw // 2, cy - rh // 2, rw, rh))
        claim_labels.append((ly, lx, up))

    # Mission description lines: safe places to start a scroll drag (a drag that starts on a
    # progress bar does not scroll the list), and a page signature for stall detection.
    desc: list[tuple[int, str]] = []
    for ly, lx, text in lines:
        up = " ".join((text or "").upper().split())
        if not (list_lo <= ly <= list_hi) or lx > 120 * sx or len(up) < 8 or "/" in up:
            continue
        if up == "COMPLETED" or up.startswith(("CLAIM", "NEW MISSIONS")) or not re.search(r"[A-Z]{3}", up):
            continue
        if any(abs(ly - py) < guard for py in purchase_ys):
            continue
        desc.append((ly, up))
    desc.sort()

    return {
        "claims": claims,
        "claim_labels": claim_labels,
        "desc": desc,
        "medals": medals,
        "on_missions": stage_seen or completed_seen or bool(raw_claims),
        "at_top": at_top,
        "completed_seen": completed_seen,
        "end_seen": end_seen,
    }


# Event CLAIM button, calibrated on a live 1080x2560 capture: a dark fill (19,6,6) striped with ~(35,7,25) rows,
# 728x42 at (166,1955) under a label read at (395,1944), inside a white-cored magenta border ~24px out.
# Mission cards (83,32,33) and the page (45,21,24) are outside the fill's colour range; progress bars share the
# fill colour but are under 560px wide.
_EVT_BTN_FILL_MAX_BGR = (45, 12, 30)
_EVT_BTN_W = (600, 820)
_EVT_BTN_H = (30, 60)
_EVT_BTN_BORDER_PX = 24
_EVT_BTN_MIN_SOLIDITY = 0.85  # live: 0.97 of the bounding box is fill
# Magenta border glow (live ~(169,39,113) / HSV ~(140,195,130+)) in the bands above and below the fill:
# live, every fill column has glow in both bands; progress bars have none.
_EVT_BTN_GLOW_HSV = ((125, 120, 90), (160, 255, 255))
_EVT_BTN_MIN_GLOW_COLS = 0.6


def detect_event_claim_button(
    frame: np.ndarray, label_box: tuple[int, int, int, int], lane: tuple[int, int, int, int]
) -> tuple[tuple[int, int, int, int], tuple[int, int, int, int]] | None:
    """The real CLAIM button under a CLAIM label: (button with border, fill), or None when there is no
    button-sized, solid, magenta-bordered fill region under the label or more than one region meets the label."""
    fh, fw = frame.shape[:2]
    sx, sy = fw / float(detectors.REF_W), fh / float(detectors.REF_H)
    y0 = max(0, lane[1] - int(round(100 * sy)))
    y1 = min(fh, lane[1] + lane[3] + int(round(100 * sy)))
    mask = cv2.inRange(frame[y0:y1], (0, 0, 0), _EVT_BTN_FILL_MAX_BGR)
    # Bridge the label glyphs that cut the fill into pieces
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (max(3, int(round(31 * sx))), max(3, int(round(9 * sy)))))
    closed = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel)
    n, _labels, stats, _ = cv2.connectedComponentsWithStats(closed, connectivity=4)
    lx, ly, lw, lh = label_box
    hits = []
    for i in range(1, n):
        x, y, w, h, area = (int(v) for v in stats[i])
        y += y0
        if x < lx + lw and lx < x + w and y < ly + lh and ly < y + h:
            hits.append((x, y, w, h, area))
    if len(hits) != 1:
        return None
    x, y, w, h, area = hits[0]
    if not (_EVT_BTN_W[0] * sx <= w <= _EVT_BTN_W[1] * sx and _EVT_BTN_H[0] * sy <= h <= _EVT_BTN_H[1] * sy):
        return None
    if area < _EVT_BTN_MIN_SOLIDITY * w * h:
        return None  # not a filled rectangle
    px, py = int(round(_EVT_BTN_BORDER_PX * sx)), int(round(_EVT_BTN_BORDER_PX * sy))
    glow = cv2.inRange(cv2.cvtColor(frame[max(0, y - py) : y + h + py, x : x + w], cv2.COLOR_BGR2HSV), *_EVT_BTN_GLOW_HSV)
    top = y - max(0, y - py)
    for band in (glow[:top], glow[top + h :]):
        if band.size == 0 or np.count_nonzero(band.any(axis=0)) < _EVT_BTN_MIN_GLOW_COLS * w:
            return None  # no magenta border above and below
    bx0, by0 = max(0, x - px), max(0, y - py)
    bx1, by1 = min(fw, x + w + px), min(fh, y + h + py)
    return (bx0, by0, bx1 - bx0, by1 - by0), (x, y, w, h)


def detect_guild_claimables(
    frame: np.ndarray,
    lines: list[tuple[int, int, str]],
) -> dict[str, Any]:
    """Identify unlocked, unclaimed weekly Guild contribution chests (100/250/500/750).

    Maps each threshold to its verified horizontal chest slot (immune to merged OCR lines)
    and strictly excludes the Guild `Leave` button and `Store` tab.
    """
    h, w = frame.shape[:2]
    sx, sy = w / float(detectors.REF_W), h / float(detectors.REF_H)

    total_contribution: int | None = None
    for _y, _x, text in lines:
        m = _CONTRIB_RE.search(text)
        if m:
            total_contribution = int(m.group(1).replace(",", ""))
            break

    forbidden_leave = detectors.scale_rect(REF_FORBIDDEN_GUILD_LEAVE, frame.shape)
    forbidden_store = detectors.scale_rect(REF_FORBIDDEN_GUILD_STORE, frame.shape)
    chest_claims: list[tuple[int, tuple[int, int, int, int]]] = []
    if total_contribution is not None and total_contribution >= 100:
        num_y_lo, num_y_hi = int(round(710 * sy)), int(round(820 * sy))
        chest_w = int(round(105 * sx))
        chest_h = int(round(98 * sy))
        seen_thresholds: set[int] = set()
        for ly, lx, text in lines:
            if not (num_y_lo <= ly <= num_y_hi):
                continue
            matches = list(re.finditer(r"\b(100|250|500|750)\b", text))
            for m in matches:
                thr = int(m.group(1))
                if thr > total_contribution or thr in seen_thresholds:
                    continue
                seen_thresholds.add(thr)
                # Every matched threshold (100/250/500/750) has a verified horizontal slot
                cx = int(round(_GUILD_CHEST_X_BY_THRESHOLD[thr] * sx))
                cx = max(chest_w // 2, min(w - chest_w // 2, cx))
                cy = max(int(round(650 * sy)), ly - int(round(49 * sy)))
                rect = (cx - chest_w // 2, cy - chest_h // 2, chest_w, chest_h)
                center = (rect[0] + rect[2] // 2, rect[1] + rect[3] // 2)
                if _pt_in_rect(center, forbidden_leave) or _pt_in_rect(center, forbidden_store):
                    continue
                crop = frame[rect[1] : rect[1] + rect[3], rect[0] : rect[0] + rect[2]]
                if _green_checkmark_ratio(crop) >= 0.035:
                    continue
                chest_claims.append((thr, rect))

    return {
        "total_contribution": total_contribution,
        "chest_claims": chest_claims,
    }


class BattleHistoryStore:
    """Thread-safe atomic JSON store for authoritative in-game Battle History runs."""

    def __init__(self, path: Path = DEFAULT_HISTORY_PATH) -> None:
        self._path = path
        self._lock = threading.RLock()

    @staticmethod
    def _empty() -> dict[str, Any]:
        return {"version": 1, "synced_at": None, "runs": []}

    def _read_unlocked(self) -> dict[str, Any]:
        if not self._path.is_file():
            return self._empty()
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except Exception:
            return self._empty()
        if not isinstance(raw, dict):
            return self._empty()
        runs = raw.get("runs")
        return {
            "version": 1,
            "synced_at": raw.get("synced_at"),
            "runs": list(runs) if isinstance(runs, list) else [],
        }

    def _write_unlocked(self, data: dict[str, Any]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(data, indent=2, sort_keys=False)
        fd, tmp = tempfile.mkstemp(prefix=".history_", suffix=".tmp", dir=str(self._path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            os.replace(tmp, self._path)
        except BaseException:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._read_unlocked())

    def merge_runs(self, new_runs: list[dict[str, Any]], *, synced_at: float | None = None) -> dict[str, int]:
        """Merge newly scraped Battle History entries, preserving newest-first order."""
        with self._lock:
            data = self._read_unlocked()
            existing: list[dict[str, Any]] = data["runs"]
            by_key: dict[tuple[Any, ...], dict[str, Any]] = {
                history_entry_key(r): dict(r) for r in existing
            }
            ordered_keys: list[tuple[Any, ...]] = []
            added = 0
            updated = 0

            for item in new_runs:
                if not isinstance(item, dict):
                    continue
                if item.get("total_coins") is None and item.get("coins_per_hour") is None:
                    continue
                k = history_entry_key(item)
                if k not in by_key:
                    added += 1
                    by_key[k] = dict(item)
                else:
                    merged = dict(by_key[k])
                    changed = False
                    for fld, val in item.items():
                        if val is not None and merged.get(fld) != val:
                            merged[fld] = val
                            changed = True
                    if changed:
                        updated += 1
                    by_key[k] = merged
                if k not in ordered_keys:
                    ordered_keys.append(k)

            for r in existing:
                k = history_entry_key(r)
                if k not in ordered_keys:
                    ordered_keys.append(k)

            merged_list = [by_key[k] for k in ordered_keys]
            merged_list.sort(key=lambda r: _date_sort_key(r.get("date")), reverse=True)
            data["runs"] = merged_list[:100]
            data["synced_at"] = round(synced_at if synced_at is not None else time.time(), 3)
            self._write_unlocked(data)
            return {"added": added, "updated": updated, "total": len(data["runs"])}


class BattleMenuRoutine:
    """Single-step-per-tick controller for safe in-battle Side Menu routines."""

    def __init__(
        self,
        *,
        grab_verified_frame: Callable[[], tuple[np.ndarray, int | None]],
        check_foreground: Callable[[int | None], tuple[bool, str]],
        tap: Callable[..., dict[str, Any] | None],
        swipe: Callable[..., dict[str, Any] | None],
        log: Callable[..., Any],
        history_store: BattleHistoryStore,
        account_store: loadouts.AccountStore,
        notify: Callable[[str], None] | None = None,
        stop_event: threading.Event | None = None,
        step_delay_sec: float = _STEP_DELAY_SEC,
        lines_fn: Callable[[list[np.ndarray]], list[list[tuple[int, int, str]]]] | None = None,
        button_ocr_fn: Callable[[list[np.ndarray]], list[str]] | None = None,
        parse_modules_fn: Callable[[np.ndarray], dict[str, Any]] | None = None,
        parse_detail_fn: Callable[[np.ndarray], dict[str, Any] | None] | None = None,
        detect_mod_inv_fn: Callable[[np.ndarray], dict[str, Any]] | None = None,
    ) -> None:
        self._grab = grab_verified_frame
        self._check_fg = check_foreground
        self._tap = tap
        self._swipe = swipe
        self._log = log
        self._history_store = history_store
        self._account_store = account_store
        self._notify = notify
        self._stop_event = stop_event or threading.Event()
        self._step_delay_sec = step_delay_sec
        self._lines_fn = lines_fn
        self._button_ocr_fn = button_ocr_fn
        self._parse_modules_fn = parse_modules_fn
        self._parse_detail_fn = parse_detail_fn
        self._detect_mod_inv_fn = detect_mod_inv_fn

        self._lock = threading.RLock()
        self.active: bool = False
        self.task: str | None = None
        self.entry: str = "battle"
        self.phase: str = "idle"
        self.detail: str = ""
        self.error: str | None = None
        self.last_result: dict[str, Any] | None = None
        self.last_completed_at: dict[str, float] = {}
        self._next_step_at: float = 0.0
        self._failures: int = 0
        self._return_attempts: int = 0
        self._page: int = 0
        self._claims_done: int = 0
        self._claim_attempts: int = 0
        self._pending_claim: dict[str, Any] | None = None
        self._accumulated_runs: list[dict[str, Any]] = []
        self._seen_keys: set[tuple[Any, ...]] = set()
        self._seen_items: set[str] = set()
        self._waiting_dismiss: bool = False
        self._cancelling: bool = False
        self._abort_reason_after_return: str | None = None
        self._reset_module_cursor()
        self._reset_event_cursor()

    def _reset_event_cursor(self) -> None:
        self._evt_substate: str = "top"
        self._evt_top_swipes: int = 0
        self._evt_tab_taps: int = 0
        self._evt_last_sig: tuple[str, ...] | None = None
        self._evt_prev_medals: int | None = None
        self._evt_settle_waits: int = 0

    def _reset_module_cursor(self) -> None:
        self._mod_substate: str = "init"
        self._mod_preset: str | None = None
        self._mod_slots: dict[str, dict[str, Any]] = {}
        self._mod_slot_idx: int = 0
        self._mod_current_slot: str | None = None
        self._mod_current_base: dict[str, Any] = {}
        self._mod_inv_page: int = 0
        self._mod_inv_top_swipes: int = 0
        self._mod_inv_queue: list[dict[str, Any]] = []
        self._mod_inv_taps: int = 0
        self._mod_inv_has_lower: bool = False
        self._mod_inv_prev_roi: np.ndarray | None = None
        self._mod_seen_sigs: list[tuple[str, np.ndarray]] = []
        self._mod_current_tile: dict[str, Any] | None = None

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "active": self.active,
                "task": self.task,
                "phase": self.phase,
                "detail": self.detail,
                "error": self.error,
                "last_result": copy.deepcopy(self.last_result),
                "last_completed_at": dict(self.last_completed_at),
            }

    def start(self, task: str, *, battle_live: bool, trigger: str = "manual", entry: str = "battle") -> dict[str, Any]:
        """`entry="battle"`: open via the live battle side menu. `entry="home"`: open via the Home rail."""
        if task not in VALID_TASKS:
            raise ValueError(f"task must be one of {VALID_TASKS}")
        if entry == "home":
            if task not in HOME_ENTRY_TASKS:
                raise ValueError(f"{_TASK_LABELS[task]} has no Home entry")
        elif entry != "battle":
            raise ValueError("entry must be 'battle' or 'home'")
        elif not battle_live:
            raise RuntimeError("Battle Menu routines require a live battle on screen")
        with self._lock:
            if self.active:
                raise RuntimeError(f"Battle Menu routine already running ({self.task})")
            self.active = True
            self.task = task
            self.entry = entry
            if entry == "home":
                self.phase = "open_home_target"
                self.detail = f"Opening {_TASK_LABELS[task]} from Home"
            else:
                self.phase = "open_menu"
                self.detail = f"Opening Battle Menu for {_TASK_LABELS[task]}"
            self.error = None
            self._next_step_at = 0.0
            self._failures = 0
            self._return_attempts = 0
            self._page = 0
            self._claims_done = 0
            self._claim_attempts = 0
            self._pending_claim = None
            self._accumulated_runs = []
            self._seen_keys = set()
            self._seen_items = set()
            self._waiting_dismiss = False
            self._cancelling = False
            self._abort_reason_after_return = None
            self._reset_module_cursor()
            self._reset_event_cursor()
            where = ", from Home" if entry == "home" else ""
            self._log(
                f"Battle Menu routine started: {_TASK_LABELS[task]} ({trigger}{where})",
                event="battle_menu_started",
                task=task,
                trigger=trigger,
                entry=entry,
            )
            return self.status()

    def cancel(self, *, hard: bool = False) -> dict[str, Any]:
        """Cancel the routine. When `hard=False` and an overlay is open, drains via verified return-to-game first."""
        with self._lock:
            was = self.active
            task = self.task
            if not was:
                return self.status()
            if (
                not hard
                and self.phase in ("work", "return_to_game", "close_menu", "verify_home_target")
                and not self._stop_event.is_set()
            ):
                self._cancelling = True
                self._waiting_dismiss = False
                self._pending_claim = None
                self._return_attempts = 0
                if not (
                    self.task == "modules"
                    and self.phase == "work"
                    and self._mod_substate in ("read_slot_detail", "verify_slot_closed", "read_inv_detail", "verify_inv_closed")
                ):
                    self.phase = "return_to_game"
                self.detail = "Cancelling — returning cleanly to battle"
                self._next_step_at = 0.0
                self._log(f"Battle Menu routine cancelling ({task})", event="battle_menu_cancelled", task=task)
                return self.status()
            self.active = False
            self.task = None
            self.phase = "idle"
            self.detail = ""
            self.error = None
            self._cancelling = False
            self._abort_reason_after_return = None
            self._log(f"Battle Menu routine cancelled ({task})", event="battle_menu_cancelled", task=task)
            return self.status()

    def _read_lines(self, img: np.ndarray, *, scale: float = 1.0) -> list[tuple[int, int, str]]:
        if self._lines_fn is not None:
            batches = self._lines_fn([img])
            return batches[0] if batches else []
        batches = ocr.read_lines([img], scale=scale, timeout=2.5)
        return batches[0] if batches else []

    def _read_header(self, frame: np.ndarray) -> str:
        hx, hy, hw, hh = detectors.scale_rect(REF_OVERLAY_HEADER, frame.shape)
        crop = frame[hy : hy + hh, hx : hx + hw]
        if self._lines_fn is not None:
            lines = self._read_lines(crop, scale=1.5)
            return " ".join(t for _, _, t in lines).upper()
        texts = ocr.read_texts([crop], scale=1.5, timeout=2.0)
        return (texts[0] if texts else "").upper()

    def _read_return_bar(self, frame: np.ndarray) -> str:
        rx, ry, rw, rh = detectors.scale_rect(REF_RETURN_BAR, frame.shape)
        crop = frame[ry : ry + rh, rx : rx + rw]
        if self._lines_fn is not None:
            lines = self._read_lines(crop, scale=1.5)
            return " ".join(t for _, _, t in lines).upper()
        texts = ocr.read_texts([crop], scale=1.5, timeout=2.0)
        return (texts[0] if texts else "").upper()

    def _verified_grab_and_fg(self) -> tuple[np.ndarray, int | None] | None:
        if self._stop_event.is_set():
            self.cancel(hard=True)
            return None
        try:
            fresh, disp = self._grab()
        except Exception as exc:
            self._failures += 1
            if self._failures >= _MAX_FAILURES:
                self._abort(f"capture failed: {exc}")
            return None
        ok, why = self._check_fg(disp)
        if not ok:
            self._abort(f"foreground blocked: {why}")
            return None
        return fresh, disp

    def _abort(self, reason: str) -> bool:
        task = self.task
        self.active = False
        self.phase = "aborted"
        self.detail = reason
        self.error = reason
        self._cancelling = False
        self._abort_reason_after_return = None
        self._pending_claim = None
        self._log(f"Battle Menu routine aborted ({task}): {reason}", event="battle_menu_aborted", task=task, reason=reason)
        if callable(self._notify):
            try:
                self._notify(f"Battle Menu routine paused ({task}): {reason}")
            except Exception:
                pass
        return False

    def _abort_via_return(self, reason: str) -> bool:
        """Attempt bounded verified return-to-game before finalizing an abort, so overlays don't strand harvesting."""
        self._abort_reason_after_return = reason
        self._waiting_dismiss = False
        self._pending_claim = None
        self._return_attempts = 0
        self.phase = "return_to_game"
        self.detail = f"Returning to battle ({reason})"
        return True

    def _finish(self, result: dict[str, Any], summary: str) -> bool:
        task = self.task or "unknown"
        if self._cancelling:
            self.active = False
            self.task = None
            self.phase = "idle"
            self.detail = ""
            self.error = None
            self._cancelling = False
            return False
        if self._abort_reason_after_return:
            return self._abort(self._abort_reason_after_return)
        self.active = False
        self.phase = "done"
        self.detail = summary
        self.error = None
        self.last_result = {"task": task, "summary": summary, **result}
        self.last_completed_at[task] = round(time.time(), 3)
        self._log(
            f"Battle Menu routine complete: {summary}",
            event="battle_menu_completed",
            task=task,
            entry=self.entry,
            **result,
        )
        return False

    def _safe_tap(
        self,
        pt: tuple[int, int],
        frame: np.ndarray,
        *,
        reason: str,
        input_display: int | None,
        allow_close_toggle: bool = False,
        guild_guard: bool = False,
        allow_guild_750_chest: bool = False,
        target: screens.Target | None = None,
    ) -> dict[str, Any] | None:
        """Single point-level safety fence enforced on EVERY Battle Menu routine tap.

        Home-entry taps are menu taps (CLAUDE.md rule 3): they also need `target`, validated on this frame.
        """
        menu_state = detectors.side_menu_state(frame)
        forbidden: list[tuple[int, int, int, int]] = []
        # Keep EXIT BATTLE & STORE fences unconditional; exempt only header-verified Guild 750 chest
        if not (allow_guild_750_chest and guild_guard and menu_state == "obscured"):
            forbidden.append(REF_FORBIDDEN_EXIT)
        if not allow_close_toggle:
            forbidden.append(REF_FORBIDDEN_STORE)
        if guild_guard:
            forbidden.extend((REF_FORBIDDEN_GUILD_LEAVE, REF_FORBIDDEN_GUILD_STORE))
        for raw_rect in forbidden:
            if _pt_in_rect(pt, detectors.scale_rect(raw_rect, frame.shape)):
                if menu_state == "obscured" and not reason.startswith("battle_menu:return_"):
                    self._abort_via_return(f"refused tap inside forbidden zone ({reason})")
                else:
                    self._abort(f"refused tap inside forbidden zone ({reason})")
                return None
        if self.entry == "home":
            why = self._home_tap_refusal(pt, frame, target)
            if why is not None:
                msg = f"refused Home tap ({reason}): {why}"
                if reason.startswith(("battle_menu:return_", "battle_menu:home_open_")):
                    self._abort(msg)  # nothing to leave, or leaving is the refused tap
                else:
                    self._abort_via_return(msg)
                return None
            # Jitter capped to the room inside the verified target (target is set: the gate passed)
            fit = _home_tap_fit(target.rect) if target is not None else None
            return self._tap(pt, frame, reason=reason, input_display=input_display, jitter_px=fit[1] if fit else 0)
        return self._tap(pt, frame, reason=reason, input_display=input_display)

    def _home_tap_refusal(self, pt: tuple[int, int], frame: np.ndarray, target: screens.Target | None) -> str | None:
        """Rule 3 menu-tap gate for a Home-entry tap: why it is refused on this frame, or None."""
        if target is None:
            return "no validated target"
        fit = _home_tap_fit(target.rect)
        x, y, w, h = target.rect
        if fit is None or not (
            x + fit[0] <= pt[0] <= x + w - 1 - fit[0] and y + fit[0] <= pt[1] <= y + h - 1 - fit[0]
        ):
            return "tap point inside the inset margin"
        if target.name.startswith("rail_") or target.name == "home_missions":
            # Home identified and the entry label re-read on this frame by the open step
            return None if screens.validate_target("home", target, frame.shape) else f"target {target.name} not allowed on home"
        # Inside an overlay: name the actual screen on this frame, then validate the target against it
        overlay = _HOME_RAIL_ENTRY[self.task or ""][0]
        actual = screens.identify_rail_overlay(self._read_header(frame), self._read_return_bar(frame))
        if actual is None:
            return "screen not identified as an Event, Guild or Daily Missions overlay"
        if target.name != "return" and actual != overlay:
            return f"screen is the {actual.title()} overlay, not {overlay.title()}"
        if not screens.validate_target(actual, target, frame.shape):
            return f"target {target.name} not allowed on the {actual.title()} overlay"
        return None

    def _tap_point(self, rect: tuple[int, int, int, int], battle_inset: int) -> tuple[int, int] | None:
        """Battle taps sample as before; Home-entry taps keep the inset plus drift (and capped jitter) or get no point."""
        if self.entry == "home":
            fit = _home_tap_fit(rect)
            return None if fit is None else detectors.sample_strict_interior_point(rect, margin_px=fit[0])
        return detectors.sample_interior_point(rect, inset_px=battle_inset)

    def _frame_has_forbidden_overlay(self, frame: np.ndarray) -> str | None:
        """Check header & return bar for promo/purchase/game-stats/forbidden text (Rule 2)."""
        hdr = self._read_header(frame)
        if _has_dangerous_overlay_text(hdr) or screens.is_forbidden_label(hdr):
            return f"forbidden or purchase overlay detected ({hdr[:48]})"
        bar = self._read_return_bar(frame)
        if _has_dangerous_overlay_text(bar) or screens.is_forbidden_label(bar):
            return f"forbidden or purchase prompt in bottom bar ({bar[:48]})"
        return None

    def _tap_verified_return_to_game(self, frame: np.ndarray, disp: int | None, *, reason: str) -> bool:
        """Tap the bottom return bar ONLY after fresh OCR confirms `RETURN TO GAME` and zero danger text."""
        if detectors.side_menu_state(frame) in ("closed", "open"):
            return False
        danger = self._frame_has_forbidden_overlay(frame)
        if danger:
            self._abort(danger)
            return False
        bar_text = self._read_return_bar(frame)
        if "RETURN TO GAME" not in bar_text and "RETURN" not in bar_text:
            self._abort(f"return bar not verified (saw '{bar_text[:40]}') — refusing blind tap")
            return False
        scaled = detectors.scale_rect(REF_RETURN_BAR, frame.shape)
        pt = self._tap_point(scaled, 16)
        if pt is None:
            self._abort("return bar too small for an inset tap")
            return False
        target = screens.Target("return", scaled, bar_text, ("home",))
        return self._safe_tap(pt, frame, reason=reason, input_display=disp, target=target) is not None

    def _tap_verified_reward_dismiss(self, frame: np.ndarray, disp: int | None, *, reason: str) -> bool:
        """Dismiss a reward modal ONLY when battle HUD is obscured and zero promo/spend/stats text is shown."""
        if detectors.side_menu_state(frame) in ("closed", "open"):
            return False
        danger = self._frame_has_forbidden_overlay(frame)
        if danger:
            self._abort(danger)
            return False
        # Require either verified RETURN TO GAME bar or explicit reward-popup text (never blind on unknown modal)
        bar_text = self._read_return_bar(frame)
        hdr = self._read_header(frame)
        safe_context = (
            "RETURN TO GAME" in bar_text
            or "CONTINUE" in bar_text
            or "DAILY" in hdr
            or "MISSION" in hdr
            or "GUILD" in hdr
            or "REWARD" in hdr
            or "CLAIMED" in hdr
        )
        if not safe_context:
            self._abort("unidentified overlay during reward dismiss — refusing blind tap")
            return False
        pt = detectors.scale_point(REF_REWARD_DISMISS_PT, frame.shape)
        return (
            self._safe_tap(
                (int(round(pt[0])), int(round(pt[1]))),
                frame,
                reason=reason,
                input_display=disp,
                guild_guard=(self.task == "guild_rewards"),
            )
            is not None
        )

    def step(self, frame: np.ndarray, now: float) -> bool:
        """Execute at most one verified step. Returns True while owning the loop."""
        with self._lock:
            if not self.active or self.task is None:
                return False
            if now < self._next_step_at:
                return True

            if self.phase == "open_menu":
                grabbed = self._verified_grab_and_fg()
                if grabbed is None:
                    return self.active
                fresh, disp = grabbed
                mstate = detectors.side_menu_state(fresh)
                if mstate == "open":
                    self.phase = "open_target"
                    self.detail = f"Opening {_TASK_LABELS[self.task]}"
                    self._failures = 0
                    self._next_step_at = now + 0.3
                    return True
                if mstate == "closed":
                    rect = detectors.scale_rect(detectors.REF_SIDE_MENU_TOGGLE, fresh.shape)
                    pt = detectors.sample_interior_point(rect, inset_px=12)
                    res = self._safe_tap(pt, fresh, reason="battle_menu:open", input_display=disp, allow_close_toggle=True)
                    if res is not None:
                        self.phase = "open_target"
                        self.detail = f"Opening {_TASK_LABELS[self.task]}"
                        self._failures = 0
                        self._next_step_at = now + self._step_delay_sec
                    return self.active
                self._failures += 1
                if self._failures >= _MAX_FAILURES:
                    return self._abort("battle side menu toggle not visible")
                self._next_step_at = now + self._step_delay_sec
                return True

            if self.phase == "open_target":
                grabbed = self._verified_grab_and_fg()
                if grabbed is None:
                    return self.active
                fresh, disp = grabbed
                mstate = detectors.side_menu_state(fresh)
                if mstate == "closed":
                    self.phase = "open_menu"
                    self._next_step_at = now + 0.4
                    return True
                if mstate != "open":
                    # Never treat an unexpected obscured screen (run ended / promo popup) as our target overlay
                    return self._abort("battle HUD obscured before target icon was tapped")
                scaled_icon = detectors.scale_rect(_TASK_ICON_RECTS[self.task], fresh.shape)
                pt = detectors.sample_interior_point(scaled_icon, inset_px=12)
                res = self._safe_tap(pt, fresh, reason=f"battle_menu:open_{self.task}", input_display=disp)
                if res is not None:
                    self.phase = "work"
                    self.detail = f"Reading {_TASK_LABELS[self.task]}"
                    self._failures = 0
                    self._next_step_at = now + self._step_delay_sec
                return self.active

            if self.phase == "open_home_target":
                return self._step_open_home_target(now)

            if self.phase == "verify_home_target":
                return self._step_verify_home_target(now)

            if self.phase == "work":
                return self._step_work(now)

            if self.phase == "return_to_game":
                grabbed = self._verified_grab_and_fg()
                if grabbed is None:
                    return self.active
                fresh, disp = grabbed
                mstate = detectors.side_menu_state(fresh)
                if self.entry == "home":
                    # Success only on a confirmed Home; a battle HUD here was not this routine's doing
                    if mstate in ("closed", "open"):
                        return self._abort("battle HUD on screen before Home was confirmed")
                    if screens.identify(fresh).name == "home":
                        return self._complete_current_task()
                    if not screens.is_return_bar_label(self._read_return_bar(fresh)):
                        # Mid-transition or an unexpected screen: wait, never tap blind
                        self._return_attempts += 1
                        if self._return_attempts > _MAX_RETURN_ATTEMPTS:
                            return self._abort("Home not confirmed after leaving the overlay")
                        self._next_step_at = now + self._step_delay_sec
                        return True
                if mstate == "closed":
                    return self._complete_current_task()
                if mstate == "open":
                    self.phase = "close_menu"
                    self._failures = 0
                    self._next_step_at = now + 0.3
                    return True
                self._return_attempts += 1
                if self._return_attempts > _MAX_RETURN_ATTEMPTS:
                    return self._abort("could not return to battle from overlay")
                ok = self._tap_verified_return_to_game(fresh, disp, reason=f"battle_menu:return_{self.task}")
                if not self.active:
                    return False
                if ok:
                    self._next_step_at = now + self._step_delay_sec
                return True

            if self.phase == "close_menu":
                grabbed = self._verified_grab_and_fg()
                if grabbed is None:
                    return self.active
                fresh, disp = grabbed
                mstate = detectors.side_menu_state(fresh)
                if mstate == "closed":
                    return self._complete_current_task()
                if mstate == "open":
                    self._failures += 1
                    if self._failures > _MAX_FAILURES:
                        return self._abort("could not close Battle Menu after repeated taps")
                    rect = detectors.scale_rect(REF_MENU_CLOSE, fresh.shape)
                    pt = detectors.sample_interior_point(rect, inset_px=12)
                    self._safe_tap(pt, fresh, reason="battle_menu:close", input_display=disp, allow_close_toggle=True)
                    self._next_step_at = now + 0.8
                    return self.active
                # Unexpected overlay popped back -> bounded verified return
                self.phase = "return_to_game"
                self._next_step_at = now + 0.5
                return True

            return False

    def _read_rail_lines(self, frame: np.ndarray) -> list[tuple[int, int, str]]:
        """OCR the Home left rail; lines come back in frame coordinates."""
        rx, ry, rw, rh = detectors.scale_rect(screens.REF_HOME_LEFT_RAIL, frame.shape)
        lines = self._read_lines(frame[ry : ry + rh, rx : rx + rw], scale=2.0)
        return [(y + ry, x + rx, t) for y, x, t in lines]

    def _read_missions_lines(self, frame: np.ndarray) -> list[tuple[int, int, str]]:
        """OCR the Home top-right MISSIONS button region; lines come back in frame coordinates."""
        rx, ry, rw, rh = detectors.scale_rect(screens.REF_HOME_MISSIONS_ROI, frame.shape)
        lines = self._read_lines(frame[ry : ry + rh, rx : rx + rw], scale=1.0)  # 2.0 misreads it as "Miss10Ns"
        return [(y + ry, x + rx, t) for y, x, t in lines]

    def _step_open_home_target(self, now: float) -> bool:
        """Menu tap: fresh ADB frame, game in front, identified Home, rail label re-read on that frame, 16px inset."""
        grabbed = self._verified_grab_and_fg()
        if grabbed is None:
            return self.active
        fresh, disp = grabbed
        task = self.task or ""
        rail_entry, _token = _HOME_RAIL_ENTRY[task]
        scr = screens.identify(fresh)
        target = pt = None
        why = f"screen is {scr.name}"
        if scr.name == "home" and rail_entry == "daily":
            target = screens.home_missions_target(self._read_missions_lines(fresh), fresh.shape)
            why = "MISSIONS button label not found unambiguously"
        elif scr.name == "home":
            target = screens.home_rail_target(
                self._read_rail_lines(fresh), rail_entry, fresh.shape, scr.facts.get("trophy_rect")
            )
            why = f"{rail_entry.title()} label not found unambiguously below the Tournament entry"
        if target is not None and screens.validate_target("home", target, fresh.shape):
            pt = self._tap_point(target.rect, target.inset_px)
            why = "rail label too small for an inset tap"
        if pt is not None:
            res = self._safe_tap(pt, fresh, reason=f"battle_menu:home_open_{task}", input_display=disp, target=target)
            if not self.active:
                return False
            if res is not None:
                self.phase = "verify_home_target"
                self.detail = f"Opening {_TASK_LABELS[task]} from Home"
                self._failures = 0
                self._next_step_at = now + self._step_delay_sec
                return True
            why = "tap refused"
        # No tap made: count it against the retry limit and wait before trying again
        self._failures += 1
        if self._failures >= _MAX_FAILURES:
            return self._abort(f"{_TASK_LABELS[task]} not opened from Home ({why})")
        self._next_step_at = now + self._step_delay_sec
        return True

    def _step_verify_home_target(self, now: float) -> bool:
        """Post-condition of the rail tap: the opened screen's header names the expected screen."""
        grabbed = self._verified_grab_and_fg()
        if grabbed is None:
            return self.active
        fresh, _disp = grabbed
        task = self.task or ""
        rail_entry, token = _HOME_RAIL_ENTRY[task]
        hdr = self._read_header(fresh)
        bar = self._read_return_bar(fresh)
        if screens.identify_rail_overlay(hdr, bar) == rail_entry:
            self.phase = "work"
            self.detail = f"Reading {_TASK_LABELS[task]}"
            self._failures = 0
            return True
        if screens.is_return_bar_label(bar):
            # A finished overlay with the wrong header: leave it by the verified bar, claim nothing
            return self._abort_via_return(f"expected {token} from the Home rail, saw '{hdr[:32]}'")
        # Still on Home or mid-transition: wait, and give up without a second blind tap
        self._failures += 1
        if self._failures >= _MAX_FAILURES:
            return self._abort(f"{_TASK_LABELS[task]} did not open from the Home rail (saw '{hdr[:32]}')")
        self._next_step_at = now + self._step_delay_sec
        return True

    def _complete_current_task(self) -> bool:
        if self._cancelling or self._abort_reason_after_return:
            return self._finish({}, "")
        task = self.task
        if task == "history":
            stats = self._history_store.merge_runs(self._accumulated_runs)
            return self._finish(
                stats,
                f"Battle History synced ({stats['added']} new, {stats['total']} total runs)",
            )
        if task == "cards":
            return self._finish(
                {"cards_seen": len(self._seen_items)},
                f"Cards scanned in battle ({len(self._seen_items)} cards)",
            )
        if task == "modules":
            return self._finish(
                {"modules_seen": len(self._seen_items)},
                f"Modules scanned in battle ({len(self._seen_items)} modules)",
            )
        if task == "daily_quests":
            return self._finish(
                {"claimed": self._claims_done},
                f"Daily Quests checked ({self._claims_done} claimed)",
            )
        if task == "guild_rewards":
            return self._finish(
                {"claimed": self._claims_done},
                f"Guild Rewards checked ({self._claims_done} claimed)",
            )
        if task == "event_missions":
            return self._finish(
                {"claimed": self._claims_done},
                f"Event Missions checked ({self._claims_done} claimed)",
            )
        return self._finish({}, "Routine finished")

    def _confirm_pending_claim(self, *, kind: str, still_present: bool) -> None:
        """Verify on the next frame that the tapped claim target disappeared before counting/logging."""
        pending = self._pending_claim
        if pending is None or pending.get("kind") != kind:
            return
        self._pending_claim = None
        if still_present:
            self._log(
                f"Claim target did not clear ({kind}) — not counted",
                event="battle_menu_claim_unverified",
                task=self.task,
                claim_kind=kind,
            )
            return
        self._claims_done += 1
        if kind == "daily_quest":
            self.detail = f"Claimed daily quest #{self._claims_done}"
            self._log("Daily Quest claimed", event="daily_quest_claimed", count=self._claims_done)
        elif kind == "daily_chest":
            ms = pending.get("key")
            self.detail = f"Claimed weekly chest ({ms})"
            self._log("Weekly Challenge chest claimed", event="daily_reward_claimed", milestone=ms, count=self._claims_done)
        elif kind == "event_mission":
            self.detail = f"Claimed event mission #{self._claims_done}"
            self._log(
                "Event Mission claimed",
                event="event_mission_claimed",
                medals=pending.get("medals_after"),
                count=self._claims_done,
            )
        elif kind == "guild_chest":
            thr = pending.get("key")
            self.detail = f"Claimed Guild chest ({thr})"
            self._log(
                f"Guild reward chest ({thr}) claimed",
                event="guild_reward_claimed",
                threshold=thr,
                total_contribution=pending.get("total_contribution"),
                count=self._claims_done,
            )

    def _step_work(self, now: float) -> bool:
        grabbed = self._verified_grab_and_fg()
        if grabbed is None:
            return self.active
        fresh, disp = grabbed
        task = self.task

        # Never run overlay work or dismiss taps if we are still on the live battle HUD
        mstate = detectors.side_menu_state(fresh)
        if mstate in ("closed", "open"):
            self._failures += 1
            if self._failures >= 2:
                return self._abort("overlay did not open (still on battle HUD)")
            self._next_step_at = now + self._step_delay_sec
            return True

        danger = self._frame_has_forbidden_overlay(fresh)
        if danger:
            return self._abort(danger)

        if task == "history":
            hdr = self._read_header(fresh)
            if "HISTORY" not in hdr:
                self._failures += 1
                if self._failures >= _MAX_FAILURES:
                    return self._abort_via_return(f"expected BATTLE HISTORY, saw '{hdr[:32]}'")
                self._next_step_at = now + self._step_delay_sec
                return True
            lines = self._read_lines(fresh, scale=1.0)
            parsed = parse_battle_history_page(lines, frame_height=fresh.shape[0])
            new_on_page = 0
            for item in parsed:
                k = history_entry_key(item)
                if k not in self._seen_keys:
                    self._seen_keys.add(k)
                    self._accumulated_runs.append(item)
                    new_on_page += 1
            self._page += 1
            self._failures = 0
            self.detail = f"Battle History page {self._page} ({len(self._accumulated_runs)} runs)"
            if self._page < _MAX_SCROLL_PAGES and new_on_page > 0:
                sx, sy = fresh.shape[1] / float(detectors.REF_W), fresh.shape[0] / float(detectors.REF_H)
                self._swipe(
                    (int(round(540 * sx)), int(round(1920 * sy))),
                    (int(round(540 * sx)), int(round(720 * sy))),
                    fresh,
                    duration_ms=550,
                    reason=f"battle_menu:scroll_history_{self._page}",
                    input_display=disp,
                )
                self._next_step_at = now + self._step_delay_sec
                return True
            self.phase = "return_to_game"
            self._next_step_at = now + 0.4
            return True

        if task == "cards":
            hdr = self._read_header(fresh)
            if "CARD" not in hdr and self._page == 0:
                self._failures += 1
                if self._failures >= _MAX_FAILURES:
                    return self._abort_via_return(f"expected CARDS, saw '{hdr[:32]}'")
                self._next_step_at = now + self._step_delay_sec
                return True
            obs = loadouts.parse_cards_page(fresh)
            cards_found = obs.get("cards") or []
            new_cards = 0
            for c in cards_found:
                slug = str(c.get("slug") or c.get("name") or "")
                if slug and slug not in self._seen_items:
                    self._seen_items.add(slug)
                    new_cards += 1
            if cards_found or obs.get("active_slots"):
                self._account_store.record_cards_scan(
                    obs.get("active_preset"),
                    cards_found,
                    active_slots=obs.get("active_slots"),
                )
            self._page += 1
            self._failures = 0
            self.detail = f"Cards page {self._page} ({len(self._seen_items)} seen)"
            if self._page < _MAX_SCROLL_PAGES and new_cards > 0:
                sx, sy = fresh.shape[1] / float(detectors.REF_W), fresh.shape[0] / float(detectors.REF_H)
                self._swipe(
                    (int(round(540 * sx)), int(round(2050 * sy))),
                    (int(round(540 * sx)), int(round(1150 * sy))),
                    fresh,
                    duration_ms=550,
                    reason=f"battle_menu:scroll_cards_{self._page}",
                    input_display=disp,
                )
                self._next_step_at = now + self._step_delay_sec
                return True
            self.phase = "return_to_game"
            self._next_step_at = now + 0.4
            return True

        if task == "modules":
            return self._step_modules_work(fresh, disp, now)

        if task == "event_missions":
            return self._step_event_work(fresh, disp, now)

        if task == "daily_quests":
            if self._waiting_dismiss and self.entry == "home":
                # From Home there is no fixed-point dismiss: wait until Daily Missions is identified again
                if screens.identify_rail_overlay(self._read_header(fresh), self._read_return_bar(fresh)) != "daily":
                    self._failures += 1
                    if self._failures >= _MAX_FAILURES:
                        return self._abort("Weekly chest reward popup did not clear; not tapping an unidentified popup")
                    self._next_step_at = now + self._step_delay_sec
                    return True
                self._waiting_dismiss = False
                self._failures = 0
            if self._waiting_dismiss:
                self._waiting_dismiss = False
                self._tap_verified_reward_dismiss(fresh, disp, reason="battle_menu:dismiss_daily_reward")
                if not self.active:
                    return False
                self._next_step_at = now + self._step_delay_sec
                return True
            hdr = self._read_header(fresh)
            if "DAILY" not in hdr and "MISSION" not in hdr:
                return self._abort_via_return(f"expected DAILY MISSIONS, saw '{hdr[:32]}'")

            lines = self._read_lines(fresh, scale=1.5)
            found = detect_daily_missions_claimables(fresh, lines, button_ocr_fn=self._button_ocr_fn)

            # From Home, mission claims are picked and counted by the exact CLAIM label only
            home_labels = self._home_daily_claim_labels(fresh, lines) if self.entry == "home" else []
            claim_count = len(home_labels) if self.entry == "home" else len(found["mission_claims"])

            # Verify any pending claim from previous tick before tapping again
            if self._pending_claim is not None:
                pk = self._pending_claim.get("kind")
                if pk == "daily_quest":
                    prev_cnt = int(self._pending_claim.get("prev_count", 0))
                    still = claim_count >= prev_cnt
                    self._confirm_pending_claim(kind="daily_quest", still_present=still)
                elif pk == "daily_chest":
                    # Positive evidence only: the tapped chest box now shows the claimed checkmark
                    x, y, w, h = self._pending_claim.get("rect") or (0, 0, 0, 0)
                    still = _green_checkmark_ratio(fresh[y : y + h, x : x + w]) < _CHEST_CLAIMED_GREEN_MIN
                    self._confirm_pending_claim(kind="daily_chest", still_present=still)

            if self._claim_attempts < _MAX_CLAIMS_PER_RUN:
                if home_labels:
                    return self._tap_home_daily_claim(fresh, disp, lines, home_labels, now)
                if found["mission_claims"] and self.entry != "home":
                    rect = found["mission_claims"][0]
                    pt = detectors.sample_interior_point(rect, inset_px=10)
                    res = self._safe_tap(pt, fresh, reason="battle_menu:claim_daily_quest", input_display=disp)
                    if res is not None:
                        self._claim_attempts += 1
                        self._pending_claim = {"kind": "daily_quest", "prev_count": len(found["mission_claims"])}
                        self._failures = 0
                        self.detail = f"Claiming daily quest ({self._claim_attempts})"
                        self._next_step_at = now + self._step_delay_sec
                    return self.active
                if found["chest_claims"]:
                    ms, rect = found["chest_claims"][0]
                    if self.entry == "home" and (
                        not screens.daily_chest_row_clean(lines, fresh.shape) or screens.text_in_rect(lines, rect, fresh.shape)
                    ):
                        return self._abort_via_return("unexpected text in the Weekly Challenge row; not tapping a chest")
                    x, y, w, h = rect
                    if self.entry == "home" and _chest_artwork_ratio(fresh[y : y + h, x : x + w]) < _CHEST_ART_GREY_MIN:
                        return self._abort_via_return(f"no chest artwork at Weekly chest ({ms}); not tapping")
                    pt = self._tap_point(rect, 14)
                    if pt is None:
                        return self._abort_via_return(f"Weekly chest ({ms}) too small for an inset tap")
                    res = self._safe_tap(
                        pt,
                        fresh,
                        reason=f"battle_menu:claim_weekly_{ms}",
                        input_display=disp,
                        target=screens.Target("daily_chest", rect, str(ms), ("daily",)),
                    )
                    if res is not None:
                        self._claim_attempts += 1
                        self._pending_claim = {"kind": "daily_chest", "key": ms, "rect": rect}
                        self._waiting_dismiss = True
                        self._failures = 0
                        self.detail = f"Claiming weekly chest ({ms})"
                        self._next_step_at = now + self._step_delay_sec
                    return self.active
            self.phase = "return_to_game"
            self._failures = 0
            self._next_step_at = now + 0.4
            return True

        if task == "guild_rewards":
            if self._waiting_dismiss and self.entry == "home":
                # From Home there is no fixed-point dismiss: wait until the Guild screen is identified again
                if screens.identify_rail_overlay(self._read_header(fresh), self._read_return_bar(fresh)) != "guild":
                    self._failures += 1
                    if self._failures >= _MAX_FAILURES:
                        return self._abort("Guild reward popup did not clear; not tapping an unidentified popup")
                    self._next_step_at = now + self._step_delay_sec
                    return True
                self._waiting_dismiss = False
                self._failures = 0
            if self._waiting_dismiss:
                self._waiting_dismiss = False
                self._tap_verified_reward_dismiss(fresh, disp, reason="battle_menu:dismiss_guild_reward")
                if not self.active:
                    return False
                self._next_step_at = now + self._step_delay_sec
                return True
            hdr = self._read_header(fresh)
            if "GUILD" not in hdr:
                return self._abort_via_return(f"expected GUILD, saw '{hdr[:32]}'")

            lines = self._read_lines(fresh, scale=1.5)
            found = detect_guild_claimables(fresh, lines)

            if self._pending_claim is not None and self._pending_claim.get("kind") == "guild_chest":
                thr = self._pending_claim.get("key")
                still = any(t == thr for t, _ in found["chest_claims"])
                self._confirm_pending_claim(kind="guild_chest", still_present=still)

            if self._claim_attempts < _MAX_CLAIMS_PER_RUN and found["chest_claims"]:
                thr, rect = found["chest_claims"][0]
                pt = self._tap_point(rect, 12)
                if pt is None:
                    return self._abort_via_return(f"Guild chest ({thr}) too small for an inset tap")
                res = self._safe_tap(
                    pt,
                    fresh,
                    reason=f"battle_menu:claim_guild_{thr}",
                    input_display=disp,
                    guild_guard=True,
                    allow_guild_750_chest=(thr == 750),
                    target=screens.Target("guild_chest", rect, str(thr), ("guild",)),
                )
                if res is not None:
                    self._claim_attempts += 1
                    self._pending_claim = {
                        "kind": "guild_chest",
                        "key": thr,
                        "total_contribution": found["total_contribution"],
                    }
                    self._waiting_dismiss = True
                    self._failures = 0
                    self.detail = f"Claiming Guild chest ({thr})"
                    self._next_step_at = now + self._step_delay_sec
                return self.active
            self.phase = "return_to_game"
            self._failures = 0
            self._next_step_at = now + 0.4
            return True

        self.phase = "return_to_game"
        return True

    @staticmethod
    def _is_forbidden_module_detail(detail: dict[str, Any]) -> bool:
        if detail.get("forbidden"):
            return True
        for key in ("name", "forbidden_text", "popup_text", "raw_text"):
            val = detail.get(key)
            if isinstance(val, str) and screens.is_forbidden_label(val):
                return True
        for sub in detail.get("substats") or ():
            if isinstance(sub, str) and screens.is_forbidden_label(sub):
                return True
        return False

    @staticmethod
    def _safe_mod_dismiss_pt(close_center: Any, frame_shape: tuple[int, ...]) -> tuple[int, int]:
        fh, fw = int(frame_shape[0]), int(frame_shape[1])
        sx, sy = fw / float(detectors.REF_W), fh / float(detectors.REF_H)
        if isinstance(close_center, (tuple, list)) and len(close_center) == 2:
            cx, cy = int(round(close_center[0])), int(round(close_center[1]))
            in_buy = int(round(_REF_MOD_BUY_Y[0] * sy)) <= cy <= int(round(_REF_MOD_BUY_Y[1] * sy))
            in_exit = _pt_in_rect((cx, cy), detectors.scale_rect(REF_FORBIDDEN_EXIT, frame_shape))
            in_store = _pt_in_rect((cx, cy), detectors.scale_rect(REF_FORBIDDEN_STORE, frame_shape))
            if (
                not in_buy
                and not in_exit
                and not in_store
                and int(round(_REF_MOD_CLOSE_X_MIN * sx)) <= cx < fw
                and int(round(_REF_MOD_CLOSE_Y[0] * sy)) <= cy <= int(round(_REF_MOD_CLOSE_Y[1] * sy))
            ):
                return (cx, cy)
        dx, dy = detectors.scale_point(_REF_MOD_SAFE_DISMISS, frame_shape)
        return (int(round(dx)), int(round(dy)))

    def _mod_inv_roi(self, frame: np.ndarray) -> np.ndarray:
        x, y, w, h = detectors.scale_rect(_REF_MOD_INV_ROI, frame.shape)
        return frame[y : y + h, x : x + w].copy()

    def _step_modules_work(self, fresh: np.ndarray, disp: int | None, now: float) -> bool:
        """Walk all 4 main equipped module slots + Epic+ inventory tiles (ignoring Rare/Common)."""
        parse_eq = self._parse_modules_fn or loadouts.parse_modules_equipped
        parse_det = self._parse_detail_fn or loadouts.parse_module_detail
        detect_inv = self._detect_mod_inv_fn or loadouts.detect_module_inventory_tiles
        delay = min(self._step_delay_sec, _MOD_STEP_DELAY_SEC)
        fh, fw = fresh.shape[:2]
        sx, sy = fw / float(detectors.REF_W), fh / float(detectors.REF_H)

        # 1) Initial screen verify + read 4 outer equipped slots
        if self._mod_substate == "init":
            hdr = self._read_header(fresh)
            if "MODULE" not in hdr:
                self._failures += 1
                if self._failures >= _MAX_FAILURES:
                    return self._abort_via_return(f"expected MODULES, saw '{hdr[:32]}'")
                self._next_step_at = now + self._step_delay_sec
                return True
            obs = parse_eq(fresh)
            self._mod_preset = obs.get("active_preset")
            self._mod_slots = dict(obs.get("slots") or {})
            self._mod_slot_idx = 0
            self._failures = 0
            for slot_key, entry in self._mod_slots.items():
                if not isinstance(entry, dict):
                    continue
                if entry.get("level") is None and not entry.get("rarity") and not entry.get("slug"):
                    continue
                self._account_store.record_module_slot(
                    self._mod_preset,
                    slot_key,
                    {
                        "slug": entry.get("slug"),
                        "name": entry.get("name"),
                        "level": entry.get("level"),
                        "rarity": entry.get("rarity") or "",
                    },
                )
            self._mod_substate = "tap_slot"

        # 2) Tap each of the 4 main equipped slots to read exact module name & substats
        if self._mod_substate == "tap_slot":
            if self._mod_slot_idx >= len(loadouts.MODULE_SLOT_ORDER):
                self._mod_inv_top_swipes = 0
                self._mod_inv_prev_roi = None
                self._mod_substate = "scroll_inv_top"
            else:
                slot = loadouts.MODULE_SLOT_ORDER[self._mod_slot_idx]
                slot_info = dict(self._mod_slots.get(slot) or {})
                center = slot_info.get("center")
                if isinstance(center, (tuple, list)) and len(center) == 2:
                    cx, cy = int(round(center[0])), int(round(center[1]))
                else:
                    rx, ry, rw, rh = detectors.scale_rect(loadouts.REF_MODULE_SLOTS[slot], fresh.shape)
                    cx, cy = rx + rw // 2, ry + rh // 2
                if not (
                    int(round(_REF_MOD_SLOT_X[0] * sx)) <= cx <= int(round(_REF_MOD_SLOT_X[1] * sx))
                    and int(round(_REF_MOD_SLOT_Y[0] * sy)) <= cy <= int(round(_REF_MOD_SLOT_Y[1] * sy))
                ):
                    self._mod_slot_idx += 1
                    return True
                res = self._safe_tap((cx, cy), fresh, reason=f"battle_menu:mod_slot_{slot}", input_display=disp)
                if res is None:
                    return self.active
                self._mod_current_slot = slot
                self._mod_current_base = slot_info
                self._mod_substate = "read_slot_detail"
                self.detail = f"Reading equipped {slot.title()} ({self._mod_slot_idx + 1}/4)"
                self._next_step_at = now + delay
                return True

        # 3) Read opened equipped-slot detail popup & dismiss safely
        if self._mod_substate == "read_slot_detail":
            slot = self._mod_current_slot or loadouts.MODULE_SLOT_ORDER[min(self._mod_slot_idx, 3)]
            detail = parse_det(fresh)
            if detail is not None:
                if self._is_forbidden_module_detail(detail):
                    return self._abort("forbidden prompt detected on module popup")
                if detail.get("slug"):
                    merged = {
                        "slug": detail.get("slug"),
                        "name": detail.get("name"),
                        "slot": detail.get("slot") or slot,
                        # Slot level (player's slot, read off the Modules screen); modules have no level
                        "level": self._mod_current_base.get("level") if self._mod_current_base.get("level") is not None else detail.get("level"),
                        "rarity": detail.get("rarity") or self._mod_current_base.get("rarity") or "",
                        "substats": list(detail.get("substats") or []),
                    }
                    self._account_store.record_module_slot(self._mod_preset, slot, merged)
                    self._seen_items.add(str(merged["slug"]))
                else:
                    self._log(
                        f"Equipped module slot '{slot}' did not match catalog",
                        event="module_slot_unmatched",
                        slot=slot,
                        popup_text=str(detail.get("popup_text") or "")[:240],
                    )
                pt = self._safe_mod_dismiss_pt(detail.get("close_center"), fresh.shape)
                if self._safe_tap(pt, fresh, reason=f"battle_menu:mod_close_{slot}", input_display=disp) is None:
                    return self.active
                self._mod_slot_idx += 1
                self._mod_substate = "verify_slot_closed"
                self._failures = 0
                self._next_step_at = now + delay
                return True
            hdr = self._read_header(fresh)
            if "MODULE" in hdr:
                self._mod_slot_idx += 1
                self._mod_substate = "tap_slot"
                self._failures = 0
                self._next_step_at = now + 0.25
                return True
            self._failures += 1
            if self._failures >= _MAX_FAILURES:
                return self._abort_via_return(f"could not read module detail for {slot}")
            self._next_step_at = now + delay
            return True

        if self._mod_substate == "verify_slot_closed":
            detail = parse_det(fresh)
            if detail is None and "MODULE" in self._read_header(fresh):
                self._failures = 0
                if self._cancelling:
                    self.phase = "return_to_game"
                    self._next_step_at = now + 0.2
                    return True
                self._mod_substate = "tap_slot"
                self._next_step_at = now + 0.2
                return True
            self._failures += 1
            if self._failures >= _MAX_FAILURES:
                return self._abort_via_return("module detail popup did not close")
            if detail is not None:
                if self._is_forbidden_module_detail(detail):
                    return self._abort("forbidden prompt detected on module popup")
                pt = self._safe_mod_dismiss_pt(detail.get("close_center"), fresh.shape)
                self._safe_tap(pt, fresh, reason="battle_menu:mod_close_retry", input_display=disp)
            self._next_step_at = now + delay
            return self.active

        # 3b) Scroll Modules Inventory back to top (game persists last scroll offset across opens)
        if self._mod_substate == "scroll_inv_top":
            inv_roi = self._mod_inv_roi(fresh)
            at_top = False
            if self._mod_inv_top_swipes > 0 and self._mod_inv_prev_roi is not None:
                if inv_roi.shape == self._mod_inv_prev_roi.shape and inv_roi.size > 0:
                    mad = float(np.mean(np.abs(inv_roi.astype(np.float32) - self._mod_inv_prev_roi.astype(np.float32))))
                    if mad < _MOD_INV_STALL_MAD:
                        at_top = True
            if at_top or self._mod_inv_top_swipes >= _MAX_MOD_INV_TOP_SWIPES:
                self._mod_inv_prev_roi = None
                self._mod_substate = "scan_inv_page"
            else:
                self._mod_inv_prev_roi = inv_roi
                self._mod_inv_top_swipes += 1
                self._swipe(
                    (int(round(540 * sx)), int(round(1240 * sy))),
                    (int(round(540 * sx)), int(round(2060 * sy))),
                    fresh,
                    duration_ms=480,
                    reason=f"battle_menu:scroll_mod_inv_top_{self._mod_inv_top_swipes}",
                    input_display=disp,
                )
                self.detail = "Scrolling Modules inventory to top"
                self._next_step_at = now + 0.6
                return True

        # 4) Scan visible Epic+ inventory tiles (skip Rare/Common & visual dupes)
        if self._mod_substate == "scan_inv_page":
            inv_roi = self._mod_inv_roi(fresh)
            if self._mod_inv_page > 0 and self._mod_inv_prev_roi is not None:
                if inv_roi.shape == self._mod_inv_prev_roi.shape and inv_roi.size > 0:
                    mad = float(np.mean(np.abs(inv_roi.astype(np.float32) - self._mod_inv_prev_roi.astype(np.float32))))
                    if mad < _MOD_INV_STALL_MAD:
                        self.phase = "return_to_game"
                        self._next_step_at = now + 0.4
                        return True
            self._mod_inv_prev_roi = inv_roi

            detected = detect_inv(fresh)
            self._mod_inv_has_lower = bool(detected.get("has_lower_tier"))
            queue: list[dict[str, Any]] = []
            for tile in detected.get("tiles") or []:
                if self._mod_inv_taps + len(queue) >= _MAX_MOD_INV_TAPS:
                    break
                rar = str(tile.get("rarity") or "")
                sig = tile.get("sig")
                if isinstance(sig, np.ndarray) and loadouts.is_duplicate_module_sig(rar, sig, self._mod_seen_sigs):
                    continue
                if isinstance(sig, np.ndarray):
                    self._mod_seen_sigs.append((rar, sig))
                queue.append(tile)
            self._mod_inv_queue = queue
            if queue:
                self._mod_substate = "tap_inv_tile"
            else:
                return self._advance_mod_inv_page(fresh, disp, now)

        # 5) Tap queued Epic+ inventory tile -> read detail -> record unique module -> dismiss
        if self._mod_substate == "tap_inv_tile":
            if not self._mod_inv_queue or self._mod_inv_taps >= _MAX_MOD_INV_TAPS:
                return self._advance_mod_inv_page(fresh, disp, now)
            tile = self._mod_inv_queue.pop(0)
            cx, cy = int(round(tile["center"][0])), int(round(tile["center"][1]))
            if not (
                int(round(_REF_MOD_INV_X[0] * sx)) <= cx <= int(round(_REF_MOD_INV_X[1] * sx))
                and int(round(_REF_MOD_INV_Y[0] * sy)) <= cy <= int(round(_REF_MOD_INV_Y[1] * sy))
            ):
                self._next_step_at = now + 0.1
                return True
            res = self._safe_tap((cx, cy), fresh, reason=f"battle_menu:mod_inv_{self._mod_inv_taps}", input_display=disp)
            if res is None:
                return self.active
            self._mod_inv_taps += 1
            self._mod_current_tile = tile
            self._mod_substate = "read_inv_detail"
            self.detail = f"Inspecting Epic+ inventory ({len(self._seen_items)} unique, {self._mod_inv_taps} checked)"
            self._next_step_at = now + delay
            return True

        if self._mod_substate == "read_inv_detail":
            detail = parse_det(fresh)
            if detail is not None:
                if self._is_forbidden_module_detail(detail):
                    return self._abort("forbidden prompt detected on module popup")
                if detail.get("slug"):
                    tile_rar = (self._mod_current_tile or {}).get("rarity") or ""
                    self._account_store.record_module_item(
                        {
                            "slug": detail.get("slug"),
                            "name": detail.get("name"),
                            "slot": detail.get("slot") or "",
                            "rarity": detail.get("rarity") or tile_rar,
                            "substats": list(detail.get("substats") or []),
                        }
                    )
                    self._seen_items.add(str(detail["slug"]))
                pt = self._safe_mod_dismiss_pt(detail.get("close_center"), fresh.shape)
                if self._safe_tap(pt, fresh, reason="battle_menu:mod_inv_close", input_display=disp) is None:
                    return self.active
                self._mod_substate = "verify_inv_closed"
                self._failures = 0
                self._next_step_at = now + delay
                return True
            if "MODULE" in self._read_header(fresh):
                self._mod_substate = "tap_inv_tile"
                self._failures = 0
                self._next_step_at = now + 0.2
                return True
            self._failures += 1
            if self._failures >= _MAX_FAILURES:
                return self._abort_via_return("could not read inventory module detail")
            self._next_step_at = now + delay
            return True

        if self._mod_substate == "verify_inv_closed":
            detail = parse_det(fresh)
            if detail is None and "MODULE" in self._read_header(fresh):
                self._failures = 0
                if self._cancelling:
                    self.phase = "return_to_game"
                    self._next_step_at = now + 0.2
                    return True
                self._mod_substate = "tap_inv_tile"
                self._next_step_at = now + 0.2
                return True
            self._failures += 1
            if self._failures >= _MAX_FAILURES:
                return self._abort_via_return("inventory module popup did not close")
            if detail is not None:
                if self._is_forbidden_module_detail(detail):
                    return self._abort("forbidden prompt detected on module popup")
                pt = self._safe_mod_dismiss_pt(detail.get("close_center"), fresh.shape)
                self._safe_tap(pt, fresh, reason="battle_menu:mod_inv_close_retry", input_display=disp)
            self._next_step_at = now + delay
            return self.active

        self.phase = "return_to_game"
        return True

    def _advance_mod_inv_page(self, fresh: np.ndarray, disp: int | None, now: float) -> bool:
        """Scroll Modules Inventory down one page if Epic+ rows remain, else return to battle."""
        if (
            self._mod_inv_has_lower
            or self._mod_inv_page + 1 >= _MAX_MOD_INV_PAGES
            or self._mod_inv_taps >= _MAX_MOD_INV_TAPS
        ):
            self.detail = f"Modules scan done ({len(self._seen_items)} unique)"
            self.phase = "return_to_game"
            self._failures = 0
            self._next_step_at = now + 0.4
            return True
        sx = fresh.shape[1] / float(detectors.REF_W)
        sy = fresh.shape[0] / float(detectors.REF_H)
        self._swipe(
            (int(round(540 * sx)), int(round(2060 * sy))),
            (int(round(540 * sx)), int(round(1240 * sy))),
            fresh,
            duration_ms=520,
            reason=f"battle_menu:scroll_mod_inv_{self._mod_inv_page + 1}",
            input_display=disp,
        )
        self._mod_inv_page += 1
        self._mod_substate = "scan_inv_page"
        self.detail = f"Scrolling Modules inventory (page {self._mod_inv_page + 1}, {len(self._seen_items)} unique)"
        self._next_step_at = now + 0.75
        return True

    @staticmethod
    def _home_daily_claim_labels(fresh: np.ndarray, lines: list[tuple[int, int, str]]) -> list[tuple[int, int, str]]:
        """Exact CLAIM labels on the Daily mission cards, top first (left of the reroll icons)."""
        sx, sy = fresh.shape[1] / float(detectors.REF_W), fresh.shape[0] / float(detectors.REF_H)
        return sorted(
            (int(ly), int(lx), t)
            for ly, lx, t in lines
            if t.strip().upper() == "CLAIM" and lx <= 860 * sx and 560 * sy <= ly <= 2280 * sy
        )

    def _tap_home_daily_claim(
        self,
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
            return self._abort_via_return("Daily CLAIM button not found unambiguously; not tapping")
        outer, _fill = button
        if not screens.box_inside(label_box, outer) or not screens.only_label_on(lines, labels[0], outer, fresh.shape):
            return self._abort_via_return("other text on the Daily CLAIM button; not tapping")
        tap_rect = screens.event_claim_tap_rect(outer, lane)
        if tap_rect is None or not screens.box_inside(label_box, tap_rect):
            return self._abort_via_return("Daily CLAIM label is off the claim lane; not tapping")
        pt = self._tap_point(tap_rect, 16)
        if pt is None:
            return self._abort_via_return("Daily CLAIM button too small for an inset tap")
        target = screens.Target("daily_claim", tap_rect, text, ("daily",), label_box=label_box)
        res = self._safe_tap(pt, fresh, reason="battle_menu:claim_daily_quest", input_display=disp, target=target)
        if res is not None:
            self._claim_attempts += 1
            self._pending_claim = {"kind": "daily_quest", "prev_count": len(labels)}
            self._failures = 0
            self.detail = f"Claiming daily quest ({self._claim_attempts})"
            self._next_step_at = now + self._step_delay_sec
        return self.active

    def _step_event_work(self, fresh: np.ndarray, disp: int | None, now: float) -> bool:
        """Claim completed Event Missions top-down; stop at the first COMPLETED card or the list footer.

        One action per tick: a CLAIM tap is counted only when the medal counter rises on the
        next frame. Claimed cards advance in place to their next stage (which may already be
        met), so the same page is re-read after every claim before scrolling on.
        """
        hdr = self._read_header(fresh)
        if "EVENT" not in hdr:
            self._failures += 1
            if self._failures >= _MAX_FAILURES:
                return self._abort_via_return(f"expected EVENT screen, saw '{hdr[:32]}'")
            self._next_step_at = now + self._step_delay_sec
            return True

        lines = self._read_lines(fresh, scale=1.0)
        found = detect_event_mission_claims(lines, fresh.shape)
        sx = fresh.shape[1] / float(detectors.REF_W)
        sy = fresh.shape[0] / float(detectors.REF_H)

        medals = found["medals"]
        prev_medals, self._evt_prev_medals = self._evt_prev_medals, medals
        if self._pending_claim is not None and self._pending_claim.get("kind") == "event_mission":
            before = self._pending_claim.get("medals_before")
            rose = before is not None and medals is not None and medals > before
            checks = int(self._pending_claim.get("checks", 0))
            if not rose and checks < _EVT_VERIFY_CHECKS:
                # The medal counter counts up for ~2s after a claim: re-read before judging
                self._pending_claim["checks"] = checks + 1
                self._next_step_at = now + 0.8
                return True
            self._pending_claim["medals_after"] = medals
            self._confirm_pending_claim(kind="event_mission", still_present=not rose)

        if not found["on_missions"]:
            # The Event screen may reopen on Event Shop / Bots: switch to Missions once, by its re-read label
            tab = next(
                (
                    ly
                    for ly, lx, t in lines
                    if t.strip().upper() == "MISSIONS" and lx < 330 * sx and 240 * sy <= ly <= 340 * sy
                ),
                None,
            )
            if tab is not None and self._evt_tab_taps < 1:
                self._evt_tab_taps += 1
                pt = (int(round(170 * sx)), int(tab + round(20 * sy)))
                tab_rect = (int(round(90 * sx)), int(tab - round(15 * sy)), int(round(160 * sx)), int(round(70 * sy)))
                if self.entry == "home":
                    pt = self._tap_point(tab_rect, 16)
                    if pt is None:
                        return self._abort_via_return("Missions tab too small for an inset tap")
                tab_target = screens.Target("missions_tab", tab_rect, "MISSIONS", ("event",))
                if self._safe_tap(pt, fresh, reason="battle_menu:event_missions_tab", input_display=disp, target=tab_target) is None:
                    return self.active
                self.detail = "Opening Event Missions tab"
                self._next_step_at = now + self._step_delay_sec
                return True
            self._failures += 1
            if self._failures >= _MAX_FAILURES:
                return self._abort_via_return("Event Missions list not found")
            self._next_step_at = now + self._step_delay_sec
            return True
        self._failures = 0
        lane = int(round(_REF_EVT_SWIPE_X * sx))
        grab_dy = int(round(12 * sy))
        drag_px = int(round(900 * sy))

        if self._evt_substate == "top":
            if found["at_top"] or self._evt_top_swipes >= _MAX_EVT_TOP_SWIPES:
                self._evt_substate = "scan"
            else:
                self._evt_top_swipes += 1
                upper = [y for y, _t in found["desc"] if 400 * sy <= y <= 1400 * sy]
                y0 = (upper[0] + grab_dy) if upper else int(round(1300 * sy))
                self._swipe(
                    (lane, y0),
                    (lane, min(y0 + drag_px, int(round(2300 * sy)))),
                    fresh,
                    duration_ms=480,
                    reason=f"battle_menu:scroll_event_top_{self._evt_top_swipes}",
                    input_display=disp,
                )
                self.detail = "Scrolling Event Missions to top"
                self._next_step_at = now + 0.8
                return True

        if found["claims"] and self._claim_attempts < _MAX_CLAIMS_PER_RUN:
            # Let the previous claim's count-up finish, so it cannot verify this claim
            moving = medals is not None and prev_medals is not None and medals != prev_medals
            if moving and self._evt_settle_waits < _EVT_SETTLE_CHECKS:
                self._evt_settle_waits += 1
                self._next_step_at = now + 0.6
                return True
            self._evt_settle_waits = 0
            ly, lx, text = found["claim_labels"][0]
            claim_lane = tap_rect = found["claims"][0]
            label_box = screens.ocr_label_box(ly, lx, text, fresh.shape)
            if self.entry == "home":
                # Tap the real CLAIM button under this label, only when the label is its only text
                button = detect_event_claim_button(fresh, label_box, claim_lane)
                if button is None:
                    return self._abort_via_return("Event CLAIM button not found unambiguously; not tapping")
                outer, _fill = button
                if not screens.box_inside(label_box, outer) or not screens.only_label_on(lines, (ly, lx, text), outer, fresh.shape):
                    return self._abort_via_return("other text on the Event CLAIM button; not tapping")
                tap_rect = screens.event_claim_tap_rect(outer, claim_lane)
                if tap_rect is None or not screens.box_inside(label_box, tap_rect):
                    return self._abort_via_return("Event CLAIM label is off the claim lane; not tapping")
                # Never past the mission list's top or bottom edge
                list_lo, list_hi = int(round(_REF_EVT_LIST_Y[0] * sy)), int(round(_REF_EVT_LIST_Y[1] * sy))
                top, bottom = max(tap_rect[1], list_lo), min(tap_rect[1] + tap_rect[3], list_hi)
                tap_rect = (tap_rect[0], top, tap_rect[2], bottom - top) if bottom > top else None
                if tap_rect is None or not screens.box_inside(label_box, tap_rect) or _home_tap_fit(tap_rect) is None:
                    tap_rect = None  # too near the list edge for a safe inset tap: scroll it into view below
            if tap_rect is not None:
                pt = self._tap_point(tap_rect, 16)
                if pt is None:
                    return self._abort_via_return("Event claim button too small for an inset tap")
                claim_target = screens.Target("event_claim", tap_rect, text, ("event",), label_box=label_box)
                res = self._safe_tap(pt, fresh, reason="battle_menu:claim_event_mission", input_display=disp, target=claim_target)
                if res is not None:
                    self._claim_attempts += 1
                    self._pending_claim = {"kind": "event_mission", "medals_before": found["medals"]}
                    self.detail = f"Claiming event mission ({self._claim_attempts})"
                    self._next_step_at = now + max(self._step_delay_sec, 1.2)
                return self.active

        sig = tuple(t for _y, t in found["desc"])
        if (
            found["completed_seen"]
            or found["end_seen"]
            or self._page >= _MAX_EVT_PAGES
            or self._claim_attempts >= _MAX_CLAIMS_PER_RUN
            or sig == self._evt_last_sig  # last scroll did not move the list
        ):
            self.detail = f"Event Missions done ({self._claims_done} claimed)"
            self.phase = "return_to_game"
            self._next_step_at = now + 0.4
            return True

        self._evt_last_sig = sig
        lower = [y for y, _t in found["desc"] if 1500 * sy <= y <= 2300 * sy]
        y0 = (lower[-1] + grab_dy) if lower else int(round(2200 * sy))
        self._swipe(
            (lane, y0),
            (lane, max(y0 - drag_px, int(round(400 * sy)))),
            fresh,
            duration_ms=520,
            reason=f"battle_menu:scroll_event_{self._page + 1}",
            input_display=disp,
        )
        self._page += 1
        self.detail = f"Scrolling Event Missions (page {self._page + 1})"
        self._next_step_at = now + 0.8
        return True
