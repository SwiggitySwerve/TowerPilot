"""The Preact routines panel: DOM goldens, row sentences, Claim all, interval fields, pinned requests and the catalog-driven seventh row."""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from playwright.sync_api import expect

from . import scenarios
from .domsnap import snapshot
from .interactions import run_interactions
from .panels import PANELS

pytestmark = pytest.mark.ui

GOLDEN_DIR = Path(__file__).parent / "golden"
# The offline scenario aborts /api/status on purpose; the browser logs each aborted fetch as a console error.
EXPECTED_CONSOLE_ERRORS = {"offline": "Failed to load resource"}


def _wait_for_data(page, scenario: str) -> None:
    if scenario == "offline":
        page.wait_for_function("!document.getElementById('connPill').hidden")
    page.wait_for_selector("#profilesList .profile-row")
    page.wait_for_selector("#runLedgerList > *")
    page.wait_for_function("document.getElementById('metricTotalGems').textContent.trim() !== '—'")


def _assert_clean(dashboard, scenario: str) -> None:
    allowed = EXPECTED_CONSOLE_ERRORS.get(scenario)
    assert [m for m in dashboard.console_errors if not (allowed and allowed in m)] == []
    assert dashboard.page_errors == []


@pytest.mark.parametrize("scenario", scenarios.names())
def test_routines_dom_equals_the_legacy_golden(dashboard, scenario):
    dashboard.open(scenario, wait=scenario != "offline")
    _wait_for_data(dashboard.page, scenario)
    dashboard.page.wait_for_selector(f"{PANELS['routines']} .routine-row")
    tree = snapshot(dashboard.page, PANELS["routines"])
    golden = json.loads((GOLDEN_DIR / scenario / "routines.json").read_text(encoding="utf-8"))
    assert tree == golden
    _assert_clean(dashboard, scenario)


def test_routines_send_the_pinned_requests(dashboard):
    assert run_interactions(dashboard, panel="routines") > 0
    _assert_clean(dashboard, "base")


# ---- the row sentence, worked out by hand from the scenario JSON and the harness clock (2026-01-15 12:00 UTC) ----
_META = {"daily_quests": "dailyRoutineMeta", "guild_rewards": "guildRoutineMeta", "event_missions": "eventRoutineMeta", "history": "historySyncMeta"}

_BASE_SENTENCES = {
    "daily_quests": "via side menu · every 30m · next in 9m · last 11:10: 2 claimed",
    "guild_rewards": "via side menu · every 60m · next in 21m",
    "event_missions": "via side menu · auto off",
    "history": "via side menu · every 60m · next in 5m · last 11:30: done",
}
_SENTENCES = {
    "base": _BASE_SENTENCES,
    "rewards_results": {
        "daily_quests": "via side menu · every 45m · next in 12m · last 11:50: 2 claimed",
        "guild_rewards": "via side menu · every 60m · next in 21m · last 11:55: 0 claimed",
        "event_missions": "via side menu · every 30m · next in 30s · last 11:57: failed",
        "history": "via side menu · every 60m · next in 5m · last 11:30: done",
    },
    "claim_all_running": {
        "daily_quests": "via side menu · every 30m · next in 9m · last 11:10: 2 claimed",
        "guild_rewards": "queued · via side menu · every 60m · next in 21m",
        "event_missions": "queued · via side menu · auto off",
        "history": "via side menu · every 60m · next in 5m · last 11:30: done",
    },
    "harvest_off": {
        "daily_quests": "via side menu · every 30m · waits for Gem Harvesting · last 11:10: 2 claimed",
        "guild_rewards": "via side menu · every 60m · waits for Gem Harvesting",
        "event_missions": "via side menu · auto off",
        "history": "via side menu · every 60m · waits for Gem Harvesting · last 11:30: done",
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
    assert chip.get_attribute("title") == "overlay did not open (still on battle HUD)"
    assert dashboard.page.locator("#dailyRoutineMeta").get_attribute("title") == "Daily Quests checked (2 claimed)"


def test_off_battle_rows_name_their_route_and_refuse_with_the_servers_message(dashboard):
    dashboard.install("base")
    avail = dashboard.scenario["status"]["routines"]["availability"]
    avail["daily_quests"] = {"available": True, "context": "off_battle", "message": "", "reason": None, "via": "home_menu"}
    avail["guild_rewards"] = {"available": False, "context": "off_battle", "message": "Guild Rewards need the battle HUD", "reason": "battle_only", "via": None}
    avail["event_missions"] = {"available": False, "context": "off_battle", "message": "Go to Home first", "reason": "not_home", "via": "home_menu"}
    dashboard.page.goto(dashboard.base_url + "/")
    dashboard.wait_for_render()
    page = dashboard.page
    assert _meta(page, "daily_quests") == "via Home · every 30m · next in 9m · last 11:10: 2 claimed"
    assert _meta(page, "guild_rewards") == "not from here · every 60m · next in 21m"
    assert page.locator("#guildRoutineMeta").get_attribute("title") == "Guild Rewards need the battle HUD"
    assert _meta(page, "event_missions") == "not from here · auto off"
    assert page.locator("#eventRoutineMeta").get_attribute("title") == "Go to Home first"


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
    assert _meta(dashboard.page, "guild_rewards") == "via side menu · every 60m · waits for a battle"


# ---- Claim all now ---------------------------------------------------------------------------------------------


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
    assert page.locator("#dailyIntervalInput ~ .timer-unit").inner_text() == "min"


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
