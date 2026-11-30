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

# Compatibility facade: every name below is re-exported (never copied) from its defining routines module.
# flake8: noqa: F401
from towerpilot.input import TAP_DRIFT_PX, TAP_JITTER_PX
from towerpilot.routines.daily import (
    _CHEST_ART_GREY_MIN,
    _CHEST_CLAIMED_GREEN_MIN,
    _COMPLETED_RE,
    _chest_artwork_ratio,
    _white_lock_ratio,
    detect_daily_missions_claimables,
)
from towerpilot.routines.event import (
    _EVT_BTN_BORDER_PX,
    _EVT_BTN_FILL_MAX_BGR,
    _EVT_BTN_GLOW_HSV,
    _EVT_BTN_H,
    _EVT_BTN_MIN_GLOW_COLS,
    _EVT_BTN_MIN_SOLIDITY,
    _EVT_BTN_W,
    _EVT_CLAIM_RE,
    _EVT_PURCHASE_RE,
    _EVT_SETTLE_CHECKS,
    _EVT_STAGE_RE,
    _EVT_VERIFY_CHECKS,
    _MAX_EVT_PAGES,
    _MAX_EVT_TOP_SWIPES,
    _REF_EVT_BUY_GUARD_PX,
    _REF_EVT_CLAIM_LX,
    _REF_EVT_LIST_Y,
    _REF_EVT_MEDALS_BOX,
    _REF_EVT_SWIPE_X,
    detect_event_claim_button,
    detect_event_mission_claims,
)
from towerpilot.routines.geometry import (
    _TASK_ICON_RECTS,
    REF_FORBIDDEN_EXIT,
    REF_FORBIDDEN_GUILD_LEAVE,
    REF_FORBIDDEN_GUILD_STORE,
    REF_FORBIDDEN_STORE,
    REF_MENU_CARDS,
    REF_MENU_CLOSE,
    REF_MENU_DAILY,
    REF_MENU_EVENT,
    REF_MENU_GUILD,
    REF_MENU_HISTORY,
    REF_MENU_MODULES,
    REF_OVERLAY_HEADER,
    REF_RETURN_BAR,
    REF_REWARD_DISMISS_PT,
    REF_REWARD_SKIP_BUTTON,
    _pt_in_rect,
)
from towerpilot.routines.guild import _CONTRIB_RE, _GUILD_CHEST_X_BY_THRESHOLD, detect_guild_claimables
from towerpilot.routines.history import (
    _CELLS_RE,
    _COINS_RE,
    _CPH_RE,
    _DATE_RE,
    _TIER_RE,
    _WAVE_RE,
    DEFAULT_HISTORY_PATH,
    BattleHistoryStore,
    _date_sort_key,
    history_entry_key,
    parse_battle_history_page,
)
from towerpilot.routines.vision import (
    _DANGER_OVERLAY_RE,
    _clean_amount,
    _estimate_token_center_x,
    _find_green_claim_buttons,
    _green_checkmark_ratio,
    _has_dangerous_overlay_text,
)
from towerpilot.routines.constants import (
    _MAX_CLAIMS_PER_RUN,
    _MAX_FAILURES,
    _MAX_RETURN_ATTEMPTS,
    _MAX_SCROLL_PAGES,
    _STEP_DELAY_SEC,
)
from towerpilot.routines.engine import (
    _HOME_RAIL_ENTRY,
    _HOME_TAP_MARGIN_PX,
    _TASK_LABELS,
    HOME_ENTRY_TASKS,
    VALID_TASKS,
    WORKERS,
    BattleMenuRoutine,
)
from towerpilot.routines.modules import (
    _MAX_MOD_INV_PAGES,
    _MAX_MOD_INV_TAPS,
    _MAX_MOD_INV_TOP_SWIPES,
    _MOD_INV_STALL_MAD,
    _MOD_STEP_DELAY_SEC,
    _REF_MOD_BUY_Y,
    _REF_MOD_CLOSE_X_MIN,
    _REF_MOD_CLOSE_Y,
    _REF_MOD_INV_ROI,
    _REF_MOD_INV_X,
    _REF_MOD_INV_Y,
    _REF_MOD_SAFE_DISMISS,
    _REF_MOD_SLOT_X,
    _REF_MOD_SLOT_Y,
)
from towerpilot.routines.vision import _home_tap_fit
