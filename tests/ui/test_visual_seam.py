"""The final page renders pixel-for-pixel what the legacy page (legacy_ref.txt) renders, panel by panel in every scenario."""
from __future__ import annotations

import pytest

from . import scenarios
from .visual import assert_all_panels_same, assert_same_pixels, pixel_pair

pytestmark = pytest.mark.ui


@pytest.mark.parametrize("scenario", scenarios.names())
def test_every_panel_is_pixel_identical_to_the_legacy_page(dashboard, scenario):
    with pixel_pair(dashboard, scenario) as pair:
        assert_all_panels_same(pair, scenario)
        assert dashboard.page_errors == []


def test_assert_same_pixels_single_selector(dashboard):
    assert_same_pixels(dashboard, "base", "section[aria-label='Profiles']")


def test_the_helper_reports_a_real_difference(dashboard):
    with pixel_pair(dashboard, "base") as pair:
        pair.current.page.evaluate("document.querySelector('header.app-header').style.opacity = '0.5'")
        with pytest.raises(AssertionError, match="pixels differ"):
            pair.assert_same("header.app-header")
