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
    assert ids == ["freezeBanner", "stuckBanner", "runVerdict", "setupTestBanner", "battleMenuBanner"]


@pytest.mark.parametrize("scenario", ["base", "stuck"])
def test_the_stuck_banner_shows_the_stuck_watch_report_with_unstick(dashboard, scenario):
    dashboard.open(scenario)
    _wait_for_data(dashboard.page, scenario)
    got = dashboard.page.evaluate(
        "() => ({hidden: document.getElementById('stuckBanner').hidden,"
        " text: document.getElementById('stuckBannerText').textContent.trim(),"
        " button: document.getElementById('unstickBtn').textContent.trim()})"
    )
    if scenario == "base":
        assert got["hidden"] is True
    else:
        assert got == {
            "hidden": False,
            "text": "Looks stuck: no progress for 600s: last screen nav identified home, hold ticket_dialog",
            "button": "Unstick now",
        }
