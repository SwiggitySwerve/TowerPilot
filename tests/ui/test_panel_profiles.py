"""The Preact Profiles panel renders what the legacy panel rendered: DOM goldens, pixels, requests and the drawer signal."""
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
SELECTOR = PANELS["profiles"]
# The offline scenario aborts /api/status on purpose; the browser logs each aborted fetch as a console error.
EXPECTED_CONSOLE_ERRORS = {"offline": "Failed to load resource"}


def _wait_for_profiles(page, scenario: str) -> None:
    if scenario == "offline":
        page.wait_for_function("!document.getElementById('connPill').hidden")
    page.wait_for_selector("#profilesList .profile-row")


def _assert_no_console_errors(dashboard, scenario: str) -> None:
    allowed = EXPECTED_CONSOLE_ERRORS.get(scenario)
    assert [m for m in dashboard.console_errors if not (allowed and allowed in m)] == []
    assert dashboard.page_errors == []


@pytest.mark.parametrize("scenario", scenarios.names())
def test_profiles_dom_matches_the_legacy_golden(dashboard, scenario):
    dashboard.open(scenario, wait=scenario != "offline")
    _wait_for_profiles(dashboard.page, scenario)
    golden = json.loads((GOLDEN_DIR / scenario / "profiles.json").read_text(encoding="utf-8"))
    assert snapshot(dashboard.page, SELECTOR) == golden
    _assert_no_console_errors(dashboard, scenario)


@pytest.mark.parametrize("scenario", scenarios.names())
def test_profiles_pixels_match_the_legacy_page(dashboard, scenario):
    assert_same_pixels(dashboard, scenario, SELECTOR)


@pytest.mark.parametrize("scenario", scenarios.names())
def test_profiles_render_without_console_errors(dashboard, scenario):
    dashboard.open(scenario, wait=scenario != "offline")
    _wait_for_profiles(dashboard.page, scenario)
    assert dashboard.page.locator("[data-panel='profiles'] #profilesList").count() == 1
    assert dashboard.page.evaluate("import('/static/panels/profiles.js').then((m) => m.enabled)") is True
    _assert_no_console_errors(dashboard, scenario)


def test_profiles_requests_match_the_pinned_interactions(dashboard):
    assert run_interactions(dashboard, "profiles") > 0
    assert dashboard.page_errors == []


def test_edit_sets_the_profile_drawer_signal(dashboard):
    dashboard.open("base")
    _wait_for_profiles(dashboard.page, "base")
    expected = dashboard.scenario["profiles"]["profiles"][0]["id"]
    dashboard.page.click("#profilesList .profile-row button[title^='Edit ']")
    dashboard.page.wait_for_selector("#profileDrawer:not([hidden])")
    assert dashboard.page.evaluate("import('/static/store.js').then((s) => s.profileDrawer.peek())") == expected
    assert dashboard.console_errors == []
    assert dashboard.page_errors == []
