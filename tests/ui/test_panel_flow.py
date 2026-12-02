"""The Preact flow panel (Run Flow and Guards): outgoing requests and poll behaviour. Per-scenario DOM goldens and legacy pixels: test_legacy_dom.py and test_visual_seam.py."""
from __future__ import annotations

from urllib.parse import urlsplit

import pytest

from . import scenarios
from .interactions import run_interactions

pytestmark = pytest.mark.ui


def test_flow_panel_sends_exactly_the_pinned_requests(dashboard):
    assert run_interactions(dashboard, panel="flow") > 0
    assert dashboard.console_errors == []
    assert dashboard.page_errors == []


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
