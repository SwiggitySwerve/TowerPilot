"""The Preact wiki drawer reproduces the legacy drawer: DOM, pixels, and it renders wiki text as text only.

Requests: test_legacy_interactions.py.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from .domsnap import snapshot
from .panels import PANELS
from .visual import pixel_pair

pytestmark = pytest.mark.ui

GOLDEN = Path(__file__).parent / "golden" / "base" / "wiki.json"
_STORE = "import('/static/store.js')"
_WIKI_JS_ENABLED = "import('/static/panels/wiki.js').then((m) => m.enabled)"


def _trigger_wiki_btn(page, *, via_dom: bool = False) -> None:
    if via_dom:
        # Header is hidden in pixel_pair (LEGACY_DIVERGED), so trigger #openWikiBtn via DOM.
        page.evaluate("() => document.getElementById('openWikiBtn').click()")
    else:
        page.click("#openWikiBtn")


def _open_search_list(page, *, via_dom: bool = False) -> None:
    _trigger_wiki_btn(page, via_dom=via_dom)
    page.wait_for_selector("#wikiDrawer:not([hidden])")
    page.fill("#wikiSearchInput", "dam")
    page.wait_for_selector("#wikiResults > *")


def _open_entry(page, *, via_dom: bool = False) -> None:
    _trigger_wiki_btn(page, via_dom=via_dom)
    page.wait_for_selector("#wikiDrawer:not([hidden])")
    page.fill("#wikiSearchInput", "Damage")
    page.press("#wikiSearchInput", "Enter")
    page.wait_for_function("document.getElementById('wikiTitle').textContent.trim() === 'Damage'")
    page.wait_for_function("document.getElementById('wikiContent').children.length > 0")
    page.wait_for_selector("#wikiResults > *")


def test_the_panel_is_the_preact_one(dashboard):
    dashboard.open("base")
    assert dashboard.page.evaluate(_WIKI_JS_ENABLED) is True


def test_drawer_with_one_entry_matches_the_legacy_golden(dashboard):
    dashboard.open("base")
    _open_entry(dashboard.page)
    assert snapshot(dashboard.page, PANELS["wiki"]) == json.loads(GOLDEN.read_text(encoding="utf-8"))
    assert dashboard.console_errors == []
    assert dashboard.page_errors == []


def test_closed_drawer_is_hidden_and_close_button_hides_it(dashboard):
    dashboard.open("base")
    dashboard.page.wait_for_selector("#wikiDrawer[hidden]", state="attached")
    dashboard.page.click("#openWikiBtn")
    dashboard.page.wait_for_selector("#wikiDrawer:not([hidden])")
    dashboard.page.click("#closeWikiBtn")
    dashboard.page.wait_for_selector("#wikiDrawer[hidden]", state="attached")
    dashboard.page.click("#openWikiBtn")
    dashboard.page.wait_for_selector("#wikiDrawer:not([hidden])")
    dashboard.page.keyboard.press("Escape")
    dashboard.page.wait_for_selector("#wikiDrawer[hidden]", state="attached")
    assert dashboard.page_errors == []


def test_entry_pixels_match_the_legacy_drawer(dashboard):
    with pixel_pair(dashboard, "base") as pair:
        pair.each(lambda page: _open_entry(page, via_dom=True))
        pair.assert_same(PANELS["wiki"], "wiki entry")


def test_search_list_pixels_match_the_legacy_drawer(dashboard):
    with pixel_pair(dashboard, "base") as pair:
        pair.each(lambda page: _open_search_list(page, via_dom=True))
        pair.assert_same(PANELS["wiki"], "wiki search list")


def test_loading_and_error_states_use_the_legacy_text(dashboard):
    dashboard.install("base")
    dashboard.scenario["routes"]["/api/wiki"] = 500
    dashboard.page.goto(dashboard.base_url + "/")
    dashboard.wait_for_render()
    dashboard.page.evaluate(f"{_STORE}.then((s) => s.openWiki('card:damage'))")
    dashboard.page.wait_for_selector("#wikiDrawer:not([hidden])")
    dashboard.page.wait_for_function("document.getElementById('wikiError').textContent.trim() === 'scenario'")
    assert dashboard.page.inner_text("#wikiTitle") == "card:damage"
    assert dashboard.page.locator("#wikiRefreshBtn").is_hidden()
    assert dashboard.page.locator("#wikiExternalLink").is_hidden()
    assert dashboard.page.locator("#wikiCachePill").is_hidden()


def test_wiki_text_is_rendered_as_text_and_executes_nothing(dashboard):
    payload = "<img src=x onerror=\"window.__pwned = 1\">"
    dashboard.install("base")
    wiki = dashboard.scenario["wiki"]
    wiki["entry"].update(
        {
            "name": payload,
            "category": payload,
            "aliases": [payload],
            "page_title": payload,
            "error": payload,
            "excerpt": f"## {payload}\n{payload} | {payload}\n{payload}",
            "url": "javascript:window.__pwned = 2",
        }
    )
    wiki["search"]["results"][0].update({"name": payload, "category": payload})
    dashboard.page.goto(dashboard.base_url + "/")
    dashboard.wait_for_render()
    dashboard.page.evaluate(f"{_STORE}.then((s) => s.openWiki('card:damage'))")
    dashboard.page.wait_for_selector("#wikiDrawer:not([hidden])")
    dashboard.page.wait_for_function("document.getElementById('wikiContent').children.length > 0")
    dashboard.page.wait_for_selector("#wikiResults > *")

    assert dashboard.page.locator("#wikiDrawer img").count() == 0
    assert dashboard.page.evaluate("window.__pwned") is None
    assert payload in dashboard.page.inner_text("#wikiTitle")
    assert payload in dashboard.page.inner_text("#wikiContent")
    assert payload in dashboard.page.inner_text("#wikiResults")
    assert payload in dashboard.page.inner_text("#wikiError")
    assert dashboard.page.get_attribute("#wikiExternalLink", "href") == "#"
    assert dashboard.page_errors == []
