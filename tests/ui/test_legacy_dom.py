"""Legacy dashboard DOM goldens: every scenario x every panel, recorded from the unmodified legacy page.

The goldens in ``tests/ui/golden/<scenario>/<panel>.json`` are the normalised ``domsnap.snapshot`` trees the rebuilt
Preact panels must reproduce. Regenerate them (from the legacy page only) with ``TP_UPDATE_GOLDEN=1``.

Per scenario the page is opened once and the panels are read in a fixed order, because the tabs and drawers change
what is hidden: the always-mounted panels first, then History, then the Loadout and Telemetry tabs, then the wiki
drawer (one entry loaded), then the profile drawer (opened by Edit on the first profile).
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from . import scenarios
from .domsnap import snapshot
from .panels import PANELS

pytestmark = pytest.mark.ui

GOLDEN_DIR = Path(__file__).parent / "golden"
UPDATE = os.environ.get("TP_UPDATE_GOLDEN") == "1"
# The offline scenario aborts /api/status on purpose; the browser logs each aborted fetch as a console error.
EXPECTED_CONSOLE_ERRORS = {"offline": "Failed to load resource"}
STATIC_PANELS = ("header", "alerts", "stream", "master", "routines", "profiles", "flow")


def _scenario_names() -> list[str]:
    return scenarios.names()


def _wait_for_data(page, scenario: str) -> None:
    if scenario == "offline":
        page.wait_for_function("!document.getElementById('connPill').hidden")
    page.wait_for_selector("#profilesList .profile-row")
    page.wait_for_selector("#runLedgerList > *")
    page.wait_for_function("document.getElementById('metricTotalGems').textContent.trim() !== '—'")


def _open_tab(page, tab: str) -> None:
    page.click(f"#sidebarTabs button[data-tab='{tab}']")


def _read_panels(dashboard, scenario: str) -> dict[str, dict]:
    page = dashboard.page
    snaps: dict[str, dict] = {}

    def take(name: str) -> None:
        snaps[name] = snapshot(page, PANELS[name])

    for name in STATIC_PANELS:
        take(name)
    take("history")

    _open_tab(page, "loadout")
    page.wait_for_selector("#tabLoadout .catalog-cell")
    take("loadout")

    _open_tab(page, "telemetry")
    page.wait_for_selector("#tabTelemetry:not([hidden])")
    take("telemetry")

    page.click("#openWikiBtn")
    page.wait_for_selector("#wikiDrawer:not([hidden])")
    page.fill("#wikiSearchInput", "Damage")
    page.press("#wikiSearchInput", "Enter")
    page.wait_for_function("document.getElementById('wikiTitle').textContent.trim() === 'Damage'")
    page.wait_for_function("document.getElementById('wikiContent').children.length > 0")
    page.wait_for_selector("#wikiResults > *")
    take("wiki")
    page.click("#closeWikiBtn")
    page.wait_for_selector("#wikiDrawer[hidden]", state="attached")

    page.click("#profilesList .profile-row button[title^='Edit ']")
    page.wait_for_selector("#profileDrawer:not([hidden])")
    take("profile_drawer")
    return snaps


def _dump(tree: dict) -> str:
    return json.dumps(tree, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


@pytest.mark.parametrize("scenario", _scenario_names())
def test_legacy_dom_matches_goldens(dashboard, scenario):
    dashboard.open(scenario, wait=scenario != "offline")
    _wait_for_data(dashboard.page, scenario)
    snaps = _read_panels(dashboard, scenario)
    assert set(snaps) == set(PANELS)

    allowed = EXPECTED_CONSOLE_ERRORS.get(scenario)
    stray = [m for m in dashboard.console_errors if not (allowed and allowed in m)]
    assert stray == []
    assert dashboard.page_errors == []

    problems: list[str] = []
    for panel, tree in snaps.items():
        path = GOLDEN_DIR / scenario / f"{panel}.json"
        if UPDATE:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(_dump(tree), encoding="utf-8", newline="\n")
        elif not path.is_file():
            problems.append(f"{panel}: missing golden {path} (run with TP_UPDATE_GOLDEN=1 on the legacy page)")
        elif json.loads(path.read_text(encoding="utf-8")) != tree:
            problems.append(f"{panel}: differs from {path}")
    assert problems == []
