"""Battle Side Menu geometry and every forbidden rect: the single definition the engine,
detectors and workers import (1080x2560 reference)."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable, Literal, NamedTuple

import cv2
import numpy as np

from towerpilot import detectors, ocr, screens
from towerpilot.input import TAP_DRIFT_PX, TAP_JITTER_PX
from towerpilot.routines.vision import _DANGER_OVERLAY_RE as _DANGER_RE


@dataclass(frozen=True)
class ScrollDrag:
    """One drag on a verified section, with a limit for restoring its position."""

    section: str
    start: tuple[int, int]
    end: tuple[int, int]
    duration_ms: int
    limit: int


# 1080x2560 Battle Side Menu icon rects (x, y, w, h) with no Tournament icon.
REF_MENU_DAILY = (864, 124, 92, 92)

REF_MENU_CARDS = (864, 229, 92, 92)

REF_MENU_MODULES = (969, 334, 92, 92)

REF_MENU_HISTORY = (864, 544, 92, 92)

REF_MENU_GUILD = (969, 544, 92, 92)

REF_MENU_EVENT = (864, 439, 92, 92)  # star icon (Event screen, opens on the Missions tab)

REF_MENU_CLOSE = (969, 19, 92, 92)

# The Store (cart) icon, top-left of the open menu grid (gold; live 2026-12-01). It lies inside REF_FORBIDDEN_STORE:
# only the Store Gift routine's own open tap is exempt (engine._safe_tap), every other routine keeps the fence.
REF_MENU_STORE = (872, 22, 76, 82)

# Bottom "Tap To Return To Game" bar shared across in-battle menu overlays
REF_RETURN_BAR = screens.REF_BATTLE_RETURN_BAR

REF_OVERLAY_HEADER = (0, 80, 820, 140)


# SKIP on the multi-item reward reveal a chest can open (SKIP top right, NEXT below, "1/4" counter)
REF_REWARD_SKIP_BUTTON = (780, 330, 236, 86)
# The item text on that reveal (live: "5 TOKENS" read at (337, 1439)), well clear of SKIP and NEXT
REF_REWARD_PRIZE_BAND = (60, 1150, 960, 600)

# Strictly forbidden rects (Store, Exit Battle, Guild Leave, Guild Store tab)
REF_FORBIDDEN_STORE = (850, 0, 114, 120)

REF_FORBIDDEN_EXIT = (850, 640, 230, 110)

REF_FORBIDDEN_GUILD_LEAVE = (840, 440, 240, 100)

REF_FORBIDDEN_GUILD_STORE = (620, 235, 330, 105)

_TASK_ICON_RECTS: dict[str, tuple[int, int, int, int]] = {
    "history": REF_MENU_HISTORY,
    "cards": REF_MENU_CARDS,
    "modules": REF_MENU_MODULES,
    "daily_quests": REF_MENU_DAILY,
    "guild_rewards": REF_MENU_GUILD,
    "event_missions": REF_MENU_EVENT,
    "store_gift": REF_MENU_STORE,
}

_MENU_ROW_PX = REF_MENU_CARDS[1] - REF_MENU_DAILY[1]
_TOURNAMENT_ICON_RECTS = {
    "guild_rewards": REF_MENU_HISTORY,
    "history": (REF_MENU_GUILD[0], REF_MENU_GUILD[1] + _MENU_ROW_PX, *REF_MENU_GUILD[2:]),
}
# Live 2026-12-30: a tournament menu with Heat and Trophy in row 6, above History and Guild in row 7. EXIT BATTLE sits
# where it does with Trophy alone, so only History's own icon tells the two apart (`tournament_menu_layout`).
_TOURNAMENT_HEAT_ICON_RECTS = {
    "history": (REF_MENU_HISTORY[0], REF_MENU_HISTORY[1] + _MENU_ROW_PX, *REF_MENU_HISTORY[2:]),
    "guild_rewards": (REF_MENU_GUILD[0], REF_MENU_GUILD[1] + _MENU_ROW_PX, *REF_MENU_GUILD[2:]),
}
# WinRT gives the top of the EXIT BATTLE text. The normal label is one icon row above the observed tournament label.
_EXIT_TOURNAMENT_Y = 786
_EXIT_NORMAL_Y = _EXIT_TOURNAMENT_Y - _MENU_ROW_PX
_EXIT_ROW_TOLERANCE_PX = 16
# The bright button extends from about y=755 to y=849 on the tournament frame. Fence the whole column there
# and leave room for OCR variation, tap jitter and press drift.
_EXIT_TOP_OFFSET_PX = 34
_EXIT_BOTTOM_OFFSET_PX = 64
_EXIT_FENCE_PAD_PX = TAP_JITTER_PX + TAP_DRIFT_PX + 3
_UNVERIFIED_LOWER_Y = 530
REF_UNVERIFIED_MENU_ROWS = (
    detectors.REF_SIDE_MENU_COLUMN[0],
    _UNVERIFIED_LOWER_Y,
    detectors.REF_SIDE_MENU_COLUMN[2],
    detectors.REF_H - _UNVERIFIED_LOWER_Y,
)


# Positive evidence for Battle History's clock-with-list icon, from its shape (no image templates; checked on live
# frames 2026-12-02 and 2026-12-08, where it matched History alone among the battle side-menu and Home right-rail
# icons, with +-4 px drift and at half resolution): a white square frame on all four sides, and inside it History's
# clock glyph: an arc around it everywhere but its lower-right quarter, which holds three separate bars instead; a
# hand up and a hand left from its centre; and a dark gap between the hands and the arc. For the tournament battle
# side menu, the slot to its left must also be empty (no bright pixel in any channel): the normal layout's Exit Battle
# / End Round button sits there.
_TOURNAMENT_HISTORY_SLOT = _TOURNAMENT_ICON_RECTS["history"]
_TOURNAMENT_EMPTY_SLOT = (REF_MENU_HISTORY[0], _TOURNAMENT_HISTORY_SLOT[1], *REF_MENU_HISTORY[2:])
_ICON_PX = 92  # slots are compared at the reference size
_WHITE_LEVEL = 150  # every channel above this: white (icon frames and glyphs; the Exit button is pink)
_LINE_FILL = 0.7  # a frame line or glyph bar: at least this much of its span white
_EMPTY_MAX_BRIGHT = 0.02
# Both captions the game uses for the side menu's exit control (wave 1 shows END ROUND; later waves show EXIT BATTLE).
_EXIT_LABELS = frozenset({"EXIT BATTLE", "END ROUND"})
# The clock, relative to the area inside the frame (live History: arc 0.92, hands 0.87 / 0.92, gap 0.09; the other
# menu icons each fail at least one of these).
_CLOCK_CENTRE = (0.48, 0.53)  # (row, column) fractions of the inner area
_CLOCK_ARC_RADII = (0.30, 0.55)  # fractions of the inner width
_CLOCK_GAP_RADII = (0.12, 0.26)
_CLOCK_MIN_ARC = 0.85
_CLOCK_MIN_HAND = 0.75
_CLOCK_MAX_GAP = 0.2


def _slot_crop(frame: np.ndarray, rect: tuple[int, int, int, int]) -> np.ndarray:
    x, y, w, h = detectors.scale_rect(rect, frame.shape)
    crop = frame[y : y + h, x : x + w]
    if crop.ndim == 2:
        crop = crop[:, :, None]
    if crop.size == 0:
        return np.zeros((_ICON_PX, _ICON_PX, 1), dtype=np.uint8)
    if crop.shape[:2] != (_ICON_PX, _ICON_PX):
        crop = cv2.resize(crop, (_ICON_PX, _ICON_PX), interpolation=cv2.INTER_AREA).reshape(_ICON_PX, _ICON_PX, -1)
    return crop


def _line_runs(filled: np.ndarray) -> list[tuple[int, int]]:
    runs, start = [], None
    for i, f in enumerate([*filled.tolist(), False]):
        if f and start is None:
            start = i
        elif not f and start is not None:
            runs.append((start, i))
            start = None
    return runs


def _history_icon_seen(white: np.ndarray) -> bool:
    n = _ICON_PX
    rows = white[:, 10 : n - 10].mean(axis=1) > _LINE_FILL
    cols = white[10 : n - 10, :].mean(axis=0) > _LINE_FILL
    edge = 16
    top, bottom = np.flatnonzero(rows[:edge]), np.flatnonzero(rows[n - edge :]) + n - edge
    left, right = np.flatnonzero(cols[:edge]), np.flatnonzero(cols[n - edge :]) + n - edge
    if not (top.size and bottom.size and left.size and right.size):
        return False  # no white frame on all four sides
    inner = white[top[-1] + 2 : bottom[0] - 1, left[-1] + 2 : right[0] - 1]
    if inner.size == 0 or not 0.1 <= inner.mean() <= 0.45:
        return False  # an empty or a filled square is no glyph
    ih, iw = inner.shape
    bars = [r for r in _line_runs(inner[ih // 2 :, iw // 2 :].mean(axis=1) > _LINE_FILL) if 3 <= r[1] - r[0] <= 9]
    return len(bars) == 3 and _clock_seen(inner)


def _clock_seen(inner: np.ndarray) -> bool:
    ih, iw = inner.shape
    cy, cx = _CLOCK_CENTRE[0] * ih, _CLOCK_CENTRE[1] * iw
    yy, xx = np.mgrid[0:ih, 0:iw]
    radius = np.hypot(yy - cy, xx - cx) / iw
    angle = (np.degrees(np.arctan2(yy - cy, xx - cx)) + 360) % 360  # 0 = right, 90 = down
    arc_band = (radius >= _CLOCK_ARC_RADII[0]) & (radius <= _CLOCK_ARC_RADII[1])
    arc = [  # every 10 degrees outside the lower-right quarter has white on the arc
        inner[arc_band & (np.abs((angle - a + 180) % 360 - 180) <= 5)].any() for a in range(100, 360, 10)
    ]
    up = inner[int(cy - 0.25 * ih) : int(cy - 0.05 * ih), int(cx - 0.06 * iw) : int(cx + 0.06 * iw) + 1]
    left = inner[int(cy - 0.04 * ih) : int(cy + 0.04 * ih) + 1, int(cx - 0.2 * iw) : int(cx - 0.05 * iw)]
    gap = (radius >= _CLOCK_GAP_RADII[0]) & (radius <= _CLOCK_GAP_RADII[1])
    gap &= ~((angle >= 250) & (angle <= 290)) & ~((angle >= 160) & (angle <= 200))  # away from the two hands
    return bool(
        np.mean(arc) >= _CLOCK_MIN_ARC
        and up.size and up.any(axis=1).mean() >= _CLOCK_MIN_HAND
        and left.size and left.any(axis=0).mean() >= _CLOCK_MIN_HAND
        and inner[gap].mean() <= _CLOCK_MAX_GAP
    )


def tournament_history_slot_seen(frame: np.ndarray) -> bool:
    """History's own icon in its tournament slot and an empty slot beside it, on this frame."""
    icon = _slot_crop(frame, _TOURNAMENT_HISTORY_SLOT)
    beside = _slot_crop(frame, _TOURNAMENT_EMPTY_SLOT)
    return (
        _history_icon_seen(icon.min(axis=2) > _WHITE_LEVEL)
        and (beside.max(axis=2) > _WHITE_LEVEL).mean() <= _EMPTY_MAX_BRIGHT
    )


def tournament_menu_layout(frame: np.ndarray) -> Literal["tournament", "tournament_heat"] | None:
    """Which tournament icon rows this frame shows, by where History's own icon is; None when it is in neither place."""
    if tournament_history_slot_seen(frame):
        return "tournament"
    icon = _slot_crop(frame, _TOURNAMENT_HEAT_ICON_RECTS["history"])
    return "tournament_heat" if _history_icon_seen(icon.min(axis=2) > _WHITE_LEVEL) else None


def home_history_icon_seen(frame: np.ndarray) -> bool:
    """History's own clock-with-list icon in its Home right-rail slot, on this frame."""
    if frame is None or frame.ndim != 3 or frame.shape[2] != 3:
        return False
    icon = _slot_crop(frame, screens.REF_HOME_HISTORY_SLOT)
    return _history_icon_seen(icon.min(axis=2) > _WHITE_LEVEL)


@dataclass(frozen=True)
class SideMenuLayout:
    name: Literal["normal", "tournament", "tournament_heat"] | None
    exit_rect: tuple[int, int, int, int] | None  # tap-frame pixels, including margin

    def icon_rect(self, task: str) -> tuple[int, int, int, int] | None:
        """The icon's reference rect, or None if its row depends on an unreadable or unexpected layout."""
        rect = _TASK_ICON_RECTS[task]
        if self.name is None and rect[1] >= _UNVERIFIED_LOWER_Y:
            return None
        if self.name == "tournament":
            return _TOURNAMENT_ICON_RECTS.get(task, rect)
        if self.name == "tournament_heat":
            return _TOURNAMENT_HEAT_ICON_RECTS.get(task, rect)
        return rect


def read_side_menu_layout(
    frame: np.ndarray, read_lines: Callable[[np.ndarray], list[tuple[int, int, str]]],
) -> SideMenuLayout:
    """Read the Exit Battle / End Round label in a verified open Side Menu and fence its button."""
    x, y, w, h = detectors.scale_rect(detectors.REF_SIDE_MENU_COLUMN, frame.shape)
    try:
        lines = read_lines(frame[y : y + h, x : x + w])
    except ocr.ERRORS:
        return SideMenuLayout(None, None)
    label_rows = [
        y + ly
        for ly, lx, text in lines
        if 0 <= ly < h and 0 <= lx < w and " ".join(text.upper().split()) in _EXIT_LABELS
    ]
    if not label_rows:
        return SideMenuLayout(None, None)

    sy = frame.shape[0] / detectors.REF_H
    left = max(0, x - _EXIT_FENCE_PAD_PX)
    top = max(0, min(label_rows) - round(_EXIT_TOP_OFFSET_PX * sy) - _EXIT_FENCE_PAD_PX)
    bottom = min(frame.shape[0], max(label_rows) + round(_EXIT_BOTTOM_OFFSET_PX * sy) + _EXIT_FENCE_PAD_PX)
    rect = (left, top, x + w - left, bottom - top)
    if len(label_rows) == 1:
        label_y = label_rows[0] / sy
        if abs(label_y - _EXIT_NORMAL_Y) <= _EXIT_ROW_TOLERANCE_PX:
            return SideMenuLayout("normal", rect)
        if abs(label_y - _EXIT_TOURNAMENT_Y) <= _EXIT_ROW_TOLERANCE_PX:
            return SideMenuLayout(tournament_menu_layout(frame), rect)
    return SideMenuLayout(None, rect)


def _pt_in_rect(pt: tuple[int, int], rect: tuple[int, int, int, int]) -> bool:
    x, y, w, h = rect
    return x <= pt[0] <= x + w and y <= pt[1] <= y + h


# --- A full-screen reveal's own way out: its OK or SKIP, wherever it reads ----------------------------------------
# Live 2026-12-10 21:21: claiming the free relic opened "New Rare Relic" / "Hot Chocolate" with SKIP top right and an
# OK button below, no return bar; nothing knew it, so the screen held. Any such sparse reveal is left by its own OK
# (or SKIP), tapped on the label read, never on a screen that shows anything to spend, claim or decide.
_REVEAL_OK_RE = re.compile(r"^\s*[O0]K\s*$", re.IGNORECASE)
_REVEAL_SKIP_RE = re.compile(r"^\s*SKIP\s*$", re.IGNORECASE)
# A gem prize as a reveal shows it ("50 GEMS", "+1,000 Gems"): a number and the word alone, nothing else on the line
_REVEAL_GEM_PRIZE_RE = re.compile(r"\+?\s*\d[\d,.]*\s*[KMBTQ]?\s*GEMS?", re.IGNORECASE)
# Another button, a decision, a currency or an end-of-run screen: never a reveal's to dismiss
_REVEAL_REFUSE_RE = re.compile(
    r"(CANCEL|CONFIRM|\bYES\b|\bNO\b|RETRY|\bHOME\b|BATTLE|RETURN|CLAIM|\bBUY\b|PRICE|COST|\bSPEND|PURCHASE|"
    r"MEDAL|STONES?\b|\bSHOP\b|TOURNAMENT|\?)",
    re.IGNORECASE,
)
_REVEAL_MAX_LINES = 8
_REF_REVEAL_TAP = (160, 80)  # the tap rect around the label's centre: inside the smallest such button (SKIP, 236x86)


class RevealDismiss(NamedTuple):
    label: str  # "OK" / "0K" / "SKIP" as read
    rect: tuple[int, int, int, int]  # the tap rect, centred on that label
    title: str
    title_box: tuple[int, int, int, int]  # must read the same on a later frame


def reveal_dismiss(lines: list[tuple[int, int, str]], frame_shape: tuple[int, ...]) -> RevealDismiss | None:
    """A sparse full-screen reveal's OK (preferred: it closes) or SKIP, or None.

    Every full-screen reveal in the game (chest, Store gift, ticket, relic) shows SKIP in its top-right button: exactly
    one SKIP read inside `REF_REWARD_SKIP_BUTTON` anchors it, so an OK-only dialog never matches. At most
    `_REVEAL_MAX_LINES` lines of text, at least one besides the buttons (a read that caught only a bright button is
    blind); at most one OK; nothing denylisted, offered, priced (any currency) or dangerous (a bare gem prize inside the
    prize band is the item won); no other button, currency, return bar, question or end-of-run screen; and every press
    the tapper can make in the tap rect clear of every forbidden rect."""
    texts = [(ly, lx, t.strip()) for ly, lx, t in lines if (t or "").strip()]
    if not texts or len(texts) > _REVEAL_MAX_LINES:
        return None
    oks = [ln for ln in texts if _REVEAL_OK_RE.match(ln[2])]
    skips = [ln for ln in texts if _REVEAL_SKIP_RE.match(ln[2])]
    skip_button = detectors.scale_rect(REF_REWARD_SKIP_BUTTON, frame_shape)
    if len(oks) > 1 or len(skips) != 1:
        return None
    if not screens.box_inside(screens.ocr_label_box(skips[0][0], skips[0][1], skips[0][2], frame_shape), skip_button):
        return None
    band = detectors.scale_rect(REF_REWARD_PRIZE_BAND, frame_shape)
    others = [ln for ln in texts if ln not in oks and ln not in skips]
    if not others:
        return None
    for ly, lx, t in others:
        if _REVEAL_REFUSE_RE.search(t) or _DANGER_RE.search(t) or screens._has_price(t):
            return None
        if screens.is_refusal_text(t) and not (
            _REVEAL_GEM_PRIZE_RE.fullmatch(t) and screens.box_inside(screens.ocr_label_box(ly, lx, t, frame_shape), band)
        ):
            return None
    ly, lx, label = (oks or skips)[0]
    bx, by, bw, bh = screens.ocr_label_box(ly, lx, label, frame_shape)
    sx, sy = frame_shape[1] / float(detectors.REF_W), frame_shape[0] / float(detectors.REF_H)
    w, h = int(round(_REF_REVEAL_TAP[0] * sx)), int(round(_REF_REVEAL_TAP[1] * sy))
    rect = (bx + bw // 2 - w // 2, by + bh // 2 - h // 2, w, h)
    # Every tap point keeps the inset (detectors.sample_interior_point clamps it to a quarter of a small rect); jitter
    # and drift move the press at most `reach` from it
    reach, ix, iy = TAP_JITTER_PX + TAP_DRIFT_PX, min(16, w // 4), min(16, h // 4)
    px0, py0, px1, py1 = rect[0] + ix - reach, rect[1] + iy - reach, rect[0] + rect[2] - ix + reach, rect[1] + rect[3] - iy + reach
    for raw in (REF_FORBIDDEN_STORE, REF_FORBIDDEN_EXIT, REF_FORBIDDEN_GUILD_LEAVE, REF_FORBIDDEN_GUILD_STORE):
        fx, fy, fw, fh = detectors.scale_rect(raw, frame_shape)
        if px0 < fx + fw and fx < px1 and py0 < fy + fh and fy < py1:
            return None
    if rect[0] < 0 or rect[1] < 0 or rect[0] + rect[2] > frame_shape[1] or rect[1] + rect[3] > frame_shape[0]:
        return None
    ty, tx, title = max(others, key=lambda ln: len(ln[2]))
    return RevealDismiss(label, rect, title, screens.ocr_label_box(ty, tx, title, frame_shape))


# --- The reveal the Holiday Login Calendar's CLAIM opens --------------------------------------------------------------
_CALENDAR_PRIZE_RE = re.compile(r"\+?\d[\d,]*\s+[A-Z]+(?:\s+[A-Z]+)?", re.IGNORECASE)  # "150 GEMS", "25 AD TICKETS"


def prize_reveal(
    lines: list[tuple[int, int, str]], frame_shape: tuple[int, ...], prize_re: re.Pattern[str],
) -> tuple[tuple[int, int, str], tuple[int, int, str]] | None:
    """The (prize, CLAIM) lines of a SKIP / prize / CLAIM reveal: exactly those three, each in its place, no other text."""
    texts = [(ly, lx, " ".join(t.split())) for ly, lx, t in lines if (t or "").strip()]

    def only(pattern: re.Pattern[str], ref: tuple[int, int, int, int]) -> tuple[int, int, str] | None:
        rect = detectors.scale_rect(ref, frame_shape)
        hits = [ln for ln in texts if pattern.fullmatch(ln[2]) and screens.box_inside(screens.ocr_label_box(*ln, frame_shape), rect)]
        return hits[0] if len(hits) == 1 else None

    skip = only(_REVEAL_SKIP_RE, REF_REWARD_SKIP_BUTTON)
    prize = only(prize_re, REF_REWARD_PRIZE_BAND)
    claim = only(screens.STORE_CLAIM_RE, screens.REF_STORE_REVEAL_CLAIM)
    return (prize, claim) if len(texts) == 3 and skip and prize and claim else None


def calendar_reveal(lines: list[tuple[int, int, str]], frame_shape: tuple[int, ...]) -> screens.Screen | None:
    """The reward reveal after nav's own calendar CLAIM, by its one way out: CLAIM when the screen reads exactly SKIP,
    one "N THINGS" prize and CLAIM, each in its place (the Store gift and free ticket reveals' layout), else the OK or
    SKIP `reveal_dismiss` accepts (a relic's). Nav asks only right after that CLAIM."""
    reveal = prize_reveal(lines, frame_shape, _CALENDAR_PRIZE_RE)
    if reveal is not None and not screens.has_currency_price(reveal[0][2]):
        label, rect, title = "CLAIM", detectors.scale_rect(screens.REF_STORE_REVEAL_CLAIM, frame_shape), reveal[0][2]
    elif (found := reveal_dismiss(lines, frame_shape)) is not None:
        label, rect, title = found.label, found.rect, found.title
    else:
        return None
    target = screens.Target("dismiss", rect, label, ("holiday_calendar", *screens.CALENDAR_LEAVES_TO))
    if not screens.validate_target("calendar_reveal", target, frame_shape):
        return None
    return screens.Screen("calendar_reveal", {"prize": title}, {"dismiss": target})
