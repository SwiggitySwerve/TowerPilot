"""The Preact Telemetry panel (panels/telemetry.js): DOM goldens, live refetch, alignment & tooltip polish.

Per-scenario DOM goldens: test_legacy_dom.py. Requests: test_legacy_interactions.py.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from towerpilot.gem_rules import gem_totals

from . import scenarios
from .domsnap import snapshot
from .panels import PANELS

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
def test_dom_matches_the_golden_in_both_scopes(dashboard, scenario):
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


def test_unknown_profile_rate_and_zero_completed_run_rate_stay_distinct(dashboard):
    dashboard.install("base")
    metrics = dashboard.scenario["metrics"]
    for row in metrics["by_profile"].values():
        row["gems_per_hour"] = None
    metrics["all_time"].update(gem_totals(3, 1), gems_per_hour=0, timed_duration_sec=3600)
    metrics["session"].update(gem_totals(2, 1), gems_per_hour=None, timed_duration_sec=0)
    page = dashboard.page
    page.goto(dashboard.base_url + "/")
    dashboard.wait_for_render()
    _wait_loaded(page, "base")
    page.click(_TAB)
    assert page.locator("#metricGemsPerHour").inner_text() == "0/hr"
    assert page.locator(".metric-profile-row .metric-gph").first.inner_text() == "—"
    page.click(_SESSION)
    assert page.locator("#metricGemsPerHour").inner_text() == "—"
    assert dashboard.page_errors == []


def test_telemetry_kpi_strip_profile_table_and_activity_are_compact_and_aligned(dashboard):
    dashboard.install("base")
    dashboard.scenario["metrics"]["by_profile"] = {
        "farm-default": {
            "profile_id": "farm-default",
            "profile_name": "Farming",
            "runs": 12,
            "avg_wave": 6420,
            "best_wave": 7105,
            "avg_duration_sec": 7200.0,
            "coins_per_hour_fmt": "4.41T",
            "gems_per_hour": 14.5,
            **gem_totals(110, 70),
        },
        "tier-push": {
            "profile_id": "tier-push",
            "profile_name": "Tier Push",
            "runs": 2,
            "avg_wave": 1820,
            "best_wave": 1950,
            "avg_duration_sec": 3600.0,
            "coins_per_hour_fmt": "",
            "gems_per_hour": 6.2,
            **gem_totals(8, 4),
        },
        "tournament": {
            "profile_id": "tournament",
            "profile_name": "Tournament",
            "runs": 1,
            "avg_wave": 950,
            "best_wave": 950,
            "avg_duration_sec": 1800.0,
            "coins_per_hour_fmt": "320.0M",
            "gems_per_hour": 0.0,
            **gem_totals(0, 0),
        },
    }
    dashboard.page.goto(dashboard.base_url + "/")
    dashboard.wait_for_render()
    page = dashboard.page
    _wait_loaded(page, "base")
    page.click(_TAB)
    page.wait_for_selector("#tabTelemetry:not([hidden])")

    # 4-column single-row KPI strip with instant .has-tip tooltips (no native title double-tooltip).
    cells = page.locator("#metricsSection .metrics-strip .metric-cell")
    assert cells.count() == 4
    ys = [round(cells.nth(i).bounding_box()["y"], 1) for i in range(4)]
    assert len(set(ys)) == 1, f"KPI strip cells did not sit on one row: {ys}"
    strip_box = page.locator("#metricsSection .metrics-strip").bounding_box()
    assert strip_box is not None and strip_box["height"] <= 56, f"KPI strip too tall: {strip_box}"
    for i in range(4):
        assert cells.nth(i).get_attribute("data-tip"), f"KPI cell {i} missing data-tip"
        assert cells.nth(i).get_attribute("title") is None

    # Per-profile table header + rows align vertically across every column even when Coins/hr is missing.
    assert page.locator("#metricsByProfileList .metric-profile-head").count() == 1
    rows = page.locator("#metricsByProfileList .metric-profile-row")
    assert rows.count() == 3
    for col in (".metric-col-name", ".metric-col-runs", ".metric-col-cph", ".metric-col-gph"):
        head_x = round(page.locator(f"#metricsByProfileList .metric-profile-head {col}").bounding_box()["x"], 1)
        row_xs = [round(rows.nth(i).locator(col).bounding_box()["x"], 1) for i in range(3)]
        assert len(set([head_x, *row_xs])) == 1, f"profile column {col} misaligned: head={head_x}, rows={row_xs}"
    assert "farm" in (rows.nth(0).locator(".profile-chip").get_attribute("class") or "").split()
    assert "push" in (rows.nth(1).locator(".profile-chip").get_attribute("class") or "").split()
    assert "tournament" in (rows.nth(2).locator(".profile-chip").get_attribute("class") or "").split()

    # Profile row tooltips carry wave/duration and gem breakdown.
    first_name_tip = rows.nth(0).locator(".metric-col-name").get_attribute("data-tip") or ""
    assert "Avg W6420" in first_name_tip and "Best W7105" in first_name_tip
    first_gph_tip = rows.nth(0).locator(".metric-col-gph").get_attribute("data-tip") or ""
    assert "800 gems from 180 logged collections" in first_gph_tip and "Ad 110 × 6 = 660" in first_gph_tip

    # Activity list aligns flush with the metrics strip left edge and shows item count.
    act_box = page.locator("#activityList").bounding_box()
    assert act_box is not None and abs(act_box["x"] - strip_box["x"]) <= 1.0, (
        f"activity list misaligned with metrics strip: {act_box['x']} vs {strip_box['x']}"
    )
    assert page.locator("#activityCount").inner_text().strip() == "8"
    assert dashboard.console_errors == []
    assert dashboard.page_errors == []
