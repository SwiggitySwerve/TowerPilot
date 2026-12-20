"""The Preact routines panel: row sentences, Claim all, interval fields and the catalog-driven seventh row.

Per-scenario DOM goldens and legacy pixels: test_legacy_dom.py and test_visual_seam.py. Requests:
test_legacy_interactions.py.
"""
from __future__ import annotations

import re

import pytest
from playwright.sync_api import expect

from .panels import PANELS

pytestmark = pytest.mark.ui

# The offline scenario aborts /api/status on purpose; the browser logs each aborted fetch as a console error.
EXPECTED_CONSOLE_ERRORS = {"offline": "Failed to load resource"}


def _assert_clean(dashboard, scenario: str) -> None:
    allowed = EXPECTED_CONSOLE_ERRORS.get(scenario)
    assert [m for m in dashboard.console_errors if not (allowed and allowed in m)] == []
    assert dashboard.page_errors == []


# ---- the row sentence, worked out by hand from the scenario JSON and the harness clock (2026-01-15 12:00 UTC) ----
_META = {"daily_quests": "dailyRoutineMeta", "guild_rewards": "guildRoutineMeta", "event_missions": "eventRoutineMeta", "history": "historySyncMeta"}

_BASE_SENTENCES = {
    "daily_quests": "via side menu · next 12:09 (9m) · last 11:10: 2 claimed",
    "guild_rewards": "via side menu · next 12:21 (21m)",
    "event_missions": "via side menu · auto off",
    "history": "via side menu · next 12:05 (5m) · last 11:30: done",
}
_SENTENCES = {
    "base": _BASE_SENTENCES,
    "rewards_results": {
        "daily_quests": "via side menu · next 12:12 (12m) · last 11:50: 2 claimed",
        "guild_rewards": "via side menu · next 12:21 (21m) · last 11:55: 0 claimed",
        "event_missions": "via side menu · next 12:00 (30s) · last 11:57: failed",
        "history": "via side menu · next 12:05 (5m) · last 11:30: done",
    },
    "claim_all_running": {
        "daily_quests": "via side menu · next 12:09 (9m) · last 11:10: 2 claimed",
        "guild_rewards": "queued · via side menu · next 12:21 (21m)",
        "event_missions": "queued · via side menu · auto off",
        "history": "via side menu · next 12:05 (5m) · last 11:30: done",
    },
    "harvest_off": {
        "daily_quests": "via side menu · waits for Gem Harvesting · last 11:10: 2 claimed",
        "guild_rewards": "via side menu · waits for Gem Harvesting",
        "event_missions": "via side menu · auto off",
        "history": "via side menu · waits for Gem Harvesting · last 11:30: done",
    },
}


def _meta(page, routine: str) -> str:
    return page.locator(f"#{_META[routine]}").inner_text().strip()


@pytest.mark.parametrize("scenario", list(_SENTENCES))
def test_each_row_reads_its_sentence(dashboard, scenario):
    dashboard.open(scenario)
    dashboard.page.wait_for_selector(f"{PANELS['routines']} .routine-row")
    assert {task: _meta(dashboard.page, task) for task in _META} == _SENTENCES[scenario]
    _assert_clean(dashboard, scenario)


def test_a_failed_result_carries_its_summary_as_the_chip_title(dashboard):
    dashboard.open("rewards_results")
    chip = dashboard.page.locator("#eventRoutineMeta")
    # The chip ellipsizes, so its title carries the whole sentence, then the summary
    assert chip.get_attribute("title") == chip.inner_text() + "\n" + "overlay did not open (still on battle HUD)"
    daily = dashboard.page.locator("#dailyRoutineMeta")
    assert daily.get_attribute("title") == daily.inner_text() + "\n" + "Daily Quests checked (2 claimed)"


def test_off_battle_rows_name_their_route_and_refuse_with_the_servers_message(dashboard):
    dashboard.install("base")
    avail = dashboard.scenario["status"]["routines"]["availability"]
    avail["daily_quests"] = {"available": True, "context": "off_battle", "message": "", "reason": None, "via": "home_menu"}
    avail["guild_rewards"] = {"available": False, "context": "off_battle", "message": "Guild Rewards need the battle HUD", "reason": "battle_only", "via": None}
    avail["event_missions"] = {"available": False, "context": "off_battle", "message": "Go to Home first", "reason": "not_home", "via": "home_menu"}
    dashboard.page.goto(dashboard.base_url + "/")
    dashboard.wait_for_render()
    page = dashboard.page
    assert _meta(page, "daily_quests") == "via Home · next 12:09 (9m) · last 11:10: 2 claimed"
    assert _meta(page, "guild_rewards") == "not from here · next 12:21 (21m)"
    assert page.locator("#guildRoutineMeta").get_attribute("title").endswith("\nGuild Rewards need the battle HUD")
    assert _meta(page, "event_missions") == "not from here · auto off"
    assert page.locator("#eventRoutineMeta").get_attribute("title").endswith("\nGo to Home first")


def test_a_scan_route_reads_home_scan(dashboard):
    dashboard.install("base")
    dashboard.scenario["status"]["routines"]["availability"]["cards"] = {"available": True, "context": "off_battle", "message": "", "reason": None, "via": "scan"}
    dashboard.page.goto(dashboard.base_url + "/")
    dashboard.wait_for_render()
    assert dashboard.page.locator("#cardsSyncMeta").inner_text().strip() == "Home scan"


def test_a_battle_with_no_number_yet_waits_for_a_battle(dashboard):
    dashboard.install("base")
    dashboard.scenario["status"]["battle_menu"]["next_auto_sec"]["guild_rewards"] = None
    dashboard.page.goto(dashboard.base_url + "/")
    dashboard.wait_for_render()
    assert _meta(dashboard.page, "guild_rewards") == "via side menu · waits for a battle"


# ---- Manual recovery and Claim all now -------------------------------------------------------------------------


@pytest.mark.parametrize("scenario", ["harvest_off", "routine_active", "scan_running", "setup_test_active", "claim_all_running"])
def test_routine_unstick_does_not_interrupt_an_owner_or_start_harvesting(dashboard, scenario):
    dashboard.open(scenario)
    expect(dashboard.page.locator("#routineUnstickBtn")).to_be_disabled()


def test_claim_all_is_enabled_while_harvesting_and_idle(dashboard):
    dashboard.open("base")
    button = dashboard.page.locator("#claimAllBtn")
    assert button.inner_text().strip() == "Claim all now"
    assert button.is_enabled()


def test_claim_all_is_disabled_with_its_reason_when_harvesting_is_off(dashboard):
    dashboard.open("harvest_off")
    button = dashboard.page.locator("#claimAllBtn")
    assert button.inner_text().strip() == "Claim all now"
    assert button.is_disabled()
    assert "Gem Harvesting" in button.get_attribute("title")


def test_claim_all_reads_claiming_while_the_queue_is_not_empty(dashboard):
    dashboard.open("claim_all_running")
    button = dashboard.page.locator("#claimAllBtn")
    assert button.inner_text().strip() == "Claiming…"
    assert button.is_disabled()
    assert button.get_attribute("title")


def test_a_refused_claim_all_shows_the_servers_error(dashboard):
    dashboard.install("base")
    dashboard.scenario["routes"]["/api/routines"] = 409
    dashboard.page.goto(dashboard.base_url + "/")
    dashboard.wait_for_render()
    dashboard.page.locator("#claimAllBtn").click()
    toast = dashboard.page.locator("#toast")
    expect(toast).to_have_text("scenario")
    expect(toast).to_have_class(re.compile("error"))


# ---- interval fields --------------------------------------------------------------------------------------------


def test_an_interval_field_shows_only_while_its_auto_is_on(dashboard):
    dashboard.open("base")
    page = dashboard.page
    for field, value in (("dailyIntervalInput", "30"), ("guildIntervalInput", "60"), ("historyIntervalInput", "60")):
        assert page.locator(f"#{field}").input_value() == value
    assert page.locator("#eventIntervalInput").count() == 0
    field = page.locator("#dailyIntervalInput")
    assert (field.get_attribute("min"), field.get_attribute("max")) == ("5", "1440")
    assert field.get_attribute("aria-label") == "Interval (min)"


def test_a_seventh_entry_with_an_interval_key_gets_a_derived_interval_field(dashboard):
    dashboard.install("base")
    routines = dashboard.scenario["status"]["routines"]
    routines["catalog"].append({**_EXTRA, "id": "timed_probe", "name": "Timed Probe", "auto_key": "auto_probe", "interval_key": "probe_interval_min"})
    routines["availability"]["timed_probe"] = dict(_EXTRA_AVAILABLE)
    routines["auto_probe"] = True
    routines["probe_interval_min"] = 15
    dashboard.page.goto(dashboard.base_url + "/")
    dashboard.wait_for_render()
    assert dashboard.page.locator("#routine-timed_probe-interval").input_value() == "15"


_EXTRA = {
    "id": "extra_probe",
    "label": "Extra",
    "name": "Extra Probe",
    "group": "data",
    "hint": "A routine the dashboard has never heard of",
    "auto_key": None,
    "interval_key": None,
    "has_home_path": False,
}
_EXTRA_AVAILABLE = {"available": True, "context": "battle", "message": "", "reason": None, "via": "battle_menu"}


def test_a_seventh_catalog_entry_renders_a_row_and_runs_by_its_id(dashboard):
    dashboard.install("base")
    routines = dashboard.scenario["status"]["routines"]
    routines["catalog"].append(dict(_EXTRA))
    routines["availability"]["extra_probe"] = dict(_EXTRA_AVAILABLE)
    dashboard.page.goto(dashboard.base_url + "/")
    dashboard.wait_for_render()

    page = dashboard.page
    rows = page.locator(f"{PANELS['routines']} .routine-row")
    assert rows.count() == 7
    row = rows.nth(6)
    assert row.locator(".gem-name").inner_text() == "Extra Probe"
    assert row.get_attribute("title") == _EXTRA["hint"]
    assert row.locator("#routine-extra_probe-meta").count() == 1
    assert row.locator("#routine-extra_probe-auto").count() == 0  # no auto_key, no toggle
    run = row.locator("#routine-extra_probe-run")
    assert run.is_enabled()

    run.click()
    page.wait_for_timeout(300)
    assert [(p["method"], p["path"], p["body"]) for p in dashboard.posts] == [
        ("POST", "/api/routines", {"action": "run", "task": "extra_probe"})
    ]
    _assert_clean(dashboard, "base")


def test_a_server_side_unavailable_routine_keeps_run_disabled_with_the_servers_message(dashboard):
    dashboard.install("base")
    routines = dashboard.scenario["status"]["routines"]
    routines["availability"]["daily_quests"] = {**_EXTRA_AVAILABLE, "available": False, "message": "Not in battle"}
    dashboard.page.goto(dashboard.base_url + "/")
    dashboard.wait_for_render()
    run = dashboard.page.locator("#runDailyBtn")
    assert run.is_disabled()
    assert run.get_attribute("title") == "Not in battle"


def test_auto_routines_show_full_status_and_minute_unit(dashboard):
    dashboard.open("base")
    page = dashboard.page
    for chip_id in ("#dailyRoutineMeta", "#guildRoutineMeta", "#historySyncMeta"):
        chip = page.locator(chip_id)
        assert chip.evaluate("el => el.closest('.routine-meta-row') !== null")
        assert chip.evaluate("el => el.scrollWidth <= el.clientWidth + 1"), f"{chip_id} truncated unexpectedly"
    interval_unit = page.locator(".routine-interval:has(#dailyIntervalInput) .routine-interval-unit")
    assert interval_unit.inner_text().strip() == "m"
    assert "is-muted" in (page.locator("#eventRoutineMeta").get_attribute("class") or "")
    _assert_clean(dashboard, "base")


def test_routine_chip_semantic_tones(dashboard):
    dashboard.open("rewards_results")
    assert "is-error" in (dashboard.page.locator("#eventRoutineMeta").get_attribute("class") or "")
    _assert_clean(dashboard, "rewards_results")

    dashboard.open("claim_all_running")
    assert "is-queued" in (dashboard.page.locator("#guildRoutineMeta").get_attribute("class") or "")
    _assert_clean(dashboard, "claim_all_running")


def test_routine_groups_and_state_aware_dots(dashboard):
    dashboard.open("base")
    page = dashboard.page
    assert page.locator(f"{PANELS['routines']} .routine-group-heading.group-rewards").count() == 1
    assert page.locator(f"{PANELS['routines']} .routine-group-heading.group-data").count() == 1

    # Rewards: Daily Quests is ON (lit green), Event Missions is OFF (hollow).
    daily_dot = (page.locator(".routine-row:has(#dailyRoutineMeta) .gem-dot").get_attribute("class") or "").split()
    assert "flow" in daily_dot and "is-off" not in daily_dot and "is-manual" not in daily_dot
    event_dot = (page.locator(".routine-row:has(#eventRoutineMeta) .gem-dot").get_attribute("class") or "").split()
    assert "flow" in event_dot and "is-off" in event_dot

    # Data Sync: Battle History is ON (lit violet), Cards/Modules are manual-only (hollow violet ring).
    hist_dot = (page.locator(".routine-row:has(#historySyncMeta) .gem-dot").get_attribute("class") or "").split()
    assert "sync" in hist_dot and "is-off" not in hist_dot and "is-manual" not in hist_dot
    cards_dot = (page.locator(".routine-row:has(#cardsSyncMeta) .gem-dot").get_attribute("class") or "").split()
    assert "sync" in cards_dot and "is-manual" in cards_dot
    _assert_clean(dashboard, "base")
