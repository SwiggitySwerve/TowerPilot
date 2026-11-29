"""Smoke test for the legacy dashboard under the harness: renders, no errors, panels resolve, nothing leaves the origin."""
from __future__ import annotations

import pytest

from . import scenarios
from .domsnap import snapshot
from .panels import PANELS

pytestmark = pytest.mark.ui


def test_base_scenario_renders_cleanly(dashboard, live_server):
    dashboard.open("base")
    page = dashboard.page

    assert page.title() == "Tower Pilot"
    assert page.locator("#versionTag").inner_text() == "v2.0.0-alpha"
    assert dashboard.console_errors == []
    assert dashboard.page_errors == []

    for name, selector in PANELS.items():
        assert page.locator(selector).count() == 1, f"panel {name!r} ({selector}) must match exactly one element"

    stray = [url for url in dashboard.requests if not url.startswith(live_server + "/")]
    assert stray == []
    assert any(url.startswith(live_server + "/api/status") for url in dashboard.requests)


def test_domsnap_reads_rendered_state(dashboard):
    dashboard.open("base")
    harvest = snapshot(dashboard.page, "#harvestBtn")
    assert harvest["tag"] == "button"
    assert harvest["attrs"]["aria-pressed"] == "true"
    assert "Gem Harvesting: ON" in str(harvest["children"])
    assert snapshot(dashboard.page, "#streamImg")["attrs"]["src"] == "/api/stream.mjpg"


def test_module_page_serves_harness_html(module_page, live_server):
    harness = module_page("<!doctype html><title>h</title><p id='x'>hi</p>")
    assert harness.page.locator("#x").inner_text() == "hi"
    assert harness.page.url == live_server + "/__harness__.html"


def test_overlay_routes_can_abort_an_endpoint(dashboard, tmp_path, monkeypatch):
    overlay_dir = tmp_path / "overlays"
    overlay_dir.mkdir()
    (overlay_dir / "offline.json").write_text('{"routes": {"/api/status": "abort"}}', encoding="utf-8")
    monkeypatch.setattr(scenarios, "_OVERLAYS", overlay_dir)

    assert scenarios.names() == ["base", "offline"]
    dashboard.open("offline", wait=False)
    dashboard.page.wait_for_function("!document.getElementById('connPill').hidden")
    assert dashboard.page.locator("#connPill").inner_text().strip() == "Server Offline"
