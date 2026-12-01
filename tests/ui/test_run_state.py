"""run_state.js: one presentation of the run state (pill, why-line, keep-running, stop-after, fix button).

The helper is pure, so a harness page imports it and evaluates it over hand-built and scenario statuses.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import urlsplit

import pytest

import app as app_module

from . import scenarios

pytestmark = pytest.mark.ui

GOLDEN = Path(__file__).parent / "golden"
RUN_STATE_JS = Path(__file__).resolve().parents[2] / "towerpilot" / "static" / "run_state.js"

_HARNESS = """<!doctype html>
<html><head><meta charset="utf-8"></head><body>
<script type="module">
import { presentRunState } from '/static/run_state.js';
window.__present = presentRunState;
window.__ready = true;
</script></body></html>"""


@pytest.fixture
def present(module_page):
    dash = module_page(_HARNESS)
    dash.page.wait_for_function("window.__ready === true")
    return lambda status: dash.page.evaluate("(s) => window.__present(s)", status)


def _find(node: dict, node_id: str):
    if node.get("id") == node_id:
        return node
    for child in node.get("children", []):
        if isinstance(child, dict):
            found = _find(child, node_id)
            if found:
                return found
    return None


@pytest.mark.parametrize("scenario", scenarios.names())
def test_pill_matches_the_recorded_header_golden(present, scenario):
    loaded = scenarios.load(scenario)
    if loaded["routes"].get("/api/status") is not None:
        pytest.skip("the page never receives a status in this scenario; the header shows its own 'Off'")
    golden = json.loads((GOLDEN / scenario / "header.json").read_text(encoding="utf-8"))
    pill = _find(golden, "sidebarStatePill")
    text = [c for c in pill["children"] if isinstance(c, str)][-1]
    tone = next((c for c in pill["classes"] if c != "pill"), "")
    got = present(loaded["status"])["pill"]
    assert (got["text"], got["tone"]) == (text, tone)


def _status(*, running=True, flow=None, rules=None, outlook=None, profile=None):
    return {
        "running": running,
        "battle": {"live": True, "frozen": False},
        "run_flow": {"auto_home": True, "auto_battle": True, "auto_retry": False, "auto_resume": True, **(flow or {})},
        "run_rules": {"finish_and_stop": False, **(rules or {})},
        "run_outlook": {"will_start": True, "code": "home_battle", "text": "BATTLE from Home after this run", **(outlook or {})},
        "profile": {"next_hold": None, **(profile or {})},
    }


def _blocked(code, text="No battle", **extra):
    return _status(outlook={"will_start": False, "code": code, "text": text}, **extra)


RR = "/api/run-rules"
# (status, line kind, tone, text, fix label or None, fix url, fix body, fix toast)
_TABLE = [
    (_status(running=False, outlook={"will_start": False, "code": "harvest_off", "text": "Gem Harvesting is off"}),
     "off", "", "Gem Harvesting is off", "Turn on Gem Harvesting", "/api/harvest", {"running": True}, "Gem Harvesting on"),
    (_status(flow={"holding": True, "status": "Holding: max runs", "hold_reason": "max_runs"}),
     "hold", "amber", "Holding: max runs", "Resume", RR, {"action": "reset_run_count"}, "Counter reset — resuming"),
    (_status(flow={"holding": True, "hold_reason": "finish_and_stop"}),
     "hold", "amber", "Holding at Home", "Resume", RR, {"finish_and_stop": False}, "Resuming auto-restart"),
    (_status(flow={"holding": True, "hold_reason": "tier_mismatch"}),
     "hold", "amber", "Holding at Home", "Resume", RR, {"expected_tier": 0}, "Expected tier cleared"),
    (_status(flow={"holding": True, "hold_reason": "no_path"}),
     "hold", "amber", "Holding at Home", None, None, None, None),
    # The line names no destination: a queued scan or End Stats -> Home decides where the game parks.
    (_status(rules={"finish_and_stop": True}),
     "stopping", "amber", "Stops after this run: no new battle starts", None, None, None, None),
    (_status(rules={"finish_and_stop": True}, flow={"auto_home": False, "auto_battle": False, "auto_retry": True}),
     "stopping", "amber", "Stops after this run: no new battle starts", None, None, None, None),
    (_blocked("flow_off", "Run Flow is off"),
     "blocked", "amber", "Run Flow is off", "Turn on Run Flow", RR, {"run_flow": {"auto_home": True, "auto_battle": True}}, None),
    (_blocked("auto_battle_off", "Auto Re-Battle is off"),
     "blocked", "amber", "Auto Re-Battle is off", "Turn on Auto Re-Battle", RR, {"run_flow": {"auto_battle": True}}, None),
    (_blocked("auto_home_off", "stays on GAME STATS"),
     "blocked", "amber", "stays on GAME STATS", "Turn on End Stats → Home", RR, {"run_flow": {"auto_home": True}}, None),
    (_blocked("auto_resume_off", "RESUME is showing"),
     "blocked", "amber", "RESUME is showing", "Turn on Crash Auto-Resume", RR, {"run_flow": {"auto_resume": True}}, None),
    (_blocked("next_hold", "next run holds", profile={"next_hold": "max_runs"}),
     "blocked", "amber", "next run holds", "Reset run count", RR, {"action": "reset_run_count"}, None),
    (_blocked("next_hold", "next run holds", profile={"next_hold": "tier_mismatch"}),
     "blocked", "amber", "next run holds", "Clear expected tier", RR, {"expected_tier": 0}, None),
    (_blocked("next_hold", "next run holds", profile={"next_hold": "auto_continue_off"}),
     "blocked", "amber", "next run holds", "Turn on Auto-Continue", "/api/profile-slot", {"auto_continue": True}, None),
    (_blocked("next_hold", "next run holds", profile={"next_hold": "goal_completed"}),
     "blocked", "amber", "next run holds", None, None, None, None),
    (_blocked("nav_hold", "Holding (x)"), "blocked", "amber", "Holding (x)", None, None, None, None),
    (_blocked("quiet_window", "Quiet window"), "blocked", "amber", "Quiet window", None, None, None, None),
    (_status(), "ok", "", "BATTLE from Home after this run", None, None, None, None),
    (_status(outlook={"will_start": None, "code": "run_in_progress", "text": "Decided when this run ends"}),
     "unknown", "", "Decided when this run ends", None, None, None, None),
]


@pytest.mark.parametrize("row", _TABLE, ids=[f"{r[1]}-{r[4] or 'nofix'}-{i}" for i, r in enumerate(_TABLE)])
def test_line_and_fix_table(present, row):
    status, kind, tone, text, label, url, body, toast = row
    state = present(status)
    assert state["line"] == {"kind": kind, "tone": tone, "text": text}
    if label is None:
        assert state["fix"] is None
        return
    assert state["fix"]["label"] == label
    assert state["fix"]["request"] == {"url": url, "body": body}
    if toast is not None:
        assert state["fix"]["toast"] == toast


def test_keep_running_and_stop_after(present):
    on = present(_status())
    assert on["keepRunning"] == {
        "on": True,
        "request": {"url": RR, "body": {"run_flow": {"auto_battle": False, "auto_retry": False}}},
    }
    retry_only = present(_status(flow={"auto_home": False, "auto_battle": False, "auto_retry": True}))
    assert retry_only["keepRunning"]["on"] is True
    assert retry_only["stopAfter"]["toast"] == "No new battle after this run"
    off = present(_status(flow={"auto_home": True, "auto_battle": False, "auto_retry": False}))
    assert off["keepRunning"] == {
        "on": False,
        "request": {"url": RR, "body": {"run_flow": {"auto_home": True, "auto_battle": True}}},
    }
    assert on["stopAfter"] == {
        "armed": False,
        "label": "Stop after this run",
        "request": {"url": RR, "body": {"finish_and_stop": True}},
        "toast": "No new battle after this run",
    }
    armed = present(_status(rules={"finish_and_stop": True}))
    assert armed["stopAfter"] == {
        "armed": True,
        "label": "Keep going",
        "request": {"url": RR, "body": {"finish_and_stop": False}},
        "toast": "Hold cleared",
    }


def test_every_named_request_is_accepted_by_an_existing_allowlist(present):
    top = app_module._HARVEST_TOP_KEYS
    flow_keys = app_module._HARVEST_FLOW_KEYS
    rule_keys = app_module._RUN_RULES_KEYS
    requests = []
    for row in _TABLE:
        state = present(row[0])
        requests += [state["keepRunning"]["request"], state["stopAfter"]["request"]]
        if state["fix"]:
            requests.append(state["fix"]["request"])
    assert len(requests) > 40
    for req in requests:
        body = req["body"]
        if req["url"] == "/api/harvest":
            assert set(body) <= top
        elif req["url"] == "/api/profile-slot":
            assert set(body) == {"auto_continue"}
        else:
            assert req["url"] == "/api/run-rules"
            assert set(body) <= rule_keys | {"action", "run_flow"}
            assert body.get("action", "reset_run_count") == "reset_run_count"
            assert set(body.get("run_flow", {})) <= flow_keys


def test_module_is_pure():
    source = RUN_STATE_JS.read_text(encoding="utf-8")
    assert not re.search(r"^\s*import\b", source, re.M)
    assert "fetch(" not in source
    assert "document." not in source


def test_one_page_load_opens_one_mjpeg_connection(dashboard):
    dashboard.open("base")
    dashboard.page.wait_for_selector("#streamImg")
    streams = [u for u in dashboard.requests if urlsplit(u).path == "/api/stream.mjpg"]
    assert len(streams) == 1, streams
