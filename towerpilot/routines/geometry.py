"""Battle Side Menu geometry and every forbidden rect: the single definition the engine,
detectors and workers import (1080x2560 reference)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Literal

import numpy as np

from towerpilot import detectors, ocr, screens
from towerpilot.input import TAP_DRIFT_PX, TAP_JITTER_PX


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


# Positive pixel evidence for the tournament History icon (no image templates: fractions measured on a live frame,
# 2026-12-02): its slot holds an icon (History 0.394 bright; other icons 0.34-0.43) and the slot to its left is
# empty (0.000), where the normal layout has the Exit Battle button's left end (0.189).
_TOURNAMENT_HISTORY_SLOT = _TOURNAMENT_ICON_RECTS["history"]
_TOURNAMENT_EMPTY_SLOT = (REF_MENU_HISTORY[0], _TOURNAMENT_HISTORY_SLOT[1], *REF_MENU_HISTORY[2:])
_SLOT_BRIGHT_LEVEL = 150
_ICON_MIN_BRIGHT = 0.25
_EMPTY_MAX_BRIGHT = 0.02


def _bright_fraction(frame: np.ndarray, rect: tuple[int, int, int, int]) -> float:
    x, y, w, h = detectors.scale_rect(rect, frame.shape)
    crop = frame[y : y + h, x : x + w]
    if crop.size == 0:
        return 0.0
    grey = crop.max(axis=2) if crop.ndim == 3 else crop
    return float((grey > _SLOT_BRIGHT_LEVEL).mean())


def tournament_history_slot_seen(frame: np.ndarray) -> bool:
    """An icon in the tournament History slot and an empty slot beside it, on this frame."""
    return (
        _bright_fraction(frame, _TOURNAMENT_HISTORY_SLOT) >= _ICON_MIN_BRIGHT
        and _bright_fraction(frame, _TOURNAMENT_EMPTY_SLOT) <= _EMPTY_MAX_BRIGHT
    )


@dataclass(frozen=True)
class SideMenuLayout:
    name: Literal["normal", "tournament"] | None
    exit_rect: tuple[int, int, int, int] | None  # tap-frame pixels, including margin

    def icon_rect(self, task: str) -> tuple[int, int, int, int] | None:
        """The icon's reference rect, or None if its row depends on an unreadable or unexpected layout."""
        rect = _TASK_ICON_RECTS[task]
        if self.name is None and rect[1] >= _UNVERIFIED_LOWER_Y:
            return None
        if self.name == "tournament":
            return _TOURNAMENT_ICON_RECTS.get(task, rect)
        return rect


def read_side_menu_layout(
    frame: np.ndarray, read_lines: Callable[[np.ndarray], list[tuple[int, int, str]]],
) -> SideMenuLayout:
    """Read the Exit Battle label in a verified open Side Menu and fence its button."""
    x, y, w, h = detectors.scale_rect(detectors.REF_SIDE_MENU_COLUMN, frame.shape)
    try:
        lines = read_lines(frame[y : y + h, x : x + w])
    except ocr.ERRORS:
        return SideMenuLayout(None, None)
    label_rows = [
        y + ly
        for ly, lx, text in lines
        if 0 <= ly < h and 0 <= lx < w and " ".join(text.upper().split()) == "EXIT BATTLE"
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
            return SideMenuLayout("tournament", rect)
    return SideMenuLayout(None, rect)


def _pt_in_rect(pt: tuple[int, int], rect: tuple[int, int, int, int]) -> bool:
    x, y, w, h = rect
    return x <= pt[0] <= x + w and y <= pt[1] <= y + h
