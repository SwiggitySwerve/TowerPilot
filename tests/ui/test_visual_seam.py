"""The final page renders pixel-for-pixel what the legacy page (legacy_ref.txt) renders, panel by panel in every scenario.

Exception: the panels in visual.LEGACY_DIVERGED ('alerts' and 'routines') are intentionally no longer legacy-identical.
P7 (user decisions, 2026-11-30) adds the run-state line and controls to the alerts strip and the "Battle History" label
to the routines card; those two are skipped in the pixel comparison and kept honest by their DOM goldens. Their new
height would still move every panel below them, so pixel_pair removes both from layout (display: none) on both pages and
the other ten panels are compared at identical positions.
"""
from __future__ import annotations

import pytest

from . import scenarios
from .panels import PANELS
from .visual import LEGACY_DIVERGED, assert_all_panels_same, assert_same_pixels, pixel_pair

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
    assert_same_pixels(dashboard, "base", "section[aria-label='Run Flow and Guards']")


def test_the_helper_reports_a_real_difference(dashboard):
    with pixel_pair(dashboard, "base") as pair:
        pair.current.page.evaluate("document.querySelector('header.app-header').style.opacity = '0.5'")
        with pytest.raises(AssertionError, match="pixels differ"):
            pair.assert_same("header.app-header")


def test_the_diverged_panels_are_out_of_layout_on_both_pages(dashboard):
    boxes = "(sel) => { const el = document.querySelector(sel); return el ? el.getClientRects().length : -1; }"
    with pixel_pair(dashboard, "base") as pair:
        for page in (pair.current.page, pair.legacy.page):
            assert page.evaluate(boxes, PANELS["alerts"]) == 0
            assert page.evaluate(boxes, PANELS["routines"]) == 0
            assert page.evaluate(boxes, PANELS["master"]) > 0


def test_only_alerts_and_routines_are_exempt_from_the_legacy_pixels():
    assert LEGACY_DIVERGED <= set(PANELS)
    assert not {"header", "flow", "profiles", "master", "stream"} & LEGACY_DIVERGED
