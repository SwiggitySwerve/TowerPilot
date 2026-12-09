"""Literal snapshot of the hand-synced routine tables.

Every expectation lives in the one module-level EXPECTED structure below, typed in by hand and never imported from
the code under test; a future routine edits EXPECTED and nothing else in this file. Tables pinned, with their source:

- battle_menu.VALID_TASKS, battle_menu._HOME_RAIL_ENTRY, battle_menu.HOME_ENTRY_TASKS, battle_menu._TASK_LABELS,
  battle_menu._TASK_ICON_RECTS (every rect value)
- collector.ROUTINE_PATHS (full dict) and collector._ROUTINE_REFUSALS (templates)
- the exact refusal message per task and reason (GemCollector._routine_decision; the label is the routine's own
  label, the same one the rows show)
- GemCollector._auto_routine_next_at offsets relative to construction
- GemCollector._auto_schedule() order, enabled flags and interval seconds (defaults, and every interval at the minimum 5)
- GemCollector.battle_menu_status()["next_auto_sec"] key set
- GemCollector.status()["routines"] scalar keys and defaults
- config.DEFAULT_CONFIG["routines"]
- app._ROUTINES_KEYS
"""
from __future__ import annotations

import time

from app import _ROUTINES_KEYS
from towerpilot import battle_menu, collector as collector_mod
from towerpilot.config import DEFAULT_CONFIG
from tests.support.fakes import make_collector

EXPECTED = {
    "valid_tasks": ("history", "cards", "modules", "daily_quests", "guild_rewards", "event_missions", "store_gift"),
    "home_rail_entry": {
        "event_missions": ("event", "EVENT"),
        "guild_rewards": ("guild", "GUILD"),
        "daily_quests": ("daily", "DAILY"),
        "store_gift": ("store", "STORE"),
        "history": ("history", "HISTORY"),
    },
    "home_entry_tasks": ("event_missions", "guild_rewards", "daily_quests", "store_gift", "history"),
    "task_labels": {
        "history": "Battle History",
        "cards": "Cards",
        "modules": "Modules",
        "daily_quests": "Daily Quests",
        "guild_rewards": "Guild Rewards",
        "event_missions": "Event Missions",
        "store_gift": "Store Gift",
    },
    "task_icon_rects": {
        "history": (864, 544, 92, 92),
        "cards": (864, 229, 92, 92),
        "modules": (969, 334, 92, 92),
        "daily_quests": (864, 124, 92, 92),
        "guild_rewards": (969, 544, 92, 92),
        "event_missions": (864, 439, 92, 92),
        "store_gift": (872, 22, 76, 82),
    },
    "routine_paths": {
        "history": {"battle": "battle_menu", "home": "home_menu"},
        "cards": {"battle": "battle_menu", "home": "scan"},
        "modules": {"battle": "battle_menu", "home": "scan"},
        "daily_quests": {"battle": "battle_menu", "home": "home_menu"},
        "guild_rewards": {"battle": "battle_menu", "home": "home_menu"},
        "event_missions": {"battle": "battle_menu", "home": "home_menu"},
        "store_gift": {"battle": "battle_menu", "home": "home_menu"},
    },
    "routine_refusals": {
        "harvesting_off": "Turn Gem Harvesting ON before running a routine",
        "setup_test_active": "Cannot run a routine while a Setup Test is active",
        "routine_active": "Another Battle Menu routine is already running",
        "scan_running": "An inventory scan is already running",
        "battle_only": "{label} runs only from the battle side menu; start it during a live battle",
        "not_home": "{label} runs off-battle only from the Home screen; open Home and try again",
        "nav_owns_screen": "Cannot start {label} while Run Flow is navigating; try again in a moment",
        "home_ad_pending": "Cannot start {label} while the Home Ad Gem is being collected; try again in a moment",
        "user_active": "Paused while you are using the game; {label} can run once the battle or Home is back",
    },
    "refusal_messages": {
        "history": {
            "harvesting_off": "Turn Gem Harvesting ON before running a routine",
            "setup_test_active": "Cannot run a routine while a Setup Test is active",
            "routine_active": "Another Battle Menu routine is already running",
            "scan_running": "An inventory scan is already running",
            "not_home": "Battle History runs off-battle only from the Home screen; open Home and try again",
        },
        "cards": {
            "harvesting_off": "Turn Gem Harvesting ON before running a routine",
            "setup_test_active": "Cannot run a routine while a Setup Test is active",
            "routine_active": "Another Battle Menu routine is already running",
            "scan_running": "An inventory scan is already running",
        },
        "modules": {
            "harvesting_off": "Turn Gem Harvesting ON before running a routine",
            "setup_test_active": "Cannot run a routine while a Setup Test is active",
            "routine_active": "Another Battle Menu routine is already running",
            "scan_running": "An inventory scan is already running",
        },
        "daily_quests": {
            "harvesting_off": "Turn Gem Harvesting ON before running a routine",
            "setup_test_active": "Cannot run a routine while a Setup Test is active",
            "routine_active": "Another Battle Menu routine is already running",
            "scan_running": "An inventory scan is already running",
            "not_home": "Daily Quests runs off-battle only from the Home screen; open Home and try again",
        },
        "guild_rewards": {
            "harvesting_off": "Turn Gem Harvesting ON before running a routine",
            "setup_test_active": "Cannot run a routine while a Setup Test is active",
            "routine_active": "Another Battle Menu routine is already running",
            "scan_running": "An inventory scan is already running",
            "not_home": "Guild Rewards runs off-battle only from the Home screen; open Home and try again",
        },
        "event_missions": {
            "harvesting_off": "Turn Gem Harvesting ON before running a routine",
            "setup_test_active": "Cannot run a routine while a Setup Test is active",
            "routine_active": "Another Battle Menu routine is already running",
            "scan_running": "An inventory scan is already running",
            "not_home": "Event Missions runs off-battle only from the Home screen; open Home and try again",
        },
        "store_gift": {
            "harvesting_off": "Turn Gem Harvesting ON before running a routine",
            "setup_test_active": "Cannot run a routine while a Setup Test is active",
            "routine_active": "Another Battle Menu routine is already running",
            "scan_running": "An inventory scan is already running",
            "not_home": "Store Gift runs off-battle only from the Home screen; open Home and try again",
        },
    },
    # first-run auto offsets in seconds after construction
    "auto_next_at_offsets": {"history": 60.0, "daily_quests": 90.0, "guild_rewards": 120.0, "event_missions": 150.0, "store_gift": 180.0},
    # (task, enabled, interval sec) in priority order
    "auto_schedule_default": (
        ("history", False, 3600.0),
        ("daily_quests", False, 1800.0),
        ("guild_rewards", False, 3600.0),
        ("event_missions", False, 1800.0),
        ("store_gift", False, 3600.0),
    ),
    "auto_schedule_min_interval": (
        ("history", True, 300.0),
        ("daily_quests", True, 300.0),
        ("guild_rewards", True, 300.0),
        ("event_missions", True, 300.0),
        ("store_gift", True, 300.0),
    ),
    "next_auto_sec_keys": {"history", "daily_quests", "guild_rewards", "event_missions", "store_gift"},
    "status_routines_scalars": {
        "auto_sync_history": False,
        "auto_claim_daily": False,
        "auto_claim_guild": False,
        "auto_claim_event": False,
        "auto_claim_store": False,
        "history_interval_min": 60,
        "daily_interval_min": 30,
        "guild_interval_min": 60,
        "event_interval_min": 30,
        "store_interval_min": 60,
    },
    "default_config_routines": {
        "auto_sync_history": False,
        "auto_claim_daily": False,
        "auto_claim_guild": False,
        "auto_claim_event": False,
        "auto_claim_store": False,
        "history_interval_min": 60,
        "daily_interval_min": 30,
        "guild_interval_min": 60,
        "event_interval_min": 30,
        "store_interval_min": 60,
    },
    "app_routines_keys": {
        "auto_sync_history",
        "auto_claim_daily",
        "auto_claim_guild",
        "auto_claim_event",
        "auto_claim_store",
        "history_interval_min",
        "daily_interval_min",
        "guild_interval_min",
        "event_interval_min",
        "store_interval_min",
    },
}

_MIN_INTERVAL_CFG = {
    "routines": {
        "auto_sync_history": True,
        "auto_claim_daily": True,
        "auto_claim_guild": True,
        "auto_claim_event": True,
        "auto_claim_store": True,
        "history_interval_min": 5,
        "daily_interval_min": 5,
        "guild_interval_min": 5,
        "event_interval_min": 5,
        "store_interval_min": 5,
    }
}


def test_battle_menu_tables_match_literals():
    assert battle_menu.VALID_TASKS == EXPECTED["valid_tasks"]
    assert battle_menu._HOME_RAIL_ENTRY == EXPECTED["home_rail_entry"]
    assert battle_menu.HOME_ENTRY_TASKS == EXPECTED["home_entry_tasks"]
    assert battle_menu._TASK_LABELS == EXPECTED["task_labels"]
    assert battle_menu._TASK_ICON_RECTS == EXPECTED["task_icon_rects"]
    for task, rect in EXPECTED["task_icon_rects"].items():
        assert battle_menu._TASK_ICON_RECTS[task] == rect


def test_collector_tables_match_literals():
    assert collector_mod.ROUTINE_PATHS == EXPECTED["routine_paths"]
    assert collector_mod._ROUTINE_REFUSALS == EXPECTED["routine_refusals"]


def test_refusal_messages_use_the_one_routine_label():
    # One label everywhere (user decision 2026-11-30): refusal messages read the same label the rows show
    for task, by_reason in EXPECTED["refusal_messages"].items():
        for reason in ("battle_only", "not_home"):
            if reason in by_reason:
                label = EXPECTED["task_labels"][task]
                assert by_reason[reason] == EXPECTED["routine_refusals"][reason].format(label=label)


def _decision_for(task: str, reason: str) -> dict:
    col, _ = make_collector()
    col.running = reason != "harvesting_off"
    if reason == "setup_test_active":
        col._setup_tester.active = True
    elif reason == "routine_active":
        col._battle_menu.active = True
    elif reason == "scan_running":
        col._scanner.running = True
    # battle_only: off-battle on a task with no Home path; not_home: off-battle, Home not confirmed
    on_hud = reason not in ("battle_only", "not_home")
    return col._routine_decision(task, on_hud, lambda: False)


def test_refusal_message_for_every_task_and_reason():
    seen = 0
    for task, by_reason in EXPECTED["refusal_messages"].items():
        for reason, message in by_reason.items():
            dec = _decision_for(task, reason)
            assert dec["available"] is False
            assert dec["reason"] == reason, (task, reason)
            assert dec["message"] == message, (task, reason)
            seen += 1
    assert seen == 33


def test_auto_routine_offsets_relative_to_construction():
    before = time.monotonic()
    col, _ = make_collector()
    after = time.monotonic()
    offsets = EXPECTED["auto_next_at_offsets"]
    assert set(col._auto_routine_next_at) == set(offsets)
    for task, off in offsets.items():
        due = col._auto_routine_next_at[task]
        assert before + off <= due <= after + off, task


def test_auto_schedule_default_and_minimum_interval():
    col, _ = make_collector()
    assert col._auto_schedule() == EXPECTED["auto_schedule_default"]
    col, _ = make_collector(_MIN_INTERVAL_CFG)
    assert col._auto_schedule() == EXPECTED["auto_schedule_min_interval"]


def test_next_auto_sec_key_set():
    col, _ = make_collector()
    assert set(col.battle_menu_status()["next_auto_sec"]) == EXPECTED["next_auto_sec_keys"]


def test_status_routines_scalar_defaults():
    col, _ = make_collector()
    routines = col.status()["routines"]
    scalars = {k: v for k, v in routines.items() if k not in ("availability", "catalog", "claim_queue", "claim_all_active")}
    assert scalars == EXPECTED["status_routines_scalars"]
    assert "availability" in routines
    assert routines["claim_queue"] == [] and routines["claim_all_active"] is False


def test_config_and_app_routine_keys():
    assert DEFAULT_CONFIG["routines"] == EXPECTED["default_config_routines"]
    assert _ROUTINES_KEYS == frozenset(EXPECTED["app_routines_keys"])
