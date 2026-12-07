"""The Preact Profiles panel: a clean console and the drawer signal.

Per-scenario DOM goldens and legacy pixels: test_legacy_dom.py and test_visual_seam.py. Requests:
test_legacy_interactions.py.
"""
from __future__ import annotations

import pytest

from . import scenarios

pytestmark = pytest.mark.ui

# The offline scenario aborts /api/status on purpose; the browser logs each aborted fetch as a console error.
EXPECTED_CONSOLE_ERRORS = {"offline": "Failed to load resource"}


def _wait_for_profiles(page, scenario: str) -> None:
    if scenario == "offline":
        page.wait_for_function("!document.getElementById('connPill').hidden")
    page.wait_for_selector("#profilesList .profile-row")


def _assert_no_console_errors(dashboard, scenario: str) -> None:
    allowed = EXPECTED_CONSOLE_ERRORS.get(scenario)
    assert [m for m in dashboard.console_errors if not (allowed and allowed in m)] == []
    assert dashboard.page_errors == []


@pytest.mark.parametrize("scenario", scenarios.names())
def test_profiles_render_without_console_errors(dashboard, scenario):
    dashboard.open(scenario, wait=scenario != "offline")
    _wait_for_profiles(dashboard.page, scenario)
    assert dashboard.page.locator("[data-panel='profiles'] #profilesList").count() == 1
    assert dashboard.page.evaluate("import('/static/panels/profiles.js').then((m) => m.enabled)") is True
    _assert_no_console_errors(dashboard, scenario)


def test_edit_sets_the_profile_drawer_signal(dashboard):
    dashboard.open("base")
    _wait_for_profiles(dashboard.page, "base")
    expected = dashboard.scenario["profiles"]["profiles"][0]["id"]
    dashboard.page.click("#profilesList .profile-row button[title^='Edit ']")
    dashboard.page.wait_for_selector("#profileDrawer:not([hidden])")
    assert dashboard.page.evaluate("import('/static/store.js').then((s) => s.profileDrawer.peek())") == expected
    assert dashboard.console_errors == []
    assert dashboard.page_errors == []


def test_profile_cards_are_compact_with_icon_tooltips(dashboard):
    dashboard.open("base")
    page = dashboard.page
    _wait_for_profiles(page, "base")

    # Legacy 3-line summary prose is gone; each card renders one compact header + one meta row.
    assert page.locator("#profilesList .profile-row-summary").count() == 0
    rows = page.locator("#profilesList .profile-row")
    assert rows.count() == 3

    for i in range(rows.count()):
        box = rows.nth(i).bounding_box()
        assert box is not None and box["height"] <= 76, f"row {i} too tall: {box}"

    # Farming shows its last run metrics cleanly and puts full details (incl. killed_by) in tooltips.
    farm = rows.nth(0)
    assert "T9 W4210" in farm.locator(".profile-last-run").inner_text()
    assert "5.8T" in farm.locator(".profile-last-run").inner_text()
    last_tip = farm.locator(".profile-last-run").get_attribute("data-tip") or ""
    assert "killed by Fast" in last_tip
    # Active + looping collapses into one compact badge with a loop tooltip.
    assert farm.locator(".profile-badge").count() == 1
    assert "ACTIVE" in farm.locator(".profile-badge").first.inner_text()

    # Tier Push has quiet-window icon chip + run cap 0/1 chip + full info tooltip.
    push = rows.nth(1)
    assert "Highest tier" in push.locator(".profile-target-line").inner_text()
    push_tips = [el.get_attribute("data-tip") or "" for el in push.locator(".profile-icon-chip").all()]
    assert any("0/1" in tip for tip in push_tips)
    assert any("Quiet window: 22:00–06:30" in tip for tip in push_tips)
    assert any("Runs:" in tip and "Stops:" in tip and "Last:" in tip for tip in push_tips)

    # Tournament has run-window icon chip.
    tourney = rows.nth(2)
    tourney_tips = [el.get_attribute("data-tip") or "" for el in tourney.locator(".profile-icon-chip").all()]
    assert any("Run window: 18:00–20:00" in tip for tip in tourney_tips)
    assert dashboard.console_errors == []
    assert dashboard.page_errors == []


def test_profile_strip_calm_vs_alert_and_auto_tournament_amber(dashboard):
    dashboard.open("base")
    page = dashboard.page
    _wait_for_profiles(page, "base")

    # Steady looping with Run Flow on is calm (not amber alert); Auto Tournament uses amber variant.
    assert "is-alert" not in (page.locator("#queuedChipRow .queued-chip").get_attribute("class") or "").split()
    assert "amber" in (page.locator("#autoTournamentBtn").get_attribute("class") or "").split()

    # Queuing another profile or holding turns the queued-chip amber (is-alert).
    dashboard.open("profile_badges")
    _wait_for_profiles(page, "profile_badges")
    assert "is-alert" in (page.locator("#queuedChipRow .queued-chip").get_attribute("class") or "").split()

    # Clicking "Run again" on the active profile while Auto-Continue is off also shows is-alert.
    dashboard.install("base")
    prof = dashboard.scenario["status"]["profile"]
    prof["auto_continue"] = False
    prof["queued_id"] = prof["active_id"]
    prof["queued_name"] = prof["active_name"]
    prof["next_id"] = prof["active_id"]
    prof["next_name"] = prof["active_name"]
    prof["next_source"] = "queued"
    page.goto(dashboard.base_url + "/")
    dashboard.wait_for_render()
    _wait_for_profiles(page, "base")
    assert "one more run" in page.locator("#queuedProfileText").inner_text()
    assert "is-alert" in (page.locator("#queuedChipRow .queued-chip").get_attribute("class") or "").split()
    assert dashboard.console_errors == []
    assert dashboard.page_errors == []
