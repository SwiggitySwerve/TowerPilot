"""Battle Side Menu geometry and every forbidden rect: the single definition the engine,
detectors and workers import (1080x2560 reference)."""
from __future__ import annotations

from towerpilot import screens



# Pixel-verified 1080x2560 Battle Side Menu icon rects (x, y, w, h)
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



def _pt_in_rect(pt: tuple[int, int], rect: tuple[int, int, int, int]) -> bool:
    x, y, w, h = rect
    return x <= pt[0] <= x + w and y <= pt[1] <= y + h
