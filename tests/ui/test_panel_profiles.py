"""The Preact Profiles panel: a clean console, requests and the drawer signal. Per-scenario DOM goldens and legacy pixels: test_legacy_dom.py and test_visual_seam.py."""
from __future__ import annotations

import pytest

from . import scenarios
from .interactions import run_interactions

pytestmark = pytest.mark.ui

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
