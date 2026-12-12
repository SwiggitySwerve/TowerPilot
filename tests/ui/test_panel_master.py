"""The Preact master panel (Automation Controls): poll behaviour.

Per-scenario DOM goldens and legacy pixels: test_legacy_dom.py and test_visual_seam.py. Requests:
test_legacy_interactions.py.
"""
from __future__ import annotations

from urllib.parse import urlsplit

import pytest

from . import scenarios

pytestmark = pytest.mark.ui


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


def test_gem_rows_have_info_tooltips_and_session_count_tips(dashboard):
    dashboard.open("base")
    page = dashboard.page
    tips = page.locator("section[data-panel='master'] .master-gem-row .tip-trigger.has-tip")
    assert tips.count() == 2
    for i in range(2):
        assert tips.nth(i).get_attribute("data-tip")
    for count_id in ("#adCount", "#floatingCount"):
        el = page.locator(count_id)
        assert el.get_attribute("data-tip") == "Collections this session"
    assert dashboard.console_errors == []
    assert dashboard.page_errors == []


def test_collection_mode_strip_stays_single_row_in_timer_mode(dashboard):
    dashboard.install("base")
    dashboard.scenario = scenarios._merge(dashboard.scenario, {"status": {"mode": "timer"}})
    dashboard.page.goto(dashboard.base_url + "/")
    dashboard.wait_for_render()
    page = dashboard.page
    assert page.locator("#modeHint").inner_text().strip() == "Periodic taps on fixed timer intervals"
    title_box = page.locator("section[data-panel='master'] .mode-title").bounding_box()
    seg_box = page.locator("#modeSeg").bounding_box()
    assert title_box is not None and seg_box is not None
    # Same horizontal row: segment sits to the right of the title without wrapping beneath it.
    assert seg_box["x"] >= title_box["x"] + title_box["width"] - 1
    assert abs((title_box["y"] + title_box["height"] / 2) - (seg_box["y"] + seg_box["height"] / 2)) < 12
