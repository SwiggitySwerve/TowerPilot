"""A dialog or purchase prompt over an Event / Guild / Daily Missions / Battle History screen, from its full-frame text.

One check for everything that may tap such a screen's return bar: the bar can still be read through a dialog's dim.
"""
from __future__ import annotations

import re

from towerpilot import detectors, screens
from towerpilot.routines import daily, event

PROMPT_OVERLAYS = frozenset({"event", "guild", "daily", "history"})  # the screens whose own text these rules know


def prompt_over(overlay: str, lines: list[tuple[int, int, str]], frame_shape: tuple[int, ...]) -> str | None:
    """The text of a dialog over a readable overlay, which blocks a drag and the return bar behind it; or None."""
    offer = next((t for _, _, t in lines if screens.has_modal_offer_text([t])), None)
    if offer is not None:
        return offer
    sx, sy = frame_shape[1] / detectors.REF_W, frame_shape[0] / detectors.REF_H
    chest_lo, chest_hi = daily.chest_band(sy)
    for y, x, text in lines:
        label = text.strip().upper()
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
