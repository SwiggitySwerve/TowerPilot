"""The Preact header panel reproduces the legacy header: DOM goldens, pixels, interactions and a clean console."""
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


def _open(dashboard, scenario: str) -> None:
    dashboard.open(scenario, wait=scenario != "offline")
    page = dashboard.page
    if scenario == "offline":
        page.wait_for_function("!document.getElementById('connPill').hidden")
    page.wait_for_selector("#profilesList .profile-row")
    page.wait_for_selector("#runLedgerList > *")


@pytest.mark.parametrize("scenario", scenarios.names())
def test_header_dom_matches_the_legacy_golden(dashboard, scenario):
    _open(dashboard, scenario)
    tree = snapshot(dashboard.page, PANELS["header"])
    golden = json.loads((GOLDEN_DIR / scenario / "header.json").read_text(encoding="utf-8"))
    assert tree == golden
    allowed = EXPECTED_CONSOLE_ERRORS.get(scenario)
    assert [m for m in dashboard.console_errors if not (allowed and allowed in m)] == []
    assert dashboard.page_errors == []


@pytest.mark.parametrize("scenario", scenarios.names())
def test_header_is_pixel_identical_to_the_legacy_page(dashboard, scenario):
    assert_same_pixels(dashboard, scenario, PANELS["header"])
    assert dashboard.page_errors == []


def test_header_interactions_send_the_pinned_requests(dashboard):
    assert run_interactions(dashboard, "header") >= 1
    assert dashboard.console_errors == []
    assert dashboard.page_errors == []
