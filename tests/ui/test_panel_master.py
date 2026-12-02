"""The Preact master panel (Automation Controls): outgoing requests and poll behaviour. Per-scenario DOM goldens and legacy pixels: test_legacy_dom.py and test_visual_seam.py."""
from __future__ import annotations

from urllib.parse import urlsplit

import pytest

from . import scenarios
from .interactions import run_interactions

pytestmark = pytest.mark.ui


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
