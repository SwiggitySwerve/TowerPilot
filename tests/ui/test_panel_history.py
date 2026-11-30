"""The Preact History panel (#tabRuns) matches the legacy one: DOM goldens, pixels, pinned requests, live refresh."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from . import scenarios
from .domsnap import snapshot
from .interactions import run_interactions
from .panels import PANELS
from .visual import pixel_pair

pytestmark = pytest.mark.ui

GOLDEN_DIR = Path(__file__).parent / "golden"
SELECTOR = PANELS["history"]
# The offline scenario aborts /api/status on purpose; the browser logs each aborted fetch as a console error.
EXPECTED_CONSOLE_ERRORS = {"offline": "Failed to load resource"}


def _golden(scenario: str) -> dict:
    return json.loads((GOLDEN_DIR / scenario / "history.json").read_text(encoding="utf-8"))


def _ledger_count(tree: dict) -> str:
    """The text of #ledgerCount in a golden tree (the ledger is loaded once the page shows it)."""
    if tree.get("id") == "ledgerCount":
        return tree["children"][0]
    for child in tree["children"]:
        if isinstance(child, dict):
            found = _ledger_count(child)
            if found:
                return found
    return ""


def _wait_for_ledger(page, scenario: str) -> None:
    if scenario == "offline":
        page.wait_for_function("!document.getElementById('connPill').hidden")
    page.wait_for_selector("#profilesList .profile-row")
    page.wait_for_function("document.getElementById('metricTotalGems').textContent.trim() !== '—'")
    page.wait_for_function(
        "text => document.getElementById('ledgerCount').textContent.trim() === text", arg=_ledger_count(_golden(scenario))
    )


@pytest.mark.parametrize("scenario", scenarios.names())
def test_history_dom_matches_the_legacy_golden(dashboard, scenario):
    dashboard.open(scenario, wait=scenario != "offline")
    _wait_for_ledger(dashboard.page, scenario)

    assert snapshot(dashboard.page, SELECTOR) == _golden(scenario)

    allowed = EXPECTED_CONSOLE_ERRORS.get(scenario)
    assert [m for m in dashboard.console_errors if not (allowed and allowed in m)] == []
    assert dashboard.page_errors == []


@pytest.mark.parametrize("scenario", scenarios.names())
def test_history_is_pixel_identical_to_the_legacy_page(dashboard, scenario):
    with pixel_pair(dashboard, scenario) as pair:
        pair.each(lambda page: _wait_for_ledger(page, scenario))
        pair.assert_same(SELECTOR, "history")
        allowed = EXPECTED_CONSOLE_ERRORS.get(scenario)
        assert [m for m in dashboard.console_errors if not (allowed and allowed in m)] == []
        assert dashboard.page_errors == []


def test_history_sends_exactly_the_pinned_requests(dashboard):
    assert run_interactions(dashboard, "history") >= 1
    assert dashboard.console_errors == []
    assert dashboard.page_errors == []


def test_show_more_runs_pages_by_six_and_keeps_its_count_across_refreshes(dashboard):
    dashboard.open("base")
    page = dashboard.page
    page.wait_for_function("document.getElementById('ledgerCount').textContent.trim() === '6 of 8'")
    assert page.locator("#ledgerMoreBtn").inner_text() == "Show more runs (2 left)"

    page.click("#ledgerMoreBtn")
    page.wait_for_function("document.getElementById('ledgerCount').textContent.trim() === '8 of 8'")
    assert page.locator("#runLedgerList > li").count() == 8
    assert page.locator("#ledgerMoreBtn").is_hidden()
    # The button vanished with the last batch: focus moved to the first newly shown run.
    assert page.evaluate("document.activeElement === document.getElementById('runLedgerList').children[6]")
    assert dashboard.page_errors == []


def test_ledger_refreshes_when_runs_logged_changes(dashboard):
    dashboard.open("base")
    page = dashboard.page
    page.wait_for_function("document.getElementById('ledgerCount').textContent.trim() === '6 of 8'")
    first_key = "t:1768474800"
    assert page.locator("#runLedgerList > li").first.get_attribute("data-run-key") == first_key

    newest = {**dashboard.scenario["runs"]["runs"][0], "ts": 1768478400.0, "tier": 10, "wave": 777}
    dashboard.scenario["runs"]["runs"].insert(0, newest)
    flow = dashboard.scenario["status"]["run_flow"]
    flow["runs_logged"] = flow["runs_logged"] + 1

    page.clock.run_for(1100)  # the next status poll carries the new runs_logged, which refetches /api/runs
    page.wait_for_function("document.getElementById('ledgerCount').textContent.trim() === '6 of 9'")
    assert page.locator("#runLedgerList > li").first.get_attribute("data-run-key") == "t:1768478400"
    assert "W777" in page.locator("#runLedgerList > li").first.inner_text()
    assert dashboard.console_errors == []
    assert dashboard.page_errors == []


def test_history_hides_with_its_tab(dashboard):
    dashboard.open("base")
    page = dashboard.page
    page.click("#sidebarTabs button[data-tab='telemetry']")
    page.wait_for_selector(f"{SELECTOR}[hidden]", state="attached")
    page.click("#sidebarTabs button[data-tab='runs']")
    page.wait_for_selector(f"{SELECTOR}:not([hidden])")
