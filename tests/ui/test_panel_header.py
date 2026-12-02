"""The Preact header panel: interactions and a clean console. Per-scenario DOM goldens and legacy pixels: test_legacy_dom.py and test_visual_seam.py."""
from __future__ import annotations

import pytest

from .interactions import run_interactions

pytestmark = pytest.mark.ui


def test_header_interactions_send_the_pinned_requests(dashboard):
    assert run_interactions(dashboard, "header") >= 1
    assert dashboard.console_errors == []
    assert dashboard.page_errors == []
