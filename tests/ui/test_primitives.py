"""ui.js primitives against the legacy helpers: same DOM for the same inputs, same formatter output, same toast timing.

The legacy side is the pinned legacy dashboard page (index.html and app.js from the git ref in legacy_ref.txt, its
helpers are classic-script globals); the new side is ui.js served
through the vendored import map on a harness page.
"""
from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from .conftest import Dashboard
from .domsnap import snapshot
from .visual import _legacy_sources, _wait_ready

pytestmark = pytest.mark.ui

VENDOR = Path(__file__).resolve().parents[2] / "towerpilot" / "static" / "vendor"

_HARNESS = """<!doctype html>
<html><head><meta charset="utf-8">
<link rel="stylesheet" href="/static/style.css">
<script type="importmap">%s</script>
</head><body><div id="root"></div><div id="toastRoot"></div>
<script type="module">
import { h, render } from 'preact';
import { signal } from '@preact/signals';
import * as ui from '/static/ui.js';
import * as store from '/static/store.js';
window.__ui = ui;
window.__store = store;
window.__preact = { h, render, signal };
window.__ready = true;
</script></body></html>"""


def _importmap() -> str:
    return json.dumps(json.loads((VENDOR / "importmap.json").read_text(encoding="utf-8")))


def _freeze(page) -> None:
    """Stop the clock flowing so timers only move with page.clock.run_for."""
    page.clock.pause_at((page.evaluate("Date.now()") + 100) / 1000)


@pytest.fixture
def legacy(page, live_server):
    index, app_js, reason = _legacy_sources()
    if index is None or app_js is None:
        pytest.skip(f"legacy page unavailable: {reason}")
    other = page.context.new_page()
    dash = Dashboard(other, live_server)
    dash.install("base")

    def serve(route) -> None:
        path = urlsplit(route.request.url).path
        if path == "/":
            route.fulfill(status=200, content_type="text/html; charset=utf-8", body=index)
        elif path == "/static/app.js":
            route.fulfill(status=200, content_type="text/javascript; charset=utf-8", body=app_js)
        else:
            route.fallback()

    other.route("**/*", serve)
    other.goto(dash.base_url + "/")
    _wait_ready(other, "base")
    yield dash
    other.close()


@pytest.fixture
def modern(module_page):
    dash = module_page(_HARNESS % _importmap())
    dash.page.wait_for_function("window.__ready === true")
    return dash


def _render_new(page, spec: dict) -> None:
    page.evaluate(
        """(spec) => {
          const { h, render } = window.__preact;
          const ui = window.__ui;
          const props = { id: 'probe', ...spec.props };
          const root = document.getElementById('root');
          render(h(ui[spec.component], props, spec.children), root);
        }""",
        spec,
    )


_LEGACY_PROBE = """({ kind, args }) => {
  const box = document.createElement('div');
  document.body.appendChild(box);
  let el;
  if (kind === 'pill') {
    el = document.createElement('span');
    setPill(el, args.text, args.tone);
  } else if (kind === 'toggle') {
    el = document.createElement('button');
    el.type = 'button';
    setToggle(el, args.on, args.variant);
  } else if (kind === 'chip') {
    el = makeProfileBadge(args.text, args.tone);
  } else if (kind === 'mini') {
    el = document.createElement('button');
    el.type = 'button';
    el.className = args.className;
    el.textContent = args.text;
  }
  el.id = 'probe';
  box.appendChild(el);
}"""

_CASES = [
    ("pill", {"text": "MuMu", "tone": "green"}, {"component": "Pill", "props": {"text": "MuMu", "tone": "green"}}),
    ("pill", {"text": "Waiting", "tone": ""}, {"component": "Pill", "props": {"text": "Waiting", "tone": ""}}),
    ("pill", {"text": "Holding", "tone": "amber"}, {"component": "Pill", "props": {"text": "Holding", "tone": "amber"}}),
    *[
        (
            "toggle",
            {"on": on, "variant": variant},
            {"component": "ToggleBtn", "props": {"on": on, "variant": variant}},
        )
        for on in (True, False)
        for variant in ("flow", "ad", "floating", "amber")
    ],
    ("chip", {"text": "Next: Farm", "tone": "cyan"}, {"component": "Chip", "props": {"text": "Next: Farm", "tone": "cyan"}}),
    ("chip", {"text": "Done", "tone": ""}, {"component": "Chip", "props": {"text": "Done", "tone": ""}}),
    (
        "mini",
        {"className": "mini-btn amber", "text": "Cancel"},
        {"component": "MiniBtn", "props": {"tone": "amber"}, "children": "Cancel"},
    ),
    (
        "mini",
        {"className": "mini-btn", "text": "Edit"},
        {"component": "MiniBtn", "props": {}, "children": "Edit"},
    ),
    (
        "mini",
        {"className": "mini-btn cyan loadout-primary-btn", "text": "Scanning…"},
        {"component": "MiniBtn", "props": {"tone": "cyan", "className": "loadout-primary-btn"}, "children": "Scanning…"},
    ),
]


@pytest.mark.parametrize("kind,legacy_args,spec", _CASES, ids=[f"{c[0]}-{i}" for i, c in enumerate(_CASES)])
def test_primitive_dom_equals_the_legacy_helper(legacy, modern, kind, legacy_args, spec):
    legacy.page.evaluate(_LEGACY_PROBE, {"kind": kind, "args": legacy_args})
    expected = snapshot(legacy.page, "#probe")
    _render_new(modern.page, spec)
    assert snapshot(modern.page, "#probe") == expected
    assert modern.page_errors == []


def test_primitives_render_text_not_markup(modern):
    _render_new(modern.page, {"component": "Chip", "props": {"text": "<img src=x onerror=alert(1)>"}})
    assert modern.page.locator("#probe img").count() == 0
    assert modern.page.locator("#probe").text_content() == "<img src=x onerror=alert(1)>"


# ---- formatters ------------------------------------------------------------------------------------------------

_NUMBERS = [None, "", "abc", 0, -5, 0.4, 0.5, 59.6, 60, 61, 3599, 3600, 3661, 86399, 86400, 90061, 1e9, "75", float("nan")]
_STAMPS = [
    None,
    "",
    "abc",
    0,
    1768476600,
    1768476600.75,
    "1768476600",
    "2026-01-15T12:34:56Z",
    "2026-01-15T12:34:56+02:00",
    "2026-01-15T",
    {"x": 1},
]
_FORMATTERS = [
    ("fmtDuration", _NUMBERS),
    ("fmtCountdown", _NUMBERS),
    ("fmtInt", _NUMBERS + [1234567.89, 999.5]),
    ("fmtRate", _NUMBERS + [99.94, 99.95, 100, 100.4, 1234567.89, 4.1e12]),
    ("fmtTime", _STAMPS),
    ("fmtRunWhen", _STAMPS),
]


@pytest.mark.parametrize("name,inputs", _FORMATTERS, ids=[f[0] for f in _FORMATTERS])
def test_formatters_equal_the_legacy_functions(legacy, modern, name, inputs):
    expected = legacy.page.evaluate("([fn, inputs]) => inputs.map((v) => String(window[fn](v)))", [name, inputs])
    actual = modern.page.evaluate("([fn, inputs]) => inputs.map((v) => String(window.__ui[fn](v)))", [name, inputs])
    assert actual == expected
    assert len(expected) == len(inputs)


# ---- Toast -----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("is_error,timeout_ms", [(False, 1600), (True, 2800)], ids=["info", "error"])
def test_toast_matches_legacy_markup_and_timeout(legacy, modern, is_error, timeout_ms):
    modern.page.evaluate("""() => {
      const { h, render } = window.__preact;
      render(h(window.__ui.Toast, {}), document.getElementById('toastRoot'));
    }""")
    _freeze(modern.page)  # the clock belongs to the browser context, so it also stops the legacy page
    assert snapshot(modern.page, "#toast") == snapshot(legacy.page, "#toast")

    legacy.page.evaluate("([m, e]) => showToast(m, e)", ["Saved", is_error])
    modern.page.evaluate("([m, e]) => window.__store.showToast(m, e)", ["Saved", is_error])
    modern.page.wait_for_function("document.getElementById('toast').classList.contains('show')")
    shown = snapshot(legacy.page, "#toast")
    assert "show" in shown["classes"]
    assert snapshot(modern.page, "#toast") == shown

    modern.page.clock.run_for(timeout_ms - 1)
    assert snapshot(modern.page, "#toast") == snapshot(legacy.page, "#toast")
    assert "show" in snapshot(modern.page, "#toast")["classes"]

    modern.page.clock.run_for(1)
    modern.page.wait_for_function("!document.getElementById('toast').classList.contains('show')")
    hidden = snapshot(legacy.page, "#toast")
    assert "show" not in hidden["classes"]
    assert snapshot(modern.page, "#toast") == hidden


def test_a_second_toast_restarts_the_timeout(modern):
    page = modern.page
    page.evaluate("""() => {
      const { h, render } = window.__preact;
      render(h(window.__ui.Toast, {}), document.getElementById('toastRoot'));
    }""")
    _freeze(page)
    page.evaluate("window.__store.showToast('one')")
    page.wait_for_function("document.getElementById('toast').textContent === 'one'")
    page.clock.run_for(1000)
    page.evaluate("window.__store.showToast('two')")
    page.wait_for_function("document.getElementById('toast').textContent === 'two'")
    page.clock.run_for(1000)  # 2000 ms since the first toast: it must not hide the second
    assert page.locator("#toast.show").count() == 1
    page.clock.run_for(600)
    assert page.locator("#toast.show").count() == 0


# ---- CommitInput -----------------------------------------------------------------------------------------------

_COMMIT_APP = """() => {
  const { h, render, signal } = window.__preact;
  const { CommitInput, Toast } = window.__ui;
  const val = signal(5);
  window.__val = val;
  window.__commits = [];
  function App() {
    return h('div', null,
      h(CommitInput, { id: 'inp', type: 'number', value: val.value, min: 0, max: 24,
        invalidMessage: 'Expected tier must be 0\\u201324', onCommit: (v) => window.__commits.push(v) }),
      h(CommitInput, { id: 'txt', type: 'time', value: '23:00', parse: (s) => s, valid: (s) => Boolean(s),
        onCommit: (v) => window.__commits.push(v) }),
      h(Toast, {}));
  }
  render(h(App, {}), document.getElementById('root'));
}"""


def test_commit_input_commits_on_change_and_on_enter(modern):
    page = modern.page
    page.evaluate(_COMMIT_APP)
    page.locator("#inp").fill("7")
    page.locator("#inp").blur()
    assert page.evaluate("window.__commits") == [7]
    page.locator("#inp").fill("9")
    page.locator("#inp").press("Enter")
    assert page.evaluate("window.__commits") == [7, 9]
    assert page.evaluate("document.activeElement === document.getElementById('inp')") is False


def test_commit_input_invalid_value_sends_nothing_toasts_and_restores(modern):
    page = modern.page
    page.evaluate(_COMMIT_APP)
    for bad in ("25", "-1"):
        page.locator("#inp").fill(bad)
        page.locator("#inp").blur()
        assert page.locator("#inp").input_value() == "5"
    page.locator("#inp").fill("")
    page.locator("#inp").blur()
    assert page.locator("#inp").input_value() == "5"
    assert page.evaluate("window.__commits") == []
    page.wait_for_function("document.getElementById('toast').classList.contains('error')")
    assert page.locator("#toast").text_content() == "Expected tier must be 0–24"
    assert page.locator("#inp").get_attribute("min") == "0"
    assert page.locator("#inp").get_attribute("max") == "24"


def test_commit_input_does_not_overwrite_a_focused_field(modern):
    page = modern.page
    page.evaluate(_COMMIT_APP)
    assert page.locator("#inp").input_value() == "5"
    page.locator("#inp").focus()
    page.locator("#inp").fill("12")
    page.evaluate("window.__val.value = 20")
    page.wait_for_timeout(50)
    assert page.locator("#inp").input_value() == "12"
    page.locator("#inp").blur()
    assert page.evaluate("window.__commits") == [12]
    page.evaluate("window.__val.value = 21")
    page.wait_for_function("document.getElementById('inp').value === '21'")


def test_commit_input_text_kind_skips_an_empty_value(modern):
    page = modern.page
    page.evaluate(_COMMIT_APP)
    assert page.locator("#txt").input_value() == "23:00"
    page.locator("#txt").fill("")
    page.locator("#txt").blur()
    assert page.evaluate("window.__commits") == []
    page.locator("#txt").fill("21:30")
    page.locator("#txt").blur()
    assert page.evaluate("window.__commits") == ["21:30"]
