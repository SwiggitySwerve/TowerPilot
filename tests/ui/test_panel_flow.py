"""The Preact flow panel (Run Flow and Guards): poll behaviour.

Per-scenario DOM goldens and legacy pixels: test_legacy_dom.py and test_visual_seam.py. Requests:
test_legacy_interactions.py.
"""
from __future__ import annotations

from urllib.parse import urlsplit

import pytest

from . import scenarios

pytestmark = pytest.mark.ui


def test_the_guards_section_stays_open_across_polls(dashboard):
    dashboard.open("base")
    page = dashboard.page
    page.wait_for_selector("#advancedFlowSummaryBadge")
    page.click("#advancedFlowDetails > summary")
    assert page.evaluate("document.getElementById('advancedFlowDetails').open") is True

    def polls() -> int:
        return sum(1 for u in dashboard.requests if urlsplit(u).path == "/api/status")

    target = polls() + 3
    for _ in range(8):
        page.clock.run_for(1100)
        page.wait_for_timeout(200)
        if polls() >= target:
            break
    assert polls() >= target, "fewer than three status polls were issued"
    assert page.evaluate("document.getElementById('advancedFlowDetails').open") is True
    assert dashboard.console_errors == []
    assert dashboard.page_errors == []


def test_a_focused_guard_field_is_not_overwritten_by_a_poll(dashboard):
    dashboard.open("base")
    page = dashboard.page
    page.click("#advancedFlowDetails > summary")
    field = page.locator("#maxRunsInput")
    field.focus()
    field.fill("77")
    dashboard.scenario = scenarios._merge(dashboard.scenario, {"status": {"run_rules": {"max_runs": 500}}})

    def polls() -> int:
        return sum(1 for u in dashboard.requests if urlsplit(u).path == "/api/status")

    target = polls() + 2
    for _ in range(8):
        page.clock.run_for(1100)
        page.wait_for_timeout(200)
        if polls() >= target:
            break
    assert polls() >= target, "no status poll was issued"
    page.wait_for_timeout(250)
    assert page.evaluate("document.activeElement.id") == "maxRunsInput"
    assert field.input_value() == "77"
    assert dashboard.posts == []
    assert dashboard.console_errors == []
    assert dashboard.page_errors == []


def test_flow_and_guard_toggles_are_compact_with_info_tooltips(dashboard):
    dashboard.open("base")
    page = dashboard.page
    core_tips = page.locator("section[data-panel='flow'] .flow-core-grid .tip-trigger.has-tip")
    assert core_tips.count() == 4
    for i in range(4):
        assert core_tips.nth(i).get_attribute("data-tip")

    # Auto Re-Battle counter and Reset button sit inline on the toggle row with instant tooltips.
    count_el = page.locator("#runsRestarted")
    reset_el = page.locator("#resetRunsBtn")
    assert count_el.get_attribute("data-tip") == "Runs restarted this session"
    assert reset_el.get_attribute("data-tip") == "Reset session run counter"
    toggle_box = page.locator("#autoBattleBtn").bounding_box()
    reset_box = reset_el.bounding_box()
    assert toggle_box is not None and reset_box is not None
    assert abs((toggle_box["y"] + toggle_box["height"] / 2) - (reset_box["y"] + reset_box["height"] / 2)) < 8

    # Guards & Limits toggle rows also use compact rows with info tooltips.
    page.click("#advancedFlowDetails > summary")
    guard_tips = page.locator("section[data-panel='flow'] .flow-details-grid .tip-trigger.has-tip")
    assert guard_tips.count() == 3
    for i in range(3):
        assert guard_tips.nth(i).get_attribute("data-tip")
    assert dashboard.console_errors == []
    assert dashboard.page_errors == []


def test_flow_dots_reflect_toggle_state_and_guards_hold_strip(dashboard):
    dashboard.install("base")
    dashboard.scenario["status"]["run_flow"]["auto_home"] = True
    dashboard.scenario["status"]["run_flow"]["auto_retry"] = False
    page = dashboard.page
    page.goto(dashboard.base_url + "/")
    dashboard.wait_for_render()

    home_dot = (page.locator(".flow-toggle-row:has(#autoHomeBtn) .gem-dot").get_attribute("class") or "").split()
    retry_dot = (page.locator(".flow-toggle-row:has(#autoRetryBtn) .gem-dot").get_attribute("class") or "").split()
    assert "is-off" not in home_dot
    assert "is-off" in retry_dot
    assert "is-hold" not in (page.locator("#advancedFlowDetails").get_attribute("class") or "").split()

    # When finish_and_stop is active, Guards & Limits gets the amber hold strip.
    dashboard.open("finishing")
    assert "is-hold" in (page.locator("#advancedFlowDetails").get_attribute("class") or "").split()
    assert dashboard.console_errors == []
    assert dashboard.page_errors == []
