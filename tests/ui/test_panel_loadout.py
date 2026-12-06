"""The Preact Loadout panel: sub-tabs, ownership filters, presets, equipped slots bar, scan controls,
compactness/alignment, and instant .has-tip tooltips.

Per-scenario DOM goldens: test_legacy_dom.py. Pinned requests: test_legacy_interactions.py.
"""
from __future__ import annotations

import json

import pytest

from . import scenarios
from .interactions import run_interactions
from .panels import PANELS

pytestmark = pytest.mark.ui

SELECTOR = PANELS["loadout"]
# The offline scenario aborts /api/status on purpose; the browser logs each aborted fetch as a console error.
EXPECTED_CONSOLE_ERRORS = {"offline": "Failed to load resource"}
_TAB = "#sidebarTabs button[data-tab='loadout']"
_FILTERS = ("owned", "missing", "all")
_STORE = "import('/static/store.js')"


def _stray_errors(dashboard, scenario: str) -> list[str]:
    allowed = EXPECTED_CONSOLE_ERRORS.get(scenario)
    return [m for m in dashboard.console_errors if not (allowed and allowed in m)]


def _open_with_account_scan(dashboard, scenario: str) -> None:
    """Open ``scenario`` with the account document's scan state equal to the status feed's.

    The panel (like the legacy page) shows whichever of the two arrived last, so a test that reads the scan state
    must not depend on that race.
    """
    dashboard.install(scenario)
    dashboard.scenario["account"]["scan"] = dict(dashboard.scenario["status"]["scan"])
    dashboard.page.goto(dashboard.base_url + "/")
    dashboard.wait_for_render()


@pytest.mark.parametrize("scenario", scenarios.names())
def test_loadout_renders_cleanly_across_scenarios(dashboard, scenario):
    dashboard.open(scenario, wait=scenario != "offline")
    page = dashboard.page
    page.click(_TAB)
    page.wait_for_selector("#tabLoadout .catalog-cell")
    assert page.locator("#loadoutCards .catalog-cell").count() > 0
    page.click("#loadoutSubTabs button[data-subtab='modules']")
    assert page.locator("#subtabModules").is_visible()
    assert page.locator("#loadoutModules .catalog-cell").count() > 0
    assert _stray_errors(dashboard, scenario) == []
    assert dashboard.page_errors == []


def test_ownership_filters_and_subtabs_update_catalog_cleanly(dashboard):
    dashboard.open("base")
    page = dashboard.page
    page.click(_TAB)
    page.wait_for_selector("#tabLoadout .catalog-cell")

    all_cards = page.locator("#loadoutCards .catalog-cell").count()
    page.click("#loadoutOwnerFilter button[data-filter='owned']")
    owned_cards = page.locator("#loadoutCards .catalog-cell").count()
    page.click("#loadoutOwnerFilter button[data-filter='missing']")
    missing_cards = page.locator("#loadoutCards .catalog-cell").count()
    assert owned_cards > 0 and missing_cards > 0 and owned_cards + missing_cards == all_cards
    page.click("#loadoutOwnerFilter button[data-filter='all']")

    for sub, panel_id in (("modules", "#subtabModules"), ("workshop", "#subtabWorkshop"), ("uws", "#subtabUws")):
        page.click(f"#loadoutSubTabs button[data-subtab='{sub}']")
        assert page.locator(panel_id).is_visible()
        assert page.locator(f"{panel_id} .catalog-cell").count() > 0

    assert dashboard.console_errors == []
    assert dashboard.page_errors == []


def test_loadout_interactions_replay_in_order_on_one_page(dashboard):
    # One page across entries: a sub-tab left open by one entry must not leak into the next (UWs hides the presets)
    assert run_interactions(dashboard, panel="loadout") >= 8
    assert dashboard.console_errors == []
    assert dashboard.page_errors == []


def test_preset_pills_equipped_bar_slots_badge_and_compact_toolbar(dashboard):
    patch = {
        "active_card_slots": 4,
        "presets": ["Preset 2", "Preset 10"],
        "card_presets": {"Preset 1": ["Damage", {"slug": "card:health"}], "Preset 2": ["Range"]},
        "module_presets": {
            "Preset 1": {
                "cannon": {"name": "Astral Deliverance", "level": 140, "rarity": "Ancestral"},
                "armor": {"name": "Anti-Cube Portal", "rarity": "Legendary"},
                "core": {"name": "Pulsar Harmonizer"},
            },
            "Preset 2": {"generator": {"name": "Galaxy Compressor", "level": 7, "rarity": "Epic"}},
        },
    }
    dashboard.install("base")
    dashboard.scenario["account"] = scenarios._merge(dashboard.scenario["account"], patch)
    dashboard.page.goto(dashboard.base_url + "/")
    dashboard.wait_for_render()
    page = dashboard.page
    page.click(_TAB)
    page.wait_for_selector("#loadoutPresets .preset-summary-pill")

    # Controls row stays single-row even when cardSlotsBadge is visible; slots badge lives in the meta row.
    controls_box = page.locator("#tabLoadout .loadout-controls-row").bounding_box()
    assert controls_box is not None and controls_box["height"] <= 36, f"controls row wrapped: {controls_box}"
    assert page.locator("#cardSlotsBadge").text_content() == "4 slots"
    assert page.locator("#cardSlotsBadge").is_visible()

    # Presets filter toggles highlight state and uses instant .has-tip tooltips (no native title).
    pills = page.locator("#loadoutPresets .preset-summary-pill")
    assert pills.count() == 3
    for i in range(pills.count()):
        assert pills.nth(i).get_attribute("data-tip")
        assert pills.nth(i).get_attribute("title") is None

    pills.nth(1).click()
    assert pills.nth(1).get_attribute("aria-pressed") == "true"
    assert page.locator("#loadoutCards .catalog-cell.is-equipped").count() == 1
    assert page.locator("#loadoutCards .catalog-cell.not-in-preset").count() > 0
    pills.nth(1).click()
    assert pills.nth(1).get_attribute("aria-pressed") == "false"

    # Catalog tiles are compact and carry .has-tip tooltips with wiki hint (no native title double-tooltip).
    first_card = page.locator("#loadoutCards .catalog-cell").first
    card_box = first_card.bounding_box()
    assert card_box is not None and card_box["height"] <= 48, f"catalog tile too tall: {card_box}"
    assert "Click to open Wiki" in (first_card.get_attribute("data-tip") or "")
    assert first_card.get_attribute("title") is None

    # Modules equipped bar updates per preset and carries tooltips on equipped slots.
    page.click("#loadoutSubTabs button[data-subtab='modules']")
    assert page.locator("#loadoutModules .equipped-slots-grid .catalog-cell").count() == 3
    first_slot_tip = page.locator("#loadoutModules .equipped-slots-grid .catalog-cell").first.get_attribute("data-tip") or ""
    assert "Astral Deliverance" in first_slot_tip and "Preset: Preset 1" in first_slot_tip
    pills.nth(1).click()
    assert page.locator("#loadoutModules .equipped-slots-grid .catalog-cell").count() == 1

    # Workshop & UWs replace verbose helper prose with compact status + (i) .has-tip info trigger.
    page.click("#loadoutSubTabs button[data-subtab='workshop']")
    assert page.locator("#observeMeta").inner_text().strip() == "Base unlocks · Home"
    info_tip = page.locator("#loadoutInfoTip").get_attribute("data-tip") or ""
    assert "Base unlocks only" in info_tip and "Observe" in info_tip
    assert dashboard.console_errors == []
    assert dashboard.page_errors == []


def test_scan_request_bodies(dashboard):
    """Cards, Modules and Observe send exactly the bodies the legacy page sent; nothing opts into a paused run."""
    dashboard.open("base")
    page = dashboard.page
    page.click(_TAB)
    page.click("#loadoutPrimaryBtn")
    page.wait_for_function("document.getElementById('toast').textContent === 'Started Cards scan'")
    page.click("#loadoutSubTabs button[data-subtab='modules']")
    page.click("#loadoutPrimaryBtn")
    page.wait_for_function("document.getElementById('toast').textContent === 'Started Modules scan'")
    bodies = [(p["path"], p["body"]) for p in dashboard.posts]
    assert bodies == [
        ("/api/routines", {"action": "run", "task": "cards"}),
        ("/api/routines", {"action": "run", "task": "modules"}),
    ]
    assert not any("allow_paused_run" in json.dumps(b) or "queue_if_battle" in json.dumps(b) for _, b in bodies)


@pytest.mark.parametrize(
    ("scenario", "label", "disabled", "banner", "cancel_visible"),
    [
        ("scan_running", "Scanning…", True, "Scanning Cards · 12/40", True),
        ("scan_queued", "Scan Queued", True, "Scan queued: waiting for the next battle boundary", True),
        ("scan_error", "Read Cards", False, "Scan error: Scan stopped: Home not reached", False),
    ],
)
def test_primary_button_and_banner_follow_the_scan_state(dashboard, scenario, label, disabled, banner, cancel_visible):
    _open_with_account_scan(dashboard, scenario)
    page = dashboard.page
    page.click(_TAB)
    page.wait_for_selector("#tabLoadout .catalog-cell")
    assert page.locator("#loadoutPrimaryBtn").text_content() == label
    assert page.locator("#loadoutPrimaryBtn").is_disabled() is disabled
    assert page.locator("#scanBannerText").text_content() == banner
    assert page.locator("#cancelScanBtn").is_visible() is cancel_visible


_STALE_IDLE_JS = f"{_STORE}.then((s) => {{ s.account.peek().scan = {{ running: false, phase: 'idle' }}; }})"
_CLICK_THEN_READ_JS = """async (selector) => {
  document.querySelector(selector).click();
  for (let i = 0; i < 20; i++) await Promise.resolve();  // let Preact render; the account refetch cannot have landed
  const btn = document.getElementById('cancelScanBtn');
  const banner = document.getElementById('scanBannerText');
  return { cancel: Boolean(btn && !btn.hidden && btn.offsetParent !== null), banner: banner ? banner.textContent : null };
}"""


def test_a_running_scan_stays_visible_when_a_stale_idle_account_is_cached(dashboard):
    dashboard.install("scan_running")
    dashboard.scenario["account"]["presets"] = ["Preset 1", "Preset 2"]  # the base account lists no presets, so no pill
    dashboard.scenario["account"]["scan"] = dict(dashboard.scenario["status"]["scan"])
    dashboard.page.goto(dashboard.base_url + "/")
    dashboard.wait_for_render()
    page = dashboard.page
    expected = {"cancel": True, "banner": "Scanning Cards · 12/40"}
    for selector in (
        _TAB,
        "#loadoutSubTabs button[data-subtab='modules']",
        "#loadoutOwnerFilter button[data-filter='owned']",
        "#loadoutSubTabs button[data-subtab='cards']",
        "#loadoutPresets .preset-summary-pill",
    ):
        page.evaluate(_STALE_IDLE_JS)  # the cached account document says idle; the status poll says running
        assert page.evaluate(_CLICK_THEN_READ_JS, selector) == expected, selector


def test_an_inline_wiki_button_sets_the_wiki_request(dashboard):
    dashboard.open("base")
    page = dashboard.page
    page.click(_TAB)
    first = page.locator("#loadoutCards .catalog-cell").first
    slug = "card:damage"
    assert page.evaluate(f"{_STORE}.then((s) => s.wikiRequest.peek())") is None
    first.click()
    request = page.evaluate(f"{_STORE}.then((s) => s.wikiRequest.peek())")
    assert request["query"] == slug
    assert page.evaluate(f"{_STORE}.then((s) => s.wikiOpen.peek())") is True
    assert dashboard.page_errors == []


def _account_gets(dashboard) -> int:
    return sum(1 for url in dashboard.requests if url.split("?")[0].endswith("/api/account"))


def test_the_account_is_refetched_when_a_scan_finishes(dashboard):
    _open_with_account_scan(dashboard, "scan_running")
    page = dashboard.page
    page.click(_TAB)
    page.wait_for_function("document.getElementById('loadoutPrimaryBtn').textContent === 'Scanning…'")
    before = _account_gets(dashboard)
    done = {**dashboard.scenario["status"]["scan"], "running": False, "phase": "done", "detail": "", "progress": ""}
    dashboard.scenario["status"]["scan"] = done
    dashboard.scenario["account"]["scan"] = done
    page.clock.run_for(1100)  # the next 1 s status poll carries scan.running = false
    page.wait_for_function("document.getElementById('toast').textContent === 'Inventory scan complete'")
    for _ in range(50):  # the request event reaches the harness a moment after the page issued it
        if _account_gets(dashboard) > before:
            break
        page.wait_for_timeout(100)
    assert _account_gets(dashboard) > before
    page.wait_for_function("document.getElementById('loadoutPrimaryBtn').textContent !== 'Scanning…'")
    assert dashboard.page_errors == []


def test_the_panel_is_visible_only_on_its_tab(dashboard):
    dashboard.open("base")
    page = dashboard.page
    assert page.locator("#tabLoadout").is_hidden()
    page.click(_TAB)
    assert page.locator("#tabLoadout").is_visible()
    page.click("#sidebarTabs button[data-tab='telemetry']")
    assert page.locator("#tabLoadout").is_hidden()
