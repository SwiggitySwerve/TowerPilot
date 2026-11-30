"""The Preact stream panel (card 'Emulator Stream' with the docked Current Run cells) reproduces the legacy panel."""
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
SELECTOR = PANELS["stream"]
# The offline scenario aborts /api/status on purpose; the browser logs each aborted fetch as a console error.
EXPECTED_CONSOLE_ERRORS = {"offline": "Failed to load resource"}


def _wait_for_data(page, scenario: str) -> None:
    if scenario == "offline":
        page.wait_for_function("!document.getElementById('connPill').hidden")
    page.wait_for_selector("#profilesList .profile-row")
    page.wait_for_selector("#runLedgerList > *")
    page.wait_for_function("document.getElementById('metricTotalGems').textContent.trim() !== '—'")


@pytest.mark.parametrize("scenario", scenarios.names())
def test_stream_dom_matches_the_legacy_golden(dashboard, scenario):
    dashboard.open(scenario, wait=scenario != "offline")
    _wait_for_data(dashboard.page, scenario)
    golden = json.loads((GOLDEN_DIR / scenario / "stream.json").read_text(encoding="utf-8"))
    assert snapshot(dashboard.page, SELECTOR) == golden

    allowed = EXPECTED_CONSOLE_ERRORS.get(scenario)
    assert [m for m in dashboard.console_errors if not (allowed and allowed in m)] == []
    assert dashboard.page_errors == []


@pytest.mark.parametrize("scenario", scenarios.names())
def test_stream_is_pixel_identical_to_the_legacy_page(dashboard, scenario):
    assert_same_pixels(dashboard, scenario, SELECTOR)
    assert dashboard.page_errors == []


def test_stream_interactions_send_the_pinned_requests(dashboard):
    assert run_interactions(dashboard, panel="stream") >= 1
    assert dashboard.console_errors == []
    assert dashboard.page_errors == []


_POLL_THREE = """async () => {
  const s = await import('/static/store.js');
  for (let i = 0; i < 3; i++) await s.pollNow();
}"""


def test_stream_img_element_is_stable_across_polls(dashboard):
    page = dashboard.page
    dashboard.open("base")
    _wait_for_data(page, "base")
    handle = page.locator("#streamImg").element_handle()
    page.evaluate("el => { el.dataset.identity = 'kept'; }", handle)
    src = page.evaluate("el => el.getAttribute('src')", handle)

    page.evaluate(_POLL_THREE)

    assert page.evaluate("([a, b]) => a === b", [handle, page.locator("#streamImg").element_handle()])
    assert page.evaluate("el => el.isConnected && el.dataset.identity", handle) == "kept"
    assert page.evaluate("el => el.getAttribute('src')", handle) == src == "/api/stream.mjpg"
    assert dashboard.console_errors == []
    assert dashboard.page_errors == []


def test_stream_img_reloads_with_a_cache_buster_after_an_offline_recovery(dashboard):
    page = dashboard.page
    dashboard.open("base")
    _wait_for_data(page, "base")
    handle = page.locator("#streamImg").element_handle()
    page.evaluate("async () => { (await import('/static/store.js')).streamReload.value = 1234; }")
    page.wait_for_function("el => el.getAttribute('src') === '/api/stream.mjpg?t=1234'", arg=handle)
    assert page.evaluate("([a, b]) => a === b", [handle, page.locator("#streamImg").element_handle()])
