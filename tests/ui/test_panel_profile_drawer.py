"""Profile editor layout, scheduling, validation and draft lifecycle.

Requests: test_legacy_interactions.py.
"""
from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from . import scenarios
from .domsnap import snapshot
from .panels import PANELS

pytestmark = pytest.mark.ui

GOLDEN = Path(__file__).parent / "golden"
DRAWER = PANELS["profile_drawer"]
EDIT_FIRST = "#profilesList .profile-row button[title^='Edit ']"
# The offline scenario aborts /api/status on purpose; the browser logs each aborted fetch as a console error.
EXPECTED_CONSOLE_ERRORS = {"offline": "Failed to load resource"}


def _golden(scenario: str, name: str) -> dict:
    return json.loads((GOLDEN / scenario / f"{name}.json").read_text(encoding="utf-8"))


def _ready(page) -> None:
    page.wait_for_selector("#profilesList .profile-row")


def _stray_console_errors(dashboard, scenario: str) -> list[str]:
    allowed = EXPECTED_CONSOLE_ERRORS.get(scenario)
    return [m for m in dashboard.console_errors if not (allowed and allowed in m)]


def test_the_panel_is_enabled_and_owns_the_drawer(dashboard):
    dashboard.open("base")
    _ready(dashboard.page)
    assert dashboard.page.locator(f"{DRAWER} #profileForm").count() == 1
    assert dashboard.page.locator(DRAWER).get_attribute("hidden") is not None


@pytest.mark.parametrize("scenario", scenarios.names())
def test_edit_first_profile_matches_the_golden(dashboard, scenario):
    dashboard.open(scenario, wait=scenario != "offline")
    page = dashboard.page
    if scenario == "offline":
        page.wait_for_function("!document.getElementById('connPill').hidden")
    _ready(page)
    page.click(EDIT_FIRST)
    page.wait_for_selector(f"{DRAWER}:not([hidden])")
    assert snapshot(page, DRAWER) == _golden(scenario, "profile_drawer")
    assert _stray_console_errors(dashboard, scenario) == []
    assert dashboard.page_errors == []


def test_push_tournament_and_new_variants_match_the_goldens(dashboard):
    dashboard.open("base")
    page = dashboard.page
    _ready(page)
    for name, title in (("push", "Edit Tier Push"), ("tournament", "Edit Tournament")):
        page.click(f"#profilesList .profile-row button[title='{title}']")
        page.wait_for_selector(f"{DRAWER}:not([hidden])")
        assert snapshot(page, DRAWER) == _golden("base", f"profile_drawer__{name}")
        page.click("#closeProfileDrawerBtn")
        page.wait_for_selector(f"{DRAWER}[hidden]", state="attached")
    page.click("#newProfileBtn")
    page.wait_for_selector(f"{DRAWER}:not([hidden])")
    assert snapshot(page, DRAWER) == _golden("base", "profile_drawer__new")
    assert dashboard.console_errors == []
    assert dashboard.page_errors == []


@pytest.mark.parametrize("width,height", [(2000, 910), (1280, 720), (320, 568)])
def test_only_the_body_scrolls_and_expanded_controls_fit(dashboard, width, height):
    page = dashboard.page
    page.set_viewport_size({"width": width, "height": height})
    dashboard.open("base")
    page.click("button[title='Edit Tier Push']")
    page.select_option("#profTierMode", "fixed")
    page.click("#profWindowEnabledBtn")
    page.wait_for_selector("#profWindowFrom")
    body = page.locator(".profile-form-body")
    assert body.evaluate("el => el.scrollWidth <= el.clientWidth && el.scrollHeight > el.clientHeight")
    save = page.locator("#saveProfileBtn")
    before = save.bounding_box()
    assert before and before["y"] + before["height"] <= height
    page.locator("#resetProfileStatsBtn").scroll_into_view_if_needed()
    assert body.evaluate("el => el.scrollTop > 0")
    assert save.bounding_box() == before
    assert page.locator("#closeProfileDrawerBtn").bounding_box()["y"] >= 0


def test_active_profile_is_protected_and_limit_uses_completed_runs(dashboard):
    dashboard.open("base")
    page = dashboard.page
    page.click(EDIT_FIRST)
    assert page.locator("#deleteProfileBtn").count() == 0
    assert page.locator("#profThen").count() == 0
    assert "3 runs" in page.inner_text("#profRuntimeInfo")
    assert "T9 W4210" in page.inner_text("#profRuntimeInfo")
    page.fill("#profMaxRuns", "3")
    page.wait_for_selector("#profThen")
    assert "Limit reached" in page.inner_text(DRAWER)
    assert page.locator("#profThen option[value='farm-default']").count() == 0
    page.fill("#profMaxRuns", "4")
    page.wait_for_selector(".editor-warning", state="hidden")
    assert dashboard.posts == []


def test_raising_the_cap_does_not_clear_a_completed_goal(dashboard):
    dashboard.install("base")
    page = dashboard.page
    dashboard.scenario["profiles"]["profiles"][1]["runtime"].update(runs_completed=1, goal_done=True)
    page.goto(dashboard.base_url + "/")
    page.click("button[title='Edit Tier Push']")
    assert "Goal completed" in page.inner_text(".editor-warning")
    page.fill("#profMaxRuns", "5")
    assert "Goal completed" in page.inner_text(".editor-warning")


def test_profile_named_new_is_edited_in_place(dashboard):
    dashboard.install("base")
    page = dashboard.page
    dashboard.scenario["profiles"]["profiles"][1].update(id="new", name="New")
    page.goto(dashboard.base_url + "/")
    page.click("button[title='Edit New']")
    assert page.input_value("#profName") == "New"
    page.fill("#profName", "Renamed")
    page.click("#saveProfileBtn")
    page.wait_for_selector(DRAWER, state="hidden")
    assert dashboard.posts[0]["body"]["id"] == "new"


def test_switching_run_types_normalizes_the_tier_on_edit(dashboard):
    dashboard.open("base")
    page = dashboard.page
    page.click("button[title='Edit Tournament']")
    assert page.locator("#profTierMode").count() == 0
    assert page.input_value("#profWindowFrom") == "18:00"
    page.select_option("#profKind", "push")
    assert page.input_value("#profTierMode") == "highest_unlocked"
    assert page.locator("#profTierMode option[value=ignore]").count() == 0
    page.select_option("#profTierMode", "fixed")
    page.fill("#profTierValue", "16")
    page.select_option("#profKind", "tournament")
    page.click("#saveProfileBtn")
    page.wait_for_selector(DRAWER, state="hidden")
    assert dashboard.posts[0]["body"]["tier"] == {"mode": "ignore", "value": 0}
    assert "enabled" not in dashboard.posts[0]["body"]


@pytest.mark.parametrize("field", ["#profPriority", "#profMaxRuns", "#profTierValue"])
def test_fractional_values_are_not_truncated(dashboard, field):
    dashboard.open("base")
    page = dashboard.page
    page.click(EDIT_FIRST)
    page.select_option("#profTierMode", "fixed")
    page.fill(field, "2.5")
    page.click("#saveProfileBtn")
    page.wait_for_selector("#toast.show.error")
    assert page.locator(field).evaluate("el => el === document.activeElement")
    assert page.locator("#toast").evaluate("el => +getComputedStyle(el).zIndex > +getComputedStyle(document.querySelector('#profileDrawer')).zIndex")
    assert dashboard.posts == []


def test_window_validation_and_overnight_save(dashboard):
    dashboard.open("base")
    page = dashboard.page
    page.click(EDIT_FIRST)
    page.click("#profWindowEnabledBtn")
    page.fill("#profWindowFrom", "21:00")
    page.fill("#profWindowUntil", "21:00")
    page.click("#saveProfileBtn")
    page.wait_for_selector("#toast.show.error")
    assert dashboard.posts == []
    page.fill("#profWindowUntil", "05:00")
    page.click("#saveProfileBtn")
    page.wait_for_selector(DRAWER, state="hidden")
    assert dashboard.posts[0]["body"]["window"] == {"enabled": True, "from": "21:00", "until": "05:00"}


@pytest.mark.parametrize("button", ["#deleteProfileBtn", "#resetProfileStatsBtn"])
def test_escape_cancels_confirmation_then_restores_opener(dashboard, button):
    dashboard.open("base")
    page = dashboard.page
    opener = page.locator("button[title='Edit Tier Push']")
    opener.click()
    page.fill("#profName", "Unsaved draft")
    page.click(button)
    page.wait_for_selector("#confirmProfileAction")
    page.keyboard.press("Escape")
    page.wait_for_selector("#confirmProfileAction", state="hidden")
    assert page.is_visible(DRAWER)
    assert page.input_value("#profName") == "Unsaved draft"
    assert page.locator("main").evaluate("el => el.inert")
    page.keyboard.press("Escape")
    page.wait_for_selector(DRAWER, state="hidden")
    assert opener.evaluate("el => el === document.activeElement")
    assert dashboard.posts == []


def test_reset_updates_stats_without_losing_the_draft(dashboard):
    dashboard.open("base")
    page = dashboard.page
    page.click(EDIT_FIRST)
    page.fill("#profName", "My farm")
    store = dashboard.scenario["profiles"]
    farm = store["profiles"][0]
    farm["runtime"] = {"runs_completed": 0}
    dashboard.responses["POST", "/api/profiles/farm-default/reset"] = {"profile": farm, "store": store}
    page.click("#resetProfileStatsBtn")
    page.click("#confirmProfileAction")
    page.wait_for_selector("#profRuntimeInfo :text('0 runs')")
    assert page.input_value("#profName") == "My farm"
    assert "4210" not in page.inner_text("#profRuntimeInfo")



def test_escape_closes_the_drawer_and_sends_nothing(dashboard):
    dashboard.open("base")
    page = dashboard.page
    _ready(page)
    page.click(EDIT_FIRST)
    page.wait_for_selector(f"{DRAWER}:not([hidden])")
    page.keyboard.press("Escape")
    page.wait_for_selector(f"{DRAWER}[hidden]", state="attached")
    assert dashboard.posts == []


def test_reopening_reinitialises_the_form(dashboard):
    dashboard.open("base")
    page = dashboard.page
    _ready(page)
    page.click(EDIT_FIRST)
    page.fill("#profName", "Scratch")
    page.click("#closeProfileDrawerBtn")
    page.click(EDIT_FIRST)
    page.wait_for_selector(f"{DRAWER}:not([hidden])")
    assert page.input_value("#profName") == "Farming"


def test_a_status_poll_during_editing_keeps_the_typed_value(dashboard):
    dashboard.open("base")
    page = dashboard.page
    _ready(page)
    page.click(EDIT_FIRST)
    page.wait_for_selector(f"{DRAWER}:not([hidden])")
    page.fill("#profName", "Typed by hand")
    page.fill("#profMaxRuns", "7")

    polls: list[str] = []
    page.on("request", lambda r: polls.append(r.url) if urlsplit(r.url).path == "/api/status" else None)
    page.clock.run_for(2200)
    for _ in range(100):
        if polls:
            break
        page.wait_for_timeout(50)
    assert polls, "no status poll was issued"
    page.wait_for_timeout(250)  # let the poll response reach the page

    assert page.input_value("#profName") == "Typed by hand"
    assert page.input_value("#profMaxRuns") == "7"
