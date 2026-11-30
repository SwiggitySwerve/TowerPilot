"""The Preact flow panel (Run Flow and Guards) against the legacy page: DOM goldens, pixels and outgoing requests."""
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
def test_flow_panel_dom_matches_the_legacy_golden(dashboard, scenario):
    dashboard.open(scenario, wait=scenario != "offline")
    page = dashboard.page
    if scenario == "offline":
        page.wait_for_function("!document.getElementById('connPill').hidden")
    page.wait_for_selector("#profilesList .profile-row")

    golden = json.loads((GOLDEN_DIR / scenario / "flow.json").read_text(encoding="utf-8"))
    assert snapshot(page, PANELS["flow"]) == golden
    assert _stray_console_errors(dashboard, scenario) == []
    assert dashboard.page_errors == []


@pytest.mark.parametrize("scenario", scenarios.names())
def test_flow_panel_is_pixel_identical_to_the_legacy_page(dashboard, scenario):
    with pixel_pair(dashboard, scenario) as pair:
        pair.assert_same(PANELS["flow"], "flow")
        assert dashboard.page_errors == []
    assert _stray_console_errors(dashboard, scenario) == []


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
