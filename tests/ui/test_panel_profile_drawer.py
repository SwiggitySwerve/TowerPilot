"""The Preact profile editor drawer against the legacy goldens, the legacy pixels and the pinned requests."""
from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from . import scenarios
from .domsnap import snapshot
from .interactions import run_interactions
from .panels import PANELS
from .visual import pixel_pair

pytestmark = pytest.mark.ui

GOLDEN = Path(__file__).parent / "golden"
DRAWER = PANELS["profile_drawer"]
EDIT_FIRST = "#profilesList .profile-row button[title^='Edit ']"
# The offline scenario aborts /api/status on purpose; the browser logs each aborted fetch as a console error.
EXPECTED_CONSOLE_ERRORS = {"offline": "Failed to load resource"}


def _golden(scenario: str, name: str) -> dict:
    return json.loads((GOLDEN / scenario / f"{name}.json").read_text(encoding="utf-8"))


def _ready(page) -> None:
    page.wait_for_selector("#profilesList .profile-row")


def _stray_console_errors(dashboard, scenario: str) -> list[str]:
    allowed = EXPECTED_CONSOLE_ERRORS.get(scenario)
    return [m for m in dashboard.console_errors if not (allowed and allowed in m)]


def test_the_panel_is_enabled_and_owns_the_drawer(dashboard):
    dashboard.open("base")
    _ready(dashboard.page)
    assert dashboard.page.locator(f"{DRAWER} #profileForm").count() == 1
    assert dashboard.page.locator(DRAWER).get_attribute("hidden") is not None


@pytest.mark.parametrize("scenario", scenarios.names())
def test_edit_first_profile_matches_the_legacy_dom(dashboard, scenario):
    dashboard.open(scenario, wait=scenario != "offline")
    page = dashboard.page
    if scenario == "offline":
        page.wait_for_function("!document.getElementById('connPill').hidden")
    _ready(page)
    page.click(EDIT_FIRST)
    page.wait_for_selector(f"{DRAWER}:not([hidden])")
    assert snapshot(page, DRAWER) == _golden(scenario, "profile_drawer")
    assert _stray_console_errors(dashboard, scenario) == []
    assert dashboard.page_errors == []


def test_push_tournament_and_new_variants_match_the_legacy_dom(dashboard):
    dashboard.open("base")
    page = dashboard.page
    _ready(page)
    for name, title in (("push", "Edit Tier Push"), ("tournament", "Edit Tournament")):
        page.click(f"#profilesList .profile-row button[title='{title}']")
        page.wait_for_selector(f"{DRAWER}:not([hidden])")
        assert snapshot(page, DRAWER) == _golden("base", f"profile_drawer__{name}")
        page.click("#closeProfileDrawerBtn")
        page.wait_for_selector(f"{DRAWER}[hidden]", state="attached")
    page.click("#newProfileBtn")
    page.wait_for_selector(f"{DRAWER}:not([hidden])")
    assert snapshot(page, DRAWER) == _golden("base", "profile_drawer__new")
    assert dashboard.console_errors == []
    assert dashboard.page_errors == []


# The drawer's content is the same in every scenario but its profile list (profile_badges) and the page chrome around it.
@pytest.mark.parametrize("scenario", ["base", "profile_badges", "offline"])
def test_edit_first_profile_is_pixel_identical_to_the_legacy_page(dashboard, scenario):
    with pixel_pair(dashboard, scenario) as pair:
        pair.each(lambda page: page.click(EDIT_FIRST))
        pair.each(lambda page: page.wait_for_selector(f"{DRAWER}:not([hidden])"))
        pair.assert_same(DRAWER, f"{scenario} profile_drawer")
        assert dashboard.page_errors == []


def test_new_profile_is_pixel_identical_to_the_legacy_page(dashboard):
    with pixel_pair(dashboard, "base") as pair:
        pair.each(lambda page: page.click("#newProfileBtn"))
        pair.each(lambda page: page.wait_for_selector(f"{DRAWER}:not([hidden])"))
        pair.assert_same(DRAWER, "new profile_drawer")


def test_every_pinned_drawer_request_is_sent_identically(dashboard):
    assert run_interactions(dashboard, panel="profile_drawer") > 0
    assert dashboard.console_errors == []
    assert dashboard.page_errors == []


def test_escape_closes_the_drawer_and_sends_nothing(dashboard):
    dashboard.open("base")
    page = dashboard.page
    _ready(page)
    page.click(EDIT_FIRST)
    page.wait_for_selector(f"{DRAWER}:not([hidden])")
    page.keyboard.press("Escape")
    page.wait_for_selector(f"{DRAWER}[hidden]", state="attached")
    assert dashboard.posts == []


def test_reopening_reinitialises_the_form(dashboard):
    dashboard.open("base")
    page = dashboard.page
    _ready(page)
    page.click(EDIT_FIRST)
    page.fill("#profName", "Scratch")
    page.click("#closeProfileDrawerBtn")
    page.click(EDIT_FIRST)
    page.wait_for_selector(f"{DRAWER}:not([hidden])")
    assert page.input_value("#profName") == "Farming"


def test_a_status_poll_during_editing_keeps_the_typed_value(dashboard):
    dashboard.open("base")
    page = dashboard.page
    _ready(page)
    page.click(EDIT_FIRST)
    page.wait_for_selector(f"{DRAWER}:not([hidden])")
    page.fill("#profName", "Typed by hand")
    page.fill("#profMaxRuns", "7")

    polls: list[str] = []
    page.on("request", lambda r: polls.append(r.url) if urlsplit(r.url).path == "/api/status" else None)
    page.clock.run_for(2200)
    for _ in range(100):
        if polls:
            break
        page.wait_for_timeout(50)
    assert polls, "no status poll was issued"
    page.wait_for_timeout(250)  # let the poll response reach the page

    assert page.input_value("#profName") == "Typed by hand"
    assert page.input_value("#profMaxRuns") == "7"
