"""The Preact History panel (#tabRuns): pinned requests and live refresh. Per-scenario DOM goldens and legacy pixels: test_legacy_dom.py and test_visual_seam.py."""
from __future__ import annotations

import pytest

from .interactions import run_interactions
from .panels import PANELS

pytestmark = pytest.mark.ui


SELECTOR = PANELS["history"]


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
