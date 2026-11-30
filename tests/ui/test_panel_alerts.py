"""The Preact alerts panel reproduces the legacy #alertStrip: DOM golden, pixels and every request it sends."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from . import scenarios
from .domsnap import snapshot
from .interactions import run_interactions
from .panels import PANELS
from .test_legacy_dom import EXPECTED_CONSOLE_ERRORS, _wait_for_data
from .visual import assert_same_pixels

pytestmark = pytest.mark.ui

GOLDEN_DIR = Path(__file__).parent / "golden"


@pytest.mark.parametrize("scenario", scenarios.names())
def test_alerts_dom_matches_the_legacy_golden(dashboard, scenario):
    dashboard.open(scenario, wait=scenario != "offline")
    _wait_for_data(dashboard.page, scenario)
    tree = snapshot(dashboard.page, PANELS["alerts"])
    golden = json.loads((GOLDEN_DIR / scenario / "alerts.json").read_text(encoding="utf-8"))
    assert json.dumps(tree, indent=1, sort_keys=True) == json.dumps(golden, indent=1, sort_keys=True)
    allowed = EXPECTED_CONSOLE_ERRORS.get(scenario)
    assert [m for m in dashboard.console_errors if not (allowed and allowed in m)] == []
    assert dashboard.page_errors == []


@pytest.mark.parametrize("scenario", scenarios.names())
def test_alerts_pixels_match_the_legacy_page(dashboard, scenario):
    assert_same_pixels(dashboard, scenario, PANELS["alerts"])
    assert dashboard.page_errors == []


def test_alerts_requests_match_the_interaction_table(dashboard):
    assert run_interactions(dashboard, panel="alerts") > 0
    assert dashboard.console_errors == []
    assert dashboard.page_errors == []
