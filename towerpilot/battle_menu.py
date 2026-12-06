"""Compatibility facade re-exporting `towerpilot.routines.*` symbols (never copies)."""
from __future__ import annotations

# flake8: noqa: F401
from towerpilot.input import TAP_DRIFT_PX
from towerpilot.routines.constants import _MAX_FAILURES
from towerpilot.routines.daily import (
    _CHEST_UNLOCKED_GLOW_MIN,
    _unlocked_glow_ratio,
    detect_daily_missions_claimables,
)
from towerpilot.routines.engine import (
    _HOME_RAIL_ENTRY,
    _HOME_TAP_MARGIN_PX,
    _TASK_LABELS,
    HOME_ENTRY_TASKS,
    VALID_TASKS,
    BattleMenuRoutine,
)
from towerpilot.routines.event import detect_event_claim_button, detect_event_mission_claims
from towerpilot.routines.geometry import (
    _TASK_ICON_RECTS,
    REF_FORBIDDEN_EXIT,
    REF_FORBIDDEN_GUILD_LEAVE,
    REF_FORBIDDEN_GUILD_STORE,
    REF_FORBIDDEN_STORE,
    REF_OVERLAY_HEADER,
    REF_REWARD_SKIP_BUTTON,
)
from towerpilot.routines.guild import detect_guild_claimables
from towerpilot.routines.history import BattleHistoryStore, parse_battle_history_page
from towerpilot.routines.vision import _home_tap_fit
