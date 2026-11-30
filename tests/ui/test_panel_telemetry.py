"""The Telemetry panel (panels/telemetry.js) reproduces the legacy tab: DOM goldens, pixels, requests, metrics refetch."""
from __future__ import annotations

import copy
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
SELECTOR = PANELS["telemetry"]
_SESSION = "#metricsScopeToggle button[data-scope='session']"
_TAB = "#sidebarTabs button[data-tab='telemetry']"
# The offline scenario aborts /api/status on purpose; the browser logs each aborted fetch as a console error.
EXPECTED_CONSOLE_ERRORS = {"offline": "Failed to load resource"}


def _golden(scenario: str, name: str = "telemetry") -> dict:
    return json.loads((GOLDEN_DIR / scenario / f"{name}.json").read_text(encoding="utf-8"))


def _wait_loaded(page, scenario: str) -> None:
    if scenario == "offline":
        page.wait_for_function("!document.getElementById('connPill').hidden")
    page.wait_for_function("document.getElementById('metricTotalGems').textContent.trim() !== '—'")


def _open_telemetry(dashboard, scenario: str) -> None:
    dashboard.open(scenario, wait=scenario != "offline")
    _wait_loaded(dashboard.page, scenario)
    dashboard.page.click(_TAB)
    dashboard.page.wait_for_selector("#tabTelemetry:not([hidden])")


def _stray_errors(dashboard, scenario: str) -> list[str]:
    allowed = EXPECTED_CONSOLE_ERRORS.get(scenario)
    return [m for m in dashboard.console_errors if not (allowed and allowed in m)]


@pytest.mark.parametrize("scenario", scenarios.names())
def test_dom_matches_the_legacy_golden_in_both_scopes(dashboard, scenario):
    _open_telemetry(dashboard, scenario)
    page = dashboard.page
    assert snapshot(page, SELECTOR) == _golden(scenario)

    page.click(_SESSION)
    page.wait_for_selector(f"{_SESSION}[aria-pressed='true']")
    session = snapshot(page, SELECTOR)
    if scenario == "base":
        assert session == _golden("base", "telemetry__scope")
    assert _stray_errors(dashboard, scenario) == []
    assert dashboard.page_errors == []


@pytest.mark.parametrize("scenario", scenarios.names())
def test_pixels_match_the_legacy_page_in_both_scopes(dashboard, scenario):
    with pixel_pair(dashboard, scenario) as pair:
        pair.each(lambda page: page.click(_TAB))
        pair.each(lambda page: page.wait_for_selector("#tabTelemetry:not([hidden])"))
        pair.assert_same(SELECTOR, "telemetry (all time)")
        pair.each(lambda page: page.click(_SESSION))
        pair.each(lambda page: page.wait_for_selector(f"{_SESSION}[aria-pressed='true']"))
        pair.assert_same(SELECTOR, "telemetry (session)")
        assert dashboard.page_errors == []


def test_interactions_are_the_pinned_ones(dashboard):
    assert run_interactions(dashboard, panel="telemetry") == 2
    assert dashboard.page_errors == []
    assert dashboard.console_errors == []


def test_metrics_are_refetched_when_the_telemetry_signature_changes(dashboard):
    _open_telemetry(dashboard, "base")
    page = dashboard.page
    count = lambda: sum(1 for url in dashboard.requests if url.split("?")[0].endswith("/api/metrics"))  # noqa: E731
    before = count()

    status = copy.deepcopy(scenarios.load("base")["status"])
    status["telemetry"]["all_time_gems"] = 99  # one of the inputs of the legacy signature
    metrics = copy.deepcopy(scenarios.load("base")["metrics"])
    metrics["all_time"]["total_gems"] = 99
    dashboard.responses[("GET", "/api/status")] = status
    dashboard.responses[("GET", "/api/metrics")] = metrics

    page.wait_for_function("document.getElementById('metricTotalGems').textContent.trim() === '99'")
    assert count() > before
    assert dashboard.page_errors == []
