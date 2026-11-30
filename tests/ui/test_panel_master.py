"""The Preact master panel (Automation Controls) against the legacy page: DOM goldens, pixels and outgoing requests."""
from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from . import scenarios
from .domsnap import snapshot
from .interactions import run_interactions
from .panels import PANELS
from .visual import pixel_pair

pytestmark = pytest.mark.ui

GOLDEN_DIR = Path(__file__).parent / "golden"
# The offline scenario aborts /api/status on purpose; the browser logs each aborted fetch as a console error.
EXPECTED_CONSOLE_ERRORS = {"offline": "Failed to load resource"}


def _stray_console_errors(dashboard, scenario: str) -> list[str]:
    allowed = EXPECTED_CONSOLE_ERRORS.get(scenario)
    return [m for m in dashboard.console_errors if not (allowed and allowed in m)]


@pytest.mark.parametrize("scenario", scenarios.names())
def test_master_panel_dom_matches_the_legacy_golden(dashboard, scenario):
    dashboard.open(scenario, wait=scenario != "offline")
    page = dashboard.page
    if scenario == "offline":
        page.wait_for_function("!document.getElementById('connPill').hidden")
    page.wait_for_selector("#profilesList .profile-row")

    golden = json.loads((GOLDEN_DIR / scenario / "master.json").read_text(encoding="utf-8"))
    assert snapshot(page, PANELS["master"]) == golden
    assert _stray_console_errors(dashboard, scenario) == []
    assert dashboard.page_errors == []


@pytest.mark.parametrize("scenario", scenarios.names())
def test_master_panel_is_pixel_identical_to_the_legacy_page(dashboard, scenario):
    with pixel_pair(dashboard, scenario) as pair:
        pair.assert_same(PANELS["master"], "master")
        assert dashboard.page_errors == []
    assert _stray_console_errors(dashboard, scenario) == []


def test_master_panel_sends_exactly_the_pinned_requests(dashboard):
    assert run_interactions(dashboard, panel="master") > 0
    assert dashboard.console_errors == []
    assert dashboard.page_errors == []


def test_a_focused_timer_input_is_not_overwritten_by_a_poll(dashboard):
    dashboard.open("base")
    page = dashboard.page
    dashboard.scenario = scenarios._merge(
        dashboard.scenario, {"status": {"mode": "timer", "ad_gems": {"timer_interval_sec": 900}}}
    )
    # Reload under the timer-mode scenario so the Interval row is visible.
    page.goto(dashboard.base_url + "/")
    dashboard.wait_for_render()
    field = page.locator("#adTimerInput")
    field.wait_for(state="visible")
    assert field.input_value() == "900"

    field.focus()
    field.fill("777")
    dashboard.scenario = scenarios._merge(dashboard.scenario, {"status": {"ad_gems": {"timer_interval_sec": 1234}}})

    def polls() -> int:
        return sum(1 for u in dashboard.requests if urlsplit(u).path == "/api/status")

    target = polls() + 2
    for _ in range(5):
        page.clock.run_for(1100)
        page.wait_for_timeout(200)
        if polls() >= target:
            break
    assert polls() >= target, "no status poll was issued"
    page.wait_for_timeout(250)

    assert page.evaluate("document.activeElement.id") == "adTimerInput"
    assert field.input_value() == "777"
    assert page.locator("#adTimerHuman").text_content() == "12m 57s"
    assert dashboard.posts == []

    field.blur()  # committing releases the field; the server value then wins once the POST is applied
    page.wait_for_function("document.getElementById('adTimerInput').value === '1234'")
    assert [p["body"] for p in dashboard.posts] == [{"ad_gems": {"timer_interval_sec": 777}}]
    assert dashboard.console_errors == []
    assert dashboard.page_errors == []
