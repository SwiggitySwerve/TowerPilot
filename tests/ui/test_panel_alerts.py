"""The Preact alerts panel (#alertStrip): its run verdict line.

Per-scenario DOM goldens and legacy pixels: test_legacy_dom.py and test_visual_seam.py. Requests:
test_legacy_interactions.py.
"""
from __future__ import annotations

import pytest

from .test_legacy_dom import _wait_for_data

pytestmark = pytest.mark.ui

# The run verdict line, written by hand from each scenario's status (the oracle the golden must agree with).
# (scenario, tone, text, keep running, stop button, fix button or None)
_BLOCKED_TEXT = "No new battle after this run: "
VERDICTS = [
    ("base", "", "RETRY after this run", "ON", "Stop after this run", None),
    ("outlook_wont_start", "amber", _BLOCKED_TEXT + "Auto Re-Battle is off", "OFF", "Stop after this run", "Turn on Auto Re-Battle"),
    ("outlook_wont_start_home", "amber", _BLOCKED_TEXT + "next run holds (max_runs)", "ON", "Stop after this run", "Reset run count"),
    ("holding", "amber", "Holding: tier mismatch (T9, expected T10)", "ON", "Keep going", "Resume"),
    ("finishing", "amber", "Stops after this run: no new battle starts", "ON", "Keep going", None),
    ("harvest_off", "", "Gem Harvesting is off", "ON", "Stop after this run", "Turn on Gem Harvesting"),
    ("frozen", "", "RETRY after this run", "ON", "Stop after this run", None),
    ("home_idle", "", "Confirming the BATTLE start", "ON", "Stop after this run", None),
]

_READ_VERDICT = """() => {
  const q = (sel) => document.querySelector(sel);
  const line = q('#runVerdict');
  const text = (sel) => (q(sel) ? q(sel).textContent.trim() : null);
  return {
    present: Boolean(line),
    hidden: line ? line.hidden : null,
    classes: line ? [...line.classList].filter((c) => c !== 'alert-banner') : null,
    text: text('#runVerdictText'),
    keep: text('#keepRunningBtn'),
    stop: text('#stopAfterBtn'),
    fix: text('#runVerdictFixBtn'),
    freezeHidden: q('#freezeBanner').hidden,
    inStrip: Boolean(line && line.closest('#alertStrip')),
  };
}"""


@pytest.mark.parametrize("scenario,tone,text,keep,stop,fix", VERDICTS, ids=[v[0] for v in VERDICTS])
def test_run_verdict_line_says_what_happens_when_the_run_ends(dashboard, scenario, tone, text, keep, stop, fix):
    dashboard.open(scenario)
    _wait_for_data(dashboard.page, scenario)
    got = dashboard.page.evaluate(_READ_VERDICT)
    assert got["inStrip"] and got["hidden"] is False
    assert got["classes"] == ([tone] if tone else [])
    assert (got["text"], got["keep"], got["stop"], got["fix"]) == (text, keep, stop, fix)
    assert got["freezeHidden"] is (scenario != "frozen")
    assert dashboard.page_errors == []


def test_run_verdict_line_is_hidden_until_a_status_arrives(dashboard):
    dashboard.open("offline", wait=False)
    _wait_for_data(dashboard.page, "offline")
    got = dashboard.page.evaluate(_READ_VERDICT)
    assert got["present"] and got["hidden"] is True


def test_the_verdict_line_is_the_only_run_banner(dashboard):
    dashboard.open("holding")
    _wait_for_data(dashboard.page, "holding")
    ids = dashboard.page.evaluate("() => [...document.querySelectorAll('#alertStrip > .alert-banner')].map((e) => e.id)")
    assert ids == ["freezeBanner", "stuckBanner", "runVerdict", "setupTestBanner", "battleMenuBanner", "startupBanner"]


_STUCK = "no progress for 600s: last screen nav identified home, hold ticket_dialog"


@pytest.mark.parametrize(
    "patch,text",
    [
        ({}, None),
        ({"no_progress": _STUCK}, "Looks stuck: " + _STUCK),
        ({"stuck_cancelling": "routine history in phase return_to_game"},
         "Cancelling routine history in phase return_to_game; Unstick now forces it"),
    ],
    ids=["idle", "stuck", "cancelling"],
)
def test_the_stuck_banner_offers_unstick_while_stuck_or_cancelling(dashboard, patch, text):
    dashboard.install("base")
    dashboard.scenario["status"].update(patch)
    dashboard.page.goto(dashboard.base_url + "/")
    dashboard.wait_for_render()
    _wait_for_data(dashboard.page, "base")
    got = dashboard.page.evaluate(
        "() => ({hidden: document.getElementById('stuckBanner').hidden,"
        " text: document.getElementById('stuckBannerText').textContent.trim(),"
        " button: document.getElementById('unstickBtn').textContent.trim()})"
    )
    if text is None:
        assert got["hidden"] is True
    else:
        assert got == {"hidden": False, "text": text, "button": "Unstick now"}


def _startup(done: bool, stuck: bool, waiting: str | None, detail: str | None, elapsed: float) -> dict:
    return {"done": done, "elapsed_sec": elapsed, "waiting_for": waiting, "detail": detail, "stuck": stuck}


@pytest.mark.parametrize(
    "startup,text,tone",
    [
        (None, None, None),
        (_startup(True, False, None, None, 41.0), None, None),
        (_startup(False, False, "ADB", "no_server", 12.4), "Starting up: waiting for ADB (no_server) · 12s", "cyan"),
        (_startup(False, True, "game in front", "game_not_on_screen", 301.0),
         "Startup stuck: waiting for game in front (game_not_on_screen) · 301s", "amber"),
    ],
    ids=["no_check", "done", "waiting", "stuck"],
)
def test_the_startup_banner_shows_until_every_link_is_ready(dashboard, startup, text, tone):
    dashboard.install("base")
    dashboard.scenario["status"]["startup"] = startup
    dashboard.page.goto(dashboard.base_url + "/")
    dashboard.wait_for_render()
    _wait_for_data(dashboard.page, "base")
    got = dashboard.page.evaluate(
        "() => { const b = document.getElementById('startupBanner');"
        " return {hidden: b.hidden, text: document.getElementById('startupBannerText').textContent.trim(),"
        " tone: [...b.classList].filter((c) => c !== 'alert-banner')}; }"
    )
    if text is None:
        assert got["hidden"] is True
    else:
        assert got == {"hidden": False, "text": text, "tone": [tone]}
    assert dashboard.page_errors == []


def test_run_verdict_is_compact_aligned_and_grouped(dashboard):
    dashboard.open("holding")
    _wait_for_data(dashboard.page, "holding")
    layout = dashboard.page.evaluate("""() => {
      const box = (sel) => {
        const el = document.querySelector(sel);
        const r = el.getBoundingClientRect();
        return { x: r.x, right: r.right, y: r.y, w: r.width, h: r.height, midY: r.y + r.height / 2 };
      };
      return {
        banner: box('#runVerdict'),
        keep: box('#keepRunningBtn'),
        text: box('#runVerdictText'),
        fix: box('#runVerdictFixBtn'),
        stop: box('#stopAfterBtn'),
        keepTip: document.querySelector('#runVerdict .verdict-switch .has-tip')?.getAttribute('data-tip') || '',
        stopTip: document.querySelector('#stopAfterBtn')?.getAttribute('data-tip') || '',
      };
    }""")
    # Compact single-row banner (previously 51px tall due to oversized toggle button)
    assert layout["banner"]["h"] <= 40
    # All controls share a single horizontal centerline
    mids = [layout[k]["midY"] for k in ("keep", "text", "fix", "stop")]
    assert max(mids) - min(mids) <= 2.5
    # Verdict text sits near the left switch cluster rather than floating in mid-banner
    assert layout["text"]["x"] - layout["keep"]["right"] < 160
    # Fix and Stop actions are grouped cleanly together on the right
    assert 0 <= layout["stop"]["x"] - layout["fix"]["right"] <= 16
    # Instant CSS tooltips are wired on the switch info trigger and stop action
    assert layout["keepTip"]
    assert layout["stopTip"]


def test_header_pills_are_center_aligned_with_tooltips(dashboard):
    dashboard.open("base")
    _wait_for_data(dashboard.page, "base")
    header = dashboard.page.evaluate("""() => {
      const box = (sel) => {
        const r = document.querySelector(sel).getBoundingClientRect();
        return { h: r.height, midY: r.y + r.height / 2 };
      };
      const tipOf = (sel) => {
        const el = document.querySelector(sel);
        const holder = el.matches('.has-tip') ? el : el.closest('.has-tip');
        return holder ? holder.getAttribute('data-tip') || '' : '';
      };
      return {
        bar: box('header.app-header'),
        state: box('#sidebarStatePill'),
        backend: box('#backendPill'),
        battle: box('#battlePill'),
        screen: box('#screenBadge'),
        wiki: box('#openWikiBtn'),
        tips: {
          state: tipOf('#sidebarStatePill'),
          backend: tipOf('#backendPill'),
          battle: tipOf('#battlePill'),
          screen: tipOf('#screenBadge'),
          wiki: tipOf('#openWikiBtn'),
        },
        stateClasses: [...document.getElementById('sidebarStatePill').classList].sort(),
      };
    }""")
    assert header["bar"]["h"] <= 48
    mids = [header[k]["midY"] for k in ("state", "backend", "battle", "screen", "wiki")]
    assert max(mids) - min(mids) <= 2.0
    for key in ("state", "backend", "battle", "screen", "wiki"):
        assert 21 <= header[key]["h"] <= 25
        assert header["tips"][key], f"missing data-tip for {key}"
    # #sidebarStatePill keeps pure pill + tone classes for test_run_state.py compatibility
    assert header["stateClasses"] == ["green", "pill"]
