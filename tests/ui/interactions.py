"""Every request the legacy dashboard SENDS, pinned as data, plus the runner that replays it.

``INTERACTIONS`` is a table of ``{panel, name, steps, expect}`` entries (``panel`` is a key of ``panels.PANELS``).
``run_interactions(dashboard, panel=None)`` loads each entry on scenario ``base`` (with the entry's overrides), runs the
steps in a real browser and compares what the page issued with ``expect``. All ``/api`` traffic is intercepted by the
harness, so nothing reaches a collector, MuMu or ADB.

Entry keys:
  scenario   deep-merged over the base scenario before load, e.g. ``{"status": {"mode": "timer"}}``
  prepare    name of a ``PREPARERS`` function that edits the loaded scenario (for data too large to write inline)
  responses  ``{"METHOD /api/path": body}`` replies for non-GET calls. A dict ``{"$status": patch}`` (also
             ``$account`` / ``$profiles``) stands for that scenario payload deep-merged with ``patch``.
  steps      actions, run in order (see ``_STEPS``)
  expect     ``requests``: the exact, ordered list of non-GET /api calls (``[]`` means nothing may be sent)
             ``gets``: GET /api calls that must appear (optional ``query`` is compared as exact key/value pairs)
             ``state``: assertions on the page after the steps (see ``_check_state``)
"""
from __future__ import annotations

import re
import time
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from playwright.sync_api import expect

from . import scenarios
from .panels import PANELS

# Call sites in app.js that the table deliberately does not drive, and why.
OMISSIONS: dict[str, str] = {
    "setup-test start": "app.js has no start call site: Setup Test starts only through POST /api/setup-test from outside the "
    "dashboard. Only its Cancel button (cancelSetupTestBtn) sends a request, and that is covered.",
    "/api/stream.mjpg": "img src for the live stream, not a user-triggered request; the harness answers it with 204.",
    "/api/metrics?format=": "the Prom / OTLP header links are plain anchors opening a new tab, not fetch calls.",
}

_DASH = "–"  # en dash used in the dashboard's validation toasts
_EM = "—"
_TOAST = "#toast"
_GUARDS = "#advancedFlowDetails > summary"
_TAB = "#sidebarTabs button[data-tab='{}']"
_SUBTAB = "#loadoutSubTabs button[data-subtab='{}']"
_MORE_RUNS_COUNT = 14


def _post(path: str, body: Any = None, method: str = "POST") -> dict[str, Any]:
    return {"method": method, "path": path, "body": body}


def _toast(text: str) -> dict[str, Any]:
    return {"sel": _TOAST, "text": text}


def _commit(sel: str, value: str, how: str = "blur") -> dict[str, Any]:
    return {"fill": sel, "value": value, "commit": how}


def _row(name: str, button: str) -> str:
    return f"#profilesList .profile-row:has(.profile-row-name[title='{name}']) button:has-text('{button}')"


def _entry(panel: str, name: str, steps: list[dict[str, Any]], expect_: dict[str, Any], **extra: Any) -> dict[str, Any]:
    assert panel in PANELS, panel
    return {"panel": panel, "name": name, "steps": steps, "expect": expect_, **extra}


def _many_runs(scenario: dict[str, Any]) -> None:
    runs = scenario["runs"]["runs"]
    scenario["runs"]["runs"] = [
        {**runs[i % len(runs)], "ts": 1768400000.0 + i * 60} for i in range(_MORE_RUNS_COUNT)
    ]


PREPARERS = {"many_runs": _many_runs}

_TIMER = {"scenario": {"status": {"mode": "timer"}}}
_GUARD_OPEN = {"click": _GUARDS}


def _routine_run(button: str, task: str, label: str) -> dict[str, Any]:
    return _entry(
        "routines",
        f"{task} Run button",
        [{"click": button}],
        {"requests": [_post("/api/routines", {"action": "run", "task": task})], "state": [_toast(f"Started {label}")]},
    )


def _routine_auto(button: str, key: str, now: bool, label: str) -> dict[str, Any]:
    word = "OFF" if now else "ON"
    return _entry(
        "routines",
        f"{key} toggle",
        [{"click": button}],
        {"requests": [_post("/api/routines", {key: not now})], "state": [_toast(f"{label} {word}")]},
    )


def _flow_toggle(button: str, key: str) -> dict[str, Any]:
    return _entry(
        "flow",
        f"{key} toggle",
        [{"click": button}],
        {"requests": [_post("/api/run-rules", {"run_flow": {key: False}})]},
    )


def _resume(reason: str, body: dict[str, Any], toast: str) -> dict[str, Any]:
    return _entry(
        "alerts",
        f"Resume hold ({reason})",
        [{"click": "#runVerdictFixBtn"}],
        {"requests": [_post("/api/run-rules", body)], "state": [_toast(toast)]},
        scenario={"status": {"run_flow": {"holding": True, "hold_reason": reason, "status": "Holding at Home"}}},
    )


def _rejected(panel: str, name: str, sel: str, value: str, message: str, restored: str, *, steps_before=()) -> dict[str, Any]:
    return _entry(
        panel,
        name,
        [*steps_before, _commit(sel, value)],
        {"requests": [], "state": [{"sel": _TOAST, "text": message, "class_contains": "error"}, {"sel": sel, "value": restored}]},
    )


def _wiki_get(**query: str) -> dict[str, Any]:
    return {"path": "/api/wiki", "query": query}


_PROFILE_DEFAULT_BODY = {
    "name": "Night Farm",
    "kind": "farm",
    "enabled": True,
    "priority": 10,
    "tier": {"mode": "current", "value": 0},
    "presets": {"cards": None, "modules": None},
    "max_runs": 0,
    "quiet_window": {"enabled": False, "from": "23:00", "until": "07:00"},
    "then": None,
}

_TIER_PUSH_EDIT_BODY = {
    "id": "tier-push",
    "name": "Tier Push",
    "kind": "push",
    "enabled": False,
    "priority": 20,
    "tier": {"mode": "highest_unlocked", "value": 0},
    "presets": {"cards": None, "modules": None},
    "max_runs": 1,
    "quiet_window": {"enabled": True, "from": "22:00", "until": "06:30"},
    "then": "farm-default",
}

_OPEN_TIER_PUSH = {"click": _row("Tier Push", "Edit")}

# No `enabled`: the Auto Tournament switch owns it, so a drawer opened before the switch moved saves no stale value
_TOURNAMENT_EDIT_BODY = {
    "id": "tournament",
    "name": "Tournament",
    "kind": "tournament",
    "priority": 30,
    "tier": {"mode": "ignore", "value": 0},
    "presets": {"cards": None, "modules": None},
    "window": {"enabled": True, "from": "18:00", "until": "20:00"},
    "max_runs": 1,
    "quiet_window": {"enabled": False, "from": "23:00", "until": "07:00"},
    "then": "farm-default",
}

_OBSERVED_ACCOUNT = {"account": {"$account": {}}, "observed": {"items": [], "screen": "home"}}
_SCAN_CANCEL = {"scan": {"running": False, "queued": False, "phase": "idle"}, "account": {"$account": {}}}
_SCAN_RUNNING = {"scan": {"running": True, "phase": "scanning", "detail": "Reading cards", "progress": "1/4"}}

INTERACTIONS: list[dict[str, Any]] = [
    # --- header ---
    _entry(
        "header",
        "Wiki button opens the drawer and loads the search index",
        [{"click": "#openWikiBtn"}],
        {"requests": [], "gets": [_wiki_get(mode="search", q="")], "state": [{"sel": "#wikiDrawer", "hidden": False}]},
    ),
    # --- stream ---
    _entry(
        "stream",
        "live tier button opens the tier wiki entry",
        [{"click": "#liveTierBtn"}],
        {
            "requests": [],
            "gets": [_wiki_get(mode="search", q="9"), _wiki_get(q="tier:9")],
            "state": [{"sel": "#wikiSearchInput", "value": "9"}],
        },
    ),
    # --- master ---
    _entry("master", "Gem Harvesting button turns harvesting off", [{"click": "#harvestBtn"}], {"requests": [_post("/api/harvest", {"running": False})]}),
    _entry("master", "mode segment switches to Timer", [{"click": "#modeSeg button[data-mode='timer']"}], {"requests": [_post("/api/harvest", {"mode": "timer"})]}),
    _entry("master", "mode segment: the active mode sends nothing", [{"click": "#modeSeg button[data-mode='ocr']"}], {"requests": []}),
    _entry("master", "Ad Gems toggle", [{"click": "#adToggleBtn"}], {"requests": [_post("/api/harvest", {"ad_gems": {"enabled": False}})]}),
    _entry("master", "Floating Gems toggle", [{"click": "#floatingToggleBtn"}], {"requests": [_post("/api/harvest", {"floating_gems": {"enabled": False}})]}),
    _entry(
        "master",
        "Ad Gems timer input, commit on blur",
        [_commit("#adTimerInput", "600")],
        {"requests": [_post("/api/harvest", {"ad_gems": {"timer_interval_sec": 600}})], "state": [_toast("Timer updated")]},
        **_TIMER,
    ),
    _entry(
        "master",
        "Floating Gems timer input, commit on Enter",
        [_commit("#floatingTimerInput", "450", "enter")],
        {"requests": [_post("/api/harvest", {"floating_gems": {"timer_interval_sec": 450}})], "state": [_toast("Timer updated")]},
        **_TIMER,
    ),
    _entry(
        "master",
        "Ad Gems timer input rejects a non-positive value",
        [_commit("#adTimerInput", "0")],
        {
            "requests": [],
            "state": [{"sel": _TOAST, "text": "Enter a positive number of seconds", "class_contains": "error"}, {"sel": "#adTimerInput", "value": "900"}],
        },
        **_TIMER,
    ),
    _entry(
        "master",
        "Floating Gems timer input rejects a non-positive value",
        [_commit("#floatingTimerInput", "-5")],
        {
            "requests": [],
            "state": [{"sel": _TOAST, "text": "Enter a positive number of seconds", "class_contains": "error"}, {"sel": "#floatingTimerInput", "value": "300"}],
        },
        **_TIMER,
    ),
    _entry(
        "master",
        "a poll response is not rendered while a POST is in flight; the POST response is rendered directly",
        [
            {"observe": ["#harvestLabel", "#modeHint"]},
            {"hold_posts": True},
            {"click": "#harvestBtn"},
            {"set_scenario": {"status": {"mode": "timer"}}},
            {"await_polls": 1},
            {
                "expect_state": [
                    {"sel": "#harvestLabel", "history_not_contains": "Gem Harvesting: OFF"},
                    {"sel": "#modeHint", "history_not_contains": "Periodic taps on fixed timer intervals"},
                ]
            },
            {"release_posts": True},
            {"expect_state": [{"sel": "#harvestLabel", "history_contains": "Gem Harvesting: OFF"}]},
        ],
        {"requests": [_post("/api/harvest", {"running": False})], "gets": [{"path": "/api/status"}]},
        responses={"POST /api/harvest": {"$status": {"running": False}}},
    ),
    # --- routines ---
    _routine_run("#runDailyBtn", "daily_quests", "Daily Quests check"),
    _routine_run("#runGuildBtn", "guild_rewards", "Guild Rewards check"),
    _routine_run("#runEventBtn", "event_missions", "Event Missions check"),
    _routine_run("#runHistoryBtn", "history", "Battle History sync"),
    _routine_run("#runCardsBtn", "cards", "Cards scan"),
    _routine_run("#runModulesBtn", "modules", "Modules scan"),
    _routine_auto("#autoClaimDailyBtn", "auto_claim_daily", True, "Auto Claim Daily Quests"),
    _routine_auto("#autoClaimGuildBtn", "auto_claim_guild", True, "Auto Claim Guild Rewards"),
    _routine_auto("#autoClaimEventBtn", "auto_claim_event", False, "Auto Claim Event Missions"),
    _routine_auto("#autoSyncHistoryBtn", "auto_sync_history", True, "Auto Sync Battle History"),
    _entry(
        "routines",
        "Claim all now",
        [{"click": "#claimAllBtn"}],
        {
            "requests": [_post("/api/routines", {"action": "claim_all"})],
            "state": [_toast("Queued 3 reward claims")],
        },
        responses={"POST /api/routines": {"status": {"$status": {}}, "claim_all": {"message": "Queued 3 reward claims"}}},
    ),
    _entry(
        "routines",
        "Daily Quests interval, commit on blur",
        [_commit("#dailyIntervalInput", "45")],
        {"requests": [_post("/api/routines", {"daily_interval_min": 45})], "state": [_toast("Daily Quests: every 45 min")]},
    ),
    _rejected("routines", "an interval below 5 is rejected client-side", "#dailyIntervalInput", "3", f"Interval must be 5{_DASH}1440 min", "30"),
    _rejected("routines", "an interval above 1440 is rejected client-side", "#dailyIntervalInput", "2000", f"Interval must be 5{_DASH}1440 min", "30"),
    _entry(
        "routines",
        "a routine's own start message becomes the toast",
        [{"click": "#runDailyBtn"}],
        {"requests": [_post("/api/routines", {"action": "run", "task": "daily_quests"})], "state": [_toast("Daily Quests started")]},
        responses={"POST /api/routines": {"$status": {}, "routine": {"message": "Daily Quests started"}}},
    ),
    # --- alerts ---
    _entry(
        "alerts",
        "Cancel on the Battle Menu routine banner",
        [{"click": "#cancelBattleMenuBtn"}],
        {"requests": [_post("/api/routines", {"action": "cancel"})], "state": [_toast("Battle Menu routine cancelled")]},
        scenario={"status": {"battle_menu": {"active": True, "detail": "Reading Battle History", "task": "history"}}},
    ),
    _entry(
        "alerts",
        "Cancel on the Setup Test banner (request shape only)",
        [{"click": "#cancelSetupTestBtn"}],
        {"requests": [_post("/api/setup-test", {"action": "cancel"})], "state": [_toast("Setup test cancelled")]},
        scenario={"status": {"setup_test": {"active": True, "phase": "running", "mode": "farm", "detail": "Setup test: wave 3"}}},
    ),
    _entry(
        "alerts",
        "Unstick now on the stuck banner",
        [{"click": "#unstickBtn"}],
        {"requests": [_post("/api/unstick", {})], "state": [_toast("Unstick requested. hold ticket_dialog released")]},
        scenario={"status": {"no_progress": "no progress for 600s: last screen nav identified home, hold ticket_dialog"}},
        responses={"POST /api/unstick": {"unstick": {"outcome": "done", "actions": ["hold ticket_dialog released"]}}},
    ),
    _entry(
        "routines",
        "Unstick before the stuck warning",
        [{"click": "#routineUnstickBtn"}],
        {"requests": [_post("/api/unstick", {"idle_only": True})], "state": [_toast("Unstick requested. Checking the screen.")]},
        responses={"POST /api/unstick": {"unstick": {"outcome": "done", "actions": []}}},
    ),
    _resume("finish_and_stop", {"finish_and_stop": False}, "Resuming auto-restart"),
    _resume("max_runs", {"action": "reset_run_count"}, f"Counter reset {_EM} resuming"),
    _resume("tier_mismatch", {"expected_tier": 0}, "Expected tier cleared"),
    _entry(
        "alerts",
        "keep running ON turns auto battle and auto retry off",
        [{"click": "#keepRunningBtn"}],
        {"requests": [_post("/api/run-rules", {"run_flow": {"auto_battle": False, "auto_retry": False}})]},
    ),
    _entry(
        "alerts",
        "keep running OFF turns auto home and auto battle on",
        [{"click": "#keepRunningBtn"}],
        {"requests": [_post("/api/run-rules", {"run_flow": {"auto_home": True, "auto_battle": True}})]},
        scenario={"status": {"run_flow": {"auto_battle": False, "auto_retry": False}}},
    ),
    _entry(
        "alerts",
        "Stop after this run",
        [{"click": "#stopAfterBtn"}],
        {"requests": [_post("/api/run-rules", {"finish_and_stop": True})], "state": [_toast("No new battle after this run")]},
    ),
    _entry(
        "alerts",
        "Keep going clears the armed hold",
        [{"click": "#stopAfterBtn"}],
        {"requests": [_post("/api/run-rules", {"finish_and_stop": False})], "state": [_toast("Hold cleared")]},
        scenario={"status": {"run_rules": {"finish_and_stop": True}}},
    ),
    _entry(
        "alerts",
        "verdict fix: Turn on Auto Re-Battle",
        [{"click": "#runVerdictFixBtn"}],
        {"requests": [_post("/api/run-rules", {"run_flow": {"auto_battle": True}})], "state": [_toast("Turn on Auto Re-Battle")]},
        scenario={
            "status": {
                "run_flow": {"auto_battle": False, "auto_retry": False},
                "run_outlook": {"code": "auto_battle_off", "route": "none", "text": "No new battle after this run: Auto Re-Battle is off", "will_start": False},
            }
        },
    ),
    _entry(
        "alerts",
        "verdict fix: Turn on Auto-Continue",
        [{"click": "#runVerdictFixBtn"}],
        {"requests": [_post("/api/profile-slot", {"auto_continue": True})], "state": [_toast("Auto-Continue on")]},
        scenario={
            "status": {
                "profile": {"next_hold": "auto_continue_off"},
                "run_outlook": {"code": "next_hold", "route": "none", "text": "No new battle after this run: next run holds (auto_continue_off)", "will_start": False},
            }
        },
    ),
    _entry(
        "alerts",
        "verdict fix: Turn on Gem Harvesting",
        [{"click": "#runVerdictFixBtn"}],
        {"requests": [_post("/api/harvest", {"running": True})], "state": [_toast("Gem Harvesting on")]},
        scenario={
            "status": {
                "running": False,
                "run_outlook": {"code": "harvest_off", "route": "none", "text": "Gem Harvesting is off", "will_start": False},
            }
        },
    ),
    # --- flow ---
    _flow_toggle("#autoHomeBtn", "auto_home"),
    _flow_toggle("#autoRetryBtn", "auto_retry"),
    _flow_toggle("#autoBattleBtn", "auto_battle"),
    _flow_toggle("#autoResumeBtn", "auto_resume"),
    _entry("flow", "Reset run counter", [{"click": "#resetRunsBtn"}], {"requests": [_post("/api/run-rules", {"action": "reset_run_count"})], "state": [_toast("Run counter reset")]}),
    _entry(
        "flow",
        "Finish Run & Hold toggle",
        [_GUARD_OPEN, {"click": "#finishStopBtn"}],
        {"requests": [_post("/api/run-rules", {"finish_and_stop": True})], "state": [_toast("Will hold at Home after this run")]},
    ),
    _entry("flow", "Quiet Window toggle", [_GUARD_OPEN, {"click": "#noStartBtn"}], {"requests": [_post("/api/run-rules", {"no_start_enabled": True})]}),
    _entry("flow", "Death Toast toggle", [_GUARD_OPEN, {"click": "#notifyDeathBtn"}], {"requests": [_post("/api/run-rules", {"notify_on_death": False})]}),
    _entry(
        "flow",
        "Expected tier, commit on blur",
        [_GUARD_OPEN, _commit("#expectedTierInput", "5")],
        {"requests": [_post("/api/run-rules", {"expected_tier": 5})], "state": [_toast("Expected tier: T5")]},
    ),
    _entry(
        "flow",
        "Expected tier, commit on Enter",
        [_GUARD_OPEN, _commit("#expectedTierInput", "7", "enter")],
        {"requests": [_post("/api/run-rules", {"expected_tier": 7})], "state": [_toast("Expected tier: T7")]},
    ),
    _entry(
        "flow",
        "Expected tier above 24 is rejected client-side",
        [_GUARD_OPEN, _commit("#expectedTierInput", "25")],
        {"requests": [], "state": [{"sel": _TOAST, "text": f"Expected tier must be 0{_DASH}24", "class_contains": "error"}, {"sel": "#expectedTierInput", "value": "0"}]},
    ),
    _entry(
        "flow",
        "Expected tier below 0 is rejected client-side",
        [_GUARD_OPEN, _commit("#expectedTierInput", "-1")],
        {"requests": [], "state": [{"sel": _TOAST, "text": f"Expected tier must be 0{_DASH}24", "class_contains": "error"}]},
    ),
    _entry(
        "flow",
        "Max runs, commit on blur",
        [_GUARD_OPEN, _commit("#maxRunsInput", "50")],
        {"requests": [_post("/api/run-rules", {"max_runs": 50})], "state": [_toast("Max runs: 50")]},
    ),
    _entry(
        "flow",
        "Max runs above 9999 is rejected client-side",
        [_GUARD_OPEN, _commit("#maxRunsInput", "10000")],
        {"requests": [], "state": [{"sel": _TOAST, "text": f"Max runs must be 0{_DASH}9999", "class_contains": "error"}, {"sel": "#maxRunsInput", "value": "0"}]},
    ),
    _entry(
        "flow",
        "Freeze alert, commit on blur",
        [_GUARD_OPEN, _commit("#freezeMinInput", "30")],
        {"requests": [_post("/api/run-rules", {"freeze_timeout_min": 30})], "state": [_toast("Freeze alert: 30m")]},
    ),
    _entry(
        "flow",
        "Freeze alert above 180 is rejected client-side",
        [_GUARD_OPEN, _commit("#freezeMinInput", "181")],
        {"requests": [], "state": [{"sel": _TOAST, "text": f"Freeze alert must be 0{_DASH}180 min", "class_contains": "error"}, {"sel": "#freezeMinInput", "value": "10"}]},
    ),
    _entry(
        "flow",
        "Quiet window start time",
        [_GUARD_OPEN, _commit("#noStartFrom", "22:30")],
        {"requests": [_post("/api/run-rules", {"no_start_from": "22:30"})], "state": [_toast("Quiet window updated")]},
        scenario={"status": {"run_rules": {"no_start_enabled": True}}},
    ),
    _entry(
        "flow",
        "Quiet window end time",
        [_GUARD_OPEN, _commit("#noStartUntil", "06:15")],
        {"requests": [_post("/api/run-rules", {"no_start_until": "06:15"})], "state": [_toast("Quiet window updated")]},
        scenario={"status": {"run_rules": {"no_start_enabled": True}}},
    ),
    # --- profiles ---
    _entry(
        "profiles",
        "Run next on an idle profile",
        [{"click": _row("Tier Push", "Run next")}],
        {"requests": [_post("/api/profiles/tier-push/activate", {"mode": "next"})], "gets": [{"path": "/api/profiles"}], "state": [_toast("Queued next: Tier Push")]},
        scenario={"profiles": {"queued_id": "tier-push"}},
        responses={"POST /api/profiles/tier-push/activate": {"status": {"$status": {}}, "store": {"$profiles": {}}}},
    ),
    _entry(
        "profiles",
        "Run again on the active profile once auto-continue is off",
        [{"click": _row("Farming", "Run again")}],
        {"requests": [_post("/api/profiles/farm-default/activate", {"mode": "next"})]},
        scenario={"status": {"profile": {"auto_continue": False}}},
    ),
    _entry(
        "profiles",
        "Cancel on the queued profile row",
        [{"click": _row("Tier Push", "Cancel")}],
        {"requests": [_post("/api/profiles/tier-push/activate", {"mode": "cancel"})], "state": [_toast("Queued profile cancelled")]},
        scenario={"status": {"profile": {"queued_id": "tier-push", "queued_name": "Tier Push"}}},
    ),
    _entry(
        "profiles",
        "Cancel on the Up next chip",
        [{"click": "#cancelQueuedBtn"}],
        {"requests": [_post("/api/profiles/tier-push/activate", {"mode": "cancel"})], "state": [_toast("Queued profile cancelled")]},
        scenario={"status": {"profile": {"queued_id": "tier-push", "queued_name": "Tier Push"}}},
    ),
    _entry(
        "profiles",
        "Auto-Continue toggle",
        [{"click": "#autoContinueBtn"}],
        {"requests": [_post("/api/profile-slot", {"auto_continue": False})], "state": [_toast("Auto-Continue OFF: holds after this run")]},
    ),
    _entry(
        "profiles",
        "Auto Tournament toggle",
        [{"click": "#autoTournamentBtn"}],
        {"requests": [_post("/api/profile-slot", {"auto_tournament": True})], "state": [_toast("Auto Tournament ON: enters each tournament once")]},
    ),
    _entry(
        "profiles",
        "Auto Tournament toggle when the server reports it on",
        [{"click": "#autoTournamentBtn"}],
        # The switch shows and flips the server's state (a tournament profile that can still run), like Auto-Continue
        {"requests": [_post("/api/profile-slot", {"auto_tournament": False})], "state": [_toast("Auto Tournament OFF")]},
        scenario={"status": {"profile": {"auto_tournament": True}}},
    ),
    # --- profile drawer ---
    _entry(
        "profile_drawer",
        "New profile with the defaults",
        [{"click": "#newProfileBtn"}, {"fill": "#profName", "value": "Night Farm"}, {"click": "#saveProfileBtn"}],
        {"requests": [_post("/api/profiles", _PROFILE_DEFAULT_BODY)], "state": [_toast("Profile created"), {"sel": "#profileDrawer", "hidden": True}]},
    ),
    _entry(
        "profile_drawer",
        "Edit a profile and save it unchanged",
        [_OPEN_TIER_PUSH, {"click": "#saveProfileBtn"}],
        {"requests": [_post("/api/profiles", _TIER_PUSH_EDIT_BODY)], "state": [_toast("Profile saved")]},
    ),
    _entry(
        "profile_drawer",
        "Editing the tournament profile leaves enabled to the Auto Tournament switch",
        [{"click": _row("Tournament", "Edit")}, {"click": "#saveProfileBtn"}],
        {"requests": [_post("/api/profiles", _TOURNAMENT_EDIT_BODY)], "state": [_toast("Profile saved")]},
    ),
    _entry(
        "profile_drawer",
        "Fixed tier and a quiet window are sent when chosen",
        [
            {"click": "#newProfileBtn"},
            {"fill": "#profName", "value": "Push 12"},
            {"select": "#profKind", "value": "push"},
            {"select": "#profTierMode", "value": "fixed"},
            {"fill": "#profTierValue", "value": "12"},
            {"select": "#profCardsPreset", "value": "Preset 2"},
            {"fill": "#profMaxRuns", "value": "3"},
            {"select": "#profThen", "value": "farm-default"},
            {"click": "#profQuietEnabledBtn"},
            {"fill": "#profQuietFrom", "value": "22:00"},
            {"click": "#saveProfileBtn"},
        ],
        {
            "requests": [
                _post(
                    "/api/profiles",
                    {
                        "name": "Push 12",
                        "kind": "push",
                        "enabled": True,
                        "priority": 20,
                        "tier": {"mode": "fixed", "value": 12},
                        "presets": {"cards": "Preset 2", "modules": None},
                        "max_runs": 3,
                        "quiet_window": {"enabled": True, "from": "22:00", "until": "07:00"},
                        "then": "farm-default",
                    },
                )
            ]
        },
    ),
    _entry(
        "profile_drawer",
        "an empty name is rejected client-side",
        [{"click": "#newProfileBtn"}, {"click": "#saveProfileBtn"}],
        {"requests": [], "state": [{"sel": _TOAST, "text": f"Name must be 1{_DASH}40 characters", "class_contains": "error"}]},
    ),
    _entry(
        "profile_drawer",
        "a priority outside 1-100 is rejected client-side",
        [{"click": "#newProfileBtn"}, {"fill": "#profName", "value": "X"}, {"fill": "#profPriority", "value": "0"}, {"click": "#saveProfileBtn"}],
        {"requests": [], "state": [{"sel": _TOAST, "text": f"Priority must be 1{_DASH}100", "class_contains": "error"}]},
    ),
    _entry(
        "profile_drawer",
        "a fixed tier above 24 is rejected client-side",
        [
            {"click": "#newProfileBtn"},
            {"fill": "#profName", "value": "X"},
            {"select": "#profTierMode", "value": "fixed"},
            {"fill": "#profTierValue", "value": "25"},
            {"click": "#saveProfileBtn"},
        ],
        {"requests": [], "state": [{"sel": _TOAST, "text": f"Fixed tier must be 1{_DASH}24", "class_contains": "error"}]},
    ),
    _entry(
        "profile_drawer",
        "max runs above 9999 is rejected client-side",
        [{"click": "#newProfileBtn"}, {"fill": "#profName", "value": "X"}, {"fill": "#profMaxRuns", "value": "10000"}, {"click": "#saveProfileBtn"}],
        {"requests": [], "state": [{"sel": _TOAST, "text": f"Max runs must be 0{_DASH}9999", "class_contains": "error"}]},
    ),
    _entry(
        "profile_drawer",
        "Reset Stats posts to the profile's reset URL with no body",
        [_OPEN_TIER_PUSH, {"click": "#resetProfileStatsBtn"}, {"click": "#confirmProfileAction"}],
        {"requests": [_post("/api/profiles/tier-push/reset")], "state": [_toast("Profile stats reset")]},
    ),
    _entry(
        "profile_drawer",
        "Delete sends DELETE on the profile URL",
        [_OPEN_TIER_PUSH, {"click": "#deleteProfileBtn"}, {"click": "#confirmProfileAction"}],
        {"requests": [_post("/api/profiles/tier-push", method="DELETE")], "state": [_toast("Profile deleted"), {"sel": "#profileDrawer", "hidden": True}]},
    ),
    _entry(
        "profile_drawer",
        "closing the drawer sends nothing",
        [_OPEN_TIER_PUSH, {"click": "#closeProfileDrawerBtn"}],
        {"requests": [], "state": [{"sel": "#profileDrawer", "hidden": True}]},
    ),
    # --- history ---
    _entry(
        "history",
        "Show more runs reveals the next batch without a request",
        [{"click": "#ledgerMoreBtn"}],
        {
            "requests": [],
            "gets": [{"path": "/api/runs"}],
            "state": [{"sel": "#ledgerCount", "text": f"12 of {_MORE_RUNS_COUNT}"}],
        },
        prepare="many_runs",
    ),
    # --- loadout ---
    _entry(
        "loadout",
        "Loadout tab refreshes the account document",
        [{"click": _TAB.format("loadout")}],
        {"requests": [], "gets": [{"path": "/api/account"}], "state": [{"sel": "#tabLoadout", "hidden": False}]},
    ),
    _entry(
        "loadout",
        "primary button on the Cards subtab starts a cards read",
        [{"click": _TAB.format("loadout")}, {"click": "#loadoutPrimaryBtn"}],
        {"requests": [_post("/api/routines", {"action": "run", "task": "cards"})], "state": [_toast("Started Cards scan")]},
    ),
    _entry(
        "loadout",
        "primary button on the Modules subtab starts a modules read",
        [{"click": _TAB.format("loadout")}, {"click": _SUBTAB.format("modules")}, {"click": "#loadoutPrimaryBtn"}],
        {"requests": [_post("/api/routines", {"action": "run", "task": "modules"})], "state": [_toast("Started Modules scan")]},
    ),
    _entry(
        "loadout",
        "primary button on the Workshop subtab observes the screen",
        [{"click": _TAB.format("loadout")}, {"click": _SUBTAB.format("workshop")}, {"click": "#loadoutPrimaryBtn"}],
        {"requests": [_post("/api/account", {"action": "observe"})], "state": [_toast("Observed 0 items (home)")]},
        responses={"POST /api/account": _OBSERVED_ACCOUNT},
    ),
    _entry(
        "loadout",
        "Clear resets the observed loadout",
        [{"click": _TAB.format("loadout")}, {"click": "#resetAccountBtn"}],
        {"requests": [_post("/api/account", {"action": "reset"})], "state": [_toast("Observed loadout cleared")]},
        responses={"POST /api/account": {"account": {"$account": {}}}},
    ),
    _entry(
        "loadout",
        "Cancel on the scan banner",
        [{"click": _TAB.format("loadout")}, {"click": "#cancelScanBtn"}],
        {"requests": [_post("/api/account", {"action": "cancel_scan"})], "state": [_toast("Scan cancelled")]},
        scenario={"status": {"scan": _SCAN_RUNNING["scan"]}},
        responses={"POST /api/account": _SCAN_CANCEL},
    ),
    _entry(
        "loadout",
        "owner filter and subtabs change page state only",
        [
            {"click": _TAB.format("loadout")},
            {"click": "#loadoutOwnerFilter button[data-filter='owned']"},
            {"click": _SUBTAB.format("uws")},
        ],
        {
            "requests": [],
            "state": [
                {"sel": "#loadoutOwnerFilter button[data-filter='owned']", "pressed": True},
                {"sel": "#loadoutOwnerFilter button[data-filter='all']", "pressed": False},
                {"sel": "#subtabUws", "hidden": False},
                {"sel": "#subtabCards", "hidden": True},
            ],
        },
    ),
    _entry(
        "loadout",
        "a preset pill toggles its highlight filter without a request",
        [{"click": _TAB.format("loadout")}, {"click": "#loadoutPresets .preset-summary-pill"}],
        {"requests": [], "state": [{"sel": "#loadoutPresets .preset-summary-pill", "pressed": True}]},
        scenario={"account": {"card_presets": {"Preset 1": ["Damage"]}}},
    ),
    # --- telemetry ---
    _entry(
        "telemetry",
        "Telemetry tab refreshes metrics",
        [{"click": _TAB.format("telemetry")}],
        {"requests": [], "gets": [{"path": "/api/metrics"}], "state": [{"sel": "#tabTelemetry", "hidden": False}]},
    ),
    _entry(
        "telemetry",
        "metrics scope toggle changes page state only",
        [{"click": _TAB.format("telemetry")}, {"click": "#metricsScopeToggle button[data-scope='session']"}],
        {
            "requests": [],
            "state": [
                {"sel": "#metricsScopeToggle button[data-scope='session']", "pressed": True},
                {"sel": "#metricsScopeToggle button[data-scope='all_time']", "pressed": False},
            ],
        },
    ),
    # --- wiki ---
    _entry(
        "wiki",
        "typing in the search box searches the index",
        [{"click": "#openWikiBtn"}, {"fill": "#wikiSearchInput", "value": "dam"}],
        {"requests": [], "gets": [_wiki_get(mode="search", q="dam")]},
    ),
    _entry(
        "wiki",
        "Enter loads the typed entry",
        [{"click": "#openWikiBtn"}, {"fill": "#wikiSearchInput", "value": "damage"}, {"press": "#wikiSearchInput", "key": "Enter"}],
        {"requests": [], "gets": [_wiki_get(q="damage")], "state": [{"sel": "#wikiTitle", "text": "Damage"}]},
    ),
    _entry(
        "wiki",
        "clicking a search result loads its entry, Refresh asks for a fresh copy",
        [{"click": "#openWikiBtn"}, {"click": "#wikiResults .wiki-chip:has-text('Damage')"}, {"click": "#wikiRefreshBtn"}],
        {"requests": [], "gets": [_wiki_get(q="card:damage"), _wiki_get(q="card:damage", refresh="1")]},
    ),
    _entry(
        "wiki",
        "a category button filters the search",
        [{"click": "#openWikiBtn"}, {"click": "#wikiCats button[data-cat='card']"}],
        {"requests": [], "gets": [_wiki_get(mode="search", q="", category="card")]},
    ),
]


def panel_names() -> list[str]:
    return list(PANELS)


def entry_id(entry: dict[str, Any]) -> str:
    return f"{entry['panel']}: {entry['name']}"


def _resolve(value: Any, scenario: dict[str, Any]) -> Any:
    if isinstance(value, dict):
        if len(value) == 1:
            ((key, patch),) = value.items()
            if key in ("$status", "$account", "$profiles"):
                return scenarios._merge(scenario[key[1:]], patch)
        return {k: _resolve(v, scenario) for k, v in value.items()}
    return value


def _load(dashboard, entry: dict[str, Any]) -> None:
    """Point the (already routed) page at a fresh copy of the base scenario with the entry's overrides."""
    scenario = scenarios.load("base")
    if entry.get("scenario"):
        scenario = scenarios._merge(scenario, entry["scenario"])
    if entry.get("prepare"):
        PREPARERS[entry["prepare"]](scenario)
    dashboard.scenario = scenario
    dashboard.posts.clear()
    dashboard.responses = {
        tuple(key.split(" ", 1)): _resolve(body, scenario) for key, body in (entry.get("responses") or {}).items()
    }


def _wait_until(page, predicate, timeout: float = 5.0) -> bool:
    """Poll predicate while letting Playwright deliver events: the sync API dispatches route and request handlers only
    inside its own calls, so a plain sleep would wait out the whole timeout for a request that already happened."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        page.wait_for_timeout(20)
    return predicate()


_OBSERVE_JS = """(selectors) => {
  window.__hist = window.__hist || {};
  for (const sel of selectors) {
    const el = document.querySelector(sel);
    const log = (window.__hist[sel] = [el.textContent.trim()]);
    new MutationObserver(() => {
      const text = el.textContent.trim();
      if (log[log.length - 1] !== text) log.push(text);
    }).observe(el, { childList: true, characterData: true, subtree: true });
  }
}"""

_HOLD_JS = """() => {
  const real = window.fetch.bind(window);
  window.__held = [];
  window.fetch = (url, opts) => {
    if (opts && opts.method === 'POST') {
      return new Promise((resolve, reject) => window.__held.push(() => real(url, opts).then(resolve, reject)));
    }
    return real(url, opts);
  };
}"""


class _Run:
    def __init__(self, dashboard) -> None:
        self.dashboard = dashboard
        self.page = dashboard.page
        self.gets: list[str] = []
        self.page.on("request", self._on_request)

    def _on_request(self, request) -> None:
        url = urlsplit(request.url)
        if request.method == "GET" and url.path.startswith("/api/") and url.path != "/api/stream.mjpg":
            self.gets.append(request.url)

    def close(self) -> None:
        self.page.remove_listener("request", self._on_request)

    def status_polls(self) -> int:
        return sum(1 for url in self.gets if urlsplit(url).path == "/api/status")

    def step(self, step: dict[str, Any]) -> None:
        page = self.page
        if "click" in step:
            page.locator(step["click"]).click()
        elif "fill" in step:
            loc = page.locator(step["fill"])
            loc.fill(step["value"])
            if step.get("commit") == "enter":
                loc.press("Enter")
            elif step.get("commit") == "blur":
                loc.blur()
        elif "select" in step:
            page.locator(step["select"]).select_option(step["value"])
        elif "press" in step:
            page.locator(step["press"]).press(step["key"])
        elif "observe" in step:
            page.evaluate(_OBSERVE_JS, step["observe"])
        elif "hold_posts" in step:
            page.evaluate(_HOLD_JS)
        elif "release_posts" in step:
            page.evaluate("() => window.__held.splice(0).forEach((release) => release())")
        elif "set_scenario" in step:
            self.dashboard.scenario = scenarios._merge(self.dashboard.scenario, step["set_scenario"])
        elif "await_polls" in step:
            target = self.status_polls() + step["await_polls"]
            page.clock.run_for(1100)
            assert _wait_until(page, lambda: self.status_polls() >= target), "no status poll was issued"
            page.wait_for_timeout(250)  # let the poll response reach (and be refused by) the page
        elif "expect_state" in step:
            self.check_state(step["expect_state"])
        else:
            raise KeyError(f"unknown step {step!r}")

    def check_state(self, checks: list[dict[str, Any]]) -> None:
        page = self.page
        for check in checks:
            loc = page.locator(check["sel"])
            if "text" in check:
                expect(loc).to_have_text(check["text"])
            if "value" in check:
                expect(loc).to_have_value(check["value"])
            if "hidden" in check:
                (expect(loc).to_be_hidden if check["hidden"] else expect(loc).to_be_visible)()
            if "pressed" in check:
                expect(loc).to_have_attribute("aria-pressed", "true" if check["pressed"] else "false")
            if "class_contains" in check:
                expect(loc).to_have_class(re.compile(check["class_contains"]))
            for key, present in (("history_contains", True), ("history_not_contains", False)):
                if key in check:
                    wanted = check[key]
                    seen = lambda: wanted in page.evaluate("(sel) => window.__hist[sel]", check["sel"])  # noqa: E731
                    if present:
                        assert _wait_until(page, seen), f"{check['sel']} never showed {wanted!r}"
                    else:
                        assert not seen(), f"{check['sel']} showed {wanted!r} while a POST was in flight"

    def check_requests(self, expected: list[dict[str, Any]]) -> None:
        want = [(r["method"], r["path"], r["body"]) for r in expected]
        _wait_until(self.page, lambda: len(self.dashboard.posts) >= len(want))
        self.page.wait_for_timeout(150)  # a request that must NOT happen needs a moment to show up
        got = [(p["method"], p["path"], p["body"]) for p in self.dashboard.posts]
        assert got == want

    def check_gets(self, expected: list[dict[str, Any]]) -> None:
        def parsed() -> list[tuple[str, dict[str, str]]]:
            return [(urlsplit(u).path, dict(parse_qsl(urlsplit(u).query, keep_blank_values=True))) for u in self.gets]

        for spec in expected:
            path, query = spec["path"], spec.get("query")
            found = lambda: any(  # noqa: E731
                p == path and (query is None or q == query) for p, q in parsed()
            )
            assert _wait_until(self.page, found), f"no GET {path} {query or ''} among {parsed()}"


def run_interaction(dashboard, entry: dict[str, Any], *, first: bool = True) -> None:
    """Load the entry on the base scenario, run its steps, then compare requests and page state with ``expect``."""
    page = dashboard.page
    if first and not dashboard.scenario:
        dashboard.install("base")
    else:
        try:
            page.evaluate("localStorage.clear()")
        except Exception:  # noqa: BLE001 - nothing loaded yet or storage blocked
            pass
    _load(dashboard, entry)
    run = _Run(dashboard)
    try:
        page.goto(dashboard.base_url + "/")
        dashboard.wait_for_render()
        for step in entry["steps"]:
            run.step(step)
        want = entry["expect"]
        run.check_requests(want.get("requests", []))
        run.check_gets(want.get("gets", []))
        run.check_state(want.get("state", []))
    finally:
        run.close()


def run_interactions(dashboard, panel: str | None = None) -> int:
    """Run every entry (or those of one PANELS name) on this dashboard's page; returns how many ran."""
    if panel is not None and panel not in PANELS:
        raise KeyError(f"unknown panel {panel!r}; known: {panel_names()}")
    entries = [e for e in INTERACTIONS if panel is None or e["panel"] == panel]
    for index, entry in enumerate(entries):
        run_interaction(dashboard, entry, first=index == 0)
    return len(entries)
