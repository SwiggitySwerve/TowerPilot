"""The final page renders pixel-for-pixel what the legacy page (legacy_ref.txt) renders, panel by panel in every scenario.

Exception: the panels in visual.LEGACY_DIVERGED are intentionally no longer legacy-identical (user-approved redesigns);
they are skipped in the pixel comparison and kept honest by their DOM goldens and panel tests. Their new height would
shift sibling panels, so pixel_pair removes them from layout (display: none) on both pages and the remaining panels
are compared at identical positions.
"""
from __future__ import annotations

import pytest

from . import scenarios
from .panels import PANELS
from .visual import LEGACY_DIVERGED, assert_all_panels_same, pixel_pair

pytestmark = pytest.mark.ui
# The offline scenario aborts /api/status on purpose; the browser logs each aborted fetch as a console error.
EXPECTED_CONSOLE_ERRORS = {"offline": "Failed to load resource"}


@pytest.mark.parametrize("scenario", scenarios.names())
def test_every_panel_is_pixel_identical_to_the_legacy_page(dashboard, scenario):
    with pixel_pair(dashboard, scenario) as pair:
        assert_all_panels_same(pair, scenario)
        allowed = EXPECTED_CONSOLE_ERRORS.get(scenario)
        assert [m for m in dashboard.console_errors if not (allowed and allowed in m)] == []
        assert dashboard.page_errors == []


def test_assert_same_pixels_single_selector(dashboard):
    with pixel_pair(dashboard, "base") as pair:
        pair.each(lambda page: page.evaluate("() => document.querySelector('#profilesList .profile-row button[title^=\"Edit \"]').click()"))
        pair.each(lambda page: page.wait_for_selector("#profileDrawer:not([hidden])"))
        pair.assert_same("#profileDrawer")


def test_the_helper_reports_a_real_difference(dashboard):
    with pixel_pair(dashboard, "base") as pair:
        pair.each(lambda page: page.evaluate("() => document.querySelector('#profilesList .profile-row button[title^=\"Edit \"]').click()"))
        pair.each(lambda page: page.wait_for_selector("#profileDrawer:not([hidden])"))
        pair.current.page.evaluate("document.querySelector('#profileDrawer').style.opacity = '0.5'")
        with pytest.raises(AssertionError, match="pixels differ"):
            pair.assert_same("#profileDrawer")


def test_the_diverged_panels_are_out_of_layout_on_both_pages(dashboard):
    boxes = "(sel) => { const el = document.querySelector(sel); return el ? el.getClientRects().length : -1; }"
    with pixel_pair(dashboard, "base") as pair:
        pair.each(lambda page: page.evaluate("() => document.querySelector('#profilesList .profile-row button[title^=\"Edit \"]').click()"))
        pair.each(lambda page: page.wait_for_selector("#profileDrawer:not([hidden])"))
        for page in (pair.current.page, pair.legacy.page):
            for name in LEGACY_DIVERGED:
                assert page.evaluate(boxes, PANELS[name]) == 0
            assert page.evaluate(boxes, PANELS["profile_drawer"]) > 0


def test_only_expected_panels_are_exempt_from_the_legacy_pixels():
    assert LEGACY_DIVERGED == {"header", "alerts", "stream", "master", "routines", "profiles", "flow", "history", "loadout", "telemetry"}
    assert LEGACY_DIVERGED <= set(PANELS)
    assert not {"wiki", "profile_drawer"} & LEGACY_DIVERGED
