"""A dialog or purchase prompt over a screen left by its return bar, from its full-frame text.

One check for everything that may tap such a screen's return bar: the bar can still be read through a dialog's dim.
"""
from __future__ import annotations

import re

from towerpilot import detectors, screens
from towerpilot.routines import daily, event

PROMPT_OVERLAYS = frozenset({"event", "guild", "daily", "history"})  # the screens whose own text these rules know


# Guild's Chat tab: its composer line at the bottom, and the column every sender and message starts in (live 2026-12-09)
_CHAT_COMPOSER_RE = re.compile(r"^\s*TYPE\s+A\s+MESSAGE\b", re.IGNORECASE)
_REF_CHAT_COMPOSER_Y = 2250
_REF_CHAT_X = (137, 177)
_BUTTONS_ONLY_RE = re.compile(r"(?:(?:CANCEL|CONFIRM|PURCHASE|BUY|YES|NO)\s+)*(?:CANCEL|CONFIRM|PURCHASE|BUY)")
# Guild's Members list: each name has the member's role right under it, in the same column
_ROLES = frozenset({"MEMBER", "LEADER", "OFFICER"})
_REF_NAME_X = (150, 350)
_REF_NAME_TO_ROLE_Y = (40, 80)


def _guild_players_text(
    y: int, x: int, label: str, lines: list[tuple[int, int, str]], composer_y: int | None, sx: float, sy: float
) -> bool:
    """A chat message or a member's name: what players wrote ("ok", "that costs $5"), not the game."""
    if composer_y is not None and y < composer_y and _REF_CHAT_X[0] * sx <= x <= _REF_CHAT_X[1] * sx:
        return not _BUTTONS_ONLY_RE.fullmatch(label)  # a dialog's row of buttons can start in that column
    return _REF_NAME_X[0] * sx <= x < _REF_NAME_X[1] * sx and any(
        _REF_NAME_TO_ROLE_Y[0] * sy <= ry - y <= _REF_NAME_TO_ROLE_Y[1] * sy and abs(rx - x) <= 25 * sx
        and t.strip().upper() in _ROLES
        for ry, rx, t in lines
    )


def prompt_over(overlay: str, lines: list[tuple[int, int, str]], frame_shape: tuple[int, ...]) -> str | None:
    """The text of a dialog over a readable overlay, which blocks a drag and the return bar behind it; or None.
    `overlay` is the screen showing (screens.identify_rail_overlay). One whose own text can show prices (Cards, Modules,
    the Store) is only refused for an offer, or for text over the Store's bar."""
    offer = next((t for _, _, t in lines if screens.has_modal_offer_text([t])), None)
    if offer is not None:
        return offer
    sx, sy = frame_shape[1] / detectors.REF_W, frame_shape[0] / detectors.REF_H
    if overlay not in PROMPT_OVERLAYS:
        return "text over the return bar" if overlay == "store" and not screens.return_bar_clear(lines, frame_shape) else None
    composer_y = next((y for y, _, t in lines if y >= _REF_CHAT_COMPOSER_Y * sy and _CHAT_COMPOSER_RE.match(t)), None)
    chest_lo, chest_hi = daily.chest_band(sy)
    for y, x, text in lines:
        label = text.strip().upper()
        if overlay == "guild" and _guild_players_text(y, x, label, lines, composer_y, sx, sy):
            continue
        if label in {"OK", "0K", "SKIP", "NEXT", "YES", "NO"} or re.search(r"\b(CANCEL|CONFIRM|PURCHASE)\b", label):
            return text
        # Event Boost has its own price at the far right of the Missions tab, outside the scroll lane.
        if screens.has_currency_price(text) and not (
            overlay == "event" and x >= 790 * sx and 360 * sy <= y <= 1200 * sy
        ):
            return text
        # The Daily chest band has its own stricter number-only check. A dirty row cannot be scrolled.
        if overlay == "daily" and chest_lo <= y <= chest_hi:
            continue
        if screens.has_gem_price(text):
            return text
        if re.search(r"\bBUY\b", label):
            if overlay == "event" and event.completed_cards_at_top(y, x, label, lines, sx, sy):
                continue
            # Mission descriptions include "Buy 80 cards" and "Buy 1 workshop upgrades". WinRT can read the count as
            # letters ("Buy IO battle upgrades", live 2026-12-24), which the gem price check above cannot see.
            mission = overlay in ("daily", "event") and x <= 120 * sx and y >= 380 * sy
            if not (mission and re.match(r"BUY\s+[\dIOLS]+\s+(?!GEMS?\b)\w+", label)):
                return text
    return None
