"""The Preact Loadout panel against the legacy page: DOM goldens, legacy-vs-current DOM and pixels, requests, store links.

Goldens (``golden/<scenario>/loadout.json``) pin the default state (Cards sub-tab, filter All). The other states (both
sub-tabs with each ownership filter, the Workshop / UWs sub-tabs, the preset pills and the equipped-module bar) are
checked against the legacy page served from the pinned git ref, in a second browser context, by DOM tree and pixels.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from . import scenarios
from .domsnap import snapshot
from .interactions import run_interactions
from .panels import PANELS
from .visual import pixel_pair

pytestmark = pytest.mark.ui

GOLDEN_DIR = Path(__file__).parent / "golden"
SELECTOR = PANELS["loadout"]
# The offline scenario aborts /api/status on purpose; the browser logs each aborted fetch as a console error.
EXPECTED_CONSOLE_ERRORS = {"offline": "Failed to load resource"}
_TAB = "#sidebarTabs button[data-tab='loadout']"
_FILTERS = ("owned", "missing", "all")
_STORE = "import('/static/store.js')"


def _first_difference(a, b, path: str = "") -> str | None:
    """Where two snapshot trees first differ, as a readable path (a bare dict compare says nothing useful)."""
    if isinstance(a, dict) and isinstance(b, dict):
        for key in sorted(set(a) | set(b)):
            if key not in a or key not in b:
                return f"{path}/{key}: only in {'golden' if key in b else 'current'}"
            found = _first_difference(a[key], b[key], f"{path}/{key}")
            if found:
                return found
        return None
    if isinstance(a, list) and isinstance(b, list):
        for i in range(max(len(a), len(b))):
            if i >= len(a) or i >= len(b):
                return f"{path}[{i}]: length {len(a)} vs {len(b)}"
            found = _first_difference(a[i], b[i], f"{path}[{i}]")
            if found:
                return found
        return None
    return None if a == b else f"{path}: {a!r} != {b!r}"


def _assert_same_tree(current, expected, label: str) -> None:
    assert _first_difference(current, expected) is None, f"{label}: {_first_difference(current, expected)}"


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


def _equalise_scans(pair) -> None:
    """Same race guard as _open_with_account_scan, for a page pair that is already open (the account is refetched on
    the tab click, so editing the scenario now is enough)."""
    for side in (pair.current, pair.legacy):
        side.scenario["account"]["scan"] = dict(side.scenario["status"]["scan"])


def _open_loadout(dashboard, scenario: str) -> None:
    dashboard.open(scenario, wait=scenario != "offline")
    page = dashboard.page
    if scenario == "offline":
        page.wait_for_function("!document.getElementById('connPill').hidden")
    page.wait_for_selector("#profilesList .profile-row")
    page.click(_TAB)
    page.wait_for_selector("#tabLoadout .catalog-cell")


@pytest.mark.parametrize("scenario", scenarios.names())
def test_loadout_dom_matches_the_golden(dashboard, scenario):
    _open_loadout(dashboard, scenario)
    golden = json.loads((GOLDEN_DIR / scenario / "loadout.json").read_text(encoding="utf-8"))
    _assert_same_tree(snapshot(dashboard.page, SELECTOR), golden, "current vs golden")
    assert _stray_errors(dashboard, scenario) == []
    assert dashboard.page_errors == []


@pytest.mark.parametrize("scenario", scenarios.names())
def test_loadout_is_pixel_identical_to_the_legacy_page(dashboard, scenario):
    with pixel_pair(dashboard, scenario) as pair:
        _equalise_scans(pair)
        pair.each(lambda page: page.click(_TAB))
        pair.each(lambda page: page.wait_for_selector("#tabLoadout .catalog-cell"))
        pair.assert_same(SELECTOR, "loadout")
        assert _stray_errors(dashboard, scenario) == []
        assert dashboard.page_errors == []


def _same_tree(pair, label: str) -> None:
    _assert_same_tree(snapshot(pair.current.page, SELECTOR), snapshot(pair.legacy.page, SELECTOR), f"{label} (vs legacy)")
    pair.assert_same(SELECTOR, label)


def _walk(pair, subtabs: tuple[str, ...]) -> None:
    for sub in subtabs:
        pair.each(lambda page, sub=sub: page.click(f"#loadoutSubTabs button[data-subtab='{sub}']"))
        for flt in _FILTERS:
            pair.each(lambda page, flt=flt: page.click(f"#loadoutOwnerFilter button[data-filter='{flt}']"))
            _same_tree(pair, f"{sub}/{flt}")


@pytest.mark.parametrize("scenario", scenarios.names())
def test_cards_and_modules_with_every_ownership_filter_match_the_legacy_page(dashboard, scenario):
    with pixel_pair(dashboard, scenario) as pair:
        _equalise_scans(pair)
        pair.each(lambda page: page.click(_TAB))
        pair.each(lambda page: page.wait_for_selector("#tabLoadout .catalog-cell"))
        _walk(pair, ("cards", "modules"))
        assert _stray_errors(dashboard, scenario) == []
        assert dashboard.page_errors == []


def test_workshop_and_uws_sub_tabs_match_the_legacy_page(dashboard):
    with pixel_pair(dashboard, "base") as pair:
        pair.each(lambda page: page.click(_TAB))
        pair.each(lambda page: page.wait_for_selector("#tabLoadout .catalog-cell"))
        _walk(pair, ("workshop", "uws"))
        assert dashboard.page_errors == []


def test_preset_pills_the_equipped_bar_and_the_slots_badge_match_the_legacy_page(dashboard):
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
    with pixel_pair(dashboard, "base") as pair:
        for side in (pair.current, pair.legacy):
            side.scenario["account"] = scenarios._merge(side.scenario["account"], patch)
        # re-opening the tab refetches the account document on both pages
        pair.each(lambda page: page.click("#sidebarTabs button[data-tab='telemetry']"))
        pair.each(lambda page: page.click(_TAB))
        pair.each(lambda page: page.wait_for_selector("#loadoutPresets .preset-summary-pill"))
        _same_tree(pair, "presets listed")
        assert pair.current.page.locator("#cardSlotsBadge").text_content() == "4 slots"

        pair.each(lambda page: page.click("#loadoutPresets .preset-summary-pill >> nth=1"))
        _same_tree(pair, "preset 2 selected")
        pair.each(lambda page: page.click("#loadoutPresets .preset-summary-pill >> nth=1"))
        _same_tree(pair, "preset 2 unselected")

        pair.each(lambda page: page.click("#loadoutSubTabs button[data-subtab='modules']"))
        _same_tree(pair, "modules, equipped bar")
        pair.each(lambda page: page.click("#loadoutPresets .preset-summary-pill >> nth=1"))
        _same_tree(pair, "modules, preset 2 bar")
        assert pair.current.page.locator("#loadoutModules .equipped-slots-grid .catalog-cell").count() == 1
        for flt in _FILTERS:
            pair.each(lambda page, flt=flt: page.click(f"#loadoutOwnerFilter button[data-filter='{flt}']"))
            _same_tree(pair, f"modules, preset 2, {flt}")
        assert dashboard.page_errors == []


def test_loadout_interactions_send_the_same_requests_as_the_legacy_table(dashboard):
    assert run_interactions(dashboard, panel="loadout") >= 8
    assert dashboard.page_errors == []
    assert dashboard.console_errors == []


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
