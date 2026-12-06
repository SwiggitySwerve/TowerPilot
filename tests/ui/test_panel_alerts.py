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
    return {"done": done, "total_sec": 41.0 if done else None, "elapsed_sec": elapsed, "waiting_for": waiting,
            "detail": detail, "stuck": stuck, "links": []}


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
