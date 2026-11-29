"""domsnap captures every attribute (denylist), so a rebuilt panel cannot drop one unnoticed."""
from __future__ import annotations

import pytest
from playwright.sync_api import Error as PlaywrightError

from .domsnap import snapshot

pytestmark = pytest.mark.ui


def _page(module_page, body: str):
    return module_page(f"<!doctype html><title>h</title><body>{body}</body>").page


def test_label_for_is_captured(module_page):
    page = _page(module_page, "<label id='l' for='x'>Hours</label><input id='x'>")
    assert snapshot(page, "#l")["attrs"]["for"] == "x"


def test_number_input_attributes_and_live_value(module_page):
    page = _page(
        module_page,
        "<input id='x' type='number' min='0' max='24' step='1' inputmode='numeric' value='5'>",
    )
    node = snapshot(page, "#x")
    for name, expected in (("min", "0"), ("max", "24"), ("step", "1"), ("inputmode", "numeric")):
        assert node["attrs"][name] == expected
    assert "value" not in node["attrs"]
    assert node["value"] == "5"
    page.fill("#x", "7")
    assert snapshot(page, "#x")["value"] == "7"


def test_link_target_and_rel(module_page):
    page = _page(module_page, "<a id='a' href='/w' target='_blank' rel='noopener'>w</a>")
    attrs = snapshot(page, "#a")["attrs"]
    assert attrs["target"] == "_blank"
    assert attrs["rel"] == "noopener"


def test_select_and_option_use_live_state(module_page):
    page = _page(
        module_page,
        "<select id='s'><option value='one'>One</option><option value='two' selected>Two</option></select>",
    )
    select = snapshot(page, "#s")
    assert select["value"] == "two"
    first, second = select["children"]
    assert (first["value"], first["selected"]) == ("one", False)
    assert (second["value"], second["selected"]) == ("two", True)
    for option in (first, second):
        assert "value" not in option["attrs"]
        assert "selected" not in option["attrs"]


def test_handlers_and_data_panel_excluded_other_attrs_kept(module_page):
    page = _page(
        module_page,
        "<div id='d' onclick='void 0' data-panel='p' data-x='1' style='color: red'></div>",
    )
    attrs = snapshot(page, "#d")["attrs"]
    assert "onclick" not in attrs
    assert "data-panel" not in attrs
    assert attrs["data-x"] == "1"
    assert "style" in attrs


def test_img_src_drops_query_and_keeps_alt(module_page):
    page = _page(module_page, "<img id='i' src='/a.png?t=1' alt='pic'>")
    attrs = snapshot(page, "#i")["attrs"]
    assert attrs["src"] == "/a.png"
    assert attrs["alt"] == "pic"


def test_two_matches_raise(module_page):
    page = _page(module_page, "<p class='m'>a</p><p class='m'>b</p>")
    with pytest.raises(PlaywrightError):
        snapshot(page, ".m")


def test_class_order_does_not_matter(module_page):
    page = _page(module_page, "<div id='c' class='b a'></div>")
    assert snapshot(page, "#c")["classes"] == ["a", "b"]
