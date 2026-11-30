"""The Preact routines panel: legacy DOM goldens, legacy pixels, pinned requests and the catalog-driven seventh row."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from . import scenarios
from .domsnap import snapshot
from .interactions import run_interactions
from .panels import PANELS
from .visual import assert_same_pixels

pytestmark = pytest.mark.ui

GOLDEN_DIR = Path(__file__).parent / "golden"
# The offline scenario aborts /api/status on purpose; the browser logs each aborted fetch as a console error.
EXPECTED_CONSOLE_ERRORS = {"offline": "Failed to load resource"}


def _wait_for_data(page, scenario: str) -> None:
    if scenario == "offline":
        page.wait_for_function("!document.getElementById('connPill').hidden")
    page.wait_for_selector("#profilesList .profile-row")
    page.wait_for_selector("#runLedgerList > *")
    page.wait_for_function("document.getElementById('metricTotalGems').textContent.trim() !== '—'")


def _assert_clean(dashboard, scenario: str) -> None:
    allowed = EXPECTED_CONSOLE_ERRORS.get(scenario)
    assert [m for m in dashboard.console_errors if not (allowed and allowed in m)] == []
    assert dashboard.page_errors == []


@pytest.mark.parametrize("scenario", scenarios.names())
def test_routines_dom_equals_the_legacy_golden(dashboard, scenario):
    dashboard.open(scenario, wait=scenario != "offline")
    _wait_for_data(dashboard.page, scenario)
    dashboard.page.wait_for_selector(f"{PANELS['routines']} .routine-row")
    tree = snapshot(dashboard.page, PANELS["routines"])
    golden = json.loads((GOLDEN_DIR / scenario / "routines.json").read_text(encoding="utf-8"))
    assert tree == golden
    _assert_clean(dashboard, scenario)


@pytest.mark.parametrize("scenario", scenarios.names())
def test_routines_pixels_equal_the_legacy_page(dashboard, scenario):
    assert_same_pixels(dashboard, scenario, PANELS["routines"])
    _assert_clean(dashboard, scenario)


def test_routines_send_the_pinned_requests(dashboard):
    assert run_interactions(dashboard, panel="routines") > 0
    _assert_clean(dashboard, "base")


_EXTRA = {
    "id": "extra_probe",
    "label": "Extra",
    "name": "Extra Probe",
    "group": "data",
    "hint": "A routine the dashboard has never heard of",
    "auto_key": None,
    "interval_key": None,
    "has_home_path": False,
}
_EXTRA_AVAILABLE = {"available": True, "context": "battle", "message": "", "reason": None, "via": "battle_menu"}


def test_a_seventh_catalog_entry_renders_a_row_and_runs_by_its_id(dashboard):
    dashboard.install("base")
    routines = dashboard.scenario["status"]["routines"]
    routines["catalog"].append(dict(_EXTRA))
    routines["availability"]["extra_probe"] = dict(_EXTRA_AVAILABLE)
    dashboard.page.goto(dashboard.base_url + "/")
    dashboard.wait_for_render()

    page = dashboard.page
    rows = page.locator(f"{PANELS['routines']} .routine-row")
    assert rows.count() == 7
    row = rows.nth(6)
    assert row.locator(".gem-name").inner_text() == "Extra Probe"
    assert row.get_attribute("title") == _EXTRA["hint"]
    assert row.locator("#routine-extra_probe-meta").count() == 1
    assert row.locator("#routine-extra_probe-auto").count() == 0  # no auto_key, no toggle
    run = row.locator("#routine-extra_probe-run")
    assert run.is_enabled()

    run.click()
    page.wait_for_timeout(300)
    assert [(p["method"], p["path"], p["body"]) for p in dashboard.posts] == [
        ("POST", "/api/routines", {"action": "run", "task": "extra_probe"})
    ]
    _assert_clean(dashboard, "base")


def test_a_server_side_unavailable_routine_keeps_run_disabled_with_the_servers_message(dashboard):
    dashboard.install("base")
    routines = dashboard.scenario["status"]["routines"]
    routines["availability"]["daily_quests"] = {**_EXTRA_AVAILABLE, "available": False, "message": "Not in battle"}
    dashboard.page.goto(dashboard.base_url + "/")
    dashboard.wait_for_render()
    run = dashboard.page.locator("#runDailyBtn")
    assert run.is_disabled()
    assert run.get_attribute("title") == "Not in battle"
